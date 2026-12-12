"""Zero area-clearance DSN rule (utils/dsn_rules.py) and its version gate.

Why it exists: FreeRouter puts its default clearance around a keepout; KiCad's rule
areas have no halo.  The ICS-43434 microphone's only ground pad is a ring around a
copper keepout, so the router could not attach to it (measured on a minimal breakout
and a dense board).  Boundary cases pinned here: no keepout (byte-identical), rule
already present (idempotent, existing value kept), rule only in a net class (must not
be edited), version at / below / above the gate.
"""
from pathlib import Path

import pytest

from kicad_mcp.utils.dsn_rules import AREA_CLEARANCE_TYPES, add_zero_area_clearance
from kicad_mcp.utils.freerouter_version import (
    FREEROUTER_AREA_CLEARANCE_MIN,
    area_clearance_rules_apply,
)

FIXTURE = Path(__file__).parent / "fixtures" / "dsn" / "firmware_esp32dev_a.dsn"


def _dsn(structure_rule="(rule\n      (width 200)\n      (clearance 200)\n      (clearance 50 (type smd_smd))\n    )",
         keepout=True, class_rule="(rule (width 200) (clearance 200))"):
    ko = '    (keepout "" (circle F.Cu 1000 0 -710))\n' if keepout else ""
    return (
        "(pcb x.dsn\n  (structure\n    (layer F.Cu (type signal))\n"
        f"    {structure_rule}\n  )\n  (library\n    (image A\n{ko}    )\n  )\n"
        f"  (network\n    (class kicad_default GND\n      {class_rule}\n    )\n  )\n)\n"
    )


def _count(text, t):
    return text.count(f"(clearance 0 (type {t}))")


def test_adds_all_four_area_clearances_to_the_structure_rule():
    out, applied = add_zero_area_clearance(_dsn())
    assert applied is True
    assert all(_count(out, t) == 1 for t in AREA_CLEARANCE_TYPES)
    assert set(AREA_CLEARANCE_TYPES) == {"smd_area", "pin_area", "wire_area", "via_area"}


def test_edit_lands_inside_the_structure_rule_not_the_net_class_rule():
    out, _ = add_zero_area_clearance(_dsn())
    structure = out[out.index("(structure"):out.index("(library")]
    network = out[out.index("(network"):]
    assert "(type smd_area)" in structure
    assert "(type smd_area)" not in network
    assert "(rule (width 200) (clearance 200))" in network       # class rule untouched


def test_the_rule_stays_well_formed():
    out, _ = add_zero_area_clearance(_dsn())
    assert out.count("(") == out.count(")")
    i = out.index("(rule")
    assert out[i:].startswith("(rule\n      (width 200)\n      (clearance 200)\n"
                              "      (clearance 50 (type smd_smd))\n      (clearance 0 (type smd_area))")


def test_no_keepout_leaves_the_text_byte_identical():
    text = _dsn(keepout=False)
    out, applied = add_zero_area_clearance(text)
    assert applied is False and out == text


def test_idempotent():
    once, a1 = add_zero_area_clearance(_dsn())
    twice, a2 = add_zero_area_clearance(once)
    assert a1 is True and a2 is False and twice == once


def test_an_existing_area_clearance_is_kept_not_overwritten_or_duplicated():
    rule = ("(rule\n      (width 200)\n      (clearance 200)\n"
            "      (clearance 50 (type smd_area))\n    )")
    out, applied = add_zero_area_clearance(_dsn(structure_rule=rule))
    assert applied is True
    assert out.count("(type smd_area)") == 1 and "(clearance 50 (type smd_area))" in out
    assert [_count(out, t) for t in ("pin_area", "wire_area", "via_area")] == [1, 1, 1]


def test_all_four_already_present_is_a_no_op():
    rule = "(rule\n      (width 200)\n" + "".join(
        f"      (clearance 7 (type {t}))\n" for t in AREA_CLEARANCE_TYPES) + "    )"
    text = _dsn(structure_rule=rule)
    out, applied = add_zero_area_clearance(text)
    assert applied is False and out == text


def test_no_structure_rule_block_is_left_alone_not_invented():
    text = _dsn(structure_rule="(boundary (path pcb 0 0 0 1 1))")
    out, applied = add_zero_area_clearance(text)
    assert applied is False and out == text
    assert "(type smd_area)" not in out


def test_no_structure_at_all_is_left_alone():
    text = '(pcb x.dsn (library (image A (keepout "" (circle F.Cu 1000 0 0)))))'
    out, applied = add_zero_area_clearance(text)
    assert applied is False and out == text


def test_the_real_exported_dsn_fixture_is_edited_and_stays_balanced():
    text = FIXTURE.read_text()
    assert "(keepout" in text                      # ESP32 antenna keepouts
    out, applied = add_zero_area_clearance(text)
    assert applied is True
    assert out.count("(") == out.count(")")
    assert len(out) - len(text) == sum(len(f"\n      (clearance 0 (type {t}))")
                                       for t in AREA_CLEARANCE_TYPES)
    # Only the rule block changed: removing the added lines restores the original.
    restored = out
    for t in AREA_CLEARANCE_TYPES:
        restored = restored.replace(f"\n      (clearance 0 (type {t}))", "")
    assert restored == text


# --- version gate: at / below / above FREEROUTER_AREA_CLEARANCE_MIN ----------------

def test_gate_minimum_is_2_6_0():
    assert FREEROUTER_AREA_CLEARANCE_MIN == (2, 6, 0)


@pytest.mark.parametrize("version, expected", [
    ((2, 5, 9), False),     # just below
    ((2, 6, 0), True),      # at (non-strict)
    ((2, 6, 1), True),      # just above
    ((2, 2, 3), False),     # the old pinned series: ring stays unreachable there
    ((3, 0, 0), True),
    (None, False),          # unknown version: do not guess
])
def test_gate_boundaries(version, expected):
    assert area_clearance_rules_apply(version) is expected
