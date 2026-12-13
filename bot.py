from __future__ import annotations

import asyncio
import hmac
import html
import io
import json
import logging
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from typing import Optional

import httpx
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from charting import Candle, render_kline_png
from config import DB_PATH, Settings, load_settings
from db import AlertRule, Database, WatchItem, format_duration, parse_duration
from providers import MarketDataEngine, Quote, format_price, format_signed_delta

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("tg-price-monitor")


# === Formatting Helpers ===

def asset_badge(asset_type: str) -> str:
    return "🪙" if asset_type == "crypto" else "📈"


def change_badge(pct: Optional[float]) -> str:
    if pct is None:
        return "—"
    arrow = "🟢 +" if pct >= 0 else "🔴 "
    return f"{arrow}{pct:.2f}%"


SORT_LABELS: dict[str, str] = {
    "default": "📋 默认分组",
    "chg_desc": "📈 涨幅↓ (%)",
    "chg_asc": "📉 跌幅↑ (%)",
    "abs_pct": "🔥 |幅度|% 绝对值↓",
    "abs_amt": "💥 |涨跌额| 绝对值↓",
    "amt_desc": "💰 涨跌额↓",
    "amt_asc": "💰 涨跌额↑",
    "price_desc": "💵 价格↓ (高→低)",
    "price_asc": "💵 价格↑ (低→高)",
    "alpha": "🔤 代码 A→Z",
}

FILTER_LABELS: dict[str, str] = {
    "all": "全部",
    "crypto": "仅加密货币",
    "stock": "仅股票/ETF",
}

SORT_ALIASES: dict[str, str] = {
    "default": "default",
    "默认": "default",
    "pct": "chg_desc",
    "up": "chg_desc",
    "top": "chg_desc",
    "涨幅": "chg_desc",
    "-pct": "chg_asc",
    "down": "chg_asc",
    "low": "chg_asc",
    "跌幅": "chg_asc",
    "abs": "abs_pct",
    "abspct": "abs_pct",
    "幅度": "abs_pct",
    "绝对值": "abs_pct",
    "异动": "abs_pct",
    "absmoney": "abs_amt",
    "absamt": "abs_amt",
    "涨跌额绝对值": "abs_amt",
    "money": "amt_desc",
    "amt": "amt_desc",
    "涨跌额": "amt_desc",
    "-money": "amt_asc",
    "-amt": "amt_asc",
    "price": "price_desc",
    "价格": "price_desc",
    "-price": "price_asc",
    "az": "alpha",
    "alpha": "alpha",
    "字母": "alpha",
}


def sort_watch_items(
    items: list[WatchItem],
    quotes_map: dict[tuple[str, str], Optional[Quote]],
    sort_mode: str,
) -> list[WatchItem]:
    if sort_mode == "default":
        cryptos = sorted([x for x in items if x.asset_type == "crypto"], key=lambda x: x.symbol)
        stocks = sorted([x for x in items if x.asset_type != "crypto"], key=lambda x: x.symbol)
        return cryptos + stocks

    if sort_mode == "alpha":
        return sorted(items, key=lambda x: x.symbol)

    def get_q(it: WatchItem) -> Optional[Quote]:
        return quotes_map.get((it.asset_type, it.symbol))

    if sort_mode == "chg_desc":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None or get_q(it).change_pct is None,
                -(get_q(it).change_pct if (get_q(it) and get_q(it).change_pct is not None) else 0.0),
                it.symbol,
            ),
        )
    if sort_mode == "chg_asc":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None or get_q(it).change_pct is None,
                (get_q(it).change_pct if (get_q(it) and get_q(it).change_pct is not None) else 0.0),
                it.symbol,
            ),
        )
    if sort_mode == "abs_pct":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None or get_q(it).change_pct is None,
                -(abs(get_q(it).change_pct) if (get_q(it) and get_q(it).change_pct is not None) else 0.0),
                it.symbol,
            ),
        )
    if sort_mode == "abs_amt":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None or get_q(it).change_abs is None,
                -(abs(get_q(it).change_abs) if (get_q(it) and get_q(it).change_abs is not None) else 0.0),
                it.symbol,
            ),
        )
    if sort_mode == "amt_desc":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None or get_q(it).change_abs is None,
                -(get_q(it).change_abs if (get_q(it) and get_q(it).change_abs is not None) else 0.0),
                it.symbol,
            ),
        )
    if sort_mode == "amt_asc":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None or get_q(it).change_abs is None,
                (get_q(it).change_abs if (get_q(it) and get_q(it).change_abs is not None) else 0.0),
                it.symbol,
            ),
        )
    if sort_mode == "price_desc":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None,
                -(get_q(it).price if get_q(it) else 0.0),
                it.symbol,
            ),
        )
    if sort_mode == "price_asc":
        return sorted(
            items,
            key=lambda it: (
                get_q(it) is None,
                (get_q(it).price if get_q(it) else 0.0),
                it.symbol,
            ),
        )
    return items


def _char_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _pad_right_display(text: str, width: int) -> str:
    cur = 0
    out: list[str] = []
    for ch in text:
        w = _char_width(ch)
        if cur + w > width:
            break
        out.append(ch)
        cur += w
    return "".join(out) + (" " * max(0, width - cur))


def _fmt_compact_num(price: float) -> str:
    ap = abs(price)
    if ap == 0:
        return "0.00"
    if ap >= 10000:
        return f"{price:.1f}"
    if ap >= 100:
        return f"{price:.2f}"
    if ap >= 1:
        return f"{price:.2f}"
    if ap >= 0.01:
        return f"{price:.4f}"
    return f"{price:.6f}"


def format_compact_row(
    sym: str,
    name: str,
    q: Optional[Quote],
) -> str:
    short_sym = sym[:-3] if sym.endswith((".SS", ".SZ", ".BJ")) else sym
    col_sym = _pad_right_display(short_sym, 7)
    clean_name = name if (name and name.upper() != sym.upper()) else short_sym
    col_name = _pad_right_display(clean_name, 8)
    if not q:
        return f"{col_sym} {col_name} {'--':>8} {'--':>7}"
    p_s = _fmt_compact_num(q.price)
    if q.change_pct is None:
        c_s = "--"
    else:
        sign = "+" if q.change_pct >= 0 else ""
        c_s = f"{sign}{q.change_pct:.2f}%"
    ext_s = ""
    if q.ext_change_pct is not None and q.ext_label:
        esign = "+" if q.ext_change_pct >= 0 else ""
        tag = "后" if q.ext_label == "盘后" else "前"
        ext_s = f" {tag}{esign}{q.ext_change_pct:.1f}%"
    return f"{col_sym} {col_name} {p_s:>8} {c_s:>7}{ext_s}"


KLINE_INTERVALS: dict[str, str] = {
    "15m": "分时/15m",
    "1h": "1小时K",
    "1d": "日K",
    "1wk": "周K",
}

KLINE_ALIASES: dict[str, str] = {
    "5m": "15m",
    "15m": "15m",
    "分时": "15m",
    "日内": "15m",
    "1h": "1h",
    "60m": "1h",
    "小时": "1h",
    "1d": "1d",
    "d": "1d",
    "day": "1d",
    "日": "1d",
    "日k": "1d",
    "1w": "1wk",
    "1wk": "1wk",
    "w": "1wk",
    "week": "1wk",
    "周": "1wk",
    "周k": "1wk",
}


def format_quote_line(
    q: Quote, custom_interval_sec: int = 0, rank: Optional[int] = None
) -> str:
    icon = asset_badge(q.asset_type)
    price_s = format_price(q.price, q.currency)
    chg_s = change_badge(q.change_pct)
    delta_part = ""
    if q.change_abs is not None:
        delta_part = f" | {html.escape(format_signed_delta(q.change_abs, q.currency))}"
    ext_part = ""
    if q.ext_price is not None and q.ext_label:
        ep_s = format_price(q.ext_price, q.currency)
        ec_s = (
            f" {'+' if (q.ext_change_pct or 0) >= 0 else ''}{q.ext_change_pct:.2f}%"
            if q.ext_change_pct is not None
            else ""
        )
        ext_part = f"\n   └ 🌙 {html.escape(q.ext_label)}: <code>{html.escape(ep_s)}</code> ({html.escape(ec_s.strip())})"
    extra = f" <i>(独立:{format_duration(custom_interval_sec)})</i>" if custom_interval_sec > 0 else ""
    name_part = ""
    if q.name and q.name.upper() != q.symbol.upper():
        short_n = q.name[:16]
        name_part = f" · {html.escape(short_n)}"
    rank_prefix = f"<b>{rank}.</b> " if rank is not None else ""
    return (
        f"{rank_prefix}{icon} <b>{html.escape(q.symbol)}</b>{name_part}\n"
        f"   └ <code>{html.escape(price_s)}</code>  ({chg_s}{delta_part}){extra}{ext_part}"
    )


def format_condition_text(cond: str, val: float, currency: str = "USD") -> str:
    if cond == ">=":
        return f"价格 ≥ {format_price(val, currency)}"
    if cond == "<=":
        return f"价格 ≤ {format_price(val, currency)}"
    if cond == "pct_up":
        return f"日涨幅 ≥ +{val:.2f}%"
    if cond == "pct_down":
        return f"日跌幅 ≤ -{abs(val):.2f}%"
    return f"{cond} {val}"


def evaluate_alert(alert: AlertRule, quote: Quote) -> bool:
    if alert.condition == ">=":
        return quote.price >= alert.target_value
    if alert.condition == "<=":
        return quote.price <= alert.target_value
    if alert.condition == "pct_up":
        return quote.change_pct is not None and quote.change_pct >= alert.target_value
    if alert.condition == "pct_down":
        return quote.change_pct is not None and quote.change_pct <= -abs(alert.target_value)
    return False


def parse_alert_expression(tokens: list[str]) -> Optional[tuple[str, Optional[str], float, str]]:
    """
    Parse flexible alert expressions:
      ['BTC', '>=', '100000']
      ['BTC', '>', '100000', 'repeat']
      ['BTC>=100000']
      ['AAPL', '350'] -> condition=None (auto-infer against current price!)
      ['NVDA', '+5%'] -> ('NVDA', 'pct_up', 5.0, 'once')
      ['TSLA', '-4.5%', '循环'] -> ('TSLA', 'pct_down', 4.5, 'repeat')
    Returns (raw_symbol, condition_or_None, target_value, repeat_mode)
    """
    if not tokens:
        return None

    repeat_mode = "once"
    if len(tokens) >= 2 and tokens[-1].lower() in ("repeat", "loop", "循环", "重复"):
        repeat_mode = "repeat"
        tokens = tokens[:-1]

    joined = " ".join(tokens).strip()

    # Pattern 1: SYMBOL (+|-|>=|<=|>|<|涨|跌) VALUE(%)
    m = re.match(
        r"^([A-Za-z0-9.\-^=/_]+)\s*(>=|<=|>|<|高于|低于|突破|跌破|涨|跌|\+|-)?\s*([+-]?\d+(?:\.\d+)?)\s*(%)?$",
        joined,
    )
    if not m:
        return None

    sym = m.group(1).strip()
    op = (m.group(2) or "").strip()
    num_str = m.group(3).strip()
    is_pct = bool(m.group(4))

    try:
        val = float(num_str)
    except ValueError:
        return None

    if is_pct or op in ("涨", "跌"):
        if op in ("-", "跌", "<", "<=", "低于", "跌破") or val < 0:
            return sym, "pct_down", abs(val), repeat_mode
        return sym, "pct_up", abs(val), repeat_mode

    if val <= 0:
        return None

    if op in (">=", ">", "高于", "突破", "+"):
        return sym, ">=", val, repeat_mode
    if op in ("<=", "<", "低于", "跌破", "-"):
        return sym, "<=", val, repeat_mode

    # No operator specified: infer later from live price!
    return sym, None, val, repeat_mode


# === Bot Application Class ===

class MonitorBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(
            DB_PATH,
            default_check_interval=settings.default_check_interval,
            default_report_interval=settings.default_report_interval,
        )
        self.engine = MarketDataEngine(proxy=settings.http_proxy, cache_ttl=20.0)
        self._bg_task: Optional[asyncio.Task] = None
        self._webhook_server: Optional[asyncio.AbstractServer] = None
        self._app_ref: Optional[Application] = None
        self._stop_event = asyncio.Event()

    def is_allowed(self, chat_id: int) -> bool:
        if not self.settings.allowed_chat_ids:
            return True
        return chat_id in self.settings.allowed_chat_ids

    async def check_access(self, update: Update) -> bool:
        chat = update.effective_chat
        if not chat:
            return False
        if not self.is_allowed(chat.id):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ 无访问权限（未在 ALLOWED_CHAT_IDS 白名单中）。")
            return False
        return True

    # === Keyboards & Views ===

    def build_main_menu_view(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        cs = self.db.get_chat_settings(chat_id)
        watchlist = self.db.list_watchlist(chat_id)
        alerts = self.db.list_alerts(chat_id, only_enabled=True)
        status_str = "⏸️ 已暂停" if cs.paused else "🟢 运行中"

        text = (
            "🤖 <b>股票 &amp; 加密货币价格监控机器人</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"• 状态：<b>{status_str}</b>\n"
            f"• 自选标的：<b>{len(watchlist)}</b> 个\n"
            f"• 生效预警：<b>{len(alerts)}</b> 条\n"
            f"• 行情排序：<b>{SORT_LABELS.get(cs.quote_sort, '📋 默认分组')}</b> ({FILTER_LABELS.get(cs.quote_filter, '全部')})\n"
            f"• 预警检测频率：<b>{format_duration(cs.check_interval_sec)}</b>\n"
            f"• 定时播报频率：<b>{format_duration(cs.report_interval_sec)}</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "💡 可直接点击下方按钮操作，也可随时发送指令（如 <code>/p</code>、<code>/sort abs</code>、<code>/alert BTC &gt;= 100000</code>）。"
        )
        pause_btn = (
            InlineKeyboardButton("▶️ 恢复监控", callback_data="act:resume")
            if cs.paused
            else InlineKeyboardButton("⏸️ 暂停监控", callback_data="act:pause")
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📊 实时行情", callback_data="menu:quotes"),
                    InlineKeyboardButton("📋 自选管理", callback_data="menu:watchlist"),
                ],
                [
                    InlineKeyboardButton("📈 添加股票", callback_data="prompt:add_stock"),
                    InlineKeyboardButton("🪙 添加加密货币", callback_data="prompt:add_crypto"),
                ],
                [
                    InlineKeyboardButton("🔔 预警管理", callback_data="menu:alerts"),
                    InlineKeyboardButton("➕ 新增预警", callback_data="menu:new_alert"),
                ],
                [
                    InlineKeyboardButton("⛽ 链上实时 Gas", callback_data="menu:gas"),
                    InlineKeyboardButton("📡 TV Webhook", callback_data="menu:tv"),
                ],
                [
                    InlineKeyboardButton("⏱️ 频率设置", callback_data="menu:freq"),
                    pause_btn,
                ],
                [
                    InlineKeyboardButton("📖 指令与帮助 (含 /k K线图)", callback_data="menu:help"),
                ],
            ]
        )
        return text, kb

    def build_freq_view(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        cs = self.db.get_chat_settings(chat_id)
        text = (
            "⏱️ <b>频率设置中心</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"1️⃣ <b>预警检测频率</b>：当前 <b>{format_duration(cs.check_interval_sec)}</b>\n"
            "   <i>后台每隔多久拉取一次最新价并检查是否触发预警（最低 10 秒）。</i>\n\n"
            f"2️⃣ <b>全局定时播报频率</b>：当前 <b>{format_duration(cs.report_interval_sec)}</b>\n"
            "   <i>每隔多久主动推送一次全部自选标的汇总行情。</i>\n\n"
            "💡 也可通过指令设置任意自定义时长：\n"
            "• <code>/checkfreq 20s</code>（预警检测频率）\n"
            "• <code>/freq 10m</code> 或 <code>/freq off</code>（全局定时播报）\n"
            "• <code>/freq BTC 1m</code>（为单个标的设置独立播报频率）"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("⚡ 检测频率: 15秒", callback_data="setchk:15"),
                 InlineKeyboardButton("⚡ 30秒", callback_data="setchk:30"),
                 InlineKeyboardButton("⚡ 1分钟", callback_data="setchk:60"),
                 InlineKeyboardButton("⚡ 3分钟", callback_data="setchk:180")],
                [InlineKeyboardButton("📢 播报: 关闭", callback_data="setrep:0"),
                 InlineKeyboardButton("1分钟", callback_data="setrep:60"),
                 InlineKeyboardButton("5分钟", callback_data="setrep:300"),
                 InlineKeyboardButton("15分钟", callback_data="setrep:900")],
                [InlineKeyboardButton("30分钟", callback_data="setrep:1800"),
                 InlineKeyboardButton("1小时", callback_data="setrep:3600"),
                 InlineKeyboardButton("4小时", callback_data="setrep:14400"),
                 InlineKeyboardButton("✍️ 自定义播报", callback_data="prompt:custom_rep")],
                [InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")],
            ]
        )
        return text, kb

    def build_watchlist_view(self, chat_id: int, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
        items = self.db.list_watchlist(chat_id)
        if not items:
            text = (
                "📋 <b>自选监控列表为空</b>\n\n"
                "点击下方按钮添加股票（美股/港股/A股）或加密货币，或发送：\n"
                "<code>/add BTC ETH AAPL NVDA 0700.HK 600519</code>"
            )
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("📈 添加股票", callback_data="prompt:add_stock"),
                        InlineKeyboardButton("🪙 添加加密货币", callback_data="prompt:add_crypto"),
                    ],
                    [InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")],
                ]
            )
            return text, kb

        page_size = 10
        total_pages = max(1, (len(items) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        chunk = items[page * page_size : (page + 1) * page_size]

        page_hint = f" · 第 {page + 1}/{total_pages} 页" if total_pages > 1 else ""
        lines = [f"📋 <b>自选标的列表（共 {len(items)} 个{page_hint}）</b>\n"]
        rows: list[list[InlineKeyboardButton]] = []
        for it in chunk:
            icon = asset_badge(it.asset_type)
            freq_tag = f" [独立播报: {format_duration(it.custom_interval_sec)}]" if it.custom_interval_sec > 0 else ""
            lines.append(f"• {icon} <b>{html.escape(it.symbol)}</b> ({html.escape(it.display_name)}){freq_tag}")
            rows.append(
                [
                    InlineKeyboardButton(f"{icon} {it.symbol} 设预警", callback_data=f"newal:{it.id}"),
                    InlineKeyboardButton("⏱️ 频率", callback_data=f"wfreq:{it.id}"),
                    InlineKeyboardButton("🗑️ 删除", callback_data=f"wdel:{it.id}:{page}"),
                ]
            )

        if total_pages > 1:
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(InlineKeyboardButton("⬅️ 上一页", callback_data=f"menu:watchlist:{page - 1}"))
            nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"menu:watchlist:{page}"))
            if page < total_pages - 1:
                nav.append(InlineKeyboardButton("下一页 ➡️", callback_data=f"menu:watchlist:{page + 1}"))
            rows.append(nav)

        rows.append(
            [
                InlineKeyboardButton("📈 添加股票", callback_data="prompt:add_stock"),
                InlineKeyboardButton("🪙 添加加密货币", callback_data="prompt:add_crypto"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("📊 查看实时行情", callback_data="menu:quotes:0"),
                InlineKeyboardButton("🔙 主菜单", callback_data="menu:home"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    def build_alerts_view(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        alerts = self.db.list_alerts(chat_id, only_enabled=False)
        if not alerts:
            text = (
                "🔔 <b>暂无价格预警</b>\n\n"
                "可点击下方按钮向导式创建，或直接发送指令：\n"
                "• <code>/alert BTC &gt;= 100000</code>（高于目标价）\n"
                "• <code>/alert ETH &lt;= 1400</code>（低于目标价）\n"
                "• <code>/alert AAPL +5%</code>（日内涨幅达 5%）\n"
                "• <code>/alert NVDA -4% repeat</code>（日内跌幅达 4%，循环提醒）"
            )
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("➕ 新增预警", callback_data="menu:new_alert")],
                    [InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")],
                ]
            )
            return text, kb

        lines = [f"🔔 <b>价格预警列表（共 {len(alerts)} 条）</b>\n"]
        rows: list[list[InlineKeyboardButton]] = []
        has_disabled = False
        for a in alerts[:20]:
            state_icon = "🟢" if a.enabled else "⚪(已触发/停用)"
            if not a.enabled:
                has_disabled = True
            mode_str = "🔁循环" if a.repeat_mode == "repeat" else "1️⃣单次"
            currency = "USDT" if a.asset_type == "crypto" else (
                "HKD" if a.symbol.endswith(".HK") else ("CNY" if a.symbol.endswith((".SS", ".SZ", ".BJ")) else "USD")
            )
            cond_str = format_condition_text(a.condition, a.target_value, currency)
            lines.append(
                f"<b>#{a.id}</b> {state_icon} {asset_badge(a.asset_type)} <b>{html.escape(a.symbol)}</b> — {html.escape(cond_str)} [{mode_str}]"
            )
            toggle_lbl = "⏸️停用" if a.enabled else "▶️启用"
            rows.append(
                [
                    InlineKeyboardButton(f"#{a.id} {toggle_lbl}", callback_data=f"altog:{a.id}"),
                    InlineKeyboardButton(mode_str, callback_data=f"alrep:{a.id}"),
                    InlineKeyboardButton("🗑️删除", callback_data=f"aldel:{a.id}"),
                ]
            )

        action_row = [InlineKeyboardButton("➕ 新增预警", callback_data="menu:new_alert")]
        if has_disabled:
            action_row.append(InlineKeyboardButton("🧹 清理已触发", callback_data="alclear"))
        rows.append(action_row)
        rows.append([InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    def build_new_alert_view(self, chat_id: int, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
        items = self.db.list_watchlist(chat_id)
        page_size = 16
        total_pages = max(1, (len(items) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        chunk = items[page * page_size : (page + 1) * page_size]

        rows: list[list[InlineKeyboardButton]] = []
        row_buf: list[InlineKeyboardButton] = []
        for it in chunk:
            row_buf.append(
                InlineKeyboardButton(f"{asset_badge(it.asset_type)} {it.symbol}", callback_data=f"newal:{it.id}")
            )
            if len(row_buf) == 2:
                rows.append(row_buf)
                row_buf = []
        if row_buf:
            rows.append(row_buf)

        if total_pages > 1:
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(InlineKeyboardButton("⬅️ 上一页", callback_data=f"menu:new_alert:{page - 1}"))
            nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"menu:new_alert:{page}"))
            if page < total_pages - 1:
                nav.append(InlineKeyboardButton("下一页 ➡️", callback_data=f"menu:new_alert:{page + 1}"))
            rows.append(nav)

        rows.append([InlineKeyboardButton("✍️ 直接输入任意标的预警", callback_data="prompt:free_alert")])
        rows.append([InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")])
        page_hint = f"（第 {page + 1}/{total_pages} 页）" if total_pages > 1 else ""
        text = f"🔔 <b>新增价格预警</b>{page_hint}\n\n请选择一个自选标的，或点击「直接输入任意标的预警」："
        return text, InlineKeyboardMarkup(rows)

    async def build_quotes_message(
        self,
        chat_id: int,
        header: str = "📊 <b>自选实时行情</b>",
        page: int = 0,
        page_size: Optional[int] = None,
        force_refresh: bool = False,
    ) -> tuple[str, InlineKeyboardMarkup]:
        all_items = self.db.list_watchlist(chat_id)
        if not all_items:
            text = (
                "📊 <b>自选列表暂无标的</b>\n\n"
                "请先添加标的，例如：\n"
                "• <code>/add BTC ETH SOL</code>\n"
                "• <code>/add AAPL NVDA 0700.HK 600519</code>\n"
                "或直接查询：<code>/p BTC AAPL</code>"
            )
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("📈 添加股票", callback_data="prompt:add_stock"),
                        InlineKeyboardButton("🪙 添加加密货币", callback_data="prompt:add_crypto"),
                    ],
                    [InlineKeyboardButton("🔙 主菜单", callback_data="menu:home")],
                ]
            )
            return text, kb

        cs = self.db.get_chat_settings(chat_id)
        sort_mode = cs.quote_sort if cs.quote_sort in SORT_LABELS else "default"
        flt_mode = cs.quote_filter if cs.quote_filter in FILTER_LABELS else "all"
        view_mode = cs.quote_view if cs.quote_view in ("compact", "card") else "compact"
        if page_size is None:
            page_size = 45 if view_mode == "compact" else 20

        crypto_cnt = sum(1 for x in all_items if x.asset_type == "crypto")
        stock_cnt = sum(1 for x in all_items if x.asset_type == "stock")

        if flt_mode == "crypto":
            filtered = [x for x in all_items if x.asset_type == "crypto"]
        elif flt_mode == "stock":
            filtered = [x for x in all_items if x.asset_type == "stock"]
        else:
            filtered = list(all_items)

        if sort_mode == "default" or sort_mode == "alpha":
            sorted_pre = sort_watch_items(filtered, {}, sort_mode)
            total_pages = max(1, (len(sorted_pre) + page_size - 1) // page_size)
            page = max(0, min(page, total_pages - 1))
            chunk = sorted_pre[page * page_size : (page + 1) * page_size]
            quotes_map = await self.engine.fetch_batch(
                [(it.asset_type, it.symbol) for it in chunk],
                use_cache=not force_refresh,
            )
            ordered = sorted_pre
        else:
            quotes_map = await self.engine.fetch_batch(
                [(it.asset_type, it.symbol) for it in filtered],
                use_cache=not force_refresh,
            )
            ordered = sort_watch_items(filtered, quotes_map, sort_mode)
            total_pages = max(1, (len(ordered) + page_size - 1) // page_size)
            page = max(0, min(page, total_pages - 1))
            chunk = ordered[page * page_size : (page + 1) * page_size]

        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        page_hint = f" · 第 {page + 1}/{total_pages} 页" if total_pages > 1 else ""
        lines = [
            f"{header}{page_hint}  <i>({now_str})</i>",
            f"<i>{FILTER_LABELS[flt_mode]}({len(ordered)}) | {SORT_LABELS[sort_mode]} | {'紧凑单行' if view_mode == 'compact' else '双行卡片'}</i>",
        ]

        if not chunk:
            lines.append("━━━━━━━━━━━━━━━━━━\n<i>当前分类下暂无标的，请点击下方筛选按钮切换。</i>")
        elif view_mode == "compact":
            tbl_header = f"{_pad_right_display('代码', 7)} {_pad_right_display('名称', 8)} {'现价':>8} {'涨跌幅':>7} 盘前/后"
            sep = "─" * 38
            tbl_rows = [tbl_header, sep]
            for it in chunk:
                q = quotes_map.get((it.asset_type, it.symbol))
                disp_name = it.display_name or (q.name if q else it.symbol)
                tbl_rows.append(format_compact_row(it.symbol, disp_name, q))
            lines.append("<pre>" + html.escape("\n".join(tbl_rows)) + "</pre>")
            lines.append("<i>💡 发 <code>/k 代码</code> 看高清K线图 (如 <code>/k NVDA</code>、<code>/k BTC 1h</code>)</i>")
        elif sort_mode == "default" and flt_mode == "all":
            lines.append("━━━━━━━━━━━━━━━━━━")
            cryptos = [it for it in chunk if it.asset_type == "crypto"]
            stocks = [it for it in chunk if it.asset_type == "stock"]
            if cryptos:
                lines.append("<b>【加密货币】</b>")
                for it in cryptos:
                    q = quotes_map.get((it.asset_type, it.symbol))
                    if q:
                        if it.display_name and it.display_name.upper() != it.symbol.upper():
                            q.name = it.display_name
                        lines.append(format_quote_line(q, it.custom_interval_sec))
                    else:
                        lines.append(f"🪙 <b>{html.escape(it.symbol)}</b> — ⚠️ 暂无法获取行情")
            if stocks:
                if cryptos:
                    lines.append("")
                lines.append("<b>【股票 / 指数】</b>")
                for it in stocks:
                    q = quotes_map.get((it.asset_type, it.symbol))
                    if q:
                        if it.display_name and it.display_name.upper() != it.symbol.upper():
                            q.name = it.display_name
                        lines.append(format_quote_line(q, it.custom_interval_sec))
                    else:
                        lines.append(f"📈 <b>{html.escape(it.symbol)}</b> — ⚠️ 暂无法获取行情")
        else:
            lines.append("━━━━━━━━━━━━━━━━━━")
            start_rank = page * page_size + 1
            show_rank = sort_mode != "default"
            for idx, it in enumerate(chunk):
                q = quotes_map.get((it.asset_type, it.symbol))
                rk = (start_rank + idx) if show_rank else None
                if q:
                    if it.display_name and it.display_name.upper() != it.symbol.upper():
                        q.name = it.display_name
                    lines.append(format_quote_line(q, it.custom_interval_sec, rank=rk))
                else:
                    rk_s = f"<b>{rk}.</b> " if rk is not None else ""
                    lines.append(f"{rk_s}{asset_badge(it.asset_type)} <b>{html.escape(it.symbol)}</b> — ⚠️ 暂无法获取行情")

        def flt_btn(code: str, label: str) -> InlineKeyboardButton:
            mark = "✅" if flt_mode == code else ""
            return InlineKeyboardButton(f"{mark}{label}", callback_data=f"qflt:{code}")

        def srt_btn(code: str, label: str) -> InlineKeyboardButton:
            mark = "✅" if sort_mode == code else ""
            return InlineKeyboardButton(f"{mark}{label}", callback_data=f"qsrt:{code}")

        if sort_mode == "amt_desc":
            amt_btn = InlineKeyboardButton("✅涨跌额↓", callback_data="qsrt:amt_asc")
        elif sort_mode == "amt_asc":
            amt_btn = InlineKeyboardButton("✅涨跌额↑", callback_data="qsrt:amt_desc")
        else:
            amt_btn = InlineKeyboardButton("💰涨跌额", callback_data="qsrt:amt_desc")

        if sort_mode == "price_desc":
            prc_btn = InlineKeyboardButton("✅价格↓", callback_data="qsrt:price_asc")
        elif sort_mode == "price_asc":
            prc_btn = InlineKeyboardButton("✅价格↑", callback_data="qsrt:price_desc")
        else:
            prc_btn = InlineKeyboardButton("💵价格", callback_data="qsrt:price_desc")

        view_toggle_btn = (
            InlineKeyboardButton("📇切详细卡", callback_data=f"qview:card:{page}")
            if view_mode == "compact"
            else InlineKeyboardButton("📑切紧凑表", callback_data=f"qview:compact:{page}")
        )

        rows: list[list[InlineKeyboardButton]] = [
            [
                flt_btn("all", f"全部({len(all_items)})"),
                flt_btn("crypto", f"🪙加密({crypto_cnt})"),
                flt_btn("stock", f"📈股票({stock_cnt})"),
                view_toggle_btn,
            ],
            [
                srt_btn("default", "默认"),
                srt_btn("chg_desc", "涨幅↓"),
                srt_btn("chg_asc", "跌幅↑"),
                srt_btn("abs_pct", "🔥|幅度|"),
            ],
            [
                srt_btn("abs_amt", "💥|涨跌额|"),
                amt_btn,
                prc_btn,
                srt_btn("alpha", "A-Z"),
            ],
        ]

        if total_pages > 1:
            nav: list[InlineKeyboardButton] = []
            if page > 0:
                nav.append(InlineKeyboardButton("⬅️ 上一页", callback_data=f"menu:quotes:{page - 1}"))
            nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"menu:quotes:{page}"))
            if page < total_pages - 1:
                nav.append(InlineKeyboardButton("下一页 ➡️", callback_data=f"menu:quotes:{page + 1}"))
            rows.append(nav)

        rows.append(
            [
                InlineKeyboardButton("🔄 刷新", callback_data=f"menu:quotes_refresh:{page}"),
                InlineKeyboardButton("⛽ Gas费", callback_data="menu:gas"),
                InlineKeyboardButton("🔔 设预警", callback_data="menu:new_alert:0"),
                InlineKeyboardButton("🔙 菜单", callback_data="menu:home"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def build_scheduled_report_chunks(
        self, chat_id: int, quotes_map: dict[tuple[str, str], Optional[Quote]]
    ) -> list[str]:
        all_items = self.db.list_watchlist(chat_id)
        if not all_items:
            return []
        cs = self.db.get_chat_settings(chat_id)
        sort_mode = cs.quote_sort if cs.quote_sort in SORT_LABELS else "default"
        flt_mode = cs.quote_filter if cs.quote_filter in FILTER_LABELS else "all"
        if flt_mode == "crypto":
            items = [x for x in all_items if x.asset_type == "crypto"]
        elif flt_mode == "stock":
            items = [x for x in all_items if x.asset_type == "stock"]
        else:
            items = all_items
        if not items:
            items = all_items

        ordered = sort_watch_items(items, quotes_map, sort_mode)
        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        view_mode = cs.quote_view if cs.quote_view in ("compact", "card") else "compact"

        if view_mode == "compact":
            chunks: list[str] = []
            tbl_header = f"{_pad_right_display('代码', 7)} {_pad_right_display('名称', 8)} {'现价':>8} {'涨跌幅':>7} 盘前/后"
            sep = "─" * 38
            batch_size = 50
            for b_start in range(0, len(ordered), batch_size):
                sub = ordered[b_start : b_start + batch_size]
                title = (
                    f"⏰ <b>定时行情播报（共 {len(ordered)} 个 · {SORT_LABELS[sort_mode]}）</b> <i>({now_str})</i>"
                    if b_start == 0
                    else "⏰ <b>定时行情播报（续）</b>"
                )
                t_rows = [tbl_header, sep]
                for it in sub:
                    q = quotes_map.get((it.asset_type, it.symbol))
                    disp_name = it.display_name or (q.name if q else it.symbol)
                    t_rows.append(format_compact_row(it.symbol, disp_name, q))
                chunks.append(f"{title}\n<pre>{html.escape(chr(10).join(t_rows))}</pre>")
            return chunks

        chunks = []
        cur_lines = [
            f"⏰ <b>定时行情播报（共 {len(ordered)} 个 · {SORT_LABELS[sort_mode]}）</b>  <i>({now_str})</i>\n━━━━━━━━━━━━━━━━━━"
        ]
        cur_len = len(cur_lines[0])
        show_rank = sort_mode != "default"

        for idx, it in enumerate(ordered):
            q = quotes_map.get((it.asset_type, it.symbol))
            if q and it.display_name and it.display_name.upper() != it.symbol.upper():
                q.name = it.display_name
            rk = (idx + 1) if show_rank else None
            line = (
                format_quote_line(q, it.custom_interval_sec, rank=rk)
                if q
                else f"{asset_badge(it.asset_type)} <b>{html.escape(it.symbol)}</b> — ⚠️ 暂无法获取行情"
            )
            if cur_len + len(line) + 2 > 3700:
                chunks.append("\n".join(cur_lines))
                cur_lines = ["⏰ <b>定时行情播报（续）</b>"]
                cur_len = len(cur_lines[0])
            cur_lines.append(line)
            cur_len += len(line) + 1

        if cur_lines:
            chunks.append("\n".join(cur_lines))
        return chunks

    # === Command Handlers ===

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        context.user_data.clear()
        chat_id = update.effective_chat.id
        text, kb = self.build_main_menu_view(chat_id)
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        text = self._help_text()
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")]])
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    @staticmethod
    def _help_text() -> str:
        return (
            "📖 <b>完整指令与用法指南</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "<b>1️⃣ 标的管理（支持美股 / 港股 / A股 / 加密货币）</b>\n"
            "• <code>/add BTC ETH AAPL 0700.HK 600519</code> — 自动识别并批量添加\n"
            "• <code>/addstock COIN TSLA 300750</code> — 指定添加股票\n"
            "• <code>/addcrypto BTC SOL PEPE</code> — 指定添加加密货币\n"
            "• <code>/del BTC</code> — 删除自选标的\n"
            "• <code>/list</code> — 打开自选管理面板\n\n"
            "<b>2️⃣ 实时查价、K线图与多维排序</b>\n"
            "• <code>/p</code> — 查看自选实时行情（默认紧凑单行表，一屏 45 只，含美股盘前/盘后）\n"
            "• <code>/k NVDA</code> 或 <code>/k BTC 1h</code> — 生成高清暗黑系 K 线蜡烛图（支持 <code>15m</code>/<code>1h</code>/<code>1d</code>/<code>1w</code>）\n"
            "• <code>/gas</code> — 查看 BTC (sat/vB) 与 ETH/Base/Arb/BSC (Gwei) 实时链上 Gas 及转账成本\n"
            "• <code>/tv</code> — 查看专属 TradingView Webhook 接入地址与测试\n"
            "• <code>/p top</code> / <code>/p low</code> / <code>/p abs</code> — 按涨幅榜 / 跌幅榜 / |幅度|异动榜查看\n"
            "• <code>/p BTC SOXL 688795</code> — 即时查询指定标的详细盘口（含盘前盘后）\n\n"
            "<b>3️⃣ 价格与涨跌幅预警</b>\n"
            "• <code>/alert BTC &gt;= 100000</code> — 价格高于/突破触发（单次）\n"
            "• <code>/alert ETH &lt;= 1400</code> — 价格低于/跌破触发\n"
            "• <code>/alert BTC 95000</code> — 自动按当前价判断突破或跌破\n"
            "• <code>/alert AAPL +5%</code> — 日内涨幅达 5% 触发\n"
            "• <code>/alert TSLA -4% repeat</code> — 日内跌幅达 4% 循环提醒（15m 冷却）\n"
            "• <code>/alerts</code> — 管理所有预警规则\n"
            "• <code>/delalert 1</code> — 删除指定编号预警\n\n"
            "<b>4️⃣ 频率控制（支持 s/秒, m/分, h/小时, off/关闭）</b>\n"
            "• <code>/freq 5m</code> — 每 5 分钟主动推送一次全量自选行情\n"
            "• <code>/freq off</code> — 关闭全局定时播报（仅保留预警触发推送）\n"
            "• <code>/freq BTC 1m</code> — 为 BTC 单独开启每 1 分钟独立播报\n"
            "• <code>/checkfreq 20s</code> — 设置后台预警检测频率（最低 10s）\n"
            "• <code>/pause</code> / <code>/resume</code> — 暂停 / 恢复后台任务"
        )

    async def cmd_price(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        chat_id = update.effective_chat.id
        args = context.args or []
        if not args:
            msg = await update.effective_message.reply_text("⏳ 正在拉取自选实时行情...")
            text, kb = await self.build_quotes_message(chat_id)
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        # Quick sort / filter shortcuts on /p
        if len(args) == 1:
            token_l = args[0].strip().lower()
            if token_l in ("all", "全部"):
                self.db.set_quote_filter(chat_id, "all")
                msg = await update.effective_message.reply_text("⏳ 正在拉取全部自选行情...")
                text, kb = await self.build_quotes_message(chat_id, page=0)
                await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
                return
            if token_l in ("crypto", "加密", "币"):
                self.db.set_quote_filter(chat_id, "crypto")
                msg = await update.effective_message.reply_text("⏳ 正在拉取加密货币行情...")
                text, kb = await self.build_quotes_message(chat_id, page=0)
                await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
                return
            if token_l in ("stock", "stocks", "股票"):
                self.db.set_quote_filter(chat_id, "stock")
                msg = await update.effective_message.reply_text("⏳ 正在拉取股票行情...")
                text, kb = await self.build_quotes_message(chat_id, page=0)
                await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
                return
            if token_l in SORT_ALIASES:
                self.db.set_quote_sort(chat_id, SORT_ALIASES[token_l])
                msg = await update.effective_message.reply_text("⏳ 正在按新排序拉取行情...")
                text, kb = await self.build_quotes_message(chat_id, page=0)
                await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
                return

        msg = await update.effective_message.reply_text("⏳ 正在查询行情...")
        tasks = [self.engine.resolve_and_fetch(sym, use_cache=True) for sym in args[:15]]
        quotes = await asyncio.gather(*tasks)
        lines = ["🔎 <b>即时行情查询</b>\n━━━━━━━━━━━━━━━━━━"]
        k_btns: list[InlineKeyboardButton] = []
        for raw, q in zip(args[:15], quotes):
            if q:
                w_match = self.db.find_watch_by_symbol(chat_id, q.symbol)
                if w_match and w_match[0].display_name:
                    q.name = w_match[0].display_name
                hi_lo = ""
                if q.high is not None and q.low is not None:
                    hi_lo = f"\n   └ 高/低: <code>{html.escape(format_price(q.high, q.currency))}</code> / <code>{html.escape(format_price(q.low, q.currency))}</code>  [{html.escape(q.source)}]"
                lines.append(format_quote_line(q) + hi_lo)
                if len(k_btns) < 3:
                    k_btns.append(
                        InlineKeyboardButton(f"📈 {q.symbol} K线", callback_data=f"kline:{q.asset_type}:{q.symbol}:1d")
                    )
            else:
                lines.append(f"⚠️ <b>{html.escape(raw.upper())}</b> — 未找到该标的（港股如 <code>0700.HK</code>，A股如 <code>600519</code>）")
        rows_kb: list[list[InlineKeyboardButton]] = []
        if k_btns:
            rows_kb.append(k_btns)
        rows_kb.append([InlineKeyboardButton("🔙 主菜单", callback_data="menu:home")])
        await msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows_kb))

    async def cmd_sort(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        chat_id = update.effective_chat.id
        args = context.args or []
        if args:
            key = args[0].strip().lower()
            if key not in SORT_ALIASES:
                await update.effective_message.reply_text(
                    "⚠️ 未识别的排序模式。可用参数：\n"
                    "• <code>/sort pct</code> — 涨幅降序\n"
                    "• <code>/sort -pct</code> — 跌幅升序\n"
                    "• <code>/sort abs</code> — |涨跌幅%| 绝对值降序（异动榜）\n"
                    "• <code>/sort absamt</code> — |涨跌额| 绝对值降序\n"
                    "• <code>/sort amt</code> / <code>/sort -amt</code> — 涨跌额降序/升序\n"
                    "• <code>/sort price</code> / <code>/sort -price</code> — 价格降序/升序\n"
                    "• <code>/sort az</code> — 字母 A-Z\n"
                    "• <code>/sort default</code> — 默认分组",
                    parse_mode=ParseMode.HTML,
                )
                return
            self.db.set_quote_sort(chat_id, SORT_ALIASES[key])

        msg = await update.effective_message.reply_text("⏳ 正在加载行情与排序面板...")
        text, kb = await self.build_quotes_message(chat_id, page=0)
        await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    # === K-Line Chart Card, On-Chain Gas & TradingView Webhook Views ===

    async def build_kline_payload(
        self,
        chat_id: int,
        symbol: str,
        asset_type: Optional[str] = None,
        interval: str = "1d",
    ) -> Optional[tuple[bytes, str, InlineKeyboardMarkup]]:
        if interval not in KLINE_INTERVALS:
            interval = "1d"
        if not asset_type:
            existing = self.db.find_watch_by_symbol(chat_id, symbol)
            if len(existing) == 1:
                asset_type = existing[0].asset_type

        quote = await self.engine.resolve_and_fetch(symbol, asset_type=asset_type, use_cache=False)
        if not quote:
            return None

        w_matches = self.db.find_watch_by_symbol(chat_id, quote.symbol)
        if w_matches and w_matches[0].display_name:
            quote.name = w_matches[0].display_name

        raw_candles = await self.engine.fetch_candles(quote.symbol, quote.asset_type, interval=interval)
        candles = [
            Candle(ts=c.ts, open=c.open, high=c.high, low=c.low, close=c.close, volume=c.volume)
            for c in raw_candles
        ]
        png_bytes = render_kline_png(quote, candles, interval, KLINE_INTERVALS[interval])

        ext_line = ""
        if quote.ext_price is not None and quote.ext_label:
            ep = format_price(quote.ext_price, quote.currency)
            ec = f"{'+' if (quote.ext_change_pct or 0) >= 0 else ''}{(quote.ext_change_pct or 0.0):.2f}%"
            ext_line = f"\n🌙 {html.escape(quote.ext_label)}：<code>{html.escape(ep)}</code> ({ec})"

        delta_s = (
            f" ({html.escape(format_signed_delta(quote.change_abs, quote.currency))})"
            if quote.change_abs is not None
            else ""
        )
        caption = (
            f"{asset_badge(quote.asset_type)} <b>{html.escape(quote.symbol)}</b> · {html.escape(quote.name)}  [{KLINE_INTERVALS[interval]}]\n"
            f"现价：<code>{html.escape(format_price(quote.price, quote.currency))}</code>  {change_badge(quote.change_pct)}{delta_s}"
            f"{ext_line}"
        )

        tf_row = [
            InlineKeyboardButton(
                f"{'✅' if interval == k else ''}{lbl}",
                callback_data=f"kline:{quote.asset_type}:{quote.symbol}:{k}",
            )
            for k, lbl in KLINE_INTERVALS.items()
        ]
        act_row = [
            InlineKeyboardButton("🔄 刷新K线", callback_data=f"kline:{quote.asset_type}:{quote.symbol}:{interval}"),
            InlineKeyboardButton("📊 实时行情表", callback_data="menu:quotes_new"),
        ]
        return png_bytes, caption, InlineKeyboardMarkup([tf_row, act_row])

    async def cmd_kline(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        chat_id = update.effective_chat.id
        args = context.args or []
        if not args:
            await update.effective_message.reply_text(
                "📈 <b>高清 K 线图指令用法：</b>\n"
                "• <code>/k BTC</code> 或 <code>/k NVDA</code>（默认日K）\n"
                "• <code>/k SOXL 15m</code>（日内分时/15分钟K）\n"
                "• <code>/k HYPE 1h</code>（1小时K）\n"
                "• <code>/k 688795 1w</code>（周K）",
                parse_mode=ParseMode.HTML,
            )
            return

        raw_sym = args[0].strip()
        interval = "1d"
        if len(args) >= 2:
            interval = KLINE_ALIASES.get(args[1].strip().lower(), "1d")

        wait_msg = await update.effective_message.reply_text(f"🎨 正在生成 <b>{html.escape(raw_sym.upper())}</b> 高清 K 线图...", parse_mode=ParseMode.HTML)
        payload = await self.build_kline_payload(chat_id, raw_sym, interval=interval)
        if not payload:
            await wait_msg.edit_text(f"❌ 未能获取 <b>{html.escape(raw_sym.upper())}</b> 的行情或 K 线数据。", parse_mode=ParseMode.HTML)
            return

        png_bytes, caption, kb = payload
        await wait_msg.delete()
        await update.effective_message.reply_photo(
            photo=io.BytesIO(png_bytes),
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )

    async def build_gas_view(self) -> tuple[str, InlineKeyboardMarkup]:
        g = await self.engine.fetch_onchain_gas()
        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

        def fmt_sat(v: Optional[float]) -> str:
            if v is None:
                return "—"
            return f"{v:.2f} sat/vB" if v < 10 else f"{v:.1f} sat/vB"

        def fmt_gwei(v: Optional[float]) -> str:
            if v is None:
                return "—"
            return f"{v:.4f} Gwei" if v < 0.1 else (f"{v:.3f} Gwei" if v < 10 else f"{v:.1f} Gwei")

        btc_usd = f"≈ ${g.btc_tx_usd:.2f}" if g.btc_tx_usd is not None else ""
        eth_send = f"${g.eth_send_usd:.3f}" if g.eth_send_usd is not None else "—"
        eth_swap = f"${g.eth_swap_usd:.2f}" if g.eth_swap_usd is not None else "—"

        text = (
            f"⛽ <b>实时链上 Gas 费监控</b>  <i>({now_str})</i>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🟠 <b>Bitcoin 主网</b> (mempool.space)\n"
            f"• ⚡ 极速确认：<code>{fmt_sat(g.btc_fastest)}</code> {btc_usd}\n"
            f"• 🚗 半小时内：<code>{fmt_sat(g.btc_half_hour)}</code>\n"
            f"• 🐢 1 小时内：<code>{fmt_sat(g.btc_hour)}</code>  (最低 <code>{fmt_sat(g.btc_min)}</code>)\n\n"
            f"🔵 <b>Ethereum 主网</b>\n"
            f"• 当前 Gas：<code>{fmt_gwei(g.eth_gwei)}</code>  (Base: <code>{fmt_gwei(g.eth_base_gwei)}</code>)\n"
            f"• 预估成本：转账 <code>{eth_send}</code>  |  DEX Swap <code>{eth_swap}</code>\n\n"
            f"🟣 <b>主流 L2 &amp; EVM 链</b>\n"
            f"• Base L2：<code>{fmt_gwei(g.base_gwei)}</code>\n"
            f"• Arbitrum：<code>{fmt_gwei(g.arb_gwei)}</code>\n"
            f"• BNB Chain：<code>{fmt_gwei(g.bsc_gwei)}</code>"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 刷新 Gas", callback_data="menu:gas"),
                    InlineKeyboardButton("📈 BTC K线", callback_data="kline_new:crypto:BTC:1d"),
                    InlineKeyboardButton("📈 ETH K线", callback_data="kline_new:crypto:ETH:1d"),
                ],
                [
                    InlineKeyboardButton("📊 实时行情表", callback_data="menu:quotes:0"),
                    InlineKeyboardButton("🔙 主菜单", callback_data="menu:home"),
                ],
            ]
        )
        return text, kb

    async def cmd_gas(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        msg = await update.effective_message.reply_text("⏳ 正在查询链上实时 Gas 费...")
        text, kb = await self.build_gas_view()
        await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    def build_tv_webhook_view(self) -> tuple[str, InlineKeyboardMarkup]:
        url_80 = f"http://{self.settings.public_ip}/tv/{self.settings.webhook_secret}"
        sample_json = (
            '{\n'
            '  "ticker": "{{ticker}}",\n'
            '  "exchange": "{{exchange}}",\n'
            '  "action": "{{strategy.order.action}}",\n'
            '  "price": "{{close}}",\n'
            '  "interval": "{{interval}}",\n'
            '  "message": "策略指标触发"\n'
            '}'
        )
        text = (
            "📡 <b>TradingView Webhook 专属接入</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "<b>1️⃣ 你的专属 Webhook URL（标准 80 端口，TradingView 直接可用）</b>：\n"
            f"<code>{html.escape(url_80)}</code>\n\n"
            "<b>2️⃣ TradingView 警报 Message 推荐模板</b>（也支持直接填纯文本）：\n"
            f"<pre>{html.escape(sample_json)}</pre>\n"
            "<b>3️⃣ 网络说明</b>：\n"
            f"• 本机防火墙已放行 TCP <code>80</code> 与 <code>{self.settings.webhook_port}</code> 并自动将 80 端口转发至机器人（完美兼容 TradingView 仅允许 80/443 端口的限制）。\n"
            "• 请确保 Oracle Cloud 控制台（VCN 安全列表）也已放行入站 <b>TCP 80</b>。\n"
            "• 点击下方「🧪 发送测试信号」可立即实测推送效果！"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🧪 发送本地测试 Webhook 信号", callback_data="act:tv_test")],
                [InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")],
            ]
        )
        return text, kb

    async def cmd_tv(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        text, kb = self.build_tv_webhook_view()
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_add(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        await self._handle_add_symbols(update, context.args or [], forced_type=None)

    async def cmd_addstock(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        await self._handle_add_symbols(update, context.args or [], forced_type="stock")

    async def cmd_addcrypto(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        await self._handle_add_symbols(update, context.args or [], forced_type="crypto")

    async def _handle_add_symbols(
        self, update: Update, raw_tokens: list[str], forced_type: Optional[str]
    ) -> None:
        chat_id = update.effective_chat.id
        tokens: list[str] = []
        for t in raw_tokens:
            for sub in re.split(r"[,，\s]+", t.strip()):
                if sub:
                    tokens.append(sub)

        if not tokens:
            example = "/add BTC ETH AAPL 0700.HK 600519"
            if forced_type == "stock":
                example = "/addstock AAPL NVDA 0700.HK 600519"
            elif forced_type == "crypto":
                example = "/addcrypto BTC ETH SOL DOGE"
            await update.effective_message.reply_text(
                f"请附上要添加的标的代码，例如：\n<code>{example}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        status_msg = await update.effective_message.reply_text("⏳ 正在校验标的并获取实时价格...")
        batch_tokens = tokens[:100]
        results = await asyncio.gather(
            *[self.engine.resolve_and_fetch(sym, asset_type=forced_type, use_cache=False) for sym in batch_tokens]
        )

        lines: list[str] = []
        added_items: list[WatchItem] = []
        for raw, q in zip(batch_tokens, results):
            if not q:
                lines.append(f"❌ <b>{html.escape(raw.upper())}</b>：未找到有效行情，请检查代码")
                continue
            item, is_new = self.db.add_watch_item(
                chat_id=chat_id,
                symbol=q.symbol,
                asset_type=q.asset_type,
                display_name=q.name,
            )
            added_items.append(item)
            tag = "✅ 已添加" if is_new else "ℹ️ 已在自选中"
            lines.append(
                f"{tag} {asset_badge(q.asset_type)} <b>{html.escape(q.symbol)}</b> ({html.escape(q.name)}) — 现价 <code>{html.escape(format_price(q.price, q.currency))}</code> ({change_badge(q.change_pct)})"
            )

        out_text = "\n".join(lines)
        if len(out_text) > 3800:
            out_text = "\n".join(lines[:30]) + f"\n\n… 其余 {len(lines) - 30} 项已同步处理（总计成功 {len(added_items)} 个，发送 /list 查看完整列表）。"

        btn_rows: list[list[InlineKeyboardButton]] = []
        for it in added_items[:3]:
            btn_rows.append(
                [
                    InlineKeyboardButton(f"🔔 为 {it.symbol} 设置预警", callback_data=f"newal:{it.id}"),
                    InlineKeyboardButton(f"⏱️ {it.symbol} 独立频率", callback_data=f"wfreq:{it.id}"),
                ]
            )
        btn_rows.append(
            [
                InlineKeyboardButton("📋 自选管理", callback_data="menu:watchlist"),
                InlineKeyboardButton("🔙 主菜单", callback_data="menu:home"),
            ]
        )
        await status_msg.edit_text(
            out_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(btn_rows),
        )

    async def cmd_del(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        chat_id = update.effective_chat.id
        if not context.args:
            await update.effective_message.reply_text(
                "用法：<code>/del 代码</code>（如 <code>/del BTC</code>），或发送 <code>/list</code> 点击按钮删除。",
                parse_mode=ParseMode.HTML,
            )
            return
        removed = 0
        for sym in context.args:
            removed += self.db.remove_watch_by_symbol(chat_id, sym)
        if removed:
            await update.effective_message.reply_text(f"🗑️ 已从自选移除 {removed} 个标的。")
        else:
            await update.effective_message.reply_text("⚠️ 未在自选列表中找到该标的，可发送 /list 查看。")

    async def cmd_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        text, kb = self.build_watchlist_view(update.effective_chat.id)
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_alerts(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        text, kb = self.build_alerts_view(update.effective_chat.id)
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    async def cmd_delalert(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        if not context.args or not context.args[0].lstrip("#").isdigit():
            await update.effective_message.reply_text(
                "用法：<code>/delalert 编号</code>（如 <code>/delalert 1</code>），或发送 <code>/alerts</code> 点击按钮删除。",
                parse_mode=ParseMode.HTML,
            )
            return
        aid = int(context.args[0].lstrip("#"))
        ok = self.db.remove_alert(update.effective_chat.id, aid)
        await update.effective_message.reply_text(
            f"🗑️ 已删除预警 #{aid}。" if ok else f"⚠️ 未找到预警 #{aid}。"
        )

    async def cmd_alert(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        if not context.args:
            await update.effective_message.reply_text(
                "🔔 <b>设置价格预警用法示例：</b>\n"
                "• <code>/alert BTC &gt;= 100000</code>（高于目标价）\n"
                "• <code>/alert ETH &lt;= 1400</code>（低于目标价）\n"
                "• <code>/alert AAPL 350</code>（自动按现价判断高于或低于）\n"
                "• <code>/alert NVDA +5%</code>（日涨幅达 5%）\n"
                "• <code>/alert TSLA -4% repeat</code>（日跌幅达 4%，循环提醒）",
                parse_mode=ParseMode.HTML,
            )
            return
        await self._create_alert_from_tokens(update, context.args, forced_type=None)

    async def _create_alert_from_tokens(
        self,
        update: Update,
        tokens: list[str],
        forced_type: Optional[str] = None,
    ) -> None:
        chat_id = update.effective_chat.id
        parsed = parse_alert_expression(tokens)
        if not parsed:
            await update.effective_message.reply_text(
                "⚠️ 格式无法识别。示例：\n"
                "<code>/alert BTC &gt;= 100000</code>\n"
                "<code>/alert AAPL &lt;= 320</code>\n"
                "<code>/alert NVDA +5%</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        raw_sym, cond, target_val, repeat_mode = parsed

        # Check if symbol exists in user's watchlist first to preserve explicit asset_type
        asset_type = forced_type
        if not asset_type:
            existing = self.db.find_watch_by_symbol(chat_id, raw_sym)
            if len(existing) == 1:
                asset_type = existing[0].asset_type

        msg = await update.effective_message.reply_text("⏳ 正在校验标的当前价格...")
        quote = await self.engine.resolve_and_fetch(raw_sym, asset_type=asset_type, use_cache=False)
        if not quote:
            await msg.edit_text(f"❌ 未能获取 <b>{html.escape(raw_sym.upper())}</b> 的行情，请确认代码是否正确。", parse_mode=ParseMode.HTML)
            return

        # Auto-infer >= or <= if user omitted operator
        if cond is None:
            cond = ">=" if target_val >= quote.price else "<="

        # Also auto-add to watchlist so user tracks it seamlessly
        self.db.add_watch_item(chat_id, quote.symbol, quote.asset_type, quote.name)

        rule = self.db.add_alert(
            chat_id=chat_id,
            symbol=quote.symbol,
            asset_type=quote.asset_type,
            display_name=quote.name,
            condition=cond,
            target_value=target_val,
            repeat_mode=repeat_mode,
        )
        cond_desc = format_condition_text(rule.condition, rule.target_value, quote.currency)
        mode_desc = "🔁 循环提醒（冷却 15 分钟）" if rule.repeat_mode == "repeat" else "1️⃣ 单次触发后自动停用"

        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "切换为🔁循环" if rule.repeat_mode == "once" else "切换为1️⃣单次",
                        callback_data=f"alrep:{rule.id}",
                    ),
                    InlineKeyboardButton("🔔 所有预警", callback_data="menu:alerts"),
                ],
                [InlineKeyboardButton("🔙 主菜单", callback_data="menu:home")],
            ]
        )
        await msg.edit_text(
            f"✅ <b>预警 #{rule.id} 创建成功！</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"• 标的：{asset_badge(quote.asset_type)} <b>{html.escape(quote.symbol)}</b> ({html.escape(quote.name)})\n"
            f"• 当前价：<code>{html.escape(format_price(quote.price, quote.currency))}</code> ({change_badge(quote.change_pct)})\n"
            f"• 触发条件：<b>{html.escape(cond_desc)}</b>\n"
            f"• 模式：{mode_desc}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )

    async def cmd_freq(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        chat_id = update.effective_chat.id
        args = context.args or []
        if not args:
            text, kb = self.build_freq_view(chat_id)
            await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        # Case 1: /freq <duration> -> global report interval
        if len(args) == 1:
            sec = parse_duration(args[0])
            if sec is None:
                await update.effective_message.reply_text(
                    "⚠️ 时间格式无效。示例：<code>/freq 5m</code>、<code>/freq 30s</code>、<code>/freq 1h</code>、<code>/freq off</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            if 0 < sec < 15:
                sec = 15
            cs = self.db.set_report_interval(chat_id, sec)
            await update.effective_message.reply_text(
                f"✅ 全局定时行情播报频率已设为：<b>{format_duration(cs.report_interval_sec)}</b>",
                parse_mode=ParseMode.HTML,
            )
            return

        # Case 2: /freq <SYMBOL> <duration> -> per-ticker custom push interval
        sym_raw, dur_raw = args[0], args[1]
        sec = parse_duration(dur_raw)
        if sec is None:
            await update.effective_message.reply_text(
                "⚠️ 时间格式无效。示例：<code>/freq BTC 1m</code> 或 <code>/freq BTC off</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        if 0 < sec < 15:
            sec = 15

        matches = self.db.find_watch_by_symbol(chat_id, sym_raw)
        if not matches:
            quote = await self.engine.resolve_and_fetch(sym_raw, use_cache=False)
            if not quote:
                await update.effective_message.reply_text(f"❌ 未找到标的 <b>{html.escape(sym_raw.upper())}</b>。", parse_mode=ParseMode.HTML)
                return
            item, _ = self.db.add_watch_item(chat_id, quote.symbol, quote.asset_type, quote.name, custom_interval_sec=sec)
        else:
            item = self.db.set_watch_custom_interval(chat_id, matches[0].id, sec)

        await update.effective_message.reply_text(
            f"✅ <b>{html.escape(item.symbol)}</b> 的独立定时播报频率已设为：<b>{format_duration(sec)}</b>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_checkfreq(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        chat_id = update.effective_chat.id
        if not context.args:
            cs = self.db.get_chat_settings(chat_id)
            await update.effective_message.reply_text(
                f"⚡ 当前后台预警检测频率：<b>{format_duration(cs.check_interval_sec)}</b>\n"
                "修改示例：<code>/checkfreq 15s</code> 或 <code>/checkfreq 1m</code>（最低 10 秒）",
                parse_mode=ParseMode.HTML,
            )
            return
        sec = parse_duration(context.args[0])
        if sec is None or sec <= 0:
            await update.effective_message.reply_text("⚠️ 请输入有效时间，例如 <code>/checkfreq 20s</code> 或 <code>/checkfreq 1m</code>。", parse_mode=ParseMode.HTML)
            return
        sec = max(10, sec)
        cs = self.db.set_check_interval(chat_id, sec)
        await update.effective_message.reply_text(
            f"⚡ 后台预警检测频率已更新为：<b>{format_duration(cs.check_interval_sec)}</b>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        self.db.set_paused(update.effective_chat.id, True)
        await update.effective_message.reply_text("⏸️ 已暂停所有定时播报与价格预警检测。发送 /resume 可随时恢复。")

    async def cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        self.db.set_paused(update.effective_chat.id, False)
        await update.effective_message.reply_text("▶️ 已恢复监控与价格预警！")

    # === Callback Query (Inline Buttons) Handler ===

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        query = update.callback_query
        await query.answer()
        chat_id = update.effective_chat.id
        data = query.data or ""

        if data == "menu:home":
            context.user_data.clear()
            text, kb = self.build_main_menu_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data == "menu:help":
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 返回主菜单", callback_data="menu:home")]])
            await query.edit_message_text(self._help_text(), parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data == "menu:quotes" or data.startswith("menu:quotes:"):
            parts = data.split(":")
            page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
            text, kb = await self.build_quotes_message(chat_id, page=page, force_refresh=False)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data.startswith("menu:quotes_refresh:"):
            parts = data.split(":")
            page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
            text, kb = await self.build_quotes_message(chat_id, page=page, force_refresh=True)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data.startswith("qsrt:"):
            mode = data.split(":", 1)[1]
            if mode in SORT_LABELS:
                self.db.set_quote_sort(chat_id, mode)
            text, kb = await self.build_quotes_message(chat_id, page=0, force_refresh=False)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data.startswith("qflt:"):
            flt = data.split(":", 1)[1]
            if flt in FILTER_LABELS:
                self.db.set_quote_filter(chat_id, flt)
            text, kb = await self.build_quotes_message(chat_id, page=0, force_refresh=False)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data.startswith("qview:"):
            parts = data.split(":")
            vmode = parts[1]
            page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
            if vmode in ("compact", "card"):
                self.db.set_quote_view(chat_id, vmode)
            text, kb = await self.build_quotes_message(chat_id, page=0, force_refresh=False)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data == "menu:quotes_new":
            text, kb = await self.build_quotes_message(chat_id, page=0, force_refresh=False)
            await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data.startswith("kline:") or data.startswith("kline_new:"):
            is_new = data.startswith("kline_new:")
            _, atype, sym, interval = data.split(":", 3)
            payload = await self.build_kline_payload(chat_id, sym, asset_type=atype, interval=interval)
            if not payload:
                await query.message.reply_text(f"⚠️ 暂无法生成 {sym} 的 K 线图。")
                return
            png_bytes, caption, kb = payload
            if is_new or not query.message.photo:
                await query.message.reply_photo(
                    photo=io.BytesIO(png_bytes),
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            else:
                try:
                    await query.edit_message_media(
                        media=InputMediaPhoto(
                            media=io.BytesIO(png_bytes),
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                        ),
                        reply_markup=kb,
                    )
                except TelegramError:
                    pass
            return

        if data == "menu:gas":
            text, kb = await self.build_gas_view()
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data == "menu:tv":
            text, kb = self.build_tv_webhook_view()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data == "act:tv_test":
            url = f"http://127.0.0.1:{self.settings.webhook_port}/tv/{self.settings.webhook_secret}"
            async with httpx.AsyncClient(timeout=5.0) as c:
                await c.post(
                    url,
                    json={
                        "ticker": "NVDA",
                        "exchange": "NASDAQ",
                        "action": "BUY",
                        "price": "127.53",
                        "interval": "15m",
                        "message": "EMA20 上穿 EMA60 + RSI 放量突破（本地测试信号）",
                    },
                )
            return

        if data.startswith("qone:"):
            _, atype, sym = data.split(":", 2)
            q = await self.engine.get_quote(sym, atype, use_cache=False)
            if q:
                await query.message.reply_text(
                    format_quote_line(q),
                    parse_mode=ParseMode.HTML,
                )
            else:
                await query.message.reply_text(f"⚠️ 暂无法获取 {sym} 最新价格。")
            return

        if data == "menu:watchlist" or data.startswith("menu:watchlist:"):
            context.user_data.clear()
            parts = data.split(":")
            page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
            text, kb = self.build_watchlist_view(chat_id, page=page)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data == "menu:alerts":
            context.user_data.clear()
            text, kb = self.build_alerts_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data == "menu:freq":
            context.user_data.clear()
            text, kb = self.build_freq_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data in ("act:pause", "act:resume"):
            self.db.set_paused(chat_id, data == "act:pause")
            text, kb = self.build_main_menu_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data.startswith("setchk:"):
            sec = int(data.split(":", 1)[1])
            self.db.set_check_interval(chat_id, sec)
            text, kb = self.build_freq_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data.startswith("setrep:"):
            sec = int(data.split(":", 1)[1])
            self.db.set_report_interval(chat_id, sec)
            text, kb = self.build_freq_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data.startswith("wdel:"):
            parts = data.split(":")
            item_id = int(parts[1])
            page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
            self.db.remove_watch_item(chat_id, item_id)
            text, kb = self.build_watchlist_view(chat_id, page=page)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data.startswith("wfreq:"):
            item_id = int(data.split(":", 1)[1])
            item = self.db.get_watch_item(chat_id, item_id)
            if not item:
                return
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("关闭独立播报", callback_data=f"setwfreq:{item.id}:0"),
                        InlineKeyboardButton("30秒", callback_data=f"setwfreq:{item.id}:30"),
                        InlineKeyboardButton("1分钟", callback_data=f"setwfreq:{item.id}:60"),
                    ],
                    [
                        InlineKeyboardButton("5分钟", callback_data=f"setwfreq:{item.id}:300"),
                        InlineKeyboardButton("15分钟", callback_data=f"setwfreq:{item.id}:900"),
                        InlineKeyboardButton("1小时", callback_data=f"setwfreq:{item.id}:3600"),
                    ],
                    [InlineKeyboardButton("🔙 返回自选列表", callback_data="menu:watchlist")],
                ]
            )
            await query.edit_message_text(
                f"⏱️ 设置 <b>{html.escape(item.symbol)}</b> 的独立定时播报频率\n"
                f"当前：<b>{format_duration(item.custom_interval_sec)}</b>\n\n"
                f"<i>也可直接发指令自定义任意时长：<code>/freq {html.escape(item.symbol)} 2m</code></i>",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        if data.startswith("setwfreq:"):
            _, id_s, sec_s = data.split(":")
            self.db.set_watch_custom_interval(chat_id, int(id_s), int(sec_s))
            text, kb = self.build_watchlist_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data == "menu:new_alert" or data.startswith("menu:new_alert:"):
            parts = data.split(":")
            page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
            text, kb = self.build_new_alert_view(chat_id, page=page)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data.startswith("newal:"):
            item_id = int(data.split(":", 1)[1])
            item = self.db.get_watch_item(chat_id, item_id)
            if not item:
                return
            q = await self.engine.get_quote(item.symbol, item.asset_type, use_cache=True)
            cur_str = f"<code>{html.escape(format_price(q.price, q.currency))}</code> ({change_badge(q.change_pct)})" if q else "获取中"
            context.user_data["awaiting"] = {
                "mode": "alert_for_item",
                "symbol": item.symbol,
                "asset_type": item.asset_type,
            }
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ 取消", callback_data="menu:home")]])
            await query.edit_message_text(
                f"🔔 为 {asset_badge(item.asset_type)} <b>{html.escape(item.symbol)}</b> ({html.escape(item.display_name)}) 设置预警\n"
                f"当前价格：{cur_str}\n\n"
                "请直接回复<b>目标价格</b>或<b>涨跌幅</b>，例如：\n"
                "• <code>105000</code>（自动按现价判断突破或跌破）\n"
                "• <code>&gt;= 105000</code> 或 <code>&lt;= 90000</code>\n"
                "• <code>+5%</code>（日内涨幅达 5%）或 <code>-4%</code>（日内跌幅达 4%）\n"
                "• 末尾加 <code>repeat</code> 可开启循环提醒（如 <code>&gt;= 105000 repeat</code>）",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        if data.startswith("altog:"):
            aid = int(data.split(":", 1)[1])
            self.db.toggle_alert_enabled(chat_id, aid)
            text, kb = self.build_alerts_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data.startswith("alrearm:"):
            aid = int(data.split(":", 1)[1])
            alert = self.db.get_alert(chat_id, aid)
            if alert and not alert.enabled:
                self.db.toggle_alert_enabled(chat_id, aid)
            await query.message.reply_text(f"✅ 已重新开启预警 #{aid}！")
            return

        if data.startswith("alrep:"):
            aid = int(data.split(":", 1)[1])
            self.db.toggle_alert_repeat(chat_id, aid)
            text, kb = self.build_alerts_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data.startswith("aldel:"):
            aid = int(data.split(":", 1)[1])
            self.db.remove_alert(chat_id, aid)
            text, kb = self.build_alerts_view(chat_id)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            except TelegramError:
                pass
            return

        if data == "alclear":
            self.db.clear_triggered_alerts(chat_id)
            text, kb = self.build_alerts_view(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if data == "prompt:add_stock":
            context.user_data["awaiting"] = {"mode": "add_stock"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ 取消", callback_data="menu:home")]])
            await query.edit_message_text(
                "📈 <b>添加股票 / ETF / 指数</b>\n\n"
                "请直接发送股票代码（支持空格分隔一次添加多个）：\n"
                "• 美股：<code>AAPL NVDA TSLA SPY</code>\n"
                "• 港股：<code>0700.HK 9988.HK</code>（或直接发 <code>0700</code>）\n"
                "• A股：<code>600519 000001 300750</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        if data == "prompt:add_crypto":
            context.user_data["awaiting"] = {"mode": "add_crypto"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ 取消", callback_data="menu:home")]])
            await query.edit_message_text(
                "🪙 <b>添加加密货币</b>\n\n"
                "请直接发送代币符号（支持空格分隔一次添加多个）：\n"
                "例如：<code>BTC ETH SOL BNB DOGE PEPE SUI</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        if data == "prompt:free_alert":
            context.user_data["awaiting"] = {"mode": "free_alert"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ 取消", callback_data="menu:home")]])
            await query.edit_message_text(
                "🔔 <b>输入预警规则</b>\n\n"
                "请直接发送 <code>代码 条件 目标值</code>，例如：\n"
                "• <code>BTC &gt;= 100000</code>\n"
                "• <code>AAPL &lt;= 320</code>\n"
                "• <code>600519 1600</code>\n"
                "• <code>NVDA +5%</code> 或 <code>SOL -6% repeat</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        if data == "prompt:custom_rep":
            context.user_data["awaiting"] = {"mode": "custom_rep"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ 取消", callback_data="menu:freq")]])
            await query.edit_message_text(
                "⏱️ <b>输入自定义定时播报间隔</b>\n\n"
                "请直接发送时间间隔，例如：\n"
                "• <code>45s</code> / <code>2m</code> / <code>10m</code> / <code>2h</code>\n"
                "• 发送 <code>off</code> 或 <code>关闭</code> 停止定时播报",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

    # === Plain Text Message Handler (Interactive Prompts) ===

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self.check_access(update):
            return
        awaiting = context.user_data.get("awaiting")
        if not awaiting:
            return

        raw = (update.effective_message.text or "").strip()
        if not raw:
            return

        mode = awaiting.get("mode")
        context.user_data.pop("awaiting", None)

        if mode == "add_stock":
            await self._handle_add_symbols(update, [raw], forced_type="stock")
            return

        if mode == "add_crypto":
            await self._handle_add_symbols(update, [raw], forced_type="crypto")
            return

        if mode == "free_alert":
            await self._create_alert_from_tokens(update, raw.split(), forced_type=None)
            return

        if mode == "alert_for_item":
            sym = awaiting["symbol"]
            atype = awaiting["asset_type"]
            await self._create_alert_from_tokens(update, [sym] + raw.split(), forced_type=atype)
            return

        if mode == "custom_rep":
            sec = parse_duration(raw)
            if sec is None:
                await update.effective_message.reply_text(
                    "⚠️ 未能识别该时长格式，请使用如 <code>2m</code>、<code>45s</code>、<code>2h</code> 或 <code>off</code>。",
                    parse_mode=ParseMode.HTML,
                )
                return
            if 0 < sec < 15:
                sec = 15
            cs = self.db.set_report_interval(update.effective_chat.id, sec)
            text, kb = self.build_freq_view(update.effective_chat.id)
            await update.effective_message.reply_text(
                f"✅ 已更新全局定时播报频率为 <b>{format_duration(cs.report_interval_sec)}</b>\n\n{text}",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

    # === Background Monitoring & Scheduled Push Loop ===

    async def scheduler_loop(self, app: Application) -> None:
        logger.info("Background monitor scheduler started.")
        while not self._stop_event.is_set():
            try:
                await self._run_tick(app)
            except Exception as exc:
                logger.exception("Error in scheduler tick: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass
        logger.info("Background monitor scheduler stopped.")

    async def _run_tick(self, app: Application) -> None:
        now = time.time()
        active_chats = self.db.list_active_chats()
        if not active_chats:
            return

        # Collect what needs fetching across all due chats
        needed_pairs: list[tuple[str, str]] = []
        chat_tasks: list[tuple[int, bool, bool, list[WatchItem], list[AlertRule]]] = []

        for cs in active_chats:
            if not self.is_allowed(cs.chat_id):
                continue

            watchlist = self.db.list_watchlist(cs.chat_id)
            alerts = self.db.list_alerts(cs.chat_id, only_enabled=True)

            due_check = bool(alerts) and (now - cs.last_check_at >= cs.check_interval_sec)
            due_report = (
                cs.report_interval_sec > 0
                and bool(watchlist)
                and (now - cs.last_report_at >= cs.report_interval_sec)
            )
            due_custom_items = [
                it
                for it in watchlist
                if it.custom_interval_sec > 0 and (now - it.last_pushed_at >= it.custom_interval_sec)
            ]

            if not (due_check or due_report or due_custom_items):
                continue

            if due_check:
                for a in alerts:
                    needed_pairs.append((a.asset_type, a.symbol))
            if due_report:
                for it in watchlist:
                    needed_pairs.append((it.asset_type, it.symbol))
            for it in due_custom_items:
                needed_pairs.append((it.asset_type, it.symbol))

            chat_tasks.append((cs.chat_id, due_check, due_report, due_custom_items, alerts))

        if not chat_tasks:
            return

        quotes_map = await self.engine.fetch_batch(needed_pairs)
        now = time.time()

        for chat_id, due_check, due_report, due_custom_items, alerts in chat_tasks:
            try:
                # 1. Evaluate price alerts
                if due_check:
                    self.db.touch_chat_check(chat_id, now)
                    for alert in alerts:
                        q = quotes_map.get((alert.asset_type, alert.symbol))
                        if not q:
                            continue
                        if alert.repeat_mode == "repeat" and alert.last_triggered_at > 0:
                            if now - alert.last_triggered_at < alert.cooldown_sec:
                                continue
                        if evaluate_alert(alert, q):
                            self.db.mark_alert_triggered(alert, now)
                            await self._send_alert_notification(app, chat_id, alert, q)

                # 2. Global scheduled report (multi-chunk safe for 70+ items)
                if due_report:
                    self.db.touch_chat_report(chat_id, now)
                    for it in due_custom_items:
                        self.db.touch_watch_pushed(it.id, now)
                    chunks = await self.build_scheduled_report_chunks(chat_id, quotes_map)
                    nav_kb = InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton("📊 分页行情面板", callback_data="menu:quotes:0"),
                                InlineKeyboardButton("🔙 主菜单", callback_data="menu:home"),
                            ]
                        ]
                    )
                    for idx, chunk_text in enumerate(chunks):
                        await app.bot.send_message(
                            chat_id=chat_id,
                            text=chunk_text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=nav_kb if idx == len(chunks) - 1 else None,
                        )
                elif due_custom_items:
                    # 3. Per-ticker independent scheduled push
                    lines = [
                        f"⏱️ <b>单标的定时播报</b>  <i>({datetime.now(timezone.utc).strftime('%H:%M:%S UTC')})</i>\n━━━━━━━━━━━━━━━━━━"
                    ]
                    sent_any = False
                    for it in due_custom_items:
                        self.db.touch_watch_pushed(it.id, now)
                        q = quotes_map.get((it.asset_type, it.symbol))
                        if q:
                            lines.append(format_quote_line(q, it.custom_interval_sec))
                            sent_any = True
                    if sent_any:
                        await app.bot.send_message(
                            chat_id=chat_id,
                            text="\n".join(lines),
                            parse_mode=ParseMode.HTML,
                        )
            except Forbidden:
                logger.warning("Bot blocked by chat_id=%s, pausing chat.", chat_id)
                self.db.set_paused(chat_id, True)
            except Exception as exc:
                logger.warning("Failed processing notifications for chat %s: %s", chat_id, exc)

    async def _send_alert_notification(
        self, app: Application, chat_id: int, alert: AlertRule, q: Quote
    ) -> None:
        cond_str = format_condition_text(alert.condition, alert.target_value, q.currency)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        footer = (
            "ℹ️ <i>单次预警已自动停用，点击下方按钮可一键重新开启。</i>"
            if alert.repeat_mode == "once"
            else f"🔁 <i>循环预警生效中（冷却时间 {format_duration(alert.cooldown_sec)}）。</i>"
        )
        text = (
            f"🚨 <b>价格预警触发！</b>  (#{alert.id})\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"• 标的：{asset_badge(q.asset_type)} <b>{html.escape(q.symbol)}</b> ({html.escape(q.name)})\n"
            f"• 触发条件：<b>{html.escape(cond_str)}</b>\n"
            f"• 当前最新价：<code>{html.escape(format_price(q.price, q.currency))}</code>\n"
            f"• 日内/24h涨跌：{change_badge(q.change_pct)}\n"
            f"• 数据源：{html.escape(q.source)} · {now_str}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"{footer}"
        )
        btns: list[InlineKeyboardButton] = []
        if alert.repeat_mode == "once":
            btns.append(InlineKeyboardButton("🔄 重新开启", callback_data=f"alrearm:{alert.id}"))
        btns.append(InlineKeyboardButton("📈 看K线", callback_data=f"kline_new:{q.asset_type}:{q.symbol}:1d"))
        btns.append(InlineKeyboardButton("📊 刷新现价", callback_data=f"qone:{q.asset_type}:{q.symbol}"))
        btns.append(InlineKeyboardButton("🗑️ 删除", callback_data=f"aldel:{alert.id}"))

        await app.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([btns]),
        )

    # === Embedded TradingView HTTP Webhook Receiver ===

    async def _handle_webhook_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not req_line:
                return
            parts = req_line.decode("utf-8", errors="ignore").strip().split(" ")
            if len(parts) < 2:
                return
            method, path = parts[0].upper(), parts[1]

            content_len = 0
            while True:
                hline = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                hs = hline.decode("utf-8", errors="ignore")
                if hs.lower().startswith("content-length:"):
                    try:
                        content_len = min(65536, int(hs.split(":", 1)[1].strip()))
                    except ValueError:
                        content_len = 0

            body_bytes = b""
            if content_len > 0:
                body_bytes = await asyncio.wait_for(reader.readexactly(content_len), timeout=5.0)

            if method == "GET" and path.startswith("/health"):
                await self._write_http(writer, 200, '{"ok":true}')
                return

            if method != "POST":
                await self._write_http(writer, 405, '{"error":"method_not_allowed"}')
                return

            # Validate secret from URL path /tv/<secret> or /webhook/<secret> or JSON body
            clean_path = path.split("?", 1)[0].rstrip("/")
            path_segs = [s for s in clean_path.split("/") if s]
            provided_secret = ""
            if len(path_segs) >= 2 and path_segs[0] in ("tv", "webhook"):
                provided_secret = path_segs[1]

            raw_text = body_bytes.decode("utf-8", errors="replace").strip()
            payload_dict: Optional[dict] = None
            if raw_text.startswith("{"):
                try:
                    parsed = json.loads(raw_text)
                    if isinstance(parsed, dict):
                        payload_dict = parsed
                        if not provided_secret and parsed.get("secret"):
                            provided_secret = str(parsed.get("secret"))
                except Exception:
                    payload_dict = None

            if not provided_secret or not hmac.compare_digest(
                provided_secret, self.settings.webhook_secret
            ):
                await self._write_http(writer, 403, '{"error":"forbidden"}')
                return

            await self._write_http(writer, 200, '{"ok":true}')
            asyncio.create_task(self._dispatch_tv_signal(payload_dict, raw_text))
        except Exception as exc:
            logger.debug("Webhook connection error: %s", exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _write_http(writer: asyncio.StreamWriter, status: int, body: str) -> None:
        reason = {200: "OK", 403: "Forbidden", 405: "Method Not Allowed"}.get(status, "OK")
        b = body.encode("utf-8")
        hdr = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(b)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(hdr + b)
        await writer.drain()

    async def _dispatch_tv_signal(
        self, payload: Optional[dict], raw_text: str
    ) -> None:
        if not self._app_ref:
            return
        targets = [cid for cid in self.db.list_all_chat_ids() if self.is_allowed(cid)]
        if not targets and self.settings.allowed_chat_ids:
            targets = list(self.settings.allowed_chat_ids)
        if not targets:
            return

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        kb_rows: list[list[InlineKeyboardButton]] = []

        if payload:
            ticker = str(payload.get("ticker") or payload.get("symbol") or "").strip().upper()
            exchange = str(payload.get("exchange") or "").strip().upper()
            action = str(payload.get("action") or payload.get("side") or "").strip().upper()
            price = str(payload.get("price") or payload.get("close") or "").strip()
            interval = str(payload.get("interval") or payload.get("timeframe") or "").strip()
            msg_txt = str(payload.get("message") or payload.get("msg") or payload.get("comment") or "").strip()

            act_badge = "🔔 指标触发"
            if action in ("BUY", "LONG", "做多", "买入"):
                act_badge = "🟢 BUY / 做多信号"
            elif action in ("SELL", "SHORT", "做空", "卖出"):
                act_badge = "🔴 SELL / 做空信号"
            elif action:
                act_badge = f"⚡ {html.escape(action)}"

            ex_part = f" ({html.escape(exchange)})" if exchange else ""
            tf_part = f" · 周期 <code>{html.escape(interval)}</code>" if interval else ""
            lines = [
                f"📡 <b>TradingView 信号告警</b>",
                "━━━━━━━━━━━━━━━━━━",
                f"• 动作：<b>{act_badge}</b>",
            ]
            if ticker:
                lines.append(f"• 标的：<b>{html.escape(ticker)}</b>{ex_part}{tf_part}")
            if price:
                lines.append(f"• 触发价：<code>{html.escape(price)}</code>")
            if msg_txt:
                lines.append(f"• 详情：{html.escape(msg_txt)}")
            lines.append(f"• 时间：{now_str}")
            text = "\n".join(lines)

            if ticker:
                # Strip TradingView suffix like BTCUSDT.P -> BTCUSDT
                clean_sym = re.sub(r"\.P$", "", ticker)
                q = await self.engine.resolve_and_fetch(clean_sym, use_cache=True)
                if q:
                    kb_rows.append(
                        [
                            InlineKeyboardButton(
                                f"📈 {q.symbol} 日K线",
                                callback_data=f"kline_new:{q.asset_type}:{q.symbol}:1d",
                            ),
                            InlineKeyboardButton(
                                f"⚡ 15分K线",
                                callback_data=f"kline_new:{q.asset_type}:{q.symbol}:15m",
                            ),
                        ]
                    )
        else:
            text = (
                f"📡 <b>TradingView 信号告警</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"{html.escape(raw_text[:1500])}\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"<i>{now_str}</i>"
            )

        markup = InlineKeyboardMarkup(kb_rows) if kb_rows else None
        for cid in targets:
            try:
                await self._app_ref.bot.send_message(
                    chat_id=cid,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            except Exception as exc:
                logger.warning("Failed sending TV webhook alert to %s: %s", cid, exc)

    # === Lifecycle Hooks ===

    async def post_init(self, app: Application) -> None:
        self._app_ref = app
        await app.bot.set_my_commands(
            [
                BotCommand("menu", "打开交互式监控主菜单"),
                BotCommand("p", "查看实时行情表 (紧凑单行 / 排序筛选)"),
                BotCommand("k", "生成单标的高清K线图 (如 /k BTC, /k NVDA)"),
                BotCommand("gas", "查看 BTC/ETH/L2 实时链上 Gas 费"),
                BotCommand("tv", "查看 TradingView Webhook 接入地址"),
                BotCommand("sort", "切换实时行情排序方式"),
                BotCommand("add", "添加股票或加密货币 (如 /add BTC AAPL)"),
                BotCommand("alert", "设置价格或涨跌幅预警"),
                BotCommand("alerts", "查看与管理所有预警"),
                BotCommand("list", "管理自选标的列表"),
                BotCommand("freq", "设置全局或单标的播报频率"),
                BotCommand("checkfreq", "设置后台预警检测频率"),
                BotCommand("help", "查看详细指令帮助"),
            ]
        )
        self._stop_event.clear()
        self._bg_task = asyncio.create_task(self.scheduler_loop(app))
        try:
            self._webhook_server = await asyncio.start_server(
                self._handle_webhook_conn,
                host=self.settings.webhook_host,
                port=self.settings.webhook_port,
            )
            logger.info(
                "TradingView Webhook listening on %s:%s",
                self.settings.webhook_host,
                self.settings.webhook_port,
            )
        except Exception as exc:
            logger.error("Failed starting webhook server: %s", exc)

    async def post_shutdown(self, app: Application) -> None:
        self._stop_event.set()
        if self._webhook_server:
            self._webhook_server.close()
            await self._webhook_server.wait_closed()
        if self._bg_task:
            await self._bg_task
        await self.engine.close()
        self.db.close()


def build_application(bot: MonitorBot) -> Application:
    builder = (
        Application.builder()
        .token(bot.settings.bot_token)
        .post_init(bot.post_init)
        .post_shutdown(bot.post_shutdown)
    )
    if bot.settings.http_proxy:
        builder = builder.proxy(bot.settings.http_proxy).get_updates_proxy(bot.settings.http_proxy)

    app = builder.build()

    app.add_handler(CommandHandler(["start", "menu"], bot.cmd_start))
    app.add_handler(CommandHandler("help", bot.cmd_help))
    app.add_handler(CommandHandler(["p", "price", "quotes"], bot.cmd_price))
    app.add_handler(CommandHandler(["k", "kline", "chart"], bot.cmd_kline))
    app.add_handler(CommandHandler("gas", bot.cmd_gas))
    app.add_handler(CommandHandler(["tv", "webhook"], bot.cmd_tv))
    app.add_handler(CommandHandler("sort", bot.cmd_sort))
    app.add_handler(CommandHandler("add", bot.cmd_add))
    app.add_handler(CommandHandler("addstock", bot.cmd_addstock))
    app.add_handler(CommandHandler("addcrypto", bot.cmd_addcrypto))
    app.add_handler(CommandHandler(["del", "rm", "remove"], bot.cmd_del))
    app.add_handler(CommandHandler(["list", "watchlist"], bot.cmd_list))
    app.add_handler(CommandHandler("alert", bot.cmd_alert))
    app.add_handler(CommandHandler("alerts", bot.cmd_alerts))
    app.add_handler(CommandHandler("delalert", bot.cmd_delalert))
    app.add_handler(CommandHandler("freq", bot.cmd_freq))
    app.add_handler(CommandHandler("checkfreq", bot.cmd_checkfreq))
    app.add_handler(CommandHandler("pause", bot.cmd_pause))
    app.add_handler(CommandHandler("resume", bot.cmd_resume))
    app.add_handler(CallbackQueryHandler(bot.on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.on_text))
    return app


def main() -> None:
    settings = load_settings()
    if not settings.bot_token or settings.bot_token.startswith("YOUR_"):
        logger.error(
            "TELEGRAM_BOT_TOKEN 未配置！请先运行 ./setup_token.sh <你的BotToken> 或编辑 .env 文件。"
        )
        sys.exit(2)

    monitor_bot = MonitorBot(settings)
    app = build_application(monitor_bot)
    logger.info("Starting Telegram Stock & Crypto Monitor Bot...")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
