"""The monthly cost picture, posted on the 1st at 9 AM for the month before.

One line per utility: the bills that arrived that month (with their own periods) and the calculated
cost of the calendar month itself, then the totals. A source that's missing says why on its line and
the totals say what they're without. Electric's month figure includes days no bill covers yet; when
the next PSEG bill moves it by a dollar or more, a correction follows.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from datetime import time as clock

from .bus import BusTool, schema
from .config import Config
from .notice import Message, Section
from .state import State

log = logging.getLogger(__name__)

AUTHOR = "The Spice Must Flow"
FOOTER = "Month figures are estimates"
UTILITIES = ("electric", "gas", "water")
REPORT_HOUR = 9
RECHECK_EVERY = 6 * 3600
CORRECT_FOR_DAYS = 62  # the next PSEG bill can take this long to arrive
CORRECT_OVER = 1.0


def _month_key(d: date) -> str:
    return f"{d:%Y-%m}"


def _bounds(month: date) -> tuple[str, str]:
    first = month.replace(day=1)
    stop = (first + timedelta(days=32)).replace(day=1)
    return first.isoformat(), stop.isoformat()


def _short(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%b} {d.day}"


def _total(parts: dict) -> tuple[float, float, list[str]]:
    billed = sum(sum(b.get("amount", b.get("cost", 0)) for b in (p or {}).get("billed", [])) for p in parts.values())
    month = sum(p["month_cost"] for p in parts.values() if p and p.get("month_cost") is not None)
    missing = [u for u in UTILITIES if not parts.get(u) or parts[u].get("month_cost") is None]
    return round(billed, 2), round(month, 2), missing


def _line(utility: str, part: dict | None) -> str:
    name = utility.capitalize()
    if part is None:
        return f"{name}: not set up"
    if utility == "water":
        billed = "not billed here"
    elif part["billed"]:
        unit = "kWh" if utility == "electric" else "therms"
        amounts = []
        for b in part["billed"]:
            used = b.get("kwh") if utility == "electric" else b.get("therms")
            used = f", {used:,.0f} {unit}" if used is not None else ""
            amounts.append(f"${b.get('amount', b.get('cost', 0)):,.2f} ({_short(b['start'])} – {_short(b['end'])}{used})")
        billed = "billed " + " and ".join(amounts)
    else:
        billed = "no bill arrived"
    if part.get("month_cost") is None:
        return f"{name}: {billed}; month unknown: {part.get('why_missing') or 'not enough data'}"
    month = f"month ≈ ${part['month_cost']:,.0f}"
    if utility == "gas" and part.get("heat_cost") is not None:
        month += f" (heat ≈ ${part['heat_cost']:,.0f})"
    if utility == "water" and part.get("gallons") is not None:
        month += f" ({part['gallons']:,.0f} gal)"
    if utility == "electric" and part.get("estimated_days"):
        month += f" ({part['estimated_days']} days estimated until the next bill)"
    return f"{name}: {billed}; {month}" + (_balanced(part["balanced"]) if part.get("balanced") else "")


def _balanced(b: dict) -> str:
    """PSEG's balanced billing: billed so far this plan year against what the electricity cost."""
    gap = b["billed_to_date"] - b["cost_to_date"]
    where = "even" if abs(gap) < 0.5 else f"${abs(gap):,.0f} {'ahead' if gap > 0 else 'behind'}"
    settles = f"; settles in {b['settles']}" if b.get("settles") else ""
    return (f"; balanced billing: {where} (${b['billed_to_date']:,.0f} billed, ${b['cost_to_date']:,.0f} used "
            f"this plan year{settles})")


def monthly(month: date, parts: dict, corrected: bool = False) -> Message:
    billed, total, missing = _total(parts)
    without = f"without {' or '.join(missing)}" if missing else ""
    title = (f"💸 {month:%B %Y}{', corrected' if corrected else ''}: ${total:,.0f} for the month"
             + (f" ({without})" if without else ""))
    lines = [_line(u, parts.get(u)) for u in UTILITIES]
    lines.append(f"Total: billed ${billed:,.2f}; month ≈ ${total:,.0f}" + (f" {without}" if without else ""))
    return Message(title, "info", [Section("", lines, bullets=False)], AUTHOR, footer=FOOTER)


class Report:
    """A source like the others: polled each tick, due on the 1st at 9 AM and every few hours after
    while last month's electric figure can still change."""

    def __init__(self, cfg: Config, state: State, agent, sources: list):
        self.cfg, self.state, self.agent = cfg, state, agent
        self.sources = {getattr(s, "utility", None): s for s in sources}

    @property
    def data(self) -> dict:
        return self.state["report"]

    def _due_month(self, now: float) -> date:
        """The month whose report is due by `now`: last month once the 1st's 9 AM has passed."""
        local = datetime.fromtimestamp(now, self.cfg.tz)
        first = local.date().replace(day=1)
        if local < datetime.combine(first, clock(REPORT_HOUR), self.cfg.tz):
            first = (first - timedelta(days=1)).replace(day=1)
        return (first - timedelta(days=1)).replace(day=1)

    def due(self, now: float) -> bool:
        if self.data.get("sent") != _month_key(self._due_month(now)):
            return True
        return self._correcting(now) and now - float(self.data.get("checked") or 0) >= RECHECK_EVERY

    def _correcting(self, now: float) -> bool:
        return bool(self.data.get("sent_at")) and now - self.data["sent_at"] < CORRECT_FOR_DAYS * 86400

    def parts(self, month: date) -> dict:
        first, stop = _bounds(month)
        out = {}
        for u in UTILITIES:
            source = self.sources.get(u)
            try:
                out[u] = source.month(first, stop) if source else None
            except Exception as exc:
                log.warning("%s month failed: %s", u, type(exc).__name__)
                out[u] = {"billed": [], "month_cost": None, "why_missing": "couldn't be worked out"}
        return out

    def poll(self, now: float) -> None:
        month = self._due_month(now)
        if "sent" not in self.data:  # the first report waits for a whole month the agent watched
            self.data.update(sent=_month_key(month))
            return
        if self.data.get("sent") != _month_key(month):
            parts = self.parts(month)
            msg = monthly(month, parts)
            self.agent.say(msg.title, msg.level, msg.sections, msg.footer)
            self.data.update(sent=_month_key(month), sent_at=now, checked=now,
                             electric=(parts.get("electric") or {}).get("month_cost"))
            return
        if not self._correcting(now):
            return
        self.data["checked"] = now
        electric = self.sources.get("electric")
        if not electric:
            return
        first, stop = _bounds(month)
        now_cost = electric.month(first, stop).get("month_cost")
        was = self.data.get("electric")
        if now_cost is None or (was is not None and abs(now_cost - was) < CORRECT_OVER):
            return
        parts = self.parts(month)
        msg = monthly(month, parts, corrected=True)
        change = (f"Electric: month ≈ ${now_cost:,.0f} (was ${was:,.0f}) now that the next PSEG bill is in"
                  if was is not None else f"Electric: month ≈ ${now_cost:,.0f} now that a PSEG bill is in")
        self.agent.say(msg.title, "info", [Section("", [change, msg.sections[0].lines[-1]], bullets=False)], FOOTER)
        self.data["electric"] = now_cost

    def problems(self, now: float) -> list:
        return []

    # --- Bus tools ---

    def month_tool(self, month: str) -> dict:
        if not re.fullmatch(r"\d{4}-\d{2}", month or ""):
            raise ValueError("month must look like 2026-11")
        when = date.fromisoformat(month + "-01")
        parts = self.parts(when)
        billed, total, missing = _total(parts)
        return {"month": month, "parts": parts, "billed_total": billed, "total": total, "missing": missing,
                "note": "month_cost is the calendar month's own cost, estimated; billed lists the bills that arrived in it."}

    def bills_tool(self, utility: str, count: int = 12) -> dict:
        count = max(1, min(int(count), 36))
        source = self.sources.get(utility)
        if utility not in ("electric", "gas"):
            raise ValueError("utility must be electric or gas (water isn't billed through this agent)")
        if not source:
            return {"utility": utility, "bills": [], "note": "not set up"}
        bills = source.bills() if utility == "electric" else source.data.get("bills", [])
        return {"utility": utility, "bills": bills[-count:]}

    def tools(self) -> list[BusTool]:
        return [
            BusTool("spice_month", "One month's household utility costs: per utility (electric PSEG, gas National "
                    "Grid, water Liberty) the bills that arrived and the estimated cost of the calendar month, "
                    "and the totals. Read-only.",
                    schema({"month": {"type": "string", "description": "YYYY-MM"}}, ["month"]), self.month_tool),
            BusTool("spice_bills", "Recent electric (PSEG) or gas (National Grid) bills: period, usage and amount. "
                    "Read-only.",
                    schema({"utility": {"type": "string", "enum": ["electric", "gas"]},
                            "count": {"type": "integer", "description": "How many, newest last, at most 36 (default 12)"}},
                           ["utility"]), self.bills_tool),
        ]
