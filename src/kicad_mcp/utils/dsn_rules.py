"""Design-rule edits to an exported Specctra DSN, applied before FreeRouter reads it.

Pure text in, text out (no pcbnew), so the logic is testable without KiCad.

Why this exists: KiCad's DSN export turns a footprint's copper keepout (a rule area)
into a Specctra ``(keepout ...)``, and FreeRouter treats a keepout as an obstacle with
the default clearance (0.2 mm here) around it.  A KiCad rule area has NO such halo: it
forbids copper inside the area and nothing more.  The mismatch makes a pad that sits
against a keepout unreachable.  The concrete case: the ICS-43434 (and PUI DMM-4026)
MEMS microphone footprint has its only GROUND pad as a ring around the sound port, with
a 1.0 mm copper keepout in the ring's hole.  FreeRouter could not attach to the ring, so
the microphone's ground stayed unconnected on every board (sparse or dense).

Setting the area-obstacle clearances to 0 makes the router's keepouts mean what KiCad's
mean.  Measured on FreeRouter 2.6.0: the minimal mic breakout and the dense audio-node
board both route with the ring connected, and KiCad DRC shows no keepout, hole-clearance
or clearance violation at the microphone.  Older FreeRouter (2.2.3 was tested) does NOT honour
this (the ring stays unconnected with these rules present), so callers gate on the version
(``freerouter_version.area_clearance_rules_apply``).
"""

import re
from typing import Tuple

# Specctra clearance types that involve an area (keepout) obstacle.
AREA_CLEARANCE_TYPES: Tuple[str, ...] = ("smd_area", "pin_area", "wire_area", "via_area")

_RULE_INDENT = "      "


def _balanced_end(text: str, open_idx: int) -> int:
    """Index of the ``)`` matching the ``(`` at *open_idx*, or -1.  The rule block holds
    no quoted strings, so plain depth counting is enough here."""
    depth = 0
    for i in range(open_idx, len(text)):
        c = text[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def add_zero_area_clearance(dsn: str) -> Tuple[str, bool]:
    """Add ``(clearance 0 (type <area type>))`` for each of AREA_CLEARANCE_TYPES to the
    ``(structure ...)`` default ``(rule ...)`` block.  Returns ``(text, applied)``.

    Unchanged (``applied`` False) when: the DSN has no ``(keepout`` (nothing for the rule
    to affect -- boards without keepouts stay byte-identical); the area clearances are
    already declared (idempotent); or there is no structure rule block to extend.
    """
    if "(keepout" not in dsn:
        return dsn, False
    s_idx = dsn.find("(structure")
    if s_idx < 0:
        return dsn, False
    s_end = _balanced_end(dsn, s_idx)
    if s_end < 0:
        return dsn, False
    structure = dsn[s_idx:s_end + 1]
    m = re.search(r"\(rule\b", structure)
    if m is None:
        return dsn, False
    r_open = s_idx + m.start()
    r_close = _balanced_end(dsn, r_open)
    if r_close < 0:
        return dsn, False
    rule = dsn[r_open:r_close + 1]
    wanted = [t for t in AREA_CLEARANCE_TYPES
              if not re.search(r"\(clearance\s+[-\d.]+\s+\(type\s+" + t + r"\)\)", rule)]
    if not wanted:
        return dsn, False
    lines = "".join(f"\n{_RULE_INDENT}(clearance 0 (type {t}))" for t in wanted)
    # Insert at the end of the rule's last line, so the closing paren keeps its own line.
    insert_at = r_close
    while insert_at > r_open and dsn[insert_at - 1] in " \t\r\n":
        insert_at -= 1
    return dsn[:insert_at] + lines + dsn[insert_at:], True
