"""Paper trading broker and simulated option price feed for offline/paper runs."""

from __future__ import annotations

import math
import random
import uuid
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from config import IST, IndexStrategyConfig, nearest_atm_strike, round_to_tick
from kotak_client import OptionContract, OrderResult


@dataclass
class PaperOrder:
    """Order record stored in the paper broker."""

    order_id: str
    timestamp: str
    exchange_segment: str
    trading_symbol: str
    token: str
    transaction_type: str  # B or S
    order_type: str  # MKT, SL, SL-M
    quantity: int
    price: float
    trigger_price: float
    status: str  # COMPLETE, TRIGGER PENDING, CANCELLED
    tag: str
    fill_price: float = 0.0


class SimulatedMarketFeed:
    """Lightweight synthetic Nifty/Sensex and option premium generator for offline testing."""

    def __init__(self) -> None:
        self.nifty_spot: float = 24520.0
        self.sensex_spot: float = 80540.0
        self._rng = random.Random(42)
        self._noise_offsets: Dict[str, float] = {}

    def step(self) -> Dict[str, float]:
        """Advance simulated Nifty & Sensex spot prices slightly."""
        self.nifty_spot = round(self.nifty_spot + self._rng.uniform(-14.0, 14.0), 2)
        self.sensex_spot = round(self.sensex_spot + self._rng.uniform(-42.0, 42.0), 2)
        return {"NIFTY": self.nifty_spot, "SENSEX": self.sensex_spot}

    def nearest_weekly_expiry(self, cfg: IndexStrategyConfig, today: Optional[date] = None) -> date:
        """Compute synthetic nearest weekly expiry (Tue for Nifty, Thu for Sensex)."""
        ref = today or datetime.now(IST).date()
        target_wd = 1 if cfg.name == "NIFTY" else 3
        days_ahead = (target_wd - ref.weekday()) % 7
        return ref + timedelta(days=days_ahead)

    def get_available_expiries(self, cfg: IndexStrategyConfig, count: int = 8) -> List[date]:
        """Return next `count` synthetic weekly expiry dates."""
        first = self.nearest_weekly_expiry(cfg)
        return [first + timedelta(days=7 * i) for i in range(count)]

    def build_contract(
        self,
        cfg: IndexStrategyConfig,
        strike: float,
        option_type: str,
        expiry: Optional[date] = None,
    ) -> OptionContract:
        """Build a synthetic OptionContract for offline paper fallback."""
        exp = expiry or self.nearest_weekly_expiry(cfg)
        exp_code = exp.strftime("%d%b%y").upper()
        trd_sym = f"{cfg.underlying_symbol}{exp_code}{int(strike)}{option_type.upper()}"
        token = f"SIM_{cfg.underlying_symbol}_{exp.strftime('%Y%m%d')}_{int(strike)}_{option_type.upper()}"
        return OptionContract(
            underlying=cfg.name,
            exchange_segment=cfg.fo_segment,
            token=token,
            trading_symbol=trd_sym,
            option_type=option_type.upper(),
            strike=float(strike),
            expiry=exp,
            lot_size=cfg.default_lot_size,
        )

    def option_ltp(
        self,
        cfg: IndexStrategyConfig,
        spot: float,
        strike: float,
        option_type: str,
        token: str = "",
    ) -> float:
        """Estimate realistic intraday option premium from spot & strike."""
        base_atm = 135.0 if cfg.name == "NIFTY" else 390.0
        scale = 0.22 if cfg.name == "NIFTY" else 0.19
        opt = option_type.upper()
        intrinsic = max(0.0, spot - strike) if opt == "CE" else max(0.0, strike - spot)
        distance = abs(spot - strike)
        decay_width = 420.0 if cfg.name == "NIFTY" else 1350.0
        time_val = base_atm * math.exp(-distance / decay_width)
        now = datetime.now(IST)
        market_open = now.weekday() < 5 and time(9, 15) <= now.time() <= time(15, 30)
        if market_open:
            drift = self._noise_offsets.get(token, 0.0) + self._rng.uniform(-2.2, 2.2)
            drift = max(-18.0, min(25.0, drift))
            if token:
                self._noise_offsets[token] = drift
        else:
            drift = self._noise_offsets.get(token, 0.0)
        return round_to_tick(max(2.0, intrinsic + time_val + drift * scale * 2.0), 0.05)

    def find_hedge_contract(
        self,
        cfg: IndexStrategyConfig,
        spot: float,
        atm_strike: int,
        option_type: str,
        hedge_mode: str,
        hedge_value: float,
        expiry: Optional[date] = None,
    ) -> Tuple[OptionContract, float]:
        """Find synthetic OTM hedge contract matching strike offset or ~20 premium."""
        opt = option_type.upper()
        if hedge_mode == "STRIKE_OFFSET":
            steps = int(round(hedge_value))
            strike = atm_strike + steps * cfg.strike_step if opt == "CE" else atm_strike - steps * cfg.strike_step
            contract = self.build_contract(cfg, strike, opt, expiry=expiry)
            ltp = self.option_ltp(cfg, spot, strike, opt, contract.token)
            return contract, ltp

        best_contract: Optional[OptionContract] = None
        best_ltp = 0.0
        best_diff = float("inf")
        for step in range(2, 35):
            strike = atm_strike + step * cfg.strike_step if opt == "CE" else atm_strike - step * cfg.strike_step
            contract = self.build_contract(cfg, strike, opt, expiry=expiry)
            ltp = self.option_ltp(cfg, spot, strike, opt, contract.token)
            diff = abs(ltp - hedge_value)
            if diff < best_diff:
                best_diff = diff
                best_contract = contract
                best_ltp = ltp
        assert best_contract is not None
        return best_contract, best_ltp


class PaperBroker:
    """Simulated order book and SL trigger processor for PAPER mode."""

    def __init__(self, orders: Optional[List[Dict[str, Any]]] = None) -> None:
        self.orders: List[PaperOrder] = [
            PaperOrder(**o) for o in (orders or [])
        ]

    def to_dicts(self) -> List[Dict[str, Any]]:
        return [asdict(o) for o in self.orders]

    def place_limit_order(
        self,
        exchange_segment: str,
        trading_symbol: str,
        token: str,
        transaction_type: str,
        quantity: int,
        limit_price: float,
        fill_price: float,
        tag: str = "paper_straddle",
    ) -> OrderResult:
        order_id = f"PAPER-{uuid.uuid4().hex[:8].upper()}"
        lim_px = round_to_tick(max(0.05, limit_price), 0.05)
        exec_px = round_to_tick(max(0.05, fill_price), 0.05)
        order = PaperOrder(
            order_id=order_id,
            timestamp=datetime.now(IST).strftime("%H:%M:%S"),
            exchange_segment=exchange_segment,
            trading_symbol=trading_symbol,
            token=token,
            transaction_type=transaction_type,
            order_type="L",
            quantity=quantity,
            price=lim_px,
            trigger_price=0.0,
            status="COMPLETE",
            tag=tag,
            fill_price=exec_px,
        )
        self.orders.append(order)
        return OrderResult(
            success=True,
            order_id=order_id,
            status="COMPLETE",
            avg_price=exec_px,
            message=f"[PAPER] Limit {transaction_type} {trading_symbol} x{quantity} lim={lim_px:.2f} fill={exec_px:.2f}",
        )

    def place_market_order(
        self,
        exchange_segment: str,
        trading_symbol: str,
        token: str,
        transaction_type: str,
        quantity: int,
        fill_price: float,
        tag: str = "paper_straddle",
    ) -> OrderResult:
        order_id = f"PAPER-{uuid.uuid4().hex[:8].upper()}"
        px = round_to_tick(max(0.05, fill_price), 0.05)
        order = PaperOrder(
            order_id=order_id,
            timestamp=datetime.now(IST).strftime("%H:%M:%S"),
            exchange_segment=exchange_segment,
            trading_symbol=trading_symbol,
            token=token,
            transaction_type=transaction_type,
            order_type="MKT",
            quantity=quantity,
            price=px,
            trigger_price=0.0,
            status="COMPLETE",
            tag=tag,
            fill_price=px,
        )
        self.orders.append(order)
        return OrderResult(
            success=True,
            order_id=order_id,
            status="COMPLETE",
            avg_price=px,
            message=f"[PAPER] {transaction_type} {trading_symbol} x{quantity} @ {px:.2f}",
        )

    def place_sl_order(
        self,
        exchange_segment: str,
        trading_symbol: str,
        token: str,
        transaction_type: str,
        quantity: int,
        trigger_price: float,
        sl_order_type: str = "SL",
        limit_buffer_pct: float = 5.0,
        tag: str = "paper_sl",
    ) -> OrderResult:
        order_id = f"PAPER-SL-{uuid.uuid4().hex[:6].upper()}"
        trig = round_to_tick(trigger_price, 0.05)
        limit_px = (
            0.0
            if sl_order_type == "SL-M"
            else round_to_tick(trig * (1.0 + limit_buffer_pct / 100.0) + 0.5, 0.05)
        )
        order = PaperOrder(
            order_id=order_id,
            timestamp=datetime.now(IST).strftime("%H:%M:%S"),
            exchange_segment=exchange_segment,
            trading_symbol=trading_symbol,
            token=token,
            transaction_type=transaction_type,
            order_type=sl_order_type,
            quantity=quantity,
            price=limit_px,
            trigger_price=trig,
            status="TRIGGER PENDING",
            tag=tag,
            fill_price=0.0,
        )
        self.orders.append(order)
        return OrderResult(
            success=True,
            order_id=order_id,
            status="TRIGGER PENDING",
            avg_price=trig,
            message=f"[PAPER] SL {transaction_type} {trading_symbol} trig={trig:.2f} ({order_id})",
        )

    def cancel_order(self, order_id: str) -> Tuple[bool, str]:
        for order in self.orders:
            if order.order_id == order_id and order.status == "TRIGGER PENDING":
                order.status = "CANCELLED"
                return True, f"[PAPER] Cancelled {order_id}"
        return False, f"[PAPER] Order {order_id} not pending"

    def check_sl_triggers(self, ltp_by_token: Dict[str, float]) -> List[PaperOrder]:
        """Trigger pending Buy SL orders when option LTP reaches or exceeds trigger_price."""
        triggered: List[PaperOrder] = []
        for order in self.orders:
            if order.status != "TRIGGER PENDING":
                continue
            ltp = ltp_by_token.get(order.token, 0.0)
            if ltp <= 0:
                continue
            if order.transaction_type == "B" and ltp >= order.trigger_price:
                order.status = "COMPLETE"
                order.fill_price = round_to_tick(max(order.trigger_price, ltp), 0.05)
                triggered.append(order)
        return triggered
