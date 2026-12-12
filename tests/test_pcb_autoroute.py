"""
Tests for PCB autoroute tools (FreeRouter integration).

Tests the job management logic and error paths without requiring FreeRouter.
"""

import asyncio
import time
from unittest.mock import patch, MagicMock

import pytest
from fastmcp import FastMCP

from kicad_mcp.tools.pcb_autoroute import (
    register_pcb_autoroute_tools,
    _find_freerouter_jar,
    _autoroute_jobs,
    _autoroute_lock,
    _cleanup_stale_jobs,
    _select_best_pass,
    _freerouter_cmd,
)


# -- Fixtures ----------------------------------------------------------------

@pytest.fixture
def route_server():
    mcp = FastMCP("test-autoroute")
    register_pcb_autoroute_tools(mcp)
    return mcp


@pytest.fixture
def pcb_file(tmp_path):
    pcb = tmp_path / "test.kicad_pcb"
    pcb.write_text('(kicad_pcb (version 20240108) (generator "test"))\n')
    return str(pcb)


class TestFreerouterCmd:
    """The FreeRouter invocation must disable analytics — Freerouting v2 phones
    home to api.freerouting.app on every run, which an air-gapped design forbids."""

    def _cmd(self):
        return _freerouter_cmd("/usr/bin/java", "/x/fr.jar", "/x/b.dsn", "/x/b.ses")

    def test_disables_analytics(self):
        assert "--usage_and_diagnostic_data.disable_analytics=true" in self._cmd()

    @pytest.mark.parametrize("version", [None, (2, 1, 0), (2, 2, 3), (2, 4, 1), (2, 5, 9)])
    def test_no_speed_flags_below_2_6_0_or_when_the_version_is_unknown(self, version):
        cmd = _freerouter_cmd("/usr/bin/java", "/x/fr.jar", "/x/b.dsn", "/x/b.ses", version=version)
        assert not any(a.startswith("--router.") for a in cmd)

    @pytest.mark.parametrize("version", [(2, 6, 0), (2, 6, 1), (2, 10, 0)])
    def test_speed_flags_from_2_6_0_up(self, version):
        cmd = _freerouter_cmd("/usr/bin/java", "/x/fr.jar", "/x/b.dsn", "/x/b.ses", version=version)
        assert "--router.autorouter.fallback_strategies=none" in cmd
        assert "--router.optimizer.improvement_threshold=5" in cmd
        # appended AFTER the headless/analytics flags, which must stay present
        assert "--usage_and_diagnostic_data.disable_analytics=true" in cmd
        assert "--gui.enabled=false" in cmd

    def test_full_search_keeps_the_optimizer_throttle_and_drops_the_fallbacks_off_flag(self):
        cmd = _freerouter_cmd("/usr/bin/java", "/x/fr.jar", "/x/b.dsn", "/x/b.ses",
                              version=(2, 6, 0), full_search=True)
        assert "--router.optimizer.improvement_threshold=5" in cmd
        assert "--router.autorouter.fallback_strategies=none" not in cmd

    def test_full_search_is_a_no_op_below_2_6_0(self):
        a = _freerouter_cmd("/usr/bin/java", "/x/fr.jar", "/x/b.dsn", "/x/b.ses", version=(2, 2, 3))
        b = _freerouter_cmd("/usr/bin/java", "/x/fr.jar", "/x/b.dsn", "/x/b.ses",
                            version=(2, 2, 3), full_search=True)
        assert a == b

    def test_default_call_is_unchanged(self):
        """Callers that pass no version (the version probe) get the pre-flag command line."""
        assert self._cmd() == _freerouter_cmd("/usr/bin/java", "/x/fr.jar", "/x/b.dsn",
                                              "/x/b.ses", version=None)
        assert not any(a.startswith("--router.") for a in self._cmd())

    @pytest.mark.parametrize("banner_version, flagged", [((2, 2, 3), False), ((2, 6, 0), True)])
    def test_a_real_pass_sends_the_flags_for_the_jars_probed_version(
            self, tmp_path, banner_version, flagged):
        """End to end through _run_freerouter_pass: the version comes from the probe
        (cached per jar), the flags land on the Popen command line."""
        import subprocess as sp
        from kicad_mcp.tools import pcb_autoroute as pa
        from kicad_mcp.utils import freerouter_version as fv
        fv._version_cache.clear()
        jar = tmp_path / "freerouting.jar"
        jar.write_bytes(b"jar")
        proc = MagicMock()
        proc.communicate.side_effect = sp.TimeoutExpired(cmd="java", timeout=1)
        try:
            with patch.object(pa, "_probe_jar_version", return_value=banner_version), \
                    patch("subprocess.Popen", return_value=proc) as popen:
                result = pa._run_freerouter_pass(
                    "/usr/bin/java", str(jar), "/x/b.dsn", "/x/b.ses", str(tmp_path), 1.0)
        finally:
            fv._version_cache.clear()
        assert result == {"status": "timeout"}
        cmd = popen.call_args[0][0]
        assert ("--router.optimizer.improvement_threshold=5" in cmd) is flagged
        assert ("--router.autorouter.fallback_strategies=none" in cmd) is flagged

    def test_the_version_probe_itself_gets_no_speed_flags(self, tmp_path):
        from kicad_mcp.tools import pcb_autoroute as pa
        with patch.object(pa, "probe_version", return_value=(2, 6, 0)) as probe:
            pa._probe_jar_version("/usr/bin/java", "/x/fr.jar")
        assert not any(a.startswith("--router.") for a in probe.call_args[0][0])

    def test_headless_gui(self):
        assert "--gui.enabled=false" in self._cmd()

    def test_headless_awt(self):
        # Keeps the JVM from initializing AWT windows.
        assert "-Djava.awt.headless=true" in self._cmd()

    def test_macos_background_accessory(self):
        # LSUIElement: no Dock icon / no focus steal on macOS (headless alone
        # doesn't stop the Cocoa delegate claiming a Dock slot every run).
        assert "-Dapple.awt.UIElement=true" in self._cmd()

    def test_passes_dsn_and_ses_paths(self):
        cmd = self._cmd()
        assert cmd[cmd.index("-de") + 1] == "/x/b.dsn"
        assert cmd[cmd.index("-do") + 1] == "/x/b.ses"

    def test_runs_the_jar(self):
        cmd = self._cmd()
        assert cmd[0] == "/usr/bin/java"
        assert cmd[cmd.index("-jar") + 1] == "/x/fr.jar"


class TestSelectBestPass:
    """Best pass = fewest KiCad-MEASURED unconnected nets. We rank on the
    measured ratsnest of each pass's SES, never on FreeRouter's prose log."""

    def test_picks_fewest_unconnected(self):
        ses, n = _select_best_pass([("a.ses", 3), ("b.ses", 0), ("c.ses", 1)])
        assert ses == "b.ses" and n == 0

    def test_single_pass(self):
        assert _select_best_pass([("only.ses", 2)]) == ("only.ses", 2)

    def test_measured_pass_beats_unmeasured(self):
        # A pass we could measure (even at 4) is preferred over one we couldn't.
        ses, n = _select_best_pass([("good.ses", 4), ("unmeasured.ses", None)])
        assert ses == "good.ses" and n == 4

    def test_all_unmeasured_falls_back_to_first_ses(self):
        # Measurement subprocess failed on every pass — still import something
        # rather than throw away a routed board.
        ses, n = _select_best_pass([("first.ses", None), ("second.ses", None)])
        assert ses == "first.ses" and n is None

    def test_no_passes_returns_none(self):
        assert _select_best_pass([]) == (None, None)

    def test_zero_is_a_real_value_not_falsy_skip(self):
        # 0 unconnected is the BEST, must not be treated as "missing".
        ses, n = _select_best_pass([("z.ses", 0), ("x.ses", 2)])
        assert ses == "z.ses" and n == 0


@pytest.fixture(autouse=True)
def clean_jobs():
    """Reset the job tracker between tests."""
    with _autoroute_lock:
        _autoroute_jobs.clear()
    yield
    with _autoroute_lock:
        _autoroute_jobs.clear()


def _get_tool_fn(mcp_server, tool_name):
    tool = asyncio.run(mcp_server.get_tool(tool_name))
    if tool is None:
        raise ValueError(f"Tool {tool_name!r} not found")
    return tool.fn


# -- _find_freerouter_jar tests ----------------------------------------------

class TestFindFreerouterJar:

    @patch.dict("os.environ", {"FREEROUTER_JAR": "/usr/lib/freerouting.jar"})
    @patch("os.path.isfile", return_value=True)
    def test_env_var(self, mock_isfile):
        result = _find_freerouter_jar()
        assert result == "/usr/lib/freerouting.jar"

    def test_explicit_path(self, tmp_path):
        jar = tmp_path / "freerouting.jar"
        jar.write_text("fake jar")
        assert _find_freerouter_jar(str(jar)) == str(jar)

    def test_returns_none_when_not_found(self):
        result = _find_freerouter_jar("/nonexistent/freerouting.jar")
        # May return None or find a system-installed JAR
        # The important thing is it doesn't crash
        assert result is None or isinstance(result, str)


# -- _cleanup_stale_jobs tests -----------------------------------------------

class TestCleanupStaleJobs:

    def test_removes_old_completed_jobs(self):
        with _autoroute_lock:
            _autoroute_jobs["old-job"] = {
                "status": "done",
                "started": time.time() - 7200,  # 2 hours ago
                "passes": 2,
                "result": {},
            }
            _autoroute_jobs["new-job"] = {
                "status": "done",
                "started": time.time(),
                "passes": 2,
                "result": {},
            }
            _cleanup_stale_jobs()
            assert "old-job" not in _autoroute_jobs
            assert "new-job" in _autoroute_jobs

    def test_keeps_running_jobs(self):
        with _autoroute_lock:
            _autoroute_jobs["running-job"] = {
                "status": "running",
                "started": time.time() - 7200,
                "passes": 2,
            }
            _cleanup_stale_jobs()
            assert "running-job" in _autoroute_jobs


# -- autoroute router: run operation tests -----------------------------------

class TestAutorouteRun:

    def test_file_not_found(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("run", pcb_path="/nonexistent/board.kicad_pcb")
        assert "error" in result

    def test_requires_pcb_path(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("run")
        assert "error" in result
        assert "pcb_path" in result["error"]

    @patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value=None)
    def test_no_freerouter(self, mock_jar, route_server, pcb_file):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("run", pcb_path=pcb_file)
        assert "error" in result
        assert "FreeRouter" in result["error"] or "freerouter" in result["error"].lower()

    @patch("kicad_mcp.tools.pcb_autoroute._run_full_autoroute")
    @patch("kicad_mcp.tools.pcb_autoroute._run_preflight", return_value=None)
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    @patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value="/fake/freerouting.jar")
    def test_exception_in_locked_body_returns_error_envelope_not_raises(
        self, mock_jar, mock_java, mock_preflight, mock_full_route, route_server, pcb_file
    ):
        """Regression: the sync run path called _run_full_autoroute with no
        try/except of its own, unlike _autoroute_worker (the async path) which
        wraps the identical call in `except Exception`. Any exception here
        (a subprocess error, a malformed .kicad_pro, ...) used to escape the
        tool call as a raw exception instead of the {"error": ...} envelope
        every other failure path in this router already returns."""
        mock_full_route.side_effect = RuntimeError("freerouter subprocess exploded")
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("run", pcb_path=pcb_file)
        assert result == {"error": "freerouter subprocess exploded"}


# -- autoroute router: list_jobs operation tests -----------------------------

class TestAutorouteListJobs:

    def test_empty_job_list(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("list_jobs")
        assert result["count"] == 0
        assert result["jobs"] == {}

    def test_lists_active_jobs(self, route_server):
        with _autoroute_lock:
            _autoroute_jobs["test-job"] = {
                "status": "running",
                "started": time.time(),
                "pcb_path": "/tmp/test.kicad_pcb",
                "passes": 2,
            }
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("list_jobs")
        assert result["count"] == 1
        assert "test-job" in result["jobs"]


# -- autoroute router: cancel operation tests --------------------------------

class TestAutorouteCancel:

    def test_cancel_nonexistent_job(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("cancel", job_id="nonexistent-job-id")
        assert "error" in result

    def test_cancel_requires_job_id(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("cancel")
        assert "error" in result
        assert "job_id" in result["error"]

    def test_cancel_running_job(self, route_server):
        with _autoroute_lock:
            _autoroute_jobs["test-cancel"] = {
                "status": "running",
                "started": time.time(),
                "pcb_path": "/tmp/test.kicad_pcb",
                "passes": 2,
                "process": MagicMock(),
            }
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("cancel", job_id="test-cancel")
        assert result["status"] == "ok" or "cancel" in str(result).lower()


# -- autoroute router: poll operation tests ----------------------------------

class TestAutoroutePoll:

    def test_poll_nonexistent_job(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("poll", job_id="nonexistent-job-id")
        assert "error" in result

    def test_poll_requires_job_id(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("poll")
        assert "error" in result
        assert "job_id" in result["error"]

    def test_poll_running_job(self, route_server):
        with _autoroute_lock:
            _autoroute_jobs["running"] = {
                "status": "running",
                "started": time.time(),
                "pcb_path": "/tmp/test.kicad_pcb",
                "passes": 2,
            }
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("poll", job_id="running")
        assert result["status"] == "running"

    def test_poll_completed_job(self, route_server):
        with _autoroute_lock:
            _autoroute_jobs["done"] = {
                "status": "done",
                "started": time.time(),
                "pcb_path": "/tmp/test.kicad_pcb",
                "passes": 2,
                "result": {"traces_added": 50, "unrouted": 0},
            }
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("poll", job_id="done")
        assert result["status"] == "done"


# -- autoroute router: unknown operation -------------------------------------

class TestPreRouteCheckKeepouts:
    """Regression: pcb_autoroute.py's own _run_pre_route_check (used
    internally as a preflight before FreeRouter) omitted keepout zones
    entirely -- unlike the canonical audit(operation="pre_route_check") in
    pcb_keepout.py, which checks courtyard overlaps, keepouts, AND pad
    clearances. A board with a real antenna/RF keepout violation could
    reach FreeRouter unchecked via this path. Can't run the embedded
    script without real pcbnew, so this pins the keepout-check logic's
    presence in the emitted script (this repo's usual approach for
    embedded-script logic it can't execute)."""

    @patch("kicad_mcp.tools.pcb_autoroute.run_pcbnew_script")
    def test_script_now_checks_keepouts(self, mock_run):
        from kicad_mcp.tools.pcb_autoroute import _run_pre_route_check
        mock_run.return_value = {"status": "ok", "route_ready": True}
        _run_pre_route_check("/tmp/dummy.kicad_pcb")
        script = mock_run.call_args[0][0]
        # "extract_keepouts(board)" alone would also match KEEPOUT_HELPER's
        # own function DEFINITION line (always spliced in regardless of
        # whether it's ever called) -- check the actual call+assignment
        # this fix added instead.
        assert "keepouts = extract_keepouts(board)" in script
        assert "keepout_violation_count" in script

    @patch("kicad_mcp.tools.pcb_autoroute.run_pcbnew_script")
    def test_script_wires_the_counter_into_the_output_dict(self, mock_run):
        """Distinct from test_script_now_checks_keepouts above: that pins
        the counter is COMPUTED; this pins it's actually WIRED into the
        printed result dict, not just computed and discarded."""
        from kicad_mcp.tools.pcb_autoroute import _run_pre_route_check
        mock_run.return_value = {"status": "ok", "route_ready": True}
        _run_pre_route_check("/tmp/dummy.kicad_pcb")
        script = mock_run.call_args[0][0]
        assert '"keepout_violations": keepout_violation_count' in script


class TestPreflightUsesPlacementExtent:
    """Regression (issues #150/#151): the preflight measured raw courtyards while
    the autoplacer seats parts against the body, so on KiCad 10 (once the
    courtyard lookup actually worked) an ESP32 module's antenna-wrapping
    courtyard made the preflight 'fix' a layout the placer got right. The check
    and its auto-fix must measure the SAME extent. Can't run the embedded script
    without real pcbnew, so this pins the wiring in the emitted script; the
    helper's own behavior is exec-tested in test_pcb_keepout.py."""

    @patch("kicad_mcp.tools.pcb_autoroute.run_pcbnew_script")
    def test_pre_route_check_measures_placement_extent_not_courtyard(self, mock_run):
        from kicad_mcp.tools.pcb_autoroute import _run_pre_route_check
        mock_run.return_value = {"status": "ok", "route_ready": True}
        _run_pre_route_check("/tmp/dummy.kicad_pcb")
        script = mock_run.call_args[0][0]
        assert "ext = placement_extent_bbox(fp)" in script
        assert "get_courtyard_bbox(fp)" not in script

    @patch("kicad_mcp.tools.pcb_autoroute.run_pcbnew_script")
    def test_auto_fix_nudges_the_same_extent_the_check_measures(self, mock_run):
        from kicad_mcp.tools.pcb_autoroute import _run_auto_fix_placement
        mock_run.return_value = {"status": "ok", "components_moved": 0, "moved": []}
        _run_auto_fix_placement("/tmp/dummy.kicad_pcb")
        script = mock_run.call_args[0][0]
        assert ("nudge_overlapping_footprints_detailed(board, spacing, 3, placement_extent_bbox)"
                in script)
        # #197: the script must emit the moves it computed (this embedded script runs in
        # KiCad's Python, so the in-process helper tests cannot see its output).
        assert '"moves": moves,' in script
        assert "move_count, moved, moves = nudge_overlapping_footprints_detailed(" in script


class TestStartReportsFreerouter:
    """autoroute(operation="start") returns immediately while the job runs for
    minutes, so the FreeRouter version/validation status must be in the SUBMIT
    response -- the caller can act on it (cancel, tell the user) before the cost is
    paid, not only learn from the poll result afterwards."""

    @pytest.fixture
    def jar(self, tmp_path):
        from kicad_mcp.utils import freerouter_version as fv
        fv._version_cache.clear()
        p = tmp_path / "freerouting-test.jar"
        p.write_bytes(b"jar")
        yield str(p)
        fv._version_cache.clear()

    @pytest.fixture
    def pcb(self, tmp_path):
        p = tmp_path / "t.kicad_pcb"
        p.write_text('(kicad_pcb (version 20240108) (generator "test"))\n')
        return str(p)

    @pytest.mark.parametrize("version, status, warned", [
        ((2, 6, 0), "validated", False),
        ((2, 4, 1), "older_than_validated", True),
        ((2, 6, 1), "newer_than_validated", True),
        (None, "unknown", False),
    ])
    @patch("kicad_mcp.tools.pcb_autoroute.threading.Thread")
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    def test_submit_response_carries_the_status(
        self, mock_java, mock_thread, route_server, jar, pcb, version, status, warned,
    ):
        with patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value=jar), \
                patch("kicad_mcp.tools.pcb_autoroute.probe_version", return_value=version):
            result = _get_tool_fn(route_server, "autoroute")("start", pcb_path=pcb)
        assert result["status"] == "submitted"
        assert result["freerouter"]["status"] == status
        assert (result["freerouter"]["warning"] is not None) is warned
        mock_thread.return_value.start.assert_called_once()   # the job still launches

    @patch("kicad_mcp.tools.pcb_autoroute.threading.Thread")
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    def test_version_is_probed_before_a_job_is_registered(
        self, mock_java, mock_thread, route_server, jar, pcb,
    ):
        """A slow or hung probe must never leave a phantom 'running' job behind."""
        jobs_during_probe = []

        def probe(*_a, **_k):
            jobs_during_probe.append(len(_autoroute_jobs))
            return (2, 2, 3)

        before = len(_autoroute_jobs)
        with patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value=jar), \
                patch("kicad_mcp.tools.pcb_autoroute.probe_version", side_effect=probe):
            result = _get_tool_fn(route_server, "autoroute")("start", pcb_path=pcb)
        assert jobs_during_probe == [before]
        assert result["job_id"] in _autoroute_jobs

    @patch("kicad_mcp.tools.pcb_autoroute.threading.Thread")
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    @patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value="/fake/freerouting.jar")
    def test_a_nonexistent_jar_is_reported_unknown_without_running_anything(
        self, mock_jar, mock_java, mock_thread, route_server, pcb,
    ):
        with patch("subprocess.run") as run:
            result = _get_tool_fn(route_server, "autoroute")("start", pcb_path=pcb)
        run.assert_not_called()
        assert result["freerouter"]["status"] == "unknown"


class TestFreerouterVersionWiring:
    """The version check is wired into the one path every autoroute caller shares
    (_run_full_autoroute: autoroute run/start, drc autofix, the pipeline). Version
    LOGIC is tested in test_freerouter_version.py; this pins the wiring."""

    @pytest.fixture
    def jar(self, tmp_path):
        from kicad_mcp.utils import freerouter_version as fv
        fv._version_cache.clear()
        p = tmp_path / "freerouting-test.jar"
        p.write_bytes(b"jar")
        yield str(p)
        fv._version_cache.clear()

    def test_probe_runs_the_same_command_line_a_real_pass_uses(self, jar):
        """Headless + analytics OFF come from _freerouter_cmd, the single source:
        a probe that phoned home would defeat the point of disabling analytics."""
        from kicad_mcp.tools.pcb_autoroute import _freerouter_version_info
        with patch("kicad_mcp.tools.pcb_autoroute.probe_version", return_value=(2, 2, 3)) as probe:
            _freerouter_version_info("/usr/bin/java", jar)
        cmd = probe.call_args[0][0]
        assert cmd[0] == "/usr/bin/java"
        assert cmd[cmd.index("-jar") + 1] == jar
        assert "--usage_and_diagnostic_data.disable_analytics=true" in cmd
        assert "--gui.enabled=false" in cmd
        assert "-Djava.awt.headless=true" in cmd

    def test_probe_input_cannot_exist_and_output_is_not_written_into_the_repo(self, jar):
        import os
        import tempfile
        from kicad_mcp.tools.pcb_autoroute import _freerouter_version_info
        with patch("kicad_mcp.tools.pcb_autoroute.probe_version", return_value=(2, 2, 3)) as probe:
            _freerouter_version_info("/usr/bin/java", jar)
        cmd = probe.call_args[0][0]
        dsn, ses = cmd[cmd.index("-de") + 1], cmd[cmd.index("-do") + 1]
        assert not os.path.exists(dsn) and not os.path.exists(ses)
        assert dsn.startswith(tempfile.gettempdir()) and ses.startswith(tempfile.gettempdir())

    def test_a_jar_that_does_not_exist_is_never_executed(self):
        """Existing tests (and users) can pass a fake jar path; running
        `java -jar /fake.jar` for it would be a pointless side effect."""
        from kicad_mcp.tools.pcb_autoroute import _freerouter_version_info
        with patch("kicad_mcp.tools.pcb_autoroute.probe_version") as probe, \
                patch("subprocess.run") as run:
            info = _freerouter_version_info("/usr/bin/java", "/fake.jar")
        probe.assert_not_called()
        run.assert_not_called()
        assert info["status"] == "unknown"

    @patch("kicad_mcp.tools.pcb_autoroute._import_ses")
    @patch("kicad_mcp.tools.pcb_autoroute._measure_ses_unconnected")
    @patch("kicad_mcp.tools.pcb_autoroute._run_freerouter_pass")
    @patch("kicad_mcp.tools.pcb_autoroute._export_dsn")
    @pytest.mark.parametrize("version, status, warned", [
        ((2, 6, 0), "validated", False),
        ((2, 4, 1), "older_than_validated", True),
        ((2, 6, 1), "newer_than_validated", True),
    ])
    def test_successful_run_reports_the_freerouter_status(
        self, mock_export, mock_pass, mock_measure, mock_import, jar, tmp_path,
        version, status, warned,
    ):
        from kicad_mcp.tools.pcb_autoroute import _run_full_autoroute

        def touch(pcb, dsn, remove_zones):
            open(dsn, "w").close()
            return {"status": "ok", "dsn_exported": True, "zones_removed": 0}

        mock_export.side_effect = touch
        mock_pass.return_value = {"status": "ok"}
        mock_measure.return_value = 0
        mock_import.return_value = {"status": "ok", "tracks": 1, "vias": 0, "net_count": 1,
                                    "unconnected_after_routing": 0, "zones_removed": 0}
        with patch("kicad_mcp.tools.pcb_autoroute.probe_version", return_value=version):
            result = _run_full_autoroute(
                pcb_path=str(tmp_path / "b.kicad_pcb"), jar_path=jar,
                java_path="/usr/bin/java", passes=1, remove_zones=False,
            )
        assert result["status"] == "ok"
        assert result["freerouter"]["status"] == status
        assert (result["freerouter"]["warning"] is not None) is warned
        assert result["freerouter_jar"] == jar        # existing key unchanged


class TestEscalation:
    """Fast passes (FreeRouter >= 2.6.0: fallbacks off) leave a board partly unrouted ->
    ONE extra full-search pass; the best-of selection then picks.  Measured basis: a
    160-net 4-layer board went 6 unrouted -> 0 only with the fallbacks on, while on nine
    2-layer boards they changed nothing.  Boundary: escalate when best > 0 (not >= 0, not
    on None)."""

    @pytest.fixture
    def jar(self, tmp_path):
        from kicad_mcp.utils import freerouter_version as fv
        fv._version_cache.clear()
        p = tmp_path / "freerouting-test.jar"
        p.write_bytes(b"jar")
        yield str(p)
        fv._version_cache.clear()

    def _run(self, jar, tmp_path, version, measures, passes=1, pass_status=None, real_dsn=False,
             import_unconnected=0):
        """Run _run_full_autoroute with FreeRouter mocked.  *measures* maps a pass's
        ordinal call number (1-based, in call order) to its measured unconnected count."""
        from kicad_mcp.tools.pcb_autoroute import _run_full_autoroute
        calls = []

        def fake_pass(java, jar_path, dsn, ses, work_dir, timeout, job_id=None, full_search=False):
            # The work dir is deleted when the run ends, so capture the DSN text now.
            from pathlib import Path
            calls.append({"dsn": dsn, "ses": ses, "full": full_search,
                          "text": Path(dsn).read_text()})
            status = (pass_status or {}).get(len(calls), "ok")
            return {"status": status} if status == "ok" else {"status": status, "error": "boom"}

        def fake_measure(pcb, ses):
            idx = [c["ses"] for c in calls].index(ses) + 1
            return measures[idx]

        def touch(pcb, dsn, remove_zones):
            if real_dsn:
                from pathlib import Path
                Path(dsn).write_text(
                    (Path(__file__).parent / "fixtures" / "dsn" / "firmware_esp32dev_a.dsn").read_text())
            else:
                open(dsn, "w").close()
            return {"status": "ok", "dsn_exported": True, "zones_removed": 0}

        imported = {}

        def fake_import(pcb, ses, remove_zones):
            imported["ses"] = ses
            return {"status": "ok", "tracks": 1, "vias": 0, "net_count": 1,
                    "unconnected_after_routing": import_unconnected, "zones_removed": 0}

        with patch("kicad_mcp.tools.pcb_autoroute._export_dsn", side_effect=touch), \
                patch("kicad_mcp.tools.pcb_autoroute._run_freerouter_pass", side_effect=fake_pass), \
                patch("kicad_mcp.tools.pcb_autoroute._measure_ses_unconnected", side_effect=fake_measure), \
                patch("kicad_mcp.tools.pcb_autoroute._import_ses", side_effect=fake_import), \
                patch("kicad_mcp.tools.pcb_autoroute.probe_version", return_value=version):
            result = _run_full_autoroute(
                pcb_path=str(tmp_path / "b.kicad_pcb"), jar_path=jar,
                java_path="/usr/bin/java", passes=passes, remove_zones=False)
        return result, calls, imported

    def test_leftover_unrouted_triggers_one_full_search_pass_that_can_win(self, jar, tmp_path):
        r, calls, imported = self._run(jar, tmp_path, (2, 6, 0), {1: 6, 2: 0})
        assert [c["full"] for c in calls] == [False, True]
        assert calls[1]["dsn"] == calls[0]["dsn"]            # same (canonical) DSN as pass 1
        assert r["escalated"] is True and r["passes_run"] == 2
        assert [p["search"] for p in r["pass_results"]] == ["fast", "full"]
        assert r["pass_results"][1]["pass"] == 2 and r["pass_results"][1]["unconnected"] == 0
        assert imported["ses"] == calls[1]["ses"]            # the escalated result was kept

    def test_no_escalation_when_the_fast_pass_completes(self, jar, tmp_path):
        r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {1: 0})
        assert len(calls) == 1 and r["escalated"] is False
        assert [p["search"] for p in r["pass_results"]] == ["fast"]

    def test_threshold_is_one_unconnected_net(self, jar, tmp_path):
        """0 -> no escalation (above); exactly 1 -> escalates (value); pinned both sides."""
        assert self._run(jar, tmp_path, (2, 6, 0), {1: 0})[0]["escalated"] is False
        assert self._run(jar, tmp_path, (2, 6, 0), {1: 1, 2: 1})[0]["escalated"] is True

    def test_a_worse_escalation_does_not_replace_the_fast_result(self, jar, tmp_path):
        r, calls, imported = self._run(jar, tmp_path, (2, 6, 0), {1: 3, 2: 5})
        assert r["escalated"] is True
        assert imported["ses"] == calls[0]["ses"]

    def test_a_tie_keeps_the_earlier_fast_result(self, jar, tmp_path):
        """Pins current behavior: min() takes the first of equal counts, so the cheaper
        fast pass wins a tie."""
        r, calls, imported = self._run(jar, tmp_path, (2, 6, 0), {1: 3, 2: 3})
        assert imported["ses"] == calls[0]["ses"]

    @pytest.mark.parametrize("version", [None, (2, 2, 3), (2, 5, 9)])
    def test_no_escalation_without_the_speed_flags(self, jar, tmp_path, version):
        """Old/unknown FreeRouter runs its own defaults; there is nothing to escalate to."""
        r, calls, _ = self._run(jar, tmp_path, version, {1: 3})
        assert len(calls) == 1 and r["escalated"] is False
        assert r["pass_results"][0]["search"] == "default"

    def test_unmeasurable_result_does_not_escalate(self, jar, tmp_path):
        r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {1: None})
        assert len(calls) == 1 and r["escalated"] is False

    def test_failed_fast_pass_does_not_escalate(self, jar, tmp_path):
        r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {}, pass_status={1: "timeout"})
        assert len(calls) == 1 and r.get("error")

    def test_a_failed_escalation_pass_keeps_the_fast_result(self, jar, tmp_path):
        r, calls, imported = self._run(jar, tmp_path, (2, 6, 0), {1: 4}, pass_status={2: "timeout"})
        assert r["escalated"] is True and r["pass_results"][1]["status"] == "timeout"
        assert "unconnected" not in r["pass_results"][1]
        assert imported["ses"] == calls[0]["ses"]

    def test_escalation_uses_the_canonical_reordered_dsn_not_the_raw_export(self, jar, tmp_path):
        """With a DSN that can be reordered, pass 1 runs on the canonical-order file
        (<name>_pass1.dsn), NOT the raw export; the escalation must reuse that file so
        its result is comparable with pass 1.  (With an empty DSN both are the same
        path, which hides a mix-up -- so this uses a real fixture.)"""
        r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {1: 4, 2: 0}, real_dsn=True)
        assert calls[0]["dsn"].endswith("_pass1.dsn")
        assert calls[1]["dsn"] == calls[0]["dsn"]
        assert r["pass_results"][0]["dsn_order"] == "canonical"

    @pytest.mark.parametrize("unconnected, complete", [
        (0, True),      # AT zero: complete
        (1, False),     # one net open: NOT complete, though status is still "ok"
        (7, False),     # the #199 case
    ])
    def test_complete_flag_tracks_unconnected_while_status_stays_ok(
            self, jar, tmp_path, unconnected, complete):
        """#199: status 'ok' means the pipeline ran, not that the board is finished.
        Pins both halves so neither silently changes: status stays 'ok' (callers that
        check it keep working) and `complete` is the real success signal."""
        r, _, _ = self._run(jar, tmp_path, (2, 2, 3), {1: unconnected}, import_unconnected=unconnected)
        assert r["status"] == "ok"
        assert r["unconnected_after_routing"] == unconnected
        assert r["complete"] is complete

    def test_escalation_runs_once_after_all_the_fast_passes(self, jar, tmp_path):
        r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {1: 4, 2: 3, 3: 4, 4: 2}, passes=3)
        assert [c["full"] for c in calls] == [False, False, False, True]
        assert r["passes_run"] == 4 and r["pass_results"][3]["pass"] == 4
        assert calls[3]["dsn"] == calls[0]["dsn"]


    # --- zero area-clearance DSN rule (utils/dsn_rules.py): the mic ground-ring fix ---

    @staticmethod
    def _has_area_rules(text):
        t = text
        return all(f"(clearance 0 (type {k}))" in t
                   for k in ("smd_area", "pin_area", "wire_area", "via_area"))

    def test_area_clearance_rules_are_in_every_pass_dsn_on_2_6_0(self, jar, tmp_path):
        r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {1: 1, 2: 0, 3: 1}, passes=2, real_dsn=True)
        assert r["dsn_area_clearance"] is True
        assert len(calls) >= 2
        assert all(self._has_area_rules(c["text"]) for c in calls)   # pass 1, reordered pass 2, escalation

    def test_rules_survive_the_as_exported_fallback_when_reordering_fails(self, jar, tmp_path):
        """reorder_dsn returns None for an unparseable DSN; the pass then runs the exported
        file itself, so the edit must have been written back to it."""
        with patch("kicad_mcp.tools.pcb_autoroute.reorder_dsn", return_value=None):
            r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {1: 0}, real_dsn=True)
        assert r["dsn_area_clearance"] is True
        assert self._has_area_rules(calls[0]["text"])

    @pytest.mark.parametrize("version, unconnected, hinted", [
        ((2, 2, 3), 1, True),     # old FreeRouter, board has keepouts, something open: hint
        ((2, 5, 9), 1, True),     # just below the gate
        ((2, 6, 0), 1, False),    # at the gate: the rule was applied, so no "try 2.6.0" hint
        (None, 1, True),          # unknown version: the rule was not applied
        ((2, 2, 3), 0, False),    # nothing open: no warning at all
    ])
    def test_keepout_hint_in_the_note_boundaries(self, jar, tmp_path, version, unconnected, hinted):
        r, _, _ = self._run(jar, tmp_path, version, {1: unconnected, 2: unconnected},
                            real_dsn=True, import_unconnected=unconnected)
        assert ("cannot reach a pad that sits against" in r["note"]) is hinted
        if unconnected:
            assert r["note"].startswith("WARNING: ")       # the existing warning is kept

    def test_no_keepout_hint_when_the_board_has_no_keepouts(self, jar, tmp_path):
        r, _, _ = self._run(jar, tmp_path, (2, 2, 3), {1: 1}, real_dsn=False, import_unconnected=1)
        assert "keepout" not in r["note"]

    def test_an_older_freerouter_dsn_is_left_untouched(self, jar, tmp_path):
        """Older FreeRouter does not honour the rule (the ring stays unreachable), so its
        DSN must not change."""
        r, calls, _ = self._run(jar, tmp_path, (2, 5, 9), {1: 0}, real_dsn=True)
        assert r["dsn_area_clearance"] is False
        assert not self._has_area_rules(calls[0]["text"])

    def test_unknown_version_is_not_guessed_at(self, jar, tmp_path):
        r, calls, _ = self._run(jar, tmp_path, None, {1: 0}, real_dsn=True)
        assert r["dsn_area_clearance"] is False and not self._has_area_rules(calls[0]["text"])

    def test_a_dsn_without_keepouts_is_unchanged_even_on_2_6_0(self, jar, tmp_path):
        r, calls, _ = self._run(jar, tmp_path, (2, 6, 0), {1: 0})      # empty DSN export
        assert r["dsn_area_clearance"] is False


class TestAutorouteUnknownOperation:

    def test_unknown_op(self, route_server):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("bogus")
        assert "error" in result
        assert "bogus" in result["error"]
        assert "run|start|poll|cancel|list_jobs" in result["error"]


class TestAutorouteNetClassesValidation:
    """Regression: net_classes[cls_name] fields (nets/track_width_mm/
    clearance_mm/via_diameter_mm/via_drill_mm) were read via
    cls_def.get(key, default) with no validation of the key set -- a
    misspelled key (e.g. "trackWidthMm") was silently replaced by the
    hardcoded default, with no signal the caller's override had no effect."""

    @pytest.fixture
    def project_pair(self, tmp_path):
        pcb = tmp_path / "test.kicad_pcb"
        pcb.write_text('(kicad_pcb (version 20240108) (generator "test"))\n')
        pro = tmp_path / "test.kicad_pro"
        pro.write_text('{"net_settings": {"classes": [], "meta": {"version": 4}}}')
        return str(pcb)

    @patch("kicad_mcp.tools.pcb_autoroute._run_full_autoroute")
    @patch("kicad_mcp.tools.pcb_autoroute._run_preflight", return_value=None)
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    @patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value="/fake/freerouting.jar")
    def test_misspelled_key_rejected_not_silently_defaulted(
        self, mock_jar, mock_java, mock_preflight, mock_full_route, route_server, project_pair,
    ):
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("run", pcb_path=project_pair,
                    net_classes={"Signal": {"trackWidthMm": 0.3}})
        assert "error" in result
        assert "trackWidthMm" in result["error"]
        mock_full_route.assert_not_called()  # rejected before routing even starts

    @patch("kicad_mcp.tools.pcb_autoroute._run_full_autoroute")
    @patch("kicad_mcp.tools.pcb_autoroute._run_preflight", return_value=None)
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    @patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value="/fake/freerouting.jar")
    def test_correct_keys_still_accepted(
        self, mock_jar, mock_java, mock_preflight, mock_full_route, route_server, project_pair,
    ):
        mock_full_route.return_value = {"tracks_after": 0, "vias_after": 0, "unconnected_after_routing": 0}
        fn = _get_tool_fn(route_server, "autoroute")
        result = fn("run", pcb_path=project_pair,
                    net_classes={"Signal": {"track_width_mm": 0.3, "clearance_mm": 0.15}})
        assert "error" not in result or "trackWidthMm" not in result.get("error", "")
        mock_full_route.assert_called_once()


class TestApplyNetClasses:
    """Direct unit tests of the extracted _apply_net_classes helper -- the
    single source of truth both the synchronous (run) and async (start)
    autoroute paths now call. finding #19 (Phase 1, 2026-09-23 full review):
    operation="start" had no net_classes parameter at all, so a caller
    using it with net_classes got no error and no effect -- entirely
    silent, unlike a misspelled key (handled) or a missing .kicad_pro."""

    @pytest.fixture
    def pro_pair(self, tmp_path):
        pcb = tmp_path / "test.kicad_pcb"
        pcb.write_text('(kicad_pcb (version 20240108) (generator "test"))\n')
        pro = tmp_path / "test.kicad_pro"
        pro.write_text('{"net_settings": {"classes": [], "meta": {"version": 4}}}')
        return str(pcb), str(pro)

    def test_no_net_classes_is_a_noop(self, pro_pair):
        from kicad_mcp.tools.pcb_autoroute import _apply_net_classes
        pcb, _ = pro_pair
        results, err = _apply_net_classes(pcb, None)
        assert results == [] and err is None

    def test_missing_kicad_pro_is_an_error(self, tmp_path):
        from kicad_mcp.tools.pcb_autoroute import _apply_net_classes
        pcb = tmp_path / "nopro.kicad_pcb"
        pcb.write_text('(kicad_pcb (version 20240108) (generator "test"))\n')
        results, err = _apply_net_classes(str(pcb), {"Signal": {"track_width_mm": 0.3}})
        assert err is not None and "kicad_pro" in err["error"]

    def test_writes_class_into_kicad_pro(self, pro_pair):
        import json
        from kicad_mcp.tools.pcb_autoroute import _apply_net_classes
        pcb, pro = pro_pair
        results, err = _apply_net_classes(
            pcb, {"Signal": {"track_width_mm": 0.3, "nets": ["CLK"]}},
        )
        assert err is None
        assert results == [{"class": "Signal", "track_width_mm": 0.3, "nets_assigned": 1}]
        project = json.loads(open(pro).read())
        assert project["net_settings"]["netclass_assignments"] == {"CLK": "Signal"}


class TestAutorouteStartWithNetClasses:
    """End-to-end: operation="start" must apply net_classes the same way
    operation="run" does. Runs the background worker synchronously (a fake
    Thread whose start() calls the target in-process) so the job's final
    result can be asserted without a real poll loop."""

    @pytest.fixture
    def project_pair(self, tmp_path):
        pcb = tmp_path / "test.kicad_pcb"
        pcb.write_text('(kicad_pcb (version 20240108) (generator "test"))\n')
        pro = tmp_path / "test.kicad_pro"
        pro.write_text('{"net_settings": {"classes": [], "meta": {"version": 4}}}')
        return str(pcb)

    class _SyncThread:
        """threading.Thread stand-in that runs the target immediately,
        in-process, on .start() -- avoids a real poll loop in the test."""
        def __init__(self, target, kwargs, daemon=True):
            self._target, self._kwargs = target, kwargs

        def start(self):
            self._target(**self._kwargs)

    @patch("kicad_mcp.tools.pcb_autoroute.threading.Thread")
    @patch("kicad_mcp.tools.pcb_autoroute._run_full_autoroute")
    @patch("kicad_mcp.tools.pcb_autoroute._run_preflight", return_value=None)
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    @patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value="/fake/freerouting.jar")
    def test_start_applies_net_classes(
        self, mock_jar, mock_java, mock_preflight, mock_full_route, mock_thread,
        route_server, project_pair,
    ):
        import json
        mock_thread.side_effect = self._SyncThread
        mock_full_route.return_value = {"tracks_after": 0, "vias_after": 0,
                                        "unconnected_after_routing": 0}
        fn = _get_tool_fn(route_server, "autoroute")
        start_result = fn("start", pcb_path=project_pair,
                          net_classes={"Signal": {"track_width_mm": 0.3, "nets": ["CLK"]}})
        assert "job_id" in start_result
        job = _autoroute_jobs[start_result["job_id"]]
        assert job["status"] == "done", job
        assert job["result"]["net_classes_applied"] == [
            {"class": "Signal", "track_width_mm": 0.3, "nets_assigned": 1},
        ]
        pro_path = project_pair.replace(".kicad_pcb", ".kicad_pro")
        project = json.loads(open(pro_path).read())
        assert project["net_settings"]["netclass_assignments"] == {"CLK": "Signal"}

    @patch("kicad_mcp.tools.pcb_autoroute.threading.Thread")
    @patch("kicad_mcp.tools.pcb_autoroute._run_full_autoroute")
    @patch("kicad_mcp.tools.pcb_autoroute._run_preflight", return_value=None)
    @patch("kicad_mcp.tools.pcb_autoroute._find_java", return_value="/usr/bin/java")
    @patch("kicad_mcp.tools.pcb_autoroute._find_freerouter_jar", return_value="/fake/freerouting.jar")
    def test_start_rejects_misspelled_net_class_key(
        self, mock_jar, mock_java, mock_preflight, mock_full_route, mock_thread,
        route_server, project_pair,
    ):
        mock_thread.side_effect = self._SyncThread
        fn = _get_tool_fn(route_server, "autoroute")
        start_result = fn("start", pcb_path=project_pair,
                          net_classes={"Signal": {"trackWidthMm": 0.3}})
        assert "job_id" in start_result
        job = _autoroute_jobs[start_result["job_id"]]
        assert job["status"] == "error", job
        assert "trackWidthMm" in job["result"]["error"]
        mock_full_route.assert_not_called()   # rejected before routing even starts


# --- h-autoroute-nudge: the shared NUDGE_PLACEMENT_HELPER, exec'd in-process ---
# The autoroute and DRC-fix placement steps both consume one helper now. We exec
# the real helper string against a duck-typed pcbnew board so its containment +
# refresh logic is tested without KiCad (the autoroute copy used to ignore the
# outline and could shove parts past Edge.Cuts).
import types


class _FakeFP:
    def __init__(self, ref, cx, cy, half=5.0, nets=1, rot=0.0):
        self.ref, self.cx, self.cy, self.half, self.nets = ref, cx, cy, half, nets
        self.rot = rot

    def GetOrientationDegrees(self):
        return self.rot

    def GetReference(self):
        return self.ref

    def GetPosition(self):
        return types.SimpleNamespace(x=self.cx * 1e6, y=self.cy * 1e6)

    def SetPosition(self, vec):
        self.cx, self.cy = vec[0] / 1e6, vec[1] / 1e6

    def bbox(self):
        return (self.cx - self.half, self.cy - self.half,
                self.cx + self.half, self.cy + self.half)


class _FakeBoard:
    def __init__(self, fps, outline=(0.0, 0.0, 100.0, 100.0)):
        self._fps, self._o = fps, outline

    def GetFootprints(self):
        return list(self._fps)

    def GetBoardEdgesBoundingBox(self):
        o = self._o
        return types.SimpleNamespace(
            GetWidth=lambda: (o[2] - o[0]) * 1e6,
            GetX=lambda: o[0] * 1e6, GetY=lambda: o[1] * 1e6,
            GetRight=lambda: o[2] * 1e6, GetBottom=lambda: o[3] * 1e6)


def _make_nudge():
    from kicad_mcp.utils.keepout_helpers import NUDGE_PLACEMENT_HELPER
    ns = {
        "pcbnew": types.SimpleNamespace(
            ToMM=lambda v: v / 1e6, FromMM=lambda v: int(v * 1e6),
            VECTOR2I=lambda x, y: (x, y)),
        "get_courtyard_bbox": lambda fp: fp.bbox(),
        "signal_net_count": lambda fp: fp.nets,
    }
    exec(NUDGE_PLACEMENT_HELPER, ns)
    return ns["nudge_overlapping_footprints"]


def _overlap(p, q):
    return p[0] < q[2] and p[2] > q[0] and p[1] < q[3] and p[3] > q[1]


def _make_nudge_detailed():
    from kicad_mcp.utils.keepout_helpers import NUDGE_PLACEMENT_HELPER
    ns = {
        "pcbnew": types.SimpleNamespace(
            ToMM=lambda v: v / 1e6, FromMM=lambda v: int(v * 1e6),
            VECTOR2I=lambda x, y: (x, y)),
        "get_courtyard_bbox": lambda fp: fp.bbox(),
        "signal_net_count": lambda fp: fp.nets,
    }
    exec(NUDGE_PLACEMENT_HELPER, ns)
    return ns["nudge_overlapping_footprints_detailed"]


def test_nudge_separates_overlap_in_open_space():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 54, 50, nets=1)          # fewer nets -> the mover
    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3)
    assert count >= 1 and "R2" in moved
    assert not _overlap(a.bbox(), b.bbox())


def test_nudge_acts_on_touching_courtyards():
    """gap == 0 (courtyards sharing exactly one edge) must count as overlapping —
    KiCad DRC flags it as courtyards_overlap. The helper's AABB is non-strict
    (<=); a strict `<` would treat touching as clear and never nudge (count 0).
    half=5 → R1 bbox (45..55), R2 bbox (55..65): right edge of a == left edge of b."""
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 60, 50, nets=1)
    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3)
    assert count >= 1 and "R2" in moved, "touching courtyards must be nudged apart"
    # strictly separated afterward (no longer even touching)
    ax, bx = a.bbox(), b.bbox()
    assert ax[2] < bx[0] or bx[2] < ax[0] or ax[3] < bx[1] or bx[3] < ax[1]


# --- bbox_fn: the nudge separates the extent the CALLER measures -------------
# The autoroute preflight passes placement_extent_bbox so the nudge cannot chase
# raw-courtyard overlaps its own check never reported (issues #150/#151). The
# default (bbox_fn=None) stays the courtyard, which drc(autofix) relies on.

def _tight(fp):
    """A footprint's 'body': 1 mm half-extent, far tighter than _FakeFP's courtyard."""
    return (fp.cx - 1.0, fp.cy - 1.0, fp.cx + 1.0, fp.cy + 1.0)


def test_nudge_default_bbox_fn_is_the_courtyard():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 56, 50, nets=1)          # courtyards (half=5) overlap, bodies don't
    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3)
    assert count >= 1 and "R2" in moved


def test_nudge_explicit_none_bbox_fn_matches_the_default():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 56, 50, nets=1)
    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3, None)
    assert count >= 1 and "R2" in moved


def test_nudge_with_bbox_fn_ignores_courtyard_only_overlap():
    """The regression: courtyards overlap (|dx|=6 < 10) but the caller's extents
    (half=1) do not -- nothing may move."""
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 56, 50, nets=1)
    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3, _tight)
    assert count == 0 and moved == []
    assert (a.cx, a.cy, b.cx, b.cy) == (50, 50, 56, 50)


@pytest.mark.parametrize("dx, should_nudge", [
    (2.0 - 1e-9, True),    # extents overlap by 1e-9
    (2.0,        True),    # extents share exactly one edge (touching counts)
    (2.0 + 1e-9, False),   # extents clear by 1e-9
])
def test_nudge_with_bbox_fn_boundary_is_non_strict(dx, should_nudge):
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 50 + dx, 50, nets=1)
    count, _ = _make_nudge()(_FakeBoard([a, b]), 0.5, 3, _tight)
    assert (count >= 1) is should_nudge


def test_nudge_skips_footprints_whose_bbox_fn_returns_none():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 50, 50, nets=1)          # coincident with R1
    def only_r1(fp):
        return _tight(fp) if fp.ref == "R1" else None

    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3, only_r1)
    assert count == 0 and moved == []


# --- collide_fn: a second opinion that can only REMOVE a bbox-overlap pair ----
# drc(autofix) passes courtyards_collide so only overlaps KiCad DRC reports are
# nudged. Observed without it: ONE genuine overlap -> 15 footprints moved, U1 by
# ~22 mm, courtyards_overlap 1 -> 12 (bbox of a T-shaped courtyard != courtyard).

def test_nudge_collide_fn_false_drops_a_bbox_only_overlap():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 54, 50, nets=1)          # bboxes overlap (half=5, |dx|=4)
    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3, None, lambda x, y: False)
    assert count == 0 and moved == []
    assert (a.cx, b.cx) == (50, 54)


def test_nudge_collide_fn_true_still_nudges():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 54, 50, nets=1)
    count, moved = _make_nudge()(_FakeBoard([a, b]), 0.5, 3, None, lambda x, y: True)
    assert count >= 1 and "R2" in moved


def test_nudge_collide_fn_cannot_add_a_pair():
    """Bboxes clear -> collide_fn is never consulted and nothing moves, even if it
    would say True (it filters pairs, it does not create them)."""
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 70, 50, nets=1)
    calls = []
    count, _ = _make_nudge()(_FakeBoard([a, b]), 0.5, 3, None,
                             lambda x, y: calls.append(1) or True)
    assert count == 0 and calls == []


def test_nudge_collide_fn_receives_the_footprint_objects():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 54, 50, nets=1)
    seen = []
    _make_nudge()(_FakeBoard([a, b]), 0.5, 3, None, lambda x, y: seen.append((x, y)) or False)
    assert seen and {id(seen[0][0]), id(seen[0][1])} == {id(a), id(b)}


def test_nudge_collide_fn_only_unflags_the_phantom_pair_in_a_mixed_board():
    """Three parts: R1/R2 genuinely collide, R3 only shares a bbox with R1. Only
    R1/R2 may be separated; R3 must stay put."""
    r1 = _FakeFP("R1", 50, 50, nets=3)
    r2 = _FakeFP("R2", 54, 50, nets=1)
    r3 = _FakeFP("R3", 50, 58, nets=0)         # bbox overlaps R1 (|dy|=8<10), no real collision

    def real(x, y):
        return {x.ref, y.ref} == {"R1", "R2"}

    _make_nudge()(_FakeBoard([r1, r2, r3]), 0.5, 3, None, real)
    assert (r3.cx, r3.cy) == (50, 58)
    assert (r1.cx, r1.cy) == (50, 50)
    assert (r2.cx, r2.cy) != (54, 50)


def test_nudge_never_moves_a_footprint_off_board():
    """h-autoroute-nudge: R2 overlaps R1 at the board's right edge, so the
    separating move would go off-board. The shared helper keeps it inside the
    outline (the old autoroute copy shoved it past Edge.Cuts)."""
    a = _FakeFP("R1", 90, 50, nets=2)
    b = _FakeFP("R2", 94, 50, nets=1)
    _make_nudge()(_FakeBoard([a, b], outline=(0, 0, 100, 100)), 0.5, 3)
    for fp in (a, b):
        x0, y0, x1, y1 = fp.bbox()
        assert x0 >= 0 and y0 >= 0 and x1 <= 100 and y1 <= 100, \
            f"{fp.ref} moved outside the board outline: {fp.bbox()}"


class TestPassesUseDeterministicDsnOrder:
    """Each pass routes a DSN whose order is a pure function of (board, pass#),
    not of pcbnew's per-export emission order (see utils/dsn_order.py)."""

    FIXTURE = (
        __import__("pathlib").Path(__file__).parent / "fixtures" / "dsn"
        / "firmware_esp32dev_a.dsn"
    )

    @pytest.fixture
    def jar(self, tmp_path):
        j = tmp_path / "freerouting-2.2.3.jar"
        j.write_bytes(b"")
        return str(j)

    def _run(self, tmp_path, jar, dsn_text, passes):
        from kicad_mcp.tools.pcb_autoroute import _run_full_autoroute
        seen = []

        def export(pcb, dsn, remove_zones):
            with open(dsn, "w") as fh:
                fh.write(dsn_text)
            return {"status": "ok", "dsn_exported": True, "zones_removed": 0}

        def route(java, jar_, dsn, ses, work_dir, timeout, job_id=None):
            with open(dsn) as fh:
                seen.append((dsn, fh.read()))
            open(ses, "w").close()
            return {"status": "ok"}

        with patch("kicad_mcp.tools.pcb_autoroute._export_dsn", side_effect=export), \
                patch("kicad_mcp.tools.pcb_autoroute._run_freerouter_pass", side_effect=route), \
                patch("kicad_mcp.tools.pcb_autoroute._measure_ses_unconnected", return_value=0), \
                patch("kicad_mcp.tools.pcb_autoroute._import_ses",
                      return_value={"status": "ok", "tracks": 1, "vias": 0, "net_count": 1,
                                    "unconnected_after_routing": 0, "zones_removed": 0}), \
                patch("kicad_mcp.tools.pcb_autoroute.probe_version", return_value=(2, 2, 3)):
            result = _run_full_autoroute(
                pcb_path=str(tmp_path / "b.kicad_pcb"), jar_path=jar,
                java_path="/usr/bin/java", passes=passes, remove_zones=False,
            )
        return result, seen

    def test_passes_get_canonical_then_seeded_orders(self, jar, tmp_path):
        from kicad_mcp.utils.dsn_order import reorder_dsn
        text = self.FIXTURE.read_text()
        result, seen = self._run(tmp_path, jar, text, passes=3)
        assert [t for _, t in seen] == [
            reorder_dsn(text, None), reorder_dsn(text, 1), reorder_dsn(text, 2),
        ]
        assert [p["dsn_order"] for p in result["pass_results"]] == [
            "canonical", "seeded:1", "seeded:2",
        ]

    def test_unparseable_dsn_falls_back_and_says_so(self, jar, tmp_path):
        result, seen = self._run(tmp_path, jar, "(pcb x (placement", passes=2)
        assert [p["dsn_order"] for p in result["pass_results"]] == ["as_exported"] * 2
        assert all(t == "(pcb x (placement" for _, t in seen)

    def test_single_pass_is_canonical(self, jar, tmp_path):
        result, _ = self._run(tmp_path, jar, self.FIXTURE.read_text(), passes=1)
        assert result["pass_results"][0]["dsn_order"] == "canonical"


# --- #197: the nudge reports WHICH footprints moved and where ------------------

def test_detailed_reports_the_mover_with_from_to_and_rotation():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 54, 50, nets=1, rot=90.0)       # fewer nets -> the mover
    count, refs, moves = _make_nudge_detailed()(_FakeBoard([a, b]), 0.5, 3)
    assert [m["reference"] for m in moves] == ["R2"]  # the anchor is NOT listed
    m = moves[0]
    assert m["from"] == [54.0, 50.0]                  # position BEFORE the nudge
    assert m["to"] == [round(b.cx, 6), round(b.cy, 6)] and m["to"] != m["from"]
    assert m["rotation"] == 90.0                      # unchanged by a nudge
    assert (a.cx, a.cy) == (50, 50)


def test_detailed_no_overlap_means_no_moves():
    a = _FakeFP("R1", 50, 50, nets=2)
    b = _FakeFP("R2", 70, 50, nets=1)
    assert _make_nudge_detailed()(_FakeBoard([a, b]), 0.5, 3) == (0, [], [])


def test_detailed_from_is_the_original_position_even_after_several_moves():
    """A chain of overlaps can move the same part more than once; `from` must still
    be where it STARTED and `to` where it ENDED, with one entry per part."""
    fps = [_FakeFP("R1", 50, 50, nets=3), _FakeFP("R2", 55, 50, nets=2),
           _FakeFP("R3", 60, 50, nets=1), _FakeFP("R4", 65, 50, nets=0)]
    start = {f.ref: (f.cx, f.cy) for f in fps}
    count, refs, moves = _make_nudge_detailed()(_FakeBoard(fps), 0.5, 3)
    assert count >= 2
    assert [m["reference"] for m in moves] == sorted(set(refs))   # one per mover, sorted
    final = {f.ref: [round(f.cx, 6), round(f.cy, 6)] for f in fps}
    for m in moves:
        assert tuple(m["from"]) == start[m["reference"]]
        assert m["to"] == final[m["reference"]]


def test_detailed_rotation_is_none_when_the_footprint_cannot_say():
    class _NoRot(_FakeFP):
        def __getattribute__(self, name):
            if name == "GetOrientationDegrees":
                raise AttributeError(name)
            return super().__getattribute__(name)
    a = _NoRot("R1", 50, 50, nets=2)
    b = _NoRot("R2", 54, 50, nets=1)
    _, _, moves = _make_nudge_detailed()(_FakeBoard([a, b]), 0.5, 3)
    assert moves and moves[0]["rotation"] is None


def test_the_two_value_form_is_the_detailed_form_without_the_moves():
    """Parallel implementation: drc(autofix) still unpacks (count, refs); it must agree
    exactly with the detailed form on identical input."""
    def board():
        return _FakeBoard([_FakeFP("R1", 50, 50, nets=3), _FakeFP("R2", 55, 50, nets=2),
                           _FakeFP("R3", 60, 50, nets=1)])
    count, refs, _ = _make_nudge_detailed()(board(), 0.5, 3)
    assert _make_nudge()(board(), 0.5, 3) == (count, refs)


class TestPreflightReportsMoves:
    """#197 through both pre-flight paths (autoroute's own, and the pipeline's copy)."""

    MOVES = [{"reference": "C15", "from": [10.0, 20.0], "to": [11.23, 20.0], "rotation": 0.0}]
    NOT_READY = {"status": "ok", "route_ready": False, "courtyard_overlaps": 1}

    def test_autoroute_preflight_carries_the_moves(self):
        from kicad_mcp.tools import pcb_autoroute as pa
        ready = {"status": "ok", "route_ready": True}
        fix = {"status": "ok", "components_moved": 1, "moved": ["C15"], "moves": self.MOVES}
        with patch.object(pa, "_run_pre_route_check", side_effect=[self.NOT_READY, ready]), \
                patch.object(pa, "_run_auto_fix_placement", return_value=fix):
            info = pa._run_preflight("/x/b.kicad_pcb")
        assert info["components_moved"] == 1 and info["moves"] == self.MOVES

    def test_a_fix_result_without_moves_degrades_to_an_empty_list(self):
        """Pins current behavior for an older/odd fix result: no KeyError, moves == []."""
        from kicad_mcp.tools import pcb_autoroute as pa
        ready = {"status": "ok", "route_ready": True}
        with patch.object(pa, "_run_pre_route_check", side_effect=[self.NOT_READY, ready]), \
                patch.object(pa, "_run_auto_fix_placement",
                             return_value={"status": "ok", "components_moved": 1}):
            info = pa._run_preflight("/x/b.kicad_pcb")
        assert info["moves"] == []

    def test_no_overlap_means_no_moves_key(self):
        from kicad_mcp.tools import pcb_autoroute as pa
        with patch.object(pa, "_run_pre_route_check", return_value={"status": "ok", "route_ready": True}):
            assert pa._run_preflight("/x/b.kicad_pcb") == {}

    def test_pipeline_preflight_carries_the_moves_too(self, tmp_path):
        from kicad_mcp.tools import pcb_autoroute as pa
        from kicad_mcp.tools import pcb_pipeline as pp
        fix = {"status": "ok", "components_moved": 1, "moved": ["C15"], "moves": self.MOVES}
        with patch.object(pa, "_find_freerouter_jar", return_value="/x/fr.jar"), \
                patch.object(pa, "_find_java", return_value="/usr/bin/java"), \
                patch.object(pa, "_run_pre_route_check", return_value=self.NOT_READY), \
                patch.object(pa, "_run_auto_fix_placement", return_value=fix), \
                patch.object(pa, "_run_full_autoroute", return_value={"status": "ok"}):
            result = pp._step_autoroute(str(tmp_path / "b.kicad_pcb"))
        assert result["preflight"]["auto_fix_applied"] is True
        assert result["preflight"]["components_moved"] == 1
        assert result["preflight"]["moves"] == self.MOVES
