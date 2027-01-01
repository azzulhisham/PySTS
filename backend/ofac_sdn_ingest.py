#!/usr/bin/env python3
"""
OFAC list ingest for Postgres `pnav` (Linux / cron).

Downloads official bulk XML from the US Treasury (not the Sanctions List
Search web UI). Default is the SDN list. Pass --list cons for the
consolidated non-SDN lists (SSI, FSE, PLC, CAPTA, NS-MBS, NS-CMIC, …).

  python3 backend/ofac_sdn_ingest.py              # SDN
  python3 backend/ofac_cons_ingest.py             # non-SDN consolidated
  python3 backend/ofac_sdn_ingest.py --list both  # both, one after the other
  python3 backend/ofac_sdn_ingest.py --list cons --dry-run
  python3 backend/ofac_sdn_ingest.py --force     # reload even if unchanged

If publish_date and entry count match the data already in pnav, skip the reload.

  # Daily is enough. 16:10 MYT (08:10 UTC) is after a typical US-afternoon publish.
  # Proposed cron (not installed by this script): one run, SDN then CONS.
  10 8 * * * /usr/bin/python3 /opt/PySTS/backend/ofac_sdn_ingest.py --list both >> /var/log/ofac_sdn_ingest.log 2>&1

This is a screening feed for tasking, not a legal determination.
The non-SDN file is mostly companies and people; it may have zero vessels.
"""

from __future__ import annotations

import argparse
import http.client
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import Request, urlopen

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

USER_AGENT = "PySTS-MANTIS-OFAC-ingest/1.0 (maritime screening; not Sanctions List Search)"

DEFAULT_RETRIES = 4
DEFAULT_TIMEOUT_S = 120
RETRY_BACKOFF_S = (15, 45, 120)

pswd = "m4r1t1m3"
encoded_password = quote(pswd)
DATABASE_URL = (
    f"postgresql://postgresadmin:{encoded_password}"
    f"@marineai2.cxwk8yige5f2.ap-southeast-5.rds.amazonaws.com:5432/pnav"
)

LISTS: dict[str, dict[str, Any]] = {
    "sdn": {
        "list_name": "SDN",
        "url": "https://www.treasury.gov/ofac/downloads/sdn_xml.zip",
        "prefix": "ofac_sdn",
        "xml_filename": "sdn.xml",
        "min_bytes": 10_000,
    },
    "cons": {
        "list_name": "CONS",
        "url": "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/consolidated.zip",
        "prefix": "ofac_cons",
        "xml_filename": "consolidated.xml",
        "min_bytes": 5_000,
    },
}

# OFAC stores IMO as idType=Vessel Registration Identification, idNumber="IMO 7406784".
IMO_IN_TEXT = re.compile(r"(?:IMO\s*)?(\d{7})\b", re.IGNORECASE)

INGEST_RUN_DDL = """
CREATE TABLE IF NOT EXISTS ofac_ingest_run (
    id              BIGSERIAL PRIMARY KEY,
    source_url      TEXT NOT NULL,
    list_name       TEXT NOT NULL DEFAULT 'SDN',
    publish_date    TEXT,
    xml_record_count INTEGER,
    rows_loaded     INTEGER,
    vessel_count    INTEGER,
    ingested_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def ddl_for(prefix: str, list_name: str) -> str:
    # No CREATE OR REPLACE VIEW: live ofac_sdn_vessel column order differs from
    # ofac_cons_vessel; REPLACE fails when renaming columns. Views already exist;
    # replace_tables refreshes rows via TRUNCATE+INSERT only.
    return (
        INGEST_RUN_DDL
        + f"""
CREATE TABLE IF NOT EXISTS {prefix}_entry (
    uid                 INTEGER PRIMARY KEY,
    sdn_type            TEXT NOT NULL,
    last_name           TEXT,
    first_name          TEXT,
    title               TEXT,
    remarks             TEXT,
    programs            TEXT[],
    vessel_call_sign    TEXT,
    vessel_type         TEXT,
    vessel_flag         TEXT,
    vessel_owner        TEXT,
    tonnage             TEXT,
    gross_registered_tonnage TEXT,
    imo                 TEXT,
    mmsi                TEXT,
    list_name           TEXT NOT NULL DEFAULT '{list_name}',
    publish_date        TEXT,
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE {prefix}_entry ADD COLUMN IF NOT EXISTS imo TEXT;
ALTER TABLE {prefix}_entry ADD COLUMN IF NOT EXISTS mmsi TEXT;

CREATE TABLE IF NOT EXISTS {prefix}_aka (
    uid             INTEGER NOT NULL REFERENCES {prefix}_entry(uid) ON DELETE CASCADE,
    aka_uid         INTEGER,
    aka_type        TEXT,
    category        TEXT,
    last_name       TEXT,
    first_name      TEXT
);

CREATE TABLE IF NOT EXISTS {prefix}_identifier (
    uid             INTEGER NOT NULL REFERENCES {prefix}_entry(uid) ON DELETE CASCADE,
    id_uid          INTEGER,
    id_type         TEXT,
    id_number       TEXT,
    id_country      TEXT
);

CREATE INDEX IF NOT EXISTS idx_{prefix}_entry_type ON {prefix}_entry (sdn_type);
CREATE INDEX IF NOT EXISTS idx_{prefix}_entry_last_name ON {prefix}_entry (last_name);
CREATE INDEX IF NOT EXISTS idx_{prefix}_entry_imo ON {prefix}_entry (imo);
CREATE INDEX IF NOT EXISTS idx_{prefix}_entry_mmsi ON {prefix}_entry (mmsi);
CREATE INDEX IF NOT EXISTS idx_{prefix}_aka_last_name ON {prefix}_aka (last_name);
CREATE INDEX IF NOT EXISTS idx_{prefix}_id_type_number ON {prefix}_identifier (id_type, id_number);
CREATE INDEX IF NOT EXISTS idx_{prefix}_id_number ON {prefix}_identifier (id_number)
"""
    )


def get_engine():
    from sqlalchemy import create_engine

    return create_engine(DATABASE_URL, pool_size=2, max_overflow=2, pool_timeout=30)


class TruncatedDownloadError(OSError):
    """The transfer was shorter than Content-Length, or the XML is under min_bytes."""


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code <= 599
    if isinstance(exc, urllib.error.URLError):
        return True
    return isinstance(exc, (TimeoutError, http.client.IncompleteRead, zipfile.BadZipFile, OSError))


def _content_length(headers) -> int | None:
    raw = headers.get("Content-Length") if headers is not None else None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text.isdigit():
        return None
    return int(text)


def _payload_is_zip(url: str, part: Path) -> bool:
    path = url.split("?", 1)[0].lower()
    if path.endswith(".zip"):
        return True
    return zipfile.is_zipfile(part)


def _read_body(resp, part: Path, expected: int | None) -> int:
    got = 0
    with part.open("wb") as out:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            out.write(chunk)
            got += len(chunk)
    if expected is not None and got != expected:
        raise TruncatedDownloadError(
            f"truncated download: got {got} bytes, Content-Length {expected}"
        )
    return got


def _accept_plain_xml(part: Path, dest: Path, min_bytes: int) -> int:
    size = part.stat().st_size
    if size < min_bytes:
        raise TruncatedDownloadError(
            f"Downloaded file is too small ({size} bytes); URL may have changed"
        )
    os.replace(part, dest)
    return size


def _accept_zip(part: Path, dest: Path, min_bytes: int) -> tuple[int, int]:
    extract = Path(str(dest) + ".extract")
    compressed = part.stat().st_size
    try:
        with zipfile.ZipFile(part) as archive:
            bad = archive.testzip()
            if bad is not None:
                raise zipfile.BadZipFile(f"corrupt zip member {bad}")
            members = [
                info
                for info in archive.infolist()
                if not info.is_dir() and info.filename.lower().endswith(".xml")
            ]
            if len(members) != 1:
                names = [info.filename for info in members]
                raise RuntimeError(f"expected one XML member in the zip, found {names}")
            with archive.open(members[0]) as src, extract.open("wb") as out:
                shutil.copyfileobj(src, out)
        size = extract.stat().st_size
        if size < min_bytes:
            raise TruncatedDownloadError(
                f"Extracted XML is too small ({size} bytes); URL may have changed"
            )
        os.replace(extract, dest)
        return compressed, size
    finally:
        part.unlink(missing_ok=True)
        extract.unlink(missing_ok=True)


def download_xml(
    url: str,
    dest: Path,
    min_bytes: int,
    *,
    retries: int = DEFAULT_RETRIES,
    timeout: float = DEFAULT_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Download official XML or a zip that contains one XML file.

    Each attempt writes `<dest>.part` and removes it on failure. A short
    Content-Length, a bad zip, or a stall is retried. HTTP 400 and 404 are not.
    """
    if retries < 1:
        raise ValueError("retries must be at least 1")
    part = Path(str(dest) + ".part")
    last_error: BaseException | None = None
    for attempt in range(1, retries + 1):
        part.unlink(missing_ok=True)
        started = time.monotonic()
        try:
            logging.info(
                "Downloading %s (attempt %s/%s, timeout %ss)",
                url,
                attempt,
                retries,
                timeout,
            )
            req = Request(url, headers={"User-Agent": USER_AGENT})
            with urlopen(req, timeout=timeout) as resp:
                expected = _content_length(resp.headers)
                _read_body(resp, part, expected)
            elapsed = time.monotonic() - started
            if _payload_is_zip(url, part):
                compressed, size = _accept_zip(part, dest, min_bytes)
                logging.info(
                    "Saved %s from zip (%s bytes compressed, %s bytes xml, %.1fs)",
                    dest,
                    compressed,
                    size,
                    elapsed,
                )
            else:
                size = _accept_plain_xml(part, dest, min_bytes)
                logging.info("Saved %s (%s bytes in %.1fs)", dest, size, elapsed)
            return
        except Exception as exc:
            part.unlink(missing_ok=True)
            Path(str(dest) + ".extract").unlink(missing_ok=True)
            last_error = exc
            if not _retryable(exc) or attempt >= retries:
                raise
            wait = RETRY_BACKOFF_S[min(attempt - 1, len(RETRY_BACKOFF_S) - 1)]
            logging.warning(
                "Download attempt %s/%s failed: %s; retrying in %ss",
                attempt,
                retries,
                exc,
                wait,
            )
            sleep(wait)
    if last_error is not None:
        raise last_error


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1]


def _child(el: ET.Element, tag: str) -> ET.Element | None:
    return el.find(f"{{*}}{tag}")


def _child_text(el: ET.Element, tag: str) -> str | None:
    child = _child(el, tag)
    if child is None or child.text is None:
        return None
    value = child.text.strip()
    return value or None


def parse_ofac_xml(path: Path) -> tuple[str | None, int | None, list[dict[str, Any]]]:
    """Return (publish_date, xml_record_count, entries). Uses iterparse for Linux memory."""
    publish_date: str | None = None
    xml_record_count: int | None = None
    entries: list[dict[str, Any]] = []

    for _event, elem in ET.iterparse(path, events=("end",)):
        tag = _local(elem.tag)
        if tag == "publshInformation":
            publish_date = _child_text(elem, "Publish_Date")
            count_text = _child_text(elem, "Record_Count")
            if count_text and count_text.isdigit():
                xml_record_count = int(count_text)
            elem.clear()
            continue

        if tag != "sdnEntry":
            continue

        vessel = _child(elem, "vesselInfo")
        programs = [
            p.text.strip()
            for p in elem.findall("{*}programList/{*}program")
            if p.text
        ]

        akas = []
        for aka in elem.findall("{*}akaList/{*}aka"):
            akas.append(
                {
                    "aka_uid": _child_text(aka, "uid"),
                    "aka_type": _child_text(aka, "type"),
                    "category": _child_text(aka, "category"),
                    "last_name": _child_text(aka, "lastName"),
                    "first_name": _child_text(aka, "firstName"),
                }
            )

        ids = []
        for ident in elem.findall("{*}idList/{*}id"):
            ids.append(
                {
                    "id_uid": _child_text(ident, "uid"),
                    "id_type": _child_text(ident, "idType"),
                    "id_number": _child_text(ident, "idNumber"),
                    "id_country": _child_text(ident, "idCountry"),
                }
            )

        entries.append(
            {
                "uid": int(_child_text(elem, "uid") or 0),
                "sdn_type": _child_text(elem, "sdnType") or "Unknown",
                "last_name": _child_text(elem, "lastName"),
                "first_name": _child_text(elem, "firstName"),
                "title": _child_text(elem, "title"),
                "remarks": _child_text(elem, "remarks"),
                "programs": programs,
                "vessel_call_sign": _child_text(vessel, "callSign") if vessel is not None else None,
                "vessel_type": _child_text(vessel, "vesselType") if vessel is not None else None,
                "vessel_flag": _child_text(vessel, "vesselFlag") if vessel is not None else None,
                "vessel_owner": _child_text(vessel, "vesselOwner") if vessel is not None else None,
                "tonnage": _child_text(vessel, "tonnage") if vessel is not None else None,
                "gross_registered_tonnage": (
                    _child_text(vessel, "grossRegisteredTonnage") if vessel is not None else None
                ),
                "imo": extract_imo(ids),
                "mmsi": extract_mmsi(ids),
                "akas": akas,
                "ids": ids,
            }
        )
        elem.clear()

    if not entries:
        raise RuntimeError("No sdnEntry records parsed — XML schema may have changed")

    logging.info(
        "Parsed %s entries (publish_date=%s xml_record_count=%s)",
        len(entries),
        publish_date,
        xml_record_count,
    )
    return publish_date, xml_record_count, entries


def _to_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def extract_imo(ids: list[dict[str, Any]]) -> str | None:
    """IMO is almost never idType=IMO; it is 'Vessel Registration Identification'."""
    for ident in ids:
        id_type = ident.get("id_type") or ""
        number = ident.get("id_number") or ""
        type_l = id_type.lower()
        if "imo" in type_l or type_l == "vessel registration identification" or number.upper().startswith("IMO"):
            match = IMO_IN_TEXT.search(number)
            if match:
                return match.group(1)
    return None


def extract_mmsi(ids: list[dict[str, Any]]) -> str | None:
    for ident in ids:
        id_type = ident.get("id_type") or ""
        if "mmsi" in id_type.lower():
            number = (ident.get("id_number") or "").strip()
            return number or None
    return None


def apply_ddl(conn, ddl: str) -> None:
    from sqlalchemy import text

    for stmt in ddl.split(";"):
        stmt = stmt.strip()
        if not stmt:
            continue
        # Ignore comment-only chunks left after splitting on ';'
        actionable = "\n".join(
            line for line in stmt.splitlines() if line.strip() and not line.strip().startswith("--")
        )
        if actionable.strip():
            conn.execute(text(stmt))


def replace_tables(
    engine,
    entries: list[dict[str, Any]],
    cfg: dict[str, Any],
    source_url: str,
    publish_date: str | None,
    xml_record_count: int | None,
) -> dict[str, int]:
    from sqlalchemy import text

    prefix = cfg["prefix"]
    list_name = cfg["list_name"]
    vessel_count = sum(1 for e in entries if e["sdn_type"] == "Vessel")
    ingested_at = datetime.now(timezone.utc)

    entry_rows = [
        {
            "uid": e["uid"],
            "sdn_type": e["sdn_type"],
            "last_name": e["last_name"],
            "first_name": e["first_name"],
            "title": e["title"],
            "remarks": e["remarks"],
            "programs": e["programs"] or None,
            "vessel_call_sign": e["vessel_call_sign"],
            "vessel_type": e["vessel_type"],
            "vessel_flag": e["vessel_flag"],
            "vessel_owner": e["vessel_owner"],
            "tonnage": e["tonnage"],
            "gross_registered_tonnage": e["gross_registered_tonnage"],
            "imo": e["imo"],
            "mmsi": e["mmsi"],
            "list_name": list_name,
            "publish_date": publish_date,
            "ingested_at": ingested_at,
        }
        for e in entries
        if e["uid"]
    ]

    aka_rows = []
    id_rows = []
    for e in entries:
        if not e["uid"]:
            continue
        for aka in e["akas"]:
            aka_rows.append(
                {
                    "uid": e["uid"],
                    "aka_uid": _to_int(aka["aka_uid"]),
                    "aka_type": aka["aka_type"],
                    "category": aka["category"],
                    "last_name": aka["last_name"],
                    "first_name": aka["first_name"],
                }
            )
        for ident in e["ids"]:
            if not ident["id_number"]:
                continue
            id_rows.append(
                {
                    "uid": e["uid"],
                    "id_uid": _to_int(ident["id_uid"]),
                    "id_type": ident["id_type"],
                    "id_number": ident["id_number"],
                    "id_country": ident["id_country"],
                }
            )

    with engine.begin() as conn:
        apply_ddl(conn, ddl_for(prefix, list_name))
        conn.execute(text(f"TRUNCATE {prefix}_aka, {prefix}_identifier, {prefix}_entry"))

        conn.execute(
            text(
                f"""
                INSERT INTO {prefix}_entry (
                    uid, sdn_type, last_name, first_name, title, remarks, programs,
                    vessel_call_sign, vessel_type, vessel_flag, vessel_owner,
                    tonnage, gross_registered_tonnage, imo, mmsi, list_name,
                    publish_date, ingested_at
                ) VALUES (
                    :uid, :sdn_type, :last_name, :first_name, :title, :remarks, :programs,
                    :vessel_call_sign, :vessel_type, :vessel_flag, :vessel_owner,
                    :tonnage, :gross_registered_tonnage, :imo, :mmsi, :list_name,
                    :publish_date, :ingested_at
                )
                """
            ),
            entry_rows,
        )

        if aka_rows:
            conn.execute(
                text(
                    f"""
                    INSERT INTO {prefix}_aka (
                        uid, aka_uid, aka_type, category, last_name, first_name
                    ) VALUES (
                        :uid, :aka_uid, :aka_type, :category, :last_name, :first_name
                    )
                    """
                ),
                aka_rows,
            )

        if id_rows:
            conn.execute(
                text(
                    f"""
                    INSERT INTO {prefix}_identifier (
                        uid, id_uid, id_type, id_number, id_country
                    ) VALUES (
                        :uid, :id_uid, :id_type, :id_number, :id_country
                    )
                    """
                ),
                id_rows,
            )

        conn.execute(
            text(
                """
                INSERT INTO ofac_ingest_run (
                    source_url, list_name, publish_date, xml_record_count,
                    rows_loaded, vessel_count
                ) VALUES (
                    :source_url, :list_name, :publish_date, :xml_record_count,
                    :rows_loaded, :vessel_count
                )
                """
            ),
            {
                "source_url": source_url,
                "list_name": list_name,
                "publish_date": publish_date,
                "xml_record_count": xml_record_count,
                "rows_loaded": len(entry_rows),
                "vessel_count": vessel_count,
            },
        )

    return {
        "rows_loaded": len(entry_rows),
        "aka_rows": len(aka_rows),
        "id_rows": len(id_rows),
        "vessel_count": vessel_count,
    }


def is_unchanged(
    cfg: dict[str, Any],
    publish_date: str | None,
    entry_count: int,
) -> bool:
    """Return True when pnav already holds this publish date and entry count."""
    from sqlalchemy import create_engine, text

    if not publish_date:
        return False

    prefix = cfg["prefix"]
    query_engine = create_engine(
        DATABASE_URL,
        connect_args={
            "options": (
                "-c statement_timeout=5000 -c lock_timeout=5000 "
                "-c default_transaction_read_only=on"
            ),
            "connect_timeout": 5,
        },
    )
    try:
        with query_engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            exists = conn.execute(
                text(
                    "SELECT to_regclass(:entry) IS NOT NULL "
                    "AND to_regclass('ofac_ingest_run') IS NOT NULL"
                ),
                {"entry": f"{prefix}_entry"},
            ).scalar()
            if not exists:
                return False
            row = conn.execute(
                text(
                    f"""
                    SELECT e.entry_count, e.min_date, e.max_date, e.dated_count,
                           r.publish_date, r.rows_loaded
                    FROM (
                        SELECT count(*) AS entry_count,
                               min(publish_date) AS min_date,
                               max(publish_date) AS max_date,
                               count(publish_date) AS dated_count
                        FROM {prefix}_entry
                    ) AS e
                    LEFT JOIN LATERAL (
                        SELECT publish_date, rows_loaded
                        FROM ofac_ingest_run
                        WHERE list_name = :list_name
                        ORDER BY id DESC
                        LIMIT 1
                    ) AS r ON true
                    """
                ),
                {"list_name": cfg["list_name"]},
            ).fetchone()
            conn.rollback()
    finally:
        query_engine.dispose()

    if not row:
        return False
    target = str(publish_date).strip()
    return (
        row[0] == entry_count
        and row[3] == entry_count
        and row[1] is not None
        and row[2] is not None
        and str(row[1]).strip() == target
        and str(row[2]).strip() == target
        and row[4] is not None
        and str(row[4]).strip() == target
        and row[5] == entry_count
    )


def ingest_one_list(
    cfg: dict[str, Any],
    *,
    xml_path: Path | None,
    keep_xml: Path | None,
    dry_run: bool,
    url_override: str | None,
    tmp_dir: Path,
    retries: int = DEFAULT_RETRIES,
    timeout: float = DEFAULT_TIMEOUT_S,
    force: bool = False,
) -> int:
    url = url_override or cfg["url"]
    local_xml = xml_path
    downloaded = False

    if local_xml is None:
        local_xml = tmp_dir / cfg["xml_filename"]
        download_xml(url, local_xml, cfg["min_bytes"], retries=retries, timeout=timeout)
        downloaded = True
        if keep_xml:
            keep_xml.parent.mkdir(parents=True, exist_ok=True)
            keep_xml.write_bytes(local_xml.read_bytes())
            logging.info("Kept XML copy at %s", keep_xml)

    publish_date, xml_record_count, entries = parse_ofac_xml(local_xml)
    vessel_count = sum(1 for e in entries if e["sdn_type"] == "Vessel")
    imo_count = sum(1 for e in entries if e["sdn_type"] == "Vessel" and e["imo"])
    mmsi_count = sum(1 for e in entries if e["sdn_type"] == "Vessel" and e["mmsi"])
    logging.info(
        "%s parsed vessels=%s with_imo=%s with_mmsi=%s",
        cfg["list_name"],
        vessel_count,
        imo_count,
        mmsi_count,
    )
    if dry_run:
        logging.info("Dry run: not writing %s to pnav", cfg["list_name"])
        return 0

    entry_count = sum(1 for e in entries if e["uid"])
    if not force and is_unchanged(cfg, publish_date, entry_count):
        logging.info(
            "%s unchanged (publish_date=%s, entries=%s); skip reload",
            cfg["list_name"],
            publish_date,
            entry_count,
        )
        if downloaded:
            local_xml.unlink(missing_ok=True)
        return 0
    if force:
        logging.info("%s --force: reloading pnav", cfg["list_name"])

    engine = get_engine()
    stats = replace_tables(engine, entries, cfg, url, publish_date, xml_record_count)
    logging.info(
        "Loaded %s into pnav: entries=%s vessels=%s akas=%s ids=%s publish_date=%s",
        cfg["list_name"],
        stats["rows_loaded"],
        stats["vessel_count"],
        stats["aka_rows"],
        stats["id_rows"],
        publish_date,
    )
    logging.info(
        "Query: SELECT * FROM %s_vessel LIMIT 20;",
        cfg["prefix"],
    )
    if downloaded:
        local_xml.unlink(missing_ok=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest official OFAC SDN and/or consolidated non-SDN XML into pnav"
    )
    parser.add_argument(
        "--list",
        choices=("sdn", "cons", "both"),
        default="sdn",
        help="Which OFAC file to load (default: sdn)",
    )
    parser.add_argument("--url", default=None, help="Override the official XML URL")
    parser.add_argument("--xml", type=Path, help="Use a local XML file instead of downloading")
    parser.add_argument("--keep-xml", type=Path, help="Copy downloaded XML to this path")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Download and parse only; do not write to Postgres",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reload pnav even when publish_date and entry count are unchanged",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"Download attempts before giving up (default: {DEFAULT_RETRIES})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Socket timeout in seconds for each attempt (default: {DEFAULT_TIMEOUT_S})",
    )
    args = parser.parse_args(argv)
    if args.retries < 1:
        logging.error("--retries must be at least 1")
        return 2
    if args.timeout <= 0:
        logging.error("--timeout must be greater than 0")
        return 2

    keys = ("sdn", "cons") if args.list == "both" else (args.list,)
    if args.xml is not None and args.list == "both":
        logging.error("--xml cannot be used with --list both")
        return 2
    if args.url is not None and args.list == "both":
        logging.error("--url cannot be used with --list both")
        return 2

    tmp_dir = Path(tempfile.mkdtemp(prefix="ofac_ingest_"))
    try:
        for key in keys:
            ingest_one_list(
                LISTS[key],
                xml_path=args.xml,
                keep_xml=args.keep_xml,
                dry_run=args.dry_run,
                url_override=args.url,
                tmp_dir=tmp_dir,
                retries=args.retries,
                timeout=args.timeout,
                force=args.force,
            )
        return 0
    except Exception:
        logging.exception("OFAC ingest failed")
        return 1
    finally:
        for leftover in tmp_dir.glob("*"):
            leftover.unlink(missing_ok=True)
        tmp_dir.rmdir()


if __name__ == "__main__":
    sys.exit(main())
