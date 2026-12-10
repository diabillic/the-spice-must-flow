"""Electric: PSEG Long Island's bill emails in the shared mailbox, read through Microsoft Graph.

Every 6 hours: new messages from PSEG's sender, each one's text and PDF read for the amount, due date,
period and kWh (pseg.py). A bill is kept by its period, so a corrected bill for the same period
replaces the first. Kept per bill: those fields, when it arrived, and a hash of the message id;
nothing else from the email. The first read takes in what's already there without announcing it.
"""

from __future__ import annotations

import hashlib
import io
import logging
from datetime import date, datetime, timedelta, timezone

from .config import Config
from .findings import Finding
from .graph import Graph, GraphRefused
from .notice import Section
from .pseg import parse_bill
from .state import State

log = logging.getLogger(__name__)

HOUR = 3600
POLL_EVERY = 6 * HOUR
STALE_AFTER = 48 * HOUR
FIRST_LOOK_BACK = timedelta(days=400)  # a year of bills, for the monthly figures
EXPIRY_WARNING_DAYS = 30
KEEP_SEEN = 500


def _short(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%b} {d.day}"


class PdfLocked(Exception):
    """The PDF is password-protected and the password given doesn't open it."""


def pdf_text(data: bytes, password: str = "") -> str:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(password):
            raise PdfLocked()
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except PdfLocked:
        raise
    except Exception as exc:
        log.warning("Can't read a bill PDF: %s", type(exc).__name__)
        return ""


class Electric:
    utility = "electric"

    def __init__(self, cfg: Config, state: State, agent, graph=None):
        self.cfg, self.state, self.agent = cfg, state, agent
        self.graph = graph

    @property
    def data(self) -> dict:
        return self.state["electric"]

    def _secret_hash(self) -> str:
        return hashlib.sha256(f"{self.cfg.graph_client_id}:{self.cfg.graph_client_secret}".encode()).hexdigest()

    def _mailbox(self):
        if self.graph is None or getattr(self.graph, "secret", self.cfg.graph_client_secret) != self.cfg.graph_client_secret:
            self.graph = Graph(self.cfg.graph_tenant_id, self.cfg.graph_client_id, self.cfg.graph_client_secret,
                               self.cfg.bills_mailbox)
        return self.graph

    def due(self, now: float) -> bool:
        return now - float(self.data.get("polled") or 0) >= POLL_EVERY

    # --- Reading ---

    def poll(self, now: float) -> None:
        self.data["polled"] = now
        self.data.setdefault("started", now)
        self.check_expiry(now)
        if self.data.get("secret_rejected_for") == self._secret_hash():
            return  # the same secret was refused: nothing until it changes
        first = "since" not in self.data
        since = (datetime.fromisoformat(self.data["since"]) if not first
                 else datetime.fromtimestamp(now, timezone.utc) - FIRST_LOOK_BACK)
        try:
            found = self._mailbox().messages(self.cfg.pseg_sender, since, with_body=True)
            if self.cfg.bills_forwarder:
                found = sorted(found + [m for m in self._mailbox().messages(self.cfg.bills_forwarder.lower(), since,
                                                                             with_body=True)
                                        if self._forwarded_from_pseg(m)],
                               key=lambda m: m["receivedDateTime"])
        except GraphRefused as refused:
            if refused.secret_rejected:
                self.data["secret_rejected_for"] = self._secret_hash()
                self.agent.problem("electric:refused", "Microsoft Graph refused access to the bills mailbox",
                                   ["Microsoft turned down the app's secret. Check GRAPH_TENANT_ID, GRAPH_CLIENT_ID "
                                    "and GRAPH_CLIENT_SECRET. Nothing tries again until the secret changes."])
            else:
                self.agent.problem("electric:refused", "Microsoft Graph can't open the bills mailbox",
                                   ["The app signed in, but Exchange denied the mailbox. A new role assignment can "
                                    "take up to 2 hours to apply; otherwise check that the Exchange service principal "
                                    "uses the Enterprise application's object ID and that "
                                    "Test-ServicePrincipalAuthorization shows the mailbox in scope. It tries again "
                                    "every 6 hours."])
            return
        except Exception as exc:  # the class only: an error can quote the mailbox or a message
            log.warning("Can't read the bills mailbox: %s", type(exc).__name__)
            self.check_stale(now)
            return
        self.data.pop("secret_rejected_for", None)
        self.data.pop("refused_for", None)  # the old name, which a denied mailbox once set
        self.agent.clear("electric:refused")
        self.data["ok_at"] = now
        if first:  # bills already in the mailbox are stored, never announced, even if read later
            self.data["first_read_at"] = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        seen = self.data.setdefault("seen", [])
        held = None  # the first bill that couldn't be read yet: the next look starts there
        for msg in found:
            mid = hashlib.sha256(str(msg.get("id")).encode()).hexdigest()[:16]
            if mid in seen:
                continue
            if self.take(msg, mid, announce=msg.get("receivedDateTime", "") > self.data.get("first_read_at", "")):
                seen.append(mid)
            elif held is None:
                held = msg["receivedDateTime"]
        del seen[:-KEEP_SEEN]
        if found:
            self.data["since"] = (held or found[-1]["receivedDateTime"]).replace("Z", "+00:00")
        elif first:
            self.data["since"] = since.isoformat()
        self.check_stale(now)

    def _forwarded_from_pseg(self, msg: dict) -> bool:
        """A forward counts only when its quoted header names PSEG's address as the sender."""
        body = (msg.get("body") or {}).get("content", "")
        return any(self.cfg.pseg_sender.lower() in line.lower()
                   for line in body.split("\n") if line.lstrip().lower().startswith("from:"))

    def take(self, msg: dict, mid: str, announce: bool) -> bool:
        """Store one bill email. False: its PDF is locked, so it's tried again on the next look."""
        received = msg.get("receivedDateTime", "")[:10]
        body = (msg.get("body") or {}).get("content", "")
        bill = parse_bill(body, [])
        if bill is None and msg.get("hasAttachments"):
            try:
                texts = [pdf_text(p, self.cfg.pseg_pdf_password) for p in self.graph.pdfs(msg["id"])]
            except PdfLocked:
                self.agent.problem("electric:pdf-password", "The PSEG bill PDF is locked",
                                   ["PSEG_PDF_PASSWORD is " + ("wrong" if self.cfg.pseg_pdf_password else "not set")
                                    + ". Set it to the PDF's password; the bill is read on the next look after that."])
                return False
            self.agent.clear("electric:pdf-password")
            bill = parse_bill(body, texts)
        if bill is None:
            self.agent.problem(f"electric:unreadable:{received}", f"Couldn't read the PSEG bill from {_short(received)}",
                               ["Neither the email nor its PDF showed both the amount due and the billing period. "
                                "Check the bill by hand; the monthly figure leaves it out."])
            return True
        bills = self.data.setdefault("bills", {})
        key = f"{bill.period_start}..{bill.period_end}"
        earlier = bills.get(key)
        if earlier and earlier["received"] > received:
            return True  # an older copy of a bill already corrected
        bills[key] = {**bill.as_dict(), "received": received, "msg": mid}
        if announce:
            kwh = f"{bill.kwh:.0f} kWh, " if bill.kwh is not None else ""
            due = f", due {_short(bill.due)}" if bill.due else ""
            pay = f" (balanced billing: you pay ${bill.payment:.2f})" if bill.payment is not None else ""
            title = f"🧾 Electric bill{' (corrected)' if earlier else ''}: {kwh}${bill.amount:.2f}{pay}{due}"
            self.agent.say(title, "info", [Section("", [f"{_short(bill.period_start)} to {_short(bill.period_end)} "
                                                        f"({(date.fromisoformat(bill.period_end) - date.fromisoformat(bill.period_start)).days} days)"],
                                                   bullets=False)])
        return True

    # --- Checks ---

    def check_expiry(self, now: float) -> None:
        expires = self.cfg.graph_secret_expires
        if not expires:
            return
        left = (expires - datetime.fromtimestamp(now, self.cfg.tz).date()).days
        if left <= 0:
            self.agent.problem("electric:secret", f"The bills mailbox secret expired on {_short(expires.isoformat())}",
                               ["Make a new client secret on the app registration, then update GRAPH_CLIENT_SECRET "
                                "and GRAPH_SECRET_EXPIRES."])
        elif left <= EXPIRY_WARNING_DAYS:
            self.agent.problem("electric:secret", f"The bills mailbox secret expires {_short(expires.isoformat())}",
                               [f"{left} days left. Make a new client secret on the app registration, then update "
                                "GRAPH_CLIENT_SECRET and GRAPH_SECRET_EXPIRES."])
        else:
            self.agent.clear("electric:secret")

    def check_stale(self, now: float) -> None:
        last = float(self.data.get("ok_at") or self.data.get("started") or now)
        if now - last >= STALE_AFTER:
            self.agent.problem("electric:stale", "Can't read the bills mailbox for 2 days",
                               ["Microsoft Graph keeps failing; electric bills will be late in the report."])
        else:
            self.agent.clear("electric:stale")

    def problems(self, now: float) -> list[Finding]:
        return []  # all said through the agent's own problem list

    # --- What the report and the bus use ---

    def bills(self) -> list[dict]:
        return sorted(self.data.get("bills", {}).values(), key=lambda b: b["start"])

    def month(self, first: str, stop: str) -> dict:
        """Bills that arrived in [first, stop), and the month's own cost: each bill's cost a day times its
        days inside the month, and any days no bill covers yet at the latest bill's rate."""
        a, b = date.fromisoformat(first), date.fromisoformat(stop)
        bills = self.bills()
        billed = [{k: x[k] for k in ("start", "end", "kwh", "amount", "due")} for x in bills
                  if first <= x["received"] < stop]
        status = [x["balanced"] for x in sorted(bills, key=lambda x: x["received"])
                  if x.get("balanced") and x["received"] < stop]
        balanced = status[-1] if status else None
        covered, cost, kwh = set(), 0.0, 0.0
        for x in bills:
            s, e = date.fromisoformat(x["start"]), date.fromisoformat(x["end"])
            span = (e - s).days
            for i in range(span):
                d = s + timedelta(days=i)
                if a <= d < b and d not in covered:
                    covered.add(d)
                    cost += x["amount"] / span
                    kwh += (x["kwh"] or 0) / span
        days = (b - a).days
        before = [x for x in bills if x["start"] < stop]
        if not before:
            return {"billed": billed, "month_cost": None, "kwh": None, "estimated_days": days,
                    "balanced": balanced, "why_missing": "no PSEG bills in the mailbox for this month"}
        last = before[-1]
        span = (date.fromisoformat(last["end"]) - date.fromisoformat(last["start"])).days
        rest = days - len(covered)
        cost += rest * last["amount"] / span
        kwh += rest * (last["kwh"] or 0) / span
        return {"billed": billed, "month_cost": round(cost, 2), "kwh": round(kwh), "estimated_days": rest,
                "balanced": balanced, "why_missing": None}
