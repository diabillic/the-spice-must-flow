import pytest

from spice_must_flow.liberty import cost

FLAT = {"service_charge": 30.0, "per_1000_gal": 8.5, "surcharge_pct": 2.0, "tax_pct": 4.0}


def test_cost_flat():
    # (30 + 2 x 8.50) = 47.00, +2 % = 47.94, +4 % = 49.8576
    assert cost(2000, 30.4, FLAT) == pytest.approx(49.86)


def test_cost_tiered_and_prorated():
    tiers = {"service_charge": 30.0, "tiers": [[3000, 7.0], [None, 9.0]], "surcharge_pct": 0, "tax_pct": 0}
    assert cost(5000, 30.4, tiers) == pytest.approx(30 + 3 * 7 + 2 * 9)
    # Half a month: half the service charge, and the first tier ends at 1,500 gallons.
    assert cost(2000, 15.2, tiers) == pytest.approx(15 + 1.5 * 7 + 0.5 * 9)


def test_cost_of_nothing_is_the_service_charge():
    assert cost(0, 30.4, {**FLAT, "surcharge_pct": 0, "tax_pct": 0}) == pytest.approx(30.0)
