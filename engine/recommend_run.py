#!/usr/bin/env python3
"""Offline lunch recommend run orchestration (no MCP calls).

Ingests MCP tool results from caller-written files, chains build/score/calc-request
generation, checks prewarm detail coverage, merges calculate-price snapshots, and
offers ``run-noon`` to execute ingest → check → build → 估价 card in one process.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import build_candidates as bc
import combo_edit
import coupon_snapshots
import quote_state
import score_lunch
from build_candidates import resolve_families
from stage_timer import StageTimer
from mcp_cache import KIND_DETAIL, KIND_MENU, CacheKey, SnapshotCache, stable_menu_fingerprint
from mcp_contract import ContractError, load_snapshot, normalize_menu, rounds_of
from profile_lib import SCRIPT_DIR, load_profile, profile_to_request

CST = timezone(timedelta(hours=8))
PRESENT_LABELS = ("A", "B", "C", "D", "E")
PREWARM_ARTIFACT_JSON = frozenset({"manifest.json", "needed-details.json", "menu-slim.json"})
GENERIC_PENDING_BASENAMES = frozenset({"pending-lunch-recommend.json", "pending-lunch.json"})


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def unwrap_mcp_envelope(raw: Any) -> Any:
    """Unwrap {success, data, datetime, traceId} written by CallDynamicTool."""
    if not isinstance(raw, dict):
        return raw
    if "data" in raw and any(k in raw for k in ("success", "traceId", "datetime")):
        return raw["data"]
    return raw


def slim_menu(menu: Any) -> Dict[str, Any]:
    return normalize_menu(deepcopy(menu))


def is_lunch_menu(menu: Mapping[str, Any]) -> bool:
    """Heuristic: lunch prewarm must not promote breakfast-only snapshots."""
    mp = str(menu.get("mealPeriod") or "").lower()
    if mp in ("breakfast", "bf", "早餐"):
        return False
    if mp in ("lunch", "午餐", ""):
        # empty mealPeriod on slim menus is normal for lunch eat-in
        pass
    text = json.dumps(menu, ensure_ascii=False)
    if re.search(r"早餐|麦满分", text) and not re.search(r"午餐|burger|堡|随心配", text, re.I):
        return False
    return True


def load_profile_request(profile_name: str) -> Dict[str, Any]:
    path = Path(profile_name)
    if path.is_file():
        prof = _load_json(path)
        return profile_to_request(prof) if prof.get("id") else prof
    try:
        return load_profile(profile_name)
    except FileNotFoundError:
        path = SCRIPT_DIR / "profiles" / "templates" / f"{profile_name}.example.json"
        if not path.is_file():
            raise
        prof = _load_json(path)
        if str(prof.get("storeCode") or "") == "YOUR_STORE_CODE":
            prof = deepcopy(prof)
            prof["storeCode"] = "400001"
        return profile_to_request(prof)


def cache_scope_from_request(req: Mapping[str, Any], *, reservation_date: str = "") -> Dict[str, str]:
    explicit = str(reservation_date or "").strip()
    return {
        "storeCode": str(req.get("storeCode") or ""),
        "dining": str(req.get("dining") or "eat-in"),
        "mealPeriod": str(req.get("mealPeriod") or "lunch"),
        "reservationDate": explicit if explicit else str(req.get("reservationDate") or ""),
        "beCode": str(req.get("beCode") or ""),
        "addressId": str(req.get("addressId") or ""),
    }


def parse_run_seed(spec: str) -> int:
    """Accept YYYYMMDD, YYYY-MM-DD, or integer RNG seeds."""
    text = str(spec).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return int(text.replace("-", ""))
    if re.match(r"^\d{8}$", text):
        return int(text)
    return int(text)


def reference_day_cst(*, as_of: Optional[str] = None) -> str:
    """Calendar day (Asia/Shanghai) for same-day prewarm reuse (not RNG seed)."""
    if as_of:
        return str(as_of).strip()[:10]
    return datetime.now(CST).date().isoformat()


def _cst_calendar_day_from_iso(text: str) -> Optional[str]:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        else:
            parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=CST)
        else:
            parsed = parsed.astimezone(CST)
        return parsed.date().isoformat()
    except ValueError:
        return raw[:10] if len(raw) >= 10 else None


def prewarm_day_from_manifest(manifest: Mapping[str, Any]) -> Optional[str]:
    for key in ("ingestedAt", "prewarmAt", "writtenAt"):
        day = _cst_calendar_day_from_iso(str(manifest.get(key) or ""))
        if day:
            return day
    return None


def list_prewarm_combo_files(prewarm_dir: Path) -> List[str]:
    return sorted(p.stem for p in prewarm_dir.glob("*.json") if p.stem and p.name not in PREWARM_ARTIFACT_JSON)


def topup_codes_after_failed_build(
    menu: Mapping[str, Any],
    req: Mapping[str, Any],
    details_dir: Path,
    raw_dirs: Optional[Sequence[Path]],
    store_coupons_path: Optional[Path] = None,
) -> List[str]:
    """Smallest follow-up fetch list when the candidate pool cannot present A/B/C."""
    needed = needed_detail_codes(dict(menu), req, store_coupons_path=store_coupons_path)
    missing = missing_detail_codes(details_dir, needed, raw_dirs=raw_dirs)
    if not missing:
        return []
    prefs = req.get("prefs") or {}
    new_only = set(bc.real_new_codes(menu, prefs))
    blocking = sorted(c for c in missing if c not in new_only)
    return blocking if blocking else sorted(missing)


def calc_payload_from_file(raw_doc: Any) -> Tuple[Dict[str, Any], Optional[str]]:
    """Unwrap calculate-price MCP JSON; resolve quote time for sync_snapshots."""
    envelope_dt = str(raw_doc.get("datetime") or "").strip() if isinstance(raw_doc, dict) else ""
    calc_raw = unwrap_mcp_envelope(raw_doc)
    if isinstance(calc_raw, dict) and isinstance(calc_raw.get("data"), dict):
        calc_data: Dict[str, Any] = calc_raw["data"]
    elif isinstance(calc_raw, dict):
        calc_data = calc_raw
    else:
        calc_data = {}

    def pick_timestamp(*blobs: Any) -> str:
        for key in ("quotedAt", "fetchedAt", "datetime"):
            for blob in blobs:
                if not isinstance(blob, dict):
                    continue
                val = str(blob.get(key) or "").strip()
                if val:
                    return val
        return ""

    extra = {"datetime": envelope_dt} if envelope_dt else {}
    quoted_at = pick_timestamp(calc_data, calc_raw if isinstance(calc_raw, dict) else None, extra)
    return calc_data, quoted_at or None


def families_for_request(
    req: Mapping[str, Any],
    coupon_ctx: Optional[coupon_snapshots.CouponContext] = None,
) -> List[str]:
    fams = resolve_families(dict(req))
    has_offers = bool(coupon_ctx and coupon_ctx.offers)
    if not has_offers and isinstance(req.get("couponContext"), dict):
        has_offers = bool(req["couponContext"].get("offers"))
    if has_offers and "coupon_meal" not in fams:
        fams = ["coupon_meal"] + fams
    return fams


def attach_coupon_snapshots(
    req: Dict[str, Any],
    store_path: Optional[Path],
    my_path: Optional[Path],
    *,
    as_of: Optional[str] = None,
) -> List[str]:
    """Load optional coupon JSON into ``req['couponContext']``; never raises."""
    warnings: List[str] = []
    if store_path is None and my_path is None:
        return warnings
    ctx = coupon_snapshots.build_coupon_context(
        store_path, my_path, req, as_of=as_of, check_intraday=True
    )
    if ctx is None:
        return warnings
    warnings.extend(ctx.warnings)
    warnings.extend(ctx.load_errors)
    req["couponContext"] = ctx.as_dict()
    return warnings


def needed_detail_codes(
    menu: Dict[str, Any],
    req: Mapping[str, Any],
    details: Optional[Dict[str, Any]] = None,
    coupon_ctx: Optional[coupon_snapshots.CouponContext] = None,
    store_coupons_path: Optional[Path] = None,
) -> List[str]:
    details = details or {}
    budget = int(req.get("budgetFen") or 3500)
    families = families_for_request(req, coupon_ctx)
    codes: set = set()
    codes.update(bc.discover_mcard_four_codes(menu, details))
    codes.update(bc.discover_dabao_codes(menu, details))
    legs = bc.discover_dual_legs(menu, details)
    codes.update(legs.left)
    codes.update(legs.right)
    for product in bc.iter_menu_products(menu):
        if bc._dual_signaled(product):
            codes.add(str(product["code"]))
    if "classic_three" in families:
        codes.update(bc.discover_classic_three_codes(menu, budget, details))
    # 菜单上带真实上新标签的商品也要拉详情（如蘸酱炸鸡上新系列），
    # 否则它们永远进不了池子；没有详情时不得假装能当完整一餐。
    codes.update(bc.real_new_codes(menu, req.get("prefs") or {}))
    ctx = coupon_ctx
    if ctx is None and isinstance(req.get("couponContext"), dict):
        for row in req["couponContext"].get("offers") or []:
            if isinstance(row, dict) and row.get("productCode"):
                codes.add(str(row["productCode"]))
    elif ctx is not None:
        codes.update(ctx.product_codes())
    store_extra, _warn = coupon_snapshots.store_product_codes_for_details(store_coupons_path)
    codes.update(store_extra)
    return sorted(c for c in codes if c)


def _coupon_paths_from_args(args: argparse.Namespace) -> Tuple[Optional[Path], Optional[Path]]:
    return coupon_snapshots.resolve_coupon_paths(
        store_coupons=str(getattr(args, "store_coupons", "") or ""),
        my_coupons=str(getattr(args, "my_coupons", "") or ""),
        coupons_dir=str(getattr(args, "coupons_dir", "") or ""),
    )


def cmd_ingest_menu(args: argparse.Namespace) -> int:
    req = load_profile_request(args.profile)
    raw = unwrap_mcp_envelope(_load_json(Path(args.raw)))
    menu = slim_menu(raw)
    if not is_lunch_menu(menu):
        print("refusing ingest: payload does not look like a lunch menu", file=sys.stderr)
        return 2
    fp = stable_menu_fingerprint(menu)
    scope = cache_scope_from_request(req, reservation_date=str(getattr(args, "reservation_date", "") or ""))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    slim_path = out_dir / "menu-slim.json"
    _write_json(slim_path, menu)
    store_path, my_path = _coupon_paths_from_args(args)
    needed = needed_detail_codes(menu, req, store_coupons_path=store_path)
    _write_json(
        out_dir / "needed-details.json",
        {"menuFingerprint": fp, "productCodes": needed, "count": len(needed)},
    )
    manifest = {
        "profile": args.profile,
        "ingestedAt": datetime.now(CST).replace(microsecond=0).isoformat(),
        "menuFingerprint": fp,
        "menuPath": str(slim_path),
        "neededDetails": needed,
        **scope,
    }
    _write_json(out_dir / "manifest.json", manifest)
    cache = SnapshotCache(args.cache_root)
    key = CacheKey(
        kind=KIND_MENU,
        store_code=scope["storeCode"],
        dining=scope["dining"],
        meal_period=scope["mealPeriod"],
        reservation_date=scope["reservationDate"],
        be_code=scope["beCode"],
        address_id=scope["addressId"],
    )
    put_kwargs: Dict[str, Any] = {"source": "recommend_run.ingest-menu"}
    if args.expires_at:
        put_kwargs["expires_at"] = args.expires_at
    cache.put(key, menu, **put_kwargs)
    print(json.dumps({"menuFingerprint": fp, "manifest": str(out_dir / "manifest.json")}, ensure_ascii=False))
    return 0


def cmd_ingest_details(args: argparse.Namespace) -> int:
    req = load_profile_request(args.profile)
    scope = cache_scope_from_request(req, reservation_date=str(getattr(args, "reservation_date", "") or ""))
    menu_fp = str(args.menu_fingerprint or "").strip()
    if not menu_fp:
        print("menu-fingerprint required", file=sys.stderr)
        return 2
    raw_dir = Path(args.raw_dir)
    out_dir = Path(args.out_dir) if args.out_dir else raw_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    cache = SnapshotCache(args.cache_root)
    ingested: List[str] = []
    for path in sorted(raw_dir.glob("*.json")):
        if path.name in PREWARM_ARTIFACT_JSON:
            continue
        try:
            detail = unwrap_mcp_envelope(_load_json(path))
            rounds_of(detail, path=str(path))
        except (ContractError, ValueError) as exc:
            print(f"skip {path.name}: {exc}", file=sys.stderr)
            continue
        code = path.stem
        dest = out_dir / f"{code}.json"
        _write_json(dest, detail)
        key = CacheKey(
            kind=KIND_DETAIL,
            store_code=scope["storeCode"],
            dining=scope["dining"],
            meal_period=scope["mealPeriod"],
            reservation_date=scope["reservationDate"],
            be_code=scope["beCode"],
            address_id=scope["addressId"],
            product_code=code,
            menu_fingerprint=menu_fp,
        )
        cache.put(key, detail, source="recommend_run.ingest-details")
        ingested.append(code)
    print(json.dumps({"ingested": ingested, "count": len(ingested)}, ensure_ascii=False, indent=2))
    return 0


def _prewarm_manifest(prewarm_dir: Path) -> Optional[Dict[str, Any]]:
    path = prewarm_dir / "manifest.json"
    if not path.is_file():
        return None
    data = _load_json(path)
    return data if isinstance(data, dict) else None


def _prewarm_details_raw_dir(prewarm_dir: Path) -> Optional[Path]:
    for name in ("details-raw", "detail-raw"):
        candidate = prewarm_dir / name
        if candidate.is_dir():
            return candidate
    return None


def _resolve_raw_detail_dirs(prewarm_dir: Path, explicit: Optional[Path]) -> List[Path]:
    """CLI raw dir first, then prewarm ``details-raw`` / ``detail-raw`` (read-only)."""
    out: List[Path] = []
    if explicit is not None:
        out.append(explicit)
    prewarm_raw = _prewarm_details_raw_dir(prewarm_dir)
    if prewarm_raw is not None and prewarm_raw not in out:
        out.append(prewarm_raw)
    return out


def evaluate_prewarm_match(
    prewarm_dir: Path,
    noon_menu: Mapping[str, Any],
    *,
    req: Mapping[str, Any],
    raw_dirs: Optional[Sequence[Path]] = None,
    reference_day: Optional[str] = None,
    store_coupons_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Decide whether same-day prewarm combo files are reusable; no MCP, no fingerprint gate.

    ``menuFingerprint`` is noon manifest/cache metadata only. Reuse requires
    ``manifest.json`` whose ``ingestedAt`` calendar day equals ``reference_day``
    (Asia/Shanghai). Missing noon-needed codes are reported as ``deferredNeededCodes``
    but do not force refetch while the prewarm is same-day.
    """
    menu_fp = stable_menu_fingerprint(dict(noon_menu))
    manifest = _prewarm_manifest(prewarm_dir)
    if not manifest:
        return {"status": "fallback", "reason": "no_prewarm_manifest", "menuFingerprint": menu_fp}
    ref_day = reference_day or reference_day_cst()
    prewarm_day = prewarm_day_from_manifest(manifest)
    if not prewarm_day:
        return {
            "status": "fallback",
            "reason": "prewarm_day_unknown",
            "menuFingerprint": menu_fp,
            "referenceDay": ref_day,
        }
    if prewarm_day != ref_day:
        return {
            "status": "fallback",
            "reason": "prewarm_not_today",
            "menuFingerprint": menu_fp,
            "prewarmDay": prewarm_day,
            "referenceDay": ref_day,
        }
    needed = needed_detail_codes(dict(noon_menu), req, store_coupons_path=store_coupons_path)
    dirs = list(raw_dirs or [])
    if not dirs:
        prewarm_raw = _prewarm_details_raw_dir(prewarm_dir)
        if prewarm_raw is not None:
            dirs = [prewarm_raw]
    missing = missing_detail_codes(prewarm_dir, needed, raw_dirs=dirs or None)
    on_disk = list_prewarm_combo_files(prewarm_dir)
    return {
        "status": "hit",
        "menuFingerprint": menu_fp,
        "prewarmDay": prewarm_day,
        "referenceDay": ref_day,
        "productCodes": on_disk,
        "neededProductCodes": needed,
        "deferredNeededCodes": missing,
    }


def cmd_check_menu(args: argparse.Namespace) -> int:
    raw = unwrap_mcp_envelope(_load_json(Path(args.raw)))
    try:
        noon_menu = slim_menu(raw)
    except ContractError as exc:
        print(json.dumps({"status": "unusable", "reason": str(exc)}, ensure_ascii=False))
        return 2
    raw_arg = str(getattr(args, "details_raw_dir", "") or "").strip()
    explicit_raw = Path(raw_arg) if raw_arg else None
    prewarm_dir = Path(args.prewarm_dir)
    req = load_profile_request(args.profile)
    raw_dirs = _resolve_raw_detail_dirs(prewarm_dir, explicit_raw)
    as_of = str(getattr(args, "as_of", "") or "").strip() or None
    ref_day = reference_day_cst(as_of=as_of)
    body = evaluate_prewarm_match(
        prewarm_dir, noon_menu, req=req, raw_dirs=raw_dirs or None, reference_day=ref_day
    )
    status = str(body.get("status") or "")
    print(json.dumps(body, ensure_ascii=False))
    if status == "unusable":
        return 2
    if status == "hit":
        return 0
    return 2


def _load_details_dir(path: Path) -> Dict[str, Any]:
    details: Dict[str, Any] = {}
    for p in path.glob("*.json"):
        if p.name in PREWARM_ARTIFACT_JSON:
            continue
        try:
            detail = load_snapshot(p)
            rounds_of(detail, path=str(p))
        except ContractError:
            continue
        details[p.stem] = detail
    return details


def _build_request(
    profile: str,
    menu_path: Path,
    details_dir: Path,
    exposure_path: Optional[str],
    history_path: Optional[str] = None,
    as_of: Optional[str] = None,
    seed: Any = None,
    store_coupons: Optional[Path] = None,
    my_coupons: Optional[Path] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    req = load_profile_request(profile)
    if as_of:
        req["asOf"] = str(as_of)[:10]
    if seed is not None:
        req["seed"] = seed
    if history_path:
        # 只读覆盖历史来源（如回放时指向别处的 lunch.json），不写回
        score_lunch.apply_history_file(req, history_path)
    coupon_warnings = attach_coupon_snapshots(req, store_coupons, my_coupons, as_of=as_of)
    menu = normalize_menu(load_snapshot(menu_path), path=str(menu_path))
    details = _load_details_dir(details_dir)
    families = families_for_request(req)
    cands = bc.expand(
        details,
        menu,
        req.get("prefs") or {},
        families=families,
        budget_fen=int(req.get("budgetFen") or 3500),
        coupon_ctx=req.get("couponContext"),
    )
    reserve_codes = bc.real_new_codes(menu, req.get("prefs") or {})
    # 最近几餐的主食/小食轨在裁剪时软降权（不排除），保证池子里留有
    # 未点过的主食/小食变体，供 select_presented 的硬规则挑选。
    trimmed = bc.trim_candidates(
        cands,
        100,
        families,
        reserve_codes=reserve_codes,
        avoid_mains=sorted(score_lunch.recent_main_codes(req)),
        avoid_sides=sorted(score_lunch.recent_side_codes(req)),
    )
    out = deepcopy(req)
    for k in list(out.keys()):
        if str(k).startswith("_"):
            out.pop(k, None)
    out["candidateFamilies"] = families
    out["candidates"] = trimmed
    out["menuSnapshot"] = menu
    out["mealDetails"] = details
    if exposure_path:
        out["exposurePath"] = exposure_path
    if coupon_warnings:
        out["_couponWarnings"] = coupon_warnings
    return out, coupon_warnings


def _presented_response(cand: score_lunch.ScoredCandidate, ranked: List[score_lunch.ScoredCandidate], req: Dict[str, Any], warnings: List[str], mode: str, label: str) -> Dict[str, Any]:
    alts = [c for c in ranked if c.rotation_key != cand.rotation_key][:5]
    resp = score_lunch.build_response(cand, alts, ranked, req, warnings, False, mode)
    resp["presentLabel"] = label
    presentation = req.get("_presentedDiagnostics") or {}
    if (
        cand.rotation_key == presentation.get("dualSeat")
        and presentation.get("dualSeatRecentRepeat")
    ):
        resp["recentMainRepeat"] = True
        resp["presentationFlags"] = ["近期重复"]
    return resp


def cmd_build_score_calc(args: argparse.Namespace) -> int:
    seed = parse_run_seed(args.seed) if args.seed else None
    as_of = str(getattr(args, "as_of", "") or "").strip() or None
    store_path, my_path = _coupon_paths_from_args(args)
    req, coupon_warnings = _build_request(
        args.profile,
        Path(args.menu),
        Path(args.details_dir),
        args.exposure_path,
        history_path=str(getattr(args, "history_file", "") or "") or None,
        as_of=as_of,
        seed=seed,
        store_coupons=store_path,
        my_coupons=my_path,
    )
    warnings: List[str] = list(coupon_warnings)
    passed: List[score_lunch.ScoredCandidate] = []
    for c in req.get("candidates") or []:
        if not isinstance(c, dict):
            continue
        # sideCodes/drinkCodes 也要进 meta：四件套两轮小食（含新品小食码）
        # 不能只靠 items 角色分类（新品码可能认成 other 而丢掉）
        meta: Dict[str, Any] = {"primaryMainCode": c.get("primaryMainCode")}
        if isinstance(c.get("sideCodes"), list):
            meta["sideCodes"] = [str(x) for x in c["sideCodes"] if x]
        if isinstance(c.get("drinkCodes"), list):
            meta["drinkCodes"] = [str(x) for x in c["drinkCodes"] if x]
        if c.get("samePriceExtraFries"):
            meta["samePriceExtraFries"] = True
        for key in ("couponId", "couponCode", "couponPriceLabel"):
            if c.get(key):
                meta[key] = c[key]
        cand = score_lunch.ScoredCandidate(
            rotation_key=str(c.get("rotationKey") or ""),
            human_summary=str(c.get("humanSummary") or ""),
            price_fen=int(c.get("listPriceFen") or c.get("priceFen") or 0),
            items=deepcopy(c.get("items") or []),
            tags=list(c.get("tags") or []),
            source="candidates",
            meta=meta,
        )
        reason = score_lunch.hard_filter(cand, req)
        if reason:
            continue
        score_lunch.score_candidate(cand, req)
        passed.append(cand)
    score_lunch.apply_family_rotation(passed, req)
    score_lunch.apply_exposure_rotation(passed, req)
    ranked = sorted(passed, key=lambda c: (-c.score, score_lunch.sort_price_fen(c), c.rotation_key))
    presented_cands = score_lunch.select_presented(ranked, req, seed=seed)
    presentation = req.get("_presentedDiagnostics") or {}
    for note in presentation.get("notes") or []:
        warnings.append(note)
    family_diag = bc.explain_families(
        req.get("mealDetails") or {},
        req.get("menuSnapshot") or {},
        req.get("prefs") or {},
        req.get("candidateFamilies") or [],
        int(req.get("budgetFen") or 3500),
        req.get("candidates") or [],
    )
    dual_diag = family_diag.get("dual_1plus1")
    if isinstance(dual_diag, dict):
        dual_diag["presentedSeat"] = presentation.get("dualSeat")
        if presentation.get("dualSeat"):
            dual_diag.setdefault("info", []).append(
                f"legal dual presented: {presentation['dualSeat']}"
            )
    mode = str((req.get("selection") or {}).get("mode") or "rank_then_random")
    presented: List[Dict[str, Any]] = []
    for i, cand in enumerate(presented_cands):
        label = PRESENT_LABELS[i] if i < len(PRESENT_LABELS) else str(i + 1)
        presented.append(_presented_response(cand, ranked, req, warnings, mode, label))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    score_doc = {
        "ok": bool(presented),
        "generatedAt": score_lunch.now_cst_iso(),
        "profileId": req.get("profileId"),
        "storeCode": req.get("storeCode"),
        "mealPeriod": req.get("mealPeriod"),
        "seed": seed,
        "primary": presented[0] if presented else None,
        "presented": presented,
        "rankedCount": len(ranked),
        "presentation": presentation,
        "couponContext": req.get("couponContext"),
        "familyDiagnostics": family_diag,
        "newItemDiagnostics": bc.real_new_diagnostics(
            req.get("menuSnapshot") or {},
            req.get("mealDetails") or {},
            req.get("prefs") or {},
        ),
        "warnings": warnings,
    }
    score_path = out_dir / "score.json"
    _write_json(score_path, score_doc)
    calc_dir = out_dir / "calc-requests"
    calc_dir.mkdir(parents=True, exist_ok=True)
    for i, row in enumerate(presented):
        label = PRESENT_LABELS[i] if i < len(PRESENT_LABELS) else str(i + 1)
        calc_req = {
            "storeCode": req.get("storeCode"),
            "beType": req.get("beType"),
            "orderType": req.get("orderType"),
            "dining": req.get("dining"),
            "mealPeriod": req.get("mealPeriod"),
            "reservationDate": req.get("reservationDate"),
            "rotationKey": row.get("rotationKey"),
            "items": row.get("items"),
            "presentLabel": label,
        }
        _write_json(calc_dir / f"{label}.json", calc_req)
    print(json.dumps({"score": str(score_path), "presented": len(presented), "calcRequests": str(calc_dir)}, ensure_ascii=False))
    return 0 if score_doc["ok"] else 1


def cmd_merge_quotes(args: argparse.Namespace) -> int:
    score_path = Path(args.score)
    score_doc = _load_json(score_path)
    calc_raw_dir = Path(args.calc_raw_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    merged_sets: List[Dict[str, Any]] = []
    for row in score_doc.get("presented") or [score_doc.get("primary")]:
        if not isinstance(row, dict):
            continue
        label = str(row.get("presentLabel") or "A")
        calc_path = calc_raw_dir / f"{label}.json"
        if not calc_path.is_file():
            # accept envelope-wrapped calc file
            alt = next(calc_raw_dir.glob(f"*{label}*.json"), None)
            calc_path = alt if alt else calc_path
        if not calc_path.is_file():
            pending = dict(row)
            pending["payableFen"] = None
            pending["priceVerified"] = False
            pending["needsQuoteBeforeConfirm"] = True
            pending["priceState"] = "estimate"
            pending["quoteReason"] = "missing_calc_raw"
            merged_sets.append(pending)
            continue
        raw_doc = _load_json(calc_path)
        calc_data, quoted_at = calc_payload_from_file(raw_doc)
        calc_snap = {
            "rotationKey": row.get("rotationKey"),
            "humanSummary": row.get("humanSummary"),
            "items": calc_data.get("items") or row.get("items"),
            "priceFen": calc_data.get("productPrice") or calc_data.get("price") or row.get("priceFen"),
            "payableFen": calc_data.get("price"),
            "quotedAt": quoted_at,
            "storeCode": row.get("storeCode"),
            "dining": row.get("takeWayCodeHint") or row.get("dining") or "eat-in",
            "mealPeriod": row.get("mealPeriod"),
        }
        sync = combo_edit.sync_snapshots(row, calc_snap)
        if not sync.get("ok"):
            pending = dict(row)
            pending["payableFen"] = None
            pending["priceVerified"] = False
            pending["needsQuoteBeforeConfirm"] = True
            pending["syncError"] = sync.get("error")
            merged_sets.append(pending)
        else:
            merged_sets.append(sync["pending"])
    result = {
        "ok": all(bool(x.get("priceVerified")) for x in merged_sets) if merged_sets else False,
        "mergedAt": datetime.now(CST).replace(microsecond=0).isoformat(),
        "presented": merged_sets,
        "primary": merged_sets[0] if merged_sets else None,
    }
    out_path = out_dir / "merged-score.json"
    _write_json(out_path, result)
    print(json.dumps({"wrote": str(out_path), "presented": len(merged_sets)}, ensure_ascii=False))
    return 0


def _detail_payload_from_raw(path: Path) -> Tuple[Optional[Any], Optional[str]]:
    if not path.is_file():
        return None, "missing"
    try:
        raw = _load_json(path)
    except (OSError, ValueError) as exc:
        return None, f"unreadable:{exc}"
    detail = unwrap_mcp_envelope(raw)
    if not isinstance(detail, dict):
        return None, "not_object"
    return detail, None


def detail_is_fetched_single_empty_rounds(detail: Mapping[str, Any]) -> bool:
    """MCP single-SKU meal detail: envelope ok but combo rounds are intentionally empty."""
    rounds = detail.get("rounds")
    if rounds is None:
        rounds = detail.get("roundList")
    if rounds is None:
        return False
    return isinstance(rounds, list) and len(rounds) == 0


def missing_detail_codes(
    details_dir: Path,
    codes: Sequence[str],
    *,
    raw_dir: Optional[Path] = None,
    raw_dirs: Optional[Sequence[Path]] = None,
) -> List[str]:
    """Codes still required for run-noon: on-disk combo details, or unfetched / unusable raw.

    When a raw directory is in play, a fetched 上新 single whose detail has
    ``rounds: []`` satisfies the need without writing a combo-shaped file into
    ``details_dir``. Combo payloads only in raw (not ingested) remain missing.
  """
    dirs: List[Path] = []
    if raw_dirs:
        dirs.extend(raw_dirs)
    elif raw_dir is not None:
        dirs.append(raw_dir)
    missing: List[str] = []
    for code in codes:
        if (details_dir / f"{code}.json").is_file():
            continue
        if not dirs:
            missing.append(code)
            continue
        satisfied_empty = False
        for rd in dirs:
            raw_path = rd / f"{code}.json"
            detail, err = _detail_payload_from_raw(raw_path)
            if err == "missing":
                continue
            if err or not isinstance(detail, dict):
                continue
            if detail_is_fetched_single_empty_rounds(detail):
                satisfied_empty = True
                break
            try:
                rounds_of(detail, path=str(raw_path))
            except ContractError:
                continue
            # Valid combo in raw but not on disk — still missing until ingest.
        if satisfied_empty:
            continue
        missing.append(code)
    return missing


def _detail_codes_on_disk(directory: Path, codes: Sequence[str]) -> List[str]:
    return missing_detail_codes(directory, codes)


def _estimate_presented_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Force 估价 card fields; keep presentLabel order from build-score-calc."""
    out = dict(row)
    price_fen = int(out.get("priceFen") or 0)
    coupon_label = str(out.get("priceLabel") or "")
    if out.get("couponId") or coupon_label in (
        coupon_snapshots.COUPON_LABEL_POST_DISCOUNT,
        coupon_snapshots.COUPON_LABEL_UNKNOWN,
    ):
        label = coupon_label or coupon_snapshots.COUPON_LABEL_UNKNOWN
        status = quote_state.PriceStatus(
            quote_state.ESTIMATE,
            price_fen,
            None,
            False,
            True,
            label,
            "coupon_estimate",
        )
        base = quote_state.strip_price_suffix(str(out.get("humanSummary") or ""))
        out["payableFen"] = None
        out["priceVerified"] = False
        out["priceState"] = quote_state.ESTIMATE
        out["priceLabel"] = label
        out["needsQuoteBeforeConfirm"] = True
        out["quoteReason"] = status.reason
        if label in base or status.price_text in base:
            out["humanSummary"] = base
        else:
            out["humanSummary"] = quote_state.compose_summary(base, status)
        out["phase"] = "estimate_awaiting_quote"
        out["orderCreated"] = False
        return out
    status = quote_state.PriceStatus(
        quote_state.ESTIMATE,
        price_fen,
        None,
        False,
        True,
        quote_state.PRICE_LABELS[quote_state.ESTIMATE],
        "list_price_only",
    )
    base = quote_state.strip_price_suffix(str(out.get("humanSummary") or ""))
    out["payableFen"] = None
    out["priceVerified"] = False
    out["priceState"] = quote_state.ESTIMATE
    out["priceLabel"] = quote_state.PRICE_LABELS[quote_state.ESTIMATE]
    out["needsQuoteBeforeConfirm"] = True
    out["quoteReason"] = status.reason
    out["humanSummary"] = quote_state.compose_summary(base, status)
    out["phase"] = "estimate_awaiting_quote"
    out["orderCreated"] = False
    return out


def build_estimate_pending_card(
    score_doc: Mapping[str, Any],
    req: Mapping[str, Any],
    *,
    menu_fingerprint: str,
    run_kind: str,
) -> Dict[str, Any]:
    rows = [_estimate_presented_row(row) for row in (score_doc.get("presented") or []) if isinstance(row, dict)]
    if not rows:
        return {
            "ok": False,
            "generatedAt": score_lunch.now_cst_iso(),
            "phase": "estimate_awaiting_quote",
            "presented": [],
        }
    primary = _estimate_presented_row(score_doc.get("primary") or rows[0])
    as_of = str(req.get("asOf") or "")[:10] or None
    pending: Dict[str, Any] = {
        "ok": True,
        "generatedAt": score_lunch.now_cst_iso(),
        "profileId": req.get("profileId") or score_doc.get("profileId"),
        "storeCode": req.get("storeCode") or score_doc.get("storeCode"),
        "mealPeriod": req.get("mealPeriod") or score_doc.get("mealPeriod"),
        "seed": score_doc.get("seed"),
        "runKind": run_kind,
        "menuFingerprint": menu_fingerprint,
        "priceLabel": quote_state.PRICE_LABELS[quote_state.ESTIMATE],
        "priceState": quote_state.ESTIMATE,
        "priceVerified": False,
        "needsQuoteBeforeConfirm": True,
        "phase": "estimate_awaiting_quote",
        "orderCreated": False,
        "presented": rows,
        "primary": primary,
        "rankedCount": score_doc.get("rankedCount"),
        "warnings": list(score_doc.get("warnings") or []),
    }
    if as_of:
        pending["asOf"] = as_of
    return pending


def _pending_day_key(payload: Mapping[str, Any], seed: Optional[int]) -> str:
    as_of = str(payload.get("asOf") or "").strip()
    if as_of:
        return as_of[:10]
    gen = str(payload.get("generatedAt") or "")
    if len(gen) >= 10:
        return gen[:10]
    if seed is not None:
        text = str(seed)
        if len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return ""


def _pending_has_locked_order(existing: Mapping[str, Any]) -> bool:
    if existing.get("orderCreated") is True:
        return True
    return bool(str(existing.get("orderId") or "").strip())


def resolve_exposure_path(spec: str) -> Tuple[str, Dict[str, Any]]:
    """Map CLI --exposure-path to build input; read-only, never records exposure."""
    text = str(spec or "").strip()
    meta: Dict[str, Any] = {
        "exposurePathRequested": text or None,
        "exposurePathUsed": None,
        "exposureRead": False,
    }
    if not text:
        return "", meta
    path = Path(text)
    if not path.is_file():
        meta["exposurePathMissing"] = True
        return "", meta
    meta["exposurePathUsed"] = str(path)
    meta["exposureRead"] = True
    return str(path), meta


def write_pending_if_allowed(path: Path, payload: Mapping[str, Any], *, seed: Optional[int]) -> Tuple[bool, str]:
    """Refuse overwrite when an order exists, or generic pending is for another day."""
    if path.is_file():
        try:
            existing = _load_json(path)
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and _pending_has_locked_order(existing):
            return False, f"refusing to overwrite {path.name}: existing order (orderId/orderCreated)"
        if path.name in GENERIC_PENDING_BASENAMES and isinstance(existing, dict):
            new_day = _pending_day_key(payload, seed)
            old_day = _pending_day_key(existing, existing.get("seed"))
            if new_day and old_day and new_day != old_day:
                return False, f"refusing to overwrite {path.name}: existing day {old_day} != {new_day}"
    _write_json(path, payload)
    return True, str(path)


def cmd_run_noon(args: argparse.Namespace) -> int:
    """One-shot noon pipeline: ingest → check-prewarm → details → build-score-calc → 估价 card."""
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prewarm_dir = Path(args.prewarm_dir)
    raw_path = Path(args.query_meals_raw)
    seed = parse_run_seed(args.seed)
    as_of = str(getattr(args, "as_of", "") or "").strip() or None
    swap = bool(getattr(args, "swap", False))
    exposure, exposure_meta = resolve_exposure_path(str(getattr(args, "exposure_path", "") or ""))

    timer: Optional[StageTimer] = None
    if getattr(args, "timing_log", ""):
        timer = StageTimer(str(args.timing_log), run_label=str(getattr(args, "timing_label", "") or "lunch"))
        wrapper = str(getattr(args, "wrapper", "") or "")
        if wrapper:
            timer.mark_dependency("mcp-wrapper", present=Path(wrapper).exists(), detail="stat only")
        timer._emit({"event": "run_start", "startedAt": datetime.now(CST).replace(microsecond=0).isoformat()})

    def stage(name: str, func):
        if timer is None:
            return func()
        with timer.stage(name):
            return func()

    raw_doc = _load_json(raw_path)
    try:
        noon_menu = slim_menu(unwrap_mcp_envelope(raw_doc))
    except ContractError as exc:
        body = {"status": "unusable", "reason": str(exc)}
        print(json.dumps(body, ensure_ascii=False))
        if timer:
            timer.finish(status="error")
        return 2
    if not is_lunch_menu(noon_menu):
        body = {"status": "unusable", "reason": "not_lunch_menu"}
        print(json.dumps(body, ensure_ascii=False))
        if timer:
            timer.finish(status="error")
        return 2

    store_path, my_path = _coupon_paths_from_args(args)
    ingest_args = argparse.Namespace(
        profile=args.profile,
        raw=str(raw_path),
        cache_root=args.cache_root,
        out_dir=str(out_dir),
        expires_at=None,
        reservation_date=str(getattr(args, "reservation_date", "") or ""),
        store_coupons=str(store_path) if store_path else "",
        my_coupons=str(my_path) if my_path else "",
        coupons_dir=str(getattr(args, "coupons_dir", "") or ""),
    )

    def do_ingest_menu() -> int:
        return cmd_ingest_menu(ingest_args)

    ingest_rc = stage("ingest-menu", do_ingest_menu)
    if ingest_rc != 0:
        body = {"status": "ingest_menu_failed", "exitCode": ingest_rc, **exposure_meta}
        print(json.dumps(body, ensure_ascii=False))
        if timer:
            timer.finish(status="ingest_menu_failed")
        return 2
    manifest = _load_json(out_dir / "manifest.json")
    menu_fp = str(manifest.get("menuFingerprint") or stable_menu_fingerprint(noon_menu))

    req = load_profile_request(args.profile)
    attach_coupon_snapshots(req, store_path, my_path, as_of=as_of)

    details_raw_dir = str(getattr(args, "details_raw_dir", "") or "").strip()
    explicit_raw = Path(details_raw_dir) if details_raw_dir else None
    raw_detail_dirs = _resolve_raw_detail_dirs(prewarm_dir, explicit_raw)

    ref_day = reference_day_cst(as_of=as_of)

    def do_check_menu() -> Dict[str, Any]:
        return evaluate_prewarm_match(
            prewarm_dir,
            noon_menu,
            req=req,
            raw_dirs=raw_detail_dirs or None,
            reference_day=ref_day,
            store_coupons_path=store_path,
        )

    check = stage("check-menu", do_check_menu)
    check_status = str(check.get("status") or "fallback")
    same_day_prewarm = check_status == "hit"

    needed_doc = _load_json(out_dir / "needed-details.json")
    needed_all = list(needed_doc.get("productCodes") or [])
    details_dir = prewarm_dir if same_day_prewarm else out_dir

    if explicit_raw is not None:
        ingest_det = argparse.Namespace(
            profile=args.profile,
            raw_dir=explicit_raw,
            menu_fingerprint=menu_fp,
            cache_root=args.cache_root,
            out_dir=str(details_dir),
            reservation_date=str(getattr(args, "reservation_date", "") or ""),
        )

        def do_ingest_details() -> int:
            return cmd_ingest_details(ingest_det)

        ingest_det_rc = stage("ingest-details", do_ingest_details)
        if ingest_det_rc != 0:
            body = {
                "status": "ingest_details_failed",
                "exitCode": ingest_det_rc,
                "menuFingerprint": menu_fp,
                **exposure_meta,
            }
            print(json.dumps(body, ensure_ascii=False))
            if timer:
                timer.finish(status="ingest_details_failed")
            return 2

    if not same_day_prewarm:
        missing = missing_detail_codes(details_dir, needed_all, raw_dirs=raw_detail_dirs or None)
        if missing:
            body = {
                "status": "need_details",
                "menuFingerprint": menu_fp,
                "checkMenu": check_status,
                "productCodes": sorted(set(missing)),
                "detailsDir": str(details_dir),
                "menuSlim": str(out_dir / "menu-slim.json"),
            }
            print(json.dumps(body, ensure_ascii=False))
            if timer:
                timer.finish(status="need_details")
            return 1

    bsc_args = argparse.Namespace(
        profile=args.profile,
        seed=str(args.seed),
        menu=str(out_dir / "menu-slim.json"),
        details_dir=str(details_dir),
        exposure_path=exposure,
        history_file=str(getattr(args, "history_file", "") or "") or None,
        as_of=as_of or "",
        out_dir=str(out_dir),
        store_coupons=str(getattr(args, "store_coupons", "") or ""),
        my_coupons=str(getattr(args, "my_coupons", "") or ""),
        coupons_dir=str(getattr(args, "coupons_dir", "") or ""),
    )

    def do_build_score_calc() -> int:
        return cmd_build_score_calc(bsc_args)

    build_rc = stage("build-score-calc", do_build_score_calc)
    if build_rc != 0:
        topup = topup_codes_after_failed_build(
            noon_menu, req, details_dir, raw_detail_dirs or None, store_coupons_path=store_path
        )
        if topup:
            body = {
                "status": "need_details",
                "reason": "empty_or_weak_candidate_pool",
                "menuFingerprint": menu_fp,
                "checkMenu": check_status,
                "productCodes": topup,
                "detailsDir": str(details_dir),
                "menuSlim": str(out_dir / "menu-slim.json"),
                **exposure_meta,
            }
            print(json.dumps(body, ensure_ascii=False))
            if timer:
                timer.finish(status="need_details")
            return 1
        body = {
            "status": "build_score_calc_failed",
            "exitCode": build_rc,
            "menuFingerprint": menu_fp,
            "checkMenu": check_status,
            **exposure_meta,
        }
        print(json.dumps(body, ensure_ascii=False))
        if timer:
            timer.finish(status="build_score_calc_failed")
        return build_rc if build_rc != 0 else 1
    score_doc = _load_json(out_dir / "score.json")
    run_kind = "noon_swap" if swap else "noon"
    req = load_profile_request(args.profile)
    if as_of:
        req["asOf"] = as_of[:10]
    if getattr(args, "history_file", ""):
        score_lunch.apply_history_file(req, str(args.history_file))

    def do_write_card() -> Tuple[Optional[str], Optional[str]]:
        pending = build_estimate_pending_card(score_doc, req, menu_fingerprint=menu_fp, run_kind=run_kind)
        card_path = out_dir / "estimate-card.json"
        _write_json(card_path, pending)
        pending_written: Optional[str] = None
        pending_refused: Optional[str] = None
        write_pending = str(getattr(args, "write_pending", "") or "").strip()
        if write_pending:
            ok, detail = write_pending_if_allowed(Path(write_pending), pending, seed=seed)
            if not ok:
                pending_refused = detail
            else:
                pending_written = detail
        return pending_written, pending_refused

    pending_path, pending_refused = stage("write-estimate-card", do_write_card)
    result_status = "ok_pending_refused" if pending_refused else "ok"

    result: Dict[str, Any] = {
        "status": result_status,
        "checkMenu": check_status,
        "menuFingerprint": menu_fp,
        "score": str(out_dir / "score.json"),
        "estimateCard": str(out_dir / "estimate-card.json"),
        "presented": len(score_doc.get("presented") or []),
        "detailsDir": str(details_dir),
        "runKind": run_kind,
        **exposure_meta,
    }
    if check.get("deferredNeededCodes"):
        result["deferredNeededCodes"] = check.get("deferredNeededCodes")
    if pending_path:
        result["pending"] = pending_path
    if pending_refused:
        result["pendingWriteRefused"] = pending_refused
    print(json.dumps(result, ensure_ascii=False))
    if timer:
        timer.finish()
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    req = load_profile_request(args.profile)
    scope = cache_scope_from_request(req)
    src_reservation = str(args.from_reservation or "").strip()
    dst_reservation = str(args.to_reservation or "")
    if not src_reservation:
        print("--from-reservation required (e.g. 'YYYY-MM-DD 12:00')", file=sys.stderr)
        return 2
    menu_path = Path(args.menu) if args.menu else None
    if menu_path and menu_path.is_file():
        menu = slim_menu(unwrap_mcp_envelope(_load_json(menu_path)))
        if not is_lunch_menu(menu):
            print("refusing promote: not a lunch menu", file=sys.stderr)
            return 2
    src_cache = SnapshotCache(args.from_cache_root)
    dst_cache = SnapshotCache(args.to_cache_root)
    src_menu_key = CacheKey(
        kind=KIND_MENU,
        store_code=scope["storeCode"],
        dining=scope["dining"],
        meal_period=scope["mealPeriod"],
        reservation_date=src_reservation,
        be_code=scope["beCode"],
        address_id=scope["addressId"],
    )
    hit = src_cache.get(src_menu_key)
    if not hit.ok:
        print(json.dumps({"status": "missing", "reason": hit.reason}, ensure_ascii=False))
        return 2
    menu_payload = hit.payload
    if not is_lunch_menu(menu_payload if isinstance(menu_payload, dict) else {}):
        print("refusing promote: cached menu is not lunch", file=sys.stderr)
        return 2
    menu_fp = stable_menu_fingerprint(menu_payload)
    dst_menu_key = CacheKey(
        kind=KIND_MENU,
        store_code=scope["storeCode"],
        dining=scope["dining"],
        meal_period=scope["mealPeriod"],
        reservation_date=dst_reservation,
        be_code=scope["beCode"],
        address_id=scope["addressId"],
    )
    dst_cache.put(dst_menu_key, menu_payload, source="recommend_run.promote")
    needed = needed_detail_codes(menu_payload, req)
    promoted_details = 0
    for code in needed:
        src_detail_key = CacheKey(
            kind=KIND_DETAIL,
            store_code=scope["storeCode"],
            dining=scope["dining"],
            meal_period=scope["mealPeriod"],
            reservation_date=src_reservation,
            be_code=scope["beCode"],
            address_id=scope["addressId"],
            product_code=code,
            menu_fingerprint=menu_fp,
        )
        detail_hit = src_cache.get(src_detail_key)
        if not detail_hit.ok:
            continue
        dst_detail_key = CacheKey(
            kind=KIND_DETAIL,
            store_code=scope["storeCode"],
            dining=scope["dining"],
            meal_period=scope["mealPeriod"],
            reservation_date=dst_reservation,
            be_code=scope["beCode"],
            address_id=scope["addressId"],
            product_code=code,
            menu_fingerprint=menu_fp,
        )
        dst_cache.put(dst_detail_key, detail_hit.payload, source="recommend_run.promote")
        promoted_details += 1
    print(
        json.dumps(
            {
                "menuFingerprint": menu_fp,
                "promotedDetails": promoted_details,
                "fromReservation": src_reservation,
                "toReservation": dst_reservation or "(immediate)",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def add_cache_root(parser: argparse.ArgumentParser, required: bool = True) -> None:
    parser.add_argument("--cache-root", "--root", dest="cache_root", required=required, help="isolated cache root")


def add_coupon_snapshot_args(parser: argparse.ArgumentParser) -> None:
    """Optional MCP coupon snapshots (see docs/coupon-snapshots.md)."""
    parser.add_argument(
        "--store-coupons",
        default="",
        help="query-store-coupons write_to_file JSON (optional)",
    )
    parser.add_argument(
        "--my-coupons",
        default="",
        help="query-my-coupons write_to_file JSON (optional)",
    )
    parser.add_argument(
        "--coupons-dir",
        default="",
        help="directory containing store-coupons.json and/or my-coupons.json (optional)",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Offline lunch recommend run steps (never calls MCP)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    im = sub.add_parser("ingest-menu")
    im.add_argument("--profile", required=True)
    im.add_argument("--raw", required=True, help="write_to_file path from query-meals")
    add_cache_root(im)
    im.add_argument("--out-dir", required=True)
    im.add_argument("--expires-at", default="", help="optional readability marker only")
    im.add_argument(
        "--reservation-date",
        default="",
        help='cache isolation override (e.g. "YYYY-MM-DD 12:00" for prewarm; default profile reservationDate)',
    )
    add_coupon_snapshot_args(im)

    idet = sub.add_parser("ingest-details")
    idet.add_argument("--profile", required=True)
    idet.add_argument("--raw-dir", required=True)
    idet.add_argument("--menu-fingerprint", required=True)
    add_cache_root(idet)
    idet.add_argument("--out-dir", default="")
    idet.add_argument("--reservation-date", default="", help="same as ingest-menu")

    cm = sub.add_parser("check-menu")
    cm.add_argument("--profile", required=True)
    cm.add_argument("--raw", required=True, help="noon query-meals write_to_file")
    cm.add_argument("--prewarm-dir", required=True)
    cm.add_argument("--details-raw-dir", default="", help="optional query-meal-detail JSON directory")
    cm.add_argument("--as-of", dest="as_of", default="", help="YYYY-MM-DD reference day for same-day prewarm")

    bsc = sub.add_parser("build-score-calc")
    bsc.add_argument("--profile", required=True)
    bsc.add_argument("--seed", required=True, help="YYYYMMDD, YYYY-MM-DD, or integer seed")
    bsc.add_argument("--menu", required=True)
    bsc.add_argument("--details-dir", required=True)
    bsc.add_argument("--exposure-path", default="")
    bsc.add_argument(
        "--history-file",
        default="",
        help="read-only history override (e.g. replay against another lunch.json)",
    )
    bsc.add_argument(
        "--as-of",
        dest="as_of",
        default="",
        help="request/run date YYYY-MM-DD for the history window; default: calendar --seed, else reservationDate, else Asia/Shanghai today",
    )
    bsc.add_argument("--out-dir", required=True)
    add_coupon_snapshot_args(bsc)

    mq = sub.add_parser("merge-quotes")
    mq.add_argument("--profile", required=True)
    mq.add_argument("--score", required=True)
    mq.add_argument("--calc-raw-dir", required=True)
    mq.add_argument("--out-dir", required=True)

    pr = sub.add_parser("promote")
    pr.add_argument("--profile", required=True)
    pr.add_argument("--menu", default="", help="optional slim menu to verify lunch content")
    pr.add_argument("--from-reservation", required=True)
    pr.add_argument("--to-reservation", default="")
    pr.add_argument("--from-cache-root", required=True)
    pr.add_argument("--to-cache-root", required=True)

    rn = sub.add_parser(
        "run-noon",
        help="ingest menu, check prewarm, ingest details if provided, build-score-calc, write 估价 card (no MCP)",
    )
    rn.add_argument("--profile", required=True)
    rn.add_argument("--query-meals-raw", required=True, help="live query-meals write_to_file JSON path")
    rn.add_argument("--seed", required=True, help="YYYYMMDD / YYYY-MM-DD / integer RNG seed")
    rn.add_argument("--out-dir", required=True)
    add_cache_root(rn)
    rn.add_argument("--prewarm-dir", required=True)
    rn.add_argument("--history-file", default="", help="read-only history override")
    rn.add_argument("--as-of", dest="as_of", default="", help="YYYY-MM-DD history window anchor")
    rn.add_argument(
        "--exposure-path",
        default="",
        help="read-only exposure log for apply_exposure_rotation (first run and --swap); never records",
    )
    rn.add_argument("--details-raw-dir", default="", help="optional query-meal-detail JSON directory for one retry")
    rn.add_argument("--reservation-date", default="", help="cache key override for ingest steps")
    rn.add_argument("--timing-log", default="", help="optional StageTimer JSONL path")
    rn.add_argument("--timing-label", default="lunch")
    rn.add_argument("--wrapper", default="", help="optional MCP wrapper path for timer dependency stat")
    rn.add_argument("--write-pending", default="", help="optional explicit pending JSON path (dated or dedicated)")
    rn.add_argument("--swap", action="store_true", help="re-run after skip/swap was recorded elsewhere")
    add_coupon_snapshot_args(rn)

    args = ap.parse_args(argv)
    if args.cmd == "ingest-menu":
        if args.expires_at == "":
            args.expires_at = None
        return cmd_ingest_menu(args)
    if args.cmd == "ingest-details":
        return cmd_ingest_details(args)
    if args.cmd == "check-menu":
        return cmd_check_menu(args)
    if args.cmd == "build-score-calc":
        return cmd_build_score_calc(args)
    if args.cmd == "merge-quotes":
        return cmd_merge_quotes(args)
    if args.cmd == "promote":
        return cmd_promote(args)
    if args.cmd == "run-noon":
        return cmd_run_noon(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())