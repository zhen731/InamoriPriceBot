from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def parse_duration(raw: str) -> Optional[int]:
    """
    Parse human duration strings into seconds:
      '0', 'off', 'close', '关闭', '停' -> 0
      '30s', '30sec', '30秒' -> 30
      '5m', '5min', '5分', '5分钟' -> 300
      '1h', '1hr', '1小时', '1时' -> 3600
      '60' -> 60 (seconds)
    Returns None if unparseable.
    """
    s = raw.strip().lower()
    if s in ("0", "off", "none", "disable", "stop", "关闭", "关", "停", "停止"):
        return 0
    m = re.match(
        r"^(\d+(?:\.\d+)?)\s*(s|sec|secs|秒|m|min|mins|分|分钟|h|hr|hrs|小时|时|d|day|days|天)?$",
        s,
    )
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "s"
    if unit in ("s", "sec", "secs", "秒"):
        sec = int(round(val))
    elif unit in ("m", "min", "mins", "分", "分钟"):
        sec = int(round(val * 60))
    elif unit in ("h", "hr", "hrs", "小时", "时"):
        sec = int(round(val * 3600))
    elif unit in ("d", "day", "days", "天"):
        sec = int(round(val * 86400))
    else:
        return None
    return max(0, sec)


def format_duration(sec: int) -> str:
    if sec <= 0:
        return "已关闭"
    if sec % 86400 == 0:
        return f"{sec // 86400}天"
    if sec % 3600 == 0:
        return f"{sec // 3600}小时"
    if sec % 60 == 0:
        return f"{sec // 60}分钟"
    if sec > 60:
        mins, rem = divmod(sec, 60)
        return f"{mins}分{rem}秒"
    return f"{sec}秒"


@dataclass
class ChatSettings:
    chat_id: int
    check_interval_sec: int
    report_interval_sec: int
    last_check_at: float
    last_report_at: float
    paused: bool
    quote_sort: str = "default"
    quote_filter: str = "all"
    quote_view: str = "compact"


@dataclass
class WatchItem:
    id: int
    chat_id: int
    symbol: str
    asset_type: str
    display_name: str
    custom_interval_sec: int
    last_pushed_at: float
    created_at: float


@dataclass
class AlertRule:
    id: int
    chat_id: int
    symbol: str
    asset_type: str
    display_name: str
    condition: str  # ">=", "<=", "pct_up", "pct_down"
    target_value: float
    repeat_mode: str  # "once" or "repeat"
    cooldown_sec: int
    last_triggered_at: float
    enabled: bool
    note: str
    created_at: float


class Database:
    def __init__(
        self,
        db_path: Path,
        default_check_interval: int = 30,
        default_report_interval: int = 0,
    ) -> None:
        self.db_path = db_path
        self.default_check_interval = default_check_interval
        self.default_report_interval = default_report_interval
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id INTEGER PRIMARY KEY,
                check_interval_sec INTEGER NOT NULL DEFAULT 30,
                report_interval_sec INTEGER NOT NULL DEFAULT 0,
                last_check_at REAL NOT NULL DEFAULT 0,
                last_report_at REAL NOT NULL DEFAULT 0,
                paused INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                asset_type TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                custom_interval_sec INTEGER NOT NULL DEFAULT 0,
                last_pushed_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                UNIQUE(chat_id, symbol, asset_type)
            );

            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                asset_type TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                condition TEXT NOT NULL,
                target_value REAL NOT NULL,
                repeat_mode TEXT NOT NULL DEFAULT 'once',
                cooldown_sec INTEGER NOT NULL DEFAULT 900,
                last_triggered_at REAL NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                note TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_watchlist_chat ON watchlist(chat_id);
            CREATE INDEX IF NOT EXISTS idx_alerts_chat_enabled ON alerts(chat_id, enabled);
            """
        )
        cols = {
            r["name"]
            for r in cur.execute("PRAGMA table_info(chat_settings)").fetchall()
        }
        if "quote_sort" not in cols:
            cur.execute(
                "ALTER TABLE chat_settings ADD COLUMN quote_sort TEXT NOT NULL DEFAULT 'default'"
            )
        if "quote_filter" not in cols:
            cur.execute(
                "ALTER TABLE chat_settings ADD COLUMN quote_filter TEXT NOT NULL DEFAULT 'all'"
            )
        if "quote_view" not in cols:
            cur.execute(
                "ALTER TABLE chat_settings ADD COLUMN quote_view TEXT NOT NULL DEFAULT 'compact'"
            )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # === Chat Settings ===
    def get_chat_settings(self, chat_id: int) -> ChatSettings:
        row = self._conn.execute(
            "SELECT * FROM chat_settings WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        if not row:
            now = time.time()
            self._conn.execute(
                """
                INSERT INTO chat_settings
                (chat_id, check_interval_sec, report_interval_sec, last_check_at, last_report_at, paused)
                VALUES (?, ?, ?, 0, ?, 0)
                """,
                (
                    chat_id,
                    self.default_check_interval,
                    self.default_report_interval,
                    now,
                ),
            )
            self._conn.commit()
            return ChatSettings(
                chat_id=chat_id,
                check_interval_sec=self.default_check_interval,
                report_interval_sec=self.default_report_interval,
                last_check_at=0.0,
                last_report_at=now,
                paused=False,
            )
        return self._row_to_settings(row)

    def list_active_chats(self) -> list[ChatSettings]:
        rows = self._conn.execute(
            """
            SELECT cs.* FROM chat_settings cs
            WHERE cs.paused = 0
              AND (
                  cs.report_interval_sec > 0
                  OR EXISTS (SELECT 1 FROM watchlist w WHERE w.chat_id = cs.chat_id AND w.custom_interval_sec > 0)
                  OR EXISTS (SELECT 1 FROM alerts a WHERE a.chat_id = cs.chat_id AND a.enabled = 1)
              )
            """
        ).fetchall()
        return [self._row_to_settings(r) for r in rows]

    def set_report_interval(self, chat_id: int, sec: int) -> ChatSettings:
        self.get_chat_settings(chat_id)
        self._conn.execute(
            "UPDATE chat_settings SET report_interval_sec = ?, last_report_at = ? WHERE chat_id = ?",
            (sec, time.time(), chat_id),
        )
        self._conn.commit()
        return self.get_chat_settings(chat_id)

    def set_check_interval(self, chat_id: int, sec: int) -> ChatSettings:
        sec = max(10, sec)
        self.get_chat_settings(chat_id)
        self._conn.execute(
            "UPDATE chat_settings SET check_interval_sec = ? WHERE chat_id = ?",
            (sec, chat_id),
        )
        self._conn.commit()
        return self.get_chat_settings(chat_id)

    def set_paused(self, chat_id: int, paused: bool) -> ChatSettings:
        self.get_chat_settings(chat_id)
        self._conn.execute(
            "UPDATE chat_settings SET paused = ? WHERE chat_id = ?",
            (1 if paused else 0, chat_id),
        )
        self._conn.commit()
        return self.get_chat_settings(chat_id)

    def set_quote_sort(self, chat_id: int, sort_mode: str) -> ChatSettings:
        self.get_chat_settings(chat_id)
        self._conn.execute(
            "UPDATE chat_settings SET quote_sort = ? WHERE chat_id = ?",
            (sort_mode, chat_id),
        )
        self._conn.commit()
        return self.get_chat_settings(chat_id)

    def list_all_chat_ids(self) -> list[int]:
        rows = self._conn.execute(
            "SELECT chat_id FROM chat_settings WHERE paused = 0"
        ).fetchall()
        return [int(r["chat_id"]) for r in rows]

    def set_quote_view(self, chat_id: int, view_mode: str) -> ChatSettings:
        self.get_chat_settings(chat_id)
        self._conn.execute(
            "UPDATE chat_settings SET quote_view = ? WHERE chat_id = ?",
            (view_mode, chat_id),
        )
        self._conn.commit()
        return self.get_chat_settings(chat_id)

    def set_quote_filter(self, chat_id: int, filter_mode: str) -> ChatSettings:
        self.get_chat_settings(chat_id)
        self._conn.execute(
            "UPDATE chat_settings SET quote_filter = ? WHERE chat_id = ?",
            (filter_mode, chat_id),
        )
        self._conn.commit()
        return self.get_chat_settings(chat_id)

    def touch_chat_check(self, chat_id: int, ts: float) -> None:
        self._conn.execute(
            "UPDATE chat_settings SET last_check_at = ? WHERE chat_id = ?",
            (ts, chat_id),
        )
        self._conn.commit()

    def touch_chat_report(self, chat_id: int, ts: float) -> None:
        self._conn.execute(
            "UPDATE chat_settings SET last_report_at = ? WHERE chat_id = ?",
            (ts, chat_id),
        )
        self._conn.commit()

    # === Watchlist ===
    def add_watch_item(
        self,
        chat_id: int,
        symbol: str,
        asset_type: str,
        display_name: str = "",
        custom_interval_sec: int = 0,
    ) -> tuple[WatchItem, bool]:
        """Returns (WatchItem, created_new)."""
        self.get_chat_settings(chat_id)
        sym = symbol.upper()
        existing = self._conn.execute(
            "SELECT * FROM watchlist WHERE chat_id = ? AND symbol = ? AND asset_type = ?",
            (chat_id, sym, asset_type),
        ).fetchone()
        now = time.time()
        if existing:
            if display_name and display_name != existing["display_name"]:
                self._conn.execute(
                    "UPDATE watchlist SET display_name = ? WHERE id = ?",
                    (display_name, existing["id"]),
                )
            if custom_interval_sec > 0:
                self._conn.execute(
                    "UPDATE watchlist SET custom_interval_sec = ?, last_pushed_at = ? WHERE id = ?",
                    (custom_interval_sec, now, existing["id"]),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM watchlist WHERE id = ?", (existing["id"],)
            ).fetchone()
            return self._row_to_watch(row), False

        cur = self._conn.execute(
            """
            INSERT INTO watchlist
            (chat_id, symbol, asset_type, display_name, custom_interval_sec, last_pushed_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, sym, asset_type, display_name or sym, custom_interval_sec, now, now),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM watchlist WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return self._row_to_watch(row), True

    def list_watchlist(self, chat_id: int) -> list[WatchItem]:
        rows = self._conn.execute(
            "SELECT * FROM watchlist WHERE chat_id = ? ORDER BY asset_type ASC, symbol ASC",
            (chat_id,),
        ).fetchall()
        return [self._row_to_watch(r) for r in rows]

    def get_watch_item(self, chat_id: int, item_id: int) -> Optional[WatchItem]:
        row = self._conn.execute(
            "SELECT * FROM watchlist WHERE chat_id = ? AND id = ?",
            (chat_id, item_id),
        ).fetchone()
        return self._row_to_watch(row) if row else None

    def find_watch_by_symbol(self, chat_id: int, symbol: str) -> list[WatchItem]:
        rows = self._conn.execute(
            "SELECT * FROM watchlist WHERE chat_id = ? AND UPPER(symbol) = ?",
            (chat_id, symbol.strip().upper()),
        ).fetchall()
        return [self._row_to_watch(r) for r in rows]

    def set_watch_custom_interval(
        self, chat_id: int, item_id: int, sec: int
    ) -> Optional[WatchItem]:
        self._conn.execute(
            "UPDATE watchlist SET custom_interval_sec = ?, last_pushed_at = ? WHERE chat_id = ? AND id = ?",
            (max(0, sec), time.time(), chat_id, item_id),
        )
        self._conn.commit()
        return self.get_watch_item(chat_id, item_id)

    def touch_watch_pushed(self, item_id: int, ts: float) -> None:
        self._conn.execute(
            "UPDATE watchlist SET last_pushed_at = ? WHERE id = ?",
            (ts, item_id),
        )
        self._conn.commit()

    def remove_watch_item(self, chat_id: int, item_id: int) -> bool:
        cur = self._conn.execute(
            "DELETE FROM watchlist WHERE chat_id = ? AND id = ?",
            (chat_id, item_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def remove_watch_by_symbol(self, chat_id: int, symbol: str) -> int:
        cur = self._conn.execute(
            "DELETE FROM watchlist WHERE chat_id = ? AND UPPER(symbol) = ?",
            (chat_id, symbol.strip().upper()),
        )
        self._conn.commit()
        return cur.rowcount

    # === Alerts ===
    def add_alert(
        self,
        chat_id: int,
        symbol: str,
        asset_type: str,
        display_name: str,
        condition: str,
        target_value: float,
        repeat_mode: str = "once",
        cooldown_sec: int = 900,
        note: str = "",
    ) -> AlertRule:
        self.get_chat_settings(chat_id)
        now = time.time()
        cur = self._conn.execute(
            """
            INSERT INTO alerts
            (chat_id, symbol, asset_type, display_name, condition, target_value,
             repeat_mode, cooldown_sec, last_triggered_at, enabled, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?)
            """,
            (
                chat_id,
                symbol.upper(),
                asset_type,
                display_name or symbol.upper(),
                condition,
                target_value,
                repeat_mode,
                cooldown_sec,
                note,
                now,
            ),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return self._row_to_alert(row)

    def list_alerts(self, chat_id: int, only_enabled: bool = False) -> list[AlertRule]:
        if only_enabled:
            rows = self._conn.execute(
                "SELECT * FROM alerts WHERE chat_id = ? AND enabled = 1 ORDER BY id DESC",
                (chat_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM alerts WHERE chat_id = ? ORDER BY enabled DESC, id DESC",
                (chat_id,),
            ).fetchall()
        return [self._row_to_alert(r) for r in rows]

    def get_alert(self, chat_id: int, alert_id: int) -> Optional[AlertRule]:
        row = self._conn.execute(
            "SELECT * FROM alerts WHERE chat_id = ? AND id = ?",
            (chat_id, alert_id),
        ).fetchone()
        return self._row_to_alert(row) if row else None

    def mark_alert_triggered(self, alert: AlertRule, ts: float) -> None:
        if alert.repeat_mode == "once":
            self._conn.execute(
                "UPDATE alerts SET enabled = 0, last_triggered_at = ? WHERE id = ?",
                (ts, alert.id),
            )
        else:
            self._conn.execute(
                "UPDATE alerts SET last_triggered_at = ? WHERE id = ?",
                (ts, alert.id),
            )
        self._conn.commit()

    def toggle_alert_enabled(self, chat_id: int, alert_id: int) -> Optional[AlertRule]:
        alert = self.get_alert(chat_id, alert_id)
        if not alert:
            return None
        new_state = 0 if alert.enabled else 1
        self._conn.execute(
            "UPDATE alerts SET enabled = ?, last_triggered_at = CASE WHEN ? = 1 THEN 0 ELSE last_triggered_at END WHERE id = ?",
            (new_state, new_state, alert_id),
        )
        self._conn.commit()
        return self.get_alert(chat_id, alert_id)

    def toggle_alert_repeat(self, chat_id: int, alert_id: int) -> Optional[AlertRule]:
        alert = self.get_alert(chat_id, alert_id)
        if not alert:
            return None
        new_mode = "repeat" if alert.repeat_mode == "once" else "once"
        self._conn.execute(
            "UPDATE alerts SET repeat_mode = ? WHERE id = ?",
            (new_mode, alert_id),
        )
        self._conn.commit()
        return self.get_alert(chat_id, alert_id)

    def remove_alert(self, chat_id: int, alert_id: int) -> bool:
        cur = self._conn.execute(
            "DELETE FROM alerts WHERE chat_id = ? AND id = ?",
            (chat_id, alert_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def clear_triggered_alerts(self, chat_id: int) -> int:
        cur = self._conn.execute(
            "DELETE FROM alerts WHERE chat_id = ? AND enabled = 0",
            (chat_id,),
        )
        self._conn.commit()
        return cur.rowcount

    @staticmethod
    def _row_to_settings(row: sqlite3.Row) -> ChatSettings:
        keys = row.keys()
        return ChatSettings(
            chat_id=int(row["chat_id"]),
            check_interval_sec=int(row["check_interval_sec"]),
            report_interval_sec=int(row["report_interval_sec"]),
            last_check_at=float(row["last_check_at"]),
            last_report_at=float(row["last_report_at"]),
            paused=bool(row["paused"]),
            quote_sort=str(row["quote_sort"]) if "quote_sort" in keys else "default",
            quote_filter=str(row["quote_filter"]) if "quote_filter" in keys else "all",
            quote_view=str(row["quote_view"]) if "quote_view" in keys else "compact",
        )

    @staticmethod
    def _row_to_watch(row: sqlite3.Row) -> WatchItem:
        return WatchItem(
            id=int(row["id"]),
            chat_id=int(row["chat_id"]),
            symbol=str(row["symbol"]),
            asset_type=str(row["asset_type"]),
            display_name=str(row["display_name"]),
            custom_interval_sec=int(row["custom_interval_sec"]),
            last_pushed_at=float(row["last_pushed_at"]),
            created_at=float(row["created_at"]),
        )

    @staticmethod
    def _row_to_alert(row: sqlite3.Row) -> AlertRule:
        return AlertRule(
            id=int(row["id"]),
            chat_id=int(row["chat_id"]),
            symbol=str(row["symbol"]),
            asset_type=str(row["asset_type"]),
            display_name=str(row["display_name"]),
            condition=str(row["condition"]),
            target_value=float(row["target_value"]),
            repeat_mode=str(row["repeat_mode"]),
            cooldown_sec=int(row["cooldown_sec"]),
            last_triggered_at=float(row["last_triggered_at"]),
            enabled=bool(row["enabled"]),
            note=str(row["note"]),
            created_at=float(row["created_at"]),
        )
