#!/usr/bin/env python3
"""Poll McDonald's query-order until payment completes or terminal; POST webhook.

Runs on Grok Bot box after create-order enters awaiting-payment. No secrets in repo.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import http.client
import json
import logging
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

MCP_HOST = "mcp.mcd.cn"
MCP_PATH = "/"
MCP_TIMEOUT_SEC = 60
DEFAULT_TOKEN_PATH = "/home/box/.config/mcp-secrets/mcd_token"
DEFAULT_WEBHOOK_URL = (
    "https://api2.cursor.sh/automations/webhook/ed05a614-e2d7-55fb-b735-c115f3db0fed"
)
DEFAULT_INTERVAL_SEC = 300
DEFAULT_MAX_RUNTIME_SEC = 3600
DEFAULT_EXPIRE_GRACE_SEC = 120
DEFAULT_WEBHOOK_RETRIES = 5
DEFAULT_STATE_DIR = Path("/tmp/mcd-pay-poll-locks")
TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_WEBHOOK_FAILED = 3
EXIT_ALREADY_RUNNING = 4

PENDING_STATUSES = frozenset(
    {
        "待支付",
        "待付款",
        "未支付",
        "等待支付",
        "待用户支付",
        "支付中",
    }
)
SUCCESS_STATUSES = frozenset(
    {
        "已支付",
        "支付成功",
        "已完成",
        "配餐中",
        "待取餐",
        "制作中",
        "已取餐",
        "配送中",
        "已送达",
        "准备中",
        "餐厅已确认",
        "餐厅确认中",
        "已评价",
    }
)
FAILURE_STATUSES = frozenset(
    {
        "已取消",
        "取消",
        "已关闭",
        "关闭",
        "支付失败",
        "已过期",
        "订单关闭",
        "交易关闭",
        "超时未支付",
        "已超时",
    }
)

# 仅用于终态判定；不得把未映射的数字 status 写入 webhook orderStatus。
KNOWN_STATUS_CODES: dict[str, str] = {
    "33": "配餐中",
    "40": "待支付",
}

TerminalKind = Literal["pending", "success", "failure", "unknown"]


def _order_suffix(order_id: str, n: int = 6) -> str:
    oid = order_id.strip()
    return oid[-n:] if len(oid) >= n else oid


def load_mcd_token() -> str:
    token = os.environ.get("MCD_AUTH_TOKEN", "").strip()
    if token:
        return token
    path = Path(os.environ.get("MCD_TOKEN_PATH", DEFAULT_TOKEN_PATH))
    if not path.is_file():
        raise SystemExit(
            "missing McDonald's token: set MCD_AUTH_TOKEN or MCD_TOKEN_PATH file"
        )
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit(f"empty token file: {path}")
    return token


def load_webhook_config() -> tuple[str, str]:
    url = os.environ.get("MCD_PAY_POLL_WEBHOOK_URL", DEFAULT_WEBHOOK_URL).strip()
    secret = (
        os.environ.get("MCD_PAY_POLL_WEBHOOK_SECRET", "").strip()
        or os.environ.get("ROUTINE_WEBHOOK_SECRET_ED05A614E2D7", "").strip()
    )
    if not secret:
        raise SystemExit(
            "missing webhook secret: set MCD_PAY_POLL_WEBHOOK_SECRET or "
            "ROUTINE_WEBHOOK_SECRET_ED05A614E2D7"
        )
    return url, secret


def parse_shanghai_time(raw: str | None) -> dt.datetime | None:
    """Parse CLI or API time: YYYY-MM-DD HH:MM:SS, ISO with offset, etc."""
    if not raw:
        return None
    v = raw.strip()
    if not v:
        return None
    try:
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(v.replace("/", "-"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y%m%d%H%M%S"):
            try:
                parsed = dt.datetime.strptime(v, fmt)
                break
            except ValueError:
                continue
        else:
            if v.isdigit() and len(v) in (10, 13):
                ts = int(v) / (1000 if len(v) == 13 else 1)
                return dt.datetime.fromtimestamp(ts, TZ_SHANGHAI)
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ_SHANGHAI)
    return parsed.astimezone(TZ_SHANGHAI)


def order_status_text_from_data(data: dict[str, Any]) -> str:
    """Chinese orderStatus for classification; never fall back to raw numeric status."""
    os_field = data.get("orderStatus")
    if isinstance(os_field, str) and os_field.strip():
        return os_field.strip()
    code = data.get("status")
    if code is not None:
        mapped = KNOWN_STATUS_CODES.get(str(code).strip())
        if mapped:
            return mapped
    return ""


def webhook_order_status_from_data(data: dict[str, Any]) -> str:
    """Webhook field: API orderStatus only (empty if absent); not numeric status."""
    os_field = data.get("orderStatus")
    if isinstance(os_field, str) and os_field.strip():
        return os_field.strip()
    if os_field is not None and not isinstance(os_field, str):
        text = str(os_field).strip()
        if text and not text.isdigit():
            return text
    return ""


def classify_order_status(status: str) -> TerminalKind:
    s = (status or "").strip()
    if not s:
        return "pending"
    if s in PENDING_STATUSES:
        return "pending"
    if s in SUCCESS_STATUSES:
        return "success"
    if s in FAILURE_STATUSES:
        return "failure"
    if any(k in s for k in ("待支付", "待付款", "未支付")):
        return "pending"
    if any(k in s for k in ("取消", "关闭", "失败", "过期", "超时")):
        return "failure"
    if any(
        k in s
        for k in ("已支付", "支付成功", "配餐", "制作", "取餐", "配送", "送达", "完成", "评价")
    ):
        return "success"
    return "unknown"


def _parse_http_body(status: int, body: bytes, ctype: str | None) -> Any:
    if status == 202 and not body:
        return None
    text = body.decode("utf-8", "replace")
    if ctype and "text/event-stream" in ctype:
        chunks: list[str] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                chunks.append(line[5:].strip())
        for chunk in reversed(chunks):
            try:
                return json.loads(chunk)
            except json.JSONDecodeError:
                continue
        if chunks:
            text = chunks[-1]
    if not text.strip():
        return None
    return json.loads(text)


class McdStreamableHttpClient:
    """Direct Streamable HTTP to https://mcp.mcd.cn (Bearer token only)."""

    def __init__(self, token: str) -> None:
        self._token = token
        self._conn: http.client.HTTPSConnection | None = None
        self._session_id: str | None = None
        self._next_id = 1
        self._initialized = False

    def _connect(self) -> http.client.HTTPSConnection:
        if self._conn is None:
            self._conn = http.client.HTTPSConnection(
                MCP_HOST, timeout=MCP_TIMEOUT_SEC, context=ssl.create_default_context()
            )
        return self._conn

    def _close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _post_jsonrpc(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Connection": "keep-alive",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                conn = self._connect()
                conn.request("POST", MCP_PATH, body=raw, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                sid = resp.getheader("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                ctype = resp.getheader("Content-Type")
                if resp.status in (401, 403):
                    raise RuntimeError(f"mcp auth rejected http {resp.status}")
                if resp.status >= 500:
                    raise RuntimeError(f"mcp http {resp.status}")
                parsed = _parse_http_body(resp.status, body, ctype)
                if parsed is None:
                    return None
                if "error" in parsed:
                    err = parsed["error"]
                    raise RuntimeError(
                        f"mcp error {err.get('code')}: {err.get('message')}"
                    )
                return parsed
            except (http.client.HTTPException, OSError, TimeoutError, json.JSONDecodeError) as exc:
                last_exc = exc
                self._close()
                if attempt == 0:
                    continue
                raise
        raise last_exc or RuntimeError("mcp request failed")

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        return self._post_jsonrpc(msg)

    def ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcd-pay-poll", "version": "1.0"},
            },
        )
        try:
            self._post_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                }
            )
        except RuntimeError:
            pass
        self._initialized = True

    def query_order(self, order_id: str) -> dict[str, Any]:
        self.ensure_initialized()
        try:
            resp = self._rpc(
                "tools/call",
                {"name": "query-order", "arguments": {"orderId": order_id}},
            )
        except RuntimeError:
            self._initialized = False
            self._session_id = None
            self.ensure_initialized()
            resp = self._rpc(
                "tools/call",
                {"name": "query-order", "arguments": {"orderId": order_id}},
            )
        if not resp or "result" not in resp:
            raise RuntimeError("query-order: empty MCP result")
        return resp["result"]


class OsStdioReader:
    """Read MCP stdio frames via os.read + select on FD (no BufferedIO deadlock)."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stdout is None:
            raise RuntimeError("stdio mcp: missing stdout pipe")
        self._fd = proc.stdout.fileno()
        self._buf = bytearray()

    def _try_parse_frame(self) -> tuple[dict[str, Any] | None, int]:
        """Return (message, bytes_consumed). Zero consumed until a full frame is present."""
        buf = self._buf
        if not buf:
            return None, 0
        if buf[:1] == b"{":  # single-line JSON (no Content-Length)
            nl = buf.find(b"\n")
            if nl < 0:
                return None, 0
            line = bytes(buf[:nl]).strip()
            try:
                msg = json.loads(line.decode("utf-8"))
            except json.JSONDecodeError:
                return None, 0
            return msg, nl + 1
        sep = buf.find(b"\r\n\r\n")
        if sep < 0:
            return None, 0
        header_text = bytes(buf[:sep]).decode("utf-8", "replace")
        length: int | None = None
        for raw in header_text.split("\r\n"):
            if raw.lower().startswith("content-length:"):
                length = int(raw.split(":", 1)[1].strip())
                break
        if length is None:
            return None, 0
        body_start = sep + 4
        total = body_start + length
        if len(buf) < total:
            return None, 0
        body = bytes(buf[body_start:total])
        msg = json.loads(body.decode("utf-8"))
        return msg, total

    def read_json_message(self, deadline: float) -> dict[str, Any] | None:
        """Read one complete frame; partial data stays in the buffer on timeout."""
        while True:
            parsed, consumed = self._try_parse_frame()
            if parsed is not None and consumed > 0:
                del self._buf[:consumed]
                return parsed
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("stdio mcp read timeout")
            try:
                self._fill(remaining)
            except EOFError:
                return None

    def _fill(self, timeout: float) -> None:
        if timeout <= 0:
            raise TimeoutError("stdio mcp read timeout")
        ready, _, _ = select.select([self._fd], [], [], timeout)
        if not ready:
            raise TimeoutError("stdio mcp read timeout")
        chunk = os.read(self._fd, 65536)
        if not chunk:
            raise EOFError("stdio mcp EOF")
        self._buf.extend(chunk)


class McdStdioCmdClient:
    """Optional: delegate to MCD_MCP_CMD (stdio MCP host) via minimal JSON-RPC."""

    def __init__(self, cmd: str) -> None:
        self._cmd = cmd
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: OsStdioReader | None = None
        self._next_id = 1
        self._initialized = False

    def _start(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is not None:
            self._initialized = False
            self._proc = None
            self._reader = None
        if self._proc is None:
            self._proc = subprocess.Popen(
                self._cmd,
                shell=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            self._reader = OsStdioReader(self._proc)
        assert self._proc.stdin is not None and self._reader is not None
        return self._proc

    def _write(self, obj: dict[str, Any]) -> None:
        proc = self._start()
        assert proc.stdin is not None
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        proc.stdin.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
        proc.stdin.flush()

    def _reset_stdio(self) -> None:
        proc = self._proc
        self._proc = None
        self._reader = None
        self._initialized = False
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _read(self, timeout: float) -> dict[str, Any] | None:
        self._start()
        assert self._reader is not None
        deadline = time.monotonic() + timeout
        try:
            return self._reader.read_json_message(deadline)
        except (TimeoutError, json.JSONDecodeError):
            self._reset_stdio()
            raise

    def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        io_timeout: float = MCP_TIMEOUT_SEC,
    ) -> dict[str, Any] | None:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)
        while True:
            try:
                parsed = self._read(io_timeout)
            except TimeoutError as exc:
                raise RuntimeError("stdio mcp: read timeout") from exc
            if parsed is None:
                raise RuntimeError("stdio mcp: unexpected EOF")
            if parsed.get("id") == req_id:
                if "error" in parsed:
                    err = parsed["error"]
                    raise RuntimeError(
                        f"mcp error {err.get('code')}: {err.get('message')}"
                    )
                return parsed

    def ensure_initialized(self, io_timeout: float = MCP_TIMEOUT_SEC) -> None:
        if self._initialized:
            return
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcd-pay-poll", "version": "1.0"},
            },
            io_timeout=io_timeout,
        )
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    def query_order(self, order_id: str, *, io_timeout: float = MCP_TIMEOUT_SEC) -> dict[str, Any]:
        self.ensure_initialized(io_timeout=io_timeout)
        resp = self._rpc(
            "tools/call",
            {"name": "query-order", "arguments": {"orderId": order_id}},
            io_timeout=io_timeout,
        )
        if not resp or "result" not in resp:
            raise RuntimeError("query-order: empty MCP result")
        return resp["result"]


def _unwrap_tool_payload(mcp_result: dict[str, Any]) -> dict[str, Any]:
    if "structuredContent" in mcp_result and isinstance(
        mcp_result["structuredContent"], dict
    ):
        return mcp_result["structuredContent"]
    content = mcp_result.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if isinstance(text, str):
                for match in re.finditer(r"\{.*\}", text, flags=re.S):
                    try:
                        cand = json.loads(match.group(0))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(cand, dict) and (
                        "data" in cand or "orderStatus" in cand
                    ):
                        return cand
    if isinstance(mcp_result.get("data"), dict):
        return mcp_result
    raise RuntimeError("query-order: unrecognized MCP result shape")


def extract_order_data(upstream: dict[str, Any]) -> dict[str, Any]:
    raw_data = upstream.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else upstream
    if isinstance(data.get("orderDetail"), dict) and "orderStatus" not in data:
        detail = data["orderDetail"]
        if isinstance(detail, dict):
            merged = dict(detail)
            for key, val in data.items():
                if key != "orderDetail" and key not in merged:
                    merged[key] = val
            data = merged
    return data


def extract_order_fields(
    upstream: dict[str, Any],
    order_id: str,
    expire_pay_time_cli: str,
) -> dict[str, str]:
    data = extract_order_data(upstream)
    trace = ""
    if isinstance(upstream.get("traceId"), str):
        trace = upstream["traceId"]
    elif isinstance(data.get("traceId"), str):
        trace = data["traceId"]

    def pick(key: str) -> str:
        val = data.get(key)
        if val is None and key in upstream:
            val = upstream.get(key)
        if val is None:
            return ""
        return str(val)

    expire = pick("expirePayTime") or expire_pay_time_cli or ""

    return {
        "orderId": pick("orderId") or order_id,
        "orderStatus": webhook_order_status_from_data(data),
        "pickupCode": pick("pickupCode"),
        "realTotalAmount": pick("realTotalAmount"),
        "expectPickUpTime": pick("expectPickUpTime"),
        "expirePayTime": expire,
        "traceId": trace,
    }


def build_webhook_body(
    fields: dict[str, str], order_status_override: str | None = None
) -> dict[str, str]:
    status = (
        order_status_override
        if order_status_override is not None
        else fields["orderStatus"]
    )
    return {
        "source": "mcd-pay-poll",
        "orderId": fields["orderId"],
        "orderStatus": status,
        "pickupCode": fields["pickupCode"],
        "realTotalAmount": fields["realTotalAmount"],
        "expectPickUpTime": fields["expectPickUpTime"],
        "expirePayTime": fields["expirePayTime"],
        "traceId": fields["traceId"],
    }


def post_webhook_once(
    url: str, secret: str, body: dict[str, str], timeout: int = 60
) -> tuple[bool, str]:
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.getcode()
            if 200 <= code < 300:
                return True, f"HTTP {code}"
            return False, f"HTTP {code}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, socket.timeout) as exc:
        return False, f"transport {type(exc).__name__}"


def post_webhook_with_retries(
    url: str,
    secret: str,
    body: dict[str, str],
    log: logging.Logger,
    retries: int,
) -> bool:
    for attempt in range(1, retries + 1):
        ok, detail = post_webhook_once(url, secret, body)
        log.info("webhook attempt=%s ok=%s %s", attempt, ok, detail)
        if ok:
            return True
        if attempt < retries:
            time.sleep(min(60, 5 * attempt))
    return False


def acquire_lock(state_dir: Path, order_id: str) -> Any | None:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"{order_id}.lock"
    fh = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def release_lock(lock: Any | None) -> None:
    if lock is None:
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    except OSError:
        pass


McpClient = McdStreamableHttpClient | McdStdioCmdClient


def make_mcp_client(token: str) -> McpClient:
    cmd = os.environ.get("MCD_MCP_CMD", "").strip()
    if cmd:
        return McdStdioCmdClient(cmd)
    return McdStreamableHttpClient(token)


def query_order_mcp(client: McpClient, order_id: str, *, io_timeout: float) -> dict[str, Any]:
    if isinstance(client, McdStdioCmdClient):
        return client.query_order(order_id, io_timeout=io_timeout)
    return client.query_order(order_id)


def setup_logging(log_file: str | None, suffix: str) -> logging.Logger:
    log = logging.getLogger("mcd-pay-poll")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter(
        f"%(asctime)s order=…{suffix} %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler: logging.Handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(fmt)
    log.addHandler(handler)
    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    return log


def compute_deadline(
    cli_expire: dt.datetime | None,
    fields: dict[str, str],
    started: dt.datetime,
    max_runtime_sec: float,
    expire_grace_sec: float,
) -> dt.datetime:
    api_expire = parse_shanghai_time(fields.get("expirePayTime"))
    expire = cli_expire or api_expire
    if expire is not None:
        return expire + dt.timedelta(seconds=expire_grace_sec)
    return started + dt.timedelta(seconds=max_runtime_sec)


def is_past_deadline(deadline: dt.datetime, now: dt.datetime) -> bool:
    return now >= deadline


def poll_sleep_seconds(
    interval_sec: float,
    deadline: dt.datetime,
    now: dt.datetime,
    consecutive_errors: int = 0,
) -> float:
    """Seconds to sleep before next poll; 0 if deadline already passed."""
    remaining = (deadline - now).total_seconds()
    if remaining <= 0:
        return 0.0
    sleep_s = min(interval_sec, remaining)
    if consecutive_errors:
        sleep_s = min(sleep_s, 60.0 * min(consecutive_errors, 5))
    return max(0.0, sleep_s)


def stdio_io_timeout_sec(deadline: dt.datetime, now: dt.datetime) -> float:
    """Bound blocking stdio reads so poll expiry can still be handled."""
    remaining = (deadline - now).total_seconds()
    if remaining <= 0:
        return 1.0
    return min(float(MCP_TIMEOUT_SEC), max(1.0, remaining))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Poll query-order; webhook on terminal state.")
    parser.add_argument("--order-id", required=True, help="McDonald's orderId")
    parser.add_argument(
        "--expire-pay-time",
        default="",
        help="Payment deadline (Asia/Shanghai): YYYY-MM-DD HH:MM:SS or ISO",
    )
    parser.add_argument(
        "--interval-sec",
        type=int,
        default=DEFAULT_INTERVAL_SEC,
        help=f"Seconds between polls (default {DEFAULT_INTERVAL_SEC})",
    )
    parser.add_argument(
        "--max-runtime",
        type=float,
        default=DEFAULT_MAX_RUNTIME_SEC,
        help=f"Max seconds when no expirePayTime (default {DEFAULT_MAX_RUNTIME_SEC})",
    )
    parser.add_argument(
        "--expire-grace",
        type=float,
        default=DEFAULT_EXPIRE_GRACE_SEC,
        help=f"Seconds after expirePayTime before expired_local (default {DEFAULT_EXPIRE_GRACE_SEC})",
    )
    parser.add_argument(
        "--webhook-retries",
        type=int,
        default=DEFAULT_WEBHOOK_RETRIES,
        help=f"Webhook POST attempts on non-2xx (default {DEFAULT_WEBHOOK_RETRIES})",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("MCD_PAY_POLL_STATE_DIR", str(DEFAULT_STATE_DIR))),
        help="Directory for per-order file locks",
    )
    parser.add_argument("--once", action="store_true", help="Single query; no webhook; no lock")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="On terminal state print payload only; do not POST webhook",
    )
    parser.add_argument("--log-file", default="", help="Optional log file path")
    args = parser.parse_args(argv)

    order_id = args.order_id.strip()
    if not order_id:
        parser.error("--order-id is required")

    suffix = _order_suffix(order_id)
    log = setup_logging(args.log_file or None, suffix)

    cli_expire_raw = (args.expire_pay_time or "").strip()
    cli_expire = parse_shanghai_time(cli_expire_raw or None)
    if cli_expire_raw and cli_expire is None:
        log.warning("cannot parse --expire-pay-time; will use query-order expirePayTime")

    lock = None
    if not args.once:
        lock = acquire_lock(args.state_dir, order_id)
        if lock is None:
            log.warning("another poller holds lock for this orderId")
            return EXIT_ALREADY_RUNNING

    token = load_mcd_token()
    webhook_url = ""
    webhook_secret = ""
    need_webhook = not args.once and not args.dry_run
    if need_webhook:
        webhook_url, webhook_secret = load_webhook_config()

    client = make_mcp_client(token)
    started = dt.datetime.now(TZ_SHANGHAI)
    last_fields: dict[str, str] = {
        "orderId": order_id,
        "orderStatus": "",
        "pickupCode": "",
        "realTotalAmount": "",
        "expectPickUpTime": "",
        "expirePayTime": cli_expire_raw,
        "traceId": "",
    }
    consecutive_errors = 0

    try:
        while True:
            fields = last_fields
            query_ok = False
            status_for_classify = ""
            kind: TerminalKind = "unknown"

            deadline = compute_deadline(
                cli_expire, last_fields, started, args.max_runtime, args.expire_grace
            )
            before_query = dt.datetime.now(TZ_SHANGHAI)
            io_timeout = stdio_io_timeout_sec(deadline, before_query)

            try:
                raw_result = query_order_mcp(client, order_id, io_timeout=io_timeout)
                upstream = _unwrap_tool_payload(raw_result)
                data = extract_order_data(upstream)
                fields = extract_order_fields(upstream, order_id, cli_expire_raw)
                status_for_classify = order_status_text_from_data(data)
                last_fields = fields
                query_ok = True
                consecutive_errors = 0
                kind = classify_order_status(status_for_classify)
                log.info(
                    "status=%s kind=%s",
                    status_for_classify or "(empty)",
                    kind,
                )
            except Exception as exc:
                consecutive_errors += 1
                kind = "unknown"
                log.error("query failed consecutive=%s err=%s", consecutive_errors, type(exc).__name__)
                if args.once:
                    return EXIT_ERROR

            after_query = dt.datetime.now(TZ_SHANGHAI)
            deadline = compute_deadline(
                cli_expire, last_fields, started, args.max_runtime, args.expire_grace
            )
            past_deadline = is_past_deadline(deadline, after_query)

            if args.once:
                body = build_webhook_body(last_fields)
                log.info(
                    "once query_ok=%s classify=%s deadline=%s payload=%s",
                    query_ok,
                    classify_order_status(status_for_classify) if query_ok else "error",
                    deadline.isoformat(),
                    json.dumps(body, ensure_ascii=False),
                )
                return EXIT_OK if query_ok else EXIT_ERROR

            terminal_reason: str | None = None
            status_override: str | None = None

            if query_ok and kind in ("success", "failure"):
                terminal_reason = kind
            elif past_deadline:
                terminal_reason = "expired_local"
                if not query_ok or kind == "pending":
                    status_override = "expired_local"
            elif query_ok and kind == "unknown":
                log.info("unknown orderStatus=%r; treating as pending", status_for_classify)

            if terminal_reason is None:
                sleep_s = poll_sleep_seconds(
                    float(args.interval_sec),
                    deadline,
                    dt.datetime.now(TZ_SHANGHAI),
                    consecutive_errors,
                )
                if sleep_s <= 0:
                    continue
                time.sleep(sleep_s)
                continue

            body = build_webhook_body(last_fields, order_status_override=status_override)
            log.info(
                "terminal reason=%s payload=%s",
                terminal_reason,
                json.dumps(body, ensure_ascii=False),
            )

            if args.dry_run:
                return EXIT_OK

            if not post_webhook_with_retries(
                webhook_url, webhook_secret, body, log, args.webhook_retries
            ):
                log.error("webhook failed after retries")
                return EXIT_WEBHOOK_FAILED
            return EXIT_OK
    except KeyboardInterrupt:
        log.info("interrupted")
        return EXIT_OK
    finally:
        release_lock(lock)


if __name__ == "__main__":
    raise SystemExit(main())