# Deploy: AIS position fields on `/mantis/sanctions`

**Date (UTC):** 2026-11-18  
**Branch:** `main`  
**Feature commit:** `4e0a5f8a2b7b019f8b11facd168ee18cdd40b7e3`  
**Push:** `badc597..4e0a5f8` → `origin/main`  
**Prior report archived as:** [`suspected-anchoring-enrichment-deploy-2026-11-06.md`](suspected-anchoring-enrichment-deploy-2026-11-06.md)

---

## 1. Verdict

| Item | Result |
|------|--------|
| Scope | Additive last-known AIS position (Class A + B) on sanctions vessels |
| Host | **srv-01** only |
| Service restarted | **only** `ais_mantis_api` |
| srv-dp / detectors | **Not touched** |
| DDL / pnav writes | **None** (read-only batched lookups) |
| Rollback | Available (backup path below) |

---

## 2. Files changed

| File | Role |
|------|------|
| `restapi/ship_position_attach.py` | **New** — clean sentinels, merge A/B by newer `ts`, 60s cache, 10s `statement_timeout`, attach + payload helpers |
| `restapi/sanctions.py` | Call `attach_positions` / `position_payload_fields` / `position_count` (never fail request) |
| `restapi/main.py` | Expose top-level `positionCount` |
| `restapi/static/swagger.json` | Document position fields + `positionCount` |
| `restapi/tests/test_sanctions_position.py` | **New** — mapping, A/B merge, sentinels, failure fallback, field order |

---

## 3. Tests

```text
pytest -q restapi/tests/test_sanctions_position.py  → 10 passed
pytest -q restapi/tests                               → 163 passed, 3 warnings
```

---

## 4. Commit / push

| Step | Evidence |
|------|----------|
| Commit | `4e0a5f8` — *Add last-known AIS positions to /mantis/sanctions payload.* |
| Files in commit | 5 files listed above (`+752 / −1`) |
| Push | `git push origin HEAD` → `badc597..4e0a5f8` |

---

## 5. Deploy (srv-01)

| Item | Value |
|------|--------|
| Live tree | `/home/srvadmin/py/mantis` |
| Backup | `/home/srvadmin/py/backup-20261118-023926/` (`code/` + `static/` + `PRE_DEPLOY.txt`) |
| Unit restarted | **only** `ais_mantis_api` |
| PID | `3045481` → `74288` |
| `DEPLOYED_COMMIT.txt` | `4e0a5f8…` / `BACKUP=backup-20261118-023926` |

### Copied artifacts (SHA-256 match local)

| File | SHA-256 |
|------|---------|
| `ship_position_attach.py` | `e8a21f9a128937366fa1b62358257c55fd69e241d4188dc8c31224e90cc5e358` |
| `sanctions.py` | `f8bb587a8eda749710c2c74f9bcb934dfd85464f4e7544016563b498eb2c52dd` |
| `main.py` | `9c23fc6d335e2eeccbd4eafd290d9774a3d032ab37f23611c54d9adb782d8f21` |
| `static/swagger.json` | `d52de88c0d0792ee7d148c4b3511848006f758ae5a35998991717d6c52a46197` |

Import check on server: **IMPORT_OK**.

### Untouched units (PIDs unchanged)

| Unit | PID |
|------|-----|
| `ais_sts_shadow` | 1824023 |
| `ais_sts_vesselzone` | 1829224 |
| `ais_tss_reporting` | 2809648 |
| `pyvam-api` | 2177790 |

---

## 6. Verification

### Timing (handler `query_ofac_vessels` on srv-01)

| Phase | Seconds |
|-------|---------|
| After deploy (cold) | **1.471** |
| After deploy (warm / cache) | **1.180** |
| Root `GET /` before restart | 401 in ~0.001 s |
| Root `GET /` first hit after restart | 401 in ~8.3 s (gunicorn cold) |

Full HTTP latency before deploy was not measured (no pre-hit of `/mantis/sanctions`).

### Counts

| Metric | Value |
|--------|-------|
| `total_count` / `returned_count` | **1959** (list grew vs older ~1940 docs) |
| `positionCount` / usable lat+lon | **159** |
| Class A | **158** |
| Class B | **1** |
| Field order | `riskReason` then position fields — **OK** |

### Spot-check vs `ais_position` / `ais_positionb` (3 ships)

All three matched lat/lon/class/ts:

| MMSI | Class | Match |
|------|-------|-------|
| 273616040 | A | yes |
| 352005939 | A | yes |
| 352001387 | A | yes |

### Other MANTIS modules (post-deploy, same process tree)

| Check | Result |
|-------|--------|
| `load_dark_candidates` | OK — 575 rows, ~1.7 s |
| `load_active_high_score_observations` | OK — 92 rows, ~0.03 s |
| Unauthenticated `/mantis/sanctions` + `/mantis/polygons` | **401** (auth still enforced) |
| Journal Tracebacks (2 min window) | **0** |

### HTTP JWT

**Skipped.** No existing Bearer JWT file was available locally; per instructions a new token was **not** minted. Handler + DB spot-checks above cover payload shape and position correctness.

---

## 7. Sample JSON (frontend)

Class A (usable position):

```json
{
  "vesselName": "AKADEMIK GUBKIN",
  "imo": "9842190",
  "mmsi": "273616040",
  "riskRating": "RED",
  "riskScore": 100,
  "riskReason": "sanctions match (SDN)",
  "latitude": 2.9540216666666668,
  "longitude": 105.22618666666666,
  "cog": 33.2,
  "sog": 12.0,
  "rot": 0.0,
  "trueHeading": 31.0,
  "positionTs": "2025-12-14T21:10:57.463000+00:00",
  "navStatus": 0,
  "navStatusDesc": "Under way using engine",
  "positionClass": "A"
}
```

Class B (empty nav description → null nav fields):

```json
{
  "vesselName": "MALILI",
  "imo": "9179921",
  "mmsi": "525018442",
  "riskRating": "RED",
  "latitude": 1.695385,
  "longitude": 101.44270833333333,
  "cog": 0.0,
  "sog": 0.0,
  "rot": 0.0,
  "trueHeading": null,
  "positionTs": "2026-08-14T23:48:03.315000+00:00",
  "navStatus": null,
  "navStatusDesc": null,
  "positionClass": "B"
}
```

No position (MMSI present, not in last-known tables): all position fields `null`, existing risk fields unchanged.

Top-level response also includes `positionCount` (camelCase in HTTP JSON).

---

## 8. Rollback

```bash
BK=/home/srvadmin/py/backup-20261118-023926
cp -a $BK/code/sanctions.py /home/srvadmin/py/mantis/sanctions.py
cp -a $BK/code/main.py /home/srvadmin/py/mantis/main.py
cp -a $BK/static/swagger.json /home/srvadmin/py/mantis/static/swagger.json
rm -f /home/srvadmin/py/mantis/ship_position_attach.py
sudo systemctl restart ais_mantis_api
```

---

## 9. Status

| Item | Result |
|------|--------|
| Build + tests | **Complete** |
| Commit / push | **Complete** (`4e0a5f8`) |
| Deploy | **Complete** on srv-01 `ais_mantis_api` |
| HTTP JWT smoke | **Skipped** (no existing JWT; no mint) |
