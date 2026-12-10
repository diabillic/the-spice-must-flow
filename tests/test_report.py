from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from spice_must_flow.config import Config
from spice_must_flow.report import Report, monthly
from spice_must_flow.state import State


def ts(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("America/New_York")).timestamp()


ELECTRIC = {"billed": [{"start": "2026-10-14", "end": "2026-11-12", "kwh": 812.0, "amount": 184.20, "due": "2026-12-05"}],
            "month_cost": 176.40, "kwh": 790, "estimated_days": 0, "why_missing": None}
GAS = {"billed": [{"start": "2026-10-08", "end": "2026-11-06", "days": 29, "therms": 62.0, "cost": 96.40}],
       "month_cost": 118.30, "heat_cost": 71.10, "therms": 80.0, "why_missing": None}
WATER = {"billed": [], "gallons": 2310.0, "month_cost": 41.20, "why_missing": None}


def test_report_lines_and_totals():
    msg = monthly(date(2026, 11, 1), {"electric": ELECTRIC, "gas": GAS, "water": WATER})
    assert msg.title == "💸 November 2026: $336 for the month"
    body = msg.markdown()
    assert "Electric: billed $184.20 (Oct 14 – Nov 12, 812 kWh); month ≈ $176" in body
    assert "Gas: billed $96.40 (Oct 8 – Nov 6, 62 therms); month ≈ $118 (heat ≈ $71)" in body
    assert "Water: not billed here; month ≈ $41 (2,310 gal)" in body
    assert "Total: billed $280.60; month ≈ $336" in body


def test_missing_source_is_named_in_total():
    water = {**WATER, "month_cost": None, "gallons": None, "why_missing": "water meter readings don't cover the month"}
    msg = monthly(date(2026, 11, 1), {"electric": ELECTRIC, "gas": GAS, "water": water, })
    assert msg.title == "💸 November 2026: $295 for the month (without water)"
    body = msg.markdown()
    assert "Water: not billed here; month unknown: water meter readings don't cover the month" in body
    assert "Total: billed $280.60; month ≈ $295 without water" in body
    msg = monthly(date(2026, 11, 1), {"electric": None, "gas": GAS, "water": WATER})
    assert "Electric: not set up" in msg.markdown() and msg.title.endswith("(without electric)")


def test_estimated_days_are_said():
    msg = monthly(date(2026, 11, 1), {"electric": {**ELECTRIC, "estimated_days": 18}, "gas": GAS, "water": WATER})
    assert "month ≈ $176 (18 days estimated until the next bill)" in msg.markdown()


def test_prorate_across_dst_month(tmp_path):
    from spice_must_flow.electric import Electric
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path))
    e = Electric(cfg, State(cfg.state_path), None)
    e.data["bills"] = {"2027-02-20..2027-03-21": {"start": "2027-02-20", "end": "2027-03-21", "kwh": 290.0,
                                                  "amount": 290.0, "due": None, "received": "2027-03-25", "msg": "x"}}
    out = e.month("2027-03-01", "2027-04-01")
    # $10 a day: 20 billed days in March, 11 more at the same rate; the clock change moves nothing.
    assert out["month_cost"] == pytest.approx(310.0) and out["estimated_days"] == 11 and out["kwh"] == 310


class Source:
    def __init__(self, utility, part):
        self.utility, self.part, self.asked = utility, part, []

    def month(self, first, stop):
        self.asked.append((first, stop))
        return self.part


class Agent:
    def __init__(self):
        self.said = []

    def say(self, title, level, sections, footer=""):
        self.said.append((title, "\n".join(l for s in sections for l in s.lines)))


@pytest.fixture
def report(tmp_path):
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path))
    agent = Agent()
    sources = [Source("electric", dict(ELECTRIC)), Source("gas", GAS), Source("water", WATER)]
    return Report(cfg, State(cfg.state_path), agent, sources), agent, sources


def test_report_sent_once(report):
    r, agent, sources = report
    r.state["report"]["sent"] = "2026-10"
    assert not r.due(ts("2026-12-01T08:59"))
    assert r.due(ts("2026-12-01T09:00"))
    r.poll(ts("2026-12-01T09:00"))
    r.poll(ts("2026-12-01T09:01"))
    r.poll(ts("2026-12-15T09:00"))
    assert [t for t, _ in agent.said] == ["💸 November 2026: $336 for the month"]
    assert sources[0].asked[0] == ("2026-11-01", "2026-12-01")
    assert r.state["report"]["sent"] == "2026-11"


def test_first_start_waits_for_the_next_whole_month(report):
    r, agent, _ = report
    r.poll(ts("2026-12-09T14:00"))
    assert agent.said == [] and r.state["report"]["sent"] == "2026-11" and not r.due(ts("2026-12-20T09:00"))
    r.poll(ts("2027-01-01T09:00"))
    assert [t for t, _ in agent.said] == ["💸 December 2026: $336 for the month"]


def test_correction_when_late_bill_moves_electric(report):
    r, agent, sources = report
    r.state["report"]["sent"] = "2026-10"
    r.poll(ts("2026-12-01T09:00"))
    sources[0].part["month_cost"] = 176.90  # under a dollar: nothing
    r.poll(ts("2026-12-02T09:00"))
    assert len(agent.said) == 1
    sources[0].part["month_cost"] = 181.40
    sources[0].part["estimated_days"] = 0
    r.poll(ts("2026-12-16T09:00"))
    r.poll(ts("2026-12-16T15:00"))
    assert len(agent.said) == 2
    title, body = agent.said[1]
    assert title == "💸 November 2026, corrected: $341 for the month"
    assert "Electric: month ≈ $181 (was $176) now that the next PSEG bill is in" in body


def test_tools_are_read_only_and_listed(report):
    r, _, _ = report
    tools = {t.name: t for t in r.tools()}
    assert set(tools) == {"spice_month", "spice_bills"} and all(t.read_only for t in tools.values())
    out = tools["spice_month"].fn(month="2026-11")
    assert out["month"] == "2026-11" and out["total"] == pytest.approx(335.9) and out["parts"]["gas"] == GAS
    with pytest.raises(ValueError):
        tools["spice_month"].fn(month="November")


def test_agent_tools_cover_the_spec(tmp_path):
    from spice_must_flow.__main__ import build_sources
    from spice_must_flow.agent import Agent as Real
    from spice_must_flow.notice import Outbox
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), eyeonwater_username="u", eyeonwater_password="p",
                 liberty_rates={"service_charge": 1, "per_1000_gal": 1}, nationalgrid_username="u",
                 nationalgrid_password="p", graph_tenant_id="t", graph_client_id="c", graph_client_secret="s",
                 bills_mailbox="b@example.com", pseg_sender="p@example.com")
    state = State(cfg.state_path)
    agent = Real(cfg, state, Outbox(["json://x"]), [])
    agent.sources = build_sources(cfg, state, agent)
    names = {t.name for t in agent.tools()}
    assert {"spice_month", "spice_bills", "spice_water", "spice_leaks", "spice_gas_cost", "agent_status"} <= names
    assert all(t.read_only for t in agent.tools() if t.name.startswith("spice_"))


def test_the_balanced_billing_position_is_in_the_electric_line():
    behind = {**ELECTRIC, "balanced": {"billed_to_date": 2776.00, "cost_to_date": 3103.45, "settles": "February"}}
    lines = monthly(date(2026, 11, 1), {"electric": behind, "gas": GAS, "water": WATER}).sections[0].lines
    assert lines[0].endswith("; balanced billing: $327 behind ($2,776 billed, $3,103 used this plan year; "
                             "settles in February)")
    ahead = {**ELECTRIC, "balanced": {"billed_to_date": 3200.00, "cost_to_date": 3103.45, "settles": "February"}}
    lines = monthly(date(2026, 11, 1), {"electric": ahead, "gas": GAS, "water": WATER}).sections[0].lines
    assert "balanced billing: $97 ahead ($3,200 billed, $3,103 used" in lines[0]
