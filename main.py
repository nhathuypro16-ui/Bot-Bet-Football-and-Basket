#!/usr/bin/env python3
"""
Bot Telegram soi kèo v2 - săn kèo có giá tốt (value betting).

Nguyên lý: giá Pinnacle sau khi bỏ lãi nhà cái = xác suất "công bằng".
Kèo chỉ đáng vào khi một nhà khác trả CAO HƠN mức công bằng đó.

Biến môi trường:
  TELEGRAM_TOKEN      bắt buộc
  TELEGRAM_CHAT_ID    chat nhận cảnh báo tự động (group giữ nguyên dấu -)
  ODDS_API_KEY        bắt buộc cho kèo chính / xiên / soi value
  MY_BOOKS            nhà bạn thật sự cược được, vd "onexbet,marathonbet" (xem /nha)
  ODDS_REGIONS        mặc định "eu"
  ALLOWED_CHAT_IDS    vd "123,-100456" để người lạ không đốt credit của bạn
  MAX_LEAGUES         số giải tối đa mỗi lần quét (mặc định 12)
  CACHE_TTL           giây giữ odds trong bộ nhớ (mặc định 300)
  AUTO_SCAN_MINUTES   tự quét value và báo về chat (0 = tắt)
  CLV_TRACK           1 = lấy giá sát giờ đá để chấm chất lượng kèo (tốn credit, mặc định 0)
  QUOTA_RESERVE       credit còn dưới mức này thì dừng các việc tự động
  REPORT_HOUR         giờ VN gửi tổng kết ngày hôm trước (mặc định 13)
  LIVE_MIN_XG         hạ xuống nếu muốn nhiều cảnh báo rung hơn (mặc định 2.8)
"""
import difflib
import html
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import requests


# ================= CONFIG =================
def _env(name, default=""):
    return os.environ.get(name, default).strip().strip('"').strip("'")


def _env_int(name, default):
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _chat_id(s):
    s = re.sub(r"[^\d-]", "", s or "")
    return s if re.fullmatch(r"-?\d+", s) else ""


TG_TOKEN = _env("TELEGRAM_TOKEN")
if TG_TOKEN.lower().startswith("bot"):
    TG_TOKEN = TG_TOKEN[3:]
TG_CHAT = _chat_id(_env("TELEGRAM_CHAT_ID"))
ALLOWED = {_chat_id(x) for x in _env("ALLOWED_CHAT_IDS").split(",") if _chat_id(x)}
ODDS_API_KEY = _env("ODDS_API_KEY")
ODDS_REGIONS = _env("ODDS_REGIONS") or "eu"
PROP_REGIONS = _env("PROP_REGIONS") or "us,eu"
MY_BOOKS = {x.strip().lower() for x in _env("MY_BOOKS").split(",") if x.strip()}

MIN_ODDS = 1.70
MAX_ODDS = 6.00
MAX_STAKE = 0.08
KELLY_FRAC = 0.25
PARLAY_MAX_STAKE = 0.02
MIN_EV = 0.02             # so trực tiếp cùng kèo với Pinnacle
MIN_EV_SOFT = 0.04        # suy từ mô hình / trung bình thị trường -> đòi cao hơn
MAX_EV = 0.15             # lệch quá lớn thường là giá lỗi hoặc giá cũ
MAX_PRICE_AGE = 3600
MIN_CONSENSUS_BOOKS = 4
DC_RHO = -0.08            # hiệu chỉnh Dixon-Coles cho tỷ số thấp
MATRIX_N = 10

MAX_LEAGUES = _env_int("MAX_LEAGUES", 12)
CACHE_TTL = _env_int("CACHE_TTL", 300)
AUTO_SCAN_MINUTES = _env_int("AUTO_SCAN_MINUTES", 0)
CLV_TRACK = _env_int("CLV_TRACK", 0) == 1   # tốn credit, nên mặc định tắt
QUOTA_RESERVE = _env_int("QUOTA_RESERVE", 50)
CLOSE_WINDOW = 10 * 60
PROP_MAX_GAMES = 3

LIVE_INTERVAL = 90
LIVE_FULL_SWEEP_EVERY = 5
try:
    LIVE_MIN_XG = float(_env("LIVE_MIN_XG") or 2.8)
except ValueError:
    LIVE_MIN_XG = 2.8
REPORT_HOUR = _env_int("REPORT_HOUR", 13)
LIVE_SHOW_MIN_P = 0.45
LIVE_SHOW_MAX = 8
SETTLE_INTERVAL = 30
LIVE_MIN_EV = 0.05
LIVE_MAX_ALERTS = 5
DEFAULT_XG = 2.7

SHARP = "pinnacle"
EXCHANGES = {"betfair_ex_eu", "betfair_ex_uk", "betfair_ex_au", "matchbook", "smarkets"}
EXCHANGE_COMMISSION = 0.05

STATE_FILE = "bot_state.json"
VN_TZ = timezone(timedelta(hours=7))

# Xếp theo độ ưu tiên: MAX_LEAGUES cắt từ cuối danh sách
SOCCER_SPORTS = [x for x in _env("SOCCER_SPORTS").split(",") if x] or [
    "soccer_uefa_champs_league", "soccer_epl", "soccer_spain_la_liga",
    "soccer_italy_serie_a", "soccer_germany_bundesliga", "soccer_france_ligue_one",
    "soccer_uefa_europa_league", "soccer_uefa_europa_conference_league",
    "soccer_efl_champ", "soccer_netherlands_eredivisie", "soccer_portugal_primeira_liga",
    "soccer_turkey_super_league", "soccer_belgium_first_div", "soccer_brazil_campeonato",
    "soccer_argentina_primera_division", "soccer_usa_mls", "soccer_japan_j_league",
    "soccer_korea_kleague1", "soccer_australia_aleague", "soccer_saudi_arabia_pro_league",
    "soccer_fa_cup", "soccer_england_efl_cup", "soccer_germany_bundesliga2",
    "soccer_italy_serie_b", "soccer_spain_segunda_division", "soccer_france_ligue_two",
    "soccer_spl", "soccer_mexico_ligamx", "soccer_england_league1", "soccer_england_league2",
]
BASKET_SPORTS = ["basketball_nba", "basketball_euroleague", "basketball_ncaab",
                 "basketball_nbl", "basketball_wnba"]

ESPN_SLUG = {
    "soccer_epl": "eng.1", "soccer_efl_champ": "eng.2", "soccer_england_league1": "eng.3",
    "soccer_england_league2": "eng.4", "soccer_fa_cup": "eng.fa",
    "soccer_england_efl_cup": "eng.league_cup", "soccer_spain_la_liga": "esp.1",
    "soccer_spain_segunda_division": "esp.2", "soccer_italy_serie_a": "ita.1",
    "soccer_italy_serie_b": "ita.2", "soccer_germany_bundesliga": "ger.1",
    "soccer_germany_bundesliga2": "ger.2", "soccer_france_ligue_one": "fra.1",
    "soccer_france_ligue_two": "fra.2", "soccer_netherlands_eredivisie": "ned.1",
    "soccer_portugal_primeira_liga": "por.1", "soccer_turkey_super_league": "tur.1",
    "soccer_belgium_first_div": "bel.1", "soccer_spl": "sco.1",
    "soccer_brazil_campeonato": "bra.1", "soccer_argentina_primera_division": "arg.1",
    "soccer_usa_mls": "usa.1", "soccer_mexico_ligamx": "mex.1",
    "soccer_japan_j_league": "jpn.1", "soccer_korea_kleague1": "kor.1",
    "soccer_australia_aleague": "aus.1", "soccer_saudi_arabia_pro_league": "ksa.1",
    "soccer_uefa_champs_league": "uefa.champions", "soccer_uefa_europa_league": "uefa.europa",
    "soccer_uefa_europa_conference_league": "uefa.europa.conf",
    "basketball_nba": "nba", "basketball_ncaab": "mens-college-basketball",
    "basketball_wnba": "wnba",
}

LIVE_LEAGUES = [
    "eng.1", "eng.2", "eng.3", "eng.4", "eng.5", "eng.fa", "eng.league_cup",
    "esp.1", "esp.2", "esp.copa_del_rey", "ita.1", "ita.2", "ita.coppa_italia",
    "ger.1", "ger.2", "ger.dfb_pokal", "fra.1", "fra.2", "fra.coupe_de_france",
    "ned.1", "ned.2", "por.1", "por.2", "bel.1", "tur.1", "gre.1", "sco.1", "sco.2",
    "wal.1", "irl.1", "aut.1", "sui.1", "pol.1", "cze.1", "hun.1", "rom.1", "bul.1",
    "srb.1", "cro.1", "svn.1", "svk.1", "ukr.1", "rus.1", "isr.1", "den.1", "nor.1",
    "swe.1", "fin.1", "isl.1", "bra.1", "bra.2", "arg.1", "arg.2", "chi.1", "col.1",
    "per.1", "uru.1", "par.1", "ecu.1", "ven.1", "bol.1", "usa.1", "usa.2", "mex.1",
    "mex.2", "crc.1", "hon.1", "jpn.1", "jpn.2", "kor.1", "kor.2", "chn.1", "chn.2",
    "ksa.1", "uae.1", "qat.1", "ind.1", "tha.1", "vleague", "aus.1", "uefa.champions",
    "uefa.europa", "uefa.europa.conf", "uefa.champions_qual", "uefa.europa_qual",
    "uefa.europa.conf_qual", "afc.champions", "caf.champions", "concacaf.champions",
]

S = requests.Session()
S.headers.update({"User-Agent": "Mozilla/5.0", "Accept": "application/json"})


def log(*a):
    msg = " ".join(str(x) for x in a)
    for secret in (TG_TOKEN, ODDS_API_KEY):
        if secret:
            msg = msg.replace(secret, "***")
    print(datetime.now(VN_TZ).strftime("%H:%M:%S"), msg, flush=True)


# ================= THỜI GIAN / TÊN ĐỘI =================
def parse_ts(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fmt_time(ts):
    return datetime.fromtimestamp(ts, VN_TZ).strftime("%d/%m %H:%M")


def cutoff_ts(hour, days=1):
    now = datetime.now(VN_TZ)
    cut = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now >= cut:
        cut += timedelta(days=1)
    return (cut + timedelta(days=days - 1)).timestamp()


def is_upcoming(ev, hour, days=1):
    ts = parse_ts(ev.get("commence_time"))
    return bool(ts) and time.time() + 60 < ts <= cutoff_ts(hour, days)


def normalize(s):
    s = unicodedata.normalize("NFD", str(s or ""))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return s.lower().replace("đ", "d")


NOISE = {"and", "fc", "cf", "sc", "afc", "club", "de", "cd", "ac", "sk", "fk", "bk", "if"}
ALIASES = {
    "mu": "manchester united", "man utd": "manchester united", "man united": "manchester united",
    "man city": "manchester city", "spurs": "tottenham", "psg": "paris saint germain",
    "barca": "barcelona", "juve": "juventus", "wolves": "wolverhampton",
    "inter": "inter milan", "atletico": "atletico madrid", "bayern": "bayern munich",
}


def name_tokens(s):
    toks = re.findall(r"[a-z0-9]+", normalize(s))
    return [t for t in toks if t not in NOISE] or toks


def name_score(query, team):
    q = normalize(query).strip()
    qt, tt = name_tokens(ALIASES.get(q, q)), name_tokens(team)
    if not qt or not tt:
        return 0.0
    if qt == tt:
        return 1.0
    if all(any(w.startswith(x) for w in tt) for x in qt):
        return max(0.85, 0.97 - 0.02 * abs(len(tt) - len(qt)))
    # mỗi từ gõ vào đều phải khớp một từ trong tên đội (chịu được lỗi chính tả nhẹ)
    worst = min(max(difflib.SequenceMatcher(None, x, w).ratio() for w in tt) for x in qt)
    return worst * 0.95


def pair_score(a, b, home, away):
    return max(min(name_score(a, home), name_score(b, away)),
               min(name_score(a, away), name_score(b, home)))


def query_score(query, home, away):
    parts = [p.strip() for p in re.split(r"\s+(?:vs\.?|v|-|–|gặp)\s+", query, flags=re.I) if p.strip()]
    if len(parts) >= 2:
        return pair_score(parts[0], parts[1], home, away)
    if not parts:
        return 0.0
    return max(name_score(parts[0], home), name_score(parts[0], away))


# ================= STATE =================
LOCK = threading.RLock()


def load_state():
    base = {"offset": 0, "live_sent": {}, "menus": {}, "awaiting": {},
            "log": {}, "xg": {}, "bankroll": {}, "auto_sent": {},
            "live_bets": {}, "tickets": {}, "reported": {}, "last_chat": ""}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            base.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        log("STATE hỏng, tạo mới:", e)
    return base


STATE = load_state()


def save_state():
    with LOCK:
        try:
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(STATE, f, ensure_ascii=False, indent=1)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            log("SAVE ERR:", e)


# ================= THE ODDS API =================
class OddsAPI:
    BASE = "https://api.the-odds-api.com/v4"

    def __init__(self, key):
        self.key = key
        self.cache = {}
        self.locks = {}
        self.remaining = None
        self.last_error = ""
        self.books_seen = set()

    def low_quota(self):
        return self.remaining is not None and self.remaining <= QUOTA_RESERVE

    def _get(self, path, **params):
        params["apiKey"] = self.key
        for attempt in range(3):
            try:
                r = S.get(self.BASE + path, params=params, timeout=20)
                left = r.headers.get("x-requests-remaining")
                if left is not None:
                    self.remaining = int(float(left))
                if r.status_code == 200:
                    return r.json()
                self.last_error = f"HTTP {r.status_code}: {r.text[:160]}"
                if r.status_code != 429 and r.status_code < 500:
                    break
            except (requests.RequestException, ValueError) as e:
                self.last_error = str(e).replace(self.key, "***")[:160]
            time.sleep(1 + attempt)
        log("ODDS API", path, self.last_error)
        return None

    def _cached(self, key, ttl, fn):
        with LOCK:
            key_lock = self.locks.setdefault(key, threading.Lock())
        with key_lock:
            hit = self.cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            data = fn()
            if data is not None:
                self.cache[key] = (time.time(), data)
            return data

    def sports(self):
        def fetch():
            d = self._get("/sports/")
            if not isinstance(d, list):
                return None
            return {s["key"]: s.get("title", s["key"]) for s in d
                    if s.get("active") and not s.get("has_outrights")}
        return self._cached("sports", 3600, fetch)

    def events(self, sport):
        """Miễn phí: dùng để biết giải nào có trận trước khi tốn credit."""
        return self._cached(("ev", sport), 600, lambda: self._get(f"/sports/{sport}/events"))

    def odds(self, sport, markets="h2h,spreads,totals", ttl=CACHE_TTL):
        data = self._cached(("odds", sport, markets), ttl, lambda: self._get(
            f"/sports/{sport}/odds/", regions=ODDS_REGIONS, markets=markets, oddsFormat="decimal"))
        for ev in data or []:
            self.books_seen.update(b.get("key") for b in ev.get("bookmakers") or [])
        return data

    def event_odds(self, sport, eid, markets, regions=None):
        regions = regions or ODDS_REGIONS
        data = self._cached(("eo", eid, markets, regions), CACHE_TTL, lambda: self._get(
            f"/sports/{sport}/events/{eid}/odds", regions=regions, markets=markets,
            oddsFormat="decimal"))
        self.books_seen.update(b.get("key") for b in (data or {}).get("bookmakers") or [])
        return data


API = OddsAPI(ODDS_API_KEY)


# ================= TOÁN KÈO =================
def poisson_pmf(k, lam):
    return math.exp(-lam) * lam ** k / math.factorial(k)


def power_devig(prices):
    """Bỏ lãi nhà cái kiểu lũy thừa (đỡ thiên lệch cửa dưới hơn chia đều)."""
    inv = [1.0 / p for p in prices]
    lo, hi = 0.2, 5.0
    for _ in range(60):
        k = (lo + hi) / 2
        if sum(x ** k for x in inv) > 1:
            lo = k
        else:
            hi = k
    probs = [x ** k for x in inv]
    total = sum(probs)
    return [p / total for p in probs]


@lru_cache(maxsize=4096)
def score_matrix(lh, la):
    ph = [poisson_pmf(i, lh) for i in range(MATRIX_N + 1)]
    pa = [poisson_pmf(i, la) for i in range(MATRIX_N + 1)]
    m = [[x * y for y in pa] for x in ph]
    m[0][0] *= 1 - lh * la * DC_RHO
    m[0][1] *= 1 + lh * DC_RHO
    m[1][0] *= 1 + la * DC_RHO
    m[1][1] *= 1 - DC_RHO
    total = sum(map(sum, m))
    return tuple((i, j, m[i][j] / total) for i in range(MATRIX_N + 1) for j in range(MATRIX_N + 1))


def _margin(market, side, line, i, j):
    if market == "h2h":
        won = {"home": i > j, "draw": i == j, "away": i < j}[side]
        return 1 if won else -1
    if market == "dnb":
        return i - j if side == "home" else j - i
    if market == "totals":
        return i + j - line if side == "over" else line - i - j
    if market == "spreads":                      # line = kèo chấp của đội nhà
        return i - j + line if side == "home" else j - i - line
    both = i > 0 and j > 0                       # btts
    return 1 if (side == "yes") == both else -1


def win_loss(mat, market, side, line):
    """Phần tiền thắng / thua kỳ vọng (đã xử lý hòa kèo và kèo 1/4)."""
    lines = [line]
    if line is not None and abs((line * 4) % 2 - 1) < 1e-9:
        lines = [line - 0.25, line + 0.25]
    win = loss = 0.0
    for ln in lines:
        for i, j, p in mat:
            m = _margin(market, side, ln, i, j)
            if m > 1e-9:
                win += p
            elif m < -1e-9:
                loss += p
    return win / len(lines), loss / len(lines)


def model_q(mat, market, side, line):
    win, loss = win_loss(mat, market, side, line)
    return win / (win + loss) if win + loss > 0 else 0.0


def fit_goals(q1x2, totals):
    """Tìm số bàn kỳ vọng 2 đội khớp nhất với giá 1X2 + tài xỉu của thị trường."""
    def err(lh, la):
        mat = score_matrix(round(lh, 3), round(la, 3))
        e = sum((win_loss(mat, "h2h", s, None)[0] - t) ** 2
                for s, t in zip(("home", "draw", "away"), q1x2))
        return e + sum((model_q(mat, "totals", "over", ln) - q) ** 2 for ln, q in totals)

    lh, la, step = 1.4, 1.1, 0.4
    best = err(lh, la)
    while step > 0.004:
        moved = False
        for dh, da in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
            nh = min(5.0, max(0.15, lh + dh * step))
            na = min(5.0, max(0.15, la + da * step))
            v = err(nh, na)
            if v < best - 1e-12:
                lh, la, best, moved = nh, na, v, True
        if not moved:
            step /= 2
    return lh, la


def kelly_full(q, price):
    return max(0.0, (q * price - 1) / (price - 1)) if price > 1 else 0.0


# ================= ĐỌC ODDS =================
MARKET_MAP = {
    "h2h": "h2h", "totals": "totals", "alternate_totals": "totals",
    "spreads": "spreads", "alternate_spreads": "spreads", "draw_no_bet": "dnb",
    "btts": "btts", "totals_h1": "totals_h1", "spreads_h1": "spreads_h1",
    "totals_q1": "totals_q1", "alternate_totals_corners": "corners",
    "alternate_totals_cards": "cards",
}
PROP_VN = {"player_points": "điểm", "player_rebounds": "rebound", "player_assists": "kiến tạo"}


def collect_quotes(ev):
    """(market, line) -> nhà -> {cửa: giá}"""
    home, away = ev.get("home_team"), ev.get("away_team")
    quotes, updated = {}, {}
    for b in ev.get("bookmakers") or []:
        book = b.get("key")
        for m in b.get("markets") or []:
            key = m.get("key", "")
            base = "prop" if key.startswith("player_") else MARKET_MAP.get(key)
            if not base:
                continue
            ts = parse_ts(m.get("last_update") or b.get("last_update"))
            for o in m.get("outcomes") or []:
                name, price, point = o.get("name"), o.get("price"), o.get("point")
                if not price or price <= 1:
                    continue
                low = str(name).lower()
                market, line, side = base, None, None
                if base == "prop" or base.startswith("totals") or base in ("corners", "cards"):
                    if point is None or low not in ("over", "under"):
                        continue
                    line, side = float(point), low
                    if base == "prop":
                        market = f"prop|{key}|{o.get('description', '')}"
                elif base.startswith("spreads"):
                    if point is None or name not in (home, away):
                        continue
                    side = "home" if name == home else "away"
                    line = (float(point) if side == "home" else -float(point)) + 0.0
                elif base == "btts":
                    side = low if low in ("yes", "no") else None
                else:
                    side = "home" if name == home else "away" if name == away else \
                        "draw" if low == "draw" else None
                if side:
                    quotes.setdefault((market, line), {}).setdefault(book, {})[side] = float(price)
                    updated[(market, line, book)] = ts
    return quotes, updated


def reference(books):
    """Xác suất công bằng cho một kèo: ưu tiên Pinnacle, sau đó trung vị nhiều nhà."""
    sides = sorted(set().union(*(set(v) for v in books.values()))) if books else []
    if len(sides) < 2:
        return None
    sharp = books.get(SHARP)
    if sharp and all(s in sharp for s in sides):
        return dict(zip(sides, power_devig([sharp[s] for s in sides]))), "Pinnacle"
    full = [power_devig([v[s] for s in sides]) for b, v in books.items()
            if b not in EXCHANGES and all(s in v for s in sides)]
    if len(full) < MIN_CONSENSUS_BOOKS:
        return None
    med = [statistics.median(col) for col in zip(*full)]
    return {s: m / sum(med) for s, m in zip(sides, med)}, f"TB {len(full)} nhà"


def _main_line(refs, market, side):
    lines = [(abs(r[0][side] - 0.5), k[1]) for k, r in refs.items()
             if k[0] == market and r and r[1] == "Pinnacle" and side in r[0]]
    return min(lines)[1] if lines else None


def price_book(ev, sport_key):
    quotes, updated = collect_quotes(ev)
    refs = {k: reference(v) for k, v in quotes.items()}
    model = None
    h2h = refs.get(("h2h", None))
    if sport_key.startswith("soccer") and h2h and {"home", "draw", "away"} <= set(h2h[0]):
        tots = [(k[1], r[0]["over"]) for k, r in refs.items()
                if k[0] == "totals" and r and "over" in r[0]]
        tots.sort(key=lambda x: abs(x[1] - 0.5))
        if tots:
            q = h2h[0]
            lh, la = fit_goals((q["home"], q["draw"], q["away"]), tots[:4])
            main_total = _main_line(refs, "totals", "over")
            main_spread = _main_line(refs, "spreads", "home")
            model = {
                "lh": lh, "la": la, "mat": score_matrix(round(lh, 3), round(la, 3)),
                "main_total": main_total if main_total is not None else tots[0][0],
                "main_spread": main_spread if main_spread is not None else -round((lh - la) * 4) / 4,
            }

    def fair(key):
        market, line = key
        ref = refs.get(key)
        if ref and ref[1] == "Pinnacle":
            return ref
        if model and market in ("totals", "spreads", "dnb"):
            anchor = {"totals": model["main_total"], "spreads": model["main_spread"]}.get(market)
            if anchor is None or abs(line - anchor) <= 0.75:
                sides = ("over", "under") if market == "totals" else ("home", "away")
                return {s: model_q(model["mat"], market, s, line) for s in sides}, "mô hình"
        return ref

    return quotes, updated, model, fair


def book_allowed(book):
    return book in MY_BOOKS if MY_BOOKS else book not in EXCHANGES


def net_price(book, price):
    return 1 + (price - 1) * (1 - EXCHANGE_COMMISSION) if book in EXCHANGES else price


def make_label(market, line, side, home, away):
    team = {"home": home, "away": away}
    if market == "h2h":
        return "Hòa" if side == "draw" else f"{team[side]} thắng"
    if market == "dnb":
        return f"{team[side]} (hòa hoàn tiền)"
    if market == "btts":
        return "Hai đội cùng ghi bàn: " + ("Có" if side == "yes" else "Không")
    prefix = "Hiệp 1: " if market.endswith("_h1") else "Quý 1: " if market.endswith("_q1") else ""
    if market.startswith("spreads"):
        pt = (line if side == "home" else -line) + 0.0
        return f"{prefix}{team[side]} chấp {pt:+g}"
    ou = "Tài" if side == "over" else "Xỉu"
    if market.startswith("prop|"):
        _, key, player = market.split("|", 2)
        return f"{player}: {ou} {line:g} {PROP_VN.get(key, key)}"
    prefix = {"corners": "Phạt góc ", "cards": "Thẻ "}.get(market, prefix)
    return f"{prefix}{ou} {line:g}"


def analyze_event(ev, sport_key):
    quotes, updated, model, fair = price_book(ev, sport_key)
    home, away = ev.get("home_team", "?"), ev.get("away_team", "?")
    start = parse_ts(ev.get("commence_time")) or 0
    cands, now = [], time.time()
    for key, books in quotes.items():
        ref = fair(key)
        if not ref:
            continue
        market, line = key
        probs, source = ref
        thr = MIN_EV if source == "Pinnacle" else MIN_EV_SOFT
        for side, q in probs.items():
            offers = {}
            for book, prices in books.items():
                ts = updated.get((market, line, book))
                if side in prices and book_allowed(book) and not (ts and now - ts > MAX_PRICE_AGE):
                    offers[book] = net_price(book, prices[side])
            if not offers or q <= 0:
                continue
            book = max(offers, key=offers.get)
            price = offers[book]
            exposure = 1.0
            if model and market in ("totals", "spreads", "dnb"):
                exposure = sum(win_loss(model["mat"], market, side, line))
            ev_now = exposure * (q * price - 1)
            if not MIN_ODDS <= price <= MAX_ODDS or ev_now > MAX_EV or exposure <= 0:
                continue
            value = ev_now >= thr
            cands.append({
                "event_id": ev.get("id"), "sport_key": sport_key, "match": f"{home} vs {away}",
                "start": start, "market": market, "line": line, "side": side,
                "label": make_label(market, line, side, home, away),
                "home": home, "away": away,
                "price": price, "book": book, "offers": offers, "q": q, "ev": ev_now,
                "exposure": exposure, "thr": thr, "source": source, "value": value,
                "target": (1 + thr / exposure) / q,
                "stake": min(MAX_STAKE, kelly_full(q, price) * KELLY_FRAC) if value else 0.0,
            })
    return cands, model


# ================= QUÉT =================
def remember_xg(ev, model):
    if model:
        with LOCK:
            STATE["xg"][ev.get("id")] = {
                "h": ev.get("home_team"), "a": ev.get("away_team"),
                "xg": round(model["lh"] + model["la"], 2),
                "start": parse_ts(ev.get("commence_time")) or 0}


def scan(sports, hour, days=1):
    active = API.sports()
    if active is None:
        return {"error": f"Odds API lỗi: {API.last_error}"}
    keys = [k for k in sports if k in active]
    with ThreadPoolExecutor(max_workers=6) as ex:
        events = dict(zip(keys, ex.map(API.events, keys)))
    busy = [k for k in keys if any(is_upcoming(e, hour, days) for e in events[k] or [])]
    result = {"cands": [], "games": 0, "leagues": 0, "failed": 0,
              "skipped": max(0, len(busy) - MAX_LEAGUES)}
    for sk in busy[:MAX_LEAGUES]:
        data = API.odds(sk)
        if data is None:
            result["failed"] += 1
            continue
        result["leagues"] += 1
        for ev in data:
            if not is_upcoming(ev, hour, days):
                continue
            result["games"] += 1
            try:
                cands, model = analyze_event(ev, sk)
                remember_xg(ev, model)
                result["cands"] += cands
            except Exception as e:
                log("ANALYZE ERR:", ev.get("id"), repr(e))
    with LOCK:
        STATE["xg"] = {k: v for k, v in STATE["xg"].items() if v["start"] > time.time() - 6 * 3600}
    save_state()
    return result


def top_value(cands, per_match=1, limit=8):
    out, count = [], {}
    for c in sorted((c for c in cands if c["value"]), key=lambda c: (-c["stake"], -c["ev"])):
        if count.get(c["event_id"], 0) < per_match:
            out.append(c)
            count[c["event_id"]] = count.get(c["event_id"], 0) + 1
        if len(out) >= limit:
            break
    return out


def watch_list(cands, exclude, limit=5):
    out, seen = [], set(exclude)
    for c in sorted((c for c in cands if not c["value"] and c["ev"] >= -0.025), key=lambda c: -c["ev"]):
        if c["event_id"] not in seen:
            out.append(c)
            seen.add(c["event_id"])
        if len(out) >= limit:
            break
    return out


# ================= NHẬT KÝ & CLV =================
def pick_key(c):
    return f"{c['event_id']}|{c['market']}|{c['line']}|{c['side']}"


def log_picks(picks):
    with LOCK:
        for c in picks:
            STATE["log"].setdefault(pick_key(c), {
                k: c[k] for k in ("event_id", "sport_key", "match", "home", "away", "label",
                                  "market", "line", "side", "price", "book", "ev", "start")})
        if len(STATE["log"]) > 2000:
            keep = sorted(STATE["log"].items(), key=lambda kv: kv[1]["start"])[-2000:]
            STATE["log"] = dict(keep)
    save_state()


def clv_job():
    now = time.time()
    with LOCK:
        due = [v for v in STATE["log"].values()
               if not v.get("tried") and 0 < v["start"] - now <= CLOSE_WINDOW]
    if not due or API.low_quota():
        return
    for sk in {v["sport_key"] for v in due}:
        data = API.odds(sk, ttl=60)
        if data is None:
            continue
        by_id = {e.get("id"): e for e in data}
        for v in (x for x in due if x["sport_key"] == sk):
            ev = by_id.get(v["event_id"])
            ref = price_book(ev, sk)[3]((v["market"], v["line"])) if ev else None
            with LOCK:
                v["tried"] = True
                if ref and v["side"] in ref[0]:
                    v["close_q"] = ref[0][v["side"]]
    save_state()


def format_stats():
    with LOCK:
        picks = list(STATE["log"].values())
        live = [b for b in STATE["live_bets"].values() if b["result"] in ("win", "loss")]
    closed = [p for p in picks if p.get("close_q")]
    lines = header("📊", "HIỆU QUẢ BOT")
    graded = [p for p in picks if p.get("result") in ("win", "loss", "push")]
    if live:
        lines += ["🔴 <b>Kèo rung (14 ngày)</b>"] + score_block(live) + [""]
    if graded:
        lines += ["⚽🏀 <b>Kèo trước trận</b>"] + score_block(graded) + \
                 [f"💵 {sum(p['units'] for p in graded):+.2f} đơn vị", ""]
    lines.append(f"📌 Đã gợi ý {len(picks)} kèo · chấm CLV {len(closed)}")
    if closed:
        clv = [p["price"] * p["close_q"] - 1 for p in closed]
        lines += [f"📈 CLV trung bình: <b>{statistics.mean(clv):+.2%}</b>",
                  f"🏁 Đánh bại giá đóng: {sum(x > 0 for x in clv) / len(clv):.0%}"]
    lines += ["", "<i>CLV = giá bạn lấy so với giá công bằng ngay trước giờ đá. Dương đều qua vài trăm "
                  "kèo mới là dấu hiệu tốt; tỷ lệ thắng vài ngày chưa nói lên nhiều.</i>",
              f"<i>Credit Odds API còn: {API.remaining if API.remaining is not None else '?'}</i>"]
    return "\n".join(lines)


# ================= ĐỊNH DẠNG =================
def E(s):
    return html.escape(str(s), quote=False)


RULE = "━━━━━━━━━━━━━━"
NUMS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣"]
WEEKDAYS = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]


def header(icon, text, sub=None):
    now = datetime.now(VN_TZ)
    sub = sub or f"{WEEKDAYS[now.weekday()]} {now:%d/%m · %H:%M}"
    return [f"{icon} <b>{text}</b>", f"<i>{sub}</i>", RULE]


def num(i):
    return NUMS[i - 1] if 0 < i <= len(NUMS) else f"{i}."


def money(v):
    return f"{v:,.0f}đ".replace(",", ".")


def fmt_stake(frac, chat_id):
    bank = STATE["bankroll"].get(str(chat_id))
    return f"<b>{frac:.1%}</b> vốn" + (f" = <b>{money(bank * frac)}</b>" if bank else "")


def fmt_pick(i, c, chat_id):
    dot = "🟢" if c["source"] == "Pinnacle" else "🟡"
    return (f"\n{num(i)} <b>{E(c['home'])} – {E(c['away'])}</b>\n"
            f"🕐 {fmt_time(c['start'])}\n"
            f"🎯 <b>{E(c['label'])}</b> @ <b>{c['price']:.2f}</b> ({E(c['book'])})\n"
            f"{dot} EV {c['ev']:+.1%} · giá công bằng {1 / c['q']:.2f}\n"
            f"💰 Vào {fmt_stake(c['stake'], chat_id)}")


def fmt_watch(c):
    return (f"▫️ {E(c['home'])} – {E(c['away'])}\n"
            f"     {E(c['label'])}: {c['price']:.2f} → chờ ≥ <b>{c['target']:.2f}</b>")


def footer(res=None):
    bits = []
    if res:
        bits.append(f"Quét {res['games']} trận / {res['leagues']} giải")
        if res["skipped"]:
            bits.append(f"bỏ {res['skipped']} giải (MAX_LEAGUES)")
        if res["failed"]:
            bits.append(f"{res['failed']} giải lỗi: {E(API.last_error)}")
    if API.remaining is not None:
        bits.append(f"credit còn {API.remaining}")
    return f"<i>ℹ️ {' · '.join(bits)}</i>" if bits else ""


NEED_KEY = ("❌ <b>Thiếu ODDS_API_KEY</b>\nKhông có giá nhiều nhà thì không thể biết kèo nào "
            "đáng tiền. Lấy key tại the-odds-api.com rồi đặt biến môi trường.")


def format_main(res, icon, title, chat_id):
    if "error" in res:
        return f"{icon} <b>{title}</b>\n❌ {E(res['error'])}"
    picks = top_value(res["cands"])
    log_picks(picks)
    lines = header(icon, title)
    if picks:
        lines.append(f"✅ <b>{len(picks)} kèo giá tốt</b>  (🟢 mốc Pinnacle · 🟡 ước tính)")
        lines += [fmt_pick(i, c, chat_id) for i, c in enumerate(picks, 1)]
    else:
        lines.append("😴 Chưa có kèo nào đáng tiền lúc này - nên đứng ngoài.")
    watch = watch_list(res["cands"], {c["event_id"] for c in picks})
    if watch:
        lines += ["", RULE, "⏳ <b>Chờ giá</b> (chưa vào)"] + [fmt_watch(c) for c in watch]
    lines += ["", footer(res)]
    return "\n".join(lines)


# ================= XIÊN =================
def best_parlay(cands, n):
    """Mọi chân phải cùng MỘT nhà thì mới ghép được vé, và chân nào cũng phải +EV."""
    best, most = None, 0
    for book in {b for c in cands for b in c["offers"]}:
        legs = {}
        for c in cands:
            price = c["offers"].get(book)
            if not price or not MIN_ODDS <= price <= MAX_ODDS:
                continue
            ev = c["exposure"] * (c["q"] * price - 1)
            if not c["thr"] <= ev <= MAX_EV:
                continue
            f = kelly_full(c["q"], price)
            if c["event_id"] not in legs or f > legs[c["event_id"]][0]:
                legs[c["event_id"]] = (f, ev, price, c)
        most = max(most, len(legs))
        if len(legs) < n:
            continue
        chosen = sorted(legs.values(), key=lambda x: -x[0])[:n]
        odds = math.prod(x[2] for x in chosen)
        p = math.prod(x[3]["q"] for x in chosen)
        ev = math.prod(1 + x[1] for x in chosen) - 1
        score = kelly_full(p, odds)
        if not best or score > best["score"]:
            best = {"book": book, "legs": chosen, "odds": odds, "p": p, "ev": ev, "score": score}
    return best, most


def format_parlay(n, chat_id):
    if not ODDS_API_KEY:
        return NEED_KEY
    most, res = 0, None
    for days in (1, 3, 7):
        res = scan(SOCCER_SPORTS, 6, days)
        if "error" in res:
            return f"🎯 <b>XIÊN {n}</b>\n❌ {E(res['error'])}"
        best, found = best_parlay(res["cands"], n)
        most = max(most, found)
        if best:
            break
    else:
        return "\n".join(header("🎯", f"XIÊN {n}") + [
            f"😴 Chưa ghép được: cùng một nhà nhiều nhất chỉ có <b>{most}</b> trận giá tốt (7 ngày tới).",
            "Nhét kèo xấu cho đủ chân sẽ làm cả vé lỗ.", "", footer(res)])
    lines = header("🎯", f"XIÊN {n} · {E(best['book'])}",
                   f"Mở rộng {days} ngày" if days > 1 else None)
    for i, (_, ev, price, c) in enumerate(best["legs"], 1):
        lines.append(f"\n{num(i)} <b>{E(c['home'])} – {E(c['away'])}</b>\n"
                     f"🕐 {fmt_time(c['start'])}\n"
                     f"🎯 {E(c['label'])} @ <b>{price:.2f}</b> · EV {ev:+.1%}")
    stake = min(PARLAY_MAX_STAKE, best["score"] * KELLY_FRAC)
    lines += ["", RULE, f"💵 Tổng odds: <b>{best['odds']:.2f}</b>",
              f"📊 Xác suất ăn cả vé: <b>{best['p']:.1%}</b>",
              f"📈 EV vé: {best['ev']:+.1%}", f"💰 Tối đa {fmt_stake(stake, chat_id)}",
              "", footer(res)]
    legs = [dict(x[3], price=x[2], book=best["book"], ev=x[1]) for x in best["legs"]]
    log_picks(legs)
    keys = [pick_key(c) for c in legs]
    with LOCK:
        STATE["tickets"].setdefault("+".join(sorted(keys)), {
            "legs": keys, "odds": best["odds"], "day": day_key(max(c["start"] for c in legs))})
    save_state()
    return "\n".join(lines)


# ================= ESPN =================
def espn_get(path, **params):
    try:
        r = S.get(f"https://site.api.espn.com/apis/site/v2/sports/{path}", params=params, timeout=12)
        return r.json() if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        return {}


def espn_teams(ev):
    comp = (ev.get("competitions") or [{}])[0]
    cs = comp.get("competitors") or []
    home = next((c for c in cs if c.get("homeAway") == "home"), {})
    away = next((c for c in cs if c.get("homeAway") == "away"), {})
    return comp, home, away


def team_name(c):
    return (c.get("team") or {}).get("displayName", "?")


def espn_context(home, away, sport_key, start):
    slug = ESPN_SLUG.get(sport_key)
    if not slug:
        return []
    sport = "soccer" if sport_key.startswith("soccer") else "basketball"
    day = datetime.fromtimestamp(start, timezone.utc)
    for d in (day, day - timedelta(days=1)):
        sb = espn_get(f"{sport}/{slug}/scoreboard", dates=d.strftime("%Y%m%d"))
        for ev in sb.get("events") or []:
            _, h, a = espn_teams(ev)
            if pair_score(home, away, team_name(h), team_name(a)) < 0.7:
                continue
            lines = []
            for c in (h, a):
                rec = (c.get("records") or [{}])[0].get("summary")
                info = [f"phong độ {c['form']}"] if c.get("form") else []
                info += [f"thành tích {rec}"] if rec else []
                if info:
                    lines.append(f"▫️ {E(team_name(c))}: {E(', '.join(info))}")
            summ = espn_get(f"{sport}/{slug}/summary", event=ev.get("id"))
            for inj in summ.get("injuries") or []:
                names = [(x.get("athlete") or {}).get("displayName") for x in inj.get("injuries") or []]
                names = [x for x in names if x]
                if names:
                    lines.append(f"🚑 {E(team_name(inj))}: {E(', '.join(names[:5]))}")
            return ["", RULE, "📋 <b>Bối cảnh</b> <i>(ESPN, giá đã tính tới)</i>"] + lines if lines else []
    return []


# ================= SOI KÈO =================
SOCCER_EXTRA = ("h2h,spreads,totals,alternate_totals,alternate_spreads,draw_no_bet,btts,"
                "alternate_totals_corners,alternate_totals_cards")
BASKET_EXTRA = "h2h,spreads,totals,spreads_h1,totals_h1,totals_q1"


def find_event(query):
    active = API.sports()
    if active is None:
        return None
    keys = [k for k in active if k.startswith(("soccer_", "basketball_"))]
    with ThreadPoolExecutor(max_workers=6) as ex:
        found = []
        for sk, evs in zip(keys, ex.map(API.events, keys)):
            for e in evs or []:
                score = query_score(query, e.get("home_team"), e.get("away_team"))
                start = parse_ts(e.get("commence_time")) or 0
                if score >= 0.8 and start > time.time() - 3 * 3600:
                    rank = SOCCER_SPORTS.index(sk) if sk in SOCCER_SPORTS else 99
                    found.append((start <= time.time(), -round(score, 2), start, rank, sk, e))
    if not found:
        return None
    best = min(found, key=lambda x: x[:4])
    return best[4], best[5], active.get(best[4], best[4])


def market_summary(ev, sport_key):
    _, _, model, fair = price_book(ev, sport_key)
    home, away = ev["home_team"], ev["away_team"]
    lines = []
    h2h = fair(("h2h", None))
    if h2h:
        p = h2h[0]
        if "draw" in p:
            lines.append(f"▫️ {E(home)} <b>{p['home']:.0%}</b> · Hòa <b>{p['draw']:.0%}</b> · {E(away)} <b>{p['away']:.0%}</b>")
        else:
            lines.append(f"▫️ {E(home)} <b>{p['home']:.0%}</b> · {E(away)} <b>{p['away']:.0%}</b>")
    if model:
        mat = model["mat"]
        overs = " / ".join(f"{win_loss(mat, 'totals', 'over', x)[0]:.0%}" for x in (1.5, 2.5, 3.5))
        top = sorted(mat, key=lambda x: -x[2])[:3]
        lines += [
            f"▫️ Bàn kỳ vọng: {model['lh']:.2f} - {model['la']:.2f}",
            f"▫️ Tài 1.5 / 2.5 / 3.5: {overs}",
            f"▫️ Hai đội cùng ghi: {win_loss(mat, 'btts', 'yes', None)[0]:.0%}",
            "▫️ Tỷ số dễ ra: " + ", ".join(f"{i}-{j} ({p:.0%})" for i, j, p in top),
        ]
    return ["📈 <b>Thị trường định giá</b> <i>(đã bỏ lãi)</i>"] + lines if lines else []


def soi_keo(query, chat_id):
    if not ODDS_API_KEY:
        return NEED_KEY
    found = find_event(query)
    if not found:
        err = f"\n{E(API.last_error)}" if API.sports() is None else ""
        return (f"❌ Không thấy trận khớp \"{E(query)}\".\n"
                f"Thử tên tiếng Anh đầy đủ hơn, vd: Arsenal vs Chelsea.{err}")
    sk, ref_ev, league = found
    home, away = ref_ev["home_team"], ref_ev["away_team"]
    start = parse_ts(ref_ev["commence_time"])
    head = header("🔍", f"{E(home)} – {E(away)}", f"{E(league)} · {fmt_time(start)}")
    if start <= time.time():
        return "\n".join(head + ["", "Trận đã bắt đầu. Dùng 'Kèo rung' cho trận đang đá."])
    soccer = sk.startswith("soccer")
    data = API.event_odds(sk, ref_ev["id"], SOCCER_EXTRA if soccer else BASKET_EXTRA)
    if not data or not data.get("bookmakers"):
        return "\n".join(head + ["", f"Chưa có odds cho trận này. {E(API.last_error) if not data else ''}"])
    cands, model = analyze_event(data, sk)
    remember_xg(data, model)
    picks = top_value(cands, per_match=4, limit=4)
    log_picks(picks[:1])      # cùng trận liên quan nhau: chỉ tính kèo số 1 vào thống kê
    lines = head + [""] + market_summary(data, sk) + [""]
    if picks:
        lines += [RULE, "✅ <b>Kèo đáng vào</b> <i>(cùng trận liên quan nhau, chọn 1)</i>"]
        lines += [fmt_pick(i, c, chat_id) for i, c in enumerate(picks, 1)]
    else:
        lines += [RULE, "😴 Không có kèo nào đủ giá tốt ở trận này."]
        near = sorted((c for c in cands if c["ev"] >= -0.025), key=lambda c: -c["ev"])[:4]
        if near:
            lines += ["", "⏳ <b>Gần đạt</b>"] + [fmt_watch(c) for c in near]
    lines += espn_context(home, away, sk, start) + ["", footer()]
    return "\n".join(lines)


# ================= KÈO PHỤ NBA =================
def nba_extras(chat_id):
    if not ODDS_API_KEY:
        return NEED_KEY
    events = API.events("basketball_nba")
    if events is None:
        return f"❌ {E(API.last_error)}"
    games = sorted((e for e in events if is_upcoming(e, 12)),
                   key=lambda e: e["commence_time"])[:PROP_MAX_GAMES]
    if not games:
        return "🏀 Không có trận NBA nào sắp đấu (tính đến 12:00 trưa mai)."
    cands = []
    for g in games:
        data = API.event_odds(
            "basketball_nba", g["id"],
            "spreads_h1,totals_h1,totals_q1,player_points,player_rebounds,player_assists",
            PROP_REGIONS)
        if data:
            cands += analyze_event(data, "basketball_nba")[0]
    picks = top_value(cands, per_match=3, limit=8)
    log_picks(picks)
    lines = header("🏀", "KÈO PHỤ NBA") + ["<i>Hiệp 1 · quý 1 · cầu thủ. Kiểm tra cầu thủ có ra sân trước khi vào.</i>"]
    lines += [fmt_pick(i, c, chat_id) for i, c in enumerate(picks, 1)] or \
             ["😴 Không có kèo phụ nào đủ giá tốt."]
    lines += ["", f"<i>{len(games)} trận</i>", footer()]
    return "\n".join(lines)


# ================= KÈO RUNG =================
LIVE_HOT = set()
ESPN_XG = {}


def parse_live(ev, slug, league):
    status = ev.get("status") or {}
    stype = status.get("type") or {}
    if stype.get("state") != "in":
        return None
    comp, h, a = espn_teams(ev)
    nums = re.findall(r"\d+", status.get("displayClock") or "")
    period = int(status.get("period") or 1)
    ht = stype.get("name") == "STATUS_HALFTIME" or stype.get("shortDetail") == "HT"
    minute = 45 if ht else int(nums[0]) if nums else (1 if period == 1 else 46)
    if period > 2 or (minute >= 88 and not ht):
        return None
    return {"id": ev.get("id"), "slug": slug, "league": league, "home": team_name(h),
            "away": team_name(a), "hs": int(h.get("score") or 0), "as": int(a.get("score") or 0),
            "minute": minute, "period": period, "ht": ht,
            "red": any(d.get("redCard") for d in comp.get("details") or [])}


def fetch_live(slug):
    sb = espn_get(f"soccer/{slug}/scoreboard")
    leagues = sb.get("leagues") or []
    name = leagues[0].get("name", slug) if leagues and slug != "all" else ""
    return slug, bool(sb), [x for x in (parse_live(e, slug, name) for e in sb.get("events") or []) if x]


def live_matches(full=True):
    """'all' chỉ tốn 1 request; quét từng giải định kỳ để vớt giải bị thiếu."""
    _, ok, items = fetch_live("all")
    found = {x["id"]: x for x in items}
    sweep = LIVE_LEAGUES if full or not ok else list(LIVE_HOT)
    with ThreadPoolExecutor(max_workers=10) as ex:
        for slug, _, rows in ex.map(fetch_live, sweep):
            for x in rows:
                if x["id"] not in found:
                    LIVE_HOT.add(slug)
                found[x["id"]] = x
    return list(found.values())


def to_decimal(v):
    try:
        x = float(str(v).replace("+", ""))
    except (TypeError, ValueError):
        return 0.0
    if x >= 100:
        return 1 + x / 100
    if x <= -100:
        return 1 + 100 / -x
    return x if 1 < x < 20 else 0.0


def total_from_line(line, q_over):
    lo, hi = 0.5, 6.0
    for _ in range(40):
        mid = (lo + hi) / 2
        mat = score_matrix(round(mid / 2, 3), round(mid / 2, 3))
        if model_q(mat, "totals", "over", line) < q_over:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def live_xg(m):
    """Số bàn kỳ vọng trước trận: giá thị trường đã lưu > kèo ESPN > mặc định."""
    now = time.time()
    with LOCK:
        saved = list(STATE["xg"].values())
    for r in saved:
        if abs(r["start"] - now) < 4 * 3600 and pair_score(r["h"], r["a"], m["home"], m["away"]) >= 0.8:
            return r["xg"], "thị trường"
    if m["id"] not in ESPN_XG:
        slug = m["slug"]
        summ = espn_get(f"soccer/{slug}/summary", event=m["id"])
        o = (summ.get("pickcenter") or [{}])[0] or {}
        line, over, under = o.get("overUnder"), to_decimal(o.get("overOdds")), to_decimal(o.get("underOdds"))
        if line is not None and over > 1 and under > 1:
            ESPN_XG[m["id"]] = (total_from_line(float(line), power_devig([over, under])[0]), "ESPN")
        elif summ:
            ESPN_XG[m["id"]] = (DEFAULT_XG, "mặc định")
        else:
            return DEFAULT_XG, "mặc định"
    return ESPN_XG[m["id"]]


def remaining_share(m):
    """Tỷ lệ số bàn còn lại (hiệp đang đá, cả trận). Hiệp 2 thường nhiều bàn hơn."""
    if m["ht"]:
        return 0.55, 0.55
    if m["period"] == 1:
        half = 0.45 * max(1, 47 - m["minute"]) / 47
        return half, half + 0.55
    full = 0.55 * max(2, 95 - m["minute"]) / 50
    return full, full


def live_eval(m):
    xg, src = live_xg(m)
    half, full = remaining_share(m)
    goals = m["hs"] + m["as"]
    window = (not m["ht"]) and (
        (m["period"] == 1 and 15 <= m["minute"] <= 30) or (m["period"] == 2 and 50 <= m["minute"] <= 68))
    signal = (window and src != "mặc định" and xg >= LIVE_MIN_XG and abs(m["hs"] - m["as"]) <= 1
              and goals <= xg * (1 - full) and not m["red"])
    return dict(m, xg=xg, src=src, goals=goals, signal=signal,
                p_half=1 - math.exp(-xg * half), p_full=1 - math.exp(-xg * full), left=xg * full)


def min_live_price(p):
    return max(MIN_ODDS, (1 + LIVE_MIN_EV) / max(p, 0.01))


def live_bet_of(x):
    """Kèo cụ thể cho một trận đang đá: (hiệp/cả trận, mốc tài, xác suất)."""
    market = "H1" if x["period"] == 1 and not x["ht"] else "FT"
    return market, x["goals"] + 0.5, x["p_half"] if market == "H1" else x["p_full"]


def bet_name(market, line):
    return f"Tài {line:g} " + ("hiệp 1" if market == "H1" else "cả trận")


def fmt_live(x):
    market, line, p = live_bet_of(x)
    clock = "Nghỉ giữa hiệp" if x["ht"] else f"{x['minute']}'"
    return (f"\n{'⭐' if x['signal'] else '⚽'} <b>{E(x['home'])} {x['hs']}–{x['as']} {E(x['away'])}</b> · {clock}"
            f"{' 🟥' if x['red'] else ''}\n"
            f"🎯 <b>{bet_name(market, line)}</b> · {p:.0%}\n"
            f"💵 Vào khi giá ≥ <b>{min_live_price(p):.2f}</b>\n"
            f"<i>xG {x['xg']:.1f} ({x['src']})</i>")


def register_live(x, chat_id):
    """Ghi kèo rung để tự chấm thắng/thua."""
    market, line, p = live_bet_of(x)
    key = f"{x['id']}|{market}|{line}"
    now = time.time()
    with LOCK:
        bet = STATE["live_bets"].setdefault(key, {
            "id": x["id"], "slug": x["slug"], "home": x["home"], "away": x["away"],
            "market": market, "line": line, "goals_at": x["goals"], "score_at": f"{x['hs']}–{x['as']}",
            "minute_at": "HT" if x["ht"] else f"{x['minute']}'", "p": p,
            "price": round(min_live_price(p), 2), "ts": now, "day": day_key(now),
            "star": False, "chats": [], "result": None})
        bet["star"] = bet["star"] or bool(x["signal"])
        if str(chat_id) not in bet["chats"]:
            bet["chats"].append(str(chat_id))


def live_market(rows):
    """Giá live THẬT cho các trận đang hiển thị (1 credit mỗi giải)."""
    out = {}
    active = API.sports() if ODDS_API_KEY else None
    if not active or API.low_quota():
        return out
    now, used = time.time(), 0
    for sk in (k for k in SOCCER_SPORTS if k in active):
        if used >= 6:
            break
        evs = [e for e in API.events(sk) or []
               if 0 < now - (parse_ts(e.get("commence_time")) or now) < 3 * 3600]
        hits = [(r, e) for r in rows for e in evs
                if pair_score(e["home_team"], e["away_team"], r["home"], r["away"]) >= 0.8]
        if not hits:
            continue
        used += 1
        data = {e.get("id"): e for e in API.odds(sk, markets="totals", ttl=30) or []}
        for r, e in hits:
            ev = data.get(e.get("id"))
            if not ev:
                continue
            quotes, updated = collect_quotes(ev)
            keys = [k for k, v in quotes.items() if k[0] == "totals" and reference(v)]
            if not keys:
                continue
            key = max(keys, key=lambda k: (SHARP in quotes[k], len(quotes[k])))
            probs, source = reference(quotes[key])
            parts = []
            for side, name in (("over", "Tài"), ("under", "Xỉu")):
                fresh = {b: net_price(b, v[side]) for b, v in quotes[key].items()
                         if side in v and book_allowed(b)
                         and updated.get((key[0], key[1], b)) and now - updated[(key[0], key[1], b)] < 120}
                if fresh:
                    book = max(fresh, key=fresh.get)
                    sharp_ts = updated.get((key[0], key[1], SHARP))
                    flag = (source == "Pinnacle" and sharp_ts and now - sharp_ts < 120
                            and LIVE_MIN_EV <= probs[side] * fresh[book] - 1 <= MAX_EV)
                    parts.append(f"{name} {key[1]:g} @ {fresh[book]:.2f} ({book})" + (" ⚡lệch giá" if flag else ""))
            if parts:
                out[r["id"]] = "📌 Giá thật: " + E(" | ".join(parts))
    return out


def format_live(chat_id):
    rows = live_matches(full=True)
    if not rows:
        return "\n".join(header("🔴", "KÈO RUNG") + ["😴 Không có trận nào đang đá."])
    with ThreadPoolExecutor(max_workers=10) as ex:
        rows = list(ex.map(live_eval, rows))
    playable = [x for x in rows if live_bet_of(x)[2] >= LIVE_SHOW_MIN_P]
    playable.sort(key=lambda x: (not x["signal"], x["src"] == "mặc định", -live_bet_of(x)[2]))
    top = playable[:LIVE_SHOW_MAX]
    lines = header("🔴", "KÈO RUNG", f"{len(rows)} trận đang đá · chọn {len(top)} kèo")
    if not top:
        lines.append("😴 Lúc này chưa có trận nào đủ xác suất nổ thêm bàn.")
        return "\n".join(lines + ["", footer()])
    market = live_market(top)
    for x in top:
        lines.append(fmt_live(x))
        if x["id"] in market:
            lines.append(market[x["id"]])
        register_live(x, chat_id)
    save_state()
    lines += ["", RULE, "🔔 <i>Đang theo dõi các kèo trên: nổ bàn báo ✅, hết giờ không nổ báo ❌.</i>",
              "<i>⭐ = trận lẽ ra nhiều bàn mà chưa nổ. % là ước tính theo phút, hãy xem thế trận.</i>",
              footer()]
    return "\n".join(lines)


def live_watcher():
    cycle = 0
    while True:
        try:
            rows = live_matches(full=cycle % LIVE_FULL_SWEEP_EVERY == 0)
            cycle += 1
            in_window = [m for m in rows if (m["period"] == 1 and 15 <= m["minute"] <= 30)
                         or (m["period"] == 2 and 50 <= m["minute"] <= 68)]
            now, fresh = time.time(), []
            for x in sorted(map(live_eval, in_window), key=lambda x: -x["left"]):
                key = f"{x['id']}|{x['period']}|{x['hs']}-{x['as']}"
                if x["signal"] and key not in STATE["live_sent"] and len(fresh) < LIVE_MAX_ALERTS:
                    with LOCK:
                        STATE["live_sent"][key] = now
                    fresh.append(x)
            if fresh:
                for x in fresh:
                    register_live(x, TG_CHAT)
                with LOCK:
                    STATE["live_sent"] = {k: v for k, v in STATE["live_sent"].items() if now - v < 43200}
                save_state()
                send_message(TG_CHAT, "\n".join(header("🚨", "ĐÁNG CANH KÈO RUNG") +
                                                [fmt_live(x) for x in fresh]), kb_menu_only())
        except Exception as e:
            log("LIVE ERR:", repr(e))
        time.sleep(LIVE_INTERVAL)


def jobs_loop():
    last_scan = last_settle = 0
    while True:
        for job in ("clv", "settle", "report", "scan"):
            try:
                if job == "clv" and CLV_TRACK:
                    clv_job()
                elif job == "settle" and time.time() - last_settle >= 600:
                    last_settle = time.time()
                    settle_prematch()
                elif job == "report":
                    report_job()
                elif job == "scan" and AUTO_SCAN_MINUTES and TG_CHAT and not API.low_quota() \
                        and time.time() - last_scan >= AUTO_SCAN_MINUTES * 60:
                    last_scan = time.time()
                    auto_scan()
            except Exception as e:
                log("JOB ERR:", job, repr(e))
        time.sleep(60)


def auto_scan():
    new = []
    for sports, hour in ((SOCCER_SPORTS, 6), (BASKET_SPORTS, 12)):
        res = scan(sports, hour)
        new += [c for c in top_value(res.get("cands", []), limit=20) if pick_key(c) not in STATE["auto_sent"]]
    new = sorted(new, key=lambda c: -c["stake"])[:6]
    if not new:
        return
    with LOCK:
        for c in new:
            STATE["auto_sent"][pick_key(c)] = c["start"]
        STATE["auto_sent"] = {k: v for k, v in STATE["auto_sent"].items() if v > time.time()}
    log_picks(new)
    send_message(TG_CHAT, "\n".join(header("🔔", "KÈO GIÁ TỐT MỚI") +
                                    [fmt_pick(i, c, TG_CHAT) for i, c in enumerate(new, 1)]), kb_menu_only())


# ================= CHẤM KÈO =================
VOID_STATUS = {"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_ABANDONED", "STATUS_SUSPENDED",
               "STATUS_FORFEIT", "STATUS_DELAYED_POSTPONED"}
EXTRA_STATUS = {"STATUS_FINAL_AET", "STATUS_FINAL_PEN"}


def day_key(ts):
    """'Ngày kèo' tính 12:00 -> 12:00 hôm sau để gom cả trận khuya và NBA buổi sáng."""
    return datetime.fromtimestamp(ts - 12 * 3600, VN_TZ).strftime("%Y-%m-%d")


def goals_until(comp, total, limit):
    """Số bàn ghi đến phút `limit`; None nếu danh sách bàn không đủ để kết luận."""
    goals = [d for d in comp.get("details") or [] if d.get("scoringPlay") and not d.get("shootout")]
    if len(goals) != total:
        return None
    minutes = [re.findall(r"\d+", (d.get("clock") or {}).get("displayValue") or "") for d in goals]
    if not all(minutes):
        return None
    return sum(int(m[0]) <= limit for m in minutes)


def match_snapshot(ev):
    status = ev.get("status") or {}
    stype = status.get("type") or {}
    comp, h, a = espn_teams(ev)
    hs, as_ = int(h.get("score") or 0), int(a.get("score") or 0)
    nums = re.findall(r"\d+", status.get("displayClock") or "")
    return {"state": stype.get("state"), "name": stype.get("name"),
            "period": int(status.get("period") or 0),
            "ht": stype.get("name") == "STATUS_HALFTIME" or stype.get("shortDetail") == "HT",
            "minute": int(nums[0]) if nums else 0, "hs": hs, "as": as_, "total": hs + as_,
            "h1": goals_until(comp, hs + as_, 45), "reg": goals_until(comp, hs + as_, 90)}


def judge_live(bet, m):
    """'win' / 'loss' / 'void' / None (chưa ngã ngũ)."""
    if m["name"] in VOID_STATUS:
        return "void"
    if m["state"] == "pre":
        return None
    base = bet["goals_at"]
    if bet["market"] == "H1":
        if m["ht"] or (m["state"] == "in" and m["period"] == 1):
            if m["total"] > base:
                return "win"
            return "loss" if m["ht"] else None
        if m["total"] <= base:
            return "loss"
        if m["h1"] is None:
            return "void"
        return "win" if m["h1"] > base else "loss"
    extra = m["period"] > 2 or m["name"] in EXTRA_STATUS
    if m["state"] == "in" and not extra:
        return "win" if m["total"] > base else None
    if m["total"] <= base:
        return "loss"
    if not extra:
        return "win"
    if m["reg"] is None:
        return "void"
    return "win" if m["reg"] > base else "loss"


def find_espn_event(slug, eid, ts, boards):
    day = datetime.fromtimestamp(ts, timezone.utc)
    for dates in ("", day.strftime("%Y%m%d"), (day - timedelta(days=1)).strftime("%Y%m%d")):
        key = (slug, dates)
        if key not in boards:
            boards[key] = espn_get(f"soccer/{slug}/scoreboard", **({"dates": dates} if dates else {}))
        for ev in boards[key].get("events") or []:
            if ev.get("id") == eid:
                return ev
    return None


def live_tally(day):
    with LOCK:
        done = [b["result"] for b in STATE["live_bets"].values() if b["day"] == day]
    won, lost = done.count("win"), done.count("loss")
    rate = f" ({won / (won + lost):.0%})" if won + lost else ""
    return f"📅 Trong ngày: ✅ {won} · ❌ {lost}{rate}"


def fmt_result(bet, result, m):
    title = {"win": "✅ <b>THẮNG KÈO RUNG</b> · NỔ BÀN!", "loss": "❌ <b>THUA KÈO RUNG</b> · không nổ",
             "void": "↩️ <b>KHÔNG CHẤM ĐƯỢC</b>"}[result]
    lines = [title, RULE]
    if m:
        if m["ht"]:
            clock = "hết hiệp 1"
        elif m["state"] == "post":
            clock = "hết trận"
        else:
            clock = f"{m['minute']}'"
        lines.append(f"⚽ <b>{E(bet['home'])} {m['hs']}–{m['as']} {E(bet['away'])}</b> · {clock}")
    else:
        lines.append(f"⚽ <b>{E(bet['home'])} – {E(bet['away'])}</b> · không lấy được kết quả")
    lines += [f"🎯 {bet_name(bet['market'], bet['line'])} (báo lúc {bet['minute_at']}, tỷ số {bet['score_at']})",
              live_tally(bet["day"])]
    return "\n".join(lines)


def settle_live():
    with LOCK:
        open_bets = [b for b in STATE["live_bets"].values() if not b["result"]]
    if not open_bets:
        return
    now, boards, outbox = time.time(), {}, {}
    for bet in open_bets:
        ev = find_espn_event(bet["slug"], bet["id"], bet["ts"], boards)
        m = match_snapshot(ev) if ev else None
        result = judge_live(bet, m) if m else None
        with LOCK:
            # bàn thắng khi đang đá: chờ VAR, thấy lại sau 45 giây mới báo
            if result == "win" and m["state"] == "in" and not m["ht"]:
                bet.setdefault("win_seen", now)
                if now - bet["win_seen"] < 45:
                    result = None
            elif result is None:
                bet.pop("win_seen", None)
            if result is None and now - bet["ts"] > 4 * 3600:
                result = "void"
            if not result:
                continue
            bet["result"] = result
        for chat in bet["chats"]:
            outbox.setdefault(chat, []).append(fmt_result(bet, result, m))
    save_state()
    for chat, messages in outbox.items():
        send_message(chat, "\n\n".join(messages))


def settle_loop():
    while True:
        try:
            settle_live()
        except Exception as e:
            log("SETTLE ERR:", repr(e))
        time.sleep(SETTLE_INTERVAL)


SETTLEABLE = {"h2h", "totals", "spreads", "dnb", "btts", "spreads_h1", "totals_h1", "totals_q1"}


def segment_score(comp_side, periods):
    scores = [x.get("value") for x in comp_side.get("linescores") or []]
    if len(scores) < periods or any(v is None for v in scores[:periods]):
        return None
    return int(sum(scores[:periods]))


def final_score(pick, boards):
    """(chủ, khách) theo đúng phạm vi kèo · 'void' · None nếu chưa có."""
    sk, start, market = pick["sport_key"], pick["start"], pick["market"]
    soccer = sk.startswith("soccer")
    periods = {"spreads_h1": 2, "totals_h1": 2, "totals_q1": 1}.get(market)
    slug = ESPN_SLUG.get(sk)
    if slug:
        sport = "soccer" if soccer else "basketball"
        day = datetime.fromtimestamp(start, timezone.utc)
        for d in (day, day - timedelta(days=1)):
            key = (sport, slug, d.strftime("%Y%m%d"))
            if key not in boards:
                boards[key] = espn_get(f"{sport}/{slug}/scoreboard", dates=key[2])
            for ev in boards[key].get("events") or []:
                comp, h, a = espn_teams(ev)
                kickoff = parse_ts(ev.get("date"))
                if kickoff is None or abs(kickoff - start) > 6 * 3600:
                    continue
                if min(name_score(pick["home"], team_name(h)), name_score(pick["away"], team_name(a))) < 0.7:
                    continue
                stype = (ev.get("status") or {}).get("type") or {}
                if stype.get("name") in VOID_STATUS:
                    return "void"
                if stype.get("state") != "post":
                    return None
                if periods:
                    pair = segment_score(h, periods), segment_score(a, periods)
                    return "void" if None in pair else pair
                hs, as_ = int(h.get("score") or 0), int(a.get("score") or 0)
                if soccer and stype.get("name") in EXTRA_STATUS:
                    # kèo chỉ tính 90 phút: đếm bàn theo từng đội
                    goals = [g for g in comp.get("details") or []
                             if g.get("scoringPlay") and not g.get("shootout")]
                    if len(goals) != hs + as_:
                        return "void"
                    reg = {str((h.get("team") or {}).get("id")): 0, str((a.get("team") or {}).get("id")): 0}
                    for g in goals:
                        nums = re.findall(r"\d+", (g.get("clock") or {}).get("displayValue") or "")
                        tid = str((g.get("team") or {}).get("id"))
                        if not nums or tid not in reg:
                            return "void"
                        if int(nums[0]) <= 90:
                            reg[tid] += 1
                    return tuple(reg.values())
                return hs, as_
    # không có trên ESPN: hỏi Odds API (tốn 2 credit mỗi giải, nhớ 3 giờ)
    if periods or not ODDS_API_KEY or API.low_quota() or time.time() - start < 4 * 3600:
        return None
    data = API._cached(("scores", sk), 3 * 3600, lambda: API._get(f"/sports/{sk}/scores/", daysFrom=3))
    for ev in data or []:
        if ev.get("id") == pick["event_id"] and ev.get("completed"):
            got = {s.get("name"): s.get("score") for s in ev.get("scores") or []}
            try:
                return int(got[ev["home_team"]]), int(got[ev["away_team"]])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def grade(pick, score):
    """Kết quả và lãi/lỗ khi đánh 1 đơn vị."""
    win, loss = win_loss(((score[0], score[1], 1.0),), pick["market"], pick["side"], pick["line"])
    result = "win" if win > loss else "loss" if loss > win else "push"
    return result, win * (pick["price"] - 1) - loss


def settle_prematch():
    now, boards = time.time(), {}
    with LOCK:
        pending = [p for p in STATE["log"].values()
                   if not p.get("result") and now - p["start"] > 105 * 60]
    for p in pending:
        if p["market"] not in SETTLEABLE or not p.get("home"):
            with LOCK:
                p["result"] = "skip"
            continue
        score = final_score(p, boards)
        with LOCK:
            if score == "void" or (score is None and now - p["start"] > 72 * 3600):
                p["result"], p["units"] = "void", 0.0
            elif score is not None:
                p["result"], p["units"] = grade(p, score)
    if pending:
        save_state()


# ================= TỔNG KẾT NGÀY =================
def bar(rate):
    filled = round(rate * 10)
    return "▰" * filled + "▱" * (10 - filled)


def score_block(items):
    won = [x for x in items if x["result"] == "win"]
    lost = [x for x in items if x["result"] == "loss"]
    push = sum(x["result"] == "push" for x in items)
    line = f"✅ Thắng <b>{len(won)}</b>   ❌ Thua <b>{len(lost)}</b>" + (f"   ↩️ Hòa tiền {push}" if push else "")
    out = [line]
    if won or lost:
        rate = len(won) / (len(won) + len(lost))
        out.append(f"{bar(rate)}  <b>{rate:.0%}</b>")
    return out


def day_report(day):
    with LOCK:
        live = [b for b in STATE["live_bets"].values() if b["day"] == day]
        picks = [p for p in STATE["log"].values() if day_key(p["start"]) == day]
        tickets = [t for t in STATE["tickets"].values() if t["day"] == day]
        results = {k: p.get("result") for k, p in STATE["log"].items()}
    if not live and not picks:
        return None
    nice = datetime.strptime(day, "%Y-%m-%d").strftime("%d/%m/%Y")
    lines = header("📅", f"TỔNG KẾT NGÀY {nice}", "Tính từ 12:00 đến 12:00 hôm sau")
    if live:
        done = [b for b in live if b["result"] in ("win", "loss")]
        lines += ["", "🔴 <b>Kèo rung</b>"] + score_block(live)
        if done:
            stars = [b for b in done if b["star"]]
            if stars:
                won = sum(b["result"] == "win" for b in stars)
                lines.append(f"⭐ Chọn lọc: {won}/{len(stars)} thắng")
            units = sum(b["price"] - 1 if b["result"] == "win" else -1 for b in done)
            lines += [f"🧮 Mô hình dự đoán thắng {sum(b['p'] for b in done):.1f}/{len(done)}",
                      f"💵 Đánh đều ở giá tối thiểu: <b>{units:+.2f}</b> đơn vị"]
    graded = [p for p in picks if p.get("result") in ("win", "loss", "push")]
    if picks:
        lines += ["", "⚽🏀 <b>Kèo trước trận</b>"] + score_block(graded)
        if graded:
            lines.append(f"💵 Đánh đều 1 đơn vị: <b>{sum(p['units'] for p in graded):+.2f}</b> đơn vị")
        skipped = sum(p.get("result") == "skip" for p in picks)
        if skipped:
            lines.append(f"<i>{skipped} kèo góc/thẻ/cầu thủ không chấm tự động</i>")
    if tickets:
        hit = miss = 0
        for t in tickets:
            legs = [results.get(k) for k in t["legs"]]
            if "loss" in legs:
                miss += 1
            elif all(r in ("win", "push", "void") for r in legs):
                hit += 1
        lines += ["", f"🎯 <b>Vé xiên</b>: ăn {hit} · trượt {miss} · chờ {len(tickets) - hit - miss}"]
    waiting = sum(not b["result"] for b in live) + sum(not p.get("result") for p in picks)
    if waiting:
        lines += ["", f"⏳ Còn {waiting} kèo chờ kết quả (gõ /tongket để xem lại)"]
    return "\n".join(lines)


def show_report(chat_id, which=""):
    settle_prematch()
    ts = time.time() - (86400 if which.lower() in ("homqua", "hqua", "hôm qua") else 0)
    day = day_key(ts)
    return day_report(day) or f"📅 Ngày {datetime.strptime(day, '%Y-%m-%d'):%d/%m} chưa có kèo nào."


def report_job():
    due = (datetime.now(VN_TZ) - timedelta(hours=REPORT_HOUR) - timedelta(days=1)).strftime("%Y-%m-%d")
    chat = TG_CHAT or STATE.get("last_chat")
    if not chat or due in STATE["reported"]:
        return
    if not day_report(due):
        return
    settle_prematch()
    text = day_report(due)
    res = send_message(chat, text, kb_menu_only())
    if res and res.get("ok"):
        with LOCK:
            STATE["reported"][due] = time.time()
            cut = time.time() - 14 * 86400
            STATE["reported"] = {k: v for k, v in STATE["reported"].items() if v > cut}
            STATE["live_bets"] = {k: v for k, v in STATE["live_bets"].items() if v["ts"] > cut}
        save_state()


# ================= TELEGRAM =================
def tg_post(method, payload):
    try:
        r = S.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=payload, timeout=30)
        data = r.json()
        if not data.get("ok") and method == "sendMessage":
            log("TG:", data.get("description"))
        return data
    except (requests.RequestException, ValueError) as e:
        log("TG ERR:", e)
        return None


def split_text(text, size=3900):
    chunks, cur = [], ""
    for line in text.split("\n"):
        while len(line) > size:
            chunks.append(line[:size])
            line = line[size:]
        if cur and len(cur) + len(line) + 1 > size:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return chunks + [cur] if cur else chunks


def send_message(chat_id, text, reply_markup=None):
    if not chat_id:
        return None
    chunks, res = split_text(text.strip()), None
    for i, chunk in enumerate(chunks):
        payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if reply_markup and i == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        res = tg_post("sendMessage", payload)
        if res and not res.get("ok") and "parse" in str(res.get("description", "")):
            payload.pop("parse_mode")                       # lỗi định dạng: gửi chữ thường
            payload["text"] = html.unescape(re.sub(r"</?(b|i|code)>", "", chunk))
            res = tg_post("sendMessage", payload)
    return res


def delete_message(chat_id, message_id):
    if message_id:
        tg_post("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def kb(*rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def kb_menu_only():
    # m:open mở menu MỚI, không xóa kết quả đang xem
    return kb([("☰ Menu", "m:open")])


MENUS = {
    "m:root": ("🏠 <b>MENU CHÍNH</b>", kb([("⚽ Bóng đá", "m:fb"), ("🏀 Bóng rổ", "m:bb")],
                                          [("📅 Tổng kết ngày", "day"), ("📊 Hiệu quả", "st")])),
    "m:fb": ("⚽ <b>BÓNG ĐÁ</b>", kb([("💎 Kèo chính", "fb:main"), ("🔴 Kèo rung", "fb:live")],
                                    [("🎯 Xiên", "fb:parlay"), ("🔍 Soi kèo", "soi")],
                                    [("⬅️ Quay lại", "m:root")])),
    "m:bb": ("🏀 <b>BÓNG RỔ</b>", kb([("💎 Kèo chính", "bb:main"), ("⛹️ Hiệp & cầu thủ", "bb:extra")],
                                    [("🔍 Soi kèo", "soi"), ("⬅️ Quay lại", "m:root")])),
    "fb:parlay": ("🎯 <b>CHỌN LOẠI XIÊN</b>", kb([("Xiên 3", "fb:p3"), ("Xiên 4", "fb:p4"), ("Xiên 5", "fb:p5")],
                                                [("⬅️ Quay lại", "m:fb")])),
}


def send_menu(chat_id, name="m:root"):
    with LOCK:
        old = STATE["menus"].pop(str(chat_id), None)
    delete_message(chat_id, old)
    title, markup = MENUS[name]
    res = send_message(chat_id, title, markup)
    if res and res.get("ok"):
        with LOCK:
            STATE["menus"][str(chat_id)] = res["result"]["message_id"]
        save_state()


def with_loading(chat_id, loading_text, fn):
    res = send_message(chat_id, loading_text)
    try:
        text = fn()
    except Exception as e:
        log("HANDLER ERR:", repr(e))
        text = "❌ Có lỗi khi xử lý, xem log để biết chi tiết."
    if res and res.get("ok"):
        delete_message(chat_id, res["result"]["message_id"])
    send_message(chat_id, text, kb_menu_only())


def main_picks(sports, hour, icon, title, chat_id):
    if not ODDS_API_KEY:
        return NEED_KEY
    return format_main(scan(sports, hour), icon, title, chat_id)


def set_bankroll(chat_id, arg):
    s = arg.lower().replace(" ", "")
    try:
        if s.endswith("tr"):
            value = float(s[:-2].replace(",", ".")) * 1_000_000
        elif s.endswith("k"):
            value = float(s[:-1].replace(",", ".")) * 1_000
        else:
            value = float(re.sub(r"\D", "", s))
    except ValueError:
        return "Cú pháp: /von 5tr  hoặc /von 5000000 (/von 0 để tắt)"
    with LOCK:
        if value > 0:
            STATE["bankroll"][str(chat_id)] = value
        else:
            STATE["bankroll"].pop(str(chat_id), None)
    save_state()
    return f"✅ Vốn: {money(value)}" if value > 0 else "✅ Đã tắt hiển thị số tiền."


def ask_soi(chat_id, query):
    with_loading(chat_id, f"🔍 Đang soi: {E(query)}", lambda: soi_keo(query, chat_id))


def handle_text(chat_id, text):
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.lower().split("@")[0], arg.strip()
    with LOCK:
        awaiting = STATE["awaiting"].pop(str(chat_id), None)
    if cmd in ("/start", "/menu"):
        send_menu(chat_id)
    elif cmd == "/live":
        with_loading(chat_id, "⏳ Đang quét live...", lambda: format_live(chat_id))
    elif cmd == "/soi" and arg:
        ask_soi(chat_id, arg)
    elif cmd == "/von":
        send_message(chat_id, set_bankroll(chat_id, arg))
    elif cmd == "/tongket":
        with_loading(chat_id, "⏳ Đang chấm kèo...", lambda: show_report(chat_id, arg))
    elif cmd == "/stats":
        send_message(chat_id, format_stats(), kb_menu_only())
    elif cmd == "/nha":
        books = E(", ".join(sorted(b for b in API.books_seen if b))) or "chưa có - hãy quét kèo trước"
        send_message(chat_id, f"Nhà có trong dữ liệu:\n{books}\n\n"
                              f"MY_BOOKS đang đặt: {E(', '.join(sorted(MY_BOOKS))) or '(mọi nhà)'}")
    elif awaiting and text and not text.startswith("/"):
        ask_soi(chat_id, text)


def handle_callback(chat_id, message_id, data):
    with LOCK:
        STATE["awaiting"].pop(str(chat_id), None)
    if data == "m:open":
        send_menu(chat_id)
        return
    delete_message(chat_id, message_id)
    with LOCK:
        STATE["menus"].pop(str(chat_id), None)
    if data in MENUS:
        send_menu(chat_id, data)
    elif data == "day":
        with_loading(chat_id, "⏳ Đang chấm kèo...", lambda: show_report(chat_id))
    elif data == "st":
        send_message(chat_id, format_stats(), kb_menu_only())
    elif data == "soi":
        with LOCK:
            STATE["awaiting"][str(chat_id)] = True
        save_state()
        send_message(chat_id, "🔍 Nhập tên trận (vd: Arsenal vs Chelsea, hoặc chỉ Arsenal):",
                     kb_menu_only())
    elif data == "fb:main":
        with_loading(chat_id, "⏳ Đang so giá các nhà...",
                     lambda: main_picks(SOCCER_SPORTS, 6, "⚽", "KÈO CHÍNH BÓNG ĐÁ", chat_id))
    elif data == "bb:main":
        with_loading(chat_id, "⏳ Đang so giá các nhà...",
                     lambda: main_picks(BASKET_SPORTS, 12, "🏀", "KÈO CHÍNH BÓNG RỔ", chat_id))
    elif data == "bb:extra":
        with_loading(chat_id, "⏳ Đang soi kèo phụ NBA...", lambda: nba_extras(chat_id))
    elif data == "fb:live":
        with_loading(chat_id, "⏳ Đang quét live...", lambda: format_live(chat_id))
    elif data in ("fb:p3", "fb:p4", "fb:p5"):
        n = int(data[-1])
        with_loading(chat_id, f"⏳ Đang tìm xiên {n}...", lambda: format_parlay(n, chat_id))


def handle_update(upd):
    try:
        cq = upd.get("callback_query")
        msg = cq.get("message") if cq else upd.get("message")
        if cq:
            tg_post("answerCallbackQuery", {"callback_query_id": cq["id"]})
        if not msg:
            return
        chat_id = msg["chat"]["id"]
        if ALLOWED and str(chat_id) not in ALLOWED:
            return
        STATE["last_chat"] = str(chat_id)
        if cq:
            handle_callback(chat_id, msg["message_id"], cq.get("data") or "")
        else:
            handle_text(chat_id, (msg.get("text") or "").strip())
    except Exception as e:
        log("UPDATE ERR:", repr(e))


def telegram_loop():
    pool = ThreadPoolExecutor(max_workers=4)      # quét lâu không làm treo lệnh khác
    while True:
        try:
            r = S.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                      params={"offset": STATE["offset"], "timeout": 25,
                              "allowed_updates": json.dumps(["message", "callback_query"])},
                      timeout=35)
            if not r.ok:
                log("POLL:", r.status_code, r.text[:160])
                time.sleep(5)
                continue
            for upd in r.json().get("result", []):
                STATE["offset"] = upd["update_id"] + 1   # tăng trước: update lỗi không lặp lại
                save_state()
                pool.submit(handle_update, upd)
        except (requests.RequestException, ValueError) as e:
            log("POLL ERR:", e)
            time.sleep(3)


def main():
    if not TG_TOKEN:
        sys.exit("Thiếu TELEGRAM_TOKEN")
    log(f"Bot v2 chạy. Odds {MIN_ODDS}-{MAX_ODDS}. Odds API: {'có' if ODDS_API_KEY else 'THIẾU'}")
    if TG_CHAT:
        threading.Thread(target=live_watcher, daemon=True).start()
    threading.Thread(target=jobs_loop, daemon=True).start()
    threading.Thread(target=settle_loop, daemon=True).start()
    telegram_loop()


if __name__ == "__main__":
    main()
