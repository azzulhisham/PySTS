"""
Last-known AIS position labels for the sanctions list (additive).

Batched MMSI lookups against ais_position (Class A) and ais_positionb (Class B).
In-process cache (60 s). Lookup failure → null position fields; never raises to callers.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from api_timestamps import format_last_seen_at
from pg_engine import get_pg_engine
from sanctions import normalize_mmsi

logger = logging.getLogger(__name__)

POSITION_CACHE_TTL_S = int(os.environ.get("mantis_position_cache_ttl_s", "60"))
POSITION_STATEMENT_TIMEOUT_MS = int(
    os.environ.get("mantis_position_statement_timeout_ms", "10000")
)

_POSITION_SQL = """
SELECT
    mmsi,
    ts,
    latitude,
    longitude,
    cog,
    sog,
    rot,
    "trueHeading" AS true_heading,
    "navStatus" AS nav_status,
    "navStatusDesc" AS nav_status_desc,
    :pos_class AS position_class
FROM {table}
WHERE mmsi = ANY(:mmsis)
"""

_NULL_POSITION: dict[str, Any] = {
    "latitude": None,
    "longitude": None,
    "cog": None,
    "sog": None,
    "rot": None,
    "true_heading": None,
    "position_ts": None,
    "nav_status": None,
    "nav_status_desc": None,
    "position_class": None,
}

_position_cache: dict[int, dict[str, Any]] | None = None
_position_cache_at: float = 0.0
_position_cache_lock = threading.Lock()


def clear_position_cache() -> None:
    """Test helper: drop the in-process position cache."""
    global _position_cache, _position_cache_at
    with _position_cache_lock:
        _position_cache = None
        _position_cache_at = 0.0


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def clean_position_fields(
    *,
    latitude: Any,
    longitude: Any,
    cog: Any,
    sog: Any,
    rot: Any,
    true_heading: Any,
    position_ts: Any,
    nav_status: Any,
    nav_status_desc: Any,
    position_class: str | None,
) -> dict[str, Any]:
    """Apply AIS sentinel → null rules. Pure function for unit tests."""
    lat = _as_float(latitude)
    lon = _as_float(longitude)
    if lat is not None and lat == 91.0:
        lat = None
    if lon is not None and lon == 181.0:
        lon = None

    cog_v = _as_float(cog)
    if cog_v is not None and cog_v == 360.0:
        cog_v = None

    sog_v = _as_float(sog)
    if sog_v is not None and sog_v == 102.3:
        sog_v = None

    rot_v = _as_float(rot)
    if rot_v is not None and abs(rot_v) >= 731.0:
        rot_v = None

    heading = _as_float(true_heading)
    if heading is not None and heading == 511.0:
        heading = None

    nav_desc = None
    if nav_status_desc is not None:
        try:
            if not pd.isna(nav_status_desc):
                text_value = str(nav_status_desc).strip()
                nav_desc = text_value or None
        except (TypeError, ValueError):
            nav_desc = None

    nav = _as_int(nav_status)
    # Class B often stores navStatus 0 with an empty description — treat as unknown.
    if position_class == "B" and not nav_desc:
        nav = None
        nav_desc = None

    return {
        "latitude": lat,
        "longitude": lon,
        "cog": cog_v,
        "sog": sog_v,
        "rot": rot_v,
        "true_heading": heading,
        "position_ts": format_last_seen_at(position_ts),
        "nav_status": nav,
        "nav_status_desc": nav_desc,
        "position_class": position_class,
    }


def _row_to_cleaned(row: dict[str, Any], position_class: str) -> dict[str, Any]:
    return clean_position_fields(
        latitude=row.get("latitude"),
        longitude=row.get("longitude"),
        cog=row.get("cog"),
        sog=row.get("sog"),
        rot=row.get("rot"),
        true_heading=row.get("true_heading"),
        position_ts=row.get("ts"),
        nav_status=row.get("nav_status"),
        nav_status_desc=row.get("nav_status_desc"),
        position_class=position_class,
    )


def _ts_key(value: Any) -> float:
    ts = format_last_seen_at(value)
    if not ts:
        return float("-inf")
    try:
        return float(pd.Timestamp(ts).timestamp())
    except Exception:
        return float("-inf")


def merge_class_positions(
    class_a: dict[int, dict[str, Any]],
    class_b: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Prefer the class with the newer ts when an MMSI exists in both."""
    out: dict[int, dict[str, Any]] = dict(class_a)
    for mmsi, b_row in class_b.items():
        a_row = out.get(mmsi)
        if a_row is None or _ts_key(b_row.get("position_ts")) > _ts_key(a_row.get("position_ts")):
            out[mmsi] = b_row
    return out


def _fetch_class_on_conn(
    conn,
    table: str,
    position_class: str,
    mmsis: list[int],
) -> dict[int, dict[str, Any]]:
    if not mmsis:
        return {}
    sql = text(_POSITION_SQL.format(table=table))
    df = pd.read_sql(
        sql,
        con=conn,
        params={"mmsis": mmsis, "pos_class": position_class},
    )
    out: dict[int, dict[str, Any]] = {}
    if df is None or df.empty:
        return out
    for _, row in df.iterrows():
        mmsi = _as_int(row.get("mmsi"))
        if mmsi is None:
            continue
        out[mmsi] = _row_to_cleaned(row.to_dict(), position_class)
    return out


def _load_positions(engine: Engine, mmsis: list[int]) -> dict[int, dict[str, Any]]:
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(
                text(f"SET LOCAL statement_timeout = {int(POSITION_STATEMENT_TIMEOUT_MS)}")
            )
            class_a = _fetch_class_on_conn(conn, "public.ais_position", "A", mmsis)
            class_b = _fetch_class_on_conn(conn, "public.ais_positionb", "B", mmsis)
            trans.commit()
        except Exception:
            trans.rollback()
            raise
    return merge_class_positions(class_a, class_b)


def load_positions_for_mmsis(
    mmsis: list[Any],
    engine: Engine | None = None,
) -> dict[int, dict[str, Any]]:
    """
    Return cleaned position dicts keyed by int MMSI.

    Uses a 60 s in-process cache. On miss/expiry, one batched Class A query and
    one Class B query for the requested MMSIs only.
    """
    global _position_cache, _position_cache_at
    wanted: list[int] = []
    seen: set[int] = set()
    for raw in mmsis:
        key = normalize_mmsi(raw)
        if not key:
            continue
        try:
            mmsi_i = int(key)
        except (TypeError, ValueError):
            continue
        if mmsi_i in seen:
            continue
        seen.add(mmsi_i)
        wanted.append(mmsi_i)

    if not wanted:
        return {}

    now = time.monotonic()
    with _position_cache_lock:
        cache = _position_cache
        cache_at = _position_cache_at
        fresh = cache is not None and (now - cache_at) < POSITION_CACHE_TTL_S

    if fresh and cache is not None:
        missing = [m for m in wanted if m not in cache]
        if not missing:
            return {m: dict(cache[m]) for m in wanted if m in cache}
    else:
        missing = wanted
        cache = {}

    engine = engine or get_pg_engine()
    try:
        loaded = _load_positions(engine, missing if fresh else wanted)
    except Exception:
        logger.warning(
            "ship position lookup failed — returning null position fields",
            exc_info=True,
        )
        loaded = {}

    with _position_cache_lock:
        if not fresh or _position_cache is None:
            _position_cache = dict(loaded)
            # Ensure requested MMSIs with no row still short-circuit as known-miss.
            for m in wanted:
                _position_cache.setdefault(m, dict(_NULL_POSITION))
            _position_cache_at = time.monotonic()
        else:
            assert _position_cache is not None
            _position_cache.update(loaded)
            for m in missing:
                _position_cache.setdefault(m, dict(_NULL_POSITION))
            # Keep original cache_at so TTL is from first fill of this window.
        snapshot = dict(_position_cache)

    return {m: dict(snapshot[m]) for m in wanted if m in snapshot}


def attach_positions(
    df: pd.DataFrame,
    engine: Engine | None = None,
    *,
    mmsi_col: str = "mmsi",
) -> pd.DataFrame:
    """Add position_* columns. Never raises; missing/failure → nulls."""
    out = df.copy()
    cols = [
        "latitude",
        "longitude",
        "cog",
        "sog",
        "rot",
        "true_heading",
        "position_ts",
        "nav_status",
        "nav_status_desc",
        "position_class",
    ]
    if out.empty:
        for col in cols:
            out[col] = pd.Series(dtype="object")
        return out

    mmsi_series = (
        out[mmsi_col] if mmsi_col in out.columns else pd.Series([None] * len(out), index=out.index)
    )
    try:
        by_mmsi = load_positions_for_mmsis(mmsi_series.tolist(), engine)
    except Exception:
        logger.warning("attach_positions failed — null position fields", exc_info=True)
        by_mmsi = {}

    hits: list[dict[str, Any]] = []
    for raw in mmsi_series.tolist():
        key = normalize_mmsi(raw)
        hit = None
        if key:
            try:
                hit = by_mmsi.get(int(key))
            except (TypeError, ValueError):
                hit = None
        hits.append(dict(hit) if hit else dict(_NULL_POSITION))

    for col in cols:
        out[col] = [h.get(col) for h in hits]
    return out


def position_payload_fields(row: Any) -> dict[str, Any]:
    """Emit additive position fields after risk* (order fixed for API clients)."""
    getter = row.get if hasattr(row, "get") else lambda _k, default=None: default

    def _num(key: str) -> float | None:
        value = getter(key)
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _int(key: str) -> int | None:
        value = getter(key)
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _str(key: str) -> str | None:
        value = getter(key)
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            return None
        text_value = str(value).strip()
        return text_value or None

    return {
        "latitude": _num("latitude"),
        "longitude": _num("longitude"),
        "cog": _num("cog"),
        "sog": _num("sog"),
        "rot": _num("rot"),
        "trueHeading": _num("true_heading"),
        "positionTs": _str("position_ts"),
        "navStatus": _int("nav_status"),
        "navStatusDesc": _str("nav_status_desc"),
        "positionClass": _str("position_class"),
    }


def position_count(df: pd.DataFrame) -> int:
    """Ships with a usable lat/lon after sentinel cleaning."""
    if df is None or getattr(df, "empty", True):
        return 0
    if "latitude" not in df.columns or "longitude" not in df.columns:
        return 0
    lat = pd.to_numeric(df["latitude"], errors="coerce")
    lon = pd.to_numeric(df["longitude"], errors="coerce")
    return int((lat.notna() & lon.notna()).sum())
