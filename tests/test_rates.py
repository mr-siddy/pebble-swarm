"""Default rate card file and seeding."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from swarm import metering, rates
from swarm.money import Rate


def test_default_file_loads_and_prices_both_default_models():
    rf = rates.load_rate_file()
    assert rf.version == "2026-12-23.2"
    assert set(rf.default_models) == {"claude", "codex"}
    for agent, model in rf.default_models.items():
        assert (rates.SUPPLIERS[agent], model) in rf.rates
    sonnet = rf.rates[("anthropic", rf.default_models["claude"])]
    assert isinstance(sonnet, Rate) and sonnet.output_per_mtok > sonnet.input_per_mtok > 0


def test_the_default_codex_model_is_one_the_gateway_is_known_to_let_through():
    """The gateway's allow-list comes from recorded requests; Codex sends other fields for other models."""
    recorded = Path(__file__).parent / "fixtures" / "gateway" / "codex_gpt55_nosearch.json.gz"
    models = {r["body"]["model"] for r in json.loads(gzip.decompress(recorded.read_bytes()))}
    assert rates.load_rate_file().default_models["codex"] in models


def test_a_database_with_an_older_version_gets_the_new_one_beside_it(db):
    """An existing home on upgrade: old jobs keep their prices, and the new default model has one."""
    old = Rate(1_250_000, 10_000_000, 125_000, 0)
    metering.insert_rate(db, "2026-12", "openai", "gpt-5-codex", old)
    rf = rates.load_rate_file()
    assert rates.seed_if_missing(db, rf) == len(rf.rates)
    assert metering.load_rate(db, rf.version, "openai", rf.default_models["codex"]) is not None
    assert metering.load_rate(db, "2026-12", "openai", "gpt-5-codex") == old


def test_rate_file_rejects_bad_input(tmp_path):
    bad = tmp_path / "r.toml"
    bad.write_text('version = "x"\n[default_models]\nclaude = "m"\n[[rates]]\nsupplier = "anthropic"\n'
                   'model = "m"\ninput_usd_per_mtok = "1.0000001"\noutput_usd_per_mtok = "1"\n')
    with pytest.raises(rates.RateFileError, match="input_usd_per_mtok"):
        rates.load_rate_file(bad)
    bad.write_text('version = "x"\n[default_models]\nclaude = "nope"\n')
    with pytest.raises(rates.RateFileError, match="no rate"):
        rates.load_rate_file(bad)
    bad.write_text('version = "x"\n[default_models]\nrobot = "m"\n')
    with pytest.raises(rates.RateFileError, match="unknown agent"):
        rates.load_rate_file(bad)


def test_env_override(tmp_path, monkeypatch):
    f = tmp_path / "r.toml"
    f.write_text('version = "v9"\n[[rates]]\nsupplier = "openai"\nmodel = "m"\n'
                 'input_usd_per_mtok = "1.5"\noutput_usd_per_mtok = 3\n')
    monkeypatch.setenv("SWARM_RATE_FILE", str(f))
    rf = rates.load_rate_file()
    assert rf.version == "v9" and rf.rates[("openai", "m")] == Rate(1_500_000, 3_000_000)


def test_seed_and_seed_if_missing(db):
    rf = rates.load_rate_file()
    assert rates.seed_if_missing(db, rf) == len(rf.rates)
    assert rates.seed_if_missing(db, rf) == 0
    model = rf.default_models["claude"]
    assert metering.load_rate(db, rf.version, "anthropic", model) == rf.rates[("anthropic", model)]
    assert rates.seed(db, rf) == len(rf.rates)    # re-seeding the same prices is harmless


def test_seed_refuses_to_reprice_an_existing_version(db, tmp_path):
    """M2: editing prices without bumping the version is refused; nothing is written."""
    f = tmp_path / "r.toml"
    f.write_text('version = "v9"\n[[rates]]\nsupplier = "openai"\nmodel = "m"\n'
                 'input_usd_per_mtok = "1.5"\noutput_usd_per_mtok = 3\n')
    rates.seed(db, rates.load_rate_file(f))
    f.write_text('version = "v9"\n[[rates]]\nsupplier = "openai"\nmodel = "m"\n'
                 'input_usd_per_mtok = "0.5"\noutput_usd_per_mtok = 3\n'
                 '[[rates]]\nsupplier = "openai"\nmodel = "m2"\n'
                 'input_usd_per_mtok = "1"\noutput_usd_per_mtok = 1\n')
    with pytest.raises(metering.RateConflict, match="new version"):
        rates.seed(db, rates.load_rate_file(f))
    assert metering.load_rate(db, "v9", "openai", "m") == Rate(1_500_000, 3_000_000)
    assert metering.load_rate(db, "v9", "openai", "m2") is None


@pytest.mark.parametrize("line", ['robot = "m"', "codex = 3", 'codex = ""'])
def test_a_bad_subscription_model_is_refused(tmp_path, line):
    bad = tmp_path / "r.toml"
    bad.write_text(f'version = "x"\n[subscription_models]\n{line}\n')
    with pytest.raises(rates.RateFileError, match="subscription_models"):
        rates.load_rate_file(bad)
