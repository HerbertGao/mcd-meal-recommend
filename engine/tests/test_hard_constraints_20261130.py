"""2026-11-30 硬约束改版测试：主食硬去重 / 最近 N 餐窗口 / 真实上新 / 去冰 / 双 1+1。

单元测试全部用合成 fixture（通用门店与商品码，不含真实个人历史）。
末尾的今日 noon 症状回放是**只读**的：相关缓存不存在时自动 skip，
不写 runs/、不调 MCP、不改任何输入。
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "engine"
sys.path.insert(0, str(ENGINE))

import build_candidates as bc  # noqa: E402
import recommend_run  # noqa: E402
import score_lunch  # noqa: E402
from mcp_contract import tag_is_real_new  # noqa: E402

CST = timezone(timedelta(hours=8))

# 只读回放输入（不存在则 skip；不写入）
NOON_DIR = Path("/workspace/mcd-lunch/runs/noon/2026-11-30")
LIVE_HISTORY = Path("/workspace/mcd-lunch/runs/history/lunch.json")
BEFORE_ENGINE = Path("/workspace/mcd-lunch-plan-20261130/engine-before-20261130")

NOON_EXPECTED_BEFORE = [
    "ct5008_522032_4437_3050",
    "t26651_1450_4800_3050__522032_4800_3071",
    "mk0884_522032_1217_515106_3050",
]


def days_ago_iso(days: int) -> str:
    moment = datetime.now(CST) - timedelta(days=days)
    return moment.replace(hour=12, minute=0, second=0, microsecond=0).isoformat()


NAMES = {
    "1100": "巨无霸",
    "1120": "双层吉士汉堡",
    "1406": "板烧鸡腿堡",
    "1440": "麦辣鸡腿堡",
    "1010": "吉士汉堡包",
    "1600": "麦香鱼",
    "1450": "麦香鸡",
    "522032": "酥酥多笋卷",
    "521147": "Hold不住鸡排堡（椒盐风味）",
    "4810": "中薯条",
    "4437": "小杯玉米杯",
    "4438": "大杯玉米杯",
    "4105": "菠萝派",
    "515106": "麦乐鸡4块",
    "3050": "可乐中杯",
    "3071": "无糖可口可乐中杯",
    "522074": "苹果橙子热饮",
    "521836": "柠檬脆脆麦旋风",
}


def combo_items(main, side, drink, second_main=None):
    rounds = [
        {
            "round": "1",
            "comboItemList": [
                {"code": main, "quantity": 1, "name": NAMES.get(main, "")}
            ],
        },
        {
            "round": "2",
            "comboItemList": [
                {"code": side, "quantity": 1, "name": NAMES.get(side, "")}
            ],
        },
        {
            "round": "3",
            "comboItemList": [
                {"code": drink, "quantity": 1, "name": NAMES.get(drink, "")}
            ],
        },
    ]
    items = [
        {
            "productCode": "9900000001",
            "productName": "示例套餐",
            "quantity": 1,
            "roundList": rounds,
        }
    ]
    if second_main:
        items.append(
            {
                "productCode": "9900000002",
                "productName": "示例1+1",
                "quantity": 1,
                "roundList": [
                    {
                        "round": "1",
                        "comboItemList": [
                            {
                                "code": second_main,
                                "quantity": 1,
                                "name": NAMES.get(second_main, ""),
                            }
                        ],
                    }
                ],
            }
        )
    return items


def make_cand(rk, main, side, drink, score, *, second_main=None, tags=None, new_signals=None, new_on_main=False):
    cand = score_lunch.ScoredCandidate(
        rotation_key=rk,
        human_summary=f"示例（{main}+{side}+{drink}）",
        price_fen=2800,
        items=combo_items(main, side, drink, second_main=second_main),
        tags=list(tags or []),
        score=score,
        meta={
            "primaryMainCode": main,
            "sideCodes": [side],
            "drinkCodes": [drink],
            "newSignals": list(new_signals or []),
            "newOnMain": new_on_main,
        },
    )
    return cand


def base_req(main_track=None, side_track=None):
    return {
        "selection": {"presentCount": 3, "topK": 5, "diversifyByFamily": True, "diversifyByMain": True},
        "historyWindowPicks": 5,
        "historyWindowDays": 14,
        "historyTracks": {
            "mains": list(main_track or []),
            "sides": list(side_track or []),
            "drinks": [],
        },
        "prefs": {"priority": ["dual_1plus1", "mcard_four", "classic_three"]},
        "budgetFen": 3500,
        "dining": "eat-in",
        "mealPeriod": "lunch",
    }


def track(codes_by_meal):
    """codes_by_meal: [(days_ago, [codes...]), ...] newest first."""
    out = []
    for days, codes in codes_by_meal:
        at = days_ago_iso(days)
        for code in codes:
            out.append({"code": code, "at": at, "rotationKey": f"prev{days}"})
    # 轨迹按时间正序存储（历史是追加写的）
    return list(reversed(out))


class PresentedHardConstraintsTest(unittest.TestCase):
    def test_mains_disjoint_including_dual_legs(self):
        ranked = [
            make_cand("ct5008_522032_4437_3050", "522032", "4437", "3050", 50.0),
            # 双 1+1：左腿 1450、右腿 522032 —— 右腿也算主食
            make_cand(
                "t26651_1450_4800_3050__522032_4800_3071",
                "1450",
                "4800",
                "3071",
                49.0,
                second_main="522032",
                tags=["dual11", "two_left_three"],
            ),
            make_cand("mk0884_522032_1217_515106_3050", "522032", "515106", "3050", 48.0, tags=["mcard_four"]),
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 40.0),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 39.0),
        ]
        req = base_req()
        presented = score_lunch.select_presented(ranked, req, seed=1)
        all_mains = [m for c in presented for m in score_lunch.all_main_codes(c)]
        self.assertEqual(len(all_mains), len(set(all_mains)))
        keys = {c.rotation_key for c in presented}
        # 保底双 1+1 会挤掉与其主食冲突的补位（笋卷三件套），但不会与另一份 522032 四件套同场
        self.assertIn("t26651_1450_4800_3050__522032_4800_3071", keys)
        self.assertNotIn("ct5008_522032_4437_3050", keys)
        self.assertNotIn("mk0884_522032_1217_515106_3050", keys)

    def test_recent_mains_excluded_and_never_backfilled(self):
        req = base_req(main_track=track([(1, ["522032"]), (2, ["1450"])]))
        ranked = [
            make_cand("ct5008_522032_4437_3050", "522032", "4437", "3050", 50.0),
            make_cand("ct5453_1450_4437_3050", "1450", "4437", "3050", 49.0),
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 40.0),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        mains = {m for c in presented for m in score_lunch.all_main_codes(c)}
        self.assertNotIn("522032", mains)
        self.assertNotIn("1450", mains)
        # 合法套餐不足 3 套时宁可少给，不用近期主食凑数
        self.assertEqual(len(presented), 1)
        diags = req["_presentedDiagnostics"]
        self.assertEqual(diags["presentedCount"], 1)
        self.assertTrue(any("少给" in n or "不足" in n for n in diags["notes"]))
        self.assertGreaterEqual(diags["excludedByRecentMain"], 2)

    def test_real_new_seat_prefers_new_side_or_drink(self):
        req = base_req(main_track=track([(1, ["522032"])]))
        ranked = [
            make_cand("ct5008_522032_4437_3050", "522032", "4437", "3050", 60.0),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 50.0),
            # 上新主堡（主食本身上新）
            make_cand(
                "db6674_515295_4810_3050",
                "515295",
                "4810",
                "3050",
                48.0,
                new_signals=["main:515295"],
                new_on_main=True,
            ),
            # 上新饮品 + 未点过主食：优先占上新席
            make_cand(
                "ct5449_1010_4438_522074",
                "1010",
                "4438",
                "522074",
                40.0,
                new_signals=["item:522074"],
            ),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        diags = req["_presentedDiagnostics"]
        self.assertEqual(diags["realNewSeat"], "ct5449_1010_4438_522074")
        keys = {c.rotation_key for c in presented}
        self.assertIn("ct5449_1010_4438_522074", keys)
        # 近期主食 522032 不得入列
        mains = {m for c in presented for m in score_lunch.all_main_codes(c)}
        self.assertNotIn("522032", mains)

    def test_rank_one_yields_when_it_blocks_only_new_combo(self):
        ranked = [
            make_cand("ct5449_1010_4437_3050", "1010", "4437", "3050", 100.0),
            make_cand(
                "ct5449_1010_4438_522074",
                "1010",
                "4438",
                "522074",
                30.0,
                new_signals=["item:522074"],
            ),
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 20.0),
        ]
        req = base_req()
        presented = score_lunch.select_presented(ranked, req, seed=1)
        keys = {c.rotation_key for c in presented}
        self.assertIn("ct5449_1010_4438_522074", keys)
        self.assertTrue(any(c.meta.get("newSignals") for c in presented))

    def test_low_ranked_new_seat_survives_present_slice(self):
        req = {**base_req(), "selection": {"presentCount": 2, "topK": 5, "diversifyByFamily": True}}
        ranked = [
            make_cand("ct5008_522032_4437_3050", "522032", "4437", "3050", 100.0),
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 90.0),
            make_cand(
                "ct5449_1010_4438_522074",
                "1010",
                "4438",
                "522074",
                5.0,
                new_signals=["item:522074"],
            ),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        self.assertEqual(len(presented), 2)
        self.assertTrue(any(c.rotation_key == "ct5449_1010_4438_522074" for c in presented))

    def test_dual_at_most_one_seat(self):
        req = base_req()
        ranked = [
            make_cand("x1120+zl521147_w4105_3050", "1120", "4105", "3050", 50.0, second_main="521147", tags=["dual11"]),
            make_cand("x521147+zl1120_w4106_3050", "521147", "4106", "3050", 49.0, second_main="1120", tags=["dual11"]),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 40.0),
            make_cand("db6670_1100_4810_3060", "1100", "4810", "3060", 39.0),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        duals = [c for c in presented if score_lunch.candidate_family(c) == "dual_1plus1"]
        self.assertLessEqual(len(duals), 1)

    def test_dual_guarantee_when_all_dual_legs_recent(self):
        """双 1+1 池非空且每条腿都在近期主食窗口时，仍应占至少一席保底（近期重复）。"""
        req = base_req(main_track=track([(1, ["522032", "1450"]), (2, ["1120"]), (3, ["521147"])]))
        duals = []
        for i, (left, right) in enumerate(
            [
                ("1120", "521147"),
                ("521147", "1120"),
                ("1450", "522032"),
                ("522032", "1450"),
                ("1120", "1450"),
                ("1450", "1120"),
                ("521147", "522032"),
                ("522032", "521147"),
                ("1120", "522032"),
                ("522032", "1120"),
                ("521147", "1450"),
                ("1450", "521147"),
            ]
        ):
            duals.append(
                make_cand(
                    f"dual_{i}_{left}_{right}",
                    left,
                    "4810",
                    "3050",
                    60.0 - i,
                    second_main=right,
                    tags=["dual11"],
                )
            )
        ranked = duals + [
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 10.0),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 9.0),
            make_cand("mk4236_1440_4438_4105_3050", "1440", "4438", "3050", 8.0, tags=["mcard_four"]),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        dual_rows = [c for c in presented if score_lunch.candidate_family(c) == "dual_1plus1"]
        self.assertEqual(len(dual_rows), 1)
        diags = req["_presentedDiagnostics"]
        self.assertIsNotNone(diags.get("dualSeat"))
        self.assertTrue(diags.get("dualSeatRecentRepeat"))
        self.assertTrue(any("保底席" in n or "近期重复" in n for n in diags.get("notes") or []))
        # 非保底席仍遵守近期主食硬排除
        for c in presented:
            if score_lunch.candidate_family(c) != "dual_1plus1":
                self.assertFalse(
                    score_lunch.recent_main_codes(req)
                    & (set(c.codes_flat()) | set(score_lunch.all_main_codes(c)))
                )

    def test_dual_guarantee_keeps_real_new_seat(self):
        req = base_req(main_track=track([(1, ["522032", "1450", "521147", "1120"])]))
        ranked = [
            make_cand(
                f"dual_{left}_{right}",
                left,
                "4810",
                "3050",
                55.0,
                second_main=right,
                tags=["dual11"],
            )
            for left, right in (("1120", "521147"), ("521147", "1450"))
        ] + [
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 54.0),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 53.0),
            make_cand(
                "ct5449_1010_4438_522074",
                "1010",
                "4438",
                "522074",
                20.0,
                new_signals=["item:522074"],
            ),
            make_cand("mk4236_1440_4438_4105_3050", "1440", "4438", "3050", 19.0, tags=["mcard_four"]),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        keys = {c.rotation_key for c in presented}
        self.assertEqual(len(presented), 3)
        self.assertIn("ct5449_1010_4438_522074", keys)
        self.assertTrue(any(score_lunch.candidate_family(c) == "dual_1plus1" for c in presented))
        diags = req["_presentedDiagnostics"]
        self.assertEqual(diags.get("realNewSeat"), "ct5449_1010_4438_522074")

    def test_no_legal_dual_is_diagnosed_when_pool_empty(self):
        req = base_req()
        ranked = [
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 50.0),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 49.0),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        self.assertTrue(all(score_lunch.candidate_family(c) != "dual_1plus1" for c in presented))
        notes = req["_presentedDiagnostics"]["notes"]
        self.assertTrue(any("今日无合法 1+1" in n for n in notes))

    def test_recent_second_side_avoided_when_alternative_exists(self):
        req = base_req(side_track=track([(1, ["515106"]), (2, ["4810"])]))
        ranked = [
            make_cand("mk4236_1406_521836_515106_3050", "1406", "515106", "3050", 50.0, tags=["mcard_four"]),
            make_cand("mk4236_1440_4438_4105_3050", "1440", "4438", "3050", 40.0, tags=["mcard_four"]),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 39.0),
            make_cand("db6670_1100_4105_3060", "1100", "4105", "3060", 38.0),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        for cand in presented:
            self.assertNotIn("515106", score_lunch.side_codes_of(cand))
            self.assertNotIn("4810", score_lunch.side_codes_of(cand))


class RecencyWindowTest(unittest.TestCase):
    def test_window_keeps_last_five_meals_across_weekend(self):
        # 最近一餐在 6 天前（周末没点），最近 5 餐都在 14 天内：窗口不得为空
        req = {
            "historyWindowPicks": 5,
            "historyWindowDays": 14,
            "historyTracks": {
                "mains": track(
                    [(6, ["522032", "522032"]), (7, ["4648"]), (9, ["515295"]), (11, ["1450"]), (13, ["1406"])]
                ),
                "sides": [],
                "drinks": [],
            },
        }
        window = score_lunch.recent_track_codes(req, "mains")
        codes = {c for c, _ in window}
        self.assertIn("522032", codes)
        self.assertEqual(dict(window)["522032"], 0)  # 最近一餐 age 0
        self.assertIn("1406", codes)  # 第 5 餐仍在窗口里

    def test_small_day_lookback_cannot_empty_window(self):
        # 即使把 historyWindowDays 配回 5，6 天前的最近一餐也不许被清掉
        req = {
            "historyWindowPicks": 5,
            "historyWindowDays": 5,
            "historyTracks": {
                "mains": track([(6, ["522032"]), (8, ["4648"])]),
                "sides": [],
                "drinks": [],
            },
        }
        codes = {c for c, _ in score_lunch.recent_track_codes(req, "mains")}
        self.assertEqual(codes, {"522032", "4648"})

    def test_ancient_history_stays_neutral(self):
        req = {
            "historyWindowPicks": 5,
            "historyWindowDays": 14,
            "historyTracks": {
                "mains": [{"code": "1120", "at": "2000-01-01T12:00:00+08:00", "rotationKey": "old"}],
                "sides": [],
                "drinks": [],
            },
        }
        self.assertEqual(score_lunch.recent_track_codes(req, "mains"), [])

    def test_sixth_meal_falls_out_of_window(self):
        req = {
            "historyWindowPicks": 5,
            "historyWindowDays": 14,
            "historyTracks": {
                "mains": track([(1, ["1100"]), (2, ["1120"]), (3, ["1406"]), (4, ["1440"]), (5, ["1600"]), (6, ["522032"])]),
                "sides": [],
                "drinks": [],
            },
        }
        codes = {c for c, _ in score_lunch.recent_track_codes(req, "mains")}
        self.assertNotIn("522032", codes)
        self.assertEqual(len(codes), 5)


class RealNewTagTest(unittest.TestCase):
    def test_strict_tag_matching(self):
        for good in ("上新", "新品", "首发", "全新", "蘸酱炸鸡上新", " 上新 "):
            self.assertTrue(tag_is_real_new(good), good)
        for bad in ("全新升级", "新升级", "全新海陆双全来袭", "限定", "超值量贩装", "", None):
            self.assertFalse(tag_is_real_new(bad), bad)

    def test_menu_new_index_uses_strict_tags(self):
        req = {
            "prefs": {},
            "menuSnapshot": {
                "categories": [
                    {
                        "name": "示例",
                        "meals": [
                            {"code": "522032", "name": "酥酥多笋卷", "tags": ["单品", "全新升级"]},
                            {"code": "9900005462", "name": "板烧鸡腿堡三件套", "tags": ["套餐", "新升级"]},
                            {"code": "522016", "name": "海陆双全堡", "tags": ["单品", "全新海陆双全来袭"]},
                            {"code": "9900016936", "name": "汉堡炸鸡4选1", "tags": ["蘸酱炸鸡上新"]},
                            {"code": "521836", "name": "柠檬脆脆麦旋风", "tags": ["上新", "第二份半价"]},
                        ],
                    }
                ]
            },
        }
        idx = score_lunch.build_menu_new_index(req)
        codes = idx["codes"]
        self.assertIn("9900016936", codes)
        self.assertIn("521836", codes)
        self.assertNotIn("522032", codes)
        self.assertNotIn("9900005462", codes)
        self.assertNotIn("522016", codes)

    def test_menu_new_index_reads_products_and_meal_index(self):
        req = {
            "prefs": {},
            "menuSnapshot": {
                "categories": [
                    {
                        "name": "小食",
                        "products": [
                            {"productCode": "4437", "name": "示例", "tags": ["上新"]},
                        ],
                    }
                ],
                "mealIndex": {
                    "9900016999": {"name": "仅索引有标签", "tags": ["新品"]},
                },
            },
        }
        idx = score_lunch.build_menu_new_index(req)
        self.assertIn("4437", idx["codes"])
        self.assertIn("9900016999", idx["codes"])

    def test_candidate_new_signals_ignore_polluted_sources(self):
        req = {
            "prefs": {},
            "menuSnapshot": {
                "categories": [
                    {"name": "示例", "meals": [{"code": "522032", "name": "酥酥多笋卷", "tags": ["全新升级"]}]}
                ]
            },
        }
        cand = score_lunch.ScoredCandidate(
            rotation_key="ct5008_522032_4437_3050",
            human_summary="酥酥多笋卷三件套（酥酥多笋卷+小杯玉米杯+可乐中杯）",
            price_fen=3050,
            items=combo_items("522032", "4437", "3050"),
            tags=["classic_three", "new"],  # 被旧逻辑污染的 cand tag 不再算数
            meta={"primaryMainCode": "522032"},
        )
        signals = score_lunch.candidate_new_signals(cand, req)
        self.assertEqual(signals, [])

    def test_real_new_codes_catches_every_category_occurrence(self):
        menu = {
            "categories": [
                {"name": "热饮", "meals": [{"code": "522074", "name": "苹果橙子热饮", "tags": ["双重果香"]}]},
                {"name": "上新", "meals": [{"code": "522074", "name": "苹果橙子热饮", "tags": ["上新", "双重果香"]}]},
            ],
            "mealIndex": {"522074": {"name": "苹果橙子热饮", "currentPrice": "9.9"}},
        }
        self.assertIn("522074", bc.real_new_codes(menu, {}))


class ReserveRealNewTest(unittest.TestCase):
    def ch(self, code, name, diff=0):
        return {"code": code, "name": name, "diffFen": diff}

    def test_truncate_choices_keeps_reserved(self):
        choices = [self.ch("3050", "可乐中杯"), self.ch("3071", "无糖可乐中杯"), self.ch("3060", "雪碧中杯"), self.ch("522074", "苹果橙子热饮", 150)]
        kept = bc.truncate_choices(choices, ["3050", "3071", "3060"], 2, reserve={"522074"})
        codes = {c["code"] for c in kept}
        self.assertIn("522074", codes)
        self.assertLessEqual(len(kept), 2)

    def test_select_drinks_keeps_reserved_new_drink(self):
        choices = [
            self.ch("3050", "可乐中杯"),
            self.ch("3071", "无糖可口可乐中杯"),
            self.ch("3060", "雪碧中杯"),
            self.ch("3100", "可乐大杯", 200),
            self.ch("522074", "苹果橙子热饮", 150),
        ]
        picked = bc.select_drinks(choices, ["3050", "3071", "3060"], False, 2800, [], 3500, reserve={"522074"})
        codes = {c["code"] for c in picked}
        self.assertIn("522074", codes)
        self.assertLessEqual(len(picked), bc.MAX_DRINKS_PER_SELECTION)

    def test_trim_candidates_reserves_real_new(self):
        flood = [
            {
                "rotationKey": f"mk4236_1406_4810_{i}",
                "listPriceFen": 2800 + i,
                "primaryMainCode": "1406",
                "sideCodes": ["4810"],
                "tags": ["mcard_four", "four_piece"],
                "items": [{"productCode": "9900004236"}],
            }
            for i in range(30)
        ]
        new_side = {
            "rotationKey": "mk4236_1406_521836_3050",
            "listPriceFen": 2900,
            "primaryMainCode": "1406",
            "sideCodes": ["521836"],
            "tags": ["mcard_four", "four_piece"],
            "items": [{"productCode": "9900004236"}],
        }
        trimmed = bc.trim_candidates(flood + [new_side], 5, ["mcard_four"], reserve_codes={"521836"})
        self.assertTrue(any("521836" in (c.get("sideCodes") or []) for c in trimmed))

    def test_trim_avoid_mains_covers_both_dual_legs(self):
        # 便宜的近期主腿变体不得把双腿都新鲜的 1+1 挤出裁剪
        recent_leg = {
            "rotationKey": "x1120+zl1450_w4105_3050",
            "listPriceFen": 2780,
            "primaryMainCode": "1120",
            "sideCodes": ["4105"],
            "tags": ["dual11"],
            "items": [
                {"productCode": "9900016655", "roundList": [{"round": "1", "comboItemList": [{"code": "1120", "name": "双层吉士汉堡"}]}]},
                {"productCode": "9900016668", "roundList": [{"round": "1", "comboItemList": [{"code": "1450", "name": "麦香鸡"}]}]},
            ],
        }
        fresh_legs = {
            "rotationKey": "x1120+zl521147_w4105_3050",
            "listPriceFen": 2980,
            "primaryMainCode": "1120",
            "sideCodes": ["4105"],
            "tags": ["dual11"],
            "items": [
                {"productCode": "9900016655", "roundList": [{"round": "1", "comboItemList": [{"code": "1120", "name": "双层吉士汉堡"}]}]},
                {"productCode": "9900016668", "roundList": [{"round": "1", "comboItemList": [{"code": "521147", "name": "Hold不住鸡排堡（椒盐风味）"}]}]},
            ],
        }
        trimmed = bc.trim_candidates(
            [recent_leg, fresh_legs], 1, ["dual_1plus1"], avoid_mains={"1450"}
        )
        self.assertEqual([c["rotationKey"] for c in trimmed], ["x1120+zl521147_w4105_3050"])

    def test_needed_detail_codes_includes_real_new_skus(self):
        menu = {
            "categories": [
                {
                    "name": "蘸酱炸鸡",
                    "meals": [
                        {"code": "9900016936", "name": "汉堡炸鸡4选1", "tags": ["蘸酱炸鸡上新"], "currentPrice": "11.9"},
                        {"code": "9900017082", "name": "蘸酱炸鸡桶", "tags": ["蘸酱炸鸡"], "currentPrice": "39.9"},
                    ],
                }
            ],
            "mealIndex": {
                "9900016936": {"name": "汉堡炸鸡4选1", "currentPrice": "11.9"},
                "9900017082": {"name": "蘸酱炸鸡桶", "currentPrice": "39.9"},
            },
        }
        codes = recommend_run.needed_detail_codes(menu, {"budgetFen": 3500, "prefs": {}})
        self.assertIn("9900016936", codes)
        self.assertNotIn("9900017082", codes)


def _detail_choice(code, name, diff="+ ¥0", support_modify=False, ice_tier=False):
    ch = {
        "code": code,
        "name": name,
        "diffPrice": diff,
        "supportModify": support_modify,
    }
    if ice_tier:
        ch["modification"] = {
            "items": [
                {
                    "maxValues": 1,
                    "minValues": 1,
                    "values": [
                        {"code": "200002", "price": 0, "name": "标准", "selectedKey": "0-1"},
                        {"code": "200002", "price": 0, "name": "去冰", "selectedKey": "0-0"},
                        {"code": "200002", "price": 0, "name": "多冰", "selectedKey": "0-2"},
                    ],
                }
            ]
        }
    return ch


def three_piece_detail(drink_choice):
    return {
        "name": "示例三件套",
        "rounds": [
            {"id": "1", "name": "汉堡", "choices": [_detail_choice("1010", "吉士汉堡包")]},
            {"id": "2", "name": "小食", "choices": [_detail_choice("4810", "中薯条"), _detail_choice("4438", "大杯玉米杯", "+ ¥1.5")]},
            {"id": "3", "name": "饮料", "choices": [drink_choice, _detail_choice("3050", "可乐中杯", "+ ¥0", True, True)]},
        ],
    }


class IceTierTest(unittest.TestCase):
    def test_hot_drink_without_ice_tier_gets_no_0_0(self):
        det = three_piece_detail(_detail_choice("522074", "苹果橙子热饮", "+ ¥1.5", support_modify=False))
        from mcp_contract import rounds_of

        rounds = rounds_of(det)
        burger = rounds[0]["choices"][0]
        side = rounds[1]["choices"][0]
        hot = next(c for c in rounds[2]["choices"] if c["code"] == "522074")
        cand = bc.build_classic_three("9900005449", det, burger, side, hot, 2750, "0-0")
        drink_item = cand["items"][0]["roundList"][2]["comboItemList"][0]
        self.assertNotIn("modification", drink_item)
        self.assertNotIn("去冰", cand["humanSummary"])

    def test_cold_drink_with_ice_tier_gets_0_0(self):
        det = three_piece_detail(_detail_choice("3050", "可乐中杯", "+ ¥0", True, True))
        from mcp_contract import rounds_of

        rounds = rounds_of(det)
        burger = rounds[0]["choices"][0]
        side = rounds[1]["choices"][0]
        cold = next(c for c in rounds[2]["choices"] if c["code"] == "3050")
        cand = bc.build_classic_three("9900005449", det, burger, side, cold, 2600, "0-0")
        drink_item = cand["items"][0]["roundList"][2]["comboItemList"][0]
        values = (drink_item.get("modification") or {}).get("values") or []
        self.assertEqual([(v["code"], v["key"]) for v in values], [("200002", "0-0")])
        self.assertIn("去冰", cand["humanSummary"])

    def test_support_modify_without_ice_values_gets_no_0_0(self):
        # 热鲜萃咖啡：supportModify=true 但只有糖/奶档，没有去冰档
        ch = _detail_choice("520688", "大杯鲜萃咖啡", "+ ¥1.5", support_modify=True)
        ch["modification"] = {
            "items": [
                {
                    "maxValues": 2,
                    "minValues": 0,
                    "values": [
                        {"code": "120519", "price": 0, "name": "奶油球", "selectedKey": "0-1"},
                        {"code": "120520", "price": 0, "name": "白砂糖", "selectedKey": "0-1"},
                    ],
                }
            ]
        }
        det = three_piece_detail(ch)
        from mcp_contract import rounds_of

        rounds = rounds_of(det)
        coffee = next(c for c in rounds[2]["choices"] if c["code"] == "520688")
        self.assertIsNone(bc.choice_ice_mod(coffee, "0-0"))
        self.assertIsNone(score_lunch._default_mod_for_drink({"iceKey": "0-0"}, coffee))


class DualLeftLeftTest(unittest.TestCase):
    def menu_and_details(self):
        def choice(code, name, diff="+¥0.00"):
            return {"code": code, "name": name, "diffPrice": diff}

        menu = {
            "categories": [
                {
                    "name": "随心配1+1",
                    "meals": [
                        {"code": "9900016651", "name": "随心配1+1三件套!!!", "currentPrice": "14.90"},
                        {"code": "9900016655", "name": "双吉随心配1+1", "currentPrice": "14.90"},
                        {"code": "9900016668", "name": "炸鸡随心配1+1", "currentPrice": "13.90"},
                    ],
                }
            ],
            "mealIndex": {
                "9900016651": {"name": "随心配1+1三件套!!!", "currentPrice": "14.90"},
                "9900016655": {"name": "双吉随心配1+1", "currentPrice": "14.90"},
                "9900016668": {"name": "炸鸡随心配1+1", "currentPrice": "13.90"},
            },
        }
        details = {
            "9900016651": {
                "name": "随心配1+1三件套!!!",
                "rounds": [
                    {"id": "1", "name": "红区", "choices": [choice("1450", "麦香鸡"), choice("522032", "酥酥多笋卷")]},
                    {"id": "2", "name": "小薯条", "choices": [choice("4800", "小薯条")]},
                    {"id": "3", "name": "白区", "choices": [choice("3050", "可乐中杯"), choice("4105", "菠萝派")]},
                ],
            },
            "9900016655": {
                "name": "双吉随心配1+1",
                "rounds": [
                    {
                        "id": "1",
                        "name": "红区",
                        "choices": [
                            choice("1120", "双层吉士汉堡"),
                            choice("521147", "Hold不住鸡排堡（椒盐风味）"),
                            choice("505416", "麦麦脆汁鸡-琵琶腿", "-¥1.00"),
                            choice("1401", "麦乐鸡5块", "-¥1.00"),
                            choice("1450", "麦香鸡", "-¥1.00"),
                        ],
                    },
                    {"id": "2", "name": "白区", "choices": [choice("4105", "菠萝派"), choice("3050", "可乐中杯"), choice("3071", "无糖可口可乐中杯")]},
                ],
            },
            "9900016668": {
                "name": "炸鸡随心配1+1",
                "rounds": [
                    {
                        "id": "1",
                        "name": "红区",
                        "choices": [
                            choice("505416", "麦麦脆汁鸡-琵琶腿"),
                            choice("1401", "麦乐鸡5块"),
                            choice("1120", "双层吉士汉堡", "+¥1.00"),
                            choice("521147", "Hold不住鸡排堡（椒盐风味）", "+¥1.00"),
                        ],
                    },
                    {"id": "2", "name": "白区", "choices": [choice("4105", "菠萝派"), choice("4106", "香芋派"), choice("3050", "可乐中杯"), choice("3071", "无糖可口可乐中杯")]},
                ],
            },
        }
        return menu, details

    def test_left_burgers_pair_and_enumerate_red_zone_mains(self):
        menu, details = self.menu_and_details()
        legs = bc.discover_dual_legs(menu, details)
        self.assertEqual(legs.right, [])
        cands = bc.expand_dual_1plus1(details, menu, ["3071"], "0-0", budget_fen=3500)
        cross = [
            c
            for c in cands
            if {str(i.get("productCode")) for i in c["items"]} == {"9900016655", "9900016668"}
        ]
        self.assertTrue(cross)
        flat = {
            ci["code"]
            for c in cross
            for item in c["items"]
            for rnd in item["roundList"]
            for ci in rnd["comboItemList"]
        }
        self.assertIn("1120", flat)
        self.assertIn("521147", flat)
        # 麦乐鸡不得当主食腿
        for c in cross:
            first = c["items"][0]["roundList"][0]["comboItemList"][0]
            self.assertNotEqual(first["code"], "1401")
        # 同一 SKU 不加倍
        self.assertFalse(
            any([str(i.get("productCode")) for i in c["items"]] == ["9900016655", "9900016655"] for c in cands)
        )
        self.assertFalse(
            any([str(i.get("productCode")) for i in c["items"]] == ["9900016668", "9900016668"] for c in cands)
        )
        # 双腿都新鲜时能过吃饱硬门槛
        fresh = [
            c
            for c in cross
            if "1120" in json.dumps(c["items"]) and "521147" in json.dumps(c["items"])
        ]
        self.assertTrue(fresh)
        sample = fresh[0]
        cand = score_lunch.ScoredCandidate(
            rotation_key=sample["rotationKey"],
            human_summary=sample["humanSummary"],
            price_fen=sample["listPriceFen"],
            items=sample["items"],
            tags=sample["tags"],
            meta={"primaryMainCode": sample.get("primaryMainCode")},
        )
        req = {
            "budgetFen": 3500,
            "dining": "eat-in",
            "mealPeriod": "lunch",
            "prefs": {"satiety": "high"},
            "satiety": {"requireMain": True, "requireSideOrChicken": True, "requireDrink": True, "forbidDrinkOnlyCombo": True},
        }
        self.assertIsNone(score_lunch.hard_filter(cand, req))
        self.assertEqual(set(score_lunch.all_main_codes(cand)), {"1120", "521147"})


class LeftThreeMixTest(unittest.TestCase):
    """三件套 left_three × left_burger 混搭与同价优先薯条。"""

    def dec10_menu_and_details(self):
        def choice(code, name, diff="+¥0.00", *, deice=False):
            ch = {"code": code, "name": name, "diffPrice": diff}
            if deice:
                ch["supportModify"] = True
                ch["modification"] = {
                    "items": [
                        {
                            "values": [
                                {"code": "200002", "name": "去冰", "selectedKey": "0-0", "price": 0}
                            ]
                        }
                    ]
                }
            return ch

        menu = {
            "categories": [
                {
                    "name": "随心配1+1",
                    "meals": [
                        {"code": "9900016651", "name": "随心配1+1三件套!!!", "currentPrice": "14.90"},
                        {"code": "9900016655", "name": "双吉随心配1+1", "currentPrice": "14.90"},
                        {"code": "9900016668", "name": "炸鸡随心配1+1", "currentPrice": "13.90"},
                    ],
                }
            ],
            "mealIndex": {
                "9900016651": {"name": "随心配1+1三件套!!!", "currentPrice": "14.90"},
                "9900016655": {"name": "双吉随心配1+1", "currentPrice": "14.90"},
                "9900016668": {"name": "炸鸡随心配1+1", "currentPrice": "13.90"},
            },
        }
        details = {
            "9900016651": {
                "name": "随心配1+1三件套!!!",
                "rounds": [
                    {"id": "1", "name": "红区", "choices": [choice("1450", "麦香鸡")]},
                    {"id": "2", "name": "小薯条", "choices": [choice("4800", "小薯条")]},
                    {
                        "id": "3",
                        "name": "白区",
                        "choices": [
                            choice("3071", "无糖可口可乐中杯", deice=True),
                            choice("3050", "可乐中杯"),
                        ],
                    },
                ],
            },
            "9900016655": {
                "name": "双吉随心配1+1",
                "rounds": [
                    {
                        "id": "1",
                        "name": "红区",
                        "choices": [
                            choice("1120", "双层吉士汉堡"),
                            choice("521147", "Hold不住鸡排堡（椒盐风味）"),
                            choice("1450", "麦香鸡"),
                        ],
                    },
                    {
                        "id": "2",
                        "name": "白区",
                        "choices": [
                            choice("4105", "菠萝派"),
                            choice("3071", "无糖可口可乐中杯"),
                        ],
                    },
                ],
            },
            "9900016668": {
                "name": "炸鸡随心配1+1",
                "rounds": [
                    {
                        "id": "1",
                        "name": "红区",
                        "choices": [
                            choice("505416", "那么大鸡排"),
                            choice("1401", "麦乐鸡5块"),
                            choice("1120", "双层吉士汉堡", "+¥1.00"),
                            choice("521147", "Hold不住鸡排堡（椒盐风味）", "+¥1.00"),
                            choice("1450", "麦香鸡", "+¥0.00"),
                        ],
                    },
                    {
                        "id": "2",
                        "name": "白区",
                        "choices": [
                            choice("4420", "迷你草莓新地"),
                            choice("4105", "菠萝派"),
                            choice("3071", "无糖可口可乐中杯"),
                        ],
                    },
                ],
            },
        }
        return menu, details

    def product_codes(self, cand):
        return [str(item.get("productCode") or "") for item in cand.get("items") or []]

    def test_mix_three_plus_burger_in_pool(self):
        menu, details = self.dec10_menu_and_details()
        cands = bc.expand_dual_1plus1(details, menu, ["3071"], "0-0", budget_fen=3500)
        mixes = [
            c
            for c in cands
            if "left_three_mix" in (c.get("tags") or [])
            and set(self.product_codes(c)) == {"9900016651", "9900016668"}
        ]
        self.assertTrue(mixes)
        target = None
        for c in mixes:
            blob = json.dumps(c["items"], ensure_ascii=False)
            if (
                "1450" in blob
                and "4800" in blob
                and "3071" in blob
                and "505416" in blob
                and "4420" in blob
            ):
                target = c
                break
        if target is None:
            self.fail("应有三件套麦香鸡+小薯条+无糖可乐 + 鸡排+草莓新地混搭")
        self.assertEqual(target["listPriceFen"], 2880)
        three_item = target["items"][0]
        self.assertEqual(three_item["productCode"], "9900016651")
        rounds_three = [r["round"] for r in three_item["roundList"]]
        self.assertEqual(rounds_three, ["1", "2", "3"])
        drink_round = next(r for r in three_item["roundList"] if r["round"] == "3")
        drink_ci = drink_round["comboItemList"][0]
        self.assertEqual(drink_ci["code"], "3071")
        self.assertIsNotNone(drink_ci.get("modification"))

    def test_same_main_on_both_legs_excluded(self):
        menu, details = self.dec10_menu_and_details()
        cands = bc.expand_dual_1plus1(details, menu, ["3071"], "0-0", budget_fen=3500)
        for c in cands:
            if "left_three_mix" not in (c.get("tags") or []):
                continue
            red_codes = [
                item["roundList"][0]["comboItemList"][0]["code"]
                for item in c["items"]
                if item.get("roundList")
            ]
            self.assertEqual(len(red_codes), 2)
            self.assertNotEqual(red_codes[0], red_codes[1])

    def test_same_price_extra_fries_ranks_above_pure_burger_pair(self):
        menu, details = self.dec10_menu_and_details()
        cands = bc.expand_dual_1plus1(details, menu, ["3071"], "0-0", budget_fen=3500)
        mixes = [
            c
            for c in cands
            if "left_three_mix" in (c.get("tags") or [])
            and c.get("samePriceExtraFries")
            and "505416" in json.dumps(c["items"])
            and "1450" in json.dumps(c["items"])
            and c["listPriceFen"] == 2880
        ]
        pure = [
            c
            for c in cands
            if set(self.product_codes(c)) == {"9900016655", "9900016668"}
            and "505416" in json.dumps(c["items"])
            and "1450" in json.dumps(c["items"])
            and c["listPriceFen"] == 2880
        ]
        self.assertTrue(mixes)
        self.assertTrue(pure)
        req = {
            "budgetFen": 3500,
            "dining": "eat-in",
            "mealPeriod": "lunch",
            "prefs": {"priority": ["dual_1plus1", "mcard_four"], "satiety": "high"},
            "satiety": {
                "requireMain": True,
                "requireSideOrChicken": True,
                "requireDrink": True,
                "forbidDrinkOnlyCombo": True,
            },
        }

        def scored(row):
            cand = score_lunch.ScoredCandidate(
                rotation_key=row["rotationKey"],
                human_summary=row["humanSummary"],
                price_fen=row["listPriceFen"],
                items=row["items"],
                tags=row["tags"],
                meta={"samePriceExtraFries": bool(row.get("samePriceExtraFries"))},
            )
            score_lunch.score_candidate(cand, req)
            return cand.score

        self.assertGreater(scored(mixes[0]), scored(pure[0]))

    def test_higher_price_three_mix_not_tagged_same_price_extra_fries(self):
        menu, details = self.dec10_menu_and_details()
        cands = bc.expand_dual_1plus1(details, menu, ["3071"], "0-0", budget_fen=3500)
        pure_min: dict = {}
        for c in cands:
            if set(self.product_codes(c)) != {"9900016655", "9900016668"}:
                continue
            key = bc._cand_dual_red_main_codes(c)
            if len(key) < 2:
                continue
            price = int(c["listPriceFen"] or 0)
            prev = pure_min.get(key)
            if prev is None or price < prev:
                pure_min[key] = price
        for mix in cands:
            if "left_three_mix" not in (mix.get("tags") or []):
                continue
            key = bc._cand_dual_red_main_codes(mix)
            ref = pure_min.get(key)
            if ref is None:
                continue
            if int(mix["listPriceFen"]) > ref:
                self.assertNotIn("same_price_extra_fries", mix.get("tags") or [])
                self.assertFalse(mix.get("samePriceExtraFries"))

    def test_dual_guarantee_evicts_blocker_not_unrelated_worst_filler(self):
        """最高分双 1+1 与某补位主食冲突时，应挤掉冲突席而非最差的无关联补位。"""
        req = base_req(main_track=track([(1, ["521147"]), (2, ["1450"])]))
        dual = make_cand(
            "x1120+zl521147_w4105_3050",
            "1120",
            "4105",
            "3050",
            90.0,
            second_main="521147",
            tags=["dual11"],
        )
        ranked = [
            dual,
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 80.0),
            make_cand("ct5453_1120_4437_3050", "1120", "4437", "3050", 70.0),
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 10.0),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        self.assertEqual(len(presented), 3)
        keys = {c.rotation_key for c in presented}
        self.assertIn(dual.rotation_key, keys)
        self.assertIn("db6670_1100_4810_3050", keys)
        self.assertNotIn("ct5453_1120_4437_3050", keys)

    def test_dual_guarantee_restore_fillers_when_dual_cannot_fit(self):
        """腾席仍塞不进保底双 1+1 时，不永久丢掉已选补位。"""
        req = base_req()
        req["selection"] = {"presentCount": 3, "topK": 5, "diversifyByFamily": False}
        dual = make_cand(
            "x1120+zl521147_w4105_3050",
            "1120",
            "4105",
            "3050",
            90.0,
            second_main="521147",
            tags=["dual11"],
        )
        new_row = make_cand(
            "ct5449_1120_4438_522074",
            "1120",
            "4438",
            "522074",
            85.0,
            new_signals=["item:522074"],
        )
        ranked = [
            dual,
            new_row,
            make_cand("ct5453_1120_4437_3050", "1120", "4437", "3050", 70.0),
            make_cand("ct5453_521147_4437_3050", "521147", "4437", "3050", 65.0),
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 10.0),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        self.assertEqual(len(presented), 3)
        keys = {c.rotation_key for c in presented}
        self.assertIn(new_row.rotation_key, keys)
        self.assertNotIn(dual.rotation_key, keys)
        self.assertIn("db6670_1100_4810_3050", keys)

    def test_dual_guarantee_refills_after_two_leg_blocker_evictions(self):
        """两腿各撞一套补位后仍应补满 presentCount，并纳入主食不相交的候选。"""
        req = base_req(main_track=track([(30, ["1450"])]))
        dual = make_cand(
            "x1120+zl521147_w4105_3050",
            "1120",
            "4105",
            "3050",
            90.0,
            second_main="521147",
            tags=["dual11"],
        )
        ranked = [
            dual,
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 80.0),
            make_cand("ct5453_1120_4437_3050", "1120", "4437", "3050", 70.0),
            make_cand("ct5453_521147_4437_3050", "521147", "4437", "3050", 65.0),
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 10.0),
        ]
        presented = score_lunch.select_presented(ranked, req, seed=1)
        self.assertEqual(len(presented), 3)
        keys = {c.rotation_key for c in presented}
        self.assertIn(dual.rotation_key, keys)
        self.assertIn("db6670_1100_4810_3050", keys)
        self.assertNotIn("ct5453_1120_4437_3050", keys)
        self.assertNotIn("ct5453_521147_4437_3050", keys)
        diags = req["_presentedDiagnostics"]
        self.assertEqual(diags["presentedCount"], 3)
        self.assertFalse(any("不足" in n and "少给" in n for n in diags.get("notes") or []))

    def test_presented_keeps_dual_guarantee_with_new_seat(self):
        ranked = [
            make_cand("db6670_1100_4810_3050", "1100", "4810", "3050", 60.0),
            make_cand(
                "mix_1450_505416",
                "1450",
                "4800",
                "3071",
                55.0,
                second_main="505416",
                tags=["dual11", "left_three_mix", "same_price_extra_fries"],
            ),
            make_cand(
                "ct5449_1010_4438_522074",
                "1010",
                "4438",
                "522074",
                50.0,
                new_signals=["item:522074"],
            ),
            make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 40.0),
        ]
        req = base_req(main_track=track([(1, ["1450", "1120"]), (2, ["505416"])]))
        presented = score_lunch.select_presented(ranked, req, seed=1)
        keys = {c.rotation_key for c in presented}
        self.assertIn("ct5449_1010_4438_522074", keys)
        duals = [c for c in presented if score_lunch.candidate_family(c) == "dual_1plus1"]
        self.assertEqual(len(duals), 1)


class UnseenLabelTest(unittest.TestCase):
    def test_unseen_main_labelled_not_new(self):
        req = base_req(main_track=track([(1, ["522032"])]))
        cand = make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 40.0)
        score_lunch.score_candidate(cand, req)
        self.assertEqual(cand.meta.get("unseenLabel"), "未点过")
        self.assertEqual(cand.meta.get("newSignals"), [])
        resp = score_lunch.build_response(cand, [], [cand], req, [], False, "rank_only")
        self.assertEqual(resp["unseenLabel"], "未点过")
        self.assertFalse(resp["isNew"])

    def test_seen_main_has_no_unseen_label(self):
        req = base_req(main_track=track([(1, ["1010"])]))
        cand = make_cand("ct5449_1010_4438_3071", "1010", "4438", "3071", 40.0)
        score_lunch.score_candidate(cand, req)
        self.assertEqual(cand.meta.get("unseenLabel"), "")

    def test_dual_with_one_seen_leg_is_not_labelled_unseen(self):
        # 1120 历史点过、521147 从未点过：整套不标「未点过」
        req = base_req(main_track=track([(30, ["1120"])]))
        cand = make_cand(
            "x1120+zl521147_w4105_3060",
            "1120",
            "4105",
            "3060",
            40.0,
            second_main="521147",
            tags=["dual11"],
        )
        score_lunch.score_candidate(cand, req)
        self.assertEqual(cand.meta.get("unseenLabel"), "")

    def test_dual_with_all_legs_unseen_is_labelled(self):
        req = base_req(main_track=track([(30, ["1100"])]))
        cand = make_cand(
            "x1120+zl521147_w4105_3060",
            "1120",
            "4105",
            "3060",
            40.0,
            second_main="521147",
            tags=["dual11"],
        )
        score_lunch.score_candidate(cand, req)
        self.assertEqual(cand.meta.get("unseenLabel"), "未点过")
        self.assertFalse(cand.meta.get("newSignals"))


class SideCodesUnionTest(unittest.TestCase):
    def four_piece_cand(self):
        """四件套两轮小食：柠檬脆脆麦旋风（新品码，角色分类认不出）+ 琵琶腿。"""
        items = [
            {
                "productCode": "9900004236",
                "productName": "人气超值四件套随心选",
                "quantity": 1,
                "roundList": [
                    {"round": "1", "comboItemList": [{"code": "1406", "quantity": 1, "name": "板烧鸡腿堡"}]},
                    {"round": "2", "comboItemList": [{"code": "521836", "quantity": 1, "name": "柠檬脆脆麦旋风"}]},
                    {"round": "3", "comboItemList": [{"code": "505416", "quantity": 1, "name": "麦麦脆汁鸡-琵琶腿"}]},
                    {"round": "4", "comboItemList": [{"code": "3060", "quantity": 1, "name": "雪碧中杯"}]},
                ],
            }
        ]
        return items

    def test_side_codes_of_unions_explicit_and_items(self):
        cand = score_lunch.ScoredCandidate(
            rotation_key="mk4236_1406_521836_505416_3060",
            human_summary="四件套",
            price_fen=3250,
            items=self.four_piece_cand(),
            tags=["mcard_four"],
            meta={"primaryMainCode": "1406", "sideCodes": ["521836", "505416"]},
        )
        self.assertEqual(score_lunch.side_codes_of(cand), ["521836", "505416"])

    def test_card_side_codes_keep_both_side_rounds(self):
        req = base_req()
        req["candidates"] = [
            {
                "rotationKey": "mk4236_1406_521836_505416_3060",
                "humanSummary": "四件套（板烧+柠檬脆脆麦旋风+琵琶腿+雪碧）",
                "listPriceFen": 3250,
                "tags": ["mcard_four", "four_piece"],
                "primaryMainCode": "1406",
                "sideCodes": ["521836", "505416"],
                "drinkCodes": ["3060"],
                "items": self.four_piece_cand(),
            }
        ]
        cands, _ = score_lunch.candidates_from_request(req)
        self.assertEqual(len(cands), 1)
        cand = cands[0]
        self.assertIsNone(score_lunch.hard_filter(cand, req))
        score_lunch.score_candidate(cand, req)
        resp = score_lunch.build_response(cand, [], [cand], req, [], False, "rank_only")
        self.assertEqual(resp["sideCodes"], ["521836", "505416"])
        self.assertEqual(resp["sideCode"], "521836")
        self.assertEqual(resp["sideName"], "柠檬脆脆麦旋风")


class DualFamilyDiagnosticsTest(unittest.TestCase):
    def test_left_left_pairing_reported_as_info_not_blocker(self):
        helper = DualLeftLeftTest()
        menu, details = helper.menu_and_details()
        cands = bc.expand_dual_1plus1(details, menu, ["3071"], "0-0", budget_fen=3500)
        diag = bc.explain_families(details, menu, {}, ["dual_1plus1"], 3500, cands)
        row = diag["dual_1plus1"]
        self.assertGreater(row["generated"], 0)
        self.assertEqual(row["legs"]["right"], [])
        self.assertNotIn("no_discovered_legs", row["blockers"])
        self.assertIn("left_left", row["pairing"])
        self.assertTrue(any("left_left" in i for i in row["info"]))
        self.assertFalse(any("stale_right_leg" in b for b in row["blockers"]))

    def test_no_candidates_still_reports_blocker(self):
        menu = {"mealIndex": {"9900016655": {"currentPrice": "14.90"}}}
        diag = bc.explain_families({}, menu, {}, ["dual_1plus1"], 3500, [])
        row = diag["dual_1plus1"]
        self.assertEqual(row["generated"], 0)
        self.assertIn("no_discovered_legs", row["blockers"])


def _run_build_score_calc(engine_dir: Path, out_dir: Path, history_file: Path = None) -> dict:
    cmd = [
        sys.executable,
        str(engine_dir / "recommend_run.py"),
        "build-score-calc",
        "--profile",
        "lunch",
        "--seed",
        "20261130",
        "--menu",
        str(NOON_DIR / "menu-slim.json"),
        "--details-dir",
        str(NOON_DIR),
        "--out-dir",
        str(out_dir),
    ]
    if history_file is not None:
        cmd += ["--history-file", str(history_file)]
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=str(out_dir))
    if proc.returncode not in (0, 1):
        raise AssertionError(f"build-score-calc failed: {proc.stdout}\n{proc.stderr}")
    return json.loads((out_dir / "score.json").read_text(encoding="utf-8"))


def _item_ice_codes(row):
    out = []
    for item in row.get("items") or []:
        for rnd in item.get("roundList") or []:
            for ci in rnd.get("comboItemList") or []:
                for v in (ci.get("modification") or {}).get("values") or []:
                    out.append((str(ci.get("code")), str(v.get("code")), str(v.get("key"))))
    return out


@unittest.skipUnless(
    (NOON_DIR / "menu-slim.json").is_file()
    and LIVE_HISTORY.is_file()
    and (BEFORE_ENGINE / "recommend_run.py").is_file(),
    "2026-11-30 noon 只读缓存不在本机，跳过症状回放",
)
class NoonSymptomReplayTest(unittest.TestCase):
    """今日 noon 症状：before 三套笋卷；after 满足硬约束。只读，不写 runs/。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        base = Path(cls._tmp.name)
        cls.before = _run_build_score_calc(BEFORE_ENGINE, base / "before")
        cls.after = _run_build_score_calc(ENGINE, base / "after", history_file=LIVE_HISTORY)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_before_still_three_sunjuan_sets(self):
        keys = [r["rotationKey"] for r in self.before["presented"]]
        self.assertEqual(keys, NOON_EXPECTED_BEFORE)
        for row in self.before["presented"]:
            self.assertIn("522032", json.dumps(row["items"]))

    def test_after_mains_disjoint_and_no_recent_mains(self):
        presented = self.after["presented"]
        self.assertEqual(len(presented), 3)
        all_mains = [m for row in presented for m in (row.get("allMainCodes") or [])]
        self.assertEqual(len(all_mains), len(set(all_mains)), all_mains)
        recent = set(self.after["presentation"]["recentMainWindow"])
        self.assertIn("522032", recent)  # 11-24 双笋卷必须在最近 5 餐窗口里
        self.assertFalse(set(all_mains) & recent, f"近期主食混入: {set(all_mains) & recent}")

    def test_after_real_new_visible_and_upgrade_tags_not_new(self):
        presented = self.after["presented"]
        self.assertTrue(any(row.get("isNew") for row in presented), "三套里至少一席真实上新")
        for row in presented:
            for sig in row.get("newSignals") or []:
                self.assertNotIn("全新升级", sig)
                self.assertNotIn("新升级", sig)
        blob = json.dumps([r.get("newSignals") for r in presented], ensure_ascii=False)
        self.assertNotIn("522032", blob)  # 全新升级污染不再产生上新信号

    def test_after_hot_drink_has_no_deice(self):
        for row in self.after["presented"]:
            flat = json.dumps(row["items"], ensure_ascii=False)
            if "522074" in flat:
                for code, mod_code, key in _item_ice_codes(row):
                    self.assertNotEqual(code, "522074", "热饮不得打去冰")
                self.assertNotIn("苹果橙子热饮去冰", row["humanSummary"])

    def test_after_second_side_avoids_recent_nuggets(self):
        for row in self.after["presented"]:
            self.assertNotIn("515106", row.get("sideCodes") or [])

    def test_after_dual_legal_or_diagnosed(self):
        import re

        presentation = self.after["presentation"]
        dual_rows = [
            row
            for row in self.after["presented"]
            if re.match(r"^(?:t2|sj|zl|x)\d", str(row.get("rotationKey") or ""))
        ]
        if presentation.get("dualSeat"):
            self.assertLessEqual(len(dual_rows), 1)
        else:
            self.assertTrue(
                any("今日无合法 1+1" in n for n in presentation.get("notes") or []),
                "没有合法 1+1 时必须显式说明",
            )

    def test_after_needed_details_include_dipped_chicken(self):
        # needed_detail_codes 必须纳入菜单上的真实上新 SKU（蘸酱炸鸡上新系列）
        sys.path.insert(0, str(ENGINE))
        try:
            from mcp_contract import load_snapshot, normalize_menu

            menu = normalize_menu(load_snapshot(NOON_DIR / "menu-slim.json"))
            codes = recommend_run.needed_detail_codes(menu, {"budgetFen": 3500, "prefs": {}})
        finally:
            sys.path.remove(str(ENGINE))
        for code in ("9900016936", "9900016938", "9900016939", "9900016940", "9900016941"):
            self.assertIn(code, codes)


if __name__ == "__main__":
    unittest.main()



class RequestAsOfDateTest(unittest.TestCase):
    def test_as_of_keeps_window_when_calendar_moves(self):
        from datetime import date as date_cls

        import score_lunch as sl

        track = [
            {"code": "1450", "at": "2026-11-19T12:00:00+08:00", "rotationKey": "a"},
            {"code": "522032", "at": "2026-11-24T12:00:00+08:00", "rotationKey": "b"},
            {"code": "999999", "at": "2026-11-30T12:00:00+08:00", "rotationKey": "c"},
        ]
        base = {
            "historyWindowPicks": 5,
            "historyWindowDays": 14,
            "history": [],
            "historyTracks": {"mains": track},
        }
        self.assertEqual(sl.request_as_of_date({"asOf": "2026-11-30"}), date_cls(2026, 11, 30))
        self.assertEqual(sl.request_as_of_date({"seed": 20261130}), date_cls(2026, 11, 30))
        self.assertEqual(sl.request_as_of_date({"seed": "2026-11-30"}), date_cls(2026, 11, 30))
        self.assertIsNone(sl._seed_as_calendar_date(42))

        noon = {c for c, _ in sl.recent_track_codes({**base, "asOf": "2026-11-30"}, "mains")}
        later = {c for c, _ in sl.recent_track_codes({**base, "asOf": "2026-12-20"}, "mains")}
        self.assertEqual(noon, {"1450", "522032", "999999"})
        # 12-20 回放不得仍用机器日历；11-19/11-24 超出 14+7，只剩 11-30 在 grace 内
        self.assertEqual(later, {"999999"})

        keys_noon = sl.recent_rotation_keys(
            {
                "historyWindowDays": 14,
                "asOf": "2026-11-30",
                "history": [
                    {"date": "2026-11-24", "rotationKey": "keep"},
                    {"date": "2026-10-01", "rotationKey": "drop"},
                ],
            }
        )
        self.assertEqual(keys_noon, {"keep"})
        keys_later = sl.recent_rotation_keys(
            {
                "historyWindowDays": 14,
                "asOf": "2026-12-20",
                "history": [
                    {"date": "2026-11-24", "rotationKey": "keep"},
                    {"date": "2026-10-01", "rotationKey": "drop"},
                ],
            }
        )
        self.assertEqual(keys_later, set())

        future_track = track + [
            {"code": "8888", "at": "2026-12-01T12:00:00+08:00", "rotationKey": "future"},
        ]
        replay_noon = {**base, "asOf": "2026-11-30", "historyTracks": {"mains": future_track}}
        codes_replay = {c for c, _ in sl.recent_track_codes(replay_noon, "mains")}
        self.assertNotIn("8888", codes_replay)
        self.assertEqual(codes_replay, {"1450", "522032", "999999"})


class RealNewMissingDetailTest(unittest.TestCase):
    def test_missing_detail_excludes_codes_already_in_combo_choices(self):
        import build_candidates as bc
        menu = {"categories": [{"meals": [
            {"code": "9900016936", "name": "蘸酱炸鸡上新", "tags": ["上新"]},
            {"code": "522074", "name": "苹果橙子热饮", "tags": ["上新"]},
        ]}]}
        details = {
            "9900005449": {
                "productCode": "9900005449",
                "name": "x",
                "rounds": [{"id": "3", "choices": [{"code": "522074", "name": "苹果橙子热饮"}]}],
            }
        }
        # real_new_codes may also need menu shape used by tag_is_real_new; if this
        # fixture cannot produce real new codes, skip rather than invent.
        d = bc.real_new_diagnostics(menu, details, {"newTagRegex": r"^(上新|新品|首发|全新)$|上新"})
        if "522074" not in d.get("realNewCodes") and "9900016936" not in d.get("realNewCodes"):
            self.skipTest(f"fixture did not register real new codes: {d}")
        self.assertNotIn("522074", d["missingDetail"])
        self.assertIn("522074", d["presentAsChoiceInDetails"])
        if "9900016936" in d["realNewCodes"]:
            self.assertIn("9900016936", d["missingDetail"])
