"""Sanctions list AIS position attach (Class A / B) — mocked DB only."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from ship_position_attach import (
    attach_positions,
    clean_position_fields,
    clear_position_cache,
    merge_class_positions,
    position_count,
    position_payload_fields,
)
from sanctions import ofac_vessels_to_payload


@pytest.fixture(autouse=True)
def _clear_cache():
    clear_position_cache()
    yield
    clear_position_cache()


def test_sentinel_rules_to_null():
    cleaned = clean_position_fields(
        latitude=91.0,
        longitude=181.0,
        cog=360.0,
        sog=102.3,
        rot=731.0,
        true_heading=511.0,
        position_ts=datetime(2026, 11, 18, 1, 0, tzinfo=timezone.utc),
        nav_status=0,
        nav_status_desc="Under way",
        position_class="A",
    )
    assert cleaned["latitude"] is None
    assert cleaned["longitude"] is None
    assert cleaned["cog"] is None
    assert cleaned["sog"] is None
    assert cleaned["rot"] is None
    assert cleaned["true_heading"] is None
    assert cleaned["position_class"] == "A"
    assert cleaned["position_ts"] is not None


def test_valid_position_kept():
    cleaned = clean_position_fields(
        latitude=1.25,
        longitude=103.8,
        cog=90.0,
        sog=0.1,
        rot=0.0,
        true_heading=88.0,
        position_ts="2026-11-18T01:00:00Z",
        nav_status=1,
        nav_status_desc="At anchor",
        position_class="A",
    )
    assert cleaned["latitude"] == 1.25
    assert cleaned["longitude"] == 103.8
    assert cleaned["cog"] == 90.0
    assert cleaned["sog"] == 0.1
    assert cleaned["true_heading"] == 88.0
    assert cleaned["nav_status"] == 1
    assert cleaned["nav_status_desc"] == "At anchor"


def test_class_b_empty_nav_desc_cleared():
    cleaned = clean_position_fields(
        latitude=1.0,
        longitude=104.0,
        cog=10.0,
        sog=1.0,
        rot=0.0,
        true_heading=10.0,
        position_ts="2026-11-18T01:00:00Z",
        nav_status=0,
        nav_status_desc="",
        position_class="B",
    )
    assert cleaned["nav_status"] is None
    assert cleaned["nav_status_desc"] is None
    assert cleaned["position_class"] == "B"


def test_merge_newer_ts_wins():
    older_a = {
        "latitude": 1.0,
        "longitude": 100.0,
        "position_ts": "2026-11-18T01:00:00+00:00",
        "position_class": "A",
    }
    newer_b = {
        "latitude": 2.0,
        "longitude": 101.0,
        "position_ts": "2026-11-18T02:00:00+00:00",
        "position_class": "B",
    }
    merged = merge_class_positions({111: older_a}, {111: newer_b})
    assert merged[111]["position_class"] == "B"
    assert merged[111]["latitude"] == 2.0

    merged2 = merge_class_positions(
        {111: {**older_a, "position_ts": "2026-11-18T03:00:00+00:00"}},
        {111: newer_b},
    )
    assert merged2[111]["position_class"] == "A"


def test_attach_positions_class_a_only():
    df = pd.DataFrame([{"mmsi": "563000001", "imo": "1234567", "vessel_name": "A"}])
    fake = {
        563000001: {
            "latitude": 1.2,
            "longitude": 103.7,
            "cog": 12.0,
            "sog": 0.2,
            "rot": 0.0,
            "true_heading": 11.0,
            "position_ts": "2026-11-18T03:00:00+00:00",
            "nav_status": 1,
            "nav_status_desc": "At anchor",
            "position_class": "A",
        }
    }
    with patch("ship_position_attach.load_positions_for_mmsis", return_value=fake):
        out = attach_positions(df, engine=MagicMock())
    assert out.iloc[0]["position_class"] == "A"
    assert out.iloc[0]["latitude"] == 1.2
    assert position_count(out) == 1


def test_attach_positions_class_b_only():
    df = pd.DataFrame([{"mmsi": 563000002}])
    fake = {
        563000002: {
            "latitude": 1.3,
            "longitude": 103.9,
            "cog": None,
            "sog": 0.0,
            "rot": None,
            "true_heading": None,
            "position_ts": "2026-11-18T03:00:00+00:00",
            "nav_status": None,
            "nav_status_desc": None,
            "position_class": "B",
        }
    }
    with patch("ship_position_attach.load_positions_for_mmsis", return_value=fake):
        out = attach_positions(df, engine=MagicMock())
    assert out.iloc[0]["position_class"] == "B"
    assert position_count(out) == 1


def test_attach_positions_missing_mmsi_nulls():
    df = pd.DataFrame([{"mmsi": None, "imo": "9999999"}])
    with patch("ship_position_attach.load_positions_for_mmsis", return_value={}):
        out = attach_positions(df, engine=MagicMock())
    assert out.iloc[0]["latitude"] is None
    assert out.iloc[0]["position_class"] is None
    assert position_count(out) == 0


def test_attach_positions_lookup_failure_fallback():
    df = pd.DataFrame([{"mmsi": 563000003}])
    with patch(
        "ship_position_attach.load_positions_for_mmsis",
        side_effect=RuntimeError("db down"),
    ):
        out = attach_positions(df, engine=MagicMock())
    assert out.iloc[0]["latitude"] is None
    assert out.iloc[0]["longitude"] is None
    assert position_count(out) == 0


def test_payload_existing_fields_unchanged_and_position_appended():
    df = pd.DataFrame(
        [
            {
                "uid": 1,
                "list_name": "SDN",
                "list_names": '["SDN"]',
                "vessel_name": "TEST",
                "imo": "1234567",
                "mmsi": "563000001",
                "vessel_call_sign": "ABCD",
                "vessel_type": "Tanker",
                "vessel_flag": "PA",
                "vessel_owner": "Owner",
                "programs": '["IRAN"]',
                "remarks": None,
                "publish_date": "2020-01-01",
                "risk_rating": "RED",
                "risk_score": 100,
                "risk_reason": "sanctions match (SDN)",
                "latitude": 1.25,
                "longitude": 103.8,
                "cog": 45.0,
                "sog": 0.5,
                "rot": 0.0,
                "true_heading": 44.0,
                "position_ts": "2026-11-18T04:00:00+00:00",
                "nav_status": 1,
                "nav_status_desc": "At anchor",
                "position_class": "A",
            }
        ]
    )
    payload = ofac_vessels_to_payload(df)[0]
    # Existing keys still present and ordered before position fields.
    keys = list(payload.keys())
    assert keys.index("riskReason") < keys.index("latitude")
    assert payload["vesselOwner"] == "Owner"
    assert payload["riskRating"] == "RED"
    assert payload["riskScore"] == 100
    assert payload["latitude"] == 1.25
    assert payload["longitude"] == 103.8
    assert payload["trueHeading"] == 44.0
    assert payload["positionTs"] == "2026-11-18T04:00:00+00:00"
    assert payload["positionClass"] == "A"
    assert payload["navStatus"] == 1
    assert payload["navStatusDesc"] == "At anchor"


def test_position_payload_fields_null_safe():
    fields = position_payload_fields({})
    assert fields["latitude"] is None
    assert fields["positionClass"] is None
    assert set(fields.keys()) == {
        "latitude",
        "longitude",
        "cog",
        "sog",
        "rot",
        "trueHeading",
        "positionTs",
        "navStatus",
        "navStatusDesc",
        "positionClass",
    }
