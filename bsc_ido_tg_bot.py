#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
BSC IDO 监控 Telegram 机器人

功能：
1. 监控多个工厂/部署器合约地址发出的 NewIDOContract(address idoAddress) 事件
2. 抓到新 IDO 合约后，推送到 Telegram
3. 支持中文命令：/add /import /list /del /pause /resume /upcoming /remind /history /status /chatid /help
4. IDO 开始前 / 开始时提醒；推送发不出去（Telegram 限流、群升级成超级群等）会排队补发，不会丢
5. 可选：从同一笔交易的 receipt 中解析新合约上的 OwnershipTransferred 事件

说明：
- 这个脚本默认假设“被监控地址”会发出如下事件：
    event NewIDOContract(address indexed idoAddress)
- 你的样例日志正是这个模式，最适合用事件日志来做监控。
- 需要支持 eth_getLogs 的 BSC RPC。BSC_RPC_URL 可不填（默认免费的 https://bsc-rpc.publicnode.com），
  也可逗号分隔多个，末尾总会自动加 publicnode 兜底；当前 RPC 连续 3 轮出错（Key 被停用 / 额度用完 /
  不支持 eth_getLogs / 宕机）就自动换到后面第一个能用的（chainId 56、支持 eth_getLogs），
  用备用 RPC 时每 10 分钟看一眼排在前面的，恢复了就切回去；不会因为一个 RPC 坏了就停止监控。
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
import warnings
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlsplit

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyParameters,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters
import requests
from web3 import Web3
from web3.exceptions import TransactionNotFound
from web3.providers.rpc.utils import ExceptionRetryConfiguration

# 允许本地通过 .env 启动；Railway 会直接注入环境变量
load_dotenv()


# =========================
# 配置
# =========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
# BSC RPC：可不填（默认用 PUBLIC_BSC_RPC）；也可逗号分隔多个、按顺序用，末尾总会自动加 PUBLIC_BSC_RPC 兜底
BSC_RPC_URL = os.getenv("BSC_RPC_URL", "")
DB_PATH = os.getenv("DB_PATH", "watchers.db")
# 扫描间隔（秒）。BSC 0.45 秒一块，间隔越短推送越及时；默认的免费 RPC 每轮只要 2 个请求，5 秒一轮没问题
SCAN_INTERVAL = max(int(os.getenv("SCAN_INTERVAL", "5")), 1)
CONFIRMATIONS = int(os.getenv("CONFIRMATIONS", "2"))
BLOCK_CHUNK = max(int(os.getenv("BLOCK_CHUNK", "200")), 1)
DEFAULT_LOOKBACK = int(os.getenv("DEFAULT_LOOKBACK", "0"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
# 单次 RPC 调用超时（秒）。RPC 坏了要尽快报错，才能及时切到下一个
RPC_TIMEOUT = float(os.getenv("RPC_TIMEOUT", "15"))
# 每轮往回多扫的区块数：负载均衡的公共 RPC 偶尔会把 eth_getLogs 打到还没同步到最新块的节点，
# 那几块的日志会被静默漏掉；下一轮回扫就能补上（已推送的按 processed_events 去重，不会重复推送）
RESCAN_BLOCKS = max(int(os.getenv("RESCAN_BLOCKS", "20")), 0)
# 落后太多时最多补扫多少块（默认 192000 ≈ 1 天，BSC 0.45 秒一块）。RPC 长时间不可用后恢复时，
# 不会从几周前开始一段段追、把一堆过期的 IDO 当新消息推出去。0 = 不限制（全部补扫）
MAX_CATCHUP_BLOCKS = max(int(os.getenv("MAX_CATCHUP_BLOCKS", "192000")), 0)
# 落后不超过这么多块的监控算「实时」，每轮先扫（几次请求就能扫到链头）；落后更多的算「补积压」，放在后面扫、
# 每轮最多补 CATCHUP_SECONDS_PER_ROUND 秒，剩下的下一轮接着补。补积压慢或出错都不耽误其他地址的实时推送
LIVE_LAG_BLOCKS = max(BLOCK_CHUNK * 5, 1000)
CATCHUP_SECONDS_PER_ROUND = max(SCAN_INTERVAL / 2, 2.0)

# 免费公共 RPC（2026-11 实测免 Key，完整区块 / eth_getLogs（5 万块范围）都正常）：
# BSC_RPC_URL 没填时就用它，填了别的也拿它兜底
PUBLIC_BSC_RPC = "https://bsc-rpc.publicnode.com"
# 当前 RPC 连续失败多少轮（读最新区块 / eth_getLogs 出错）就自动换下一个
RPC_FAIL_SWITCH = 3

BSCSCAN_TX = os.getenv("BSCSCAN_TX", "https://bscscan.com/tx/")
BSCSCAN_ADDRESS = os.getenv("BSCSCAN_ADDRESS", "https://bscscan.com/address/")
BSCSCAN_TOKEN = os.getenv("BSCSCAN_TOKEN", "https://bscscan.com/token/")
GROUP_LINK = os.getenv("GROUP_LINK", "https://t.me/xiaoc236")
GROUP_NAME = os.getenv("GROUP_NAME", "小C聊天群")
# IDO 开始前多少分钟提醒（开始时还会再提醒一次）。每个聊天可以用 /remind 单独改；0 = 默认不提醒
REMIND_BEFORE_MINUTES = max(int(os.getenv("REMIND_BEFORE_MINUTES", "10")), 0)
# 开始时的提醒：开始后这么久（秒）还没发出去就不发了（比如机器人刚好停机）
REMIND_START_GRACE = 600
# 多久检查一次要不要发提醒（秒）
REMIND_CHECK_SECONDS = 10
# 待发送队列：多久检查一次有没有该重发的（秒）；推送发不出去时最多排队多久（秒），过期就不发了
OUTBOX_INTERVAL = 2
ALERT_MAX_AGE = 24 * 3600
# 网络错误重发的间隔：5 秒、10 秒、20 秒……最长 5 分钟
OUTBOX_RETRY_BASE = 5
OUTBOX_RETRY_MAX = 300

# 白名单用户 ID（逗号分隔），为空则不限制
_raw_whitelist = os.getenv("ALLOWED_USERS", "")
ALLOWED_USERS: set[int] = {int(x.strip()) for x in _raw_whitelist.split(",") if x.strip()}

# 事件签名
NEW_IDO_EVENT = "NewIDOContract(address)"
OWNERSHIP_TRANSFERRED_EVENT = "OwnershipTransferred(address,address)"

# 统一用带 0x 前缀的小写 hex：hexbytes>=1.0（web3>=7）的 .hex() 不带 0x，
# 而不带 0x 的 topic 会被标准节点（geth / publicnode 等）以 "hex string without 0x prefix" 拒绝
NEW_IDO_TOPIC = Web3.to_hex(Web3.keccak(text=NEW_IDO_EVENT))
OWNERSHIP_TRANSFERRED_TOPIC = Web3.to_hex(Web3.keccak(text=OWNERSHIP_TRANSFERRED_EVENT))

ADDRESS_RE = re.compile(r"0x[a-fA-F0-9]{40}")
TX_HASH_RE = re.compile(r"0x[a-fA-F0-9]{64}")


# =========================
# RPC 地址 / 打码
# =========================
def parse_rpc_urls(raw: str, fallback: str) -> List[str]:
    """
    BSC_RPC_URL 可逗号分隔多个，按顺序使用；末尾自动补上兜底 RPC（已在列表里就不重复）。
    地址原样使用（有的服务商的地址就是以 / 结尾的），末尾的 / 只在判断重复时忽略。
    """
    urls: List[str] = []
    seen = set()
    for s in [*(raw or "").split(","), fallback or ""]:
        s = s.strip()
        key = s.rstrip("/")
        if key and key not in seen:
            seen.add(key)
            urls.append(s)
    return urls


# RPC 地址路径里可以原样显示的段：网络名 / 版本号（/bsc、/v1 这类）。其余路径段不管多长一律当 Key 打码
_PUBLIC_PATH_SEGMENT_RE = re.compile(
    r"(?i)^(?:v\d+|bsc|bnb|bsc-mainnet|bsc_mainnet|bnb-mainnet|mainnet|rpc|api|ext|bc|jsonrpc|evm|http|56)$"
)


def mask_url_path(path: str) -> str:
    """路径里除了网络名 / 版本号以外的段都换成 ***：/bsc/<key> → /bsc/***，/<token>/ → /***/"""
    return "/".join(
        seg if not seg or _PUBLIC_PATH_SEGMENT_RE.match(seg) else "***" for seg in str(path).split("/")
    )


def mask_rpc_url(url: str) -> str:
    """
    隐藏 RPC 地址里的 Key（日志 / /status 用）：路径里除网络名 / 版本号以外的段、整个查询串都换成 ***，
    用户名密码丢掉。https://rpc.ankr.com/bsc/<key> → https://rpc.ankr.com/bsc/***
    """
    try:
        u = urlsplit(str(url))
        host = u.netloc.rsplit("@", 1)[-1]
        if not u.scheme or not host:
            return "***"
        path = mask_url_path(u.path)
        if path == "/":
            path = ""
        return f"{u.scheme}://{host}{path}{'?***' if u.query else ''}"
    except Exception:
        return "***"


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'\\<>]+")
# urllib3 的报错只带路径：HTTPSConnectionPool(host='rpc.ankr.com', port=443): Max retries exceeded with url: /bsc/<key>
_URLLIB3_PATH_RE = re.compile(r"(with url: )(/[^\s\"'\\<>]*)")


def _mask_url_long_segments(url: str) -> str:
    """不是 RPC 的地址（比如 Telegram API）：只把路径里 ≥16 位的段和查询串打码，保留 getUpdates 这类方法名，日志好读。"""
    try:
        u = urlsplit(url)
        host = u.netloc.rsplit("@", 1)[-1]
        path = "/".join("***" if len(seg) >= 16 else seg for seg in u.path.split("/"))
        return f"{u.scheme}://{host}{path}{'?***' if u.query else ''}"
    except Exception:
        return "***"


def _mask_url_in_text(url: str) -> str:
    try:
        netloc = urlsplit(url).netloc.rsplit("@", 1)[-1].lower()
    except Exception:
        netloc = ""
    # 配置的 RPC 主机按 RPC 的规则打码（短 Key 也藏）；其他地址只打码长段，Bot Token 另外按已知密钥打码
    if netloc and netloc not in _RPC_NETLOCS:
        return _mask_url_long_segments(url)
    return mask_rpc_url(url)


def mask_urls_in_text(text: str) -> str:
    """把一段文字里出现的 URL（含 urllib3 报错里只带路径的 "with url: /..."）全部打码，requests / web3 的报错里带请求地址和 Key。"""
    out = _URL_IN_TEXT_RE.sub(lambda m: _mask_url_in_text(m.group(0)), str(text))

    def _mask_path_with_query(m: "re.Match[str]") -> str:
        path, _, query = m.group(2).partition("?")
        return m.group(1) + mask_url_path(path) + ("?***" if query else "")

    return _URLLIB3_PATH_RE.sub(_mask_path_with_query, out)


def _url_secrets(url: str) -> List[str]:
    """RPC 地址里可能是密钥的部分：路径里 ≥16 位的段、用户名密码、查询串及其中的值。"""
    try:
        u = urlsplit(url)
    except Exception:
        return [url]
    parts = [seg for seg in u.path.split("/") if len(seg) >= 16]
    if "@" in u.netloc:
        parts.append(u.netloc.rsplit("@", 1)[0])
    if u.query:
        parts.append(u.query)
        parts.extend(v for _, v in parse_qsl(u.query))
    return parts


RPC_URLS = parse_rpc_urls(BSC_RPC_URL, PUBLIC_BSC_RPC)
_RPC_NETLOCS = {urlsplit(u).netloc.rsplit("@", 1)[-1].lower() for u in RPC_URLS}

# 已知密钥（RPC Key、BOT_TOKEN）。urllib3 的报错只带路径（"with url: /bsc/<key>"），光给 URL 打码不够，
# 所以出现在任何位置都替换掉。长的先换，避免短的先命中一部分。
_SECRETS = sorted(
    {s for url in RPC_URLS for s in _url_secrets(url) if len(s) >= 8} | ({BOT_TOKEN} if BOT_TOKEN else set()),
    key=len,
    reverse=True,
)


def redact(text: object) -> str:
    """日志 / 报错打码：URL 里的 Key 换成 ***，已知密钥在任何位置出现也换成 ***。"""
    out = mask_urls_in_text(str(text))
    for secret in _SECRETS:
        out = out.replace(secret, "***")
    return out


class RedactingFormatter(logging.Formatter):
    """日志统一打码：RPC Key、BOT_TOKEN 不会出现在日志里（含 requests / httpx 的报错和 traceback）。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


_log_handler = logging.StreamHandler()
_log_handler.setFormatter(RedactingFormatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO), handlers=[_log_handler])
logger = logging.getLogger("bsc-ido-bot")


# =========================
# 基础工具
# =========================
def ensure_parent_dir(file_path: str) -> None:
    parent = Path(file_path).expanduser().resolve().parent
    parent.mkdir(parents=True, exist_ok=True)


if not BOT_TOKEN:
    raise RuntimeError("缺少 BOT_TOKEN 环境变量")

ensure_parent_dir(DB_PATH)


# =========================
# RPC 连接：多个 RPC 按顺序用，出错自动切换
# =========================
BSC_CHAIN_ID = 56
# 命令和推送详情（代币名、开始时间等）的请求：偶发 429 / 5xx / 超时会重试，最多试 RPC_ATTEMPTS 次。
# 详情查失败只能推一条残缺的消息，事后也不会补。扫描主循环不重试（下一轮本来就会重扫）
RPC_ATTEMPTS = 3
# 用的是备用 RPC 时，每隔多久检查一次排在前面的 RPC（比如付费的那个），恢复了就切回去（秒）
RPC_RECHECK_SECONDS = 600
# 切回前，排在前面的 RPC 的最新区块最多可以比当前 RPC 落后几块
RPC_RECHECK_MAX_LAG = 10
# 检查 RPC（启动 / 切换 / 切回前）时单个请求的超时：检查的多半是坏掉的 RPC，不要拖太久
RPC_PROBE_TIMEOUT = min(RPC_TIMEOUT, 10.0)


def make_web3(url: str, attempts: int = 1, timeout: float = RPC_TIMEOUT) -> Web3:
    """
    attempts=1：不重试，出错马上抛。web3 默认对 HTTP 错误 / 连不上 / 超时重试 5 次，RPC 坏了（Key 被停用、
    宕机）时每个请求都要拖很久才报错；扫描主循环和检查 RPC 用这个，好尽快切换。
    attempts>1：HTTP 错误 / 连不上 / 超时时重试（间隔 0.5 秒、1 秒……），命令和推送详情用。
    """
    retry = None
    if attempts > 1:
        retry = ExceptionRetryConfiguration(
            errors=(requests.ConnectionError, requests.HTTPError, requests.Timeout),
            retries=attempts,
            backoff_factor=0.5,
        )
    provider = Web3.HTTPProvider(url, request_kwargs={"timeout": timeout}, exception_retry_configuration=retry)
    instance = Web3(provider)
    # 只读、不发交易，去掉 validation 中间件：否则每次 eth_call 前都会多发一次 eth_chainId，
    # 白占公共 RPC 的限流额度。chainId 在启动 / 切换 RPC 时由 check_rpc() 核对
    try:
        instance.middleware_onion.remove("validation")
    except Exception:
        pass
    return instance


rpc_index = 0
w3 = make_web3(RPC_URLS[rpc_index], attempts=RPC_ATTEMPTS)  # 命令、推送详情（偶发错误会重试）
w3_scan = make_web3(RPC_URLS[rpc_index])  # 扫描主循环：读最新区块 + eth_getLogs（不重试）
# 当前 RPC 是否已核对过（chainId 是 56、支持 eth_getLogs）。没核对过的不拿来扫描，也不拿来定起扫区块，
# 防止填错链的 RPC 把扫描进度带偏
rpc_verified = False
rpc_switches = 0  # 自动切换次数
last_rpc_switch: Optional[Tuple[str, str, str]] = None  # (从哪个, 切到哪个, 原因)
rpc_fail_streak = 0  # 扫描连续失败的轮数（读最新区块 / eth_getLogs 出错）
last_rpc_error: Optional[str] = None
last_rpc_recheck = 0.0  # 上次换 RPC / 检查排在前面的 RPC 的时间（time.monotonic()）


def current_rpc_label() -> str:
    return mask_rpc_url(RPC_URLS[rpc_index])


def rpc_error_message(err: BaseException) -> str:
    """
    取 RPC 报错里有用的部分并打码：节点返回的 JSON-RPC error（message + code）、HTTP 状态码和响应内容
    （如 Ankr 的 401 API key disabled），其余用异常文本。
    """
    msg: Optional[str] = None
    rpc_response = getattr(err, "rpc_response", None)
    if isinstance(rpc_response, dict) and isinstance(rpc_response.get("error"), dict):
        error = rpc_response["error"]
        if error.get("message"):
            code = error.get("code")
            msg = f"{error['message']} (code {code})" if code is not None else str(error["message"])
    if msg is None:
        response = getattr(err, "response", None)
        status = getattr(response, "status_code", None)
        if status is not None:
            body = (getattr(response, "text", "") or "").strip()
            msg = f"HTTP {status}" + (f": {body[:200]}" if body else "")
    if msg is None:
        msg = str(err) or type(err).__name__
    return redact(msg)[:300]


def check_rpc(url: str) -> int:
    """
    检查一个 RPC 能不能拿来扫描，能用返回它的最新区块，不能用抛异常：
    chainId 必须是 56（BSC 主网），而且要支持 eth_getLogs（比如 bsc-dataseed 就不支持）。
    """
    probe = make_web3(url, timeout=RPC_PROBE_TIMEOUT)
    chain_id = int(probe.eth.chain_id)
    if chain_id != BSC_CHAIN_ID:
        raise RuntimeError(f"chainId {chain_id} 不是 BSC 主网（{BSC_CHAIN_ID}）")
    head = int(probe.eth.block_number)
    probe.eth.get_logs({"fromBlock": head - 1, "toBlock": head - 1, "topics": [NEW_IDO_TOPIC]})
    return head


def find_working_rpc(
    order: Sequence[int], min_head: Optional[int] = None
) -> Tuple[Optional[int], Dict[int, str]]:
    """按 order 的顺序检查，返回第一个能用的 RPC 序号（最新区块不低于 min_head），以及前面不能用的原因。"""
    errors: Dict[int, str] = {}
    for i in order:
        try:
            head = check_rpc(RPC_URLS[i])
            if min_head is not None and head < min_head:
                raise RuntimeError(f"区块落后（{head} < {min_head}）")
            return i, errors
        except Exception as e:
            errors[i] = rpc_error_message(e)
    return None, errors


def use_rpc(index: int, reason: Optional[str] = None) -> None:
    """改用 RPC_URLS[index]（调用前已用 check_rpc 核对过）。reason 不为空时记一次切换，/status 会显示。"""
    global w3, w3_scan, rpc_index, rpc_verified, rpc_switches, last_rpc_switch, rpc_fail_streak, last_rpc_recheck
    old_label = current_rpc_label()
    rpc_index = index
    w3 = make_web3(RPC_URLS[index], attempts=RPC_ATTEMPTS)
    w3_scan = make_web3(RPC_URLS[index])
    rpc_verified = True
    rpc_fail_streak = 0
    last_rpc_recheck = time.monotonic()
    if reason is not None:
        rpc_switches += 1
        last_rpc_switch = (old_label, current_rpc_label(), reason)


def ensure_rpc_verified() -> None:
    """当前 RPC 还没核对过就先核对（填错链 / 不支持 eth_getLogs 会抛异常）。会发请求，要在线程里调用。"""
    global rpc_verified
    if not rpc_verified:
        check_rpc(RPC_URLS[rpc_index])
        rpc_verified = True


async def switch_to_backup_rpc(reason: str) -> bool:
    """当前 RPC 连续出错：按顺序检查后面的 RPC，换到第一个能用的；都不能用就继续用当前的，返回 False。"""
    n = len(RPC_URLS)
    order = [(rpc_index + k) % n for k in range(1, n)]
    if not order:
        return False
    index, errors = await asyncio.to_thread(find_working_rpc, order)
    for i, err in errors.items():
        logger.warning("备用 RPC %s 也不能用：%s", mask_rpc_url(RPC_URLS[i]), err)
    if index is None:
        logger.error("没有能用的备用 RPC，继续用 %s", current_rpc_label())
        return False
    old_label = current_rpc_label()
    use_rpc(index, reason)
    logger.warning("⚠️ RPC %s 不可用（%s），已自动改用 %s", old_label, reason, current_rpc_label())
    return True


async def note_rpc_failure(action: str, err: BaseException) -> None:
    """扫描时 RPC 出错：记一轮失败（本轮游标不前进），每连续失败 RPC_FAIL_SWITCH 轮就试着换一次 RPC。"""
    global rpc_fail_streak, last_rpc_error
    rpc_fail_streak += 1
    detail = rpc_error_message(err)
    last_rpc_error = f"{action}：{detail}"
    logger.error(
        "%s 失败（%s，连续 %d 轮），本轮游标不前进: %s", action, current_rpc_label(), rpc_fail_streak, detail
    )
    if rpc_fail_streak % RPC_FAIL_SWITCH == 0:
        await switch_to_backup_rpc(last_rpc_error)


def note_rpc_ok() -> None:
    """扫描一轮成功：清掉失败计数。"""
    global rpc_fail_streak, last_rpc_error
    if last_rpc_error is not None:
        logger.info("RPC %s 已恢复正常", current_rpc_label())
    rpc_fail_streak = 0
    last_rpc_error = None


async def maybe_switch_back(current_head: int) -> None:
    """
    用的是备用 RPC 时，每 RPC_RECHECK_SECONDS 秒检查一次排在前面的 RPC：恢复了（chainId 56、支持 eth_getLogs、
    区块跟得上）就切回去。在一轮扫描成功结束后调用，下一轮就用切回去的 RPC 扫。
    """
    global last_rpc_recheck
    if rpc_index == 0 or time.monotonic() - last_rpc_recheck < RPC_RECHECK_SECONDS:
        return
    last_rpc_recheck = time.monotonic()
    index, errors = await asyncio.to_thread(
        find_working_rpc, range(rpc_index), current_head - RPC_RECHECK_MAX_LAG
    )
    if index is None:
        logger.debug("排在前面的 RPC 还不能用: %s", errors)
        return
    old_label = current_rpc_label()
    use_rpc(index, f"排在前面的 {mask_rpc_url(RPC_URLS[index])} 已恢复，切回去")
    logger.info("RPC %s 已恢复，从 %s 切回", current_rpc_label(), old_label)


def probe_chain_id() -> int:
    """向当前 RPC 真正查一次 chainId（/status 用）。"""
    return int(w3.eth.chain_id)


def pick_working_rpc() -> Optional[int]:
    """
    启动时按顺序挑第一个能用的 RPC（chainId 是 56、支持 eth_getLogs），返回它的序号。
    都不能用返回 None：机器人照常启动（命令可用），扫描时会继续重试、轮换，核对通过之前不扫描。
    """
    global last_rpc_error
    index, errors = find_working_rpc(range(len(RPC_URLS)))
    for i, err in errors.items():
        logger.error("RPC %s 不可用: %s", mask_rpc_url(RPC_URLS[i]), err)
    if index is None:
        last_rpc_error = f"启动检查：{errors.get(rpc_index, '未知错误')}"
        return None
    if index == rpc_index:
        use_rpc(index)
    else:
        reason = errors[rpc_index]
        old_label = current_rpc_label()
        use_rpc(index, reason)
        logger.warning("⚠️ RPC %s 不可用（%s），已自动改用 %s", old_label, reason, current_rpc_label())
    last_rpc_error = None
    return index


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
    # 起点：回扫（RESCAN_BLOCKS）不会扫到这块及更早，免得推出添加之前 / 跳过的积压里的 IDO。0 = 不限
    scan_floor: int = 0


# =========================
# DB 层
# =========================
def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db_conn() as conn:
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
                admin_only INTEGER NOT NULL DEFAULT 0,
                remind INTEGER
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
                message_id INTEGER,
                remind_stage INTEGER NOT NULL DEFAULT 0,
                UNIQUE(watcher_id, tx_hash, log_index)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ido_history_chat ON ido_history(chat_id, detected_at DESC)"
        )
        # 待发送的消息（推送 / 提醒）：先存库再发。Telegram 限流、群升级成超级群、网络抖动时排队补发，
        # 不会因为一次发送失败就丢掉；机器人重启后也会接着发
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL,
                buttons TEXT,
                history_id INTEGER,
                created_at INTEGER NOT NULL,
                expires_at INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_try_at REAL NOT NULL DEFAULT 0,
                last_error TEXT
            )
            """
        )
        # —— 升级旧数据库 ——
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(watchers)")}
        if "scan_floor" not in columns:
            conn.execute("ALTER TABLE watchers ADD COLUMN scan_floor INTEGER NOT NULL DEFAULT 0")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(ido_history)")}
        if "message_id" not in columns:
            conn.execute("ALTER TABLE ido_history ADD COLUMN message_id INTEGER")
        if "remind_stage" not in columns:
            conn.execute("ALTER TABLE ido_history ADD COLUMN remind_stage INTEGER NOT NULL DEFAULT 0")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(chat_config)")}
        if "remind" not in columns:
            conn.execute("ALTER TABLE chat_config ADD COLUMN remind INTEGER")
        # 旧版本存的 tx_hash 没有 0x 前缀（hexbytes>=1.0 的 .hex() 不带 0x），统一改成 0x 开头的小写；
        # 否则升级后第一轮回扫认不出已推送过的事件，会再推一遍。两种写法都有的（重复）删掉不带 0x 的那条
        for table in ("processed_events", "ido_history"):
            conn.execute(
                f"UPDATE OR IGNORE {table} SET tx_hash = '0x' || lower(tx_hash) WHERE tx_hash NOT LIKE '0x%'"
            )
            conn.execute(f"DELETE FROM {table} WHERE tx_hash NOT LIKE '0x%'")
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
        scan_floor=row["scan_floor"] if "scan_floor" in row.keys() else 0,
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

        # scan_floor = 起扫区块：回扫不会扫到添加之前（删了再加也不会把之前推过的再推一遍）
        conn.execute(
            """
            INSERT INTO watchers(chat_id, address, address_lc, label, last_scanned_block, enabled, created_at, scan_floor)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                chat_id, address, address_lc, label, max(last_scanned_block, 0), current_unix(),
                max(last_scanned_block, 0),
            ),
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


def update_last_scanned_block(watcher_id: int, block_number: int, scan_floor: Optional[int] = None) -> None:
    """更新扫描游标；scan_floor 不为空时同时更新起点（跳过积压后，回扫不再扫回被跳过的部分）。"""
    with db_conn() as conn:
        if scan_floor is None:
            conn.execute(
                "UPDATE watchers SET last_scanned_block = ? WHERE id = ?",
                (block_number, watcher_id),
            )
        else:
            conn.execute(
                "UPDATE watchers SET last_scanned_block = ?, scan_floor = ? WHERE id = ?",
                (block_number, scan_floor, watcher_id),
            )
        conn.commit()


def is_processed(watcher_id: int, tx_hash: str, log_index: int) -> bool:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_events WHERE watcher_id = ? AND tx_hash = ? AND log_index = ?",
            (watcher_id, tx_hash, log_index),
        ).fetchone()
    return row is not None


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
        # processed_events 总记录数
        total_events = conn.execute("SELECT COUNT(*) AS c FROM processed_events").fetchone()["c"]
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


def initial_remind_stage(start_ts: Optional[int], now: int, lead_seconds: int) -> int:
    """
    刚发现的 IDO 还要提醒几次（存进 ido_history.remind_stage：0 = 开始前 + 开始时都提醒，1 = 只提醒开始，2 = 不提醒）：
    发现时已经开始的不提醒；离开始已经不到提前量的，推送本身就是提醒，只在开始时再提醒一次。
    """
    if not start_ts:
        return 0
    if start_ts <= now:
        return 2
    if lead_seconds and start_ts - now <= lead_seconds:
        return 1
    return 0


def record_alert(
    watcher: Watcher,
    ido_address: str,
    tx_hash: str,
    block_number: int,
    log_index: int,
    details: dict,
    text: str,
    buttons: Optional[list],
) -> bool:
    """
    记下一个新 IDO：标记已处理、存进历史、放进待发送队列，在同一个事务里（要么都成功要么都不做）。
    之后由 drain_outbox() 发出去，发不出去会排队重试，不会丢。已经处理过的返回 False。
    """
    now = current_unix()
    stage = initial_remind_stage(details.get("start_ts"), now, chat_remind_minutes(watcher.chat_id) * 60)
    with db_conn() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO processed_events(watcher_id, tx_hash, log_index) VALUES (?, ?, ?)",
            (watcher.id, tx_hash, log_index),
        )
        if cur.rowcount == 0:
            return False
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO ido_history
                (watcher_id, chat_id, factory_address, ido_address, tx_hash, block_number, log_index,
                 token_address, token_name, start_ts, end_ts, detected_at, remind_stage)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                watcher.id, watcher.chat_id, watcher.address, ido_address, tx_hash, block_number, log_index,
                details.get("token_address"), details.get("token_name"), details.get("start_ts"),
                details.get("end_ts"), now, stage,
            ),
        )
        if cur.rowcount:
            history_id = cur.lastrowid
        else:
            history_id = conn.execute(
                "SELECT id FROM ido_history WHERE watcher_id = ? AND tx_hash = ? AND log_index = ?",
                (watcher.id, tx_hash, log_index),
            ).fetchone()["id"]
        outbox_add(conn, watcher.chat_id, "alert", text, buttons, history_id, now + ALERT_MAX_AGE)
        conn.commit()
    return True


def outbox_add(
    conn: sqlite3.Connection,
    chat_id: int,
    kind: str,
    text: str,
    buttons: Optional[list],
    history_id: Optional[int],
    expires_at: Optional[int],
) -> None:
    """放进待发送队列（调用方负责 commit，好和别的写入放在同一个事务里）。"""
    conn.execute(
        """
        INSERT INTO outbox(chat_id, kind, text, buttons, history_id, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (chat_id, kind, text, json.dumps(buttons, ensure_ascii=False) if buttons else None, history_id,
         current_unix(), expires_at),
    )


def outbox_heads() -> List[sqlite3.Row]:
    """每个聊天排在最前面的一条待发消息（同一个聊天按入队顺序发，不同聊天互不耽误）。"""
    with db_conn() as conn:
        return conn.execute(
            """
            SELECT o.* FROM outbox o
            JOIN (SELECT MIN(id) AS id FROM outbox GROUP BY chat_id) h ON o.id = h.id
            ORDER BY o.id
            """
        ).fetchall()


def outbox_count() -> int:
    with db_conn() as conn:
        return int(conn.execute("SELECT COUNT(*) AS c FROM outbox").fetchone()["c"])


def outbox_delete(row_id: int) -> None:
    with db_conn() as conn:
        conn.execute("DELETE FROM outbox WHERE id = ?", (row_id,))
        conn.commit()


def outbox_drop_chat(chat_id: int) -> int:
    with db_conn() as conn:
        cur = conn.execute("DELETE FROM outbox WHERE chat_id = ?", (chat_id,))
        conn.commit()
        return cur.rowcount


def outbox_strip_buttons(row_id: int) -> None:
    with db_conn() as conn:
        conn.execute("UPDATE outbox SET buttons = NULL WHERE id = ?", (row_id,))
        conn.commit()


def outbox_retry_later(row_id: int, attempts: int, next_try_at: float, error: str) -> None:
    with db_conn() as conn:
        conn.execute(
            "UPDATE outbox SET attempts = ?, next_try_at = ?, last_error = ? WHERE id = ?",
            (attempts, next_try_at, error, row_id),
        )
        conn.commit()


def set_history_message_id(history_id: int, message_id: int) -> None:
    with db_conn() as conn:
        conn.execute("UPDATE ido_history SET message_id = ? WHERE id = ?", (message_id, history_id))
        conn.commit()


def history_message_id(history_id: int) -> Optional[int]:
    with db_conn() as conn:
        row = conn.execute("SELECT message_id FROM ido_history WHERE id = ?", (history_id,)).fetchone()
    return row["message_id"] if row else None


def migrate_chat(old_chat_id: int, new_chat_id: int) -> int:
    """
    普通群升级成超级群后 chat_id 会变：把监控地址、群设置、IDO 历史、待发消息都转到新 ID（可重复调用）。
    新群里已经有同一个地址的（升级后有人重新 /add 过），保留新群的那个。返回转过去的监控地址数。
    """
    if not old_chat_id or not new_chat_id or old_chat_id == new_chat_id:
        return 0
    with db_conn() as conn:
        moved = conn.execute(
            "UPDATE OR IGNORE watchers SET chat_id = ? WHERE chat_id = ?", (new_chat_id, old_chat_id)
        ).rowcount
        conn.execute("DELETE FROM watchers WHERE chat_id = ?", (old_chat_id,))
        conn.execute(
            "UPDATE OR IGNORE chat_config SET chat_id = ? WHERE chat_id = ?", (new_chat_id, old_chat_id)
        )
        conn.execute("DELETE FROM chat_config WHERE chat_id = ?", (old_chat_id,))
        # 旧群里的消息 ID 在新群里不算数：清掉，免得提醒回复到新群里一条不相干的消息
        conn.execute(
            "UPDATE ido_history SET chat_id = ?, message_id = NULL WHERE chat_id = ?", (new_chat_id, old_chat_id)
        )
        conn.execute("UPDATE outbox SET chat_id = ? WHERE chat_id = ?", (new_chat_id, old_chat_id))
        conn.commit()
    _chat_hold.pop(old_chat_id, None)
    return moved


def due_reminders(now: int) -> List[sqlite3.Row]:
    """还没提醒完、开始时间没过太久的 IDO（监控地址被删除 / 暂停的不提醒）。"""
    with db_conn() as conn:
        return conn.execute(
            """
            SELECT h.*, w.label AS watcher_label, c.remind AS chat_remind
            FROM ido_history h
            JOIN watchers w ON w.id = h.watcher_id AND w.enabled = 1
            LEFT JOIN chat_config c ON c.chat_id = h.chat_id
            WHERE h.start_ts IS NOT NULL AND h.remind_stage < 2 AND h.start_ts > ?
            ORDER BY h.start_ts, h.id
            """,
            (now - REMIND_START_GRACE,),
        ).fetchall()


def finish_reminders_before(now: int) -> None:
    """开始时间已经过了太久还没提醒的（比如机器人停机错过了），不再提醒。"""
    with db_conn() as conn:
        conn.execute(
            "UPDATE ido_history SET remind_stage = 2 WHERE remind_stage < 2 AND start_ts IS NOT NULL AND start_ts <= ?",
            (now - REMIND_START_GRACE,),
        )
        conn.commit()


def queue_reminder(row: sqlite3.Row, stage: int, text: str, buttons: Optional[list], expires_at: int) -> None:
    """提醒放进待发送队列，同时记下提醒到哪一步了（同一个事务）。"""
    with db_conn() as conn:
        outbox_add(conn, row["chat_id"], "remind", text, buttons, row["id"], expires_at)
        conn.execute("UPDATE ido_history SET remind_stage = ? WHERE id = ?", (stage, row["id"]))
        conn.commit()


def get_upcoming_idos(chat_id: int, now: int) -> List[dict]:
    """这个聊天还没开始 / 正在进行的 IDO（结束时间不知道的，开始后 24 小时内都算进行中；监控地址已删除的不算）。"""
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT h.*, w.label AS watcher_label
            FROM ido_history h
            JOIN watchers w ON h.watcher_id = w.id
            WHERE h.chat_id = ? AND h.start_ts IS NOT NULL
              AND (h.start_ts > ?
                   OR (h.end_ts IS NOT NULL AND h.end_ts > ?)
                   OR (h.end_ts IS NULL AND h.start_ts > ?))
            ORDER BY h.start_ts, h.id
            """,
            (chat_id, now, now, now - 86400),
        ).fetchall()
    return [dict(r) for r in rows]


def chat_remind_minutes(chat_id: int) -> int:
    """这个聊天 IDO 开始前几分钟提醒（0 = 不提醒）；没用 /remind 单独设置过就用 REMIND_BEFORE_MINUTES。"""
    with db_conn() as conn:
        row = conn.execute("SELECT remind FROM chat_config WHERE chat_id = ?", (chat_id,)).fetchone()
    if row is None or row["remind"] is None:
        return REMIND_BEFORE_MINUTES
    return max(int(row["remind"]), 0)


def set_chat_remind(chat_id: int, minutes: Optional[int]) -> None:
    """minutes：0 = 不提醒，None = 用默认的 REMIND_BEFORE_MINUTES。"""
    with db_conn() as conn:
        conn.execute(
            "INSERT INTO chat_config(chat_id, remind) VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET remind = ?",
            (chat_id, minutes, minutes),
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
            ORDER BY h.detected_at DESC, h.id DESC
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
def hex0x(value: object) -> str:
    """转成小写、带 0x 前缀的十六进制字符串（HexBytes / bytes / str 都行；hexbytes>=1.0 的 .hex() 不带 0x）。"""
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    s = str(value).lower()
    return s if s.startswith("0x") else "0x" + s


def get_latest_block() -> int:
    """命令用（/add 的起扫区块、/status 等）：偶发错误会重试；当前 RPC 没核对过就先核对，填错链的不用。"""
    ensure_rpc_verified()
    return int(w3.eth.block_number)


def scan_latest_block() -> int:
    """扫描主循环用：不重试，出错直接算这一轮失败。"""
    return int(w3_scan.eth.block_number)


def get_new_ido_logs(addresses: Sequence[str], from_block: int, to_block: int) -> list:
    """一次 eth_getLogs 查多个地址的 NewIDOContract 事件（address 传数组），比每个地址各查一次省请求。"""
    return w3_scan.eth.get_logs(
        {
            "fromBlock": from_block,
            "toBlock": to_block,
            "address": [checksum_address(a) for a in addresses],
            "topics": [NEW_IDO_TOPIC],
        }
    )


def get_receipt(tx_hash_hex: str):
    return w3.eth.get_transaction_receipt(tx_hash_hex)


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
        if hex0x(topics[0]) != OWNERSHIP_TRANSFERRED_TOPIC:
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
    tx_hash = hex0x(log["transactionHash"])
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


def _call_string_method(address: str, selector: str) -> Optional[str]:
    try:
        out = w3.eth.call({"to": checksum_address(address), "data": selector})
        if isinstance(out, (bytes, bytearray)):
            data_hex = "0x" + bytes(out).hex()
        else:
            data_hex = str(out)
        return _decode_abi_string(data_hex)
    except Exception:
        return None


def _call_address_method(address: str, selector: str) -> Optional[str]:
    try:
        out = w3.eth.call({"to": checksum_address(address), "data": selector})
        if isinstance(out, (bytes, bytearray)):
            data_hex = "0x" + bytes(out).hex()
        else:
            data_hex = str(out)
        return _decode_abi_address(data_hex)
    except Exception:
        return None


def _call_uint_method(address: str, selector: str) -> Optional[int]:
    try:
        out = w3.eth.call({"to": checksum_address(address), "data": selector})
        if isinstance(out, (bytes, bytearray)):
            data_hex = "0x" + bytes(out).hex()
        else:
            data_hex = str(out)
        return _decode_abi_uint(data_hex)
    except Exception:
        return None


def _is_probable_erc20(address: str) -> Tuple[bool, Optional[str]]:
    # 返回：是否像 ERC20，和可读名称（优先 name，其次 symbol）
    name = _call_string_method(address, _selector("name()"))
    if name:
        return True, name
    symbol = _call_string_method(address, _selector("symbol()"))
    if symbol:
        return True, f"({symbol})"
    decimals = _call_uint_method(address, _selector("decimals()"))
    if decimals is not None and 0 <= decimals <= 36:
        return True, None
    total_supply = _call_uint_method(address, _selector("totalSupply()"))
    if total_supply is not None:
        return True, None
    return False, None


def _selector(signature: str) -> str:
    return hex0x(Web3.keccak(text=signature))[:10]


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
        if 1483228800 <= v <= 2208988800:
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

    ts = [x for x in raw_ts if 1483228800 <= x <= 2208988800]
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
        input_data = hex0x(input_data)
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
        if start_ts and 1483228800 <= start_ts <= 2208988800:
            break
        start_ts = None
    for sel in end_selectors:
        end_ts = _call_uint_method(ido_address, sel)
        if end_ts and 1483228800 <= end_ts <= 2208988800:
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
        lines.append(f"代币名字：{html.escape(short(token_name))}")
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
                lines.append(f"#{idx}: <a href=\"{html.escape(addr_link)}\">{html.escape(addr)}</a> — {html.escape(short(name))}")
            else:
                lines.append(f"#{idx}: <a href=\"{html.escape(addr_link)}\">{html.escape(addr)}</a>")
    return lines


def analyze_tx_match_for_chat(chat_id: int, tx_hash: str) -> Tuple[bool, str, Optional[list]]:
    """返回：是否命中、回复内容（HTML）、命中时推送下面的按钮。"""
    watchers = get_watchers_by_chat(chat_id)
    if not watchers:
        return False, "当前聊天还没有添加任何监控地址，请先 /add 或 /import。", None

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
        if hex0x(topics[0]) != NEW_IDO_TOPIC:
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
            if hex0x(topics[0]) != NEW_IDO_TOPIC:
                continue
            emitter = str(lg["address"]).lower()
            w = watcher_map.get(emitter)
            if w and w.label:
                first_watcher_label = short(w.label)
                break

        token_name_safe = html.escape(short(token_name)) if token_name else None
        token_addr_safe = html.escape(token_address) if token_address else None
        start_str = html.escape(_fmt_ts_short(start_ts)) if start_ts else None
        end_str = html.escape(_fmt_ts_short(end_ts)) if end_ts else None
        tx_link_safe = html.escape(tx_link)

        # 中文
        if first_watcher_label:
            cn_title = f"<b>{html.escape(first_watcher_label)}  部署新的IDO合约</b>"
        else:
            cn_title = "<b>部署新的IDO合约</b>"
        cn = [cn_title]
        if token_name_safe:
            cn.append(f"代币名称：{token_name_safe}")
        if token_addr_safe:
            cn.append(f"代币合约：{token_addr_safe}")
        if start_str:
            cn.append(f"开始时间：{start_str}")
        if end_str:
            cn.append(f"结束时间：{end_str}")
        if not token_addr_safe and not token_name_safe:
            cn.append("代币信息：未解析到")
        cn.append("")
        cn.append(f"TX：{tx_link_safe}")

        # English
        if first_watcher_label:
            en_title = f"<b>{html.escape(first_watcher_label)}  New IDO Contract Deployed</b>"
        else:
            en_title = "<b>New IDO Contract Deployed</b>"
        en = [en_title]
        if token_name_safe:
            en.append(f"Token Name: {token_name_safe}")
        if token_addr_safe:
            en.append(f"Token Contract: {token_addr_safe}")
        if start_str:
            en.append(f"Start Time: {start_str}")
        if end_str:
            en.append(f"End Time: {end_str}")
        if not token_addr_safe and not token_name_safe:
            en.append("Token Info: Not detected")
        en.append("")
        en.append(f"TX: {tx_link_safe}")

        parts = cn + ["", "———————————", ""] + en
        parts.append("")
        parts.append(group_line)
        return True, "\n".join(parts), alert_buttons(tx_hash, token_address)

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
            None,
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
        None,
    )


# =========================
# TG 输出
# =========================
TG_MESSAGE_LIMIT = 3800  # Telegram 单条消息最多 4096 字，留点余量
LABEL_MAX = 64  # 备注 / 代币名最多显示多少字（代币名来自合约，长度不可控）


def short(text: Optional[str], limit: int = LABEL_MAX) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fit_block(block: str, limit: int) -> str:
    """单独一段就超长（几乎不会发生）：去掉格式、截成纯文本，保证还是合法的 HTML。"""
    if len(block) <= limit:
        return block
    plain = html.unescape(re.sub(r"<[^>]+>", "", block))
    cut = limit
    while cut > 1 and len(html.escape(plain[:cut])) + 1 > limit:
        cut = cut * 3 // 4
    return html.escape(plain[:cut]) + "…"


def pack_blocks(blocks: Sequence[str], sep: str = "\n\n", limit: int = TG_MESSAGE_LIMIT) -> List[str]:
    """
    把若干段（每段自身的 HTML 标签都是完整的）拼成几条不超过 limit 字的消息：只在段与段之间分开。
    按字数硬切会切断 <a href=...> 这类标签，Telegram 会整条拒收（以前 /history 条数一多就没回复）。
    """
    messages: List[str] = []
    current = ""
    for block in blocks:
        block = _fit_block(block, limit)
        if current and len(current) + len(sep) + len(block) > limit:
            messages.append(current)
            current = block
        else:
            current = current + sep + block if current else block
    if current:
        messages.append(current)
    return messages


async def reply_blocks(message, blocks: Sequence[str], sep: str = "\n\n") -> None:
    for text in pack_blocks(blocks, sep):
        await message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


def _fmt_ts_compact(ts: int) -> str:
    """列表里用的短格式：MM-DD HH:MM（UTC+8）"""
    return f"{datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8))):%m-%d %H:%M}"


def fmt_duration(seconds: float, en: bool = False) -> str:
    """多久之后 / 还剩多久：按分钟向上取整；1 小时以上显示小时 + 分钟，1 天以上显示天 + 小时。"""
    minutes = max(int(-(-seconds // 60)), 0)
    if minutes < 60:
        if minutes < 1:
            return "<1 min" if en else "不到 1 分钟"
        return f"{minutes} min" if en else f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        if en:
            return f"{hours} h {minutes} min" if minutes else f"{hours} h"
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    days, hours = divmod(hours, 24)
    if en:
        return f"{days} d {hours} h" if hours else f"{days} d"
    return f"{days} 天 {hours} 小时" if hours else f"{days} 天"


def alert_buttons(tx_hash: str, token_address: Optional[str]) -> list:
    """
    推送 / 提醒下面的按钮：一键复制代币合约、在 BscScan 看交易 / 代币。
    存进待发送队列时是 JSON（[[{text, url | copy}]]），发送时由 buttons_markup() 转成 Telegram 按钮。
    """
    rows = []
    if token_address:
        rows.append([{"text": "📋 复制代币合约 Copy CA", "copy": token_address}])
    row = [{"text": "🔍 交易 TX", "url": BSCSCAN_TX + tx_hash}]
    if token_address:
        row.append({"text": "🪙 代币 Token", "url": BSCSCAN_TOKEN + token_address})
    rows.append(row)
    return rows


def buttons_markup(buttons: object) -> Optional[InlineKeyboardMarkup]:
    if not buttons:
        return None
    if isinstance(buttons, str):
        buttons = json.loads(buttons)
    keyboard = [
        [
            InlineKeyboardButton(b["text"], copy_text=CopyTextButton(b["copy"]))
            if "copy" in b
            else InlineKeyboardButton(b["text"], url=b["url"])
            for b in row
        ]
        for row in buttons
    ]
    return InlineKeyboardMarkup(keyboard)


def render_reminder(row: sqlite3.Row, started: bool, now: int) -> str:
    """开始前 / 开始时的提醒（中英双语，回复在原推送下面）。"""
    label = html.escape(short(row["watcher_label"])) + "  " if row["watcher_label"] else ""
    token_name = html.escape(short(row["token_name"])) if row["token_name"] else None
    token_addr = html.escape(row["token_address"]) if row["token_address"] else None
    start_ts, end_ts = row["start_ts"], row["end_ts"]
    if started:
        cn = [f"🚀 <b>{label}IDO 已开始</b>"]
        en = [f"🚀 <b>{label}IDO is live</b>"]
    else:
        cn = [f"⏰ <b>{label}IDO 还有 {fmt_duration(start_ts - now)}开始</b>"]
        en = [f"⏰ <b>{label}IDO starts in {fmt_duration(start_ts - now, en=True)}</b>"]
    if token_name:
        cn.append(f"代币名称：{token_name}")
        en.append(f"Token Name: {token_name}")
    if token_addr:
        cn.append(f"代币合约：<code>{token_addr}</code>")
        en.append(f"Token Contract: <code>{token_addr}</code>")
    if not token_name and not token_addr:
        cn.append("代币信息：未解析到")
        en.append("Token Info: Not detected")
    if started:
        if end_ts and end_ts > now:
            cn.append(f"结束时间：{html.escape(_fmt_ts_short(end_ts))}（还剩 {fmt_duration(end_ts - now)}）")
            en.append(f"End Time: {html.escape(_fmt_ts_short(end_ts))} ({fmt_duration(end_ts - now, en=True)} left)")
    else:
        cn.append(f"开始时间：{html.escape(_fmt_ts_short(start_ts))}")
        en.append(f"Start Time: {html.escape(_fmt_ts_short(start_ts))}")
    return "\n".join(cn + ["", "———————————", ""] + en)


def render_upcoming(records: List[dict], now: int) -> List[str]:
    """/upcoming：进行中的按结束时间、未开始的按开始时间排，每个一段。"""
    live = sorted(
        (r for r in records if r["start_ts"] <= now),
        key=lambda r: (r["end_ts"] or r["start_ts"] + 86400, r["id"]),
    )
    soon = [r for r in records if r["start_ts"] > now]
    blocks = [f"<b>即将开始 / 进行中的 IDO（{len(records)} 个）</b>\n时间为 UTC+8"]
    n = 0
    for title, group in (("🟢 <b>进行中</b>", live), ("⏳ <b>未开始</b>", soon)):
        if not group:
            continue
        blocks.append(title)
        for r in group:
            n += 1
            label = html.escape(short(r.get("watcher_label"))) if r.get("watcher_label") else ""
            token = html.escape(short(r.get("token_name"))) if r.get("token_name") else "代币未知"
            lines = [f"{n}. " + (f"<b>{label}</b> · " if label else "") + token]
            if r.get("token_address"):
                lines.append(f"   代币合约：<code>{html.escape(r['token_address'])}</code>")
            start_ts, end_ts = r["start_ts"], r.get("end_ts")
            if start_ts > now:
                lines.append(f"   开始：{_fmt_ts_compact(start_ts)}（{fmt_duration(start_ts - now)}后）")
                if end_ts:
                    lines.append(f"   结束：{_fmt_ts_compact(end_ts)}")
            else:
                lines.append(f"   开始：{_fmt_ts_compact(start_ts)}（已开始 {fmt_duration(now - start_ts)}）")
                if end_ts:
                    lines.append(f"   结束：{_fmt_ts_compact(end_ts)}（还剩 {fmt_duration(end_ts - now)}）")
                else:
                    lines.append("   结束：未知")
            tx_link = html.escape(BSCSCAN_TX + r["tx_hash"])
            lines.append(f"   <a href=\"{tx_link}\">查看交易</a>")
            blocks.append("\n".join(lines))
    return blocks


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
        "/upcoming - 查看即将开始 / 进行中的 IDO\n"
        "/remind [分钟|off] - IDO 开始提醒设置\n"
        "/checktx 交易哈希 - 检查某笔交易能否被当前聊天命中\n"
        "/history [N] - 查看最近 N 条 IDO 历史（默认10）\n"
        "/stats - 查看统计信息\n"
        "/admin on|off - 群管理员模式（只有群管理员能改监控和设置）\n"
        "/cleanup - 清理已删除地址的旧记录\n"
        "/status - 查看机器人运行状态\n\n"
        f"<b>开始提醒</b>\n{html.escape(remind_setting_text(REMIND_BEFORE_MINUTES))}（默认），"
        "提醒会回复在原推送下面。用 /remind 可以按聊天修改。\n\n"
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
    tx_link = BSCSCAN_TX + tx_hash
    group_line = f"加入<a href=\"{html.escape(GROUP_LINK)}\">{html.escape(GROUP_NAME)}</a> 获取最新消息"

    token_name_safe = html.escape(short(token_name)) if token_name else None
    token_addr_safe = html.escape(token_address) if token_address else None
    start_str = html.escape(_fmt_ts_short(start_ts)) if start_ts else None
    end_str = html.escape(_fmt_ts_short(end_ts)) if end_ts else None
    tx_link_safe = html.escape(tx_link)
    label = short(watcher.label)

    # --- 中文 ---
    if label:
        cn_title = f"<b>{html.escape(label)}  部署新的IDO合约</b>"
    else:
        cn_title = "<b>部署新的IDO合约</b>"
    cn = [cn_title]
    if token_name_safe:
        cn.append(f"代币名称：{token_name_safe}")
    if token_addr_safe:
        cn.append(f"代币合约：{token_addr_safe}")
    if start_str:
        cn.append(f"开始时间：{start_str}")
    if end_str:
        cn.append(f"结束时间：{end_str}")
    if not token_addr_safe and not token_name_safe:
        cn.append("代币信息：未解析到")
    cn.append("")
    cn.append(f"TX：{tx_link_safe}")

    # --- English ---
    if label:
        en_title = f"<b>{html.escape(label)}  New IDO Contract Deployed</b>"
    else:
        en_title = "<b>New IDO Contract Deployed</b>"
    en = [en_title]
    if token_name_safe:
        en.append(f"Token Name: {token_name_safe}")
    if token_addr_safe:
        en.append(f"Token Contract: {token_addr_safe}")
    if start_str:
        en.append(f"Start Time: {start_str}")
    if end_str:
        en.append(f"End Time: {end_str}")
    if not token_addr_safe and not token_name_safe:
        en.append("Token Info: Not detected")
    en.append("")
    en.append(f"TX: {tx_link_safe}")

    # 合并
    parts = cn + ["", "———————————", ""] + en
    parts.append("")
    parts.append(group_line)
    return "\n".join(parts)


# =========================
# 命令处理
# =========================
def rpc_failover_hint() -> str:
    if len(RPC_URLS) > 1:
        return f"扫描连续失败 {RPC_FAIL_SWITCH} 轮会自动换下一个 RPC（共 {len(RPC_URLS)} 个）。"
    return "可以在 BSC_RPC_URL 里用逗号分隔多填几个 RPC 作为备用。"


def rpc_error_kind(err: BaseException) -> str:
    """把 RPC 报错归成用户看得懂的一句话（详细报错打码后写日志，/status 里也能看到）。"""
    if isinstance(err, (asyncio.TimeoutError, TimeoutError, requests.Timeout)):
        return "节点响应超时"
    if isinstance(err, requests.HTTPError):
        status = getattr(err.response, "status_code", None)
        if status in (401, 403):
            return "节点拒绝访问，Key 可能无效或被停用"
        if status == 429:
            return "节点限流，请求太频繁"
        if status and status >= 500:
            return f"节点服务异常（HTTP {status}）"
        return f"节点返回 HTTP {status}" if status else "节点返回错误"
    if isinstance(err, requests.ConnectionError):
        return "连不上节点"
    text = str(err).lower()
    if "timed out" in text or "timeout" in text:
        return "节点响应超时"
    if "429" in text or "too many requests" in text or "rate limit" in text:
        return "节点限流，请求太频繁"
    return "节点返回错误"


def rpc_unavailable_text(err: BaseException) -> str:
    """命令里查链失败时回给用户的提示（纯文本，不带原始报错）。"""
    return (
        f"⚠️ 链上节点暂时不可用（{rpc_error_kind(err)}），请稍后再试。\n"
        "机器人会自动切换备用节点，发 /status 可以查看详情。"
    )


# 命令里查链最多等多久（秒）：单个请求（读最新区块）/ 要查好几次的（/checktx、/debugtx）。
# 超时就先回复用户（后台的请求自己结束），不让用户干等（以前 RPC 卡住时要等将近 50 秒）
COMMAND_TIMEOUT = max(RPC_TIMEOUT + 5, 20.0)
TX_COMMAND_TIMEOUT = max(RPC_TIMEOUT * 3, 60.0)


async def run_chain_query(update: Update, func, *args, timeout: float = COMMAND_TIMEOUT):
    """命令里查链：先显示「正在输入…」，在后台线程里查，超过 timeout 秒抛 asyncio.TimeoutError。"""
    if update.effective_chat:
        try:
            await update.effective_chat.send_action(ChatAction.TYPING)
        except Exception:
            pass
    return await asyncio.wait_for(asyncio.to_thread(func, *args), timeout)


def remind_setting_text(minutes: int) -> str:
    if minutes <= 0:
        return "不提醒"
    return f"开始前 {minutes} 分钟和开始时各提醒一次"


def rpc_status_lines() -> List[str]:
    """/status 里的 RPC 信息（HTML，地址和报错都已打码）。"""
    lines = [
        f"RPC：<code>{html.escape(current_rpc_label())}</code>"
        + (f"（共 {len(RPC_URLS)} 个，出错自动切换）" if len(RPC_URLS) > 1 else "")
    ]
    if last_rpc_switch:
        from_label, _, reason = last_rpc_switch
        lines.append(
            f"⚠️ 已自动切换 {rpc_switches} 次，最近从 <code>{html.escape(from_label)}</code> 切走：{html.escape(reason)}"
        )
    if last_rpc_error:
        streak = f"（扫描已连续失败 {rpc_fail_streak} 轮）" if rpc_fail_streak else ""
        lines.append(f"⚠️ 最近一次 RPC 出错{streak}：{html.escape(last_rpc_error)}")
    return lines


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
        latest = await run_chain_query(update, get_latest_block)
    except Exception as e:
        logger.error("cmd_add: 获取最新区块失败: %s", rpc_error_message(e))
        await update.message.reply_text(rpc_unavailable_text(e))
        return

    start_from = max(latest - CONFIRMATIONS - DEFAULT_LOOKBACK, 0)
    ok, msg = add_watcher(update.effective_chat.id, address, label, start_from)
    if ok:
        await update.message.reply_text(
            f"✅ 已添加监控\n地址：<code>{address}</code>\n备注：<code>{html.escape(short(label) or '-')}</code>\n"
            f"起扫区块：<code>{start_from + 1}</code>",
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
    # 暂停 = 这个群收不到这个地址的推送，和删除一样要管理员（开了管理员模式时）
    if not await check_admin(update):
        await update.message.reply_text("仅管理员可执行此操作。")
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
    # 暂停 = 这个群收不到这个地址的推送，和删除一样要管理员（开了管理员模式时）
    if not await check_admin(update):
        await update.message.reply_text("仅管理员可执行此操作。")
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

    lines = [f"<b>当前监控列表（{len(watchers)} 个）</b>"]
    for i, w in enumerate(watchers, start=1):
        status = "启用" if w.enabled else "暂停"
        label = short(w.label) or "-"
        lines.append(
            f"{i}. <code>{html.escape(w.address)}</code>\n"
            f"   备注：<code>{html.escape(label)}</code>\n"
            f"   状态：<b>{status}</b>\n"
            f"   已扫到：<code>{w.last_scanned_block}</code>"
        )
    # 地址多了一条消息放不下（上限 4096 字），按地址分成几条发
    await reply_blocks(update.message, lines)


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
        latest = await run_chain_query(update, get_latest_block)
    except Exception as e:
        logger.error("cmd_import: 获取最新区块失败: %s", rpc_error_message(e))
        await update.message.reply_text(rpc_unavailable_text(e))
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
            lines.append(f"- <code>{html.escape(addr)}</code>  <code>{html.escape(short(label) or '-')}</code>")
        if len(added) > 30:
            lines.append(f"……还有 {len(added) - 30} 个，发 /list 查看")
    if existed:
        lines.append("\n<b>已存在/跳过：</b>")
        for addr, label in existed[:30]:
            lines.append(f"- <code>{html.escape(addr)}</code>  <code>{html.escape(short(label) or '-')}</code>")
        if len(existed) > 30:
            lines.append(f"……还有 {len(existed) - 30} 个")

    await reply_blocks(update.message, lines, sep="\n")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message:
        return

    rpc_lines = "\n".join(rpc_status_lines())
    try:
        latest = await run_chain_query(update, get_latest_block)
        chain_id = await run_chain_query(update, probe_chain_id)
    except Exception as e:
        detail = rpc_error_message(e)
        logger.error("cmd_status: 读取链上状态失败: %s", detail)
        await update.message.reply_text(
            "<b>机器人状态</b>\n"
            f"{rpc_lines}\n"
            f"❌ 读取链上状态失败（{html.escape(rpc_error_kind(e))}）：<code>{html.escape(detail)}</code>\n"
            f"{html.escape(rpc_failover_hint())}",
            parse_mode=ParseMode.HTML,
        )
        return

    count = enabled_count()
    pending = outbox_count()
    pending_line = f"待发送消息：<code>{pending}</code>（被 Telegram 限流等，排队补发中）\n" if pending else ""
    chain_note = "（BSC）" if chain_id == 56 else " ⚠️ 不是 BSC 主网"
    await update.message.reply_text(
        "<b>机器人状态</b>\n"
        f"{rpc_lines}\n"
        f"链：chainId <code>{chain_id}</code>{chain_note}\n"
        f"最新区块：<code>{latest}</code>\n"
        f"启用监控数量：<code>{count}</code>\n"
        f"{pending_line}"
        f"扫描间隔：<code>{SCAN_INTERVAL}s</code>\n"
        f"确认块：<code>{CONFIRMATIONS}</code>\n"
        f"区块分片：<code>{BLOCK_CHUNK}</code>\n"
        f"回扫区块：<code>{RESCAN_BLOCKS}</code>\n"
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
        latest = await run_chain_query(update, get_latest_block)
    except Exception as e:
        logger.error("cmd_stats: 获取最新区块失败: %s", rpc_error_message(e))
        await update.message.reply_text(rpc_unavailable_text(e))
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
        await update.message.reply_text("✅ 已开启管理员模式，仅管理员可 /add /del /import /pause /resume /remind。")
    elif arg in ("off", "0", "关"):
        set_admin_only(chat.id, False)
        await update.message.reply_text("✅ 已关闭管理员模式，所有人可操作。")
    else:
        current = "开启" if is_admin_only(chat.id) else "关闭"
        await update.message.reply_text(
            f"当前管理员模式：<b>{current}</b>\n\n"
            "用法：\n"
            "/admin on - 开启（仅管理员可 /add /del /import /pause /resume /remind）\n"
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
        label = html.escape(short(r.get("watcher_label")))
        token = html.escape(short(r.get("token_name")) or "未知")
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

    # 按条分成几条消息发：按字数硬切会切断 HTML 标签，Telegram 整条拒收（以前 16 条以上就没回复）
    await reply_blocks(update.message, lines)


async def cmd_upcoming(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    now = current_unix()
    records = get_upcoming_idos(update.effective_chat.id, now)
    if not records:
        await update.message.reply_text(
            "暂时没有即将开始或进行中的 IDO。\n（只统计本聊天推送过、解析到开始时间的 IDO，全部记录用 /history 查看）"
        )
        return
    await reply_blocks(update.message, render_upcoming(records, now))


async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _check_whitelist(update):
        return
    if not update.message or not update.effective_chat:
        return
    chat_id = update.effective_chat.id
    arg = (context.args[0].strip().lower() if context.args else "")
    if not arg:
        current = chat_remind_minutes(chat_id)
        await update.message.reply_text(
            f"当前聊天的 IDO 开始提醒：<b>{html.escape(remind_setting_text(current))}</b>\n\n"
            "用法：\n"
            "/remind 10 - 开始前 10 分钟和开始时各提醒一次（1～1440 分钟）\n"
            "/remind off - 不提醒\n"
            f"/remind on - 开启（{html.escape(remind_setting_text(REMIND_BEFORE_MINUTES or 10))}）\n\n"
            "提醒会回复在原推送下面；监控地址暂停或删除后，它的 IDO 不再提醒。",
            parse_mode=ParseMode.HTML,
        )
        return
    if not await check_admin(update):
        await update.message.reply_text("仅管理员可执行此操作。")
        return
    if arg in ("off", "0", "关"):
        minutes = 0
    elif arg in ("on", "开"):
        minutes = REMIND_BEFORE_MINUTES or 10
        if REMIND_BEFORE_MINUTES:
            # 回到默认设置（以后改了 REMIND_BEFORE_MINUTES 也跟着变）
            set_chat_remind(chat_id, None)
            await update.message.reply_text(f"✅ 已开启：{remind_setting_text(minutes)}。")
            return
    else:
        try:
            minutes = int(arg)
        except ValueError:
            minutes = -1
        if not 1 <= minutes <= 1440:
            await update.message.reply_text("用法：/remind 分钟数（1～1440）、/remind off 或 /remind on")
            return
    set_chat_remind(chat_id, minutes)
    await update.message.reply_text(f"✅ 已设置：{remind_setting_text(minutes)}。")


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
        ok, text, buttons = await run_chain_query(
            update, analyze_tx_match_for_chat, update.effective_chat.id, tx_hash, timeout=TX_COMMAND_TIMEOUT
        )
    except TransactionNotFound:
        await update.message.reply_text("找不到这笔交易：哈希可能不对，或者交易还没上链。")
        return
    except Exception as e:
        logger.error("checktx 失败 tx=%s err=%s", tx_hash, rpc_error_message(e))
        await update.message.reply_text(rpc_unavailable_text(e))
        return

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=buttons_markup(buttons),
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
        lines.append(f"\n⚠️ get_transaction 失败：{html.escape(rpc_error_message(e)[:100])}")
        lines.append("尝试原始 RPC 兜底...")
        try:
            resp = w3.provider.make_request("eth_getTransactionByHash", [tx_hash])
            tx = resp.get("result")
            if tx and isinstance(tx, dict):
                lines.append("✅ 原始 RPC 获取成功")
            else:
                lines.append("❌ 原始 RPC 返回空")
        except Exception as e2:
            lines.append(f"❌ 原始 RPC 也失败：{html.escape(rpc_error_message(e2)[:100])}")
    if not tx:
        return "\n".join(lines)

    raw_input = tx.get("input", "") if isinstance(tx, dict) else getattr(tx, "input", "")
    lines.append(f"\n<b>input_data 类型</b>：<code>{html.escape(type(raw_input).__name__)}</code>")
    lines.append(f"<b>input_data 长度</b>：<code>{len(raw_input)}</code>")

    # 转换为字符串
    if isinstance(raw_input, (bytes, bytearray)):
        input_data = hex0x(raw_input)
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
                lines.append(f"    get_code: ❌ 异常 {html.escape(rpc_error_message(e)[:80])}")
                continue
            # ERC20 检测
            try:
                ok, readable_name = _is_probable_erc20(addr)
                lines.append(f"    is_erc20: {'✅' if ok else '❌'}，name={html.escape(str(readable_name))}")
            except Exception as e:
                lines.append(f"    is_erc20: ❌ 异常 {html.escape(rpc_error_message(e)[:80])}")
            # 额外尝试 name()
            try:
                name = _call_string_method(addr, _selector("name()"))
                lines.append(f"    name(): <code>{html.escape(str(name))}</code>")
            except Exception as e:
                lines.append(f"    name(): ❌ {html.escape(rpc_error_message(e)[:60])}")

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
        lines.append(f"❌ 失败：{html.escape(rpc_error_message(e)[:80])}")

    # 5) IDO 合约 getter 检测
    lines.append("\n<b>--- extract_ido_extra_info ---</b>")
    # 从 receipt 找 IDO 地址
    try:
        receipt = get_receipt(tx_hash)
        ido_address = None
        for lg in receipt.get("logs", []):
            topics = lg.get("topics", [])
            if topics and hex0x(topics[0]) == NEW_IDO_TOPIC:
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
                lines.append(f"  ❌ 查询失败：{html.escape(rpc_error_message(e)[:80])}")
        else:
            lines.append("未找到 NewIDOContract 事件")
    except Exception as e:
        lines.append(f"❌ receipt 获取失败：{html.escape(rpc_error_message(e)[:80])}")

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
        text = await run_chain_query(update, debug_tx_parsing, tx_hash, timeout=TX_COMMAND_TIMEOUT)
    except Exception as e:
        logger.error("debugtx 失败 tx=%s err=%s", tx_hash, rpc_error_message(e))
        await update.message.reply_text(f"调试失败：{rpc_error_message(e)}")
        return
    # 超长时按行分成几条发（每行的标签都是完整的，不会切断）
    await reply_blocks(update.message, text.split("\n"), sep="\n")


# =========================
# 后台扫描任务
# =========================
async def fetch_ido_details(ido_address: str, tx_hash: str) -> dict:
    """命中后补全通知内容：同交易的 OwnershipTransferred、创建参数里的代币 / 时间，IDO 合约 getter 兜底。"""
    ownership_changes: List[Tuple[str, str]] = []
    token_address: Optional[str] = None
    token_name: Optional[str] = None
    start_ts: Optional[int] = None
    end_ts: Optional[int] = None
    input_addresses: List[Tuple[int, str, Optional[str]]] = []
    try:
        receipt = await asyncio.to_thread(get_receipt, tx_hash)
        ownership_changes = parse_ownership_transfers_from_receipt(receipt, ido_address)
    except Exception as e:
        logger.warning("receipt 解析失败 tx=%s err=%s", tx_hash, rpc_error_message(e))
    try:
        token_address, token_name, start_ts, end_ts, input_addresses = await asyncio.to_thread(
            extract_tx_extra_info, tx_hash
        )
    except Exception as e:
        logger.warning("tx input 解析失败 tx=%s err=%s", tx_hash, rpc_error_message(e))
    try:
        from_ido = await asyncio.to_thread(extract_ido_extra_info, ido_address)
        token_address, token_name, start_ts, end_ts = merge_extra_info(
            (token_address, token_name, start_ts, end_ts),
            from_ido,
        )
    except Exception as e:
        logger.warning("ido getter 解析失败 ido=%s tx=%s err=%s", ido_address, tx_hash, rpc_error_message(e))
    return {
        "ownership_changes": ownership_changes,
        "token_address": token_address,
        "token_name": token_name,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "input_addresses": input_addresses,
    }


def queue_alert(
    watcher: Watcher,
    ido_address: str,
    tx_hash: str,
    block_number: int,
    log_index: int,
    details: dict,
) -> bool:
    """生成推送内容，和「已处理」、历史记录一起存库，放进待发送队列。已经处理过的返回 False。"""
    text = render_notify_message(
        watcher=watcher,
        ido_address=ido_address,
        tx_hash=tx_hash,
        block_number=block_number,
        **details,
    )
    buttons = alert_buttons(tx_hash, details.get("token_address"))
    if not record_alert(watcher, ido_address, tx_hash, block_number, log_index, details, text, buttons):
        return False
    logger.info("发现新 IDO: factory=%s ido=%s tx=%s chat=%s", watcher.address, ido_address, tx_hash, watcher.chat_id)
    return True


# =========================
# 待发送队列：推送 / 提醒先存库，再一条条发
# =========================
_KIND_NAMES = {"alert": "推送", "remind": "提醒"}
_chat_hold: Dict[int, float] = {}  # 被 Telegram 限流的聊天：这个时间（time.time()）之前先不发
_draining = False


def retry_after_seconds(err: RetryAfter) -> float:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # PTB 22 读 retry_after 会提示以后改成 timedelta
        value = err.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


async def send_outbox_row(application: Application, row: sqlite3.Row) -> bool:
    """
    发一条待发消息，返回要不要马上再发一次（群升级转到新 ID、去掉被拒的按钮后是 True）。
    每种结果都会让这条消息离开「马上要发」的状态（发出 / 丢弃 / 推迟 / 转到新群），不会原地打转：
    - 发出去：从队列删掉；推送记下消息 ID，之后的提醒回复在它下面
    - Telegram 限流（429）：这个聊天按要求等一会儿再发，别的聊天照发
    - 群升级成超级群：监控、历史、待发消息都转到新 ID，下一轮发到新群
    - 机器人被踢出群 / 被用户屏蔽 / 聊天不存在：这个聊天的待发消息都丢掉
    - Telegram 拒收这一条：带按钮的先去掉按钮重发；还不行（格式等问题，重发也没用）就丢掉这一条
    - 网络错误等：5 秒、10 秒、20 秒……后重发，过期（推送 24 小时，提醒过了开始时间）就不发了
    """
    chat_id = row["chat_id"]
    kind = _KIND_NAMES.get(row["kind"], row["kind"])
    if row["expires_at"] and row["expires_at"] < time.time():
        outbox_delete(row["id"])
        logger.warning("%s过期没发出去，不再发送：chat=%s 已重试 %d 次 %s", kind, chat_id, row["attempts"], row["last_error"] or "")
        return False
    reply_to = None
    if row["kind"] == "remind" and row["history_id"]:
        reply_to = history_message_id(row["history_id"])
    try:
        msg = await application.bot.send_message(
            chat_id=chat_id,
            text=row["text"],
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=buttons_markup(row["buttons"]),
            reply_parameters=ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
            if reply_to
            else None,
        )
    except RetryAfter as e:
        wait = retry_after_seconds(e) + 1
        _chat_hold[chat_id] = time.time() + wait
        logger.warning("Telegram 限流：chat %s 要等 %.0f 秒，%s排队稍后再发", chat_id, wait, kind)
        return False
    except ChatMigrated as e:
        moved = migrate_chat(chat_id, e.new_chat_id)
        logger.warning("群 %s 已升级为超级群 %s：%d 个监控地址和待发消息已转到新群", chat_id, e.new_chat_id, moved)
        return True
    except Forbidden as e:
        dropped = outbox_drop_chat(chat_id)
        logger.warning("没法给 chat %s 发消息（%s），丢弃这个聊天的 %d 条待发消息", chat_id, e, dropped)
        return False
    except BadRequest as e:
        if "chat not found" in str(e).lower():
            dropped = outbox_drop_chat(chat_id)
            logger.warning("chat %s 不存在（%s），丢弃这个聊天的 %d 条待发消息", chat_id, e, dropped)
        elif row["buttons"]:
            # 可能是按钮的问题（比如 BSCSCAN_TX 填的不是 https 链接）：去掉按钮马上重发，不能因为按钮丢了推送
            outbox_strip_buttons(row["id"])
            logger.warning("Telegram 拒收这条%s（%s），去掉按钮重发：chat=%s", kind, e, chat_id)
            return True
        else:
            outbox_delete(row["id"])
            logger.error("Telegram 拒收这条%s（重发也没用，丢弃）：chat=%s err=%s", kind, chat_id, e)
        return False
    except Exception as e:
        attempts = row["attempts"] + 1
        delay = min(OUTBOX_RETRY_BASE * 2 ** (attempts - 1), OUTBOX_RETRY_MAX)
        outbox_retry_later(row["id"], attempts, time.time() + delay, redact(e)[:300])
        logger.warning("%s发送失败（第 %d 次），%d 秒后重发：chat=%s err=%s", kind, attempts, delay, chat_id, e)
        return False
    outbox_delete(row["id"])
    message_id = getattr(msg, "message_id", None)
    if row["kind"] == "alert" and row["history_id"] and message_id:
        set_history_message_id(row["history_id"], message_id)
    return False


async def drain_outbox(application: Application) -> None:
    """
    把待发送队列里现在能发的都发出去：同一个聊天按入队顺序一条条发，不同聊天轮流发、互不耽误。
    同一时间只有一个在发：另一个调用直接返回，正在发的这个会接着把新入队的也发掉。
    """
    global _draining
    if _draining:
        return
    _draining = True
    # 这一轮每条消息处理过几次：正常只处理一次（万一还排在最前面，留到下一轮，不在这里死循环）；
    # 群升级转到新 ID 的可以马上再发（最多 3 次）
    handled: Dict[int, int] = {}
    again: set = set()
    try:
        while True:
            now = time.time()
            heads = [
                r for r in outbox_heads()
                if (r["id"] not in handled or (r["id"] in again and handled[r["id"]] < 3))
                and r["next_try_at"] <= now
                and _chat_hold.get(r["chat_id"], 0) <= now
            ]
            if not heads:
                return
            for row in heads:
                handled[row["id"]] = handled.get(row["id"], 0) + 1
                again.discard(row["id"])
                if await send_outbox_row(application, row):
                    again.add(row["id"])
    finally:
        _draining = False


def kick_outbox(application: Application) -> None:
    """有新消息入队：在后台马上开始发，不耽误扫描。"""
    application.create_task(drain_outbox(application), name="drain_outbox")


async def outbox_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """定时看一眼：限流 / 网络错误后推迟的消息到时间了就发。"""
    if not _draining and outbox_count():
        kick_outbox(context.application)


# =========================
# IDO 开始提醒
# =========================
async def check_reminders(application: Application) -> int:
    """到时间的提醒放进待发送队列：开始前 N 分钟（每个聊天可用 /remind 改）、开始时各一次。返回入队数。"""
    now = current_unix()
    finish_reminders_before(now)
    queued = 0
    for row in due_reminders(now):
        minutes = REMIND_BEFORE_MINUTES if row["chat_remind"] is None else max(int(row["chat_remind"]), 0)
        if minutes <= 0:
            continue  # 这个聊天关了提醒
        start_ts = row["start_ts"]
        buttons = alert_buttons(row["tx_hash"], row["token_address"])
        if now >= start_ts:
            queue_reminder(row, 2, render_reminder(row, True, now), buttons, start_ts + REMIND_START_GRACE)
            queued += 1
        elif row["remind_stage"] == 0 and now >= start_ts - minutes * 60:
            queue_reminder(row, 1, render_reminder(row, False, now), buttons, start_ts)
            queued += 1
    if queued:
        logger.info("IDO 开始提醒：%d 条入队", queued)
        kick_outbox(application)
    return queued


async def reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await check_reminders(context.application)


def catchup_floor(safe_latest: int) -> Optional[int]:
    """补积压最早补到哪块（更早的跳过）；None = 不限制。"""
    if not MAX_CATCHUP_BLOCKS:
        return None
    limit = MAX_CATCHUP_BLOCKS
    if DEFAULT_LOOKBACK:
        # 新加的地址本来就要往回补 DEFAULT_LOOKBACK 块（再留些余量），这段不能当积压跳过
        limit = max(limit, DEFAULT_LOOKBACK + LIVE_LAG_BLOCKS)
    return safe_latest - limit + 1


def scan_start_block(watcher: Watcher, safe_latest: int) -> Tuple[int, bool]:
    """
    这个监控本轮从哪块开始扫，以及是不是跳过了积压：
    - 平时：游标 + 1，再往回多扫 RESCAN_BLOCKS 块（补公共 RPC 偶尔漏掉的日志），但不早于它的起点 scan_floor
    - 落后超过 MAX_CATCHUP_BLOCKS：只补最近 MAX_CATCHUP_BLOCKS 块，更早的积压跳过
    """
    start = watcher.last_scanned_block + 1
    floor = catchup_floor(safe_latest)
    if floor is not None and start < floor:
        return floor, True
    return max(start - RESCAN_BLOCKS, watcher.scan_floor + 1, 0), False


async def push_new_idos(
    application: Application, logs: list, active: List[Watcher], scan_from: Dict[int, int]
) -> None:
    """处理一段 eth_getLogs 的结果：按区块顺序推送给监控这个工厂的聊天（已推送过的跳过）。"""
    events = []
    queued = 0
    for log in logs:
        try:
            ido_address, tx_hash, block_number, log_index = parse_new_ido_log(log)
            emitter = str(log["address"]).lower()
        except Exception as e:
            # 单条日志格式不对（比如 blockNumber 为空）只跳过这一条，不影响同一段里的其他日志和游标
            logger.warning("NewIDOContract 日志解析失败，跳过: %s log=%s", e, str(log)[:300])
            continue
        events.append((block_number, log_index, emitter, ido_address, tx_hash))

    for block_number, log_index, emitter, ido_address, tx_hash in sorted(events):
        targets = [
            w
            for w in active
            if w.address_lc == emitter
            and block_number >= scan_from[w.id]
            and not is_processed(w.id, tx_hash, log_index)
        ]
        if not targets:
            continue
        # 同一个工厂可能被多个聊天监控：详情只查一次，各自推送
        details = await fetch_ido_details(ido_address, tx_hash)
        for watcher in targets:
            try:
                queued += queue_alert(watcher, ido_address, tx_hash, block_number, log_index, details)
            except Exception as e:
                logger.exception("处理日志失败 watcher=%s err=%s", watcher.address, e)
    if queued:
        # 先存库再发：发送失败（Telegram 限流、群升级、网络抖动）会排队重发，不会丢
        kick_outbox(application)


async def scan_watchers(
    application: Application,
    watchers: List[Watcher],
    safe_latest: int,
    deadline: Optional[float] = None,
) -> bool:
    """
    把这些监控扫到 safe_latest：所有地址合并成一次 eth_getLogs（address 传数组），请求数不随地址数增加。
    RPC 出错返回 False：停在这里，游标停在已扫完的位置，下一轮接着扫（连续出错会自动换 RPC）。
    到了 deadline（time.monotonic()）也先停下、返回 True，剩下的下一轮接着补（每轮至少扫一段）。
    """
    scan_from: Dict[int, int] = {}
    skipped: Dict[int, int] = {}  # 跳过了积压的监控 → 从哪块开始补；第一段扫成功后才写库、打日志
    for w in watchers:
        scan_from[w.id], skip = scan_start_block(w, safe_latest)
        if skip:
            skipped[w.id] = scan_from[w.id]

    start_block = min(scan_from.values())
    chunks = 0
    while start_block <= safe_latest:
        if deadline is not None and chunks and time.monotonic() >= deadline:
            return True
        end_block = min(start_block + BLOCK_CHUNK - 1, safe_latest)
        active = [w for w in watchers if scan_from[w.id] <= end_block]
        addresses = sorted({w.address for w in active})
        try:
            logs = await asyncio.to_thread(get_new_ido_logs, addresses, start_block, end_block)
        except Exception as e:
            await note_rpc_failure(f"eth_getLogs {start_block}-{end_block}", e)
            return False
        chunks += 1

        await push_new_idos(application, logs, active, scan_from)

        for w in active:
            if end_block <= w.last_scanned_block:
                continue
            if w.id in skipped:
                from_block = skipped.pop(w.id)
                logger.warning(
                    "监控 %s（chat %s）落后 %d 块，超过 MAX_CATCHUP_BLOCKS=%d：跳过区块 %d-%d 的积压，从区块 %d 开始补扫",
                    w.address,
                    w.chat_id,
                    safe_latest - w.last_scanned_block,
                    MAX_CATCHUP_BLOCKS,
                    w.last_scanned_block + 1,
                    from_block - 1,
                    from_block,
                )
                update_last_scanned_block(w.id, end_block, scan_floor=from_block - 1)
            else:
                update_last_scanned_block(w.id, end_block)
            w.last_scanned_block = end_block
        start_block = end_block + 1
    return True


async def scan_once(application: Application) -> None:
    # 当前 RPC 没核对过（启动时都连不上）就先核对：填错链 / 不支持 eth_getLogs 的 RPC 不拿来扫描
    try:
        await asyncio.to_thread(ensure_rpc_verified)
    except Exception as e:
        await note_rpc_failure("检查 RPC", e)
        return
    # 每轮都先读最新区块：既是扫描上限，也是 RPC 健康检查（没有监控地址时也照样检查，坏了能及时切换）
    try:
        latest = await asyncio.to_thread(scan_latest_block)
    except Exception as e:
        await note_rpc_failure("读取最新区块", e)
        return

    safe_latest = latest - CONFIRMATIONS
    pending = [w for w in get_enabled_watchers() if w.last_scanned_block < safe_latest]
    # 先扫接近链头的（几次请求），再补落后多的（每轮限时）：补积压慢或出错都不耽误其他地址的实时推送
    live = [w for w in pending if safe_latest - w.last_scanned_block <= LIVE_LAG_BLOCKS]
    backlog = [w for w in pending if safe_latest - w.last_scanned_block > LIVE_LAG_BLOCKS]
    if live and not await scan_watchers(application, live, safe_latest):
        return
    if backlog and not await scan_watchers(
        application, backlog, safe_latest, deadline=time.monotonic() + CATCHUP_SECONDS_PER_ROUND
    ):
        return

    note_rpc_ok()
    await maybe_switch_back(latest)


async def scan_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await scan_once(context.application)


# =========================
# 启动
# =========================
async def on_chat_migrated(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """普通群升级成超级群（chat_id 会变）：Telegram 会在新旧两个群各发一条通知，收到就把数据转到新 ID。"""
    msg = update.effective_message
    if not msg:
        return
    if msg.migrate_to_chat_id:
        old_id, new_id = msg.chat.id, msg.migrate_to_chat_id
    elif msg.migrate_from_chat_id:
        old_id, new_id = msg.migrate_from_chat_id, msg.chat.id
    else:
        return
    moved = migrate_chat(old_id, new_id)
    if moved:
        logger.info("群 %s 已升级为超级群 %s：%d 个监控地址已转到新群", old_id, new_id, moved)
    kick_outbox(context.application)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """统一兜底：命令出错时告诉用户（以前出错就没有任何回复），详细报错打码后写日志。"""
    err = context.error
    if update is None and isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        # 拉取消息时偶发的网络错误，PTB 会自己重试
        logger.warning("Telegram 网络错误（会自动重试）：%s", err)
        return
    logger.error("处理出错: %s", err, exc_info=err)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("⚠️ 出错了，请稍后再试。")
        except Exception:
            pass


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
        BotCommand("upcoming", "即将开始 / 进行中的 IDO"),
        BotCommand("history", "查看 IDO 历史记录"),
        BotCommand("remind", "开始提醒设置"),
        BotCommand("checktx", "检查交易是否命中"),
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
    app.add_handler(CommandHandler("debugtx", cmd_debugtx))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("cleanup", cmd_cleanup))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("upcoming", cmd_upcoming))
    app.add_handler(CommandHandler("remind", cmd_remind))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_chat_migrated))
    app.add_error_handler(on_error)

    # 周期扫描
    app.job_queue.run_repeating(scan_job, interval=SCAN_INTERVAL, first=3)
    # 待发送队列（限流 / 网络错误后推迟的消息）、IDO 开始提醒
    app.job_queue.run_repeating(outbox_job, interval=OUTBOX_INTERVAL, first=1)
    app.job_queue.run_repeating(reminder_job, interval=REMIND_CHECK_SECONDS, first=5)
    return app


def main() -> None:
    logger.info("初始化数据库... path=%s", DB_PATH)
    init_db()
    cleaned = cleanup_old_events()
    if cleaned:
        logger.info("启动清理：删除 %d 条孤儿记录", cleaned)
    # 按顺序挑第一个能用的 RPC（chainId 56、支持 eth_getLogs）：BSC_RPC_URL 的 Key 被停用 / 额度用完 / 宕机 /
    # 填错链时自动换兜底，不会直接退出
    picked = pick_working_rpc()
    logger.info(
        "RPC: %s%s",
        current_rpc_label(),
        f"（共 {len(RPC_URLS)} 个，出错自动切换）" if len(RPC_URLS) > 1 else "",
    )
    if picked is None:
        logger.warning("RPC 暂时都不能用，扫描时会持续重试、轮换（检查通过之前不会扫描）")
    else:
        logger.info("chainId: %s（BSC 主网）", BSC_CHAIN_ID)
    logger.info(
        "机器人启动中... 扫描间隔=%ss 确认块=%s 区块分片=%s 回扫=%s 开始提醒=%s",
        SCAN_INTERVAL,
        CONFIRMATIONS,
        BLOCK_CHUNK,
        RESCAN_BLOCKS,
        remind_setting_text(REMIND_BEFORE_MINUTES),
    )
    pending = outbox_count()
    if pending:
        logger.info("待发送队列里还有 %d 条消息，启动后接着发", pending)
    app = build_app()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
