"""Starlette + Uvicorn web server for Darshan Straddle (Nifty & Sensex Algo)."""

from __future__ import annotations

import csv
import io
import os
import threading
import webbrowser
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import dotenv_values, load_dotenv
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from config import BASE_DIR, CACHE_DIR, INDEX_CONFIGS, IST, TimeWindow
from strategy_engine import StraddleEngine

STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)

engine = StraddleEngine()
_backtest_lock = threading.Lock()
_last_backtest: Optional[Dict[str, Any]] = None


# ------------------------------------------------------------------
# Helpers (Window P/L, Schedule, CSV Export, Settings Serialization)
# ------------------------------------------------------------------
def _compute_window_pnl_rows(legs: List[Dict[str, Any]], snap: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Compute separate P/L rows for Hedge (Win 0) and each Straddle Window (1..N)."""
    active_list = [idx for idx in (snap.get("active_indices") or []) if idx in INDEX_CONFIGS]
    traded_list = [
        str(l.get("index_name", "")).upper()
        for l in legs
        if str(l.get("index_name", "")).upper() in INDEX_CONFIGS
    ]
    target_indices = [idx for idx in ("NIFTY", "SENSEX") if idx in set(active_list + traded_list)]
    if not target_indices:
        single = snap.get("active_index", "")
        target_indices = [single] if single in INDEX_CONFIGS else ["NIFTY"]
    multi_index = len(target_indices) > 1

    now_t = datetime.now(IST).time()
    entered = set(snap.get("entered_windows", []))
    completed = set(snap.get("completed_windows", []))
    rows: List[Dict[str, Any]] = []

    for idx_name in target_indices:
        cfg = INDEX_CONFIGS[idx_name]
        locked_out = cfg.name == "SENSEX" and bool(snap.get("sensex_locked_out"))

        def _window_stats(win_idx: int, cur_idx: str = cfg.name) -> Tuple[float, float, float, bool]:
            win_legs = [
                l for l in legs if int(l.get("window_index", -1)) == win_idx and l.get("index_name") == cur_idx
            ]
            if not win_legs:
                return 0.0, 0.0, 0.0, False
            ce = round(sum(float(l.get("mtm", 0.0)) for l in win_legs if str(l.get("option_type", "")).upper() == "CE"), 2)
            pe = round(sum(float(l.get("mtm", 0.0)) for l in win_legs if str(l.get("option_type", "")).upper() == "PE"), 2)
            return ce, pe, round(ce + pe, 2), True

        h_ce, h_pe, h_tot, h_has = _window_stats(0)
        h_status = (
            "EXITED"
            if snap.get("exited_hedges", {}).get(cfg.name)
            else ("ACTIVE" if snap.get("entered_hedges", {}).get(cfg.name) else ("LOCKED_OUT" if locked_out else "UPCOMING"))
        )
        rows.append(
            {
                "index_name": cfg.name,
                "win_index": 0,
                "label": f"{cfg.name} Hedge (Win #0)",
                "time_slot": f"{cfg.hedge_entry.strftime('%H:%M')} - {cfg.hedge_exit.strftime('%H:%M')}",
                "ce_pnl": h_ce,
                "pe_pnl": h_pe,
                "total_pnl": h_tot,
                "has_trades": h_has,
                "status": h_status,
            }
        )

        for w in cfg.windows:
            key = f"{cfg.name}_{w.index}"
            if key in completed:
                status = "COMPLETED"
            elif key in entered:
                status = "ACTIVE"
            elif locked_out:
                status = "LOCKED_OUT"
            elif now_t >= w.end:
                status = "MISSED / PAST"
            else:
                status = "UPCOMING"
            ce, pe, tot, has_tr = _window_stats(w.index)
            rows.append(
                {
                    "index_name": cfg.name,
                    "win_index": w.index,
                    "label": f"{cfg.name} Window #{w.index}" if multi_index else f"Window #{w.index}",
                    "time_slot": w.label,
                    "ce_pnl": ce,
                    "pe_pnl": pe,
                    "total_pnl": tot,
                    "has_trades": has_tr,
                    "status": status,
                }
            )
    return rows


def _build_windows_rows(index_name: str, snap: Dict[str, Any]) -> List[Dict[str, str]]:
    cfg = INDEX_CONFIGS[index_name]
    now_t = datetime.now(IST).time()
    entered = set(snap.get("entered_windows", []))
    completed = set(snap.get("completed_windows", []))
    locked_out = index_name == "SENSEX" and bool(snap.get("sensex_locked_out"))

    rows = [
        {
            "type": "HEDGE (BUY)",
            "window": f"{cfg.hedge_entry.strftime('%H:%M')} - {cfg.hedge_exit.strftime('%H:%M')}",
            "sl_rule": "No Stoploss",
            "status": (
                "EXITED"
                if snap.get("exited_hedges", {}).get(index_name)
                else ("ACTIVE" if snap.get("entered_hedges", {}).get(index_name) else ("LOCKED_OUT" if locked_out else "UPCOMING"))
            ),
        }
    ]
    for w in cfg.windows:
        key = f"{index_name}_{w.index}"
        if key in completed:
            status = "COMPLETED"
        elif key in entered:
            status = "ACTIVE"
        elif locked_out:
            status = "LOCKED_OUT"
        elif now_t >= w.end:
            status = "MISSED / PAST"
        else:
            status = "UPCOMING"
        rows.append(
            {
                "type": f"STRADDLE #{w.index} (SELL)",
                "window": w.label,
                "sl_rule": f"{int(cfg.straddle_sl_pct * 100)}% per leg (Broker SL)",
                "status": status,
            }
        )
    return rows


def _build_legs_csv(legs: List[Dict[str, Any]], snap: Dict[str, Any]) -> str:
    """Serialize Strategy Legs, per-window P/L, and Total P/L into CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Index",
            "Role",
            "Win#",
            "Symbol",
            "Option Type",
            "Expiry",
            "Side",
            "Qty",
            "Entry Time",
            "Entry Price",
            "Exit Time",
            "Exit Price",
            "LTP",
            "SL Trigger",
            "SL Order ID",
            "Status",
            "Exit Reason",
            "MTM (INR)",
        ]
    )
    for leg in legs:
        writer.writerow(
            [
                leg.get("index_name", ""),
                leg.get("role", ""),
                leg.get("window_index", ""),
                leg.get("trading_symbol", ""),
                leg.get("option_type", ""),
                leg.get("expiry", ""),
                leg.get("side", ""),
                leg.get("quantity", ""),
                leg.get("entry_time", ""),
                f"{float(leg.get('entry_price') or 0.0):.2f}",
                leg.get("exit_time") or "",
                f"{float(leg.get('exit_price') or 0.0):.2f}" if float(leg.get("exit_price") or 0.0) > 0 else "",
                f"{float(leg.get('current_ltp') or 0.0):.2f}",
                f"{float(leg.get('sl_trigger') or 0.0):.2f}" if float(leg.get("sl_trigger") or 0.0) > 0 else "",
                leg.get("sl_order_id", ""),
                leg.get("status", ""),
                leg.get("exit_reason", ""),
                f"{float(leg.get('mtm') or 0.0):.2f}",
            ]
        )

    call_mtm = round(sum(float(l.get("mtm", 0.0)) for l in legs if l.get("option_type") == "CE"), 2)
    put_mtm = round(sum(float(l.get("mtm", 0.0)) for l in legs if l.get("option_type") == "PE"), 2)
    total_mtm = round(sum(float(l.get("mtm", 0.0)) for l in legs), 2)

    writer.writerow([])
    writer.writerow(["Summary", "Window / Category", "Time Slot", "CALL P/L (INR)", "PUT P/L (INR)", "Total P/L (INR)", "Status"])
    for r in _compute_window_pnl_rows(legs, snap):
        writer.writerow(
            [
                "WINDOW_PNL",
                r["label"],
                r["time_slot"],
                f"{r['ce_pnl']:.2f}" if r["has_trades"] else "0.00",
                f"{r['pe_pnl']:.2f}" if r["has_trades"] else "0.00",
                f"{r['total_pnl']:.2f}" if r["has_trades"] else "0.00",
                r["status"],
            ]
        )
    writer.writerow(["TOTAL", "ALL LEGS", "", f"{call_mtm:.2f}", f"{put_mtm:.2f}", f"{total_mtm:.2f}", ""])
    return buf.getvalue()


def _serialize_settings() -> Dict[str, Any]:
    s = engine.settings
    return {
        "trade_mode": s.trade_mode,
        "strategy_indices": s.strategy_indices,
        "product_type": s.product_type,
        "exit_order_type": s.exit_order_type,
        "entry_limit_buffer_pct": s.entry_limit_buffer_pct,
        "entry_limit_min_buffer_pts": s.entry_limit_min_buffer_pts,
        "sl_order_type": s.sl_order_type,
        "sl_limit_buffer_pct": s.sl_limit_buffer_pct,
        "nifty_lots": s.nifty_lots,
        "sensex_lots": s.sensex_lots,
        "nifty_expiry": s.nifty_expiry,
        "sensex_expiry": s.sensex_expiry,
        "nifty_hedge_mode": s.nifty_hedge_mode,
        "nifty_hedge_value": s.nifty_hedge_value,
        "sensex_hedge_mode": s.sensex_hedge_mode,
        "sensex_hedge_value": s.sensex_hedge_value,
        "sensex_lock_step": s.sensex_lock_step,
        "sensex_lock_amount": s.sensex_lock_amount,
        "square_off_hedge_delay_sec": s.square_off_hedge_delay_sec,
        "override_active_index": s.override_active_index,
        "simulated_market_fallback": s.simulated_market_fallback,
    }


def _read_env_credentials() -> Dict[str, str]:
    """Read Kotak credentials fresh from .env (with process env fallback)."""
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=True)
    disk = dotenv_values(env_file) if env_file.exists() else {}

    def _get(key: str, default: str = "") -> str:
        val = disk.get(key)
        if val is None or not str(val).strip():
            val = os.getenv(key, default)
        return str(val or default).strip()

    return {
        "consumer_key": _get("KOTAK_CONSUMER_KEY"),
        "mobile_number": _get("KOTAK_MOBILE_NUMBER"),
        "ucc": _get("KOTAK_UCC"),
        "mpin": _get("KOTAK_MPIN"),
        "totp_secret": _get("KOTAK_TOTP_SECRET"),
        "environment": _get("KOTAK_ENVIRONMENT", "prod") or "prod",
    }


def _is_today_cache_file(path: Path, today_str: str) -> bool:
    return today_str in path.name


def _get_cache_stats() -> Dict[str, Any]:
    """Return count and total MB size of past (pre-today) files inside CACHE_DIR."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    past_files = [
        p for p in CACHE_DIR.iterdir()
        if p.is_file() and not _is_today_cache_file(p, today_str)
    ]
    total_bytes = 0
    for p in past_files:
        try:
            total_bytes += p.stat().st_size
        except OSError:
            pass
    return {
        "files": len(past_files),
        "size_mb": round(total_bytes / (1024 * 1024), 1),
    }


def _full_state_payload(refresh_quotes: bool = False) -> Dict[str, Any]:
    if refresh_quotes and not engine.running:
        if engine.kotak.is_logged_in:
            engine.tick(execute_strategy=False)
        else:
            engine.refresh_market_quotes()
    snap = engine.get_snapshot()
    snap["window_pnl_rows"] = _compute_window_pnl_rows(snap["legs"], snap)
    snap["schedules"] = {
        "NIFTY": _build_windows_rows("NIFTY", snap),
        "SENSEX": _build_windows_rows("SENSEX", snap),
    }
    snap["settings"] = _serialize_settings()
    snap["last_login_time"] = (
        engine.kotak.last_login_time.strftime("%H:%M:%S IST")
        if engine.kotak.last_login_time
        else ""
    )
    snap["kotak_env"] = engine.kotak.environment
    snap["cache_stats"] = _get_cache_stats()
    creds = _read_env_credentials()
    snap["env_info"] = {
        "consumer_key": creds["consumer_key"],
        "mobile_number": creds["mobile_number"],
        "ucc": creds["ucc"],
        "mpin": creds["mpin"],
        "totp_secret": creds["totp_secret"],
        "environment": creds["environment"],
        "has_consumer_key": bool(creds["consumer_key"]),
        "has_mpin": bool(creds["mpin"]),
        "has_totp_secret": bool(creds["totp_secret"]),
    }
    with _backtest_lock:
        if _last_backtest is not None:
            snap["backtest"] = _last_backtest
    return snap


# ------------------------------------------------------------------
# Route Handlers
# ------------------------------------------------------------------
async def home(_: Request) -> Response:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-store"},
    )


async def api_snapshot(request: Request) -> JSONResponse:
    refresh = request.query_params.get("refresh", "1") != "0"
    data = await run_in_threadpool(_full_state_payload, refresh)
    return JSONResponse(data)


async def api_env_credentials(_: Request) -> JSONResponse:
    """Fast, lock-free endpoint to read Kotak credentials directly from .env."""
    creds = await run_in_threadpool(_read_env_credentials)
    return JSONResponse(
        {
            "ok": True,
            "env_info": {
                "consumer_key": creds["consumer_key"],
                "mobile_number": creds["mobile_number"],
                "ucc": creds["ucc"],
                "mpin": creds["mpin"],
                "totp_secret": creds["totp_secret"],
                "environment": creds["environment"],
                "has_consumer_key": bool(creds["consumer_key"]),
                "has_mpin": bool(creds["mpin"]),
                "has_totp_secret": bool(creds["totp_secret"]),
            },
        }
    )


async def api_login(request: Request) -> JSONResponse:
    body = await request.json()
    creds = _read_env_credentials()
    ck = str(body.get("consumer_key") or "").strip() or creds["consumer_key"]
    mob = str(body.get("mobile_number") or "").strip() or creds["mobile_number"]
    ucc = str(body.get("ucc") or "").strip() or creds["ucc"]
    mpin = str(body.get("mpin") or "").strip() or creds["mpin"]
    totp_code = str(body.get("totp_code") or "").strip()
    totp_secret = str(body.get("totp_secret") or "").strip() or creds["totp_secret"]
    env = str(body.get("environment") or creds["environment"] or "prod").strip()

    def _do_login() -> Dict[str, Any]:
        ok, msg = engine.kotak.login(
            consumer_key=ck,
            mobile_number=mob,
            ucc=ucc,
            mpin=mpin,
            totp_code=totp_code,
            totp_secret=totp_secret,
            environment=env,
        )
        return {
            "ok": ok,
            "message": msg,
            "kotak_logged_in": engine.kotak.is_logged_in,
            "kotak_ucc": engine.kotak.ucc,
            "last_login_time": (
                engine.kotak.last_login_time.strftime("%H:%M:%S IST")
                if engine.kotak.last_login_time
                else ""
            ),
        }

    result = await run_in_threadpool(_do_login)
    return JSONResponse(result)


async def api_logout(_: Request) -> JSONResponse:
    def _do_logout() -> Dict[str, Any]:
        engine.kotak.logout()
        return _full_state_payload(False)

    snap = await run_in_threadpool(_do_logout)
    return JSONResponse({"ok": True, "snapshot": snap})


async def api_settings(request: Request) -> JSONResponse:
    body = await request.json()

    def _apply() -> Dict[str, Any]:
        s = engine.settings
        if "trade_mode" in body and str(body["trade_mode"]).upper() in ("PAPER", "LIVE"):
            s.trade_mode = str(body["trade_mode"]).upper()
        if "strategy_indices" in body and str(body["strategy_indices"]).upper() in ("AUTO", "NIFTY", "SENSEX", "BOTH"):
            s.strategy_indices = str(body["strategy_indices"]).upper()
        if "product_type" in body and str(body["product_type"]).upper() in ("MIS", "NRML"):
            s.product_type = str(body["product_type"]).upper()
        if "exit_order_type" in body and str(body["exit_order_type"]).upper() in ("L", "MKT"):
            s.exit_order_type = str(body["exit_order_type"]).upper()
        if "entry_limit_buffer_pct" in body:
            s.entry_limit_buffer_pct = max(0.0, min(30.0, float(body["entry_limit_buffer_pct"])))
        if "entry_limit_min_buffer_pts" in body:
            s.entry_limit_min_buffer_pts = max(0.05, min(50.0, float(body["entry_limit_min_buffer_pts"])))
        if "sl_order_type" in body and str(body["sl_order_type"]).upper() in ("SL", "SL-M"):
            s.sl_order_type = str(body["sl_order_type"]).upper()
        if "sl_limit_buffer_pct" in body:
            s.sl_limit_buffer_pct = max(0.5, min(25.0, float(body["sl_limit_buffer_pct"])))
        if "nifty_lots" in body:
            s.nifty_lots = max(1, min(100, int(body["nifty_lots"])))
        if "sensex_lots" in body:
            s.sensex_lots = max(1, min(100, int(body["sensex_lots"])))
        if "nifty_expiry" in body:
            val = body["nifty_expiry"]
            s.nifty_expiry = None if (not val or str(val).startswith("AUTO")) else str(val)
        if "sensex_expiry" in body:
            val = body["sensex_expiry"]
            s.sensex_expiry = None if (not val or str(val).startswith("AUTO")) else str(val)
        if "nifty_hedge_mode" in body and str(body["nifty_hedge_mode"]).upper() in ("STRIKE_OFFSET", "PREMIUM"):
            s.nifty_hedge_mode = str(body["nifty_hedge_mode"]).upper()
        if "nifty_hedge_value" in body:
            s.nifty_hedge_value = max(1.0, min(500.0, float(body["nifty_hedge_value"])))
        if "sensex_hedge_mode" in body and str(body["sensex_hedge_mode"]).upper() in ("STRIKE_OFFSET", "PREMIUM"):
            s.sensex_hedge_mode = str(body["sensex_hedge_mode"]).upper()
        if "sensex_hedge_value" in body:
            s.sensex_hedge_value = max(1.0, min(500.0, float(body["sensex_hedge_value"])))
        if "sensex_lock_step" in body:
            s.sensex_lock_step = max(500.0, min(50000.0, float(body["sensex_lock_step"])))
        if "sensex_lock_amount" in body:
            s.sensex_lock_amount = max(100.0, min(25000.0, float(body["sensex_lock_amount"])))
        if "square_off_hedge_delay_sec" in body:
            s.square_off_hedge_delay_sec = max(0.0, min(60.0, float(body["square_off_hedge_delay_sec"])))
        if "override_active_index" in body and str(body["override_active_index"]).upper() in ("AUTO", "NIFTY", "SENSEX", "BOTH"):
            s.override_active_index = str(body["override_active_index"]).upper()
        if "simulated_market_fallback" in body:
            s.simulated_market_fallback = bool(body["simulated_market_fallback"])
        return _full_state_payload(False)

    snap = await run_in_threadpool(_apply)
    return JSONResponse({"ok": True, "snapshot": snap})


async def api_engine_action(request: Request) -> JSONResponse:
    body = await request.json()
    action = str(body.get("action") or "").lower()

    def _run_action() -> Dict[str, Any]:
        if action == "start":
            engine.start()
        elif action == "stop":
            engine.stop()
        elif action == "tick":
            engine.tick(execute_strategy=True)
        elif action == "square_off":
            engine.square_off_all(reason="MANUAL_EXIT")
        elif action == "reset":
            engine.reset_day_state()
        elif action == "refresh_ip_funds":
            engine.refresh_ip_and_funds(force=True)
        return _full_state_payload(False)

    snap = await run_in_threadpool(_run_action)
    return JSONResponse({"ok": True, "snapshot": snap})


async def api_clear_cache(_: Request) -> JSONResponse:
    """Delete cached scrip CSV files to free disk space (only while engine is stopped)."""
    if engine.running:
        return JSONResponse(
            {"ok": False, "error": "Stop Engine before clearing cache."},
            status_code=400,
        )

    def _clear() -> Dict[str, Any]:
        if engine.running:
            return {"ok": False, "error": "Stop Engine before clearing cache."}
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        deleted = 0
        freed_bytes = 0
        with engine._lock:
            for p in list(CACHE_DIR.iterdir()):
                if p.is_file() and not _is_today_cache_file(p, today_str):
                    try:
                        sz = p.stat().st_size
                        p.unlink()
                        deleted += 1
                        freed_bytes += sz
                    except OSError:
                        pass
            for k in [k for k in list(engine.kotak._scrip_cache.keys()) if today_str not in k]:
                engine.kotak._scrip_cache.pop(k, None)
            for k in [k for k in list(engine.kotak._hist_cache.keys()) if today_str not in k]:
                engine.kotak._hist_cache.pop(k, None)
        return {
            "ok": True,
            "deleted_files": deleted,
            "freed_mb": round(freed_bytes / (1024 * 1024), 1),
            "snapshot": _full_state_payload(False),
        }

    res = await run_in_threadpool(_clear)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def api_option_chain(request: Request) -> JSONResponse:
    idx = str(request.query_params.get("index") or "NIFTY").upper()
    if idx not in INDEX_CONFIGS:
        idx = "NIFTY"
    exp = str(request.query_params.get("expiry") or "").strip()
    strikes = max(4, min(20, int(request.query_params.get("strikes") or 10)))
    force = request.query_params.get("force", "0") == "1"

    def _fetch() -> Dict[str, Any]:
        if force:
            engine.kotak._scrip_cache.clear()
            engine._oc_cache.clear()
        exp_list, exp_src = engine.get_expiries(idx)
        saved = engine.settings.nifty_expiry if idx == "NIFTY" else engine.settings.sensex_expiry
        effective = exp or (saved if (saved in exp_list) else (exp_list[0] if exp_list else ""))
        chain = engine.get_option_chain(idx, effective, strikes_each_side=strikes, force=force)
        return {
            "index_name": idx,
            "expiries": exp_list,
            "expiry_source": exp_src,
            "selected_expiry": saved or "AUTO",
            "effective_expiry": effective,
            "chain": chain,
        }

    payload = await run_in_threadpool(_fetch)
    return JSONResponse(payload)


async def api_basket_add(request: Request) -> JSONResponse:
    body = await request.json()
    idx = str(body.get("index_name") or "NIFTY").upper()
    exp = str(body.get("expiry") or "")
    strike = int(body.get("strike") or 0)
    opt = str(body.get("option_type") or "CE").upper()
    side = str(body.get("side") or "B").upper()
    lots = body.get("lots")

    def _add() -> Dict[str, Any]:
        item = engine.add_to_basket(
            expiry_str=exp,
            strike=strike,
            option_type=opt,
            side=side,
            lots=int(lots) if lots else None,
            index_name=idx,
        )
        return {"ok": True, "item": item, "snapshot": _full_state_payload(False)}

    return JSONResponse(await run_in_threadpool(_add))


async def api_basket_update(request: Request) -> JSONResponse:
    body = await request.json()
    item_id = str(body.pop("item_id", "") or body.pop("id", ""))

    def _upd() -> Dict[str, Any]:
        if item_id:
            engine.update_basket_item(item_id, **body)
        return {"ok": True, "snapshot": _full_state_payload(False)}

    return JSONResponse(await run_in_threadpool(_upd))


async def api_basket_remove(request: Request) -> JSONResponse:
    body = await request.json()
    item_id = str(body.get("item_id") or body.get("id") or "")

    def _rem() -> Dict[str, Any]:
        if item_id:
            engine.remove_from_basket(item_id)
        return {"ok": True, "snapshot": _full_state_payload(False)}

    return JSONResponse(await run_in_threadpool(_rem))


async def api_basket_clear(request: Request) -> JSONResponse:
    body = await request.json()
    idx = body.get("index_name")

    def _clr() -> Dict[str, Any]:
        engine.clear_basket(index_name=str(idx).upper() if idx else None)
        return {"ok": True, "snapshot": _full_state_payload(False)}

    return JSONResponse(await run_in_threadpool(_clr))


async def api_basket_bulk_lots(request: Request) -> JSONResponse:
    body = await request.json()
    lots = max(1, int(body.get("lots") or 1))
    idx = body.get("index_name")

    def _bulk() -> Dict[str, Any]:
        engine.set_all_basket_lots(lots, index_name=str(idx).upper() if idx else None)
        return {"ok": True, "snapshot": _full_state_payload(False)}

    return JSONResponse(await run_in_threadpool(_bulk))


async def api_basket_refresh(request: Request) -> JSONResponse:
    body = await request.json()
    idx = body.get("index_name")

    def _ref() -> Dict[str, Any]:
        engine.refresh_basket_quotes(index_name=str(idx).upper() if idx else None)
        return {"ok": True, "snapshot": _full_state_payload(False)}

    return JSONResponse(await run_in_threadpool(_ref))


async def api_basket_payoff(request: Request) -> JSONResponse:
    body = await request.json()
    idx = str(body.get("index_name") or "NIFTY").upper()
    spot = float(body.get("spot") or 0.0)
    dte_days = float(body.get("dte_days") or 0.0)
    iv_pct = float(body.get("iv_pct") or 14.0)
    target_dte = body.get("target_dte_days")
    iv_shift = float(body.get("iv_shift_pct") or 0.0)

    def _calc() -> Dict[str, Any]:
        items = [
            b
            for b in engine.get_snapshot()["basket"]
            if str(b.get("index_name") or "NIFTY").upper() == idx
        ]
        payoff = engine.compute_basket_payoff(
            items,
            spot=spot,
            dte_days=dte_days,
            iv_pct=iv_pct,
            target_dte_days=float(target_dte) if target_dte is not None else None,
            iv_shift_pct=iv_shift,
        )
        return {"ok": True, "payoff": payoff}

    return JSONResponse(await run_in_threadpool(_calc))


async def api_basket_execute(request: Request) -> JSONResponse:
    body = await request.json()
    idx = str(body.get("index_name") or "NIFTY").upper()

    def _exec() -> Dict[str, Any]:
        ok, msgs = engine.execute_basket(clear_on_success=True, index_name=idx)
        return {"ok": ok, "messages": msgs, "snapshot": _full_state_payload(False)}

    return JSONResponse(await run_in_threadpool(_exec))


async def api_backtest(request: Request) -> JSONResponse:
    body = await request.json()
    date_str = str(body.get("date") or "").strip()
    try:
        bt_date = date.fromisoformat(date_str) if date_str else datetime.now(IST).date()
    except ValueError:
        bt_date = datetime.now(IST).date()
    idx_choice = str(body.get("index_choice") or "BOTH").upper()
    nf_lots = int(body.get("nifty_lots") or engine.settings.nifty_lots)
    sx_lots = int(body.get("sensex_lots") or engine.settings.sensex_lots)

    def _bt() -> Dict[str, Any]:
        global _last_backtest
        res = engine.run_backtest(
            target_date=bt_date,
            index_choice=idx_choice,
            nifty_lots=nf_lots,
            sensex_lots=sx_lots,
            nifty_expiry=engine.settings.nifty_expiry,
            sensex_expiry=engine.settings.sensex_expiry,
            use_simulated_fallback=True,
        )
        res["window_pnl_rows"] = _compute_window_pnl_rows(res["legs"], res)
        with _backtest_lock:
            _last_backtest = res
        return res

    bt_res = await run_in_threadpool(_bt)
    return JSONResponse({"ok": True, "backtest": bt_res})


async def api_broker_book(_: Request) -> JSONResponse:
    def _fetch() -> Dict[str, Any]:
        if engine.settings.trade_mode == "PAPER":
            return {
                "mode": "PAPER",
                "paper_orders": list(reversed(engine.paper_broker.to_dicts())),
                "orders": [],
                "positions": [],
            }
        return {
            "mode": "LIVE",
            "paper_orders": [],
            "orders": engine.kotak.get_order_book(),
            "positions": engine.kotak.get_positions(),
        }

    return JSONResponse(await run_in_threadpool(_fetch))


async def api_csv_live(_: Request) -> Response:
    def _make() -> Tuple[str, str]:
        snap = engine.get_snapshot()
        snap["window_pnl_rows"] = _compute_window_pnl_rows(snap["legs"], snap)
        csv_txt = _build_legs_csv(snap["legs"], snap)
        fname = f"darshan_straddle_{datetime.now(IST).strftime('%Y-%m-%d')}.csv"
        return csv_txt, fname

    csv_txt, fname = await run_in_threadpool(_make)
    return Response(
        content=csv_txt,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


async def api_csv_backtest(_: Request) -> Response:
    with _backtest_lock:
        bt = _last_backtest
    if not bt:
        return Response("No backtest result available.", status_code=404, media_type="text/plain")
    csv_txt = _build_legs_csv(bt.get("legs", []), bt)
    fname = f"darshan_backtest_{bt.get('date', 'today')}.csv"
    return Response(
        content=csv_txt,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


routes = [
    Route("/", home, methods=["GET"]),
    Route("/api/snapshot", api_snapshot, methods=["GET"]),
    Route("/api/env-credentials", api_env_credentials, methods=["GET"]),
    Route("/api/login", api_login, methods=["POST"]),
    Route("/api/logout", api_logout, methods=["POST"]),
    Route("/api/settings", api_settings, methods=["POST"]),
    Route("/api/engine", api_engine_action, methods=["POST"]),
    Route("/api/cache/clear", api_clear_cache, methods=["POST"]),
    Route("/api/option-chain", api_option_chain, methods=["GET"]),
    Route("/api/basket/add", api_basket_add, methods=["POST"]),
    Route("/api/basket/update", api_basket_update, methods=["POST"]),
    Route("/api/basket/remove", api_basket_remove, methods=["POST"]),
    Route("/api/basket/clear", api_basket_clear, methods=["POST"]),
    Route("/api/basket/bulk-lots", api_basket_bulk_lots, methods=["POST"]),
    Route("/api/basket/refresh", api_basket_refresh, methods=["POST"]),
    Route("/api/basket/payoff", api_basket_payoff, methods=["POST"]),
    Route("/api/basket/execute", api_basket_execute, methods=["POST"]),
    Route("/api/backtest", api_backtest, methods=["POST"]),
    Route("/api/broker-book", api_broker_book, methods=["GET"]),
    Route("/api/csv/live", api_csv_live, methods=["GET"]),
    Route("/api/csv/backtest", api_csv_backtest, methods=["GET"]),
    Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
]

class _NoCacheStaticMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/") or request.url.path == "/":
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return response


app = Starlette(routes=routes)
app.add_middleware(_NoCacheStaticMiddleware)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8501"))
    host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
    url = f"http://127.0.0.1:{port}"
    print(f"\nDarshan Straddle Dashboard starting at {url}\n")
    if not os.getenv("PORT") and os.getenv("NO_BROWSER", "") != "1":
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
