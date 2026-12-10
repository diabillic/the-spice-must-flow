import json

import pytest

from spice_must_flow.config import Config

BASE = {"NOTIFY_URLS": "json://localhost/x"}
WATER = {"EYEONWATER_USERNAME": "u", "EYEONWATER_PASSWORD": "p"}
RATES = {"service_charge": 30.0, "per_1000_gal": 8.5, "surcharge_pct": 2.0, "tax_pct": 4.0}
GRAPH = {"GRAPH_TENANT_ID": "t", "GRAPH_CLIENT_ID": "c", "GRAPH_CLIENT_SECRET": "s", "BILLS_MAILBOX": "bills@example.com",
         "PSEG_SENDER": "billing@example.com"}
GAS = {"NATIONALGRID_USERNAME": "u", "NATIONALGRID_PASSWORD": "p", "SENSI_BUS_URL": "http://127.0.0.1:1/mcp"}


@pytest.fixture
def env(monkeypatch):
    for k in list(BASE) + list(WATER) + list(GRAPH) + list(GAS) + ["LIBERTY_RATES", "GRAPH_SECRET_EXPIRES", "GAS_MESSAGES"]:
        monkeypatch.delenv(k, raising=False)

    def set_(**kv):
        for k, v in kv.items():
            monkeypatch.setenv(k, v)
        return Config.from_env()
    return set_


def test_sources_on_only_when_complete(env):
    cfg = env(**BASE)
    assert (cfg.water_on, cfg.electric_on, cfg.gas_on) == (False, False, False)
    cfg = env(**BASE, **WATER, LIBERTY_RATES=json.dumps(RATES), **GRAPH, **GAS)
    assert (cfg.water_on, cfg.electric_on, cfg.gas_on) == (True, True, True)
    assert cfg.gas_messages is False and str(cfg.tz) == "America/New_York"


@pytest.mark.parametrize("half", [
    {"EYEONWATER_USERNAME": "u"}, {"NATIONALGRID_PASSWORD": "p"},
    {"GRAPH_TENANT_ID": "t", "GRAPH_CLIENT_ID": "c"}, {"GRAPH_CLIENT_SECRET": "s", "BILLS_MAILBOX": "b@example.com"}])
def test_half_set_pair_is_refused(env, half):
    with pytest.raises(SystemExit):
        env(**BASE, **half)


def test_water_needs_rates(env):
    with pytest.raises(SystemExit, match="LIBERTY_RATES"):
        env(**BASE, **WATER)


def test_liberty_rates_parse(env):
    tiers = {"service_charge": 30.0, "tiers": [[3000, 7.0], [None, 9.0]], "surcharge_pct": 0, "tax_pct": 0}
    assert env(**BASE, **WATER, LIBERTY_RATES=json.dumps(tiers)).liberty_rates["tiers"] == [[3000, 7.0], [None, 9.0]]
    for bad in ("not json", json.dumps({"per_1000_gal": 8}), json.dumps({**RATES, "per_1000_gal": -1})):
        with pytest.raises(SystemExit, match="LIBERTY_RATES"):
            env(**BASE, **WATER, LIBERTY_RATES=bad)


def test_secret_expiry_is_a_date(env):
    assert str(env(**BASE, GRAPH_SECRET_EXPIRES="2027-12-01").graph_secret_expires) == "2027-12-01"
    with pytest.raises(SystemExit, match="GRAPH_SECRET_EXPIRES"):
        env(**BASE, GRAPH_SECRET_EXPIRES="next year")
