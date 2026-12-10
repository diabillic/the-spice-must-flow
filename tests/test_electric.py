import json
from datetime import date, datetime

import pytest

from spice_must_flow.config import Config
from spice_must_flow.electric import Electric
from spice_must_flow.graph import GraphRefused
from spice_must_flow.state import State

DAY = 86400


def ts(text):
    return datetime.fromisoformat(text).timestamp()


def bill_text(start, end, kwh, amount, due):
    return (f"Billing Period: {start} to {end}\nTotal kWh Used {kwh} kWh\n"
            f"Total Amount Due ${amount:.2f}\nDue Date: {due}\n")


class Mailbox:
    def __init__(self):
        self.mail, self.refuse, self.fail, self.asked = [], False, False, []

    def add(self, mid, received, text):
        self.mail.append({"id": mid, "receivedDateTime": received, "subject": "Your PSEG bill",
                          "hasAttachments": False, "body": {"content": text}})

    def messages(self, sender, since, with_body=False):
        self.asked.append(since)
        if self.refuse:
            raise GraphRefused("401")
        if self.fail:
            raise RuntimeError("account 98765 broke")
        return [m for m in self.mail if m["receivedDateTime"] >= since.strftime("%Y-%m-%dT%H:%M:%SZ")]

    def pdfs(self, mid):
        return []


class Agent:
    def __init__(self):
        self.said, self.problems = [], {}

    def say(self, title, level, sections, footer=""):
        self.said.append(title)

    def problem(self, key, title, lines):
        if self.problems.get(key) != title:
            self.said.append(f"❌ {title}")
        self.problems[key] = title

    def clear(self, key):
        if self.problems.pop(key, None):
            self.said.append(f"✅ {key}")


@pytest.fixture
def setup(tmp_path):
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                 graph_client_secret="s", bills_mailbox="bills@example.com", pseg_sender="pseg@example.com")
    box, agent = Mailbox(), Agent()
    e = Electric(cfg, State(cfg.state_path), agent, graph=box)
    return e, box, agent, cfg


def test_first_read_stores_without_announcing_then_new_bills_are_said(setup):
    e, box, agent, _ = setup
    box.add("m1", "2026-11-15T12:00:00Z", bill_text("Oct 14, 2026", "Nov 12, 2026", 812, 184.20, "Dec 5, 2026"))
    e.poll(ts("2026-11-20T09:00"))
    assert agent.said == [] and len(e.bills()) == 1
    box.add("m2", "2026-12-15T12:00:00Z", bill_text("Nov 12, 2026", "Dec 12, 2026", 700, 160.00, "Jan 5, 2027"))
    e.poll(ts("2026-12-16T09:00"))
    assert agent.said == ["🧾 Electric bill: 700 kWh, $160.00, due Jan 5"]


def test_corrected_bill_replaces_the_first(setup):
    e, box, agent, _ = setup
    e.poll(ts("2026-11-01T09:00"))  # first read: nothing yet
    box.add("m1", "2026-11-15T12:00:00Z", bill_text("Oct 14, 2026", "Nov 12, 2026", 812, 184.20, "Dec 5, 2026"))
    e.poll(ts("2026-11-16T09:00"))
    box.add("m2", "2026-11-18T12:00:00Z", bill_text("Oct 14, 2026", "Nov 12, 2026", 812, 171.10, "Dec 7, 2026"))
    e.poll(ts("2026-11-19T09:00"))
    assert [b["amount"] for b in e.bills()] == [171.10]
    assert agent.said[-1] == "🧾 Electric bill (corrected): 812 kWh, $171.10, due Dec 7"


def test_unreadable_bill_is_reported_once(setup):
    e, box, agent, _ = setup
    e.poll(ts("2026-11-01T09:00"))
    box.add("m1", "2026-11-15T12:00:00Z", "Your bill is ready, log in to see it")
    e.poll(ts("2026-11-16T09:00"))
    e.poll(ts("2026-11-16T16:00"))
    assert agent.said == ["❌ Couldn't read the PSEG bill from Nov 15"]


def test_graph_refused_is_reported_once_and_not_retried_until_secret_changes(setup):
    e, box, agent, cfg = setup
    box.refuse = True
    e.poll(ts("2026-11-16T09:00"))
    e.poll(ts("2026-11-16T16:00"))
    assert len(box.asked) == 1 and agent.said == ["❌ Microsoft Graph refused access to the bills mailbox"]
    cfg.graph_client_secret = "new"
    box.refuse = False
    e.poll(ts("2026-11-16T23:00"))
    assert len(box.asked) == 2 and "electric:refused" not in agent.problems


def test_secret_expiry_warns_30_days_before_and_on_the_day(setup):
    e, box, agent, cfg = setup
    cfg.graph_secret_expires = date(2027, 1, 30)
    e.poll(ts("2026-12-30T09:00"))  # 31 days left
    assert agent.said == []
    e.poll(ts("2026-12-31T09:00"))  # 30 days left
    e.poll(ts("2026-12-31T16:00"))
    e.poll(ts("2027-01-10T09:00"))
    assert agent.said == ["❌ The bills mailbox secret expires Jan 30"]
    e.poll(ts("2027-01-30T09:00"))
    assert agent.said[-1] == "❌ The bills mailbox secret expired on Jan 30"


def test_no_successful_read_for_2_days_is_stale(setup, caplog):
    e, box, agent, _ = setup
    e.poll(ts("2026-11-16T09:00"))
    box.fail = True
    e.poll(ts("2026-11-17T09:00"))
    assert "electric:stale" not in agent.problems
    e.poll(ts("2026-11-18T10:00"))
    assert "electric:stale" in agent.problems and "98765" not in caplog.text
    box.fail = False
    e.poll(ts("2026-11-18T17:00"))
    assert "electric:stale" not in agent.problems


def test_nothing_identifying_is_stored(setup):
    e, box, agent, cfg = setup
    box.add("AAMkAGI2-message-id", "2026-11-15T12:00:00Z",
            "Dear Jane Doe, account 1234-5678-90, 12 Main St\n" + bill_text("Oct 14, 2026", "Nov 12, 2026", 812, 184.20, "Dec 5, 2026"))
    e.poll(ts("2026-11-16T09:00"))
    saved = json.dumps(e.state["electric"])
    for private in ("Jane", "1234-5678", "Main St", "AAMkAGI2", "Your PSEG bill", "bills@example.com"):
        assert private not in saved
    assert set(e.bills()[0]) == {"start", "end", "kwh", "amount", "due", "received", "msg"}


def test_month_prorates_by_days_and_estimates_the_unbilled_rest(setup):
    e, box, agent, _ = setup
    box.add("m1", "2026-11-15T12:00:00Z", bill_text("Oct 14, 2026", "Nov 13, 2026", 900, 300.00, "Dec 5, 2026"))
    e.poll(ts("2026-11-16T09:00"))
    out = e.month("2026-11-01", "2026-12-01")
    # 12 billed days at $10, 18 days not billed yet at the same $10 a day.
    assert out["month_cost"] == pytest.approx(300.0) and out["estimated_days"] == 18
    assert out["billed"] == [{"start": "2026-10-14", "end": "2026-11-13", "kwh": 900.0, "amount": 300.0,
                              "due": "2026-12-05"}]
    assert e.month("2026-01-01", "2026-02-01")["month_cost"] is None


def test_access_denied_is_said_once_and_retried_on_schedule(setup):
    e, box, agent, _ = setup

    def denied(sender, since, with_body=False):
        box.asked.append(since)
        raise GraphRefused("403", secret_rejected=False)

    real = box.messages
    box.messages = denied
    e.poll(ts("2026-11-16T09:00"))
    e.poll(ts("2026-11-16T16:00"))
    assert len(box.asked) == 2
    assert agent.said == ["❌ Microsoft Graph can't open the bills mailbox"]
    box.messages = real
    e.poll(ts("2026-11-16T23:00"))
    assert "electric:refused" not in agent.problems
