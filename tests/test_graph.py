import base64
from datetime import datetime, timezone
from urllib.parse import urlparse

import pytest

from spice_must_flow.graph import Graph, GraphRefused


class Response:
    def __init__(self, status, body=None):
        self.status_code, self.body = status, body or {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class Session:
    def __init__(self, pages=None, status=200, attachments=None):
        self.calls, self.pages, self.status, self.attachments = [], pages or [[]], status, attachments or []

    def post(self, url, data=None, timeout=None):
        self.calls.append(("POST", url, data))
        return Response(200, {"access_token": "tok", "expires_in": 3600})

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(("GET", url, params, headers))
        if self.status != 200:
            return Response(self.status)
        if url.endswith("/attachments"):
            return Response(200, {"value": self.attachments})
        page = self.pages.pop(0)
        body = {"value": page}
        if self.pages:
            body["@odata.nextLink"] = "https://graph.microsoft.com/v1.0/next?page=2"
        return Response(200, body)


def graph(session):
    return Graph("tenant", "client", "secret", "bills@example.com", session=session)


SINCE = datetime(2026, 11, 1, tzinfo=timezone.utc)


def test_messages_are_filtered_and_paged():
    s = Session(pages=[[{"id": "a", "receivedDateTime": "2026-11-20T10:00:00Z"}],
                       [{"id": "b", "receivedDateTime": "2026-11-02T10:00:00Z"}]])
    out = graph(s).messages("bills@psegliny.com", SINCE)
    assert [m["id"] for m in out] == ["b", "a"]  # oldest first
    first = s.calls[1]
    assert first[1] == "https://graph.microsoft.com/v1.0/users/bills@example.com/messages"
    assert first[2]["$filter"] == ("from/emailAddress/address eq 'bills@psegliny.com' and "
                                   "receivedDateTime ge 2026-11-01T00:00:00Z")
    assert "body" not in first[2]["$select"]


def test_body_only_when_asked():
    s = Session(pages=[[]])
    graph(s).messages("x@y.com", SINCE, with_body=True)
    assert "body" in s.calls[1][2]["$select"] and 'outlook.body-content-type="text"' in s.calls[1][3]["Prefer"]


def test_token_is_reused_until_near_expiry():
    s = Session(pages=[[]])
    g = graph(s)
    g.messages("x@y.com", SINCE)
    s.pages = [[]]
    g.messages("x@y.com", SINCE)
    assert [c[0] for c in s.calls].count("POST") == 1


def test_pdfs_only():
    pdf = base64.b64encode(b"%PDF-1.7 bill").decode()
    s = Session(attachments=[{"@odata.type": "#microsoft.graph.fileAttachment", "name": "bill.pdf",
                              "contentType": "application/pdf", "contentBytes": pdf},
                             {"@odata.type": "#microsoft.graph.fileAttachment", "name": "logo.png",
                              "contentType": "image/png", "contentBytes": pdf}])
    assert graph(s).pdfs("m1") == [b"%PDF-1.7 bill"]


@pytest.mark.parametrize("status", [401, 403])
def test_refused_is_its_own_error(status):
    with pytest.raises(GraphRefused):
        graph(Session(status=status)).messages("x@y.com", SINCE)


def test_graph_only_talks_to_microsoft():
    s = Session(pages=[[{"id": "a", "receivedDateTime": "2026-11-20T10:00:00Z"}], []])
    g = graph(s)
    g.messages("x@y.com", SINCE)
    g.pdfs("a")
    hosts = {urlparse(c[1]).hostname for c in s.calls}
    assert hosts <= {"login.microsoftonline.com", "graph.microsoft.com"}
    assert {c[0] for c in s.calls} == {"GET", "POST"} and [c for c in s.calls if c[0] == "POST"][0][1].startswith(
        "https://login.microsoftonline.com/tenant/")


def test_a_next_link_elsewhere_is_refused():
    class Elsewhere(Session):
        def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append(("GET", url, params, headers))
            return Response(200, {"value": [], "@odata.nextLink": "https://evil.example.com/steal"})

    s = Elsewhere()
    with pytest.raises(ValueError):
        graph(s).messages("x@y.com", SINCE)
    assert all("evil" not in c[1] for c in s.calls)


def test_a_rejected_secret_is_told_apart_from_access_denied():
    class BadSecret(Session):
        def post(self, url, data=None, timeout=None):
            return Response(401)

    with pytest.raises(GraphRefused) as bad:
        graph(BadSecret()).messages("x@y.com", SINCE)
    assert bad.value.secret_rejected is True
    with pytest.raises(GraphRefused) as denied:
        graph(Session(status=403)).messages("x@y.com", SINCE)
    assert denied.value.secret_rejected is False
