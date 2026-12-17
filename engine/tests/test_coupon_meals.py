import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "engine"
EXAMPLES = ENGINE / "examples"
COUPONS = ENGINE / "tests" / "fixtures" / "coupons"
sys.path.insert(0, str(ENGINE))

import build_candidates as bc  # noqa: E402
import coupon_snapshots  # noqa: E402
import recommend_run  # noqa: E402
import score_lunch  # noqa: E402
from budget import budget_check, payable_fen  # noqa: E402

CST = timezone(timedelta(hours=8))


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class CouponSnapshotParseTest(unittest.TestCase):
    def test_reference_moment_date_only_uses_noon_cst(self):
        m = coupon_snapshots.reference_moment("2026-12-17")
        self.assertEqual(m.hour, 12)
        self.assertEqual(m.tzinfo, CST)

    def test_load_json_path_rejects_non_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_bytes(b"\xff\xfe")
            raw, err = coupon_snapshots.load_json_path(bad)
            self.assertIsNone(raw)
            self.assertIn("unreadable", err or "")

    def test_breakfast_coupon_filtered(self):
        my = load(COUPONS / "my-coupons.fake.json")
        by_id = coupon_snapshots.parse_my_coupons_payload(my)
        row = by_id["FAKECOUPONID0018"]
        self.assertTrue(coupon_snapshots.is_breakfast_only_periods(row["tradeTimePeriods"]))

    def test_yuan_to_fen(self):
        self.assertEqual(coupon_snapshots.yuan_to_fen("17.9"), 1790)

    def test_pending_label_with_menu_estimate_sorts_by_price(self):
        estimated = {
            "listPriceFen": 2500,
            "couponId": "FAKECOUPONID0003",
            "couponPriceLabel": coupon_snapshots.COUPON_LABEL_UNKNOWN,
        }
        self.assertEqual(
            coupon_snapshots.effective_sort_price_fen_for_cand(estimated),
            2500,
        )
        self.assertLess(
            coupon_snapshots.effective_sort_price_fen_for_cand(
                {
                    "listPriceFen": 1790,
                    "couponId": "FAKECOUPONID0001",
                    "couponPriceLabel": coupon_snapshots.COUPON_LABEL_POST_DISCOUNT,
                }
            ),
            coupon_snapshots.effective_sort_price_fen_for_cand(estimated),
        )

    def test_unknown_coupon_sorts_after_known_price(self):
        known = {
            "listPriceFen": 1790,
            "couponId": "FAKECOUPONID0001",
            "couponPriceLabel": coupon_snapshots.COUPON_LABEL_POST_DISCOUNT,
        }
        unknown = {
            "listPriceFen": 0,
            "couponId": "FAKECOUPONID0002",
            "couponPriceLabel": coupon_snapshots.COUPON_LABEL_UNKNOWN,
        }
        self.assertLess(
            coupon_snapshots.effective_sort_price_fen_for_cand(known),
            coupon_snapshots.effective_sort_price_fen_for_cand(unknown),
        )

    def test_trim_within_key_prefers_known_coupon_price(self):
        known = {
            "listPriceFen": 1790,
            "couponId": "FAKECOUPONID0001",
            "couponPriceLabel": coupon_snapshots.COUPON_LABEL_POST_DISCOUNT,
            "rotationKey": "cp0001",
            "tags": ["coupon_meal"],
        }
        unknown = {
            "listPriceFen": 0,
            "couponId": "FAKECOUPONID0002",
            "couponPriceLabel": coupon_snapshots.COUPON_LABEL_UNKNOWN,
            "rotationKey": "cp0002",
            "tags": ["coupon_meal"],
        }
        self.assertLess(bc._trim_within_key(known), bc._trim_within_key(unknown))


class CouponEngineIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.menu = load(EXAMPLES / "fixtures" / "menu.json")
        det = load(EXAMPLES / "fixtures" / "meal-details" / "9900017099.json")
        self.details = {"9900017099": det}
        self.store = load(COUPONS / "store-coupons.fake.json")
        self.my = load(COUPONS / "my-coupons.fake.json")

    def _req(self):
        return {
            "mealPeriod": "lunch",
            "budgetFen": 3500,
            "orderType": 1,
            "beType": 1,
            "prefs": {"priority": ["coupon_meal", "dual_1plus1"], "drink": {"preferCodes": ["3071"], "iceKey": "0-0"}},
        }

    def test_expand_with_coupon(self):
        moment = datetime(2026, 12, 17, 12, 0, tzinfo=CST)
        ctx = coupon_snapshots.build_coupon_context(
            COUPONS / "store-coupons.fake.json",
            COUPONS / "my-coupons.fake.json",
            self._req(),
            now=moment,
        )
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(len(ctx.offers), 1)
        self.assertEqual(ctx.offers[0].discount_fen, 1790)
        cands = bc.expand_coupon_meals(
            self.details,
            self.menu,
            self._req()["prefs"],
            ctx.as_dict(),
            ["3071"],
            "0-0",
            3500,
        )
        self.assertTrue(cands)
        cand = cands[0]
        self.assertEqual(cand["listPriceFen"], 1790)
        self.assertEqual(cand["couponPriceLabel"], coupon_snapshots.COUPON_LABEL_POST_DISCOUNT)
        item = cand["items"][0]
        self.assertEqual(item["couponId"], "FAKECOUPONID0001")
        self.assertEqual(item["couponCode"], "FAKECOUPONCODE0001")
        drink_codes = [ci["code"] for r in item["roundList"] for ci in r["comboItemList"]]
        self.assertIn("3071", drink_codes)

    def test_no_snapshots_unchanged_expand(self):
        fams = bc.resolve_families(self._req())
        base_count = len(
            bc.expand(self.details, self.menu, self._req()["prefs"], families=fams, budget_fen=3500)
        )
        with_snap = len(
            bc.expand(
                self.details,
                self.menu,
                self._req()["prefs"],
                families=fams,
                budget_fen=3500,
                coupon_ctx=None,
            )
        )
        self.assertEqual(base_count, with_snap)

    def test_budget_uses_coupon_price(self):
        moment = datetime(2026, 12, 17, 12, 0, tzinfo=CST)
        ctx = coupon_snapshots.build_coupon_context(
            COUPONS / "store-coupons.fake.json",
            COUPONS / "my-coupons.fake.json",
            self._req(),
            now=moment,
        )
        cands = bc.expand_coupon_meals(
            self.details,
            self.menu,
            self._req()["prefs"],
            ctx.as_dict() if ctx else {},
            ["3071"],
            "0-0",
            1790,
        )
        self.assertGreater(len(cands), 0)
        self.assertTrue(all(c["listPriceFen"] == 1790 for c in cands))
        over = bc.expand_coupon_meals(
            self.details,
            self.menu,
            self._req()["prefs"],
            ctx.as_dict() if ctx else {},
            ["3071"],
            "0-0",
            1790 - 1,
        )
        self.assertEqual(len(over), 0)

    def test_needed_detail_codes_includes_coupon_sku(self):
        req = self._req()
        req["couponContext"] = {"offers": [{"productCode": "9900017099"}]}
        codes = recommend_run.needed_detail_codes(self.menu, req)
        self.assertIn("9900017099", codes)

    def test_needed_detail_codes_from_store_path_without_my_coupons(self):
        req = self._req()
        codes = recommend_run.needed_detail_codes(
            self.menu, req, store_coupons_path=COUPONS / "store-coupons.fake.json"
        )
        self.assertIn("9900017099", codes)

    def test_expand_unknown_price_emits_pending_label(self):
        moment = datetime(2026, 12, 17, 12, 0, tzinfo=CST)
        ctx = coupon_snapshots.build_coupon_context(
            COUPONS / "store-coupons.fake.json",
            COUPONS / "my-coupons.fake.json",
            self._req(),
            now=moment,
        )
        assert ctx is not None
        ctx_dict = ctx.as_dict()
        for row in ctx_dict.get("offers") or []:
            if isinstance(row, dict):
                row.pop("discountFen", None)
        cands = bc.expand_coupon_meals(
            self.details,
            self.menu,
            self._req()["prefs"],
            ctx_dict,
            ["3071"],
            "0-0",
            3500,
        )
        self.assertTrue(cands)
        cand = cands[0]
        self.assertEqual(cand["couponPriceLabel"], coupon_snapshots.COUPON_LABEL_UNKNOWN)
        self.assertEqual(cand["listPriceFen"], 0)
        self.assertNotIn("≈", cand["humanSummary"])
        scored = score_lunch.ScoredCandidate(
            rotation_key=cand["rotationKey"],
            human_summary=cand["humanSummary"],
            price_fen=cand["listPriceFen"],
            items=cand["items"],
            tags=cand["tags"],
            meta={"couponId": cand["couponId"], "couponPriceLabel": cand["couponPriceLabel"]},
        )
        self.assertIsNone(score_lunch.hard_filter(scored, self._req()))

    def test_as_of_date_only_keeps_lunch_coupon(self):
        ctx = coupon_snapshots.build_coupon_context(
            COUPONS / "store-coupons.fake.json",
            COUPONS / "my-coupons.fake.json",
            self._req(),
            as_of="2026-12-17",
        )
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(len(ctx.offers), 1)

    def test_hard_filter_allows_two_piece_coupon(self):
        moment = datetime(2026, 12, 17, 12, 0, tzinfo=CST)
        ctx = coupon_snapshots.build_coupon_context(
            COUPONS / "store-coupons.fake.json",
            COUPONS / "my-coupons.fake.json",
            self._req(),
            now=moment,
        )
        cand_dict = bc.expand_coupon_meals(
            self.details,
            self.menu,
            self._req()["prefs"],
            ctx.as_dict() if ctx else {},
            ["3071"],
            "0-0",
            3500,
        )[0]
        cand = score_lunch.ScoredCandidate(
            rotation_key=cand_dict["rotationKey"],
            human_summary=cand_dict["humanSummary"],
            price_fen=cand_dict["listPriceFen"],
            items=cand_dict["items"],
            tags=cand_dict["tags"],
            meta={"couponId": cand_dict["couponId"], "couponPriceLabel": cand_dict["couponPriceLabel"]},
        )
        self.assertIsNone(score_lunch.hard_filter(cand, self._req()))

    def test_degrade_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "store-coupons.json"
            bad.write_text("{not json", encoding="utf-8")
            ctx = coupon_snapshots.build_coupon_context(bad, None, self._req())
            self.assertIsNotNone(ctx)
            assert ctx is not None
            self.assertTrue(ctx.load_errors)
            self.assertEqual(ctx.offers, [])


class CouponScoreLunchPathTest(unittest.TestCase):
    def _coupon_cand_dict(self, **overrides):
        cand = {
            "rotationKey": "cp_pending",
            "humanSummary": "假券餐",
            "listPriceFen": 0,
            "tags": ["coupon_meal"],
            "couponId": "FAKECOUPONID0001",
            "couponCode": "FAKECOUPONCODE0001",
            "couponPriceLabel": coupon_snapshots.COUPON_LABEL_UNKNOWN,
            "items": [
                {
                    "productCode": "9900017099",
                    "productName": "FAKE 券套餐",
                    "quantity": 1,
                    "roundList": [
                        {
                            "round": "1",
                            "comboItemList": [{"code": "1010", "name": "假堡", "quantity": 1}],
                        },
                        {
                            "round": "2",
                            "comboItemList": [{"code": "3071", "name": "假可乐", "quantity": 1}],
                        },
                    ],
                }
            ],
        }
        cand.update(overrides)
        return cand

    def test_candidates_from_request_coupon_meta_for_sort_and_budget(self):
        known = self._coupon_cand_dict(
            rotationKey="cp_known",
            couponId="FAKECOUPONID0002",
            couponCode="FAKECOUPONCODE0002",
            couponPriceLabel=coupon_snapshots.COUPON_LABEL_POST_DISCOUNT,
            listPriceFen=1790,
        )
        unknown = self._coupon_cand_dict()
        req = {
            "budgetFen": 3500,
            "orderType": 1,
            "beType": 1,
            "mealPeriod": "lunch",
            "candidates": [unknown, known],
            "prefs": {"satiety": "high"},
            "satiety": {
                "requireMain": True,
                "requireSideOrChicken": True,
                "requireDrink": True,
                "forbidDrinkOnlyCombo": True,
            },
        }
        loaded, _warnings = score_lunch.candidates_from_request(req)
        self.assertEqual(len(loaded), 2)
        by_key = {c.rotation_key: c for c in loaded}
        pending = by_key["cp_pending"]
        priced = by_key["cp_known"]
        self.assertEqual(pending.meta.get("couponCode"), "FAKECOUPONCODE0001")
        self.assertEqual(pending.meta.get("couponPriceLabel"), coupon_snapshots.COUPON_LABEL_UNKNOWN)
        self.assertGreater(
            score_lunch.sort_price_fen(pending),
            score_lunch.sort_price_fen(priced),
        )
        self.assertIsNone(payable_fen(pending, req))
        self.assertIsNone(score_lunch.hard_filter(pending, req))

    def test_quoted_pending_coupon_uses_verified_payable(self):
        from copy import deepcopy

        unknown = self._coupon_cand_dict()
        rk = unknown["rotationKey"]
        moment = datetime.now(CST) - timedelta(seconds=30)
        quote = {
            "price": 1990,
            "productPrice": 1990,
            "quotedAt": moment.isoformat(),
            "items": deepcopy(unknown["items"]),
            "dining": "eat-in",
            "beType": 1,
            "orderType": 1,
        }
        req = {
            "budgetFen": 2000,
            "orderType": 1,
            "beType": 1,
            "mealPeriod": "lunch",
            "dining": "eat-in",
            "quoteTtlMinutes": 30,
            "candidates": [unknown],
            "priceQuotes": {rk: quote},
            "prefs": {"satiety": "high"},
            "satiety": {
                "requireMain": True,
                "requireSideOrChicken": True,
                "requireDrink": True,
                "forbidDrinkOnlyCombo": True,
            },
        }
        loaded, _warnings = score_lunch.candidates_from_request(req)
        self.assertEqual(len(loaded), 1)
        cand = loaded[0]
        self.assertTrue(cand.price_verified)
        self.assertEqual(cand.payable_fen, 1990)
        self.assertEqual(cand.meta.get("couponPriceLabel"), coupon_snapshots.COUPON_LABEL_UNKNOWN)
        self.assertEqual(payable_fen(cand, req), 1990)
        self.assertIsNone(budget_check(cand, req))
        over_req = dict(req)
        over_req["budgetFen"] = 1989
        self.assertEqual(budget_check(cand, over_req), "over_budget_payable:1990>1989")


class CouponRunNoonSmokeTest(unittest.TestCase):
    def test_run_noon_without_coupons_still_ok(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        wrap = {"success": True, "data": menu}
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = base / "prewarm"
            prewarm.mkdir()
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ENGINE / "recommend_run.py"),
                    "ingest-menu",
                    "--profile",
                    "lunch",
                    "--raw",
                    str(base / "m.json"),
                    "--cache-root",
                    str(base / "cache"),
                    "--out-dir",
                    str(prewarm),
                ],
                capture_output=True,
                text=True,
                cwd=str(ENGINE),
                input="",
            )
            (base / "m.json").write_text(json.dumps(wrap), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ENGINE / "recommend_run.py"),
                    "ingest-menu",
                    "--profile",
                    "lunch",
                    "--raw",
                    str(base / "m.json"),
                    "--cache-root",
                    str(base / "cache"),
                    "--out-dir",
                    str(prewarm),
                ],
                capture_output=True,
                text=True,
                cwd=str(ENGINE),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            needed = load(prewarm / "needed-details.json").get("productCodes") or []
            fixtures = EXAMPLES / "fixtures" / "meal-details"
            for code in needed:
                src = fixtures / f"{code}.json"
                if src.is_file():
                    (prewarm / f"{code}.json").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap), encoding="utf-8")
            out = base / "out"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ENGINE / "recommend_run.py"),
                    "run-noon",
                    "--profile",
                    "lunch",
                    "--query-meals-raw",
                    str(noon_path),
                    "--seed",
                    "20261130",
                    "--cache-root",
                    str(base / "cache2"),
                    "--prewarm-dir",
                    str(prewarm),
                    "--out-dir",
                    str(out),
                ],
                capture_output=True,
                text=True,
                cwd=str(ENGINE),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)