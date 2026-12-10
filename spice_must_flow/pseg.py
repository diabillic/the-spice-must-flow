"""Reading a PSEG Long Island bill: the charges, the due date, the billing period and the kWh used.

The amount is what the period's electricity cost ("Total Charges"). On balanced billing the amount
due is a fixed monthly payment instead, kept apart as `payment`; without a charges line the amount
due is the amount.

Each field comes from the email's text if it's there, else from the attached PDF's text. A bill
without an amount or a period isn't guessed at: parse_bill gives None and the agent says so. Nothing
else on the bill (name, address, account number) is read, kept or logged.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime

MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
DATE = rf"(?:{MONTH}\s+\d{{1,2}},?\s+\d{{4}}|\d{{1,2}}/\d{{1,2}}/\d{{2,4}})"
TO = r"\s*(?:-|–|—|to|through|thru)\s*"
MONEY = r"(-)?\s*\$\s*(-)?\s*([\d,]+\.\d{2})\s*(CR)?"

PERIOD = [rf"(?:Billing|Service|Meter Reading)\s+Period[:\s]*(?:from\s+)?({DATE}){TO}({DATE})",
          rf"Service\s+(?:from\s+)?({DATE}){TO}({DATE})"]
AMOUNT = [rf"(?:Total\s+)?Amount\s+Due[^$\d\n-]{{0,30}}{MONEY}", rf"Total\s+Due[^$\d\n-]{{0,30}}{MONEY}"]
CHARGES = [rf"Total\s+Charges[^$\d\n-]{{0,10}}{MONEY}"]
DUE = [rf"(?:Due\s+Date|Payment\s+Due(?:\s+Date)?|Please\s+pay\s+by|Due\s+by|Pay\s+by)[:\s]*({DATE})",
       rf"payment\s+is\s+not\s+received\s+by\s+({DATE})"]  # PSEG's late-fee date: the due date in effect
# Balanced billing's running position for the plan year (the "Difference" line has no sign, so it's
# worked out from these two).
BB_BILLED = rf"Balanced\s+Billing\s+amount\s+billed\s+to\s+date[^$\d\n-]{{0,10}}{MONEY}"
BB_COST = rf"Total\s+cost\s+to\s+date[^$\d\n-]{{0,10}}{MONEY}"
BB_SETTLES = r"Settlement\s+Month\s*[-–:]\s*([A-Z][a-z]+)"
# The month's total first: the bill's daily-usage chart also says "NN kWh", once a day.
KWH = [r"Electricity\s+used\s+in\s+\d+\s+day\(s\)\s+([\d,]+(?:\.\d+)?)\s*kWh",
       r"Total\s+Use\s+([\d,]+(?:\.\d+)?)\s*kWh",
       r"Total\s+kWh(?:\s+Used)?[:\s]*([\d,]+(?:\.\d+)?)", r"([\d,]+(?:\.\d+)?)\s*kWh"]


@dataclass(frozen=True)
class Bill:
    period_start: str  # ISO dates
    period_end: str
    kwh: float | None
    amount: float  # what the period cost
    due: str | None
    payment: float | None = None  # the amount due, when it differs from the charges (balanced billing)
    balanced: dict | None = None  # {"billed_to_date", "cost_to_date", "settles"}

    def as_dict(self) -> dict:
        d = asdict(self)
        return {"start": d["period_start"], "end": d["period_end"], "kwh": d["kwh"], "amount": d["amount"],
                "due": d["due"], "payment": d["payment"], "balanced": d["balanced"]}


def to_date(text: str) -> str | None:
    text = " ".join(text.replace(",", " ").replace(".", " ").split())
    for fmt in ("%b %d %Y", "%B %d %Y", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    if text[:4].lower() == "sept":
        return to_date("Sep" + text[4:])
    return None


def _first(patterns: list[str], texts: list[str]):
    for text in texts:
        for pattern in patterns:
            m = re.search(pattern, text, re.I)
            if m:
                return m
    return None


def parse_bill(body_text: str, pdf_texts: list[str]) -> Bill | None:
    texts = [body_text or ""] + [t or "" for t in pdf_texts]
    period, amount = _first(PERIOD, texts), _first(AMOUNT, texts)
    if not period or not amount:
        return None
    start, end = to_date(period.group(1)), to_date(period.group(2))
    if not start or not end or date.fromisoformat(end) <= date.fromisoformat(start):
        return None
    due_amount = _money(amount)
    charges = _first(CHARGES, texts)
    value = _money(charges) if charges else due_amount
    payment = due_amount if charges and due_amount != value else None
    due = _first(DUE, texts)
    kwh = _first(KWH, texts)
    return Bill(start, end, float(kwh.group(1).replace(",", "")) if kwh else None, value,
                to_date(due.group(1)) if due else None, payment, _balanced(texts))


def _balanced(texts: list[str]) -> dict | None:
    billed, cost = _first([BB_BILLED], texts), _first([BB_COST], texts)
    if not billed or not cost:
        return None
    settles = _first([BB_SETTLES], texts)
    return {"billed_to_date": _money(billed), "cost_to_date": _money(cost),
            "settles": settles.group(1) if settles else None}


def _money(match) -> float:
    minus_a, minus_b, digits, credit = match.groups()
    value = float(digits.replace(",", ""))
    return -value if minus_a or minus_b or credit else value


def fields_found(body_text: str, pdf_texts: list[str]) -> dict[str, bool]:
    """For the probe: which fields can be found, without their values."""
    texts = [body_text or ""] + [t or "" for t in pdf_texts]
    return {name: _first(patterns, texts) is not None
            for name, patterns in (("period", PERIOD), ("amount", AMOUNT), ("due", DUE), ("kwh", KWH))}
