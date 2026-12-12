"""PCB autorouting via FreeRouter (Specctra DSN/SES pipeline).

Provides both synchronous (autoroute_pcb) and async (autoroute_pcb_async +
poll_autoroute + cancel_autoroute) tools.  The async path avoids MCP timeouts
by running FreeRouter in a background thread and letting the caller poll for
completion.
"""

import glob
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, Optional

from fastmcp import FastMCP

from kicad_mcp.utils.pcbnew_bridge import run_pcbnew_script
from kicad_mcp.utils.dsn_order import reorder_dsn
from kicad_mcp.utils.dsn_rules import add_zero_area_clearance
from kicad_mcp.utils.freerouter_version import (
    Version,
    FREEROUTER_AREA_CLEARANCE_MIN,
    area_clearance_rules_apply,
    format_version,
    freerouter_version_info,
    probe_version,
    resolve_version,
    speed_flags,
)
from kicad_mcp.utils.keepout_helpers import (
    KEEPOUT_HELPER,
    COURTYARD_BBOX_TUPLE_HELPER,
    NUDGE_PLACEMENT_HELPER,
    PLACEMENT_EXTENT_HELPER,
    EDGE_EXTENT_HELPER,
)
from kicad_mcp.utils.path_validation import validate_project_path
from kicad_mcp.utils.pcb_lock import busy_error, pcb_write_lock

# Closed vocabulary for each pass's ``search`` field (consumers branch on these).
SEARCH_FAST = "fast"        # speed flags on (FreeRouter >= 2.6.0): fallbacks off, optimizer throttled
SEARCH_FULL = "full"        # escalation pass: fallbacks on, optimizer throttled
SEARCH_DEFAULT = "default"  # no speed flags (older or unknown FreeRouter): FreeRouter's own defaults

logger = logging.getLogger(__name__)

# KiCad internal class names for track/via discrimination.
# Single source of truth — referenced in both _export_dsn and _import_ses scripts.
_PCB_TRACK_CLASS = "PCB_TRACK"
_PCB_VIA_CLASS = "PCB_VIA"

_EDGE_CUTS_LAYER = "Edge.Cuts"


def _jar_version_key(path: str) -> tuple:
    """Return a (major, minor, patch) tuple for sorting freerouting JAR paths."""
    name = os.path.basename(path)
    m = re.search(r"freerouting[^0-9]*(\d+)\.(\d+)(?:\.(\d+))?", name)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    return (0, 0, 0)

# Known locations for the FreeRouter JAR (exact-name fallbacks before the glob search below)
_FREEROUTER_SEARCH_PATHS = [
    os.path.expanduser("~/freerouting.jar"),
    os.path.expanduser("~/Downloads/freerouting.jar"),
]

# Async job tracking: job_id -> {status, started, result, error, ...}
_autoroute_jobs: Dict[str, Dict[str, Any]] = {}
_autoroute_lock = threading.Lock()

# Maximum number of concurrent async autoroute jobs
MAX_CONCURRENT_JOBS = 3
# Completed jobs older than this (seconds) are removed during cleanup
_JOB_TTL_SECONDS = 30 * 60  # 30 minutes


def _cleanup_stale_jobs() -> None:
    """Remove completed/errored jobs older than _JOB_TTL_SECONDS.

    Must be called while holding _autoroute_lock.
    """
    now = time.time()
    stale = [
        jid
        for jid, j in _autoroute_jobs.items()
        if j["status"] in ("done", "error", "cancelled")
        and (now - j["started"]) > _JOB_TTL_SECONDS
    ]
    for jid in stale:
        del _autoroute_jobs[jid]


def _find_freerouter_jar(explicit_path: Optional[str] = None) -> Optional[str]:
    """Find the FreeRouter JAR file."""
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path

    # Check environment variable
    env_path = os.environ.get("FREEROUTER_JAR")
    if env_path and os.path.isfile(env_path):
        return env_path

    # Search known locations
    for path in _FREEROUTER_SEARCH_PATHS:
        if os.path.isfile(path):
            return path

    # Glob search: look for freerouting*.jar in common directories
    for search_dir in [
        os.path.expanduser("~"),
        os.path.expanduser("~/Downloads"),
        # Sibling directories of this repo (common dev layout)
        os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."),
    ]:
        search_dir = os.path.realpath(search_dir)
        for pattern in [
            os.path.join(search_dir, "freerouting*.jar"),
            os.path.join(search_dir, "*", "freerouting*.jar"),
        ]:
            matches = sorted(glob.glob(pattern), key=_jar_version_key, reverse=True)
            if matches:
                return matches[0]

    # Search in PATH for 'freerouting' command
    which = shutil.which("freerouting")
    if which:
        return which

    return None


def _find_java() -> Optional[str]:
    """Find a Java 17+ runtime."""
    java = shutil.which("java")
    if java:
        return java
    # macOS: check common install locations
    if platform.system() == "Darwin":
        candidates = [
            "/usr/bin/java",
            "/Library/Java/JavaVirtualMachines/amazon-corretto-21.jdk"
            "/Contents/Home/bin/java",
        ]
        for c in candidates:
            if os.path.isfile(c):
                return c
    return None


def _select_best_pass(
    pass_meas: list[tuple[str, Optional[int]]],
) -> tuple[Optional[str], Optional[int]]:
    """Pick the SES with the fewest KiCad-MEASURED unconnected nets (pure).

    ``pass_meas`` is ``(ses_path, measured_unconnected)`` per ok pass, where the
    count comes from KiCad's ratsnest after importing that pass (the source of
    truth — we measure the artifact we'd ship, not FreeRouter's prose log).

    Among passes we could measure, fewest unconnected wins. If NONE could be
    measured (the measurement subprocess failed) but passes produced output, we
    still import the first SES so a transient measurement failure doesn't throw
    away a routed board. Returns ``(ses_path | None, best_measured | None)``.
    """
    measured = [(s, m) for s, m in pass_meas if m is not None]
    if measured:
        return min(measured, key=lambda sm: sm[1])
    if pass_meas:
        return pass_meas[0][0], None
    return None, None


def _export_dsn(
    pcb_path: str, dsn_path: str, remove_zones: bool
) -> Dict[str, Any]:
    """Export a PCB to Specctra DSN format (step 1 of the pipeline).

    Deliberately does NOT save `pcb_path`, even when `remove_zones` is set.
    Zone removal here is applied to the in-memory board only, purely so
    ExportSpecctraDSN produces a clean DSN (FreeRouter doesn't understand
    zones) -- persisting that removal to disk is `_import_ses`'s job, at
    the point a route actually exists to justify it. If every FreeRouter
    pass fails, this function having run must leave `pcb_path` completely
    untouched on disk; see `_import_ses`'s docstring for the other half of
    this contract.
    """
    export_script = """
import pcbnew, json, sys

params = json.loads(open(sys.argv[1]).read())

board = pcbnew.LoadBoard(params["pcb_path"])
if board is None:
    print(json.dumps({"error": "Failed to load board: " + str(params["pcb_path"])}))
    sys.exit(0)

# Remove copper pour zones from the in-memory board only (FreeRouter
# doesn't understand them) -- NOT saved to disk here. See this function's
# docstring: the removal is only persisted by _import_ses.
zones_removed = 0
if params["remove_zones"]:
    zones_to_remove = []
    for z in board.Zones():
        if not z.GetIsRuleArea():
            zones_to_remove.append(z)
    for z in zones_to_remove:
        board.Remove(z)
        zones_removed += 1

# Export Specctra DSN
pcbnew.ExportSpecctraDSN(board, params["dsn_path"])

# Count tracks/vias before routing
tracks = sum(1 for t in board.GetTracks() if t.GetClass() == params["track_class"])
vias = sum(1 for t in board.GetTracks() if t.GetClass() == params["via_class"])

print(json.dumps({
    "status": "ok",
    "dsn_exported": True,
    "dsn_path": params["dsn_path"],
    "zones_removed": zones_removed,
    "existing_tracks": tracks,
    "existing_vias": vias,
}))
"""
    return run_pcbnew_script(export_script, params={
        "pcb_path": pcb_path,
        "dsn_path": dsn_path,
        "remove_zones": remove_zones,
        "track_class": _PCB_TRACK_CLASS,
        "via_class": _PCB_VIA_CLASS,
    }, timeout=30.0)


# Ground-truth unconnected check — independent of FreeRouter's output. FreeRouter
# can report "0 unrouted" while leaving pads unreachable (e.g. a pad on the board
# edge), and its prose log format drifts between versions. Rebuild the ratsnest
# from actual copper and ask KiCad's own connectivity engine for an integer.
# Single source of truth shared by _import_ses (final) and _measure_ses_unconnected
# (per-pass selection). Requires `board` in scope; leaves `unconnected` set.
# RecalcNet() was removed in KiCad 10; BuildConnectivity() is the replacement.
# KiCad 10 also added a required aVisibleOnly argument; KiCad 9 takes none.
_RATSNEST_COUNT_SNIPPET = """
connectivity = board.GetConnectivity()
if hasattr(connectivity, 'RecalcNet'):
    connectivity.RecalcNet()
else:
    board.BuildConnectivity()
    connectivity = board.GetConnectivity()
try:
    unconnected = connectivity.GetUnconnectedCount(False)
except TypeError:
    unconnected = connectivity.GetUnconnectedCount()
"""


def _import_ses(pcb_path: str, ses_path: str, remove_zones: bool) -> Dict[str, Any]:
    """Import a Specctra SES file back into the PCB (step 3 of the pipeline).

    This is the ONLY point in the autoroute pipeline that writes `pcb_path`
    to disk. If `remove_zones` was requested, the removal is applied AND
    persisted here, not in `_export_dsn` -- so a total FreeRouter failure
    (nothing ever reaches this function) leaves the on-disk board
    completely untouched, zones included. The save itself is deliberately
    the last thing the script does, after every measurement that could
    still fail (net/track counts, ratsnest) -- so a bug in the measurement
    step can't silently save a board while reporting the import a failure.
    """
    import_script = """
import pcbnew, json, sys

params = json.loads(open(sys.argv[1]).read())

board = pcbnew.LoadBoard(params["pcb_path"])
if board is None:
    print(json.dumps({"error": "Failed to load board: " + str(params["pcb_path"])}))
    sys.exit(0)

# Same in-memory-only removal criteria as _export_dsn -- deterministic over
# the same unmodified on-disk board, so this reproduces exactly what the
# DSN export already accounted for. Persisted below, since we now have a
# route to justify it.
zones_removed = 0
if params["remove_zones"]:
    zones_to_remove = []
    for z in board.Zones():
        if not z.GetIsRuleArea():
            zones_to_remove.append(z)
    for z in zones_to_remove:
        board.Remove(z)
        zones_removed += 1

# Import Specctra SES
pcbnew.ImportSpecctraSES(board, params["ses_path"])

# Count results
tracks = sum(1 for t in board.GetTracks() if t.GetClass() == params["track_class"])
vias = sum(1 for t in board.GetTracks() if t.GetClass() == params["via_class"])

# Count nets
netinfo = board.GetNetInfo()
net_count = netinfo.GetNetCount()
""" + _RATSNEST_COUNT_SNIPPET + """

# Save last, after every measurement above has already succeeded.
board.Save(params["pcb_path"])

print(json.dumps({
    "status": "ok",
    "ses_imported": True,
    "zones_removed": zones_removed,
    "tracks": tracks,
    "vias": vias,
    "net_count": net_count,
    "unconnected_after_routing": unconnected,
}))
"""
    return run_pcbnew_script(import_script, params={
        "pcb_path": pcb_path,
        "ses_path": ses_path,
        "remove_zones": remove_zones,
        "track_class": _PCB_TRACK_CLASS,
        "via_class": _PCB_VIA_CLASS,
    }, timeout=30.0)


def _measure_ses_unconnected(pcb_path: str, ses_path: str) -> Optional[int]:
    """Measure how many nets a pass's SES leaves unconnected — WITHOUT saving.

    Imports ``ses_path`` into the pristine pre-route board in memory and asks
    KiCad's ratsnest for the unconnected count. Because it never calls
    ``board.Save``, ``pcb_path`` on disk is untouched, so each pass is measured
    against the same starting board and the real final import still happens once,
    later, via :func:`_import_ses`. Returns the count, or ``None`` if the
    measuring subprocess failed (caller treats that as "unranked").
    """
    measure_script = """
import pcbnew, json, sys

params = json.loads(open(sys.argv[1]).read())
board = pcbnew.LoadBoard(params["pcb_path"])
if board is None:
    print(json.dumps({"error": "Failed to load board: " + str(params["pcb_path"])}))
    sys.exit(0)
pcbnew.ImportSpecctraSES(board, params["ses_path"])
# Deliberately NO board.Save — measure only.
""" + _RATSNEST_COUNT_SNIPPET + """
print(json.dumps({"status": "ok", "unconnected": unconnected}))
"""
    result = run_pcbnew_script(measure_script, params={
        "pcb_path": pcb_path,
        "ses_path": ses_path,
    }, timeout=30.0)
    val = result.get("unconnected")
    if result.get("status") == "ok" and isinstance(val, int):
        return val
    return None


def _freerouter_cmd(
    java_path: str, jar_path: str, dsn_path: str, ses_path: str,
    version: Optional[Version] = None,
    full_search: bool = False,
) -> list[str]:
    """Build the headless FreeRouter (Freerouting v2) invocation.

    Three layers keep it from grabbing the screen, because ``--gui.enabled=false``
    alone (FreeRouter's own UI switch) is not enough — the JVM still inits AWT:
      * ``-Djava.awt.headless=true`` — no AWT windows.
      * ``-Dapple.awt.UIElement=true`` — macOS LSUIElement: run as a background
        accessory with NO Dock icon and NO focus steal. ``headless=true`` alone
        does not stop the Cocoa app delegate from claiming a Dock slot + focus
        on every run; this does. (A no-op on non-macOS.)

    ``--usage_and_diagnostic_data.disable_analytics=true`` is mandatory for an
    air-gapped/offline design: Freerouting v2 otherwise POSTs usage analytics to
    ``api.freerouting.app`` on every run. Verified when it was added (FreeRouter 2.2.3) — the flag silences
    the analytics call entirely (it also quiets the version-check phone-home).

    *version* is the jar's version (None when unknown, and for the version probe
    itself, which cannot know it yet).  It decides ONLY whether ``speed_flags`` are
    appended -- see ``utils/freerouter_version.py`` for what they do and why they are
    version-gated.
    """
    return [
        java_path,
        "-Djava.awt.headless=true",
        "-Dapple.awt.UIElement=true",
        "-jar", jar_path,
        "-de", dsn_path,
        "-do", ses_path,
        "--gui.enabled=false",
        "--usage_and_diagnostic_data.disable_analytics=true",
        *speed_flags(version, full_search=full_search),
    ]


def _probe_jar_version(java_path: str, jar_path: str) -> Optional[Version]:
    """Run the banner probe for *jar_path* (JVM start, ~1-2 s).  Uncached; see resolve_version."""
    nowhere = os.path.join(tempfile.gettempdir(), f"kicad_mcp_version_probe_{uuid.uuid4().hex}")
    return probe_version(_freerouter_cmd(java_path, jar_path, nowhere + ".dsn", nowhere + ".ses"))


def _freerouter_version_info(java_path: str, jar_path: str) -> Dict[str, Any]:
    """Typed version/validation status of the FreeRouter jar (cached per jar).

    The probe runs the SAME command line a real pass uses (``_freerouter_cmd``: headless,
    analytics off) against an input that cannot exist, so it reads the startup banner
    without routing anything or phoning home.  See ``utils/freerouter_version.py``.
    """
    return freerouter_version_info(jar_path, lambda: _probe_jar_version(java_path, jar_path))


def _run_freerouter_pass(
    java_path: str,
    jar_path: str,
    dsn_path: str,
    ses_path: str,
    work_dir: str,
    timeout: float,
    job_id: Optional[str] = None,
    full_search: bool = False,
) -> Dict[str, Any]:
    """Run a single FreeRouter pass.  Returns pass result dict.

    *full_search* leaves FreeRouter's fallback routing strategies on (the escalation
    pass); see ``speed_flags``.

    If *job_id* is given, the subprocess PID is stored in
    ``_autoroute_jobs[job_id]["pid"]`` so cancel_autoroute can kill it.
    """
    cmd = _freerouter_cmd(
        java_path, jar_path, dsn_path, ses_path,
        version=resolve_version(jar_path, lambda: _probe_jar_version(java_path, jar_path)),
        full_search=full_search,
    )

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=work_dir,
    )

    # Store PID for cancellation
    if job_id:
        with _autoroute_lock:
            job = _autoroute_jobs.get(job_id)
            if job:
                job["pid"] = proc.pid

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return {"status": "timeout"}

    # Check if job was cancelled while running
    if job_id:
        with _autoroute_lock:
            job = _autoroute_jobs.get(job_id)
            if job and job.get("status") == "cancelled":
                return {"status": "cancelled"}

    if proc.returncode != 0:
        # Keep up to 8 kB; FreeRouter error messages can be verbose
        return {"status": "error", "error": stderr[:8192]}

    if not os.path.exists(ses_path):
        return {"status": "no_output"}

    # Routing succeeded and produced a SES. We do NOT parse FreeRouter's stdout
    # for the unconnected count — that prose format drifts between versions and
    # is a second encoding of a number KiCad can measure directly. The caller
    # ranks this pass by importing the SES and measuring the real ratsnest.
    return {"status": "ok"}


def _run_full_autoroute(
    pcb_path: str,
    jar_path: str,
    java_path: str,
    passes: int,
    remove_zones: bool,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the complete autoroute pipeline (DSN export → FreeRouter → SES import).

    Used by both the synchronous and async tools.
    """
    pcb_basename = os.path.splitext(os.path.basename(pcb_path))[0]
    work_dir: Optional[str] = None

    # 30 minutes per pass — FreeRouter on complex boards can take 10-20+ min
    per_pass_timeout = 1800.0

    try:
        # Identify the FreeRouter build up front (cached per jar) so a version this
        # project has not validated is logged before minutes of routing, and is
        # reported in the result alongside everything else about the run.
        freerouter_info = _freerouter_version_info(java_path, jar_path)

        # mkdtemp goes inside try so the finally block guarantees cleanup
        # even if the job-dict write below raises (otherwise the temp dir
        # would leak).
        work_dir = tempfile.mkdtemp(prefix="kicad_autoroute_")
        dsn_path = os.path.join(work_dir, f"{pcb_basename}.dsn")
        ses_path = os.path.join(work_dir, f"{pcb_basename}.ses")

        # Store work_dir in the job dict so cleanup code can find it
        if job_id:
            with _autoroute_lock:
                job = _autoroute_jobs.get(job_id)
                if job:
                    job["work_dir"] = work_dir

        # Step 1: Export DSN
        logger.info("Exporting DSN from %s", pcb_path)
        export_result = _export_dsn(pcb_path, dsn_path, remove_zones)

        if "error" in export_result:
            return {"error": f"DSN export failed: {export_result['error']}"}
        if not os.path.exists(dsn_path):
            return {"error": f"DSN file was not created at {dsn_path}"}

        # Update job phase
        if job_id:
            with _autoroute_lock:
                job = _autoroute_jobs.get(job_id)
                if job:
                    job["phase"] = "routing"

        # Step 2: Run FreeRouter passes, ranking each by KiCad's MEASURED
        # ratsnest (not FreeRouter's prose log). Each ok pass's SES is imported
        # into a throwaway copy of the pristine board and the unconnected count
        # read from KiCad's own connectivity engine; we keep the lowest.
        pass_meas: list[tuple[str, Optional[int]]] = []
        pass_results: list[dict] = []
        # Does this jar get the version-gated speed flags (see utils/freerouter_version)?
        # Decides the per-pass `search` label and whether a leftover-unrouted board is
        # escalated to a full-search pass below.
        fr_version = resolve_version(jar_path, lambda: _probe_jar_version(java_path, jar_path))
        fast_flags_active = bool(speed_flags(fr_version))
        canonical_dsn = dsn_path
        # FreeRouter is a pure function of its DSN, but pcbnew exports the DSN's
        # components/nets/images in a different order on every run, and that
        # order alone changes the routing outcome.  Pin the order (see
        # utils/dsn_order.py) so best-of-N is a fixed ensemble, not luck.
        try:
            with open(dsn_path, encoding="utf-8") as fh:
                raw_dsn = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Cannot read DSN for reordering (%s); using as exported", exc)
            raw_dsn = ""

        # KiCad rule areas have no clearance halo; FreeRouter's keepouts do, which made
        # the microphone's ring-shaped ground pad (inside its own sound-port keepout)
        # unreachable.  For versions that honour it, declare area clearances of 0 so a
        # keepout means what KiCad's means (utils/dsn_rules.py has the measurements).
        dsn_area_clearance = False
        if raw_dsn and area_clearance_rules_apply(fr_version):
            edited, dsn_area_clearance = add_zero_area_clearance(raw_dsn)
            if dsn_area_clearance:
                raw_dsn = edited
                with open(dsn_path, "w", encoding="utf-8") as fh:
                    fh.write(edited)

        for pass_num in range(1, passes + 1):
            # Check cancellation before each pass
            if job_id:
                with _autoroute_lock:
                    job = _autoroute_jobs.get(job_id)
                    if job and job.get("status") == "cancelled":
                        return {
                            "error": "Cancelled by user",
                            "passes": pass_results,
                        }
                    if job:
                        job["current_pass"] = pass_num

            pass_ses = (
                ses_path if passes == 1
                else os.path.join(work_dir, f"{pcb_basename}_pass{pass_num}.ses")
            )

            # Pass 1 = canonical (sorted) order; pass k>1 = seeded permutation k-1.
            dsn_order = "canonical" if pass_num == 1 else f"seeded:{pass_num - 1}"
            pass_dsn = dsn_path
            reordered = reorder_dsn(
                raw_dsn, None if pass_num == 1 else pass_num - 1,
            ) if raw_dsn else None
            if reordered is None:
                dsn_order = "as_exported"
                logger.warning(
                    "DSN reordering unavailable for pass %d; using the exported "
                    "order (routing outcome may vary run to run)", pass_num,
                )
            else:
                pass_dsn = os.path.join(work_dir, f"{pcb_basename}_pass{pass_num}.dsn")
                with open(pass_dsn, "w", encoding="utf-8") as fh:
                    fh.write(reordered)
            if pass_num == 1:
                canonical_dsn = pass_dsn

            logger.info("FreeRouter pass %d/%d (dsn order: %s)", pass_num, passes, dsn_order)
            result = _run_freerouter_pass(
                java_path, jar_path, pass_dsn, pass_ses,
                work_dir, per_pass_timeout, job_id,
            )

            if result["status"] == "cancelled":
                return {"error": "Cancelled by user", "passes": pass_results}

            pass_result = {
                "pass": pass_num, "status": result["status"], "dsn_order": dsn_order,
                "search": SEARCH_FAST if fast_flags_active else SEARCH_DEFAULT,
            }
            if "error" in result:
                pass_result["error"] = result["error"]
            if result["status"] == "ok":
                # Measure this pass against the pristine board (no save).
                measured = _measure_ses_unconnected(pcb_path, pass_ses)
                pass_result["unconnected"] = measured
                pass_meas.append((pass_ses, measured))
            pass_results.append(pass_result)

        # Escalation.  The fast passes skip FreeRouter's fallback routing strategies.
        # On the nine 2-layer boards tested that cost nothing, but on a 4-layer board
        # with 160 nets the fallbacks took 6 leftover unrouted connections to 0.  So if
        # the best fast pass still left something unrouted, run ONE more pass with the
        # fallbacks on (canonical DSN order) and let the same best-of selection pick.
        # Only measured, non-zero results escalate: a board where every pass failed
        # (best is None) would not be helped by searching harder.
        escalated = False
        if fast_flags_active:
            _, best_so_far = _select_best_pass(pass_meas)
            cancelled = False
            if job_id:
                with _autoroute_lock:
                    job = _autoroute_jobs.get(job_id)
                    cancelled = bool(job and job.get("status") == "cancelled")
            if best_so_far is not None and best_so_far > 0 and not cancelled:
                escalated = True
                esc_num = len(pass_results) + 1
                esc_ses = os.path.join(work_dir, f"{pcb_basename}_pass{esc_num}_full.ses")
                if job_id:
                    with _autoroute_lock:
                        job = _autoroute_jobs.get(job_id)
                        if job:
                            job["current_pass"] = esc_num
                logger.info(
                    "Best fast pass left %d unconnected; running one full-search pass "
                    "(fallback strategies on)", best_so_far)
                result = _run_freerouter_pass(
                    java_path, jar_path, canonical_dsn, esc_ses,
                    work_dir, per_pass_timeout, job_id, full_search=True,
                )
                if result["status"] == "cancelled":
                    return {"error": "Cancelled by user", "passes": pass_results}
                esc_result = {
                    "pass": esc_num, "status": result["status"],
                    "dsn_order": "canonical", "search": SEARCH_FULL,
                }
                if "error" in result:
                    esc_result["error"] = result["error"]
                if result["status"] == "ok":
                    measured = _measure_ses_unconnected(pcb_path, esc_ses)
                    esc_result["unconnected"] = measured
                    pass_meas.append((esc_ses, measured))
                pass_results.append(esc_result)

        best_ses, best_unconnected = _select_best_pass(pass_meas)
        if best_ses is None:
            # Nothing was ever written to pcb_path -- _export_dsn's zone
            # removal (if any) was in-memory only. The board on disk is
            # exactly as it was before this call.
            return {
                "error": "All FreeRouter passes failed",
                "passes": pass_results,
                "note": f"No changes were made to {pcb_path} -- the board on disk is untouched.",
            }

        # Update job phase
        if job_id:
            with _autoroute_lock:
                job = _autoroute_jobs.get(job_id)
                if job:
                    job["phase"] = "importing"

        # Step 3: Import SES
        logger.info("Importing SES into %s", pcb_path)
        import_result = _import_ses(pcb_path, best_ses, remove_zones)

        if "error" in import_result:
            return {
                "error": f"SES import failed: {import_result['error']}",
                "note": f"No changes were made to {pcb_path} -- the board on disk is untouched.",
            }

        if "unconnected_after_routing" not in import_result:
            return {"error": "SES import did not report unconnected count — routing result unknown"}
        unconnected = import_result["unconnected_after_routing"]
        if unconnected > 0:
            note = (
                f"WARNING: {unconnected} net(s) still unconnected after routing. "
                "Check for pads outside the board outline or other placement errors. "
                "Run run_drc_check and audit_pcb_placement to investigate."
            )
            if "(keepout" in raw_dsn and not area_clearance_rules_apply(fr_version):
                note += (
                    " This board has footprint keepouts, and FreeRouter older than "
                    f"{format_version(FREEROUTER_AREA_CLEARANCE_MIN)} cannot reach a pad "
                    "that sits against one (for example the ground ring of an ICS-43434 "
                    f"microphone): try FreeRouter {format_version(FREEROUTER_AREA_CLEARANCE_MIN)}."
                )
        elif remove_zones and import_result.get("zones_removed", 0) > 0:
            note = (
                "Copper zones were removed before routing. "
                "Re-add them with add_copper_zone + fill_zones."
            )
        else:
            note = "Routing complete."

        return {
            "status": "ok",
            "pcb_path": pcb_path,
            "freerouter_jar": jar_path,
            "freerouter": freerouter_info,
            "zones_removed": export_result.get("zones_removed", 0),
            "tracks_before": export_result.get("existing_tracks", 0),
            "vias_before": export_result.get("existing_vias", 0),
            "tracks_after": import_result.get("tracks", 0),
            "vias_after": import_result.get("vias", 0),
            "net_count": import_result.get("net_count", 0),
            "unconnected_after_routing": unconnected,
            # `status` only says the pipeline ran and the SES imported ("ok" even with
            # nets left open); `complete` is the success signal: True iff nothing is
            # unconnected.  Callers that treat "ok" as "board finished" must read this.
            "complete": unconnected == 0,
            "passes_run": len(pass_results),
            # True when the fast passes left something unrouted and one extra
            # full-search pass (fallback strategies on) was run to try to finish it.
            "escalated": escalated,
            # True when the DSN given to FreeRouter had zero area-obstacle clearances added
            # (FreeRouter >= 2.6.0 and the board has keepouts); see utils/dsn_rules.py.
            "dsn_area_clearance": dsn_area_clearance,
            # Fewest measured unconnected nets across the passes we kept — the
            # selection metric, equal to unconnected_after_routing for the
            # winning pass. None only if no pass could be measured.
            "best_unconnected": best_unconnected,
            "pass_results": pass_results,
            "note": note,
        }

    finally:
        # Clean up temp files (but not if async job still referencing them)
        if not job_id and work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)


def _autoroute_worker(job_id: str, **kwargs: Any) -> None:
    """Background thread worker for async autorouting.

    Acquires the PCB write-lock itself, entirely within this thread --
    _op_start returns "submitted" without knowing whether the lock is
    free, so a busy path/board only surfaces once the caller polls. That's
    an acceptable delay (this is already an async, poll-based tool) in
    exchange for not having to hand a threading.Lock across the thread
    boundary from _op_start.
    """
    pcb_path = kwargs["pcb_path"]
    # Popped rather than forwarded: _run_full_autoroute below has no
    # net_classes parameter -- net_classes is applied as a pre-step (it
    # writes the sibling .kicad_pro's net_settings before the DSN export),
    # matching how _op_run_locked (the synchronous path) treats it. Was
    # entirely absent from _op_start/_autoroute_worker until finding #19 of
    # the 2026-09-23 full review's Phase 1 pass -- a caller using
    # operation="start" with net_classes got no error and no effect.
    net_classes = kwargs.pop("net_classes", None)
    with pcb_write_lock(pcb_path) as acquired:
        if not acquired:
            with _autoroute_lock:
                job = _autoroute_jobs.get(job_id)
                if job:
                    job["status"] = "error"
                    job["result"] = busy_error(pcb_path)
                    job["elapsed"] = round(time.time() - job["started"], 1)
            return

        try:
            net_class_results, _err = _apply_net_classes(pcb_path, net_classes)
            if _err is not None:
                with _autoroute_lock:
                    job = _autoroute_jobs.get(job_id)
                    if job:
                        job["status"] = "error"
                        job["result"] = _err
                        job["elapsed"] = round(time.time() - job["started"], 1)
                return
            # Match the synchronous `run` path: pre-flight placement check +
            # courtyard auto-fix before launching FreeRouter, so async routing
            # doesn't skip a correction `run` would have applied.
            preflight_info = _run_preflight(pcb_path)
            result = _run_full_autoroute(job_id=job_id, **kwargs)
            if net_class_results:
                result["net_classes_applied"] = net_class_results
            if preflight_info:
                result["preflight"] = preflight_info
            with _autoroute_lock:
                job = _autoroute_jobs.get(job_id)
                if job and job.get("status") != "cancelled":
                    job["status"] = "done" if "error" not in result else "error"
                    job["result"] = result
                    job["elapsed"] = round(time.time() - job["started"], 1)
        except Exception as exc:
            with _autoroute_lock:
                job = _autoroute_jobs.get(job_id)
                if job:
                    job["status"] = "error"
                    job["result"] = {"error": str(exc)}
                    job["elapsed"] = round(time.time() - job["started"], 1)
        finally:
            # Clean up work_dir
            with _autoroute_lock:
                job = _autoroute_jobs.get(job_id)
                if job and "work_dir" in job:
                    try:
                        shutil.rmtree(job["work_dir"], ignore_errors=True)
                    except Exception:
                        pass


def _run_pre_route_check(pcb_path: str) -> Dict[str, Any]:
    """Run a lightweight pre-route placement check.

    Returns dict with 'route_ready' boolean and lists of issues found.
    Called internally by autoroute_pcb before launching FreeRouter.
    """
    script = """
import pcbnew, json, sys

params = json.loads(open(sys.argv[1]).read())
""" + KEEPOUT_HELPER + """
board = pcbnew.LoadBoard(params["pcb_path"])
if board is None:
    print(json.dumps({"error": "Failed to load board: " + str(params["pcb_path"])}))
    sys.exit(0)

ds = board.GetDesignSettings()
min_cl = pcbnew.ToMM(ds.m_MinClearance)
if min_cl <= 0:
    min_cl = 0.2

errors = []

# --- Footprint overlap check ---
# Uses the placement extent (body bbox, keepout-aware), NOT the courtyard's
# bounding box: the autoplacer seats parts against the body, and an RF module's
# T-shaped courtyard has a bbox that swallows the notches beside its body, so a
# bbox check flags every neighbour the placer put there on purpose (issues
# #150/#151) -- KiCad DRC, testing the real polygon, reports no overlap. The
# antenna keepout is enforced by the keepout-zone check below.
""" + EDGE_EXTENT_HELPER + """

footprints = []
for fp in board.GetFootprints():
    ext = placement_extent_bbox(fp)
    tight_box = {"x_min_mm": ext[0], "y_min_mm": ext[1],
                 "x_max_mm": ext[2], "y_max_mm": ext[3]}
    footprints.append({"reference": fp.GetReference(), "bbox": tight_box})

courtyard_overlaps = []
for i in range(len(footprints)):
    a = footprints[i]; a_box = a["bbox"]
    for j in range(i + 1, len(footprints)):
        b = footprints[j]; b_box = b["bbox"]
        if rects_overlap(a_box, b_box):
            courtyard_overlaps.append({
                "ref_a": a["reference"], "ref_b": b["reference"],
            })
            errors.append(f"Courtyard overlap: {a['reference']} and {b['reference']}")

# --- Keepout zone check ---
# This preflight used to omit keepout zones entirely -- the canonical
# _op_pre_route_check in pcb_keepout.py checks them, so a board with a real
# antenna/RF keepout violation could reach FreeRouter unchecked via this
# path even though the standalone audit(operation="pre_route_check") would
# have caught it.
keepouts = extract_keepouts(board)
outline = get_board_outline(board)
keepout_violation_count = 0

for fp in board.GetFootprints():
    ref = fp.GetReference()
    fp_bbox = fp.GetBoundingBox(False, False)
    fp_rect = {
        "x_min_mm": round(pcbnew.ToMM(fp_bbox.GetX()), 3),
        "y_min_mm": round(pcbnew.ToMM(fp_bbox.GetY()), 3),
        "x_max_mm": round(pcbnew.ToMM(fp_bbox.GetRight()), 3),
        "y_max_mm": round(pcbnew.ToMM(fp_bbox.GetBottom()), 3),
    }
    for kz in keepouts:
        if kz["source"] == "footprint" and kz["source_ref"] == ref:
            continue
        kz_bb = kz["bounding_box"]
        if not rects_overlap(fp_rect, kz_bb):
            continue
        c = kz["constraints"]
        if c["no_footprints"]:
            keepout_violation_count += 1
            errors.append(f"Keepout violation: {ref} in keepout from {kz['source_ref'] or kz['source']}")
    # Board edge: judged on the footprint's PADS (copper), not its full bbox, which
    # includes antenna keepouts / silk / connector bodies that are meant to overhang
    # (issue #198).  fp_rect above stays the full bbox for the keepout-zone overlap.
    ee = edge_extent_bbox(fp)
    edge_rect = {"x_min_mm": ee[0], "y_min_mm": ee[1], "x_max_mm": ee[2], "y_max_mm": ee[3]}
    if outline and not rect_inside(edge_rect, outline):
        keepout_violation_count += 1
        errors.append(f"Board edge: {ref} pads extend outside board outline")

# --- Pad clearance check ---
all_pads = []
for fp in board.GetFootprints():
    ref = fp.GetReference()
    for pad in fp.Pads():
        pos = pad.GetPosition(); size = pad.GetSize()
        x = pcbnew.ToMM(pos.x); y = pcbnew.ToMM(pos.y)
        w = pcbnew.ToMM(size.x); h = pcbnew.ToMM(size.y)
        all_pads.append({
            "ref": ref, "pad": pad.GetNumber(),
            "x0": x - w/2, "y0": y - h/2,
            "x1": x + w/2, "y1": y + h/2,
        })

pad_violations = []
n = len(all_pads)
for i in range(n):
    a = all_pads[i]
    ax0 = a["x0"] - min_cl; ay0 = a["y0"] - min_cl
    ax1 = a["x1"] + min_cl; ay1 = a["y1"] + min_cl
    for j in range(i + 1, n):
        b = all_pads[j]
        if a["ref"] == b["ref"]:
            continue
        if ax0 >= b["x1"] or ax1 <= b["x0"] or ay0 >= b["y1"] or ay1 <= b["y0"]:
            continue
        pad_violations.append(f"{a['ref']}:{a['pad']} vs {b['ref']}:{b['pad']}")
        errors.append(f"Pad clearance: {a['ref']}:{a['pad']} and {b['ref']}:{b['pad']}")
        if len(pad_violations) >= 10:
            break
    if len(pad_violations) >= 10:
        break

route_ready = len(errors) == 0
print(json.dumps({
    "status": "ok",
    "route_ready": route_ready,
    "courtyard_overlaps": len(courtyard_overlaps),
    "keepout_violations": keepout_violation_count,
    "pad_violations": len(pad_violations),
    "error_count": len(errors),
    "errors": errors[:20],
    "errors_truncated": len(errors) > 20,
}))
"""
    return run_pcbnew_script(script, params={"pcb_path": pcb_path})


def _run_auto_fix_placement(pcb_path: str, spacing_mm: float = 0.5) -> Dict[str, Any]:
    """Nudge overlapping footprints apart.  Lightweight wrapper around pcbnew."""
    script = """
import pcbnew, json, sys

params = json.loads(open(sys.argv[1]).read())

board = pcbnew.LoadBoard(params["pcb_path"])
if board is None:
    print(json.dumps({"error": "Failed to load board: " + str(params["pcb_path"])}))
    sys.exit(0)
spacing = params["spacing_mm"]

""" + COURTYARD_BBOX_TUPLE_HELPER + PLACEMENT_EXTENT_HELPER + NUDGE_PLACEMENT_HELPER + """

# Separate the SAME extent the pre-route check measures (placement extent, not the
# raw courtyard) so the fix cannot chase overlaps the check never reported.
move_count, moved, moves = nudge_overlapping_footprints_detailed(board, spacing, 3, placement_extent_bbox)
if moved:
    board.Save(params["pcb_path"])

print(json.dumps({
    "status": "ok",
    "components_moved": len(set(moved)),
    "moved": sorted(set(moved)),
    "moves": moves,
}))
"""
    return run_pcbnew_script(script, params={
        "pcb_path": pcb_path,
        "spacing_mm": spacing_mm,
    })


def _run_preflight(pcb_path: str) -> Dict[str, Any]:
    """Pre-flight placement check + courtyard auto-fix before FreeRouter.

    Shared by the synchronous `run` path AND the async `start`/worker path so
    both apply the same placement correction before routing. Returns a
    `preflight_info` dict (possibly empty) for the caller to attach to its
    result.
    """
    preflight = _run_pre_route_check(pcb_path)
    preflight_info: Dict[str, Any] = {}

    if preflight.get("status") == "ok" and not preflight.get("route_ready", True):
        overlaps = preflight.get("courtyard_overlaps", 0)

        if overlaps > 0:
            # Auto-fix courtyard overlaps by nudging footprints apart
            logger.info("Pre-route: %d courtyard overlap(s), auto-fixing", overlaps)
            fix_result = _run_auto_fix_placement(pcb_path)
            preflight_info["auto_fix_applied"] = True
            preflight_info["components_moved"] = fix_result.get("components_moved", 0)
            # Which footprints moved, and from/to (mm) -- issue #197. A script-generated
            # placement must adopt these or the next regeneration reverts the nudge.
            preflight_info["moves"] = fix_result.get("moves", [])

            # Re-check after fix
            recheck = _run_pre_route_check(pcb_path)
            if recheck.get("status") == "ok" and not recheck.get("route_ready", True):
                # Still have issues (likely pad clearance, not just courtyards)
                _errors_raw = recheck.get("errors", [])
                preflight_info["errors_after_fix"] = _errors_raw[:10]
                preflight_info["errors_after_fix_truncated"] = len(_errors_raw) > 10
                preflight_info["route_ready_after_fix"] = False
                # Continue anyway — FreeRouter may still produce a usable result
                logger.warning("Pre-route: still %d error(s) after fix, routing anyway",
                               recheck.get("error_count", 0))
            else:
                preflight_info["route_ready_after_fix"] = True
        else:
            # Pad clearance issues only — can't auto-fix, but warn and continue
            preflight_info["pad_violations"] = preflight.get("pad_violations", 0)
            _errors_raw = preflight.get("errors", [])
            preflight_info["errors"] = _errors_raw[:10]
            preflight_info["errors_truncated"] = len(_errors_raw) > 10
            logger.warning("Pre-route: %d error(s) (no courtyard overlaps to fix)",
                           preflight.get("error_count", 0))

    return preflight_info


def _op_run(
    pcb_path: str,
    freerouter_jar: str = "",
    passes: int = 1,
    remove_zones: bool = True,
    net_classes: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Synchronous autoroute — runs the full pipeline and waits for completion."""
    _pv_err = validate_project_path(pcb_path)
    if _pv_err:
        return {"error": _pv_err}

    if not (1 <= passes <= 10):
        return {"error": f"passes must be between 1 and 10, got {passes}"}

    jar_path = _find_freerouter_jar(freerouter_jar or None)
    if not jar_path:
        return {
            "error": (
                "FreeRouter JAR not found. Provide freerouter_jar path, "
                "set FREEROUTER_JAR env var, or place freerouting-2.1.0.jar "
                "in a known location."
            )
        }

    java_path = _find_java()
    if not java_path:
        return {"error": "Java runtime not found. Install Java 17+ (e.g. Amazon Corretto)."}

    with pcb_write_lock(pcb_path) as _acquired:
        if not _acquired:
            return busy_error(pcb_path)
        try:
            return _op_run_locked(
                pcb_path, jar_path, java_path, passes, remove_zones, net_classes,
            )
        except Exception as exc:
            # _autoroute_worker (the async path) already catches broadly here
            # and reports {"error": str(exc)} -- this sync path called
            # _run_full_autoroute with no wrapper at all, so the identical
            # failure mode (a subprocess error, a malformed .kicad_pro, etc.)
            # escaped the tool call as a raw exception instead of the
            # {"error": ...} envelope every other failure path returns.
            logger.error("autoroute run failed for %s: %s", pcb_path, exc)
            return {"error": str(exc)}


def _apply_net_classes(
    pcb_path: str, net_classes: Optional[Dict[str, Any]],
) -> tuple[list, Optional[Dict[str, Any]]]:
    """Write ``net_classes`` into the sibling .kicad_pro's net_settings, before
    routing (so the DSN export includes them). Returns ``(net_class_results,
    error)`` -- ``error`` is a ``{"error": ...}`` dict on failure, else None.

    Single source of truth for BOTH the synchronous (`run`) and async
    (`start`) autoroute paths -- previously only `_op_run_locked` (the
    synchronous path) applied net_classes at all; `_op_start`/
    `_autoroute_worker` (the async path) had no net_classes parameter
    whatsoever, so a caller using `start` with net_classes got no error and
    no effect. finding #19 of the 2026-09-23 full review's Phase 1 pass."""
    net_class_results: list = []
    if not net_classes:
        return net_class_results, None

    from kicad_mcp.tools.pcb_nets import _default_net_class
    stem = os.path.splitext(pcb_path)[0]
    pro_path = stem + ".kicad_pro"
    if not os.path.exists(pro_path):
        return net_class_results, {
            "error": (
                f"net_classes requires a .kicad_pro file at {pro_path}. "
                "Create one or use set_net_class separately."
            )
        }

    import json as _json

    with open(pro_path, "r") as f:
        project = _json.load(f)

    if "net_settings" not in project:
        project["net_settings"] = {
            "classes": [_default_net_class()],
            "meta": {"version": 4},
            "net_colors": None,
            "netclass_assignments": None,
            "netclass_patterns": [],
        }

    ns = project["net_settings"]
    classes = ns.get("classes", [])
    _raw_assignments = ns.get("netclass_assignments")
    assignments = _raw_assignments if _raw_assignments is not None else {}

    _KNOWN_NET_CLASS_KEYS = frozenset({
        "nets", "track_width_mm", "clearance_mm", "via_diameter_mm", "via_drill_mm",
    })
    for cls_name, cls_def in net_classes.items():
        # A misspelled key (e.g. "trackWidthMm") used to be silently
        # replaced by the hardcoded default below via .get(key, default)
        # -- the caller's override had no effect and no signal it was
        # ignored. Reject unknown keys instead of guessing what was meant.
        unknown = sorted(set(cls_def) - _KNOWN_NET_CLASS_KEYS)
        if unknown:
            return net_class_results, {
                "error": f"net_classes[{cls_name!r}] has unrecognized key(s) "
                         f"{unknown}; valid keys: {sorted(_KNOWN_NET_CLASS_KEYS)}"
            }
        nets = cls_def.get("nets", [])
        tw = cls_def.get("track_width_mm", 0.25)
        cl = cls_def.get("clearance_mm", 0.2)
        vd = cls_def.get("via_diameter_mm", 0.6)
        vr = cls_def.get("via_drill_mm", 0.3)

        # Find or create class
        existing = None
        for c in classes:
            if c.get("name") == cls_name:
                existing = c
                break
        if existing:
            existing["track_width"] = tw
            existing["clearance"] = cl
            existing["via_diameter"] = vd
            existing["via_drill"] = vr
        else:
            nc = _default_net_class()
            nc["name"] = cls_name
            nc["track_width"] = tw
            nc["clearance"] = cl
            nc["via_diameter"] = vd
            nc["via_drill"] = vr
            classes.append(nc)

        for net_name in nets:
            assignments[net_name] = cls_name

        net_class_results.append({
            "class": cls_name,
            "track_width_mm": tw,
            "nets_assigned": len(nets),
        })

    ns["classes"] = classes
    ns["netclass_assignments"] = assignments

    with open(pro_path, "w") as f:
        _json.dump(project, f, indent=2)
        f.write("\n")

    return net_class_results, None


def _op_run_locked(
    pcb_path: str,
    jar_path: str,
    java_path: str,
    passes: int,
    remove_zones: bool,
    net_classes: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """The lock-held body of _op_run -- split out so the lock's scope is
    exactly "everything that touches pcb_path or its sibling .kicad_pro",
    not accidentally narrower or wider."""
    # Apply net classes before routing (so DSN export includes them)
    net_class_results, _err = _apply_net_classes(pcb_path, net_classes)
    if _err is not None:
        return _err

    # Pre-flight placement check — catch issues before spending time on FreeRouter
    preflight_info = _run_preflight(pcb_path)

    result = _run_full_autoroute(
        pcb_path=pcb_path,
        jar_path=jar_path,
        java_path=java_path,
        passes=passes,
        remove_zones=remove_zones,
    )

    if net_class_results:
        result["net_classes_applied"] = net_class_results
    if preflight_info:
        result["preflight"] = preflight_info

    return result


def _op_start(
    pcb_path: str,
    freerouter_jar: str = "",
    passes: int = 1,
    remove_zones: bool = True,
    net_classes: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Start autorouting in the background. Returns a job_id immediately."""
    _pv_err = validate_project_path(pcb_path)
    if _pv_err:
        return {"error": _pv_err}

    if not (1 <= passes <= 10):
        return {"error": f"passes must be between 1 and 10, got {passes}"}

    jar_path = _find_freerouter_jar(freerouter_jar or None)
    if not jar_path:
        return {
            "error": (
                "FreeRouter JAR not found. Provide freerouter_jar path, "
                "set FREEROUTER_JAR env var, or place freerouting-2.1.0.jar "
                "in a known location."
            )
        }

    java_path = _find_java()
    if not java_path:
        return {"error": "Java runtime not found. Install Java 17+ (e.g. Amazon Corretto)."}

    # Identify the FreeRouter build NOW and return it in the submit response: this call
    # returns immediately while the job runs for minutes, so a version this project has
    # not validated is something the caller can act on (cancel, tell the user) before
    # the cost is paid -- not only learn from the poll result afterwards. Cached per jar,
    # so the worker's own check below costs nothing; done before the job is registered
    # so a slow probe can never leave a phantom "running" job behind.
    freerouter_info = _freerouter_version_info(java_path, jar_path)

    # Enforce concurrent job limit and clean up stale jobs
    with _autoroute_lock:
        _cleanup_stale_jobs()
        active = sum(
            1 for j in _autoroute_jobs.values() if j["status"] == "running"
        )
        if active >= MAX_CONCURRENT_JOBS:
            return {
                "error": (
                    f"Too many concurrent autoroute jobs ({active}). "
                    f"Maximum is {MAX_CONCURRENT_JOBS}. "
                    "Wait for a job to finish or cancel one."
                )
            }

    job_id = uuid.uuid4().hex[:8]

    with _autoroute_lock:
        _autoroute_jobs[job_id] = {
            "status": "running",
            "started": time.time(),
            "pcb_path": pcb_path,
            "passes": passes,
            "phase": "exporting",
            "current_pass": 0,
            "pid": None,
        }

    thread = threading.Thread(
        target=_autoroute_worker,
        kwargs={
            "job_id": job_id,
            "pcb_path": pcb_path,
            "jar_path": jar_path,
            "java_path": java_path,
            "passes": passes,
            "remove_zones": remove_zones,
            "net_classes": net_classes,
        },
        daemon=True,
    )
    thread.start()

    return {
        "job_id": job_id,
        "status": "submitted",
        "pcb_path": pcb_path,
        "passes": passes,
        "freerouter": freerouter_info,
        "note": "Use autoroute(operation='poll', job_id=...) to check progress.",
    }


def _op_poll(job_id: str) -> Dict[str, Any]:
    """Check the status of an async autoroute job."""
    with _autoroute_lock:
        if job_id not in _autoroute_jobs:
            return {
                "error": (
                    f"Unknown job_id: {job_id!r}. "
                    "Already retrieved or never submitted."
                )
            }

        job = _autoroute_jobs[job_id]
        elapsed = round(time.time() - job["started"], 1)

        if job["status"] == "running":
            return {
                "status": "running",
                "elapsed_s": elapsed,
                "phase": job.get("phase", "unknown"),
                "current_pass": job.get("current_pass", 0),
                "total_passes": job["passes"],
            }

        # Done, error, or cancelled — retrieve and clean up
        result = dict(job)
        del _autoroute_jobs[job_id]

    return {
        "status": result["status"],
        "elapsed_s": result.get("elapsed", elapsed),
        "result": result.get("result", {}),
    }


def _op_cancel(job_id: str) -> Dict[str, Any]:
    """Cancel a running async autoroute job."""
    with _autoroute_lock:
        if job_id not in _autoroute_jobs:
            return {
                "error": (
                    f"Unknown job_id: {job_id!r}. "
                    "Already retrieved or never submitted."
                )
            }

        job = _autoroute_jobs[job_id]
        if job["status"] != "running":
            return {
                "error": (
                    f"Job {job_id} is not running "
                    f"(status: {job['status']})"
                )
            }

        elapsed = round(time.time() - job["started"], 1)
        job["status"] = "cancelled"
        job["elapsed"] = elapsed
        job["result"] = {"error": f"Cancelled by user after {elapsed}s"}

        # Kill the FreeRouter subprocess
        pid = job.get("pid")

    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
            logger.info("Sent SIGTERM to FreeRouter PID %d", pid)
        except ProcessLookupError:
            pass  # Already exited
        except Exception as exc:
            logger.warning("Failed to kill PID %d: %s", pid, exc)

    return {
        "status": "cancelled",
        "job_id": job_id,
        "elapsed_s": elapsed,
    }


def _op_list_jobs() -> Dict[str, Any]:
    """List all tracked autoroute jobs and their current status."""
    now = time.time()
    with _autoroute_lock:
        jobs = {
            jid: {
                "status": j["status"],
                "elapsed_s": round(now - j["started"], 1),
                "pcb_path": j.get("pcb_path", ""),
                "phase": j.get("phase", ""),
                "current_pass": j.get("current_pass", 0),
                "total_passes": j.get("passes", 1),
            }
            for jid, j in _autoroute_jobs.items()
        }
    return {"jobs": jobs, "count": len(jobs)}


def register_pcb_autoroute_tools(mcp: FastMCP) -> None:
    """Register the autoroute domain router."""

    @mcp.tool(
        annotations={
            # run/start clear zones and replace routing with FreeRouter's
            # output; a total FreeRouter failure now
            # leaves pcb_path untouched (see _import_ses), but a partial/
            # worse-than-input result is a real possible outcome, not a
            # pure read.
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        }
    )
    def autoroute(
        operation: str,
        *,
        pcb_path: Optional[str] = None,
        freerouter_jar: str = "",
        passes: int = 1,
        remove_zones: bool = True,
        net_classes: Optional[Dict[str, Any]] = None,
        job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """PCB autorouting via FreeRouter (Specctra DSN/SES pipeline).

        Operations:
          run(pcb_path, freerouter_jar="", passes=1, remove_zones=True,
              net_classes=None)
              -> {status, pcb_path, tracks_after, vias_after, unconnected_after_routing,
                  complete, escalated, dsn_area_clearance, passes_run,
                  best_unconnected, note, net_classes_applied?, preflight?}
              `status: "ok"` means the pipeline ran and the routes were imported, NOT
              that the board is finished: check `complete` (True iff
              unconnected_after_routing == 0) before treating the board as routed.
              `dsn_area_clearance` is True when the router was told that a footprint
              keepout has no clearance halo (as in KiCad): FreeRouter >= 2.6.0 on a
              board with keepouts. Without it a pad against a keepout -- the ICS-43434
              microphone's ring-shaped ground pad -- cannot be reached; FreeRouter
              older FreeRouter ignores the rule, so there that pad stays unconnected and
              `complete` is False.
              `preflight`, when present, says what the placement pre-check did before
              routing. If it nudged footprints apart, `preflight.components_moved` is the
              count and `preflight.moves` lists each as {reference, from: [x, y],
              to: [x, y], rotation} in mm -- a script-generated placement must adopt
              those or the next regeneration reverts them and the routing no longer
              matches.
              Synchronous autoroute — waits for completion. Use for short
              routes. The result is reproducible for a given board and pass number
              (the DSN order is pinned), but depends on that order: set passes > 1 to
              retry with different seeded orders and keep the best (fewest
              unconnected) result.

          start(pcb_path, freerouter_jar="", passes=1, remove_zones=True)
              -> {job_id, status, pcb_path, passes, note}
              Start autorouting in the background. Returns immediately.
              Use poll(job_id) to check progress.

          poll(job_id)
              -> {status: "running"|"done"|"error"|"cancelled",
                  elapsed_s, phase?, result?}
              Check the status of an async autoroute job. Completed/failed
              jobs are removed from tracking after retrieval.

          cancel(job_id)
              -> {status: "cancelled", job_id, elapsed_s}
              Cancel a running async autoroute job. Kills the FreeRouter
              subprocess if it is still running.

          list_jobs()
              -> {jobs: {job_id: {...}}, count}
              List all tracked autoroute jobs and their current status.
        """
        if operation == "run":
            if pcb_path is None:
                return {"error": "operation='run' requires 'pcb_path'"}
            return _op_run(
                pcb_path=pcb_path,
                freerouter_jar=freerouter_jar,
                passes=passes,
                remove_zones=remove_zones,
                net_classes=net_classes,
            )
        if operation == "start":
            if pcb_path is None:
                return {"error": "operation='start' requires 'pcb_path'"}
            return _op_start(
                pcb_path=pcb_path,
                freerouter_jar=freerouter_jar,
                passes=passes,
                remove_zones=remove_zones,
                net_classes=net_classes,
            )
        if operation == "poll":
            if job_id is None:
                return {"error": "operation='poll' requires 'job_id'"}
            return _op_poll(job_id)
        if operation == "cancel":
            if job_id is None:
                return {"error": "operation='cancel' requires 'job_id'"}
            return _op_cancel(job_id)
        if operation == "list_jobs":
            return _op_list_jobs()
        return {
            "error": (
                f"unknown operation {operation!r}; "
                f"valid: run|start|poll|cancel|list_jobs"
            )
        }
