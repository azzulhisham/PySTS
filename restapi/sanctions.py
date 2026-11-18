"""
OFAC identity labels for existing MANTIS candidates.

Not a fourth detector. Does not change AIS suspicion_score / dark confidence.
Join is IMO first (confirmed), MMSI only when the candidate has no IMO (possible).
Name matching is not used. Unmatched vessels are kept.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from pg_engine import get_pg_engine

logger = logging.getLogger(__name__)

IMO_DIGITS = re.compile(r"(\d{7})")
MMSI_DIGITS = re.compile(r"(\d{8,9})")

NO_MATCH = {
    "sanctions_match": False,
    "match_confidence": "none",
    "sanctions_list": None,
    "list_names": None,
}

CONFIDENCE_RANK = {"confirmed": 0, "possible": 1, "none": 2}
# Primary label when the same IMO/MMSI appears on multiple lists.
LIST_PRIORITY = {"SDN": 0, "CONS": 1, "UN": 2, "UK": 3}

SWAGGER_SAMPLE_LIMIT = 20
SWAGGER_SAMPLE_MESSAGE = (
    "Swagger UI returns 20 sample rows so the page does not lag. "
    "Call this endpoint outside Swagger (curl, frontend, MCP) for the full list, "
    "or pass imo / mmsi to look up a vessel."
)

OFAC_VESSEL_TABLES = (
    ("ofac_sdn_entry", "SDN"),
    ("ofac_cons_entry", "CONS"),
)


def normalize_imo(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text_value = str(value).strip()
    if not text_value or text_value.lower() in {"nan", "none", "null"}:
        return None
    match = IMO_DIGITS.search(text_value)
    return match.group(1) if match else None


def normalize_mmsi(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, float):
        value = int(value)
    text_value = str(value).strip()
    if not text_value or text_value.lower() in {"nan", "none", "null"}:
        return None
    match = MMSI_DIGITS.search(text_value)
    return match.group(1) if match else None


def _list_names_of(hit: dict[str, Any]) -> list[str]:
    names = hit.get("list_names")
    if isinstance(names, (list, tuple)) and names:
        return [str(n) for n in names if n]
    primary = hit.get("list_name")
    return [str(primary)] if primary else []


def _pick_primary_list(current: str | None, incoming: str) -> str:
    if not current:
        return incoming
    cur_rank = LIST_PRIORITY.get(current, 99)
    new_rank = LIST_PRIORITY.get(incoming, 99)
    return current if cur_rank <= new_rank else incoming


def _merge_index_hit(
    index: dict[str, dict[str, Any]],
    key: str,
    rec: dict[str, Any],
) -> None:
    """Merge list membership; SDN remains the preferred primary label."""
    incoming_list = str(rec.get("list_name") or "UN")
    existing = index.get(key)
    if existing is None:
        index[key] = {
            "list_name": incoming_list,
            "list_names": [incoming_list],
            "uid": rec.get("uid"),
            "vessel_name": rec.get("vessel_name"),
        }
        return
    names = list(dict.fromkeys(_list_names_of(existing) + [incoming_list]))
    primary = _pick_primary_list(existing.get("list_name"), incoming_list)
    # Prefer OFAC (esp. SDN) identity fields when SDN/CONS wins primary.
    use_incoming = primary == incoming_list and primary != existing.get("list_name")
    index[key] = {
        "list_name": primary,
        "list_names": names,
        "uid": rec.get("uid") if use_incoming else existing.get("uid"),
        "vessel_name": rec.get("vessel_name") if use_incoming else existing.get("vessel_name"),
    }


def match_vessel(
    imo: Any,
    mmsi: Any,
    by_imo: dict[str, dict[str, Any]],
    by_mmsi: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """
    IMO present → IMO lookup only (confirmed or none).
    No IMO → MMSI lookup (possible or none).
    """
    imo_key = normalize_imo(imo)
    if imo_key:
        hit = by_imo.get(imo_key)
        if hit:
            names = _list_names_of(hit)
            return {
                "sanctions_match": True,
                "match_confidence": "confirmed",
                "sanctions_list": hit.get("list_name"),
                "list_names": names or None,
            }
        return dict(NO_MATCH)

    mmsi_key = normalize_mmsi(mmsi)
    if mmsi_key:
        hit = by_mmsi.get(mmsi_key)
        if hit:
            names = _list_names_of(hit)
            return {
                "sanctions_match": True,
                "match_confidence": "possible",
                "sanctions_list": hit.get("list_name"),
                "list_names": names or None,
            }
    return dict(NO_MATCH)


def _view_exists(engine: Engine, view_name: str) -> bool:
    with engine.connect() as conn:
        found = conn.execute(text("SELECT to_regclass(:name)"), {"name": f"public.{view_name}"}).scalar()
    return found is not None


def _load_view(engine: Engine, view_name: str, list_name: str) -> pd.DataFrame:
    if not _view_exists(engine, view_name):
        logger.warning(
            "%s view %s is missing — that source will not contribute sanctions labels",
            list_name,
            view_name,
        )
        return pd.DataFrame()
    df = pd.read_sql(
        f"""
        SELECT uid, vessel_name, imo, mmsi
        FROM {view_name}
        WHERE imo IS NOT NULL OR mmsi IS NOT NULL
        """,
        con=engine,
    )
    if df.empty:
        return df
    df["list_name"] = list_name
    return df


_ofac_index_cache: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None = None
_ofac_index_cache_at: float = 0.0
_ofac_index_cache_lock = threading.Lock()
OFAC_INDEX_CACHE_TTL_S = int(os.environ.get("mantis_ofac_cache_ttl_s", "300"))


def _build_ofac_indexes(engine: Engine) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    Build IMO/MMSI indexes from CONS, UN, UK, then SDN.

    Same key may appear on multiple lists: primary label prefers SDN, then CONS,
    then UN, then UK; list_names keeps the full membership set.
    """
    frames = [
        _load_view(engine, "ofac_cons_vessel", "CONS"),
        _load_view(engine, "un_vessel", "UN"),
        _load_view(engine, "uk_vessel", "UK"),
        _load_view(engine, "ofac_sdn_vessel", "SDN"),
    ]
    by_imo: dict[str, dict[str, Any]] = {}
    by_mmsi: dict[str, dict[str, Any]] = {}
    for df in frames:
        if df.empty:
            continue
        for _, row in df.iterrows():
            rec = {
                "list_name": row.get("list_name") or "SDN",
                "uid": row.get("uid"),
                "vessel_name": row.get("vessel_name"),
            }
            imo_key = normalize_imo(row.get("imo"))
            if imo_key:
                _merge_index_hit(by_imo, imo_key, rec)
            mmsi_key = normalize_mmsi(row.get("mmsi"))
            if mmsi_key:
                _merge_index_hit(by_mmsi, mmsi_key, rec)
    logger.info("Sanctions lookup: %s IMO keys, %s MMSI keys", len(by_imo), len(by_mmsi))
    return by_imo, by_mmsi


def load_ofac_indexes(engine: Engine) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """In-process cache so STS/dark/etc. do not re-scan sanctions views on every attach call."""
    global _ofac_index_cache, _ofac_index_cache_at
    now = time.monotonic()
    with _ofac_index_cache_lock:
        if _ofac_index_cache is not None and (now - _ofac_index_cache_at) < OFAC_INDEX_CACHE_TTL_S:
            return _ofac_index_cache

    by_imo, by_mmsi = _build_ofac_indexes(engine)

    with _ofac_index_cache_lock:
        _ofac_index_cache = (by_imo, by_mmsi)
        _ofac_index_cache_at = now
    return by_imo, by_mmsi


def clear_ofac_index_cache() -> None:
    """Test helper: drop the in-process sanctions index cache."""
    global _ofac_index_cache, _ofac_index_cache_at
    with _ofac_index_cache_lock:
        _ofac_index_cache = None
        _ofac_index_cache_at = 0.0


def attach_sanctions(
    df: pd.DataFrame,
    engine: Engine,
    *,
    imo_col: str = "imo",
    mmsi_col: str = "mmsi",
) -> pd.DataFrame:
    out = df.copy()
    if out.empty:
        out["sanctions_match"] = pd.Series(dtype="bool")
        out["match_confidence"] = pd.Series(dtype="object")
        out["sanctions_list"] = pd.Series(dtype="object")
        out["list_names"] = pd.Series(dtype="object")
        return out

    by_imo, by_mmsi = load_ofac_indexes(engine)
    imo_series = out[imo_col] if imo_col in out.columns else pd.Series([None] * len(out), index=out.index)
    mmsi_series = out[mmsi_col] if mmsi_col in out.columns else pd.Series([None] * len(out), index=out.index)

    matches = [
        match_vessel(imo, mmsi, by_imo, by_mmsi)
        for imo, mmsi in zip(imo_series.tolist(), mmsi_series.tolist())
    ]
    out["sanctions_match"] = [m["sanctions_match"] for m in matches]
    out["match_confidence"] = [m["match_confidence"] for m in matches]
    out["sanctions_list"] = [m["sanctions_list"] for m in matches]
    out["list_names"] = [m["list_names"] for m in matches]
    return out


def attach_sanctions_pair_sides(
    pairs: pd.DataFrame,
    engine: Engine,
) -> pd.DataFrame:
    """Label vessel A and B on an STS pair frame; pair match if either side matches."""
    out = pairs.copy()
    if out.empty:
        out["sanctions_match"] = pd.Series(dtype="bool")
        out["match_confidence"] = pd.Series(dtype="object")
        out["sanctions_list"] = pd.Series(dtype="object")
        out["list_names"] = pd.Series(dtype="object")
        out["sanctions_match_a"] = pd.Series(dtype="bool")
        out["match_confidence_a"] = pd.Series(dtype="object")
        out["sanctions_list_a"] = pd.Series(dtype="object")
        out["list_names_a"] = pd.Series(dtype="object")
        out["sanctions_match_b"] = pd.Series(dtype="bool")
        out["match_confidence_b"] = pd.Series(dtype="object")
        out["sanctions_list_b"] = pd.Series(dtype="object")
        out["list_names_b"] = pd.Series(dtype="object")
        return out

    by_imo, by_mmsi = load_ofac_indexes(engine)
    match_a = [
        match_vessel(imo, mmsi, by_imo, by_mmsi)
        for imo, mmsi in zip(
            out["imo_a"].tolist() if "imo_a" in out.columns else [None] * len(out),
            out["mmsi_a"].tolist(),
        )
    ]
    match_b = [
        match_vessel(imo, mmsi, by_imo, by_mmsi)
        for imo, mmsi in zip(
            out["imo_b"].tolist() if "imo_b" in out.columns else [None] * len(out),
            out["mmsi_b"].tolist(),
        )
    ]
    out["sanctions_match_a"] = [m["sanctions_match"] for m in match_a]
    out["match_confidence_a"] = [m["match_confidence"] for m in match_a]
    out["sanctions_list_a"] = [m["sanctions_list"] for m in match_a]
    out["list_names_a"] = [m["list_names"] for m in match_a]
    out["sanctions_match_b"] = [m["sanctions_match"] for m in match_b]
    out["match_confidence_b"] = [m["match_confidence"] for m in match_b]
    out["sanctions_list_b"] = [m["sanctions_list"] for m in match_b]
    out["list_names_b"] = [m["list_names"] for m in match_b]
    out["sanctions_match"] = [
        bool(a["sanctions_match"] or b["sanctions_match"]) for a, b in zip(match_a, match_b)
    ]
    out["match_confidence"] = [
        _best_confidence(a["match_confidence"], b["match_confidence"])
        for a, b in zip(match_a, match_b)
    ]
    out["sanctions_list"] = [
        a["sanctions_list"] or b["sanctions_list"] for a, b in zip(match_a, match_b)
    ]
    out["list_names"] = [
        _merge_list_names(a["list_names"], b["list_names"]) for a, b in zip(match_a, match_b)
    ]
    return out


def _merge_list_names(a: list[str] | None, b: list[str] | None) -> list[str] | None:
    merged: list[str] = []
    for names in (a, b):
        if not names:
            continue
        for name in names:
            if name and name not in merged:
                merged.append(name)
    return merged or None


def _best_confidence(a: str, b: str) -> str:
    return a if CONFIDENCE_RANK.get(a, 2) <= CONFIDENCE_RANK.get(b, 2) else b


def sort_listed_first(
    df: pd.DataFrame,
    extra_sort: list[str] | None = None,
    extra_ascending: list[bool] | None = None,
) -> pd.DataFrame:
    """Stable: confirmed, then possible, then none; extra_sort keeps ops order inside a rank."""
    if df.empty or "match_confidence" not in df.columns:
        return df
    out = df.copy()
    out["_srank"] = out["match_confidence"].map(lambda x: CONFIDENCE_RANK.get(x, 2))
    extra_sort = extra_sort or []
    cols = ["_srank"] + extra_sort
    ascending = [True] + list(extra_ascending or ([True] * len(extra_sort)))
    out = out.sort_values(cols, ascending=ascending, kind="stable").drop(columns=["_srank"])
    return out.reset_index(drop=True)


def payload_fields(row: Any, *, imo_col: str = "imo", side: str | None = None) -> dict[str, Any]:
    if side:
        imo_col = f"imo_{side}"
        match_col = f"sanctions_match_{side}"
        conf_col = f"match_confidence_{side}"
        list_col = f"sanctions_list_{side}"
        names_col = f"list_names_{side}"
    else:
        match_col = "sanctions_match"
        conf_col = "match_confidence"
        list_col = "sanctions_list"
        names_col = "list_names"

    imo_raw = row.get(imo_col) if hasattr(row, "get") else None
    imo = normalize_imo(imo_raw)
    match = bool(row.get(match_col)) if hasattr(row, "get") else False
    conf = row.get(conf_col) if hasattr(row, "get") else "none"
    if conf is None or (isinstance(conf, float) and pd.isna(conf)):
        conf = "none"
    slist = row.get(list_col) if hasattr(row, "get") else None
    if slist is not None and isinstance(slist, float) and pd.isna(slist):
        slist = None
    names = row.get(names_col) if hasattr(row, "get") else None
    if names is not None and isinstance(names, float) and pd.isna(names):
        names = None
    if match and not names and slist:
        names = [slist]
    return {
        "imo": imo,
        "sanctionsMatch": match,
        "matchConfidence": str(conf),
        "sanctionsList": slist if match else None,
        "listNames": names if match else None,
    }


def _table_exists(engine: Engine, table_name: str) -> bool:
    with engine.connect() as conn:
        found = conn.execute(text("SELECT to_regclass(:name)"), {"name": f"public.{table_name}"}).scalar()
    return found is not None


def _json_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value] if value.strip() else None
    if isinstance(value, (list, tuple, set)):
        items = [str(v) for v in value if v is not None and str(v).strip()]
        return items or None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        items = [str(v) for v in list(value) if v is not None and str(v).strip()]
    except TypeError:
        return None
    return items or None


def _load_ofac_vessel_table(engine: Engine, table_name: str, fallback_list: str) -> pd.DataFrame:
    if not _table_exists(engine, table_name):
        logger.warning("OFAC table %s is missing — skipped in sanctions list", table_name)
        return pd.DataFrame()
    df = pd.read_sql(
        f"""
        SELECT
            uid,
            last_name AS vessel_name,
            vessel_call_sign,
            vessel_type,
            vessel_flag,
            vessel_owner,
            imo,
            mmsi,
            programs,
            remarks,
            publish_date,
            list_name
        FROM {table_name}
        WHERE sdn_type = 'Vessel'
        """,
        con=engine,
    )
    if df.empty:
        return df
    if "list_name" not in df.columns:
        df["list_name"] = fallback_list
    else:
        df["list_name"] = df["list_name"].fillna(fallback_list)
    return df


def _load_un_vessel_table(engine: Engine) -> pd.DataFrame:
    """UN vessel rows shaped like the OFAC sanctions-list payload."""
    if not _view_exists(engine, "un_vessel"):
        logger.warning("UN view un_vessel is missing — skipped in sanctions list")
        return pd.DataFrame()
    df = pd.read_sql(
        """
        SELECT
            uid,
            vessel_name,
            imo,
            mmsi,
            regime,
            listed_on,
            publish_date,
            reference_number,
            comments
        FROM un_vessel
        """,
        con=engine,
    )
    if df.empty:
        return df
    df["list_name"] = "UN"
    df["vessel_call_sign"] = None
    df["vessel_type"] = None
    df["vessel_flag"] = None
    df["vessel_owner"] = None
    # Map regime into programs so the existing list payload can carry it.
    df["programs"] = df["regime"].map(lambda r: [str(r)] if r is not None and str(r).strip() else None)
    remarks = []
    for _, row in df.iterrows():
        bits = []
        ref = row.get("reference_number")
        listed = row.get("listed_on")
        comments = row.get("comments")
        if ref is not None and not (isinstance(ref, float) and pd.isna(ref)):
            bits.append(f"UN ref {ref}")
        if listed is not None and not (isinstance(listed, float) and pd.isna(listed)):
            bits.append(f"listed_on {listed}")
        if comments is not None and not (isinstance(comments, float) and pd.isna(comments)):
            bits.append(str(comments))
        remarks.append("; ".join(bits) if bits else None)
    df["remarks"] = remarks
    return df[
        [
            "uid",
            "vessel_name",
            "vessel_call_sign",
            "vessel_type",
            "vessel_flag",
            "vessel_owner",
            "imo",
            "mmsi",
            "programs",
            "remarks",
            "publish_date",
            "list_name",
        ]
    ]


def _load_uk_vessel_table(engine: Engine) -> pd.DataFrame:
    """UK vessel rows shaped like the OFAC sanctions-list payload."""
    if not _view_exists(engine, "uk_vessel"):
        logger.warning("UK view uk_vessel is missing — skipped in sanctions list")
        return pd.DataFrame()
    df = pd.read_sql(
        """
        SELECT
            uid,
            vessel_name,
            imo,
            mmsi,
            regime,
            listed_on,
            publish_date,
            reference_number,
            comments,
            vessel_flag,
            vessel_type,
            vessel_owner
        FROM uk_vessel
        """,
        con=engine,
    )
    if df.empty:
        return df
    df["list_name"] = "UK"
    df["vessel_call_sign"] = None
    df["programs"] = df["regime"].map(lambda r: [str(r)] if r is not None and str(r).strip() else None)
    remarks = []
    for _, row in df.iterrows():
        bits = []
        ref = row.get("reference_number")
        listed = row.get("listed_on")
        comments = row.get("comments")
        if ref is not None and not (isinstance(ref, float) and pd.isna(ref)):
            bits.append(f"UK ref {ref}")
        if listed is not None and not (isinstance(listed, float) and pd.isna(listed)):
            bits.append(f"listed_on {listed}")
        if comments is not None and not (isinstance(comments, float) and pd.isna(comments)):
            bits.append(str(comments))
        remarks.append("; ".join(bits) if bits else None)
    df["remarks"] = remarks
    return df[
        [
            "uid",
            "vessel_name",
            "vessel_call_sign",
            "vessel_type",
            "vessel_flag",
            "vessel_owner",
            "imo",
            "mmsi",
            "programs",
            "remarks",
            "publish_date",
            "list_name",
        ]
    ]


def _is_blank(value: Any) -> bool:
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        pass
    text_value = str(value).strip()
    return not text_value or text_value.lower() in {"nan", "none", "null"}


def _sorted_list_names(names: list[str]) -> list[str]:
    uniq = list(dict.fromkeys(n for n in names if n))
    return sorted(uniq, key=lambda n: LIST_PRIORITY.get(n, 99))


def _vessel_dedupe_key(row: dict[str, Any] | pd.Series) -> str:
    """One ship key: IMO first, else MMSI; otherwise keep the source row unique."""
    imo_key = normalize_imo(row.get("imo") if hasattr(row, "get") else None)
    if imo_key:
        return f"imo:{imo_key}"
    mmsi_key = normalize_mmsi(row.get("mmsi") if hasattr(row, "get") else None)
    if mmsi_key:
        return f"mmsi:{mmsi_key}"
    list_name = row.get("list_name") if hasattr(row, "get") else None
    uid = row.get("uid") if hasattr(row, "get") else None
    return f"row:{list_name}:{uid}"


def _row_to_vessel_dict(row: pd.Series) -> dict[str, Any]:
    list_name = row.get("list_name")
    if list_name is None or (isinstance(list_name, float) and pd.isna(list_name)):
        list_name = None
    else:
        list_name = str(list_name)
    return {
        "uid": row.get("uid"),
        "vessel_name": row.get("vessel_name"),
        "vessel_call_sign": row.get("vessel_call_sign"),
        "vessel_type": row.get("vessel_type"),
        "vessel_flag": row.get("vessel_flag"),
        "vessel_owner": row.get("vessel_owner"),
        "imo": row.get("imo"),
        "mmsi": row.get("mmsi"),
        "programs": row.get("programs"),
        "remarks": row.get("remarks"),
        "publish_date": row.get("publish_date"),
        "list_name": list_name,
        "list_names": [list_name] if list_name else [],
    }


def _merge_vessel_list_rows(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """
    Same primary-list rules as screening indexes: LIST_PRIORITY picks list_name;
    list_names accumulates membership. Empty flag/type/owner filled from the other row.
    """
    incoming_list = str(incoming.get("list_name") or "")
    existing_list = str(existing.get("list_name") or "")
    names = _sorted_list_names(
        list(_list_names_of(existing)) + list(_list_names_of(incoming)) + [incoming_list, existing_list]
    )
    primary = _pick_primary_list(existing_list or None, incoming_list) if incoming_list else existing_list
    use_incoming = bool(incoming_list) and primary == incoming_list and primary != existing_list
    base = dict(incoming) if use_incoming else dict(existing)
    donor = existing if use_incoming else incoming
    for field in ("vessel_flag", "vessel_type", "vessel_owner"):
        if _is_blank(base.get(field)) and not _is_blank(donor.get(field)):
            base[field] = donor.get(field)
    # Prefer a concrete IMO/MMSI if the primary row is missing one.
    if _is_blank(base.get("imo")) and not _is_blank(donor.get("imo")):
        base["imo"] = donor.get("imo")
    if _is_blank(base.get("mmsi")) and not _is_blank(donor.get("mmsi")):
        base["mmsi"] = donor.get("mmsi")
    base["list_name"] = primary
    base["list_names"] = names
    return base


def dedupe_vessel_list(df: pd.DataFrame) -> pd.DataFrame:
    """One row per ship (IMO, else MMSI) with merged listNames / primary listName."""
    if df is None or df.empty:
        return df if df is not None else pd.DataFrame()
    merged: dict[str, dict[str, Any]] = {}
    for _, row in df.iterrows():
        rec = _row_to_vessel_dict(row)
        key = _vessel_dedupe_key(rec)
        existing = merged.get(key)
        if existing is None:
            merged[key] = rec
        else:
            merged[key] = _merge_vessel_list_rows(existing, rec)
    out = pd.DataFrame(list(merged.values()))
    if out.empty:
        return out
    return out.sort_values(["list_name", "vessel_name", "uid"], kind="stable").reset_index(drop=True)


def load_ofac_vessel_list(engine: Engine | None = None) -> pd.DataFrame:
    engine = engine or get_pg_engine()
    frames = [
        _load_ofac_vessel_table(engine, table, list_name)
        for table, list_name in OFAC_VESSEL_TABLES
    ]
    frames.append(_load_un_vessel_table(engine))
    frames.append(_load_uk_vessel_table(engine))
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    return dedupe_vessel_list(out)


def _filter_ofac_vessels(df: pd.DataFrame, imo: Any, mmsi: Any) -> pd.DataFrame:
    imo_key = normalize_imo(imo)
    mmsi_key = normalize_mmsi(mmsi)
    if not imo_key and not mmsi_key:
        return df
    if df.empty:
        return df
    imo_norm = df["imo"].map(normalize_imo) if "imo" in df.columns else pd.Series([None] * len(df))
    mmsi_norm = df["mmsi"].map(normalize_mmsi) if "mmsi" in df.columns else pd.Series([None] * len(df))
    mask = pd.Series(False, index=df.index)
    if imo_key:
        mask = mask | (imo_norm == imo_key)
    if mmsi_key:
        mask = mask | (mmsi_norm == mmsi_key)
    return df.loc[mask].reset_index(drop=True)


def _payload_uid(uid: Any) -> int | str | None:
    """OFAC/UN uids stay int when numeric; UK UniqueID stays as text."""
    if uid is None:
        return None
    try:
        if pd.isna(uid):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(uid, int) and not isinstance(uid, bool):
        return uid
    if isinstance(uid, float):
        if uid.is_integer():
            return int(uid)
        return None
    text_value = str(uid).strip()
    if not text_value or text_value.lower() in {"nan", "none", "null"}:
        return None
    if text_value.isdigit():
        return int(text_value)
    return text_value


def ofac_vessels_to_payload(df: pd.DataFrame) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if df.empty:
        return records
    # Lazy import: ship_risk_attach / ship_position_attach import normalize_* here.
    from ship_position_attach import position_payload_fields
    from ship_risk_attach import risk_payload_fields

    for _, row in df.iterrows():
        list_name = None if pd.isna(row.get("list_name")) else row.get("list_name")
        list_names = _json_list(row.get("list_names")) if "list_names" in row.index else None
        if not list_names and list_name:
            list_names = [str(list_name)]
        records.append(
            {
                "uid": _payload_uid(row.get("uid")),
                "listName": list_name,
                "listNames": list_names,
                "vesselName": None if pd.isna(row.get("vessel_name")) else row.get("vessel_name"),
                "imo": normalize_imo(row.get("imo")),
                "mmsi": normalize_mmsi(row.get("mmsi")),
                "callSign": None if pd.isna(row.get("vessel_call_sign")) else row.get("vessel_call_sign"),
                "vesselType": None if pd.isna(row.get("vessel_type")) else row.get("vessel_type"),
                "vesselFlag": None if pd.isna(row.get("vessel_flag")) else row.get("vessel_flag"),
                "vesselOwner": None if pd.isna(row.get("vessel_owner")) else row.get("vessel_owner"),
                "programs": _json_list(row.get("programs")),
                "remarks": None if pd.isna(row.get("remarks")) else row.get("remarks"),
                "publishDate": None if pd.isna(row.get("publish_date")) else str(row.get("publish_date")),
                **risk_payload_fields(row),
                **position_payload_fields(row),
            }
        )
    return records


def query_ofac_vessels(
    *,
    imo: Any = None,
    mmsi: Any = None,
    sample_limit: int | None = None,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """
    OFAC vessel rows for the sanctions-list endpoint.

    If sample_limit is set and the filtered result is larger, only that many
    rows are returned (Swagger UI). Full list for curl / frontend / MCP.
    """
    # Lazy import avoids cycle with ship_risk_attach → sanctions.normalize_*.
    from ship_position_attach import attach_positions, position_count
    from ship_risk_attach import attach_risk_ratings, risk_counts

    engine = engine or get_pg_engine()
    df = _filter_ofac_vessels(load_ofac_vessel_list(engine), imo, mmsi)
    total = int(len(df))
    sampled = False
    if sample_limit is not None and total > sample_limit:
        df = df.head(int(sample_limit)).reset_index(drop=True)
        sampled = True
    # Identity risk at read time via process cache (never fails the request).
    try:
        df = attach_risk_ratings(df, engine)
    except Exception:
        logger.warning("OFAC list risk attach failed — GREEN defaults", exc_info=True)
        if not df.empty:
            df = df.copy()
            df["risk_rating"] = "GREEN"
            df["risk_score"] = 0
            df["risk_reason"] = "none"
    # Last-known AIS position (Class A + B); never fails the request.
    try:
        df = attach_positions(df, engine)
    except Exception:
        logger.warning("OFAC list position attach failed — null positions", exc_info=True)
    risk = risk_counts(df)
    return {
        "imo": normalize_imo(imo),
        "mmsi": normalize_mmsi(mmsi),
        "total_count": total,
        "returned_count": int(len(df)),
        "sample": sampled,
        "sample_limit": int(sample_limit) if sampled else None,
        "message": SWAGGER_SAMPLE_MESSAGE if sampled else None,
        "risk_red_count": risk["risk_red_count"],
        "risk_amber_count": risk["risk_amber_count"],
        "position_count": position_count(df),
        "vessels": ofac_vessels_to_payload(df),
    }
