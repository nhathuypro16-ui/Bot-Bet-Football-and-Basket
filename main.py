import os
import math
import time
import json
from datetime import datetime, timezone, timedelta

import requests
from curl_cffi import requests as cffi_requests

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

BASE_DOMAINS = [
    "https://api.sofascore.com",
    "https://api.sofascore.app",
]

HEADERS = {
    "Accept": "application/json",
    "Referer": "https://www.sofascore.com/",
    "Origin": "https://www.sofascore.com",
    "X-Requested-With": "XMLHttpRequest",
}

MIN_ODDS = 1.70
MAX_ODDS = 6.00
MIN_EV = 0.04
MIN_PROB = 0.55
KELLY_FRAC = 0.25


def send_tg(text):
    if not TG_TOKEN or not TG_CHAT:
        print("NO TELEGRAM CONFIG")
        print(text[:1000])
        return
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    for chunk in chunks:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={
                    "chat_id": TG_CHAT,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
        except Exception as e:
            print("TG ERROR:", e)


def get_json(path, retries=2):
    for base in BASE_DOMAINS:
        for attempt in range(retries):
            try:
                r = cffi_requests.get(
                    base + path,
                    headers=HEADERS,
                    impersonate="chrome124",
                    timeout=20,
                )
                if r.status_code == 200:
                    return r.json()
                print(f"HTTP {r.status_code} {base}{path}")
            except Exception as e:
                print("FETCH ERROR:", base, path, e)
            time.sleep(0.6)
    return None


def fetch_events(sport, date_str):
    events = []
    # endpoint trực tiếp
    direct = get_json(f"/api/v1/sport/{sport}/scheduled-events/{date_str}")
    if direct and isinstance(direct.get("events"), list):
        events.extend(direct["events"])

    if not events:
        # fallback theo giải đấu
        tours = get_json(
            f"/api/v1/sport/{sport}/scheduled-tournaments/{date_str}/page/1"
        )
        if tours and isinstance(tours.get("tournaments"), list):
            for t in tours["tournaments"][:20]:
                uid = (t.get("uniqueTournament") or {}).get("id")
                if not uid:
                    continue
                d = get_json(
                    f"/api/v1/unique-tournament/{uid}/scheduled-events/{date_str}"
                )
                if d and isinstance(d.get("events"), list):
                    events.extend(d["events"])
                time.sleep(0.2)

    # bỏ trùng event id
    seen = set()
    unique = []
    for ev in events:
        eid = ev.get("id")
        if eid and eid not in seen:
            seen.add(eid)
            unique.append(ev)
    return unique


def fetch_live_events(sport):
    d = get_json(f"/api/v1/sport/{sport}/events/live")
    if d and isinstance(d.get("events"), list):
        return d["events"]
    return []


def fetch_odds(event_id):
    d = get_json(f"/api/v1/event/{event_id}/odds/1/all")
    if not d:
        return []
    markets = d.get("markets")
    return markets if isinstance(markets, list) else []


def fetch_form(event_id):
    return get_json(f"/api/v1/event/{event_id}/pregame-form") or {}


def fetch_lineups(event_id):
    return get_json(f"/api/v1/event/{event_id}/lineups") or {}


def choice_price(choice):
    try:
        frac = choice.get("fractionalValue") or ""
        if "/" in str(frac):
            a, b = str(frac).split("/")
            return float(a) / float(b) + 1.0
        val = choice.get("decimalValue") or choice.get("odds") or 0
        return float(val)
    except Exception:
        return 0.0


def extract_market_odds(markets, keywords, period_keywords=None):
    """Trả về dict tên kèo -> odds cho market khớp."""
    for m in markets:
        name = (m.get("name") or "").lower()
        period = (m.get("period") or "").lower()

        if keywords and not any(k in name for k in keywords):
            continue
        if period_keywords and not any(p in period for p in period_keywords):
            continue

        choices = m.get("choices") or []
        out = {}
        for c in choices:
            cn = (c.get("name") or "").lower()
            price = choice_price(c)
            if not price:
                continue

            if "1" == cn.strip() or "home" in cn:
                out["home"] = price
            elif cn.strip() == "x" or "draw" in cn:
                out["draw"] = price
            elif "2" == cn.strip() or "away" in cn:
                out["away"] = price
            elif "over" in cn:
                out["over"] = price
            elif "under" in cn:
                out["under"] = price

        if len(out) >= 2:
            return out
    return {}


def devig(odds_list):
    inv = [1.0 / o for o in odds_list if o and o > 1]
    s = sum(inv)
    if s <= 0:
        return [0.0] * len(odds_list)
    return [x / s for x in inv]


def kelly(p, odds):
    b = odds - 1.0
    if b <= 0:
        return 0.0
    return max(0.0, (p * b - (1 - p)) / b) * KELLY_FRAC


def evaluate_pick(model_probs, odds_map, match_name, market_name, period="FT"):
    keys = [k for k in model_probs if odds_map.get(k)]
    if len(keys) < 2:
        return []

    implied_list = devig([odds_map[k] for k in keys])
    implied = dict(zip(keys, implied_list))

    picks = []
    for k in keys:
        odd = odds_map[k]
        p = model_probs[k]

        if not (MIN_ODDS <= odd <= MAX_ODDS):
            continue
        if p < MIN_PROB:
            continue
        ev = p * odd - 1.0
        if ev < MIN_EV:
            continue

        picks.append({
            "match": match_name,
            "market": market_name,
            "period": period,
            "outcome": k,
            "odds": round(odd, 2),
            "model_prob": round(p, 4),
            "implied_prob": round(implied[k], 4),
            "ev": round(ev, 4),
            "stake": round(kelly(p, odd), 4),
        })
    return picks


def poisson_1x2(home_lam, away_lam):
    max_g = 8
    ph = [
        math.exp(-home_lam) * home_lam ** k / math.factorial(k)
        for k in range(max_g + 1)
    ]
    pa = [
        math.exp(-away_lam) * away_lam ** k / math.factorial(k)
        for k in range(max_g + 1)
    ]
    p_home = p_draw = p_away = 0.0
    for i in range(max_g + 1):
        for j in range(max_g + 1):
            p = ph[i] * pa[j]
            if i > j:
                p_home += p
            elif i == j:
                p_draw += p
            else:
                p_away += p
    return p_home, p_draw, p_away


def poisson_over(total_lam, line):
    p_under = sum(
        math.exp(-total_lam) * total_lam ** k / math.factorial(k)
        for k in range(int(line) + 1)
    )
    p_under = min(max(p_under, 0.0), 1.0)
    return 1.0 - p_under, p_under


def norm_cdf(x, mu, sigma):
    if sigma <= 0:
        return 1.0 if x >= mu else 0.0
    return 0.5 * (1.0 + math.erf((x - mu) / (sigma * math.sqrt(2.0))))


def team_form_values(form, team_id):
    entry = form.get(str(team_id)) or form.get(team_id) or {}
    ppg = float(entry.get("pointsPerGame") or 1.2)
    gf = float(entry.get("goalsFor") or entry.get("scored") or 1.2)
    ga = float(entry.get("goalsAgainst") or entry.get("conceded") or 1.2)
    return ppg, gf, ga


def analyze_football_ft(ev, markets):
    eid = ev.get("id")
    home = ev.get("homeTeam") or {}
    away = ev.get("awayTeam") or {}
    hn = home.get("name", "Home")
    an = away.get("name", "Away")
    match = f"{hn} vs {an}"

    form = fetch_form(eid)
    lineups = fetch_lineups(eid)

    h_ppg, h_gf, h_ga = team_form_values(form, home.get("id"))
    a_ppg, a_gf, a_ga = team_form_values(form, away.get("id"))

    h_xi = len((lineups.get("home") or {}).get("players") or [])
    a_xi = len((lineups.get("away") or {}).get("players") or [])
    if h_xi == 0:
        h_gf *= 0.92
    if a_xi == 0:
        a_gf *= 0.92

    hl = max(0.35, min(3.2, 0.55 * h_gf + 0.45 * a_ga + 0.15 + 0.02 * (h_ppg - a_ppg)))
    al = max(0.30, min(3.0, 0.55 * a_gf + 0.45 * h_ga + 0.02 * (a_ppg - h_ppg)))

    alerts = []

    # 1X2 FT
    odds_1x2 = extract_market_odds(markets, ["1x2", "match winner", "full time"])
    if odds_1x2:
        ph, pd, pa = poisson_1x2(hl, al)
        alerts += evaluate_pick(
            {"home": ph, "draw": pd, "away": pa},
            odds_1x2,
            match,
            "1X2",
            "FT",
        )

    # O/U 2.5
    odds_ou = extract_market_odds(markets, ["over/under", "total"])
    if odds_ou and "over" in odds_ou and "under" in odds_ou:
        po, pu = poisson_over(hl + al, 2.5)
        alerts += evaluate_pick(
            {"over": po, "under": pu},
            odds_ou,
            match,
            "OU 2.5",
            "FT",
        )

    # Asian Handicap (HDC)
    odds_ah = extract_market_odds(markets, ["handicap", "asian"])
    if odds_ah and "home" in odds_ah and "away" in odds_ah:
        ph, pd, pa = poisson_1x2(hl, al)
        alerts += evaluate_pick(
            {"home": ph, "away": pd + pa},
            odds_ah,
            match,
            "AH",
            "FT",
        )

    # Corners
    odds_cor = extract_market_odds(markets, ["corner"])
    if odds_cor and "over" in odds_cor and "under" in odds_cor:
        # xấp xỉ 9.5 góc
        pc_over, pc_under = poisson_over(9.5, 9.5)
        alerts += evaluate_pick(
            {"over": pc_over, "under": pc_under},
            odds_cor,
            match,
            "Corners 9.5",
            "FT",
        )

    return alerts


def analyze_football_live(ev, markets):
    eid = ev.get("id")
    home = ev.get("homeTeam") or {}
    away = ev.get("awayTeam") or {}
    hn = home.get("name", "Home")
    an = away.get("name", "Away")
    match = f"{hn} vs {an} [LIVE]"

    form = fetch_form(eid)
    h_ppg, h_gf, h_ga = team_form_values(form, home.get("id"))
    a_ppg, a_gf, a_ga = team_form_values(form, away.get("id"))

    hl = max(0.15, (0.55 * h_gf + 0.45 * a_ga) * 0.55)
    al = max(0.12, (0.55 * a_gf + 0.45 * h_ga) * 0.55)

    alerts = []

    for line in (0.5, 0.75):
        for period_kw in (["1st half"], ["2nd half"]):
            odds_ou = extract_market_odds(
                markets,
                [f"{line}", "over/under"],
                period_keywords=period_kw,
            )
            if odds_ou and "over" in odds_ou and "under" in odds_ou:
                po, pu = poisson_over(hl + al, line)
                alerts += evaluate_pick(
                    {"over": po, "under": pu},
                    odds_ou,
                    match,
                    f"OU {line}",
                    period_kw[0].title(),
                )

    return alerts


def team_recent_avg(team_id):
    d = get_json(f"/api/v1/team/{team_id}/events/last/0")
    evs = (d or {}).get("events") or []
    evs = evs[:10]
    if not evs:
        return 80.0, 80.0
    pf = 0.0
    pa = 0.0
    for e in evs:
        hs = ((e.get("homeScore") or {}).get("current") or 0)
        as_ = ((e.get("awayScore") or {}).get("current") or 0)
        if (e.get("homeTeam") or {}).get("id") == team_id:
            pf += hs
            pa += as_
        else:
            pf += as_
            pa += hs
    n = max(1, len(evs))
    return pf / n, pa / n


def analyze_basketball(ev, markets):
    eid = ev.get("id")
    home = ev.get("homeTeam") or {}
    away = ev.get("awayTeam") or {}
    hn = home.get("name", "Home")
    an = away.get("name", "Away")
    match = f"{hn} vs {an}"

    h_pf, h_pa = team_recent_avg(home.get("id"))
    a_pf, a_pa = team_recent_avg(away.get("id"))

    total_mean = (h_pf + a_pf) / 2.0
    total_std = 12.0

    alerts = []

    # OU FT
    odds_ou = extract_market_odds(markets, ["over/under", "total"])
    if odds_ou and "over" in odds_ou and "under" in odds_ou:
        line = total_mean
        po = 1.0 - norm_cdf(line, total_mean, total_std)
        pu = 1.0 - po
        alerts += evaluate_pick(
            {"over": po, "under": pu},
            odds_ou,
            match,
            "OU FT",
            "FT",
        )

    # Handicap FT
    odds_hc = extract_market_odds(markets, ["handicap"])
    if odds_hc and "home" in odds_hc and "away" in odds_hc:
        diff_mean = (h_pf - h_pa) - (a_pf - a_pa)
        ph = norm_cdf(0.0, diff_mean, 11.0)
        alerts += evaluate_pick(
            {"home": ph, "away": 1.0 - ph},
            odds_hc,
            match,
            "HC FT",
            "FT",
        )

    # Quarter OU
    for q, q_kw in (
        ("Q1", ["1st quarter", "q1"]),
        ("Q2", ["2nd quarter", "q2"]),
        ("Q3", ["3rd quarter", "q3"]),
        ("Q4", ["4th quarter", "q4"]),
    ):
        odds_q = extract_market_odds(
            markets,
            ["over/under", "total"],
            period_keywords=q_kw,
        )
        if odds_q and "over" in odds_q and "under" in odds_q:
            q_mean = total_mean / 4.0
            po = 1.0 - norm_cdf(q_mean, q_mean, 6.0)
            alerts += evaluate_pick(
                {"over": po, "under": 1.0 - po},
                odds_q,
                match,
                f"OU {q}",
                q,
            )

    # Player points props nếu có market
    for m in markets:
        mname = (m.get("name") or "").lower()
        if "player" in mname and ("point" in mname or "pts" in mname):
            for c in (m.get("choices") or []):
                player = c.get("name") or ""
                price = choice_price(c)
                if not player or not price:
                    continue
                p = 0.55
                alerts += evaluate_pick(
                    {"over": p, "under": 1.0 - p},
                    {"over": price, "under": price},
                    match,
                    f"Player PTS {player}",
                    "FT",
                )
                break

    return alerts


def run():
    date_str = os.environ.get("SCAN_DATE") or (
        datetime.now(timezone.utc) + timedelta(hours=7)
    ).strftime("%Y-%m-%d")

    all_alerts = []
    scanned_fb = 0
    scanned_bb = 0
    api_errors = 0

    # 1. Bóng đá FT
    fb_events = fetch_events("football", date_str)
    if not fb_events:
        api_errors += 1
    for ev in fb_events[:40]:
        eid = ev.get("id")
        if not eid:
            continue
        scanned_fb += 1
        markets = fetch_odds(eid)
        if markets:
            all_alerts += analyze_football_ft(ev, markets)
        time.sleep(0.25)

    # 2. Bóng đá rung
    live_fb = fetch_live_events("football")
    for ev in live_fb[:25]:
        eid = ev.get("id")
        if not eid:
            continue
        scanned_fb += 1
        markets = fetch_odds(eid)
        if markets:
            all_alerts += analyze_football_live(ev, markets)
        time.sleep(0.25)

    # 3. Bóng rổ
    bb_events = fetch_events("basketball", date_str)
    if not bb_events:
        api_errors += 1
    for ev in bb_events[:30]:
        eid = ev.get("id")
        if not eid:
            continue
        scanned_bb += 1
        markets = fetch_odds(eid)
        if markets:
            all_alerts += analyze_basketball(ev, markets)
        time.sleep(0.25)

    if not all_alerts:
        send_tg(
            f"[BetBot] {date_str}: đã quét {scanned_fb} trận bóng đá, "
            f"{scanned_bb} trận bóng rổ, lỗi API: {api_errors}. "
            f"Không có kèo nào đạt odds≥{MIN_ODDS}, EV≥{MIN_EV:.0%}."
        )
        return

    lines = [
        f"[BetBot] {date_str} — {len(all_alerts)} kèo "
        f"(quét {scanned_fb} bóng đá / {scanned_bb} bóng rổ):"
    ]
    for a in sorted(all_alerts, key=lambda x: -x["ev"])[:20]:
        lines.append(
            f"{a['match']} | {a['period']} {a['market']} {a['outcome']} @ {a['odds']:.2f} "
            f"| p={a['model_prob']:.1%} (imp {a['implied_prob']:.1%}) "
            f"| EV={a['ev']:+.1%} | stake={a['stake']:.1%}"
        )
    send_tg("\n".join(lines))


if __name__ == "__main__":
    run()
