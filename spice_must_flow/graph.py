"""Reading the bills mailbox through Microsoft Graph, as an app (client credentials).

Read-only and narrow by construction: GET requests only (the token request excepted), only to
Microsoft's two hosts, only to the one mailbox's messages. Exchange's RBAC for Applications limits the
app to that mailbox as well, so a mistake here still can't reach another one. A 401 or 403 is
GraphRefused: the caller stops until the secret changes.
"""

from __future__ import annotations

import base64
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

LOGIN = "login.microsoftonline.com"
GRAPH = "graph.microsoft.com"
HOSTS = {LOGIN, GRAPH}
TIMEOUT = 30
FIELDS = "id,receivedDateTime,subject,hasAttachments"
MAX_PAGES = 20


class GraphRefused(Exception):
    """Microsoft said no. `secret_rejected`: the token endpoint turned the secret down (wrong or expired),
    so asking again can't help until it changes. Otherwise the token was fine and Graph denied the
    mailbox (Exchange's role assignment missing or not in effect yet), which can come right on its own."""

    def __init__(self, status: str, secret_rejected: bool = True):
        super().__init__(status)
        self.secret_rejected = secret_rejected


def _check(url: str) -> str:
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in HOSTS:
        raise ValueError("refusing a request outside Microsoft's hosts")
    return url


class Graph:
    def __init__(self, tenant: str, client_id: str, secret: str, mailbox: str, session=None):
        self.tenant, self.client_id, self.secret, self.mailbox = tenant, client_id, secret, mailbox
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        self._token, self._expires = "", 0.0

    def token(self) -> str:
        if self._token and time.time() < self._expires - 300:
            return self._token
        r = self.session.post(_check(f"https://{LOGIN}/{quote(self.tenant)}/oauth2/v2.0/token"), timeout=TIMEOUT,
                              data={"grant_type": "client_credentials", "client_id": self.client_id,
                                    "client_secret": self.secret, "scope": f"https://{GRAPH}/.default"})
        if r.status_code in (400, 401, 403):  # a bad secret comes back as 400 or 401 from the token endpoint
            raise GraphRefused(str(r.status_code))
        r.raise_for_status()
        body = r.json()
        self._token, self._expires = body["access_token"], time.time() + float(body.get("expires_in", 3600))
        return self._token

    def _get(self, url: str, params: dict | None = None, prefer: str = "") -> dict:
        headers = {"Authorization": f"Bearer {self.token()}"}
        if prefer:
            headers["Prefer"] = prefer
        r = self.session.get(_check(url), params=params, headers=headers, timeout=TIMEOUT)
        if r.status_code in (401, 403):
            raise GraphRefused(str(r.status_code), secret_rejected=False)
        r.raise_for_status()
        return r.json()

    def _base(self) -> str:
        return f"https://{GRAPH}/v1.0/users/{quote(self.mailbox, safe='@')}/messages"

    def messages(self, sender: str, since: datetime, with_body: bool = False) -> list[dict]:
        """Messages from `sender` received at or after `since`, oldest first."""
        when = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        params = {"$filter": f"from/emailAddress/address eq '{sender.replace(chr(39), '')}' and receivedDateTime ge {when}",
                  "$select": FIELDS + (",body" if with_body else ""), "$top": "50"}
        prefer = 'outlook.body-content-type="text"' if with_body else ""
        out, url = [], self._base()
        for _ in range(MAX_PAGES):
            page = self._get(url, params, prefer)
            out += page.get("value", [])
            url = page.get("@odata.nextLink")
            if not url:
                break
            _check(url)
            params = None  # the next link carries them
        return sorted(out, key=lambda m: m.get("receivedDateTime", ""))

    def pdfs(self, message_id: str) -> list[bytes]:
        page = self._get(f"{self._base()}/{quote(message_id, safe='')}/attachments")
        out = []
        for a in page.get("value", []):
            pdf = a.get("contentType") == "application/pdf" or str(a.get("name", "")).lower().endswith(".pdf")
            if a.get("@odata.type") == "#microsoft.graph.fileAttachment" and pdf and a.get("contentBytes"):
                out.append(base64.b64decode(a["contentBytes"]))
        return out
