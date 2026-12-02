"""
FillObserver — subscribes to HB fill events and feeds mm_core analytics.

Registers ``SourceInfoEventForwarder`` listeners on a Hummingbot connector
for ``MarketEvent.OrderFilled``.  On each fill it:

  1. Records the fill in ``mm_core.pnl.PnLLedger`` (WAC position, spread
     capture, realized PnL).
  2. Feeds ``mm_core.markout.MarkoutTracker`` (adverse-selection diagnostic
     at configurable horizons).
  3. Accumulates per-fill slippage vs the mid at the moment of the fill.

Call ``update_mid(mid)`` from the controller's ``update_processed_data``
loop (every tick) so that MarkoutTracker can resolve pending horizons.

Lifecycle::

    observer = FillObserver(venue="hyperliquid_perpetual", symbol="SOL-PERP")
    observer.register(connector)   # call once after connector is ready
    # ... trading ...
    report = observer.explain(mid=current_mid)
    observer.unregister(connector) # on shutdown

The observer is HB-aware only for event registration; the analytics objects
(PnLLedger, MarkoutTracker) are pure mm_core and import no hummingbot code.
"""

import logging
import time
from collections import deque
from typing import Optional

from hummingbot.core.event.event_forwarder import SourceInfoEventForwarder
from hummingbot.core.event.events import MarketEvent, OrderFilledEvent
from hummingbot.core.data_type.common import TradeType

from mm_core.pnl import Fill, PnLLedger
from mm_core.markout import MarkoutTracker

logger = logging.getLogger(__name__)

# Venue poll interval (~15 s) + HB fill-lag bound (30 s): reconciles older than this cannot
# represent an in-flight fill still lagging behind a position snapshot.
RECONCILE_WATERMARK_TTL_S = 45.0


class FillObserver:
    """
    Cross-cutting fill analytics attached to a single (venue, symbol) book.

    Designed to be created by the controller and shared between the
    PerpMMController and any active executors — a single source of truth for
    execution quality metrics on one trading pair.
    """

    MID_BUFFER_MAXLEN = 4096

    def __init__(
        self,
        venue: str,
        symbol: str,
        markout_horizons: tuple[float, ...] = (10.0, 30.0, 60.0),
        ledger: PnLLedger | None = None,
        markout: MarkoutTracker | None = None,
    ):
        self.venue = venue
        self.symbol = symbol

        self._ledger = ledger if ledger is not None else PnLLedger(venue=venue, symbol=symbol)
        self._markout = markout if markout is not None else MarkoutTracker(horizons=markout_horizons)

        # Slippage tracking: fill_price vs mid_at_fill (bps, signed)
        self._slippage_bps: list[float] = []
        self._last_mid: Optional[float] = None
        self._last_mid_ts: Optional[float] = None
        self._mid_buffer: deque[tuple[float, float]] = deque(maxlen=self.MID_BUFFER_MAXLEN)
        self.last_fill_ts: Optional[float] = None
        self._seen_trade_ids: set[str] = set()
        self._fill_receipt_sequence = 0
        self._provisional_after_absorb = False
        self._provisional_after_absorb_since: float | None = None
        self._provisional_position_at_absorb: float | None = None
        now_mono = time.monotonic()
        now_wall = time.time()
        self._reconcile_watermarks: dict[int, tuple[int, float, float, Optional[float]]] = {
            id(fill): (0, now_mono, now_wall, None)
            for fill in self._ledger.fills if fill.label == "reconcile"
        }

        # HB event forwarder — registered against the connector
        self._fill_forwarder = SourceInfoEventForwarder(self._on_fill_event)
        self._connector = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def register(self, connector) -> None:
        """Subscribe to fill events on the given HB connector."""
        if self._connector is not None:
            self.unregister(self._connector)
        self._connector = connector
        connector.add_listener(MarketEvent.OrderFilled, self._fill_forwarder)
        logger.info(
            "FillObserver registered on %s for %s/%s",
            connector.name if hasattr(connector, "name") else repr(connector),
            self.venue,
            self.symbol,
        )

    def unregister(self, connector) -> None:
        """Remove fill event listener from the connector."""
        try:
            connector.remove_listener(MarketEvent.OrderFilled, self._fill_forwarder)
        except Exception as e:
            logger.debug("FillObserver.unregister: %s", e)
        if self._connector is connector:
            self._connector = None

    # ------------------------------------------------------------------
    # Mid-price feed (called each controller tick)
    # ------------------------------------------------------------------

    def update_mid(self, mid: float, ts: Optional[float] = None) -> None:
        """
        Advance the MarkoutTracker with a fresh mid price.

        Call from the controller's ``update_processed_data`` loop so that
        pending markout horizons resolve correctly.
        """
        if ts is None:
            ts = time.time()
        self._last_mid = mid
        self._last_mid_ts = ts
        self._mid_buffer.append((ts, mid))
        self._markout.on_mid(ts, mid)

    def _mid_at(self, ts: float) -> Optional[float]:
        """Most recent observed mid at or before the fill's event time."""
        for mid_ts, mid in reversed(self._mid_buffer):
            if mid_ts <= ts:
                return mid
        return self._last_mid  # fill older than the buffer; keep it, disclose staleness

    # ------------------------------------------------------------------
    # HB event callback
    # ------------------------------------------------------------------

    def note_position_reconcile(self, fill: Fill, *, startup: bool) -> None:
        """Track runtime reconciles by receipt order and receipt age; startup adoption is permanent."""
        if not startup:
            self._reconcile_watermarks[id(fill)] = (
                self._fill_receipt_sequence,
                time.monotonic(),
                time.time(),
                self._last_mid_ts,
            )

    def _prune_expired_watermarks(self) -> None:
        if not self._reconcile_watermarks:
            return
        now_mono = time.monotonic()
        now_wall = time.time()
        mid_ts_now = self._last_mid_ts
        self._reconcile_watermarks = {
            fid: wm for fid, wm in self._reconcile_watermarks.items()
            if (now_mono - wm[1]) <= RECONCILE_WATERMARK_TTL_S
            and (now_wall - wm[2]) <= RECONCILE_WATERMARK_TTL_S
            and (wm[3] is None or mid_ts_now is None or (mid_ts_now - wm[3]) <= RECONCILE_WATERMARK_TTL_S)
        }

    def _absorb_snapshot_reconcile(self, fill: Fill) -> None:
        """Absorb same-side runtime reconciles newer than the last observed fill."""
        self._prune_expired_watermarks()
        existing = list(getattr(self._ledger, "fills", ()))
        has_matching_reconcile = any(
            f.label == "reconcile" and id(f) in self._reconcile_watermarks
            and self._reconcile_watermarks[id(f)][0] < self._fill_receipt_sequence
            and f.side == fill.side
            for f in existing
        )
        if not has_matching_reconcile:
            self._ledger.on_fill(fill)
            return

        remaining_to_absorb = fill.size
        absorbed_any = False
        rebuilt_fills: list[Fill] = []
        remaining_watermarks: dict[int, tuple[int, float, float, Optional[float]]] = {}
        for f in existing:
            watermark = self._reconcile_watermarks.get(id(f))
            if (f.label == "reconcile" and watermark is not None
                    and watermark[0] < self._fill_receipt_sequence and f.side == fill.side
                    and remaining_to_absorb > 1e-12):
                absorbed_any = True
                if f.size <= remaining_to_absorb + 1e-12:
                    remaining_to_absorb = max(0.0, remaining_to_absorb - f.size)
                    continue
                remainder = Fill(
                    ts=f.ts, side=f.side, price=f.price,
                    size=f.size - remaining_to_absorb,
                    fee=f.fee, mid_at_fill=f.mid_at_fill, label=f.label,
                )
                rebuilt_fills.append(remainder)
                remaining_watermarks[id(remainder)] = watermark
                remaining_to_absorb = 0.0
            else:
                rebuilt_fills.append(f)
                if watermark is not None:
                    remaining_watermarks[id(f)] = watermark
        rebuilt_fills.append(fill)

        fresh = PnLLedger(venue=self._ledger.venue, symbol=self._ledger.symbol)
        for f in rebuilt_fills:
            fresh.on_fill(f)
        # Rebuild WAC after removing the synthetic fill, but retain funding and
        # other cash events that cannot be reconstructed from fills.
        cash_flows = [flow for flow in self._ledger.cash_flows if flow.channel != "fee"]
        cash_totals = {key: value for key, value in self._ledger._cash_totals.items()
                       if key != "fee"}
        fee_total = fresh._cash_totals.get("fee", 0.0)
        fresh.cash_flows = cash_flows + [flow for flow in fresh.cash_flows if flow.channel == "fee"]
        fresh._cash_totals = cash_totals
        if fee_total:
            fresh._cash_totals["fee"] = fee_total
        fresh._last_ts = self._ledger._last_ts
        fresh._last_mid = self._ledger._last_mid
        if self._last_mid is not None:
            fresh.mark(fill.ts, self._last_mid)
        self._ledger.__dict__.update(fresh.__dict__)
        self._reconcile_watermarks = remaining_watermarks
        if absorbed_any:
            self._provisional_after_absorb = True
            self._provisional_after_absorb_since = time.monotonic()
            self._provisional_position_at_absorb = self.position

    @staticmethod
    def _fee_in_quote_token(event: OrderFilledEvent) -> float:
        """Sum percent and all flat fees in quote terms; never lose a fill."""
        try:
            return float(event.trade_fee.fee_amount_in_token(
                trading_pair=event.trading_pair, price=event.price,
                order_amount=event.amount,
                token=event.trading_pair.split("-")[1],
            ))
        except Exception as exc:
            # A missing rate oracle must not silently erase real fill economics.
            logger.warning(
                "FillObserver: fee conversion failed for %s order %s (%s); "
                "recording fill with fee=0",
                event.trading_pair,
                event.order_id,
                exc,
            )
            return 0.0

    def _on_fill_event(
        self,
        event_tag: int,
        market,
        event: OrderFilledEvent,
    ) -> None:
        """Process one HB OrderFilledEvent synchronously."""
        # Filter to our symbol (connector may carry multiple trading pairs).
        if event.trading_pair != self.symbol:
            return

        trade_id = getattr(event, "exchange_trade_id", None)
        if trade_id is not None and str(trade_id) != "":
            key = str(trade_id)
            if key in self._seen_trade_ids:
                logger.debug("FillObserver: ignoring duplicate exchange_trade_id=%s", key)
                return
            self._seen_trade_ids.add(key)

        self._fill_receipt_sequence += 1
        was_provisional = self._provisional_after_absorb
        ts = float(event.timestamp)
        self.last_fill_ts = time.time()  # receipt time drives position reconciliation
        side = "buy" if event.trade_type == TradeType.BUY else "sell"
        price = float(event.price)
        size = float(event.amount)
        fee = self._fee_in_quote_token(event)

        # Mid at fill — the mid in force at the event's own timestamp.
        mid_at_fill = self._mid_at(ts)

        fill = Fill(
            ts=ts,
            side=side,
            price=price,
            size=size,
            fee=fee,
            mid_at_fill=mid_at_fill,
            label=f"order_{event.order_id[:8]}" if event.order_id else "",
        )
        try:
            self._absorb_snapshot_reconcile(fill)
        except ValueError:
            # The venue position is re-read every cycle, so dropping is safe; raising would
            # propagate into Hummingbot's event dispatcher.
            logger.error("FillObserver: dropping malformed fill %r", fill)
            return
        if was_provisional and self._provisional_after_absorb:
            self._provisional_after_absorb_since = time.monotonic()
        self._markout.on_fill(ts, side, price, size)

        # Slippage: (fill_price - mid_at_fill) × direction / mid, in bps.
        if mid_at_fill and mid_at_fill > 0:
            sign = 1.0 if side == "buy" else -1.0
            # A buy fill above mid is positive slippage (adverse for buyer).
            slippage_bps = sign * (price - mid_at_fill) / mid_at_fill * 1e4
            self._slippage_bps.append(slippage_bps)

        logger.debug(
            "FillObserver: %s fill %s @ %s (fee=%s, mid=%s)",
            side.upper(),
            size,
            price,
            fee,
            mid_at_fill,
        )

    # ------------------------------------------------------------------
    # Analytics surface
    # ------------------------------------------------------------------

    def explain(self, mid: Optional[float] = None) -> dict:
        """
        Return a full PnL breakdown identical to what the OPMS PnL endpoint
        served.  Accepts an optional current mid override (useful when called
        outside the controller's tick loop).
        """
        if mid is None:
            mid = self._last_mid or 0.0
        breakdown = self._ledger.explain(mid=mid)
        return breakdown.to_dict()

    def markout_stats(self) -> dict:
        """
        Per-horizon average markout in bps.

        Negative markout means your fills are, on average, toxic at that
        horizon — widen spreads or reduce quoting.
        """
        return self._markout.stats()

    def slippage_stats(self) -> dict:
        """
        Summary of fill slippage vs mid (in bps, signed).

        Positive = adverse (buy above mid / sell below mid).
        """
        if not self._slippage_bps:
            return {"n": 0, "mean_bps": None, "max_bps": None}
        n = len(self._slippage_bps)
        return {
            "n": n,
            "mean_bps": sum(self._slippage_bps) / n,
            "max_bps": max(self._slippage_bps),
        }

    @property
    def position(self) -> float:
        return self._ledger.position

    @property
    def has_pending_reconcile(self) -> bool:
        self._prune_expired_watermarks()
        return bool(self._reconcile_watermarks)

    @property
    def position_is_provisional(self) -> bool:
        """Whether venue/ledger position provenance is too weak to open quotes."""
        return self.has_pending_reconcile or self._provisional_after_absorb

    def position_for_decision(self, venue_position: float) -> float:
        """Use venue position while overlap is unresolved, but retain quote uncertainty.

        Equal values do not prove that the account cache has advanced past an
        absorbed fill. Without a venue snapshot sequence/timestamp, require a
        full poll-plus-lag window after the last fill before accepting equality.
        A changed venue position is forward evidence and restores normal sizing.
        """
        if self.has_pending_reconcile or self._provisional_after_absorb:
            if abs(self.position - venue_position) > 1e-12:
                return venue_position
            if self._provisional_after_absorb:
                forward_change = (
                    self._provisional_position_at_absorb is not None
                    and abs(venue_position - self._provisional_position_at_absorb) > 1e-12
                )
                elapsed = (time.monotonic() - self._provisional_after_absorb_since
                           if self._provisional_after_absorb_since is not None else 0.0)
                if forward_change or elapsed >= RECONCILE_WATERMARK_TTL_S:
                    self._provisional_after_absorb = False
                    self._provisional_after_absorb_since = None
                    self._provisional_position_at_absorb = None
                    self._reconcile_watermarks.clear()
                else:
                    return venue_position
        if self.last_fill_ts is None or time.time() - self.last_fill_ts > 30.0:
            return venue_position
        return self.position

    @property
    def realized_pnl(self) -> float:
        return self._ledger.realized_pnl

    @property
    def n_fills(self) -> int:
        return len(self._ledger.fills)


__all__ = ["FillObserver"]
