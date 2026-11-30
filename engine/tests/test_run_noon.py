import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "engine"
EXAMPLES = ENGINE / "examples"
sys.path.insert(0, str(ENGINE))

import recommend_run  # noqa: E402
import score_lunch  # noqa: E402

CST = timezone(timedelta(hours=8))


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def wrap_menu(menu: dict, *, trace: str = "t1") -> dict:
    return {
        "success": True,
        "data": menu,
        "datetime": "2026-11-30T11:48:59+08:00",
        "traceId": trace,
    }


class RunNoonPipelineTest(unittest.TestCase):
    def _seed_prewarm(self, tmp: Path, menu_wrap: dict) -> Path:
        raw = tmp / "menu-prewarm.json"
        raw.write_text(json.dumps(menu_wrap), encoding="utf-8")
        cache = tmp / "cache"
        prewarm = tmp / "prewarm"
        proc = subprocess.run(
            [
                sys.executable,
                str(ENGINE / "recommend_run.py"),
                "ingest-menu",
                "--profile",
                "lunch",
                "--raw",
                str(raw),
                "--cache-root",
                str(cache),
                "--out-dir",
                str(prewarm),
            ],
            capture_output=True,
            text=True,
            cwd=str(ENGINE),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        needed = load(prewarm / "needed-details.json").get("productCodes") or []
        fixtures = EXAMPLES / "fixtures" / "meal-details"
        for code in needed:
            src = fixtures / f"{code}.json"
            if src.is_file():
                (prewarm / f"{code}.json").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        return prewarm

    def test_fingerprint_hit_skips_new_detail_demand(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon = wrap_menu(menu, trace="t2")
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(noon), encoding="utf-8")
            out = base / "noon-out"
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
                    "--as-of",
                    "2026-11-30",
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
            body = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(body["status"], "ok")
            self.assertEqual(body["checkMenu"], "hit")
            self.assertTrue((out / "score.json").is_file())
            self.assertFalse((out / "merged-score.json").exists())

    def test_fingerprint_miss_lists_codes_without_score(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        other = deepcopy(menu)
        other["categories"][0]["meals"][0]["currentPrice"] = "99.00"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(other, trace="t-miss")), encoding="utf-8")
            out = base / "noon-out"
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
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            body = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(body["status"], "need_details")
            self.assertGreater(len(body.get("productCodes") or []), 0)
            self.assertFalse((out / "score.json").is_file())

    def test_full_run_writes_estimate_not_verified(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(menu, trace="t3")), encoding="utf-8")
            out = base / "noon-out"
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
            card = load(out / "estimate-card.json")
            self.assertEqual(card["priceLabel"], "估价")
            self.assertEqual(card["priceState"], "estimate")
            self.assertFalse(card["priceVerified"])
            self.assertTrue(card["needsQuoteBeforeConfirm"])
            self.assertEqual(card["phase"], "estimate_awaiting_quote")
            for row in card["presented"]:
                self.assertEqual(row["priceLabel"], "估价")
                self.assertFalse(row["priceVerified"])
                self.assertNotEqual(row.get("phase"), "quoted_awaiting_confirm")

    def test_present_labels_match_score_json_order(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(menu, trace="t4")), encoding="utf-8")
            out = base / "noon-out"
            subprocess.run(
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
                check=True,
                capture_output=True,
                text=True,
                cwd=str(ENGINE),
            )
            score = load(out / "score.json")
            card = load(out / "estimate-card.json")
            score_labels = [r.get("presentLabel") for r in score.get("presented") or []]
            card_labels = [r.get("presentLabel") for r in card.get("presented") or []]
            self.assertEqual(score_labels, card_labels)
            score_keys = [r.get("rotationKey") for r in score.get("presented") or []]
            card_keys = [r.get("rotationKey") for r in card.get("presented") or []]
            self.assertEqual(score_keys, card_keys)

    def test_as_of_applied_via_history_file(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        hist = {
            "mains": [
                {"code": "1120", "name": "双层吉士", "at": (datetime.now(CST) - timedelta(days=1)).isoformat()}
            ],
            "sides": [],
            "drinks": [],
            "entries": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            hist_path = base / "hist.json"
            hist_path.write_text(json.dumps(hist), encoding="utf-8")
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(menu, trace="t5")), encoding="utf-8")
            out = base / "noon-out"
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
                    "--as-of",
                    "2026-11-30",
                    "--history-file",
                    str(hist_path),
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
            card = load(out / "estimate-card.json")
            self.assertEqual(card.get("asOf"), "2026-11-30")
            req_probe = recommend_run.load_profile_request("lunch")
            score_lunch.apply_history_file(req_probe, str(hist_path))
            self.assertIn("1120", score_lunch.recent_main_codes(req_probe))


if __name__ == "__main__":
    unittest.main()