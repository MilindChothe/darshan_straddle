"""Streamlit Dashboard for Nifty & Sensex Intraday ATM Straddle + Hedge Strategy."""

from __future__ import annotations

import csv
import html
import io
import os
import time as pytime
import urllib.parse
from datetime import date, datetime
from typing import Any, Dict, List, Tuple

import altair as alt
import pandas as pd
import streamlit as st

from config import INDEX_CONFIGS, IST, compute_marketable_limit_price
from strategy_engine import StraddleEngine

st.set_page_config(
    page_title="Darshan Straddle | Nifty & Sensex Algo",
    page_icon="📈",
    layout="wide",
)


def _render_html_iframe(markup: str, height: int) -> None:
    """Embed raw HTML/JS via st.iframe (with fallback for older Streamlit versions)."""
    if hasattr(st, "iframe"):
        st.iframe(markup, height=height)
    else:
        import streamlit.components.v1 as components

        components.html(markup, height=height)


@st.cache_resource
def get_engine() -> StraddleEngine:
    """Create a singleton StraddleEngine across Streamlit reruns."""
    return StraddleEngine()


engine = get_engine()


def _resolve_is_dark(theme_choice: str) -> bool:
    """Resolve effective Dark vs Light mode from sidebar choice or Streamlit context."""
    if theme_choice == "Dark":
        return True
    if theme_choice == "Light":
        return False
    try:
        ctx_theme = getattr(st.context, "theme", None)
        if ctx_theme and getattr(ctx_theme, "type", None):
            return str(ctx_theme.type).lower() == "dark"
    except Exception:
        pass
    return True


def _apply_theme_css(theme_choice: str, is_dark: bool) -> None:
    """Apply Dark or Light palette overrides plus custom Strategy Legs table styles."""
    if is_dark:
        palette = {
            "bg": "#0E1117",
            "sidebar_bg": "#161B22",
            "surface": "#161B22",
            "surface_alt": "#1D2430",
            "text": "#F1F5F9",
            "muted": "#94A3B8",
            "border": "#2D3748",
            "ce_bg": "rgba(59, 130, 246, 0.18)",
            "ce_fg": "#60A5FA",
            "pe_bg": "rgba(192, 132, 252, 0.18)",
            "pe_fg": "#E879F9",
            "profit": "#22C55E",
            "loss": "#EF4444",
            "entry_px": "#2DD4BF",
            "exit_px": "#FB923C",
            "box_border": "#64748B",
            "total_bg": "#1E293B",
        }
    else:
        palette = {
            "bg": "#F8FAFC",
            "sidebar_bg": "#FFFFFF",
            "surface": "#FFFFFF",
            "surface_alt": "#F1F5F9",
            "text": "#0F172A",
            "muted": "#475569",
            "border": "#CBD5E1",
            "ce_bg": "#DBEAFE",
            "ce_fg": "#1D4ED8",
            "pe_bg": "#FCE7F3",
            "pe_fg": "#BE185D",
            "profit": "#16A34A",
            "loss": "#DC2626",
            "entry_px": "#0F766E",
            "exit_px": "#C2410C",
            "box_border": "#334155",
            "total_bg": "#EFF6FF",
        }

    override_css = ""
    if theme_choice in ("Dark", "Light"):
        override_css = f"""
        .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] {{
            background-color: {palette["bg"]} !important;
            color: {palette["text"]} !important;
        }}
        [data-testid="stHeader"] {{
            background-color: {palette["bg"]} !important;
            color: {palette["text"]} !important;
        }}
        [data-testid="stSidebar"], [data-testid="stSidebar"] > div {{
            background-color: {palette["sidebar_bg"]} !important;
            color: {palette["text"]} !important;
        }}
        [data-testid="stSidebar"] h1, [data-testid="stSidebar"] h2, [data-testid="stSidebar"] h3,
        [data-testid="stSidebar"] p, [data-testid="stSidebar"] label,
        [data-testid="stSidebar"] span, [data-testid="stSidebar"] summary,
        .stApp h1, .stApp h2, .stApp h3, .stApp h4,
        .stApp p, .stApp label, .stApp [data-testid="stMetricLabel"],
        .stApp [data-testid="stMetricValue"], .stApp .stTabs button {{
            color: {palette["text"]} !important;
        }}
        .stApp [data-testid="stCaptionContainer"] p {{
            color: {palette["muted"]} !important;
        }}
        /* Fix all text inputs, password inputs, number inputs, and selectboxes */
        [data-baseweb="input"],
        [data-baseweb="base-input"],
        [data-testid="stNumberInputContainer"],
        [data-baseweb="select"] > div {{
            background-color: {palette["surface"]} !important;
            color: {palette["text"]} !important;
            border-color: {palette["border"]} !important;
        }}
        [data-baseweb="input"] input,
        [data-baseweb="base-input"] input,
        [data-testid="stNumberInputContainer"] input,
        [data-baseweb="select"] input,
        [data-baseweb="select"] span,
        [data-baseweb="select"] div {{
            background-color: transparent !important;
            color: {palette["text"]} !important;
            -webkit-text-fill-color: {palette["text"]} !important;
        }}
        [data-testid="stNumberInputContainer"] button {{
            background-color: {palette["surface_alt"]} !important;
            color: {palette["text"]} !important;
            border-color: {palette["border"]} !important;
        }}
        [data-baseweb="select"] svg,
        [data-testid="stNumberInputContainer"] svg,
        [data-testid="stExpander"] summary svg {{
            fill: {palette["text"]} !important;
            color: {palette["text"]} !important;
        }}
        /* Selectbox dropdown menu */
        [data-baseweb="popover"],
        [data-baseweb="popover"] > div,
        ul[role="listbox"],
        ul[role="listbox"] li,
        [role="option"] {{
            background-color: {palette["surface"]} !important;
            color: {palette["text"]} !important;
        }}
        [role="option"]:hover,
        [aria-selected="true"] {{
            background-color: {palette["surface_alt"]} !important;
            color: {palette["text"]} !important;
        }}
        /* Expanders, alerts, code blocks */
        [data-testid="stExpander"] details,
        [data-testid="stExpander"] summary {{
            background-color: {palette["surface"]} !important;
            border-color: {palette["border"]} !important;
            color: {palette["text"]} !important;
        }}
        [data-testid="stCode"] pre,
        [data-testid="stCode"] code {{
            background-color: {palette["surface_alt"]} !important;
            color: {palette["text"]} !important;
            border-color: {palette["border"]} !important;
        }}
        /* Metric cards and delta pills */
        [data-testid="stMetric"] {{
            background-color: {palette["surface"]};
            border: 1px solid {palette["border"]};
            border-radius: 10px;
            padding: 10px 14px;
        }}
        [data-testid="stMetricDelta"] {{
            background-color: {palette["surface_alt"]} !important;
            color: {palette["text"]} !important;
            border: 1px solid {palette["border"]};
            padding: 2px 8px;
            border-radius: 999px;
        }}
        [data-testid="stMetricDelta"] svg {{
            fill: currentColor !important;
        }}
        .stButton > button,
        [data-testid="stDownloadButton"] > button,
        [data-testid="stDownloadButton"] a {{
            background-color: {palette["surface_alt"]} !important;
            color: {palette["text"]} !important;
            border: 1px solid {palette["border"]} !important;
        }}
        [data-testid="stDownloadButton"] > button p,
        [data-testid="stDownloadButton"] > button span {{
            color: {palette["text"]} !important;
        }}
        .stButton > button[kind="primary"] {{
            background-color: #2563EB !important;
            color: #FFFFFF !important;
            border-color: #2563EB !important;
        }}
        .stButton > button[kind="primary"] p {{
            color: #FFFFFF !important;
        }}
        /* Header & sidebar collapse/expand arrows + tooltip icons */
        [data-testid="stSidebarCollapseButton"] button,
        [data-testid="stExpandSidebarButton"] button,
        [data-testid="collapsedControl"] button,
        [data-testid="stHeader"] button {{
            background-color: {palette["surface_alt"]} !important;
            color: {palette["text"]} !important;
            border: 1px solid {palette["border"]} !important;
        }}
        [data-testid="stSidebarCollapseButton"] svg,
        [data-testid="stExpandSidebarButton"] svg,
        [data-testid="collapsedControl"] svg,
        [data-testid="stHeader"] svg {{
            color: {palette["text"]} !important;
            fill: {palette["text"]} !important;
        }}
        [data-testid="stTooltipIcon"] svg {{
            color: {palette["muted"]} !important;
            fill: {palette["muted"]} !important;
            stroke: {palette["muted"]} !important;
        }}
        .stApp code, .stMarkdown code {{
            background-color: {palette["surface_alt"]} !important;
            color: {palette["text"]} !important;
            border: 1px solid {palette["border"]};
        }}
        """

    st.markdown(
        f"""
        <style>
        {override_css}
        .ds-table-wrap {{
            width: 100%;
            overflow-x: auto;
            border: 1px solid {palette["border"]};
            border-radius: 10px;
            background: {palette["surface"]};
        }}
        table.ds-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
            color: {palette["text"]};
        }}
        table.ds-table thead th {{
            background: {palette["surface_alt"]};
            color: {palette["muted"]};
            font-weight: 600;
            text-align: left;
            padding: 10px 12px;
            border-bottom: 1px solid {palette["border"]};
            white-space: nowrap;
        }}
        table.ds-table tbody td {{
            padding: 9px 12px;
            border-bottom: 1px solid {palette["border"]};
            white-space: nowrap;
        }}
        table.ds-table tbody tr:hover {{
            background: {palette["surface_alt"]};
        }}
        table.ds-table tfoot td {{
            background: {palette["total_bg"]};
            font-weight: 700;
            padding: 11px 12px;
            border-top: 2px solid {palette["border"]};
            white-space: nowrap;
        }}
        table.ds-legs-table {{
            border-collapse: separate;
            border-spacing: 0;
            padding: 0 8px 8px 8px;
        }}
        table.ds-legs-table thead th {{
            border-bottom: 2px solid {palette["border"]};
        }}
        table.ds-legs-table tbody tr.ds-grp-gap td {{
            height: 8px;
            padding: 0;
            border: none !important;
            background: transparent !important;
        }}
        table.ds-legs-table tbody tr.ds-grp-row td {{
            border-bottom: 1px solid {palette["border"]};
            background: {palette["surface"]};
        }}
        table.ds-legs-table tbody tr.ds-grp-row td:first-child {{
            border-left: 2.5px solid {palette["box_border"]};
        }}
        table.ds-legs-table tbody tr.ds-grp-row td:last-child {{
            border-right: 2.5px solid {palette["box_border"]};
        }}
        table.ds-legs-table tbody tr.ds-grp-top td {{
            border-top: 2.5px solid {palette["box_border"]};
        }}
        table.ds-legs-table tbody tr.ds-grp-top td:first-child {{
            border-top-left-radius: 6px;
        }}
        table.ds-legs-table tbody tr.ds-grp-top td:last-child {{
            border-top-right-radius: 6px;
        }}
        table.ds-legs-table tbody tr.ds-grp-bot td {{
            border-bottom: 2.5px solid {palette["box_border"]};
        }}
        table.ds-legs-table tbody tr.ds-grp-bot td:first-child {{
            border-bottom-left-radius: 6px;
        }}
        table.ds-legs-table tbody tr.ds-grp-bot td:last-child {{
            border-bottom-right-radius: 6px;
        }}
        table.ds-legs-table tbody tr.ds-grp-row:hover td {{
            background: {palette["surface_alt"]};
        }}
        .ds-pill-ce {{
            display: inline-block;
            padding: 2px 8px;
            border-radius: 999px;
            background: {palette["ce_bg"]};
            color: {palette["ce_fg"]};
            font-weight: 700;
            font-size: 12px;
        }}
        .ds-pill-pe {{
            display: inline-block;
            padding: 2px 8px;
            border-radius: 999px;
            background: {palette["pe_bg"]};
            color: {palette["pe_fg"]};
            font-weight: 700;
            font-size: 12px;
        }}
        .ds-ce-text {{ color: {palette["ce_fg"]}; font-weight: 600; }}
        .ds-pe-text {{ color: {palette["pe_fg"]}; font-weight: 600; }}
        .ds-entry-px {{ color: {palette["entry_px"]}; font-weight: 700; }}
        .ds-exit-px {{ color: {palette["exit_px"]}; font-weight: 700; }}
        .ds-profit {{ color: {palette["profit"]}; font-weight: 700; }}
        .ds-loss {{ color: {palette["loss"]}; font-weight: 700; }}
        .ds-neutral {{ color: {palette["text"]}; font-weight: 600; }}
        .ds-total-bar {{
            display: flex;
            flex-wrap: wrap;
            gap: 24px;
            align-items: center;
            justify-content: flex-end;
            margin-top: 10px;
            padding: 10px 16px;
            border: 1px solid {palette["border"]};
            border-radius: 10px;
            background: {palette["total_bg"]};
            color: {palette["text"]};
            font-size: 14px;
        }}
        tr.oc-row .oc-actions {{
            opacity: 0;
            pointer-events: none;
            transition: opacity 0.12s ease;
            display: inline-flex;
            gap: 4px;
            vertical-align: middle;
        }}
        tr.oc-row:hover .oc-actions,
        tr.oc-row:focus-within .oc-actions {{
            opacity: 1;
            pointer-events: auto;
        }}
        a.oc-btn-b {{
            display: inline-block;
            padding: 1px 6px;
            border-radius: 4px;
            background: #1D4ED8 !important;
            color: #FFFFFF !important;
            font-size: 11px;
            font-weight: 700;
            text-decoration: none !important;
            line-height: 1.45;
        }}
        a.oc-btn-b:hover {{
            background: #1E40AF !important;
        }}
        a.oc-btn-s {{
            display: inline-block;
            padding: 1px 6px;
            border-radius: 4px;
            background: #DC2626 !important;
            color: #FFFFFF !important;
            font-size: 11px;
            font-weight: 700;
            text-decoration: none !important;
            line-height: 1.45;
        }}
        a.oc-btn-s:hover {{
            background: #B91C1C !important;
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )


def _fmt_mtm_html(value: float) -> str:
    """Format INR MTM value with green/red color class."""
    if value > 0:
        return f'<span class="ds-profit">+₹{value:,.2f}</span>'
    if value < 0:
        return f'<span class="ds-loss">-₹{abs(value):,.2f}</span>'
    return '<span class="ds-neutral">₹0.00</span>'


def _render_single_legs_table(sub_legs: List[Dict[str, Any]], index_name: str = "") -> None:
    """Render one index's Strategy Legs HTML table with Exit Time, Call/Put colors, and Total MTM footer."""
    call_mtm = round(sum(float(l.get("mtm", 0.0)) for l in sub_legs if l.get("option_type") == "CE"), 2)
    put_mtm = round(sum(float(l.get("mtm", 0.0)) for l in sub_legs if l.get("option_type") == "PE"), 2)
    total_mtm = round(sum(float(l.get("mtm", 0.0)) for l in sub_legs), 2)

    rows_html: List[str] = []
    group_keys = [
        (str(leg.get("index_name", "")), str(leg.get("role", "")), int(leg.get("window_index", 0)))
        for leg in sub_legs
    ]
    for idx, leg in enumerate(sub_legs):
        opt_type = str(leg.get("option_type", "")).upper()
        is_ce = opt_type == "CE"
        pill_cls = "ds-pill-ce" if is_ce else "ds-pill-pe"
        text_cls = "ds-ce-text" if is_ce else "ds-pe-text"
        opt_label = "CALL (CE)" if is_ce else "PUT (PE)"

        symbol_raw = str(leg.get("trading_symbol", ""))
        symbol_esc = html.escape(symbol_raw)
        if symbol_esc.endswith(("CE", "PE")):
            sym_html = f'<span class="{text_cls}">{symbol_esc[:-2]}</span> <span class="{pill_cls}">{opt_label}</span>'
        else:
            sym_html = f'<span class="{text_cls}">{symbol_esc}</span> <span class="{pill_cls}">{opt_label}</span>'

        exit_time_val = html.escape(str(leg.get("exit_time") or "—"))
        exit_px_val = float(leg.get("exit_price") or 0.0)
        exit_px_str = f"{exit_px_val:.2f}" if exit_px_val > 0 else "—"
        sl_trig_val = float(leg.get("sl_trigger") or 0.0)
        sl_trig_str = f"{sl_trig_val:.2f}" if sl_trig_val > 0 else "—"

        cur_key = group_keys[idx]
        is_first = idx == 0 or group_keys[idx - 1] != cur_key
        is_last = idx == len(sub_legs) - 1 or group_keys[idx + 1] != cur_key
        if is_first:
            rows_html.append('<tr class="ds-grp-gap"><td colspan="17"></td></tr>')

        row_classes = ["ds-grp-row"]
        if is_first:
            row_classes.append("ds-grp-top")
        if is_last:
            row_classes.append("ds-grp-bot")

        rows_html.append(
            f'<tr class="{" ".join(row_classes)}">'
            f"<td>{html.escape(str(leg.get('index_name', '')))}</td>"
            f"<td>{html.escape(str(leg.get('role', '')))}</td>"
            f"<td>{html.escape(str(leg.get('window_index', '')))}</td>"
            f"<td>{sym_html}</td>"
            f"<td>{html.escape(str(leg.get('expiry') or '—'))}</td>"
            f"<td>{html.escape(str(leg.get('side', '')))}</td>"
            f"<td>{html.escape(str(leg.get('quantity', '')))}</td>"
            f"<td>{html.escape(str(leg.get('entry_time') or '—'))}</td>"
            f'<td><span class="ds-entry-px">{float(leg.get("entry_price") or 0.0):.2f}</span></td>'
            f"<td>{exit_time_val}</td>"
            f'<td><span class="ds-exit-px">{exit_px_str}</span></td>'
            f"<td>{float(leg.get('current_ltp') or 0.0):.2f}</td>"
            f"<td>{sl_trig_str}</td>"
            f"<td>{html.escape(str(leg.get('sl_order_id') or '—'))}</td>"
            f"<td>{html.escape(str(leg.get('status', '')))}</td>"
            f"<td>{html.escape(str(leg.get('exit_reason') or '—'))}</td>"
            f"<td>{_fmt_mtm_html(float(leg.get('mtm') or 0.0))}</td>"
            "</tr>"
        )
    if sub_legs:
        rows_html.append('<tr class="ds-grp-gap"><td colspan="17"></td></tr>')

    total_label = f"{index_name} Total MTM" if index_name else "Total MTM"
    table_html = (
        '<div class="ds-table-wrap">'
        '<table class="ds-table ds-legs-table">'
        "<thead><tr>"
        "<th>Index</th><th>Role</th><th>Win#</th><th>Symbol (Call / Put)</th>"
        "<th>Expiry</th><th>Side</th><th>Qty</th><th>Entry Time</th><th>Entry ₹</th>"
        "<th>Exit Time</th><th>Exit ₹</th><th>LTP ₹</th><th>SL Trigger ₹</th>"
        "<th>SL Order ID</th><th>Status</th><th>Exit Reason</th><th>MTM ₹</th>"
        "</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "<tfoot><tr>"
        f'<td colspan="16" style="text-align:right;">{html.escape(total_label)}</td>'
        f"<td>{_fmt_mtm_html(total_mtm)}</td>"
        "</tr></tfoot>"
        "</table></div>"
        '<div class="ds-total-bar">'
        f'<span><span class="ds-pill-ce">CALL Total</span> {_fmt_mtm_html(call_mtm)}</span>'
        f'<span><span class="ds-pill-pe">PUT Total</span> {_fmt_mtm_html(put_mtm)}</span>'
        f'<span><strong>{html.escape(total_label)}:</strong> {_fmt_mtm_html(total_mtm)}</span>'
        "</div>"
    )
    st.markdown(table_html, unsafe_allow_html=True)


def _render_strategy_legs_table(legs: List[Dict[str, Any]]) -> None:
    """Render separate Strategy Legs tables for NIFTY and SENSEX so each index P/L is clear."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for leg in legs:
        idx_key = str(leg.get("index_name") or "OTHER").upper()
        grouped.setdefault(idx_key, []).append(leg)

    ordered_keys = [k for k in ("NIFTY", "SENSEX") if k in grouped] + [
        k for k in grouped if k not in ("NIFTY", "SENSEX")
    ]
    for idx_key in ordered_keys:
        st.markdown(f"**{idx_key} Positions ({len(grouped[idx_key])} legs)**")
        _render_single_legs_table(grouped[idx_key], index_name=idx_key)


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


def _render_single_window_pnl_table(rows: List[Dict[str, Any]], index_name: str) -> None:
    """Render one index's per-window P/L table with its own CE/PE/Total footer."""
    total_ce = round(sum(r["ce_pnl"] for r in rows if r["has_trades"]), 2)
    total_pe = round(sum(r["pe_pnl"] for r in rows if r["has_trades"]), 2)
    grand_total = round(sum(r["total_pnl"] for r in rows if r["has_trades"]), 2)

    body_html: List[str] = []
    for r in rows:
        if r["has_trades"]:
            ce_cell = _fmt_mtm_html(r["ce_pnl"])
            pe_cell = _fmt_mtm_html(r["pe_pnl"])
            tot_cell = _fmt_mtm_html(r["total_pnl"])
        else:
            ce_cell = '<span class="ds-neutral">—</span>'
            pe_cell = '<span class="ds-neutral">—</span>'
            tot_cell = '<span class="ds-neutral">—</span>'

        body_html.append(
            "<tr>"
            f"<td><strong>{html.escape(r['label'])}</strong></td>"
            f"<td>{html.escape(r['time_slot'])}</td>"
            f"<td>{ce_cell}</td>"
            f"<td>{pe_cell}</td>"
            f"<td>{tot_cell}</td>"
            f"<td>{html.escape(r['status'])}</td>"
            "</tr>"
        )

    win_html = (
        '<div class="ds-table-wrap">'
        '<table class="ds-table">'
        "<thead><tr>"
        "<th>Straddle Window</th><th>Time Slot</th>"
        '<th><span class="ds-ce-text">CALL (CE) P/L</span></th>'
        '<th><span class="ds-pe-text">PUT (PE) P/L</span></th>'
        "<th>Window Total P/L</th><th>Status</th>"
        "</tr></thead>"
        f"<tbody>{''.join(body_html)}</tbody>"
        "<tfoot><tr>"
        f'<td colspan="2">{html.escape(index_name)} Total P/L</td>'
        f"<td>{_fmt_mtm_html(total_ce)}</td>"
        f"<td>{_fmt_mtm_html(total_pe)}</td>"
        f"<td>{_fmt_mtm_html(grand_total)}</td>"
        "<td></td>"
        "</tr></tfoot>"
        "</table></div>"
    )
    st.markdown(win_html, unsafe_allow_html=True)


def _render_window_pnl_summary(legs: List[Dict[str, Any]], snap: Dict[str, Any]) -> None:
    """Render separate per-window P/L tables for NIFTY and SENSEX."""
    all_rows = _compute_window_pnl_rows(legs, snap)
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in all_rows:
        idx_key = str(r.get("index_name") or "NIFTY").upper()
        grouped.setdefault(idx_key, []).append(r)

    ordered_keys = [k for k in ("NIFTY", "SENSEX") if k in grouped] + [
        k for k in grouped if k not in ("NIFTY", "SENSEX")
    ]
    for idx_key in ordered_keys:
        st.markdown(f"**{idx_key} — Window-wise P/L**")
        _render_single_window_pnl_table(grouped[idx_key], index_name=idx_key)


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


def _render_mtm_chart(
    mtm_history: List[Dict[str, Any]],
    current_mtm: float,
    is_dark: bool,
) -> None:
    """Render interactive 1-minute Session P&L chart with favourable/adverse stats and hover tooltip."""
    if not mtm_history:
        st.info("1-minute MTM chart will appear as soon as the first leg is entered.")
        return

    rows: List[Dict[str, Any]] = []
    for idx, pt in enumerate(mtm_history):
        val = round(float(pt.get("mtm", 0.0)), 2)
        sign = "+" if val > 0 else ("-" if val < 0 else "")
        rows.append(
            {
                "idx": idx,
                "time": str(pt.get("time", "")),
                "mtm": val,
                "pos_mtm": max(0.0, val),
                "neg_mtm": min(0.0, val),
                "zero": 0.0,
                "mtm_fmt": f"{sign}₹{abs(val):,.2f}",
                "is_last": idx == len(mtm_history) - 1,
            }
        )

    df = pd.DataFrame(rows)
    fav_row = max(rows, key=lambda r: r["mtm"])
    adv_row = min(rows, key=lambda r: r["mtm"])

    bg_card = "#161B22" if is_dark else "#FFFFFF"
    border_col = "#2D3748" if is_dark else "#CBD5E1"
    text_col = "#F1F5F9" if is_dark else "#0F172A"
    muted_col = "#94A3B8" if is_dark else "#64748B"
    grid_col = "#242C3A" if is_dark else "#E2E8F0"
    line_col = "#16A34A" if current_mtm >= 0 else "#DC2626"

    header_html = (
        f'<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;'
        f'padding:10px 14px;border:1px solid {border_col};border-radius:10px 10px 0 0;'
        f'background:{bg_card};color:{text_col};font-size:13px;">'
        f'<span><strong>Session P&amp;L (₹)</strong> – 1-minute marks · hover for time / value</span>'
        f'<span style="color:{muted_col};">'
        f'favourable <span class="ds-profit">{html.escape(fav_row["mtm_fmt"])} @ {html.escape(fav_row["time"])}</span>'
        f' &nbsp;·&nbsp; '
        f'adverse <span class="ds-loss">{html.escape(adv_row["mtm_fmt"])} @ {html.escape(adv_row["time"])}</span>'
        f'</span></div>'
    )
    st.markdown(header_html, unsafe_allow_html=True)

    x_enc = alt.X(
        "time:N",
        sort=alt.EncodingSortField(field="idx", order="ascending"),
        axis=alt.Axis(title=None, labelOverlap=True, labelAngle=0, labelColor=muted_col),
    )
    y_enc = alt.Y(
        "mtm:Q",
        axis=alt.Axis(title=None, gridColor=grid_col, labelColor=muted_col, format=",.0f"),
    )

    hover = alt.selection_point(
        name="mtm_hover",
        fields=["idx"],
        nearest=True,
        on="pointerover",
        empty=False,
    )

    pos_area = (
        alt.Chart(df)
        .mark_area(color="#16A34A", opacity=0.14, interpolate="linear")
        .encode(x=x_enc, y="pos_mtm:Q", y2="zero:Q")
    )
    neg_area = (
        alt.Chart(df)
        .mark_area(color="#DC2626", opacity=0.14, interpolate="linear")
        .encode(x=x_enc, y="neg_mtm:Q", y2="zero:Q")
    )
    line = (
        alt.Chart(df)
        .mark_line(color=line_col, strokeWidth=2.2, interpolate="linear")
        .encode(x=x_enc, y=y_enc)
    )
    zero_rule = (
        alt.Chart(pd.DataFrame({"zero": [0.0]}))
        .mark_rule(color=muted_col, strokeDash=[4, 4], strokeWidth=1)
        .encode(y="zero:Q")
    )
    last_dot = (
        alt.Chart(df[df["is_last"]])
        .mark_circle(color=line_col, size=65)
        .encode(x=x_enc, y=y_enc)
    )
    last_label = (
        alt.Chart(df[df["is_last"]])
        .mark_text(align="left", dx=8, dy=-8, color=line_col, fontWeight="bold", fontSize=12)
        .encode(x=x_enc, y=y_enc, text="mtm_fmt:N")
    )
    hover_rule = (
        alt.Chart(df)
        .mark_rule(color=muted_col, strokeDash=[3, 3], strokeWidth=1.4)
        .encode(x=x_enc)
        .transform_filter(hover)
    )
    hover_dot = (
        alt.Chart(df)
        .mark_circle(color=line_col, size=85, stroke=bg_card, strokeWidth=2)
        .encode(x=x_enc, y=y_enc)
        .transform_filter(hover)
    )
    selectors = (
        alt.Chart(df)
        .mark_rule(opacity=0, strokeWidth=18)
        .encode(
            x=x_enc,
            tooltip=[
                alt.Tooltip("time:N", title="Time (IST)"),
                alt.Tooltip("mtm_fmt:N", title="MTM (₹)"),
            ],
        )
        .add_params(hover)
    )

    chart = (
        alt.layer(
            zero_rule,
            pos_area,
            neg_area,
            line,
            last_dot,
            last_label,
            hover_rule,
            hover_dot,
            selectors,
        )
        .properties(height=240, background=bg_card)
        .configure_view(stroke=border_col, strokeWidth=1)
    )
    st.altair_chart(chart, width="stretch")


def _fmt_oi_compact(val: float) -> str:
    """Format Indian OI numbers compactly (Cr / L / K)."""
    abs_v = abs(val)
    sign = "-" if val < 0 else ""
    if abs_v >= 10_000_000:
        return f"{sign}{abs_v / 10_000_000:.2f}Cr"
    if abs_v >= 100_000:
        return f"{sign}{abs_v / 100_000:.1f}L"
    if abs_v >= 1_000:
        return f"{sign}{abs_v / 1_000:.1f}K"
    return f"{int(val)}" if val else "0"


def _render_option_chain(
    chain: Dict[str, Any],
    legs: List[Dict[str, Any]],
    is_dark: bool,
) -> None:
    """Render Option Chain table centered on ATM with Call/Put LTPs, OI bars, and active leg badges."""
    rows: List[Dict[str, Any]] = chain.get("rows", [])
    if not rows:
        st.info("No option chain strikes available for this expiry.")
        return

    index_name = str(chain.get("index_name") or "NIFTY").upper()
    atm = int(chain.get("atm", 0))
    expiry_str = str(chain.get("expiry", ""))

    # Map open positions onto (strike, option_type) for B/S badges
    pos_badges: Dict[Tuple[int, str], List[str]] = {}
    for leg in legs:
        if leg.get("status") != "OPEN" or str(leg.get("index_name") or "").upper() != index_name:
            continue
        if expiry_str and leg.get("expiry") and leg.get("expiry") != expiry_str:
            continue
        st_k = int(round(float(leg.get("strike") or 0)))
        opt_t = str(leg.get("option_type") or "").upper()
        side_ch = "B" if leg.get("side") == "BUY" else "S"
        pos_badges.setdefault((st_k, opt_t), []).append(side_ch)

    if is_dark:
        bg = "#161B22"
        bg_hdr = "#1D2430"
        border = "#2D3748"
        text = "#F1F5F9"
        muted = "#94A3B8"
        itm_bg = "rgba(234, 179, 8, 0.12)"
        atm_bg = "rgba(56, 189, 248, 0.16)"
        ce_bar = "#F87171"
        pe_bar = "#34D399"
    else:
        bg = "#FFFFFF"
        bg_hdr = "#F8FAFC"
        border = "#E2E8F0"
        text = "#0F172A"
        muted = "#64748B"
        itm_bg = "#FEFCE8"
        atm_bg = "#E0F2FE"
        ce_bar = "#FCA5A5"
        pe_bar = "#6EE7B7"

    max_oi = max(
        [max(r["ce_oi"], r["pe_oi"]) for r in rows] + [1.0]
    )

    summary_html = (
        f'<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;'
        f'gap:10px;padding:6px 10px;border:1px solid {border};border-radius:8px 8px 0 0;'
        f'background:{bg_hdr};color:{text};font-size:11.5px;">'
        f'<span><strong>Exp:</strong> {html.escape(expiry_str)} ({chain.get("dte", 0)} DTE) &nbsp;•&nbsp; '
        f'<strong>Spot:</strong> {chain.get("spot", 0.0):,.2f} &nbsp;•&nbsp; '
        f'<strong>ATM:</strong> {atm} &nbsp;•&nbsp; '
        f'<strong>Straddle:</strong> ₹{chain.get("straddle_prem", 0.0):,.2f}</span>'
        f'<span><strong>PCR:</strong> {chain.get("pcr", 0.0):.2f} &nbsp;•&nbsp; '
        f'<span style="color:#DC2626;font-weight:600;">CE OI: {_fmt_oi_compact(chain.get("total_ce_oi", 0.0))}</span>'
        f' &nbsp;|&nbsp; '
        f'<span style="color:#16A34A;font-weight:600;">PE OI: {_fmt_oi_compact(chain.get("total_pe_oi", 0.0))}</span>'
        f' &nbsp;•&nbsp; <strong>Max Pain:</strong> {chain.get("max_pain", atm)}</span>'
        f'</div>'
    )

    body_rows: List[str] = []
    spot_val = float(chain.get("spot", 0.0))
    spot_inserted = False

    def _spot_divider_row() -> str:
        return (
            f'<tr><td colspan="7" style="padding:3px 0;background:{bg};border-bottom:1px solid {border};text-align:center;">'
            f'<span style="display:inline-block;padding:2px 14px;border:1.5px solid #1D4ED8;border-radius:999px;'
            f'background:{bg};color:#1D4ED8;font-size:12px;font-weight:700;">'
            f'Spot price {spot_val:,.2f}</span></td></tr>'
        )

    def _hover_bs(strike_val: int, opt_type: str) -> str:
        q_buy = urllib.parse.urlencode({"oc_act": "B", "oc_opt": opt_type, "oc_strike": strike_val, "oc_exp": expiry_str, "oc_idx": index_name})
        q_sell = urllib.parse.urlencode({"oc_act": "S", "oc_opt": opt_type, "oc_strike": strike_val, "oc_exp": expiry_str, "oc_idx": index_name})
        return (
            f'<span class="oc-actions">'
            f'<a class="oc-btn-b" href="?{q_buy}" target="_self" title="BUY {strike_val} {opt_type}">B</a>'
            f'<a class="oc-btn-s" href="?{q_sell}" target="_self" title="SELL {strike_val} {opt_type}">S</a>'
            f'</span>'
        )

    for r in rows:
        s = int(r["strike"])
        if not spot_inserted and spot_val > 0 and s >= spot_val:
            body_rows.append(_spot_divider_row())
            spot_inserted = True

        is_atm = bool(r["is_atm"])
        ce_bg = atm_bg if is_atm else (itm_bg if s < atm else bg)
        pe_bg = atm_bg if is_atm else (itm_bg if s > atm else bg)
        mid_bg = atm_bg if is_atm else bg

        def _badge_html(side_list: List[str]) -> str:
            out = ""
            for ch in side_list:
                col = "#2563EB" if ch == "B" else "#DC2626"
                out += (
                    f'<span style="display:inline-block;margin:0 2px;padding:1px 5px;border:1px solid {col};'
                    f'border-radius:4px;color:{col};font-size:11px;font-weight:700;">{ch}</span>'
                )
            return out

        ce_badges = _badge_html(pos_badges.get((s, "CE"), []))
        pe_badges = _badge_html(pos_badges.get((s, "PE"), []))

        ce_chg = float(r["ce_chg_pct"])
        pe_chg = float(r["pe_chg_pct"])
        ce_chg_col = "#16A34A" if ce_chg >= 0 else "#DC2626"
        pe_chg_col = "#16A34A" if pe_chg >= 0 else "#DC2626"

        ce_ltp_txt = f"{r['ce_ltp']:.2f}" if r["ce_ltp"] > 0 else "—"
        pe_ltp_txt = f"{r['pe_ltp']:.2f}" if r["pe_ltp"] > 0 else "—"
        ce_chg_txt = f'<span style="color:{ce_chg_col};font-size:11px;">({ce_chg:+.1f}%)</span>' if r["ce_ltp"] > 0 else ""
        pe_chg_txt = f'<span style="color:{pe_chg_col};font-size:11px;">({pe_chg:+.1f}%)</span>' if r["pe_ltp"] > 0 else ""

        ce_delta_txt = f"{float(r.get('ce_delta', 0.0)):.2f}"
        pe_delta_txt = f"{float(r.get('pe_delta', 0.0)):.2f}"
        ce_iv_txt = f"{float(r.get('ce_iv', 0.0)):.1f}%"
        pe_iv_txt = f"{float(r.get('pe_iv', 0.0)):.1f}%"

        ce_w = min(100, int((r["ce_oi"] / max_oi) * 100)) if r["ce_oi"] > 0 else 0
        pe_w = min(100, int((r["pe_oi"] / max_oi) * 100)) if r["pe_oi"] > 0 else 0

        ce_oi_txt = (
            f"{_fmt_oi_compact(r['ce_oi'])} <span style='color:{muted};font-size:11px;'>({_fmt_oi_compact(r['ce_oi_chg'])})</span>"
            if r["ce_oi"] > 0
            else "—"
        )
        pe_oi_txt = (
            f"{_fmt_oi_compact(r['pe_oi'])} <span style='color:{muted};font-size:11px;'>({_fmt_oi_compact(r['pe_oi_chg'])})</span>"
            if r["pe_oi"] > 0
            else "—"
        )

        strike_label = f"<strong>{s}</strong>" + (f" <span style='color:{muted};font-size:11px;'>(ATM)</span>" if is_atm else "")

        body_rows.append(
            '<tr class="oc-row">'
            f'<td style="background:{ce_bg};text-align:right;padding:3px 5px;border-bottom:1px solid {border};min-width:74px;">'
            f'<div style="font-size:10.5px;color:{text};">{ce_oi_txt}</div>'
            f'<div style="height:3px;background:{ce_bar};width:{ce_w}%;margin-left:auto;border-radius:2px;"></div></td>'
            f'<td style="background:{ce_bg};text-align:right;padding:3px 5px;border-bottom:1px solid {border};color:{text};font-size:11px;white-space:nowrap;">'
            f'<strong>{ce_delta_txt}</strong> <span style="color:{muted};font-size:10px;">({ce_iv_txt})</span></td>'
            f'<td style="background:{ce_bg};text-align:right;padding:3px 5px;border-bottom:1px solid {border};white-space:nowrap;font-size:11.5px;">'
            f'{_hover_bs(s, "CE")} {ce_badges} <strong style="color:{text};">{ce_ltp_txt}</strong> {ce_chg_txt}</td>'
            f'<td style="background:{mid_bg};text-align:center;padding:3px 6px;border-bottom:1px solid {border};'
            f'border-left:1px solid {border};border-right:1px solid {border};color:{text};white-space:nowrap;font-size:11.5px;">{strike_label}</td>'
            f'<td style="background:{pe_bg};text-align:left;padding:3px 5px;border-bottom:1px solid {border};white-space:nowrap;font-size:11.5px;">'
            f'<strong style="color:{text};">{pe_ltp_txt}</strong> {pe_chg_txt} {pe_badges} {_hover_bs(s, "PE")}</td>'
            f'<td style="background:{pe_bg};text-align:left;padding:3px 5px;border-bottom:1px solid {border};color:{text};font-size:11px;white-space:nowrap;">'
            f'<strong>{pe_delta_txt}</strong> <span style="color:{muted};font-size:10px;">({pe_iv_txt})</span></td>'
            f'<td style="background:{pe_bg};text-align:left;padding:3px 5px;border-bottom:1px solid {border};min-width:74px;">'
            f'<div style="font-size:10.5px;color:{text};">{pe_oi_txt}</div>'
            f'<div style="height:3px;background:{pe_bar};width:{pe_w}%;border-radius:2px;"></div></td>'
            "</tr>"
        )

    th_base = f"position:sticky;top:0;z-index:2;background:{bg_hdr};padding:5px 5px;border-bottom:1px solid {border};"
    table_html = (
        summary_html
        + f'<div style="width:100%;max-height:510px;overflow:auto;border:1px solid {border};border-top:none;border-radius:0 0 8px 8px;background:{bg};">'
        f'<table style="width:100%;border-collapse:collapse;font-size:11.5px;">'
        f'<thead><tr style="color:{muted};font-size:10.5px;">'
        f'<th style="{th_base}text-align:right;">Call OI (Chg)</th>'
        f'<th style="{th_base}text-align:right;">Call Δ (IV)</th>'
        f'<th style="{th_base}text-align:right;">Call LTP</th>'
        f'<th style="{th_base}text-align:center;">Strike</th>'
        f'<th style="{th_base}text-align:left;">Put LTP</th>'
        f'<th style="{th_base}text-align:left;">Put Δ (IV)</th>'
        f'<th style="{th_base}text-align:left;">Put OI (Chg)</th>'
        f'</tr></thead><tbody>{"".join(body_rows)}</tbody></table></div>'
    )
    st.markdown(table_html, unsafe_allow_html=True)


def _render_basket_payoff_chart(
    basket: List[Dict[str, Any]],
    chain: Dict[str, Any],
    is_dark: bool,
    index_name: str = "NIFTY",
) -> None:
    """Render compact Stockmock-style Payoff Chart (Expiry + T+0 dashed curve) fitting one screen."""
    cfg = INDEX_CONFIGS[index_name.upper()]
    kp = cfg.name.lower()

    if not basket:
        st.info(f"**📈 {cfg.name} Payoff Chart** — Hover any strike on the left and click **B** (Buy) or **S** (Sell) to plot live payoff.")
        return

    spot = float(chain.get("spot") or 0.0)
    dte = int(chain.get("dte") or 0)
    max_dte = float(max(1, dte))
    rows = chain.get("rows", [])
    atm_row = next((r for r in rows if r.get("is_atm")), None)
    atm_iv = float(atm_row.get("ce_iv") or atm_row.get("pe_iv") or 14.0) if atm_row else 14.0
    if atm_iv <= 0:
        atm_iv = 14.0

    tgt_key = f"{kp}_payoff_target_dte"
    iv_key = f"{kp}_payoff_iv_shift"
    if tgt_key in st.session_state and float(st.session_state[tgt_key]) > max_dte:
        st.session_state[tgt_key] = max_dte
    target_dte = float(st.session_state.get(tgt_key, max_dte))
    iv_shift = float(st.session_state.get(iv_key, 0.0))

    payoff = engine.compute_basket_payoff(
        basket,
        spot=spot,
        dte_days=max_dte,
        iv_pct=atm_iv,
        target_dte_days=target_dte,
        iv_shift_pct=iv_shift,
    )
    net_prem = float(payoff["net_premium"])
    net_label = "Net Credit" if net_prem >= 0 else "Net Debit"
    max_p = payoff["max_profit"]
    max_l = payoff["max_loss"]
    pop_val = float(payoff.get("pop") or 0.0)
    be_list = payoff["breakevens"]

    if be_list and spot > 0:
        be_txt = ", ".join(f"{b} ({((b - spot) / spot) * 100:+.1f}%)" for b in be_list)
    elif be_list:
        be_txt = ", ".join(str(b) for b in be_list)
    else:
        be_txt = "—"

    max_p_txt = "Unlimited" if max_p is None else (f"+₹{max_p:,.0f}" if max_p >= 0 else f"-₹{abs(max_p):,.0f}")
    max_l_txt = "Unlimited" if max_l is None else (f"-₹{abs(max_l):,.0f}" if max_l < 0 else f"+₹{max_l:,.0f}")
    max_p_col = "#16A34A" if (max_p is None or max_p >= 0) else "#DC2626"
    max_l_col = "#DC2626" if (max_l is None or max_l < 0) else "#16A34A"
    net_col = "#16A34A" if net_prem >= 0 else "#DC2626"

    hdr_bg = "#1D2430" if is_dark else "#F8FAFC"
    hdr_bdr = "#2D3748" if is_dark else "#E2E8F0"
    hdr_lbl = "#94A3B8" if is_dark else "#64748B"
    hdr_txt = "#F1F5F9" if is_dark else "#0F172A"

    metrics_html = (
        f'<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;'
        f'gap:10px;padding:6px 12px;margin-bottom:4px;border:1px solid {hdr_bdr};border-radius:8px;'
        f'background:{hdr_bg};font-size:12px;">'
        f'<div><div style="color:{hdr_lbl};font-size:10.5px;">Max Profit</div>'
        f'<div style="color:{max_p_col};font-weight:700;">{max_p_txt}</div></div>'
        f'<div><div style="color:{hdr_lbl};font-size:10.5px;">Max Loss</div>'
        f'<div style="color:{max_l_col};font-weight:700;">{max_l_txt}</div></div>'
        f'<div><div style="color:{hdr_lbl};font-size:10.5px;">POP</div>'
        f'<div style="color:{hdr_txt};font-weight:700;">{pop_val:.1f}%</div></div>'
        f'<div><div style="color:{hdr_lbl};font-size:10.5px;">{net_label}</div>'
        f'<div style="color:{net_col};font-weight:700;">₹{abs(net_prem):,.0f}</div></div>'
        f'<div><div style="color:{hdr_lbl};font-size:10.5px;">Breakevens</div>'
        f'<div style="color:{hdr_txt};font-weight:700;">{html.escape(be_txt)}</div></div>'
        f'</div>'
    )
    st.markdown(metrics_html, unsafe_allow_html=True)

    curve = payoff.get("curve") or []
    if not curve:
        return

    df_curve = pd.DataFrame(curve)
    df_curve["profit_area"] = df_curve["expiry_pnl"].clip(lower=0.0)
    df_curve["loss_area"] = df_curve["expiry_pnl"].clip(upper=0.0)
    df_curve["zero"] = 0.0

    axis_col = "#94A3B8" if is_dark else "#475569"
    grid_col = "rgba(148,163,184,0.16)" if is_dark else "rgba(148,163,184,0.28)"
    exp_line_col = "#A78BFA" if is_dark else "#1E293B"
    tgt_line_col = "#38BDF8" if is_dark else "#0284C7"

    base = alt.Chart(df_curve).encode(
        x=alt.X("spot:Q", title=None, scale=alt.Scale(zero=False), axis=alt.Axis(labelColor=axis_col, gridColor=grid_col))
    )

    profit_area = base.mark_area(color="#22C55E", opacity=0.22).encode(
        y=alt.Y("profit_area:Q", title="P&L (₹)", axis=alt.Axis(labelColor=axis_col, titleColor=axis_col, gridColor=grid_col)),
        y2="zero:Q",
    )
    loss_area = base.mark_area(color="#EF4444", opacity=0.20).encode(
        y="loss_area:Q",
        y2="zero:Q",
    )
    zero_rule = base.mark_rule(color=axis_col, strokeWidth=1, opacity=0.7).encode(y="zero:Q")

    expiry_line = base.mark_line(color=exp_line_col, strokeWidth=2.2).encode(
        y="expiry_pnl:Q",
        tooltip=[
            alt.Tooltip("spot:Q", title="Spot", format=",.0f"),
            alt.Tooltip("expiry_pnl:Q", title="Expiry P&L (₹)", format=",.2f"),
            alt.Tooltip("target_pnl:Q", title="Target T+0 P&L (₹)", format=",.2f"),
        ],
    )
    target_line = base.mark_line(color=tgt_line_col, strokeWidth=1.9, strokeDash=[5, 4]).encode(
        y="target_pnl:Q",
    )

    layers = [profit_area, loss_area, zero_rule, expiry_line, target_line]
    if spot > 0:
        spot_df = pd.DataFrame([{"spot": spot, "label": f"Spot: {spot:,.1f}"}])
        spot_rule = alt.Chart(spot_df).mark_rule(color="#64748B", strokeWidth=1.4, strokeDash=[3, 3]).encode(
            x="spot:Q"
        )
        spot_text = alt.Chart(spot_df).mark_text(
            align="left", dx=5, dy=-6, fontSize=10.5, fontWeight="bold", color=axis_col
        ).encode(x="spot:Q", y=alt.value(12), text="label:N")
        layers.extend([spot_rule, spot_text])

    chart = (
        alt.layer(*layers)
        .properties(height=180)
        .configure_view(strokeWidth=0)
        .interactive()
    )
    st.altair_chart(chart, width="stretch")

    sc1, sc2 = st.columns(2)
    with sc1:
        st.number_input(
            "Target Days Left (Today → Expiry)",
            min_value=0.0,
            max_value=max_dte,
            value=min(max_dte, target_dte),
            step=0.5,
            key=tgt_key,
            help="Reduce toward 0 to simulate time decay up to expiry (blue dashed line).",
        )
    with sc2:
        st.number_input(
            "Change IV (%)",
            min_value=-10.0,
            max_value=10.0,
            value=iv_shift,
            step=0.5,
            key=iv_key,
            help="Simulate an IV drop or spike on the blue dashed Target P&L curve.",
        )


def _render_basket_builder(
    snap: Dict[str, Any],
    exp_list: List[str],
    effective_exp_str: str,
    is_dark: bool,
    index_name: str = "NIFTY",
    show_payoff_metrics: bool = True,
) -> None:
    """Render interactive Option Strategy Basket directly below the Option Chain."""
    cfg = INDEX_CONFIGS[index_name.upper()]
    kp = cfg.name.lower()
    feedback_key = f"{kp}_basket_feedback"

    bh1, bh2 = st.columns([5.5, 1.5])
    with bh1:
        st.markdown(f"**🧺 {cfg.name} Basket ({len([b for b in snap.get('basket', []) if str(b.get('index_name') or 'NIFTY').upper() == cfg.name])} legs)**")
    with bh2:
        if st.button("🔄 Refresh LTP", key=f"{kp}_basket_refresh_ltp", width="stretch"):
            engine.refresh_basket_quotes(index_name=cfg.name)
            st.rerun()

    # Quick Add bar (alternative to clicking hover B/S in Option Chain)
    with st.expander("➕ Quick Add Strike to Basket (or hover any strike above and click B / S)", expanded=False):
        qa1, qa2, qa3, qa4, qa5 = st.columns([1.2, 1.8, 1.2, 2.2, 1.6])
        qa_side = qa1.selectbox("Side", ["B", "S"], format_func=lambda x: "BUY (B)" if x == "B" else "SELL (S)", key=f"{kp}_qa_side")
        default_atm = int(snap.get(f"{kp}_atm") or (25950 if cfg.name == "NIFTY" else 80500))
        qa_strike = int(
            qa2.number_input(
                "Strike",
                min_value=5000,
                max_value=200000,
                value=default_atm,
                step=cfg.strike_step,
                key=f"{kp}_qa_strike",
            )
        )
        qa_opt = qa3.selectbox("Type", ["CE", "PE"], key=f"{kp}_qa_opt")
        qa_exp_opts = exp_list or ([effective_exp_str] if effective_exp_str else ["2026-12-15"])
        qa_exp_idx = qa_exp_opts.index(effective_exp_str) if effective_exp_str in qa_exp_opts else 0
        qa_exp = qa4.selectbox("Expiry", qa_exp_opts, index=qa_exp_idx, key=f"{kp}_qa_exp")
        qa5.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
        if qa5.button("➕ Add Leg", key=f"{kp}_qa_add_btn", width="stretch"):
            engine.add_to_basket(qa_exp, qa_strike, qa_opt, qa_side, index_name=cfg.name)
            st.rerun()

    basket: List[Dict[str, Any]] = [
        b for b in snap.get("basket", []) if str(b.get("index_name") or "NIFTY").upper() == cfg.name
    ]
    if st.session_state.get(feedback_key):
        ok_flag, msgs = st.session_state[feedback_key]
        if ok_flag:
            st.success(" | ".join(msgs))
        else:
            st.error(" | ".join(msgs))

    if not basket:
        st.info(f"{cfg.name} basket is empty. Hover any strike in the Option Chain above and click **B** (Buy) or **S** (Sell) to add legs.")
        return

    if show_payoff_metrics:
        payoff = engine.compute_basket_payoff(basket)
        net_prem = float(payoff["net_premium"])
        net_label = "Net Credit" if net_prem >= 0 else "Net Debit"
        max_p = payoff["max_profit"]
        max_l = payoff["max_loss"]
        be_list = payoff["breakevens"]

        pm1, pm2, pm3, pm4 = st.columns(4)
        pm1.metric(net_label, f"₹{abs(net_prem):,.2f}")
        pm2.metric("Max Profit", "Unlimited" if max_p is None else f"+₹{max_p:,.2f}" if max_p >= 0 else f"-₹{abs(max_p):,.2f}")
        pm3.metric("Max Loss", "Unlimited" if max_l is None else f"-₹{abs(max_l):,.2f}" if max_l < 0 else f"+₹{max_l:,.2f}")
        pm4.metric("Breakevens", ", ".join(str(b) for b in be_list) if be_list else "—")

    # Header row
    bk_col_spec = [2.1, 0.7, 1.35, 0.9, 1.45, 0.95, 1.45, 0.7]
    h_cols = st.columns(bk_col_spec)
    h_cols[0].markdown("**Option / LTP**")
    h_cols[1].markdown("**B/S**")
    h_cols[2].markdown("**Strike**")
    h_cols[3].markdown("**Type**")
    h_cols[4].markdown("**Expiry**")
    h_cols[5].markdown("**Lots**")
    h_cols[6].markdown("**Limit (₹)**")
    h_cols[7].markdown("**Del**")

    legs_host = st.container(height=155) if len(basket) >= 3 else st.container()
    with legs_host:
        for item in basket:
            iid = str(item["id"])
            ltp_val = float(item.get("ltp") or 0.0)
            chg_val = float(item.get("chg_pct") or 0.0)
            chg_col = "#16A34A" if chg_val >= 0 else "#DC2626"
            lot_sz = int(item.get("lot_size") or cfg.default_lot_size)
            cur_lots = int(item.get("lots") or 1)
            cur_qty = cur_lots * lot_sz

            r_cols = st.columns(bk_col_spec)
            with r_cols[0]:
                st.markdown(
                    f"<div style='font-size:12px;line-height:1.25;'><strong>{html.escape(str(item.get('symbol', cfg.name)))}</strong><br>"
                    f"{ltp_val:.2f} <span style='color:{chg_col};'>({chg_val:+.2f}%)</span></div>",
                    unsafe_allow_html=True,
                )
            with r_cols[1]:
                cur_side = str(item.get("side", "B")).upper()
                if st.button(
                    cur_side,
                    key=f"{kp}_bk_side_{iid}",
                    type="primary" if cur_side == "B" else "secondary",
                    help="Click to toggle B (Buy) / S (Sell)",
                    width="stretch",
                ):
                    engine.update_basket_item(iid, side=("S" if cur_side == "B" else "B"))
                    st.rerun()
            with r_cols[2]:
                new_strike = int(
                    st.number_input(
                        "Strike",
                        min_value=5000,
                        max_value=200000,
                        value=int(item.get("strike") or default_atm),
                        step=cfg.strike_step,
                        key=f"{kp}_bk_stk_{iid}",
                        label_visibility="collapsed",
                    )
                )
                if new_strike != int(item.get("strike") or 0):
                    engine.update_basket_item(iid, strike=new_strike)
                    st.rerun()
            with r_cols[3]:
                cur_opt = str(item.get("option_type", "CE")).upper()
                new_opt = st.selectbox(
                    "Type",
                    ["CE", "PE"],
                    index=0 if cur_opt == "CE" else 1,
                    key=f"{kp}_bk_opt_{iid}",
                    label_visibility="collapsed",
                )
                if new_opt != cur_opt:
                    engine.update_basket_item(iid, option_type=new_opt)
                    st.rerun()
            with r_cols[4]:
                item_exp = str(item.get("expiry") or "")
                exp_opts = exp_list if exp_list else ([item_exp] if item_exp else ["2026-12-15"])
                if item_exp and item_exp not in exp_opts:
                    exp_opts = [item_exp] + exp_opts
                new_exp = st.selectbox(
                    "Exp",
                    exp_opts,
                    index=exp_opts.index(item_exp) if item_exp in exp_opts else 0,
                    key=f"{kp}_bk_exp_{iid}",
                    label_visibility="collapsed",
                )
                if new_exp != item_exp:
                    engine.update_basket_item(iid, expiry=new_exp)
                    st.rerun()
            with r_cols[5]:
                new_lots = int(
                    st.number_input(
                        "Lots",
                        min_value=1,
                        max_value=100,
                        value=cur_lots,
                        step=1,
                        key=f"{kp}_bk_lots_{iid}",
                        label_visibility="collapsed",
                        help=f"Qty: {cur_qty}",
                    )
                )
                st.caption(f"Qty: {cur_qty}")
                if new_lots != cur_lots:
                    engine.update_basket_item(iid, lots=new_lots)
                    st.rerun()
            with r_cols[6]:
                auto_lim = bool(item.get("auto_limit", True))
                auto_px = compute_marketable_limit_price(
                    ltp_val if ltp_val > 0 else 1.0,
                    cur_side,
                    buffer_pct=engine.settings.entry_limit_buffer_pct,
                    min_buffer_pts=engine.settings.entry_limit_min_buffer_pts,
                )
                if auto_lim:
                    st.caption(f"Auto: ₹{auto_px:.2f}")
                else:
                    new_px = float(
                        st.number_input(
                            "Limit",
                            min_value=0.05,
                            max_value=50000.0,
                            value=max(0.05, float(item.get("custom_price") or auto_px)),
                            step=0.05,
                            key=f"{kp}_bk_px_{iid}",
                            label_visibility="collapsed",
                        )
                    )
                    if abs(new_px - float(item.get("custom_price") or 0.0)) > 1e-6:
                        engine.update_basket_item(iid, custom_price=new_px)
                new_auto = st.checkbox("Auto", value=auto_lim, key=f"{kp}_bk_auto_{iid}")
                if new_auto != auto_lim:
                    engine.update_basket_item(iid, auto_limit=new_auto)
                    st.rerun()
            with r_cols[7]:
                if st.button("✕", key=f"{kp}_bk_del_{iid}", help="Remove leg", width="stretch"):
                    engine.remove_from_basket(iid)
                    st.rerun()

    # Bottom footer bar
    funds = snap.get("kotak_funds") or {}
    avail_margin = f"₹{float(funds.get('net', 0.0)):,.2f}" if funds.get("connected") else "Not Connected"

    f1, f2, f3, f4, f5 = st.columns([1.4, 1.1, 2.3, 1.3, 1.9])
    bulk_lots = int(f1.number_input("Bulk Lots", min_value=1, max_value=100, value=1, step=1, key=f"{kp}_bk_bulk_lots"))
    f2.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
    if f2.button("Apply Lots", key=f"{kp}_bk_apply_lots", width="stretch"):
        engine.set_all_basket_lots(bulk_lots, index_name=cfg.name)
        st.rerun()
    f3.markdown(f"<div style='padding-top:28px;font-size:12.5px;'><strong>Margin:</strong> {avail_margin}</div>", unsafe_allow_html=True)
    f4.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
    if f4.button("🧹 Clear", key=f"{kp}_bk_clear_btn", width="stretch"):
        engine.clear_basket(index_name=cfg.name)
        st.session_state.pop(feedback_key, None)
        st.rerun()
    f5.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
    live_missing_login = (snap["trade_mode"] == "LIVE" and not snap["kotak_logged_in"])
    place_label = "🚀 Place Orders (LIVE - Login Required)" if live_missing_login else f"🚀 Place Orders ({snap['trade_mode']})"
    if f5.button(place_label, key=f"{kp}_bk_place_btn", type="primary", width="stretch", disabled=live_missing_login):
        ok, msgs = engine.execute_basket(clear_on_success=True, index_name=cfg.name)
        st.session_state[feedback_key] = (ok, msgs)
        st.rerun()
    if live_missing_login:
        st.warning("LIVE mode is selected, but Kotak Neo is not connected. Connect in the sidebar to place live orders.")


def _render_expiry_tab(index_name: str, snap: Dict[str, Any], is_dark: bool) -> None:
    """Render Expiry selector, Option Chain, Payoff Chart, and Strategy Basket in one screen."""
    cfg = INDEX_CONFIGS[index_name.upper()]
    kp = cfg.name.lower()

    exp_list: List[str] = snap.get(f"{kp}_expiries", [])
    exp_options = ["AUTO (Near Weekly)"] + exp_list
    saved_exp = engine.settings.nifty_expiry if cfg.name == "NIFTY" else engine.settings.sensex_expiry
    cur_sel = saved_exp if (saved_exp in exp_list) else "AUTO (Near Weekly)"

    def _fmt_exp_opt(val: str) -> str:
        if val == "AUTO (Near Weekly)":
            near_txt = exp_list[0] if exp_list else "—"
            return f"AUTO (Near Weekly → {near_txt})"
        try:
            dt = date.fromisoformat(val)
            return f"{val} ({dt.strftime('%a, %d %b %Y')})"
        except ValueError:
            return val

    exp_col1, exp_col2, exp_col3 = st.columns([3.5, 1.5, 1.5])
    with exp_col1:
        chosen_exp = st.selectbox(
            f"Select {cfg.name} Expiry",
            options=exp_options,
            index=exp_options.index(cur_sel),
            format_func=_fmt_exp_opt,
            key=f"{kp}_expiry_combo",
            help=f"Applies to upcoming {cfg.name} hedge and straddle entries.",
        )
        new_exp_val = None if chosen_exp == "AUTO (Near Weekly)" else chosen_exp
        if cfg.name == "NIFTY":
            engine.settings.nifty_expiry = new_exp_val
        else:
            engine.settings.sensex_expiry = new_exp_val
    with exp_col2:
        strikes_side = st.selectbox(
            "Strikes Around ATM",
            options=[8, 10, 12],
            index=1,
            format_func=lambda n: f"±{n} Strikes",
            key=f"{kp}_oc_strikes_side",
        )
    with exp_col3:
        st.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
        if st.button("🔄 Refresh Chain", key=f"refresh_{kp}_expiries_btn", width="stretch"):
            engine.kotak._scrip_cache.clear()
            engine._oc_cache.clear()
            st.rerun()

    effective_exp_str = (
        chosen_exp if chosen_exp != "AUTO (Near Weekly)" else (exp_list[0] if exp_list else "")
    )
    chain_data = engine.get_option_chain(cfg.name, effective_exp_str, strikes_each_side=int(strikes_side))
    index_basket = [
        b for b in snap.get("basket", []) if str(b.get("index_name") or "NIFTY").upper() == cfg.name
    ]

    left_col, right_col = st.columns([1.05, 1.35], gap="medium")
    with left_col:
        _render_option_chain(chain_data, snap["legs"], is_dark=is_dark)
    with right_col:
        _render_basket_payoff_chart(index_basket, chain_data, is_dark=is_dark, index_name=cfg.name)
        _render_basket_builder(
            snap,
            exp_list,
            effective_exp_str,
            is_dark=is_dark,
            index_name=cfg.name,
            show_payoff_metrics=False,
        )
    st.markdown("<div style='height:240px;'></div>", unsafe_allow_html=True)


def _render_backtest_tab(snap: Dict[str, Any], is_dark: bool) -> None:
    """Render Backtest controls, KPIs, trade-by-trade table, window P/L, and 1-min MTM chart."""
    st.subheader("⏪ Intraday Backtest (1-Min Historical Replay)")
    today_d = datetime.now(IST).date()

    c1, c2, c3, c4, c5 = st.columns([1.6, 1.4, 1.1, 1.1, 1.8])
    bt_date = c1.date_input("Trade Date", value=today_d, max_value=today_d, key="bt_date_input")
    bt_idx = c2.selectbox("Index", ["BOTH", "NIFTY", "SENSEX", "AUTO"], index=0, key="bt_index_select")
    bt_nf_lots = int(
        c3.number_input("NIFTY Lots", min_value=1, max_value=100, value=int(engine.settings.nifty_lots), step=1, key="bt_nf_lots")
    )
    bt_sx_lots = int(
        c4.number_input("SENSEX Lots", min_value=1, max_value=100, value=int(engine.settings.sensex_lots), step=1, key="bt_sx_lots")
    )
    c5.markdown("<div style='height: 26px;'></div>", unsafe_allow_html=True)
    if c5.button("🚀 Backtest Trade", key="run_backtest_btn", type="primary", width="stretch"):
        with st.spinner(f"Fetching 1-min candles & simulating {bt_date.isoformat()}..."):
            st.session_state["backtest_result"] = engine.run_backtest(
                target_date=bt_date,
                index_choice=bt_idx,
                nifty_lots=bt_nf_lots,
                sensex_lots=bt_sx_lots,
                nifty_expiry=engine.settings.nifty_expiry,
                sensex_expiry=engine.settings.sensex_expiry,
                use_simulated_fallback=True,
            )

    bt = st.session_state.get("backtest_result")
    if not bt:
        st.info("Click **🚀 Backtest Trade** above (or **⏪ Backtest Today** at top) to replay today's entries, SLs, exits, and P/L.")
        return

    st.caption(
        f"**Date:** {bt['date']} ({bt['weekday']}) &nbsp;•&nbsp; "
        f"**Indices:** {bt['active_index']} &nbsp;•&nbsp; "
        f"**Data Source:** `{bt['data_source']}`"
    )
    for note in bt.get("notes", []):
        st.warning(note)

    # Spot OHLC strip
    spot_sum = bt.get("spot_summary") or {}
    if spot_sum:
        sp_cols = st.columns(len(spot_sum))
        for i, (iname, ohlc) in enumerate(spot_sum.items()):
            sp_cols[i].caption(
                f"**{iname} Spot:** O `{ohlc['open']:,.2f}` | H `{ohlc['high']:,.2f}` | "
                f"L `{ohlc['low']:,.2f}` | C `{ohlc['close']:,.2f}`"
            )

    legs = bt.get("legs", [])
    total_trades = len(legs)
    sl_hits = sum(1 for l in legs if l.get("status") == "SL_HIT")
    winners = sum(1 for l in legs if float(l.get("mtm", 0.0)) > 0)
    win_rate = (winners / total_trades * 100.0) if total_trades > 0 else 0.0
    mtm_vals = [float(p.get("mtm", 0.0)) for p in bt.get("mtm_history", [])]
    peak_mtm = max(mtm_vals) if mtm_vals else 0.0
    min_mtm = min(mtm_vals) if mtm_vals else 0.0

    k1, k2, k3, k4, k5 = st.columns([1.2, 1.2, 1.2, 1.4, 1.2])
    k1.metric("Total Legs", f"{total_trades}", delta=f"Win: {win_rate:.0f}% | SL Hits: {sl_hits}", delta_color="off")
    k2.metric("NIFTY P/L", f"₹{bt['nifty_mtm']:,.2f}")
    k3.metric("SENSEX P/L", f"₹{bt['sensex_mtm']:,.2f}")
    k4.metric(
        "Total Backtest P/L",
        f"₹{bt['total_mtm']:,.2f}",
        delta=f"Peak ₹{peak_mtm:,.0f} / Low ₹{min_mtm:,.0f}",
        delta_color="normal" if bt["total_mtm"] >= 0 else "inverse",
    )
    with k5:
        st.markdown("<div style='height: 18px;'></div>", unsafe_allow_html=True)
        if legs:
            st.download_button(
                label="📥 Backtest CSV",
                data=lambda: _build_legs_csv(legs, bt),
                file_name=f"darshan_backtest_{bt['date']}.csv",
                mime="text/csv",
                key="download_backtest_csv_btn",
                width="stretch",
            )

    if legs:
        st.markdown("#### 📋 Simulated Trades (Entry, Exit, SL & P/L)")
        _render_strategy_legs_table(legs)
        st.markdown("#### 📊 Backtest Window-wise P/L")
        _render_window_pnl_summary(legs, bt)
        st.markdown("#### 📈 1-Min Backtest MTM Curve")
        _render_mtm_chart(bt.get("mtm_history", []), float(bt["total_mtm"]), is_dark=is_dark)
    else:
        st.info("No trades generated for this date and index selection.")


def _render_sidebar() -> Tuple[bool, str]:
    st.sidebar.title("⚙️ Kotak Neo & Controls")
    theme_choice = st.sidebar.radio(
        "🎨 App Theme",
        options=["Light", "Dark", "Auto"],
        index=0,
        horizontal=True,
        help="Light is default; switch to Dark or Auto (Streamlit Settings → Theme).",
    )

    # 1. Kotak Neo Login
    with st.sidebar.expander("🔐 Kotak Neo Login", expanded=not engine.kotak.is_logged_in):
        if engine.kotak.is_logged_in:
            st.success(f"Connected: **{engine.kotak.ucc}** ({engine.kotak.environment})")
            if engine.kotak.last_login_time:
                st.caption(f"Logged in at {engine.kotak.last_login_time.strftime('%H:%M:%S IST')}")
            if st.button("Logout Kotak Neo", width="stretch"):
                engine.kotak.logout()
                st.rerun()
        else:
            consumer_key = st.text_input(
                "Consumer Key",
                value=os.getenv("KOTAK_CONSUMER_KEY", ""),
                type="password",
            )
            mobile = st.text_input(
                "Mobile (+91...)",
                value=os.getenv("KOTAK_MOBILE_NUMBER", ""),
            )
            ucc = st.text_input(
                "UCC (Client Code)",
                value=os.getenv("KOTAK_UCC", ""),
            )
            mpin = st.text_input(
                "MPIN",
                value=os.getenv("KOTAK_MPIN", ""),
                type="password",
            )
            totp_secret = st.text_input(
                "TOTP Secret (Optional)",
                value=os.getenv("KOTAK_TOTP_SECRET", ""),
                type="password",
                help="Base32 TOTP secret to auto-generate OTP. Leave empty to type 6-digit TOTP below.",
            )
            totp_code = st.text_input(
                "6-Digit TOTP (if no secret)",
                value="",
                max_chars=6,
            )
            env = st.selectbox(
                "Environment",
                options=["prod", "uat"],
                index=0 if os.getenv("KOTAK_ENVIRONMENT", "prod") == "prod" else 1,
            )

            if st.button("Connect Kotak Neo", type="primary", width="stretch"):
                ok, msg = engine.kotak.login(
                    consumer_key=consumer_key,
                    mobile_number=mobile,
                    ucc=ucc,
                    mpin=mpin,
                    totp_code=totp_code,
                    totp_secret=totp_secret,
                    environment=env,
                )
                if ok:
                    st.success(msg)
                    engine.refresh_market_quotes()
                    st.rerun()
                else:
                    st.error(msg)

    # 2. Trade Mode & Strategy Settings
    st.sidebar.subheader("🎯 Mode & Execution")
    selected_mode = st.sidebar.radio(
        "Trading Mode",
        options=["PAPER", "LIVE"],
        index=0 if engine.settings.trade_mode == "PAPER" else 1,
        horizontal=True,
    )
    if selected_mode == "LIVE":
        engine.settings.trade_mode = "LIVE"
        if engine.kotak.is_logged_in:
            st.sidebar.success("LIVE mode active — Kotak Neo ready.")
        else:
            st.sidebar.warning("Connect Kotak Neo to place LIVE orders.")
    else:
        engine.settings.trade_mode = "PAPER"

    strategy_choices = ["AUTO", "NIFTY", "SENSEX", "BOTH"]
    cur_strat = str(getattr(engine.settings, "strategy_indices", "AUTO") or "AUTO").upper()
    if cur_strat not in strategy_choices:
        cur_strat = "AUTO"
    engine.settings.strategy_indices = st.sidebar.radio(
        "Active Strategy",
        options=strategy_choices,
        index=strategy_choices.index(cur_strat),
        horizontal=True,
        key="sidebar_active_strategy",
        help="AUTO follows config.py active_weekdays; NIFTY / SENSEX / BOTH runs the chosen strategy on weekdays (Mon–Fri).",
    )

    engine.settings.product_type = st.sidebar.selectbox(
        "Product Type",
        options=["MIS", "NRML"],
        index=0 if engine.settings.product_type == "MIS" else 1,
    )
    engine.settings.exit_order_type = st.sidebar.selectbox(
        "Exit Order Type",
        options=["L", "MKT"],
        index=0 if engine.settings.exit_order_type == "L" else 1,
        help="L (Limit: LTP*1.02+0.5 Buy / LTP-0.5 Sell) is required for Kotak Neo options.",
    )
    col_eb1, col_eb2 = st.sidebar.columns(2)
    engine.settings.entry_limit_buffer_pct = float(
        col_eb1.number_input(
            "Buy Limit Buf (%)",
            min_value=0.0,
            max_value=30.0,
            value=float(engine.settings.entry_limit_buffer_pct),
            step=0.5,
            help="Buy Limit = LTP * (1 + Buf%) + Min Buf ₹ (default 2% + ₹0.50).",
        )
    )
    engine.settings.entry_limit_min_buffer_pts = float(
        col_eb2.number_input(
            "Min Buffer (₹)",
            min_value=0.05,
            max_value=50.0,
            value=float(engine.settings.entry_limit_min_buffer_pts),
            step=0.25,
            help="Flat ₹ buffer added for Buy Limit / subtracted for Sell Limit (default ₹0.50).",
        )
    )
    engine.settings.sl_order_type = st.sidebar.selectbox(
        "Broker SL Order Type",
        options=["SL", "SL-M"],
        index=0 if engine.settings.sl_order_type == "SL" else 1,
        help="SL places a Stop-Loss Limit order (recommended for NSE/BSE options) with buffer %.",
    )
    if engine.settings.sl_order_type == "SL":
        engine.settings.sl_limit_buffer_pct = st.sidebar.number_input(
            "SL Limit Buffer (%)",
            min_value=0.5,
            max_value=25.0,
            value=float(engine.settings.sl_limit_buffer_pct),
            step=0.5,
        )

    col_l1, col_l2 = st.sidebar.columns(2)
    engine.settings.nifty_lots = int(
        col_l1.number_input("Nifty Lots", min_value=1, max_value=100, value=engine.settings.nifty_lots, step=1)
    )
    engine.settings.sensex_lots = int(
        col_l2.number_input("Sensex Lots", min_value=1, max_value=100, value=engine.settings.sensex_lots, step=1)
    )

    with st.sidebar.expander("🛡️ Hedge & Lock/Trail Settings", expanded=False):
        n_mode = st.selectbox(
            "Nifty Hedge Mode",
            options=["STRIKE_OFFSET", "PREMIUM"],
            index=0 if engine.settings.nifty_hedge_mode == "STRIKE_OFFSET" else 1,
            format_func=lambda x: "20 Strikes OTM" if x == "STRIKE_OFFSET" else "Nearest Premium (₹)",
        )
        engine.settings.nifty_hedge_mode = n_mode
        engine.settings.nifty_hedge_value = st.number_input(
            "Nifty Hedge Value (Strikes or ₹)",
            min_value=1.0,
            max_value=500.0,
            value=float(engine.settings.nifty_hedge_value),
            step=1.0,
        )

        s_mode = st.selectbox(
            "Sensex Hedge Mode",
            options=["PREMIUM", "STRIKE_OFFSET"],
            index=0 if engine.settings.sensex_hedge_mode == "PREMIUM" else 1,
            format_func=lambda x: "Nearest Premium (₹)" if x == "PREMIUM" else "Strikes OTM",
        )
        engine.settings.sensex_hedge_mode = s_mode
        engine.settings.sensex_hedge_value = st.number_input(
            "Sensex Hedge Value (₹ or Strikes)",
            min_value=1.0,
            max_value=500.0,
            value=float(engine.settings.sensex_hedge_value),
            step=1.0,
        )

        engine.settings.sensex_lock_step = st.number_input(
            "Sensex Lock Step (₹)",
            min_value=500.0,
            max_value=50000.0,
            value=float(engine.settings.sensex_lock_step),
            step=500.0,
        )
        engine.settings.sensex_lock_amount = st.number_input(
            "Sensex Lock Profit per Step (₹)",
            min_value=100.0,
            max_value=25000.0,
            value=float(engine.settings.sensex_lock_amount),
            step=250.0,
        )

    with st.sidebar.expander("🧪 Paper Testing Helpers", expanded=False):
        engine.settings.simulated_market_fallback = st.checkbox(
            "Use Simulated Feed if Kotak Disconnected (Paper Only)",
            value=engine.settings.simulated_market_fallback,
        )
        ov_choices = ["AUTO", "NIFTY", "SENSEX", "BOTH"]
        cur_ov = str(engine.settings.override_active_index or "AUTO").upper()
        if cur_ov not in ov_choices:
            cur_ov = "AUTO"
        engine.settings.override_active_index = st.selectbox(
            "Override Active Day (Paper Only)",
            options=ov_choices,
            index=ov_choices.index(cur_ov),
            help="Use on weekends in Paper mode; leave AUTO to follow the Active Strategy toggle.",
        )

    # 3. Engine Controls
    st.sidebar.subheader("🚀 Strategy Engine")
    c1, c2 = st.sidebar.columns(2)
    if c1.button("▶️ Start", type="primary", width="stretch", disabled=engine.running):
        engine.start()
        st.rerun()
    if c2.button("⏹️ Stop", width="stretch", disabled=not engine.running):
        engine.stop()
        st.rerun()

    c3, c4 = st.sidebar.columns(2)
    if c3.button("🔄 Tick Now", width="stretch"):
        engine.tick(execute_strategy=True)
        st.rerun()
    if c4.button("🛑 Square Off All", width="stretch"):
        engine.square_off_all(reason="MANUAL_EXIT")
        st.rerun()

    if st.sidebar.button("🧹 Reset Day State", width="stretch"):
        engine.reset_day_state()
        st.rerun()

    auto_refresh = st.sidebar.checkbox("Live Auto-Refresh Dashboard (2s)", value=True)
    return auto_refresh, theme_choice


def _build_windows_table(index_name: str, snap: dict) -> pd.DataFrame:
    cfg = INDEX_CONFIGS[index_name]
    now_t = datetime.now(IST).time()
    entered = set(snap["entered_windows"])
    completed = set(snap["completed_windows"])
    locked_out = index_name == "SENSEX" and snap["sensex_locked_out"]

    rows = [
        {
            "Type": "HEDGE (BUY)",
            "Window": f"{cfg.hedge_entry.strftime('%H:%M')} - {cfg.hedge_exit.strftime('%H:%M')}",
            "SL Rule": "No Stoploss",
            "Status": (
                "EXITED"
                if snap["exited_hedges"].get(index_name)
                else ("ACTIVE" if snap["entered_hedges"].get(index_name) else ("LOCKED_OUT" if locked_out else "UPCOMING"))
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
                "Type": f"STRADDLE #{w.index} (SELL)",
                "Window": w.label,
                "SL Rule": f"{int(cfg.straddle_sl_pct * 100)}% per leg (Broker SL)",
                "Status": status,
            }
        )
    return pd.DataFrame(rows)


def _render_live_dashboard(is_dark: bool = True) -> None:
    if not engine.running:
        if engine.kotak.is_logged_in:
            engine.tick(execute_strategy=False)
        else:
            engine.refresh_market_quotes()

    snap = engine.get_snapshot()

    # Handle Option Chain hover B/S click -> add straight to persistent Basket & stay on that Expiry tab
    qp = st.query_params
    if qp.get("oc_act") in ("B", "S") and qp.get("oc_opt") in ("CE", "PE") and qp.get("oc_strike"):
        try:
            exp_param = str(qp.get("oc_exp") or "")
            raw_idx = str(qp.get("oc_idx") or "NIFTY").upper()
            idx_param = raw_idx if raw_idx in INDEX_CONFIGS else "NIFTY"
            engine.add_to_basket(
                expiry_str=exp_param,
                strike=int(qp["oc_strike"]),
                option_type=str(qp["oc_opt"]),
                side=str(qp["oc_act"]),
                index_name=idx_param,
            )
            if exp_param:
                if idx_param == "SENSEX":
                    engine.settings.sensex_expiry = exp_param
                else:
                    engine.settings.nifty_expiry = exp_param
            st.session_state["active_tab_default"] = "📅 Sensex Expiry" if idx_param == "SENSEX" else "📅 Nifty Expiry"
            st.session_state["scroll_to_expiry_tabs"] = True
            st.session_state.pop(f"{idx_param.lower()}_basket_feedback", None)
            snap = engine.get_snapshot()
        except ValueError:
            pass
        st.query_params.clear()

    # Header status banner + top-level Start/Stop controls
    status_badge = "🟢 RUNNING" if snap["running"] else "🟡 STOPPED"
    mode_badge = "🧪 PAPER" if snap["trade_mode"] == "PAPER" else "🔴 LIVE"
    hdr_col, btn_col1, btn_col2, btn_col3 = st.columns([5.3, 1.3, 1.2, 1.4])
    with hdr_col:
        st.markdown(
            f"### 📊 Darshan Straddle Dashboard &nbsp;|&nbsp; `{mode_badge}` &nbsp;|&nbsp; `{status_badge}`"
        )
        st.caption(
            f"**IST:** {snap['now_ist']} ({snap['weekday']}) &nbsp;•&nbsp; "
            f"**Active Strategy:** {snap['active_index']} &nbsp;•&nbsp; "
            f"**Feed:** {snap['feed_source']} &nbsp;•&nbsp; "
            f"**Last Tick:** {snap['last_tick_at'] or '—'}"
        )
    with btn_col1:
        if not snap["running"]:
            if st.button("▶️ Start Engine", key="top_start_btn", type="primary", width="stretch"):
                engine.start()
                st.rerun()
        else:
            if st.button("⏹️ Stop Engine", key="top_stop_btn", width="stretch"):
                engine.stop()
                st.rerun()
    with btn_col2:
        if st.button("🔄 Tick Now", key="top_tick_btn", width="stretch"):
            engine.tick(execute_strategy=True)
            st.rerun()
    with btn_col3:
        if st.button("⏪ Backtest Today", key="top_backtest_btn", width="stretch"):
            with st.spinner("Backtesting today's trades..."):
                st.session_state["backtest_result"] = engine.run_backtest(
                    target_date=datetime.now(IST).date(),
                    index_choice=snap.get("strategy_indices", "AUTO") if snap.get("strategy_indices") != "AUTO" else "BOTH",
                    nifty_lots=engine.settings.nifty_lots,
                    sensex_lots=engine.settings.sensex_lots,
                    nifty_expiry=engine.settings.nifty_expiry,
                    sensex_expiry=engine.settings.sensex_expiry,
                    use_simulated_fallback=True,
                )
            st.session_state["active_tab_default"] = "⏪ Backtest"
            st.rerun()

    if not snap["running"]:
        st.warning(
            "⚠️ **Strategy Engine is STOPPED** — only live prices are updating. "
            "Scheduled entries, window exits (e.g. 11:16), and SLs will NOT execute until you click **▶️ Start Engine**."
        )
    if snap["last_error"]:
        st.warning(f"Last Engine Notice: {snap['last_error']}")

    # Upper Account & Network Strip: Public IP + Kotak Funds
    funds = snap.get("kotak_funds") or {}
    f_col1, f_col2, f_col3, f_col4, f_col5 = st.columns([2.2, 2.2, 2.2, 2.2, 1.2])
    f_col1.metric(
        label="🌐 Public IP Address",
        value=snap.get("public_ip") or "—",
        delta=f"Source: {snap.get('ip_source') or '—'}",
        delta_color="off",
    )
    if funds.get("connected"):
        f_col2.metric(
            label="💰 Kotak Available (Net)",
            value=f"₹{float(funds.get('net', 0.0)):,.2f}",
            delta=f"UCC: {snap.get('kotak_ucc') or '—'}",
            delta_color="off",
        )
        f_col3.metric(
            label="📊 Kotak Margin Used",
            value=f"₹{float(funds.get('margin_used', 0.0)):,.2f}",
            delta=f"Cash: ₹{float(funds.get('cash', 0.0)):,.2f}",
            delta_color="off",
        )
        f_col4.metric(
            label="🏦 Kotak Collateral",
            value=f"₹{float(funds.get('collateral', 0.0)):,.2f}",
            delta="Limits API Live" if not funds.get("error") else "Limits Error",
            delta_color="off",
        )
    else:
        f_col2.metric(label="💰 Kotak Available (Net)", value="Not Connected", delta="Login in sidebar", delta_color="off")
        f_col3.metric(label="📊 Kotak Margin Used", value="—", delta="Login required", delta_color="off")
        f_col4.metric(label="🏦 Kotak Collateral", value="—", delta="Login required", delta_color="off")
    with f_col5:
        st.markdown("<div style='height: 18px;'></div>", unsafe_allow_html=True)
        if st.button("🔄 IP / Funds", key="refresh_ip_funds_btn", width="stretch"):
            engine.refresh_ip_and_funds(force=True)
            st.rerun()

    # Top Metrics: Live LTP + Nearest ATM for Nifty (50) and Sensex (100) + MTM
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric(
        label="NIFTY 50 Live LTP",
        value=f"{snap['nifty_ltp']:,.2f}" if snap["nifty_ltp"] > 0 else "—",
        delta=f"ATM: {snap['nifty_atm']} (50 step)" if snap["nifty_atm"] > 0 else "ATM: —",
        delta_color="off",
    )
    m2.metric(
        label="SENSEX Live LTP",
        value=f"{snap['sensex_ltp']:,.2f}" if snap["sensex_ltp"] > 0 else "—",
        delta=f"ATM: {snap['sensex_atm']} (100 step)" if snap["sensex_atm"] > 0 else "ATM: —",
        delta_color="off",
    )
    m3.metric(
        label="NIFTY MTM (₹)",
        value=f"₹{snap['nifty_mtm']:,.2f}",
        delta="Fri / Mon / Tue",
        delta_color="off",
    )
    m4.metric(
        label="SENSEX MTM (₹)",
        value=f"₹{snap['sensex_mtm']:,.2f}",
        delta="Wed / Thu",
        delta_color="off",
    )
    m5.metric(
        label="Total Intraday MTM (₹)",
        value=f"₹{snap['total_mtm']:,.2f}",
        delta=f"Open Legs: {sum(1 for l in snap['legs'] if l['status'] == 'OPEN')}",
        delta_color="normal" if snap["total_mtm"] >= 0 else "inverse",
    )

    tab_names = [
        "📌 Live Strategy & Positions",
        "📅 Nifty Expiry",
        "📅 Sensex Expiry",
        "⏪ Backtest",
        "🧾 Orders & Broker",
        "📜 Execution Logs",
        "📘 Strategy Rules",
    ]
    default_tab = st.session_state.pop("active_tab_default", None)
    tab1, tab_exp, tab_sensex_exp, tab_bt, tab2, tab3, tab4 = st.tabs(tab_names, default=default_tab)

    with tab1:
        # Sensex Lock & Trail Monitor
        st.subheader("🔒 Sensex Lock & Trail Monitor (Every ₹2,000 → Lock ₹1,000)")
        lc1, lc2, lc3, lc4 = st.columns(4)
        step = engine.settings.sensex_lock_step
        locked = snap["sensex_locked_profit"]
        peak = snap["sensex_peak_mtm"]
        next_target = (int(max(0.0, peak) // step) + 1) * step if step > 0 else 2000.0

        lc1.metric("Sensex Current MTM", f"₹{snap['sensex_mtm']:,.2f}")
        lc2.metric("Sensex Peak MTM", f"₹{peak:,.2f}")
        lc3.metric(
            "Locked Profit Floor",
            f"₹{locked:,.2f}" if locked is not None else "Not Locked Yet",
        )
        lc4.metric(
            "Lock Status",
            "EXITED (LOCKED)" if snap["sensex_locked_out"] else f"Next Step @ ₹{next_target:,.0f}",
        )
        if step > 0:
            progress = min(1.0, max(0.0, (peak % step) / step)) if peak >= 0 else 0.0
            st.progress(progress, text=f"Progress to next ₹{step:,.0f} milestone: ₹{max(0.0, peak):,.0f} / ₹{next_target:,.0f}")

        st.divider()
        leg_hdr_col, csv_btn_col = st.columns([6.5, 1.5])
        with leg_hdr_col:
            st.subheader("📋 Strategy Legs (Hedges & ATM Straddles)")
        with csv_btn_col:
            if snap["legs"]:
                st.download_button(
                    label="📥 Download CSV",
                    data=lambda: _build_legs_csv(snap["legs"], snap),
                    file_name=f"darshan_straddle_{datetime.now(IST).strftime('%Y-%m-%d')}.csv",
                    mime="text/csv",
                    key="download_legs_csv",
                    width="stretch",
                )
        if snap["legs"]:
            _render_strategy_legs_table(snap["legs"])
        else:
            st.info("No positions taken yet today. Start the engine or click 'Tick Now' during an active window.")

        st.subheader("📊 Window-wise P/L (Windows 1 – N)")
        _render_window_pnl_summary(snap["legs"], snap)

        st.subheader("📈 1-Min Session MTM Chart")
        _render_mtm_chart(snap.get("mtm_history", []), float(snap.get("total_mtm", 0.0)), is_dark=is_dark)

        st.divider()
        wc1, wc2 = st.columns(2)
        with wc1:
            st.markdown("**NIFTY Schedule (Fri, Mon, Tue • SL 25%)**")
            st.dataframe(_build_windows_table("NIFTY", snap), width="stretch", hide_index=True)
        with wc2:
            st.markdown("**SENSEX Schedule (Wed, Thu • SL 50% • Lock & Trail)**")
            st.dataframe(_build_windows_table("SENSEX", snap), width="stretch", hide_index=True)

    with tab_exp:
        _render_expiry_tab("NIFTY", snap, is_dark=is_dark)

    with tab_sensex_exp:
        _render_expiry_tab("SENSEX", snap, is_dark=is_dark)

    with tab_bt:
        _render_backtest_tab(snap, is_dark=is_dark)

    with tab2:
        if snap["trade_mode"] == "PAPER":
            st.subheader("🧪 Paper Order Book")
            if snap["paper_orders"]:
                st.dataframe(
                    pd.DataFrame(list(reversed(snap["paper_orders"]))),
                    width="stretch",
                    hide_index=True,
                )
            else:
                st.info("No paper orders placed yet today.")
        else:
            st.subheader("🔴 Kotak Neo Live Order Book & Positions")
            force_bk = st.button("Refresh Kotak Orders & Positions", key="refresh_kotak_orders_btn")
            now_bk_ts = pytime.time()
            bk_cache = st.session_state.get("kotak_book_cache")
            if force_bk or not bk_cache or (now_bk_ts - bk_cache.get("ts", 0.0)) >= 5.0:
                orders = engine.kotak.get_order_book()
                positions = engine.kotak.get_positions()
                bk_cache = {"ts": now_bk_ts, "orders": orders, "positions": positions}
                st.session_state["kotak_book_cache"] = bk_cache
            else:
                orders = bk_cache["orders"]
                positions = bk_cache["positions"]
            st.markdown("**Order Report**")
            st.dataframe(pd.DataFrame(orders) if orders else pd.DataFrame(), width="stretch")
            st.markdown("**Net Positions**")
            st.dataframe(pd.DataFrame(positions) if positions else pd.DataFrame(), width="stretch")

    with tab3:
        st.subheader("📜 Execution & Strategy Logs")
        if snap["logs"]:
            st.code("\n".join(snap["logs"]), language="text")
        else:
            st.info("No logs recorded yet.")

    with tab4:
        st.subheader("📘 Configured Strategy Specification")
        st.markdown(
            """
| Parameter | NIFTY | SENSEX |
|---|---|---|
| **Trading Days** | Friday, Monday, Tuesday | Wednesday, Thursday |
| **Expiry** | Near Weekly | Near Weekly |
| **ATM Rounding** | Nearest 50 points | Nearest 100 points |
| **Hedge Buy** | 20 OTM CE & PE (09:16 – 15:17, No SL) | ~₹20 Premium CE & PE (09:16 – 15:17, No SL) |
| **Straddle Windows** | 09:17–10:16, 10:17–11:16, 11:17–12:16, 12:17–13:16, 13:17–14:16, 14:17–15:16 | 09:17–10:30, 10:35–12:30, 12:35–13:30, 13:35–15:15 |
| **Leg Stoploss** | 25% of entry premium (broker SL order placed on entry) | 50% of entry premium (broker SL order placed on entry) |
| **Window Exit** | Cancel pending SL orders & square off open straddle legs | Cancel pending SL orders & square off open straddle legs |
| **Lock & Trail** | Disabled | Every ₹2,000 MTM profit → Lock ₹1,000 profit floor |
            """
        )

    if st.session_state.pop("scroll_to_expiry_tabs", False):
        _render_html_iframe(
            """
            <script>
            (function() {
                function scrollToTabBar() {
                    try {
                        var win = window.parent;
                        var doc = win.document;
                        var tabList = doc.querySelector('[data-baseweb="tab-list"]');
                        if (!tabList) return;
                        var tRect = tabList.getBoundingClientRect();
                        var candidates = [
                            doc.querySelector('[data-testid="stAppViewContainer"]'),
                            doc.querySelector('[data-testid="stMain"]'),
                            doc.querySelector('section.main'),
                            doc.documentElement,
                            doc.body
                        ];
                        for (var i = 0; i < candidates.length; i++) {
                            var el = candidates[i];
                            if (el && el.scrollHeight > el.clientHeight + 20) {
                                var cTop = (el === doc.documentElement || el === doc.body)
                                    ? 0
                                    : el.getBoundingClientRect().top;
                                var delta = tRect.top - cTop - 6;
                                if (Math.abs(delta) > 8) {
                                    el.scrollTop = Math.max(0, el.scrollTop + delta);
                                }
                            }
                        }
                        if (Math.abs(tRect.top - 52) > 12) {
                            win.scrollBy(0, tRect.top - 52);
                        }
                    } catch (e) {}
                }
                scrollToTabBar();
                setTimeout(scrollToTabBar, 80);
                setTimeout(scrollToTabBar, 250);
                setTimeout(scrollToTabBar, 550);
            })();
            </script>
            """,
            height=1,
        )


auto_refresh_enabled, selected_theme = _render_sidebar()
effective_is_dark = _resolve_is_dark(selected_theme)
_apply_theme_css(selected_theme, effective_is_dark)

if hasattr(st, "fragment") and auto_refresh_enabled:
    @st.fragment(run_every="2s")
    def live_panel() -> None:
        _render_live_dashboard(is_dark=effective_is_dark)

    live_panel()
else:
    _render_live_dashboard(is_dark=effective_is_dark)
