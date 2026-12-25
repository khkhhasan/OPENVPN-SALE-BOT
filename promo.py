"""Ad-hoc per-plan promotions applied automatically (no discount code needed).

An ad-hoc promo is a time-bounded percentage discount attached to exactly one
plan of one service. It applies immediately to every buyer of that plan —
nothing to type, no code to redeem. The discount happens at the start of the
discount chain (before referral and coupon):

    base_price → promo → referral → coupon → wallet → gateway

All functions here are blocking; the bot calls them via run_blocking().
"""
import re
from datetime import datetime, timedelta, timezone

import storage
from storage import _connect, _tx, now_iso

MAX_EXPIRY_DAYS = 3650

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


class PromoError(ValueError):
    """User-facing (Persian) validation error."""


# ------------------------------------------------------------ pure helpers

def parse_percent(raw) -> int:
    from discount_codes import parse_int
    # Percent range is 1..100, identical in spirit to discount codes.
    try:
        value = parse_int(str(raw), minimum=1, maximum=100)
    except Exception:
        raise PromoError("درصد تخفیف باید بین 1 تا 100 باشد.")
    return int(value)


def parse_expiry(raw, now=None) -> str:
    """'' (no expiry) or an ISO UTC timestamp.

    Accepts 0/-/empty (never), a number of days from now, or a
    Gregorian date YYYY-MM-DD (valid until the end of that day, UTC).
    Mirrors discount_codes.parse_expiry.
    """
    from discount_codes import parse_expiry as _parse
    try:
        return _parse(str(raw), now=now)
    except Exception as exc:
        raise PromoError(str(exc)) from exc


def is_expired(expires_at: str, now=None) -> bool:
    from discount_codes import is_expired as _is_expired
    return _is_expired(str(expires_at or ""), now)


def _row(row) -> dict:
    if row is None:
        return None
    d = dict(row)
    d["percent"] = int(d.get("percent") or 0)
    d["expired"] = is_expired(d.get("expires_at"))
    d["active"] = not d["expired"]
    return d


def effective_price_toman(plan: dict, percent: int) -> int:
    base = int(plan.get("price_toman") or 0)
    pct = max(0, min(int(percent or 0), 100))
    return max(base - (base * pct) // 100, 0)


def promo_status_label(promo) -> str:
    """Human label for a promo row."""
    if not promo:
        return ""
    expiry = str(promo.get("expires_at") or "")
    if promo.get("expired"):
        return "منقضی‌شده"
    if not expiry:
        return "بدون انقضا"
    return "فعال"


# ---------------------------------------------------------------- database

def get_promo(service: str, plan_key: str) -> dict | None:
    service = str(service or "").strip().lower()
    plan_key = str(plan_key or "").strip()
    if not service or not plan_key:
        return None
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM plan_promos WHERE service=? AND plan_key=?",
            (service, plan_key),
        ).fetchone()
        return _row(row)
    finally:
        conn.close()


def active_promo(service: str, plan_key: str, now=None) -> dict | None:
    """Active promo for the plan, or None when missing/expired/invalid."""
    promo = get_promo(service, plan_key)
    if not promo:
        return None
    if is_expired(promo.get("expires_at"), now):
        return None
    if not 1 <= int(promo.get("percent") or 0) <= 100:
        return None
    return promo


def effective_price_toman_for(service: str, plan_key: str, plans, *, now=None):
    """Return (price_toman, percent, discount_toman) for the plan.

    ``plans`` is the live plans_for(service) registry; plan keys are validated
    against it. Falls back to the static price when no active promo exists.
    """
    plan = plans.get(str(plan_key or ""))
    if not plan:
        raise PromoError("بسته پیدا نشد.")
    base = int(plan.get("price_toman") or 0)
    promo = active_promo(service, plan_key, now)
    if not promo:
        return base, 0, 0
    pct = int(promo["percent"])
    discount = (base * pct) // 100
    return max(base - discount, 0), pct, discount


def list_active_promos() -> list[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM plan_promos ORDER BY updated_at DESC"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = _row(r)
        if d is not None and not d["expired"]:
            out.append(d)
    return out


def list_all_promos() -> list[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM plan_promos ORDER BY updated_at DESC"
        ).fetchall()
    finally:
        conn.close()
    return [d for d in (_row(r) for r in rows) if d is not None]


def set_promo(service: str, plan_key: str, percent: int, expires_at: str = "") -> dict:
    service = str(service or "").strip().lower()
    plan_key = str(plan_key or "").strip()
    if not service or not plan_key:
        raise PromoError("خدمت یا بسته نامعتبر است.")
    try:
        from plans import plans_for
        registry = plans_for(service)
    except Exception as exc:
        raise PromoError(f"سرویس نامعتبر است: {service}") from exc
    if plan_key not in registry:
        raise PromoError("بسته پیدا نشد.")
    if not 1 <= int(percent) <= 100:
        raise PromoError("درصد تخفیف باید بین 1 تا 100 باشد.")
    expiry_value = str(expires_at or "").strip()
    if expiry_value:
        try:
            dt = datetime.fromisoformat(expiry_value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt <= datetime.now(timezone.utc):
                raise PromoError("انقضا باید در آینده باشد.")
        except PromoError:
            raise
        except Exception as exc:
            raise PromoError("فرمت انقضا نامعتبر است.") from exc
    ts = now_iso()
    with _tx(immediate=True) as conn:
        conn.execute(
            """INSERT INTO plan_promos(service,plan_key,percent,expires_at,created_at,updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(service,plan_key) DO UPDATE SET percent=excluded.percent,
                   expires_at=excluded.expires_at,updated_at=excluded.updated_at""",
            (service, plan_key, int(percent), expiry_value, ts, ts),
        )
        row = conn.execute(
            "SELECT * FROM plan_promos WHERE service=? AND plan_key=?",
            (service, plan_key),
        ).fetchone()
    return _row(row)


def clear_promo(service: str, plan_key: str) -> bool:
    service = str(service or "").strip().lower()
    plan_key = str(plan_key or "").strip()
    if not service or not plan_key:
        return False
    with _tx(immediate=True) as conn:
        cur = conn.execute(
            "DELETE FROM plan_promos WHERE service=? AND plan_key=?",
            (service, plan_key),
        )
        return cur.rowcount > 0
