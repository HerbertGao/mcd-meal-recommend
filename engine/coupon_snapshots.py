"""Parse optional query-store-coupons / query-my-coupons snapshots (no MCP).

Prewarm or the caller writes MCP ``write_to_file`` JSON; the engine only reads
paths passed on the CLI. Missing files, empty lists, or parse errors degrade to
the legacy no-coupon path.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CST = timezone(timedelta(hours=8))

BREAKFAST_END = time(10, 29, 59)
BREAKFAST_START = time(5, 0, 0)


def unwrap_envelope(raw: Any) -> Any:
    if isinstance(raw, dict) and "data" in raw and any(k in raw for k in ("success", "traceId", "datetime")):
        return raw["data"]
    return raw


def _parse_time(text: str) -> Optional[time]:
    text = str(text or "").strip()
    if not text:
        return None
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return None


def _parse_dt(text: str) -> Optional[datetime]:
    raw = str(text or "").strip()
    if not raw:
        return None
    fixed = raw.replace(" ", "T", 1) if len(raw) > 10 and raw[10:11] == " " else raw
    try:
        parsed = datetime.fromisoformat(fixed)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CST)
    else:
        parsed = parsed.astimezone(CST)
    return parsed


def mcd_weekday(d: date) -> int:
    """McDonald coupon weekdays: 1=Sunday … 7=Saturday."""
    return (d.weekday() + 1) % 7 + 1


def yuan_to_fen(value: Any) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(round(float(str(value).strip()) * 100))
    except (TypeError, ValueError):
        return None


def is_breakfast_only_periods(periods: Sequence[Mapping[str, Any]]) -> bool:
    """True when every period sits inside 05:00–10:29 (breakfast slot)."""
    if not periods:
        return False
    for period in periods:
        end = _parse_time(str(period.get("endTime") or ""))
        start = _parse_time(str(period.get("startTime") or ""))
        if end is None or start is None:
            return False
        if end > BREAKFAST_END or start < BREAKFAST_START:
            return False
    return True


def load_json_path(path: Optional[Path]) -> Tuple[Optional[Any], Optional[str]]:
    if path is None:
        return None, None
    if not path.is_file():
        return None, f"missing:{path}"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, f"unreadable:{path}:{exc}"


def reference_moment(as_of: Optional[str] = None, *, now: Optional[datetime] = None) -> datetime:
    """Date-only ``as-of`` anchors at noon CST so lunch coupon windows apply."""
    if now is not None:
        return now
    raw = str(as_of or "").strip()
    if not raw:
        return datetime.now(CST)
    day = raw[:10]
    try:
        date.fromisoformat(day)
    except ValueError:
        return datetime.now(CST)
    if len(raw) > 10 and ("T" in raw or " " in raw[10:11:]):
        parsed = _parse_dt(raw)
        if parsed:
            return parsed
    return datetime.fromisoformat(f"{day}T12:00:00").replace(tzinfo=CST)


def store_product_codes_for_details(store_path: Optional[Path]) -> Tuple[List[str], List[str]]:
    """Product codes from store snapshot only (no my-coupons clock gating for prefetch)."""
    warnings: List[str] = []
    if store_path is None:
        return [], warnings
    raw, err = load_json_path(store_path)
    if err:
        warnings.append(err)
        return [], warnings
    if raw is None:
        return [], warnings
    codes: set = set()
    for row in parse_store_coupons_payload(raw):
        products = row.get("products") or []
        if not products or not isinstance(products[0], dict):
            continue
        pcode = str(products[0].get("productCode") or "").strip()
        if pcode:
            codes.add(pcode)
    return sorted(codes), warnings


def parse_store_coupons_payload(data: Any) -> List[Dict[str, Any]]:
    data = unwrap_envelope(data)
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        inner = data.get("coupons")
        if isinstance(inner, list):
            return [x for x in inner if isinstance(x, dict)]
        if any(k in data for k in ("couponId", "products")):
            return [data]
    return []


def parse_my_coupons_payload(data: Any) -> Dict[str, Dict[str, Any]]:
    data = unwrap_envelope(data)
    rows: List[Dict[str, Any]] = []
    if isinstance(data, dict):
        inner = data.get("coupons")
        if isinstance(inner, list):
            rows = [x for x in inner if isinstance(x, dict)]
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        cid = str(row.get("id") or row.get("couponId") or "").strip()
        if cid:
            out[cid] = row
    return out


@dataclass
class CouponOffer:
    coupon_id: str
    coupon_code: str
    product_code: str
    product_name: str
    title: str
    discount_fen: Optional[int] = None
    my_row: Optional[Dict[str, Any]] = None
    filter_reason: str = ""


@dataclass
class CouponContext:
    store_path: Optional[str] = None
    my_path: Optional[str] = None
    offers: List[CouponOffer] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    load_errors: List[str] = field(default_factory=list)

    def product_codes(self) -> List[str]:
        return sorted({o.product_code for o in self.offers if o.product_code})

    def as_dict(self) -> Dict[str, Any]:
        return {
            "storePath": self.store_path,
            "myPath": self.my_path,
            "offers": [
                {
                    "couponId": o.coupon_id,
                    "couponCode": o.coupon_code,
                    "productCode": o.product_code,
                    "productName": o.product_name,
                    "title": o.title,
                    "discountFen": o.discount_fen,
                }
                for o in self.offers
            ],
            "warnings": list(self.warnings),
            "loadErrors": list(self.load_errors),
        }


def _within_trade_window(
    my_row: Dict[str, Any],
    now: datetime,
    weekday: int,
    clock: time,
    *,
    check_intraday: bool = True,
) -> Optional[str]:
    if int(my_row.get("enable") or 0) != 1:
        return "disabled"
    day_avail = int(my_row.get("currentDayAvailableCount") or 0)
    total_avail = int(my_row.get("totalAvailableCount") or 0)
    if day_avail <= 0 and total_avail <= 0:
        return "no_remaining_uses"
    start = _parse_dt(str(my_row.get("tradeStartDateTime") or ""))
    end = _parse_dt(str(my_row.get("tradeEndDateTime") or ""))
    if start and now < start:
        return "before_trade_start"
    if end and now > end:
        return "after_trade_end"
    weekdays = my_row.get("weekdays") or []
    if weekdays and int(weekday) not in {int(x) for x in weekdays}:
        return "weekday_mismatch"
    if not check_intraday:
        return None
    if int(my_row.get("isAllTradeTime") or 0) == 1:
        return None
    periods = my_row.get("tradeTimePeriods") or []
    if not periods:
        return None
    for period in periods:
        ps = _parse_time(str(period.get("startTime") or ""))
        pe = _parse_time(str(period.get("endTime") or ""))
        if ps and pe and ps <= clock <= pe:
            return None
    return "outside_trade_period"


def _order_context_ok(my_row: Dict[str, Any], req: Mapping[str, Any]) -> Optional[str]:
    order_type = req.get("orderType")
    if order_type is not None:
        allowed = {int(x) for x in (my_row.get("orderTypes") or []) if x is not None}
        if allowed and int(order_type) not in allowed:
            return "order_type_mismatch"
    be_type = req.get("beType")
    if be_type is not None:
        allowed_be = {int(x) for x in (my_row.get("beTypes") or []) if x is not None}
        if allowed_be and int(be_type) not in allowed_be:
            return "be_type_mismatch"
    return None


def filter_coupon_offers(
    store_rows: Sequence[Mapping[str, Any]],
    my_by_id: Dict[str, Dict[str, Any]],
    req: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
    meal_period: str = "lunch",
    check_intraday: bool = True,
) -> Tuple[List[CouponOffer], List[str]]:
    """Join store coupons with my-coupons; drop breakfast / invalid rows."""
    notes: List[str] = []
    moment = now or datetime.now(CST)
    weekday = mcd_weekday(moment.date())
    clock = moment.timetz().replace(tzinfo=None) if moment.tzinfo else moment.time()
    out: List[CouponOffer] = []
    for row in store_rows:
        cid = str(row.get("couponId") or "").strip()
        code = str(row.get("couponCode") or "").strip()
        products = row.get("products") or []
        if not cid or not code or not products:
            notes.append(f"skip_store_row:incomplete:{cid or '?'}")
            continue
        product = products[0] if isinstance(products[0], dict) else {}
        pcode = str(product.get("productCode") or "").strip()
        if not pcode:
            notes.append(f"skip_store_row:no_product:{cid}")
            continue
        my_row = my_by_id.get(cid)
        my_detail: Optional[Dict[str, Any]] = dict(my_row) if my_row is not None else None
        discount_fen: Optional[int] = None
        if my_detail is not None:
            discount_fen = yuan_to_fen((my_detail.get("discountInfo") or {}).get("discountValue"))
            if meal_period == "lunch" and is_breakfast_only_periods(my_detail.get("tradeTimePeriods") or []):
                notes.append(f"filtered:breakfast_coupon:{cid}")
                continue
            trade_note = _within_trade_window(
                my_detail, moment, weekday, clock, check_intraday=check_intraday
            )
            if trade_note:
                notes.append(f"filtered:{trade_note}:{cid}")
                continue
            ctx_note = _order_context_ok(my_detail, req)
            if ctx_note:
                notes.append(f"filtered:{ctx_note}:{cid}")
                continue
        title = str(row.get("title") or product.get("productName") or pcode)
        out.append(
            CouponOffer(
                coupon_id=cid,
                coupon_code=code,
                product_code=pcode,
                product_name=str(product.get("productName") or title),
                title=title,
                discount_fen=discount_fen,
                my_row=my_detail,
            )
        )
    return out, notes


def build_coupon_context(
    store_path: Optional[Path],
    my_path: Optional[Path],
    req: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
    as_of: Optional[str] = None,
    check_intraday: bool = True,
) -> Optional[CouponContext]:
    if store_path is None and my_path is None:
        return None
    ctx = CouponContext(
        store_path=str(store_path) if store_path else None,
        my_path=str(my_path) if my_path else None,
    )
    store_raw, store_err = load_json_path(store_path)
    my_raw, my_err = load_json_path(my_path)
    if store_err:
        ctx.load_errors.append(store_err)
    if my_err:
        ctx.load_errors.append(my_err)
    if store_raw is None:
        if store_path is not None:
            ctx.warnings.append("store_coupons_unavailable")
        return ctx if ctx.load_errors or ctx.warnings else None
    store_rows = parse_store_coupons_payload(store_raw)
    if not store_rows:
        ctx.warnings.append("store_coupons_empty")
        return ctx
    my_by_id: Dict[str, Dict[str, Any]] = {}
    if my_raw is not None:
        my_by_id = parse_my_coupons_payload(my_raw)
        if not my_by_id:
            ctx.warnings.append("my_coupons_empty")
    meal_period = str(req.get("mealPeriod") or "lunch")
    moment = reference_moment(as_of, now=now)
    offers, notes = filter_coupon_offers(
        store_rows,
        my_by_id,
        req,
        now=moment,
        meal_period=meal_period,
        check_intraday=check_intraday,
    )
    ctx.warnings.extend(notes)
    ctx.offers = offers
    return ctx


def resolve_coupon_paths(
    *,
    store_coupons: str = "",
    my_coupons: str = "",
    coupons_dir: str = "",
) -> Tuple[Optional[Path], Optional[Path]]:
    """CLI helper: explicit files win; ``coupons_dir`` supplies default names."""
    store = str(store_coupons or "").strip()
    my = str(my_coupons or "").strip()
    cdir = str(coupons_dir or "").strip()
    if cdir:
        base = Path(cdir)
        if not store:
            candidate = base / "store-coupons.json"
            if candidate.is_file():
                store = str(candidate)
        if not my:
            candidate = base / "my-coupons.json"
            if candidate.is_file():
                my = str(candidate)
    return (Path(store) if store else None, Path(my) if my else None)


COUPON_LABEL_POST_DISCOUNT = "券后估价"
COUPON_LABEL_UNKNOWN = "券价待核"
COUPON_UNKNOWN_SORT_PRICE_FEN = 2_147_483_647


def effective_sort_price_fen(
    *,
    list_price_fen: int = 0,
    price_fen: int = 0,
    coupon_price_label: str = "",
    coupon_id: str = "",
) -> int:
    """Tie-break price for ranking/trim; only truly unknown amounts sort last, not as ¥0."""
    price = int(list_price_fen or price_fen or 0)
    if price > 0:
        return price
    label = str(coupon_price_label or "")
    if label == COUPON_LABEL_UNKNOWN:
        return COUPON_UNKNOWN_SORT_PRICE_FEN
    if coupon_id and label != COUPON_LABEL_POST_DISCOUNT:
        return COUPON_UNKNOWN_SORT_PRICE_FEN
    return price


def effective_sort_price_fen_for_cand(cand: Mapping[str, Any]) -> int:
    return effective_sort_price_fen(
        list_price_fen=int(cand.get("listPriceFen") or 0),
        price_fen=int(cand.get("priceFen") or 0),
        coupon_price_label=str(cand.get("couponPriceLabel") or ""),
        coupon_id=str(cand.get("couponId") or ""),
    )


def coupon_price_label(discount_fen: Optional[int]) -> str:
    return COUPON_LABEL_POST_DISCOUNT if isinstance(discount_fen, int) and discount_fen > 0 else COUPON_LABEL_UNKNOWN