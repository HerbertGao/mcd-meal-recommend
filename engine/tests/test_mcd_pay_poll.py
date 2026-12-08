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


class TestClassifyOrderStatus(unittest.TestCase):
    def test_pending(self) -> None:
        self.assertEqual(classify("待支付"), "pending")
        self.assertEqual(classify("待付款"), "pending")

    def test_success(self) -> None:
        self.assertEqual(classify("配餐中"), "success")
        self.assertEqual(classify("已完成"), "success")

    def test_failure(self) -> None:
        self.assertEqual(classify("已取消"), "failure")
        self.assertEqual(classify("支付失败"), "failure")


class TestWebhookPayload(unittest.TestCase):
    def test_extract_and_build(self) -> None:
        upstream = {
            "traceId": "abc",
            "data": {
                "orderId": "1030102970000809329800931936",
                "orderStatus": "配餐中",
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


if __name__ == "__main__":
    unittest.main()