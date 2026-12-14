from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "deploy/hummingbot/conf/controllers"


def _config(account: str, coin: str) -> dict:
    path = CONFIG_DIR / f"perp_mm_{account}_{coin.lower()}_soak.yml"
    return yaml.safe_load(path.read_text())


def test_single_account_flat_soak_profile_fits_margin_and_min_notional():
    conservative_high = {"ETH": 3_000.0, "SOL": 150.0}
    conservative_low = {"ETH": 1_000.0, "SOL": 40.0}
    expected = {
        "ETH": (0.0, 0.015, 0.1, 0.15),
        "SOL": (0.0, 0.3, 1.5, 3.0),
    }

    critical_notional = 0.0
    for coin, (target, quote_size, soft_cap, hard_cap) in expected.items():
        cfg = _config("e2_mm1", coin)
        assert (
            cfg["target_inventory"],
            cfg.get("quote_size"),
            cfg["max_position"],
            cfg["critical_position"],
        ) == (target, quote_size, soft_cap, hard_cap)
        assert cfg["account_id"] == "e2_mm1"
        assert cfg["leverage"] == 6
        assert cfg["shadow_mode"] is False
        # Quote notional stays above Hyperliquid's $10 minimum even under drawdown prices
        assert quote_size * conservative_low[coin] >= 10.0
        assert hard_cap > soft_cap >= quote_size
        critical_notional += hard_cap * conservative_high[coin]

    initial_margin_ratio = critical_notional / 6 / 300
    assert initial_margin_ratio <= 0.75


def test_single_soak_runner_defaults_flat_and_portable():
    runner = (ROOT / "deploy/run_single_live_soak.sh").read_text()
    assert 'SOAK_FLAT_TARGETS="${SOAK_FLAT_TARGETS:-1}"' in runner
    assert 'MIN_COLLATERAL="${MIN_COLLATERAL:-300}"' in runner
    assert "single-account diagnostic; cross-account USDC-flat stop is unavailable" not in runner
    assert "decision_log_path" in runner
    assert "$REPO/hummingbot" in runner


def test_dual_ena_override_profile_has_equal_opposite_targets():
    configs = {
        account: _config(account, "ENA")
        for account in ("e2_mm1", "e3_sub1")
    }

    assert configs["e2_mm1"]["target_inventory"] == 50.0
    assert configs["e3_sub1"]["target_inventory"] == -50.0
    for account, cfg in configs.items():
        assert cfg["trading_pair"] == "ENA-USD"
        assert cfg["account_id"] == account
        assert cfg["quote_size"] == 50.0
        assert cfg["price_tick"] == 0.00001
        assert cfg["max_position"] == 250.0
        assert cfg["critical_position"] == 500.0
        assert cfg["gamma"] == 5.0
        assert cfg["kappa"] == 20_000.0
        assert cfg["leverage"] == 3
        assert cfg["regime_stop"] is False
        assert cfg["toxic_markout_bps"] == -1.0
        assert cfg["update_interval"] == 5.0
        assert cfg["quote_refresh_interval"] == 10.0
