from __future__ import annotations

import io
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from providers import Quote, format_price, format_signed_delta


@dataclass
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float


FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for fp in FONT_CANDIDATES:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _moving_avg(values: list[float], window: int) -> list[Optional[float]]:
    out: list[Optional[float]] = []
    running = 0.0
    for i, v in enumerate(values):
        running += v
        if i >= window:
            running -= values[i - window]
        if i >= window - 1:
            out.append(running / window)
        else:
            out.append(None)
    return out


def _draw_dashed_hline(
    draw: ImageDraw.ImageDraw,
    x1: int,
    x2: int,
    y: int,
    color: tuple[int, int, int],
    dash: int = 6,
    gap: int = 5,
) -> None:
    x = x1
    while x < x2:
        end = min(x + dash, x2)
        draw.line([(x, y), (end, y)], fill=color, width=1)
        x += dash + gap


def _fmt_axis_num(val: float) -> str:
    av = abs(val)
    if av >= 1000:
        return f"{val:,.2f}"
    if av >= 1:
        return f"{val:.3f}".rstrip("0").rstrip(".")
    if av >= 0.01:
        return f"{val:.4f}"
    return f"{val:.7f}".rstrip("0").rstrip(".")


def _fmt_vol(vol: float) -> str:
    if vol >= 1e9:
        return f"{vol / 1e9:.2f}B"
    if vol >= 1e6:
        return f"{vol / 1e6:.2f}M"
    if vol >= 1e3:
        return f"{vol / 1e3:.1f}K"
    return f"{vol:.0f}"


def render_kline_png(
    quote: Quote,
    candles: list[Candle],
    interval_code: str,
    interval_label: str,
) -> bytes:
    w, h = 1200, 760
    bg = (16, 20, 29)
    panel_bg = (22, 27, 38)
    grid_col = (38, 46, 62)
    border_col = (50, 60, 80)
    txt_main = (232, 238, 245)
    txt_muted = (139, 149, 165)
    col_up = (0, 200, 135)
    col_down = (255, 77, 91)
    col_ma5 = (245, 176, 65)
    col_ma10 = (72, 201, 176)
    col_ma20 = (187, 143, 206)

    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)

    f_title = _load_font(30)
    f_price = _load_font(32)
    f_sub = _load_font(19)
    f_small = _load_font(16)
    f_tiny = _load_font(15)

    # === Header Card ===
    draw.rounded_rectangle([(20, 14), (w - 20, 114)], radius=10, fill=panel_bg, outline=border_col)

    title_name = quote.name if (quote.name and quote.name.upper() != quote.symbol.upper()) else ""
    title_str = f"{quote.symbol}  {title_name[:18]}".strip()
    draw.text((38, 25), title_str, fill=txt_main, font=f_title)

    badge_str = f"{'加密货币' if quote.asset_type == 'crypto' else '股票/ETF'} · {interval_label} · {quote.source}"
    draw.text((38, 68), badge_str, fill=txt_muted, font=f_small)

    # Right side price + change + pre/post market
    is_up = (quote.change_pct or 0.0) >= 0
    p_col = col_up if is_up else col_down
    p_str = format_price(quote.price, quote.currency)
    chg_pct_s = f"{'+' if (quote.change_pct or 0) >= 0 else ''}{(quote.change_pct or 0.0):.2f}%"
    chg_abs_s = format_signed_delta(quote.change_abs, quote.currency) if quote.change_abs is not None else ""
    chg_full = f"{chg_pct_s} ({chg_abs_s})" if chg_abs_s else chg_pct_s

    p_bbox = draw.textbbox((0, 0), p_str, font=f_price)
    p_w = p_bbox[2] - p_bbox[0]
    c_bbox = draw.textbbox((0, 0), chg_full, font=f_sub)
    c_w = c_bbox[2] - c_bbox[0]

    draw.text((w - 40 - p_w - c_w - 18, 24), p_str, fill=p_col, font=f_price)
    draw.text((w - 40 - c_w, 32), chg_full, fill=p_col, font=f_sub)

    if quote.ext_price is not None and quote.ext_label:
        ext_pct_s = (
            f" {'+' if (quote.ext_change_pct or 0) >= 0 else ''}{quote.ext_change_pct:.2f}%"
            if quote.ext_change_pct is not None
            else ""
        )
        ext_str = f"{quote.ext_label}: {format_price(quote.ext_price, quote.currency)}{ext_pct_s}"
        e_bbox = draw.textbbox((0, 0), ext_str, font=f_small)
        e_w = e_bbox[2] - e_bbox[0]
        ext_col = (245, 190, 88)
        draw.text((w - 40 - e_w, 69), ext_str, fill=ext_col, font=f_small)

    if not candles:
        draw.text((w // 2 - 110, h // 2), "暂无该周期 K 线数据", fill=txt_muted, font=f_title)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    # Keep last 80 candles max for clean visual spacing
    candles = candles[-80:]
    n = len(candles)
    closes = [c.close for c in candles]
    ma5 = _moving_avg(closes, 5)
    ma10 = _moving_avg(closes, 10)
    ma20 = _moving_avg(closes, 20)

    # Chart geometry
    left_x, right_x = 28, 1068
    top_y, bot_y = 152, 548
    vol_top, vol_bot = 576, 700
    plot_w = right_x - left_x
    plot_h = bot_y - top_y
    vol_h = vol_bot - vol_top

    # MA legend bar above chart
    lx = left_x + 6
    if ma5[-1] is not None:
        s5 = f"MA5: {_fmt_axis_num(ma5[-1])}"
        draw.text((lx, 124), s5, fill=col_ma5, font=f_small)
        lx += (draw.textbbox((0, 0), s5, font=f_small)[2]) + 22
    if ma10[-1] is not None:
        s10 = f"MA10: {_fmt_axis_num(ma10[-1])}"
        draw.text((lx, 124), s10, fill=col_ma10, font=f_small)
        lx += (draw.textbbox((0, 0), s10, font=f_small)[2]) + 22
    if ma20[-1] is not None:
        s20 = f"MA20: {_fmt_axis_num(ma20[-1])}"
        draw.text((lx, 124), s20, fill=col_ma20, font=f_small)

    # Plot borders
    draw.rectangle([(left_x, top_y), (right_x, bot_y)], outline=border_col, width=1)
    draw.rectangle([(left_x, vol_top), (right_x, vol_bot)], outline=border_col, width=1)

    max_h = max(c.high for c in candles)
    min_l = min(c.low for c in candles)
    # Include MAs in range so curves don't clip
    for arr in (ma5, ma10, ma20):
        vals = [v for v in arr if v is not None]
        if vals:
            max_h = max(max_h, max(vals))
            min_l = min(min_l, min(vals))

    span = max_h - min_l
    if span <= 0:
        span = max(abs(max_h) * 0.02, 1e-6)
    pad = span * 0.07
    y_max = max_h + pad
    y_min = max(0.0, min_l - pad) if min_l >= 0 else (min_l - pad)
    y_range = max(y_max - y_min, 1e-9)

    def price_to_y(val: float) -> int:
        ratio = (y_max - val) / y_range
        return int(round(top_y + ratio * plot_h))

    # Horizontal gridlines & right Y-axis labels
    grid_steps = 5
    for i in range(grid_steps + 1):
        gy = int(round(top_y + (plot_h * i / grid_steps)))
        gval = y_max - (y_range * i / grid_steps)
        if 0 < i < grid_steps:
            _draw_dashed_hline(draw, left_x + 1, right_x - 1, gy, grid_col)
        draw.text((right_x + 10, gy - 9), _fmt_axis_num(gval), fill=txt_muted, font=f_tiny)

    # X coordinate mapping
    step_x = plot_w / max(n, 1)
    body_half = max(2, int(step_x * 0.34))

    def idx_to_x(idx: int) -> int:
        return int(round(left_x + (idx + 0.5) * step_x))

    # Vertical time gridlines + bottom labels
    num_t_labels = min(6, n)
    if num_t_labels >= 2:
        t_indices = [int(round(i * (n - 1) / (num_t_labels - 1))) for i in range(num_t_labels)]
    else:
        t_indices = [0]

    for idx in dict.fromkeys(t_indices):
        gx = idx_to_x(idx)
        draw.line([(gx, top_y + 1), (gx, bot_y - 1)], fill=grid_col, width=1)
        draw.line([(gx, vol_top + 1), (gx, vol_bot - 1)], fill=grid_col, width=1)
        dt = datetime.fromtimestamp(candles[idx].ts, tz=timezone.utc)
        if interval_code in ("5m", "15m"):
            t_lbl = dt.strftime("%m-%d %H:%M")
        elif interval_code == "1h":
            t_lbl = dt.strftime("%m-%d %H:%M")
        else:
            t_lbl = dt.strftime("%Y-%m-%d")
        tb = draw.textbbox((0, 0), t_lbl, font=f_tiny)
        tw = tb[2] - tb[0]
        tx = max(left_x, min(right_x - tw, gx - tw // 2))
        draw.text((tx, vol_bot + 10), t_lbl, fill=txt_muted, font=f_tiny)

    # Candlesticks + Volume bars
    max_vol = max((c.volume for c in candles), default=0.0)
    hi_idx = max(range(n), key=lambda i: candles[i].high)
    lo_idx = min(range(n), key=lambda i: candles[i].low)

    for i, c in enumerate(candles):
        cx = idx_to_x(i)
        c_up = c.close >= c.open
        col = col_up if c_up else col_down

        yh = price_to_y(c.high)
        yl = price_to_y(c.low)
        yo = price_to_y(c.open)
        yc = price_to_y(c.close)

        draw.line([(cx, yh), (cx, yl)], fill=col, width=2)
        b_top = min(yo, yc)
        b_bot = max(yo, yc)
        if b_bot - b_top < 2:
            b_bot = b_top + 2
        draw.rectangle([(cx - body_half, b_top), (cx + body_half, b_bot)], fill=col)

        if max_vol > 0 and c.volume > 0:
            vh = int(round((c.volume / max_vol) * (vol_h - 10)))
            vy = vol_bot - max(2, vh)
            vcol = (0, 155, 105) if c_up else (195, 60, 72)
            draw.rectangle([(cx - body_half, vy), (cx + body_half, vol_bot - 1)], fill=vcol)

    draw.text((left_x + 8, vol_top + 5), f"VOL (Max: {_fmt_vol(max_vol)})", fill=txt_muted, font=f_tiny)

    # Moving average polylines
    for arr, mcol in ((ma5, col_ma5), (ma10, col_ma10), (ma20, col_ma20)):
        pts = [(idx_to_x(i), price_to_y(v)) for i, v in enumerate(arr) if v is not None]
        if len(pts) >= 2:
            draw.line(pts, fill=mcol, width=2)

    # High / Low callout pins
    for idx, val, is_hi in ((hi_idx, candles[hi_idx].high, True), (lo_idx, candles[lo_idx].low, False)):
        px = idx_to_x(idx)
        py = price_to_y(val)
        lbl = f"{'▲' if is_hi else '▼'}{_fmt_axis_num(val)}"
        lb = draw.textbbox((0, 0), lbl, font=f_tiny)
        lw = lb[2] - lb[0]
        lx_pin = px + 6 if px + lw + 12 < right_x else px - lw - 6
        ly_pin = max(top_y + 4, py - 18) if is_hi else min(bot_y - 20, py + 4)
        draw.text((lx_pin, ly_pin), lbl, fill=txt_main, font=f_tiny)

    # Current price dashed horizontal line + highlighted right-axis pill
    last_close = candles[-1].close
    if y_min <= last_close <= y_max:
        cy = price_to_y(last_close)
        last_col = col_up if candles[-1].close >= candles[-1].open else col_down
        _draw_dashed_hline(draw, left_x + 1, right_x - 1, cy, last_col, dash=4, gap=4)
        pill_txt = _fmt_axis_num(last_close)
        pb = draw.textbbox((0, 0), pill_txt, font=f_tiny)
        pw = pb[2] - pb[0]
        draw.rounded_rectangle(
            [(right_x + 4, cy - 11), (min(w - 6, right_x + pw + 18), cy + 11)],
            radius=4,
            fill=last_col,
        )
        draw.text((right_x + 11, cy - 8), pill_txt, fill=(15, 20, 25), font=f_tiny)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
