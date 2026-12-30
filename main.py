import os
import math
import time
from datetime import datetime, timezone, timedelta
import requests

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Accept": "application/json",
    "Referer": "https://www.sofascore.com/",
}

MIN_ODDS = 1.80
MAX_ODDS = 6.00
MIN_EV = 0.05
MIN_PROB = 0.55
KELLY_FRAC = 0.25


def send_tg(text):
    if not TG_TOKEN or not TG_CHAT:
        print("NO TELEGRAM CONFIG:", text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT,
                "text": text[:4000],
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
    except Exception as e:
        print("TG ERROR:", e)


def get_json(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def devig(odds_list):
    inv = [1.0 / o for o in odds_list]
    s = sum(inv)
    return [x / s for x in inv] if s > 0 else [0.0] * len(odds_list)


def kelly(p, odds):
    b = odds - 1.0
    return max(0.0, (p * b - (1 - p)) / b) * KELLY_FRAC


def poisson_1x2(home_lam, away_lam):
    max_g = 8
    ph = [
        math.exp(-home_lam) * (home_lam ** k) / math.factorial(k)
        for k in range(max_g + 1)
    ]
    pa = [
        math.exp(-away_lam) * (away_lam ** k) / math.factorial(k)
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
        math.exp(-total_lam) * (total_lam ** k) / math.factorial(k)
        for k in range(int(line) + 1)
    )
    return max(0.0, 1.0 - p_under), p_under


def fetch_form(event_id):
    d = get_json(f"https://api.sofascore.com/api/v1/event/{event_id}/pregame-form")
    return d if isinstance(d, dict) else {}


def fetch_lineups(event_id):
    d = get_json(f"https://api.sofascore.com/api/v1/event/{event_id}/lineups")
    return d if isinstance(d, dict) else {}


def fetch_odds(event_id):
    d = get_json(f"https://api.sofascore.com/api/v1/event/{event_id}/odds/1/all")
    if not d:
        return []
    markets = d.get("markets", [])
    return markets if isinstance(markets, list) else []


def extract_1x2(markets):
    for m in markets:
        if (
            m.get("marketName") in ("Full time", "1X2", "Match Winner")
            or m.get("id") in (1, 2)
        ):
            choices = m.get("choices", [])
            out = {}
            for c in choices:
                name = (c.get("name") or "").lower()
                frac = c.get("fractionalValue") or c.get("odds") or ""
                try:
                    if "/" in str(frac):
                        a, b = str(frac).split("/")
                        price = float(a) / float(b) + 1.0
                    else:
                        price = float(c.get("decimalValue") or c.get("odds") or 0)
                except Exception:
                    price = 0.0
                if not price:
                    continue
                if "1" in name or "home" in name:
                    out["home"] = price
                elif "x" in name or "draw" in name:
                    out["draw"] = price
                elif "2" in name or "away" in name:
                    out["away"] = price
            if len(out) >= 2:
                return out
    return {}


def team_form_values(form_data, team_id):
    entry = form_data.get(str(team_id)) or form_data.get(team_id) or {}
    ppg = entry.get("pointsPerGame") or entry.get("ppg") or 1.2
    gf = entry.get("goalsFor") or entry.get("scored") or 1.2
    ga = entry.get("goalsAgainst") or entry.get("conceded") or 1.2
    return float(ppg), float(gf), float(ga)


def analyze_football(ev, odds):
    eid = ev.get("id")
    home = ev.get("homeTeam", {})
    away = ev.get("awayTeam", {})
    hname, aname = home.get("name", "Home"), away.get("name", "Away")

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

    home_lam = max(
        0.35,
        min(
            3.2,
            0.55 * h_gf + 0.45 * a_ga + 0.15 + 0.02 * (h_ppg - a_ppg),
        ),
    )
    away_lam = max(
        0.30,
        min(
            3.0,
            0.55 * a_gf + 0.45 * h_ga + 0.02 * (a_ppg - h_ppg),
        ),
    )

    probs = poisson_1x2(home_lam, away_lam)
    prob_map = {"home": probs[0], "draw": probs[1], "away": probs[2]}

    if not odds:
        return []
    keys = [k for k in ("home", "draw", "away") if k in odds]
    if len(keys) < 2:
        return []
    implied = dict(zip(keys, devig([odds[k] for k in keys])))
    picks = []
    for k in keys:
        odd = odds[k]
        p = prob_map[k]
        if not (MIN_ODDS <= odd <= MAX_ODDS) or p < MIN_PROB:
            continue
        ev_val = p * odd - 1.0
        if ev_val < MIN_EV:
            continue
        picks.append((ev_val, p, k, odd, implied[k]))
    return [
        (hname, aname, "1X2 FT", k, odd, p, imp, ev_val, kelly(p, odd))
        for ev_val, p, k, odd, imp in picks
    ]


def run():
    vn_now = datetime.now(timezone.utc) + timedelta(hours=7)
    date_str = os.environ.get("SCAN_DATE") or vn_now.strftime("%Y-%m-%d")
    alerts = []
    scanned = 0
    errors = 0

    for sport in ("football", "basketball"):
        url = (
            f"https://api.sofascore.com/api/v1/sport/{sport}/scheduled-events/{date_str}"
        )
        data = get_json(url)
        if not data or "events" not in data:
            errors += 1
            continue
        events = data.get("events") or []
        for ev in events[:40]:
            scanned += 1
            eid = ev.get("id")
            if not eid:
                continue
            odds_markets = fetch_odds(eid)
            odds = extract_1x2(odds_markets)
            time.sleep(0.25)
            if sport == "football":
                alerts.extend(analyze_football(ev, odds))

    if not alerts:
        send_tg(
            f"[BetBot] Đã quét {date_str}: {scanned} trận, {errors} lỗi API, "
            f"không có kèo nào đạt ngưỡng odds>{MIN_ODDS}, EV>{MIN_EV:.0%}."
        )
        return

    lines = [f"[BetBot] {date_str} — {len(alerts)} kèo đạt ngưỡng:"]
    for a in sorted(alerts, key=lambda x: -x[7])[:15]:
        hname, aname, market, pick, odd, p, imp, ev_val, stake = a
        lines.append(
            f"{hname} vs {aname} | {market} {pick} @ {odd:.2f} | "
            f"p={p:.1%} (imp {imp:.1%}) | EV={ev_val:+.1%} | stake={stake:.1%}"
        )
    send_tg("\n".join(lines))


if __name__ == "__main__":
    run()
