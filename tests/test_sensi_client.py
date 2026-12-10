import json

from spice_must_flow.sensi import SensiClient


class Response:
    def __init__(self, status, body=None):
        self.status_code, self.body = status, body

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class Session:
    def __init__(self, answer):
        self.answer, self.posts = answer, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json, headers))
        if json["method"] == "initialize":
            return Response(200, {"jsonrpc": "2.0", "id": json["id"], "result": {"protocolVersion": "2025-06-18"}})
        if "id" not in json:
            return Response(202)
        return self.answer(json)


DAYS = {"thermostats": ["Hallway"], "days": {"2026-01-10": {"watched": 86400, "boiler": 3600, "thermostats": {}}}}


def test_sensi_client_calls_the_tool():
    session = Session(lambda req: Response(200, {"jsonrpc": "2.0", "id": req["id"], "result": {
        "content": [{"type": "text", "text": json.dumps(DAYS)}], "isError": False}}))
    out = SensiClient("http://sensi:8774/mcp", "tok", session=session).runtime("2026-01-10", "2026-01-11")
    assert out == DAYS
    methods = [p[1]["method"] for p in session.posts]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    call = session.posts[-1][1]["params"]
    assert call == {"name": "sensi_runtime", "arguments": {"first": "2026-01-10", "stop": "2026-01-11"}}
    assert all(p[2]["Authorization"] == "Bearer tok" for p in session.posts)


def test_sensi_client_failure_is_none(caplog):
    for answer in (lambda req: Response(401),
                   lambda req: Response(200, {"jsonrpc": "2.0", "id": req["id"], "result": {
                       "content": [{"type": "text", "text": "Error: secret 999"}], "isError": True}}),
                   lambda req: Response(200, {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -1, "message": "x"}}),
                   lambda req: Response(200, {"jsonrpc": "2.0", "id": req["id"], "result": {
                       "content": [{"type": "text", "text": "not json"}], "isError": False}})):
        assert SensiClient("http://sensi/mcp", "tok", session=Session(answer)).runtime("2026-01-10", "2026-01-11") is None
    assert "999" not in caplog.text


def test_sensi_client_without_a_url_is_none():
    assert SensiClient("", "tok").runtime("2026-01-10", "2026-01-11") is None
