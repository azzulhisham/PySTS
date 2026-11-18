from flask import Flask, jsonify, request, Response, stream_with_context
from flask_cors import CORS, cross_origin
from flask_swagger_ui import get_swaggerui_blueprint
from datetime import datetime, timedelta

import json
import jwt
import logging
import os

from polygons import anchorage_areas, all_polygons
from sts_detection import (
    detect_sts_in_anchorages,
)
from sts_review import (
    DEFAULT_PAGE_SIZE,
    MIN_SUSPICION_SCORE,
    list_notifications,
    list_unexplained,
    list_unreviewed,
    verify_case,
)
from illegal_anchoring import detect_illegal_anchoring
from loitering import detect_loitering
from suspected_bunkering import detect_suspected_bunkering
from dark_vessels import detect_dark_vessels
from identity_conflict import detect_identity_conflicts
from identity_risk import query_identity_events, query_ship_risk
from spoofing import detect_spoofing
from spoofing_vessel_analysis import detect_vessel_spoofing_analysis
from mantis_overview import detect_mantis_overview
from timelineplayback import (
    get_vessel_activity_timeline,
    get_vessel_track_replay,
    iter_vessel_track_ndjson,
    parse_datetime,
    resolve_track_range,
)
from sanctions import query_ofac_vessels
from ship_risk_attach import risk_http_headers
from swagger_sample import apply_swagger_sample, is_swagger_referer


logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# Eager-load harbour polygons so each gunicorn worker logs the port-area summary.
try:
    from port_areas import get_port_area_index

    get_port_area_index()
except Exception as e:  # pragma: no cover
    logging.error("port_areas startup load failed: %s", e)

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

SWAGGER_URL = "/swagger"
API_URL = "/static/swagger.json"

swaggerui_blueprint = get_swaggerui_blueprint(
    SWAGGER_URL,
    API_URL,
    config={"app_name": "MANTIS API"},
)
app.register_blueprint(swaggerui_blueprint, url_prefix=SWAGGER_URL)

# Credentials / JWT settings (override via environment variables)
USER_ID = os.environ.get("sts_user_id", "user@sts.my")
ACCESS_KEY = os.environ.get(
    "sts_access_key",
    "vZOODBrmB3cc0nvMiLwXtssAnchorageuj15dNSohbDgldkW_NI",
)
JWT_SECRET = os.environ.get("sts_jwt_secret", "admin-sts@pinc.my")
ALLOWED_ROLES = ["superadmin", "admin", "pinc-dev", "sts-usr"]


def authorize_user(token):
    """Validate Bearer JWT. Returns 0 on success, -1 on failure."""
    try:
        token = token.replace("Bearer", "").replace("bearer", "").strip() if token else "---"
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])

        expired = datetime.strptime(payload["expiredDate"], "%Y-%m-%d %H:%M:%S")
        if expired < datetime.now():
            return -1

        role = payload.get("role", "")
        if role in ALLOWED_ROLES and payload.get("id") == USER_ID:
            logging.info(f"[authorize_user] authorized: {payload}")
            return 0

        return -1
    except Exception as e:
        logging.info(f"[authorize_user] error: {e}")
        return -1


def is_swagger_request() -> bool:
    """True when Try it out is run from /swagger (Referer). Real clients get the full list."""
    referer = request.headers.get("Referer") or request.headers.get("Referrer") or ""
    return is_swagger_referer(referer)


def json_for_client(payload, list_keys: list[str], wrap_list_as: str | None = None):
    return apply_swagger_sample(
        payload,
        list_keys,
        from_swagger=is_swagger_request(),
        wrap_list_as=wrap_list_as,
    )


def _page_args() -> tuple[int, int]:
    def _int(name: str, default: int) -> int:
        raw = request.args.get(name)
        if raw is None or raw.strip() == "":
            return default
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{name} must be an integer") from None

    return _int("page", 1), _int("pageSize", DEFAULT_PAGE_SIZE)


def _page_payload(result: dict) -> dict:
    return {
        "totalCount": result["case_count"],
        "page": result["page"],
        "pageSize": result["page_size"],
        "totalPages": result["total_pages"],
        "returnedCount": result["returned_count"],
    }


@app.route("/authentication/token", methods=["POST"])
@cross_origin()
def get_token():
    try:
        req = json.loads(request.data)

        token_payload = {
            "name": USER_ID,
            "id": req["userId"],
            "tenant": "sts",
            "role": "sts-usr",
            "expiredDate": (datetime.now() + timedelta(days=180)).strftime("%Y-%m-%d %H:%M:%S"),
        }

        if req.get("accessKey") != ACCESS_KEY or req.get("userId") != USER_ID:
            return jsonify({"message": "Unauthorized"}), 401

        jwt_token = jwt.encode(token_payload, JWT_SECRET, algorithm="HS256")
        # PyJWT >= 2 returns str; older versions return bytes
        if isinstance(jwt_token, bytes):
            jwt_token = jwt_token.decode("utf-8")

        return jsonify({
            "accessToken": jwt_token,
            "expiredDate": token_payload["expiredDate"],
        }), 200
    except Exception as e:
        logging.error(f"[get_token] error: {e}")
        return jsonify({"message": "Server error"}), 500


@app.route("/mantis/polygons", methods=["GET"])
@cross_origin()
def get_all_polygons():
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        # Anchorage areas + restricted-limit polygon.
        # Frontend/curl: bare array. Swagger: wrapped + 20-row sample.
        return jsonify(json_for_client(all_polygons, ["polygons"], wrap_list_as="polygons")), 200
    except Exception as e:
        logging.error(f"[get_all_polygons] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/overview", methods=["GET"])
@cross_origin()
def get_mantis_overview():
    """
    Dashboard summary for Dark Vessels, STS, Illegal Anchoring, and Spoofing.

    One request, one Postgres pool checkout sequence — use this instead of
    calling the four module endpoints in parallel on the overview page.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        min_score = request.args.get("minSuspicionScore", type=float)
        include_exit = request.args.get("includeCoverageExit", "false").lower() not in (
            "0",
            "false",
            "no",
        )
        include_spoofing = request.args.get("includeSpoofing", "true").lower() not in (
            "0",
            "false",
            "no",
        )
        payload = detect_mantis_overview(
            min_suspicion_score=min_score if min_score is not None else MIN_SUSPICION_SCORE,
            include_coverage_exit=include_exit,
            spoofing_from=request.args.get("from"),
            spoofing_to=request.args.get("to"),
            include_spoofing=include_spoofing,
        )
        return jsonify(payload), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_mantis_overview] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/sts-activities", methods=["GET"])
@cross_origin()
def get_sts_activities():
    """
    Active (is_open) high-suspicion proximity pairs whose cluster centroid
    falls inside a parent polygon expanded by 1 km (not an Excl hole).
    Returns only paired vessels.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        min_score = request.args.get("minSuspicionScore", type=float)
        include_in_port = (request.args.get("includeInPort") or "").lower() in ("1", "true", "yes")
        kwargs = {"include_in_port": include_in_port}

        if min_score is not None:
            kwargs["min_suspicion_score"] = min_score

        result = detect_sts_in_anchorages(**kwargs)

        payload = {
            "minSuspicionScore": result["min_suspicion_score"],
            "maxDistanceM": result["max_distance_m"],
            "anchorageBufferM": result["anchorage_buffer_m"],
            "openHighScoreCount": result["open_high_score_count"],
            "inAnchorageClusterCount": result["in_anchorage_cluster_count"],
            "pairCount": result["pair_count"],
            "pairedVesselCount": result["paired_vessel_count"],
            "includeInPort": result["include_in_port"],
            "portAreaExcludedCount": result["port_area_excluded_count"],
            "atBerthExcludedCount": result["at_berth_excluded_count"],
            "invalidMmsiExcludedCount": result["invalid_mmsi_excluded_count"],
            "portAreaCount": result["port_area_count"],
            "berthCount": result["berth_count"],
            "pairedVessels": result["paired_vessels_payload"],
            "pairs": result["pairs_payload"],
            "sanctionsMatchPairCount": result["sanctions_match_pair_count"],
            "sanctionsMatchVesselCount": result["sanctions_match_vessel_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
        }
        return jsonify(json_for_client(payload, ["pairs", "pairedVessels"])), 200
    
    except Exception as e:
        logging.error(f"[get_sts_activities] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/sts-review", methods=["GET"])
@cross_origin()
def get_sts_review():
    """
    Unreviewed proximity cases that are still unexplained: suspicion score at
    least 4.5, not a dredge-licence match, not a bunker-list match, and at
    least one of sanctions, outside anchorage, dark, or illegal anchoring.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        min_score = request.args.get("minSuspicionScore", type=float)
        page, page_size = _page_args()
        result = list_unexplained(
            min_suspicion_score=min_score if min_score is not None else MIN_SUSPICION_SCORE,
            page=page,
            page_size=page_size,
        )
        payload = {
            "minSuspicionScore": result["min_suspicion_score"],
            "caseCount": result["case_count"],
            "sanctionsMatchCount": result["sanctions_match_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "inPortAreaCount": result["in_port_area_count"],
            "atBerthCount": result["at_berth_count"],
            "invalidMmsiCount": result["invalid_mmsi_count"],
            **_page_payload(result),
            "cases": result["cases"],
        }
        return jsonify(json_for_client(payload, ["cases"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_sts_review] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/sts-review/unreviewed", methods=["GET"])
@cross_origin()
def get_sts_review_unreviewed():
    """
    Every unreviewed case in ais_stsreviewcase.

    Optional from / to (ISO 8601) keep a case whose open interval overlaps
    that window. Use caseId with POST /mantis/sts-review/<caseId>/verify.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    def _when(name: str):
        raw = request.args.get(name)
        if raw is None or raw == "":
            return None
        return parse_datetime(raw)

    try:
        page, page_size = _page_args()
        result = list_unreviewed(
            date_from=_when("from"),
            date_to=_when("to"),
            page=page,
            page_size=page_size,
        )
        payload = {
            "dateFrom": result["date_from"],
            "dateTo": result["date_to"],
            "caseCount": result["case_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "inPortAreaCount": result["in_port_area_count"],
            "atBerthCount": result["at_berth_count"],
            "invalidMmsiCount": result["invalid_mmsi_count"],
            **_page_payload(result),
            "cases": result["cases"],
        }
        return jsonify(json_for_client(payload, ["cases"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_sts_review_unreviewed] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/sts-review/notifications", methods=["GET"])
@cross_origin()
def get_sts_review_notifications():
    """
    Cases that entered the /mantis/sts-review queue after `since`, for polling.

    Send back nextSince as `since` on the next call; omit it on the first call
    to get the last 5 minutes. area=anchorage (default) keeps cases inside an
    anchorage polygon buffered 1 km, like the dashboard; area=all keeps every case.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        raw_since = request.args.get("since")
        since = parse_datetime(raw_since) if raw_since and raw_since.strip() else None
        include_in_port = (request.args.get("includeInPort") or "").lower() in ("1", "true", "yes")
        result = list_notifications(
            since=since,
            area=request.args.get("area") or "anchorage",
            include_in_port=include_in_port,
        )
        payload = {
            "area": result["area"],
            "since": result["since"],
            "until": result["until"],
            "nextSince": result["next_since"],
            "hasMore": result["has_more"],
            "scannedCount": result["scanned_count"],
            "notificationCount": result["notification_count"],
            "sanctionsMatchCount": result["sanctions_match_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "includeInPort": result["include_in_port"],
            "portAreaExcludedCount": result["port_area_excluded_count"],
            "atBerthExcludedCount": result["at_berth_excluded_count"],
            "invalidMmsiExcludedCount": result["invalid_mmsi_excluded_count"],
            "cases": result["cases"],
        }
        return jsonify(json_for_client(payload, ["cases"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_sts_review_notifications] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/sts-review/<int:case_id>/verify", methods=["POST"])
@cross_origin()
def post_sts_review_verify(case_id: int):
    """Record a human label. Does not change the proximity observation."""
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        body = request.get_json(silent=True) or {}
        review_class = body.get("reviewClass")
        if not review_class:
            return jsonify({"message": "reviewClass is required"}), 400
        result = verify_case(
            case_id,
            str(review_class),
            body.get("labeledBy"),
            body.get("reviewNotes"),
        )
        if result is None:
            return jsonify({"message": "Case not found or already reviewed"}), 404
        return jsonify(result), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[post_sts_review_verify] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/loitering", methods=["GET"])
@cross_origin()
def get_loitering():
    """
    Open loiter events from ais_vesselloiteractivity (written by the backend job).

    Default: outside an anchorage, near the restricted limit, or just before an STS.
    pattern=loitering or pattern=anchorSwing applies the geometry preset.
    minPathM, maxPathM, maxNetM, maxNetOverPath, minRadiusM, and maxRadiusM
    override that preset. A number for radius replaces the hull-relative cut.
    Optional (default off): minHeadingChanges, maxAvgSogKn, minDurationH.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    def _flag(name: str):
        raw = request.args.get(name)
        if raw is None:
            return None
        return raw.lower() in ("1", "true", "yes")

    def _num(name: str):
        return request.args.get(name, type=float)

    def _int(name: str):
        return request.args.get(name, type=int)

    pattern = request.args.get("pattern")
    if pattern == "":
        pattern = None

    try:
        result = detect_loitering(
            pattern=pattern,
            outside_anchorage=_flag("outsideAnchorage"),
            near_restricted=_flag("nearRestricted"),
            before_sts=_flag("beforeSts"),
            min_path_m=_num("minPathM"),
            max_path_m=_num("maxPathM"),
            max_net_m=_num("maxNetM"),
            max_net_over_path=_num("maxNetOverPath"),
            min_radius_m=_num("minRadiusM"),
            max_radius_m=_num("maxRadiusM"),
            min_heading_changes=_int("minHeadingChanges"),
            max_avg_sog_kn=_num("maxAvgSogKn"),
            min_duration_h=_num("minDurationH"),
        )
        payload = {
            "ruleVersion": result["rule_version"],
            "shipTypeFilter": result["ship_type_filter"],
            "filters": result["filters"],
            "eventCount": result["event_count"],
            "byFlag": result["by_flag"],
            "portAreaExcludedCount": result["port_area_excluded_count"],
            "invalidMmsiExcludedCount": result["invalid_mmsi_excluded_count"],
            "portAreaCount": result["port_area_count"],
            "sanctionsMatchCount": result["sanctions_match_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "events": result["events_payload"],
        }
        return jsonify(json_for_client(payload, ["events"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_loitering] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/suspected-bunkering", methods=["GET"])
@cross_origin()
def get_suspected_bunkering():
    """
    Ranked STS shadow episodes flagged possible_bunker / bunker_hub (MANTIS-147).

    Read-only on ais_sts_shadow_episode + batched enrichment. licensed is always
    "unknown" until the JKPTG bunker register is wired.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        page, page_size = _page_args()
        hours = request.args.get("hours", default=24, type=int)
        min_score = request.args.get("minScore", type=float)
        mmsi = request.args.get("mmsi", type=int)
        result = detect_suspected_bunkering(
            hours=hours if hours is not None else 24,
            band=request.args.get("band"),
            min_score=min_score,
            mmsi=mmsi,
            page=page,
            page_size=page_size,
        )
        payload = {
            "ruleVersion": result["ruleVersion"],
            "hours": result["hours"],
            "episodeCount": result["episodeCount"],
            "byBand": result["byBand"],
            "queryMs": result["queryMs"],
            "pnavQueryMs": result["pnavQueryMs"],
            "skippedSignals": result["skippedSignals"],
            "cacheHit": result["cacheHit"],
            "episodes": result["episodes"],
            **_page_payload(result),
        }
        return jsonify(json_for_client(payload, ["episodes"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_suspected_bunkering] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/illegal-anchoring", methods=["GET"])
@cross_origin()
def get_illegal_anchoring():
    """
    Heuristic illegal-anchoring candidates from stopped/stale vessels:
    inside restricted-limit OR parent / watch polygons from polygons.py.
    Vessels inside an Excl carve-out (hole inside a parent polygon) are excluded.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        result = detect_illegal_anchoring()
        payload = {
            "ruleVersion": result["rule_version"],
            "shipTypeFilter": result["ship_type_filter"],
            "stoppedCandidateCount": result["stopped_candidate_count"],
            "illegalCount": result["illegal_count"],
            "portAreaExcludedCount": result["port_area_excluded_count"],
            "invalidMmsiExcludedCount": result["invalid_mmsi_excluded_count"],
            "portAreaCount": result["port_area_count"],
            "berthCount": result["berth_count"],
            "byReason": result["by_reason"],
            "watchPolygonCount": result["watch_polygon_count"],
            "portLimitPolygonCount": result["port_limit_polygon_count"],
            "sanctionsMatchCount": result["sanctions_match_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "polygonProvenance": result["polygon_provenance"],
            "vessels": result["vessels_payload"],
        }
        return jsonify(json_for_client(payload, ["vessels"])), 200
    
    except Exception as e:
        logging.error(f"[get_illegal_anchoring] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/darkvessels", methods=["GET"])
@cross_origin()
def get_dark_vessels():
    """
    Suspected dark / AIS-transponder-off vessels from slow-move activities.
    Candidates are not dropped by polygon. When the last position is inside
    a polygon from polygons.py, polygonName is attached (Excl name preferred
    if the point is in a hole). Labels are heuristics — coverage exit is a
    competing explanation (see backend/mantis-detection.md).
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        include_exit = request.args.get("includeCoverageExit", "false").lower() not in (
            "0", "false", "no",
        )
        result = detect_dark_vessels(include_coverage_exit=include_exit)
        payload = {
            "ruleVersion": result["rule_version"],
            "shipTypeFilter": result["ship_type_filter"],
            "minSilenceMinutes": result["min_silence_minutes"],
            "coverageExitDays": result["coverage_exit_days"],
            "darkMaxDays": result.get("dark_max_days"),
            "includeCoverageExit": result["include_coverage_exit"],
            "candidateCount": result["candidate_count"],
            "byReason": result["by_reason"],
            "byConfidence": result["by_confidence"],
            "sanctionsMatchCount": result["sanctions_match_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "vessels": result["vessels_payload"],
        }

        return jsonify(json_for_client(payload, ["vessels"])), 200
    
    except Exception as e:
        logging.error(f"[get_dark_vessels] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/identity-conflict", methods=["GET"])
@cross_origin()
def get_identity_conflict():
    """
    Groups of MMSIs that resolve to one hull (re-flag / dual identity).

    detectedAt is the latest AIS timestamp in the group (position.ts,
    else static.ts) — not the API wall clock. OFAC labels are attached
    per identity and rolled up on the group.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        max_distance = request.args.get("maxDistanceM", type=float)
        result = detect_identity_conflicts(max_distance_m=max_distance)
        payload = {
            "ruleVersion": result["rule_version"],
            "shipTypeFilter": result["ship_type_filter"],
            "matchRule": result["match_rule"],
            "maxDistanceM": result["max_distance_m"],
            "candidateCount": result["candidate_count"],
            "groupCount": result["group_count"],
            "identityCount": result["identity_count"],
            "sanctionsMatchGroupCount": result["sanctions_match_group_count"],
            "sanctionsMatchIdentityCount": result["sanctions_match_identity_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "invalidMmsiExcludedCount": result.get("invalid_mmsi_excluded_count", 0),
            "groups": result["groups_payload"],
            "identities": result["identities_payload"],
        }
        return jsonify(json_for_client(payload, ["groups", "identities"])), 200
    except Exception as e:
        logging.error(f"[get_identity_conflict] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/ship-risk", methods=["GET"])
@cross_origin()
def get_ship_risk():
    """
    Ship identity risk rating (Lloyd's List-style MMSI misuse + sanctions).

    Pass imo and/or mmsi. lookbackMonths defaults to 24; older events are
    returned in infoEvents and do not drive the rating.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401
    try:
        payload = query_ship_risk(
            imo=request.args.get("imo"),
            mmsi=request.args.get("mmsi"),
            lookback_months=request.args.get("lookbackMonths", default=24, type=int),
        )
        return jsonify(json_for_client(payload, ["events", "infoEvents"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_ship_risk] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/identity-events", methods=["GET"])
@cross_origin()
def get_identity_events():
    """Browse persisted ais_identity_event rows (filters optional)."""
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401
    try:
        from_ts = parse_datetime(request.args.get("from")) if request.args.get("from") else None
        to_ts = parse_datetime(request.args.get("to")) if request.args.get("to") else None
        sanctions_only = str(request.args.get("sanctionsOnly", "")).lower() in {
            "1",
            "true",
            "yes",
        }
        payload = query_identity_events(
            from_ts=from_ts,
            to_ts=to_ts,
            event_type=request.args.get("eventType"),
            sanctions_only=sanctions_only,
            limit=request.args.get("limit", default=100, type=int),
        )
        return jsonify(json_for_client(payload, ["events"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_identity_events] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/spoofing", methods=["GET"])
@cross_origin()
def get_spoofing():
    """
    Position anomalies (Phase 1: teleport / impossible AIS jumps).

    Product docs may refer to this as GET /mantis/position-anomaly; the served
    path is /mantis/spoofing. Class-A cargo/tanker only; one row per MMSI per
    UTC day (worst implied speed). Optional from/to — same 3-day cap as vessel-track.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        include_dq = request.args.get("includeDataQuality", "false").lower() not in (
            "0", "false", "no",
        )
        result = detect_spoofing(
            date_from=request.args.get("from"),
            date_to=request.args.get("to"),
            include_data_quality=include_dq,
        )
        payload = {
            "ruleVersion": result["rule_version"],
            "shipTypeFilter": result["ship_type_filter"],
            "dedupeRule": result["dedupe_rule"],
            "phase": result["phase"],
            "detector": result["detector"],
            "dateFrom": result["date_from"],
            "dateTo": result["date_to"],
            "fromOmitted": result["range_meta"]["fromOmitted"],
            "toOmitted": result["range_meta"]["toOmitted"],
            "rangeCapped": result["range_meta"]["rangeCapped"],
            "maxRangeDays": result["range_meta"]["maxRangeDays"],
            "thresholds": result["thresholds"],
            # anomalyCount is the page count. rawHitCount / filteredHitCount are
            # pre-dedupe diagnostics (all reasons, including data quality).
            "rawHitCount": result["raw_hit_count"],
            "filteredHitCount": result["filtered_hit_count"],
            "anomalyCount": result["anomaly_count"],
            "dataQualityCount": result["data_quality_count"],
            "includeDataQuality": result["include_data_quality"],
            "byReason": result["by_reason"],
            "sanctionsMatchCount": result["sanctions_match_count"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "anomalies": result["anomalies_payload"],
        }
        return jsonify(json_for_client(payload, ["anomalies"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_spoofing] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/spoofing/vessel-analysis", methods=["GET"])
@cross_origin()
def get_spoofing_vessel_analysis():
    """
    Per-vessel spoofing drill-down from the fleet /mantis/spoofing dashboard.

    All teleport hits for one MMSI in the window (no daily dedupe). Flag from
    public.ais_flagname via MID derived from MMSI. Optional track and speed series.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    mmsi = request.args.get("mmsi", type=int)
    if not mmsi:
        return jsonify({"message": "Query parameter mmsi is required"}), 400

    include_track = request.args.get("includeTrack", "true").lower() not in ("0", "false", "no")
    include_speed_series = request.args.get("includeSpeedSeries", "true").lower() not in (
        "0",
        "false",
        "no",
    )

    try:
        result = detect_vessel_spoofing_analysis(
            mmsi,
            date_from=request.args.get("from"),
            date_to=request.args.get("to"),
            include_track=include_track,
            include_speed_series=include_speed_series,
        )
        payload = {
            "ruleVersion": result["rule_version"],
            "analysisRule": result["analysis_rule"],
            "phase": result["phase"],
            "detector": result["detector"],
            "dateFrom": result["date_from"],
            "dateTo": result["date_to"],
            "fromOmitted": result["range_meta"]["fromOmitted"],
            "toOmitted": result["range_meta"]["toOmitted"],
            "rangeCapped": result["range_meta"]["rangeCapped"],
            "maxRangeDays": result["range_meta"]["maxRangeDays"],
            "thresholds": result["thresholds"],
            "vessel": result["vessel"],
            "summary": result["summary"],
            "events": result["events_payload"],
            "track": result["track_payload"],
            "speedSeries": result["speed_series_payload"],
        }
        return jsonify(json_for_client(payload, ["events", "track", "speedSeries"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_spoofing_vessel_analysis] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/sanctions", methods=["GET"])
@cross_origin()
def get_sanctions_list():
    """
    OFAC vessel list from pnav (SDN + consolidated non-SDN if loaded).

    Query imo and/or mmsi to search. If neither is set, return the full
    vessel list. Requests from Swagger UI are capped at 20 sample rows.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    try:
        result = query_ofac_vessels(
            imo=request.args.get("imo"),
            mmsi=request.args.get("mmsi"),
        )
        payload = {
            "imo": result["imo"],
            "mmsi": result["mmsi"],
            "riskRedCount": result["risk_red_count"],
            "riskAmberCount": result["risk_amber_count"],
            "positionCount": result.get("position_count", 0),
            "vessels": result["vessels"],
        }
        return jsonify(json_for_client(payload, ["vessels"])), 200
    except Exception as e:
        logging.error(f"[get_sanctions_list] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/vessel-timeline", methods=["GET"])
@cross_origin()
def get_vessel_timeline():
    """
    Derived activity/events for one vessel between two datetimes.

    Sources: zone visits, restricted zones, stop/slow-move activities,
    and static identity changes (PostgreSQL).
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    mmsi = request.args.get("mmsi", type=int)
    date_from = request.args.get("from")
    date_to = request.args.get("to")

    if not mmsi or not date_from or not date_to:
        return jsonify({
            "message": "Query parameters mmsi, from, and to are required",
        }), 400

    try:
        payload = get_vessel_activity_timeline(mmsi, date_from, date_to)
        return jsonify(json_for_client(payload, ["events"])), 200
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_vessel_timeline] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/mantis/vessel-track", methods=["GET"])
@cross_origin()
def get_vessel_track():
    """
    AIS position track for map replay (ClickHouse).

    Only `mmsi` is required. Missing `to` means now (UTC); missing `from` means
    3 days before `to`. The window is never wider than 3 days. Real clients
    receive an NDJSON stream of 20-minute ClickHouse chunks. Swagger Try it out
    still gets a 20-point JSON sample.
    """
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    mmsi = request.args.get("mmsi", type=int)
    date_from = request.args.get("from")
    date_to = request.args.get("to")
    if date_from is not None and not str(date_from).strip():
        date_from = None
    if date_to is not None and not str(date_to).strip():
        date_to = None
    include_class_b = request.args.get("includeClassB", "false").lower() not in (
        "0", "false", "no",
    )

    if not mmsi:
        return jsonify({"message": "Query parameter mmsi is required"}), 400

    try:
        resolve_track_range(date_from, date_to)
    except ValueError as e:
        return jsonify({"message": str(e)}), 400

    try:
        # Resolve before streaming so headers go out with the response start.
        # Body lines are unchanged (clients may treat every line as a point).
        risk_headers = risk_http_headers(mmsi)

        if is_swagger_request():
            payload = get_vessel_track_replay(
                mmsi,
                date_from,
                date_to,
                include_class_b=include_class_b,
                max_points=20,
            )
            resp = jsonify(json_for_client(payload, ["track"]))
            for key, value in risk_headers.items():
                resp.headers[key] = value
            return resp, 200

        def generate():
            yield from iter_vessel_track_ndjson(
                mmsi,
                date_from,
                date_to,
                include_class_b=include_class_b,
            )

        return Response(
            stream_with_context(generate()),
            mimetype="application/x-ndjson",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                **risk_headers,
            },
        )
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except Exception as e:
        logging.error(f"[get_vessel_track] error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/", methods=["GET"])
@cross_origin()
def health():
    if authorize_user(request.headers.get("Authorization")) < 0:
        return jsonify({"message": "Unauthorized"}), 401

    return jsonify({
        "status": "ok",
        "service": "MANTIS API",
        "polygonCount": len(all_polygons),
        "swagger": SWAGGER_URL,
    }), 200


if __name__ == "__main__":
    # Prefer gunicorn for deployment:
    #   gunicorn -c gunicorn_config.py main:app
    # Flask development server (local debugging only):
    port = int(os.environ.get("py_flask_port", 8085))
    app.run(debug=False, host="0.0.0.0", port=port)
