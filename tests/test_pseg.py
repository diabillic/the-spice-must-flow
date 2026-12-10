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


# Laid out the way PSEG Long Island's PDF text comes out (numbers invented): the account summary
# with the balanced-billing payment, a daily-usage chart, then the charge details.
PSEG_PDF = """Amount Due $  347.00
ACCOUNT SUMMARY
Service From Nov 4, 2026 - Dec 3, 2026
$ 347.00Previous balance
-347.00Payment(s) Received Through 11/20/26 -
0.00Balance Remaining
347.00Balanced Billing Due
$ 347.00Automatic Withdrawal on Dec 22, 2026 -
A 1.5% late payment fee will be applied to outstanding charges if
payment is not received by December 28, 2026
Daily Usage
Dec 02 31 kWh
Dec 03 33 kWh
Total Use
905 kWh
Electricity used in 29 day(s) 905 KWH
DETAILS OF CURRENT ENERGY CHARGES
48% Delivery & System Charges $ 198.10
51% Power Supply Charges $ 210.40
1% Taxes & Other Charges $ 4.05
100% Total Charges $ 412.55
Your current monthly payment amount is $ 347.00
Amount Due $  347.00
Balanced Billing Status
Settlement Month - February
Balanced Billing amount billed to date $ 2,776.00
Total cost to date $ 3,103.45
Difference After this bill is paid $ 327.45
"""
PSEG_EMAIL = "Your latest PSEG Long Island bill is attached.\r\nAmount Due\r\n\r\n\r\n$347.00\r\n\r\n"


def test_a_balanced_billing_bill_reports_the_actual_charges_and_the_payment():
    bill = parse_bill(PSEG_EMAIL, [PSEG_PDF])
    assert (bill.period_start, bill.period_end) == ("2026-11-04", "2026-12-03")
    assert bill.amount == 412.55 and bill.payment == 347.00
    assert bill.kwh == 905 and bill.due == "2026-12-28"


def test_without_total_charges_the_amount_due_is_the_amount_and_there_is_no_separate_payment():
    bill = parse_bill("Billing Period: Oct 14, 2026 to Nov 12, 2026\nTotal Amount Due $184.20", [])
    assert bill.amount == 184.20 and bill.payment is None


def test_the_daily_usage_chart_is_never_taken_for_the_months_kwh():
    pdf = PSEG_PDF.replace("Electricity used in 29 day(s) 905 KWH\n", "")
    assert parse_bill(PSEG_EMAIL, [pdf]).kwh == 905


def test_the_balanced_billing_status_is_read():
    assert parse_bill(PSEG_EMAIL, [PSEG_PDF]).balanced == {"billed_to_date": 2776.00, "cost_to_date": 3103.45,
                                                         "settles": "February"}


def test_a_bill_without_balanced_billing_has_no_status():
    assert parse_bill("Billing Period: Oct 14, 2026 to Nov 12, 2026\nTotal Amount Due $184.20", []).balanced is None
