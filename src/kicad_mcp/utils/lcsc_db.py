"""jlcparts SQLite management — download, build, and query the LCSC/JLCPCB component catalog.

Data source: yaqwsx/jlcparts JSONL shards hosted at https://yaqwsx.github.io/jlcparts/data/
We download the JSONL shards and build a lean local SQLite (no img/url/extra columns).
The local DB is stored at ~/.cache/kicad-mcp/jlcparts.db with a companion metadata file.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import logging
import os
import re
import sqlite3
from contextlib import ExitStack
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

logger = logging.getLogger(__name__)

JLCPARTS_BASE_URL = "https://yaqwsx.github.io/jlcparts/data"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "kicad-mcp"
DB_PATH = CACHE_DIR / "jlcparts.db"
META_PATH = CACHE_DIR / "jlcparts_meta.json"

SCHEMA_VERSION = 2  # v2 adds the parametric `attributes` column
# Only the columns a query strictly requires; `attributes` is intentionally
# omitted so a v1 snapshot still validates (it just yields {} parametrics until
# the next refresh) rather than forcing a re-download.
EXPECTED_COLUMNS = {"lcsc", "mfr", "manufacturer", "package", "joints",
                    "assembly_tier", "description", "datasheet", "stock", "price"}

_FOOTPRINT_MAP_PATH = Path(__file__).parent.parent / "data" / "lcsc_footprint_mapping.yaml"
_footprint_map_cache: dict[str, Any] | None = None

_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def _load_footprint_map() -> dict[str, Any]:
    global _footprint_map_cache
    if _footprint_map_cache is None:
        with open(_FOOTPRINT_MAP_PATH) as f:
            _footprint_map_cache = yaml.safe_load(f)
    return _footprint_map_cache


def _passive_family(description: str) -> str:
    """Determine passive component family from description text."""
    desc = description.lower()
    if any(w in desc for w in ("capacitor", " cap ", "ceramic", "electrolytic", "tantalum", " uf ", " nf ", " pf ")):
        return "capacitor"
    if any(w in desc for w in ("inductor", "choke", "ferrite", "ferrite bead", " uh ", " nh ")):
        return "inductor"
    return "resistor"


def resolve_footprint(package: str, description: str = "") -> str | None:
    """Map an LCSC package string to a KiCad footprint path."""
    fmap = _load_footprint_map()
    entry = fmap.get(package)
    if entry is None:
        return None
    if isinstance(entry, str):
        return entry
    # Multi-family passive entry
    family = _passive_family(description)
    result = entry.get(family) or entry.get("default")
    return str(result) if result is not None else None


def _normalize_pkg(pkg: str) -> str:
    """Strip spaces, uppercase for comparison."""
    return pkg.strip().upper()


def _score_package(requested: str | None, available: str) -> float:
    """Score package match: 1.0 exact, 0.7 same family, 0.0 different."""
    if requested is None:
        return 1.0
    req = _normalize_pkg(requested)
    avail = _normalize_pkg(available)
    # Exact (including hyphen-normalized)
    if req == avail:
        return 1.0
    req_dehyph = req.replace("-", "").replace(" ", "")
    avail_dehyph = avail.replace("-", "").replace(" ", "")
    if req_dehyph == avail_dehyph:
        return 1.0
    # Family: longer is shorter + "-" + purely-numeric suffix
    short, long_ = (req, avail) if len(req) < len(avail) else (avail, req)
    if long_.startswith(short + "-"):
        suffix = long_[len(short) + 1:]
        if re.match(r"^\d+$", suffix):
            return 0.7
    # Family for dehyphenated forms
    short_d, long_d = (req_dehyph, avail_dehyph) if len(req_dehyph) < len(avail_dehyph) else (avail_dehyph, req_dehyph)
    if long_d.startswith(short_d) and re.match(r"^\d+$", long_d[len(short_d):]):
        return 0.7
    return 0.0


# Assembly tier scoring table  [requested][available]
#
# "extended" means "any tier is acceptable, no preference" — the SAME semantics
# the SQL pre-filter applies (it adds no tier WHERE clause for 'extended'). It
# must therefore score every tier 1.0, exactly like 'any'. The old row penalized
# basic parts (0.8) and build_deviations then mislabeled them as "adds JLCPCB
# assembly fee" — the opposite of reality (basic is the cheaper, fee-free tier),
# silently demoting the better parts a user requesting 'extended' actually wants.
_TIER_SCORES: dict[str, dict[str, float]] = {
    "basic":    {"basic": 1.0, "preferred": 0.5, "extended": 0.5},
    "extended": {"basic": 1.0, "preferred": 1.0, "extended": 1.0},
    "preferred":{"basic": 0.7, "preferred": 1.0, "extended": 0.7},
    "any":      {"basic": 1.0, "preferred": 1.0, "extended": 1.0},
}


def score_tier(requested: str, available: str | None) -> float:
    """Score assembly tier match."""
    avail = (available or "extended").lower()
    row = _TIER_SCORES.get(requested.lower())
    if row is None:
        return 1.0  # unknown requested tier → no penalty
    return row.get(avail, 0.5)


def score_stock(stock: int) -> float:
    """Score stock level."""
    if stock >= 1000:
        return 1.0
    if stock >= 100:
        return 0.7
    if stock >= 1:
        return 0.3
    return 0.0


def _description_score(query_keywords: list[str], description: str) -> float:
    """Fraction of query keywords present in description (case-insensitive)."""
    if not query_keywords:
        return 1.0
    desc_lower = description.lower()
    matched = sum(1 for kw in query_keywords if kw in desc_lower)
    return matched / len(query_keywords)


def score_candidate(
    row: dict[str, Any],
    query_keywords: list[str],
    requested_package: str | None,
    requested_tier: str,
    footprint_path: str | None,
) -> float:
    """Compute weighted match score (0.0–1.0) for a candidate row."""
    desc_score = _description_score(query_keywords, row.get("description") or "")
    pkg_score = _score_package(requested_package, row.get("package") or "")
    tier_score = score_tier(requested_tier, row.get("assembly_tier"))
    stk_score = score_stock(row.get("stock") or 0)
    fp_score = 1.0 if footprint_path else 0.5

    return (
        0.40 * desc_score
        + 0.25 * pkg_score
        + 0.15 * tier_score
        + 0.10 * stk_score
        + 0.10 * fp_score
    )


def build_deviations(
    row: dict[str, Any],
    requested_package: str | None,
    requested_tier: str,
    footprint_path: str | None,
) -> list[str]:
    """Build human-readable deviation list for a candidate."""
    devs: list[str] = []
    if requested_package:
        pkg_s = _score_package(requested_package, row.get("package") or "")
        if pkg_s < 1.0:
            devs.append(f"package: {row.get('package')!r} (requested {requested_package!r})")
    tier = (row.get("assembly_tier") or "extended").lower()
    t_score = score_tier(requested_tier, tier)
    if requested_tier != "any" and t_score < 1.0:
        note = " — adds JLCPCB assembly fee" if tier in ("extended", "preferred") else ""
        devs.append(f"assembly_tier: {tier!r} (requested {requested_tier!r}){note}")
    stock = row.get("stock") or 0
    s_score = score_stock(stock)
    if s_score < 0.7:
        devs.append(f"stock: {stock} (low; consider alternates)")
    if not footprint_path:
        devs.append(f"kicad_footprint_path: no mapping for {row.get('package')!r}; assign manually")
    return devs


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _fetch_url(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data: bytes = resp.read()
        return data


def _fetch_gzip(url: str) -> bytes:
    """Fetch gzip-compressed resource and return decompressed bytes."""
    data = _fetch_url(url)
    return gzip.decompress(data)


# ---------------------------------------------------------------------------
# Database build
# ---------------------------------------------------------------------------

def _db_connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path if path is not None else DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS components (
            lcsc      TEXT PRIMARY KEY,
            mfr       TEXT,
            manufacturer TEXT,
            package   TEXT,
            joints    INTEGER,
            assembly_tier TEXT CHECK(assembly_tier IN ('basic','preferred','extended')),
            description TEXT,
            datasheet TEXT,
            stock     INTEGER,
            price     TEXT,
            attributes TEXT      -- JSON dict of parametric attributes
        );
        CREATE INDEX IF NOT EXISTS idx_components_package ON components(package);
        CREATE INDEX IF NOT EXISTS idx_components_tier    ON components(assembly_tier);
        CREATE INDEX IF NOT EXISTS idx_components_stock   ON components(stock);
        CREATE VIRTUAL TABLE IF NOT EXISTS components_fts
            USING fts5(lcsc, description, content=components, content_rowid=rowid);
    """)
    _migrate_components_columns(conn)
    conn.commit()


def _migrate_components_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after v1 to a pre-existing ``components`` table.

    ``CREATE TABLE IF NOT EXISTS`` is a no-op against an old table, so a DB
    built by an earlier release (schema v1: no ``attributes``) kept its old
    shape while the insert path wrote the new column -> "table components has
    no column named attributes". ALTER ... ADD COLUMN is cheap in SQLite (no
    table rewrite) and existing rows read back NULL, which the query layer
    already treats as {}.
    """
    present = {r[1] for r in conn.execute("PRAGMA table_info(components)").fetchall()}
    if "attributes" not in present:
        conn.execute("ALTER TABLE components ADD COLUMN attributes TEXT")


def _validate_schema(conn: sqlite3.Connection) -> None:
    """Raise if expected columns are missing (schema drift guard)."""
    row = conn.execute("PRAGMA table_info(components)").fetchall()
    present = {r["name"] for r in row}
    missing = EXPECTED_COLUMNS - present
    if missing:
        raise RuntimeError(
            f"jlcparts_schema_mismatch: columns missing from local DB: {sorted(missing)}"
        )


def _decode_attributes(
    attr_indices: list[int], lut: list[list],
    drops: Optional[dict[str, int]] = None,
) -> dict[str, str]:
    """Decode a row's LUT attribute indices into a flat name->value dict.

    Single source of truth for the LUT walk. Takes each attribute's primary
    value's first element (the displayed value). First occurrence wins on a
    duplicate attribute name, matching the prior short-circuit decoders. This
    is the full parametric-attribute capture: nothing the LUT resolves is
    dropped.

    A malformed LUT entry (bad index, wrong shape, wrong types) is silently
    skipped by necessity -- there's no value to recover -- but that used to be
    invisible: no counter anywhere recorded that it happened. If `drops` is
    given, every skip increments ``drops["bad_attr_index"]`` (auto-vivified),
    matching the counting convention _decode_shard_rows already uses for
    row-level drops.
    """
    out: dict[str, str] = {}
    for idx in attr_indices:
        if not isinstance(idx, int) or idx < 0 or idx >= len(lut):
            if drops is not None:
                drops["bad_attr_index"] = drops.get("bad_attr_index", 0) + 1
            continue
        entry = lut[idx]
        if not isinstance(entry, list) or len(entry) < 2:
            if drops is not None:
                drops["bad_attr_index"] = drops.get("bad_attr_index", 0) + 1
            continue
        name, data = entry[0], entry[1]
        if not isinstance(name, str) or not isinstance(data, dict):
            if drops is not None:
                drops["bad_attr_index"] = drops.get("bad_attr_index", 0) + 1
            continue
        values = data.get("values", {})
        primary = data.get("primary", "default")
        val_entry = values.get(primary)
        if isinstance(val_entry, list) and val_entry and val_entry[0] is not None:
            out.setdefault(name, str(val_entry[0]))
    return out


def _tier_from_attributes(
    attr_indices: list[int], lut: list[list],
    drops: Optional[dict[str, int]] = None,
) -> str:
    """Derive assembly_tier from resolved LUT attributes.

    Scans attr_indices independently of _decode_attributes (priority here is
    strict INDEX order across both matched attribute names, not a
    first-occurrence-per-name map), so a malformed entry is counted under its
    own key -- ``drops["bad_tier_index"]``, not ``"bad_attr_index"`` -- rather
    than conflating two different scans' skip counts into one number.
    """
    for idx in attr_indices:
        # Same guards as _decode_attributes: a float index passes a bare
        # `>= len(lut)` check but raises TypeError on lut[idx]; a negative index
        # silently reads the wrong entry. Either aborts/poisons the DB build.
        if not isinstance(idx, int) or idx < 0 or idx >= len(lut):
            if drops is not None:
                drops["bad_tier_index"] = drops.get("bad_tier_index", 0) + 1
            continue
        entry = lut[idx]
        if not isinstance(entry, list) or len(entry) < 2:
            if drops is not None:
                drops["bad_tier_index"] = drops.get("bad_tier_index", 0) + 1
            continue
        name = entry[0]
        data = entry[1]
        if not isinstance(data, dict):
            if drops is not None:
                drops["bad_tier_index"] = drops.get("bad_tier_index", 0) + 1
            continue
        values = data.get("values", {})
        primary = data.get("primary", "default")
        # `values.get(primary, [None])[0]` IndexErrors when the value is an
        # empty list `[]` (the [None] default only applies to a MISSING key, not
        # an empty one) — one such component would abort the entire DB build.
        val_entry_raw = values.get(primary)
        val_entry = (
            val_entry_raw[0]
            if isinstance(val_entry_raw, list) and val_entry_raw and val_entry_raw[0] is not None
            else None
        )
        if name == "Basic/Extended":
            if isinstance(val_entry, str):
                v = val_entry.lower()
                if v == "basic":
                    return "basic"
                if v == "preferred":
                    return "preferred"
                if v == "extended":
                    # A recognized value, not drift: live snapshots carry the
                    # literal "Extended" for ~2/3 of the catalog. Counting it
                    # as unrecognized made every refresh report ~390k phantom
                    # "dropped" rows (rows_dropped in the metadata).
                    return "extended"
            # The "Basic/Extended" tier attribute IS present, but its value
            # is missing/malformed or a string neither "basic" nor
            # "preferred" (a typo, a new JLCPCB tier not yet mapped here) --
            # this fell through to the same "extended" default as a
            # component with NO tier attribute at all, indistinguishable
            # with no counter. finding #4 of the 2026-09-23 full review's
            # Phase 1 pass.
            if drops is not None:
                drops["unrecognized_tier_value"] = drops.get("unrecognized_tier_value", 0) + 1
        if name in ("JLCPCB Best Choice Part", "Preferred Part") and isinstance(val_entry, str):
            if val_entry.lower() in ("yes", "true", "preferred"):
                return "preferred"
    return "extended"


def _package_from_attributes(attr_indices: list[int], lut: list[list]) -> str:
    """Extract package string from LUT attributes (consumes _decode_attributes)."""
    return _decode_attributes(attr_indices, lut).get("Package", "")


def _manufacturer_from_attributes(attr_indices: list[int], lut: list[list]) -> str:
    """Extract manufacturer name from LUT attributes (consumes _decode_attributes)."""
    return _decode_attributes(attr_indices, lut).get("Manufacturer", "")


def _parse_price(
    price_raw: Any, drops: Optional[dict[str, int]] = None,
) -> list[dict]:
    """Normalize price to [{qFrom, qTo, price}] list.

    Malformed price JSON used to be swallowed by a bare `except Exception`
    with no counter -- a component would silently get an empty price list
    and nothing anywhere recorded that it happened. `json.loads` on a `str`
    input can only raise `json.JSONDecodeError`; catch that specifically
    (not `Exception`) and, if `drops` is given, increment
    ``drops["bad_price"]`` (auto-vivified).
    """
    if not price_raw:
        return []
    if isinstance(price_raw, list):
        return list(price_raw)
    if isinstance(price_raw, str):
        try:
            parsed = json.loads(price_raw)
            return list(parsed) if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            if drops is not None:
                drops["bad_price"] = drops.get("bad_price", 0) + 1
            return []
    return []


def _decode_shard_rows(
    data_lines: list[str],
    col_map: dict[str, int],
    lut: list[list],
) -> tuple[list[tuple], dict[str, int]]:
    """Decode one shard's data lines into INSERT tuples + a drop counter.

    Pure (no I/O) so the row-level drop accounting is unit-testable. Every
    dropped ROW is counted by reason; none are silently skipped. Row-drop
    reasons (sum to roughly len(data_lines) - len(batch), modulo blank lines):
      bad_json — line is not valid JSON
      not_list — row is JSON but not the expected positional list
      no_lcsc  — row lacks the LCSC part number (the primary key)

    The same dict also carries FIELD-level degradation counts for rows that
    ARE still included in `batch` (a malformed sub-value, not a reason to
    drop the whole row) -- these do NOT sum against len(batch); they're a
    count of partial-data events within retained rows:
      bad_attr_index — a LUT attribute index was malformed (_decode_attributes)
      bad_tier_index — same, encountered during the separate _tier_from_attributes scan
      bad_price      — the price column wasn't valid JSON (_parse_price)
    """
    batch: list[tuple] = []
    drops = {
        "bad_json": 0, "not_list": 0, "no_lcsc": 0,
        "bad_attr_index": 0, "bad_tier_index": 0, "bad_price": 0,
    }
    for line in data_lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            drops["bad_json"] += 1
            continue
        if not isinstance(row, list):
            drops["not_list"] += 1
            continue

        def get(col: str) -> Any:
            idx = col_map.get(col)
            return row[idx] if idx is not None and idx < len(row) else None

        attr_indices = get("attributes") or []
        if not isinstance(attr_indices, list):
            attr_indices = []

        attributes = _decode_attributes(attr_indices, lut, drops=drops)
        package = attributes.get("Package", "")
        manufacturer = attributes.get("Manufacturer", "")
        assembly_tier = _tier_from_attributes(attr_indices, lut, drops=drops)
        price_list = _parse_price(get("price"), drops=drops)

        lcsc_raw = get("lcsc")
        if lcsc_raw is None:
            drops["no_lcsc"] += 1
            continue
        lcsc = str(lcsc_raw) if str(lcsc_raw).startswith("C") else f"C{lcsc_raw}"

        batch.append((
            lcsc,
            get("mfr") or "",
            manufacturer,
            package,
            get("joints"),
            assembly_tier,
            get("description") or "",
            get("datasheet") or "",
            get("stock") or 0,
            json.dumps(price_list),
            json.dumps(attributes),
        ))
    return batch, drops


def _insert_component_batch(
    conn: sqlite3.Connection,
    batch: list[tuple],
    fname: str,
    drop_counts: dict[str, int],
) -> int:
    """Insert a shard's decoded rows; isolate a single CHECK-constraint
    violation instead of letting it abort the entire batch.

    ``assembly_tier`` has a SQL CHECK constraint on an external categorical
    value; ``executemany``'s own error gives no way to tell WHICH row of the
    batch violated it, and the whole batch used to abort with the exception
    uncaught, losing every other well-formed shard queued behind it. Falls
    back to per-row inserts only on that failure, so exactly the bad row(s)
    are isolated and counted rather than the whole batch failing. Returns
    the number of rows actually inserted.
    """
    insert_sql = """INSERT OR REPLACE INTO components
           (lcsc, mfr, manufacturer, package, joints, assembly_tier,
            description, datasheet, stock, price, attributes)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)"""
    try:
        conn.executemany(insert_sql, batch)
        conn.commit()
        return len(batch)
    except sqlite3.IntegrityError as e:
        conn.rollback()
        logger.warning("Shard %s: batch insert failed (%s); retrying row-by-row", fname, e)
        inserted = 0
        for row in batch:
            try:
                conn.execute(insert_sql, row)
                inserted += 1
            except sqlite3.IntegrityError as row_e:
                drop_counts["integrity_error"] += 1
                logger.warning("Shard %s: dropped row %r: %s", fname, row[0], row_e)
        conn.commit()
        return inserted


def build_db_from_jsonl(
    db_path: Path | None = None,
    meta_path: Path | None = None,
    progress_callback: Any = None,
) -> dict[str, Any]:
    """Download jlcparts JSONL shards and build local SQLite.

    Returns metadata dict with snapshot_date, total_components, etc.
    """
    db_path = db_path if db_path is not None else DB_PATH
    meta_path = meta_path if meta_path is not None else META_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # The live DB is never written to during a refresh: everything is built
    # into a side file and swapped in atomically only once the whole build
    # succeeded and looks sane. A failed/aborted refresh therefore leaves the
    # existing snapshot (and its metadata) exactly as it was.
    building_path = db_path.with_name(db_path.name + ".building")
    _remove_sqlite_files(building_path)  # leftover from a crashed earlier build
    try:
        with ExitStack() as cleanup:
            meta = _build_into(building_path, db_path, meta_path, progress_callback, cleanup)
    except BaseException as e:
        _remove_sqlite_files(building_path)
        if isinstance(e, Exception) and not isinstance(e, RuntimeError):
            # Callers (the lcsc tool) report RuntimeError as a refresh failure
            # with the cached snapshot still usable; anything else (sqlite3
            # errors etc.) used to escape as a raw tool crash.
            raise RuntimeError(
                f"lcsc_refresh_failed: {type(e).__name__}: {e}"
            ) from e
        raise
    return meta


def _remove_sqlite_files(path: Path) -> None:
    """Delete a SQLite file plus its -wal/-shm/-journal companions."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            path.with_name(path.name + suffix).unlink()


def _remove_sqlite_sidecars(path: Path) -> None:
    """Delete only the -wal/-shm/-journal companions of ``path``."""
    for suffix in ("-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            path.with_name(path.name + suffix).unlink()


def _build_into(
    building_path: Path,
    db_path: Path,
    meta_path: Path,
    progress_callback: Any,
    cleanup: ExitStack,
) -> dict[str, Any]:
    """Build the snapshot into ``building_path`` then atomically publish it."""
    # 1. Fetch manifest
    logger.info("Fetching jlcparts manifest...")
    try:
        manifest_data = _fetch_url(f"{JLCPARTS_BASE_URL}/manifest.json")
    except urllib.error.URLError as e:
        raise RuntimeError(f"lcsc_snapshot_unavailable: cannot fetch manifest: {e}") from e
    manifest = json.loads(manifest_data)
    snapshot_date = manifest.get("created", "")[:10]  # ISO-8601 date prefix
    files_dict: dict[str, Any] = manifest.get("files", {})

    # 2. Fetch attributes LUT
    logger.info("Fetching attributes LUT...")
    try:
        lut_data = _fetch_gzip(f"{JLCPARTS_BASE_URL}/attributes-lut.json.gz")
    except Exception as e:
        raise RuntimeError(f"lcsc_snapshot_unavailable: cannot fetch attributes LUT: {e}") from e
    lut: list[list] = json.loads(lut_data)
    logger.info("Loaded attributes LUT with %d entries", len(lut))

    # 3. Build DB (fresh side file: always the current schema, no stale rows)
    conn = _db_connect(building_path)
    # Windows では例外時も一時 DB の削除前に接続を閉じる。
    cleanup.callback(conn.close)
    _create_schema(conn)

    total_inserted = 0
    shards_failed: list[str] = []
    # A plain dict pre-declaring only 4 keys crashed with KeyError the first
    # time `drop_counts[reason] += count` (below) saw ANY of the other
    # reason keys _decode_shard_rows can actually report (bad_attr_index,
    # bad_tier_index, bad_price, unrecognized_tier_value) -- those are real,
    # reachable reasons from a live snapshot, not hypothetical. A defaultdict
    # means a NEW reason key introduced later needs no matching edit here.
    drop_counts: dict[str, int] = defaultdict(int, {
        "bad_json": 0, "not_list": 0, "no_lcsc": 0, "integrity_error": 0,
    })
    shard_files = [fname for fname, info in files_dict.items()
                   if isinstance(info, dict) and info.get("kind") in ("components", None)]

    logger.info("Processing %d shard files...", len(shard_files))
    for i, fname in enumerate(shard_files):
        if progress_callback:
            progress_callback(i, len(shard_files), fname)
        url = f"{JLCPARTS_BASE_URL}/{fname}"
        try:
            shard_bytes = _fetch_gzip(url)
        except Exception as e:
            logger.warning("Failed to fetch shard %s: %s", fname, e)
            shards_failed.append(fname)
            continue

        lines = shard_bytes.decode("utf-8").splitlines()
        if not lines:
            continue

        # First line is the column map
        try:
            col_map: dict[str, int] = json.loads(lines[0])
        except json.JSONDecodeError:
            logger.warning("Shard %s: bad header line — skipping", fname)
            continue
        if not isinstance(col_map, dict):
            # Valid JSON but not an object (e.g. a bare list or number) --
            # json.loads() alone wouldn't have raised for this, and the
            # required.issubset(col_map.keys()) check just below would
            # crash with AttributeError instead of skipping cleanly like
            # every other malformed-shard case in this loop does.
            logger.warning("Shard %s: header line is not a JSON object — skipping", fname)
            continue

        required = {"lcsc", "mfr", "joints", "description", "price", "attributes", "stock"}
        if not required.issubset(col_map.keys()):
            logger.warning("Shard %s: missing required columns %s — skipping",
                           fname, required - col_map.keys())
            continue

        batch, shard_drops = _decode_shard_rows(lines[1:], col_map, lut)
        shard_dropped = sum(shard_drops.values())
        if shard_dropped:
            logger.warning("Shard %s: dropped %d malformed row(s): %s",
                           fname, shard_dropped, shard_drops)
        for reason, count in shard_drops.items():
            drop_counts[reason] += count

        if batch:
            total_inserted += _insert_component_batch(conn, batch, fname, drop_counts)

        time.sleep(0.05)  # polite throttle

    if shards_failed:
        conn.close()
        raise RuntimeError(
            f"lcsc_snapshot_unavailable: {len(shards_failed)} of {len(shard_files)} "
            f"shard(s) failed to download (first: {shards_failed[0]}); refusing to "
            "replace the existing snapshot with a partial catalog"
        )
    if total_inserted == 0:
        conn.close()
        raise RuntimeError(
            "lcsc_snapshot_unavailable: build produced 0 components; "
            "keeping the existing snapshot"
        )

    # Rebuild FTS
    conn.execute("INSERT INTO components_fts(components_fts) VALUES('rebuild')")
    conn.commit()

    # Write metadata
    rows_dropped = sum(drop_counts.values())
    if rows_dropped:
        logger.warning("jlcparts ingestion dropped %d malformed row(s) total: %s",
                       rows_dropped, drop_counts)
    downloaded_at = datetime.now(timezone.utc).isoformat()
    meta = {
        "downloaded_at": downloaded_at,
        "source_url": f"{JLCPARTS_BASE_URL}/manifest.json",
        "snapshot_date": snapshot_date,
        "total_components": total_inserted,
        "rows_dropped": rows_dropped,
        "rows_dropped_by_reason": drop_counts,
        "schema_version": SCHEMA_VERSION,
    }
    conn.execute("INSERT OR REPLACE INTO metadata VALUES ('downloaded_at', ?)", (downloaded_at,))
    conn.execute("INSERT OR REPLACE INTO metadata VALUES ('snapshot_date', ?)", (snapshot_date,))
    conn.execute("INSERT OR REPLACE INTO metadata VALUES ('total_components', ?)", (str(total_inserted),))
    conn.execute("INSERT OR REPLACE INTO metadata VALUES ('rows_dropped', ?)", (str(rows_dropped),))
    conn.execute("INSERT OR REPLACE INTO metadata VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    conn.commit()
    # Fold the WAL into the main file so the side file is self-contained
    # before it is renamed over the live DB.
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()

    # Publish: a stale -wal/-shm belonging to the OLD db file must not be
    # replayed against the new one, so drop them first, then rename atomically.
    _remove_sqlite_sidecars(db_path)
    _remove_sqlite_sidecars(building_path)
    os.replace(building_path, db_path)
    meta_tmp = meta_path.with_name(meta_path.name + ".tmp")
    meta_tmp.write_text(json.dumps(meta, indent=2))
    os.replace(meta_tmp, meta_path)
    logger.info("jlcparts DB built: %d components (%d dropped), snapshot_date=%s",
                total_inserted, rows_dropped, snapshot_date)
    return meta


# ---------------------------------------------------------------------------
# Query API
# ---------------------------------------------------------------------------

def _read_meta(meta_path: Path | None = None) -> dict[str, Any]:
    meta_path = meta_path if meta_path is not None else META_PATH
    try:
        result: dict[str, Any] = json.loads(meta_path.read_text())
        return result
    except FileNotFoundError:
        # The expected, normal case: no snapshot has been built yet.
        return {}
    except (OSError, json.JSONDecodeError) as e:
        # A REAL problem (permission denied, disk error, a corrupted meta
        # file) used to be swallowed identically to "no snapshot exists" --
        # every caller (get_snapshot_age_days/get_snapshot_date) treats {}
        # as "unknown" either way, so the safe fallback is unchanged, but an
        # operator debugging "why does this always say no snapshot" had no
        # signal to distinguish the two cases.
        logger.warning("Failed to read jlcparts metadata at %s: %s", meta_path, e)
        return {}


def get_snapshot_age_days(meta_path: Path | None = None) -> int | None:
    """Return age of local snapshot in days, or None if no snapshot."""
    meta = _read_meta(meta_path)
    downloaded_at = meta.get("downloaded_at")
    if not downloaded_at:
        return None
    try:
        ts = datetime.fromisoformat(downloaded_at)
        delta = datetime.now(timezone.utc) - ts
        return delta.days
    except Exception:
        return None


def get_snapshot_date(meta_path: Path | None = None) -> str | None:
    return _read_meta(meta_path).get("snapshot_date")


def db_exists(db_path: Path | None = None) -> bool:
    db_path = db_path if db_path is not None else DB_PATH
    return db_path.exists() and db_path.stat().st_size > 0


def validate_schema(db_path: Path | None = None) -> None:
    """Check that the local DB has the expected columns."""
    conn = _db_connect(db_path if db_path is not None else DB_PATH)
    try:
        _validate_schema(conn)
    finally:
        conn.close()


def _ranked_candidates(
    description: str,
    package: str | None,
    assembly_tier: str,
    include_unresolvable: bool,
    db_path: Path,
) -> list[dict[str, Any]]:
    """Full scored+ranked candidate list (no truncation).

    Single source of truth for both ``search_components`` (sliced) and
    ``search_components_with_total`` (sliced + pre-slice count). Neither
    re-encodes the SQL filter / scoring / ranking.
    """
    conn = _db_connect(db_path)
    try:
        # SQL pre-filter (indexed columns)
        params: list[Any] = []
        where_clauses: list[str] = ["stock > 0"]

        if assembly_tier == "basic":
            where_clauses.append("assembly_tier = 'basic'")
        elif assembly_tier == "preferred":
            where_clauses.append("assembly_tier IN ('basic', 'preferred')")
        elif assembly_tier != "any":
            # "extended" means any tier is acceptable
            pass

        if package:
            # Case-insensitive: the Python-side scorer below (_score_package)
            # normalizes case (and hyphens) before comparing, so a request
            # like package="sot-223" scores a "SOT-223" row as a perfect
            # match -- but an exact `package = ?` SQL prefilter is
            # case-sensitive and would have already excluded that row before
            # the scorer ever saw it, silently returning zero results for a
            # query the scorer itself considers a perfect match.
            where_clauses.append("UPPER(package) = UPPER(?)")
            params.append(package)

        sql = f"SELECT * FROM components WHERE {' AND '.join(where_clauses)}"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

    # Score and rank in Python
    query_keywords = [kw.lower() for kw in description.strip().split() if kw]
    results: list[tuple[float, dict]] = []

    for row in rows:
        # Require at least one keyword to appear in description
        if query_keywords:
            desc_lower = (row.get("description") or "").lower()
            if not any(kw in desc_lower for kw in query_keywords):
                continue
        fp = resolve_footprint(row.get("package") or "", row.get("description") or "")
        if not include_unresolvable and fp is None:
            continue
        score = score_candidate(row, query_keywords, package, assembly_tier, fp)
        deviations = build_deviations(row, package, assembly_tier, fp)
        results.append((score, {**row, "_score": score, "_deviations": deviations, "_footprint": fp}))

    results.sort(key=lambda x: x[0], reverse=True)
    return [r[1] for r in results]


def search_components(
    description: str,
    package: str | None = None,
    assembly_tier: str = "basic",
    max_results: int = 3,
    include_unresolvable: bool = False,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Search the local jlcparts DB and return scored, ranked candidates."""
    return _ranked_candidates(
        description, package, assembly_tier, include_unresolvable,
        db_path if db_path is not None else DB_PATH,
    )[:max_results]


def search_components_with_total(
    description: str,
    package: str | None = None,
    assembly_tier: str = "basic",
    max_results: int = 3,
    include_unresolvable: bool = False,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Like ``search_components`` but also return the pre-slice candidate count.

    The count lets callers distinguish "only N matched" from "top N of many"
    so they can emit a truncation flag instead of silently capping.
    """
    ranked = _ranked_candidates(
        description, package, assembly_tier, include_unresolvable,
        db_path if db_path is not None else DB_PATH,
    )
    return ranked[:max_results], len(ranked)


def get_component(lcsc: str, db_path: Path | None = None) -> dict[str, Any] | None:
    """Exact lookup by LCSC part number (e.g., 'C6186')."""
    conn = _db_connect(db_path if db_path is not None else DB_PATH)
    try:
        row = conn.execute("SELECT * FROM components WHERE lcsc = ?", (lcsc,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Live JLCPCB API fallback (for resolve cache-miss)
# ---------------------------------------------------------------------------

def _fetch_live_part(part_number: str) -> dict[str, Any] | None:
    """Fetch part details from live JLCPCB API (cache-miss fallback only)."""
    url = (f"https://cart.jlcpcb.com/shoppingCart/smtGood/getComponentDetail"
           f"?componentCode={part_number}")
    try:
        data = _fetch_url(url, timeout=15)
        payload = json.loads(data)
        if payload.get("code") != 200:
            return None
        data_val: dict[str, Any] | None = payload.get("data")
        return data_val
    except Exception as e:
        logger.debug("Live API fetch failed for %s: %s", part_number, e)
        return None


def _live_part_to_row(data: dict[str, Any], part_number: str) -> dict[str, Any] | None:
    """Normalize live API response to local row format.

    Field names below are verified against a REAL captured response
    (tests/fixtures/jlcpcb_live_component_sample.json, from a live
    ``getComponentDetail`` call -- see finding #28 of the 2026-09-23 full
    review: this module's live-API field-name guesses had no golden
    fixture, so a wrong guess had nothing to catch it). Two guesses were
    confirmed WRONG against that capture and fixed here:

      * manufacturer previously read ONLY ``brandNameEn``, which does not
        exist in the real payload (the real key is ``componentBrandEn``)
        -- manufacturer was silently always "" on every live-API row.
      * each price tier's quantity bounds previously read ONLY
        ``startQuantity``/``qFrom`` and ``endQuantity``/``qTo``, none of
        which exist in the real payload (the real keys are
        ``startNumber``/``endNumber``) -- every tier collapsed to
        ``qFrom=1, qTo=None`` regardless of its real quantity break,
        while the price VALUE (``productPrice``, a guess that happened to
        be correct) still varied per tier, producing a nonsensical
        multi-tier price list with no distinguishing quantity range.

    The old guessed keys are kept as fallbacks (harmless if the live API's
    shape changes again) but are no longer the ones actually observed to
    match.
    """
    if not data:
        return None
    price_raw = data.get("prices") or data.get("price") or []
    price_list = []
    if isinstance(price_raw, list):
        for p in price_raw:
            raw_price = p.get("productPrice", p.get("price", 0))
            try:
                price_val = float(raw_price)
            except (TypeError, ValueError):
                # Same rationale as solderJoint below: the live API gives no
                # type guarantee, unlike the local-DB path where _parse_price
                # already guards this exact conversion. An unguarded float()
                # here used to crash the whole resolve/assign call on one
                # malformed tier instead of just dropping that tier.
                logger.debug("Live API returned non-numeric price %r for %s; "
                             "dropping this price tier", raw_price, part_number)
                continue
            price_list.append({
                "qFrom": p.get("startNumber", p.get("startQuantity", p.get("qFrom", 1))),
                "qTo": p.get("endNumber", p.get("endQuantity", p.get("qTo"))),
                "price": price_val,
            })
    # finding #29 of the 2026-09-23 full review: this only distinguishes
    # basic/extended, never "preferred" -- unlike _tier_from_attributes
    # (the local-DB/jlcparts-shard path), which also checks a "JLCPCB Best
    # Choice Part"/"Preferred Part" attribute. Verified against 9 real
    # captured getComponentDetail responses spanning resistors, capacitors,
    # an op-amp, a voltage regulator, an RP2040, and a MOSFET:
    # componentLibraryType took only two values across all of them ("base"
    # and "expand"), never anything resembling "preferred", and none of the
    # samples' `attributes` lists (a different vocabulary -- attribute_name_en/
    # attribute_value_name -- than the jlcparts LUT's "JLCPCB Best Choice
    # Part"/"Preferred Part" keys) carried any such signal either. This
    # live endpoint appears not to expose the preferred/basic/extended
    # three-way distinction jlcparts' bulk data does -- same class of
    # data-source limitation as solderJoint below, not a fixable wrong
    # guess. A live-resolved part can therefore never come back "preferred"
    # from this function; that asymmetry with the local-DB path is real but
    # not something guessing a field name here would fix.
    tier = "basic" if data.get("componentLibraryType") == "base" else "extended"
    # solderJoint comes straight from the live API with no type guarantee --
    # unlike the local-DB path (jlcparts's own JSONL shards, where `joints`
    # lands in a SQLite INTEGER column via _decode_shard_rows), this is the
    # first point anything validates it. The sole consumer (lcsc.py's
    # _row_to_resolved) used to do a bare `int(joints)` on whatever came
    # through here -- a non-numeric value from the API would raise
    # uncaught, crashing that tool call.
    #
    # Verified against 4 real captured responses spanning a resistor, a
    # capacitor, an ESP8266 module, and an op-amp IC: `solderJoint` was
    # ABSENT from every single one -- unlike manufacturer/price-tier above,
    # this isn't a wrong-key guess with a fixable correct name; the live
    # getComponentDetail endpoint appears not to expose a pin/joint count at
    # all. The `is not None` guard below already treats a missing key as
    # "unknown" (not a crash), which is the right behavior for a field that
    # may simply never be present -- left as-is, documented so a future
    # maintainer doesn't re-investigate this looking for a rename.
    solder_joint_raw = data.get("solderJoint")
    try:
        joints = int(solder_joint_raw) if solder_joint_raw is not None else None
    except (TypeError, ValueError):
        logger.debug("Live API returned non-numeric solderJoint %r for %s; "
                     "treating pin count as unknown", solder_joint_raw, part_number)
        joints = None
    return {
        "lcsc": part_number,
        "mfr": data.get("componentModelEn") or data.get("erpMpn") or "",
        "manufacturer": data.get("componentBrandEn") or data.get("brandNameEn") or "",
        "package": data.get("componentSpecificationEn") or "",
        "joints": joints,
        "assembly_tier": tier,
        "description": data.get("describe") or data.get("description") or "",
        "datasheet": data.get("dataManualUrl") or "",
        "stock": data.get("stockCount") or 0,
        "price": json.dumps(price_list),
        "attributes": _live_attributes(data),
    }


def _live_attributes(data: dict[str, Any]) -> dict[str, str]:
    """Decode the live JLCPCB API's parametric attributes into a name->value dict.

    The API returns them as a list of {attribute_name_en, attribute_value_name}
    objects (key casing varies); fall back to a plain dict if already keyed.
    """
    raw = data.get("attributes")
    out: dict[str, str] = {}
    if isinstance(raw, list):
        for a in raw:
            if not isinstance(a, dict):
                continue
            name = (a.get("attribute_name_en") or a.get("attributeNameEn")
                    or a.get("name"))
            value = (a.get("attribute_value_name") or a.get("attributeValueName")
                     or a.get("value"))
            if isinstance(name, str) and value is not None:
                out.setdefault(name, str(value))
    elif isinstance(raw, dict):
        for k, v in raw.items():
            if v is not None:
                out[str(k)] = str(v)
    return out
