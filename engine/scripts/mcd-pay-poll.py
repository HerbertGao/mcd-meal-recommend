#!/usr/bin/env python3
"""Poll McDonald's query-order until payment completes or terminal; POST webhook.

Runs on Grok Bot box after create-order enters awaiting-payment. No secrets in repo.
"""
from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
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
TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")

PENDING_STATUSES = frozenset(
    {
        "待支付",
        "待付款",
        "未支付",
        "等待支付",
        "待用户支付",
    }
)
SUCCESS_STATUSES = frozenset(
    {
        "已支付",
        "已完成",
        "配餐中",
        "待取餐",
        "制作中",
        "已取餐",
        "配送中",
        "已送达",
        "准备中",
        "餐厅已确认",
    }
)
FAILURE_STATUSES = frozenset(
    {
        "已取消",
        "已关闭",
        "支付失败",
        "已过期",
        "订单关闭",
        "交易关闭",
    }
)

TerminalKind = Literal["pending", "success", "failure"]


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
    for needle in ("取餐", "配餐", "配送", "送达", "制作"):
        if needle in s and "待支付" not in s and "未支付" not in s:
            return "success"
    for needle in ("取消", "关闭", "失败", "过期"):
        if needle in s:
            return "failure"
    return "pending"


def parse_expire_pay_time(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            naive = datetime.strptime(text, fmt)
            return naive.replace(tzinfo=TZ_SHANGHAI)
        except ValueError:
            continue
    raise SystemExit(f"invalid --expire-pay-time (Asia/Shanghai): {raw!r}")


def _parse_http_body(status: int, body: bytes, ctype: str | None) -> Any:
    if status == 202 and not body:
        return None
    text = body.decode("utf-8", "replace")
    if ctype and "text/event-stream" in ctype:
        parts: list[str] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                parts.append(line[5:].strip())
        if parts:
            text = parts[-1]
    if not text.strip():
        return None
    return json.loads(text)


class McdStreamableHttpClient:
    """Direct Streamable HTTP to https://mcp.mcd.cn (Bearer token only)."""

    def __init__(self, token: str) -> None:
        self._token = token
        self._conn: http.client.HTTPSConnection | None = None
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
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Connection": "keep-alive",
        }
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                conn = self._connect()
                conn.request("POST", MCP_PATH, body=raw, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                ctype = resp.getheader("Content-Type")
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
        self._post_jsonrpc(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
        )
        self._initialized = True

    def query_order(self, order_id: str) -> dict[str, Any]:
        self.ensure_initialized()
        resp = self._rpc(
            "tools/call",
            {"name": "query-order", "arguments": {"orderId": order_id}},
        )
        if not resp or "result" not in resp:
            raise RuntimeError("query-order: empty MCP result")
        return resp["result"]


class McdStdioCmdClient:
    """Optional: delegate to MCD_MCP_CMD (stdio MCP host) via minimal JSON-RPC."""

    def __init__(self, cmd: str) -> None:
        self._cmd = cmd
        self._proc: subprocess.Popen[bytes] | None = None
        self._next_id = 1
        self._initialized = False

    def _start(self) -> subprocess.Popen[bytes]:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                self._cmd,
                shell=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        assert self._proc.stdin is not None and self._proc.stdout is not None
        return self._proc

    def _write(self, obj: dict[str, Any]) -> None:
        proc = self._start()
        assert proc.stdin is not None
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        proc.stdin.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
        proc.stdin.flush()

    def _read(self) -> dict[str, Any] | None:
        proc = self._start()
        assert proc.stdout is not None
        headers: list[bytes] = []
        while True:
            line = proc.stdout.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            stripped = line.strip()
            if stripped.startswith(b"{") and not headers:
                return json.loads(stripped.decode("utf-8"))
            headers.append(line)
        length = None
        for raw in b"".join(headers).decode("utf-8", "replace").split("\r\n"):
            if raw.lower().startswith("content-length:"):
                length = int(raw.split(":", 1)[1].strip())
                break
        if length is None:
            return None
        body = proc.stdout.read(length)
        if not body:
            return None
        return json.loads(body.decode("utf-8"))

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)
        while True:
            parsed = self._read()
            if parsed is None:
                raise RuntimeError("stdio mcp: unexpected EOF")
            if parsed.get("id") == req_id:
                if "error" in parsed:
                    err = parsed["error"]
                    raise RuntimeError(
                        f"mcp error {err.get('code')}: {err.get('message')}"
                    )
                return parsed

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
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    def query_order(self, order_id: str) -> dict[str, Any]:
        self.ensure_initialized()
        resp = self._rpc(
            "tools/call",
            {"name": "query-order", "arguments": {"orderId": order_id}},
        )
        if not resp or "result" not in resp:
            raise RuntimeError("query-order: empty MCP result")
        return resp["result"]


def _unwrap_tool_payload(mcp_result: dict[str, Any]) -> dict[str, Any]:
    """Normalize MCP tools/call result to the upstream query-order JSON object."""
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
            if isinstance(text, str) and text.strip().startswith("{"):
                return json.loads(text)
    if isinstance(mcp_result.get("data"), dict):
        return mcp_result
    raise RuntimeError("query-order: unrecognized MCP result shape")


def extract_order_fields(
    upstream: dict[str, Any],
    order_id: str,
    expire_pay_time_cli: str,
) -> dict[str, str]:
    raw_data = upstream.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else upstream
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
        "orderStatus": pick("orderStatus") or pick("status") or "",
        "pickupCode": pick("pickupCode"),
        "realTotalAmount": pick("realTotalAmount"),
        "expectPickUpTime": pick("expectPickUpTime"),
        "expirePayTime": expire,
        "traceId": trace,
    }


def build_webhook_body(fields: dict[str, str], order_status_override: str | None = None) -> dict[str, str]:
    status = order_status_override if order_status_override is not None else fields["orderStatus"]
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


def post_webhook(url: str, secret: str, body: dict[str, str], log: logging.Logger) -> int:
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
        with urllib.request.urlopen(req, timeout=60) as resp:
            code = resp.getcode()
            log.info("webhook http=%s", code)
            return code
    except urllib.error.HTTPError as exc:
        log.info("webhook http=%s", exc.code)
        return exc.code


def make_mcp_client(token: str) -> McdStreamableHttpClient | McdStdioCmdClient:
    cmd = os.environ.get("MCD_MCP_CMD", "").strip()
    if cmd:
        return McdStdioCmdClient(cmd)
    return McdStreamableHttpClient(token)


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


def poll_once(
    client: McdStreamableHttpClient | McdStdioCmdClient,
    order_id: str,
    expire_pay_time_cli: str,
    log: logging.Logger,
) -> tuple[TerminalKind, dict[str, str]]:
    raw_result = client.query_order(order_id)
    upstream = _unwrap_tool_payload(raw_result)
    fields = extract_order_fields(upstream, order_id, expire_pay_time_cli)
    status = fields["orderStatus"]
    kind = classify_order_status(status)
    log.info("status=%s kind=%s", status or "(empty)", kind)
    return kind, fields


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Poll query-order; webhook on terminal state.")
    parser.add_argument("--order-id", required=True, help="McDonald's orderId")
    parser.add_argument(
        "--expire-pay-time",
        default="",
        help="Payment deadline, Asia/Shanghai, YYYY-MM-DD HH:MM:SS",
    )
    parser.add_argument(
        "--interval-sec",
        type=int,
        default=DEFAULT_INTERVAL_SEC,
        help=f"Seconds between polls (default {DEFAULT_INTERVAL_SEC})",
    )
    parser.add_argument("--once", action="store_true", help="Single query then exit (no webhook unless terminal)")
    parser.add_argument("--log-file", default="", help="Optional log file path")
    args = parser.parse_args(argv)

    order_id = args.order_id.strip()
    if not order_id:
        parser.error("--order-id is required")

    suffix = _order_suffix(order_id)
    log = setup_logging(args.log_file or None, suffix)

    expire_dt = parse_expire_pay_time(args.expire_pay_time or None)
    expire_cli = (args.expire_pay_time or "").strip()

    token = load_mcd_token()
    webhook_url = ""
    webhook_secret = ""
    if not args.once:
        webhook_url, webhook_secret = load_webhook_config()
    client = make_mcp_client(token)

    def expired_locally() -> bool:
        if expire_dt is None:
            return False
        return datetime.now(TZ_SHANGHAI) > expire_dt

    while True:
        try:
            kind, fields = poll_once(client, order_id, expire_cli, log)
        except Exception as exc:
            log.error("query failed: %s", type(exc).__name__)
            if args.once:
                return 1
            time.sleep(max(1, args.interval_sec))
            continue

        if args.once:
            return 0

        if kind == "success" or kind == "failure":
            body = build_webhook_body(fields)
            post_webhook(webhook_url, webhook_secret, body, log)
            return 0

        if expired_locally():
            body = build_webhook_body(fields, order_status_override=fields["orderStatus"] or "expired_local")
            post_webhook(webhook_url, webhook_secret, body, log)
            return 0

        time.sleep(max(1, args.interval_sec))


if __name__ == "__main__":
    raise SystemExit(main())