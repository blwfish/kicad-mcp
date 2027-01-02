"""
Centralized KiCad CLI detection and management.

Provides a single source of truth for locating KiCad CLI across platforms
with caching and configuration support.
"""

import logging
import os
import platform
import shutil
import subprocess
import time

from kicad_mcp.config import (
    KICAD_CLI_VALIDATE_ATTEMPTS,
    KICAD_CLI_VALIDATE_BACKOFF,
    TIMEOUT_CONSTANTS,
)

logger = logging.getLogger(__name__)


class KiCadCLIError(Exception):
    """Raised when KiCad CLI operations fail."""

    pass


class KiCadCLIManager:
    """
    Manages KiCad CLI detection and validation across platforms.

    Provides caching and fallback mechanisms for reliable CLI access.
    """

    def __init__(self):
        """Initialize the CLI manager."""
        self._cached_cli_path: str | None = None
        self._cache_validated = False
        # Human-readable reason the most recent _validate_cli_path probe failed
        # (None when it last succeeded / never ran). Surfaced in the WARNING
        # find_kicad_cli emits so CI logs (WARNING+) can tell a hang from a
        # nonzero exit from a missing binary.
        self._last_validation_failure: str | None = None
        self._system = platform.system()
        self._cached_bin: str | None = None

    def find_kicad_cli(self, force_refresh: bool = False) -> str | None:
        """
        Find the KiCad CLI executable path.

        Args:
            force_refresh: Force re-detection even if cached

        Returns:
            Path to kicad-cli executable or None if not found
        """
        selected_bin = self._selected_bin()
        if selected_bin != self._cached_bin:
            force_refresh = True
            self._cached_bin = selected_bin
        if self._cached_cli_path and not force_refresh and self._cache_validated:
            return self._cached_cli_path

        cli_path = self._detect_cli_path()

        if cli_path:
            if self._validate_cli_path(cli_path):
                self._cached_cli_path = cli_path
                self._cache_validated = True
                logger.info("Found KiCad CLI at: %s", cli_path)
                return cli_path
            else:
                logger.warning(
                    "Found KiCad CLI at %s but validation failed: %s",
                    cli_path,
                    self._last_validation_failure or "(no reason recorded)",
                )

        self._cached_cli_path = None
        self._cache_validated = False
        logger.warning("KiCad CLI not found on this system")
        return None

    def get_cli_path(self, required: bool = True) -> str | None:
        """
        Get KiCad CLI path, raising exception if not found and required.

        Args:
            required: Whether to raise exception if CLI not found

        Returns:
            Path to kicad-cli executable

        Raises:
            KiCadCLIError: If CLI not found and required=True
        """
        cli_path = self.find_kicad_cli()

        if cli_path is None and required:
            raise KiCadCLIError(
                "KiCad CLI not found. Please install KiCad or set KICAD_CLI_PATH environment variable."
            )

        return cli_path

    def is_available(self) -> bool:
        """Check if KiCad CLI is available."""
        return self.find_kicad_cli() is not None

    def get_version(self) -> str | None:
        """
        Get KiCad CLI version string.

        Returns:
            Version string or None if CLI not available
        """
        cli_path = self.find_kicad_cli()
        if not cli_path:
            return None

        try:
            result = subprocess.run(
                [cli_path, "--version"],
                capture_output=True,
                text=True,
                timeout=TIMEOUT_CONSTANTS["kicad_cli_version_check"],
            )
            if result.returncode == 0:
                return result.stdout.strip()
            # A nonzero exit here falls through to `return None` below --
            # _validate_cli_path already logs its own retry attempts'
            # returncode via logger.debug, but this sibling call had no
            # equivalent: stderr was never even read, and neither the
            # returncode nor stderr was logged, so a caller had no way to
            # tell "CLI absent" from "CLI present but --version itself is
            # broken" from the logs alone.
            logger.warning(
                "kicad-cli --version exited %s: %s",
                result.returncode, result.stderr.strip() or "(no stderr)",
            )
        except (subprocess.SubprocessError, OSError) as e:
            logger.warning("Failed to get KiCad CLI version: %s", e)

        return None

    def _selected_bin(self) -> str | None:
        return os.environ.get("KICAD_DEFAULT_BIN") if self._system == "Windows" else None

    def _detect_cli_path(self) -> str | None:
        """
        Detect KiCad CLI path using platform-specific strategies.

        Returns:
            Path to CLI executable or None if not found
        """
        if selected_bin := self._selected_bin():
            path = os.path.join(selected_bin, self._get_cli_executable_name())
            if not os.path.isabs(selected_bin):
                return None
            return path if os.path.isfile(path) and os.access(path, os.X_OK) else None

        env_path = os.environ.get("KICAD_CLI_PATH")
        if env_path and os.path.isfile(env_path) and os.access(env_path, os.X_OK):
            logger.info("Using KiCad CLI from environment: %s", env_path)
            return env_path

        # Try system PATH
        cli_name = self._get_cli_executable_name()
        system_path = shutil.which(cli_name)
        if system_path:
            logger.info("Found KiCad CLI in system PATH: %s", system_path)
            return system_path

        # Try platform-specific common locations
        common_paths = self._get_common_installation_paths()
        for path in common_paths:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                logger.info("Found KiCad CLI at common location: %s", path)
                return path

        return None

    def _get_cli_executable_name(self) -> str:
        """Get the CLI executable name for current platform."""
        if self._system == "Windows":
            return "kicad-cli.exe"
        return "kicad-cli"

    def _get_common_installation_paths(self) -> list[str]:
        """Get list of common installation paths for current platform."""
        paths = []

        if self._system == "Darwin":
            from kicad_mcp.config import KICAD_APP_PATH
            paths.extend([
                f"{KICAD_APP_PATH}/Contents/MacOS/kicad-cli",
                "/Applications/KiCad/kicad-cli",
                "/usr/local/bin/kicad-cli",
                "/opt/homebrew/bin/kicad-cli",
            ])
        elif self._system == "Windows":
            paths.extend([
                r"C:\Program Files\KiCad\bin\kicad-cli.exe",
                r"C:\Program Files (x86)\KiCad\bin\kicad-cli.exe",
                r"C:\KiCad\bin\kicad-cli.exe",
            ])
        else:  # Linux and other Unix-like systems
            paths.extend([
                "/usr/bin/kicad-cli",
                "/usr/local/bin/kicad-cli",
                "/opt/kicad/bin/kicad-cli",
                "/snap/kicad/current/usr/bin/kicad-cli",
            ])

        return paths

    def _validate_cli_path(self, cli_path: str) -> bool:
        """
        Validate that a CLI path is working.

        The ``--version`` probe is retried a few times with a short backoff:
        on a cold/busy CI runner the first invocation can transiently fail
        (subprocess timeout or a nonzero exit under load) before the binary
        warms up. Without the retry the CLI is falsely treated as absent,
        which fails the firmware integration suite downstream. Retry counts
        and backoff come from config (KICAD_CLI_VALIDATE_ATTEMPTS / _BACKOFF).

        Args:
            cli_path: Path to validate

        Returns:
            True if CLI is working
        """
        attempts = max(1, KICAD_CLI_VALIDATE_ATTEMPTS)
        self._last_validation_failure = None
        for attempt in range(attempts):
            try:
                result = subprocess.run(
                    [cli_path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=TIMEOUT_CONSTANTS["kicad_cli_version_check"],
                )
                if result.returncode == 0:
                    self._last_validation_failure = None
                    return True
                self._last_validation_failure = (
                    f"--version exited {result.returncode}: "
                    f"{result.stderr.strip() or '(no stderr)'}"
                )
                logger.debug(
                    "KiCad CLI validation attempt %d/%d for %s exited %s: %s",
                    attempt + 1,
                    attempts,
                    cli_path,
                    result.returncode,
                    result.stderr.strip() or "(no stderr)",
                )
                if self._system == "Windows" and result.returncode & 0xFFFFFFFF == 0xC0000005:
                    return False
            except subprocess.TimeoutExpired as e:
                self._last_validation_failure = (
                    f"--version timed out after {e.timeout}s (process hung)"
                )
                # Distinguished from the catch-all below (finding: "losing
                # the timeout-vs-not-found distinction") -- a hung process
                # and a missing/crashing binary call for different operator
                # responses (wait longer vs. reinstall KiCad).
                logger.debug(
                    "KiCad CLI validation attempt %d/%d for %s timed out after %ss",
                    attempt + 1,
                    attempts,
                    cli_path,
                    e.timeout,
                )
                # subprocess.run は期限切れの子を終了して回収する。再起動を避ける。
                if self._selected_bin():
                    return False
            except (subprocess.SubprocessError, OSError) as e:
                self._last_validation_failure = f"--version could not run: {e}"
                logger.debug(
                    "KiCad CLI validation attempt %d/%d for %s failed: %s",
                    attempt + 1,
                    attempts,
                    cli_path,
                    e,
                )
            if attempt < attempts - 1:
                time.sleep(KICAD_CLI_VALIDATE_BACKOFF)
        return False


# Global CLI manager instance
_cli_manager = None


def get_cli_manager() -> KiCadCLIManager:
    """Get the global KiCad CLI manager instance."""
    global _cli_manager
    if _cli_manager is None:
        _cli_manager = KiCadCLIManager()
    return _cli_manager


def find_kicad_cli(force_refresh: bool = False) -> str | None:
    """Convenience function to find KiCad CLI path."""
    return get_cli_manager().find_kicad_cli(force_refresh)


def get_kicad_cli_path(required: bool = True) -> str | None:
    """Convenience function to get KiCad CLI path."""
    return get_cli_manager().get_cli_path(required)


def is_kicad_cli_available() -> bool:
    """Convenience function to check if KiCad CLI is available."""
    return get_cli_manager().is_available()


def get_kicad_version() -> str | None:
    """Convenience function to get KiCad CLI version."""
    return get_cli_manager().get_version()


def format_cli_error(e: subprocess.CalledProcessError) -> str:
    """Concatenate a failed kicad-cli subprocess's stderr and stdout into one
    error message. `e.stderr or e.stdout` drops stderr entirely whenever it's
    an empty string but stdout has content (kicad-cli writes errors to stdout
    on some builds) -- single source of truth, previously duplicated as a
    private nested function in export.py and never ported to the identical
    pattern in pcb_pipeline.py. finding #14/#25 of the 2026-09-23 full
    review's Phase 1 pass."""
    parts = [s.strip() for s in (e.stderr, e.stdout) if s and s.strip()]
    return "\n".join(parts) or f"(no output; exit code {e.returncode})"
