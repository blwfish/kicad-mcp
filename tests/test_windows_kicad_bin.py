import os
import subprocess
from unittest.mock import MagicMock

import pytest

from kicad_mcp.utils import pcbnew_bridge
from kicad_mcp.utils.kicad_cli import KiCadCLIManager


def test_windows_bin_selection(monkeypatch, tmp_path):
    monkeypatch.setattr(pcbnew_bridge.platform, "system", lambda: "Windows")
    manager = KiCadCLIManager()
    monkeypatch.setattr(manager, "_validate_cli_path", lambda path: True)
    monkeypatch.setattr(os, "access", lambda path, mode: True)
    monkeypatch.delenv("KICAD_DEFAULT_BIN", raising=False)
    from kicad_mcp.config import windows_kicad_bin
    legacy = os.path.join(windows_kicad_bin(), "python.exe")
    old_cli = str(tmp_path / "8.0" / "kicad-cli.exe")
    monkeypatch.setenv("KICAD_CLI_PATH", old_cli)
    files = {legacy, old_cli}
    monkeypatch.setattr(os.path, "isfile", files.__contains__)
    assert pcbnew_bridge._get_kicad_python() == legacy
    assert manager.find_kicad_cli() == old_cli

    selected = tmp_path / "10.0" / "bin"
    monkeypatch.setenv("KICAD_DEFAULT_BIN", str(selected))
    assert manager.find_kicad_cli() is None
    assert pcbnew_bridge._get_kicad_python() is None
    cli = str(selected / "kicad-cli.exe")
    python = str(selected / "python.exe")
    files.update((cli, python))
    assert manager.find_kicad_cli() == cli
    assert pcbnew_bridge._get_kicad_python() == python


def test_timeout_stops_only_cli_child(monkeypatch):
    manager = KiCadCLIManager()
    monkeypatch.setenv("KICAD_DEFAULT_BIN", "selected")
    manager._system = "Windows"
    popen = MagicMock()
    child = popen.return_value.__enter__.return_value
    child.communicate.side_effect = [subprocess.TimeoutExpired("cli", 10), ("", "")]
    monkeypatch.setattr(subprocess, "Popen", popen)
    assert not manager._validate_cli_path("kicad-cli.exe")
    assert child.communicate.call_args_list[0].kwargs["timeout"] > 0
    child.kill.assert_called_once_with()
    popen.assert_called_once()


@pytest.mark.parametrize("code", [0xC0000005, -1073741819])
def test_no_retry_after_access_violation(monkeypatch, code):
    manager = KiCadCLIManager()
    manager._system = "Windows"
    run = MagicMock(return_value=subprocess.CompletedProcess([], code, "", ""))
    monkeypatch.setattr(subprocess, "run", run)
    assert not manager._validate_cli_path("kicad-cli.exe")
    run.assert_called_once()


def test_relative_bin_cannot_select_working_directory(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setenv("KICAD_DEFAULT_BIN", "bin")
    monkeypatch.setattr(os.path, "isfile", lambda path: True)
    assert pcbnew_bridge._get_kicad_python() is None
    assert KiCadCLIManager()._detect_cli_path() is None
