"""
The Monday report for the shop's admin account: last week (Mon–Sun) against the week before —
money, visits, average check, new clients, occupancy, no-shows, cash-register profit, every barber
with his change, who grew and who dropped, bookings made through the bot. Sent with the 9:00 digest
on Mondays (api/cron_digest.py). Numbers come from analytics.full_report (same as the dashboard).
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import date, datetime, timedelta
from typing import Dict

import analytics

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "api"))
import _kv  # noqa: E402


def _chg(cur, prev) -> str:
    d = analytics.delta(cur or 0, prev or 0)
    if not d:
        return ""
    return " (%s %s)" % ("▲" if d.startswith("+") else "▼", d.lstrip("+−"))


def _pp(cur, prev) -> str:
    if cur is None or prev is None:
        return ""
    d = round(cur - prev, 1)
    return " (%s %s п.п.)" % ("▲" if d >= 0 else "▼", abs(d)) if d else ""


def _bot_bookings(first: date, last: date) -> int:
    days = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    vals = _kv.pipeline(*[["GET", "stats:bot:booked:%s" % d] for d in days])
    return sum(int(float(v)) for v in vals if v)


async def text(client, locations: Dict[int, str], now: datetime) -> str:
    rep = await analytics.full_report(client, locations, "lastweek", now, with_money=True, with_team=True)
    b = rep["bookings"]
    c, p = b["current"]["totals"], b["previous"]["totals"]
    ov, ovp = rep["overall"]["current"] or {}, rep["overall"]["previous"] or {}
    first, last = date.fromisoformat(b["current"]["first"]), date.fromisoformat(b["current"]["last"])
    pf, pl = date.fromisoformat(b["previous"]["first"]), date.fromisoformat(b["previous"]["last"])
    m = (rep.get("money") or {}).get("current", {}).get("totals")
    revenue, prev_rev = ov.get("income_total", c["revenue"]), ovp.get("income_total", p["revenue"])
    lines = [
        "📈 Тиждень %s–%s · порівняно з %s–%s" % (first.strftime("%d.%m"), last.strftime("%d.%m"),
                                                pf.strftime("%d.%m"), pl.strftime("%d.%m")),
        "",
        "💰 Виручка: %s%s" % (analytics.money(revenue), _chg(revenue, prev_rev)),
        "🧾 Середній чек: %s%s" % (analytics.money(ov.get("avg_check", c["avg_check"])),
                                 _chg(ov.get("avg_check", c["avg_check"]), ovp.get("avg_check", p["avg_check"]))),
        "✂️ Візитів: %d%s · ~%s на день" % (c["visits"], _chg(c["visits"], p["visits"]), c["per_day"]),
    ]
    if ov:
        lines.append("🆕 Нових клієнтів: %d%s · завантаженість %s%%%s" % (
            ov.get("new_clients", 0), _chg(ov.get("new_clients"), ovp.get("new_clients")),
            ov.get("occupancy", 0), _pp(ov.get("occupancy"), ovp.get("occupancy"))))
    lines.append("❌ Неявок: %d · скасовано %s%%" % (c["no_show"], ov.get("cancelled_percent", 0)))
    if m:
        lines.append("💵 Прибуток за касами: %s (маржа %s%%)" % (analytics.money(m["profit"]), m["margin"]))
    team = [t for t in rep.get("team", []) if t["visits"] or t["revenue_prev"]]
    if team:
        lines += ["", "🏆 Майстри — виручка за тиждень"]
        for i, t in enumerate(team, 1):
            lines.append("%d. %s — %s%s, %d віз." % (i, t["name"], analytics.money(t["revenue"]),
                                                    _chg(t["revenue"], t["revenue_prev"]), t["visits"]))
        moved = [(t, (t["revenue"] - t["revenue_prev"]) / t["revenue_prev"]) for t in team if t["revenue_prev"]]
        if moved:
            up, down = max(moved, key=lambda x: x[1]), min(moved, key=lambda x: x[1])
            note = []
            if up[1] > 0:
                note.append("📈 найбільше зріс: %s (+%d%%)" % (up[0]["name"].split()[0], round(100 * up[1])))
            if down[1] < 0:
                note.append("📉 найбільше просів: %s (−%d%%)" % (down[0]["name"].split()[0], round(-100 * down[1])))
            if note:
                lines.append(" · ".join(note))
    try:
        n = await asyncio.to_thread(_bot_bookings, first, last)
        lines += ["", "🤖 Через бот: %d %s" % (n, "запис" if n % 10 == 1 and n % 100 != 11 else
                                               "записи" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "записів")]
    except Exception:  # noqa: BLE001 — the counters are an extra
        pass
    return "\n".join(lines)
