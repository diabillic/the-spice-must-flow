"""Environment-driven configuration. Each source (water, electric, gas) is on only when all of its
settings are there; half of a login is refused rather than half-working."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

STATE_DIR = "/var/lib/the-spice-must-flow"


def _int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {raw!r}") from None
    if not lo <= value <= hi:
        raise SystemExit(f"{name} must be from {lo} to {hi}, got {value}")
    return value


def _float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {raw!r}") from None
    if not lo <= value <= hi:
        raise SystemExit(f"{name} must be from {lo} to {hi}, got {value}")
    return value


def _list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]


def _get(name: str, strip: bool = True) -> str:
    raw = os.environ.get(name, "")
    return raw.strip() if strip else raw


def _together(names: list[str], what: str) -> bool:
    """True when every setting is there, False when none is; SystemExit for some but not all."""
    have = [n for n in names if _get(n)]
    if have and len(have) < len(names):
        missing = ", ".join(n for n in names if n not in have)
        raise SystemExit(f"{what} needs {', '.join(names)} together: {missing} missing")
    return bool(have)


def _number(value, lo: float = 0) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= lo


def parse_rates(raw: str) -> dict:
    """Liberty's water rates: {"service_charge": $/month, "per_1000_gal": $ or "tiers": [[upto_gal|null, $/1000], ...],
    "surcharge_pct": %, "tax_pct": %}."""
    try:
        rates = json.loads(raw)
    except ValueError:
        raise SystemExit("LIBERTY_RATES isn't JSON") from None
    ok = isinstance(rates, dict) and _number(rates.get("service_charge"))
    ok = ok and all(_number(rates.get(k, 0)) for k in ("surcharge_pct", "tax_pct"))
    if ok and "tiers" in rates:
        tiers = rates["tiers"]
        ok = isinstance(tiers, list) and bool(tiers) and all(
            isinstance(t, list) and len(t) == 2 and (t[0] is None or _number(t[0], 1)) and _number(t[1]) for t in tiers)
        ok = ok and tiers[-1][0] is None  # the last tier takes everything above the others
    else:
        ok = ok and _number(rates.get("per_1000_gal"))
    if not ok:
        raise SystemExit("LIBERTY_RATES needs service_charge, per_1000_gal or tiers, surcharge_pct and tax_pct, "
                         "none negative (see README)")
    return rates


@dataclass
class Config:
    notify_urls: list[str]
    timezone: str = "America/New_York"

    # Water: EyeOnWater meter readings, priced at Liberty's rates
    eyeonwater_username: str = ""
    eyeonwater_password: str = ""
    liberty_rates: dict = field(default_factory=dict)
    liberty_rates_url: str = ""
    leak_spike_factor: float = 3.0
    leak_spike_min_gal: int = 100

    # Electric: PSEG bills in a Microsoft 365 shared mailbox, read through Graph
    graph_tenant_id: str = ""
    graph_client_id: str = ""
    graph_client_secret: str = ""
    graph_secret_expires: date | None = None
    bills_mailbox: str = ""
    pseg_sender: str = ""
    pseg_pdf_password: str = ""  # PSEG locks the bill PDF
    bills_forwarder: str = ""  # who forwards PSEG's emails into the mailbox, if they aren't redirected

    # Gas: National Grid bills, with boiler run time from sensi-agent's bus
    nationalgrid_username: str = ""
    nationalgrid_password: str = ""
    sensi_bus_url: str = ""
    gas_messages: bool = False
    gas_report_day: int = 6  # Monday is 0
    gas_report_hour: int = 8

    # Agent bus: MCP endpoint for the assistant
    bus_token: str = ""
    bus_port: int = 8765
    approval_mode: str = "client"
    approval_notify_urls: list[str] = field(default_factory=list)

    state_dir: str = STATE_DIR

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def state_path(self) -> str:
        return os.path.join(self.state_dir, "state.json")

    @property
    def run_now_path(self) -> str:
        return os.path.join(self.state_dir, "run-now")

    @property
    def water_on(self) -> bool:
        return bool(self.eyeonwater_username and self.liberty_rates)

    @property
    def electric_on(self) -> bool:
        return bool(self.graph_client_secret and self.bills_mailbox)

    @property
    def gas_on(self) -> bool:
        return bool(self.nationalgrid_username)

    @classmethod
    def from_env(cls) -> "Config":
        notify = _list("NOTIFY_URLS")
        if not notify:
            raise SystemExit("NOTIFY_URLS is required")
        zone = _get("TIMEZONE") or "America/New_York"
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise SystemExit(f"TIMEZONE {zone!r} isn't a known time zone") from None

        water = _together(["EYEONWATER_USERNAME", "EYEONWATER_PASSWORD"], "Water")
        rates = {}
        if water:
            if not _get("LIBERTY_RATES"):
                raise SystemExit("LIBERTY_RATES is required with the EyeOnWater login (see README)")
            rates = parse_rates(_get("LIBERTY_RATES"))
        electric = _together(["GRAPH_TENANT_ID", "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET", "BILLS_MAILBOX",
                              "PSEG_SENDER"], "Electric")
        gas = _together(["NATIONALGRID_USERNAME", "NATIONALGRID_PASSWORD"], "Gas")
        expires = None
        if _get("GRAPH_SECRET_EXPIRES"):
            try:
                expires = date.fromisoformat(_get("GRAPH_SECRET_EXPIRES"))
            except ValueError:
                raise SystemExit("GRAPH_SECRET_EXPIRES must be a date like 2027-12-01") from None
        day = (_get("GAS_REPORT_DAY") or "sun").lower()[:3]
        days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        if day not in days:
            raise SystemExit(f"GAS_REPORT_DAY must be a day of the week, got {day!r}")
        return cls(
            notify_urls=notify,
            timezone=zone,
            eyeonwater_username=_get("EYEONWATER_USERNAME") if water else "",
            eyeonwater_password=_get("EYEONWATER_PASSWORD", strip=False) if water else "",
            liberty_rates=rates,
            liberty_rates_url=_get("LIBERTY_RATES_URL"),
            leak_spike_factor=_float("LEAK_SPIKE_FACTOR", 3.0, 1.5, 20),
            leak_spike_min_gal=_int("LEAK_SPIKE_MIN_GAL", 100, 10, 10000),
            graph_tenant_id=_get("GRAPH_TENANT_ID") if electric else "",
            graph_client_id=_get("GRAPH_CLIENT_ID") if electric else "",
            graph_client_secret=_get("GRAPH_CLIENT_SECRET", strip=False).strip() if electric else "",
            graph_secret_expires=expires,
            bills_mailbox=_get("BILLS_MAILBOX") if electric else "",
            pseg_sender=_get("PSEG_SENDER").lower() if electric else "",
            pseg_pdf_password=_get("PSEG_PDF_PASSWORD") if electric else "",
            bills_forwarder=_get("BILLS_FORWARDER").lower() if electric else "",
            nationalgrid_username=_get("NATIONALGRID_USERNAME") if gas else "",
            nationalgrid_password=_get("NATIONALGRID_PASSWORD", strip=False) if gas else "",
            sensi_bus_url=_get("SENSI_BUS_URL"),
            gas_messages=_get("GAS_MESSAGES").lower() in ("1", "true", "yes", "on"),
            gas_report_day=days.index(day),
            gas_report_hour=_int("GAS_REPORT_HOUR", 8, 0, 23),
            bus_token=_get("AGENT_BUS_TOKEN"),
            bus_port=_int("AGENT_BUS_PORT", 8765, 1, 65535),
            approval_mode=_get("APPROVAL_MODE").lower() or "client",
            approval_notify_urls=_list("APPROVAL_NOTIFY_URLS"),
            state_dir=_get("STATE_DIR") or STATE_DIR,
        )
