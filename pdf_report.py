"""PDF dashboard report generator using Pillow (zero external charting dependencies)."""

from __future__ import annotations

import io
from typing import Any, Dict, List, Tuple

from PIL import Image, ImageDraw, ImageFont

# Landscape A4 at 200 DPI
PAGE_W = 2338
PAGE_H = 1654


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
            "DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/calibri.ttf",
            "DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fmt_inr(val: float, signed: bool = True) -> str:
    if signed:
        if val > 0:
            return f"+₹{val:,.2f}"
        if val < 0:
            return f"-₹{abs(val):,.2f}"
    return f"₹{val:,.2f}"


def _mtm_color(val: float) -> str:
    if val > 0:
        return "#16A34A"
    if val < 0:
        return "#DC2626"
    return "#0F172A"


def _draw_table(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    col_widths: List[int],
    headers: List[str],
    rows: List[List[Tuple[str, str]]],
    row_h: int = 44,
    header_h: int = 48,
    font_hdr: Any = None,
    font_cell: Any = None,
    font_bold: Any = None,
    has_total_row: bool = False,
    group_keys: List[Any] | None = None,
) -> int:
    """Draw a bordered table and return the bottom Y coordinate."""
    total_w = sum(col_widths)
    # Header row
    draw.rectangle([x0, y0, x0 + total_w, y0 + header_h], fill="#F1F5F9", outline="#CBD5E1", width=2)
    cx = x0
    for idx, hdr in enumerate(headers):
        w = col_widths[idx]
        if idx > 0:
            draw.line([(cx, y0), (cx, y0 + header_h)], fill="#CBD5E1", width=1)
        draw.text((cx + 10, y0 + (header_h - 22) // 2), hdr, fill="#334155", font=font_hdr)
        cx += w

    cy = y0 + header_h
    for r_idx, row in enumerate(rows):
        is_total = has_total_row and r_idx == len(rows) - 1
        bg = "#EFF6FF" if is_total else ("#FFFFFF" if r_idx % 2 == 0 else "#F8FAFC")
        draw.rectangle([x0, cy, x0 + total_w, cy + row_h], fill=bg, outline="#CBD5E1", width=1)
        if is_total:
            draw.line([(x0, cy), (x0 + total_w, cy)], fill="#94A3B8", width=2)

        cx = x0
        for c_idx, (text, color) in enumerate(row):
            w = col_widths[c_idx]
            if c_idx > 0:
                draw.line([(cx, cy), (cx, cy + row_h)], fill="#E2E8F0", width=1)
            f = font_bold if (is_total or color != "#0F172A") else font_cell
            draw.text((cx + 10, cy + (row_h - 20) // 2), text, fill=color, font=f)
            cx += w
        cy += row_h

    if group_keys:
        start_y = y0 + header_h
        i = 0
        while i < len(group_keys):
            k = group_keys[i]
            j = i
            while j + 1 < len(group_keys) and group_keys[j + 1] == k:
                j += 1
            if k is not None:
                gy0 = start_y + i * row_h
                gy1 = start_y + (j + 1) * row_h
                draw.rectangle([x0, gy0, x0 + total_w, gy1], outline="#334155", width=4)
            i = j + 1
    return cy


def _draw_mtm_chart(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    mtm_history: List[Dict[str, Any]],
    font_title: Any,
    font_small: Any,
    font_bold: Any,
) -> None:
    """Draw the 1-minute Session MTM line/area chart inside box=(x0, y0, x1, y1)."""
    x0, y0, x1, y1 = box
    draw.rounded_rectangle([x0, y0, x1, y1], radius=14, fill="#FFFFFF", outline="#CBD5E1", width=2)

    header_h = 56
    draw.rectangle([x0 + 2, y0 + 2, x1 - 2, y0 + header_h], fill="#F8FAFC")
    draw.line([(x0, y0 + header_h), (x1, y0 + header_h)], fill="#CBD5E1", width=2)
    draw.text((x0 + 20, y0 + 15), "Session P&L (₹) – 1-minute marks", fill="#0F172A", font=font_title)

    if not mtm_history:
        draw.text((x0 + 40, y0 + header_h + 60), "No 1-minute MTM marks recorded yet.", fill="#64748B", font=font_title)
        return

    times = [str(pt.get("time", "")) for pt in mtm_history]
    vals = [float(pt.get("mtm", 0.0)) for pt in mtm_history]
    fav_idx = max(range(len(vals)), key=lambda i: vals[i])
    adv_idx = min(range(len(vals)), key=lambda i: vals[i])

    fav_txt = f"Favourable: {_fmt_inr(vals[fav_idx])} @ {times[fav_idx]}"
    adv_txt = f"Adverse: {_fmt_inr(vals[adv_idx])} @ {times[adv_idx]}"
    draw.text((x1 - 760, y0 + 16), fav_txt, fill="#16A34A", font=font_bold)
    draw.text((x1 - 370, y0 + 16), adv_txt, fill="#DC2626", font=font_bold)

    # Plot area
    px0, py0, px1, py1 = x0 + 120, y0 + header_h + 36, x1 - 120, y1 - 65
    pw = max(1, px1 - px0)
    ph = max(1, py1 - py0)

    y_min = min(0.0, min(vals))
    y_max = max(0.0, max(vals))
    span = y_max - y_min
    if span < 100.0:
        pad = 100.0
    else:
        pad = span * 0.12
    y_min -= pad
    y_max += pad
    if y_max == y_min:
        y_max = y_min + 1.0

    def to_px(idx: int, val: float) -> Tuple[int, int]:
        if len(vals) == 1:
            x = px0 + pw // 2
        else:
            x = int(px0 + (idx / (len(vals) - 1)) * pw)
        y = int(py1 - ((val - y_min) / (y_max - y_min)) * ph)
        return x, y

    # Horizontal grid + Y labels
    for step in range(5):
        frac = step / 4.0
        yv = y_min + frac * (y_max - y_min)
        gy = int(py1 - frac * ph)
        draw.line([(px0, gy), (px1, gy)], fill="#E2E8F0", width=1)
        draw.text((x0 + 18, gy - 11), f"{yv:,.0f}", fill="#64748B", font=font_small)

    # Zero line
    _, zy = to_px(0, 0.0)
    for dash_x in range(px0, px1, 18):
        draw.line([(dash_x, zy), (min(px1, dash_x + 10), zy)], fill="#64748B", width=2)

    pts = [to_px(i, v) for i, v in enumerate(vals)]

    # Shaded fill via translucent overlay
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    if len(pts) >= 2:
        for i in range(len(pts) - 1):
            x_a, y_a = pts[i]
            x_b, y_b = pts[i + 1]
            v_mid = (vals[i] + vals[i + 1]) / 2.0
            fill_col = (22, 163, 74, 38) if v_mid >= 0 else (220, 38, 38, 38)
            odraw.polygon([(x_a, zy), (x_a, y_a), (x_b, y_b), (x_b, zy)], fill=fill_col)
    img.paste(Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB"))

    line_col = "#16A34A" if vals[-1] >= 0 else "#DC2626"
    if len(pts) >= 2:
        draw.line(pts, fill=line_col, width=4)

    lx, ly = pts[-1]
    draw.ellipse([lx - 7, ly - 7, lx + 7, ly + 7], fill=line_col, outline="#FFFFFF", width=2)
    draw.text((min(x1 - 160, lx + 12), max(py0, ly - 16)), _fmt_inr(vals[-1]), fill=line_col, font=font_bold)

    # X axis ticks
    draw.line([(px0, py1), (px1, py1)], fill="#CBD5E1", width=2)
    step_t = max(1, len(pts) // 10)
    tick_indices = list(range(0, len(pts), step_t))
    if (len(pts) - 1) not in tick_indices:
        tick_indices.append(len(pts) - 1)
    for ti in tick_indices:
        tx, _ = pts[ti]
        draw.line([(tx, py1), (tx, py1 + 8)], fill="#94A3B8", width=2)
        draw.text((tx - 24, py1 + 14), times[ti], fill="#475569", font=font_small)


def generate_dashboard_pdf(
    snap: Dict[str, Any],
    window_rows: List[Dict[str, Any]],
) -> bytes:
    """Render a 2-page Landscape A4 PDF report of the dashboard state, tables, and 1-min MTM chart."""
    font_h1 = _load_font(34, bold=True)
    font_h2 = _load_font(25, bold=True)
    font_meta = _load_font(20, bold=False)
    font_meta_b = _load_font(20, bold=True)
    font_tbl_h = _load_font(17, bold=True)
    font_tbl = _load_font(17, bold=False)
    font_tbl_b = _load_font(17, bold=True)
    font_small = _load_font(17, bold=False)

    legs: List[Dict[str, Any]] = snap.get("legs", [])
    mtm_history: List[Dict[str, Any]] = snap.get("mtm_history", [])
    funds: Dict[str, Any] = snap.get("kotak_funds") or {}

    call_total = round(sum(float(l.get("mtm", 0.0)) for l in legs if l.get("option_type") == "CE"), 2)
    put_total = round(sum(float(l.get("mtm", 0.0)) for l in legs if l.get("option_type") == "PE"), 2)
    total_mtm = round(float(snap.get("total_mtm", 0.0)), 2)

    # ==================================================================
    # PAGE 1: Dashboard Summary + Strategy Legs Table
    # ==================================================================
    p1 = Image.new("RGB", (PAGE_W, PAGE_H), "#FFFFFF")
    d1 = ImageDraw.Draw(p1)

    margin = 70
    d1.text(
        (margin, 48),
        f"Darshan Straddle Dashboard Report  |  {snap.get('trade_mode', 'PAPER')}  |  {snap.get('active_index', '')}",
        fill="#0F172A",
        font=font_h1,
    )
    d1.text(
        (margin, 98),
        f"IST: {snap.get('now_ist', '')} ({snap.get('weekday', '')})   •   "
        f"Feed: {snap.get('feed_source', '')}   •   "
        f"Public IP: {snap.get('public_ip', '—')}",
        fill="#475569",
        font=font_meta,
    )

    net_funds = f"₹{float(funds.get('net', 0.0)):,.2f}" if funds.get("connected") else "Not Connected"
    used_funds = f"₹{float(funds.get('margin_used', 0.0)):,.2f}" if funds.get("connected") else "—"
    d1.rounded_rectangle([margin, 138, PAGE_W - margin, 224], radius=12, fill="#F8FAFC", outline="#CBD5E1", width=2)
    d1.text(
        (margin + 20, 150),
        f"NIFTY 50: {snap.get('nifty_ltp', 0.0):,.2f} (ATM {snap.get('nifty_atm', 0)})     |     "
        f"SENSEX: {snap.get('sensex_ltp', 0.0):,.2f} (ATM {snap.get('sensex_atm', 0)})     |     "
        f"Kotak Net Funds: {net_funds} (Used: {used_funds})",
        fill="#0F172A",
        font=font_meta_b,
    )
    d1.text((margin + 20, 186), "CALL Total:", fill="#1D4ED8", font=font_meta_b)
    d1.text((margin + 150, 186), _fmt_inr(call_total), fill=_mtm_color(call_total), font=font_meta_b)
    d1.text((margin + 390, 186), "PUT Total:", fill="#BE185D", font=font_meta_b)
    d1.text((margin + 510, 186), _fmt_inr(put_total), fill=_mtm_color(put_total), font=font_meta_b)
    d1.text((margin + 750, 186), "Total Intraday MTM:", fill="#0F172A", font=font_meta_b)
    d1.text((margin + 975, 186), _fmt_inr(total_mtm), fill=_mtm_color(total_mtm), font=font_meta_b)

    d1.text((margin, 250), "Strategy Legs (Hedges & ATM Straddles)", fill="#0F172A", font=font_h2)

    headers = [
        "Index", "Role", "Win", "Symbol", "Type", "Expiry", "Side", "Qty",
        "Entry Time", "Entry ₹", "Exit Time", "Exit ₹", "LTP ₹", "SL Trig", "Status", "Exit Reason", "MTM ₹",
    ]
    col_widths = [90, 120, 62, 260, 82, 130, 74, 72, 124, 108, 124, 108, 108, 108, 110, 175, 165]
    # Total width = 2020 (fits comfortably inside 2338 - 140 = 2198)
    leg_rows: List[List[Tuple[str, str]]] = []
    for leg in legs:
        opt = str(leg.get("option_type", "")).upper()
        is_ce = opt == "CE"
        sym_col = "#1D4ED8" if is_ce else "#BE185D"
        exit_px = float(leg.get("exit_price") or 0.0)
        sl_trig = float(leg.get("sl_trigger") or 0.0)
        mtm_val = float(leg.get("mtm") or 0.0)
        leg_rows.append(
            [
                (str(leg.get("index_name", "")), "#0F172A"),
                (str(leg.get("role", "")), "#0F172A"),
                (str(leg.get("window_index", "")), "#0F172A"),
                (str(leg.get("trading_symbol", "")), sym_col),
                ("CALL" if is_ce else "PUT", sym_col),
                (str(leg.get("expiry") or "—"), "#0F172A"),
                (str(leg.get("side", "")), "#0F172A"),
                (str(leg.get("quantity", "")), "#0F172A"),
                (str(leg.get("entry_time") or "—"), "#0F172A"),
                (f"{float(leg.get('entry_price') or 0.0):.2f}", "#0F766E"),
                (str(leg.get("exit_time") or "—"), "#0F172A"),
                (f"{exit_px:.2f}" if exit_px > 0 else "—", "#C2410C"),
                (f"{float(leg.get('current_ltp') or 0.0):.2f}", "#0F172A"),
                (f"{sl_trig:.2f}" if sl_trig > 0 else "—", "#0F172A"),
                (str(leg.get("status", "")), "#0F172A"),
                (str(leg.get("exit_reason") or "—"), "#0F172A"),
                (_fmt_inr(mtm_val), _mtm_color(mtm_val)),
            ]
        )

    if not leg_rows:
        leg_rows.append([("No legs recorded", "#64748B")] + [("", "#0F172A")] * (len(headers) - 1))
        has_tot = False
    else:
        leg_rows.append(
            [("", "#0F172A")] * 15 + [("TOTAL MTM", "#0F172A"), (_fmt_inr(total_mtm), _mtm_color(total_mtm))]
        )
        has_tot = True

    leg_group_keys: List[Any] = [
        (str(leg.get("index_name", "")), str(leg.get("role", "")), int(leg.get("window_index", 0)))
        for leg in legs
    ]
    if leg_group_keys:
        leg_group_keys.append(None)  # TOTAL MTM row outside window boxes

    row_h = 42 if len(leg_rows) <= 22 else max(30, int(1150 / max(1, len(leg_rows))))
    _draw_table(
        d1,
        margin,
        292,
        col_widths,
        headers,
        leg_rows,
        row_h=row_h,
        header_h=46,
        font_hdr=font_tbl_h,
        font_cell=font_tbl,
        font_bold=font_tbl_b,
        has_total_row=has_tot,
        group_keys=leg_group_keys or None,
    )

    # ==================================================================
    # PAGE 2: Window-wise P/L Table + 1-Minute Session MTM Chart
    # ==================================================================
    p2 = Image.new("RGB", (PAGE_W, PAGE_H), "#FFFFFF")
    d2 = ImageDraw.Draw(p2)

    d2.text((margin, 50), "Window-wise P/L Breakdown", fill="#0F172A", font=font_h1)
    w_headers = ["Straddle Window", "Time Slot", "CALL (CE) P/L", "PUT (PE) P/L", "Window Total P/L", "Status"]
    w_widths = [420, 340, 340, 340, 380, 378]
    w_rows: List[List[Tuple[str, str]]] = []
    tot_ce = 0.0
    tot_pe = 0.0
    tot_all = 0.0
    for r in window_rows:
        if r["has_trades"]:
            tot_ce += r["ce_pnl"]
            tot_pe += r["pe_pnl"]
            tot_all += r["total_pnl"]
        w_rows.append(
            [
                (r["label"], "#0F172A"),
                (r["time_slot"], "#475569"),
                (_fmt_inr(r["ce_pnl"]), _mtm_color(r["ce_pnl"])) if r["has_trades"] else ("—", "#64748B"),
                (_fmt_inr(r["pe_pnl"]), _mtm_color(r["pe_pnl"])) if r["has_trades"] else ("—", "#64748B"),
                (_fmt_inr(r["total_pnl"]), _mtm_color(r["total_pnl"])) if r["has_trades"] else ("—", "#64748B"),
                (r["status"], "#0F172A"),
            ]
        )
    w_rows.append(
        [
            ("All Windows Total P/L", "#0F172A"),
            ("", "#0F172A"),
            (_fmt_inr(round(tot_ce, 2)), _mtm_color(tot_ce)),
            (_fmt_inr(round(tot_pe, 2)), _mtm_color(tot_pe)),
            (_fmt_inr(round(tot_all, 2)), _mtm_color(tot_all)),
            ("", "#0F172A"),
        ]
    )

    bottom_y = _draw_table(
        d2,
        margin,
        106,
        w_widths,
        w_headers,
        w_rows,
        row_h=52,
        header_h=54,
        font_hdr=font_meta_b,
        font_cell=font_meta,
        font_bold=font_meta_b,
        has_total_row=True,
    )

    chart_top = max(bottom_y + 46, 620)
    _draw_mtm_chart(
        p2,
        d2,
        (margin, chart_top, PAGE_W - margin, PAGE_H - 60),
        mtm_history,
        font_title=font_h2,
        font_small=font_small,
        font_bold=font_meta_b,
    )

    buf = io.BytesIO()
    p1.save(buf, format="PDF", save_all=True, append_images=[p2], resolution=200.0)
    buf.seek(0)
    return buf.getvalue()
