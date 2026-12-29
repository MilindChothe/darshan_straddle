"""Kotak Neo API v2 wrapper for login, scrip master, quotes, and order management."""

from __future__ import annotations

import inspect
import io
import ipaddress
import logging
import os
import re
import threading
import time as pytime
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pandas as pd
import pyotp
import requests

from config import CACHE_DIR, IST, IndexStrategyConfig, compute_marketable_limit_price, round_to_tick

logger = logging.getLogger(__name__)

NSE_EPOCH_OFFSET_SECONDS = 315532800  # 1980-01-01 minus 1970-01-01


@dataclass
class OptionContract:
    """Normalized derivative contract from Kotak Neo scrip master."""

    underlying: str
    exchange_segment: str
    token: str  # pSymbol
    trading_symbol: str  # pTrdSymbol
    option_type: str  # CE or PE
    strike: float
    expiry: date
    lot_size: int


@dataclass
class OrderResult:
    """Standardized broker order execution result."""

    success: bool
    order_id: str = ""
    status: str = ""
    avg_price: float = 0.0
    message: str = ""
    raw: Any = None


def _extract_ltp_from_item(item: Dict[str, Any]) -> float:
    """Extract LTP from heterogeneous Kotak Neo quote payloads."""
    if not isinstance(item, dict):
        return 0.0
    for key in ("ltp", "last_traded_price", "lp", "lastPrice", "LTP", "close"):
        val = item.get(key)
        if val not in (None, "", "0", 0):
            try:
                parsed = float(val)
                if parsed > 0:
                    return parsed
            except (TypeError, ValueError):
                continue
    ohlc = item.get("ohlc")
    if isinstance(ohlc, dict):
        for key in ("close", "ltp", "c"):
            val = ohlc.get(key)
            if val not in (None, ""):
                try:
                    parsed = float(val)
                    if parsed > 0:
                        return parsed
                except (TypeError, ValueError):
                    pass
    return 0.0


def _extract_bid_ask_from_item(item: Dict[str, Any]) -> Tuple[float, float, float, float]:
    """Extract best (bid_price, ask_price, bid_qty, ask_qty) from Kotak Neo quote payloads."""
    if not isinstance(item, dict):
        return 0.0, 0.0, 0.0, 0.0

    def _f(val: Any) -> float:
        try:
            return float(val) if val not in (None, "") else 0.0
        except (TypeError, ValueError):
            return 0.0

    bid = 0.0
    ask = 0.0
    bid_qty = 0.0
    ask_qty = 0.0

    depth = item.get("depth")
    if isinstance(depth, dict):
        buys = depth.get("buy") or []
        sells = depth.get("sell") or []
        if isinstance(buys, list) and buys and isinstance(buys[0], dict):
            bid = _f(buys[0].get("price") or buys[0].get("p"))
            bid_qty = _f(buys[0].get("quantity") or buys[0].get("qty") or buys[0].get("q"))
        if isinstance(sells, list) and sells and isinstance(sells[0], dict):
            ask = _f(sells[0].get("price") or sells[0].get("p"))
            ask_qty = _f(sells[0].get("quantity") or sells[0].get("qty") or sells[0].get("q"))

    if bid <= 0:
        for k in ("bid_price", "best_bid_price", "buy_price", "bp"):
            v = _f(item.get(k))
            if v > 0:
                bid = v
                break
    if ask <= 0:
        for k in ("ask_price", "best_ask_price", "sell_price", "sp"):
            v = _f(item.get(k))
            if v > 0:
                ask = v
                break
    return bid, ask, bid_qty, ask_qty


def _extract_symbol_from_item(item: Dict[str, Any]) -> str:
    """Extract matching token/symbol identifier from a quote item."""
    if not isinstance(item, dict):
        return ""
    for key in (
        "exchange_token",
        "instrument_token",
        "pSymbol",
        "symbol",
        "display_symbol",
        "trading_symbol",
        "tk",
        "token",
        "instrument",
    ):
        val = item.get(key)
        if val not in (None, ""):
            return str(val).strip()
    return ""


def _parse_quote_items(response: Any) -> List[Dict[str, Any]]:
    """Normalize quotes() output into a flat list of dicts."""
    if isinstance(response, list):
        return [x for x in response if isinstance(x, dict)]
    if isinstance(response, dict):
        for key in ("data", "message", "body", "result"):
            inner = response.get(key)
            if isinstance(inner, list):
                return [x for x in inner if isinstance(x, dict)]
            if isinstance(inner, dict):
                return [inner]
        return [response]
    return []


class KotakNeoBroker:
    """High-level wrapper over neo_api_client.NeoAPI."""

    def __init__(self) -> None:
        self.client: Any = None
        self.is_logged_in: bool = False
        self.ucc: str = ""
        self.environment: str = "prod"
        self.last_login_time: Optional[datetime] = None
        self.last_error: str = ""
        self._api_lock = threading.RLock()
        self._md_lock = threading.RLock()
        self._md_client: Any = None
        self._consumer_key: str = ""
        self._hist_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._last_hist_ts: float = 0.0
        self._scrip_cache: Dict[str, pd.DataFrame] = {}
        self._cached_ip: str = ""
        self._cached_ip_source: str = ""
        self._cached_ip_ts: float = 0.0
        self._cached_funds: Dict[str, Any] = {}
        self._cached_funds_ts: float = 0.0

    @staticmethod
    def _response_has_error(resp: Any) -> Optional[str]:
        """Detect Kotak Neo API error payloads across SDK versions."""
        if not isinstance(resp, dict):
            return None
        if resp.get("Error") or resp.get("error"):
            return str(resp.get("Error") or resp.get("error"))
        if resp.get("Error Message"):
            return str(resp["Error Message"])
        if str(resp.get("stat", "")).lower() == "not_ok" or resp.get("errMsg"):
            return str(resp)
        data = resp.get("data")
        if isinstance(data, dict) and str(data.get("status", "")).lower() in ("error", "failed"):
            return str(resp)
        return None

    def login(
        self,
        consumer_key: str,
        mobile_number: str,
        ucc: str,
        mpin: str,
        totp_code: str = "",
        totp_secret: str = "",
        environment: str = "prod",
    ) -> Tuple[bool, str]:
        """Authenticate using TOTP + MPIN via Kotak Neo API v2 over IPv4."""
        try:
            from neo_api_client import NeoAPI
        except ImportError as exc:
            self.last_error = f"kotakneoapi package not installed: {exc}"
            return False, self.last_error

        consumer_key = consumer_key.strip()
        mobile_number = mobile_number.strip()
        ucc = ucc.strip()
        mpin = mpin.strip()
        totp_code = totp_code.strip()
        totp_secret = totp_secret.strip().replace(" ", "")

        if not consumer_key or not mobile_number or not ucc or not mpin:
            return False, "Consumer key, mobile number, UCC, and MPIN are required."

        if not totp_code:
            if not totp_secret:
                return False, "Provide either a 6-digit TOTP code or a TOTP secret."
            try:
                totp_code = pyotp.TOTP(totp_secret).now()
            except Exception as exc:
                return False, f"Invalid TOTP secret: {exc}"

        try:
            init_sig = inspect.signature(NeoAPI.__init__)
            init_kwargs: Dict[str, Any] = {"environment": environment}
            if "consumer_key" in init_sig.parameters:
                init_kwargs["consumer_key"] = consumer_key
            if "access_token" in init_sig.parameters:
                init_kwargs["access_token"] = None
            if "neo_fin_key" in init_sig.parameters:
                init_kwargs["neo_fin_key"] = None
            if "http2" in init_sig.parameters:
                init_kwargs["http2"] = False
            if "timeout" in init_sig.parameters:
                init_kwargs["timeout"] = 15.0
            if "transport" in init_sig.parameters:
                # Force IPv4 binding + HTTP/1.1 so dual-stack ISPs & Windows non-blocking sockets
                # avoid 100008 unauthorized and HTTP/2 WinError 10035 errors.
                try:
                    init_kwargs["transport"] = httpx.HTTPTransport(
                        local_address="0.0.0.0",
                        http2=False,
                        retries=1,
                    )
                except Exception:
                    init_kwargs["transport"] = httpx.HTTPTransport(local_address="0.0.0.0")

            self.client = NeoAPI(**init_kwargs)
            self._install_safe_rest_wrapper(self.client, lock=self._api_lock)

            totp_sig = inspect.signature(self.client.totp_login)
            totp_kwargs: Dict[str, Any] = {"ucc": ucc, "totp": totp_code}
            if "mobile_number" in totp_sig.parameters:
                totp_kwargs["mobile_number"] = mobile_number
            elif "mobilenumber" in totp_sig.parameters:
                totp_kwargs["mobilenumber"] = mobile_number
            else:
                totp_kwargs["mobile_number"] = mobile_number

            login_resp = self.client.totp_login(**totp_kwargs)
            err = self._response_has_error(login_resp)
            if err:
                self.last_error = err
                return False, f"TOTP login failed: {err}"

            validate_resp = self.client.totp_validate(mpin=mpin)
            err = self._response_has_error(validate_resp)
            if err:
                self.last_error = err
                return False, f"MPIN validation failed: {err}"

            cfg_obj = getattr(self.client, "configuration", None)
            if cfg_obj is not None and (not getattr(cfg_obj, "edit_token", None) or not getattr(cfg_obj, "edit_sid", None)):
                self.last_error = f"Trade token missing after MPIN validation: {validate_resp}"
                return False, self.last_error

            self.is_logged_in = True
            self.ucc = ucc
            self._consumer_key = consumer_key
            self.environment = environment
            self.last_login_time = datetime.now(IST)
            self.last_error = ""
            self._cached_ip = ""
            self._cached_ip_ts = 0.0
            return True, f"Logged in to Kotak Neo ({ucc}) at {self.last_login_time.strftime('%H:%M:%S IST')}"
        except Exception as exc:
            self.is_logged_in = False
            self.last_error = str(exc)
            logger.exception("Kotak Neo login failed")
            return False, f"Kotak Neo login error: {exc}"

    def _install_safe_rest_wrapper(
        self, target_client: Any = None, lock: Optional[threading.RLock] = None
    ) -> None:
        """Serialize concurrent NeoAPI REST calls and reset stale sockets on transient GET WinError 10035."""
        cli = target_client or self.client
        api_client = getattr(cli, "api_client", None)
        rest_client = getattr(api_client, "rest_client", None)
        orig_request = getattr(rest_client, "request", None)
        if rest_client is None or orig_request is None or getattr(rest_client, "_ds_wrapped", False):
            return

        api_lock = lock or self._api_lock

        def _reset_session() -> None:
            old_sess = getattr(rest_client, "session", None)
            if old_sess is not None:
                try:
                    old_sess.close()
                except Exception:
                    pass
            creator = getattr(rest_client, "_create_session", None)
            if callable(creator):
                rest_client.session = creator()

        def safe_request(method: str, url: str, *args: Any, **kwargs: Any) -> Any:
            with api_lock:
                is_get = str(method).upper() == "GET"
                try:
                    return orig_request(method, url, *args, **kwargs)
                except Exception as exc:
                    err_txt = str(exc)
                    transient = any(
                        tok in err_txt
                        for tok in ("10035", "ConnectionTerminated", "RemoteProtocol", "Unable to connect", "timeout")
                    )
                    if is_get and transient:
                        pytime.sleep(0.05)
                        _reset_session()
                        return orig_request(method, url, *args, **kwargs)
                    raise

        rest_client.request = safe_request
        rest_client._ds_wrapped = True

    def _ensure_market_data_client(self) -> Any:
        """Return active NeoAPI client or a lightweight consumer-key client for market/historical data."""
        if self.client is not None and self.is_logged_in:
            return self.client
        if self._md_client is not None:
            return self._md_client

        ck = self._consumer_key or os.getenv("KOTAK_CONSUMER_KEY", "").strip()
        if not ck:
            return self.client
        try:
            from neo_api_client import NeoAPI

            init_sig = inspect.signature(NeoAPI.__init__)
            kw: Dict[str, Any] = {"environment": self.environment or "prod"}
            if "consumer_key" in init_sig.parameters:
                kw["consumer_key"] = ck
            if "http2" in init_sig.parameters:
                kw["http2"] = False
            if "timeout" in init_sig.parameters:
                kw["timeout"] = 15.0
            if "transport" in init_sig.parameters:
                try:
                    kw["transport"] = httpx.HTTPTransport(local_address="0.0.0.0", http2=False, retries=1)
                except Exception:
                    kw["transport"] = httpx.HTTPTransport(local_address="0.0.0.0")
            self._md_client = NeoAPI(**kw)
            self._install_safe_rest_wrapper(self._md_client, lock=self._md_lock)
            return self._md_client
        except Exception as exc:
            logger.debug("Market-data NeoAPI init failed: %s", exc)
            return self.client

    def _quotes_client(self) -> Any:
        """Return authenticated client or consumer-key market-data client (Quotes API works with consumer key)."""
        if self.client is not None and self.is_logged_in:
            return self.client
        return self._ensure_market_data_client()

    def logout(self) -> None:
        """Close the active Kotak Neo session."""
        if self.client is not None:
            try:
                self.client.logout()
            except Exception:
                pass
        self.is_logged_in = False

    def fetch_index_ltps(self) -> Dict[str, float]:
        """Fetch live/last-close LTPs for Nifty 50 and SENSEX."""
        result = {"NIFTY": 0.0, "SENSEX": 0.0}
        cli = self._quotes_client()
        if cli is None:
            return result

        tokens = [
            {"instrument_token": "Nifty 50", "exchange_segment": "nse_cm"},
            {"instrument_token": "SENSEX", "exchange_segment": "bse_cm"},
        ]
        try:
            resp = cli.quotes(instrument_tokens=tokens, quote_type="all")
            items = _parse_quote_items(resp)
            for item in items:
                sym = _extract_symbol_from_item(item).upper()
                ltp = _extract_ltp_from_item(item)
                if ltp <= 0:
                    continue
                if "NIFTY" in sym:
                    result["NIFTY"] = ltp
                elif "SENSEX" in sym:
                    result["SENSEX"] = ltp
        except Exception as exc:
            self.last_error = f"Index quote error: {exc}"
            logger.warning("Index quote error: %s", exc)
        return result

    def fetch_option_ltps(self, exchange_segment: str, tokens: List[str]) -> Dict[str, float]:
        """Fetch LTPs for a list of option pSymbol tokens (batched by 50)."""
        ltps: Dict[str, float] = {}
        cli = self._quotes_client()
        if cli is None or not tokens:
            return ltps

        unique_tokens = list(dict.fromkeys(str(t) for t in tokens if t))
        for i in range(0, len(unique_tokens), 50):
            batch = unique_tokens[i : i + 50]
            payload = [
                {"instrument_token": tok, "exchange_segment": exchange_segment}
                for tok in batch
            ]
            try:
                resp = cli.quotes(instrument_tokens=payload, quote_type="ltp")
                items = _parse_quote_items(resp)
                same_len = len(items) == len(batch)
                for idx, item in enumerate(items):
                    ltp = _extract_ltp_from_item(item)
                    sym = _extract_symbol_from_item(item)
                    if sym in batch and ltp > 0:
                        ltps[sym] = ltp
                    elif same_len and idx < len(batch) and ltp > 0 and batch[idx] not in ltps:
                        ltps[batch[idx]] = ltp
            except Exception as exc:
                logger.warning("Option quote batch error (%s): %s", exchange_segment, exc)
        return ltps

    def fetch_option_quotes_all(self, exchange_segment: str, tokens: List[str]) -> Dict[str, Dict[str, float]]:
        """Fetch full quotes (ltp, change, per_change, oi, oi_change, volume) batched by 50."""
        quotes: Dict[str, Dict[str, float]] = {}
        cli = self._quotes_client()
        if cli is None or not tokens:
            return quotes

        unique_tokens = list(dict.fromkeys(str(t) for t in tokens if t))
        for i in range(0, len(unique_tokens), 50):
            batch = unique_tokens[i : i + 50]
            payload = [
                {"instrument_token": tok, "exchange_segment": exchange_segment}
                for tok in batch
            ]
            try:
                resp = cli.quotes(instrument_tokens=payload, quote_type="all")
                items = _parse_quote_items(resp)
                same_len = len(items) == len(batch)
                for idx, item in enumerate(items):
                    sym = _extract_symbol_from_item(item)
                    key = sym if sym in batch else (batch[idx] if same_len and idx < len(batch) else "")
                    if not key:
                        continue
                    bid, ask, bid_qty, ask_qty = _extract_bid_ask_from_item(item)
                    quotes[key] = {
                        "ltp": _extract_ltp_from_item(item),
                        "bid": bid,
                        "ask": ask,
                        "bid_qty": bid_qty,
                        "ask_qty": ask_qty,
                        "change": self._to_float(item.get("change") or item.get("net_change")),
                        "per_change": self._to_float(item.get("per_change") or item.get("pChange")),
                        "oi": self._to_float(item.get("oi") or item.get("open_interest")),
                        "oi_change": self._to_float(item.get("oi_change") or item.get("change_in_oi")),
                        "volume": self._to_float(item.get("last_volume") or item.get("volume")),
                    }
            except Exception as exc:
                logger.warning("Option full quote batch error (%s): %s", exchange_segment, exc)
        return quotes

    def fetch_historical_1min_candles(
        self,
        exchange_segment: str,
        token_or_symbol: str,
        trade_date: date,
    ) -> List[Dict[str, Any]]:
        """Fetch 1-minute historical OHLCV candles for a single IST trading date."""
        date_str = trade_date.isoformat()
        cache_key = f"{exchange_segment}|{token_or_symbol}|{date_str}"
        if cache_key in self._hist_cache:
            return list(self._hist_cache[cache_key])

        cli = self._ensure_market_data_client()
        if cli is None or not hasattr(cli, "historical_data"):
            return []

        neosymbol = f"{exchange_segment}|{token_or_symbol}"
        for attempt in range(3):
            # Pace historical requests to respect Kotak rate limits
            wait = 0.40 - (pytime.time() - self._last_hist_ts)
            if wait > 0:
                pytime.sleep(wait)
            self._last_hist_ts = pytime.time()
            try:
                resp = cli.historical_data(
                    neosymbol=neosymbol,
                    interval="1min",
                    from_date=date_str,
                    to_date=date_str,
                )
                if isinstance(resp, dict) and str(resp.get("code", "")) == "429":
                    pytime.sleep(1.3 * (attempt + 1))
                    continue

                raw_candles: List[Any] = []
                if isinstance(resp, dict):
                    data = resp.get("data")
                    if isinstance(data, dict):
                        raw_candles = data.get("candles") or []
                    elif isinstance(data, list):
                        raw_candles = data
                elif isinstance(resp, list):
                    raw_candles = resp

                parsed: List[Dict[str, Any]] = []
                for row in raw_candles:
                    if not isinstance(row, (list, tuple)) or len(row) < 5:
                        continue
                    ts_str = str(row[0])
                    hhmm = ts_str[11:16] if len(ts_str) >= 16 else ""
                    if not hhmm:
                        continue
                    parsed.append(
                        {
                            "ts": ts_str,
                            "hhmm": hhmm,
                            "open": float(row[1]),
                            "high": float(row[2]),
                            "low": float(row[3]),
                            "close": float(row[4]),
                            "volume": float(row[5]) if len(row) > 5 else 0.0,
                        }
                    )
                if parsed:
                    self._hist_cache[cache_key] = parsed
                return list(parsed)
            except Exception as exc:
                logger.warning("Historical 1min error (%s): %s", neosymbol, exc)
                pytime.sleep(0.5)
        return []

    def _download_scrip_csv(self, exchange_segment: str, target_date_str: Optional[str] = None) -> Optional[Path]:
        """Download and cache today's scrip master CSV (or reuse cached file for target date)."""
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        use_date_str = target_date_str or today_str
        cache_path = CACHE_DIR / f"{exchange_segment}_{use_date_str}.csv"
        if cache_path.exists() and cache_path.stat().st_size > 1000:
            return cache_path

        if use_date_str != today_str:
            today_path = CACHE_DIR / f"{exchange_segment}_{today_str}.csv"
            if today_path.exists() and today_path.stat().st_size > 1000:
                return today_path

        cli = self._ensure_market_data_client()
        if not cli:
            return None

        download_path = CACHE_DIR / f"{exchange_segment}_{today_str}.csv"
        try:
            resp = cli.scrip_master(exchange_segment=exchange_segment)
            urls: List[str] = []
            if isinstance(resp, str) and resp.startswith("http"):
                urls.append(resp)
            elif isinstance(resp, dict):
                file_paths = resp.get("filesPaths") or resp.get("data") or []
                if isinstance(file_paths, str):
                    urls.append(file_paths)
                elif isinstance(file_paths, list):
                    urls.extend(str(u) for u in file_paths if str(u).startswith("http"))
            elif isinstance(resp, list):
                urls.extend(str(u) for u in resp if str(u).startswith("http"))

            target_url = next(
                (u for u in urls if exchange_segment.lower() in u.lower()),
                urls[0] if urls else None,
            )
            if not target_url:
                logger.warning("No scrip master URL found for %s: %s", exchange_segment, resp)
                return None

            r = requests.get(target_url, timeout=30)
            r.raise_for_status()
            download_path.write_bytes(r.content)
            return download_path
        except Exception as exc:
            self.last_error = f"Scrip master download error ({exchange_segment}): {exc}"
            logger.exception("Failed downloading scrip master for %s", exchange_segment)
            return None

    def get_scrip_master_df(self, exchange_segment: str, as_of_date: Optional[date] = None) -> pd.DataFrame:
        """Load and normalize the scrip master dataframe for an F&O segment."""
        date_str = as_of_date.isoformat() if as_of_date else datetime.now(IST).strftime("%Y-%m-%d")
        cache_key = f"{exchange_segment}_{date_str}"
        if cache_key in self._scrip_cache:
            return self._scrip_cache[cache_key]

        csv_path = self._download_scrip_csv(exchange_segment, target_date_str=date_str)
        if not csv_path or not csv_path.exists():
            return pd.DataFrame()

        df = pd.read_csv(csv_path, low_memory=False)
        df.columns = [c.strip().rstrip(";") for c in df.columns]

        if "pTrdSymbol" in df.columns:
            df["pTrdSymbol"] = df["pTrdSymbol"].astype(str).str.strip()
        if "pSymbol" in df.columns:
            df["pSymbol"] = df["pSymbol"].astype(str).str.strip()
        if "pOptionType" in df.columns:
            df["pOptionType"] = df["pOptionType"].astype(str).str.strip().str.upper()

        strike_col = "dStrikePrice" if "dStrikePrice" in df.columns else None
        if strike_col:
            df["strike_clean"] = pd.to_numeric(df[strike_col], errors="coerce")
        else:
            df["strike_clean"] = float("nan")

        lot_col = next((c for c in ("lLotSize", "iLotSize", "lotSize") if c in df.columns), None)
        if lot_col:
            df["lot_clean"] = pd.to_numeric(df[lot_col], errors="coerce").fillna(1).astype(int)
        else:
            df["lot_clean"] = 1

        df["expiry_clean"] = self._parse_expiry_column(df)
        self._scrip_cache[cache_key] = df
        return df

    @staticmethod
    def _parse_expiry_column(df: pd.DataFrame) -> pd.Series:
        """Parse Kotak Neo expiry dates handling pScripRefKey, 1970 epoch, and 1980 NSE epoch."""
        result = pd.Series([None] * len(df), index=df.index, dtype=object)

        # 1. Try extracting DDMMMYY directly from pScripRefKey (e.g. NIFTY08DEC2618600.00PE)
        if "pScripRefKey" in df.columns:
            extracted = df["pScripRefKey"].astype(str).str.extract(r"(\d{2}[A-Z]{3}\d{2})")[0]
            ref_parsed = pd.to_datetime(extracted, format="%d%b%y", errors="coerce").dt.date
            result = result.where(ref_parsed.isna(), ref_parsed)

        # 2. If pExpiryDate contains non-numeric date strings (e.g. "08-Dec-2026"), parse them
        if "pExpiryDate" in df.columns:
            as_num = pd.to_numeric(df["pExpiryDate"], errors="coerce")
            if as_num.notna().sum() < len(df) * 0.2:
                str_parsed = pd.to_datetime(df["pExpiryDate"], errors="coerce").dt.date
                result = result.where(result.notna(), str_parsed)

        # 3. Fallback to lExpiryDate (or numeric pExpiryDate) Unix timestamp
        ts_col = "lExpiryDate" if "lExpiryDate" in df.columns else ("pExpiryDate" if "pExpiryDate" in df.columns else None)
        if ts_col:
            raw_ts = pd.to_numeric(df[ts_col], errors="coerce")
            pos_ts = raw_ts[raw_ts > 0].dropna()
            if not pos_ts.empty:
                raw_dates = pd.to_datetime(pos_ts, unit="s", errors="coerce", utc=True).dt.tz_convert(IST).dt.year
                median_year = raw_dates.median()
                today_year = datetime.now(IST).year
                # NSE F&O uses 1980-01-01 epoch, which makes 1970-parsed years ~10 years behind
                if pd.notna(median_year) and median_year < (today_year - 2):
                    adjusted = raw_ts.where(raw_ts.isna() | (raw_ts <= 0), raw_ts + NSE_EPOCH_OFFSET_SECONDS)
                else:
                    adjusted = raw_ts
                ts_parsed = pd.to_datetime(adjusted, unit="s", errors="coerce", utc=True).dt.tz_convert(IST).dt.date
                result = result.where(result.notna(), ts_parsed)

        return result

    @staticmethod
    def _filter_underlying_contracts(
        df: pd.DataFrame, cfg: IndexStrategyConfig, min_expiry: Optional[date] = None
    ) -> pd.DataFrame:
        """Filter scrip master rows to active CE/PE contracts for the configured index."""
        ref_date = min_expiry or datetime.now(IST).date()
        sub = df
        if "pSymbolName" in sub.columns:
            syms = sub["pSymbolName"].astype(str).str.upper().str.strip()
            matched = sub[syms == cfg.underlying_symbol]
            if matched.empty and cfg.name == "SENSEX":
                matched = sub[syms.isin(["SENSEX", "BSX"])]
            sub = matched
        else:
            trd = sub["pTrdSymbol"].astype(str).str.upper().str.strip()
            matched = sub[trd.str.startswith(cfg.underlying_symbol)]
            if matched.empty and cfg.name == "SENSEX":
                matched = sub[trd.str.startswith("SENSEX") | trd.str.startswith("BSX")]
            sub = matched

        if "pOptionType" in sub.columns:
            sub = sub[sub["pOptionType"].isin(["CE", "PE"])]

        sub = sub[sub["expiry_clean"].notna()]
        return sub[sub["expiry_clean"] >= ref_date]

    def get_available_expiries(
        self, cfg: IndexStrategyConfig, as_of_date: Optional[date] = None
    ) -> List[date]:
        """Return sorted upcoming expiry dates (>= today or as_of_date) from the scrip master."""
        df = self.get_scrip_master_df(cfg.fo_segment, as_of_date=as_of_date)
        if df.empty:
            return []

        sub = self._filter_underlying_contracts(df, cfg, min_expiry=as_of_date)
        if sub.empty:
            return []
        return sorted(sub["expiry_clean"].unique())

    def get_option_chain_contracts(
        self,
        cfg: IndexStrategyConfig,
        expiry: Optional[date] = None,
        as_of_date: Optional[date] = None,
    ) -> List[OptionContract]:
        """Return all CE/PE contracts for the specified or nearest weekly expiry of an index."""
        df = self.get_scrip_master_df(cfg.fo_segment, as_of_date=as_of_date)
        if df.empty:
            return []

        sub = self._filter_underlying_contracts(df, cfg, min_expiry=as_of_date)
        if sub.empty:
            return []

        # Scale strike per-underlying (Kotak encodes index strikes * 100 in paise)
        pos_strikes = sub["strike_clean"][sub["strike_clean"] > 0].dropna()
        if not pos_strikes.empty and pos_strikes.median() > 200000:
            sub = sub.copy()
            sub["strike_clean"] = sub["strike_clean"] / 100.0

        target_expiry = expiry or min(sub["expiry_clean"].unique())
        sub = sub[sub["expiry_clean"] == target_expiry]

        contracts: List[OptionContract] = []
        for _, row in sub.iterrows():
            strike = row.get("strike_clean")
            if pd.isna(strike) or strike <= 0:
                continue
            contracts.append(
                OptionContract(
                    underlying=cfg.name,
                    exchange_segment=cfg.fo_segment,
                    token=str(row["pSymbol"]),
                    trading_symbol=str(row["pTrdSymbol"]),
                    option_type=str(row["pOptionType"]),
                    strike=float(strike),
                    expiry=target_expiry,
                    lot_size=int(row["lot_clean"]) if int(row["lot_clean"]) > 0 else cfg.default_lot_size,
                )
            )
        return contracts

    def find_contract(
        self,
        cfg: IndexStrategyConfig,
        strike: float,
        option_type: str,
        expiry: Optional[date] = None,
    ) -> Optional[OptionContract]:
        """Find exact option contract by strike and option type (CE/PE)."""
        contracts = self.get_option_chain_contracts(cfg, expiry=expiry)
        option_type = option_type.upper()
        matches = [
            c
            for c in contracts
            if c.option_type == option_type and abs(c.strike - strike) < 1e-6
        ]
        return matches[0] if matches else None

    def find_hedge_contract(
        self,
        cfg: IndexStrategyConfig,
        atm_strike: int,
        option_type: str,
        hedge_mode: str,
        hedge_value: float,
        expiry: Optional[date] = None,
    ) -> Tuple[Optional[OptionContract], float]:
        """Select OTM hedge contract either by strike offset or nearest target premium."""
        contracts = [
            c
            for c in self.get_option_chain_contracts(cfg, expiry=expiry)
            if c.option_type == option_type.upper()
        ]
        if not contracts:
            return None, 0.0

        if hedge_mode == "STRIKE_OFFSET":
            steps = int(round(hedge_value))
            target_strike = (
                atm_strike + steps * cfg.strike_step
                if option_type.upper() == "CE"
                else atm_strike - steps * cfg.strike_step
            )
            exact = min(contracts, key=lambda c: abs(c.strike - target_strike))
            ltps = self.fetch_option_ltps(cfg.fo_segment, [exact.token])
            return exact, ltps.get(exact.token, 0.0)

        # PREMIUM mode: inspect OTM strikes within 2..45 strike steps and pick closest to target_premium
        if option_type.upper() == "CE":
            otm = sorted([c for c in contracts if c.strike > atm_strike], key=lambda c: c.strike)
        else:
            otm = sorted([c for c in contracts if c.strike < atm_strike], key=lambda c: c.strike, reverse=True)

        candidates = otm[:45] if otm else contracts[:45]
        ltps = self.fetch_option_ltps(cfg.fo_segment, [c.token for c in candidates])

        priced = [(c, ltps[c.token]) for c in candidates if ltps.get(c.token, 0.0) > 0]
        if not priced:
            return None, 0.0

        best_contract, best_ltp = min(priced, key=lambda pair: abs(pair[1] - hedge_value))
        return best_contract, best_ltp

    def _submit_order(
        self,
        exchange_segment: str,
        trading_symbol: str,
        transaction_type: str,
        quantity: int,
        order_type: str,
        price_str: str,
        trigger_price_str: str = "0",
        product: str = "MIS",
        tag: str = "darshan_straddle",
    ) -> Any:
        # Kotak Neo maps `tag` to `ig` (GuiOrdId / Client Order ID), which must be
        # strictly unique per order attempt within the day.
        base_tag = re.sub(r"[^A-Za-z0-9_]", "", str(tag or "ord"))[:10] or "ord"
        unique_tag = f"{base_tag}_{uuid.uuid4().hex[:8]}"
        kwargs: Dict[str, Any] = {
            "exchange_segment": exchange_segment,
            "product": product,
            "price": price_str,
            "order_type": order_type,
            "quantity": str(quantity),
            "validity": "DAY",
            "trading_symbol": trading_symbol,
            "transaction_type": transaction_type,
            "amo": "NO",
            "disclosed_quantity": "0",
            "market_protection": "0",
            "pf": "N",
            "trigger_price": trigger_price_str,
            "tag": unique_tag,
        }
        sig = inspect.signature(self.client.place_order)
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
        return self.client.place_order(**kwargs)

    def place_limit_order(
        self,
        exchange_segment: str,
        trading_symbol: str,
        transaction_type: str,
        quantity: int,
        limit_price: float,
        product: str = "MIS",
        tag: str = "darshan_straddle",
        poll_fill: bool = True,
    ) -> OrderResult:
        """Place a Limit (L) order on Kotak Neo and optionally wait for fill price."""
        if not self.client or not self.is_logged_in:
            return OrderResult(success=False, message="Not logged in to Kotak Neo.")

        px = round_to_tick(limit_price, 0.05)
        try:
            resp = self._submit_order(
                exchange_segment=exchange_segment,
                trading_symbol=trading_symbol,
                transaction_type=transaction_type,
                quantity=quantity,
                order_type="L",
                price_str=f"{px:.2f}",
                trigger_price_str="0",
                product=product,
                tag=tag,
            )
            err = self._response_has_error(resp)
            order_id = self._extract_order_id(resp)
            if err or not order_id:
                return OrderResult(
                    success=False,
                    message=f"Order rejected or no order ID returned: {resp}",
                    raw=resp,
                )

            avg_price = self._poll_order_avg_price(order_id) if poll_fill else 0.0
            return OrderResult(
                success=True,
                order_id=order_id,
                status="PLACED",
                avg_price=avg_price,
                message=f"Limit {transaction_type} {trading_symbol} x{quantity} @ {px:.2f} placed ({order_id})",
                raw=resp,
            )
        except Exception as exc:
            logger.exception("place_limit_order error")
            return OrderResult(success=False, message=f"Limit order exception: {exc}")

    def place_market_order(
        self,
        exchange_segment: str,
        trading_symbol: str,
        transaction_type: str,
        quantity: int,
        product: str = "MIS",
        tag: str = "darshan_straddle",
    ) -> OrderResult:
        """Place a Market (MKT) order on Kotak Neo (used for exits) and read fill price."""
        if not self.client or not self.is_logged_in:
            return OrderResult(success=False, message="Not logged in to Kotak Neo.")

        try:
            resp = self._submit_order(
                exchange_segment=exchange_segment,
                trading_symbol=trading_symbol,
                transaction_type=transaction_type,
                quantity=quantity,
                order_type="MKT",
                price_str="0",
                trigger_price_str="0",
                product=product,
                tag=tag,
            )
            err = self._response_has_error(resp)
            order_id = self._extract_order_id(resp)
            if err or not order_id:
                return OrderResult(
                    success=False,
                    message=f"Order rejected or no order ID returned: {resp}",
                    raw=resp,
                )

            avg_price = self._poll_order_avg_price(order_id)
            return OrderResult(
                success=True,
                order_id=order_id,
                status="PLACED",
                avg_price=avg_price,
                message=f"Market {transaction_type} {trading_symbol} x{quantity} placed ({order_id})",
                raw=resp,
            )
        except Exception as exc:
            logger.exception("place_market_order error")
            return OrderResult(success=False, message=f"Market order exception: {exc}")

    def place_sl_order(
        self,
        exchange_segment: str,
        trading_symbol: str,
        transaction_type: str,
        quantity: int,
        trigger_price: float,
        sl_order_type: str = "SL",
        limit_buffer_pct: float = 5.0,
        product: str = "MIS",
        tag: str = "darshan_sl",
    ) -> OrderResult:
        """Place a Stop-Loss (SL or SL-M) order at Kotak Neo."""
        if not self.client or not self.is_logged_in:
            return OrderResult(success=False, message="Not logged in to Kotak Neo.")

        trig = round_to_tick(trigger_price, 0.05)
        if sl_order_type == "SL-M":
            limit_price_str = "0"
            order_type = "SL-M"
        else:
            order_type = "SL"
            if transaction_type.upper() == "B":
                limit_val = round_to_tick(trig * (1.0 + limit_buffer_pct / 100.0) + 0.5, 0.05)
            else:
                limit_val = round_to_tick(max(0.05, trig * (1.0 - limit_buffer_pct / 100.0) - 0.5), 0.05)
            limit_price_str = f"{limit_val:.2f}"

        try:
            resp = self._submit_order(
                exchange_segment=exchange_segment,
                trading_symbol=trading_symbol,
                transaction_type=transaction_type,
                quantity=quantity,
                order_type=order_type,
                price_str=limit_price_str,
                trigger_price_str=f"{trig:.2f}",
                product=product,
                tag=tag,
            )
            err = self._response_has_error(resp)
            order_id = self._extract_order_id(resp)
            if err or not order_id:
                return OrderResult(
                    success=False,
                    message=f"SL order rejected or no order ID returned: {resp}",
                    raw=resp,
                )
            return OrderResult(
                success=True,
                order_id=order_id,
                status="TRIGGER PENDING",
                avg_price=trig,
                message=f"SL {transaction_type} {trading_symbol} trig={trig:.2f} ({order_id})",
                raw=resp,
            )
        except Exception as exc:
            logger.exception("place_sl_order error")
            return OrderResult(success=False, message=f"SL order exception: {exc}")

    def modify_limit_order(
        self,
        order_id: str,
        new_price: float,
        quantity: int,
    ) -> Tuple[bool, str]:
        """Modify a pending Limit (L) order to a more aggressive price."""
        if not self.client or not self.is_logged_in or not order_id:
            return False, "Not logged in or empty order ID"
        px = round_to_tick(new_price, 0.05)
        try:
            resp = self.client.modify_order(
                order_id=str(order_id),
                price=f"{px:.2f}",
                order_type="L",
                quantity=str(quantity),
                validity="DAY",
            )
            err = self._response_has_error(resp)
            if err:
                return False, f"Modify rejected ({order_id}): {resp}"
            return True, f"Modified {order_id} -> {px:.2f}"
        except Exception as exc:
            return False, f"Modify failed ({order_id}): {exc}"

    def _inspect_order_in_book(self, order_id: str) -> Tuple[str, float, str]:
        """Return (normalized_state, avg_price, reason) for an order ID from order_report."""
        orders = self.get_order_book()
        for o in orders:
            oid = str(o.get("nOrdNo") or o.get("order_id") or "")
            if oid != str(order_id):
                continue
            st = str(o.get("ordSt") or o.get("status") or "").strip().lower()
            reason = str(o.get("rejRsn") or o.get("text") or "").strip()
            avg_px = 0.0
            for key in ("avgPrc", "flPrc", "average_price"):
                try:
                    val = float(o.get(key) or 0)
                    if val > 0:
                        avg_px = val
                        break
                except (TypeError, ValueError):
                    continue
            if any(w in st for w in ("complete", "traded", "filled")):
                return "FILLED", avg_px, reason
            if any(w in st for w in ("reject", "cancel")):
                return "REJECTED", 0.0, reason or st
            return "OPEN", avg_px, reason or st
        return "UNKNOWN", 0.0, ""

    def wait_and_chase_limit_order(
        self,
        order_id: str,
        exchange_segment: str,
        token: str,
        transaction_type: str,
        quantity: int,
        fallback_ltp: float,
        max_wait_sec: float = 5.0,
    ) -> Tuple[bool, float, str, str]:
        """Poll order fill and chase with modify_order if still open to avoid single-leg fills."""
        deadline = pytime.monotonic() + max(0.8, float(max_wait_sec))
        chase_steps = [6.0, 12.0]
        chase_idx = 0
        start_ts = pytime.monotonic()

        while pytime.monotonic() < deadline:
            pytime.sleep(0.4)
            st, avg_px, reason = self._inspect_order_in_book(order_id)
            if st == "FILLED":
                return True, avg_px, "FILLED", ""
            if st == "REJECTED":
                return False, 0.0, "REJECTED", reason or "Order rejected"

            elapsed = pytime.monotonic() - start_ts
            if st == "OPEN" and chase_idx < len(chase_steps) and elapsed >= (1.1 + chase_idx * 1.5):
                buf_pct = chase_steps[chase_idx]
                chase_idx += 1
                live_ltps = self.fetch_option_ltps(exchange_segment, [token]) if token else {}
                ref_ltp = live_ltps.get(token, 0.0) or fallback_ltp
                new_px = compute_marketable_limit_price(
                    ref_ltp,
                    transaction_type,
                    buffer_pct=buf_pct,
                    min_buffer_pts=1.0,
                )
                self.modify_limit_order(order_id, new_px, quantity)

        st, avg_px, reason = self._inspect_order_in_book(order_id)
        if st == "FILLED":
            return True, avg_px, "FILLED", ""
        if st == "REJECTED":
            return False, 0.0, "REJECTED", reason or "Order rejected"
        return False, 0.0, "OPEN_UNFILLED", reason or "Remained open/unfilled after chase"

    def cancel_order(self, order_id: str) -> Tuple[bool, str]:
        """Cancel a pending order by order ID."""
        if not self.client or not self.is_logged_in:
            return False, "Not logged in"
        if not order_id:
            return False, "Empty order ID"
        try:
            resp = self.client.cancel_order(order_id=str(order_id))
            return True, f"Cancelled {order_id}: {resp}"
        except Exception as exc:
            return False, f"Cancel failed ({order_id}): {exc}"

    def get_order_book(self) -> List[Dict[str, Any]]:
        """Fetch today's order report from Kotak Neo."""
        if not self.client or not self.is_logged_in:
            return []
        try:
            resp = self.client.order_report()
            if isinstance(resp, dict):
                data = resp.get("data") or resp.get("message") or []
                return data if isinstance(data, list) else []
            return resp if isinstance(resp, list) else []
        except Exception as exc:
            logger.warning("order_report error: %s", exc)
            return []

    def get_positions(self) -> List[Dict[str, Any]]:
        """Fetch current positions from Kotak Neo."""
        if not self.client or not self.is_logged_in:
            return []
        try:
            resp = self.client.positions()
            if isinstance(resp, dict):
                data = resp.get("data") or resp.get("message") or []
                return data if isinstance(data, list) else []
            return resp if isinstance(resp, list) else []
        except Exception as exc:
            logger.warning("positions error: %s", exc)
            return []

    @staticmethod
    def _is_ipv4(ip_str: str) -> bool:
        try:
            return isinstance(ipaddress.ip_address(ip_str.strip()), ipaddress.IPv4Address)
        except ValueError:
            return False

    def get_public_ip(self, force: bool = False) -> Tuple[str, str]:
        """Return public IPv4 (ip, source), falling back to IPv4 lookup if whatsmyip returns IPv6."""
        now_ts = pytime.time()
        if not force and self._cached_ip and (now_ts - self._cached_ip_ts) < 60:
            return self._cached_ip, self._cached_ip_source

        kotak_fallback_ip = ""
        if self.client and self.is_logged_in and hasattr(self.client, "whatsmyip"):
            try:
                resp = self.client.whatsmyip()
                ip = ""
                if isinstance(resp, dict):
                    data = resp.get("data")
                    if isinstance(data, list) and data and isinstance(data[0], dict):
                        ip = str(data[0].get("ip") or "")
                    elif isinstance(data, dict):
                        ip = str(data.get("ip") or "")
                    else:
                        ip = str(resp.get("ip") or "")
                ip = ip.strip()
                if ip and self._is_ipv4(ip):
                    self._cached_ip = ip
                    self._cached_ip_source = "Kotak whatsmyip (IPv4)"
                    self._cached_ip_ts = now_ts
                    return self._cached_ip, self._cached_ip_source
                if ip:
                    kotak_fallback_ip = ip
            except Exception as exc:
                logger.debug("whatsmyip failed: %s", exc)

        for url, label in (
            ("https://api.ipify.org?format=json", "ipify (IPv4)"),
            ("https://ipv4.icanhazip.com", "icanhazip (IPv4)"),
            ("https://v4.ident.me", "ident.me (IPv4)"),
        ):
            try:
                r = requests.get(url, timeout=3)
                r.raise_for_status()
                ip = (
                    str(r.json().get("ip") or "").strip()
                    if "format=json" in url
                    else r.text.strip()
                )
                if ip and self._is_ipv4(ip):
                    self._cached_ip = ip
                    self._cached_ip_source = label
                    self._cached_ip_ts = now_ts
                    return self._cached_ip, self._cached_ip_source
            except Exception as exc:
                logger.debug("IPv4 lookup failed (%s): %s", url, exc)

        if kotak_fallback_ip:
            self._cached_ip = kotak_fallback_ip
            self._cached_ip_source = "Kotak whatsmyip (IPv6)"
            self._cached_ip_ts = now_ts
            return self._cached_ip, self._cached_ip_source

        return self._cached_ip or "Unavailable", self._cached_ip_source or "offline"

    @staticmethod
    def _to_float(val: Any) -> float:
        try:
            return float(str(val).replace(",", "").strip())
        except (TypeError, ValueError):
            return 0.0

    def get_funds_info(self, force: bool = False) -> Dict[str, Any]:
        """Fetch Kotak Neo RMS limits / available funds (cached 15s)."""
        if not self.client or not self.is_logged_in:
            return {"connected": False, "net": 0.0, "margin_used": 0.0, "collateral": 0.0, "cash": 0.0}

        now_ts = pytime.time()
        if not force and self._cached_funds and (now_ts - self._cached_funds_ts) < 15:
            return self._cached_funds

        try:
            resp = self.client.limits()
            items: List[Dict[str, Any]] = []
            if isinstance(resp, list):
                items = [x for x in resp if isinstance(x, dict)]
            elif isinstance(resp, dict):
                inner = resp.get("data") or resp.get("message") or resp
                if isinstance(inner, list):
                    items = [x for x in inner if isinstance(x, dict)]
                elif isinstance(inner, dict):
                    items = [inner]

            row: Dict[str, Any] = items[0] if items else {}
            # Case-insensitive lookup across common Kotak limits payload fields
            ci_row = {str(k).lower(): v for k, v in row.items()}

            net = self._to_float(
                ci_row.get("net")
                or ci_row.get("marginavailable")
                or ci_row.get("availablemargin")
                or ci_row.get("cash")
            )
            margin_used = self._to_float(
                ci_row.get("marginused")
                or ci_row.get("utilizedamount")
                or ci_row.get("marginscripbasketprsnt")
            )
            collateral = self._to_float(
                ci_row.get("collateralvalue")
                or ci_row.get("collateral")
                or ci_row.get("adhocmargin")
            )
            cash = self._to_float(
                ci_row.get("cash")
                or ci_row.get("notionalcash")
                or ci_row.get("net")
            )

            parsed = {
                "connected": True,
                "net": round(net, 2),
                "margin_used": round(margin_used, 2),
                "collateral": round(collateral, 2),
                "cash": round(cash, 2),
                "raw": row,
            }
            self._cached_funds = parsed
            self._cached_funds_ts = now_ts
            return parsed
        except Exception as exc:
            logger.warning("limits error: %s", exc)
            return {
                "connected": True,
                "net": 0.0,
                "margin_used": 0.0,
                "collateral": 0.0,
                "cash": 0.0,
                "error": str(exc),
            }

    def _poll_order_avg_price(self, order_id: str) -> float:
        """Briefly check order_report for traded average fill price of completed orders."""
        for _ in range(3):
            pytime.sleep(0.4)
            st, avg_px, _ = self._inspect_order_in_book(order_id)
            if st == "FILLED" and avg_px > 0:
                return avg_px
            if st == "REJECTED":
                return 0.0
        return 0.0

    @staticmethod
    def _extract_order_id(resp: Any) -> str:
        """Extract Kotak Neo order number (nOrdNo) from response."""
        if isinstance(resp, dict):
            if resp.get("nOrdNo"):
                return str(resp["nOrdNo"])
            data = resp.get("data")
            if isinstance(data, dict) and data.get("nOrdNo"):
                return str(data["nOrdNo"])
            if resp.get("order_id"):
                return str(resp["order_id"])
            # Some versions return {"stat": "Ok", "nOrdNo": "..."}
            for val in resp.values():
                if isinstance(val, dict) and val.get("nOrdNo"):
                    return str(val["nOrdNo"])
        return ""
