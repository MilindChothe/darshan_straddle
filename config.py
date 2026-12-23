"""Configuration, schedules, and strategy constants for Darshan Straddle."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = BASE_DIR / "cache"
REPORTS_DIR = BASE_DIR / "reports"
DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)
REPORTS_DIR.mkdir(parents=True, exist_ok=True)

IST = ZoneInfo("Asia/Kolkata")

load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class TimeWindow:
    """Intraday entry and exit window in IST."""

    index: int
    start: time
    end: time

    @property
    def label(self) -> str:
        return f"{self.start.strftime('%H:%M')} - {self.end.strftime('%H:%M')}"


@dataclass(frozen=True)
class IndexStrategyConfig:
    """Immutable schedule and rule specification for an index."""

    name: str
    index_quote_symbol: str
    index_segment: str
    fo_segment: str
    underlying_symbol: str
    strike_step: int
    default_lot_size: int
    active_weekdays: Tuple[int, ...]  # 0=Mon .. 6=Sun
    hedge_entry: time
    hedge_exit: time
    hedge_mode_default: str  # "STRIKE_OFFSET" or "PREMIUM"
    hedge_value_default: float
    straddle_sl_pct: float  # 0.25 for 25%, 0.50 for 50%
    windows: Tuple[TimeWindow, ...]
    lock_trail_enabled: bool = False
    lock_step_inr: float = 2000.0
    lock_amount_inr: float = 1000.0


NIFTY_CONFIG = IndexStrategyConfig(
    name="NIFTY",
    index_quote_symbol="Nifty 50",
    index_segment="nse_cm",
    fo_segment="nse_fo",
    underlying_symbol="NIFTY",
    strike_step=50,
    default_lot_size=65,
    active_weekdays=(4, 0, 1),  # Fri, Mon, Tue (4, 0, 1)
    hedge_entry=time(9, 16),
    hedge_exit=time(15, 17),
    hedge_mode_default=os.getenv("NIFTY_HEDGE_MODE", "STRIKE_OFFSET").upper(),
    hedge_value_default=float(os.getenv("NIFTY_HEDGE_VALUE", "20")),
    straddle_sl_pct=0.25,  # 25% of premium
    windows=(
        TimeWindow(1, time(9, 17), time(10, 16)),
        TimeWindow(2, time(10, 17), time(11, 16)),
        TimeWindow(3, time(11, 17), time(12, 16)),
        TimeWindow(4, time(12, 17), time(13, 16)),
        TimeWindow(5, time(13, 17), time(14, 16)),
        TimeWindow(6, time(14, 17), time(15, 16)),
    ),
    lock_trail_enabled=False,
)


SENSEX_CONFIG = IndexStrategyConfig(
    name="SENSEX",
    index_quote_symbol="SENSEX",
    index_segment="bse_cm",
    fo_segment="bse_fo",
    underlying_symbol="SENSEX",
    strike_step=100,
    default_lot_size=20,
    active_weekdays=(2, 3),  # Wed, Thu (2, 3)
    hedge_entry=time(9, 16),
    hedge_exit=time(15, 17),
    hedge_mode_default=os.getenv("SENSEX_HEDGE_MODE", "PREMIUM").upper(),
    hedge_value_default=float(os.getenv("SENSEX_HEDGE_VALUE", "20")),
    straddle_sl_pct=0.50,  # 50% of premium
    windows=(
        TimeWindow(1, time(9, 17), time(10, 30)),
        TimeWindow(2, time(10, 35), time(12, 30)),
        TimeWindow(3, time(12, 35), time(13, 30)),
        TimeWindow(4, time(13, 35), time(15, 15)),
    ),
    lock_trail_enabled=True,
    lock_step_inr=float(os.getenv("SENSEX_LOCK_STEP", "2000")),
    lock_amount_inr=float(os.getenv("SENSEX_LOCK_AMOUNT", "1000")),
)

INDEX_CONFIGS: Dict[str, IndexStrategyConfig] = {
    "NIFTY": NIFTY_CONFIG,
    "SENSEX": SENSEX_CONFIG,
}


@dataclass
class RuntimeSettings:
    """Mutable user-configurable runtime settings."""

    trade_mode: str = os.getenv("TRADE_MODE", "PAPER").upper()
    product_type: str = os.getenv("PRODUCT_TYPE", "MIS").upper()
    exit_order_type: str = os.getenv("EXIT_ORDER_TYPE", "L").upper()  # L (Kotak Live safe) or MKT
    entry_limit_buffer_pct: float = float(os.getenv("ENTRY_LIMIT_BUFFER_PCT", "2.0"))
    entry_limit_min_buffer_pts: float = float(os.getenv("ENTRY_LIMIT_MIN_BUFFER_PTS", "0.5"))
    sl_order_type: str = os.getenv("SL_ORDER_TYPE", "SL").upper()
    sl_limit_buffer_pct: float = float(os.getenv("SL_LIMIT_BUFFER_PCT", "2.0"))
    nifty_lots: int = int(os.getenv("NIFTY_LOTS", "1"))
    sensex_lots: int = int(os.getenv("SENSEX_LOTS", "1"))
    nifty_expiry: Optional[str] = None  # None = AUTO (Near Weekly), or YYYY-MM-DD
    sensex_expiry: Optional[str] = None  # None = AUTO (Near Weekly), or YYYY-MM-DD
    nifty_hedge_mode: str = NIFTY_CONFIG.hedge_mode_default
    nifty_hedge_value: float = NIFTY_CONFIG.hedge_value_default
    sensex_hedge_mode: str = SENSEX_CONFIG.hedge_mode_default
    sensex_hedge_value: float = SENSEX_CONFIG.hedge_value_default
    sensex_lock_step: float = SENSEX_CONFIG.lock_step_inr
    sensex_lock_amount: float = SENSEX_CONFIG.lock_amount_inr
    square_off_hedge_delay_sec: float = float(os.getenv("SQUARE_OFF_HEDGE_DELAY_SEC", "5.0"))
    strategy_indices: str = os.getenv("ACTIVE_STRATEGY", "AUTO").upper()  # AUTO | NIFTY | SENSEX | BOTH
    override_active_index: str = "AUTO"  # AUTO | NIFTY | SENSEX | BOTH (Paper Weekend Helper)
    simulated_market_fallback: bool = True


def nearest_atm_strike(spot_price: float, step: int) -> int:
    """Round spot price to the nearest strike step (50 for Nifty, 100 for Sensex)."""
    if spot_price <= 0 or step <= 0:
        return 0
    return int(round(spot_price / step) * step)


def round_to_tick(price: float, tick_size: float = 0.05) -> float:
    """Round option price to exchange tick size (0.05 INR)."""
    if price <= 0:
        return tick_size
    rounded = round(round(price / tick_size) * tick_size, 2)
    return max(tick_size, rounded)


def compute_marketable_limit_price(
    ref_ltp: float,
    transaction_type: str,
    buffer_pct: float = 2.0,
    min_buffer_pts: float = 0.5,
) -> float:
    """Compute marketable Limit price: Buy = LTP*(1+pct)+pts, Sell = max(LTP*(1-pct)-pts, 0.5 or 0.05)."""
    base = max(0.05, float(ref_ltp))
    if transaction_type.upper() == "B":
        return round_to_tick(base * (1.0 + max(0.0, buffer_pct) / 100.0) + max(0.0, min_buffer_pts), 0.05)
    floor_px = 0.5 if base > 0.5 else 0.05
    buf_px = base * (1.0 - max(0.0, buffer_pct) / 100.0) - max(0.0, min_buffer_pts)
    return round_to_tick(max(buf_px, floor_px), 0.05)
