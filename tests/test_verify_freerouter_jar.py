"""scripts/verify_freerouter_jar.py: a CI leg's pinned FreeRouter jar must be the
version the leg says it tests (exact string match, no prefix/range semantics)."""

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "verify_freerouter_jar", Path(__file__).parent.parent / "scripts" / "verify_freerouter_jar.py")
vfj = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(vfj)


@pytest.fixture
def jar(tmp_path):
    p = tmp_path / "freerouting.jar"
    p.write_bytes(b"jar")
    return str(p)


def test_matching_version_passes(jar):
    code, msg = vfj.check(jar, "2.6.0", lambda j: "2.6.0")
    assert code == 0 and "2.6.0" in msg


@pytest.mark.parametrize("actual", ["2.2.3", "2.6.1", "2.5.9", "2.6", "2.6.0-SNAPSHOT", "3.6.0"])
def test_any_other_version_fails_including_near_misses(jar, actual):
    """Exact match: 2.6.1 and 2.5.9 sit either side of 2.6.0 and must both fail."""
    code, msg = vfj.check(jar, "2.6.0", lambda j: actual)
    assert code == 1 and actual in msg and "2.6.0" in msg


def test_unreadable_banner_fails_not_passes(jar):
    code, msg = vfj.check(jar, "2.6.0", lambda j: None)
    assert code == 1 and "banner" in msg


@pytest.mark.parametrize("path", ["", "/definitely/not/a/jar.jar"])
def test_missing_jar_fails_without_probing(path):
    def boom(_):
        raise AssertionError("must not probe a jar that does not exist")
    code, msg = vfj.check(path, "2.6.0", boom)
    assert code == 1 and "not found" in msg


def test_empty_expected_version_never_matches(jar):
    """An unset matrix value must not silently pass (None != '')."""
    assert vfj.check(jar, "", lambda j: None)[0] == 1


@pytest.mark.parametrize("argv", [[], ["only-one"], ["a", "b", "c"]])
def test_wrong_argument_count_is_a_usage_error(argv):
    assert vfj.main(argv, read_version=lambda j: "2.6.0") == 2


def test_main_returns_the_check_exit_code(jar, capsys):
    assert vfj.main([jar, "2.6.0"], read_version=lambda j: "2.6.0") == 0
    assert vfj.main([jar, "2.6.0"], read_version=lambda j: "2.2.3") == 1
    assert "expects 2.6.0" in capsys.readouterr().err
