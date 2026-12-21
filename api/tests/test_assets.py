"""The asset registry: which asset class a dataset is, and what that implies."""

import json

import pytest

from api import assets


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSTY_FINANCE_DATA_DIR", str(tmp_path))
    return tmp_path


def test_an_unregistered_dataset_is_an_equity_named_after_its_file(data_dir):
    a = assets.asset_for("aapl.csv")
    assert (a.symbol, a.asset_class, a.venue_symbol) == ("AAPL", "equity", "AAPL")


def test_yfinance_style_crypto_names_are_recognized(data_dir):
    a = assets.asset_for("BTC-USD.csv")
    assert (a.symbol, a.asset_class, a.venue_symbol) == ("BTC-USD", "crypto", "BTC/USD")


def test_a_venue_symbol_maps_back_to_its_dataset(data_dir):
    assert assets.dataset_for("AAPL") == "AAPL.csv"
    assert assets.dataset_for("BTC/USD") == "BTC-USD.csv"
    # The inverse of asset_for for every guessed name.
    for name in ("AAPL.csv", "BTC-USD.csv"):
        assert assets.dataset_for(assets.asset_for(name).venue_symbol) == name


def test_a_registered_venue_symbol_maps_back_to_its_registered_dataset(data_dir):
    assets.register("XBT.csv", symbol="XBT", asset_class="crypto", venue_symbol="BTC/USD")
    assert assets.dataset_for("BTC/USD") == "XBT.csv"


def test_the_registry_file_overrides_the_guess(data_dir):
    (data_dir / "_assets.json").write_text(json.dumps(
        {"ETHUSD.csv": {"symbol": "ETHUSD", "asset_class": "crypto", "venue_symbol": "ETH/USD"}}
    ))
    a = assets.asset_for("ETHUSD.csv")
    assert (a.asset_class, a.venue_symbol) == ("crypto", "ETH/USD")


def test_register_persists_and_is_seen_immediately(data_dir):
    assets.register("SOL-USD.csv", symbol="SOL-USD", asset_class="crypto", venue_symbol="SOL/USD")
    stored = json.loads((data_dir / "_assets.json").read_text())
    assert stored["SOL-USD.csv"]["venue_symbol"] == "SOL/USD"
    assert assets.asset_for("SOL-USD.csv").venue_symbol == "SOL/USD"


def test_an_unknown_asset_class_is_refused(data_dir):
    with pytest.raises(ValueError, match="asset_class"):
        assets.register("X.csv", symbol="X", asset_class="bonds", venue_symbol="X")


def test_class_rules_match_the_engine():
    eq, cr = assets.rules("equity"), assets.rules("crypto")
    assert (eq.periods_per_year, eq.lot_increment, eq.allow_short) == (252, 1.0, True)
    assert (cr.periods_per_year, cr.lot_increment, cr.allow_short) == (365, 1e-8, False)


@pytest.mark.parametrize("qty,inc,expected", [
    (9.99, 1.0, 9.0), (-9.99, 1.0, -9.0), (0.123456789, 1e-8, 0.12345678), (1e-9, 1e-8, 0.0),
])
def test_lot_rounding_truncates_toward_zero(qty, inc, expected):
    assert assets.round_lot(qty, inc) == pytest.approx(expected, abs=1e-15)


def test_lot_rounding_tolerates_float_representation():
    # 0.29 / 0.01 is 28.999999999999996 in floats; that must still be 29 lots.
    assert assets.round_lot(0.29, 0.01) == pytest.approx(0.29)
