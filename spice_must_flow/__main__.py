"""Entry point: python -m spice_must_flow [check water|bills [sender]|gas]

Watches the household's utilities: PSEG bills from a shared mailbox, National Grid gas, and the water
meter through EyeOnWater; posts a monthly cost report and water leak alerts (see agent.py).
`check <source>` reads once and prints shapes and totals only, without sending or saving anything.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from . import health
from .agent import AVATAR, Agent
from .bus import Approvals, Runtime, serve_mcp
from .config import Config
from .notice import Outbox
from .state import State
from .electric import Electric, PdfLocked, pdf_text
from .gas import Gas, fetch_bills
from .graph import Graph
from .pseg import fields_found
from .report import Report
from .sensi import SensiClient
from .water import Reading, Water, hourly_usage
from .water import _read as read_meter

log = logging.getLogger("spice_must_flow")

CHECKS = ("water", "bills", "gas")


def build_sources(cfg: Config, state: State, agent: Agent) -> list:
    """Every source whose settings are complete."""
    sources = []
    if cfg.water_on:
        sources.append(Water(cfg, state, agent))
    if cfg.electric_on:
        sources.append(Electric(cfg, state, agent))
    if cfg.gas_on:
        sources.append(Gas(state, cfg.nationalgrid_username, cfg.nationalgrid_password, agent,
                           SensiClient(cfg.sensi_bus_url, cfg.bus_token), messages=cfg.gas_messages,
                           report_day=cfg.gas_report_day, report_hour=cfg.gas_report_hour))
    if sources:
        sources.append(Report(cfg, state, agent, list(sources)))
    return sources


def open_mailbox(cfg: Config) -> Graph:
    return Graph(cfg.graph_tenant_id, cfg.graph_client_id, cfg.graph_client_secret, cfg.bills_mailbox)


def read_water(cfg: Config) -> Reading:
    return asyncio.run(read_meter(cfg.eyeonwater_username, cfg.eyeonwater_password, 7))


def check(cfg: Config, what: str, sender: str | None = None) -> int:
    """Changes nothing: one read of one source, printed without anything that identifies the account."""
    if what == "water":
        if not cfg.water_on:
            print("water: not set up (EYEONWATER_USERNAME, EYEONWATER_PASSWORD and LIBERTY_RATES)")
            return 1
        r = read_water(cfg)
        pts = sorted(r.points)
        if not pts:
            print("water: signed in, but no readings")
            return 1
        span = (pts[-1][0] - pts[0][0]) / 3600
        used = sum(g for _, g in hourly_usage(pts)) if len(pts) > 1 else 0
        total = sum(max(0.0, b[1] - a[1]) for a, b in zip(pts, pts[1:]))
        print(f"water: {len(pts)} readings over {span:.0f} hours, {total:.0f} gallons by the register "
              f"({used:.0f} in whole hours); flags on: {sorted(k for k, v in r.flags.items() if v is True) or 'none'}")
        return 0
    if what == "bills":
        if not cfg.electric_on:
            print("bills: not set up (GRAPH_TENANT_ID, GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET, BILLS_MAILBOX, PSEG_SENDER)")
            return 1
        box = open_mailbox(cfg)
        found = box.messages((sender or cfg.pseg_sender).strip().lower(),
                             datetime.now(timezone.utc) - timedelta(days=400), with_body=True)
        print(f"bills: {len(found)} messages from the {'given' if sender else 'PSEG'} sender in 400 days"
              + (f", {found[0]['receivedDateTime'][:10]} to {found[-1]['receivedDateTime'][:10]}" if found else ""))
        if not found:
            return 1
        newest = found[-1]
        body = (newest.get("body") or {}).get("content", "")
        pdfs = box.pdfs(newest["id"]) if newest.get("hasAttachments") else []
        try:
            texts = [pdf_text(p, cfg.pseg_pdf_password) for p in pdfs]
        except PdfLocked:
            print(f"newest ({newest['receivedDateTime'][:10]}): the PDF is locked and PSEG_PDF_PASSWORD "
                  + ("doesn't open it" if cfg.pseg_pdf_password else "isn't set"))
            return 1
        print(f"newest ({newest['receivedDateTime'][:10]}): {len(pdfs)} PDF" + ("s" if len(pdfs) != 1 else "")
              + f", {sum(len(t) for t in texts)} characters of PDF text")
        for where, (b, t) in (("email", (body, [])), ("email + PDF", (body, texts))):
            print(f"  {where}: " + ", ".join(f"{k}: {'found' if v else 'not found'}" for k, v in fields_found(b, t).items()))
        return 0
    if what == "gas":
        if not cfg.gas_on:
            print("gas: not set up (NATIONALGRID_USERNAME and NATIONALGRID_PASSWORD)")
            return 1
        bills = fetch_bills(cfg.nationalgrid_username, cfg.nationalgrid_password)
        print(f"gas: {len(bills)} bills" + (f", newest ending {bills[-1]['end']}" if bills else ""))
        today = datetime.now().date()
        got = SensiClient(cfg.sensi_bus_url, cfg.bus_token).runtime((today - timedelta(days=7)).isoformat(),
                                                                   today.isoformat())
        print("sensi run time: " + ("unavailable" if got is None else f"{len(got['days'])} of the last 7 days"))
        return 0 if bills and got is not None else 1
    print(f"{what}: not set up")
    return 1


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cfg = Config.from_env()
    if sys.argv[1:2] == ["check"]:
        what = sys.argv[2] if len(sys.argv) > 2 else ""
        if what not in CHECKS:
            raise SystemExit(f"usage: python -m spice_must_flow check {'|'.join(CHECKS)} [sender, for bills]")
        sys.exit(check(cfg, what, sys.argv[3] if len(sys.argv) > 3 else None))
    health.reset()
    runtime = Runtime("spice", revision=_revision())
    state = State(cfg.state_path)
    agent = Agent(cfg, state, Outbox(cfg.notify_urls, avatar=AVATAR), [], runtime)
    agent.sources = build_sources(cfg, state, agent)
    if cfg.bus_token and cfg.bus_port:
        approvals = Approvals("spice", cfg.approval_notify_urls, mode=cfg.approval_mode)
        serve_mcp("0.0.0.0", cfg.bus_port, cfg.bus_token, agent.tools(), "the-spice-must-flow", approvals)
        health.endpoint("agent bus", f"http://127.0.0.1:{cfg.bus_port}/health")
    log.info("Starting: water=%s electric=%s gas=%s (messages %s) bus=%s", cfg.water_on, cfg.electric_on, cfg.gas_on,
             "on" if cfg.gas_messages else "off", bool(cfg.bus_token))
    agent.run()


def _revision() -> str:
    try:
        with open(os.path.join(os.path.dirname(__file__), "..", "REVISION"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return "dev"


if __name__ == "__main__":
    main()
