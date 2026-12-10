from spice_must_flow.pseg import Bill, parse_bill

# Synthetic: the labels a PSEG Long Island bill uses, with invented values.
BODY = """Your PSEG Long Island bill is ready.
Amount Due: $184.20
Due Date: January 5, 2027
"""
PDF = """Billing Period: Oct 14, 2026 to Nov 12, 2026 (29 days)
Total kWh Used 812 kWh
Total Amount Due $184.20
Please pay by 01/05/2027
"""


def test_parses_amount_period_kwh_due():
    assert parse_bill(BODY, [PDF]) == Bill("2026-10-14", "2026-11-12", 812.0, 184.20, "2027-01-05")


def test_pdf_alone_is_enough():
    assert parse_bill("Your bill is attached.", [PDF]) == Bill("2026-10-14", "2026-11-12", 812.0, 184.20, "2027-01-05")


def test_other_date_and_number_forms():
    text = "Service from 10/14/2026 through 11/12/2026\nUsage: 1,204 kWh\nTotal Amount Due: $1,034.07\nDue by Jan 5, 2027"
    assert parse_bill(text, []) == Bill("2026-10-14", "2026-11-12", 1204.0, 1034.07, "2027-01-05")


def test_email_without_pdf_or_amount_is_unreadable():
    assert parse_bill("Your bill is ready. Log in to see it.", []) is None
    assert parse_bill("Amount Due: $184.20", []) is None  # no period: not guessed


def test_a_credit_is_negative():
    assert parse_bill("Billing Period: Oct 14, 2026 - Nov 12, 2026\nAmount Due: -$12.40 CR", []).amount == -12.40
