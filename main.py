import os
import time
from datetime import datetime, timezone, timedelta
import requests

from sofascore_client import (
    events_by_date, live_events, event_odds, event_statistics,
)
from football_analyzer import analyze_football_ft, analyze_football_live
from basketball_analyzer import analyze_basketball
from config import MIN_ODDS, MIN_EV

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

def send_tg(text):
    if not TG_TOKEN or not TG_CHAT:
        print("NO TELEGRAM CONFIG")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text[:4000],
                  "disable_web_page_preview": True},
            timeout=15,
        )
    except Exception as e:
        print("TG ERROR:", e)

def scan_football(date_str):
    alerts = []
    events = events_by_date("football", date_str)
    for ev in events[:30]:
        markets = event_odds(ev.get("id"))
        time.sleep(0.3)
        if markets:
            alerts += analyze_football_ft(ev, markets)

    # Kèo rung: quét live events
    live = live_events("football")
    for ev in live[:20]:
        markets = event_odds(ev.get("id"))
        stats = event_statistics(ev.get("id"))
        time.sleep(0.3)
        if markets:
            alerts += analyze_football_live(ev, markets, stats)
    return alerts

def scan_basketball(date_str):
    alerts = []
    events = events_by_date("basketball", date_str)
    for ev in events[:30]:
        markets = event_odds(ev.get("id"))
        time.sleep(0.3)
        if markets:
            alerts += analyze_basketball(ev, markets)
    return alerts

def run():
    date_str = os.environ.get("SCAN_DATE") or (
        datetime.now(timezone.utc) + timedelta(hours=7)
    ).strftime("%Y-%m-%d")

    all_alerts = []
    all_alerts += scan_football(date_str)
    all_alerts += scan_basketball(date_str)

    if not all_alerts:
        send_tg(f"[BetBot] {date_str}: Không có kèo nào đạt odds≥{MIN_ODDS}, EV≥{MIN_EV:.0%}.")
        return

    lines = [f"[BetBot] {date_str} — {len(all_alerts)} kèo:"]
    for a in sorted(all_alerts, key=lambda x: -x["ev"])[:20]:
        lines.append(
            f"{a['match']} | {a['market']} {a['outcome']} @ {a['odds']:.2f} | "
            f"p={a['model_prob']:.1%} (imp {a['implied_prob']:.1%}) | "
            f"EV={a['ev']:+.1%} | Kelly={a['kelly']:.1%}"
        )
    send_tg("\n".join(lines))

if __name__ == "__main__":
    run()
