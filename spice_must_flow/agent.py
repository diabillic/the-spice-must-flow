"""The loop: each source (water, electric, gas) is polled when it's due; what they find becomes messages,
saved before they're sent so a Discord outage can't lose one. Read-only: nothing here writes to a utility.
"""

from __future__ import annotations

import logging
import os
import threading
import time

from .bus import BusTool, Runtime
from .config import Config
from .findings import Finding
from .notice import Message, Outbox, Section
from .state import State

log = logging.getLogger("spice_must_flow")

TICK = 60
LOOP_WITHIN = 900  # an EyeOnWater or Graph read can take a while
AUTHOR = "The Spice Must Flow"
AVATAR = "https://raw.githubusercontent.com/diabillic/the-spice-must-flow/main/assets/avatar.png"  # a sandworm, drawn for this agent


class Agent:
    def __init__(self, cfg: Config, state: State, outbox: Outbox, sources: list, runtime: Runtime | None = None):
        self.cfg, self.state, self.outbox, self.sources = cfg, state, outbox, sources
        self.runtime = runtime or Runtime("spice")
        self.lock = threading.RLock()  # the loop and the bus share the state

    # --- Telling people ---

    def say(self, title: str, level: str, sections: list[Section], footer: str = "") -> None:
        self.state["pending"].setdefault("messages", []).append(
            {"title": title, "level": level, "footer": footer,
             "sections": [{"heading": s.heading, "lines": s.lines, "note": s.note, "bullets": s.bullets} for s in sections]})
        self.state.save()

    def flush(self) -> None:
        queue = self.state["pending"].get("messages", [])
        while queue:
            m = queue[0]
            msg = Message(m["title"], m["level"], [Section(**s) for s in m["sections"]], AUTHOR,
                          footer=m.get("footer") or "")
            if not self.outbox.send(msg):
                return
            queue.pop(0)
            self.state.save()

    def problem(self, key: str, title: str, lines: list[str]) -> None:
        """Said once, while the problem stays the same."""
        known = self.state["problems"]
        if known.get(key) != title:
            known[key] = title
            self.say(f"❌ {title}", "error", [Section("", lines, bullets=False)])

    def clear(self, key: str) -> None:
        title = self.state["problems"].pop(key, None)
        if title:
            self.say(f"✅ Resolved: {title}", "ok", [])

    def record(self, now: float) -> None:
        findings = [Finding(k, v, "error") for k, v in self.state["problems"].items()]
        for source in self.sources:
            try:
                findings += source.problems(now)
            except Exception:
                log.exception("%s: problems failed", type(source).__name__)
        self.runtime.record(list({f.key: f for f in reversed(findings)}.values())[::-1], None)  # the agent's own wording wins

    # --- The loop ---

    def asked_to_run(self) -> bool:
        """`touch run-now` in the state folder, or the bus's agent_run_check: poll everything now."""
        if self.runtime.wake.is_set():
            self.runtime.wake.clear()
            return True
        try:
            os.unlink(self.cfg.run_now_path)
            return True
        except OSError:
            return False

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.flush()
        forced = self.asked_to_run()
        for source in self.sources:
            try:
                if forced or source.due(now):
                    with self.lock:
                        source.poll(now)
            except Exception:  # one source failing mustn't stop the others
                log.exception("%s: poll failed", type(source).__name__)
        self.flush()
        self.record(now)
        self.state.save()

    def run(self) -> None:
        from . import health
        while True:
            health.beat("loop", LOOP_WITHIN)
            try:
                self.tick()
            except Exception:  # keep the daemon alive; the next tick may succeed
                log.exception("Tick failed")
            self.runtime.wake.wait(TICK)

    # --- Bus tools ---

    def tools(self) -> list[BusTool]:
        # Nothing here changes anything, so even a check is read-only.
        tools = self.runtime.common_tools(check_is_destructive=False)
        for source in self.sources:
            tools += getattr(source, "tools", lambda: [])()
        return tools
