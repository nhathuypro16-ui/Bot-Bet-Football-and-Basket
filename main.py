import os
import re
import json
import math
import time
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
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
MAX_STAKE = 0.08
KELLY_FRAC = 0.25

LIVE_INTERVAL = 60
LIVE_MIN_PROB = 0.60
LIVE_ALERT_COOLDOWN = 240
LIVE_MAX_ALERTS_PER_CYCLE = 15
TIME_PAST_WINDOW = 150 * 60

STATE_FILE = "bot_state.json"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

VN_TZ = timezone(timedelta(hours=7))

MAJOR_SOCCER_ESPN = [
    "uefa.champions", "uefa.europa", "uefa.conference",
    "eng.1", "esp.1", "ita.1", "ger.1", "fra.1",
    "ned.1", "por.1", "bra.1", "arg.1",
]
MAJOR_BASKET_ESPN = ["nba", "euroleague", "mens-college-basketball"]

LIVE_SOCCER_ESPN = [
    "eng.1", "eng.2", "eng.3", "eng.4", "eng.5", "eng.fa", "eng.league_cup",
    "esp.1", "esp.2", "esp.copa_del_rey",
    "ita.1", "ita.2", "ita.coppa_italia",
    "ger.1", "ger.2", "ger.dfb_pokal",
    "fra.1", "fra.2", "fra.coupe_de_france",
    "ned.1", "ned.2", "por.1", "por.2",
    "bel.1", "tur.1", "gre.1", "sco.1", "sco.2", "wal.1", "irl.1",
    "aut.1", "sui.1", "pol.1", "cze.1", "hun.1", "rom.1", "bul.1",
    "srb.1", "cro.1", "svn.1", "svk.1", "ukr.1", "rus.1", "isr.1",
    "den.1", "nor.1", "swe.1", "fin.1", "isl.1",
    "bra.1", "bra.2", "arg.1", "arg.2", "chi.1", "col.1", "per.1",
    "uru.1", "par.1", "ecu.1", "ven.1", "bol.1",
    "usa.1", "usa.2", "mex.1", "mex.2", "crc.1", "hon.1",
    "jpn.1", "jpn.2", "kor.1", "kor.2", "chn.1", "chn.2",
    "ksa.1", "uae.1", "qat.1", "ind.1", "tha.1", "vleague",
    "aus.1",
    "uefa.champions", "uefa.europa", "uefa.conference",
    "uefa.champions_qual", "uefa.europa_qual", "uefa.conference_qual",
    "afc.champions", "caf.champions", "concacaf.champions",
]

PRIORITY_SOCCER_SPORTS = [
    "soccer_uefa_champs_league", "soccer_uefa_europa_league",
    "soccer_uefa_europa_conference_league", "soccer_epl",
    "soccer_spain_la_liga", "soccer_italy_serie_a",
    "soccer_germany_bundesliga", "soccer_france_ligue_one",
]
PRIORITY_BASKET_SPORTS = ["basketball_nba", "basketball_euroleague", "basketball_ncaab"]

S = requests.Session()
S.headers.update(HEADERS)

# ================= WINDOW (cutoff 06:00 sáng VN) =================
def vn_now():
    return datetime.now(VN_TZ)

def tonight_cutoff_vn():
    n = vn_now()
    today_6am = n.replace(hour=6, minute=0, second=0, microsecond=0)
    if n < today_6am:
        return today_6am
    return today_6am + timedelta(days=1)

def is_in_window(event_ts, past_window=TIME_PAST_WINDOW, days=1):
    if event_ts is None:
        return False
    now_ts = time.time()
    cutoff = tonight_cutoff_vn() + timedelta(days=days - 1)
    return (now_ts - past_window) <= event_ts <= cutoff.timestamp()

def normalize(s):
    if not s:
        return ""
    s = unicodedata.normalize("NFD", str(s))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return s.lower()

# ================= STATE =================
def load_state():
    if not os.path.exists(STATE_FILE):
        return {"offset": 0, "live_sent": {}, "menus": {}, "awaiting": {}}
    try:
        d = json.load(open(STATE_FILE, "r", encoding="utf-8"))
        d.setdefault("offset", 0)
        d.setdefault("live_sent", {})
        d.setdefault("menus", {})
        d.setdefault("awaiting", {})
        return d
    except Exception:
        return {"offset": 0, "live_sent": {}, "menus": {}, "awaiting": {}}

def save_state(st):
    try:
        json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass

STATE = load_state()

# ================= TELEGRAM =================
def tg_post(method, payload):
    if not TG_TOKEN:
        return None
    try:
        r = S.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=payload, timeout=30)
        return r.json() if r.text.startswith("{") else None
    except Exception as e:
        print("TG ERR:", e)
        return None

def send_message(chat_id, text, reply_markup=None):
    if not chat_id:
        return None
    first = None
    for i in range(0, len(text), 3900):
        payload = {"chat_id": chat_id, "text": text[i:i + 3900], "disable_web_page_preview": True}
        if reply_markup and i == 0:
            payload["reply_markup"] = reply_markup
        res = tg_post("sendMessage", payload)
        if first is None:
            first = res
    return first

def delete_message(chat_id, message_id):
    if not chat_id or not message_id:
        return
    tg_post("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

def answer_cb(cb_id, text=""):
    tg_post("answerCallbackQuery", {"callback_query_id": cb_id, "text": text})

def send_loading(chat_id, text="⏳ Đang soi kèo..."):
    res = send_message(chat_id, text)
    if res and res.get("ok"):
        return res.get("result", {}).get("message_id")
    return None

# ================= MENUS =================
def kb_root():
    return {"inline_keyboard": [
        [{"text": "⚽ Bóng đá", "callback_data": "m:fb"}],
        [{"text": "🏀 Bóng rổ", "callback_data": "m:bb"}],
    ]}

def kb_football():
    return {"inline_keyboard": [
        [{"text": "Kèo chính", "callback_data": "fb:main"},
         {"text": "Kèo rung (live)", "callback_data": "fb:live"}],
        [{"text": "🎯 Xiên bóng đá", "callback_data": "fb:parlay"},
         {"text": "🔍 Soi kèo", "callback_data": "fb:soi"}],
        [{"text": "⬅️ Quay lại", "callback_data": "m:root"}],
    ]}

def kb_parlay():
    return {"inline_keyboard": [
        [{"text": "Xiên 3", "callback_data": "fb:p3"},
         {"text": "Xiên 4", "callback_data": "fb:p4"},
         {"text": "Xiên 5", "callback_data": "fb:p5"}],
        [{"text": "⬅️ Quay lại", "callback_data": "m:fb"}],
    ]}

def kb_basketball():
    return {"inline_keyboard": [
        [{"text": "Kèo chính", "callback_data": "bb:main"}],
        [{"text": "⬅️ Quay lại", "callback_data": "m:root"}],
    ]}

def kb_menu_only():
    return {"inline_keyboard": [[{"text": "☰ Menu", "callback_data": "m:root"}]]}

def pop_menu(chat_id):
    menus = STATE.get("menus", {})
    mid = menus.pop(str(chat_id), None)
    save_state(STATE)
    return mid

def set_menu(chat_id, msg_id):
    if not msg_id:
        return
    STATE.setdefault("menus", {})[str(chat_id)] = msg_id
    save_state(STATE)

def send_root(chat_id):
    old = pop_menu(chat_id)
    if old:
        delete_message(chat_id, old)
    res = send_message(chat_id, "Chọn môn:", kb_root())
    if res and res.get("ok"):
        set_menu(chat_id, res.get("result", {}).get("message_id"))

def send_fb_menu(chat_id):
    old = pop_menu(chat_id)
    if old:
        delete_message(chat_id, old)
    res = send_message(chat_id, "⚽ Bóng đá — chọn:", kb_football())
    if res and res.get("ok"):
        set_menu(chat_id, res.get("result", {}).get("message_id"))

def send_bb_menu(chat_id):
    old = pop_menu(chat_id)
    if old:
        delete_message(chat_id, old)
    res = send_message(chat_id, "🏀 Bóng rổ — chọn:", kb_basketball())
    if res and res.get("ok"):
        set_menu(chat_id, res.get("result", {}).get("message_id"))

def send_parlay_menu(chat_id):
    old = pop_menu(chat_id)
    if old:
        delete_message(chat_id, old)
    res = send_message(chat_id, "🎯 Chọn loại xiên:", kb_parlay())
    if res and res.get("ok"):
        set_menu(chat_id, res.get("result", {}).get("message_id"))

# ================= HTTP =================
def fetch_json(url, timeout=12):
    try:
        r = S.get(url, timeout=timeout)
        if r.status_code != 200:
            return None
        t = r.text.strip()
        return r.json() if t and t[0] in "{[" else None
    except Exception:
        return None

def espn_scoreboard(sport, league, date_compact=None):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
    if date_compact:
        url += f"?dates={date_compact}"
    return fetch_json(url) or {}

def espn_summary(sport, league, eid):
    return fetch_json(f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/summary?event={eid}") or {}

def parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None

def espn_event_state(ev):
    return ((ev.get("status") or {}).get("type") or {}).get("state")

def espn_event_in_window(ev, days=1):
    st = espn_event_state(ev)
    if st == "in":
        return True
    if st != "pre":
        return False
    dt = parse_iso(ev.get("date"))
    if not dt:
        return False
    return is_in_window(dt.timestamp(), days=days)

def espn_events_for_league(sport, league, days=1):
    now_utc = datetime.now(timezone.utc)
    nd = max(1, days)
    dates = [(now_utc + timedelta(days=d)).strftime("%Y%m%d") for d in range(nd + 1)]
    out, seen = [], set()
    for d in dates:
        sb = espn_scoreboard(sport, league, d)
        for ev in sb.get("events") or []:
            eid = ev.get("id")
            if eid in seen:
                continue
            if not espn_event_in_window(ev, days=days):
                continue
            seen.add(eid)
            out.append(ev)
    return out

# ================= MATH =================
def poisson_pmf(k, lam):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)

def poisson_cdf(lam, n):
    return sum(poisson_pmf(k, lam) for k in range(n + 1))

def poisson_over(lam, line):
    if abs(line * 4 % 2) == 1:
        return 0.5 * (poisson_over(lam, line - 0.25) + poisson_over(lam, line + 0.25))
    n = math.floor(line)
    return max(0.0, 1.0 - poisson_cdf(lam, n))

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
    for i in range(1, 22):
        hl = 0.3 + i * 0.15
        for j in range(1, 20):
            al = 0.25 + j * 0.15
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

def ah_home_win(hl, al, line, mg=8):
    if abs(line * 4 % 2) == 1:
        return 0.5 * (ah_home_win(hl, al, line - 0.25, mg) + ah_home_win(hl, al, line + 0.25, mg))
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
    return min(MAX_STAKE, max(0.0, (p * b - (1 - p)) / b) * KELLY_FRAC)

def blend(p_mkt, p_mod):
    if p_mkt is None:
        return p_mod
    return 0.65 * p_mkt + 0.35 * p_mod

def to_decimal(v):
    if v is None:
        return 0.0
    s = str(v).strip().replace(",", ".")
    if not s or s.lower() in ("none", "null", "off"):
        return 0.0
    try:
        if s.startswith("+") or s.startswith("-"):
            a = float(s)
            return round(1 + a / 100, 3) if a > 0 else round(1 + 100 / abs(a), 3)
        x = float(s)
        if 1 < x < 20: return round(x, 3)
        if x >= 100: return round(1 + x / 100, 3)
        if x <= -100: return round(1 + 100 / abs(x), 3)
        if x > 1: return round(x, 3)
    except Exception:
        pass
    return 0.0

def dedupe(picks):
    seen, out = set(), []
    for p in picks:
        if not p:
            continue
        key = (p["match"], p["market"], p["period"], p["pick"])
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out

def best_per_match(picks):
    best = {}
    for p in picks:
        m = p["match"]
        if m not in best or p["p"] > best[m]["p"]:
            best[m] = p
    return list(best.values())

def thresholds(level):
    if level == 0:
        return MIN_ODDS, 0.60, 0.02, 3, False
    if level == 1:
        return MIN_ODDS, 0.50, 0.00, 2, False
    return MIN_ODDS, 0.01, -1.00, 0, True

# ================= ESPN CONTEXT =================
def parse_record(comp):
    recs = comp.get("records") or []
    if recs:
        m = re.findall(r"\d+", str((recs[0] or {}).get("summary") or ""))
        if len(m) >= 2:
            w, l = int(m[0]), int(m[1])
            d = int(m[2]) if len(m) >= 3 else 0
            return w / max(1, w + l + d)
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
        if dm:
            out["1x2"]["draw"] = dm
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

def context_from_summary(summary, home_id, away_id):
    ctx = {
        "h_inj": 0, "a_inj": 0, "h_inj_known": False, "a_inj_known": False,
        "h_lineup": 0, "a_lineup": 0, "h_lineup_known": False, "a_lineup_known": False,
        "h_rating": 0.5, "a_rating": 0.5, "h_rating_known": False, "a_rating_known": False,
        "h_form": 0.5, "a_form": 0.5, "h_form_known": False, "a_form_known": False,
    }
    for inj in summary.get("injuries") or []:
        tid = str((inj.get("team") or {}).get("id", ""))
        cnt = len(inj.get("injuries") or [])
        if tid == str(home_id):
            ctx["h_inj"] = cnt; ctx["h_inj_known"] = True
        elif tid == str(away_id):
            ctx["a_inj"] = cnt; ctx["a_inj_known"] = True
    for r in summary.get("rosters") or []:
        tid = str((r.get("team") or {}).get("id", ""))
        starters = [p for p in (r.get("roster") or []) if p.get("starter")]
        if tid == str(home_id) and starters:
            ctx["h_lineup"] = len(starters); ctx["h_lineup_known"] = True
        elif tid == str(away_id) and starters:
            ctx["a_lineup"] = len(starters); ctx["a_lineup_known"] = True
    pred = summary.get("predictor") or {}
    ht, at = pred.get("homeTeam") or {}, pred.get("awayTeam") or {}
    if ht.get("gameProjection"):
        ctx["h_rating"] = float(ht["gameProjection"]) / 100; ctx["h_rating_known"] = True
    if at.get("gameProjection"):
        ctx["a_rating"] = float(at["gameProjection"]) / 100; ctx["a_rating_known"] = True
    hdr = summary.get("header") or {}
    comps = ((hdr.get("competitions") or [{}])[0]).get("competitors") or []
    for c in comps:
        wr = parse_record(c)
        form = parse_form(c)
        v = 0.6 * wr + 0.4 * form
        recs = c.get("records") or []
        if c.get("homeAway") == "home":
            ctx["h_form"] = v; ctx["h_form_known"] = bool(c.get("form") or recs)
        elif c.get("homeAway") == "away":
            ctx["a_form"] = v; ctx["a_form_known"] = bool(c.get("form") or recs)
    return ctx

def assess_quality(summary, ev):
    comp = (ev.get("competitions") or [{}])[0]
    comps = comp.get("competitors") or []
    home = next((c for c in comps if c.get("homeAway") == "home"), {})
    away = next((c for c in comps if c.get("homeAway") == "away"), {})
    ctx = context_from_summary(summary, (home.get("team") or {}).get("id"), (away.get("team") or {}).get("id"))
    score = 0
    notes = []
    if ctx["h_lineup_known"] and ctx["a_lineup_known"]:
        score += 1; notes.append(f"XI {ctx['h_lineup']}v{ctx['a_lineup']}")
    else:
        notes.append("thiếu XI")
    if ctx["h_inj_known"] or ctx["a_inj_known"]:
        score += 1; notes.append(f"chấn thương {ctx['h_inj']}-{ctx['a_inj']}")
    else:
        notes.append("thiếu chấn thương")
    if ctx["h_form_known"] and ctx["a_form_known"]:
        score += 1; notes.append(f"form {ctx['h_form']:.2f}/{ctx['a_form']:.2f}")
    else:
        notes.append("thiếu form")
    if ctx["h_rating_known"] and ctx["a_rating_known"]:
        score += 1; notes.append(f"rating {ctx['h_rating']:.0%}/{ctx['a_rating']:.0%}")
    else:
        notes.append("thiếu dự đoán")
    h2h = summary.get("headToHeadGames") or summary.get("h2h") or []
    if h2h:
        score += 1; notes.append(f"H2H {len(h2h)} trận")
    else:
        notes.append("thiếu H2H")
    return score, notes, ctx

def make_pick(match, sport, part, market, period, pick, odd, p, quality=0, notes=None, ctx=None, level=0):
    min_odds, min_prob, min_ev, min_quality, force = thresholds(level)
    estimated = False
    if not odd or odd <= 1.01:
        if force and p > 0.01:
            est = round(1.0 / max(0.05, p), 2)
            if est < MIN_ODDS:
                return None
            odd = min(est, MAX_ODDS)
            estimated = True
        else:
            return None
    if odd < MIN_ODDS or odd > MAX_ODDS:
        return None
    p = min(0.97, max(0.01, p))
    if not force and p < min_prob:
        return None
    if not force and quality < min_quality:
        return None
    ev = p * odd - 1.0
    if not force and ev < min_ev:
        return None
    return {
        "match": match, "sport": sport, "part": part, "market": market,
        "period": period, "pick": pick, "odds": round(odd, 2),
        "p": round(p, 4), "ev": round(ev, 4),
        "stake": round(kelly(p, odd), 4),
        "quality": quality, "notes": notes or [], "ctx": ctx or {},
        "level": level, "estimated_odds": estimated,
    }

# ================= THE ODDS API =================
def get_odds_sports_for(group):
    if not ODDS_API_KEY:
        return []
    d = fetch_json(f"https://api.the-odds-api.com/v4/sports/?apiKey={ODDS_API_KEY}")
    if not isinstance(d, list):
        return []
    active = {s.get("key"): s for s in d if s.get("active") and not s.get("has_outrights")}
    keys = PRIORITY_SOCCER_SPORTS if group == "Soccer" else PRIORITY_BASKET_SPORTS
    return [k for k in keys if k in active]

def fetch_odds(sport_key):
    if sport_key.startswith("soccer"):
        mk = "h2h,spreads,totals,alternate_totals,totals_corners"
    else:
        mk = "h2h,spreads,totals,totals_q1,totals_q2,totals_q3,totals_q4,player_points"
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

def spread_rows(books, home, away, home_point=None):
    rows = []
    for b in books:
        for m in b.get("markets") or []:
            if m.get("key") != "spreads":
                continue
            outs = m.get("outcomes") or []
            ho = next((o for o in outs if o.get("name") == home), None)
            ao = next((o for o in outs if o.get("name") == away), None)
            if not ho or not ao:
                continue
            if home_point is not None:
                if ho.get("point") is None or abs(float(ho["point"]) - home_point) > 0.01:
                    continue
            rows.append({home: float(ho.get("price") or 0), away: float(ao.get("price") or 0)})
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

def odds_event_in_window(ev, days=1):
    dt = parse_iso(ev.get("commence_time"))
    if not dt:
        return False
    return is_in_window(dt.timestamp(), days=days)

def analyze_odds_event(ev, sport_key, level=0, quality=0, notes=None, ctx=None):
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

        ph, pd, pa = poisson_1x2(hl, al)
        mod = {home: ph, "Draw": pd, away: pa}
        for n in (home, "Draw", away):
            if fair.get(n) is None:
                continue
            p = blend(fair[n], mod[n])
            odd = best[n] if best.get(n) else (1.0 / max(0.05, p))
            pk = make_pick(match, "football", "FT", "1X2", "FT", n, odd, p, quality, notes, ctx, level)
            if pk: picks.append(pk)

        pts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") in ("totals", "alternate_totals"):
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            pts.add(float(o["point"]))
        if not pts:
            pts.add(2.5)
        for pt in pts:
            rows = market_rows(books, "totals", pt)
            f, od = sharp_fair(rows, ["Over", "Under"])
            p_mod = poisson_over(hl + al, pt)
            for side, pmod in (("Over", p_mod), ("Under", 1.0 - p_mod)):
                pm = f.get(side) if f.get(side) is not None else pmod
                p = blend(pm, pmod)
                odd = od.get(side) if od.get(side) else (1.0 / max(0.05, p))
                pk = make_pick(match, "football", "FT", f"O/U {pt}", "FT", side, odd, p, quality, notes, ctx, level)
                if pk: picks.append(pk)

        spts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") == "spreads":
                    for o in m.get("outcomes") or []:
                        if o.get("name") == home and o.get("point") is not None:
                            spts.add(float(o["point"]))
        if not spts:
            spts.add(round(hl - al, 1))
        for pt in spts:
            rows = spread_rows(books, home, away, pt)
            f, od = sharp_fair(rows, [home, away])
            p_h_mod = ah_home_win(hl, al, pt)
            p_a_mod = ah_home_win(al, hl, -pt)
            for team, pmod in ((home, p_h_mod), (away, p_a_mod)):
                pm = f.get(team) if f.get(team) is not None else pmod
                p = blend(pm, pmod)
                odd = od.get(team) if od.get(team) else (1.0 / max(0.05, p))
                pk = make_pick(match, "football", "FT", f"HDC {pt:+.2f}", "FT", team, odd, p, quality, notes, ctx, level)
                if pk: picks.append(pk)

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
            p_mod = poisson_over(10.2, pt)
            for side, pmod in (("Over", p_mod), ("Under", 1.0 - p_mod)):
                pm = f.get(side) if f.get(side) is not None else pmod
                p = blend(pm, pmod)
                odd = od.get(side) if od.get(side) else (1.0 / max(0.05, p))
                pk = make_pick(match, "football", "FT", f"Góc {pt}", "FT", side, odd, p, quality, notes, ctx, level)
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
        mu_diff = -(sum(s_all) / len(s_all)) if s_all else 0.0
        mu_total = (sum(t_all) / len(t_all)) if t_all else 220.0
        sigma = 11.5

        h2h = market_rows(books, "h2h")
        f, od = sharp_fair(h2h, [home, away])
        p_h_mod = norm_cdf(0.0, mu_diff, sigma)
        for team, pmod in ((home, p_h_mod), (away, 1.0 - p_h_mod)):
            pm = f.get(team) if f.get(team) is not None else pmod
            p = blend(pm, pmod)
            odd = od.get(team) if od.get(team) else (1.0 / max(0.05, p))
            pk = make_pick(match, "basketball", "FT", "ML", "FT", team, odd, p, quality, notes, ctx, level)
            if pk: picks.append(pk)

        spts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") == "spreads":
                    for o in m.get("outcomes") or []:
                        if o.get("name") == home and o.get("point") is not None:
                            spts.add(float(o["point"]))
        if not spts:
            spts.add(round(-mu_diff, 1))
        for pt in spts:
            rows = spread_rows(books, home, away, pt)
            f, od = sharp_fair(rows, [home, away])
            p_h_mod = 1.0 - norm_cdf(-pt, mu_diff, sigma)
            p_a_mod = norm_cdf(-pt, mu_diff, sigma)
            for team, pmod in ((home, p_h_mod), (away, p_a_mod)):
                pm = f.get(team) if f.get(team) is not None else pmod
                p = blend(pm, pmod)
                odd = od.get(team) if od.get(team) else (1.0 / max(0.05, p))
                pk = make_pick(match, "basketball", "FT", f"HDC {pt:+.1f}", "FT", team, odd, p, quality, notes, ctx, level)
                if pk: picks.append(pk)

        tpts = set()
        for b in books:
            for m in b.get("markets") or []:
                if m.get("key") in ("totals", "totals_q1", "totals_q2", "totals_q3", "totals_q4"):
                    for o in m.get("outcomes") or []:
                        if o.get("point") is not None:
                            tpts.add((m.get("key"), float(o["point"])))
        if not tpts:
            tpts.add(("totals", round(mu_total, 1)))
        for mk, pt in tpts:
            rows = market_rows(books, mk, pt)
            f, od = sharp_fair(rows, ["Over", "Under"])
            is_q = mk != "totals"
            local_mu = mu_total / 4.0 if is_q else mu_total
            local_sig = 5.8 if is_q else sigma
            p_mod_o = 1.0 - norm_cdf(pt, local_mu, local_sig)
            period = "FT" if not is_q else mk.replace("totals_", "").upper()
            for side, pmod in (("Over", p_mod_o), ("Under", 1.0 - p_mod_o)):
                pm = f.get(side) if f.get(side) is not None else pmod
                p = blend(pm, pmod)
                odd = od.get(side) if od.get(side) else (1.0 / max(0.05, p))
                pk = make_pick(match, "basketball", "FT", f"O/U {pt}", period, side, odd, p, quality, notes, ctx, level)
                if pk: picks.append(pk)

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
                    pk = make_pick(match, "basketball", "FT", f"Player PTS {desc} {pt}", "FT", side, mp[side], p, quality, notes, ctx, level)
                    if pk: picks.append(pk)
    return picks

# ================= ESPN MAIN PICKS =================
def soccer_main_espn(level=0, days=1):
    picks = []
    _, _, _, min_q, _ = thresholds(level)
    for lg in MAJOR_SOCCER_ESPN:
        for ev in espn_events_for_league("soccer", lg, days=days)[:15]:
            if espn_event_state(ev) == "post":
                continue
            eid = ev.get("id")
            summ = espn_summary("soccer", lg, eid)
            quality, notes, ctx = assess_quality(summ, ev)
            if quality < min_q and level < 2:
                continue
            odds = extract_espn_odds(summ)
            comp = (ev.get("competitions") or [{}])[0]
            comps = comp.get("competitors") or []
            home = next((c for c in comps if c.get("homeAway") == "home"), {})
            away = next((c for c in comps if c.get("homeAway") == "away"), {})
            hn = (home.get("team") or {}).get("displayName", "Home")
            an = (away.get("team") or {}).get("displayName", "Away")
            match = f"{hn} vs {an}"
            hp = 0.5 * ctx["h_rating"] + 0.3 * ctx["h_form"] + 0.2 * (1.0 if ctx["h_lineup"] else 0.85) - 0.04 * ctx["h_inj"]
            ap = 0.5 * ctx["a_rating"] + 0.3 * ctx["a_form"] + 0.2 * (1.0 if ctx["a_lineup"] else 0.85) - 0.04 * ctx["a_inj"]
            hl = max(0.3, min(3.0, 1.30 + 0.8 * (hp - ap) + 0.15))
            al = max(0.25, min(2.8, 1.10 + 0.8 * (ap - hp)))

            if odds and "1x2" in odds and all(k in odds["1x2"] for k in ("home", "draw", "away")):
                inv = [1 / odds["1x2"][k] for k in ("home", "draw", "away")]
                s = sum(inv)
                fh, fd, fa = [x / s for x in inv]
                hl, al = inverse_poisson(fh, fd, fa)

            ph, pd, pa = poisson_1x2(hl, al)
            if odds and "1x2" in odds:
                for k, pm, label in (("home", ph, hn), ("draw", pd, "Draw"), ("away", pa, an)):
                    if k in odds["1x2"]:
                        p = 0.65 * (1 / odds["1x2"][k]) + 0.35 * pm
                        pk = make_pick(match, "football", "FT", "1X2", "FT", label, odds["1x2"][k], p, quality, notes, ctx, level)
                        if pk: picks.append(pk)
            else:
                for _, pm, label in sorted((("home", ph, hn), ("draw", pd, "Draw"), ("away", pa, an)), key=lambda x: -x[1]):
                    pk = make_pick(match, "football", "FT", "1X2", "FT", label, 0, pm, quality, notes, ctx, level)
                    if pk: picks.append(pk)

            if odds and "ou" in odds:
                line = odds["ou"]["line"]
                po = poisson_over(hl + al, line)
                for k, pm, label in (("over", po, "Over"), ("under", 1 - po, "Under")):
                    p = 0.65 * (1 / odds["ou"][k]) + 0.35 * pm
                    pk = make_pick(match, "football", "FT", f"O/U {line}", "FT", label, odds["ou"][k], p, quality, notes, ctx, level)
                    if pk: picks.append(pk)
            else:
                for line in (2.5, 3.5, 1.5):
                    po = poisson_over(hl + al, line)
                    for label, p in (("Over", po), ("Under", 1 - po)):
                        pk = make_pick(match, "football", "FT", f"O/U {line}", "FT", label, 0, p, quality, notes, ctx, level)
                        if pk: picks.append(pk)

            if odds and "hc" in odds:
                line = odds["hc"]["line"]
                phc = ah_home_win(hl, al, line)
                pac = ah_home_win(al, hl, -line)
                for k, pm, label in (("home", phc, hn), ("away", pac, an)):
                    p = 0.65 * (1 / odds["hc"][k]) + 0.35 * pm
                    pk = make_pick(match, "football", "FT", f"HDC {line:+.2f}", "FT", label, odds["hc"][k], p, quality, notes, ctx, level)
                    if pk: picks.append(pk)
            else:
                for line in (round(hl - al, 2), -0.5, -1.5, 0.5):
                    phc = ah_home_win(hl, al, line)
                    pac = ah_home_win(al, hl, -line)
                    for label, p in ((hn, phc), (an, pac)):
                        pk = make_pick(match, "football", "FT", f"HDC {line:+.2f}", "FT", label, 0, p, quality, notes, ctx, level)
                        if pk: picks.append(pk)
    return sorted(dedupe(picks), key=lambda x: (-x["p"], -x["ev"]))

def basketball_main_espn(level=0, days=1):
    picks = []
    _, _, _, min_q, _ = thresholds(level)
    for lg in MAJOR_BASKET_ESPN:
        for ev in espn_events_for_league("basketball", lg, days=days)[:15]:
            if espn_event_state(ev) == "post":
                continue
            eid = ev.get("id")
            summ = espn_summary("basketball", lg, eid)
            quality, notes, ctx = assess_quality(summ, ev)
            if quality < min_q and level < 2:
                continue
            odds = extract_espn_odds(summ)
            comp = (ev.get("competitions") or [{}])[0]
            comps = comp.get("competitors") or []
            home = next((c for c in comps if c.get("homeAway") == "home"), {})
            away = next((c for c in comps if c.get("homeAway") == "away"), {})
            hn = (home.get("team") or {}).get("displayName", "Home")
            an = (away.get("team") or {}).get("displayName", "Away")
            match = f"{hn} vs {an}"
            mu_total = (odds.get("ou") or {}).get("line", 220.0 if lg == "nba" else 155.0)
            mu_diff = -((odds.get("hc") or {}).get("line", 0.0))
            sigma = 11.5

            p_h = norm_cdf(0, mu_diff, sigma)
            if odds and "1x2" in odds:
                for k, pm, label in (("home", p_h, hn), ("away", 1 - p_h, an)):
                    if k in odds["1x2"]:
                        p = 0.65 * (1 / odds["1x2"][k]) + 0.35 * pm
                        pk = make_pick(match, "basketball", "FT", "ML", "FT", label, odds["1x2"][k], p, quality, notes, ctx, level)
                        if pk: picks.append(pk)
            else:
                for label, p in ((hn, p_h), (an, 1 - p_h)):
                    pk = make_pick(match, "basketball", "FT", "ML", "FT", label, 0, p, quality, notes, ctx, level)
                    if pk: picks.append(pk)

            if odds and "hc" in odds:
                line = odds["hc"]["line"]
                p_hc_h = 1 - norm_cdf(-line, mu_diff, sigma)
                p_hc_a = norm_cdf(-line, mu_diff, sigma)
                for k, pm, label in (("home", p_hc_h, hn), ("away", p_hc_a, an)):
                    p = 0.65 * (1 / odds["hc"][k]) + 0.35 * pm
                    pk = make_pick(match, "basketball", "FT", f"HDC {line:+.1f}", "FT", label, odds["hc"][k], p, quality, notes, ctx, level)
                    if pk: picks.append(pk)
            else:
                line = round(-mu_diff, 1)
                for adj in (line, line - 3.5, line + 3.5):
                    p_hc_h = 1 - norm_cdf(-adj, mu_diff, sigma)
                    p_hc_a = norm_cdf(-adj, mu_diff, sigma)
                    for label, p in ((hn, p_hc_h), (an, p_hc_a)):
                        pk = make_pick(match, "basketball", "FT", f"HDC {adj:+.1f}", "FT", label, 0, p, quality, notes, ctx, level)
                        if pk: picks.append(pk)

            if odds and "ou" in odds:
                line = odds["ou"]["line"]
                po = 1 - norm_cdf(line, mu_total, sigma)
                for k, pm, label in (("over", po, "Over"), ("under", 1 - po, "Under")):
                    p = 0.65 * (1 / odds["ou"][k]) + 0.35 * pm
                    pk = make_pick(match, "basketball", "FT", f"O/U {line}", "FT", label, odds["ou"][k], p, quality, notes, ctx, level)
                    if pk: picks.append(pk)
            else:
                for adj in (mu_total, mu_total + 10, mu_total - 10):
                    po = 1 - norm_cdf(adj, mu_total, sigma)
                    for label, p in (("Over", po), ("Under", 1 - po)):
                        pk = make_pick(match, "basketball", "FT", f"O/U {adj:.1f}", "FT", label, 0, p, quality, notes, ctx, level)
                        if pk: picks.append(pk)
    return sorted(dedupe(picks), key=lambda x: (-x["p"], -x["ev"]))

def soccer_main_picks(level=0, days=1):
    picks = []
    if ODDS_API_KEY:
        for sk in get_odds_sports_for("Soccer"):
            for ev in fetch_odds(sk)[:20]:
                if not odds_event_in_window(ev, days=days):
                    continue
                try:
                    picks += analyze_odds_event(ev, sk, level)
                except Exception as e:
                    print("ERR soccer:", e)
                time.sleep(0.12)
    picks = [p for p in dedupe(picks) if p["sport"] == "football" and p["part"] == "FT" and p["odds"] >= MIN_ODDS]
    if not picks:
        picks = soccer_main_espn(level, days)
    if level == 2:
        picks = best_per_match(picks)
    return sorted(picks, key=lambda x: (-x["p"], -x["ev"]))

def basketball_main_picks(level=0, days=1):
    picks = []
    if ODDS_API_KEY:
        for sk in get_odds_sports_for("Basketball"):
            for ev in fetch_odds(sk)[:20]:
                if not odds_event_in_window(ev, days=days):
                    continue
                try:
                    picks += analyze_odds_event(ev, sk, level)
                except Exception as e:
                    print("ERR basket:", e)
                time.sleep(0.12)
    picks = [p for p in dedupe(picks) if p["sport"] == "basketball" and p["part"] == "FT" and p["odds"] >= MIN_ODDS]
    if not picks:
        picks = basketball_main_espn(level, days)
    if level == 2:
        picks = best_per_match(picks)
    return sorted(picks, key=lambda x: (-x["p"], -x["ev"]))

def get_soccer_main_with_fallback(days=1):
    for lvl in (0, 1, 2):
        p = soccer_main_picks(lvl, days=days)
        if p:
            return p, lvl
    return [], 2

def get_basketball_main_with_fallback(days=1):
    for lvl in (0, 1, 2):
        p = basketball_main_picks(lvl, days=days)
        if p:
            return p, lvl
    return [], 2

# ================= PARLAY (XIÊN) =================
def build_parlay(n):
    """Chọn n kèo khác trận, ưu tiên xác suất cao. Thử level 0→1→2 và mở rộng days 1→3."""
    for days in (1, 3, 7):
        for lvl in (0, 1, 2):
            picks = soccer_main_picks(lvl, days=days)
            if not picks:
                continue
            by_match = {}
            for p in picks:
                if p["odds"] < MIN_ODDS:
                    continue
                m = p["match"]
                if m not in by_match or p["p"] > by_match[m]["p"]:
                    by_match[m] = p
            cand = sorted(by_match.values(), key=lambda x: (-x["p"], -x["odds"]))
            if len(cand) >= n:
                chosen = cand[:n]
                total_odds = 1.0
                total_p = 1.0
                for c in chosen:
                    total_odds *= c["odds"]
                    total_p *= c["p"]
                total_ev = total_p * total_odds - 1.0
                return chosen, total_odds, total_p, total_ev, lvl, days
    return None, 0, 0, 0, 2, 7

def format_parlay(n):
    loading = None
    chosen, total_odds, total_p, total_ev, lvl, days = build_parlay(n)
    if not chosen:
        return (f"🎯 XIÊN {n}\n"
                f"Không đủ {n} trận khác nhau có kèo odds ≥ {MIN_ODDS} để ghép xiên "
                f"(cần ít nhất {n} trận, hiện không tìm được trong {days} ngày tới).")
    lines = [f"🎯 XIÊN {n} — {n} trận | odds mỗi kèo ≥ {MIN_ODDS} | nguồn: {'chuẩn bigbet' if lvl == 0 else ('gần chuẩn' if lvl == 1 else 'tham khảo')}"
             + (f" | mở rộng {days} ngày" if days > 1 else "")]
    for i, c in enumerate(chosen, 1):
        est = " [ước lượng]" if c.get("estimated_odds") else ""
        lines.append(
            f"{i}. {c['match']} | {c['market']} {c['pick']} @ {c['odds']:.2f}{est} "
            f"| Win={c['p']:.0%} | EV={c['ev']:+.1%}"
        )
    lines.append("")
    lines.append(f"➡️ Tổng odds xiên: {total_odds:.2f}")
    lines.append(f"➡️ Xác suất thắng cả xiên: {total_p:.1%}")
    lines.append(f"➡️ EV xiên: {total_ev:+.1%}")
    if total_p < 0.05:
        lines.append("⚠️ Xác suất thắng xiên rất thấp (<5%) — chỉ nên đánh nhỏ 0.5–1% bankroll.")
    elif total_p < 0.15:
        lines.append("⚠️ Xiên rủi ro cao — nên đánh 1–2% bankroll.")
    return "\n".join(lines)

# ================= SOI KÈO THEO TÊN TRẬN =================
def _find_in_league(args):
    lg, keywords = args
    now_utc = datetime.now(timezone.utc)
    found = []
    for d in (0, 1, 2, 3):
        ds = (now_utc + timedelta(days=d)).strftime("%Y%m%d")
        sb = espn_scoreboard("soccer", lg, ds)
        for ev in sb.get("events") or []:
            comp = (ev.get("competitions") or [{}])[0]
            comps = comp.get("competitors") or []
            home = next((c for c in comps if c.get("homeAway") == "home"), {})
            away = next((c for c in comps if c.get("homeAway") == "away"), {})
            hn = (home.get("team") or {}).get("displayName", "")
            an = (away.get("team") or {}).get("displayName", "")
            hay = normalize(f"{hn} {an}")
            score = sum(1 for k in keywords if k in hay)
            if score >= max(1, len(keywords) - 1):
                found.append({
                    "sport": "soccer", "league": lg, "event": ev,
                    "home": hn, "away": an, "score": score,
                })
    return found

def find_match_by_name(query):
    q = normalize(query)
    keywords = [w for w in re.split(r"\W+", q) if len(w) >= 2 and w != "vs"]
    if not keywords:
        return None
    leagues = list(dict.fromkeys(MAJOR_SOCCER_ESPN + ["eng.2", "esp.2", "ita.2", "ger.2", "fra.2", "vleague"]))
    found = []
    try:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for part in ex.map(_find_in_league, [(lg, keywords) for lg in leagues]):
                found.extend(part)
    except Exception as e:
        print("FIND ERR:", e)
    if not found:
        return None
    found.sort(key=lambda x: (-x["score"], x["league"] not in MAJOR_SOCCER_ESPN))
    return found[0]

def analyze_one_match_espn(ev, lg):
    eid = ev.get("id")
    summ = espn_summary("soccer", lg, eid)
    quality, notes, ctx = assess_quality(summ, ev)
    odds = extract_espn_odds(summ)
    comp = (ev.get("competitions") or [{}])[0]
    comps = comp.get("competitors") or []
    home = next((c for c in comps if c.get("homeAway") == "home"), {})
    away = next((c for c in comps if c.get("homeAway") == "away"), {})
    hn = (home.get("team") or {}).get("displayName", "Home")
    an = (away.get("team") or {}).get("displayName", "Away")
    match = f"{hn} vs {an}"
    hp = 0.5 * ctx["h_rating"] + 0.3 * ctx["h_form"] + 0.2 * (1.0 if ctx["h_lineup"] else 0.85) - 0.04 * ctx["h_inj"]
    ap = 0.5 * ctx["a_rating"] + 0.3 * ctx["a_form"] + 0.2 * (1.0 if ctx["a_lineup"] else 0.85) - 0.04 * ctx["a_inj"]
    hl = max(0.3, min(3.0, 1.30 + 0.8 * (hp - ap) + 0.15))
    al = max(0.25, min(2.8, 1.10 + 0.8 * (ap - hp)))
    if odds and "1x2" in odds and all(k in odds["1x2"] for k in ("home", "draw", "away")):
        inv = [1 / odds["1x2"][k] for k in ("home", "draw", "away")]
        s = sum(inv)
        fh, fd, fa = [x / s for x in inv]
        hl, al = inverse_poisson(fh, fd, fa)
    ph, pd, pa = poisson_1x2(hl, al)
    picks = []
    if odds and "1x2" in odds:
        for k, pm, label in (("home", ph, hn), ("draw", pd, "Draw"), ("away", pa, an)):
            if k in odds["1x2"]:
                p = 0.65 * (1 / odds["1x2"][k]) + 0.35 * pm
                pk = make_pick(match, "football", "FT", "1X2", "FT", label, odds["1x2"][k], p, quality, notes, ctx, level=2)
                if pk: picks.append(pk)
    else:
        for _, pm, label in sorted((("home", ph, hn), ("draw", pd, "Draw"), ("away", pa, an)), key=lambda x: -x[1]):
            pk = make_pick(match, "football", "FT", "1X2", "FT", label, 0, pm, quality, notes, ctx, level=2)
            if pk: picks.append(pk)
    if odds and "ou" in odds:
        line = odds["ou"]["line"]
        po = poisson_over(hl + al, line)
        for k, pm, label in (("over", po, "Over"), ("under", 1 - po, "Under")):
            p = 0.65 * (1 / odds["ou"][k]) + 0.35 * pm
            pk = make_pick(match, "football", "FT", f"O/U {line}", "FT", label, odds["ou"][k], p, quality, notes, ctx, level=2)
            if pk: picks.append(pk)
    else:
        for line in (2.5, 3.5, 1.5):
            po = poisson_over(hl + al, line)
            for label, p in (("Over", po), ("Under", 1 - po)):
                pk = make_pick(match, "football", "FT", f"O/U {line}", "FT", label, 0, p, quality, notes, ctx, level=2)
                if pk: picks.append(pk)
    if odds and "hc" in odds:
        line = odds["hc"]["line"]
        phc = ah_home_win(hl, al, line)
        pac = ah_home_win(al, hl, -line)
        for k, pm, label in (("home", phc, hn), ("away", pac, an)):
            p = 0.65 * (1 / odds["hc"][k]) + 0.35 * pm
            pk = make_pick(match, "football", "FT", f"HDC {line:+.2f}", "FT", label, odds["hc"][k], p, quality, notes, ctx, level=2)
            if pk: picks.append(pk)
    else:
        for line in (round(hl - al, 2), -0.5, -1.5, 0.5):
            phc = ah_home_win(hl, al, line)
            pac = ah_home_win(al, hl, -line)
            for label, p in ((hn, phc), (an, pac)):
                pk = make_pick(match, "football", "FT", f"HDC {line:+.2f}", "FT", label, 0, p, quality, notes, ctx, level=2)
                if pk: picks.append(pk)
    return sorted(dedupe(picks), key=lambda x: (-x["p"], -x["ev"])), ctx, quality, notes, summ, hn, an

def format_soi_keo(match_info, query):
    ev = match_info["event"]
    lg = match_info["league"]
    picks, ctx, quality, notes, summ, hn, an = analyze_one_match_espn(ev, lg)
    dt = parse_iso(ev.get("date"))
    time_str = dt.astimezone(VN_TZ).strftime("%d/%m %H:%M VN") if dt else "?"
    state = espn_event_state(ev)
    state_str = {"pre": "chưa đá", "in": "đang đá", "post": "đã xong"}.get(state, state)

    lines = [f"🔍 SOI KÈO: {hn} vs {an}"]
    lines.append(f"Giải: {lg} | Thời gian: {time_str} | Trạng thái: {state_str}")
    lines.append("")
    lines.append(f"📊 PHÂN TÍCH ({quality}/5 yếu tố): {', '.join(notes)}")
    lines.append(f"• Phong độ: {hn} {ctx['h_form']:.2f} / {an} {ctx['a_form']:.2f}")
    lines.append(f"• Dự đoán ESPN: {hn} {ctx['h_rating']:.0%} / {an} {ctx['a_rating']:.0%}")
    if ctx["h_lineup_known"] or ctx["a_lineup_known"]:
        lines.append(f"• Đội hình: {hn} {ctx['h_lineup']} / {an} {ctx['a_lineup']}")
    if ctx["h_inj_known"] or ctx["a_inj_known"]:
        lines.append(f"• Chấn thương: {hn} {ctx['h_inj']} / {an} {ctx['a_inj']}")
    h2h = summ.get("headToHeadGames") or summ.get("h2h") or []
    if h2h:
        lines.append(f"• H2H: {len(h2h)} trận")
    lines.append("")

    if not picks:
        lines.append(f"⚠️ Không có kèo nào đạt odds ≥ {MIN_ODDS} cho trận này.")
        return "\n".join(lines)

    lines.append(f"🎯 KÈO WIN CAO NHẤT (odds ≥ {MIN_ODDS}, xếp theo Win giảm dần):")
    for i, p in enumerate(picks[:5], 1):
        est = " [ước lượng]" if p.get("estimated_odds") else ""
        lines.append(
            f"{i}. {p['market']} {p['pick']} @ {p['odds']:.2f}{est} "
            f"| Win={p['p']:.0%} | EV={p['ev']:+.1%} | Stake={p['stake']:.1%}"
        )
    best = picks[0]
    lines.append("")
    lines.append(f"💡 Gợi ý: chọn kèo #1 ({best['market']} {best['pick']} @ {best['odds']:.2f}) — "
                 f"Win {best['p']:.0%}, EV {best['ev']:+.1%}")
    if best["quality"] < 3:
        lines.append("⚠️ Chất lượng phân tích chưa cao (thiếu dữ liệu) — cân nhắc kỹ trước khi đánh.")
    return "\n".join(lines)

def do_soi_keo(chat_id, query):
    loading = send_loading(chat_id, f"🔍 Đang tìm và soi: {query}")
    match = find_match_by_name(query)
    if loading:
        delete_message(chat_id, loading)
    if not match:
        send_message(chat_id,
                     f"❌ Không tìm thấy trận khớp \"{query}\" trong 3 ngày tới.\n"
                     f"Thử nhập tên ngắn hơn (vd: Arsenal, Real Madrid, Man City).",
                     kb_menu_only())
        return
    msg = format_soi_keo(match, query)
    send_message(chat_id, msg, kb_menu_only())

# ================= LIVE RUNG =================
def _fetch_league_live(lg):
    out = []
    try:
        sb = espn_scoreboard("soccer", lg)
        league_name = lg
        li = sb.get("leagues") or []
        if li and isinstance(li, list):
            league_name = li[0].get("name") or lg
        for ev in sb.get("events") or []:
            if espn_event_state(ev) != "in":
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
            rem_half = max(1, 45 - minute) if period == 1 else rem
            diff = abs(hs - as_)
            rate = 0.034 if diff <= 1 else 0.024
            lam_rem = rate * rem
            lam_half = rate * rem_half
            p_one = 1.0 - math.exp(-lam_rem)
            p_half = 1.0 - math.exp(-lam_half)
            out.append({
                "id": ev.get("id"), "league": league_name, "league_slug": lg,
                "match": f"{hn} {hs}-{as_} {an}",
                "score": f"{hs}-{as_}", "minute": minute, "period": period,
                "rem": rem, "rem_half": rem_half,
                "p_one": p_one, "p_half": p_half,
                "p_075_rem": poisson_over(lam_rem, 0.75),
                "p_075_half": poisson_over(lam_half, 0.75),
            })
    except Exception:
        pass
    return out

def live_rung_scan():
    leagues = list(dict.fromkeys(LIVE_SOCCER_ESPN))
    results = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for part in ex.map(_fetch_league_live, leagues):
            results.extend(part)
    try:
        sb_all = espn_scoreboard("soccer", "all")
        for ev in sb_all.get("events") or []:
            if espn_event_state(ev) != "in":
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
            rem_half = max(1, 45 - minute) if period == 1 else rem
            diff = abs(hs - as_)
            rate = 0.034 if diff <= 1 else 0.024
            lam_rem = rate * rem
            lam_half = rate * rem_half
            p_one = 1.0 - math.exp(-lam_rem)
            p_half = 1.0 - math.exp(-lam_half)
            results.append({
                "id": ev.get("id"), "league": "All", "league_slug": "all",
                "match": f"{hn} {hs}-{as_} {an}",
                "score": f"{hs}-{as_}", "minute": minute, "period": period,
                "rem": rem, "rem_half": rem_half,
                "p_one": p_one, "p_half": p_half,
                "p_075_rem": poisson_over(lam_rem, 0.75),
                "p_075_half": poisson_over(lam_half, 0.75),
            })
    except Exception:
        pass

    seen = set()
    unique = []
    for it in results:
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        unique.append(it)
    unique.sort(key=lambda x: (-max(x["p_one"], x["p_half"]), x["minute"]))
    return unique

def format_live(items, title="🔴 KÈO RUNG TRỰC TIẾP (mọi giải)", min_prob=LIVE_MIN_PROB):
    items = [it for it in items if max(it["p_one"], it["p_half"]) >= min_prob]
    if not items:
        return title + f"\nKhông có trận live nào đạt ngưỡng ≥{min_prob:.0%} có thêm bàn."
    lines = [title + f" — ngưỡng ≥{min_prob:.0%} | odds rung ≥{MIN_ODDS}"]
    for it in items[:20]:
        lg = it.get("league") or it.get("league_slug") or ""
        fair_odd = round(1.0 / max(0.05, max(it["p_half"], 0.55)), 2)
        lines.append(
            f"• [{lg}] {it['match']} | {it['minute']}' | H{it['period']} còn {it['rem_half']}' "
            f"| P(+≥1 bàn cả trận)={it['p_one']:.0%} | P(+≥1 bàn H{it['period']})={it['p_half']:.0%} "
            f"| Rung H{it['period']} O0.5 ({it['p_half']:.0%}) @ ~{max(MIN_ODDS, fair_odd):.2f} "
            f"| O0.75 ({it['p_075_half']:.0%})"
        )
    return "\n".join(lines)

def live_watcher():
    while True:
        try:
            items = live_rung_scan()
            now = time.time()
            sent = STATE.get("live_sent", {})
            new_items = []
            for it in items:
                if max(it["p_one"], it["p_half"]) < LIVE_MIN_PROB:
                    continue
                key = f"{it['id']}|{it['period']}|{it['score']}"
                last = sent.get(key, 0)
                if now - last < LIVE_ALERT_COOLDOWN:
                    continue
                sent[key] = now
                new_items.append(it)
                if len(new_items) >= LIVE_MAX_ALERTS_PER_CYCLE:
                    break
            if new_items:
                STATE["live_sent"] = sent
                save_state(STATE)
                if TG_CHAT:
                    send_message(
                        TG_CHAT,
                        format_live(new_items, "🚨 KÈO RUNG TỰ ĐỘNG (MỌI GIẢI) — CÓ DẤU HIỆU THÊM BÀN ≥60%"),
                        kb_menu_only(),
                    )
        except Exception as e:
            print("LIVE WATCHER ERR:", e)
        time.sleep(LIVE_INTERVAL)

# ================= FORMAT & HANDLERS =================
def format_main(picks, title, level=0):
    if not picks:
        return title + f"\nHiện chưa có trận giải lớn nào có odds ≥ {MIN_ODDS} trong khung giờ quét."
    if level == 0:
        header = title + f"\n✅ CHUẨN BIGBET: odds≥{MIN_ODDS}, win≥60%, EV≥+2%, chất lượng ≥3/5"
    elif level == 1:
        header = title + f"\n⚠️ GẦN CHUẨN BIGBET: odds≥{MIN_ODDS}, win≥50%, EV≥0, chất lượng ≥2/5"
    else:
        header = title + f"\n📌 KÈO THAM KHẢO (odds bắt buộc ≥{MIN_ODDS}) — chọn tỉ lệ win cao nhất; [ước lượng] = odds mô hình"
    lines = [header]
    for a in picks[:12]:
        q = a.get("quality", 0)
        notes = ", ".join(a.get("notes") or [])
        est = " [ước lượng]" if a.get("estimated_odds") else ""
        lines.append(
            f"• {a['match']} | {a['period']} {a['market']} {a['pick']} @ {a['odds']:.2f}{est} "
            f"| Win={a['p']:.0%} | EV={a['ev']:+.1%} | Stake={a['stake']:.1%} "
            f"| CL={q}/5 [{notes}]"
        )
    return "\n".join(lines)

def handle_update(upd):
    if "message" in upd:
        msg = upd["message"]
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        text_l = text.lower()
        if text_l.startswith("/start") or text_l.startswith("/menu"):
            STATE.get("awaiting", {}).pop(str(chat_id), None)
            save_state(STATE)
            send_root(chat_id)
            return
        if text_l == "/live":
            send_message(chat_id, "⏳ Đang quét live mọi giải...")
            send_message(chat_id, format_live(live_rung_scan()), kb_menu_only())
            return
        if STATE.get("awaiting", {}).get(str(chat_id)):
            STATE["awaiting"].pop(str(chat_id), None)
            save_state(STATE)
            do_soi_keo(chat_id, text)
            return
    elif "callback_query" in upd:
        cq = upd["callback_query"]
        cid = cq["id"]
        chat_id = cq["message"]["chat"]["id"]
        old_mid = cq["message"]["message_id"]
        data = cq.get("data") or ""
        answer_cb(cid)

        delete_message(chat_id, old_mid)
        STATE.get("menus", {}).pop(str(chat_id), None)
        STATE.get("awaiting", {}).pop(str(chat_id), None)
        save_state(STATE)

        if data == "m:root":
            send_root(chat_id)
        elif data == "m:fb":
            send_fb_menu(chat_id)
        elif data == "m:bb":
            send_bb_menu(chat_id)
        elif data == "fb:main":
            loading = send_loading(chat_id, "⏳ Đang soi kỹ kèo chính bóng đá (odds ≥ 1.70)...")
            picks, lvl = get_soccer_main_with_fallback(days=1)
            if loading:
                delete_message(chat_id, loading)
            send_message(chat_id, format_main(picks, "⚽ KÈO CHÍNH BÓNG ĐÁ", lvl), kb_menu_only())
        elif data == "fb:live":
            loading = send_loading(chat_id, "⏳ Đang quét kèo rung live mọi giải...")
            items = live_rung_scan()
            if loading:
                delete_message(chat_id, loading)
            send_message(chat_id, format_live(items, "🔴 KÈO RUNG LIVE (mọi giải)"), kb_menu_only())
        elif data == "fb:parlay":
            send_parlay_menu(chat_id)
        elif data in ("fb:p3", "fb:p4", "fb:p5"):
            n = {"fb:p3": 3, "fb:p4": 4, "fb:p5": 5}[data]
            loading = send_loading(chat_id, f"⏳ Đang tìm tổ hợp xiên {n}...")
            try:
                msg = format_parlay(n)
            except Exception as e:
                print("PARLAY ERR:", e)
                msg = f"❌ Lỗi khi tạo xiên {n}: {e}"
            if loading:
                delete_message(chat_id, loading)
            send_message(chat_id, msg, kb_menu_only())
        elif data == "fb:soi":
            STATE.setdefault("awaiting", {})[str(chat_id)] = True
            save_state(STATE)
            send_message(
                chat_id,
                "🔍 Nhập tên trận muốn soi (vd: Arsenal vs Chelsea, hoặc chỉ Arsenal):",
                kb_menu_only(),
            )
        elif data == "bb:main":
            loading = send_loading(chat_id, "⏳ Đang soi kỹ kèo chính bóng rổ (odds ≥ 1.70)...")
            picks, lvl = get_basketball_main_with_fallback(days=1)
            if loading:
                delete_message(chat_id, loading)
            send_message(chat_id, format_main(picks, "🏀 KÈO CHÍNH BÓNG RỔ", lvl), kb_menu_only())

def telegram_loop():
    while True:
        try:
            offset = int(STATE.get("offset", 0))
            r = S.get(
                f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 25,
                        "allowed_updates": json.dumps(["message", "callback_query"])},
                timeout=35,
            )
            if r.ok:
                data = r.json()
                for upd in data.get("result", []):
                    handle_update(upd)
                    STATE["offset"] = upd["update_id"] + 1
                    save_state(STATE)
        except Exception as e:
            print("POLL ERR:", e)
            time.sleep(3)

def main():
    print("Bot started. Odds tối thiểu 1.70 bắt buộc. Có Xiên 3/4/5 và Soi kèo theo tên.")
    threading.Thread(target=telegram_loop, daemon=True).start()
    threading.Thread(target=live_watcher, daemon=True).start()
    while True:
        time.sleep(60)

if __name__ == "__main__":
    main()
