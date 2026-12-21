"""Regression tests for the pcbnew.LoadBoard() None-check sweep.

Found via LLM-driven MCP testing (LM Studio, non-Claude local models): a
hallucinating model used a literal `"<new_pcb_path>"` placeholder as a real
path argument. Triage first suspected the `<`/`>` characters, but isolating
it precisely (a well-formed board at a bracketed path loaded FINE) showed
the real cause is the missing `.kicad_pcb` extension -- `pcbnew.LoadBoard()`
selects its IO plugin by file extension internally, and returns None
(its only documented failure mode) rather than raising when it can't
resolve one. None of the ~50 embedded scripts that call it checked for this
before using the result, so any wrong-extension or truncated path (a much
more mundane, realistic mistake than the triggering placeholder) surfaces
as a confusing `AttributeError: 'NoneType' object has no attribute
'GetFootprints'` wrapped in an unrelated wxApp/traits assertion, instead of
a clean error.

Part 1 is a static completeness check (no KiCad needed): every call site
must have the guard, so a new script added later can't silently reintroduce
the gap. Part 2 exercises path handling and the guard with a simulated pcbnew module.
"""

import re
from pathlib import Path

import pytest

from kicad_mcp.tools.pcb_board import _op_create
from kicad_mcp.utils.pcbnew_bridge import run_pcbnew_script

from unittest.mock import Mock
import json
import sys
from types import SimpleNamespace

TOOLS_DIR = Path(__file__).resolve().parents[1] / "src" / "kicad_mcp" / "tools"

_LOADBOARD_LINE = re.compile(r"^board = pcbnew\.LoadBoard\(.+\)$")


def _loadboard_call_sites():
    """Yield (file, lineno, line, next_nonblank_line) for every
    `board = pcbnew.LoadBoard(...)` line across all tool modules."""
    for path in sorted(TOOLS_DIR.glob("*.py")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if _LOADBOARD_LINE.match(line):
                next_line = lines[i + 1] if i + 1 < len(lines) else ""
                yield path.name, i + 1, line, next_line


class TestEveryLoadBoardCallIsGuarded:
    """Static completeness check -- catches a future call site that forgets
    the None-check, the same way test_geometry.py's TestGeometryHelperSource
    catches a GEOMETRY_HELPER/Python drift."""

    def test_at_least_one_call_site_exists(self):
        """Sanity check the scanner itself isn't silently finding nothing."""
        sites = list(_loadboard_call_sites())
        assert len(sites) >= 40, (
            f"Expected 40+ pcbnew.LoadBoard() call sites across tools/, "
            f"found {len(sites)} -- did the scan pattern break?"
        )

    @pytest.mark.parametrize(
        "file_name,lineno,line,next_line",
        [
            pytest.param(f, ln, ln_text, nxt, id=f"{f}:{ln}")
            for f, ln, ln_text, nxt in _loadboard_call_sites()
        ],
    )
    def test_call_site_checks_for_none(self, file_name, lineno, line, next_line):
        assert next_line.strip() == "if board is None:", (
            f"{file_name}:{lineno} — `{line}` is not immediately followed by "
            f"a `board is None` guard (found: {next_line!r}). "
            f"pcbnew.LoadBoard() returns None rather than raising on failure; "
            f"unguarded, this surfaces as a confusing AttributeError deep in "
            f"the script instead of a clean error."
        )


class TestLoadBoardNoneReproducesCleanly:
    _LOAD_SCRIPT = """
import pcbnew, json, sys

params = json.loads(open(sys.argv[1]).read())
pcb_path = params["pcb_path"]

board = pcbnew.LoadBoard(pcb_path)
if board is None:
    print(json.dumps({"error": "Failed to load board: " + str(pcb_path)}))
    sys.exit(0)

print(json.dumps({"status": "ok"}))
"""

    def simulate_load(self, tmp_path, monkeypatch, path, board, capsys):
        params = tmp_path / "params.json"
        params.write_text(json.dumps({"pcb_path": path}))
        load = Mock(return_value=board)
        monkeypatch.setitem(sys.modules, "pcbnew", SimpleNamespace(LoadBoard=load))
        monkeypatch.setattr(sys, "argv", ["load", str(params)])
        try:
            exec(self._LOAD_SCRIPT, {})
        except SystemExit as exc:
            assert exc.code == 0
        load.assert_called_once_with(path)
        return json.loads(capsys.readouterr().out)

    def test_angle_brackets_in_path(self, tmp_path, monkeypatch, capsys):
        path = str(tmp_path / "<new_pcb_path>.kicad_pcb")
        launch = Mock(side_effect=AssertionError("Unexpected subprocess"))
        monkeypatch.setattr("subprocess.run", launch)
        monkeypatch.setattr("platform.system", lambda: "Windows")
        assert "Invalid Windows path" in _op_create(path)["error"]
        assert "Invalid Windows path" in run_pcbnew_script(
            self._LOAD_SCRIPT, params={"pcb_path": path}
        )["error"]
        launch.assert_not_called()
        monkeypatch.setattr("platform.system", lambda: "Linux")
        from kicad_mcp.utils.path_validation import validate_project_path
        assert validate_project_path(path, must_exist=False) is None
        assert self.simulate_load(tmp_path, monkeypatch, path, object(), capsys)["status"] == "ok"

    def test_missing_extension_reproduces_the_actual_cause(self, tmp_path, monkeypatch, capsys):
        path = str(tmp_path / "board_without_extension")
        result = self.simulate_load(tmp_path, monkeypatch, path, None, capsys)
        assert result["error"] == "Failed to load board: " + path
