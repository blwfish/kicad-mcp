import os
import subprocess
from unittest.mock import MagicMock

import pytest

from kicad_mcp.utils.path_validation import windows_path_error

@pytest.mark.parametrize("name", [
    "<new_pcb_path>", "a>b", "a:b", 'a"b', "a|b", "a?b", "a*b", "a\x01b",
    "NUL.pcb", "con", "PRN", "aux.txt", "COM1", "LPT9", "bad.", "bad ",
])
def test_invalid_components(monkeypatch, name):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    assert windows_path_error("C:\\work\\" + name + "\\board.kicad_pcb")


@pytest.mark.parametrize("path", [r"C:\work\board.kicad_pcb", r"\\server\share\a",
                                  "../board.kicad_pcb", "COM10", "board.v2"])
def test_valid_components(monkeypatch, path):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    assert windows_path_error(path) is None


@pytest.mark.asyncio
async def test_invalid_export_before_cli(monkeypatch):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from kicad_mcp.server import create_server

    monkeypatch.setattr("platform.system", lambda: "Windows")
    server = create_server()
    launch = MagicMock(side_effect=AssertionError("Unexpected subprocess"))
    monkeypatch.setattr(subprocess, "Popen", launch)
    async with Client(server) as client:
        with pytest.raises(ToolError, match="Invalid Windows path"):
            await client.call_tool("export", {"operation": "gerbers", "pcb_path": "ok.kicad_pcb",
                                              "output_dir": "<bad>"})
    launch.assert_not_called()
