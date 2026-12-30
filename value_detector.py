from config import MIN_ODDS, MAX_ODDS, MIN_EV, MIN_PROB, KELLY_FRAC

def devig(odds_list):
    inv = [1.0 / o for o in odds_list if o and o > 1]
    s = sum(inv)
    return [x / s for x in inv] if s > 0 else [0.0] * len(odds_list)

def kelly(p, odds):
    b = odds - 1.0
    return max(0.0, (p * b - (1 - p)) / b) * KELLY_FRAC

def evaluate(model_probs, odds_map, market_name, match_name, period="FT"):
    """
    model_probs: {"home":0.55,"draw":0.25,"away":0.20} hoặc {"over":0.6,"under":0.4}
    odds_map:    cùng key, giá trị odds decimal
    Trả về list pick thỏa MIN_ODDS, MIN_PROB, MIN_EV.
    """
    keys = [k for k in model_probs if k in odds_map and odds_map[k]]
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
            "edge": round(p - implied[k], 4),
            "ev": round(ev, 4),
            "kelly": round(kelly(p, odd), 4),
        })
    return picks
