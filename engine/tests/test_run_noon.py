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

import exposure_log  # noqa: E402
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

    def _run_noon(
        self,
        base: Path,
        prewarm: Path,
        noon_path: Path,
        out: Path,
        *,
        exposure_path: str = "",
        write_pending: str = "",
    ):
        cmd = [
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
        ]
        if exposure_path:
            cmd += ["--exposure-path", exposure_path]
        if write_pending:
            cmd += ["--write-pending", write_pending]
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ENGINE))
        body = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        return proc, body

    def test_first_run_reads_exposure_path_without_writing_log(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(menu, trace="t-exp")), encoding="utf-8")
            out_plain = base / "out-plain"
            proc_plain, _ = self._run_noon(base, prewarm, noon_path, out_plain)
            self.assertEqual(proc_plain.returncode, 0, proc_plain.stderr)
            plain_score = load(out_plain / "score.json")
            target = (plain_score.get("presented") or [{}])[0]
            rk = str(target.get("rotationKey") or "")
            exp_path = base / "exposure.json"
            # Match exposure_log.summarize default window (now CST, 7 days), not a fixed calendar day.
            stamp = datetime.now(CST).replace(microsecond=0)
            exp_at = stamp.isoformat()
            skip_at = (stamp + timedelta(minutes=5)).isoformat()
            exp_date = stamp.date().isoformat()
            for seq in range(5):
                exposure_log.record(
                    str(exp_path),
                    {
                        "kind": "exposure",
                        "rotationKey": rk,
                        "at": exp_at,
                        "date": exp_date,
                        "storeCode": "400001",
                        "dining": "eat-in",
                        "mealPeriod": "lunch",
                        "seq": seq,
                    },
                )
                exposure_log.record(
                    str(exp_path),
                    {
                        "kind": "skip",
                        "rotationKey": rk,
                        "at": skip_at,
                        "date": exp_date,
                        "storeCode": "400001",
                        "dining": "eat-in",
                        "mealPeriod": "lunch",
                        "seq": seq,
                    },
                )
            mtime_before = exp_path.stat().st_mtime
            out_exp = base / "out-exp"
            proc_exp, body = self._run_noon(base, prewarm, noon_path, out_exp, exposure_path=str(exp_path))
            self.assertEqual(proc_exp.returncode, 0, proc_exp.stderr)
            self.assertTrue(body.get("exposureRead"))
            self.assertEqual(body.get("exposurePathUsed"), str(exp_path))
            self.assertAlmostEqual(exp_path.stat().st_mtime, mtime_before, places=0)
            exp_score = load(out_exp / "score.json")
            exp_row = (exp_score.get("presented") or [{}])[0]
            self.assertNotEqual(exp_row.get("rotationKey"), rk)

    def test_resolve_exposure_path_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing, meta_missing = recommend_run.resolve_exposure_path(str(Path(tmp) / "nope.json"))
            self.assertEqual(missing, "")
            self.assertTrue(meta_missing.get("exposurePathMissing"))
            path = Path(tmp) / "ok.json"
            path.write_text('{"version":1,"events":[]}', encoding="utf-8")
            used, meta_ok = recommend_run.resolve_exposure_path(str(path))
            self.assertEqual(used, str(path))
            self.assertTrue(meta_ok.get("exposureRead"))

    def test_exposure_path_missing_reported(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(menu, trace="t-miss-exp")), encoding="utf-8")
            out = base / "out"
            proc, body = self._run_noon(
                base,
                prewarm,
                noon_path,
                out,
                exposure_path=str(base / "no-such-exposure.json"),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(body.get("exposurePathMissing"))
            self.assertFalse(body.get("exposureRead"))

    def test_write_pending_refuses_locked_order(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(menu, trace="t-pend")), encoding="utf-8")
            dated = base / "pending-lunch-recommend-20261129.json"
            dated.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "generatedAt": "2026-11-29T12:00:00+08:00",
                        "seed": 20261129,
                        "orderCreated": True,
                        "orderId": "ord-123",
                    }
                ),
                encoding="utf-8",
            )
            out = base / "out"
            proc, body = self._run_noon(base, prewarm, noon_path, out, write_pending=str(dated))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(body["status"], "ok_pending_refused")
            self.assertNotIn("pending", body)
            self.assertIn("pendingWriteRefused", body)
            self.assertIn("order", body["pendingWriteRefused"])
            self.assertTrue((out / "estimate-card.json").is_file())
            kept = load(dated)
            self.assertTrue(kept.get("orderCreated"))
            self.assertEqual(kept.get("orderId"), "ord-123")

    def test_write_pending_ok_when_mirror_succeeds(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(menu, trace="t-pend-ok")), encoding="utf-8")
            pending_path = base / "pending-lunch-recommend-20261130.json"
            out = base / "out"
            proc, body = self._run_noon(
                base, prewarm, noon_path, out, write_pending=str(pending_path)
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(body["status"], "ok")
            self.assertEqual(body.get("pending"), str(pending_path))
            self.assertNotIn("pendingWriteRefused", body)

    def _menu_with_new_single(self, menu: dict, *, code: str = "8800100001") -> dict:
        out = deepcopy(menu)
        out.setdefault("mealIndex", {})[code] = {"name": "蘸酱炸鸡上新单品", "currentPrice": "12.00"}
        out["categories"].insert(
            0,
            {
                "name": "小食",
                "meals": [
                    {
                        "code": code,
                        "name": "蘸酱炸鸡上新单品",
                        "currentPrice": "12.00",
                        "tags": ["蘸酱炸鸡上新"],
                    }
                ],
            },
        )
        return out

    def _write_empty_single_detail(self, path: Path, code: str, name: str) -> None:
        payload = {
            "success": True,
            "data": {"code": code, "name": name, "image": "", "rounds": []},
            "datetime": "2026-11-30T11:50:00+08:00",
            "traceId": "detail-empty-single",
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_empty_rounds_single_not_blocking_after_details_raw(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        new_code = "8800100001"
        menu_with_new = self._menu_with_new_single(menu)
        other = deepcopy(menu_with_new)
        other["categories"][1]["meals"][0]["currentPrice"] = "99.00"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(other, trace="t-empty-single")), encoding="utf-8")
            out = base / "noon-out"
            proc_miss = subprocess.run(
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
            self.assertEqual(proc_miss.returncode, 1, proc_miss.stdout + proc_miss.stderr)
            needed = load(out / "needed-details.json").get("productCodes") or []
            self.assertIn(new_code, needed)
            raw_dir = base / "detail-raw"
            raw_dir.mkdir()
            fixtures = EXAMPLES / "fixtures" / "meal-details"
            for code in needed:
                if code == new_code:
                    self._write_empty_single_detail(raw_dir / f"{code}.json", code, "蘸酱炸鸡上新单品")
                else:
                    src = fixtures / f"{code}.json"
                    self.assertTrue(src.is_file(), f"missing fixture for {code}")
                    (raw_dir / f"{code}.json").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            proc_ok = subprocess.run(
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
                    "--details-raw-dir",
                    str(raw_dir),
                ],
                capture_output=True,
                text=True,
                cwd=str(ENGINE),
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr + proc_ok.stdout)
            body = json.loads(proc_ok.stdout.strip().splitlines()[-1])
            self.assertEqual(body["status"], "ok")
            self.assertFalse((out / f"{new_code}.json").exists())
            self.assertTrue((out / "score.json").is_file())

    def test_unfetched_code_still_need_details_with_raw_dir(self):
        menu = load(EXAMPLES / "fixtures" / "menu.json")
        new_code = "8800100002"
        menu_with_new = self._menu_with_new_single(menu, code=new_code)
        other = deepcopy(menu_with_new)
        other["categories"][1]["meals"][0]["currentPrice"] = "99.00"
        unfetched = "9900016655"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prewarm = self._seed_prewarm(base, wrap_menu(menu))
            noon_path = base / "noon.json"
            noon_path.write_text(json.dumps(wrap_menu(other, trace="t-unfetched")), encoding="utf-8")
            out = base / "noon-out"
            proc0 = subprocess.run(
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
            self.assertEqual(proc0.returncode, 1, proc0.stdout + proc0.stderr)
            needed = load(out / "needed-details.json").get("productCodes") or []
            self.assertIn(unfetched, needed)
            self.assertIn(new_code, needed)
            raw_dir = base / "detail-raw"
            raw_dir.mkdir()
            fixtures = EXAMPLES / "fixtures" / "meal-details"
            for code in needed:
                if code == unfetched:
                    continue
                if code == new_code:
                    self._write_empty_single_detail(raw_dir / f"{code}.json", code, "蘸酱炸鸡上新单品")
                else:
                    src = fixtures / f"{code}.json"
                    (raw_dir / f"{code}.json").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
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
                    "--details-raw-dir",
                    str(raw_dir),
                ],
                capture_output=True,
                text=True,
                cwd=str(ENGINE),
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            body = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(body["status"], "need_details")
            self.assertIn(unfetched, body.get("productCodes") or [])
            self.assertNotIn(new_code, body.get("productCodes") or [])

    def test_write_pending_generic_other_day_refused(self):
        payload = {"generatedAt": "2026-11-28T12:00:00+08:00", "seed": 20261128}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending-lunch-recommend.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            ok, msg = recommend_run.write_pending_if_allowed(
                path, {"generatedAt": "2026-11-30T12:00:00+08:00", "seed": 20261130}, seed=20261130
            )
            self.assertFalse(ok)
            self.assertIn("existing day", msg)
            self.assertEqual(load(path)["seed"], 20261128)


if __name__ == "__main__":
    unittest.main()