#!/usr/bin/env python3
"""Fail unless a FreeRouter jar is the exact version a CI leg expects.

Usage: verify_freerouter_jar.py JAR EXPECTED_VERSION

The self-hosted runners find FreeRouter by searching the machine (``~/freerouting.jar``,
globs).  A jar swapped on the machine therefore changes what CI tests with no change in
the repo -- the same silent-wrong failure the workflow already guards against for
``kicad-cli`` (see integration-matrix.yml).  Each leg pins ``FREEROUTER_JAR`` and runs this
first, so a leg that says it tests 2.6.0 either tests 2.6.0 or fails loudly.

Exit 0 and print the version when it matches; exit 1 otherwise (missing jar, unreadable
banner, or a different version).  The version comes from the jar's own startup banner
(``utils/freerouter_version.py``), run with the same command line a real pass uses.
"""

import os
import sys
from typing import Callable, Optional, Sequence


def check(jar: str, expected: str, read_version: Callable[[str], Optional[str]]) -> tuple[int, str]:
    """(exit_code, message).  *read_version* returns the jar's version string or None."""
    if not jar or not os.path.isfile(jar):
        return 1, f"FreeRouter jar not found: {jar!r}"
    version = read_version(jar)
    if version is None:
        return 1, f"could not read a version from {jar} (no recognisable startup banner)"
    if version != expected:
        return 1, f"{jar} is FreeRouter {version}, but this leg expects {expected}"
    return 0, f"FreeRouter {version} ({jar})"


def _banner_version(jar: str) -> Optional[str]:
    # Imported here so `check` stays importable (and testable) without the package's
    # heavy dependencies being resolved at module import time.
    from kicad_mcp.tools.pcb_autoroute import _find_java, _freerouter_version_info

    java = _find_java()
    if java is None:
        return None
    return _freerouter_version_info(java, jar)["version"]


def main(argv: Sequence[str], read_version: Callable[[str], Optional[str]] = _banner_version) -> int:
    if len(argv) != 2:
        print(__doc__.splitlines()[2], file=sys.stderr)
        return 2
    code, message = check(argv[0], argv[1], read_version)
    print(message, file=sys.stderr if code else sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
