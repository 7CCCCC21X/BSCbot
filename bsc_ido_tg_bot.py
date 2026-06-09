#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
BSC IDO 监控 Telegram 机器人

功能：
1. 监控多个工厂/部署器合约地址发出的 NewIDOContract(address idoAddress) 事件
2. 抓到新 IDO 合约后，推送到 Telegram
3. 支持中文命令：/add /import /list /del /pause /resume /status /chatid /help
4. 可选：从同一笔交易的 receipt 中解析新合约上的 OwnershipTransferred 事件

说明：
- 这个脚本默认假设“被监控地址”会发出如下事件：
    event NewIDOContract(address indexed idoAddress)
- 你的样例日志正是这个模式，最适合用事件日志来做监控。
- 需要一个支持 eth_getLogs 的 BSC RPC；部分官方 Mainnet RPC 默认禁用了 eth_getLogs。
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, List, Optional, Sequence, Tuple

from dotenv import load_dotenv
from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TimedOut, NetworkError, TelegramError
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ContextTypes
from web3 import Web3
from web3.exceptions import Web3RPCError

# 允许本地通过 .env 启动；Railway 会直接注入环境变量
load_dotenv()


# =========================
# 配置
# =========================
def _env_int(name: str, default: int, *, minimum: Optional[int] = None) -> int:
    """安全解析整型环境变量；非法值回退默认值并打印告警，避免启动期崩溃。"""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError:
            print(f"[config] 环境变量 {name}={raw!r} 不是合法整数，回退为 {default}", file=sys.stderr)
            value = default
    if minimum is not None and value < minimum:
        print(f"[config] 环境变量 {name}={value} 小于下限 {minimum}，已修正", file=sys.stderr)
        value = minimum
    return value


def _parse_user_ids(raw: str) -> "set[int]":
    """容错解析白名单用户 ID，忽略非数字项而非直接崩溃。"""
    out: set[int] = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            out.add(int(item))
        except ValueError:
            print(f"[config] ALLOWED_USERS 含非法用户 ID：{item!r}，已忽略", file=sys.stderr)
    return out


def _redact_url(url: str) -> str:
    """对 RPC URL 做脱敏，避免在日志/状态消息中泄露密钥（query 与路径末段中的 key）。"""
    if not url:
        return url
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(url)
        netloc = parts.netloc
        # 隐藏 path 中疑似 api-key 的末段（长度较长的十六进制/随机串）
        path = parts.path
        segs = path.split("/")
        if segs and len(segs[-1]) >= 16:
            segs[-1] = "***"
            path = "/".join(segs)
        query = "***" if parts.query else ""
        return urlunsplit((parts.scheme, netloc, path, query, ""))
    except Exception:
        return url


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
# 支持多个 RPC（逗号分隔），自动故障转移；BSC_RPC_URL 为兼容旧配置的别名
_raw_rpcs = os.getenv("BSC_RPC_URLS", "") or os.getenv("BSC_RPC_URL", "")
BSC_RPC_URLS: List[str] = [u.strip() for u in _raw_rpcs.split(",") if u.strip()]
BSC_RPC_URL = BSC_RPC_URLS[0] if BSC_RPC_URLS else ""
DB_PATH = os.getenv("DB_PATH", "watchers.db")
SCAN_INTERVAL = _env_int("SCAN_INTERVAL", 180, minimum=1)
CONFIRMATIONS = _env_int("CONFIRMATIONS", 2, minimum=0)
BLOCK_CHUNK = _env_int("BLOCK_CHUNK", 200, minimum=1)
DEFAULT_LOOKBACK = _env_int("DEFAULT_LOOKBACK", 0, minimum=0)
RPC_TIMEOUT = _env_int("RPC_TIMEOUT", 30, minimum=1)
RPC_MAX_RETRIES = _env_int("RPC_MAX_RETRIES", 3, minimum=1)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
# 调试命令 /debugtx 默认关闭，避免向用户暴露内部细节
ENABLE_DEBUG_CMD = os.getenv("ENABLE_DEBUG_CMD", "0").strip().lower() in ("1", "true", "on", "yes")

BSCSCAN_TX = os.getenv("BSCSCAN_TX", "https://bscscan.com/tx/")
BSCSCAN_ADDRESS = os.getenv("BSCSCAN_ADDRESS", "https://bscscan.com/address/")
GROUP_LINK = os.getenv("GROUP_LINK", "https://t.me/xiaoc236")
GROUP_NAME = os.getenv("GROUP_NAME", "小C聊天群")

# 白名单用户 ID（逗号分隔），为空则不限制
ALLOWED_USERS: set[int] = _parse_user_ids(os.getenv("ALLOWED_USERS", ""))

# 链上时间戳合法区间（2017-01-01 ~ 2040-01-01 的 unix 秒）
TS_MIN = 1483228800
TS_MAX = 2208988800

# 事件签名
NEW_IDO_EVENT = "NewIDOContract(address)"
OWNERSHIP_TRANSFERRED_EVENT = "OwnershipTransferred(address,address)"

NEW_IDO_TOPIC = Web3.keccak(text=NEW_IDO_EVENT).hex()
OWNERSHIP_TRANSFERRED_TOPIC = Web3.keccak(text=OWNERSHIP_TRANSFERRED_EVENT).hex()

ADDRESS_RE = re.compile(r"0x[a-fA-F0-9]{40}")
TX_HASH_RE = re.compile(r"0x[a-fA-F0-9]{64}")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=getattr(logging, LOG_LEVEL, logging.INFO),
)
logger = logging.getLogger("bsc-ido-bot")


# =========================
# 基础工具
# =========================
def ensure_parent_dir(file_path: str) -> None:
    parent = Path(file_path).expanduser().resolve().parent
    parent.mkdir(parents=True, exist_ok=True)


if not BOT_TOKEN:
    raise RuntimeError("缺少 BOT_TOKEN 环境变量")
if not BSC_RPC_URLS:
    raise RuntimeError("缺少 BSC_RPC_URL / BSC_RPC_URLS 环境变量")

ensure_parent_dir(DB_PATH)


def _make_w3(url: str) -> Web3:
    return Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": RPC_TIMEOUT}))


# 多 RPC 故障转移：维护一个 provider 列表与当前索引
_w3_pool: List[Web3] = [_make_w3(u) for u in BSC_RPC_URLS]
_w3_index = 0
w3 = _w3_pool[_w3_index]


def _rotate_provider() -> None:
    """切换到下一个可用的 RPC（仅在配置了多个时有意义）。"""
    global _w3_index, w3
    if len(_w3_pool) <= 1:
        return
    _w3_index = (_w3_index + 1) % len(_w3_pool)
    w3 = _w3_pool[_w3_index]
    logger.warning("已切换 RPC 节点 -> %s", _redact_url(BSC_RPC_URLS[_w3_index]))


def rpc_call(fn: Callable, *args, retries: Optional[int] = None, **kwargs):
    """
    对链上 RPC 调用做重试 + 指数退避 + 多节点故障转移。
    fn 接收当前 w3（通过闭包/全局），失败时旋转节点重试。
    """
    attempts = retries if retries is not None else RPC_MAX_RETRIES
    last_exc: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - 统一在上层判定是否致命
            last_exc = e
            if attempt < attempts - 1:
                backoff = min(2 ** attempt, 8)
                logger.warning(
                    "RPC 调用失败（第 %d/%d 次），%ss 后重试：%s",
                    attempt + 1, attempts, backoff, str(e)[:160],
                )
                time.sleep(backoff)
                _rotate_provider()
    assert last_exc is not None
    raise last_exc


if _w3_pool[0].is_connected():
    logger.info("BSC RPC 连接成功: %s", _redact_url(BSC_RPC_URL))
else:
    logger.warning(
        "BSC RPC 暂时无法连接，机器人将继续启动，RPC 恢复后自动工作: %s",
        _redact_url(BSC_RPC_URL),
    )


# =========================
# 数据结构
# =========================
@dataclass
class Watcher:
    id: int
    chat_id: int
    address: str
    address_lc: str
    label: str
    last_scanned_block: int
    enabled: int
    created_at: int


# =========================
# DB 层
# =========================
@contextmanager
def db_conn() -> Iterator[sqlite3.Connection]:
    """打开连接并在退出时提交+关闭，避免连接泄漏；设置 busy_timeout 缓解锁竞争。"""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db_conn() as conn:
        # WAL 模式提升读写并发，缓解 job 扫描与命令处理同时写库时的 database is locked
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watchers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                address TEXT NOT NULL,
                address_lc TEXT NOT NULL,
                label TEXT DEFAULT '',
                last_scanned_block INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL,
                UNIQUE(chat_id, address_lc)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_events (
                watcher_id INTEGER NOT NULL,
                tx_hash TEXT NOT NULL,
                log_index INTEGER NOT NULL,
                PRIMARY KEY (watcher_id, tx_hash, log_index)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_watchers_enabled ON watchers(enabled, last_scanned_block)"
        )
        # 管理员配置表
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_config (
                chat_id INTEGER PRIMARY KEY,
                admin_only INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # IDO 历史记录表 —— 持久化每次检测到的 IDO 详情
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ido_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                watcher_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                factory_address TEXT NOT NULL,
                ido_address TEXT NOT NULL,
                tx_hash TEXT NOT NULL,
                block_number INTEGER NOT NULL,
                log_index INTEGER NOT NULL,
                token_address TEXT,
                token_name TEXT,
                start_ts INTEGER,
                end_ts INTEGER,
                detected_at INTEGER NOT NULL,
                UNIQUE(watcher_id, tx_hash, log_index)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ido_history_chat ON ido_history(chat_id, detected_at DESC)"
        )
        conn.commit()


def checksum_address(addr: str) -> str:
    return Web3.to_checksum_address(addr)


def topic_to_address(topic: bytes | str) -> str:
    if isinstance(topic, str):
        hex_str = topic[2:] if topic.startswith("0x") else topic
    else:
        hex_str = topic.hex()
    return Web3.to_checksum_address("0x" + hex_str[-40:])


def extract_address(text: str) -> Optional[str]:
    m = ADDRESS_RE.search(text or "")
    if not m:
        return None
    return checksum_address(m.group(0))


def extract_tx_hash(text: str) -> Optional[str]:
    m = TX_HASH_RE.search(text or "")
    if not m:
        return None
    return m.group(0)


def current_unix() -> int:
    return int(time.time())


def row_to_watcher(row: sqlite3.Row) -> Watcher:
    return Watcher(
        id=row["id"],
        chat_id=row["chat_id"],
        address=row["address"],
        address_lc=row["address_lc"],
        label=row["label"],
        last_scanned_block=row["last_scanned_block"],
        enabled=row["enabled"],
        created_at=row["created_at"],
    )


def add_watcher(chat_id: int, address: str, label: str, last_scanned_block: int) -> Tuple[bool, str]:
    address = checksum_address(address)
    address_lc = address.lower()
    label = (label or "").strip()
    with db_conn() as conn:
        cur = conn.execute(
            "SELECT 1 FROM watchers WHERE chat_id = ? AND address_lc = ?",
            (chat_id, address_lc),
        )
        if cur.fetchone():
            return False, f"地址已存在：{address}"

        conn.execute(
            """
            INSERT INTO watchers(chat_id, address, address_lc, label, last_scanned_block, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (chat_id, address, address_lc, label, max(last_scanned_block, 0), current_unix()),
        )
        conn.commit()
    return True, address


def delete_watcher(chat_id: int, address: str) -> bool:
    address = checksum_address(address)
    with db_conn() as conn:
        cur = conn.execute(
            "DELETE FROM watchers WHERE chat_id = ? AND address_lc = ?",
            (chat_id, address.lower()),
        )
        conn.commit()
        return cur.rowcount > 0


def set_enabled(chat_id: int, address: str, enabled: bool) -> bool:
    address = checksum_address(address)
    with db_conn() as conn:
        cur = conn.execute(
            "UPDATE watchers SET enabled = ? WHERE chat_id = ? AND address_lc = ?",
            (1 if enabled else 0, chat_id, address.lower()),
        )
        conn.commit()
        return cur.rowcount > 0


def get_watchers_by_chat(chat_id: int) -> List[Watcher]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM watchers WHERE chat_id = ? ORDER BY id DESC",
            (chat_id,),
        ).fetchall()
    return [row_to_watcher(r) for r in rows]


def get_enabled_watchers() -> List[Watcher]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM watchers WHERE enabled = 1 ORDER BY id ASC"
        ).fetchall()
    return [row_to_watcher(r) for r in rows]


def update_last_scanned_block(watcher_id: int, block_number: int) -> None:
    with db_conn() as conn:
        conn.execute(
            "UPDATE watchers SET last_scanned_block = ? WHERE id = ?",
            (block_number, watcher_id),
        )
        conn.commit()


def is_processed(watcher_id: int, tx_hash: str, log_index: int) -> bool:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_events WHERE watcher_id = ? AND tx_hash = ? AND log_index = ?",
            (watcher_id, tx_hash, log_index),
        ).fetchone()
    return row is not None


def mark_processed(watcher_id: int, tx_hash: str, log_index: int) -> None:
    with db_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO processed_events(watcher_id, tx_hash, log_index) VALUES (?, ?, ?)",
            (watcher_id, tx_hash, log_index),
        )
        conn.commit()


def enabled_count() -> int:
    with db_conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM watchers WHERE enabled = 1").fetchone()
    return int(row["c"])


def get_stats(chat_id: int) -> dict:
    """获取指定聊天的统计信息。"""
    with db_conn() as conn:
        watcher_total = conn.execute(
            "SELECT COUNT(*) AS c FROM watchers WHERE chat_id = ?", (chat_id,)
        ).fetchone()["c"]
        watcher_enabled = conn.execute(
            "SELECT COUNT(*) AS c FROM watchers WHERE chat_id = ? AND enabled = 1", (chat_id,)
        ).fetchone()["c"]
        # 已检测到的 IDO 数量（通过 processed_events 关联 watchers）
        ido_count = conn.execute(
            """SELECT COUNT(*) AS c FROM processed_events pe
               JOIN watchers w ON pe.watcher_id = w.id
               WHERE w.chat_id = ?""",
            (chat_id,),
        ).fetchone()["c"]
        # 当前聊天的 processed_events 记录数（按 chat 隔离，避免泄露跨聊天总量）
        total_events = conn.execute(
            """SELECT COUNT(*) AS c FROM processed_events pe
               JOIN watchers w ON pe.watcher_id = w.id
               WHERE w.chat_id = ?""",
            (chat_id,),
        ).fetchone()["c"]
        # 最早/最晚扫描区块
        block_row = conn.execute(
            "SELECT MIN(last_scanned_block) AS min_b, MAX(last_scanned_block) AS max_b FROM watchers WHERE chat_id = ? AND enabled = 1",
            (chat_id,),
        ).fetchone()
        # ido_history 中该聊天的记录数
        history_count = conn.execute(
            "SELECT COUNT(*) AS c FROM ido_history WHERE chat_id = ?", (chat_id,)
        ).fetchone()["c"]
    return {
        "watcher_total": watcher_total,
        "watcher_enabled": watcher_enabled,
        "ido_count": ido_count,
        "total_events": total_events,
        "min_block": block_row["min_b"] or 0,
        "max_block": block_row["max_b"] or 0,
        "history_count": history_count,
    }


def cleanup_old_events(days: int = 30) -> int:
    """清理旧的 processed_events（关联已删除的 watcher 或超过指定天数的记录）。"""
    with db_conn() as conn:
        # 清理孤儿记录（watcher 已删除）
        orphan = conn.execute(
            "DELETE FROM processed_events WHERE watcher_id NOT IN (SELECT id FROM watchers)"
        ).rowcount
        conn.commit()
    return orphan


def save_ido_history(
    watcher_id: int,
    chat_id: int,
    factory_address: str,
    ido_address: str,
    tx_hash: str,
    block_number: int,
    log_index: int,
    token_address: Optional[str] = None,
    token_name: Optional[str] = None,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
) -> None:
    """持久化一条 IDO 检测记录。"""
    with db_conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO ido_history
                (watcher_id, chat_id, factory_address, ido_address, tx_hash,
                 block_number, log_index, token_address, token_name, start_ts, end_ts, detected_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                watcher_id, chat_id, factory_address, ido_address, tx_hash,
                block_number, log_index, token_address, token_name, start_ts, end_ts, current_unix(),
            ),
        )
        conn.commit()


def get_ido_history(chat_id: int, limit: int = 20) -> List[dict]:
    """获取指定聊天最近的 IDO 历史记录。"""
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT h.*, w.label AS watcher_label
            FROM ido_history h
            LEFT JOIN watchers w ON h.watcher_id = w.id
            WHERE h.chat_id = ?
            ORDER BY h.detected_at DESC
            LIMIT ?
            """,
            (chat_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def is_admin_only(chat_id: int) -> bool:
    with db_conn() as conn:
        row = conn.execute("SELECT admin_only FROM chat_config WHERE chat_id = ?", (chat_id,)).fetchone()
    return bool(row and row["admin_only"])


def set_admin_only(chat_id: int, enabled: bool) -> None:
    with db_conn() as conn:
        conn.execute(
            "INSERT INTO chat_config(chat_id, admin_only) VALUES (?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET admin_only = ?",
            (chat_id, 1 if enabled else 0, 1 if enabled else 0),
        )
        conn.commit()


def is_allowed_user(user_id: int) -> bool:
    """白名单为空则放行所有人，否则只允许白名单用户。"""
    if not ALLOWED_USERS:
        return True
    return user_id in ALLOWED_USERS


async def check_admin(update: Update) -> bool:
    """检查用户是否是群管理员。私聊直接放行。"""
    chat = update.effective_chat
    if not chat or chat.type == "private":
        return True
    if not is_admin_only(chat.id):
        return True
    user = update.effective_user
    if not user:
        return False
    try:
        member = await chat.get_member(user.id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


# =========================
# 链上逻辑
# =========================
def get_latest_block() -> int:
    return int(rpc_call(lambda: w3.eth.block_number))


def get_logs_for_address(address: str, from_block: int, to_block: int) -> list:
    return get_logs_for_addresses([address], from_block, to_block)


def get_logs_for_addresses(addresses: Sequence[str], from_block: int, to_block: int) -> list:
    """
    一次性查询多个地址的 NewIDOContract 日志（eth_getLogs 支持地址数组）。
    将 N 个地址的 N 次 RPC 合并为 1 次，显著降低扫描开销。
    """
    addr_list = [checksum_address(a) for a in addresses]
    if not addr_list:
        return []
    return rpc_call(
        lambda: w3.eth.get_logs(
            {
                "fromBlock": from_block,
                "toBlock": to_block,
                "address": addr_list if len(addr_list) > 1 else addr_list[0],
                "topics": [NEW_IDO_TOPIC],
            }
        )
    )


def get_receipt(tx_hash_hex: str):
    return rpc_call(lambda: w3.eth.get_transaction_receipt(tx_hash_hex))


def _get_raw_transaction(tx_hash: str) -> Optional[dict]:
    """
    当 w3.eth.get_transaction 因格式化错误（如 chainId 为空）失败时，
    使用原始 RPC 调用绕过 web3.py 的结果格式化器。
    """
    try:
        return w3.eth.get_transaction(tx_hash)
    except Exception:
        pass
    # 兜底：直接发原始 JSON-RPC 请求
    try:
        resp = w3.provider.make_request("eth_getTransactionByHash", [tx_hash])
        result = resp.get("result")
        if result and isinstance(result, dict):
            return result
    except Exception:
        pass
    return None


def parse_ownership_transfers_from_receipt(receipt, ido_address: str) -> List[Tuple[str, str]]:
    ido_lc = ido_address.lower()
    items: List[Tuple[str, str]] = []
    for log in receipt.get("logs", []):
        if str(log["address"]).lower() != ido_lc:
            continue
        topics = log.get("topics", [])
        if len(topics) < 3:
            continue
        if topics[0].hex().lower() != OWNERSHIP_TRANSFERRED_TOPIC.lower():
            continue
        prev_owner = topic_to_address(topics[1])
        new_owner = topic_to_address(topics[2])
        items.append((prev_owner, new_owner))
    return items


def parse_new_ido_log(log) -> Tuple[str, str, int, int]:
    topics = log.get("topics", [])
    if len(topics) < 2:
        raise ValueError("NewIDOContract 日志 topics 不完整")
    ido_address = topic_to_address(topics[1])
    tx_hash = log["transactionHash"].hex()
    block_number = int(log["blockNumber"])
    log_index = int(log["logIndex"])
    return ido_address, tx_hash, block_number, log_index


def _decode_abi_string(data_hex: str) -> Optional[str]:
    if not data_hex or data_hex == "0x":
        return None
    raw = data_hex[2:] if data_hex.startswith("0x") else data_hex
    if len(raw) == 64:
        # 某些合约返回 bytes32
        b = bytes.fromhex(raw)
        return b.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip() or None
    if len(raw) < 192:
        return None
    try:
        offset = int(raw[0:64], 16) * 2
        if offset + 64 > len(raw):
            return None
        strlen = int(raw[offset: offset + 64], 16)
        start = offset + 64
        end = start + strlen * 2
        if end > len(raw):
            return None
        b = bytes.fromhex(raw[start:end])
        s = b.decode("utf-8", errors="ignore").strip()
        return s or None
    except Exception:
        return None


def _decode_abi_address(data_hex: str) -> Optional[str]:
    if not data_hex or data_hex == "0x":
        return None
    raw = data_hex[2:] if data_hex.startswith("0x") else data_hex
    if len(raw) < 64:
        return None
    word = raw[:64]
    addr_hex = "0x" + word[-40:]
    if addr_hex.lower() == "0x" + "0" * 40:
        return None
    try:
        return checksum_address(addr_hex)
    except Exception:
        return None


def _decode_abi_uint(data_hex: str) -> Optional[int]:
    if not data_hex or data_hex == "0x":
        return None
    raw = data_hex[2:] if data_hex.startswith("0x") else data_hex
    if len(raw) < 64:
        return None
    try:
        return int(raw[:64], 16)
    except Exception:
        return None


def _eth_call_raw_hex(address: str, selector: str) -> Optional[str]:
    """统一的 eth_call 包装：返回 hex 字符串，失败返回 None。"""
    try:
        out = w3.eth.call({"to": checksum_address(address), "data": selector})
    except Exception:
        return None
    if isinstance(out, (bytes, bytearray)):
        return "0x" + bytes(out).hex()
    return str(out)


def _call_string_method(address: str, selector: str) -> Optional[str]:
    data_hex = _eth_call_raw_hex(address, selector)
    return _decode_abi_string(data_hex) if data_hex is not None else None


def _call_address_method(address: str, selector: str) -> Optional[str]:
    data_hex = _eth_call_raw_hex(address, selector)
    return _decode_abi_address(data_hex) if data_hex is not None else None


def _call_uint_method(address: str, selector: str) -> Optional[int]:
    data_hex = _eth_call_raw_hex(address, selector)
    return _decode_abi_uint(data_hex) if data_hex is not None else None


# ERC20 探测结果缓存，避免同一代币地址被反复 eth_call
_erc20_cache: "dict[str, Tuple[bool, Optional[str]]]" = {}
_ERC20_CACHE_MAX = 4096


def _is_probable_erc20(address: str) -> Tuple[bool, Optional[str]]:
    # 返回：是否像 ERC20，和可读名称（优先 name，其次 symbol）
    key = address.lower()
    cached = _erc20_cache.get(key)
    if cached is not None:
        return cached
    result: Tuple[bool, Optional[str]] = (False, None)
    name = _call_string_method(address, SEL_NAME)
    if name:
        result = (True, name)
    else:
        symbol = _call_string_method(address, SEL_SYMBOL)
        if symbol:
            result = (True, f"({symbol})")
        else:
            decimals = _call_uint_method(address, SEL_DECIMALS)
            if decimals is not None and 0 <= decimals <= 36:
                result = (True, None)
            else:
                total_supply = _call_uint_method(address, SEL_TOTAL_SUPPLY)
                if total_supply is not None:
                    result = (True, None)
    if len(_erc20_cache) >= _ERC20_CACHE_MAX:
        _erc20_cache.clear()
    _erc20_cache[key] = result
    return result


@lru_cache(maxsize=512)
def _selector(signature: str) -> str:
    return "0x" + Web3.keccak(text=signature).hex()[:8]


# 预计算常用 ERC20 selector，避免热路径上重复 keccak
SEL_NAME = _selector("name()")
SEL_SYMBOL = _selector("symbol()")
SEL_DECIMALS = _selector("decimals()")
SEL_TOTAL_SUPPLY = _selector("totalSupply()")


def _extract_addresses_from_input(input_data: str) -> List[str]:
    if not input_data or input_data == "0x":
        return []
    data = input_data[2:] if input_data.startswith("0x") else input_data
    if len(data) <= 8:
        return []
    payload = data[8:]  # 去掉 4-byte selector
    words = [payload[i: i + 64] for i in range(0, len(payload), 64) if len(payload[i: i + 64]) == 64]
    seen = set()
    out: List[str] = []
    for w in words:
        if w[:24] != "0" * 24:
            continue
        addr_hex = "0x" + w[24:]
        if addr_hex.lower() == "0x" + "0" * 40:
            continue
        try:
            addr = checksum_address(addr_hex)
        except Exception:
            continue
        low = addr.lower()
        if low not in seen:
            seen.add(low)
            out.append(addr)
    return out


def _extract_timestamps_from_input(input_data: str) -> List[int]:
    if not input_data or input_data == "0x":
        return []
    data = input_data[2:] if input_data.startswith("0x") else input_data
    if len(data) <= 8:
        return []
    payload = data[8:]
    words = [payload[i: i + 64] for i in range(0, len(payload), 64) if len(payload[i: i + 64]) == 64]
    out: List[int] = []
    for w in words:
        try:
            v = int(w, 16)
        except Exception:
            continue
        # 粗略过滤：2017-01-01 ~ 2040-01-01 的 unix 秒
        if TS_MIN <= v <= TS_MAX:
            out.append(v)
    return out


def _decode_create_ido_input(input_data: str) -> Tuple[List[str], List[int]]:
    """
    尝试按 ABI 动态数组布局解析 createIDO 类参数：
      (address[] _addresses, uint256[] _startAndEndTimestamps, ...)
    不依赖具体函数签名，只要前两个参数是动态数组即可。
    """
    if not input_data or input_data == "0x":
        return [], []
    data = input_data[2:] if input_data.startswith("0x") else input_data
    if len(data) <= 8:
        return [], []
    payload = data[8:]  # 去掉 selector
    if len(payload) < 64 * 2:
        return [], []

    def read_word(offset_hex_chars: int) -> Optional[int]:
        if offset_hex_chars < 0 or offset_hex_chars + 64 > len(payload):
            return None
        try:
            return int(payload[offset_hex_chars: offset_hex_chars + 64], 16)
        except Exception:
            return None

    # 前两个参数 offset（按 ABI，offset 相对参数区起点）
    off_addr = read_word(0)
    off_ts = read_word(64)
    if off_addr is None or off_ts is None:
        return [], []

    def read_dynamic_array(offset_bytes: int) -> List[int]:
        base = offset_bytes * 2
        arr_len = read_word(base)
        if arr_len is None or arr_len < 0 or arr_len > 64:
            return []
        out: List[int] = []
        p = base + 64
        for _ in range(arr_len):
            v = read_word(p)
            if v is None:
                break
            out.append(v)
            p += 64
        return out

    raw_addrs = read_dynamic_array(off_addr)
    raw_ts = read_dynamic_array(off_ts)

    addrs: List[str] = []
    for v in raw_addrs:
        addr_hex = f"0x{v:064x}"[-40:]
        a = "0x" + addr_hex
        if a.lower() == "0x" + "0" * 40:
            addrs.append(a)
            continue
        try:
            addrs.append(checksum_address(a))
        except Exception:
            addrs.append(a)

    ts = [x for x in raw_ts if TS_MIN <= x <= TS_MAX]
    return addrs, ts


def _fmt_ts_short(ts: int) -> str:
    """格式化时间戳为简洁格式：YYYY-MM-DD HH:MM:SS UTC+8"""
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    dt_cn = dt_utc.astimezone(timezone(timedelta(hours=8)))
    return f"{dt_cn:%Y-%m-%d %H:%M:%S} UTC+8"


def _fmt_unix(ts: int) -> str:
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    dt_cn = dt_utc.astimezone(timezone(timedelta(hours=8)))
    return f"{ts} (UTC+8 {dt_cn:%Y-%m-%d %H:%M:%S}, UTC {dt_utc:%Y-%m-%d %H:%M:%S})"


def extract_tx_extra_info(
    tx_hash: str,
) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[int], List[Tuple[int, str, Optional[str]]]]:
    """
    返回：token_address, token_name, start_ts, end_ts, input_addresses
    说明：从创建交易 input 中启发式提取，适配大多数工厂 create 参数布局。
    input_addresses: 输入参数中解码出的所有非零地址列表，格式 [(索引, 地址, 名称或None), ...]。
    """
    tx = _get_raw_transaction(tx_hash)
    if tx is None:
        return None, None, None, None, []

    input_data = tx.get("input", "") if isinstance(tx, dict) else getattr(tx, "input", "")
    # web3.py 可能返回 HexBytes（bytes 子类），原始 RPC 返回 hex 字符串
    if isinstance(input_data, (bytes, bytearray)):
        input_data = "0x" + input_data.hex()
    elif not isinstance(input_data, str):
        input_data = str(input_data)
    tx_from = str(tx.get("from", "")).lower() if isinstance(tx, dict) else str(getattr(tx, "from", "")).lower()
    tx_to = str(tx.get("to", "")).lower() if isinstance(tx, dict) else str(getattr(tx, "to", "")).lower()

    token_address: Optional[str] = None
    token_name: Optional[str] = None
    input_addresses: List[Tuple[int, str, Optional[str]]] = []

    decoded_addrs, decoded_ts = _decode_create_ido_input(input_data)

    if decoded_addrs:
        # 遍历所有非零地址，收集详情并寻找代币
        for i, addr in enumerate(decoded_addrs):
            if addr.lower() == "0x" + "0" * 40:
                continue
            ok, readable_name = _is_probable_erc20(addr)
            if ok:
                input_addresses.append((i, addr, readable_name))
                if token_address is None:
                    token_address = addr
                    token_name = readable_name
            else:
                # 非 ERC20 合约也尝试获取 name() 用于显示
                name = _call_string_method(addr, _selector("name()"))
                input_addresses.append((i, addr, name))

        # 如果没找到 ERC20，使用第一个非零地址作为兜底
        if token_address is None and input_addresses:
            token_address = input_addresses[0][1]
            token_name = input_addresses[0][2]

    # 1) 从 input 候选地址中找最像 ERC20 的地址（兜底）
    if token_address is None:
        seen_addrs = {a[1].lower() for a in input_addresses}
        first_contract_candidate: Optional[str] = None
        fallback_idx = 0
        for addr in _extract_addresses_from_input(input_data):
            if addr.lower() in {tx_from, tx_to}:
                continue
            try:
                code = w3.eth.get_code(addr)
            except Exception:
                continue
            if not code:
                continue
            if first_contract_candidate is None:
                first_contract_candidate = addr
            is_erc20, readable_name = _is_probable_erc20(addr)
            # 同时收集到 input_addresses 用于展示（去重）
            if addr.lower() not in seen_addrs:
                input_addresses.append((fallback_idx, addr, readable_name if is_erc20 else None))
                seen_addrs.add(addr.lower())
                fallback_idx += 1
            if is_erc20:
                token_address = addr
                token_name = readable_name
                break

        if token_address is None and first_contract_candidate is not None:
            token_address = first_contract_candidate

    # 2) 解析可能的起止时间（优先动态数组解码结果）
    ts_list = decoded_ts if decoded_ts else _extract_timestamps_from_input(input_data)
    start_ts = ts_list[0] if len(ts_list) > 0 else None
    end_ts = ts_list[1] if len(ts_list) > 1 else None
    return token_address, token_name, start_ts, end_ts, input_addresses


def extract_ido_extra_info(ido_address: str) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[int]]:
    """
    从已创建的 ido 合约读取常见 getter，作为 input 解析失败时的兜底。
    返回：token_address, token_name, start_ts, end_ts
    """
    token_address: Optional[str] = None
    token_name: Optional[str] = None
    start_ts: Optional[int] = None
    end_ts: Optional[int] = None

    token_selectors = [
        _selector("token()"),
        _selector("saleToken()"),
        _selector("idoToken()"),
        _selector("projectToken()"),
        _selector("tokenAddress()"),
        _selector("saleTokenAddress()"),
        _selector("lpToken()"),
        _selector("raiseToken()"),
    ]
    start_selectors = [
        _selector("startTime()"),
        _selector("startTimestamp()"),
        _selector("startAt()"),
        _selector("startDate()"),
        _selector("start()"),
    ]
    end_selectors = [
        _selector("endTime()"),
        _selector("endTimestamp()"),
        _selector("endAt()"),
        _selector("endDate()"),
        _selector("end()"),
    ]

    for sel in token_selectors:
        token_address = _call_address_method(ido_address, sel)
        if token_address:
            break
    if token_address:
        token_name = _call_string_method(token_address, "0x06fdde03")
    if not token_name:
        # 有些 IDO 直接暴露名字字段
        for sig in ("name()", "tokenName()", "projectName()"):
            token_name = _call_string_method(ido_address, _selector(sig))
            if token_name:
                break

    for sel in start_selectors:
        start_ts = _call_uint_method(ido_address, sel)
        if start_ts and TS_MIN <= start_ts <= TS_MAX:
            break
        start_ts = None
    for sel in end_selectors:
        end_ts = _call_uint_method(ido_address, sel)
        if end_ts and TS_MIN <= end_ts <= TS_MAX:
            break
        end_ts = None

    return token_address, token_name, start_ts, end_ts


def merge_extra_info(
    primary: Tuple[Optional[str], Optional[str], Optional[int], Optional[int]],
    fallback: Tuple[Optional[str], Optional[str], Optional[int], Optional[int]],
) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[int]]:
    p_token_addr, p_token_name, p_start, p_end = primary
    f_token_addr, f_token_name, f_start, f_end = fallback
    return (
        p_token_addr or f_token_addr,
        p_token_name or f_token_name,
        p_start or f_start,
        p_end or f_end,
    )


def render_tx_extra_lines(
    token_address: Optional[str],
    token_name: Optional[str],
    start_ts: Optional[int],
    end_ts: Optional[int],
    show_when_empty: bool = False,
    input_addresses: Optional[List[Tuple[int, str, Optional[str]]]] = None,
) -> List[str]:
    has_data = token_address or token_name or start_ts or end_ts or input_addresses
    if not has_data:
        if not show_when_empty:
            return []
        return ["", "未解析到代币/时间字段（可能该合约未暴露标准 getter）。"]
    lines = [""]
    if token_name:
        lines.append(f"代币名字：{html.escape(token_name)}")
    if token_address:
        addr_link = BSCSCAN_ADDRESS + token_address
        lines.append(f"代币合约：<a href=\"{html.escape(addr_link)}\">{html.escape(token_address)}</a>")
    if not token_address and not token_name:
        lines.append("代币信息：未解析到")
    if start_ts:
        lines.append(f"开始时间：{html.escape(_fmt_ts_short(start_ts))}")
    if end_ts:
        lines.append(f"结束时间：{html.escape(_fmt_ts_short(end_ts))}")
    if input_addresses:
        lines.append("")
        lines.append("<b>创建参数地址列表</b>")
        for idx, addr, name in input_addresses:
            addr_link = BSCSCAN_ADDRESS + addr
            if name:
                lines.append(f"#{idx}: <a href=\"{html.escape(addr_link)}\">{html.escape(addr)}</a> — {html.escape(name)}")
            else:
                lines.append(f"#{idx}: <a href=\"{html.escape(addr_link)}\">{html.escape(addr)}</a>")
    return lines


def build_bilingual_ido_message(
    label: Optional[str],
    token_address: Optional[str],
    token_name: Optional[str],
    start_ts: Optional[int],
    end_ts: Optional[int],
    tx_hash: str,
) -> str:
    """构造中英双语的 IDO 通知正文（通知推送与 /checktx 命中复用同一模板）。"""
    tx_link_safe = html.escape(BSCSCAN_TX + tx_hash)
    group_line = f"加入<a href=\"{html.escape(GROUP_LINK)}\">{html.escape(GROUP_NAME)}</a> 获取最新消息"

    token_name_safe = html.escape(token_name) if token_name else None
    token_addr_safe = html.escape(token_address) if token_address else None
    start_str = html.escape(_fmt_ts_short(start_ts)) if start_ts else None
    end_str = html.escape(_fmt_ts_short(end_ts)) if end_ts else None
    label_safe = html.escape(label) if label else None

    def section(title_with_label: str, title_plain: str, fields: Sequence[Tuple[str, Optional[str]]],
                not_detected: str, tx_label: str) -> List[str]:
        out = [f"<b>{label_safe}  {title_with_label}</b>" if label_safe else f"<b>{title_plain}</b>"]
        for name, value in fields:
            if value:
                out.append(f"{name}{value}")
        if not token_addr_safe and not token_name_safe:
            out.append(not_detected)
        out.append("")
        out.append(f"{tx_label}{tx_link_safe}")
        return out

    cn = section(
        "部署新的IDO合约", "部署新的IDO合约",
        [("代币名称：", token_name_safe), ("代币合约：", token_addr_safe),
         ("开始时间：", start_str), ("结束时间：", end_str)],
        "代币信息：未解析到", "TX：",
    )
    en = section(
        "New IDO Contract Deployed", "New IDO Contract Deployed",
        [("Token Name: ", token_name_safe), ("Token Contract: ", token_addr_safe),
         ("Start Time: ", start_str), ("End Time: ", end_str)],
        "Token Info: Not detected", "TX: ",
    )

    parts = cn + ["", "———————————", ""] + en + ["", group_line]
    return "\n".join(parts)


def analyze_tx_match_for_chat(chat_id: int, tx_hash: str) -> Tuple[bool, str]:
    watchers = get_watchers_by_chat(chat_id)
    if not watchers:
        return False, "当前聊天还没有添加任何监控地址，请先 /add 或 /import。"

    watcher_map = {w.address.lower(): w for w in watchers}
    receipt = get_receipt(tx_hash)
    logs = receipt.get("logs", [])

    matched_lines: List[str] = []
    new_ido_seen = 0

    token_address, token_name, start_ts, end_ts, input_addresses = extract_tx_extra_info(tx_hash)

    for lg in logs:
        topics = lg.get("topics", [])
        if not topics:
            continue
        if topics[0].hex().lower() != NEW_IDO_TOPIC.lower():
            continue
        new_ido_seen += 1
        emitter = str(lg["address"]).lower()
        watcher = watcher_map.get(emitter)
        if not watcher:
            continue
        ido_address, _, block_number, log_index = parse_new_ido_log(lg)
        token_address, token_name, start_ts, end_ts = merge_extra_info(
            (token_address, token_name, start_ts, end_ts),
            extract_ido_extra_info(ido_address),
        )
        status = "启用" if watcher.enabled else "暂停"
        matched_lines.append(
            f"- 命中监控：<code>{html.escape(watcher.address)}</code>（{status}）\n"
            f"  新 IDO：<code>{html.escape(ido_address)}</code>\n"
            f"  区块：<code>{block_number}</code>，logIndex：<code>{log_index}</code>"
        )

    tx_link = BSCSCAN_TX + tx_hash
    group_line = f"加入<a href=\"{html.escape(GROUP_LINK)}\">{html.escape(GROUP_NAME)}</a> 获取最新消息"

    if matched_lines:
        # 找到第一个命中的 watcher 备注
        first_watcher_label = None
        for lg in logs:
            topics = lg.get("topics", [])
            if not topics:
                continue
            if topics[0].hex().lower() != NEW_IDO_TOPIC.lower():
                continue
            emitter = str(lg["address"]).lower()
            w = watcher_map.get(emitter)
            if w and w.label:
                first_watcher_label = w.label
                break

        return True, build_bilingual_ido_message(
            first_watcher_label, token_address, token_name, start_ts, end_ts, tx_hash
        )

    watcher_addr_list = "\n".join(
        f"- <code>{html.escape(w.address)}</code>（{'启用' if w.enabled else '暂停'}）" for w in watchers[:20]
    )

    if new_ido_seen == 0:
        extra_lines = render_tx_extra_lines(token_address, token_name, start_ts, end_ts, input_addresses=input_addresses)
        return (
            False,
            "\n".join(
                [
                    "<b>❌ 该交易不会被当前机器人命中</b>",
                    "原因：交易日志里未发现 <code>NewIDOContract(address)</code> 事件。",
                    *extra_lines,
                    f"\nTX：{html.escape(tx_link)}",
                    "",
                    "<b>当前聊天监控地址（前20个）</b>",
                    watcher_addr_list,
                    "",
                    group_line,
                ]
            ),
        )

    extra_lines = render_tx_extra_lines(token_address, token_name, start_ts, end_ts, input_addresses=input_addresses)
    return (
        False,
        "\n".join(
            [
                "<b>❌ 该交易不会被当前聊天命中</b>",
                "原因：虽然交易里有 <code>NewIDOContract(address)</code>，但发事件的地址不在当前聊天监控列表中。",
                *extra_lines,
                f"\nTX：{html.escape(tx_link)}",
                "",
                "<b>当前聊天监控地址（前20个）</b>",
                watcher_addr_list,
                "",
                group_line,
            ]
        ),
    )


# =========================
# TG 输出
# =========================
def help_text() -> str:
    return (
        "<b>BSC IDO 监控机器人</b>\n\n"
        "适用场景：监控多个工厂/部署器合约地址发出的 <code>NewIDOContract(address)</code> 事件。\n\n"
        "<b>命令列表</b>\n"
        "/start - 显示帮助\n"
        "/help - 显示帮助\n"
        "/chatid - 查看当前聊天 ID\n"
        "/add 地址 备注 - 添加一个监控地址\n"
        "/import - 批量导入多个地址\n"
        "/list - 查看当前聊天已添加的地址\n"
        "/del 地址 - 删除一个地址\n"
        "/pause 地址 - 暂停一个地址\n"
        "/resume 地址 - 恢复一个地址\n"
        "/checktx 交易哈希 - 检查某笔交易能否被当前聊天命中\n"
        "/history [N] - 查看最近 N 条 IDO 历史（默认10）\n"
        "/stats - 查看当前聊天的统计信息\n"
        "/admin on|off - 群内开关管理员模式（仅群管理员）\n"
        "/cleanup - 清理已删除监控的孤儿记录\n"
        "/status - 查看机器人运行状态\n\n"
        "<b>批量导入格式</b>\n"
        "直接发送：\n"
        "<code>/import\n"
        "0x1111111111111111111111111111111111111111|项目A\n"
        "0x2222222222222222222222222222222222222222|项目B\n"
        "0x3333333333333333333333333333333333333333</code>\n\n"
        "也支持单行逗号分隔：\n"
        "<code>/import 0x111...,0x222...,0x333...</code>"
    )


def render_notify_message(
    watcher: Watcher,
    ido_address: str,
    tx_hash: str,
    block_number: int,
    ownership_changes: Sequence[Tuple[str, str]],
    token_address: Optional[str] = None,
    token_name: Optional[str] = None,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    input_addresses: Optional[List[Tuple[int, str, Optional[str]]]] = None,
) -> str:
    """返回中英双语通知消息。"""
    return build_bilingual_ido_message(
        watcher.label, token_address, token_name, start_ts, end_ts, tx_hash
    )


# =========================
# 命令处理
# =========================
TG_MSG_LIMIT = 4000  # Telegram 单条消息上限约 4096，留余量


def _split_for_telegram(text: str, limit: int = TG_MSG_LIMIT) -> List[str]:
    """按行优先切分长文本，尽量不把一行拆断；单行超长时再硬切。"""
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    buf = ""
    for line in text.split("\n"):
        if len(line) > limit:
            if buf:
                chunks.append(buf)
                buf = ""
            for i in range(0, len(line), limit):
                chunks.append(line[i:i + limit])
            continue
        candidate = line if not buf else buf + "\n" + line
        if len(candidate) > limit:
            chunks.append(buf)
            buf = line
        else:
            buf = candidate
    if buf:
        chunks.append(buf)
    return chunks


async def reply_chunked(message, text: str, **kwargs) -> None:
    """分段回复，避免超过 Telegram 消息长度上限导致整条发送失败。"""
    for chunk in _split_for_telegram(text):
        await message.reply_text(chunk, **kwargs)


async def safe_send_message(bot, chat_id: int, text: str, **kwargs) -> bool:
    """
    带限流处理的消息发送：遇到 RetryAfter(429) 等待后重试，
    网络抖动重试若干次。返回是否最终发送成功。
    """
    attempts = 4
    for attempt in range(attempts):
        try:
            await bot.send_message(chat_id=chat_id, text=text, **kwargs)
            return True
        except RetryAfter as e:
            wait = getattr(e, "retry_after", 5) or 5
            logger.warning("触发 Telegram 限流，%ss 后重试 chat=%s", wait, chat_id)
            await asyncio.sleep(float(wait) + 0.5)
        except (TimedOut, NetworkError) as e:
            backoff = min(2 ** attempt, 8)
            logger.warning("发送超时/网络错误（第 %d 次），%ss 后重试：%s", attempt + 1, backoff, e)
            await asyncio.sleep(backoff)
        except TelegramError as e:
            # 例如机器人被踢出群、chat 不存在等，重试无意义
            logger.error("发送失败（不可重试）chat=%s err=%s", chat_id, e)
            return False
    logger.error("发送最终失败 chat=%s（已重试 %d 次）", chat_id, attempts)
    return False


async def _check_whitelist(update: Update) -> bool:
    """检查白名单，不在白名单则忽略。返回 True 表示放行。"""
    user = update.effective_user
    if not user:
        return False
    if is_allowed_user(user.id):
        return True
    return False


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if update.message:
        await update.message.reply_text(help_text(), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if update.message:
        await update.message.reply_text(help_text(), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if update.message and update.effective_chat:
        await update.message.reply_text(
            f"当前 chat_id：<code>{update.effective_chat.id}</code>",
            parse_mode=ParseMode.HTML,
        )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    if not await check_admin(update):
        await update.message.reply_text("仅管理员可执行此操作。")
        return

    if not context.args:
        await update.message.reply_text("用法：/add 地址 备注\n例如：/add 0x1234... Pancake IDO Factory")
        return

    raw_address = context.args[0]
    try:
        address = checksum_address(raw_address)
    except Exception:
        await update.message.reply_text("地址格式不正确，请检查后重试。")
        return

    label = " ".join(context.args[1:]).strip()
    try:
        latest = await asyncio.to_thread(get_latest_block)
    except Exception as e:
        logger.exception("cmd_add: 获取最新区块失败 err=%s", e)
        await update.message.reply_text(f"⚠️ RPC 连接异常，无法获取最新区块：{html.escape(str(e)[:200])}")
        return

    start_from = max(latest - CONFIRMATIONS - DEFAULT_LOOKBACK, 0)
    ok, msg = add_watcher(update.effective_chat.id, address, label, start_from)
    if ok:
        await update.message.reply_text(
            f"✅ 已添加监控\n地址：<code>{address}</code>\n备注：<code>{html.escape(label or '-')}</code>\n起扫区块：<code>{start_from}</code>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(msg)


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    if not await check_admin(update):
        await update.message.reply_text("仅管理员可执行此操作。")
        return

    if not context.args:
        await update.message.reply_text("用法：/del 地址")
        return
    try:
        address = checksum_address(context.args[0])
    except Exception:
        await update.message.reply_text("地址格式不正确。")
        return

    if delete_watcher(update.effective_chat.id, address):
        await update.message.reply_text(f"🗑️ 已删除：<code>{address}</code>", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("没有找到这个地址。")


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return

    if not context.args:
        await update.message.reply_text("用法：/pause 地址")
        return
    try:
        address = checksum_address(context.args[0])
    except Exception:
        await update.message.reply_text("地址格式不正确。")
        return
    if set_enabled(update.effective_chat.id, address, False):
        await update.message.reply_text(f"⏸️ 已暂停：<code>{address}</code>", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("没有找到这个地址。")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return

    if not context.args:
        await update.message.reply_text("用法：/resume 地址")
        return
    try:
        address = checksum_address(context.args[0])
    except Exception:
        await update.message.reply_text("地址格式不正确。")
        return
    if set_enabled(update.effective_chat.id, address, True):
        await update.message.reply_text(f"▶️ 已恢复：<code>{address}</code>", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("没有找到这个地址。")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return

    watchers = get_watchers_by_chat(update.effective_chat.id)
    if not watchers:
        await update.message.reply_text("当前聊天还没有添加任何监控地址。")
        return

    lines = ["<b>当前监控列表</b>"]
    for i, w in enumerate(watchers, start=1):
        status = "启用" if w.enabled else "暂停"
        label = w.label or "-"
        lines.append(
            f"{i}. <code>{html.escape(w.address)}</code>\n"
            f"   备注：<code>{html.escape(label)}</code>\n"
            f"   状态：<b>{status}</b>\n"
            f"   已扫到：<code>{w.last_scanned_block}</code>"
        )
    await reply_chunked(
        update.message, "\n\n".join(lines),
        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
    )


def parse_import_payload(text: str) -> List[Tuple[str, str]]:
    text = (text or "").strip()
    if not text:
        return []

    # 去掉命令头
    if text.startswith("/import"):
        parts = text.split(maxsplit=1)
        text = parts[1] if len(parts) > 1 else ""

    text = text.strip()
    if not text:
        return []

    items: List[Tuple[str, str]] = []

    # 单行逗号分隔的简写模式
    if "\n" not in text and "," in text and "|" not in text:
        for part in text.split(","):
            part = part.strip()
            if not part:
                continue
            addr = extract_address(part)
            if addr:
                items.append((addr, ""))
        return items

    # 多行模式：地址|备注  或  地址 备注
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        label = ""
        if "|" in line:
            left, right = line.split("|", 1)
            addr = extract_address(left)
            label = right.strip()
        else:
            addr = extract_address(line)
            if addr:
                label = line.replace(addr, "", 1).strip()
        if addr:
            items.append((addr, label))
    return items


async def cmd_import(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    if not await check_admin(update):
        await update.message.reply_text("仅管理员可执行此操作。")
        return

    raw_text = update.message.text or ""
    items = parse_import_payload(raw_text)
    if not items:
        await update.message.reply_text(
            "批量导入格式不正确。\n\n"
            "示例：\n"
            "/import\n"
            "0x1111111111111111111111111111111111111111|项目A\n"
            "0x2222222222222222222222222222222222222222|项目B"
        )
        return

    try:
        latest = await asyncio.to_thread(get_latest_block)
    except Exception as e:
        logger.exception("cmd_import: 获取最新区块失败 err=%s", e)
        await update.message.reply_text(f"⚠️ RPC 连接异常，无法获取最新区块：{html.escape(str(e)[:200])}")
        return

    start_from = max(latest - CONFIRMATIONS - DEFAULT_LOOKBACK, 0)

    added = []
    existed = []
    for addr, label in items:
        ok, msg = add_watcher(update.effective_chat.id, addr, label, start_from)
        if ok:
            added.append((msg, label))
        else:
            existed.append((addr, label))

    lines = [f"导入完成：新增 {len(added)} 个，跳过 {len(existed)} 个"]
    if added:
        lines.append("\n<b>新增：</b>")
        for addr, label in added[:30]:
            lines.append(f"- <code>{html.escape(addr)}</code>  <code>{html.escape(label or '-')}</code>")
    if existed:
        lines.append("\n<b>已存在/跳过：</b>")
        for addr, label in existed[:30]:
            lines.append(f"- <code>{html.escape(addr)}</code>  <code>{html.escape(label or '-')}</code>")

    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message:
        return

    try:
        latest = await asyncio.to_thread(get_latest_block)
    except Exception as e:
        logger.exception("cmd_status: 获取最新区块失败 err=%s", e)
        await update.message.reply_text(f"⚠️ RPC 连接异常，无法获取最新区块：{html.escape(str(e)[:200])}")
        return

    count = enabled_count()
    await update.message.reply_text(
        "<b>机器人状态</b>\n"
        f"RPC：<code>{html.escape(_redact_url(BSC_RPC_URL))}</code>\n"
        f"最新区块：<code>{latest}</code>\n"
        f"启用监控数量：<code>{count}</code>\n"
        f"扫描间隔：<code>{SCAN_INTERVAL}s</code>\n"
        f"确认块：<code>{CONFIRMATIONS}</code>\n"
        f"区块分片：<code>{BLOCK_CHUNK}</code>\n"
        f"数据库：<code>{html.escape(DB_PATH)}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    chat_id = update.effective_chat.id
    stats = get_stats(chat_id)
    try:
        latest = await asyncio.to_thread(get_latest_block)
    except Exception as e:
        logger.exception("cmd_stats: 获取最新区块失败 err=%s", e)
        await update.message.reply_text(f"⚠️ RPC 连接异常，无法获取最新区块：{html.escape(str(e)[:200])}")
        return

    lag = latest - stats["max_block"] if stats["max_block"] else 0
    await update.message.reply_text(
        "<b>统计信息</b>\n"
        f"监控地址：<code>{stats['watcher_total']}</code>（启用 {stats['watcher_enabled']}）\n"
        f"已检测 IDO：<code>{stats['ido_count']}</code>\n"
        f"最新区块：<code>{latest}</code>\n"
        f"扫描进度：<code>{stats['max_block']}</code>（落后 {lag} 块）\n"
        f"历史记录：<code>{stats['total_events']}</code> 条\n"
        f"IDO 存档：<code>{stats['history_count']}</code> 条（/history 查看详情）",
        parse_mode=ParseMode.HTML,
    )


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("此命令仅在群聊中使用。")
        return
    # 只有群管理员能切换管理员模式
    user = update.effective_user
    if user:
        try:
            member = await chat.get_member(user.id)
            if member.status not in ("administrator", "creator"):
                await update.message.reply_text("仅群管理员可执行此操作。")
                return
        except Exception:
            await update.message.reply_text("无法验证权限。")
            return

    arg = (context.args[0].lower() if context.args else "").strip()
    if arg in ("on", "1", "开"):
        set_admin_only(chat.id, True)
        await update.message.reply_text("✅ 已开启管理员模式，仅管理员可 /add /del /import。")
    elif arg in ("off", "0", "关"):
        set_admin_only(chat.id, False)
        await update.message.reply_text("✅ 已关闭管理员模式，所有人可操作。")
    else:
        current = "开启" if is_admin_only(chat.id) else "关闭"
        await update.message.reply_text(
            f"当前管理员模式：<b>{current}</b>\n\n"
            "用法：\n"
            "/admin on - 开启（仅管理员可 /add /del /import）\n"
            "/admin off - 关闭（所有人可操作）",
            parse_mode=ParseMode.HTML,
        )


async def cmd_cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    if not await check_admin(update):
        await update.message.reply_text("仅管理员可执行此操作。")
        return
    try:
        cleaned = await asyncio.to_thread(cleanup_old_events)
    except Exception as e:
        logger.exception("cmd_cleanup: 清理失败 err=%s", e)
        await update.message.reply_text(f"⚠️ 清理失败：{html.escape(str(e)[:200])}")
        return
    await update.message.reply_text(f"✅ 清理完成，删除 {cleaned} 条孤儿记录。")


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return

    limit = 10
    if context.args:
        try:
            limit = max(1, min(int(context.args[0]), 50))
        except ValueError:
            pass

    records = get_ido_history(update.effective_chat.id, limit=limit)
    if not records:
        await update.message.reply_text("暂无 IDO 历史记录。")
        return

    lines = [f"<b>最近 {len(records)} 条 IDO 记录</b>"]
    for i, r in enumerate(records, start=1):
        label = html.escape(r.get("watcher_label") or "")
        token = html.escape(r.get("token_name") or "未知")
        ido_addr = html.escape(r["ido_address"])
        tx_link = BSCSCAN_TX + r["tx_hash"]
        dt = datetime.fromtimestamp(r["detected_at"], tz=timezone.utc).astimezone(
            timezone(timedelta(hours=8))
        )
        time_str = f"{dt:%Y-%m-%d %H:%M:%S}"
        entry = f"{i}. "
        if label:
            entry += f"<b>{label}</b> | "
        entry += f"代币：{token}\n"
        entry += f"   IDO：<code>{ido_addr}</code>\n"
        entry += f"   TX：<a href=\"{html.escape(tx_link)}\">{html.escape(r['tx_hash'][:18])}...</a>\n"
        entry += f"   时间：{html.escape(time_str)} UTC+8"
        lines.append(entry)

    await reply_chunked(
        update.message, "\n\n".join(lines),
        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
    )


async def cmd_checktx(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return

    if not context.args:
        await update.message.reply_text("用法：/checktx 0x交易哈希")
        return

    tx_hash = extract_tx_hash(context.args[0])
    if not tx_hash:
        await update.message.reply_text("交易哈希格式不正确，请输入 0x 开头的 66 位哈希。")
        return

    try:
        ok, text = await asyncio.to_thread(analyze_tx_match_for_chat, update.effective_chat.id, tx_hash)
    except Exception as e:
        logger.exception("checktx 失败 tx=%s err=%s", tx_hash, e)
        await update.message.reply_text("⚠️ 检查失败，可能是 RPC 暂时不可用，请稍后重试。")
        return

    await reply_chunked(
        update.message, text,
        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
    )


def debug_tx_parsing(tx_hash: str) -> str:
    """逐步调试交易 input 解析，返回详细诊断信息。"""
    lines: List[str] = [f"<b>🔍 调试交易解析</b>\n交易：<code>{html.escape(tx_hash)}</code>"]

    # 1) 获取交易
    tx = None
    try:
        tx = w3.eth.get_transaction(tx_hash)
        lines.append("\n✅ get_transaction 成功")
    except Exception as e:
        lines.append(f"\n⚠️ get_transaction 失败：{html.escape(str(e)[:100])}")
        lines.append("尝试原始 RPC 兜底...")
        try:
            resp = w3.provider.make_request("eth_getTransactionByHash", [tx_hash])
            tx = resp.get("result")
            if tx and isinstance(tx, dict):
                lines.append("✅ 原始 RPC 获取成功")
            else:
                lines.append("❌ 原始 RPC 返回空")
        except Exception as e2:
            lines.append(f"❌ 原始 RPC 也失败：{html.escape(str(e2)[:100])}")
    if not tx:
        return "\n".join(lines)

    raw_input = tx.get("input", "") if isinstance(tx, dict) else getattr(tx, "input", "")
    lines.append(f"\n<b>input_data 类型</b>：<code>{html.escape(type(raw_input).__name__)}</code>")
    lines.append(f"<b>input_data 长度</b>：<code>{len(raw_input)}</code>")

    # 转换为字符串
    if isinstance(raw_input, (bytes, bytearray)):
        input_data = "0x" + raw_input.hex()
        lines.append("✅ 已从 bytes 转为 hex 字符串")
    elif isinstance(raw_input, str):
        input_data = raw_input
        lines.append("✅ input_data 已经是字符串")
    else:
        input_data = str(raw_input)
        lines.append(f"⚠️ 非预期类型，str() 转换：<code>{html.escape(input_data[:80])}</code>")

    lines.append(f"<b>hex 长度</b>：<code>{len(input_data)}</code>")
    if len(input_data) >= 10:
        lines.append(f"<b>selector</b>：<code>{html.escape(input_data[:10])}</code>")

    # 2) 解码动态数组
    lines.append("\n<b>--- _decode_create_ido_input ---</b>")
    try:
        decoded_addrs, decoded_ts = _decode_create_ido_input(input_data)
        lines.append(f"decoded_addrs 数量：<code>{len(decoded_addrs)}</code>")
        for i, addr in enumerate(decoded_addrs):
            lines.append(f"  [{i}] <code>{html.escape(addr)}</code>")
        lines.append(f"decoded_ts 数量：<code>{len(decoded_ts)}</code>")
        for i, ts in enumerate(decoded_ts):
            lines.append(f"  [{i}] <code>{ts}</code> → {html.escape(_fmt_unix(ts))}")
    except Exception as e:
        lines.append(f"❌ 解码失败：<code>{html.escape(str(e))}</code>")
        decoded_addrs, decoded_ts = [], []

    # 3) 逐个地址检测
    if decoded_addrs:
        lines.append("\n<b>--- 逐个地址检测 ---</b>")
        for i, addr in enumerate(decoded_addrs):
            if addr.lower() == "0x" + "0" * 40:
                lines.append(f"[{i}] 零地址，跳过")
                continue
            # get_code
            try:
                code = w3.eth.get_code(addr)
                has_code = bool(code and code != b"" and code != b"0x")
                lines.append(f"[{i}] <code>{html.escape(addr)}</code>")
                lines.append(f"    get_code: {'✅ 有代码' if has_code else '❌ 无代码'}（{len(code)} bytes）")
            except Exception as e:
                lines.append(f"[{i}] <code>{html.escape(addr)}</code>")
                lines.append(f"    get_code: ❌ 异常 {html.escape(str(e)[:80])}")
                continue
            # ERC20 检测
            try:
                ok, readable_name = _is_probable_erc20(addr)
                lines.append(f"    is_erc20: {'✅' if ok else '❌'}，name={html.escape(str(readable_name))}")
            except Exception as e:
                lines.append(f"    is_erc20: ❌ 异常 {html.escape(str(e)[:80])}")
            # 额外尝试 name()
            try:
                name = _call_string_method(addr, _selector("name()"))
                lines.append(f"    name(): <code>{html.escape(str(name))}</code>")
            except Exception as e:
                lines.append(f"    name(): ❌ {html.escape(str(e)[:60])}")

    # 4) 兜底地址扫描
    lines.append("\n<b>--- _extract_addresses_from_input ---</b>")
    try:
        fallback_addrs = _extract_addresses_from_input(input_data)
        lines.append(f"找到 {len(fallback_addrs)} 个地址")
        tx_from = str(tx.get("from", "")).lower() if isinstance(tx, dict) else str(getattr(tx, "from", "")).lower()
        tx_to = str(tx.get("to", "")).lower() if isinstance(tx, dict) else str(getattr(tx, "to", "")).lower()
        for addr in fallback_addrs[:10]:
            skip_reason = ""
            if addr.lower() == tx_from:
                skip_reason = " ← 是 tx.from，会跳过"
            elif addr.lower() == tx_to:
                skip_reason = " ← 是 tx.to，会跳过"
            lines.append(f"  <code>{html.escape(addr)}</code>{skip_reason}")
    except Exception as e:
        lines.append(f"❌ 失败：{html.escape(str(e)[:80])}")

    # 5) IDO 合约 getter 检测
    lines.append("\n<b>--- extract_ido_extra_info ---</b>")
    # 从 receipt 找 IDO 地址
    try:
        receipt = get_receipt(tx_hash)
        ido_address = None
        for lg in receipt.get("logs", []):
            topics = lg.get("topics", [])
            if topics and topics[0].hex().lower() == NEW_IDO_TOPIC.lower():
                ido_address, _, _, _ = parse_new_ido_log(lg)
                break
        if ido_address:
            lines.append(f"IDO 合约：<code>{html.escape(ido_address)}</code>")
            try:
                ido_token, ido_name, ido_start, ido_end = extract_ido_extra_info(ido_address)
                lines.append(f"  token_addr: <code>{html.escape(str(ido_token))}</code>")
                lines.append(f"  token_name: <code>{html.escape(str(ido_name))}</code>")
                lines.append(f"  start_ts: <code>{ido_start}</code>")
                lines.append(f"  end_ts: <code>{ido_end}</code>")
            except Exception as e:
                lines.append(f"  ❌ 查询失败：{html.escape(str(e)[:80])}")
        else:
            lines.append("未找到 NewIDOContract 事件")
    except Exception as e:
        lines.append(f"❌ receipt 获取失败：{html.escape(str(e)[:80])}")

    return "\n".join(lines)


async def cmd_debugtx(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    if not context.args:
        await update.message.reply_text("用法：/debugtx 0x交易哈希")
        return
    tx_hash = extract_tx_hash(context.args[0])
    if not tx_hash:
        await update.message.reply_text("交易哈希格式不正确，请输入 0x 开头的 66 位哈希。")
        return
    try:
        text = await asyncio.to_thread(debug_tx_parsing, tx_hash)
    except Exception as e:
        logger.exception("debugtx 失败 tx=%s err=%s", tx_hash, e)
        await update.message.reply_text("⚠️ 调试失败，详情见服务端日志。")
        return
    await reply_chunked(
        update.message, text,
        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
    )


# =========================
# 后台扫描任务
# =========================
def gather_ido_details(tx_hash: str, ido_address: str) -> dict:
    """同步收集单个 IDO 的展示信息（在工作线程中调用，合并多次 RPC 解析）。"""
    token_address = token_name = None
    start_ts = end_ts = None
    input_addresses: List[Tuple[int, str, Optional[str]]] = []
    try:
        token_address, token_name, start_ts, end_ts, input_addresses = extract_tx_extra_info(tx_hash)
    except Exception as e:
        logger.warning("tx input 解析失败 tx=%s err=%s", tx_hash, e)
    try:
        from_ido = extract_ido_extra_info(ido_address)
        token_address, token_name, start_ts, end_ts = merge_extra_info(
            (token_address, token_name, start_ts, end_ts), from_ido,
        )
    except Exception as e:
        logger.warning("ido getter 解析失败 ido=%s tx=%s err=%s", ido_address, tx_hash, e)
    return {
        "token_address": token_address,
        "token_name": token_name,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "input_addresses": input_addresses,
    }


async def _get_logs_adaptive(addresses: Sequence[str], start_block: int, end_block: int):
    """
    自适应分片查询：若 RPC 因区块范围/结果过多报错，则二分缩小范围重试。
    返回 (logs, actual_end_block)；actual_end_block 表示实际成功扫描到的区块。
    无法扫描时抛出异常由上层处理。
    """
    chunk = end_block - start_block + 1
    while True:
        cur_end = min(start_block + chunk - 1, end_block)
        try:
            logs = await asyncio.to_thread(get_logs_for_addresses, addresses, start_block, cur_end)
            return logs, cur_end
        except Web3RPCError as e:
            if chunk <= 1:
                raise
            chunk = max(1, chunk // 2)
            logger.warning(
                "getLogs 区间过大，缩小至 %d 块后重试 blocks=%s-%s err=%s",
                chunk, start_block, cur_end, str(e)[:120],
            )


async def scan_once(application: Application) -> None:
    watchers = get_enabled_watchers()
    if not watchers:
        return

    try:
        latest = await asyncio.to_thread(get_latest_block)
    except Exception as e:
        logger.error("scan_once: 获取最新区块失败 err=%s", e)
        return

    safe_latest = latest - CONFIRMATIONS
    if safe_latest < 0:
        return

    # 以内存游标推进，多地址合并查询，发送失败的 watcher 本轮停止推进以便下轮重试
    watcher_by_addr = {w.address.lower(): w for w in watchers}
    cursors: dict[int, int] = {w.id: w.last_scanned_block for w in watchers}
    stalled: set[int] = set()

    pending = [w for w in watchers if cursors[w.id] < safe_latest]
    if not pending:
        return
    start_block = min(cursors[w.id] for w in pending) + 1

    while start_block <= safe_latest:
        # 本片需要扫描的 watcher：游标落后且未 stalled
        chunk_end = min(start_block + BLOCK_CHUNK - 1, safe_latest)
        active = [w for w in watchers if w.id not in stalled and cursors[w.id] < chunk_end]
        if not active:
            break
        addresses = [w.address for w in active]

        try:
            logs, actual_end = await _get_logs_adaptive(addresses, start_block, chunk_end)
        except Web3RPCError as e:
            logger.error("扫描失败 blocks=%s-%s error=%s", start_block, chunk_end, e)
            break
        except Exception as e:
            logger.exception("未知错误 blocks=%s-%s error=%s", start_block, chunk_end, e)
            break

        # 按 watcher 分组日志，并按区块/索引排序保证顺序
        logs_by_watcher: dict[int, list] = {w.id: [] for w in active}
        for log in logs:
            emitter = str(log["address"]).lower()
            w = watcher_by_addr.get(emitter)
            if w and w.id in logs_by_watcher:
                logs_by_watcher[w.id].append(log)

        for w in active:
            w_logs = sorted(
                logs_by_watcher[w.id],
                key=lambda lg: (int(lg["blockNumber"]), int(lg["logIndex"])),
            )
            send_failed_at: Optional[int] = None
            for log in w_logs:
                try:
                    ido_address, tx_hash, block_number, log_index = parse_new_ido_log(log)
                except Exception as e:
                    logger.exception("解析日志失败 watcher=%s err=%s", w.address, e)
                    continue
                # 仅处理游标之后的日志（合并查询可能覆盖到其它 watcher 已扫过的区块）
                if block_number <= cursors[w.id]:
                    continue
                if is_processed(w.id, tx_hash, log_index):
                    continue

                details = await asyncio.to_thread(gather_ido_details, tx_hash, ido_address)
                text = render_notify_message(
                    watcher=w,
                    ido_address=ido_address,
                    tx_hash=tx_hash,
                    block_number=block_number,
                    ownership_changes=[],
                    token_address=details["token_address"],
                    token_name=details["token_name"],
                    start_ts=details["start_ts"],
                    end_ts=details["end_ts"],
                    input_addresses=details["input_addresses"],
                )
                sent = await safe_send_message(
                    application.bot, w.chat_id, text,
                    parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                )
                if not sent:
                    # 发送失败：不丢通知，把游标停在该日志之前，下轮重试
                    send_failed_at = block_number
                    break
                mark_processed(w.id, tx_hash, log_index)
                save_ido_history(
                    watcher_id=w.id, chat_id=w.chat_id, factory_address=w.address,
                    ido_address=ido_address, tx_hash=tx_hash, block_number=block_number,
                    log_index=log_index, token_address=details["token_address"],
                    token_name=details["token_name"], start_ts=details["start_ts"],
                    end_ts=details["end_ts"],
                )
                logger.info("发现新 IDO: factory=%s ido=%s tx=%s", w.address, ido_address, tx_hash)

            if send_failed_at is not None:
                new_cursor = max(cursors[w.id], send_failed_at - 1)
                stalled.add(w.id)
            else:
                new_cursor = max(cursors[w.id], actual_end)
            if new_cursor != cursors[w.id]:
                cursors[w.id] = new_cursor
                update_last_scanned_block(w.id, new_cursor)

        start_block = actual_end + 1


_scan_lock = asyncio.Lock()


async def scan_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    # 防止上一轮扫描尚未结束时与新一轮重叠
    if _scan_lock.locked():
        logger.debug("上一轮扫描仍在进行，跳过本次触发")
        return
    async with _scan_lock:
        await scan_once(context.application)


# =========================
# 启动
# =========================
async def post_init(application: Application) -> None:
    """启动时设置 Telegram 菜单命令列表。"""
    await application.bot.set_my_commands([
        BotCommand("help", "显示帮助"),
        BotCommand("add", "添加监控地址"),
        BotCommand("import", "批量导入地址"),
        BotCommand("list", "查看监控列表"),
        BotCommand("del", "删除监控地址"),
        BotCommand("pause", "暂停监控地址"),
        BotCommand("resume", "恢复监控地址"),
        BotCommand("checktx", "检查交易是否命中"),
        BotCommand("history", "查看 IDO 历史记录"),
        BotCommand("stats", "查看统计信息"),
        BotCommand("admin", "管理员模式开关"),
        BotCommand("cleanup", "清理旧数据"),
        BotCommand("status", "查看机器人状态"),
        BotCommand("chatid", "查看聊天 ID"),
    ])


def build_app() -> Application:
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("import", cmd_import))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("checktx", cmd_checktx))
    app.add_handler(CommandHandler("history", cmd_history))
    if ENABLE_DEBUG_CMD:
        app.add_handler(CommandHandler("debugtx", cmd_debugtx))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("cleanup", cmd_cleanup))
    app.add_handler(CommandHandler("status", cmd_status))

    # 周期扫描
    app.job_queue.run_repeating(scan_job, interval=SCAN_INTERVAL, first=3)
    return app


def main() -> None:
    logger.info("初始化数据库... path=%s", DB_PATH)
    init_db()
    cleaned = cleanup_old_events()
    if cleaned:
        logger.info("启动清理：删除 %d 条孤儿记录", cleaned)
    logger.info(
        "机器人启动中... RPC=%s（共 %d 个节点）",
        _redact_url(BSC_RPC_URL), len(BSC_RPC_URLS),
    )
    app = build_app()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
