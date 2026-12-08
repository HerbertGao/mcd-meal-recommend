"""Unit tests for mcd-pay-poll helpers (no network)."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mcd-pay-poll.py"
_spec = importlib.util.spec_from_file_location("mcd_pay_poll", _SCRIPT)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
sys.modules["mcd_pay_poll"] = _mod
_spec.loader.exec_module(_mod)

classify = _mod.classify_order_status
extract = _mod.extract_order_fields
build_body = _mod.build_webhook_body
unwrap = _mod._unwrap_tool_payload
parse_time = _mod.parse_shanghai_time
order_status_text = _mod.order_status_text_from_data
webhook_status = _mod.webhook_order_status_from_data
post_once = _mod.post_webhook_once
compute_deadline = _mod.compute_deadline


class TestClassifyOrderStatus(unittest.TestCase):
    def test_pending(self) -> None:
        self.assertEqual(classify("待支付"), "pending")
        self.assertEqual(classify("待付款"), "pending")
        self.assertEqual(classify(""), "pending")

    def test_success(self) -> None:
        self.assertEqual(classify("配餐中"), "success")
        self.assertEqual(classify("已完成"), "success")

    def test_failure(self) -> None:
        self.assertEqual(classify("已取消"), "failure")
        self.assertEqual(classify("支付失败"), "failure")

    def test_unknown_is_not_terminal(self) -> None:
        self.assertEqual(classify("神秘状态"), "unknown")


class TestParseTime(unittest.TestCase):
    def test_space_format(self) -> None:
        t = parse_time("2026-11-24 12:20:00")
        assert t is not None
        self.assertEqual(t.year, 2026)
        self.assertEqual(t.hour, 12)

    def test_iso_offset(self) -> None:
        t = parse_time("2026-12-07T12:17:15+08:00")
        assert t is not None
        self.assertEqual(t.hour, 12)
        self.assertEqual(t.minute, 17)


class TestStatusFields(unittest.TestCase):
    def test_numeric_status_not_in_webhook(self) -> None:
        data = {"orderStatus": "", "status": "40"}
        self.assertEqual(webhook_status(data), "")
        self.assertEqual(order_status_text(data), "待支付")

    def test_order_status_preferred(self) -> None:
        data = {"orderStatus": "配餐中", "status": "33"}
        self.assertEqual(webhook_status(data), "配餐中")
        self.assertEqual(order_status_text(data), "配餐中")

    def test_unknown_code_empty_classify_text(self) -> None:
        data = {"status": "99"}
        self.assertEqual(webhook_status(data), "")
        self.assertEqual(order_status_text(data), "")


class TestWebhookPayload(unittest.TestCase):
    def test_extract_and_build(self) -> None:
        upstream = {
            "traceId": "abc",
            "data": {
                "orderId": "1030102970000809329800931936",
                "orderStatus": "配餐中",
                "status": "33",
                "pickupCode": "35141",
                "realTotalAmount": "29.8",
                "expectPickUpTime": "2026-11-24 12:14:55",
            },
        }
        fields = extract(upstream, "1030102970000809329800931936", "")
        body = build_body(fields)
        self.assertEqual(body["source"], "mcd-pay-poll")
        self.assertEqual(body["orderStatus"], "配餐中")
        self.assertEqual(body["pickupCode"], "35141")
        self.assertEqual(body["traceId"], "abc")

    def test_unwrap_text_content(self) -> None:
        inner = '{"success":true,"data":{"orderStatus":"待支付","orderId":"x"}}'
        mcp = {"content": [{"type": "text", "text": inner}]}
        parsed = unwrap(mcp)
        self.assertEqual(parsed["data"]["orderStatus"], "待支付")


class TestDeadline(unittest.TestCase):
    def test_max_runtime_fallback(self) -> None:
        import datetime as dt
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Asia/Shanghai")
        started = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=tz)
        fields = {"expirePayTime": ""}
        deadline = compute_deadline(None, fields, started, 3600, 120)
        self.assertEqual(deadline, started + dt.timedelta(seconds=3600))


class TestPostWebhookOnce(unittest.TestCase):
    def test_non_2xx_not_ok(self) -> None:
        from unittest.mock import MagicMock, patch

        resp = MagicMock()
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        resp.getcode.return_value = 500
        with patch("urllib.request.urlopen", return_value=resp):
            ok, detail = post_once(
                "http://example.invalid/",
                "secret",
                {"source": "mcd-pay-poll", "orderId": "x", "orderStatus": ""},
            )
        self.assertFalse(ok)
        self.assertIn("HTTP", detail)


if __name__ == "__main__":
    unittest.main()