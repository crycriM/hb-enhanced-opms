"""Connected cycle: update_processed_data -> determine_executor_actions with a
reconcile that first appears inside that same cycle's keeper tick."""

import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from mm_core.inventory import Caps
from perp_bot.config import PerpPairConfig
from perp_bot.keeper import Keeper

import opms.controllers.generic.perp_mm_controller as pmc
from opms.analytics.fill_observer import FillObserver
from opms.controllers.generic.perp_mm_bridge import InProcessClient


def _controller(venue, active):
    c = object.__new__(pmc.PerpMMController)
    c.config = SimpleNamespace(
        id="t", connector_name="hyperliquid_perpetual", trading_pair="ETH-USD", coin="ETH",
        account_id="a", collateral_asset="USD", shadow_mode=False, margin_cache_ttl=1e18,
        max_market_data_age_s=None,
    )
    connector = SimpleNamespace(
        get_all_balances=lambda: {"USD": Decimal("1000")},
        _opms_margin_cache=(500.0, time.time()), _opms_margin_retry_at=0.0,
    )
    rules = SimpleNamespace(min_notional_size=Decimal("0"), min_base_amount_increment=Decimal("0.01"))
    c.market_data_provider = SimpleNamespace(
        time=time.time, get_funding_info=lambda *a: None,
        get_trading_rules=lambda *a: rules, get_connector=lambda *a: connector,
    )
    c.executors_info = []
    c._settled_executor_ids = set()
    c._portfolio_stop = None
    c._current_base_position = lambda: Decimal(venue[0])
    c._current_equity = lambda: venue[1]
    c.get_current_price = lambda *a: Decimal("100")
    c.get_active_executors = lambda **kw: list(active)
    c._client = InProcessClient()
    c.keeper = Keeper(c._client, PerpPairConfig(
        coin="ETH", quote_size=0.1, max_market_data_age_s=60.0,
        caps=Caps(max_position=0.55, critical_position=2.0),
    ))
    c._client.on_snapshot(c.keeper._on_snapshot)
    c._fill_observer = FillObserver(
        venue="hyperliquid_perpetual", symbol="ETH-USD", ledger=c.keeper._pnl)
    c.keeper._reconcile_observer = c._fill_observer
    return c


@pytest.mark.parametrize("equity", [Decimal("1000"), None])
async def test_quotes_stop_in_the_cycle_that_first_reconciles(monkeypatch, equity):
    monkeypatch.setattr(pmc, "StopExecutorAction", lambda **kw: SimpleNamespace(**kw))
    quote = SimpleNamespace(id="q1", config=SimpleNamespace(
        type="order_executor", execution_strategy="LIMIT_MAKER"))
    venue = ["0", Decimal("1000")]
    c = _controller(venue, [quote])

    await c.update_processed_data()
    assert c._quote_suspension_reason is None  # ordinary quoting is not gated
    assert c._client.last_intent.quote is not None

    venue[:] = ["0.25", equity]  # untracked change, first seen this cycle
    await c.update_processed_data()

    assert c._fill_observer.position_is_provisional
    assert c._quote_suspension_reason == "position_reconcile_provisional"
    assert [a.executor_id for a in c.determine_executor_actions()] == ["q1"]
