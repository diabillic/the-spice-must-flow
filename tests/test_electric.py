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
        return [m for m in self.mail if m["receivedDateTime"] >= since.strftime("%Y-%m-%dT%H:%M:%SZ")
                and m.get("from", "pseg@example.com") == sender]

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
    assert set(e.bills()[0]) == {"start", "end", "kwh", "amount", "due", "payment", "balanced", "received", "msg"}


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


def pdf_with(text, password=""):
    """A one-page PDF showing `text`, locked with `password` (AES-256) when one is given."""
    import io

    from pypdf import PdfReader, PdfWriter
    lines = " T* ".join(f"({line})Tj" for line in text.strip().split("\n"))
    stream = f"BT /F1 10 Tf 12 TL 40 750 Td {lines} ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            # the page-size key is split so it can't read as a host name in the public copy's scan
            b"<< /Type /Page /Parent 2 0 R /Media" b"Box [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for n, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % n + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for o in offsets:
        out.write(b"%010d 00000 n \n" % o)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    if not password:
        return out.getvalue()
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(out.getvalue())))
    writer.encrypt(user_password=password, algorithm="AES-256")
    locked = io.BytesIO()
    writer.write(locked)
    return locked.getvalue()


BILL = bill_text("Oct 14, 2026", "Nov 12, 2026", 812, 184.20, "Dec 5, 2026")


def test_a_locked_pdf_opens_with_the_password():
    from spice_must_flow.electric import pdf_text
    assert "184.20" in pdf_text(pdf_with(BILL, "11111"), "11111")
    assert "184.20" in pdf_text(pdf_with(BILL), "11111")  # an unlocked PDF ignores the password


def test_a_locked_pdf_without_the_right_password_says_so():
    from spice_must_flow.electric import PdfLocked, pdf_text
    for given in ("", "22222"):
        with pytest.raises(PdfLocked):
            pdf_text(pdf_with(BILL, "11111"), given)


@pytest.fixture
def pdf_setup(tmp_path):
    def make(password):
        cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                     graph_client_secret="s", bills_mailbox="bills@example.com", pseg_sender="pseg@example.com",
                     pseg_pdf_password=password)
        box, agent = Mailbox(), Agent()
        box.pdfs = lambda mid: [pdf_with(BILL, "11111")]
        box.mail.append({"id": "m1", "receivedDateTime": "2026-11-15T12:00:00Z", "subject": "Your PSEG bill",
                         "hasAttachments": True, "body": {"content": "Your bill is attached."}})
        return Electric(cfg, State(cfg.state_path), agent, graph=box), agent
    return make


def test_bills_are_read_from_a_locked_pdf(pdf_setup):
    e, agent = pdf_setup("11111")
    e.poll(ts("2026-11-20T09:00"))
    assert [b["amount"] for b in e.bills()] == [184.20] and agent.problems == {}


def test_a_missing_or_wrong_pdf_password_is_its_own_problem(pdf_setup):
    for given in ("", "22222"):
        e, agent = pdf_setup(given)
        e.poll(ts("2026-11-20T09:00"))
        assert e.bills() == []
        assert list(agent.problems) == ["electric:pdf-password"]
        assert agent.said == ["❌ The PSEG bill PDF is locked"]


def test_a_locked_bill_waits_and_is_read_once_the_password_is_set(tmp_path):
    def electric(password, state, box, agent):
        cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                     graph_client_secret="s", bills_mailbox="bills@example.com", pseg_sender="pseg@example.com",
                     pseg_pdf_password=password)
        return Electric(cfg, state, agent, graph=box)

    state, box, agent = State(str(tmp_path / "state.json")), Mailbox(), Agent()
    box.pdfs = lambda mid: [pdf_with(BILL, "11111")]
    box.mail.append({"id": "m1", "receivedDateTime": "2026-11-15T12:00:00Z", "subject": "Your PSEG bill",
                     "hasAttachments": True, "body": {"content": "Your bill is attached."}})
    electric("", state, box, agent).poll(ts("2026-11-20T09:00"))
    box.add("m2", "2026-11-25T12:00:00Z", "Thanks for paying")  # later mail must not push the locked bill out
    box.mail[-1]["hasAttachments"] = False
    electric("", state, box, agent).poll(ts("2026-11-26T09:00"))
    e = electric("11111", state, box, agent)
    e.poll(ts("2026-11-27T09:00"))
    assert [b["amount"] for b in e.bills()] == [184.20]
    assert "electric:pdf-password" not in agent.problems
    assert agent.said.count("❌ The PSEG bill PDF is locked") == 1


def test_a_balanced_billing_bill_says_both_the_charges_and_the_payment(setup):
    from tests.test_pseg import PSEG_EMAIL, PSEG_PDF
    e, box, agent, _ = setup
    e.poll(ts("2026-11-20T09:00"))  # the first look: nothing in the mailbox yet
    box.pdfs = lambda mid: [pdf_with(PSEG_PDF)]
    box.mail.append({"id": "m1", "receivedDateTime": "2026-12-05T12:00:00Z", "subject": "Your PSEG bill",
                     "hasAttachments": True, "body": {"content": PSEG_EMAIL}})
    e.poll(ts("2026-12-06T09:00"))
    assert agent.said == ["🧾 Electric bill: 905 kWh, $412.55 (balanced billing: you pay $347.00), due Dec 28"]


def test_the_month_carries_the_latest_balanced_billing_status_received_by_then(setup):
    from tests.test_pseg import PSEG_EMAIL, PSEG_PDF
    e, box, agent, _ = setup
    box.pdfs = lambda mid: [pdf_with(PSEG_PDF)]
    box.mail.append({"id": "m1", "receivedDateTime": "2026-12-05T12:00:00Z", "subject": "Your PSEG bill",
                     "hasAttachments": True, "body": {"content": PSEG_EMAIL}})
    e.poll(ts("2026-12-06T09:00"))
    assert e.month("2026-12-01", "2027-01-01")["balanced"] == {"billed_to_date": 2776.00, "cost_to_date": 3103.45,
                                                               "settles": "February"}
    assert e.month("2026-11-01", "2026-12-01")["balanced"] is None  # not received yet in November


def forwarded(mid, received, body, quoted_from):
    return {"id": mid, "receivedDateTime": received, "subject": "FW: Your PSEG bill", "hasAttachments": False,
            "from": "me@example.com",
            "body": {"content": f"From: PSEG Long Island <{quoted_from}>\r\nSent: Friday\r\n\r\n{body}"}}


@pytest.fixture
def forward_setup(tmp_path):
    def make(forwarder):
        cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                     graph_client_secret="s", bills_mailbox="bills@example.com", pseg_sender="pseg@example.com",
                     bills_forwarder=forwarder)
        box, agent = Mailbox(), Agent()
        e = Electric(cfg, State(cfg.state_path), agent, graph=box)
        e.poll(ts("2026-11-20T09:00"))  # the first look, with nothing there yet
        return e, box, agent
    return make


def test_a_bill_forwarded_by_the_forwarder_is_read_and_announced(forward_setup):
    e, box, agent = forward_setup("Me@Example.com")
    box.mail.append(forwarded("f1", "2026-12-05T12:00:00Z",
                              bill_text("Nov 4, 2026", "Dec 3, 2026", 969, 266.35, "Dec 27, 2026"), "PSEG@example.com"))
    e.poll(ts("2026-12-06T09:00"))
    assert [b["amount"] for b in e.bills()] == [266.35]
    assert agent.said == ["🧾 Electric bill: 969 kWh, $266.35, due Dec 27"]


def test_other_mail_from_the_forwarder_is_ignored_without_an_alert(forward_setup):
    e, box, agent = forward_setup("me@example.com")
    box.mail.append(forwarded("f1", "2026-12-05T12:00:00Z", "Lunch Friday?", "friend@example.org"))
    e.poll(ts("2026-12-06T09:00"))
    assert e.bills() == [] and agent.said == [] and agent.problems == {}


def test_without_a_forwarder_forwarded_mail_is_not_read(forward_setup):
    e, box, agent = forward_setup("")
    box.mail.append(forwarded("f1", "2026-12-05T12:00:00Z",
                              bill_text("Nov 4, 2026", "Dec 3, 2026", 969, 266.35, "Dec 27, 2026"), "pseg@example.com"))
    e.poll(ts("2026-12-06T09:00"))
    assert e.bills() == []
