"""The one module that speaks Hummingbot for the perp keeper.

PerpMMController drives an unmodified perp_bot.keeper.Keeper each control
cycle via the InProcessClient bridge (perp_mm_bridge.py) and translates its
ExecIntent into HB executor actions. All quoting/risk logic lives in
mm_core + Keeper — nothing is re-implemented here.
"""

import asyncio
import logging
import math
import os
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import List, Union

from pydantic import Field

from hummingbot.core.data_type.common import PositionAction, PriceType, TradeType
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase, ControllerConfigBase
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, ExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo

from mm_core.contracts import ExecIntent
from mm_core.inventory import Caps
from mm_core.regime import GateConfig
from mm_core.risk_policy import Decision, RiskConfig
from mm_core.quote_refresh import quote_refresh_reason

from perp_bot.config import PerpPairConfig
from perp_bot.keeper import Keeper
from perp_bot.margin_health import fail_closed_margin_available
from perp_bot.opms_client import Position

from opms.analytics.fill_observer import FillObserver
from opms.connectors import hl_bbo
from opms.executors.buffered_maker_executor import (
    BufferedMakerExecutor,
    BufferedMakerExecutorConfig,
)
from opms.executors.passive_aggressive_executor import PassiveAggressiveExecutor, PassiveAggressiveExecutorConfig
from opms.resilience import QuoteLivenessWatchdog, VenueCircuitBreaker

from .perp_mm_bridge import (
    ExecutionRequest,
    InProcessClient,
    intent_is_quoting,
    should_suspend_quotes,
    intent_to_execution_request,
    intent_to_order_specs,
)
from .portfolio_stop import PortfolioStopBook

logger = logging.getLogger(__name__)

hl_bbo.apply()  # HL l2Book alone is ~5.5 s stale; see opms.connectors.hl_bbo

# HB's ExecutorOrchestrator only knows its built-in executors. Register the
# passive-aggressive executor so a CreateExecutorAction carrying our config
# type maps to a real executor instead of raising "Unsupported executor config
# type" when the controller routes a de-risk/emergency intent.
ExecutorOrchestrator._executor_mapping.setdefault(
    "passive_aggressive_executor", PassiveAggressiveExecutor
)
ExecutorOrchestrator._executor_mapping.setdefault(
    "buffered_maker_executor", BufferedMakerExecutor
)
# Creating it is only half: ExecutorInfo.config is a pydantic discriminated
# union over HB's built-in configs, so `executor.executor_info` raises for a
# running PA — which breaks controller executor reports, get_active_executors,
# and MarketsRecorder.store_or_update_executor. Found live on mainnet.
_info_config = ExecutorInfo.model_fields["config"]
for config_type in (PassiveAggressiveExecutorConfig, BufferedMakerExecutorConfig):
    if config_type not in getattr(_info_config.annotation, "__args__", ()):
        _info_config.annotation = Union[_info_config.annotation, config_type]
if any(
    config_type in getattr(_info_config.annotation, "__args__", ())
    for config_type in (PassiveAggressiveExecutorConfig, BufferedMakerExecutorConfig)
):
    ExecutorInfo.model_rebuild(force=True)


def _config_notional(config) -> Decimal | None:
    """The size a running executor is working, across the executor config types
    the de-risk path can create (PA base, TWAP quote, plain order amount)."""
    for attr in ("total_amount_base", "total_amount_quote", "amount"):
        value = getattr(config, attr, None)
        if value is not None:
            return Decimal(str(value))
    return None


def _execution_signature(config) -> tuple:
    # Amount is part of the key (review #4): a *growing* de-risk need on an
    # already-running executor must be topped up (replace), not silently
    # dropped. A steady request keeps the same signature, so the child clock is
    # still preserved for the in-flight case.
    return (config.type, config.side,
            getattr(config, "child_order_time_limit", None), _config_notional(config))


class PerpMMControllerConfig(ControllerConfigBase):
    controller_type: str = "generic"
    connector_name: str = Field(json_schema_extra={"prompt": "Perpetual connector name: ", "prompt_on_new": True})
    trading_pair: str = Field(json_schema_extra={"prompt": "Trading pair (e.g. BTC-USD): ", "prompt_on_new": True})
    # perp_bot/OPMS venue key (perp_bot.venue_capabilities), a different
    # namespace from HB's connector_name — e.g. connector_name may be
    # "hyperliquid_perpetual_testnet" while venue is "hyperliquid".
    venue: str = Field(json_schema_extra={"prompt": "perp_bot venue key (e.g. hyperliquid): ", "prompt_on_new": True})
    account_id: str = "default"
    gamma: float = 0.5
    kappa: float = 0.3
    pricing_model: str = "legacy"
    arrival_rate_per_s: float | None = Field(default=None, gt=0)
    sigma_bps_sqrt_s: float | None = Field(default=None, gt=0)
    fixed_half_spread_bps: float = Field(default=10.0, gt=0)
    maker_fee_bps: float = 1.5
    min_edge_bps: float = Field(default=0.0, ge=0)
    quote_reprice_bps: float = Field(default=2.0, gt=0)
    max_market_data_age_s: float | None = Field(default=15.0, gt=0)
    widen_factor: float = 2.0
    max_position: float = 10.0
    critical_position: float = 20.0
    quote_size: float | None = Field(default=None, gt=0.0)
    price_tick: float | None = Field(default=None, gt=0.0)
    # Persistent inventory tilt for a cross-hedged basket leg.  Risk limits
    # are evaluated relative to this target by perp_bot/mm_core.
    target_inventory: float = 0.0
    leverage: int = 1
    regime_stop: bool = True
    toxic_markout_bps: float | None = -1.0
    # The quote/collateral asset label the connector reports balances under.
    # Hummingbot's Hyperliquid connector uses "USD" (CONSTANTS.CURRENCY), not
    # "USDC" — _current_equity also falls back across common labels.
    collateral_asset: str = "USD"
    decision_log_path: str | None = None
    # Decide and log every cycle but emit no executor actions (keeper
    # shadow_mode: intents are recorded with intent_sent=False).
    shadow_mode: bool = False
    # Control-cycle cadence. HB's add_controller() never passes one, so without
    # this every controller runs at ControllerBase's 1 s default — and quotes
    # are cancel/replaced every cycle.
    update_interval: float = 5.0
    # Margin-health stop thresholds (see mm_core.risk_policy.RiskConfig):
    # ratio of available-after-maintenance to equity. Only used when the
    # connector can supply the margin figure.
    margin_health_soft: float = 0.20
    margin_health_hard: float = 0.10
    # The spot-clearinghouse margin read is a separate REST call from the
    # connector's own balance polling; cache a successful reading for this many
    # seconds so a fast control cadence does not double the account's /info load
    # and invite the rate limits the stop is meant to survive (review #2).
    margin_cache_ttl: float = 10.0
    # A quote stop first rests one reduce-only child, then crosses for whatever
    # remains. This bounds the time a maker fill can remain unquoted.
    quote_stop_time_limit: float = 15.0
    # Expected quote sides must acquire actual venue order ids within this
    # window. A miss opens a cooldown circuit and flattens residual inventory.
    quote_liveness_timeout: float = 15.0
    quote_recovery_cooldown: float = 30.0
    # Keep a confirmed live maker pair for this long before a two-phase
    # cancel-then-create refresh. Never overlap old and new target-sized quotes.
    quote_refresh_interval: float = 20.0
    # Leave a small cushion beyond the observed touch. LIMIT_MAKER clamps at
    # the touch, but a fast move between the local snapshot and HL's matching
    # engine otherwise causes repeated ALO rejections at one stale price.
    quote_post_only_buffer_bps: float = Field(default=8.0, ge=0.0)
    # Explicit deadlines and rate-limit-aware backoff for controller-owned HL
    # requests (margin state and post-fill position reconciliation).
    venue_request_timeout: float = 5.0
    venue_failure_threshold: int = 3
    venue_backoff_initial: float = 2.0
    venue_backoff_max: float = 60.0
    control_cycle_timeout: float = 15.0
    # On a hedge-mode venue topology allows sibling controllers to share a
    # (coin, account); set this to "long"/"short" so _current_base_position
    # reports only this controller's leg and not a sibling's opposite exposure.
    # Leave unset for net-mode venues (single controller per market/account).
    position_side: str | None = None

    @property
    def coin(self) -> str:
        return self.trading_pair.split("-")[0]

    def update_markets(self, markets):
        return markets.add_or_update(self.connector_name, self.trading_pair)


class PerpMMController(ControllerBase):
    def __init__(self, config: PerpMMControllerConfig, *args, **kwargs):
        if len(args) < 3:  # (market_data_provider, actions_queue, update_interval)
            kwargs.setdefault("update_interval", config.update_interval)
        super().__init__(config, *args, **kwargs)
        self.config = config
        pair_config = PerpPairConfig(
            coin=config.coin,
            gamma=config.gamma,
            kappa=config.kappa,
            pricing_model=config.pricing_model,
            arrival_rate_per_s=config.arrival_rate_per_s,
            sigma_bps_sqrt_s=config.sigma_bps_sqrt_s,
            fixed_half_spread_bps=config.fixed_half_spread_bps,
            maker_fee_bps=config.maker_fee_bps,
            min_edge_bps=config.min_edge_bps,
            widen_factor=config.widen_factor,
            exchange=config.venue,
            account_id=config.account_id,
            target_inventory=config.target_inventory,
            leverage=config.leverage,
            quote_size=config.quote_size,
            price_tick=config.price_tick,
            max_market_data_age_s=config.max_market_data_age_s,
            caps=Caps(max_position=config.max_position, critical_position=config.critical_position),
            risk=RiskConfig(
                margin_health_soft=config.margin_health_soft,
                margin_health_hard=config.margin_health_hard,
                gate=GateConfig(regime_stop=config.regime_stop),
                toxic_markout_bps=config.toxic_markout_bps,
            ),
        )
        self._client = InProcessClient()
        if config.decision_log_path:
            os.makedirs(os.path.dirname(os.path.abspath(config.decision_log_path)), exist_ok=True)
        self.keeper = Keeper(self._client, pair_config, decision_log_path=config.decision_log_path,
                             shadow_mode=config.shadow_mode)
        self._client.on_snapshot(self.keeper._on_snapshot)
        self._client.on_fill(self.keeper._on_fill)
        self._client.on_error(self.keeper._on_error)
        self._fill_observer = FillObserver(
            venue=config.connector_name,
            symbol=config.trading_pair,
            ledger=self.keeper._pnl,
            markout=self.keeper._markout,
        )
        self.keeper._reconcile_observer = self._fill_observer
        self._settled_executor_ids: set[str] = set()
        self._margin_cache: tuple[float, float] | None = None
        self._venue_circuit = VenueCircuitBreaker(
            failure_threshold=config.venue_failure_threshold,
            base_backoff_s=config.venue_backoff_initial,
            max_backoff_s=config.venue_backoff_max,
        )
        self._quote_liveness = QuoteLivenessWatchdog(
            timeout_s=config.quote_liveness_timeout,
            recovery_cooldown_s=config.quote_recovery_cooldown,
        )
        self._quote_refresh_pending = False
        self._market_data_unready = False
        db_path = os.environ.get("OPMS_PORTFOLIO_STOP_DB")
        members_raw = os.environ.get("OPMS_PORTFOLIO_MEMBERS")
        if bool(db_path) != bool(members_raw):
            raise ValueError("set both OPMS_PORTFOLIO_STOP_DB and OPMS_PORTFOLIO_MEMBERS")
        self._portfolio_stop = None
        if db_path:
            members = {tuple(member.split(":", 1)) for member in members_raw.split(",")}
            self._portfolio_stop = PortfolioStopBook(db_path, members)
            if (config.account_id, config.coin) not in members:
                raise ValueError("this controller is not in OPMS_PORTFOLIO_MEMBERS")
            self.keeper.intent_transform = self._portfolio_transform

    def _ensure_resilience_state(self) -> None:
        """Initialise safety state for normal and object.__new__ test paths."""
        if not hasattr(self, "_venue_circuit"):
            self._venue_circuit = VenueCircuitBreaker(
                failure_threshold=getattr(self.config, "venue_failure_threshold", 3),
                base_backoff_s=getattr(self.config, "venue_backoff_initial", 2.0),
                max_backoff_s=getattr(self.config, "venue_backoff_max", 60.0),
            )
        if not hasattr(self, "_quote_liveness"):
            self._quote_liveness = QuoteLivenessWatchdog(
                timeout_s=getattr(self.config, "quote_liveness_timeout", 15.0),
                recovery_cooldown_s=getattr(self.config, "quote_recovery_cooldown", 30.0),
            )
        if not hasattr(self, "_quote_refresh_pending"):
            self._quote_refresh_pending = False
        if not hasattr(self, "_market_data_unready"):
            self._market_data_unready = False
        if not hasattr(self, "_equity_resolved"):
            self._equity_resolved: bool | None = None
            self._quote_suspension_reason: str | None = None
            self._drawdown_baseline: str | None = None  # None -> "blind" -> "armed"

    async def on_start(self):
        connector = self.market_data_provider.get_connector(self.config.connector_name)
        self._fill_observer.register(connector)

    def on_stop(self):
        connector = self.market_data_provider.get_connector(self.config.connector_name)
        self._fill_observer.unregister(connector)

    async def control_task(self):
        """Bound the whole decision cycle and always reach fail-safe actions.

        ControllerBase skips ``determine_executor_actions`` when an update
        raises. That would leave the previous quotes resting indefinitely on a
        hung venue read. We instead turn a deadline/transport failure into an
        emergency flatten intent, then enqueue its cancel/close actions.
        """
        if not self.executors_update_event.is_set():
            return
        self._ensure_resilience_state()
        if not self.market_data_provider.ready:
            if not self._market_data_unready:
                logger.error(
                    "%s market data provider is not ready; forcing quote cancel/flatten",
                    self.config.trading_pair,
                )
            self._market_data_unready = True
            self._force_flatten_intent()
        else:
            if self._market_data_unready:
                logger.info("%s market data provider recovered", self.config.trading_pair)
            self._market_data_unready = False
            try:
                await asyncio.wait_for(
                    self.update_processed_data(),
                    timeout=getattr(self.config, "control_cycle_timeout", 15.0),
                )
            except Exception as exc:
                now = self.market_data_provider.time()
                if self._venue_circuit.allow_request(now):
                    self._venue_circuit.record_failure(now, exc)
                logger.error(
                    "%s control cycle failed; forcing quote cancel/flatten: %s: %s",
                    self.config.trading_pair, type(exc).__name__, exc,
                    exc_info=True,
                )
                self._force_flatten_intent()

        actions = self.determine_executor_actions()
        if actions:
            await self.send_actions(actions)

    def _force_flatten_intent(self) -> None:
        try:
            current = float(self._current_base_position())
        except Exception:
            current = float(getattr(self.keeper._inventory, "position", 0.0))
        self._client.last_intent = ExecIntent(
            venue=self.config.venue,
            coin=self.config.coin,
            account_id=self.config.account_id,
            target_inventory=0.0,
            current_inventory=current,
            quote=None,
            urgency="emergency",
            strategy_hint="passive_aggressive",
        )
        self._publish_portfolio_emergency(current)

    def _publish_portfolio_emergency(self, position: float) -> None:
        book = getattr(self, "_portfolio_stop", None)
        if book is None:
            return
        # Emergency propagation does not use prices to size orders: every
        # target is zero. A missing feed must not suppress the global stop.
        mid = getattr(getattr(self, "_fill_observer", None), "_last_mid", None) or 1.0
        try:
            book.update(self.config.account_id, self.config.coin, position, mid, "emergency")
        except Exception:
            logger.exception("Could not publish portfolio emergency; local flatten remains active")

    async def _refresh_positions_after_fills(self) -> None:
        """Account for completed traders without adding another venue request.

        The shared fill ledger is authoritative for 30 seconds after a fill,
        which covers HL's normal 5–12 second connector poll. Calling the
        private position endpoint here duplicated that poll, repeatedly timed
        out under load, and opened the same circuit used by margin safety.
        """
        current = self.executors_info
        # Drop ids that have aged out of the live executor list so the set stays
        # bounded to the process's active window (review #5).
        self._settled_executor_ids &= {e.id for e in current}
        traded = {e.id for e in current if e.is_done and e.filled_amount_quote > 0}
        self._settled_executor_ids |= traded

    async def _venue_request(self, request_factory, *, operation: str):
        """Run one controller-owned venue request under deadline/backoff."""
        self._ensure_resilience_state()
        now = self.market_data_provider.time()
        if not self._venue_circuit.allow_request(now):
            state = self._venue_circuit.snapshot(now)
            raise RuntimeError(
                f"{operation} blocked by venue circuit for "
                f"{state['retry_in_s']:.1f}s after {state['last_error']}"
            )
        try:
            result = await asyncio.wait_for(
                request_factory(),
                timeout=getattr(self.config, "venue_request_timeout", 5.0),
            )
        except Exception as exc:
            delay = self._venue_circuit.record_failure(now, exc)
            state = self._venue_circuit.snapshot(now)
            logger.warning(
                "%s failed (%s); backing off %.1fs, circuit=%s",
                operation, state["last_error"], delay, state["state"],
            )
            raise
        self._venue_circuit.record_success()
        return result

    async def update_processed_data(self):
        self._ensure_resilience_state()
        await self._refresh_positions_after_fills()
        # Read the fair price AFTER the potentially slow REST margin call.
        # Previously a seconds-old mid was stamped with the current time.
        margin_available = await self._current_margin_available()
        mid = self.get_current_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        funding_info = self.market_data_provider.get_funding_info(self.config.connector_name, self.config.trading_pair)
        funding_rate = float(funding_info.rate) if funding_info is not None else None

        self._fill_observer.update_mid(float(mid))
        rules = self.market_data_provider.get_trading_rules(
            self.config.connector_name, self.config.trading_pair
        )
        self.keeper.config.min_quote_notional = float(rules.min_notional_size or 0)
        self.keeper.config.size_step = float(rules.min_base_amount_increment or 0) or None

        current_position = self._position_for_decision()
        position_provisional = self._fill_observer.position_is_provisional
        equity = self._current_equity()
        positions = {
            self.config.coin: Position(
                coin=self.config.coin,
                position=current_position,
                # NaN only marks "unknown" in the keeper's copy; the tick that
                # would evaluate it is skipped below.
                equity=float(equity) if equity is not None else math.nan,
                margin_available=margin_available,
            )
        }
        self._client.set_positions(positions)

        await self.keeper._on_snapshot({
            "ts": self.market_data_provider.time(),
            "mid": float(mid),
            "funding_rate": funding_rate,
        })
        self._note_equity(equity)
        if equity is not None:
            await self.keeper._tick()
        else:
            # Suspend quoting without a risk evaluation: reconcile position,
            # keep any accepted non-quoting intent latched, and still honour a
            # basket stop/emergency requested by another leg. This leg asks for
            # no basket action itself ("quote" in the book's vocabulary).
            # determine_executor_actions cancels the resting quotes.
            # ponytail: new margin-ratio emergencies cannot be evaluated while
            # equity is unknown (ratio undefined); accepted ones stay latched.
            self.keeper._apply_positions(positions)
            intent = self._portfolio_transform(
                Decision.HOLD, None, self.keeper._inventory.position, float(mid),
            )
            if (intent is not None and not self.keeper.shadow_mode
                    and abs(intent.target_inventory - intent.current_inventory) >= 1e-12):
                await self._client.send_intent(intent)
        # Sampled again after the tick / position apply: either may have just
        # created a reconcile watermark, and this cycle's executor actions
        # must already see it.
        if position_provisional or self._fill_observer.position_is_provisional:
            # The cached account value may be stale while reconciled PnL and the
            # last venue value agree. Cancel quoting until freshness is proven;
            # existing non-quoting recovery intents remain executable.
            self._quote_suspension_reason = "position_reconcile_provisional"
        self._note_peak_equity()

    def _note_equity(self, equity: Decimal | None) -> None:
        """Log unresolved-equity episodes once, and set the quote suspension."""
        resolved = equity is not None
        if not resolved and self._equity_resolved is not False:
            balances = self.market_data_provider.get_connector(
                self.config.connector_name).get_all_balances()
            logger.error(
                "EQUITY_UNRESOLVED connector=%s account=%s pair=%s collateral_asset=%r "
                "balance_keys=%s: no finite collateral reading; quotes suspended "
                "(cancel-only, no flatten from unknown equity) until it resolves",
                self.config.connector_name, self.config.account_id,
                self.config.trading_pair, self.config.collateral_asset, sorted(balances),
            )
        elif resolved and self._equity_resolved is False:
            logger.warning(
                "EQUITY_RESOLVED %s/%s equity=%s; quote suspension cleared",
                self.config.account_id, self.config.trading_pair, equity,
            )
        self._equity_resolved = resolved
        self._quote_suspension_reason = None if resolved else "equity_unresolved"

    def _peak_equity_seeded(self) -> bool:
        peak = self.keeper._risk._peak_equity
        return math.isfinite(peak) and peak > 0

    def _note_peak_equity(self) -> None:
        """The drawdown peak is session-local: say when it is blind and when armed."""
        if self._peak_equity_seeded():
            if self._drawdown_baseline != "armed":
                logger.warning(
                    "DRAWDOWN_BASELINE_ARMED %s/%s session peak equity=%s",
                    self.config.account_id, self.config.trading_pair,
                    self.keeper._risk._peak_equity,
                )
                self._drawdown_baseline = "armed"
        elif self._drawdown_baseline is None:
            logger.warning(
                "DRAWDOWN_BLIND %s/%s: no positive session peak equity yet; the drawdown "
                "stop is inactive until one arrives. The peak is session-local: drawdown "
                "from before this start is not tracked.",
                self.config.account_id, self.config.trading_pair,
            )
            self._drawdown_baseline = "blind"

    def _portfolio_transform(
        self, decision: Decision, intent: ExecIntent | None, position: float, mid: float,
    ) -> ExecIntent | None:
        book = getattr(self, "_portfolio_stop", None)
        if book is None:
            return intent
        local_mode = (
            "emergency" if decision is Decision.EMERGENCY_EXIT else
            "stop" if decision is Decision.STOP_QUOTING else "quote"
        )
        if not self._quote_liveness.allow_quotes(self.market_data_provider.time()):
            local_mode = "emergency"
        mode, target = book.update(
            self.config.account_id, self.config.coin, position, mid, local_mode,
        )
        if mode == "quote":
            return intent
        return ExecIntent(
            venue=self.config.venue,
            coin=self.config.coin,
            account_id=self.config.account_id,
            target_inventory=target,
            current_inventory=position,
            quote=None,
            urgency="emergency" if mode == "emergency" else "immediate",
            strategy_hint="passive_aggressive",
        )

    def _current_base_position(self) -> Decimal:
        # Venue truth from the connector, not HB's `positions_held`: that list
        # is executor bookkeeping and only counts executors closed with
        # POSITION_HOLD, so passive-aggressive de-risk fills never reach it and
        # the keeper would keep de-risking an already-flat book. Topology only
        # guarantees one controller per (coin, account) on a *net* venue; a
        # hedge-mode venue may host siblings on opposite legs, so when
        # `position_side` is set we sum only this controller's leg (review #3).
        connector = self.market_data_provider.get_connector(self.config.connector_name)
        own_side = (self.config.position_side or "").upper()
        total = Decimal("0")
        for p in connector.account_positions.values():
            if p.trading_pair != self.config.trading_pair:
                continue
            if own_side and p.position_side.name != own_side:
                continue
            total += Decimal(str(p.amount))
        return total

    def _position_for_decision(self) -> float:
        """Keep recent fills from being erased by HL's lagging position cache.

        FillObserver and Keeper share the same reconciled PnL ledger, so after
        a local fill its position is the freshest absolute position, including
        closes away from a configured structural target.
        """
        venue = float(self._current_base_position())
        observer = getattr(self, "_fill_observer", None)
        if observer is None:
            return venue
        return float(observer.position_for_decision(venue))

    async def _current_margin_available(self) -> float:
        """Venue-computed liquidation distance for the margin-health stop.

        On HL unified accounts this is spotClearinghouseState
        .tokenToAvailableAfterMaintenance (token index 0 = USDC) = spot
        total − cross maintenance margin used, read through the connector's
        own rate-limited REST machinery. Invalid data and read failures use
        the keeper's shared fail-closed invariant: log critically and return
        zero, which the risk policy treats as an emergency-exit breach."""
        connector = self.market_data_provider.get_connector(self.config.connector_name)
        self._ensure_resilience_state()
        lock = getattr(connector, "_opms_margin_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            connector._opms_margin_lock = lock
        async with lock:
            now = self.market_data_provider.time()
            cached = getattr(connector, "_opms_margin_cache", None)
            if cached is not None and now - cached[1] < self.config.margin_cache_ttl:
                return cached[0]
            shared_retry_at = getattr(connector, "_opms_margin_retry_at", 0.0)
            if now < shared_retry_at:
                return fail_closed_margin_available(
                    None,
                    source=(
                        f"{self.config.connector_name} shared margin backoff for "
                        f"{shared_retry_at - now:.1f}s"
                    ),
                )
            if not self._venue_circuit.allow_request(now):
                state = self._venue_circuit.snapshot(now)
                return fail_closed_margin_available(
                    None,
                    source=(
                        f"{self.config.connector_name} venue circuit open for "
                        f"{state['retry_in_s']:.1f}s after {state['last_error']}"
                    ),
                )
            try:
                from hummingbot.connector.derivative.hyperliquid_perpetual import (
                    hyperliquid_perpetual_constants as hl_constants,
                )
                spot = await self._venue_request(
                    lambda: connector._api_post(
                        path_url=hl_constants.ACCOUNT_INFO_URL,
                        data={
                            "type": hl_constants.SPOT_USER_STATE_TYPE,
                            "user": connector.hyperliquid_perpetual_address,
                        },
                    ),
                    operation="spot clearinghouse margin read",
                )
                avail = {
                    int(token): value
                    for token, value in spot.get("tokenToAvailableAfterMaintenance", [])
                }
                value = fail_closed_margin_available(
                    avail.get(0),
                    source=f"{self.config.connector_name} spot clearinghouse state",
                )
            except Exception as exc:
                state = self._venue_circuit.snapshot(now)
                connector._opms_margin_retry_at = now + max(
                    state["retry_in_s"], self.config.venue_backoff_initial,
                )
                # Fail closed for this cycle but never cache the failure.
                return fail_closed_margin_available(
                    None,
                    source=(
                        f"{self.config.connector_name} spot clearinghouse read failed: "
                        f"{type(exc).__name__}: {exc}"
                    ),
                )
            connector._opms_margin_cache = (value, now)
            connector._opms_margin_retry_at = 0.0
            return value

    def _current_equity(self) -> Decimal | None:
        """Cross-margined account value, or None when there is no reading.

        HB's Hyperliquid connector labels the balance "USD" (CONSTANTS.CURRENCY),
        not "USDC", and writes it only after a successful account read. So key
        presence decides: a present 0 is a real empty account; an absent key
        (empty balances after a restart, unknown labels) or a non-finite value
        is unknown. Unknown must never become 0 (after a positive peak that is
        a 100% drawdown) or NaN in RiskPolicy (STOP_QUOTING, whose zero-target
        intent is a reduce-only flatten). update_processed_data handles None.
        """
        balances = self.market_data_provider.get_connector(
            self.config.connector_name
        ).get_all_balances()
        labels = (self.config.collateral_asset, "USD", "USDC", "USDT")
        key = next((label for label in labels if label in balances), None)
        if key is None and len(balances) == 1:
            key = next(iter(balances))
        if key is None:
            return None
        try:
            value = Decimal(str(balances[key]))
        except (ArithmeticError, ValueError):
            return None
        return value if value.is_finite() else None

    def _min_child_quantity(self) -> Decimal:
        """Smallest child the venue accepts: min notional at the current mid,
        with 10% headroom for price drift, rounded up to the size step."""
        rules = self.market_data_provider.get_trading_rules(
            self.config.connector_name, self.config.trading_pair
        )
        mid = Decimal(str(self.get_current_price(
            self.config.connector_name, self.config.trading_pair, PriceType.MidPrice
        )))
        step = rules.min_base_amount_increment
        # HB uses Decimal('NaN') as the no-price sentinel and NaN is truthy, so
        # `not mid` alone lets it through and blows up min()/max() downstream on
        # a thin/disconnected book — precisely the DE_RISK path (review #1).
        if not mid or not mid.is_finite() or not rules.min_notional_size or not step:
            return Decimal("0")
        raw = rules.min_notional_size * Decimal("1.1") / mid
        return (raw / step).to_integral_value(rounding=ROUND_CEILING) * step

    def _execution_actions(self, req: ExecutionRequest) -> list[ExecutorAction]:
        ts = self.market_data_provider.time()
        side = TradeType.BUY if req.side == "buy" else TradeType.SELL
        amount = Decimal(str(req.amount))
        position_action = PositionAction.CLOSE if req.reduce_only else PositionAction.OPEN

        if req.urgency in ("passive", "normal"):
            child = min(amount, max(amount / 5, self._min_child_quantity()))
            config = PassiveAggressiveExecutorConfig(
                timestamp=ts,
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                side=side,
                total_amount_base=amount,
                child_order_quantity=child,
                child_order_time_limit=60.0,
                child_order_refresh_time=20.0,
                leverage=self.config.leverage,
                position_action=position_action,
            )
            return [CreateExecutorAction(controller_id=self.config.id, executor_config=config)]

        if req.urgency == "immediate":
            # STOP_QUOTING is the keeper's immediate path. Work the entire
            # residual as one reduce-only passive child, then cross after a
            # short fixed deadline. HB's native TWAP always sends OPEN and is
            # therefore unsafe for a flatten (it can flip through zero).
            time_limit = getattr(self.config, "quote_stop_time_limit", 15.0)
            config = PassiveAggressiveExecutorConfig(
                timestamp=ts,
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                side=side,
                total_amount_base=amount,
                child_order_quantity=amount,
                child_order_time_limit=time_limit,
                child_order_refresh_time=time_limit,
                leverage=self.config.leverage,
                position_action=position_action,
            )
            return [CreateExecutorAction(controller_id=self.config.id, executor_config=config)]

        # "emergency"
        min_size = self.market_data_provider.get_trading_rules(
            self.config.connector_name, self.config.trading_pair
        ).min_order_size
        if Decimal(str(req.amount)) < min_size:
            config = OrderExecutorConfig(
                timestamp=ts,
                trading_pair=self.config.trading_pair,
                connector_name=self.config.connector_name,
                side=side,
                amount=Decimal(str(req.amount)),
                price=None,
                execution_strategy=ExecutionStrategy.MARKET,
                position_action=PositionAction.CLOSE if req.reduce_only else PositionAction.OPEN,
                leverage=self.config.leverage,
            )
            return [CreateExecutorAction(controller_id=self.config.id, executor_config=config)]

        config = PassiveAggressiveExecutorConfig(
            timestamp=ts,
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            side=side,
            total_amount_base=Decimal(str(req.amount)),
            child_order_quantity=Decimal(str(req.amount)),
            # 5 s passive attempt, then market: the Phase 2 gate requires the
            # emergency market order within 10 s of the decision, and a 10 s
            # limit measured 12.2 s live (executor tick + cancel ack on top).
            # With refresh == limit the refresh branch never fires — one
            # passive attempt, by design.
            child_order_time_limit=5.0,
            child_order_refresh_time=5.0,
            leverage=self.config.leverage,
            position_action=position_action,
        )
        return [CreateExecutorAction(controller_id=self.config.id, executor_config=config)]

    def determine_executor_actions(self) -> List[ExecutorAction]:
        if self.config.shadow_mode:
            return []
        self._ensure_resilience_state()
        active = self.get_active_executors(
            connector_names=[self.config.connector_name],
            trading_pairs=[self.config.trading_pair],
        )
        keep: set[str] = set()

        if should_suspend_quotes(
            self._quote_suspension_reason,
            self._client.last_intent,
            allow_quotes=self._quote_liveness.allow_quotes(self.market_data_provider.time()),
        ):
            # Cancel-only: stop quote executors, create nothing, and leave any
            # running close alone. An already-open liveness circuit falls
            # through to its own failsafe below; it never creates quotes.
            self._quote_liveness.suspend()
            self._quote_refresh_pending = False
            return [StopExecutorAction(controller_id=self.config.id, executor_id=e.id)
                    for e in active if self._is_quote_executor(e)]

        max_data_age = getattr(self.config, "max_market_data_age_s", None)
        if (max_data_age is not None and intent_is_quoting(self._client.last_intent)
                and self._market_data_age_s() > max_data_age):
            self._last_quote_refresh_reason = "stale_market_data"
            self._quote_liveness.suspend()
            quote_active = [e for e in active if self._is_quote_executor(e)]
            now = self.market_data_provider.time()
            if (quote_active and not self._quote_refresh_pending
                    and self._quote_liveness.allow_quotes(now)):
                self._quote_refresh_pending = True
                self._quote_cancel_started_at = now
            if self._quote_refresh_pending:
                sides = {self._quote_side(e.config.side) for e in quote_active}
                self._cancel_timed_out(now, sides, self._live_quote_sides(quote_active))
            # Do not block a risk-reducing executor on a stale public book.
            return [StopExecutorAction(controller_id=self.config.id, executor_id=e.id)
                    for e in quote_active]

        if intent_is_quoting(self._client.last_intent):
            specs = self._executable_quote_specs(
                intent_to_order_specs(self._client.last_intent)
            )
            now = self.market_data_provider.time()
            execution_active = [e for e in active if not self._is_quote_executor(e)]
            if execution_active:
                # A quote-stop flatten remains authoritative if the regime
                # reopens before its PA executor finishes.
                self._quote_liveness.suspend()
                self._quote_refresh_pending = False
                keep = {e.id for e in execution_active}
                new_actions = []
            else:
                expected = {s.side for s in specs if s.side is not None}
                live = self._live_quote_sides(active)
                if self._quote_refresh_pending:
                    # Old quote executors are shutting down. Their temporary
                    # lack of venue ids is planned, not a liveness incident.
                    self._quote_liveness.suspend()
                    started = getattr(self, "_quote_cancel_started_at", None)
                    if active:
                        self._cancel_timed_out(now, expected, live)
                        new_actions = []
                    else:
                        self._quote_refresh_pending = False
                        if started is not None:
                            self._last_cancel_latency_s = now - started
                            logger.info("%s quote_cancel_to_inactive_s=%.3f", self.config.trading_pair,
                                        self._last_cancel_latency_s)
                            self._quote_cancel_started_at = None
                        new_actions = self._quote_create_actions(specs, now)
                else:
                    tripped = (
                        not self._quote_liveness.allow_quotes(now)
                        or self._quote_liveness.observe(now, expected, live)
                    )
                    if tripped:
                        logger.error(
                            "%s quote liveness circuit open: expected=%s live=%s",
                            self.config.trading_pair, sorted(expected), sorted(live),
                        )
                        req = self._quote_failsafe_request(self._client.last_intent)
                        self._publish_portfolio_emergency(float(self._current_base_position()))
                        # Cancel confirmation precedes the close. A same-batch
                        # close can be mis-sized by a quote that fills while
                        # its executor is still shutting down.
                        new_actions = (
                            self._execution_actions(req)
                            if req and not active else []
                        )
                    elif active:
                        # Refresh in two phases. Stop old quote executors now and
                        # create replacements only after HB reports them inactive.
                        # This prevents cancel/create overlap from allowing two
                        # individually-capped fills to cross the structural target.
                        active_quotes = [e for e in active if self._is_quote_executor(e)]
                        configured_sides = {
                            self._quote_side(e.config.side)
                            for e in active_quotes
                        }
                        oldest_age = max(
                            now - float(getattr(e.config, "timestamp", now))
                            for e in active_quotes
                        )
                        exact_executor_set = (
                            configured_sides == expected
                            and len(active_quotes) == len(expected)
                        )
                        waiting_for_order_ids = not expected.issubset(live)
                        still_fresh = oldest_age < getattr(
                            self.config, "quote_refresh_interval", 20.0
                        )
                        reason = self._economic_refresh_reason(active_quotes, specs, now)
                        if exact_executor_set and reason is None and (waiting_for_order_ids or still_fresh):
                            keep = {e.id for e in active}
                        else:
                            self._last_quote_refresh_reason = reason or "sides_or_max_age"
                            logger.info("%s quote refresh: %s", self.config.trading_pair,
                                        self._last_quote_refresh_reason)
                            self._quote_refresh_pending = True
                            self._quote_cancel_started_at = now
                            self._quote_liveness.suspend()
                        new_actions = []
                    else:
                        new_actions = self._quote_create_actions(specs, now)
        else:
            self._quote_liveness.suspend()
            self._quote_refresh_pending = False
            req = intent_to_execution_request(self._client.last_intent)
            quote_active = [e for e in active if self._is_quote_executor(e)]
            new_actions = (
                self._execution_actions(req)
                if req and not quote_active else []
            )
            # HB calls this every control cycle. An execution executor already
            # working the same request keeps running: stop/recreate would reset
            # its child clock each cycle, so the passive-aggressive fallback —
            # and with it an emergency exit — could never fire. A different
            # side or urgency (cycle length) still replaces it.
            if new_actions:
                wanted = _execution_signature(new_actions[0].executor_config)
                keep = {e.id for e in active if _execution_signature(e.config) == wanted}
                if keep:
                    new_actions = []
            elif quote_active:
                # Preserve any already-running close while quote executors are
                # being drained; only the quote executors receive stop actions.
                keep = {e.id for e in active if not self._is_quote_executor(e)}

        stops = [
            StopExecutorAction(controller_id=self.config.id, executor_id=e.id)
            for e in active if e.id not in keep
        ]
        return stops + new_actions

    def _cancel_timed_out(self, now, expected, live) -> bool:
        started = getattr(self, "_quote_cancel_started_at", None)
        if started is None or now - started < self.config.quote_liveness_timeout:
            return False
        self._last_cancel_latency_s = now - started
        self._last_quote_refresh_reason = "cancel_timeout"
        self._quote_refresh_pending = False
        self._quote_cancel_started_at = None
        self._quote_liveness.trip(now, expected, live)
        logger.error(
            "%s quote cancellation timed out after %.3fs",
            self.config.trading_pair, self._last_cancel_latency_s,
        )
        self._publish_portfolio_emergency(float(self._current_base_position()))
        return True

    def _market_data_age_s(self) -> float:
        connector = self.market_data_provider.get_connector(self.config.connector_name)
        tracker = getattr(connector, "order_book_tracker", None)
        metrics = getattr(tracker, "metrics", None)
        pair = getattr(metrics, "per_pair_metrics", {}).get(self.config.trading_pair)
        if pair is None or not hl_bbo.feed_healthy(connector, self.config.trading_pair):
            return float("inf")  # explicit freshness gate fails closed
        timestamps = []
        for value in (pair.last_diff_timestamp, pair.last_snapshot_timestamp):
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if value > 0 and math.isfinite(value):
                timestamps.append(value)
        if not timestamps:
            return float("inf")
        age = time.perf_counter() - max(timestamps)
        return age if math.isfinite(age) and age >= 0 else float("inf")

    def _economic_refresh_reason(self, active_quotes, specs, now) -> str | None:
        desired = {s.side: s for s in specs}
        mid = float(self.get_current_price(self.config.connector_name,
                                          self.config.trading_pair, PriceType.MidPrice))
        for executor in active_quotes:
            side = self._quote_side(executor.config.side)
            spec = desired.get(side)
            if spec is None:
                return "side_removed"
            info = getattr(executor, "custom_info", {}) or {}
            remaining = float(executor.config.amount) - float(info.get("executed_amount_base", 0))
            if remaining > float(spec.amount) + 1e-12:
                return "size_risk"
            # Buffered retries can differ from the configured price. Inspect
            # the actual resting order; config is only a pre-ack fallback.
            price = info.get("order_price") or executor.config.price
            wanted = self._buffered_maker_price(spec)
            if price is None or wanted is None:
                return "invalid_price"
            reason = quote_refresh_reason(
                side=side, price=float(price), desired_price=float(wanted), mid=mid,
                age_s=now - float(executor.config.timestamp),
                max_age_s=self.config.quote_refresh_interval,
                reprice_bps=self.config.quote_reprice_bps,
                min_edge_bps=self.config.maker_fee_bps + self.config.min_edge_bps,
            )
            if reason:
                return reason
        return None

    @staticmethod
    def _is_quote_executor(executor) -> bool:
        config = executor.config
        strategy = getattr(config, "execution_strategy", None)
        value = getattr(strategy, "value", strategy)
        return config.type in {"order_executor", "buffered_maker_executor"} and value == "LIMIT_MAKER"

    def _live_quote_sides(self, active) -> set[str]:
        live: set[str] = set()
        for executor in active:
            if not self._is_quote_executor(executor):
                continue
            info = getattr(executor, "custom_info", {}) or {}
            if not info.get("order_id"):
                continue
            if "exchange_order_id" in info and not info.get("exchange_order_id"):
                continue  # a local client id is not a venue acknowledgement
            live.add(self._quote_side(executor.config.side))
        return live

    @staticmethod
    def _quote_side(side) -> str:
        """Normalize HB's numeric TradeType enum to the bridge side labels."""
        if side == TradeType.BUY or getattr(side, "name", "").upper() == "BUY":
            return "buy"
        if side == TradeType.SELL or getattr(side, "name", "").upper() == "SELL":
            return "sell"
        return str(getattr(side, "value", side)).lower()

    def _quote_create_actions(self, specs, timestamp: float) -> list[ExecutorAction]:
        actions = []
        for spec in specs:
            if spec.side is None or spec.amount <= 0:
                continue
            if not spec.post_only_required:
                logger.error(
                    "%s quote leg %s has post_only_required=False; refusing LIMIT_MAKER quote",
                    self.config.trading_pair, spec.side,
                )
                continue
            price = self._buffered_maker_price(spec)
            if price is None:
                continue
            rules = self.market_data_provider.get_trading_rules(
                self.config.connector_name, self.config.trading_pair)
            amount = Decimal(str(spec.amount))
            step = rules.min_base_amount_increment
            if step and step > 0:
                amount = (amount / step).to_integral_value(rounding=ROUND_FLOOR) * step
            if amount < (rules.min_order_size or 0) or amount * price < (rules.min_notional_size or 0):
                continue  # check AFTER buffering and amount quantization
            actions.append(CreateExecutorAction(
                controller_id=self.config.id,
                executor_config=BufferedMakerExecutorConfig(
                    timestamp=timestamp,
                    trading_pair=self.config.trading_pair,
                    connector_name=self.config.connector_name,
                    side=TradeType.BUY if spec.side == "buy" else TradeType.SELL,
                    amount=amount,
                    price=price,
                    execution_strategy=ExecutionStrategy.LIMIT_MAKER,
                    position_action=(
                        PositionAction.CLOSE if spec.reduce_only else PositionAction.OPEN
                    ),
                    leverage=self.config.leverage,
                    maker_buffer_bps=Decimal(str(self.config.quote_post_only_buffer_bps)),
                ),
            ))
        return actions

    def _buffered_maker_price(self, spec) -> Decimal | None:
        price_type = PriceType.BestBid if spec.side == "buy" else PriceType.BestAsk
        touch = Decimal(str(self.get_current_price(
            self.config.connector_name, self.config.trading_pair, price_type
        )))
        if not touch.is_finite() or touch <= 0:
            logger.error(
                "%s has no valid %s; skipping maker quote",
                self.config.trading_pair, price_type,
            )
            return None
        edge = Decimal(str(self.config.quote_post_only_buffer_bps)) / Decimal("10000")
        intent_price = Decimal(str(spec.price))
        buffered_touch = touch * (
            Decimal("1") - edge if spec.side == "buy" else Decimal("1") + edge
        )
        return (
            min(intent_price, buffered_touch)
            if spec.side == "buy" else max(intent_price, buffered_touch)
        )

    def _executable_quote_specs(self, specs):
        rules = self.market_data_provider.get_trading_rules(
            self.config.connector_name, self.config.trading_pair
        )
        min_size = rules.min_order_size or Decimal("0")
        min_notional = rules.min_notional_size or Decimal("0")
        return [
            spec for spec in specs
            if spec.side is not None
            and spec.price is not None
            and Decimal(str(spec.amount)) >= min_size
            and Decimal(str(spec.amount)) * Decimal(str(spec.price)) >= min_notional
        ]

    @staticmethod
    def _quote_failsafe_request(intent: ExecIntent) -> ExecutionRequest | None:
        current = intent.current_inventory or 0.0
        if abs(current) < 1e-12:
            return None
        return ExecutionRequest(
            side="sell" if current > 0 else "buy",
            amount=abs(current),
            urgency="immediate",
            reduce_only=True,
        )

    def get_custom_info(self) -> dict:
        self._ensure_resilience_state()
        now = self.market_data_provider.time()
        mid = float(
            self.get_current_price(
                self.config.connector_name, self.config.trading_pair, PriceType.MidPrice
            )
        )
        return {
            "fill_pnl": self._fill_observer.explain(mid=mid),
            "markout": self._fill_observer.markout_stats(),
            "slippage": self._fill_observer.slippage_stats(),
            "quote_liveness": self._quote_liveness.snapshot(now),
            "venue_circuit": self._venue_circuit.snapshot(now),
            "quote_refresh_reason": getattr(self, "_last_quote_refresh_reason", None),
            "quote_cancel_to_inactive_s": getattr(self, "_last_cancel_latency_s", None),
            "equity_resolved": self._equity_resolved,
            "peak_equity_seeded": self._peak_equity_seeded(),
            "quote_suspension_reason": self._quote_suspension_reason,
        }
