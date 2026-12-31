"""Core intraday Nifty & Sensex ATM Straddle + Hedge strategy engine."""

from __future__ import annotations

import json
import logging
import math
import threading
import time as pytime
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import (
    DATA_DIR,
    INDEX_CONFIGS,
    IST,
    IndexStrategyConfig,
    RuntimeSettings,
    TimeWindow,
    compute_marketable_limit_price,
    nearest_atm_strike,
    round_to_tick,
)
from kotak_client import KotakNeoBroker, OptionContract, OrderResult
from paper_broker import PaperBroker, SimulatedMarketFeed

logger = logging.getLogger(__name__)

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _black76_price(fwd: float, strike: float, t_years: float, vol: float, is_call: bool) -> float:
    if fwd <= 0 or strike <= 0 or t_years <= 0 or vol <= 0:
        return max(0.0, fwd - strike) if is_call else max(0.0, strike - fwd)
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(fwd / strike) + 0.5 * vol * vol * t_years) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    if is_call:
        return fwd * _norm_cdf(d1) - strike * _norm_cdf(d2)
    return strike * _norm_cdf(-d2) - fwd * _norm_cdf(-d1)


def _solve_iv_and_delta(
    fwd: float,
    strike: float,
    t_years: float,
    ltp: float,
    is_call: bool,
    fallback_vol: float = 0.14,
) -> tuple[float, float]:
    """Solve Black-76 implied volatility (%) and option Delta."""
    if fwd <= 0 or strike <= 0 or t_years <= 0:
        return round(fallback_vol * 100.0, 1), (0.5 if is_call else -0.5)

    intrinsic = max(0.0, fwd - strike) if is_call else max(0.0, strike - fwd)
    vol = fallback_vol
    if ltp > intrinsic + 0.05:
        lo, hi = 0.02, 2.50
        p_lo = _black76_price(fwd, strike, t_years, lo, is_call)
        p_hi = _black76_price(fwd, strike, t_years, hi, is_call)
        if p_lo <= ltp <= p_hi:
            for _ in range(32):
                mid = 0.5 * (lo + hi)
                if _black76_price(fwd, strike, t_years, mid, is_call) < ltp:
                    lo = mid
                else:
                    hi = mid
            vol = 0.5 * (lo + hi)

    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(fwd / strike) + 0.5 * vol * vol * t_years) / (vol * sqrt_t)
    delta = _norm_cdf(d1) if is_call else (_norm_cdf(d1) - 1.0)
    return round(vol * 100.0, 1), round(delta, 2)


STATE_FILE = DATA_DIR / "strategy_state.json"


@dataclass
class PositionLeg:
    """Single option leg tracked by the strategy (hedge or straddle leg)."""

    leg_id: str
    index_name: str  # NIFTY or SENSEX
    role: str  # HEDGE or STRADDLE
    window_index: int  # 0 for HEDGE, 1..N for straddle window
    option_type: str  # CE or PE
    strike: float
    trading_symbol: str
    token: str
    exchange_segment: str
    side: str  # BUY or SELL
    quantity: int
    entry_time: str
    entry_price: float
    current_ltp: float
    sl_trigger: float = 0.0
    sl_order_id: str = ""
    entry_order_id: str = ""
    exit_order_id: str = ""
    status: str = "OPEN"  # OPEN, SL_HIT, EXITED
    exit_time: str = ""
    exit_price: float = 0.0
    exit_reason: str = ""
    expiry: str = ""

    def mtm(self) -> float:
        """Compute current realized or unrealized MTM in INR."""
        ref_price = self.exit_price if self.status != "OPEN" else self.current_ltp
        if ref_price <= 0:
            ref_price = self.entry_price
        if self.side == "SELL":
            return round((self.entry_price - ref_price) * self.quantity, 2)
        return round((ref_price - self.entry_price) * self.quantity, 2)


@dataclass
class StrategyState:
    """Daily persistent strategy state."""

    trading_date: str
    legs: List[PositionLeg] = field(default_factory=list)
    entered_hedges: Dict[str, bool] = field(default_factory=dict)
    exited_hedges: Dict[str, bool] = field(default_factory=dict)
    entered_windows: List[str] = field(default_factory=list)  # e.g. ["NIFTY_1", "NIFTY_2"]
    completed_windows: List[str] = field(default_factory=list)
    sensex_peak_mtm: float = 0.0
    sensex_locked_profit: Optional[float] = None
    locked_out: Dict[str, bool] = field(default_factory=dict)
    logs: List[str] = field(default_factory=list)
    paper_orders: List[Dict[str, Any]] = field(default_factory=list)
    mtm_history: List[Dict[str, Any]] = field(default_factory=list)
    basket: List[Dict[str, Any]] = field(default_factory=list)


class StraddleEngine:
    """Thread-safe intraday straddle execution engine supporting PAPER and LIVE modes."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.kotak = KotakNeoBroker()
        self.sim_feed = SimulatedMarketFeed()
        self.settings = RuntimeSettings()
        self.state = self._load_or_init_state()
        self.paper_broker = PaperBroker(self.state.paper_orders)

        self.running: bool = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.market_ltps: Dict[str, float] = {"NIFTY": 0.0, "SENSEX": 0.0}
        self.feed_source: str = "DISCONNECTED"
        self.last_tick_at: str = ""
        self.last_error: str = ""
        self._blocked_slots: set[str] = set()
        self._halted_by_auth: bool = False
        self._squaring_off: bool = False
        self._oc_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

    # ------------------------------------------------------------------
    # State Persistence
    # ------------------------------------------------------------------
    def _today_str(self) -> str:
        return datetime.now(IST).strftime("%Y-%m-%d")

    def _load_or_init_state(self) -> StrategyState:
        today = self._today_str()
        if STATE_FILE.exists():
            try:
                raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if raw.get("trading_date") == today:
                    legs = [PositionLeg(**leg) for leg in raw.get("legs", [])]
                    mtm_hist = raw.get("mtm_history") or self._seed_mtm_history(legs)
                    return StrategyState(
                        trading_date=today,
                        legs=legs,
                        entered_hedges=raw.get("entered_hedges", {}),
                        exited_hedges=raw.get("exited_hedges", {}),
                        entered_windows=raw.get("entered_windows", []),
                        completed_windows=raw.get("completed_windows", []),
                        sensex_peak_mtm=float(raw.get("sensex_peak_mtm", 0.0)),
                        sensex_locked_profit=raw.get("sensex_locked_profit"),
                        locked_out=raw.get("locked_out", {}),
                        logs=raw.get("logs", []),
                        paper_orders=raw.get("paper_orders", []),
                        mtm_history=mtm_hist,
                        basket=raw.get("basket", []),
                    )
            except Exception as exc:
                logger.warning("Failed to restore strategy state: %s", exc)
        return StrategyState(trading_date=today)

    def _save_state(self) -> None:
        self.state.paper_orders = self.paper_broker.to_dicts()
        payload = {
            "trading_date": self.state.trading_date,
            "legs": [asdict(leg) for leg in self.state.legs],
            "entered_hedges": self.state.entered_hedges,
            "exited_hedges": self.state.exited_hedges,
            "entered_windows": self.state.entered_windows,
            "completed_windows": self.state.completed_windows,
            "sensex_peak_mtm": self.state.sensex_peak_mtm,
            "sensex_locked_profit": self.state.sensex_locked_profit,
            "locked_out": self.state.locked_out,
            "logs": self.state.logs[-250:],
            "paper_orders": self.state.paper_orders[-300:],
            "mtm_history": self.state.mtm_history[-500:],
            "basket": self.state.basket,
        }
        STATE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @staticmethod
    def _seed_mtm_history(legs: List[PositionLeg]) -> List[Dict[str, Any]]:
        """Seed milestone MTM points from existing entry/exit timestamps if history is empty."""
        if not legs:
            return []
        events: List[tuple[str, float]] = []
        entry_times = [leg.entry_time[:5] for leg in legs if leg.entry_time]
        if entry_times:
            events.append((min(entry_times), 0.0))
        closed = sorted(
            [leg for leg in legs if leg.status != "OPEN" and leg.exit_time],
            key=lambda l: l.exit_time,
        )
        running_realized = 0.0
        for leg in closed:
            running_realized = round(running_realized + leg.mtm(), 2)
            events.append((leg.exit_time[:5], running_realized))

        merged: Dict[str, float] = {}
        for t, val in events:
            merged[t] = val
        return [{"time": t, "mtm": merged[t]} for t in sorted(merged.keys())]

    def _record_mtm_mark(self, now: datetime) -> None:
        """Record or update the 1-minute MTM mark (HH:MM) once legs exist."""
        if not self.state.legs:
            return
        minute_key = now.strftime("%H:%M")
        total = self.get_total_mtm()
        hist = self.state.mtm_history
        if hist and hist[-1].get("time") == minute_key:
            hist[-1]["mtm"] = total
        else:
            hist.append({"time": minute_key, "mtm": total})
            if len(hist) > 500:
                self.state.mtm_history = hist[-500:]

    def _log(self, msg: str) -> None:
        ts = datetime.now(IST).strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self.state.logs.append(line)
        if len(self.state.logs) > 250:
            self.state.logs = self.state.logs[-250:]
        logger.info(line)

    def reset_day_state(self) -> None:
        """Reset today's paper orders, positions, and lock state."""
        with self._lock:
            self.state = StrategyState(trading_date=self._today_str())
            self.paper_broker = PaperBroker([])
            self._blocked_slots.clear()
            self._halted_by_auth = False
            self.last_error = ""
            self._log("Strategy day state reset.")
            self._save_state()

    # ------------------------------------------------------------------
    # Background Loop Controls
    # ------------------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._blocked_slots.clear()
            self._halted_by_auth = False
            self.last_error = ""
            self._stop_event.clear()
            self.running = True
            self._log(f"Engine STARTED in {self.settings.trade_mode} mode.")
            self._save_state()
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            if not self.running:
                return
            self._stop_event.set()
            self.running = False
            self._log("Engine STOPPED.")
            self._save_state()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick(execute_strategy=True)
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
                    self._log(f"ERROR in loop: {exc}")
                    self._save_state()
            self._stop_event.wait(2.5)

    # ------------------------------------------------------------------
    # Market Data & Strategy Evaluation
    # ------------------------------------------------------------------
    def get_active_indices_for_today(self, now: Optional[datetime] = None) -> List[IndexStrategyConfig]:
        """Return active IndexStrategyConfig list for today per strategy toggle & weekday schedule."""
        dt = now or datetime.now(IST)
        wd = dt.weekday()

        if self.settings.trade_mode == "PAPER":
            ov = str(self.settings.override_active_index or "AUTO").upper()
            if ov == "BOTH":
                return [INDEX_CONFIGS["NIFTY"], INDEX_CONFIGS["SENSEX"]]
            if ov in INDEX_CONFIGS:
                return [INDEX_CONFIGS[ov]]

        mode = str(getattr(self.settings, "strategy_indices", "AUTO") or "AUTO").upper()
        if mode == "BOTH":
            return [INDEX_CONFIGS["NIFTY"], INDEX_CONFIGS["SENSEX"]] if wd < 5 else []
        if mode in INDEX_CONFIGS:
            return [INDEX_CONFIGS[mode]] if wd < 5 else []

        return [cfg for cfg in INDEX_CONFIGS.values() if wd in cfg.active_weekdays]

    def get_active_index_for_today(self, now: Optional[datetime] = None) -> Optional[IndexStrategyConfig]:
        """Return the primary active index config for today (or None on weekends)."""
        active = self.get_active_indices_for_today(now)
        return active[0] if active else None

    def refresh_market_quotes(self) -> Dict[str, float]:
        """Fetch Nifty & Sensex live/last-close LTPs from Kotak Neo or simulated fallback."""
        with self._lock:
            ltps = self.kotak.fetch_index_ltps()
            if ltps["NIFTY"] > 0 or ltps["SENSEX"] > 0:
                if ltps["NIFTY"] > 0:
                    self.market_ltps["NIFTY"] = ltps["NIFTY"]
                if ltps["SENSEX"] > 0:
                    self.market_ltps["SENSEX"] = ltps["SENSEX"]
                self.feed_source = "KOTAK LIVE FEED" if self.kotak.is_logged_in else "KOTAK QUOTES"
                return dict(self.market_ltps)

            if self.settings.trade_mode == "PAPER" and self.settings.simulated_market_fallback:
                self.market_ltps = self.sim_feed.step()
                self.feed_source = "SIMULATED FEED (Offline Paper)"
            else:
                self.feed_source = "DISCONNECTED"
            return dict(self.market_ltps)

    def tick(self, execute_strategy: bool = True, now_override: Optional[datetime] = None) -> None:
        """Single tick: refresh quotes, sync open leg LTPs & SLs, evaluate schedule & lock/trail."""
        with self._lock:
            if self._squaring_off:
                return
            now = now_override or datetime.now(IST)
            if now.strftime("%Y-%m-%d") != self.state.trading_date:
                self.state = StrategyState(trading_date=now.strftime("%Y-%m-%d"))
                self.paper_broker = PaperBroker([])

            self.last_tick_at = now.strftime("%H:%M:%S IST")
            self.refresh_market_quotes()
            self._update_open_legs_ltp_and_sls(now)

            if not execute_strategy:
                self._record_mtm_mark(now)
                self._save_state()
                return

            if self.settings.trade_mode == "LIVE" and not self.kotak.is_logged_in:
                self.last_error = "LIVE mode requires active Kotak Neo login."
                return

            active_cfgs = self.get_active_indices_for_today(now)
            if not active_cfgs:
                self._record_mtm_mark(now)
                self._save_state()
                return

            for cfg in active_cfgs:
                spot = self.market_ltps.get(cfg.name, 0.0)
                if spot <= 0:
                    continue
                self._evaluate_index_schedule(cfg, spot, now)
                if self._halted_by_auth:
                    break
                if cfg.lock_trail_enabled:
                    self._evaluate_sensex_lock_and_trail(cfg, now)

            self._record_mtm_mark(now)
            self._save_state()

    def _update_open_legs_ltp_and_sls(self, now: datetime) -> None:
        """Update live LTPs on all legs (open and closed) and detect broker/paper SL hits on open legs."""
        all_legs = self.state.legs
        if not all_legs:
            return

        ltp_by_token: Dict[str, float] = {}
        if self.kotak.is_logged_in:
            by_seg: Dict[str, List[str]] = {}
            for leg in all_legs:
                if not leg.token.startswith("SIM_"):
                    by_seg.setdefault(leg.exchange_segment, []).append(leg.token)
            for seg, tokens in by_seg.items():
                ltp_by_token.update(self.kotak.fetch_option_ltps(seg, tokens))

        for leg in all_legs:
            if leg.token in ltp_by_token and ltp_by_token[leg.token] > 0:
                leg.current_ltp = ltp_by_token[leg.token]
            elif (
                leg.token.startswith("SIM_")
                and self.settings.trade_mode == "PAPER"
                and self.settings.simulated_market_fallback
            ):
                cfg = INDEX_CONFIGS[leg.index_name]
                spot = self.market_ltps.get(leg.index_name, 0.0)
                if spot > 0:
                    sim_ltp = self.sim_feed.option_ltp(cfg, spot, leg.strike, leg.option_type, leg.token)
                    leg.current_ltp = sim_ltp
                    ltp_by_token[leg.token] = sim_ltp

        open_legs = [leg for leg in all_legs if leg.status == "OPEN"]
        if not open_legs:
            return

        open_ltps = {leg.token: ltp_by_token[leg.token] for leg in open_legs if leg.token in ltp_by_token}

        if self.settings.trade_mode == "PAPER":
            triggered = self.paper_broker.check_sl_triggers(open_ltps)
            for order in triggered:
                for leg in open_legs:
                    if leg.sl_order_id == order.order_id and leg.status == "OPEN":
                        leg.status = "SL_HIT"
                        leg.exit_time = now.strftime("%H:%M:%S")
                        leg.exit_price = order.fill_price
                        leg.exit_reason = "SL_HIT"
                        self._log(
                            f"[PAPER SL HIT] {leg.trading_symbol} SL @ {leg.exit_price:.2f} "
                            f"(Entry {leg.entry_price:.2f}, MTM ₹{leg.mtm():,.2f})"
                        )
        elif self.kotak.is_logged_in:
            orders = self.kotak.get_order_book()
            order_map = {
                str(o.get("nOrdNo") or o.get("order_id") or ""): o
                for o in orders
            }
            for leg in open_legs:
                if not leg.sl_order_id:
                    continue
                broker_ord = order_map.get(leg.sl_order_id)
                if not broker_ord:
                    continue
                st = str(broker_ord.get("ordSt") or broker_ord.get("status") or "").lower()
                if any(word in st for word in ("complete", "traded", "filled")):
                    fill_px = 0.0
                    for k in ("avgPrc", "flPrc", "prc"):
                        try:
                            val = float(broker_ord.get(k) or 0)
                            if val > 0:
                                fill_px = val
                                break
                        except (TypeError, ValueError):
                            pass
                    leg.status = "SL_HIT"
                    leg.exit_time = now.strftime("%H:%M:%S")
                    leg.exit_price = fill_px or leg.sl_trigger
                    leg.exit_reason = "SL_HIT"
                    self._log(
                        f"[LIVE SL HIT] {leg.trading_symbol} SL @ {leg.exit_price:.2f} "
                        f"(MTM ₹{leg.mtm():,.2f}) — Verify fill in Kotak Neo"
                    )

    def _evaluate_index_schedule(self, cfg: IndexStrategyConfig, spot: float, now: datetime) -> None:
        now_t = now.time()

        # 1. Check any straddle window exits first
        for w in cfg.windows:
            w_key = f"{cfg.name}_{w.index}"
            if w_key in self.state.entered_windows and w_key not in self.state.completed_windows:
                if now_t >= w.end:
                    self._square_off_window(cfg, w, now)
                    self.state.completed_windows.append(w_key)

        # 2. Check hedge exit time (15:17) -> square off any remaining positions for this index
        if now_t >= cfg.hedge_exit:
            if self.state.entered_hedges.get(cfg.name) and not self.state.exited_hedges.get(cfg.name):
                self._square_off_index(cfg, now, reason="HEDGE_EXIT")
                self.state.exited_hedges[cfg.name] = True
            return

        if self.state.locked_out.get(cfg.name):
            return

        # 3. Hedge entry (09:16 - 15:17, no stoploss)
        hedge_slot = f"HEDGE_{cfg.name}"
        if now_t >= cfg.hedge_entry and not self.state.entered_hedges.get(cfg.name) and hedge_slot not in self._blocked_slots:
            self._enter_hedge(cfg, spot, now)
            if self._halted_by_auth:
                return

        # 4. Straddle window entries
        for w in cfg.windows:
            w_key = f"{cfg.name}_{w.index}"
            if w_key in self.state.entered_windows or w_key in self._blocked_slots:
                continue
            if w.start <= now_t < w.end:
                self._enter_straddle_window(cfg, w, spot, now)
                if self._halted_by_auth:
                    return

    def _selected_expiry_for(self, cfg: IndexStrategyConfig) -> Optional[date]:
        """Return user-selected expiry date for NIFTY or SENSEX (or None for near weekly)."""
        exp_val = self.settings.nifty_expiry if cfg.name == "NIFTY" else self.settings.sensex_expiry
        if not exp_val:
            return None
        try:
            chosen = date.fromisoformat(exp_val)
            if chosen >= datetime.now(IST).date():
                return chosen
        except ValueError:
            pass
        return None

    def get_expiries(self, index_name: str = "NIFTY") -> tuple[List[str], str]:
        """Return (list of YYYY-MM-DD expiry strings, source label) for NIFTY or SENSEX."""
        with self._lock:
            cfg = INDEX_CONFIGS[index_name.upper()]
            kotak_exp = self.kotak.get_available_expiries(cfg)
            if kotak_exp:
                return [d.isoformat() for d in kotak_exp], "Kotak Scrip Master"
            sim_exp = self.sim_feed.get_available_expiries(cfg)
            return [d.isoformat() for d in sim_exp], "Estimated Weekly Dates"

    def get_nifty_expiries(self) -> tuple[List[str], str]:
        """Return (list of YYYY-MM-DD expiry strings, source label) for NIFTY."""
        return self.get_expiries("NIFTY")

    def get_sensex_expiries(self) -> tuple[List[str], str]:
        """Return (list of YYYY-MM-DD expiry strings, source label) for SENSEX."""
        return self.get_expiries("SENSEX")

    def get_option_chain(
        self,
        index_name: str,
        expiry_str: str,
        strikes_each_side: int = 10,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Build option chain centered on ATM for NIFTY or SENSEX at the given expiry (cached 3s)."""
        cfg = INDEX_CONFIGS[index_name.upper()]
        now_ts = pytime.time()
        cache_key = f"{cfg.name}_{expiry_str}_{strikes_each_side}_{self.kotak.is_logged_in}"
        if not force and cache_key in self._oc_cache:
            ts, cached = self._oc_cache[cache_key]
            if (now_ts - ts) < 3.0:
                return cached

        today = datetime.now(IST).date()
        try:
            exp_date = date.fromisoformat(expiry_str) if expiry_str else None
        except ValueError:
            exp_date = None

        spot = self.market_ltps.get(cfg.name, 0.0)
        if spot <= 0:
            spot = self.sim_feed.nifty_spot if cfg.name == "NIFTY" else self.sim_feed.sensex_spot
        atm = nearest_atm_strike(spot, cfg.strike_step)
        strikes = [atm + k * cfg.strike_step for k in range(-strikes_each_side, strikes_each_side + 1)]

        contracts = self.kotak.get_option_chain_contracts(cfg, expiry=exp_date)
        by_key: Dict[tuple[int, str], OptionContract] = {
            (int(round(c.strike)), c.option_type.upper()): c for c in contracts
        }

        tokens_to_fetch: List[str] = []
        for s in strikes:
            for opt in ("CE", "PE"):
                c = by_key.get((s, opt))
                if c:
                    tokens_to_fetch.append(c.token)

        quote_map: Dict[str, Dict[str, float]] = {}
        if tokens_to_fetch:
            quote_map = self.kotak.fetch_option_quotes_all(cfg.fo_segment, tokens_to_fetch)

        has_real_quotes = any(q.get("ltp", 0.0) > 0 for q in quote_map.values())
        use_sim_fallback = (
            not has_real_quotes
            and not self.kotak.is_logged_in
            and self.settings.trade_mode == "PAPER"
            and self.settings.simulated_market_fallback
        )

        rows: List[Dict[str, Any]] = []
        total_ce_oi = 0.0
        total_pe_oi = 0.0
        total_ce_oi_chg = 0.0
        total_pe_oi_chg = 0.0
        atm_straddle_prem = 0.0

        for s in strikes:
            ce_c = by_key.get((s, "CE"))
            pe_c = by_key.get((s, "PE"))

            if ce_c and ce_c.token in quote_map:
                ce_q = quote_map[ce_c.token]
            elif use_sim_fallback:
                sim_ce = ce_c or self.sim_feed.build_contract(cfg, s, "CE", expiry=exp_date)
                sim_ltp = self.sim_feed.option_ltp(cfg, spot, s, "CE", sim_ce.token)
                ce_q = {
                    "ltp": sim_ltp,
                    "bid": round_to_tick(max(0.05, sim_ltp - 0.10), 0.05),
                    "ask": round_to_tick(sim_ltp + 0.10, 0.05),
                    "bid_qty": 0.0,
                    "ask_qty": 0.0,
                    "change": 0.0,
                    "per_change": 0.0,
                    "oi": 0.0,
                    "oi_change": 0.0,
                    "volume": 0.0,
                }
            else:
                ce_q = {"ltp": 0.0, "bid": 0.0, "ask": 0.0, "bid_qty": 0.0, "ask_qty": 0.0, "change": 0.0, "per_change": 0.0, "oi": 0.0, "oi_change": 0.0, "volume": 0.0}

            if pe_c and pe_c.token in quote_map:
                pe_q = quote_map[pe_c.token]
            elif use_sim_fallback:
                sim_pe = pe_c or self.sim_feed.build_contract(cfg, s, "PE", expiry=exp_date)
                sim_ltp = self.sim_feed.option_ltp(cfg, spot, s, "PE", sim_pe.token)
                pe_q = {
                    "ltp": sim_ltp,
                    "bid": round_to_tick(max(0.05, sim_ltp - 0.10), 0.05),
                    "ask": round_to_tick(sim_ltp + 0.10, 0.05),
                    "bid_qty": 0.0,
                    "ask_qty": 0.0,
                    "change": 0.0,
                    "per_change": 0.0,
                    "oi": 0.0,
                    "oi_change": 0.0,
                    "volume": 0.0,
                }
            else:
                pe_q = {"ltp": 0.0, "bid": 0.0, "ask": 0.0, "bid_qty": 0.0, "ask_qty": 0.0, "change": 0.0, "per_change": 0.0, "oi": 0.0, "oi_change": 0.0, "volume": 0.0}

            total_ce_oi += ce_q["oi"]
            total_pe_oi += pe_q["oi"]
            total_ce_oi_chg += ce_q["oi_change"]
            total_pe_oi_chg += pe_q["oi_change"]
            if s == atm:
                atm_straddle_prem = round(ce_q["ltp"] + pe_q["ltp"], 2)

            rows.append(
                {
                    "strike": s,
                    "is_atm": s == atm,
                    "ce_symbol": ce_c.trading_symbol if ce_c else "",
                    "pe_symbol": pe_c.trading_symbol if pe_c else "",
                    "ce_ltp": ce_q["ltp"],
                    "ce_bid": ce_q.get("bid", 0.0),
                    "ce_ask": ce_q.get("ask", 0.0),
                    "ce_bid_qty": ce_q.get("bid_qty", 0.0),
                    "ce_ask_qty": ce_q.get("ask_qty", 0.0),
                    "ce_chg_pct": ce_q["per_change"],
                    "ce_oi": ce_q["oi"],
                    "ce_oi_chg": ce_q["oi_change"],
                    "ce_vol": ce_q["volume"],
                    "pe_ltp": pe_q["ltp"],
                    "pe_bid": pe_q.get("bid", 0.0),
                    "pe_ask": pe_q.get("ask", 0.0),
                    "pe_bid_qty": pe_q.get("bid_qty", 0.0),
                    "pe_ask_qty": pe_q.get("ask_qty", 0.0),
                    "pe_chg_pct": pe_q["per_change"],
                    "pe_oi": pe_q["oi"],
                    "pe_oi_chg": pe_q["oi_change"],
                    "pe_vol": pe_q["volume"],
                }
            )

        # Compute Black-76 IV & Delta using ATM put-call parity forward
        now_dt = datetime.now(IST)
        if exp_date:
            exp_dt = datetime.combine(exp_date, time(15, 30), tzinfo=IST)
            mins_rem = max(60.0, (exp_dt - now_dt).total_seconds() / 60.0)
        else:
            mins_rem = 24.0 * 60.0
        t_years = mins_rem / (365.0 * 24.0 * 60.0)

        atm_row_match = next((r for r in rows if r["is_atm"]), None)
        if atm_row_match and atm_row_match["ce_ltp"] > 0 and atm_row_match["pe_ltp"] > 0:
            fwd = atm + atm_row_match["ce_ltp"] - atm_row_match["pe_ltp"]
        else:
            fwd = spot

        atm_iv_pct = 14.0
        if atm_row_match and atm_row_match["ce_ltp"] > 0:
            atm_iv_pct, _ = _solve_iv_and_delta(fwd, atm, t_years, atm_row_match["ce_ltp"], True, 0.14)
        fallback_vol = max(0.05, atm_iv_pct / 100.0)

        for r in rows:
            ce_iv, ce_delta = _solve_iv_and_delta(fwd, r["strike"], t_years, r["ce_ltp"], True, fallback_vol)
            pe_iv, pe_delta = _solve_iv_and_delta(fwd, r["strike"], t_years, r["pe_ltp"], False, fallback_vol)
            r["ce_iv"] = ce_iv
            r["ce_delta"] = ce_delta
            r["pe_iv"] = pe_iv
            r["pe_delta"] = pe_delta

        pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 0.0
        max_pain = atm
        if total_ce_oi > 0 or total_pe_oi > 0:
            def _pain(k: int) -> float:
                return sum(
                    max(0, k - r["strike"]) * r["ce_oi"] + max(0, r["strike"] - k) * r["pe_oi"]
                    for r in rows
                )
            max_pain = min((r["strike"] for r in rows), key=_pain)

        dte = (exp_date - today).days if exp_date else 0
        payload = {
            "index_name": cfg.name,
            "expiry": expiry_str,
            "dte": max(0, dte),
            "spot": round(spot, 2),
            "atm": atm,
            "straddle_prem": atm_straddle_prem,
            "pcr": pcr,
            "max_pain": max_pain,
            "total_ce_oi": total_ce_oi,
            "total_pe_oi": total_pe_oi,
            "total_ce_oi_chg": total_ce_oi_chg,
            "total_pe_oi_chg": total_pe_oi_chg,
            "rows": rows,
        }
        self._oc_cache[cache_key] = (now_ts, payload)
        return payload

    def get_nifty_option_chain(
        self,
        expiry_str: str,
        strikes_each_side: int = 10,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Build NIFTY option chain centered on ATM for the given expiry (cached 3s)."""
        return self.get_option_chain("NIFTY", expiry_str, strikes_each_side=strikes_each_side, force=force)

    def get_sensex_option_chain(
        self,
        expiry_str: str,
        strikes_each_side: int = 10,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Build SENSEX option chain centered on ATM for the given expiry (cached 3s)."""
        return self.get_option_chain("SENSEX", expiry_str, strikes_each_side=strikes_each_side, force=force)

    def _resolve_atm_contract_and_ltp(
        self, cfg: IndexStrategyConfig, spot: float, strike: int, option_type: str
    ) -> tuple[Optional[OptionContract], float]:
        target_expiry = self._selected_expiry_for(cfg)
        if self.kotak.is_logged_in:
            contract = self.kotak.find_contract(cfg, strike, option_type, expiry=target_expiry)
            if contract:
                ltps = self.kotak.fetch_option_ltps(cfg.fo_segment, [contract.token])
                ltp = ltps.get(contract.token, 0.0)
                if ltp > 0:
                    return contract, ltp
                self._log(
                    f"WARNING: Kotak returned no LTP for {contract.trading_symbol} (token {contract.token})."
                )
            else:
                self._log(
                    f"WARNING: Kotak scrip master had no match for {cfg.name} {strike} {option_type}."
                )

        if (
            not self.kotak.is_logged_in
            and self.settings.trade_mode == "PAPER"
            and self.settings.simulated_market_fallback
        ):
            contract = self.sim_feed.build_contract(cfg, strike, option_type, expiry=target_expiry)
            ltp = self.sim_feed.option_ltp(cfg, spot, strike, option_type, contract.token)
            return contract, ltp
        return None, 0.0

    def _resolve_hedge_contract_and_ltp(
        self, cfg: IndexStrategyConfig, spot: float, atm_strike: int, option_type: str
    ) -> tuple[Optional[OptionContract], float]:
        target_expiry = self._selected_expiry_for(cfg)
        hedge_mode = (
            self.settings.nifty_hedge_mode if cfg.name == "NIFTY" else self.settings.sensex_hedge_mode
        )
        hedge_val = (
            self.settings.nifty_hedge_value if cfg.name == "NIFTY" else self.settings.sensex_hedge_value
        )

        if self.kotak.is_logged_in:
            contract, ltp = self.kotak.find_hedge_contract(
                cfg, atm_strike, option_type, hedge_mode, hedge_val, expiry=target_expiry
            )
            if contract and ltp > 0:
                return contract, ltp
            self._log(
                f"WARNING: Could not fetch Kotak hedge LTP for {cfg.name} {option_type} "
                f"(contract={contract.trading_symbol if contract else 'None'}, ltp={ltp})."
            )

        if (
            not self.kotak.is_logged_in
            and self.settings.trade_mode == "PAPER"
            and self.settings.simulated_market_fallback
        ):
            return self.sim_feed.find_hedge_contract(
                cfg, spot, atm_strike, option_type, hedge_mode, hedge_val, expiry=target_expiry
            )
        return None, 0.0

    def _lots_for_index(self, cfg: IndexStrategyConfig) -> int:
        return self.settings.nifty_lots if cfg.name == "NIFTY" else self.settings.sensex_lots

    def _enter_hedge(self, cfg: IndexStrategyConfig, spot: float, now: datetime) -> None:
        atm = nearest_atm_strike(spot, cfg.strike_step)
        lots = self._lots_for_index(cfg)
        self._log(f"Entering {cfg.name} Hedge Buy (Spot {spot:.2f}, ATM {atm})...")

        entered_any = False
        for opt_type in ("CE", "PE"):
            contract, ltp = self._resolve_hedge_contract_and_ltp(cfg, spot, atm, opt_type)
            if not contract or ltp <= 0:
                self._log(f"Could not resolve {cfg.name} {opt_type} hedge contract/LTP.")
                continue

            qty = lots * contract.lot_size
            res = self._place_entry_limit(contract, "B", qty, ltp, tag=f"{cfg.name.lower()}_hedge")
            if not res.success:
                self._log(f"Hedge BUY failed for {contract.trading_symbol}: {res.message}")
                if self._handle_order_rejection(f"HEDGE_{cfg.name}", res.message):
                    return
                continue

            fill_px = res.avg_price if res.avg_price > 0 else ltp
            leg = PositionLeg(
                leg_id=uuid.uuid4().hex[:10],
                index_name=cfg.name,
                role="HEDGE",
                window_index=0,
                option_type=opt_type,
                strike=contract.strike,
                trading_symbol=contract.trading_symbol,
                token=contract.token,
                exchange_segment=contract.exchange_segment,
                side="BUY",
                quantity=qty,
                entry_time=now.strftime("%H:%M:%S"),
                entry_price=fill_px,
                current_ltp=fill_px,
                sl_trigger=0.0,
                entry_order_id=res.order_id,
                expiry=contract.expiry.isoformat(),
            )
            self.state.legs.append(leg)
            entered_any = True
            self._log(
                f"HEDGE BUY {contract.trading_symbol} x{qty} @ {fill_px:.2f} (No SL)"
            )

        if entered_any:
            self.state.entered_hedges[cfg.name] = True

    def _enter_straddle_window(
        self, cfg: IndexStrategyConfig, window: TimeWindow, spot: float, now: datetime
    ) -> None:
        atm = nearest_atm_strike(spot, cfg.strike_step)
        lots = self._lots_for_index(cfg)
        w_key = f"{cfg.name}_{window.index}"
        self._log(
            f"Entering {cfg.name} Straddle Window #{window.index} ({window.label}) | Spot {spot:.2f} | ATM {atm}"
        )

        # 1. Resolve both CE & PE contracts and fresh LTPs before placing any order
        resolved: List[tuple[str, OptionContract, float, int]] = []
        for opt_type in ("CE", "PE"):
            contract, ltp = self._resolve_atm_contract_and_ltp(cfg, spot, atm, opt_type)
            if not contract or ltp <= 0:
                self._log(f"Straddle skipped: could not resolve {cfg.name} ATM {atm} {opt_type}.")
                return
            resolved.append((opt_type, contract, ltp, lots * contract.lot_size))

        # 2. Submit both CE and PE entry orders back-to-back (no wait gap in LIVE mode)
        is_live = self.settings.trade_mode == "LIVE"
        submitted: List[tuple[str, OptionContract, float, int, OrderResult]] = []
        for opt_type, contract, ltp, qty in resolved:
            res = self._place_entry_limit(
                contract,
                "S",
                qty,
                ltp,
                tag=f"{cfg.name.lower()}_w{window.index}",
                poll_fill=not is_live,
            )
            if not res.success:
                self._log(f"Short entry failed for {contract.trading_symbol}: {res.message}")
                # If first leg was already placed live, clean it up so no naked single leg remains
                for prev_opt, prev_c, prev_ltp, prev_qty, prev_res in submitted:
                    self._abort_single_leg_entry(prev_c, prev_qty, prev_ltp, prev_res.order_id, f"{opt_type} failed")
                self._handle_order_rejection(w_key, res.message)
                return
            submitted.append((opt_type, contract, ltp, qty, res))

        # 3. In LIVE mode, verify & chase both orders so neither sits unfilled in open orders
        final_legs: List[tuple[str, OptionContract, float, int, OrderResult, float]] = []
        if is_live:
            fill_outcomes: List[tuple[str, OptionContract, float, int, OrderResult, bool, float, str, str]] = []
            for opt_type, contract, ltp, qty, res in submitted:
                ok_fill, avg_px, fill_state, fill_reason = self.kotak.wait_and_chase_limit_order(
                    order_id=res.order_id,
                    exchange_segment=contract.exchange_segment,
                    token=contract.token,
                    transaction_type="S",
                    quantity=qty,
                    fallback_ltp=ltp,
                    max_wait_sec=5.0,
                )
                fill_outcomes.append((opt_type, contract, ltp, qty, res, ok_fill, avg_px, fill_state, fill_reason))

            if not all(x[5] for x in fill_outcomes):
                for opt_type, contract, ltp, qty, res, ok_fill, avg_px, fill_state, fill_reason in fill_outcomes:
                    if not ok_fill:
                        if fill_state == "OPEN_UNFILLED":
                            self.kotak.cancel_order(res.order_id)
                        self._log(
                            f"[STRADDLE ABORT] {contract.trading_symbol} entry unfilled/rejected "
                            f"({fill_state}: {fill_reason})."
                        )
                    else:
                        self._abort_single_leg_entry(
                            contract, qty, avg_px if avg_px > 0 else ltp, res.order_id, "pair leg unfilled", already_filled=True
                        )
                self._blocked_slots.add(w_key)
                return

            for opt_type, contract, ltp, qty, res, _, avg_px, _, _ in fill_outcomes:
                fill_px = avg_px if avg_px > 0 else ltp
                final_legs.append((opt_type, contract, ltp, qty, res, fill_px))
        else:
            for opt_type, contract, ltp, qty, res in submitted:
                fill_px = res.avg_price if res.avg_price > 0 else ltp
                final_legs.append((opt_type, contract, ltp, qty, res, fill_px))

        # 4. Both legs filled: place resting broker SLs and record positions
        entered_any = False
        for opt_type, contract, _, qty, res, fill_px in final_legs:
            sl_trigger = round_to_tick(fill_px * (1.0 + cfg.straddle_sl_pct), 0.05)
            sl_res = self._place_sl(
                contract,
                "B",
                qty,
                sl_trigger,
                tag=f"{cfg.name.lower()}_sl_w{window.index}",
            )
            if not sl_res.success:
                self._log(
                    f"WARNING: Broker SL order failed for {contract.trading_symbol}: {sl_res.message}"
                )

            leg = PositionLeg(
                leg_id=uuid.uuid4().hex[:10],
                index_name=cfg.name,
                role="STRADDLE",
                window_index=window.index,
                option_type=opt_type,
                strike=contract.strike,
                trading_symbol=contract.trading_symbol,
                token=contract.token,
                exchange_segment=contract.exchange_segment,
                side="SELL",
                quantity=qty,
                entry_time=now.strftime("%H:%M:%S"),
                entry_price=fill_px,
                current_ltp=fill_px,
                sl_trigger=sl_trigger,
                sl_order_id=sl_res.order_id if sl_res.success else "",
                entry_order_id=res.order_id,
                expiry=contract.expiry.isoformat(),
            )
            self.state.legs.append(leg)
            entered_any = True
            self._log(
                f"SHORT {contract.trading_symbol} x{qty} @ {fill_px:.2f} | "
                f"SL {int(cfg.straddle_sl_pct * 100)}% -> {sl_trigger:.2f} (Ord: {leg.sl_order_id or 'ERR'})"
            )

        if entered_any:
            self.state.entered_windows.append(w_key)

    def _abort_single_leg_entry(
        self,
        contract: OptionContract,
        qty: int,
        ref_ltp: float,
        order_id: str,
        reason: str,
        already_filled: bool = False,
    ) -> None:
        """Cancel or square off a lone filled leg so a straddle never runs single-legged."""
        if self.settings.trade_mode != "LIVE":
            return
        if not already_filled and order_id:
            st, avg_px, _ = self.kotak._inspect_order_in_book(order_id)
            if st == "OPEN":
                self.kotak.cancel_order(order_id)
                st2, avg_px2, _ = self.kotak._inspect_order_in_book(order_id)
                if st2 != "FILLED":
                    self._log(f"[STRADDLE ABORT] Cancelled unpaired open leg {contract.trading_symbol} ({reason}).")
                    return
                ref_ltp = avg_px2 or ref_ltp
            elif st != "FILLED":
                return
            else:
                ref_ltp = avg_px or ref_ltp

        live_ltp = self.kotak.fetch_option_ltps(contract.exchange_segment, [contract.token]).get(contract.token, 0.0)
        cover_ref = live_ltp or ref_ltp
        if self.settings.exit_order_type == "MKT":
            cov = self._place_market(contract, "B", qty, cover_ref, tag="abort_unpaired")
        else:
            cov = self.kotak.place_limit_order(
                exchange_segment=contract.exchange_segment,
                trading_symbol=contract.trading_symbol,
                transaction_type="B",
                quantity=qty,
                limit_price=compute_marketable_limit_price(
                    cover_ref, "B", buffer_pct=6.0, min_buffer_pts=1.0
                ),
                product=self.settings.product_type,
                tag="abort_unpaired",
            )
        self._log(
            f"[STRADDLE ABORT] Squared off unpaired leg {contract.trading_symbol} x{qty} "
            f"({reason}) -> {'OK ' + cov.order_id if cov.success else cov.message}"
        )

    def _handle_order_rejection(self, slot_key: str, err_msg: str) -> bool:
        """Stop infinite retries on rejected orders; halt engine immediately on 100008 unauthorized."""
        self._blocked_slots.add(slot_key)
        lowered = err_msg.lower()
        if "100008" in lowered or "unauthorized" in lowered:
            self.last_error = (
                "Kotak order rejected (100008 unauthorized). Whitelist your Public IPv4 in Kotak Neo "
                "(More → Trade API → Add IP), then Logout & Login again before restarting."
            )
            self._log(f"HALTING ENGINE: {self.last_error}")
            self._halted_by_auth = True
            self._stop_event.set()
            self.running = False
            return True
        return False

    def _square_off_window(self, cfg: IndexStrategyConfig, window: TimeWindow, now: datetime) -> None:
        self._log(f"Exit time reached for {cfg.name} Window #{window.index} ({window.label}). Squaring off...")
        for leg in self.state.legs:
            if (
                leg.index_name == cfg.name
                and leg.role == "STRADDLE"
                and leg.window_index == window.index
                and leg.status == "OPEN"
            ):
                self._close_leg(leg, now, reason="WINDOW_EXIT")

    def _square_off_index(self, cfg: IndexStrategyConfig, now: datetime, reason: str) -> None:
        self._log(f"Squaring off ALL open {cfg.name} positions ({reason})...")
        open_legs = [
            leg for leg in self.state.legs if leg.index_name == cfg.name and leg.status == "OPEN"
        ]
        short_legs = [leg for leg in open_legs if leg.side == "SELL"]
        hedge_legs = [leg for leg in open_legs if leg.side != "SELL"]
        for leg in short_legs:
            self._close_leg(leg, now, reason=reason)
        gap = max(0.0, float(self.settings.square_off_hedge_delay_sec))
        if short_legs and hedge_legs and gap > 0:
            self._log(
                f"Exited {len(short_legs)} {cfg.name} short leg(s). Waiting {gap:.1f}s before exiting "
                f"{len(hedge_legs)} hedge leg(s) for margin release..."
            )
            self._save_state()
            pytime.sleep(gap)
            now = datetime.now(IST)
        for leg in hedge_legs:
            if leg.status == "OPEN":
                self._close_leg(leg, now, reason=reason)

    def square_off_all(self, reason: str = "MANUAL_EXIT") -> None:
        """Manually exit short legs first, wait configured gap, then exit hedge legs."""
        gap = max(0.0, float(self.settings.square_off_hedge_delay_sec))
        need_delay = False
        hedge_count = 0

        try:
            with self._lock:
                self._squaring_off = True
                now = datetime.now(IST)
                if [leg for leg in self.state.legs if leg.status == "OPEN"]:
                    self._update_open_legs_ltp_and_sls(now)
                open_legs = [leg for leg in self.state.legs if leg.status == "OPEN"]
                if not open_legs:
                    self._log("Square off requested, no open legs found.")
                    self._save_state()
                    return

                short_legs = [leg for leg in open_legs if leg.side == "SELL"]
                hedge_legs = [leg for leg in open_legs if leg.side != "SELL"]

                for leg in short_legs:
                    self._close_leg(leg, now, reason=reason)

                if not hedge_legs:
                    self._save_state()
                    return

                hedge_count = len(hedge_legs)
                if short_legs and gap > 0:
                    need_delay = True
                    self._log(
                        f"Exited {len(short_legs)} short leg(s). Waiting {gap:.1f}s before exiting "
                        f"{hedge_count} hedge leg(s) for margin release..."
                    )
                    self._save_state()
                else:
                    for leg in hedge_legs:
                        if leg.status == "OPEN":
                            self._close_leg(leg, now, reason=reason)
                    self._save_state()
                    return

            if need_delay:
                pytime.sleep(gap)
                with self._lock:
                    now2 = datetime.now(IST)
                    self._update_open_legs_ltp_and_sls(now2)
                    rem_hedges = [
                        leg for leg in self.state.legs
                        if leg.status == "OPEN" and leg.side != "SELL"
                    ]
                    for leg in rem_hedges:
                        self._close_leg(leg, now2, reason=reason)
                    self._save_state()
        finally:
            with self._lock:
                self._squaring_off = False

    def _close_leg(self, leg: PositionLeg, now: datetime, reason: str) -> None:
        # 1. In LIVE mode, check if resting broker SL already filled before covering (avoid double-buying)
        if leg.sl_order_id and self.settings.trade_mode == "LIVE":
            orders = self.kotak.get_order_book()
            for o in orders:
                oid = str(o.get("nOrdNo") or o.get("order_id") or "")
                if oid == leg.sl_order_id:
                    st = str(o.get("ordSt") or o.get("status") or "").lower()
                    if any(word in st for word in ("complete", "traded", "filled")):
                        fill_px = 0.0
                        for k in ("avgPrc", "flPrc", "prc"):
                            try:
                                val = float(o.get(k) or 0)
                                if val > 0:
                                    fill_px = val
                                    break
                            except (TypeError, ValueError):
                                pass
                        leg.status = "SL_HIT"
                        leg.exit_time = now.strftime("%H:%M:%S")
                        leg.exit_price = fill_px or leg.sl_trigger
                        leg.exit_reason = "SL_HIT"
                        self._log(
                            f"[LIVE SL ALREADY FILLED] {leg.trading_symbol} @ {leg.exit_price:.2f} "
                            "— skipped cover order to avoid double-buying. Verify fill in Kotak Neo."
                        )
                        return

        # 2. Cancel pending broker/paper SL order first
        if leg.sl_order_id:
            if self.settings.trade_mode == "LIVE":
                ok, msg = self.kotak.cancel_order(leg.sl_order_id)
            else:
                ok, msg = self.paper_broker.cancel_order(leg.sl_order_id)
            self._log(f"Cancel SL {leg.sl_order_id}: {msg}")

        # 3. Place opposite exit order (Limit L by default for Kotak Live, or MKT if configured)
        exit_side = "B" if leg.side == "SELL" else "S"
        exit_ltp = leg.current_ltp if leg.current_ltp > 0 else leg.entry_price
        contract = OptionContract(
            underlying=leg.index_name,
            exchange_segment=leg.exchange_segment,
            token=leg.token,
            trading_symbol=leg.trading_symbol,
            option_type=leg.option_type,
            strike=leg.strike,
            expiry=now.date(),
            lot_size=leg.quantity,
        )
        is_live = self.settings.trade_mode == "LIVE"
        if self.settings.exit_order_type == "MKT":
            res = self._place_market(
                contract, exit_side, leg.quantity, exit_ltp, tag=f"exit_{reason.lower()}"
            )
        else:
            res = self._place_entry_limit(
                contract,
                exit_side,
                leg.quantity,
                exit_ltp,
                tag=f"exit_{reason.lower()}",
                poll_fill=not is_live,
            )
        if is_live and not res.success:
            self._log(
                f"[LIVE EXIT FAILED] {leg.trading_symbol} ({reason}, {self.settings.exit_order_type}): "
                f"{res.message or 'Order rejected or no order ID returned'}"
            )
            return
        fill_px = res.avg_price if (res.success and res.avg_price > 0) else exit_ltp
        if is_live and self.settings.exit_order_type != "MKT":
            ok_fill, avg_px, fill_state, fill_reason = self.kotak.wait_and_chase_limit_order(
                order_id=res.order_id,
                exchange_segment=leg.exchange_segment,
                token=leg.token,
                transaction_type=exit_side,
                quantity=leg.quantity,
                fallback_ltp=exit_ltp,
                max_wait_sec=3.0,
            )
            if not ok_fill:
                leg.exit_order_id = res.order_id
                self._log(
                    f"[LIVE EXIT {fill_state}] {leg.trading_symbol} (Ord: {res.order_id}): "
                    f"{fill_reason or 'Check Kotak order book'}"
                )
                return
            if avg_px > 0:
                fill_px = avg_px
        leg.status = "EXITED"
        leg.exit_time = now.strftime("%H:%M:%S")
        leg.exit_price = fill_px
        leg.exit_order_id = res.order_id
        leg.exit_reason = reason
        self._log(
            f"CLOSED {leg.trading_symbol} ({reason}, {self.settings.exit_order_type}) @ {fill_px:.2f} | MTM ₹{leg.mtm():,.2f}"
        )

    def _evaluate_sensex_lock_and_trail(self, cfg: IndexStrategyConfig, now: datetime) -> None:
        """For every Rs 2,000 Sensex MTM profit, lock Rs 1,000 profit floor."""
        sensex_legs = [leg for leg in self.state.legs if leg.index_name == "SENSEX"]
        if not sensex_legs or self.state.locked_out.get("SENSEX"):
            return

        open_sensex = [leg for leg in sensex_legs if leg.status == "OPEN"]
        if not open_sensex:
            return

        current_mtm = self.get_index_mtm("SENSEX")
        if current_mtm > self.state.sensex_peak_mtm:
            self.state.sensex_peak_mtm = round(current_mtm, 2)

        step = self.settings.sensex_lock_step
        lock_amt = self.settings.sensex_lock_amount
        if step > 0 and self.state.sensex_peak_mtm >= step:
            milestones = int(self.state.sensex_peak_mtm // step)
            new_floor = round(milestones * lock_amt, 2)
            if self.state.sensex_locked_profit is None or new_floor > self.state.sensex_locked_profit:
                self.state.sensex_locked_profit = new_floor
                self._log(
                    f"[SENSEX LOCK & TRAIL] Peak MTM ₹{self.state.sensex_peak_mtm:,.2f} -> "
                    f"Profit Locked at ₹{new_floor:,.2f}"
                )

        if (
            self.state.sensex_locked_profit is not None
            and current_mtm <= self.state.sensex_locked_profit
        ):
            self._log(
                f"[SENSEX LOCK TRIGGERED] Current MTM ₹{current_mtm:,.2f} <= "
                f"Locked ₹{self.state.sensex_locked_profit:,.2f}. Exiting all Sensex positions for the day!"
            )
            self._square_off_index(cfg, now, reason="LOCK_TRAIL")
            self.state.locked_out["SENSEX"] = True

    def _place_entry_limit(
        self,
        contract: OptionContract,
        side: str,
        qty: int,
        ref_ltp: float,
        tag: str,
        poll_fill: bool = True,
    ) -> OrderResult:
        """Place a marketable Limit (L) order for entries."""
        limit_px = compute_marketable_limit_price(
            ref_ltp,
            side,
            buffer_pct=self.settings.entry_limit_buffer_pct,
            min_buffer_pts=self.settings.entry_limit_min_buffer_pts,
        )
        if self.settings.trade_mode == "LIVE":
            return self.kotak.place_limit_order(
                exchange_segment=contract.exchange_segment,
                trading_symbol=contract.trading_symbol,
                transaction_type=side,
                quantity=qty,
                limit_price=limit_px,
                product=self.settings.product_type,
                tag=tag,
                poll_fill=poll_fill,
            )
        return self.paper_broker.place_limit_order(
            exchange_segment=contract.exchange_segment,
            trading_symbol=contract.trading_symbol,
            token=contract.token,
            transaction_type=side,
            quantity=qty,
            limit_price=limit_px,
            fill_price=ref_ltp,
            tag=tag,
        )

    def _place_market(
        self, contract: OptionContract, side: str, qty: int, ref_ltp: float, tag: str
    ) -> OrderResult:
        """Place a Market (MKT) order (used for exits)."""
        if self.settings.trade_mode == "LIVE":
            return self.kotak.place_market_order(
                exchange_segment=contract.exchange_segment,
                trading_symbol=contract.trading_symbol,
                transaction_type=side,
                quantity=qty,
                product=self.settings.product_type,
                tag=tag,
            )
        return self.paper_broker.place_market_order(
            exchange_segment=contract.exchange_segment,
            trading_symbol=contract.trading_symbol,
            token=contract.token,
            transaction_type=side,
            quantity=qty,
            fill_price=ref_ltp,
            tag=tag,
        )

    def _place_sl(
        self, contract: OptionContract, side: str, qty: int, trigger_price: float, tag: str
    ) -> OrderResult:
        if self.settings.trade_mode == "LIVE":
            return self.kotak.place_sl_order(
                exchange_segment=contract.exchange_segment,
                trading_symbol=contract.trading_symbol,
                transaction_type=side,
                quantity=qty,
                trigger_price=trigger_price,
                sl_order_type=self.settings.sl_order_type,
                limit_buffer_pct=self.settings.sl_limit_buffer_pct,
                product=self.settings.product_type,
                tag=tag,
            )
        return self.paper_broker.place_sl_order(
            exchange_segment=contract.exchange_segment,
            trading_symbol=contract.trading_symbol,
            token=contract.token,
            transaction_type=side,
            quantity=qty,
            trigger_price=trigger_price,
            sl_order_type=self.settings.sl_order_type,
            limit_buffer_pct=self.settings.sl_limit_buffer_pct,
            tag=tag,
        )

    # ------------------------------------------------------------------
    # Dashboard Helpers
    # ------------------------------------------------------------------
    def place_manual_option_order(
        self,
        expiry_str: str,
        strike: int,
        option_type: str,
        side: str,
    ) -> tuple[bool, str]:
        """Place a manual 1x configured-lots Limit order from the Option Chain B/S buttons."""
        with self._lock:
            now = datetime.now(IST)
            cfg = INDEX_CONFIGS["NIFTY"]
            opt = option_type.upper()
            tx = side.upper()  # B or S
            try:
                exp_date = date.fromisoformat(expiry_str) if expiry_str else None
            except ValueError:
                exp_date = None

            spot = self.market_ltps.get("NIFTY", 0.0) or self.sim_feed.nifty_spot
            contract: Optional[OptionContract] = None
            ltp = 0.0
            if self.kotak.is_logged_in:
                contract = self.kotak.find_contract(cfg, strike, opt, expiry=exp_date)
                if contract:
                    ltp = self.kotak.fetch_option_ltps(cfg.fo_segment, [contract.token]).get(contract.token, 0.0)
            elif self.settings.trade_mode == "PAPER" and self.settings.simulated_market_fallback:
                contract = self.sim_feed.build_contract(cfg, strike, opt, expiry=exp_date)
                ltp = self.sim_feed.option_ltp(cfg, spot, strike, opt, contract.token)

            if not contract or ltp <= 0:
                msg = f"Manual order failed: could not resolve {strike}{opt} ({expiry_str}) or live LTP."
                self._log(msg)
                return False, msg

            if self.settings.trade_mode == "LIVE" and not self.kotak.is_logged_in:
                return False, "LIVE mode requires Kotak Neo login."

            qty = self.settings.nifty_lots * contract.lot_size
            res = self._place_entry_limit(contract, tx, qty, ltp, tag="oc_manual")
            if not res.success:
                self._log(f"Manual {tx} failed for {contract.trading_symbol}: {res.message}")
                return False, res.message

            fill_px = res.avg_price if res.avg_price > 0 else ltp
            leg = PositionLeg(
                leg_id=uuid.uuid4().hex[:10],
                index_name=cfg.name,
                role="MANUAL",
                window_index=0,
                option_type=opt,
                strike=contract.strike,
                trading_symbol=contract.trading_symbol,
                token=contract.token,
                exchange_segment=contract.exchange_segment,
                side="BUY" if tx == "B" else "SELL",
                quantity=qty,
                entry_time=now.strftime("%H:%M:%S"),
                entry_price=fill_px,
                current_ltp=fill_px,
                entry_order_id=res.order_id,
                expiry=contract.expiry.isoformat(),
            )
            self.state.legs.append(leg)
            self._record_mtm_mark(now)
            msg = f"MANUAL {'BUY' if tx == 'B' else 'SELL'} {contract.trading_symbol} x{qty} @ {fill_px:.2f} ({res.order_id})"
            self._log(msg)
            self._save_state()
            return True, msg

    # ------------------------------------------------------------------
    # Option Chain Basket Builder
    # ------------------------------------------------------------------
    def _resolve_contract_preview(
        self, index_name: str, expiry_str: str, strike: int, option_type: str
    ) -> tuple[Optional[OptionContract], float, float]:
        """Resolve contract + (ltp, chg_pct) for NIFTY or SENSEX basket display."""
        cfg = INDEX_CONFIGS[index_name.upper()]
        opt = option_type.upper()
        try:
            exp_date = date.fromisoformat(expiry_str) if expiry_str else None
        except ValueError:
            exp_date = None

        spot = self.market_ltps.get(cfg.name, 0.0) or (
            self.sim_feed.nifty_spot if cfg.name == "NIFTY" else self.sim_feed.sensex_spot
        )
        contract = self.kotak.find_contract(cfg, strike, opt, expiry=exp_date)
        if contract:
            q_map = self.kotak.fetch_option_quotes_all(cfg.fo_segment, [contract.token])
            q = q_map.get(contract.token, {})
            if float(q.get("ltp", 0.0)) > 0:
                return contract, float(q["ltp"]), float(q.get("per_change", 0.0))

        if not contract and self.settings.trade_mode == "PAPER":
            contract = self.sim_feed.build_contract(cfg, strike, opt, expiry=exp_date)
        if contract and not self.kotak.is_logged_in and self.settings.trade_mode == "PAPER" and self.settings.simulated_market_fallback:
            ltp = self.sim_feed.option_ltp(cfg, spot, strike, opt, contract.token)
            return contract, ltp, 0.0
        return contract, 0.0, 0.0

    def _resolve_nifty_contract_preview(
        self, expiry_str: str, strike: int, option_type: str
    ) -> tuple[Optional[OptionContract], float, float]:
        """Resolve NIFTY contract + (ltp, chg_pct) for basket display."""
        return self._resolve_contract_preview("NIFTY", expiry_str, strike, option_type)

    def add_to_basket(
        self,
        expiry_str: str,
        strike: int,
        option_type: str,
        side: str,
        lots: Optional[int] = None,
        index_name: str = "NIFTY",
    ) -> Dict[str, Any]:
        """Add an option leg to the persistent Basket (from Option Chain hover B/S)."""
        with self._lock:
            cfg = INDEX_CONFIGS[index_name.upper()]
            default_lots = self.settings.nifty_lots if cfg.name == "NIFTY" else self.settings.sensex_lots
            use_lots = max(1, int(lots or default_lots))
            contract, ltp, chg_pct = self._resolve_contract_preview(cfg.name, expiry_str, strike, option_type)
            lot_size = contract.lot_size if contract else cfg.default_lot_size
            item = {
                "id": uuid.uuid4().hex[:8],
                "index_name": cfg.name,
                "side": side.upper(),  # B or S
                "strike": int(strike),
                "option_type": option_type.upper(),  # CE or PE
                "expiry": expiry_str or (contract.expiry.isoformat() if contract else ""),
                "lots": use_lots,
                "lot_size": lot_size,
                "ltp": round(ltp, 2),
                "chg_pct": round(chg_pct, 2),
                "auto_limit": True,
                "custom_price": round(ltp, 2),
                "symbol": contract.trading_symbol if contract else f"{cfg.name} {strike}{option_type.upper()}",
            }
            self.state.basket.append(item)
            self._save_state()
            return item

    def update_basket_item(self, item_id: str, **updates: Any) -> None:
        """Update fields of a basket item (side, strike, option_type, expiry, lots, custom_price)."""
        with self._lock:
            for item in self.state.basket:
                if item.get("id") == item_id:
                    re_resolve = any(k in updates for k in ("strike", "option_type", "expiry"))
                    item.update(updates)
                    if re_resolve:
                        idx_name = str(item.get("index_name") or "NIFTY").upper()
                        c, ltp, chg = self._resolve_contract_preview(
                            idx_name,
                            str(item.get("expiry", "")),
                            int(item.get("strike", 0)),
                            str(item.get("option_type", "CE")),
                        )
                        if c:
                            item["lot_size"] = c.lot_size
                            item["symbol"] = c.trading_symbol
                        if ltp > 0:
                            item["ltp"] = round(ltp, 2)
                            item["chg_pct"] = round(chg, 2)
                            if item.get("auto_limit", True):
                                item["custom_price"] = round(ltp, 2)
                    break
            self._save_state()

    def remove_from_basket(self, item_id: str) -> None:
        with self._lock:
            self.state.basket = [x for x in self.state.basket if x.get("id") != item_id]
            self._save_state()

    def clear_basket(self, index_name: Optional[str] = None) -> None:
        with self._lock:
            if index_name is None:
                self.state.basket = []
            else:
                target = index_name.upper()
                self.state.basket = [
                    x for x in self.state.basket if str(x.get("index_name") or "NIFTY").upper() != target
                ]
            self._save_state()

    def set_all_basket_lots(self, lots: int, index_name: Optional[str] = None) -> None:
        with self._lock:
            use_lots = max(1, int(lots))
            target = index_name.upper() if index_name else None
            for item in self.state.basket:
                if target is None or str(item.get("index_name") or "NIFTY").upper() == target:
                    item["lots"] = use_lots
            self._save_state()

    def refresh_basket_quotes(self, index_name: Optional[str] = None) -> None:
        """Update live LTPs on current basket items."""
        with self._lock:
            if not self.state.basket:
                return
            target = index_name.upper() if index_name else None
            for item in self.state.basket:
                idx_name = str(item.get("index_name") or "NIFTY").upper()
                if target is not None and idx_name != target:
                    continue
                c, ltp, chg = self._resolve_contract_preview(
                    idx_name,
                    str(item.get("expiry", "")),
                    int(item.get("strike", 0)),
                    str(item.get("option_type", "CE")),
                )
                if c:
                    item["symbol"] = c.trading_symbol
                    item["lot_size"] = c.lot_size
                if ltp > 0:
                    item["ltp"] = round(ltp, 2)
                    item["chg_pct"] = round(chg, 2)

    @staticmethod
    def compute_basket_payoff(
        basket: List[Dict[str, Any]],
        spot: float = 0.0,
        dte_days: float = 0.0,
        iv_pct: float = 14.0,
        target_dte_days: Optional[float] = None,
        iv_shift_pct: float = 0.0,
    ) -> Dict[str, Any]:
        """Compute expiry payoff summary, POP, and expiry + T+0 P&L curve for charting."""
        if not basket:
            return {
                "net_premium": 0.0,
                "max_profit": None,
                "max_loss": None,
                "breakevens": [],
                "pop": 0.0,
                "curve": [],
            }

        strikes = sorted({int(x["strike"]) for x in basket})
        ref_spot = float(spot) if spot > 0 else float(sum(strikes) / len(strikes))
        pad = max(2500, int(round(min(strikes) * 0.08)))
        step = 50 if min(strikes) < 50000 else 100
        lo = max(step, int(min(min(strikes), ref_spot) - pad))
        hi = int(max(max(strikes), ref_spot) + pad)
        grid = sorted(set(list(range(lo, hi + 1, step)) + strikes))

        def _item_qty(item: Dict[str, Any]) -> int:
            default_lot = 20 if str(item.get("index_name", "NIFTY")).upper() == "SENSEX" else 65
            return int(item.get("lots", 1)) * int(item.get("lot_size") or default_lot)

        def _payoff_at(s_exp: float) -> float:
            total = 0.0
            for item in basket:
                qty = _item_qty(item)
                k = float(item.get("strike", 0.0))
                prem = float(item.get("ltp") or item.get("custom_price") or 0.0)
                opt = str(item.get("option_type", "CE")).upper()
                intrinsic = max(0.0, s_exp - k) if opt == "CE" else max(0.0, k - s_exp)
                if item.get("side") == "B":
                    total += (intrinsic - prem) * qty
                else:
                    total += (prem - intrinsic) * qty
            return round(total, 2)

        vals = [_payoff_at(s) for s in grid]
        max_p = max(vals)
        min_p = min(vals)

        # Detect unlimited upside/downside slope beyond grid boundaries
        upside_slope = _payoff_at(hi + 1000) - _payoff_at(hi)
        downside_slope = _payoff_at(max(0, lo - 1000)) - _payoff_at(lo)
        unlimited_profit = upside_slope > 1e-3 or downside_slope > 1e-3
        unlimited_loss = upside_slope < -1e-3 or downside_slope < -1e-3

        breakevens: List[int] = []
        for i in range(len(grid) - 1):
            v1, v2 = vals[i], vals[i + 1]
            if v1 == 0:
                breakevens.append(grid[i])
            elif (v1 < 0 < v2) or (v1 > 0 > v2):
                frac = abs(v1) / (abs(v1) + abs(v2))
                breakevens.append(int(round(grid[i] + frac * (grid[i + 1] - grid[i]))))

        net_prem = 0.0
        for item in basket:
            qty = _item_qty(item)
            prem = float(item.get("ltp") or item.get("custom_price") or 0.0)
            net_prem += (-prem if item.get("side") == "B" else prem) * qty

        # Black-76 T+0 / Target P&L curve and Probability of Profit (POP)
        eff_dte = max(0.25, float(dte_days))
        t_rem = eff_dte / 365.0
        t_tgt = max(0.0, float(eff_dte if target_dte_days is None else target_dte_days)) / 365.0
        base_vol = max(0.05, float(iv_pct) / 100.0)
        t_ratio = min(1.0, max(0.0, t_tgt / t_rem)) if t_rem > 1e-6 else 0.0

        leg_models: List[tuple[Dict[str, Any], int, float, bool, float, float, float]] = []
        for item in basket:
            qty = _item_qty(item)
            k = float(item.get("strike", 0.0))
            prem = float(item.get("ltp") or item.get("custom_price") or 0.0)
            is_call = str(item.get("option_type", "CE")).upper() == "CE"
            solved_iv_pct, _ = _solve_iv_and_delta(ref_spot, k, t_rem, prem, is_call, base_vol)
            leg_vol = max(0.03, solved_iv_pct / 100.0)
            mark0 = _black76_price(ref_spot, k, t_rem, leg_vol, is_call)
            entry_adj = prem + (mark0 - prem) * t_ratio
            shifted_vol = max(0.02, leg_vol + float(iv_shift_pct) / 100.0)
            leg_models.append((item, qty, k, is_call, entry_adj, shifted_vol, prem))

        def _target_pnl_at(s_val: float) -> float:
            if t_tgt <= 1e-6:
                return _payoff_at(s_val)
            total = 0.0
            for item, qty, k, is_call, entry_adj, s_vol, _ in leg_models:
                theo = _black76_price(s_val, k, t_tgt, s_vol, is_call)
                if item.get("side") == "B":
                    total += (theo - entry_adj) * qty
                else:
                    total += (entry_adj - theo) * qty
            return round(total, 2)

        # Build ~100-point smooth chart grid anchored around spot + strikes
        chart_span = max(step * 12, int(round(ref_spot * 0.06)))
        c_lo = max(step, int(min(min(strikes), ref_spot) - chart_span // 2))
        c_hi = int(max(max(strikes), ref_spot) + chart_span // 2)
        c_step = max(step, ((c_hi - c_lo) // 90 // step) * step or step)
        chart_pts = sorted(set(list(range(c_lo, c_hi + 1, c_step)) + strikes + [int(round(ref_spot))]))
        curve = [
            {
                "spot": float(s),
                "expiry_pnl": _payoff_at(s),
                "target_pnl": _target_pnl_at(s),
            }
            for s in chart_pts
        ]

        # Log-normal Probability of Profit (POP) over expiry payoff
        pop_pct = 0.0
        sigma_t = base_vol * math.sqrt(t_rem)
        if ref_spot > 0 and sigma_t > 1e-6:
            z_lo = -0.5 * sigma_t * sigma_t
            prob_sum = 0.0
            for i in range(len(grid) - 1):
                s1, s2 = grid[i], grid[i + 1]
                s_mid = 0.5 * (s1 + s2)
                if s_mid <= 0:
                    continue
                p1 = _norm_cdf((math.log(s2 / ref_spot) - z_lo) / sigma_t)
                p0 = _norm_cdf((math.log(max(1.0, s1) / ref_spot) - z_lo) / sigma_t)
                if _payoff_at(s_mid) > 0:
                    prob_sum += max(0.0, p1 - p0)
            # Tails beyond [lo, hi]
            if _payoff_at(hi + 1000) > 0:
                prob_sum += max(0.0, 1.0 - _norm_cdf((math.log(hi / ref_spot) - z_lo) / sigma_t))
            if _payoff_at(max(1.0, lo - 1000)) > 0:
                prob_sum += max(0.0, _norm_cdf((math.log(max(1.0, lo) / ref_spot) - z_lo) / sigma_t))
            pop_pct = round(min(99.9, max(0.0, prob_sum * 100.0)), 2)

        return {
            "net_premium": round(net_prem, 2),
            "max_profit": None if unlimited_profit else round(max_p, 2),
            "max_loss": None if unlimited_loss else round(min_p, 2),
            "breakevens": sorted(set(breakevens)),
            "pop": pop_pct,
            "curve": curve,
        }

    def execute_basket(self, clear_on_success: bool = True, index_name: str = "NIFTY") -> tuple[bool, List[str]]:
        """Place Limit orders for all legs of `index_name` in the basket (BUY legs first for margin benefit)."""
        with self._lock:
            cfg = INDEX_CONFIGS[index_name.upper()]
            target_items = [
                it for it in self.state.basket if str(it.get("index_name") or "NIFTY").upper() == cfg.name
            ]
            if not target_items:
                return False, [f"{cfg.name} Basket is empty."]
            if self.settings.trade_mode == "LIVE" and not self.kotak.is_logged_in:
                return False, ["LIVE mode requires Kotak Neo login."]

            now = datetime.now(IST)
            # Execute BUY legs before SELL legs
            ordered = sorted(target_items, key=lambda x: 0 if x.get("side") == "B" else 1)
            messages: List[str] = []
            all_ok = True
            succeeded_ids: set[str] = set()

            for item in ordered:
                tx = str(item.get("side", "B")).upper()
                strike = int(item.get("strike", 0))
                opt = str(item.get("option_type", "CE")).upper()
                exp_str = str(item.get("expiry", ""))
                lots = max(1, int(item.get("lots", 1)))

                contract, live_ltp, _ = self._resolve_contract_preview(cfg.name, exp_str, strike, opt)
                ref_ltp = live_ltp if live_ltp > 0 else float(item.get("ltp") or item.get("custom_price") or 0.0)
                if not contract or ref_ltp <= 0:
                    all_ok = False
                    msg = f"Failed to resolve {strike}{opt} ({exp_str}) or LTP."
                    messages.append(msg)
                    self._log(f"[BASKET] {msg}")
                    continue

                qty = lots * contract.lot_size
                if item.get("auto_limit", True):
                    res = self._place_entry_limit(contract, tx, qty, ref_ltp, tag="oc_basket")
                else:
                    lim_px = round_to_tick(float(item.get("custom_price") or ref_ltp), 0.05)
                    if self.settings.trade_mode == "LIVE":
                        res = self.kotak.place_limit_order(
                            exchange_segment=contract.exchange_segment,
                            trading_symbol=contract.trading_symbol,
                            transaction_type=tx,
                            quantity=qty,
                            limit_price=lim_px,
                            product=self.settings.product_type,
                            tag="oc_basket",
                        )
                    else:
                        res = self.paper_broker.place_limit_order(
                            exchange_segment=contract.exchange_segment,
                            trading_symbol=contract.trading_symbol,
                            token=contract.token,
                            transaction_type=tx,
                            quantity=qty,
                            limit_price=lim_px,
                            fill_price=ref_ltp,
                            tag="oc_basket",
                        )

                if not res.success:
                    all_ok = False
                    msg = f"{tx} {contract.trading_symbol} failed: {res.message}"
                    messages.append(msg)
                    self._log(f"[BASKET] {msg}")
                    continue

                fill_px = res.avg_price if res.avg_price > 0 else ref_ltp
                leg = PositionLeg(
                    leg_id=uuid.uuid4().hex[:10],
                    index_name=cfg.name,
                    role="BASKET",
                    window_index=0,
                    option_type=opt,
                    strike=contract.strike,
                    trading_symbol=contract.trading_symbol,
                    token=contract.token,
                    exchange_segment=contract.exchange_segment,
                    side="BUY" if tx == "B" else "SELL",
                    quantity=qty,
                    entry_time=now.strftime("%H:%M:%S"),
                    entry_price=fill_px,
                    current_ltp=fill_px,
                    entry_order_id=res.order_id,
                    expiry=contract.expiry.isoformat(),
                )
                self.state.legs.append(leg)
                if item.get("id"):
                    succeeded_ids.add(str(item.get("id")))
                msg = f"{'BUY' if tx == 'B' else 'SELL'} {contract.trading_symbol} x{qty} @ {fill_px:.2f} ({res.order_id})"
                messages.append(msg)
                self._log(f"[BASKET] {msg}")

            self._record_mtm_mark(now)
            if clear_on_success and succeeded_ids:
                self.state.basket = [
                    it for it in self.state.basket
                    if str(it.get("id", "")) not in succeeded_ids
                ]
            elif all_ok and clear_on_success:
                self.state.basket = [
                    it for it in self.state.basket
                    if str(it.get("index_name") or "NIFTY").upper() != cfg.name
                ]
            self._save_state()
            return all_ok, messages

    def get_index_mtm(self, index_name: str) -> float:
        with self._lock:
            return round(
                sum(leg.mtm() for leg in self.state.legs if leg.index_name == index_name),
                2,
            )

    def get_total_mtm(self) -> float:
        with self._lock:
            return round(sum(leg.mtm() for leg in self.state.legs), 2)

    def refresh_ip_and_funds(self, force: bool = True) -> None:
        """Refresh cached Public IP and Kotak funds info."""
        with self._lock:
            self.kotak.get_public_ip(force=force)
            if self.kotak.is_logged_in:
                self.kotak.get_funds_info(force=force)

    def get_snapshot(self) -> Dict[str, Any]:
        """Thread-safe snapshot for Streamlit UI rendering."""
        with self._lock:
            now = datetime.now(IST)
            active_cfgs = self.get_active_indices_for_today(now)
            active_names = [c.name for c in active_cfgs]
            nifty_ltp = self.market_ltps.get("NIFTY", 0.0)
            sensex_ltp = self.market_ltps.get("SENSEX", 0.0)
            public_ip, ip_source = self.kotak.get_public_ip(force=False)
            kotak_funds = self.kotak.get_funds_info(force=False)
            nifty_expiries, nifty_exp_source = self.get_nifty_expiries()
            sensex_expiries, sensex_exp_source = self.get_sensex_expiries()
            return {
                "now_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
                "weekday": now.strftime("%A"),
                "active_index": " + ".join(active_names) if active_names else "NONE (Weekend)",
                "active_indices": active_names,
                "strategy_indices": str(getattr(self.settings, "strategy_indices", "AUTO") or "AUTO").upper(),
                "running": self.running,
                "trade_mode": self.settings.trade_mode,
                "kotak_logged_in": self.kotak.is_logged_in,
                "kotak_ucc": self.kotak.ucc,
                "public_ip": public_ip,
                "ip_source": ip_source,
                "kotak_funds": kotak_funds,
                "nifty_expiries": nifty_expiries,
                "nifty_expiry_source": nifty_exp_source,
                "nifty_expiry_selected": self.settings.nifty_expiry or "AUTO (Near Weekly)",
                "sensex_expiries": sensex_expiries,
                "sensex_expiry_source": sensex_exp_source,
                "sensex_expiry_selected": self.settings.sensex_expiry or "AUTO (Near Weekly)",
                "feed_source": self.feed_source,
                "last_tick_at": self.last_tick_at,
                "last_error": self.last_error,
                "nifty_ltp": nifty_ltp,
                "nifty_atm": nearest_atm_strike(nifty_ltp, 50),
                "sensex_ltp": sensex_ltp,
                "sensex_atm": nearest_atm_strike(sensex_ltp, 100),
                "nifty_mtm": self.get_index_mtm("NIFTY"),
                "sensex_mtm": self.get_index_mtm("SENSEX"),
                "total_mtm": self.get_total_mtm(),
                "sensex_peak_mtm": self.state.sensex_peak_mtm,
                "sensex_locked_profit": self.state.sensex_locked_profit,
                "sensex_locked_out": self.state.locked_out.get("SENSEX", False),
                "entered_windows": list(self.state.entered_windows),
                "completed_windows": list(self.state.completed_windows),
                "entered_hedges": dict(self.state.entered_hedges),
                "exited_hedges": dict(self.state.exited_hedges),
                "legs": [asdict(leg) | {"mtm": leg.mtm()} for leg in self.state.legs],
                "basket": [dict(b) for b in self.state.basket],
                "mtm_history": list(self.state.mtm_history),
                "paper_orders": self.paper_broker.to_dicts(),
                "logs": list(reversed(self.state.logs[-100:])),
            }

    def run_backtest(
        self,
        target_date: Optional[date] = None,
        index_choice: str = "BOTH",
        nifty_lots: Optional[int] = None,
        sensex_lots: Optional[int] = None,
        nifty_expiry: Optional[str] = None,
        sensex_expiry: Optional[str] = None,
        use_simulated_fallback: bool = True,
    ) -> Dict[str, Any]:
        """Replay today's (or selected date's) intraday rules over 1-min historical candles."""
        bt_date = target_date or datetime.now(IST).date()
        choice = (index_choice or "BOTH").upper()
        if choice == "BOTH":
            target_cfgs = [INDEX_CONFIGS["NIFTY"], INDEX_CONFIGS["SENSEX"]]
        elif choice == "AUTO":
            target_cfgs = [c for c in INDEX_CONFIGS.values() if bt_date.weekday() in c.active_weekdays]
            if not target_cfgs:
                target_cfgs = [INDEX_CONFIGS["NIFTY"]]
        elif choice in INDEX_CONFIGS:
            target_cfgs = [INDEX_CONFIGS[choice]]
        else:
            target_cfgs = [INDEX_CONFIGS["NIFTY"], INDEX_CONFIGS["SENSEX"]]

        all_legs: List[PositionLeg] = []
        entered_windows: List[str] = []
        completed_windows: List[str] = []
        entered_hedges: Dict[str, bool] = {}
        exited_hedges: Dict[str, bool] = {}
        spot_summary: Dict[str, Dict[str, float]] = {}
        notes: List[str] = []
        mtm_by_min: Dict[str, float] = {}
        kotak_spot_hits = 0
        kotak_opt_hits = 0
        total_opt_series = 0
        sensex_peak_mtm = 0.0
        sensex_locked_profit: Optional[float] = None
        sensex_locked_out = False

        for cfg in target_cfgs:
            use_lots = max(
                1,
                int(
                    (nifty_lots if cfg.name == "NIFTY" else sensex_lots)
                    or (self.settings.nifty_lots if cfg.name == "NIFTY" else self.settings.sensex_lots)
                ),
            )
            exp_override = nifty_expiry if cfg.name == "NIFTY" else sensex_expiry
            try:
                exp_date = date.fromisoformat(exp_override) if exp_override else None
            except ValueError:
                exp_date = None

            raw_spot = self.kotak.fetch_historical_1min_candles(
                cfg.index_segment, cfg.index_quote_symbol, bt_date
            )
            if raw_spot:
                kotak_spot_hits += 1
                spot_map: Dict[str, Dict[str, float]] = {c["hhmm"]: c for c in raw_spot}
            elif use_simulated_fallback:
                spot_map = {}
                base_s = 24520.0 if cfg.name == "NIFTY" else 80540.0
                seed_rng = __import__("random").Random(bt_date.toordinal() + (17 if cfg.name == "NIFTY" else 53))
                cur_t = datetime.combine(bt_date, time(9, 15), tzinfo=IST)
                end_t = datetime.combine(bt_date, time(15, 29), tzinfo=IST)
                step_scale = 9.0 if cfg.name == "NIFTY" else 28.0
                cur_px = base_s
                while cur_t <= end_t:
                    o_px = round(cur_px, 2)
                    d1 = seed_rng.uniform(-step_scale, step_scale)
                    c_px = round(max(1000.0, o_px + d1), 2)
                    h_px = round(max(o_px, c_px) + seed_rng.uniform(0.0, step_scale * 0.4), 2)
                    l_px = round(min(o_px, c_px) - seed_rng.uniform(0.0, step_scale * 0.4), 2)
                    hhmm = cur_t.strftime("%H:%M")
                    spot_map[hhmm] = {"hhmm": hhmm, "open": o_px, "high": h_px, "low": l_px, "close": c_px}
                    cur_px = c_px
                    cur_t += timedelta(minutes=1)
                notes.append(f"{cfg.name}: Kotak 1-min spot unavailable for {bt_date}; used simulated spot path.")
            else:
                notes.append(f"{cfg.name}: No 1-min spot data returned for {bt_date} (holiday or disconnected).")
                continue

            if not spot_map:
                notes.append(f"{cfg.name}: Empty spot candle series for {bt_date}.")
                continue

            ordered_mins = sorted(spot_map.keys())
            spot_summary[cfg.name] = {
                "open": spot_map[ordered_mins[0]]["open"],
                "high": max(spot_map[m]["high"] for m in ordered_mins),
                "low": min(spot_map[m]["low"] for m in ordered_mins),
                "close": spot_map[ordered_mins[-1]]["close"],
            }

            contracts = self.kotak.get_option_chain_contracts(cfg, expiry=exp_date, as_of_date=bt_date)
            by_key: Dict[tuple[int, str], OptionContract] = {
                (int(round(c.strike)), c.option_type.upper()): c for c in contracts
            }
            resolved_exp = contracts[0].expiry if contracts else (exp_date or self.sim_feed.nearest_weekly_expiry(cfg, today=bt_date))

            opt_candle_cache: Dict[str, Dict[str, Dict[str, float]]] = {}

            def _get_opt_candles(contract: OptionContract) -> Dict[str, Dict[str, float]]:
                nonlocal kotak_opt_hits, total_opt_series
                if contract.token in opt_candle_cache:
                    return opt_candle_cache[contract.token]
                total_opt_series += 1
                candles: List[Dict[str, Any]] = []
                if not contract.token.startswith("SIM_"):
                    candles = self.kotak.fetch_historical_1min_candles(cfg.fo_segment, contract.token, bt_date)
                if candles:
                    kotak_opt_hits += 1
                    cmap = {c["hhmm"]: c for c in candles}
                elif use_simulated_fallback:
                    cmap = {}
                    is_call = contract.option_type.upper() == "CE"
                    vol = 0.14
                    for hhmm_m in ordered_mins:
                        s_bar = spot_map[hhmm_m]
                        hh_i, mm_i = int(hhmm_m[:2]), int(hhmm_m[3:])
                        bar_dt = datetime.combine(bt_date, time(hh_i, mm_i), tzinfo=IST)
                        exp_dt = datetime.combine(resolved_exp, time(15, 30), tzinfo=IST)
                        t_yr = max(60.0, (exp_dt - bar_dt).total_seconds()) / (365.0 * 86400.0)
                        op = round_to_tick(max(0.05, _black76_price(s_bar["open"], contract.strike, t_yr, vol, is_call)), 0.05)
                        cl = round_to_tick(max(0.05, _black76_price(s_bar["close"], contract.strike, t_yr, vol, is_call)), 0.05)
                        p_hi = round_to_tick(max(op, cl, _black76_price(s_bar["high"] if is_call else s_bar["low"], contract.strike, t_yr, vol, is_call)), 0.05)
                        p_lo = round_to_tick(max(0.05, min(op, cl, _black76_price(s_bar["low"] if is_call else s_bar["high"], contract.strike, t_yr, vol, is_call))), 0.05)
                        cmap[hhmm_m] = {"hhmm": hhmm_m, "open": op, "high": p_hi, "low": p_lo, "close": cl}
                else:
                    cmap = {}
                opt_candle_cache[contract.token] = cmap
                return cmap

            def _resolve_bt_contract(strike: int, opt_type: str) -> OptionContract:
                c = by_key.get((int(strike), opt_type.upper()))
                if c:
                    return c
                return self.sim_feed.build_contract(cfg, strike, opt_type, expiry=resolved_exp)

            def _entry_bar(cmap: Dict[str, Dict[str, float]], target_hhmm: str) -> Optional[Dict[str, float]]:
                if target_hhmm in cmap:
                    return cmap[target_hhmm]
                # Thin OTM option may print slightly after target minute; accept up to +3 mins
                t_dt = datetime.strptime(target_hhmm, "%H:%M")
                for delta_m in range(1, 4):
                    probe = (t_dt + timedelta(minutes=delta_m)).strftime("%H:%M")
                    if probe in cmap:
                        return cmap[probe]
                prevs = [m for m in sorted(cmap.keys()) if m < target_hhmm]
                return cmap[prevs[-1]] if prevs else None

            idx_legs: List[PositionLeg] = []
            leg_candles: Dict[str, Dict[str, Dict[str, float]]] = {}
            window_by_idx = {w.index: w for w in cfg.windows}

            # 1. Hedge Buy at 09:16
            hedge_hhmm = cfg.hedge_entry.strftime("%H:%M")
            hedge_spot_bar = _entry_bar(spot_map, hedge_hhmm)
            if hedge_spot_bar:
                h_spot = hedge_spot_bar["open"]
                h_atm = nearest_atm_strike(h_spot, cfg.strike_step)
                h_mode = self.settings.nifty_hedge_mode if cfg.name == "NIFTY" else self.settings.sensex_hedge_mode
                h_val = self.settings.nifty_hedge_value if cfg.name == "NIFTY" else self.settings.sensex_hedge_value
                h_exp_dt = datetime.combine(resolved_exp, time(15, 30), tzinfo=IST)
                h_bar_dt = datetime.combine(bt_date, cfg.hedge_entry, tzinfo=IST)
                h_tyr = max(60.0, (h_exp_dt - h_bar_dt).total_seconds()) / (365.0 * 86400.0)

                for opt_type in ("CE", "PE"):
                    if h_mode == "STRIKE_OFFSET":
                        steps = int(round(h_val))
                        h_strike = h_atm + steps * cfg.strike_step if opt_type == "CE" else h_atm - steps * cfg.strike_step
                        h_contract = _resolve_bt_contract(h_strike, opt_type)
                    else:
                        # Narrow to 3 candidates nearest target premium via Black-76, then pick best at 09:16 candle
                        is_c = opt_type == "CE"
                        cands = []
                        for stp in range(2, 46):
                            sk = h_atm + stp * cfg.strike_step if is_c else h_atm - stp * cfg.strike_step
                            theo = _black76_price(h_spot, sk, h_tyr, 0.14, is_c)
                            cands.append((abs(theo - h_val), sk))
                        cands.sort()
                        best_c = None
                        best_diff = float("inf")
                        for _, sk in cands[:3]:
                            cand_c = _resolve_bt_contract(sk, opt_type)
                            cand_map = _get_opt_candles(cand_c)
                            cand_bar = _entry_bar(cand_map, hedge_hhmm)
                            if cand_bar and cand_bar["open"] > 0:
                                diff = abs(cand_bar["open"] - h_val)
                                if diff < best_diff:
                                    best_diff = diff
                                    best_c = cand_c
                        h_contract = best_c or _resolve_bt_contract(cands[0][1], opt_type)

                    h_cmap = _get_opt_candles(h_contract)
                    hbar = _entry_bar(h_cmap, hedge_hhmm)
                    if hbar and hbar["open"] > 0:
                        epx = round_to_tick(hbar["open"], 0.05)
                        leg = PositionLeg(
                            leg_id=uuid.uuid4().hex[:10],
                            index_name=cfg.name,
                            role="HEDGE",
                            window_index=0,
                            option_type=opt_type,
                            strike=h_contract.strike,
                            trading_symbol=h_contract.trading_symbol,
                            token=h_contract.token,
                            exchange_segment=h_contract.exchange_segment,
                            side="BUY",
                            quantity=use_lots * h_contract.lot_size,
                            entry_time=f"{hedge_hhmm}:00",
                            entry_price=epx,
                            current_ltp=epx,
                            sl_trigger=0.0,
                            entry_order_id=f"BT-{cfg.name[0]}H{opt_type}",
                            expiry=h_contract.expiry.isoformat(),
                        )
                        idx_legs.append(leg)
                        leg_candles[leg.leg_id] = h_cmap
                        entered_hedges[cfg.name] = True

            # 2. Schedule ATM Straddles for each window
            for w in cfg.windows:
                w_start = w.start.strftime("%H:%M")
                if w_start > ordered_mins[-1]:
                    continue
                sbar = _entry_bar(spot_map, w_start)
                if not sbar:
                    continue
                w_spot = sbar["open"]
                w_atm = nearest_atm_strike(w_spot, cfg.strike_step)
                w_key = f"{cfg.name}_{w.index}"
                w_entered = False
                for opt_type in ("CE", "PE"):
                    sc = _resolve_bt_contract(w_atm, opt_type)
                    scmap = _get_opt_candles(sc)
                    obar = _entry_bar(scmap, w_start)
                    if not obar or obar["open"] <= 0:
                        continue
                    epx = round_to_tick(obar["open"], 0.05)
                    sl_trig = round_to_tick(epx * (1.0 + cfg.straddle_sl_pct), 0.05)
                    leg = PositionLeg(
                        leg_id=uuid.uuid4().hex[:10],
                        index_name=cfg.name,
                        role="STRADDLE",
                        window_index=w.index,
                        option_type=opt_type,
                        strike=sc.strike,
                        trading_symbol=sc.trading_symbol,
                        token=sc.token,
                        exchange_segment=sc.exchange_segment,
                        side="SELL",
                        quantity=use_lots * sc.lot_size,
                        entry_time=f"{w_start}:00",
                        entry_price=epx,
                        current_ltp=epx,
                        sl_trigger=sl_trig,
                        sl_order_id=f"BT-SL-{cfg.name[0]}{w.index}{opt_type}",
                        entry_order_id=f"BT-{cfg.name[0]}W{w.index}{opt_type}",
                        expiry=sc.expiry.isoformat(),
                    )
                    idx_legs.append(leg)
                    leg_candles[leg.leg_id] = scmap
                    w_entered = True
                if w_entered:
                    entered_windows.append(w_key)

            # 3. Minute-by-minute replay (09:16 .. EOD)
            hedge_exit_hhmm = cfg.hedge_exit.strftime("%H:%M")
            lock_step = self.settings.sensex_lock_step
            lock_amount = self.settings.sensex_lock_amount
            for hhmm in ordered_mins:
                if hhmm < hedge_hhmm:
                    continue
                for leg in idx_legs:
                    if leg.entry_time[:5] > hhmm or leg.status != "OPEN":
                        continue
                    bar = leg_candles.get(leg.leg_id, {}).get(hhmm)
                    if bar and bar["close"] > 0:
                        leg.current_ltp = round_to_tick(bar["close"], 0.05)

                    if leg.role == "STRADDLE":
                        w = window_by_idx[leg.window_index]
                        w_end = w.end.strftime("%H:%M")
                        if hhmm < w_end:
                            if bar and bar["high"] >= leg.sl_trigger > 0:
                                fill = bar["open"] if bar["open"] >= leg.sl_trigger else leg.sl_trigger
                                leg.exit_price = round_to_tick(fill, 0.05)
                                leg.current_ltp = leg.exit_price
                                leg.exit_time = f"{hhmm}:00"
                                leg.exit_reason = "SL_HIT"
                                leg.status = "SL_HIT"
                        else:
                            fill = bar["open"] if (bar and bar["open"] > 0) else leg.current_ltp
                            leg.exit_price = round_to_tick(fill, 0.05)
                            leg.current_ltp = leg.exit_price
                            leg.exit_time = f"{hhmm}:00"
                            leg.exit_reason = "WINDOW_EXIT"
                            leg.status = "EXITED"
                            w_key = f"{cfg.name}_{w.index}"
                            if w_key not in completed_windows:
                                completed_windows.append(w_key)
                    elif leg.role == "HEDGE" and hhmm >= hedge_exit_hhmm:
                        fill = bar["open"] if (bar and bar["open"] > 0) else leg.current_ltp
                        leg.exit_price = round_to_tick(fill, 0.05)
                        leg.current_ltp = leg.exit_price
                        leg.exit_time = f"{hhmm}:00"
                        leg.exit_reason = "HEDGE_EXIT"
                        leg.status = "EXITED"
                        exited_hedges[cfg.name] = True

                # Check SENSEX Lock & Trail at this minute
                active_idx_legs = [l for l in idx_legs if l.entry_time[:5] <= hhmm]
                cur_idx_mtm = round(sum(l.mtm() for l in active_idx_legs), 2)
                if cfg.lock_trail_enabled and not sensex_locked_out:
                    if cur_idx_mtm > sensex_peak_mtm:
                        sensex_peak_mtm = cur_idx_mtm
                        if lock_step > 0 and sensex_peak_mtm >= lock_step:
                            steps_reached = int(sensex_peak_mtm // lock_step)
                            new_lock = round(steps_reached * lock_amount, 2)
                            if sensex_locked_profit is None or new_lock > sensex_locked_profit:
                                sensex_locked_profit = new_lock
                    if sensex_locked_profit is not None and cur_idx_mtm <= sensex_locked_profit:
                        sensex_locked_out = True
                        for leg in idx_legs:
                            if leg.status == "OPEN" and leg.entry_time[:5] <= hhmm:
                                leg.exit_price = leg.current_ltp
                                leg.exit_time = f"{hhmm}:00"
                                leg.exit_reason = "LOCK_TRAIL_EXIT"
                                leg.status = "EXITED"
                        for w in cfg.windows:
                            wk = f"{cfg.name}_{w.index}"
                            if wk in entered_windows and wk not in completed_windows:
                                completed_windows.append(wk)
                        exited_hedges[cfg.name] = True

                # Keep completed_windows synced if both legs hit SL before window end
                for w in cfg.windows:
                    wk = f"{cfg.name}_{w.index}"
                    if wk in entered_windows and wk not in completed_windows:
                        w_legs = [l for l in idx_legs if l.role == "STRADDLE" and l.window_index == w.index]
                        if w_legs and all(l.status != "OPEN" for l in w_legs):
                            if hhmm >= w.end.strftime("%H:%M"):
                                completed_windows.append(wk)

                mtm_by_min[hhmm] = round(mtm_by_min.get(hhmm, 0.0) + round(sum(l.mtm() for l in active_idx_legs), 2), 2)

            all_legs.extend(idx_legs)

        leg_dicts = [asdict(l) | {"mtm": l.mtm()} for l in all_legs]
        nifty_mtm = round(sum(l["mtm"] for l in leg_dicts if l["index_name"] == "NIFTY"), 2)
        sensex_mtm = round(sum(l["mtm"] for l in leg_dicts if l["index_name"] == "SENSEX"), 2)
        total_mtm = round(nifty_mtm + sensex_mtm, 2)
        mtm_history = [{"time": t, "mtm": m} for t, m in sorted(mtm_by_min.items())]

        if kotak_spot_hits > 0 and kotak_opt_hits == total_opt_series and total_opt_series > 0:
            data_src = "KOTAK 1-MIN HISTORICAL"
        elif kotak_spot_hits > 0 or kotak_opt_hits > 0:
            data_src = f"MIXED (Kotak {kotak_opt_hits}/{total_opt_series} options + Fallback)"
        else:
            data_src = "SIMULATED (Offline Fallback)"

        return {
            "date": bt_date.isoformat(),
            "weekday": bt_date.strftime("%A"),
            "data_source": data_src,
            "active_indices": [c.name for c in target_cfgs],
            "active_index": " + ".join(c.name for c in target_cfgs),
            "spot_summary": spot_summary,
            "legs": leg_dicts,
            "mtm_history": mtm_history,
            "nifty_mtm": nifty_mtm,
            "sensex_mtm": sensex_mtm,
            "total_mtm": total_mtm,
            "entered_windows": entered_windows,
            "completed_windows": completed_windows,
            "entered_hedges": entered_hedges,
            "exited_hedges": exited_hedges,
            "sensex_peak_mtm": round(sensex_peak_mtm, 2),
            "sensex_locked_profit": sensex_locked_profit,
            "sensex_locked_out": sensex_locked_out,
            "notes": notes,
        }
