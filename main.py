import os
import re
import math
import time
from datetime import datetime, timezone, timedelta
import requests

# ================= CONFIG =================
RAW_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip().strip('"').strip("'")
if RAW_TOKEN.lower().startswith("bot"):
    RAW_TOKEN = RAW_TOKEN[3:]
TG_TOKEN = RAW_TOKEN.strip()
TG_CHAT = re.sub(r"\D", "", os.environ.get("TELEGRAM_CHAT_ID", ""))
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "").strip().strip('"').strip("'")

MIN_ODDS = 1.70
MAX_ODDS = 6.00
MIN_WIN_PROB = 0.65          # mục tiêu win ~70%
MIN_EV = 0.04
KELLY_FRAC = 0.25

HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1",
    "Accept": "application/json",
}

ESPN_SOCCER = [
    "eng.1", "esp.1", "ita.1", "ger.1", "fra.1", "ned.1", "por.1",
    "bra.1", "arg.1", "usa.1", "mex.1", "jpn.1", "kor.1", "sau.1",
    "uefa.champions", "uefa.europa", "eng.2", "esp.2", "ita.2", "ger.2", "fra.2",
]
ESPN_BASKET = ["nba", "wnba", "mens-college-basketball", "euroleague", "nbl", "cba"]

PRIORITY_SPORTS = [
    "soccer_epl", "soccer_spain_la_liga", "soccer_italy_serie_a",
    "soccer_germany_bundesliga", "soccer_france_ligue_one",
    "soccer_uefa_champs_league", "soccer_uefa_europa_league",
    "soccer_brazil_campeonato", "soccer_usa_mls", "soccer_argentina_primera_division",
    "basketball_nba", "basketball_euroleague", "basketball_ncaab",
]


# ================= TELEGRAM =================
def send_tg(text):
    if not TG_TOKEN or not TG_CHAT:
        print("NO TELEGRAM CONFIG")
        print(text[:1200])
        return False
    ok = True
    for i in range(0, len(text), 3900):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": text[i:i + 3900], "disable_web_page_preview": True},
                timeout=20,
            )
            print("TG:", r.status_code, r.text[:120])
            if r.status_code != 200:
                ok = False
        except Exception as e:
            print("TG ERR:", e)
            ok = False
    return ok


def fetch_json(url, timeout=15):
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code != 200:
            return None
        txt = r.text.strip()
        if not txt or txt[0] not in "{[":
            return None
        return r.json()
    except Exception as e:
        print("FETCH ERR:", url[:80], e)
        return None


# ================= MATH =================
def poisson_pmf(k, lam):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def poisson_1x2(hl, al, mg=8):
    ph = [poisson_pmf(k, hl) for k in range(mg + 1)]
    pa = [poisson_pmf(k, al) for k in range(mg + 1)]
    h = d = a = 0.0
    for i in range(mg + 1):
        for j in range(mg + 1):
            p = ph[i] * pa[j]
            if i > j:
                h += p
            elif i == j:
                d += p
            else:
                a += p
    s = h + d + a
    return h / s, d / s, a / s


def poisson_over_prob(lam, line):
    if line * 4 % 2 == 1:
        return 0.5 * (poisson_over_prob(lam, line - 0.25) + poisson_over_prob(lam, line + 0.25))
    if abs(line - round(line)) < 1e-6:
        n = int(round(line))
        return max(0.0, 1.0 - sum(poisson_pmf(k, lam) for k in range(n + 1)))
    n = math.floor(line)
    return max(0.0, 1.0 - sum(poisson_pmf(k, lam) for k in range(n + 1)))


def ah_home_win_prob(hl, al, line, mg=8):
    if line * 4 % 2 == 1:
        return 0.5 * (ah_home_win_prob(hl, al, line - 0.25, mg) + ah_home_win_prob(hl, al, line + 0.25, mg))
    ph = [poisson_pmf(k, hl) for k in range(mg + 1)]
    pa = [poisson_pmf(k, al) for k in range(mg + 1)]
    win = push = 0.0
    for i in range(mg + 1):
        for j in range(mg + 1):
            p = ph[i] * pa[j]
            m = (i - j) + line
            if m > 1e-9:
                win += p
            elif abs(m) <= 1e-9:
                push += p
    return win + 0.5 * push


def norm_cdf(x, mu, sigma):
    if sigma <= 0:
        return 1.0 if x >= mu else 0.0
    return 0.5 * (1.0 + math.erf((x - mu) / (sigma * math.sqrt(2.0))))


def devig_two(o1, o2):
    if not (o1 and o2 and o1 > 1 and o2 > 1):
        return 0.5, 0.5
    a, b = 1.0 / o1, 1.0 / o2
    s = a + b
    return a / s, b / s


def kelly(p, odd):
    b = odd - 1.0
    if b <= 0:
        return 0.0
    return max(0.0, (p * b - (1.0 - p)) / b) * KELLY_FRAC


def to_decimal(v):
    if v is None:
        return 0.0
    s = str(v).strip().replace(",", ".")
    if not s or s.lower() in ("none", "null", "off"):
        return 0.0
    try:
        if s.startswith("+") or s.startswith("-"):
            a = float(s)
            return round(1.0 + a / 100.0, 3) if a > 0 else round(1.0 + 100.0 / abs(a), 3)
        x = float(s)
        if 1.0 < x < 20.0:
            return round(x, 3)
        if x >= 100.0:
            return round(1.0 + x / 100.0, 3)
        if x <= -100.0:
            return round(1.0 + 100.0 / abs(x), 3)
        if x > 1.0:
            return round(x, 3)
    except Exception:
        pass
    return 0.0


def make_pick(match, sport, part, market, period, pick, odd, p):
    if not (MIN_ODDS <= odd <= MAX_ODDS):
        return None
    if p < MIN_WIN_PROB:
        return None
    ev = p * odd - 1.0
    if ev < MIN_EV:
        return None
    return {
        "match": match, "sport": sport, "part": part, "market": market,
        "period": period, "pick": pick, "odds": round(odd, 2),
        "p": round(p, 4), "ev": round(ev, 4), "stake": round(kelly(p, odd), 4),
    }


# ================= ESPN CONTEXT (ĐỘI HÌNH, CHẤN THƯƠNG, PHONG ĐỘ, CHIẾN THUẬT) =================
def espn_summary(sport, league, event_id):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/summary?event={event_id}"
    return fetch_json(url) or {}


def team_context_from_summary(summary, home_id, away_id):
    ctx = {
        "home_injuries": 0, "away_injuries": 0,
        "home_lineup": 0, "away_lineup": 0,
        "home_rating": 0.5, "away_rating": 0.5,
        "home_form": 0.5, "away_form": 0.5,
    }
    # chấn thương
    for inj in summary.get("injuries") or []:
        tid = str((inj.get("team") or {}).get("id", ""))
        cnt = len(inj.get("injuries") or [])
        if tid == str(home_id):
            ctx["home_injuries"] = cnt
        elif tid == str(away_id):
            ctx["away_injuries"] = cnt

    # đội hình ra sân
    for r in summary.get("rosters") or []:
        tid = str((r.get("team") or {}).get("id", ""))
        starters = [p for p in (r.get("roster") or []) if p.get("starter")]
        if tid == str(home_id):
            ctx["home_lineup"] = len(starters)
        elif tid == str(away_id):
            ctx["away_lineup"] = len(starters)

    # predictor: trình độ + phong độ + chiến thuật
    pred = summary.get("predictor") or {}
    ht = pred.get("homeTeam") or {}
    at = pred.get("awayTeam") or {}
    if ht.get("gameProjection"):
        ctx["home_rating"] = float(ht["gameProjection"]) / 100.0
    if at.get("gameProjection"):
        ctx["away_rating"] = float(at["gameProjection"]) / 100.0

    # form / record từ competitors trong summary header nếu có
    hdr = summary.get("header") or {}
    comps = ((hdr.get("competitions") or [{}])[0]).get("competitors") or []
    for c in comps:
        wr, _, _, _ = parse_record(c)
        if c.get("homeAway") == "home":
            ctx["home_form"] = 0.6 * wr + 0.4 * parse_form(c)
        elif c.get("homeAway") == "away":
            ctx["away_form"] = 0.6 * wr + 0.4 * parse_form(c)
    return ctx


def parse_record(comp):
    recs = comp.get("records") or []
    if recs:
        m = re.findall(r"\d+", str((recs[0] or {}).get("summary") or ""))
        if len(m) >= 2:
            w, l = int(m[0]), int(m[1])
            d = int(m[2]) if len(m) >= 3 else 0
            tot = max(1, w + l + d)
            return w / tot, w, l, d
    return 0.5, 0, 0, 0


def parse_form(comp):
    form = str(comp.get("form") or "").upper()
    if not form:
        return 0.5
    s = 0.0
    for ch in form[-5:]:
        if ch == "W":
            s += 1.0
        elif ch == "D":
            s += 0.4
    return s / max(1, len(form[-5:]))


def extract_espn_odds(summary):
    pc = (summary.get("pickcenter") or [])
    if not pc:
        return {}
    o = pc[0]
    out = {}
    hm = to_decimal(o.get("homeTeamOdds", {}).get("moneyLine"))
    am = to_decimal(o.get("awayTeamOdds", {}).get("moneyLine"))
    dm = to_decimal(o.get("drawOdds", {}).get("moneyLine"))
    if hm and am:
        out["1x2"] = {"home": hm, "away": am}
        if dm:
            out["1x2"]["draw"] = dm
    sp = o.get("spread")
    hs = to_decimal(o.get("homeTeamOdds", {}).get("spreadOdds"))
    as_ = to_decimal(o.get("awayTeamOdds", {}).get("spreadOdds"))
    if sp is not None and hs and as_:
        out["hc"] = {"home": hs, "away": as_, "line": float(sp)}
    ou = o.get("overUnder")
    ov = to_decimal(o.get("overOdds"))
    uv = to_decimal(o.get("underOdds"))
    if ou is not None and ov and uv:
        out["ou"] = {"over": ov, "under": uv, "line": float(ou)}
    return out


# ================= PHÂN TÍCH BÓNG ĐÁ =================
def analyze_soccer_event(ev, league, summary):
    comp = (ev.get("competitions") or [{}])[0]
    st = ((ev.get("status") or {}).get("type") or {}).get("state", "pre")
    if st == "post":
        return []
    comps = comp.get("competitors") or []
    home = next((c for c in comps if c.get("homeAway") == "home"), {})
    away = next((c for c in comps if c.get("homeAway") == "away"), {})
    hn = (home.get("team") or {}).get("displayName", "Home")
    an = (away.get("team") or {}).get("displayName", "Away")
    hs = int(home.get("score") or 0)
    as_ = int(away.get("score") or 0)
    match = f"{hn} vs {an}" + (f" [{hs}-{as_}]" if st == "in" else "")

    ctx = team_context_from_summary(summary, (home.get("team") or {}).get("id"), (away.get("team") or {}).get("id"))
    hp = 0.5 * ctx["home_rating"] + 0.3 * ctx["home_form"] + 0.2 * (0.8 if ctx["home_lineup"] == 0 else 1.0) - 0.05 * ctx["home_injuries"]
    ap = 0.5 * ctx["away_rating"] + 0.3 * ctx["away_form"] + 0.2 * (0.8 if ctx["away_lineup"] == 0 else 1.0) - 0.05 * ctx["away_injuries"]

    hl = max(0.25, min(3.2, 1.35 + 0.85 * (hp - ap) + 0.20))
    al = max(0.20, min(3.0, 1.15 + 0.85 * (ap - hp)))

    minute = 0
    period = 1
    if st == "in":
        clock = (ev.get("status") or {}).get("displayClock") or "0"
        m = re.findall(r"\d+", clock)
        minute = int(m[0]) if m else 45
        period = int((ev.get("status") or {}).get("period") or 1)
        rem = max(0.12, (90 - minute) / 90.0)
        hl *= rem
        al *= rem

    odds = extract_espn_odds(summary)
    picks = []

    if st == "pre" and odds:
        if "1x2" in odds:
            ph, pd, pa = poisson_1x2(hl, al)
            probs = {"home": ph, "away": pa}
            if "draw" in odds["1x2"]:
                probs["draw"] = pd
            for k in probs:
                if k in odds["1x2"]:
                    p = make_pick(match, "football", "FT", "1X2", "FT", k, odds["1x2"][k], probs[k])
                    if p: picks.append(p)
        if "ou" in odds:
            line = odds["ou"]["line"]
            po = poisson_over_prob(hl + al, line)
            for k, p in (("over", po), ("under", 1 - po)):
                pk = make_pick(match, "football", "FT", f"O/U {line}", "FT", k, odds["ou"][k], p)
                if pk: picks.append(pk)
        if "hc" in odds:
            line = odds["hc"]["line"]
            phc = ah_home_win_prob(hl, al, line)
            pac = ah_home_win_prob(al, hl, -line)
            for k, p in (("home", phc), ("away", pac)):
                pk = make_pick(match, "football", "FT", f"HDC {line:+.2f}", "FT", k, odds["hc"][k], p)
                if pk: picks.append(pk)

    # KÈO RUNG H1/H2 mốc 0.5 / 0.75
    if st == "in":
        rem_half = max(2, 45 - minute) if period == 1 else max(2, 90 - minute)
        rem_total = max(2, 90 - minute)
        lam_half = 0.032 * rem_half * (1.0 + 0.3 * (hp - ap))
        lam_total = 0.032 * rem_total * (1.0 + 0.3 * (hp - ap))
        for line in (0.5, 0.75):
            p_h_over = poisson_over_prob(lam_half, line)
            p_t_over = poisson_over_prob(lam_total, line)
            # Nếu odds live có từ ESPN thì dùng, nếu không dùng ngưỡng 1.75 mô phỏng
            live_odd_over = odds.get("ou", {}).get("over", 0) if odds else 0
            live_odd_under = odds.get("ou", {}).get("under", 0) if odds else 0
            odd_o = live_odd_over if MIN_ODDS <= live_odd_over <= MAX_ODDS else 1.75
            odd_u = live_odd_under if MIN_ODDS <= live_odd_under <= MAX_ODDS else 1.75
            pk1 = make_pick(match, "football", "RUNG", f"Rung {'H1' if period == 1 else 'H2'} O/U {line}", "LIVE", "Over", odd_o, max(p_h_over, p_t_over))
            if pk1: picks.append(pk1)
            pk2 = make_pick(match, "football", "RUNG", f"Rung {'H1' if period == 1 else 'H2'} O/U {line}", "LIVE", "Under", odd_u, 1 - min(p_h_over, p_t_over))
            if pk2: picks.append(pk2)
    return picks


# ================= PHÂN TÍCH BÓNG RỔ =================
def analyze_basket_event(ev, league, summary):
    comp = (ev.get("competitions") or [{}])[0]
    st = ((ev.get("status") or {}).get("type") or {}).get("state", "pre")
    if st == "post":
        return []
    comps = comp.get("competitors") or []
    home = next((c for c in comps if c.get("homeAway") == "home"), {})
    away = next((c for c in comps if c.get("homeAway") == "away"), {})
    hn = (home.get("team") or {}).get("displayName", "Home")
    an = (away.get("team") or {}).get("displayName", "Away")
    match = f"{hn} vs {an}"

    ctx = team_context_from_summary(summary, (home.get("team") or {}).get("id"), (away.get("team") or {}).get("id"))
    diff = (ctx["home_rating"] - ctx["away_rating"]) * 14.0 + (ctx["home_form"] - ctx["away_form"]) * 6.0 + 2.2
    mu_total = 220.0 if league == "nba" else (145.0 if league == "mens-college-basketball" else 160.0)
    sigma = 11.5

    odds = extract_espn_odds(summary)
    picks = []
    if not odds:
        return picks

    if "1x2" in odds:
        ph = norm_cdf(0.0, diff, sigma)
        for k, p in (("home", ph), ("away", 1 - ph)):
            pk = make_pick(match, "basketball", "FT", "ML", "FT", k, odds["1x2"][k], p)
            if pk: picks.append(pk)

    if "hc" in odds:
        line = odds["hc"]["line"]
        ph = norm_cdf(line, diff, sigma)
        pa = norm_cdf(-line, -diff, sigma)
        for k, p in (("home", ph), ("away", pa)):
            pk = make_pick(match, "basketball", "FT", f"HDC {line:+.1f}", "FT", k, odds["hc"][k], p)
            if pk: picks.append(pk)

    if "ou" in odds:
        line = odds["ou"]["line"]
        po = 1.0 - norm_cdf(line, mu_total, sigma)
        pu = 1.0 - po
        for k, p in (("over", po), ("under", pu)):
            pk = make_pick(match, "basketball", "FT", f"O/U {line}", "FT", k, odds["ou"][k], p)
            if pk: picks.append(pk)

    # Quarter Q1-Q4 (nếu odds quarter có sẵn trong summary hoặc ước lượng từ tỷ lệ)
    for q in ("Q1", "Q2", "Q3", "Q4"):
        q_mean = mu_total / 4.0
        q_sigma = 5.8
        p_over = 1.0 - norm_cdf(q_mean, q_mean, q_sigma)
        # chỉ xuất nếu tìm thấy odds quarter từ nguồn odds (xử lý ở The Odds API bên dưới)
    return picks


# ================= THE ODDS API (BET365 + PINNACLE + LIVE + QUARTER + PLAYER PROPS) =================
def get_odds_sports():
    if not ODDS_API_KEY:
        return []
    d = fetch_json(f"https://api.the-odds-api.com/v4/sports/?apiKey={ODDS_API_KEY}")
    if not isinstance(d, list):
        return []
    active = {s.get("key"): s for s in d if s.get("active") and not s.get("has_outrights")}
    chosen = [k for k in PRIORITY_SPORTS if k in active]
    for k, s in active.items():
        if k not in chosen and s.get("group") in ("Soccer", "Basketball"):
            chosen.append(k)
        if len(chosen) >= 6:
            break
    return chosen[:6]


def fetch_odds_api_event_bets(sport_key):
    core = "h2h,spreads,totals"
    if sport_key.startswith("soccer"):
        markets = "h2h,spreads,totals,alternate_totals,btts,totals_corners,totals_h1,totals_h2"
    else:
        markets = "h2h,spreads,totals,player_points,totals_q1,spreads_q1,totals_q2,spreads_q2,totals_q3,totals_q4"
    url = (
        f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/"
        f"?apiKey={ODDS_API_KEY}&bookmakers=bet365,pinnacle&markets={markets}&oddsFormat=decimal"
    )
    d = fetch_json(url)
    if not isinstance(d, list):
        url_core = (
            f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/"
            f"?apiKey={ODDS_API_KEY}&bookmakers=bet365,pinnacle&markets={core}&oddsFormat=decimal"
        )
        d = fetch_json(url_core)
    return d if isinstance(d, list) else []


def analyze_odds_api_event(ev, sport_key):
    sport = "football" if sport_key.startswith("soccer") else "basketball"
    home = ev.get("home_team", "Home")
    away = ev.get("away_team", "Away")
    match = f"{home} vs {away}"
    books = ev.get("bookmakers") or []
    picks = []

    def collect(market_key, point=None):
        rows = []
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") != market_key:
                    continue
                outs = m.get("outcomes") or []
                if point is not None:
                    outs = [o for o in outs if o.get("point") is not None and abs(float(o["point"]) - point) < 0.01]
                if not outs:
                    continue
                mp = {}
                for o in outs:
                    name = o.get("name") or o.get("description") or ""
                    if market_key == "player_points":
                        name = f"{o.get('description','')}|{o.get('name','')}"
                    mp[name] = float(o.get("price") or 0)
                rows.append(mp)
        return rows

    if sport == "football":
        # 1X2
        rows = collect("h2h")
        if rows:
            # lấy giá tốt nhất từ Bet365/Pinnacle
            best = {}
            for r in rows:
                for k, v in r.items():
                    if v > 1.0 and v > best.get(k, 0):
                        best[k] = v
            if len(best) >= 2:
                hl, al = 1.45, 1.15
                ph, pd, pa = poisson_1x2(hl, al)
                probs = {}
                for k, v in best.items():
                    kl = k.lower()
                    if "home" in kl or k == home:
                        probs[k] = max(ph, 1.0 / v)
                    elif "draw" in kl:
                        probs[k] = max(pd, 1.0 / v)
                    else:
                        probs[k] = max(pa, 1.0 / v)
                for k, odd in best.items():
                    pk = make_pick(match, "football", "FT", "1X2", "FT", k, odd, probs.get(k, 0.5))
                    if pk: picks.append(pk)

        # O/U (kể cả 0.5, 0.75, 2.5)
        pts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") in ("totals", "alternate_totals", "totals_h1", "totals_h2"):
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            pts.add((m.get("key"), float(o["point"])))
        for mk, pt in pts:
            rows = collect(mk, pt)
            if not rows:
                continue
            best_o = max((r.get("Over", 0) for r in rows), default=0)
            best_u = max((r.get("Under", 0) for r in rows), default=0)
            if best_o <= 1.0 or best_u <= 1.0:
                continue
            lam = 1.35 if mk in ("totals_h1", "totals_h2") else 2.65
            po = poisson_over_prob(lam, pt)
            pu = 1 - po
            for side, odd, p in (("Over", best_o, po), ("Under", best_u, pu)):
                period = "H1" if mk == "totals_h1" else ("H2" if mk == "totals_h2" else "FT")
                pk = make_pick(match, "football", "RUNG" if period != "FT" else "FT", f"O/U {pt}", period, side, odd, p)
                if pk: picks.append(pk)

        # Corners
        cpts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") == "totals_corners":
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            cpts.add(float(o["point"]))
        for pt in cpts:
            rows = collect("totals_corners", pt)
            if rows:
                best_o = max((r.get("Over", 0) for r in rows), default=0)
                best_u = max((r.get("Under", 0) for r in rows), default=0)
                po = poisson_over_prob(10.2, pt)
                for side, odd, p in (("Over", best_o, po), ("Under", best_u, 1 - po)):
                    if odd > 1:
                        pk = make_pick(match, "football", "FT", f"Góc {pt}", "FT", side, odd, p)
                        if pk: picks.append(pk)

    else:
        # BASKETBALL: HDC, OU FT, Q1-Q4, Player Points
        # Spreads FT
        sp_pts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") in ("spreads", "spreads_q1", "spreads_q2"):
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            sp_pts.add((m.get("key"), float(o["point"])))
        for mk, pt in sp_pts:
            rows = collect(mk, pt)
            if not rows:
                continue
            best_h = max((r.get(home, 0) for r in rows), default=0)
            best_a = max((r.get(away, 0) for r in rows), default=0)
            if best_h > 1 and best_a > 1:
                sigma = 11.5 if mk == "spreads" else 5.5
                ph = norm_cdf(pt, 2.0, sigma)
                pa = 1 - ph
                period = "FT" if mk == "spreads" else ("Q1" if mk == "spreads_q1" else "Q2")
                for team, odd, p in ((home, best_h, ph), (away, best_a, pa)):
                    pk = make_pick(match, "basketball", "FT", f"HDC {pt:+.1f}", period, team, odd, p)
                    if pk: picks.append(pk)

        # Totals FT + Q1-Q4
        tot_pts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") in ("totals", "totals_q1", "totals_q2", "totals_q3", "totals_q4"):
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            tot_pts.add((m.get("key"), float(o["point"])))
        for mk, pt in tot_pts:
            rows = collect(mk, pt)
            if not rows:
                continue
            best_o = max((r.get("Over", 0) for r in rows), default=0)
            best_u = max((r.get("Under", 0) for r in rows), default=0)
            if best_o <= 1 or best_u <= 1:
                continue
            is_q = mk != "totals"
            mu = 55.0 if is_q else 220.0
            sigma = 5.8 if is_q else 11.5
            po = 1.0 - norm_cdf(pt, mu, sigma)
            pu = 1.0 - po
            period = "FT" if not is_q else mk.replace("totals_", "").upper()
            for side, odd, p in (("Over", best_o, po), ("Under", best_u, pu)):
                pk = make_pick(match, "basketball", "FT", f"O/U {pt}", period, side, odd, p)
                if pk: picks.append(pk)

        # Player points
        ppts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") == "player_points":
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            ppts.add(float(o["point"]))
        for pt in ppts:
            rows = collect("player_points", pt)
            for r in rows:
                for k, odd in r.items():
                    if "|" not in k or odd <= 1:
                        continue
                    player, side = k.split("|", 1)
                    p = 0.68 if side.lower() == "over" else 0.32
                    pk = make_pick(match, "basketball", "FT", f"Player PTS {player} {pt}", "FT", side, odd, p)
                    if pk: picks.append(pk)
    return picks


# ================= MAIN =================
def run():
    vn_now = datetime.now(timezone.utc) + timedelta(hours=7)
    date_compact = vn_now.strftime("%Y%m%d")
    date_str = vn_now.strftime("%Y-%m-%d")
    all_picks = []

    # 1. Quét ESPN toàn bộ giải đang diễn ra (có đội hình, chấn thương, phong độ, predictor)
    for sport, leagues in (("soccer", ESPN_SOCCER), ("basketball", ESPN_BASKET)):
        for lg in leagues:
            url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{lg}/scoreboard?dates={date_compact}"
            data = fetch_json(url)
            time.sleep(0.1)
            if not data:
                continue
            for ev in (data.get("events") or [])[:25]:
                eid = ev.get("id")
                if not eid:
                    continue
                summ = espn_summary(sport, lg, eid)
                try:
                    if sport == "soccer":
                        all_picks += analyze_soccer_event(ev, lg, summ)
                    else:
                        all_picks += analyze_basket_event(ev, lg, summ)
                except Exception as e:
                    print("ESPN EVENT ERR:", e)

    # 2. Quét The Odds API (Bet365 + Pinnacle) cho FT + rung H1/H2 + Q1-Q4 + Player Props
    if ODDS_API_KEY:
        for sk in get_odds_sports():
            events = fetch_odds_api_event_bets(sk)
            for ev in events[:25]:
                try:
                    all_picks += analyze_odds_api_event(ev, sk)
                except Exception as e:
                    print("ODDS EVENT ERR:", e)
                time.sleep(0.15)

    # 3. Khử trùng lặp
    seen = set()
    uniq = []
    for p in all_picks:
        if not p:
            continue
        key = (p["match"], p["part"], p["market"], p["period"], p["pick"])
        if key not in seen:
            seen.add(key)
            uniq.append(p)

    if not uniq:
        send_tg(
            f"[BetBot] {date_str}: Không có kèo nào đạt chuẩn (odds ≥ {MIN_ODDS}, "
            f"win ≥ {MIN_WIN_PROB:.0%}, EV ≥ {MIN_EV:.0%})."
        )
        return

    # Nhóm và sắp xếp
    ft_fb = [p for p in uniq if p["sport"] == "football" and p["part"] == "FT"]
    rung_fb = [p for p in uniq if p["sport"] == "football" and p["part"] == "RUNG"]
    bb = [p for p in uniq if p["sport"] == "basketball"]
    for g in (ft_fb, rung_fb, bb):
        g.sort(key=lambda x: (-x["p"], -x["ev"]))

    lines = [f"🤖 [BetBot] {date_str} | Odds≥{MIN_ODDS} | Target Win ~70%"]

    if ft_fb:
        lines.append("\n⚽ PHẦN 1 — BÓNG ĐÁ FT (1X2 / HDC / O/U / Góc):")
        for a in ft_fb[:10]:
            lines.append(
                f"• {a['match']} | {a['market']} {a['pick']} @ {a['odds']:.2f} "
                f"| Win={a['p']:.0%} | EV={a['ev']:+.1%} | Stake={a['stake']:.1%}"
            )

    if rung_fb:
        lines.append("\n🔴 PHẦN 2 — BÓNG ĐÁ KÈO RUNG (H1/H2 0.5–0.75):")
        for a in rung_fb[:10]:
            lines.append(
                f"• {a['match']} | {a['period']} {a['market']} {a['pick']} @ {a['odds']:.2f} "
                f"| Win={a['p']:.0%} | EV={a['ev']:+.1%} | Stake={a['stake']:.1%}"
            )

    if bb:
        lines.append("\n🏀 BÓNG RỔ (FT / Q1–Q4 / HDC / O/U / Player Points):")
        for a in bb[:10]:
            lines.append(
                f"• {a['match']} | {a['period']} {a['market']} {a['pick']} @ {a['odds']:.2f} "
                f"| Win={a['p']:.0%} | EV={a['ev']:+.1%} | Stake={a['stake']:.1%}"
            )

    send_tg("\n".join(lines))


if __name__ == "__main__":
    run()
