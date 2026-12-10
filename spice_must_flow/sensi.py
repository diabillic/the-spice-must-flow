"""A small client for sensi-agent's bus: the boiler's and thermostats' run time, which the gas estimate
needs. MCP over HTTP: initialize, the initialized notification, then one tool call. Any failure is
None, logged by its class only, so the gas report can say the run time is missing rather than $0."""

from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)

PROTOCOL = "2025-06-18"
TIMEOUT = 20


class SensiClient:
    def __init__(self, url: str, token: str, session=None):
        self.url, self.token = url, token
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        self.ids = 0

    def _post(self, body: dict):
        r = self.session.post(self.url, json=body, timeout=TIMEOUT,
                              headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                                       "Accept": "application/json, text/event-stream"})
        r.raise_for_status()
        return r

    def _rpc(self, method: str, params: dict) -> dict:
        self.ids += 1
        answer = self._post({"jsonrpc": "2.0", "id": self.ids, "method": method, "params": params}).json()
        if "error" in answer:
            raise RuntimeError("rpc error")
        return answer["result"]

    def runtime(self, first: str, stop: str) -> dict | None:
        """{"thermostats": [names], "days": {date: {watched, boiler, thermostats}}} for [first, stop), or None."""
        if not self.url:
            return None
        try:
            self._rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                     "clientInfo": {"name": "the-spice-must-flow", "version": "1"}})
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            result = self._rpc("tools/call", {"name": "sensi_runtime", "arguments": {"first": first, "stop": stop}})
            if result.get("isError"):
                raise RuntimeError("tool error")
            data = json.loads(result["content"][0]["text"])
            if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
                raise ValueError("unexpected shape")
            return data
        except Exception as exc:  # the class only: a message could carry anything
            log.warning("Can't get run time from sensi-agent: %s", type(exc).__name__)
            return None
