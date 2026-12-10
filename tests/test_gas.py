import time
from datetime import datetime

import pytest

from spice_must_flow import gas as gas_module
from spice_must_flow.gas import (DAY, Gas, baseline, calibrate, delivery_per_day, delivery_slope, gas_cost, normalize,
                                 price_per_therm, window)
from spice_must_flow.notice import Message
from spice_must_flow.state import State


def ts(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def bill(start, end, days, therms, delivery=50.0, supply=10.0, read="Actual"):
    return {"start": start, "end": end, "days": days, "therms": therms, "delivery": delivery, "supply": supply,
            "read": read}


# Invented figures: a low summer, a busy winter, with delivery rising by 0.50 a therm when busy.
YEAR = [bill("2025-06-01", "2025-07-01", 30, 15), bill("2025-07-01", "2025-08-01", 31, 15),
        bill("2025-08-01", "2025-09-01", 31, 15), bill("2025-09-01", "2025-10-01", 30, 30),
        bill("2025-10-01", "2025-11-01", 31, 60, 100, 40), bill("2025-11-01", "2025-12-01", 30, 100, 120, 80),
        bill("2025-12-01", "2026-01-01", 31, 160, 150, 120), bill("2026-01-01", "2026-02-01", 31, 180, 160, 150)]


class Agent:
    """Stands in for the agent: what it was told to say, and its open problems."""

    def __init__(self):
        self.messages, self.problems = [], {}

    def say(self, title, level, sections, footer=""):
        self.messages.append(Message(title, level, sections, "The Spice Must Flow", footer=footer))

    def problem(self, key, title, lines):
        self.problems[key] = title

    def clear(self, key):
        self.problems.pop(key, None)


class Sensi:
    """sensi-agent's run-time tool: days and thermostat names, or None when it can't be reached."""

    def __init__(self):
        self.days, self.names, self.down, self.calls = {}, ["Hallway"], False, []

    def runtime(self, first, stop):
        self.calls.append((first, stop))
        if self.down:
            return None
        return {"thermostats": sorted(self.names), "days": {d: v for d, v in self.days.items() if first <= d < stop}}


@pytest.fixture
def state(tmp_path):
    return State(str(tmp_path / "state.json"))


@pytest.fixture
def agent():
    return Agent()


@pytest.fixture
def sensi():
    return Sensi()


@pytest.fixture
def gas(state, agent, sensi):
    return Gas(state, "user", "secret", agent, sensi, messages=True)


# --- The arithmetic ---

def test_normalize_keeps_only_the_numbers_oldest_first():
    record = {"readFromDate": "2026-01-01T00:00:00", "readDate": "2026-02-01T00:00:00", "readDays": 31, "readType": "Actual",
              "totalTherms": 100.0, "utilityCharges": 80.0, "supplierCharges": 60.0, "latePayment": 5.0,
              "billingAccountId": "should not be kept", "customerNumber": "nor this"}
    older = {**record, "readFromDate": "2025-12-01T00:00:00", "readDate": "2026-01-01T00:00:00"}
    bills = normalize([record, older, {"readDate": "broken"}])
    assert [b["end"] for b in bills] == ["2026-01-01", "2026-02-01"]
    assert set(bills[0]) == {"start", "end", "days", "therms", "delivery", "supply", "read"}


def test_baseline_is_the_three_lowest_recent_bills():
    assert baseline(YEAR) == pytest.approx((15 / 30 + 15 / 31 + 15 / 31) / 3)
    assert baseline(YEAR[:2]) is None


def test_delivery_slope_comes_from_the_busy_bills_only():
    assert delivery_slope(YEAR) == pytest.approx(0.5, abs=0.02)
    assert delivery_slope(YEAR[:3]) is None


def test_price_is_the_slope_plus_the_latest_supply_price():
    price = price_per_therm(YEAR)
    assert price["supply"] == pytest.approx(150 / 180, abs=0.001)
    assert price["total"] == pytest.approx(price["delivery"] + price["supply"], abs=0.002)
    assert price["supply_from_bill"] == "2026-02-01"


def test_price_with_little_history_uses_the_busiest_bill():
    assert price_per_therm(YEAR[-1:])["delivery"] == pytest.approx(160 / 180, abs=0.001)


def test_price_without_bills():
    assert price_per_therm([]) is None


def days_covering(first, count, boiler_hours_a_day, watched=DAY):
    start = datetime.fromisoformat(first)
    return {datetime.fromtimestamp(start.timestamp() + i * DAY + 3600).date().isoformat():
            {"watched": watched, "boiler": boiler_hours_a_day * 3600, "thermostats": {}} for i in range(count)}


def test_calibration_divides_heating_therms_by_run_hours():
    found = calibrate(YEAR, days_covering("2026-01-01", 31, 4))
    base = baseline(YEAR)
    assert found["bill_end"] == "2026-02-01" and found["run_hours"] == 124
    assert found["therms_per_hour"] == pytest.approx((180 - base * 31) / 124, abs=0.001)


def test_calibration_scales_a_partly_watched_bill():
    full = calibrate(YEAR, days_covering("2026-01-01", 31, 4))
    part = calibrate(YEAR, days_covering("2026-01-08", 24, 4))
    assert part["coverage"] == pytest.approx(24 / 31, abs=0.01)
    assert part["therms_per_hour"] == pytest.approx(full["therms_per_hour"], abs=0.002)


def test_calibration_needs_enough_of_the_period():
    assert calibrate(YEAR, days_covering("2026-01-25", 7, 4)) is None


def test_calibration_needs_enough_run_time():
    assert calibrate(YEAR, days_covering("2026-01-01", 31, 0.1)) is None


def test_calibration_skips_an_estimated_read_for_an_earlier_actual_one():
    bills = YEAR[:-1] + [{**YEAR[-1], "read": "Estimated"}]
    days = {**days_covering("2025-12-01", 31, 3), **days_covering("2026-01-01", 31, 4)}
    assert calibrate(bills, days)["bill_end"] == "2026-01-01"


def test_window_is_half_open():
    days = {"2026-01-01": {"watched": 1, "boiler": 1, "thermostats": {"A": 1}},
            "2026-01-02": {"watched": 2, "boiler": 2, "thermostats": {"A": 2}}}
    assert window(days, "2026-01-01", "2026-01-02") == {"watched": 1, "boiler": 1, "thermostats": {"A": 1}}


def test_a_bills_own_usage_costs_about_that_bill():
    january = YEAR[-1]
    assert gas_cost(YEAR, january["therms"], january["days"]) == pytest.approx(january["delivery"] + january["supply"], abs=0.5)


def test_delivery_between_two_bills_is_interpolated():
    bills = [bill("2026-01-01", "2026-01-11", 10, 10, 30), bill("2026-01-11", "2026-01-21", 10, 30, 50)]
    assert delivery_per_day(bills, 2) == pytest.approx(4)
    assert delivery_per_day(bills, 0.1) == pytest.approx(3)


def test_delivery_above_every_bill_keeps_rising():
    top = YEAR[-1]["delivery"] / YEAR[-1]["days"]
    assert delivery_per_day(YEAR, 50) > top


def test_two_bills_at_the_same_usage_do_not_divide_by_zero():
    bills = [bill("2026-01-01", "2026-01-11", 10, 10, 30), bill("2026-01-11", "2026-01-21", 10, 10, 40)]
    assert delivery_per_day(bills, 1) in (3, 4)


# --- Reports ---

SUNDAY = ts("2026-02-08T09:00:00")


def calibrated(gas, sensi):
    gas.data["bills"] = YEAR
    gas.data["announced"] = YEAR[-1]["end"]
    gas.data["next_fetch"] = SUNDAY + DAY
    sensi.days = {**days_covering("2026-01-01", 31, 4),
                  **{d: {**v, "thermostats": {"Hallway": v["boiler"]}}
                     for d, v in days_covering("2026-02-01", 7, 5).items()}}


def test_first_report_waits_for_a_whole_week(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.poll(SUNDAY)
    assert not agent.messages and gas.data["last_report"] == "2026-02-08"


def test_weekly_report_with_a_cost(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.data["last_report"] = "2026-02-01"
    gas.poll(SUNDAY)
    msg = agent.messages[0]
    rate = calibrate(YEAR, sensi.days)["therms_per_hour"]
    total = gas_cost(YEAR, 35 * rate + baseline(YEAR) * 7, 7)
    assert msg.title == f"🔥 Gas last week: about ${total:.0f}"
    body = msg.markdown()
    assert "Hallway: 35 h 0 min" in body and "Boiler: 35 h 0 min in all" in body and "Watched" not in body
    assert "for heat" in body and "fixed charges" in body
    gas.poll(SUNDAY + 60)
    assert len(agent.messages) == 1


def test_report_lists_each_zone_even_one_that_never_ran(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.data["last_report"] = "2026-02-01"
    sensi.names = ["Hallway", "Upstairs"]
    gas.poll(SUNDAY)
    body = agent.messages[0].markdown()
    assert "Hallway: 35 h 0 min" in body and "Upstairs: 0 min" in body and "zones can run together" in body


def test_heat_and_other_gas_add_up_to_the_total(gas, sensi):
    calibrated(gas, sensi)
    est = gas.estimate("2026-02-01", "2026-02-08")
    assert est["estimated_total_cost"] == pytest.approx(est["estimated_heat_cost"] + est["estimated_other_cost"], abs=0.02)
    assert est["estimated_heat_cost"] > 0 and est["estimated_other_cost"] > 0 and est["runtime_missing"] is False


def test_status_without_bills(gas):
    out = gas.status(7, SUNDAY)
    assert out["estimated_total_cost"] is None and out["estimated_other_cost"] is None


def test_report_before_the_first_calibration_gives_hours(gas, agent, sensi):
    gas.data["bills"] = YEAR
    gas.data["announced"] = YEAR[-1]["end"]
    gas.data["next_fetch"] = SUNDAY + DAY
    gas.data["last_report"] = "2026-02-01"
    sensi.days = days_covering("2026-02-01", 7, 5)
    gas.poll(SUNDAY)
    assert agent.messages[0].title == "🔥 Heating last week: 35 h 0 min of run time"
    assert "after the next gas bill" in agent.messages[0].markdown()


def test_report_says_when_part_of_the_week_was_not_watched(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.data["last_report"] = "2026-02-01"
    del sensi.days["2026-02-03"]
    gas.poll(SUNDAY)
    assert "Watched 6.0 of 7 days" in agent.messages[0].markdown()


def test_report_not_due_before_the_hour(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.data["last_report"] = "2026-02-01"
    gas.poll(ts("2026-02-08T07:59:00"))
    assert not agent.messages


def test_missing_runtime_is_said_not_zero(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.data["last_report"] = "2026-02-01"
    sensi.down = True
    gas.poll(SUNDAY)
    msg = agent.messages[0]
    assert "run time missing" in msg.title and "$0" not in msg.markdown()
    est = gas.estimate("2026-02-01", "2026-02-08")
    assert est["runtime_missing"] is True and est["estimated_heat_cost"] is None and est["estimated_total_cost"] is None


def test_existing_bills_are_not_announced(gas, agent, sensi):
    calibrated(gas, sensi)
    del gas.data["announced"]
    gas.data["last_report"] = "2026-02-08"
    gas.poll(SUNDAY)
    assert not agent.messages and gas.data["announced"] == YEAR[-1]["end"]


def test_seed_marks_existing_bills_announced(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.data["announced"] = "2025-01-01"
    gas.data["last_report"] = "2026-02-08"
    gas.seed()
    gas.poll(SUNDAY)
    assert not agent.messages and gas.data["announced"] == YEAR[-1]["end"]


def test_new_bill_is_announced_with_the_estimate_it_replaces(gas, agent, sensi):
    calibrated(gas, sensi)
    gas.data["last_report"] = "2026-02-08"
    new = bill("2026-02-01", "2026-03-01", 28, 170, 155, 140)
    gas.data["bills"] = YEAR + [new]
    sensi.days.update(days_covering("2026-02-01", 28, 5))
    gas.poll(SUNDAY)
    msg = agent.messages[0]
    assert msg.title == "🧾 Gas bill: 170 therms, $295.00"
    body = msg.markdown()
    assert "Boiler ran 140 h" in body and "The estimate was about" in body
    assert gas.data["announced"] == "2026-03-01"


def test_messages_off_sends_nothing(state, agent, sensi):
    gas = Gas(state, "user", "secret", agent, sensi, messages=False)
    calibrated(gas, sensi)
    gas.data["last_report"] = "2026-02-01"
    gas.data["bills"] = YEAR + [bill("2026-02-01", "2026-03-01", 28, 170, 155, 140)]
    gas.data["rejected"], gas.data["rejected_for"] = True, gas._login_hash()
    gas.poll(SUNDAY)
    assert not agent.messages and not agent.problems
    # Still kept up to date, so turning messages on later doesn't repeat the past.
    assert gas.data["announced"] == "2026-03-01" and gas.data["last_report"] == "2026-02-08"


def test_month_lists_bills_ending_in_it_and_the_estimate(gas, sensi):
    calibrated(gas, sensi)
    out = gas.month("2026-01-01", "2026-02-01")
    assert [b["end"] for b in out["billed"]] == ["2026-01-01"]
    assert out["billed"][0]["cost"] == pytest.approx(270.0)
    assert out["month_cost"] > 0 and out["why_missing"] is None


def test_month_without_runtime_says_why(gas, sensi):
    calibrated(gas, sensi)
    sensi.down = True
    out = gas.month("2026-01-01", "2026-02-01")
    assert out["month_cost"] is None and "run time" in out["why_missing"]


# --- Fetching ---

def settle(gas, now):
    """Starts a fetch, waits for its thread, and takes in the result."""
    gas.poll(now)
    for _ in range(200):
        if not gas.results.empty():
            break
        time.sleep(0.01)
    gas.poll(now)


def test_fetch_stores_bills_and_waits_a_day(gas, monkeypatch):
    calls = []
    monkeypatch.setattr(gas_module, "fetch_bills", lambda u, p: calls.append((u, p)) or YEAR)
    settle(gas, SUNDAY)
    assert calls == [("user", "secret")] and gas.data["bills"] == YEAR
    assert gas.data["next_fetch"] == SUNDAY + DAY
    gas.poll(SUNDAY + 60)
    assert len(calls) == 1


def test_rejected_login_is_reported_and_not_hammered(gas, agent, monkeypatch):
    def rejected(u, p):
        raise gas_module.InvalidAuthError("nope")

    monkeypatch.setattr(gas_module, "fetch_bills", rejected)
    settle(gas, SUNDAY)
    assert gas.data["next_fetch"] == SUNDAY + DAY
    assert [f.key for f in gas.problems(SUNDAY)] == ["gas:login"]
    assert agent.problems == {"gas:login": "National Grid rejected the login"}


def test_failure_retries_sooner_and_keeps_the_bills_and_logs_no_detail(gas, monkeypatch, caplog):
    gas.data["bills"] = YEAR

    def broken(u, p):
        raise RuntimeError("account 12345 said no")

    monkeypatch.setattr(gas_module, "fetch_bills", broken)
    settle(gas, SUNDAY)
    assert gas.data["bills"] == YEAR and gas.data["next_fetch"] == SUNDAY + gas_module.RETRY_AFTER
    assert "12345" not in caplog.text and "RuntimeError" in caplog.text


def test_long_gap_in_bill_data_is_reported(gas, agent):
    gas.data["ok_at"] = SUNDAY
    gas.data["next_fetch"] = SUNDAY + 10 * DAY
    assert gas.problems(SUNDAY + DAY) == []
    assert [f.key for f in gas.problems(SUNDAY + 4 * DAY)] == ["gas:stale"]
    gas.poll(SUNDAY + 4 * DAY)
    assert "gas:stale" in agent.problems


def test_rejected_login_is_not_retried_until_the_credentials_change(gas, monkeypatch):
    calls = []

    def rejected(u, p):
        calls.append(p)
        raise gas_module.InvalidAuthError("nope")

    monkeypatch.setattr(gas_module, "fetch_bills", rejected)
    settle(gas, SUNDAY)
    settle(gas, SUNDAY + 2 * DAY)
    assert len(calls) == 1
    gas.password = "changed"
    settle(gas, SUNDAY + 2 * DAY)
    assert len(calls) == 2


# --- Wiring ---

def test_status_covers_the_days_asked_for(gas, sensi):
    calibrated(gas, sensi)
    out = gas.status(3, ts("2026-02-05T12:00:00"))
    assert out["from"] == "2026-02-03" and out["through"] == "2026-02-05"
    assert out["boiler_hours"] == 15 and out["estimated_total_cost"] > 0 and len(out["recent_bills"]) == len(YEAR)


def test_one_runtime_call_covers_the_bills_and_the_week(gas, sensi):
    calibrated(gas, sensi)
    gas.estimate("2026-02-01", "2026-02-08")
    assert sensi.calls == [("2025-06-01", "2026-02-08")]


def test_bus_tool_is_read_only(gas):
    tools = gas.tools()
    assert [t.name for t in tools] == ["spice_gas_cost"] and all(t.read_only for t in tools)
