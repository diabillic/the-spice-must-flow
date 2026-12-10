"""Water: the meter's readings from EyeOnWater, the gallons they add up to, and possible leaks.

Usage always comes from the register (the meter's running total), never from EyeOnWater's per-hour
figures, which were shown not to add up (2 gallons in a week the register says was 524). A register that
goes down means the meter was reset or replaced: that step counts as nothing and the new value is the base.

Possible leaks, each said once and then once more when it's over:
  flag        the meter's own leak flag is on
  continuous  every one of the last 24 hours shows water used (a running toilet, a dripping pipe)
  spike       yesterday used LEAK_SPIKE_FACTOR times a normal day (the 30-day median) and LEAK_SPIKE_MIN_GAL more
A check that can't be judged (hours missing, too little history) changes nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .bus import BusTool, schema
from .config import Config
from .findings import Finding
from .liberty import cost
from .notice import Section
from .state import State

log = logging.getLogger(__name__)
logging.getLogger("pyonwater").setLevel(logging.WARNING)  # its debug output names the account

HOUR = 3600
DAY = 86400
POLL_EVERY = HOUR
STALE_AFTER = DAY  # no new reading for this long is a problem of its own, never a leak
KEEP = 100 * DAY  # the month before last and a 30-day normal, with room to spare
RATES_EVERY = 30 * DAY
MIN_COVERAGE = 0.9  # of a window, or its gallons say too little
MIN_HISTORY_DAYS = 20  # for a normal day to mean anything
HOST = "eyeonwater.com"
BACKFILL_DAYS = 45  # the first read: enough for the month under way to be whole


@dataclass
class Reading:
    points: list[tuple[float, float]]  # (unix time, register in gallons)
    flags: dict = field(default_factory=dict)


def _steps(points: list[tuple[float, float]]):
    """Consecutive pairs with the water between them; a register that went down counts as nothing."""
    pts = sorted(points)
    for (t0, r0), (t1, r1) in zip(pts, pts[1:]):
        yield t0, t1, max(0.0, r1 - r0)


def hourly_usage(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """(hour start, gallons) for each pair of readings an hour apart; hours across a gap are left out."""
    return [(t0, g) for t0, t1, g in _steps(points) if abs(t1 - t0 - HOUR) <= 60]


def daily_usage(points: list[tuple[float, float]], tz: ZoneInfo) -> dict[str, float]:
    """Gallons per local day, each step counted on the day it started, gaps included."""
    days: dict[str, float] = {}
    for t0, _, g in _steps(points):
        d = datetime.fromtimestamp(t0, tz).date().isoformat()
        days[d] = days.get(d, 0.0) + g
    return days


def leaks(points: list[tuple[float, float]], flags: dict, now: float, tz: ZoneInfo, factor: float,
          min_gal: float) -> dict[str, list[str] | None]:
    """What looks like a leak: key -> the lines saying why. A key that's absent was checked and is fine;
    a key set to None couldn't be judged."""
    found: dict[str, list[str] | None] = {}
    if flags.get("leak") or flags.get("encoder_leak"):
        found["flag"] = ["The meter's own leak flag is on (EyeOnWater shows it too)."]

    hours = hourly_usage(points)
    if hours:
        end = hours[-1][0] + HOUR
        last = [g for t, g in hours if t >= end - DAY]
        if len(last) < 24:
            found["continuous"] = None
        elif all(g > 0 for g in last):
            found["continuous"] = [f"Water was used in every one of the last 24 hours ({sum(last):.0f} gallons), "
                                   "with no quiet hour at all. A running toilet or a dripping pipe looks like this."]
    else:
        found["continuous"] = None

    days = daily_usage(points, tz)
    yesterday = (datetime.fromtimestamp(now, tz).date() - timedelta(days=1))
    before = [days[d.isoformat()] for d in (yesterday - timedelta(days=i) for i in range(1, 31)) if d.isoformat() in days]
    if yesterday.isoformat() not in days or len(before) < MIN_HISTORY_DAYS:
        found["spike"] = None
    else:
        used, normal = days[yesterday.isoformat()], statistics.median(before)
        if used > factor * normal and used - normal >= min_gal:
            times = f"{used / normal:.1f}×" if normal > 0 else "far more than"
            found["spike"] = [f"{yesterday:%a %b} {yesterday.day} used {used:.0f} gallons, {times} a normal day "
                              f"({normal:.0f} gallons)."]
    return found


TITLES = {"flag": "the meter reports a leak", "continuous": "water hasn't stopped for 24 hours",
          "spike": "yesterday used far more water than normal"}


def visible_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", page)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


class Water:
    utility = "water"

    def __init__(self, cfg: Config, state: State, agent, reader=None):
        self.cfg, self.state, self.agent = cfg, state, agent
        self.reader = reader or self.read_eyeonwater
        self.fetch_page = _fetch_page

    @property
    def data(self) -> dict:
        return self.state["water"]

    @property
    def points(self) -> list[tuple[float, float]]:
        return sorted((float(t), r) for t, r in self.data.get("points", {}).items())

    def _login_hash(self) -> str:
        return hashlib.sha256(f"{self.cfg.eyeonwater_username}:{self.cfg.eyeonwater_password}".encode()).hexdigest()

    def due(self, now: float) -> bool:
        if self.data.get("rejected_for") == self._login_hash():
            return False  # the same login was turned down: retrying could lock the account
        return now - float(self.data.get("polled") or 0) >= POLL_EVERY

    # --- Reading the meter ---

    def read_eyeonwater(self) -> Reading:
        days = 2 if self.data.get("points") else BACKFILL_DAYS
        return asyncio.run(_read(self.cfg.eyeonwater_username, self.cfg.eyeonwater_password, days))

    def poll(self, now: float) -> None:
        from pyonwater import EyeOnWaterAuthError
        self.data["polled"] = now
        try:
            reading = self.reader()
        except EyeOnWaterAuthError:
            self.data["rejected_for"] = self._login_hash()
            self.agent.problem("water:login", "EyeOnWater refused the login",
                               ["Check the EYEONWATER_USERNAME and EYEONWATER_PASSWORD secrets. "
                                "Nothing will try again until they change."])
            return
        except Exception as exc:  # the class only: messages can carry account details
            log.warning("Can't read EyeOnWater: %s", type(exc).__name__)
            reading = None
        self.data.pop("rejected_for", None)
        self.agent.clear("water:login")
        if reading:
            stored = self.data.setdefault("points", {})
            for t, r in reading.points:
                stored[str(int(t))] = r
            for t in [t for t in stored if float(t) < now - KEEP]:
                del stored[t]
            self.data["flags"] = reading.flags
        self.check_stale(now)
        if not self.data.get("stale"):
            self.check_leaks(now)
        self.check_rates(now)

    def check_stale(self, now: float) -> None:
        pts = self.points
        newest = pts[-1][0] if pts else None
        if newest is None or now - newest >= STALE_AFTER:
            self.data["stale"] = True
            since = "ever" if newest is None else datetime.fromtimestamp(newest, self.cfg.tz).strftime("%b %d %H:%M")
            self.agent.problem("water:stale", "No new water meter readings for a day",
                               [f"The newest reading is from {since}. Leak checks wait until readings come back."])
        else:
            self.data["stale"] = False
            self.agent.clear("water:stale")

    def check_leaks(self, now: float) -> None:
        found = leaks(self.points, self.data.get("flags") or {}, now, self.cfg.tz, self.cfg.leak_spike_factor,
                      self.cfg.leak_spike_min_gal)
        open_ = self.data.setdefault("leaks", {})
        for key, title in TITLES.items():
            if key in found and found[key] is None:
                continue  # couldn't tell: leave it as it was
            if found.get(key) and key not in open_:
                open_[key] = now
                self.agent.say(f"💧 Possible water leak: {title}", "warning",
                               [Section("", found[key] + ["Check the toilets, taps and anything on a timer."],
                                        bullets=False)])
            elif not found.get(key) and key in open_:
                del open_[key]
                self.agent.say(f"✅ Water: back to normal ({title} no longer)", "ok", [])

    # --- Liberty's rates page ---

    def check_rates(self, now: float) -> None:
        url = self.cfg.liberty_rates_url
        if not url or now - float(self.data.get("rates_checked") or 0) < RATES_EVERY:
            return
        self.data["rates_checked"] = now
        try:
            text = visible_text(self.fetch_page(url))
        except Exception as exc:
            log.warning("Can't read Liberty's rates page: %s", type(exc).__name__)
            return
        digest = hashlib.sha256(text.encode()).hexdigest()
        if self.data.get("rates_hash") and self.data["rates_hash"] != digest:
            self.agent.say("📄 Liberty's rates page changed", "warning",
                           [Section("", [f"Check LIBERTY_RATES against the current tariff: {url}",
                                         "Water costs use the old rates until it's updated."], bullets=False)])
        self.data["rates_hash"] = digest

    # --- What the report and the bus use ---

    def gallons(self, first: str, stop: str) -> float | None:
        """Gallons from local midnight of `first` to local midnight of `stop`; None when readings cover too little."""
        a = datetime.combine(date.fromisoformat(first), datetime.min.time(), self.cfg.tz).timestamp()
        b = datetime.combine(date.fromisoformat(stop), datetime.min.time(), self.cfg.tz).timestamp()
        inside = [p for p in self.points if a <= p[0] <= b]
        if len(inside) < 2 or (inside[-1][0] - inside[0][0]) < MIN_COVERAGE * (b - a):
            return None
        return round(sum(g for _, _, g in _steps(inside)), 1)

    def month(self, first: str, stop: str) -> dict:
        gal = self.gallons(first, stop)
        days = (date.fromisoformat(stop) - date.fromisoformat(first)).days
        return {"billed": [], "gallons": gal,
                "month_cost": None if gal is None else cost(gal, days, self.cfg.liberty_rates),
                "why_missing": None if gal is not None else "water meter readings don't cover the month"}

    def problems(self, now: float) -> list[Finding]:
        return [Finding(f"water:leak:{k}", f"Possible water leak: {TITLES[k]}", "warning")
                for k in self.data.get("leaks", {})]

    def usage(self, days: int = 7) -> dict:
        days = max(1, min(int(days), 365))
        daily = daily_usage(self.points, self.cfg.tz)
        today = datetime.now(self.cfg.tz).date()
        wanted = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        return {"gallons_by_day": {d: round(daily[d], 1) for d in wanted if d in daily},
                "newest_reading": (datetime.fromtimestamp(self.points[-1][0], self.cfg.tz).isoformat(timespec="minutes")
                                   if self.points else None)}

    def leak_status(self) -> dict:
        return {"possible_leaks": {k: TITLES[k] for k in self.data.get("leaks", {})},
                "meter_flags_on": sorted(k for k, v in (self.data.get("flags") or {}).items() if v is True),
                "readings_stale": bool(self.data.get("stale"))}

    def tools(self) -> list[BusTool]:
        return [
            BusTool("spice_water", "Water used per day (gallons) from the meter, newest last. Read-only.",
                    schema({"days": {"type": "integer", "description": "Days, including today, at most 365 (default 7)"}}),
                    self.usage),
            BusTool("spice_leaks", "Possible water leaks right now (the meter's flag, water that never stops, a spike) "
                    "and any meter flags that are on. Read-only.", schema(), self.leak_status),
        ]


async def _read(username: str, password: str, days: int = 2) -> Reading:
    import aiohttp
    from pyonwater import Account, Client
    async with aiohttp.ClientSession() as session:
        account = Account(eow_hostname=HOST, username=username, password=password)
        client = Client(session, account)
        await client.authenticate()
        points, flags = [], {}
        for meter in await account.fetch_meters(client):
            for dp in await meter.read_historical_data(client, days):
                points.append((dp.dt.timestamp(), float(dp.reading)))
            latest = meter.reading
            points.append((latest.dt.timestamp(), float(latest.reading)))
            raw = meter.meter_info.reading.flags
            flags = raw.model_dump(exclude_none=True, exclude={"time"}) if raw else {}
            break  # one meter: the house's
        return Reading(points, flags)


def _fetch_page(url: str) -> str:
    import requests
    r = requests.get(url, timeout=30, headers={"User-Agent": "the-spice-must-flow (checks for rate changes)"})
    r.raise_for_status()
    return r.text
