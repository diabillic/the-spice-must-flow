from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from spice_must_flow.water import Reading, Water, daily_usage, hourly_usage, leaks

TZ = ZoneInfo("America/New_York")
H = 3600


def at(day: str, hour: int = 0) -> float:
    return datetime.fromisoformat(day).replace(hour=hour, tzinfo=TZ).timestamp()


def series(start: float, per_hour: list[float], base: float = 1000.0) -> list[tuple[float, float]]:
    out, reg = [(start, base)], base
    for i, g in enumerate(per_hour, 1):
        reg += g
        out.append((start + i * H, reg))
    return out


# --- usage from the register ---

def test_usage_is_register_differences():
    pts = series(at("2026-12-01"), [1.0, 0.0, 2.5])
    assert [g for _, g in hourly_usage(pts)] == [1.0, 0.0, 2.5]


def test_register_drop_is_a_reset():
    t = at("2026-12-01")
    pts = [(t, 1000.0), (t + H, 1004.0), (t + 2 * H, 3.0), (t + 3 * H, 5.0)]
    assert [g for _, g in hourly_usage(pts)] == [4.0, 0.0, 2.0]


def test_hours_across_a_gap_are_left_out_but_days_keep_the_water():
    t = at("2026-12-01")
    pts = [(t, 1000.0), (t + H, 1001.0), (t + 5 * H, 1009.0)]
    assert [g for _, g in hourly_usage(pts)] == [1.0]
    assert daily_usage(pts, TZ)["2026-12-01"] == pytest.approx(9.0)


# --- leaks ---

def usage_days(days: int, per_hour: float, end: float) -> list[tuple[float, float]]:
    start = end - days * 24 * H
    return series(start, [per_hour] * (days * 24))


def test_trickle_every_hour_is_continuous():
    now = at("2026-12-10", 12)
    found = leaks(usage_days(2, 0.2, now), {}, now, TZ, 3.0, 100)
    assert "continuous" in found


def test_one_zero_hour_breaks_continuous():
    now = at("2026-12-10", 12)
    per = [0.2] * 47 + [0.0]
    found = leaks(series(now - 48 * H, per), {}, now, TZ, 3.0, 100)
    assert "continuous" not in found


def test_gap_never_counts_as_continuous_flow():
    now = at("2026-12-10", 12)
    pts = [p for p in usage_days(2, 0.2, now) if not (now - 10 * H <= p[0] <= now - 7 * H)]
    assert leaks(pts, {}, now, TZ, 3.0, 100).get("continuous") is None


def test_spike_needs_factor_and_minimum():
    # 29 normal days of 80 gal (with quiet nights), then yesterday (Dec 30), then this morning.
    now = at("2026-12-31", 9)
    def month(yesterday_per_hour):
        per = ([0.0] * 6 + [80 / 18] * 18) * 29 + [0.0] * 6 + [yesterday_per_hour] * 18 + [0.0] * 9
        return series(at("2026-12-01"), per)
    assert "spike" in leaks(month(400 / 18), {}, now, TZ, 3.0, 100)        # 400 gal: 5x, +320
    assert "spike" not in leaks(month(170 / 18), {}, now, TZ, 3.0, 100)    # 170 gal: 2.1x
    low = leaks(series(at("2026-12-01"), ([0.0] * 6 + [10 / 18] * 18) * 29 + [0.0] * 6 + [50 / 18] * 18 + [0.0] * 9),
                {}, now, TZ, 3.0, 100)
    assert "spike" not in low                                              # 5x, but only 40 gal more


def test_meter_flag_is_a_leak():
    now = at("2026-12-10", 12)
    assert "flag" in leaks([], {"leak": True}, now, TZ, 3.0, 100)
    assert "flag" in leaks([], {"encoder_leak": True}, now, TZ, 3.0, 100)
    assert "flag" not in leaks([], {"leak": False, "encoder_leak": False}, now, TZ, 3.0, 100)


# --- the source ---

class Agent:
    def __init__(self):
        self.said, self.problems, self.cleared = [], {}, []

    def say(self, title, level, sections, footer=""):
        self.said.append((title, level))

    def problem(self, key, title, lines):
        self.problems[key] = title

    def clear(self, key):
        self.cleared.append(key)
        self.problems.pop(key, None)


@pytest.fixture
def water(tmp_path):
    from spice_must_flow.config import Config
    from spice_must_flow.state import State
    cfg = Config(notify_urls=["json://x"], eyeonwater_username="u", eyeonwater_password="p",
                 liberty_rates={"service_charge": 30.0, "per_1000_gal": 8.5, "surcharge_pct": 0, "tax_pct": 0},
                 state_dir=str(tmp_path))
    agent = Agent()
    reads = {}
    w = Water(cfg, State(cfg.state_path), agent, reader=lambda: reads["next"])
    return w, agent, reads


def test_leak_alerts_once_then_clears(water):
    w, agent, reads = water
    now = at("2026-12-10", 12)
    reads["next"] = Reading(usage_days(2, 0.2, now), {})
    w.poll(now)
    w.poll(now + 60)
    assert [t for t, lvl in agent.said if lvl == "warning"] == ["💧 Possible water leak: water hasn't stopped for 24 hours"]
    reads["next"] = Reading(series(now, [0.0] * 3, base=reads["next"].points[-1][1]), {})
    w.poll(now + 3 * H)
    assert agent.said[-1][0].startswith("✅ Water: back to normal")


def test_no_reading_for_24h_is_stale_not_leak(water):
    w, agent, reads = water
    now = at("2026-12-10", 12)
    reads["next"] = Reading(series(now - 30 * H, [0.0] * 3), {})
    w.poll(now)
    assert "water:stale" in agent.problems and not [t for t, lvl in agent.said if lvl == "warning"]


def test_login_refused_is_reported_once_and_not_retried(water):
    from pyonwater import EyeOnWaterAuthError
    w, agent, reads = water
    calls = []

    def refuse():
        calls.append(1)
        raise EyeOnWaterAuthError("no")
    w.reader = refuse
    now = at("2026-12-10", 12)
    w.poll(now)
    assert "water:login" in agent.problems
    assert not w.due(now + 7 * 24 * H) and calls == [1]


def test_gallons_needs_coverage(water):
    w, agent, reads = water
    now = at("2026-12-10", 0)
    reads["next"] = Reading(series(at("2026-12-01"), [1.0] * (9 * 24)), {})
    w.poll(now)
    assert w.gallons("2026-12-01", "2026-12-10") == pytest.approx(216.0)
    assert w.gallons("2026-11-01", "2026-12-10") is None


def test_rates_page_change_alerts_once(water):
    w, agent, reads = water
    w.cfg.liberty_rates_url = "https://example.com/rates"
    pages = iter(["<p>Rate $8.50</p>", "<p>Rate $8.50</p><script>x()</script>", "<p>Rate $9.10</p>", "<p>Rate $9.10</p>"])
    w.fetch_page = lambda url: next(pages)
    t = at("2026-12-01")
    for i in range(4):
        w.check_rates(t + i * 31 * 24 * H)
    assert [s for s in agent.said if "rates page" in s[0]] == [("📄 Liberty's rates page changed", "warning")]


def test_first_read_backfills_weeks_then_reads_two_days(water, monkeypatch):
    from spice_must_flow import water as water_module
    w, agent, reads = water
    asked = []

    async def fake_read(username, password, days):
        asked.append(days)
        return Reading([], {})

    monkeypatch.setattr(water_module, "_read", fake_read)
    w.read_eyeonwater()
    w.data["points"] = {"1765000000": 1000.0}
    w.read_eyeonwater()
    assert asked == [water_module.BACKFILL_DAYS, 2]
