import time
from curl_cffi import requests as cffi_requests

BASE = "https://api.sofascore.com"
HEADERS = {
    "Accept": "application/json",
    "Referer": "https://www.sofascore.com/",
    "X-Requested-With": "XMLHttpRequest",
}

def _get(path, retries=3):
    for i in range(retries):
        try:
            r = cffi_requests.get(
                BASE + path, headers=HEADERS,
                impersonate="chrome120", timeout=20,
            )
            if r.status_code == 200:
                return r.json()
            print(f"HTTP {r.status_code} {path}")
        except Exception as e:
            print("FETCH ERR", e)
        time.sleep(1 + i)
    return None

def events_by_date(sport, date_str):
    """Lấy trận theo ngày: giải đấu -> trận."""
    tours = _get(f"/api/v1/sport/{sport}/scheduled-tournaments/{date_str}/page/1")
    if not tours or "tournaments" not in tours:
        return []
    events = []
    for t in tours["tournaments"][:20]:
        uid = (t.get("uniqueTournament") or {}).get("id")
        if not uid:
            continue
        d = _get(f"/api/v1/unique-tournament/{uid}/scheduled-events/{date_str}")
        if d and "events" in d:
            events.extend(d["events"])
        time.sleep(0.2)
    return events

def live_events(sport):
    d = _get(f"/api/v1/sport/{sport}/events/live")
    return d.get("events", []) if d else []

def event_odds(event_id):
    """Trả về list market, mỗi market có name, period, choices."""
    d = _get(f"/api/v1/event/{event_id}/odds/1/all")
    if not d:
        return []
    return d.get("markets", []) if isinstance(d.get("markets"), list) else []

def event_form(event_id):
    return _get(f"/api/v1/event/{event_id}/pregame-form") or {}

def event_lineups(event_id):
    return _get(f"/api/v1/event/{event_id}/lineups") or {}

def event_statistics(event_id):
    return _get(f"/api/v1/event/{event_id}/statistics") or {}

def team_recent_matches(team_id, n=10):
    d = _get(f"/api/v1/team/{team_id}/events/last/0")
    if not d:
        return []
    return (d.get("events") or [])[:n]

def player_season_stats(player_id, tournament_id, season_id):
    """Thống kê mùa của cầu thủ (điểm trung bình, phút, ...)."""
    path = (f"/api/v1/player/{player_id}/unique-tournament/{tournament_id}"
            f"/season/{season_id}/statistics/overall")
    return _get(path) or {}
