import os
import re
import json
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
MAX_ODDS = 5.50
MIN_PROB = 0.65
MAX_PROB = 0.85
MIN_EV = 0.04
MAX_EV = 0.25
MAX_STAKE = 0.08
KELLY_FRAC = 0.25

SENT_FILE = "sent_picks.json"
STATE_FILE = "tg_state.json"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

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
def tg_api(method, payload=None, params=None):
    if not TG_TOKEN:
        print("NO TELEGRAM TOKEN")
        return None
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    try:
        if payload is not None:
            r = requests.post(url, json=payload, timeout=20)
        else:
            r = requests.get(url, params=params or {}, timeout=20)
        if not r.ok:
            print("TG API ERR:", method, r.status_code, r.text[:200])
        return r.json() if r.text.startswith("{") else None
    except Exception as e:
        print("TG EXC:", e)
        return None


def send_message(chat_id, text, reply_markup=None):
    if not chat_id:
        return
    for i in range(0, len(text), 3900):
        payload = {
            "chat_id": chat_id,
            "text": text[i:i + 3900],
            "disable_web_page_preview": True,
        }
        if reply_markup and i == 0:
            payload["reply_markup"] = reply_markup
        tg_api("sendMessage", payload)


def answer_callback(cid, text=""):
    tg_api("answerCallbackQuery", {"callback_query_id": cid, "text": text})


def send_root_menu(chat_id):
    kb = {
        "inline_keyboard": [
            [{"text": "⚽ Bóng đá", "callback_data": "menu:football"}],
            [{"text": "🏀 Bóng rổ", "callback_data": "menu:basketball"}],
        ]
    }
    send_message(chat_id, "Chọn môn thể thao:", kb)


def send_football_menu(chat_id):
    kb = {
        "inline_keyboard": [
            [{"text": "Kèo chính", "callback_data": "fb:main"},
             {"text": "Kèo rung", "callback_data": "fb:live"}],
            [{"text": "⬅️ Quay lại", "callback_data": "menu:root"}],
        ]
    }
    send_message(chat_id, "⚽ Bóng đá — chọn loại kèo:", kb)


def send_basket_menu(chat_id):
    kb = {
        "inline_keyboard": [
            [{"text": "Kèo chính", "callback_data": "bb:main"}],
            [{"text": "⬅️ Quay lại", "callback_data": "menu:root"}],
        ]
    }
    send_message(chat_id, "🏀 Bóng rổ — chọn loại kèo:", kb)


# ================= STATE =================
def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        return json.load(open(path, "r", encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def load_offset():
    return int(load_json(STATE_FILE, {}).get("offset", 0))


def save_offset(offset):
    save_json(STATE_FILE, {"offset": offset})


def load_sent():
    return set(load_json(SENT_FILE, {}).get("keys", []))


def save_sent(keys):
    today = (datetime.now(timezone.utc) + timedelta(hours=7)).strftime("%Y-%m-%d")
    keep = [k for k in keys if k.startswith(today)]
    save_json(SENT_FILE, {"keys": sorted(keep)[-2000:]})


# ================= HTTP =================
def fetch_json(url, timeout=15):
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code != 200:
            return None
        t = r.text.strip()
        return r.json() if t and t[0] in "{[" else None
    except Exception:
        return None


def espn_summary(sport, league, event_id):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/summary?event={event_id}"
    return fetch_json(url) or {}


# ================= MATH =================
def poisson_pmf(k, lam):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def poisson_cdf(lam, n):
    return sum(poisson_pmf(k, lam) for k in range(n + 1))


def poisson_1x2(hl, al, mg=8):
    ph = [poisson_pmf(k, hl) for k in range(mg + 1)]
    pa = [poisson_pmf(k, al) for k in range(mg + 1)]
    h = d = a = 0.0
    for i in range(mg + 1):
        for j in range(mg + 1):
            p = ph[i] * pa[j]
            if i > j: h += p
            elif i == j: d += p
            else: a += p
    s = h + d + a
    return h / s, d / s, a / s


def inverse_poisson(ph, pd, pa):
    best = (1.4, 1.1, 9e9)
    for i in range(1, 24):
        hl = 0.25 + i * 0.15
        for j in range(1, 22):
            al = 0.20 + j * 0.15
            h, d, a = poisson_1x2(hl, al, 6)
            err = (h - ph) ** 2 + (d - pd) ** 2 + (a - pa) ** 2
            if err < best[2]:
                best = (hl, al, err)
    hl0, al0, _ = best
    for i in range(-3, 4):
        hl = max(0.15, hl0 + i * 0.04)
        for j in range(-3, 4):
            al = max(0.10, al0 + j * 0.04)
            h, d, a = poisson_1x2(hl, al, 6)
            err = (h - ph) ** 2 + (d - pd) ** 2 + (a - pa) ** 2
            if err < best[2]:
                best = (hl, al, err)
    return best[0], best[1]


def poisson_over_prob(lam, line):
    if abs(line * 4 % 2) == 1:
        return 0.5 * (poisson_over_prob(lam, line - 0.25) + poisson_over_prob(lam, line + 0.25))
    n = math.floor(line)
    return max(0.0, 1.0 - poisson_cdf(lam, n))


def ah_home_win_prob(hl, al, line, mg=8):
    if abs(line * 4 % 2) == 1:
        return 0.5 * (ah_home_win_prob(hl, al, line - 0.25, mg) + ah_home_win_prob(hl, al, line + 0.25, mg))
    ph = [poisson_pmf(k, hl) for k in range(mg + 1)]
    pa = [poisson_pmf(k, al) for k in range(mg + 1)]
    win = push = 0.0
    for i in range(mg + 1):
        for j in range(mg + 1):
            p = ph[i] * pa[j]
            m = (i - j) + line
            if m > 1e-9: win += p
            elif abs(m) <= 1e-9: push += p
    return win + 0.5 * push


def norm_cdf(x, mu, sigma):
    if sigma <= 0:
        return 1.0 if x >= mu else 0.0
    return 0.5 * (1.0 + math.erf((x - mu) / (sigma * math.sqrt(2.0))))


def kelly(p, odd):
    b = odd - 1.0
    if b <= 0:
        return 0.0
    return min(MAX_STAKE, max(0.0, (p * b - (1.0 - p)) / b) * KELLY_FRAC)


def blend(p_mkt, p_mod):
    if p_mkt is None:
        return p_mod
    return 0.65 * p_mkt + 0.35 * p_mod


def make_pick(match, sport, part, market, period, pick, odd, p_final):
    if not odd or not (MIN_ODDS <= odd <= MAX_ODDS):
        return None
    if p_final < MIN_PROB or p_final > MAX_PROB:
        return None
    ev = p_final * odd - 1.0
    if ev < MIN_EV or ev > MAX_EV:
        return None
    return {
        "match": match, "sport": sport, "part": part, "market": market,
        "period": period, "pick": pick, "odds": round(odd, 2),
        "p": round(p_final, 4), "ev": round(ev, 4), "stake": round(kelly(p_final, odd), 4),
    }


# ================= THE ODDS API =================
def get_odds_sports_for(group, limit=5):
    if not ODDS_API_KEY:
        return []
    d = fetch_json(f"https://api.the-odds-api.com/v4/sports/?apiKey={ODDS_API_KEY}")
    if not isinstance(d, list):
        return []
    active = {s.get("key"): s for s in d if s.get("active") and not s.get("has_outrights")}
    chosen = [k for k in PRIORITY_SPORTS if k in active and active[k].get("group") == group]
    for k, s in active.items():
        if k not in chosen and s.get("group") == group:
            chosen.append(k)
        if len(chosen) >= limit:
            break
    return chosen[:limit]


def fetch_odds(sport_key):
    if sport_key.startswith("soccer"):
        mk = "h2h,spreads,totals,alternate_totals,totals_h1,totals_h2,totals_corners"
    else:
        mk = "h2h,spreads,totals,totals_q1,totals_q2,totals_q3,totals_q4,spreads_q1,spreads_q2,player_points"
    url = (f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/"
           f"?apiKey={ODDS_API_KEY}&bookmakers=bet365,pinnacle&markets={mk}&oddsFormat=decimal")
    d = fetch_json(url)
    if not isinstance(d, list):
        url = (f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/"
               f"?apiKey={ODDS_API_KEY}&bookmakers=bet365,pinnacle&markets=h2h,spreads,totals&oddsFormat=decimal")
        d = fetch_json(url)
    return d if isinstance(d, list) else []


def market_rows(books, key, point=None):
    rows = []
    for b in books:
        for m in b.get("markets") or []:
            if m.get("key") != key:
                continue
            outs = m.get("outcomes") or []
            if point is not None:
                outs = [o for o in outs if o.get("point") is not None and abs(float(o["point"]) - point) < 0.01]
            if outs:
                rows.append({o.get("name"): float(o.get("price") or 0) for o in outs})
    return rows


def sharp_fair(rows, names):
    probs = {n: [] for n in names}
    odds = {n: [] for n in names}
    for r in rows:
        if all(n in r and r[n] > 1 for n in names):
            inv = [1.0 / r[n] for n in names]
            s = sum(inv)
            for n, v in zip(names, inv):
                probs[n].append(v / s)
                odds[n].append(r[n])
    fair, best = {}, {}
    for n in names:
        fair[n] = sum(probs[n]) / len(probs[n]) if probs[n] else None
        best[n] = max(odds[n]) if odds[n] else 0
    return fair, best


def analyze_odds_event(ev, sport_key):
    sport = "football" if sport_key.startswith("soccer") else "basketball"
    home, away = ev.get("home_team", "Home"), ev.get("away_team", "Away")
    match = f"{home} vs {away}"
    books = ev.get("bookmakers") or []
    picks = []

    if sport == "football":
        h2h = market_rows(books, "h2h")
        fair, best = sharp_fair(h2h, [home, "Draw", away])
        if fair.get(home) and fair.get("Draw") and fair.get(away):
            hl, al = inverse_poisson(fair[home], fair["Draw"], fair[away])
        else:
            hl, al = 1.40, 1.15

        # 1X2
        if fair.get(home):
            ph, pd, pa = poisson_1x2(hl, al)
            mod = {home: ph, "Draw": pd, away: pa}
            for n in (home, "Draw", away):
                p = blend(fair[n], mod[n])
                pk = make_pick(match, "football", "FT", "1X2", "FT", n, best[n], p)
                if pk: picks.append(pk)

        # O/U + H1/H2
        pts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") in ("totals", "alternate_totals", "totals_h1", "totals_h2"):
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            pts.add((m.get("key"), float(o["point"])))
        for mk, pt in pts:
            rows = market_rows(books, mk, pt)
            f, od = sharp_fair(rows, ["Over", "Under"])
            if not f.get("Over"):
                continue
            lam = (hl + al) if mk in ("totals", "alternate_totals") else (hl + al) * (0.45 if mk == "totals_h1" else 0.55)
            p_mod_o = poisson_over_prob(lam, pt)
            p_o = blend(f["Over"], p_mod_o)
            p_u = blend(f["Under"], 1.0 - p_mod_o)
            period = "FT" if mk in ("totals", "alternate_totals") else ("H1" if mk == "totals_h1" else "H2")
            part = "FT" if period == "FT" else "RUNG"
            for side, p, odd in (("Over", p_o, od["Over"]), ("Under", p_u, od["Under"])):
                pk = make_pick(match, "football", part, f"O/U {pt}", period, side, odd, p)
                if pk: picks.append(pk)

        # HDC / Spreads
        spts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") == "spreads":
                    for o in m.get("outcomes") or []:
                        if o.get("name") == home and o.get("point") is not None:
                            spts.add(float(o["point"]))
        for pt in spts:
            rows = market_rows(books, "spreads", pt)
            f, od = sharp_fair(rows, [home, away])
            if not f.get(home):
                continue
            p_h_mod = ah_home_win_prob(hl, al, pt)
            p_a_mod = ah_home_win_prob(al, hl, -pt)
            p_h = blend(f[home], p_h_mod)
            p_a = blend(f[away], p_a_mod)
            for team, p, odd in ((home, p_h, od[home]), (away, p_a, od[away])):
                pk = make_pick(match, "football", "FT", f"HDC {pt:+.2f}", "FT", team, odd, p)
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
            rows = market_rows(books, "totals_corners", pt)
            f, od = sharp_fair(rows, ["Over", "Under"])
            if not f.get("Over"):
                continue
            p_mod = poisson_over_prob(10.2, pt)
            p_o = blend(f["Over"], p_mod)
            p_u = blend(f["Under"], 1.0 - p_mod)
            for side, p, odd in (("Over", p_o, od["Over"]), ("Under", p_u, od["Under"])):
                pk = make_pick(match, "football", "FT", f"Góc {pt}", "FT", side, odd, p)
                if pk: picks.append(pk)

    else:
        s_all, t_all = [], []
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") == "spreads":
                    for o in m.get("outcomes") or []:
                        if o.get("name") == home and o.get("point") is not None:
                            s_all.append(float(o["point"]))
                if m.get("key") == "totals":
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            t_all.append(float(o["point"]))
        home_line = sum(s_all) / len(s_all) if s_all else 0.0
        mu_diff = -home_line
        mu_total = sum(t_all) / len(t_all) if t_all else 220.0
        sigma = 11.5

        # ML
        h2h = market_rows(books, "h2h")
        f, od = sharp_fair(h2h, [home, away])
        if f.get(home):
            p_h_mod = norm_cdf(0.0, mu_diff, sigma)
            for team, pm, pmod in ((home, f[home], p_h_mod), (away, f[away], 1.0 - p_h_mod)):
                p = blend(pm, pmod)
                pk = make_pick(match, "basketball", "FT", "ML", "FT", team, od[team], p)
                if pk: picks.append(pk)

        # Spreads
        spts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") == "spreads":
                    for o in m.get("outcomes") or []:
                        if o.get("name") == home and o.get("point") is not None:
                            spts.add(float(o["point"]))
        for pt in spts:
            rows = market_rows(books, "spreads", pt)
            f, od = sharp_fair(rows, [home, away])
            if not f.get(home):
                continue
            p_h_mod = 1.0 - norm_cdf(-pt, mu_diff, sigma)
            p_a_mod = norm_cdf(-pt, mu_diff, sigma)
            for team, pm, pmod in ((home, f[home], p_h_mod), (away, f[away], p_a_mod)):
                p = blend(pm, pmod)
                pk = make_pick(match, "basketball", "FT", f"HDC {pt:+.1f}", "FT", team, od[team], p)
                if pk: picks.append(pk)

        # Totals FT + Q1-Q4
        tpts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") in ("totals", "totals_q1", "totals_q2", "totals_q3", "totals_q4"):
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            tpts.add((m.get("key"), float(o["point"])))
        for mk, pt in tpts:
            rows = market_rows(books, mk, pt)
            f, od = sharp_fair(rows, ["Over", "Under"])
            if not f.get("Over"):
                continue
            is_q = mk != "totals"
            local_mu = mu_total / 4.0 if is_q else mu_total
            local_sig = 5.8 if is_q else sigma
            p_mod_o = 1.0 - norm_cdf(pt, local_mu, local_sig)
            p_o = blend(f["Over"], p_mod_o)
            p_u = blend(f["Under"], 1.0 - p_mod_o)
            period = "FT" if not is_q else mk.replace("totals_", "").upper()
            for side, p, odd in (("Over", p_o, od["Over"]), ("Under", p_u, od["Under"])):
                pk = make_pick(match, "basketball", "FT", f"O/U {pt}", period, side, odd, p)
                if pk: picks.append(pk)

        # Player Points
        props = {}
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") != "player_points":
                    continue
                for o in m.get("outcomes") or []:
                    desc = o.get("description") or ""
                    name = o.get("name") or ""
                    pt = o.get("point")
                    odd = float(o.get("price") or 0)
                    if not desc or pt is None or odd <= 1:
                        continue
                    props.setdefault((desc, float(pt)), {})[name] = odd
        for (desc, pt), mp in props.items():
            if "Over" in mp and "Under" in mp:
                inv = [1.0 / mp["Over"], 1.0 / mp["Under"]]
                s = sum(inv)
                fair = {"Over": inv[0] / s, "Under": inv[1] / s}
                for side in ("Over", "Under"):
                    p = min(0.80, fair[side] + 0.03)
                    pk = make_pick(match, "basketball", "FT", f"Player PTS {desc} {pt}", "FT", side, mp[side], p)
                    if pk: picks.append(pk)
    return picks


# ================= ESPN FALLBACK MAIN PICKS =================
def parse_record(comp):
    recs = comp.get("records") or []
    if recs:
        m = re.findall(r"\d+", str((recs[0] or {}).get("summary") or ""))
        if len(m) >= 2:
            w, l = int(m[0]), int(m[1])
            d = int(m[2]) if len(m) >= 3 else 0
            tot = max(1, w + l + d)
            return w / tot
    return 0.5


def parse_form(comp):
    form = str(comp.get("form") or "").upper()
    if not form:
        return 0.5
    s = 0.0
    for ch in form[-5:]:
        if ch == "W": s += 1.0
        elif ch == "D": s += 0.4
    return s / max(1, len(form[-5:]))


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
        if 1.0 < x < 20.0: return round(x, 3)
        if x >= 100.0: return round(1.0 + x / 100.0, 3)
        if x <= -100.0: return round(1.0 + 100.0 / abs(x), 3)
        if x > 1.0: return round(x, 3)
    except Exception:
        pass
    return 0.0


def extract_espn_odds(summary):
    pc = summary.get("pickcenter") or []
    if not pc:
        return {}
    o = pc[0]
    out = {}
    hm = to_decimal((o.get("homeTeamOdds") or {}).get("moneyLine"))
    am = to_decimal((o.get("awayTeamOdds") or {}).get("moneyLine"))
    dm = to_decimal((o.get("drawOdds") or {}).get("moneyLine"))
    if hm and am:
        out["1x2"] = {"home": hm, "away": am}
        if dm: out["1x2"]["draw"] = dm
    sp = o.get("spread")
    hs = to_decimal((o.get("homeTeamOdds") or {}).get("spreadOdds"))
    as_ = to_decimal((o.get("awayTeamOdds") or {}).get("spreadOdds"))
    if sp is not None and hs and as_:
        out["hc"] = {"home": hs, "away": as_, "line": float(sp)}
    ou = o.get("overUnder")
    ov = to_decimal(o.get("overOdds"))
    uv = to_decimal(o.get("underOdds"))
    if ou is not None and ov and uv:
        out["ou"] = {"over": ov, "under": uv, "line": float(ou)}
    return out


def espn_main_picks(sport):
    picks = []
    date_compact = (datetime.now(timezone.utc) + timedelta(hours=7)).strftime("%Y%m%d")
    leagues = ESPN_SOCCER if sport == "soccer" else ESPN_BASKET
    for lg in leagues:
        data = fetch_json(f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{lg}/scoreboard?dates={date_compact}")
        if not data:
            continue
        for ev in (data.get("events") or [])[:15]:
            st = ((ev.get("status") or {}).get("type") or {}).get("state")
            if st != "pre":
                continue
            eid = ev.get("id")
            summary = espn_summary(sport, lg, eid)
            odds = extract_espn_odds(summary)
            if not odds:
                continue
            comp = (ev.get("competitions") or [{}])[0]
            comps = comp.get("competitors") or []
            home = next((c for c in comps if c.get("homeAway") == "home"), {})
            away = next((c for c in comps if c.get("homeAway") == "away"), {})
            hn = (home.get("team") or {}).get("displayName", "Home")
            an = (away.get("team") or {}).get("displayName", "Away")
            match = f"{hn} vs {an}"
            if sport == "soccer":
                if "1x2" in odds and "home" in odds["1x2"] and "draw" in odds["1x2"] and "away" in odds["1x2"]:
                    inv = [1 / odds["1x2"]["home"], 1 / odds["1x2"]["draw"], 1 / odds["1x2"]["away"]]
                    s = sum(inv)
                    ph, pd, pa = [x / s for x in inv]
                    hl, al = inverse_poisson(ph, pd, pa)
                else:
                    hl, al = 1.4, 1.15
                if "1x2" in odds:
                    ph, pd, pa = poisson_1x2(hl, al)
                    for k, p in (("home", ph), ("draw", pd), ("away", pa)):
                        if k in odds["1x2"]:
                            pk = make_pick(match, "football", "FT", "1X2", "FT", k, odds["1x2"][k], p)
                            if pk: picks.append(pk)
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
            else:
                mu_total = (odds.get("ou") or {}).get("line", 220.0)
                mu_diff = -((odds.get("hc") or {}).get("line", 0.0))
                sigma = 11.5
                if "1x2" in odds:
                    p_h = norm_cdf(0, mu_diff, sigma)
                    for k, p in (("home", p_h), ("away", 1 - p_h)):
                        if k in odds["1x2"]:
                            pk = make_pick(match, "basketball", "FT", "ML", "FT", k, odds["1x2"][k], p)
                            if pk: picks.append(pk)
                if "hc" in odds:
                    line = odds["hc"]["line"]
                    p_h = 1 - norm_cdf(-line, mu_diff, sigma)
                    p_a = norm_cdf(-line, mu_diff, sigma)
                    for k, p in (("home", p_h), ("away", p_a)):
                        pk = make_pick(match, "basketball", "FT", f"HDC {line:+.1f}", "FT", k, odds["hc"][k], p)
                        if pk: picks.append(pk)
                if "ou" in odds:
                    line = odds["ou"]["line"]
                    p_o = 1 - norm_cdf(line, mu_total, sigma)
                    for k, p in (("over", p_o), ("under", 1 - p_o)):
                        pk = make_pick(match, "basketball", "FT", f"O/U {line}", "FT", k, odds["ou"][k], p)
                        if pk: picks.append(pk)
    return picks


# ================= BUILD MAIN PICKS =================
def dedupe_picks(picks):
    seen, out = set(), []
    for p in picks:
        if not p:
            continue
        key = (p["sport"], p["part"], p["match"], p["period"], p["market"], p["pick"])
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def build_football_main_picks():
    picks = []
    if ODDS_API_KEY:
        for sk in get_odds_sports_for("Soccer", 5):
            for ev in fetch_odds(sk)[:20]:
                try:
                    picks += analyze_odds_event(ev, sk)
                except Exception as e:
                    print("ERR soccer:", e)
                time.sleep(0.15)
    if not picks:
        picks += espn_main_picks("soccer")
    picks = [p for p in dedupe_picks(picks) if p["sport"] == "football" and p["part"] == "FT"]
    return sorted(picks, key=lambda x: (-x["p"], -x["ev"]))


def build_basketball_main_picks():
    picks = []
    if ODDS_API_KEY:
        for sk in get_odds_sports_for("Basketball", 4):
            for ev in fetch_odds(sk)[:20]:
                try:
                    picks += analyze_odds_event(ev, sk)
                except Exception as e:
                    print("ERR basket:", e)
                time.sleep(0.15)
    if not picks:
        picks += espn_main_picks("basketball")
    picks = [p for p in dedupe_picks(picks) if p["sport"] == "basketball" and p["part"] == "FT"]
    return sorted(picks, key=lambda x: (-x["p"], -x["ev"]))


# ================= LIVE RUNG =================
def build_football_live_rung():
    results = []
    for lg in ESPN_SOCCER:
        data = fetch_json(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{lg}/scoreboard")
        if not data:
            continue
        for ev in data.get("events") or []:
            st = ((ev.get("status") or {}).get("type") or {}).get("state")
            if st != "in":
                continue
            comp = (ev.get("competitions") or [{}])[0]
            comps = comp.get("competitors") or []
            home = next((c for c in comps if c.get("homeAway") == "home"), {})
            away = next((c for c in comps if c.get("homeAway") == "away"), {})
            hn = (home.get("team") or {}).get("displayName", "Home")
            an = (away.get("team") or {}).get("displayName", "Away")
            hs = int(home.get("score") or 0)
            as_ = int(away.get("score") or 0)
            clock = (ev.get("status") or {}).get("displayClock") or "0"
            m = re.findall(r"\d+", clock)
            minute = int(m[0]) if m else 45
            period = int((ev.get("status") or {}).get("period") or 1)
            rem = max(1, 90 - minute)
            factor = 1.05 if abs(hs - as_) <= 1 else 0.90
            lam = 0.030 * rem * factor
            p_one = 1.0 - math.exp(-lam)
            if p_one < 0.70:
                continue
            rem_half = max(1, 45 - minute) if period == 1 else rem
            lam_half = 0.030 * rem_half * factor
            p_half = 1.0 - math.exp(-lam_half)
            results.append({
                "match": f"{hn} {hs}-{as_} {an}",
                "league": lg,
                "minute": minute,
                "period": period,
                "rem": rem,
                "rem_half": rem_half,
                "p_one": p_one,
                "p_half": p_half,
                "score": f"{hs}-{as_}",
            })
    results.sort(key=lambda x: -x["p_one"])
    return results[:20]


# ================= FORMAT =================
def format_picks(picks, title):
    if not picks:
        return f"{title}\nKhông có kèo nào đạt chuẩn hiện tại (odds≥{MIN_ODDS}, win {MIN_PROB:.0%}-{MAX_PROB:.0%}, EV {MIN_EV:.0%}-{MAX_EV:.0%})."
    lines = [title]
    for a in picks[:15]:
        lines.append(
            f"• {a['match']} | {a['period']} {a['market']} {a['pick']} @ {a['odds']:.2f} "
            f"| Win={a['p']:.0%} | EV={a['ev']:+.1%} | Stake={a['stake']:.1%}"
        )
    return "\n".join(lines)


def format_live(items):
    if not items:
        return "🔴 KÈO RUNG TRỰC TIẾP\nKhông có trận live nào đạt tỉ lệ ≥70% có thêm bàn lúc này."
    lines = ["🔴 KÈO RUNG TRỰC TIẾP — ưu tiên tỉ lệ 70–100% còn tối thiểu 1 bàn:"]
    for it in items[:15]:
        lines.append(
            f"• {it['match']} | Phút {it['minute']} | Còn {it['rem']}' "
            f"| Có thêm bàn: {it['p_one']:.0%} | Gợi ý: Over 0.5 bàn còn lại (cả trận) "
            f"| H{it['period']} còn {it['rem_half']}': Over 0.5 H{it['period']} ({it['p_half']:.0%})"
        )
    return "\n".join(lines)


# ================= TELEGRAM POLLING =================
def process_updates():
    if not TG_TOKEN:
        return
    offset = load_offset()
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
            params={"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message", "callback_query"])},
            timeout=20,
        )
        data = r.json() if r.ok else {}
    except Exception as e:
        print("GET UPDATES ERR:", e)
        return
    for upd in data.get("result", []):
        try:
            if "message" in upd:
                msg = upd["message"]
                chat_id = msg["chat"]["id"]
                text = (msg.get("text") or "").strip()
                if text.startswith("/start") or text.startswith("/menu"):
                    send_root_menu(chat_id)
            elif "callback_query" in upd:
                cq = upd["callback_query"]
                cid = cq["id"]
                chat_id = cq["message"]["chat"]["id"]
                data_cb = cq.get("data") or ""
                answer_callback(cid)
                if data_cb == "menu:root":
                    send_root_menu(chat_id)
                elif data_cb == "menu:football":
                    send_football_menu(chat_id)
                elif data_cb == "menu:basketball":
                    send_basket_menu(chat_id)
                elif data_cb == "fb:main":
                    send_message(chat_id, "⏳ Đang quét kèo chính bóng đá...")
                    send_message(chat_id, format_picks(build_football_main_picks(), "⚽ KÈO CHÍNH BÓNG ĐÁ"))
                elif data_cb == "fb:live":
                    send_message(chat_id, "⏳ Đang quét kèo rung trực tiếp...")
                    send_message(chat_id, format_live(build_football_live_rung()))
                elif data_cb == "bb:main":
                    send_message(chat_id, "⏳ Đang quét kèo chính bóng rổ...")
                    send_message(chat_id, format_picks(build_basketball_main_picks(), "🏀 KÈO CHÍNH BÓNG RỔ"))
            save_offset(upd["update_id"] + 1)
        except Exception as e:
            print("UPDATE ERR:", e)
            save_offset(upd["update_id"] + 1)


# ================= AUTO SCAN =================
def auto_scan():
    if not TG_CHAT:
        return
    sent = load_sent()
    new_keys = set()
    date_str = (datetime.now(timezone.utc) + timedelta(hours=7)).strftime("%Y-%m-%d")
    new_picks = []

    main_picks = build_football_main_picks() + build_basketball_main_picks()
    for p in main_picks:
        key = f"{date_str}|{p['sport']}|{p['part']}|{p['match']}|{p['period']}|{p['market']}|{p['pick']}"
        if key in sent or key in new_keys:
            continue
        new_keys.add(key)
        new_picks.append(p)

    if new_picks:
        send_message(TG_CHAT, format_picks(new_picks, "🤖 KÈO CHÍNH MỚI TỰ ĐỘNG"))

    # auto rung: chỉ gửi trận mới đạt >=75% và chưa gửi trong cùng hiệp/tỷ số
    live = build_football_live_rung()
    live_new = []
    for it in live:
        if it["p_one"] < 0.75:
            continue
        key = f"{date_str}|rung|{it['match']}|{it['period']}|{it['score']}"
        if key in sent or key in new_keys:
            continue
        new_keys.add(key)
        live_new.append(it)
    if live_new:
        send_message(TG_CHAT, format_live(live_new[:8]))

    if new_keys:
        save_sent(sent | new_keys)


def run():
    process_updates()
    auto_scan()


if __name__ == "__main__":
    run()
