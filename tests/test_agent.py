import pytest

from spice_must_flow.agent import Agent
from spice_must_flow.config import Config
from spice_must_flow.state import State


class Outbox:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)
        return True


class Source:
    def __init__(self):
        self.polled = []

    def due(self, now):
        return True

    def poll(self, now):
        self.polled.append(now)

    def problems(self, now):
        return []


@pytest.fixture
def agent(tmp_path):
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path))
    return Agent(cfg, State(cfg.state_path), Outbox(), [])


def test_problem_posts_once_and_clears_once(agent):
    agent.problem("water:login", "EyeOnWater refused the login", ["Check the secrets"])
    agent.problem("water:login", "EyeOnWater refused the login", ["Check the secrets"])
    agent.flush()
    assert [m.title for m in agent.outbox.sent] == ["❌ EyeOnWater refused the login"]
    agent.clear("water:login")
    agent.clear("water:login")
    agent.flush()
    assert [m.title for m in agent.outbox.sent][1:] == ["✅ Resolved: EyeOnWater refused the login"]


def test_tick_polls_due_sources_and_one_failure_does_not_stop_the_rest(agent):
    class Broken(Source):
        def poll(self, now):
            raise RuntimeError("boom")
    good = Source()
    agent.sources = [Broken(), good]
    agent.tick(now=1000.0)
    assert good.polled == [1000.0]


def test_build_sources_follows_the_settings(tmp_path):
    from spice_must_flow.__main__ import build_sources
    from spice_must_flow.report import Report
    from spice_must_flow.water import Water
    off = Config(notify_urls=["json://x"], state_dir=str(tmp_path))
    on = Config(notify_urls=["json://x"], state_dir=str(tmp_path), eyeonwater_username="u", eyeonwater_password="p",
                liberty_rates={"service_charge": 1, "per_1000_gal": 1})
    state = State(off.state_path)
    assert build_sources(off, state, None) == []
    assert [type(s) for s in build_sources(on, state, None)] == [Water, Report]


def test_check_water_prints_shape_only(tmp_path, capsys, monkeypatch):
    from spice_must_flow import __main__ as main
    from spice_must_flow.water import Reading
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), eyeonwater_username="me@example.com",
                 eyeonwater_password="p", liberty_rates={"service_charge": 30, "per_1000_gal": 8})
    t = 1765000000.0
    monkeypatch.setattr(main, "read_water", lambda cfg: Reading([(t + i * 3600, 1000 + i) for i in range(49)], {"leak": False}))
    assert main.check(cfg, "water") == 0
    out = capsys.readouterr().out
    assert "49 readings" in out and "48 gallons" in out and "me@example.com" not in out


def test_build_sources_adds_gas_with_its_login(tmp_path):
    from spice_must_flow.__main__ import build_sources
    from spice_must_flow.report import Report
    from spice_must_flow.gas import Gas
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), nationalgrid_username="u",
                 nationalgrid_password="p", sensi_bus_url="http://sensi/mcp", bus_token="t", gas_messages=True)
    sources = build_sources(cfg, State(cfg.state_path), None)
    assert [type(s) for s in sources] == [Gas, Report] and sources[0].messages is True


def test_a_problem_known_twice_is_listed_once(tmp_path):
    from spice_must_flow.findings import Finding

    class Twice(Source):
        def problems(self, now):
            return [Finding("gas:login", "again", "warning")]

    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path))
    agent = Agent(cfg, State(cfg.state_path), Outbox(), [Twice()])
    agent.state["problems"]["gas:login"] = "National Grid rejected the login"
    agent.record(0)
    assert [f["key"] for f in agent.runtime.findings] == ["gas:login"]


def test_build_sources_adds_electric_with_graph_settings(tmp_path):
    from spice_must_flow.__main__ import build_sources
    from spice_must_flow.report import Report
    from spice_must_flow.electric import Electric
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                 graph_client_secret="s", bills_mailbox="b@example.com", pseg_sender="p@example.com")
    assert [type(s) for s in build_sources(cfg, State(cfg.state_path), None)] == [Electric, Report]


def test_check_bills_names_fields_never_values(tmp_path, capsys, monkeypatch):
    from spice_must_flow import __main__ as main

    class Box:
        def messages(self, sender, since, with_body=False):
            return [{"id": "m1", "receivedDateTime": "2026-10-15T12:00:00Z", "hasAttachments": True,
                     "body": {"content": "Dear Jane Doe, your bill is ready"}},
                    {"id": "m2", "receivedDateTime": "2026-11-15T12:00:00Z", "hasAttachments": True,
                     "body": {"content": "Dear Jane Doe, Amount Due: $184.20"}}]

        def pdfs(self, mid):
            return [b"pdf"]

    monkeypatch.setattr(main, "open_mailbox", lambda cfg: Box())
    monkeypatch.setattr(main, "pdf_text", lambda data, password="": "Billing Period: Oct 14, 2026 to Nov 12, 2026\nAccount 1234-5678")
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                 graph_client_secret="s", bills_mailbox="b@example.com", pseg_sender="p@example.com")
    assert main.check(cfg, "bills") == 0
    out = capsys.readouterr().out
    assert "2 messages" in out and "2026-11-15" in out and "1 PDF" in out
    assert "period: found" in out and "amount: found" in out and "due: not found" in out and "kwh: not found" in out
    for private in ("Jane", "184.20", "1234", "Oct 14", "b@example.com", "p@example.com"):
        assert private not in out


def test_check_bills_can_look_for_another_sender_once(tmp_path, capsys, monkeypatch):
    from spice_must_flow import __main__ as main
    asked = []

    class Box:
        def messages(self, sender, since, with_body=False):
            asked.append(sender)
            return []

    monkeypatch.setattr(main, "open_mailbox", lambda cfg: Box())
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                 graph_client_secret="s", bills_mailbox="b@example.com", pseg_sender="p@example.com")
    main.check(cfg, "bills", sender="Me@Example.com")
    assert asked == ["me@example.com"] and cfg.pseg_sender == "p@example.com"
    assert "me@example.com" not in capsys.readouterr().out


def test_avatar_is_the_repos_own_image():
    from pathlib import Path

    from spice_must_flow.agent import AVATAR
    assert AVATAR == "https://raw.githubusercontent.com/diabillic/the-spice-must-flow/main/assets/avatar.png"
    image = Path(__file__).resolve().parents[1] / "assets" / "avatar.png"
    assert image.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_check_bills_says_when_the_pdf_is_locked(tmp_path, capsys, monkeypatch):
    from spice_must_flow import __main__ as main
    from spice_must_flow.electric import PdfLocked

    class Box:
        def messages(self, sender, since, with_body=False):
            return [{"id": "m1", "receivedDateTime": "2026-11-15T12:00:00Z", "hasAttachments": True,
                     "body": {"content": "Your bill is attached"}}]

        def pdfs(self, mid):
            return [b"pdf"]

    def locked(data, password=""):
        raise PdfLocked()

    monkeypatch.setattr(main, "open_mailbox", lambda cfg: Box())
    monkeypatch.setattr(main, "pdf_text", locked)
    cfg = Config(notify_urls=["json://x"], state_dir=str(tmp_path), graph_tenant_id="t", graph_client_id="c",
                 graph_client_secret="s", bills_mailbox="b@example.com", pseg_sender="p@example.com",
                 pseg_pdf_password="11111")
    assert main.check(cfg, "bills") == 1
    out = capsys.readouterr().out
    assert "locked" in out and "doesn't open it" in out and "11111" not in out
