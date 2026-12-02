"""Regression tests for Audit #10: HB FillObserver snapshot-ahead and duplicate fill protection."""

from decimal import Decimal
from types import SimpleNamespace

import pytest
from hummingbot.core.data_type.common import TradeType

from mm_core.pnl import Fill, PnLLedger
from opms.analytics.fill_observer import FillObserver


def _make_fill_event(trade_type=TradeType.BUY, price="100.0", amount="1.0", trade_id="t1", order_id="ord1"):
    fee = SimpleNamespace(fee_amount_in_token=lambda **kw: Decimal("0"))
    return SimpleNamespace(
        trading_pair="BTC-USD",
        timestamp=1000.0,
        trade_type=trade_type,
        price=Decimal(price),
        amount=Decimal(amount),
        trade_fee=fee,
        order_id=order_id,
        exchange_trade_id=trade_id,
    )


def test_fill_observer_snapshot_ahead_does_not_double_position():
    ledger = PnLLedger(venue="hyperliquid", symbol="BTC-USD")
    # Simulate Keeper._reconcile_pnl_position running BEFORE FillObserver sees the fill
    ledger.on_fill(Fill(ts=1001.0, side="buy", price=110.0, size=1.0, mid_at_fill=110.0, label="reconcile"))
    assert ledger.position == pytest.approx(1.0)

    obs = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=ledger)
    obs._on_fill_event(0, None, _make_fill_event(TradeType.BUY, "100.0", "1.0", trade_id="t1"))

    # Position must stay 1.0, NOT double to 2.0
    assert obs.position == pytest.approx(1.0)
    assert obs._ledger.position == pytest.approx(1.0)


def test_fill_observer_ignores_duplicate_exchange_trade_id():
    obs = FillObserver(venue="hyperliquid", symbol="BTC-USD")
    ev = _make_fill_event(TradeType.BUY, "100.0", "1.0", trade_id="dup-99")
    obs._on_fill_event(0, None, ev)
    obs._on_fill_event(0, None, ev)

    assert obs.position == pytest.approx(1.0)
    assert len(obs._ledger.explain(mid=100.0).fills) == 1


def test_startup_adoption_is_not_absorbed_and_funding_is_preserved():
    ledger = PnLLedger(venue="hyperliquid", symbol="BTC-USD")
    # Startup position adoption is not a pending fill to absorb.
    ledger.on_fill(Fill(ts=900.0, side="buy", price=100.0, size=1.0,
                        mid_at_fill=100.0, label="adoption"))
    ledger.on_funding(950.0, rate=0.001, mid=100.0)
    obs = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=ledger)

    obs._on_fill_event(0, None, _make_fill_event(TradeType.BUY, "100.0", "0.5", trade_id="t2"))

    assert obs.position == pytest.approx(1.5)
    assert obs._ledger._cash_totals["funding"] == pytest.approx(-0.1)
    assert len(obs._ledger.fills) == 2


def test_delayed_fill_uses_reconcile_provenance_not_clock_order_and_later_trade_is_kept():
    ledger = PnLLedger(venue="hyperliquid", symbol="BTC-USD")
    # A connector snapshot can include a trade before HB delivers its fill event.
    # The snapshot and fill timestamps come from different clocks.
    ledger.on_fill(Fill(ts=1020.0, side="buy", price=100.0, size=1.0,
                        mid_at_fill=100.0, label="reconcile"))
    ledger.on_funding(1020.0, rate=0.001, mid=100.0)
    obs = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=ledger)

    delayed = _make_fill_event(TradeType.BUY, "100.0", "1.0", trade_id="delayed-1")
    delayed.timestamp = 1021.0
    obs._on_fill_event(0, None, delayed)
    assert obs.position == pytest.approx(1.0)
    assert obs._ledger._cash_totals["funding"] == pytest.approx(-0.1)

    # The consumed reconcile cannot swallow a distinct later trade.
    obs._on_fill_event(0, None, _make_fill_event(
        TradeType.BUY, "101.0", "0.25", trade_id="new-2", order_id="ord2",
    ))
    assert obs.position == pytest.approx(1.25)


def test_keeper_marks_first_authoritative_position_as_startup_adoption():
    from perp_bot.config import PerpPairConfig
    from perp_bot.keeper import Keeper

    keeper = Keeper(object(), PerpPairConfig(coin="BTC", max_market_data_age_s=60.0))
    keeper._mid_history.append((10_000.0, 100.0))
    keeper._reconcile_pnl_position(1.0)
    obs = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=keeper._pnl)
    delayed = _make_fill_event(TradeType.BUY, "100.0", "0.5", trade_id="post-startup")
    delayed.timestamp = 1.0
    obs._on_fill_event(0, None, delayed)

    assert keeper._pnl.fills[0].label == "adoption"
    assert obs.position == pytest.approx(1.5)


def test_ambiguous_unmatched_reconcile_uses_authoritative_position_for_sizing():
    from perp_bot.config import PerpPairConfig
    from perp_bot.keeper import Keeper

    keeper = Keeper(object(), PerpPairConfig(coin="BTC", max_market_data_age_s=60.0))
    keeper._mid_history.append((1000.0, 100.0))
    observer = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=keeper._pnl)
    keeper._reconcile_observer = observer
    keeper._reconcile_pnl_position(0.0)  # startup flat baseline
    keeper._reconcile_pnl_position(1.0)  # source of the overlap cannot be joined to a trade id

    observer._on_fill_event(0, None, _make_fill_event(
        TradeType.BUY, "100.0", "0.25", trade_id="new-after-adjustment",
    ))
    assert observer.position == pytest.approx(1.0)  # PnL overlap remains provisional
    assert observer.position_for_decision(1.25) == pytest.approx(1.25)


def test_genuine_fill_long_after_untracked_change_is_not_absorbed():
    from perp_bot.config import PerpPairConfig
    from perp_bot.keeper import Keeper

    keeper = Keeper(object(), PerpPairConfig(coin="ETH", max_market_data_age_s=60.0))
    observer = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=keeper._pnl)
    keeper._reconcile_observer = observer

    # Startup flat adoption
    observer.update_mid(100.0, ts=1000.0)
    keeper._mid_history.append((1000.0, 100.0))
    keeper._reconcile_pnl_position(0.0)

    # Untracked +0.25 position change on venue
    observer.update_mid(100.0, ts=1060.0)
    keeper._mid_history.append((1060.0, 100.0))
    keeper._reconcile_pnl_position(0.25)

    # Hours later, genuine +0.25 buy fill arrives (well past poll + fill-lag window)
    observer.update_mid(100.0, ts=5000.0)
    keeper._mid_history.append((5000.0, 100.0))
    observer._on_fill_event(0, None, _make_fill_event(
        TradeType.BUY, "101.0", "0.25", trade_id="genuine-much-later",
    ))

    assert observer.position == pytest.approx(0.5)
    assert observer.position_for_decision(0.5) == pytest.approx(0.5)


def test_fully_absorbed_reconcile_stays_provisional_until_venue_confirms_ledger_position():
    from perp_bot.config import PerpPairConfig
    from perp_bot.keeper import Keeper

    keeper = Keeper(object(), PerpPairConfig(coin="ETH", max_market_data_age_s=60.0))
    observer = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=keeper._pnl)
    keeper._reconcile_observer = observer

    observer.update_mid(100.0, ts=1000.0)
    keeper._mid_history.append((1000.0, 100.0))
    keeper._reconcile_pnl_position(0.0)

    # Untracked +0.25 reconcile, then immediate same-sized genuine buy absorbs all of it
    observer.update_mid(100.0, ts=1005.0)
    keeper._mid_history.append((1005.0, 100.0))
    keeper._reconcile_pnl_position(0.25)
    observer._on_fill_event(0, None, _make_fill_event(
        TradeType.BUY, "101.0", "0.25", trade_id="absorbed-same-size",
    ))

    # Even with no remaining reconcile watermark and a fresh last_fill_ts, decision sizing
    # uses venue position while absorption remains provisional.
    assert observer.position == pytest.approx(0.25)
    assert observer.position_for_decision(0.5) == pytest.approx(0.5)

    # A changed venue position confirms forward progress and restores normal sizing.
    keeper._reconcile_pnl_position(0.5)
    assert observer.position == pytest.approx(0.5)
    assert observer.position_for_decision(0.5) == pytest.approx(0.5)

    # Subsequent local fill before next venue poll is trusted directly.
    observer._on_fill_event(0, None, _make_fill_event(
        TradeType.BUY, "101.0", "0.1", trade_id="post-confirm-fill",
    ))
    assert observer.position_for_decision(0.5) == pytest.approx(0.6)


def test_absorbed_fill_survives_equal_stale_reads_for_15_second_lag_and_recovers():
    import opms.analytics.fill_observer as observer_module
    import perp_bot.keeper as keeper_module
    from perp_bot.config import PerpPairConfig
    from perp_bot.keeper import Keeper

    class Clock:
        now = 1_000.0

        def time(self):
            return self.now

        def monotonic(self):
            return self.now

    clock = Clock()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(observer_module, "time", clock)
    monkeypatch.setattr(keeper_module, "time", clock)
    try:
        keeper = Keeper(object(), PerpPairConfig(coin="ETH", max_market_data_age_s=60.0))
        observer = FillObserver(venue="hyperliquid", symbol="BTC-USD", ledger=keeper._pnl)
        keeper._reconcile_observer = observer
        observer.update_mid(100.0, ts=clock.now)
        keeper._mid_history.append((clock.now, 100.0))
        keeper._reconcile_pnl_position(0.0)

        # An external +0.25 change is reconciled, then a real +0.25 fill is
        # absorbed. The account cache keeps returning its pre-fill value for 15 s.
        clock.now = 1_010.0
        observer.update_mid(100.0, ts=clock.now)
        keeper._mid_history.append((clock.now, 100.0))
        keeper._reconcile_pnl_position(0.25)
        clock.now = 1_020.0
        observer._on_fill_event(0, None, _make_fill_event(
            TradeType.BUY, "100.0", "0.25", trade_id="lagged-1",
        ))
        assert observer._provisional_after_absorb
        true_position = 0.50
        for seconds in range(0, 15, 5):
            clock.now = 1_020.0 + seconds
            assert observer.position_for_decision(0.25) == pytest.approx(0.25)
            assert observer.position_is_provisional

        # Repeated fills must extend uncertainty while the cache is stale.
        clock.now = 1_040.0
        observer._on_fill_event(0, None, _make_fill_event(
            TradeType.BUY, "100.0", "0.10", trade_id="lagged-2",
        ))
        true_position += 0.10
        for seconds in range(0, 15, 5):
            clock.now = 1_040.0 + seconds
            observer.position_for_decision(0.25)
            assert observer.position_is_provisional

        # A forward venue observation restores usable, accurate sizing.
        clock.now = 1_055.0
        observer.update_mid(100.0, ts=clock.now)
        keeper._mid_history.append((clock.now, 100.0))
        keeper._reconcile_pnl_position(true_position)
        assert observer.position_for_decision(true_position) == pytest.approx(true_position)
        assert not observer.position_is_provisional

        # Ordinary fills after recovery are handled directly.
        clock.now = 1_056.0
        observer._on_fill_event(0, None, _make_fill_event(
            TradeType.BUY, "100.0", "0.05", trade_id="after-recovery",
        ))
        assert observer.position_for_decision(true_position) == pytest.approx(true_position + 0.05)
    finally:
        monkeypatch.undo()
