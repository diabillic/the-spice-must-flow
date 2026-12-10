"""What the heat costs: boiler run time from sensi-agent's thermostats, priced from National Grid gas bills.

A modulating boiler burns anything from a tenth of its rating to all of it, so its rating says little
about the gas used. Instead, each bill gives the burn rate: the therms left after the household's
non-heating use, divided by the hours the heat ran in that period. It's an estimate, and it can only
be as good as the assumption that non-heating use stays near the summer level.

National Grid has no official API for this: see README. Run time is recorded by sensi-agent and fetched
from its bus (sensi.py) whenever an estimate needs it; when it can't be had, that is said, never $0.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import logging
import queue
import statistics
import threading
import time
from datetime import date, datetime, timedelta
from datetime import time as clock

import aiohttp
from py_nationalgrid import InvalidAuthError, NationalGridClient, NationalGridConfig, create_cookie_jar

from .bus import BusTool, schema
from .findings import Finding
from .notice import Section
from .state import State

log = logging.getLogger(__name__)
logging.getLogger("py_nationalgrid").setLevel(logging.WARNING)  # its debug output names the account

DAY = 86400
KEEP_BILLS = 36
RUNTIME_DAYS = 799  # sensi-agent keeps 800 days and refuses a longer range
RECENT_BILLS = 12  # enough for a full year of seasons, and rates older than that have moved on
FETCH_EVERY = DAY  # a bill arrives monthly, so there's no reason to sign in more often
RETRY_AFTER = 6 * 3600  # not sooner: repeated sign-ins could lock the account
FETCH_TIMEOUT = 300
STALE_AFTER = 3 * DAY  # no successful fetch for this long is worth saying
MIN_COVERAGE = 0.5  # of a bill period, or its run time says too little about its gas
MIN_RUN_HOURS = 5  # summer bills have too little heating to work out a burn rate from


# --- Reading the bills ---

def normalize(records: list[dict]) -> list[dict]:
    """Keeps only the numbers this needs, oldest first: no account, customer or address details."""
    bills = []
    for r in records:
        try:
            bills.append({"start": r["readFromDate"][:10], "end": r["readDate"][:10], "days": int(r["readDays"]),
                          "therms": float(r["totalTherms"]), "delivery": float(r["utilityCharges"]),
                          "supply": float(r["supplierCharges"]), "read": str(r.get("readType") or "")})
        except (KeyError, TypeError, ValueError):
            log.warning("Skipping a gas bill with missing fields")
    return sorted(bills, key=lambda b: b["end"])[-KEEP_BILLS:]


async def _fetch(username: str, password: str) -> list[dict]:
    config = NationalGridConfig(username=username, password=password)
    async with aiohttp.ClientSession(cookie_jar=create_cookie_jar()) as session:
        async with NationalGridClient(config=config, session=session) as client:
            for link in await client.get_linked_accounts():
                account = link["billingAccountId"]
                billing = await client.get_billing_account(account)
                if any(f.get("type") == "GAS" for f in billing.get("fuelTypes", [])):
                    return normalize(await client.get_gas_bill_history(account, str(billing["customerNumber"])))
    return []


def fetch_bills(username: str, password: str) -> list[dict]:
    return asyncio.run(asyncio.wait_for(_fetch(username, password), FETCH_TIMEOUT))


# --- The arithmetic ---

def baseline(bills: list[dict]) -> float | None:
    """Therms a day used for everything but heat: the three lowest recent bills, which are summer ones."""
    rates = sorted(b["therms"] / b["days"] for b in bills[-RECENT_BILLS:] if b["days"] > 0)
    return statistics.mean(rates[:3]) if len(rates) >= 3 else None


def delivery_slope(bills: list[dict]) -> float | None:
    """What delivery charges add per extra therm at heating-season usage. Delivery is tiered, so only
    the busier half of the year shows the rate that heat actually pays."""
    recent = bills[-RECENT_BILLS:]
    if len(recent) < 4:
        return None
    middle = statistics.median(b["therms"] for b in recent)
    busy = [b for b in recent if b["therms"] > middle]
    if len(busy) < 3 or max(b["therms"] for b in busy) - min(b["therms"] for b in busy) < 30:
        return None
    return max(0.0, statistics.linear_regression([b["therms"] for b in busy], [b["delivery"] for b in busy]).slope)


def price_per_therm(bills: list[dict]) -> dict | None:
    """The cost of one more therm: this delivery slope plus the latest bill's supply price."""
    usable = [b for b in bills if b["therms"] > 0]
    if not usable:
        return None
    slope = delivery_slope(usable)
    if slope is None:  # too little history: the busiest bill's delivery rate is the nearest thing
        busiest = max(usable, key=lambda b: b["therms"])
        slope = busiest["delivery"] / busiest["therms"]
    supply = usable[-1]["supply"] / usable[-1]["therms"]
    return {"delivery": round(slope, 3), "supply": round(supply, 3), "total": round(slope + supply, 3),
            "supply_from_bill": usable[-1]["end"]}


def delivery_per_day(bills: list[dict], therms_per_day: float) -> float | None:
    """Delivery charges a day at a usage rate, read off the recent bills. Going by the bills themselves
    takes in the fixed charge and every tier, which a price per therm can't."""
    points = sorted((b["therms"] / b["days"], b["delivery"] / b["days"]) for b in bills[-RECENT_BILLS:] if b["days"] > 0)
    if not points:
        return None
    if therms_per_day <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in itertools.pairwise(points):
        if therms_per_day <= x1:
            return y0 + (y1 - y0) * (therms_per_day - x0) / (x1 - x0) if x1 > x0 else y1
    return points[-1][1] + (therms_per_day - points[-1][0]) * (delivery_slope(bills) or 0)  # colder than any bill


def gas_cost(bills: list[dict], therms: float, days: float) -> float | None:
    """What `therms` over `days` would come to on a bill: delivery, plus supply at the latest bill's price."""
    price = price_per_therm(bills)
    delivery = delivery_per_day(bills, therms / days) if days > 0 else None
    return None if price is None or delivery is None else delivery * days + therms * price["supply"]


def window(days: dict, first: str, stop: str) -> dict:
    """Run time from date `first` up to but not including `stop`, in seconds."""
    total = {"watched": 0.0, "boiler": 0.0, "thermostats": {}}
    for day, entry in days.items():
        if first <= day < stop:
            total["watched"] += entry.get("watched", 0)
            total["boiler"] += entry.get("boiler", 0)
            for name, seconds in entry.get("thermostats", {}).items():
                total["thermostats"][name] = total["thermostats"].get(name, 0) + seconds
    return total


def bill_heating(bill: dict, days: dict, base: float) -> dict | None:
    """One bill's heating therms against its run time, or None if the two can't be compared."""
    if bill["days"] <= 0 or bill["read"].lower() != "actual":  # an estimated read isn't what was burned
        return None
    ran = window(days, bill["start"], bill["end"])
    coverage = min(1.0, ran["watched"] / (bill["days"] * DAY))
    hours = ran["boiler"] / 3600
    heating = max(0.0, bill["therms"] - base * bill["days"])
    if coverage < MIN_COVERAGE or hours < MIN_RUN_HOURS or heating <= 0:
        return None
    # Heating outside the watched part of the period has no run time to go with it.
    return {"bill_end": bill["end"], "heating_therms": round(heating, 1), "run_hours": round(hours, 1),
            "coverage": round(coverage, 2), "therms_per_hour": round(heating * coverage / hours, 3)}


def calibrate(bills: list[dict], days: dict) -> dict | None:
    """The burn rate from the newest bill that has one. Boilers fire lower in mild weather, so the
    newest is the closest to the weather being estimated."""
    base = baseline(bills)
    if base is None:
        return None
    for bill in reversed(bills):
        found = bill_heating(bill, days, base)
        if found:
            return found
    return None


def _short(day: str) -> str:
    return f"{date.fromisoformat(day):%b} {date.fromisoformat(day).day}"


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


class Gas:
    """National Grid as a source: polled every tick, it fetches daily (on its own thread), announces new
    bills and posts the Sunday report. With `messages` off it does all of that silently, keeping its
    record up to date, so turning messages on later never repeats the past."""

    utility = "gas"

    def __init__(self, state: State, username: str, password: str, agent, runtime_source, messages: bool = False,
                 report_day: int = 6, report_hour: int = 8):
        self.state, self.agent, self.runtime_source = state, agent, runtime_source
        self.username, self.password = username, password
        self.messages = messages
        self.report_day, self.report_hour = report_day, report_hour
        self.results: queue.Queue = queue.Queue()
        self.fetching = False

    @property
    def data(self) -> dict:
        return self.state["gas"]

    def _login_hash(self) -> str:
        return hashlib.sha256(f"{self.username}:{self.password}".encode()).hexdigest()

    def seed(self) -> None:
        """Every bill already known counts as announced."""
        bills = self.data.get("bills", [])
        if bills:
            self.data["announced"] = bills[-1]["end"]

    # --- Run time, from sensi-agent ---

    def _runtime(self, first: str, stop: str) -> dict | None:
        """Run time for [first, stop) and for the recent bills' periods, in one call; None if it can't be had."""
        starts = [b["start"] for b in self.data.get("bills", [])[-RECENT_BILLS:]]
        earliest = (date.fromisoformat(stop) - timedelta(days=RUNTIME_DAYS)).isoformat()
        start = max(min([first] + starts), earliest)
        try:
            got = self.runtime_source.runtime(start, stop)
        except Exception as exc:
            log.warning("Run time failed: %s", type(exc).__name__)
            return None
        return got if isinstance(got, dict) and isinstance(got.get("days"), dict) else None

    # --- Fetching, off the main loop since a sign-in takes a while ---

    def _worker(self) -> None:
        try:
            self.results.put(("ok", fetch_bills(self.username, self.password)))
        except InvalidAuthError:
            self.results.put(("rejected", None))
        except Exception as exc:  # the class only: messages from a login flow can carry details
            log.warning("Can't read National Grid: %s", type(exc).__name__)
            self.results.put(("failed", None))

    def _fetch_if_due(self, now: float) -> None:
        try:
            outcome, bills = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.fetching = False
            self.data["rejected"] = outcome == "rejected"
            self.data["rejected_for"] = self._login_hash() if outcome == "rejected" else None
            self.data["next_fetch"] = now + (RETRY_AFTER if outcome == "failed" else FETCH_EVERY)
            if outcome == "ok":
                self.data["ok_at"] = now
                if bills:
                    self.data["bills"] = bills
                log.info("National Grid: %d gas bills", len(bills))
        if self.data.get("rejected") and self.data.get("rejected_for") == self._login_hash():
            return  # same login as the one turned down: retrying could lock the account
        if not self.fetching and now >= self.data.get("next_fetch", 0):
            self.fetching = True
            threading.Thread(target=self._worker, name="national-grid", daemon=True).start()

    # --- What gets said ---

    def _zones(self, ran: dict, names: list[str]) -> dict:
        """Seconds each thermostat called for heat, including any that never did."""
        return dict(sorted({**{n: 0 for n in names}, **ran["thermostats"]}.items()))

    def _estimate(self, ran: dict, days: float, run_days: dict, names: list[str]) -> dict:
        """Run time over `days` turned into therms and dollars, as far as the bills allow. The whole
        bill is costed first, and heat's share is what it adds to the cost of the other gas alone."""
        bills = self.data.get("bills", [])
        rate, base = calibrate(bills, run_days), baseline(bills)
        out = {"runtime_missing": False, "boiler_hours": round(ran["boiler"] / 3600, 1),
               "watched_days": round(ran["watched"] / DAY, 1),
               "hours_by_thermostat": {k: round(v / 3600, 1) for k, v in self._zones(ran, names).items()},
               "burn_rate": rate, "cost_of_one_more_therm": price_per_therm(bills), "estimated_heat_therms": None,
               "estimated_other_therms": None, "estimated_total_cost": None, "estimated_heat_cost": None,
               "estimated_other_cost": None}
        if base is None or days <= 0:
            return out
        other = base * days
        other_cost = gas_cost(bills, other, days)
        out["estimated_other_therms"] = round(other, 1)
        if other_cost is not None:
            out["estimated_other_cost"] = round(other_cost, 2)
        if rate and other_cost is not None:
            heat = ran["boiler"] / 3600 * rate["therms_per_hour"]
            total_cost = gas_cost(bills, heat + other, days)
            out["estimated_heat_therms"] = round(heat, 1)
            out["estimated_total_cost"] = round(total_cost, 2)
            out["estimated_heat_cost"] = round(max(0.0, total_cost - other_cost), 2)
        return out

    def estimate(self, first: str, stop: str, days: float | None = None) -> dict:
        """The estimate for [first, stop); `days` is the span it covers when that isn't whole days."""
        span = (date.fromisoformat(stop) - date.fromisoformat(first)).days if days is None else days
        got = self._runtime(first, stop)
        if got is None:
            return {"runtime_missing": True, "boiler_hours": None, "estimated_heat_therms": None,
                    "estimated_other_therms": None, "estimated_total_cost": None, "estimated_heat_cost": None,
                    "estimated_other_cost": None, "cost_of_one_more_therm": price_per_therm(self.data.get("bills", []))}
        return self._estimate(window(got["days"], first, stop), span, got["days"], got.get("thermostats") or [])

    def report(self, first: str, stop: str) -> tuple[str, list[str], str]:
        span = (date.fromisoformat(stop) - date.fromisoformat(first)).days
        got = self._runtime(first, stop)
        if got is None:
            return ("🔥 Heating last week: run time missing",
                    ["sensi-agent couldn't be reached for the thermostats' run time, so there's no heating "
                     "estimate this week. The next report tries again."], "")
        ran = window(got["days"], first, stop)
        est = self._estimate(ran, span, got["days"], got.get("thermostats") or [])
        zones = self._zones(ran, got.get("thermostats") or [])
        lines = [f"{name}: {_duration(seconds)}" for name, seconds in zones.items()]
        lines.append(f"Boiler: {_duration(ran['boiler'])} in all" + (", since zones can run together" if len(zones) > 1 else ""))
        if est["estimated_total_cost"] is not None:
            title = f"🔥 Gas last week: about ${est['estimated_total_cost']:.0f}"
            lines.append(f"About ${est['estimated_heat_cost']:.0f} for heat "
                         f"({est['estimated_heat_therms']:.0f} therms), ${est['estimated_other_cost']:.0f} for hot water, "
                         f"cooking and fixed charges ({est['estimated_other_therms']:.0f} therms)")
        else:
            title = f"🔥 Heating last week: {_duration(ran['boiler'])} of run time"
            lines.append("The cost starts after the next gas bill: it takes a bill's worth of run time "
                         "to work out what the boiler burns")
        if ran["watched"] < (span - 0.1) * DAY:
            lines.append(f"Watched {ran['watched'] / DAY:.1f} of {span} days, so this can be low")
        return title, lines, "A rough estimate"

    def _report_if_due(self, now: float) -> None:
        local = datetime.fromtimestamp(now)
        due_day = local.date() - timedelta(days=(local.weekday() - self.report_day) % 7)
        if local < datetime.combine(due_day, clock(self.report_hour)):
            due_day -= timedelta(days=7)
        due = due_day.isoformat()
        if "last_report" not in self.data:  # the first report waits for a whole week of run time
            self.data["last_report"] = due
            return
        if self.data["last_report"] == due:
            return
        if self.messages:
            title, lines, footer = self.report((due_day - timedelta(days=7)).isoformat(), due)
            self.agent.say(title, "info", [Section("", lines, bullets=False)], footer)
        self.data["last_report"] = due

    def bill_message(self, bill: dict) -> tuple[str, list[str]]:
        bills = self.data.get("bills", [])
        cost = bill["delivery"] + bill["supply"]
        lines = [f"{_short(bill['start'])} to {_short(bill['end'])} ({bill['days']} days): "
                 f"delivery ${bill['delivery']:.2f}, supply ${bill['supply']:.2f}"]
        got = self._runtime(bill["start"], bill["end"])
        base = baseline(bills)
        if got is None:
            lines.append("No heating split: sensi-agent couldn't be reached for the run time")
        elif base is not None and (found := bill_heating(bill, got["days"], base)):
            lines.append(f"Heating about {found['heating_therms']:.0f} therms, the rest hot water and cooking")
            lines.append(f"Boiler ran {found['run_hours']:.0f} h, so about {found['therms_per_hour']:.2f} therms per hour")
            earlier = calibrate([b for b in bills if b["end"] < bill["end"]], got["days"])
            if earlier:
                expected = found["run_hours"] * earlier["therms_per_hour"]
                actual = found["run_hours"] * found["therms_per_hour"]
                lines.append(f"The estimate was about {expected:.0f} therms and the bill works out to about {actual:.0f}")
        return f"🧾 Gas bill: {bill['therms']:.0f} therms, ${cost:.2f}", lines

    def _announce_bill(self) -> None:
        bills = self.data.get("bills", [])
        if not bills:
            return
        newest = bills[-1]
        if "announced" not in self.data:  # bills from before the agent knew about them aren't news
            self.data["announced"] = newest["end"]
            return
        if newest["end"] <= self.data["announced"]:
            return
        if self.messages:
            title, lines = self.bill_message(newest)
            self.agent.say(title, "info", [Section("", lines, bullets=False)])
        self.data["announced"] = newest["end"]

    def _say_problems(self, now: float) -> None:
        if not self.messages:
            return  # sensi-agent still says these until the switch-over
        found = {f.key: f for f in self.problems(now)}
        for key, title, line in (("gas:login", "National Grid rejected the login",
                                  "Check NATIONALGRID_USERNAME and NATIONALGRID_PASSWORD. Nothing tries again until they change."),
                                 ("gas:stale", "No gas bill data from National Grid for 3 days",
                                  "Signing in keeps failing; the bills already fetched are still used.")):
            if key in found:
                self.agent.problem(key, title, [line])
            else:
                self.agent.clear(key)

    # --- The agent's source interface ---

    def due(self, now: float) -> bool:
        return True  # cheap: everything below keeps its own schedule

    def poll(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._fetch_if_due(now)
        self._announce_bill()
        self._report_if_due(now)
        self._say_problems(now)

    def problems(self, now: float | None = None) -> list[Finding]:
        now = time.time() if now is None else now
        if self.data.get("rejected"):
            return [Finding("gas:login", "National Grid rejected the login: check NATIONALGRID_USERNAME and "
                            "NATIONALGRID_PASSWORD", "warning")]
        ok_at = self.data.get("ok_at")
        if ok_at and now - ok_at >= STALE_AFTER:
            since = time.strftime("%b %d", time.localtime(ok_at))
            return [Finding("gas:stale", f"No gas bill data from National Grid since {since}", "warning")]
        return []

    # --- What the report and the bus use ---

    def month(self, first: str, stop: str) -> dict:
        """The bills that ended in [first, stop) and the estimate of the month's own gas."""
        billed = [{"start": b["start"], "end": b["end"], "days": b["days"], "therms": b["therms"],
                   "cost": round(b["delivery"] + b["supply"], 2)}
                  for b in self.data.get("bills", []) if first <= b["end"] < stop]
        est = self.estimate(first, stop)
        why = None
        if est["runtime_missing"]:
            why = "run time from sensi-agent was missing"
        elif est["estimated_total_cost"] is None:
            why = "not enough gas bills yet to price it"
        return {"billed": billed, "month_cost": est["estimated_total_cost"], "heat_cost": est["estimated_heat_cost"],
                "therms": None if est["estimated_heat_therms"] is None
                else round(est["estimated_heat_therms"] + est["estimated_other_therms"], 1),
                "why_missing": why}

    def status(self, days: int = 7, now: float | None = None) -> dict:
        """The last `days` days including today, with the bills behind the numbers."""
        now = time.time() if now is None else now
        days = max(1, min(int(days), 365))
        today = datetime.fromtimestamp(now).date()
        first = today - timedelta(days=days - 1)
        elapsed = (now - datetime.combine(first, clock()).timestamp()) / DAY
        bills = self.data.get("bills", [])
        base = baseline(bills)
        return {"from": first.isoformat(), "through": today.isoformat(),
                **self.estimate(first.isoformat(), (today + timedelta(days=1)).isoformat(), elapsed),
                "non_heating_therms_per_day": round(base, 2) if base is not None else None,
                "recent_bills": bills[-RECENT_BILLS:],
                "note": "A rough estimate: boiler hours from the thermostats (via sensi-agent), burn rate and prices "
                        "from the bills. Total cost is all gas including fixed charges; heat cost is what heat adds "
                        "to that. Thermostat hours overlap, so they can add up to more than the boiler hours."}

    def tools(self) -> list[BusTool]:
        return [BusTool("spice_gas_cost", "Gas (National Grid) over the last few days: boiler run time from the "
                        "thermostats, the therms and dollars it works out to, and the recent bills behind the numbers. "
                        "A rough estimate. Read-only.",
                        schema({"days": {"type": "integer", "description": "Days, including today, at most 365 (default 7)"}}),
                        lambda days=7: self.status(days))]
