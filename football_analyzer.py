import math
from sofascore_client import (
    event_odds, event_form, event_lineups, team_recent_matches,
)
from value_detector import evaluate

def _team_form(form, team_id):
    e = form.get(str(team_id)) or form.get(team_id) or {}
    return {
        "gf": float(e.get("goalsFor") or 1.2),
        "ga": float(e.get("goalsAgainst") or 1.2),
        "ppg": float(e.get("pointsPerGame") or 1.2),
    }

def _xg_from_stats(stats):
    """Lấy xG nếu có; fallback dùng shots on target."""
    if not stats:
        return None
    # Sofascore trả statistics dạng list period
    for p in stats.get("statistics", []):
        for item in p.get("groups", []):
            for stat in item.get("statisticsItems", []):
                if "expected goals" in (stat.get("name") or "").lower():
                    try:
                        return float(stat.get("home") or 0), float(stat.get("away") or 0)
                    except Exception:
                        pass
    return None

def _poisson_1x2(hl, al):
    mg = 8
    ph = [math.exp(-hl) * hl**k / math.factorial(k) for k in range(mg + 1)]
    pa = [math.exp(-al) * al**k / math.factorial(k) for k in range(mg + 1)]
    h = d = a = 0.0
    for i in range(mg + 1):
        for j in range(mg + 1):
            p = ph[i] * pa[j]
            if i > j: h += p
            elif i == j: d += p
            else: a += p
    return h, d, a

def _poisson_over(lam, line):
    p_under = sum(math.exp(-lam) * lam**k / math.factorial(k)
                  for k in range(int(line) + 1))
    return max(0.0, 1.0 - p_under), p_under

def _extract_market(markets, keyword, period=None):
    """Trả về dict odds cho market khớp keyword và period."""
    out = {}
    for m in markets:
        name = (m.get("name") or "").lower()
        mperiod = (m.get("period") or "").lower()
        if keyword.lower() not in name:
            continue
        if period and period.lower() not in mperiod:
            continue
        for c in m.get("choices", []):
            cname = (c.get("name") or "").lower()
            try:
                frac = c.get("fractionalValue") or ""
                if "/" in frac:
                    x, y = frac.split("/")
                    price = float(x) / float(y) + 1.0
                else:
                    price = float(c.get("decimalValue") or c.get("odds") or 0)
            except Exception:
                price = 0.0
            if not price:
                continue
            if "1" in cname or "home" in cname:
                out["home"] = price
            elif "x" in cname or "draw" in cname:
                out["draw"] = price
            elif "2" in cname or "away" in cname:
                out["away"] = price
            elif "over" in cname:
                out["over"] = price
            elif "under" in cname:
                out["under"] = price
        if out:
            return out
    return out

def analyze_football_ft(ev, markets):
    eid = ev.get("id")
    home = ev.get("homeTeam", {})
    away = ev.get("awayTeam", {})
    hn, an = home.get("name", "Home"), away.get("name", "Away")
    match = f"{hn} vs {an}"

    form = event_form(eid)
    lineups = event_lineups(eid)
    hf = _team_form(form, home.get("id"))
    af = _team_form(form, away.get("id"))

    # Điều chỉnh nếu chưa có đội hình
    if len((lineups.get("home") or {}).get("players") or []) == 0:
        hf["gf"] *= 0.92
    if len((lineups.get("away") or {}).get("players") or []) == 0:
        af["gf"] *= 0.92

    hl = max(0.35, min(3.2, 0.55*hf["gf"] + 0.45*af["ga"] + 0.15 + 0.02*(hf["ppg"] - af["ppg"])))
    al = max(0.30, min(3.0, 0.55*af["gf"] + 0.45*hf["ga"] + 0.02*(af["ppg"] - hf["ppg"])))

    alerts = []
    # 1X2
    odds_1x2 = _extract_market(markets, "1x2", period="full")
    if odds_1x2:
        ph, pd, pa = _poisson_1x2(hl, al)
        alerts += evaluate({"home": ph, "draw": pd, "away": pa},
                           odds_1x2, "1X2", match, "FT")
    # OU 2.5
    odds_ou = _extract_market(markets, "over/under", period="full")
    if odds_ou:
        po, pu = _poisson_over(hl + al, 2.5)
        alerts += evaluate({"over": po, "under": pu},
                           odds_ou, "OU 2.5", match, "FT")
    # Asian handicap (ví dụ -0.5)
    odds_ah = _extract_market(markets, "asian handicap", period="full")
    if odds_ah and "home" in odds_ah and "away" in odds_ah:
        # xấp xỉ: dùng 1X2 để suy ra xác suất thắng kèo chấp -0.5
        ph, pd, pa = _poisson_1x2(hl, al)
        alerts += evaluate({"home": ph, "away": pd + pa},
                           odds_ah, "AH -0.5", match, "FT")
    return alerts

def analyze_football_live(ev, markets, live_stats=None):
    """
    Kèo rung hiệp 1/2 mốc 0.5/0.75.
    live_stats: dict xG hiện tại nếu có, để cập nhật lambda còn lại.
    """
    eid = ev.get("id")
    home = ev.get("homeTeam", {})
    away = ev.get("awayTeam", {})
    hn, an = home.get("name", "Home"), away.get("name", "Away")
    match = f"{hn} vs {an}"

    # Lấy lambda còn lại: nếu có xG live thì dùng, không thì dùng form
    if live_stats:
        xg_h, xg_a = live_stats
        # Giả định 60 phút đã trôi, còn 30 phút -> scale 0.5
        hl = max(0.1, xg_h * 0.5)
        al = max(0.1, xg_a * 0.5)
    else:
        form = event_form(eid)
        hf = _team_form(form, home.get("id"))
        af = _team_form(form, away.get("id"))
        hl = max(0.3, 0.55*hf["gf"] + 0.45*af["ga"])
        al = max(0.25, 0.55*af["gf"] + 0.45*hf["ga"])

    total_lam = hl + al
    alerts = []
    for line in (0.5, 0.75):
        # Tìm market over/under hiệp 1 hoặc hiệp 2 với line tương ứng
        for period in ("1st half", "2nd half"):
            odds = _extract_market(markets, f"over/under {line}", period=period)
            if not odds:
                continue
            po, pu = _poisson_over(total_lam, line)
            alerts += evaluate({"over": po, "under": pu},
                               odds, f"OU {line} {period}", match, period)
    return alerts
