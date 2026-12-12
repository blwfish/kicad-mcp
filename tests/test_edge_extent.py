"""#198: the pre-route BOARD-EDGE check judges a footprint by its PADS (copper), not its
full bounding box.  The full bbox includes the antenna keepout rule area (ESP32 module:
20 mm past the edge), silk/fab outlines and connector bodies, none of which is a
placement error; on two real 4-layer boards every footprint it flagged had its pads
0.7-4.9 mm INSIDE the outline.

edge_extent_bbox lives in a string that runs inside KiCad's Python, so (per
docs/BOUNDARY_OPS.md) it is exec'd here against duck-typed pcbnew objects.  Thresholds
pinned: pad touching the outline (inside), 0.001 mm beyond (outside), and sub-rounding
excursions (the helper rounds to 3 dp, so 0.0004 mm vanishes -- pinned, not endorsed).
"""

import types
from unittest.mock import patch

import pytest

from kicad_mcp.utils.geometry import rect_inside
from kicad_mcp.utils.keepout_helpers import EDGE_EXTENT_HELPER

NM = 1e6
OUTLINE = {"x_min_mm": 100.0, "y_min_mm": 60.0, "x_max_mm": 119.0, "y_max_mm": 135.0}


def _box(x0, y0, x1, y1):
    return types.SimpleNamespace(
        GetX=lambda: int(round(x0 * NM)), GetY=lambda: int(round(y0 * NM)),
        GetRight=lambda: int(round(x1 * NM)), GetBottom=lambda: int(round(y1 * NM)))


class _Pad:
    def __init__(self, box):
        self._b = _box(*box)

    def GetBoundingBox(self):
        return self._b


class _FP:
    """pads: list of (x0, y0, x1, y1) mm.  full: the GetBoundingBox(False, False) box."""
    def __init__(self, pads, full=(0, 0, 1, 1), graphics=()):
        self._pads = [_Pad(p) for p in pads]
        self._full = _box(*full)
        self._graphics = list(graphics)

    def Pads(self):
        return self._pads

    def GraphicalItems(self):
        return self._graphics

    def Zones(self):
        return []

    def GetBoundingBox(self, *_a):
        return self._full


def _edge_fn():
    ns = {"pcbnew": types.SimpleNamespace(
        ToMM=lambda v: v / NM, F_Fab=1, B_Fab=2, F_SilkS=3, B_SilkS=4, F_CrtYd=5, B_CrtYd=6)}
    exec(EDGE_EXTENT_HELPER, ns)
    return ns["edge_extent_bbox"]


def _rect(t):
    return {"x_min_mm": t[0], "y_min_mm": t[1], "x_max_mm": t[2], "y_max_mm": t[3]}


def test_extent_is_the_union_of_the_pad_boxes():
    fp = _FP([(101, 70, 102, 71), (105, 80, 106, 83)], full=(90, 50, 130, 150))
    assert _edge_fn()(fp) == (101.0, 70.0, 106.0, 83.0)    # the (huge) full bbox is ignored


def test_the_antenna_case_pads_inside_while_the_full_bbox_is_far_outside():
    """U1 on a real board: full bbox 20 mm past the edge, pads 0.7 mm inside."""
    fp = _FP([(110, 100, 118.3, 134.3)], full=(100, 80, 139.0, 135))
    assert not rect_inside({"x_min_mm": 100.0, "y_min_mm": 80.0, "x_max_mm": 139.0,
                            "y_max_mm": 135.0}, OUTLINE)             # the OLD verdict
    assert rect_inside(_rect(_edge_fn()(fp)), OUTLINE)               # the new one


def test_a_connector_whose_body_overhangs_but_whose_pads_are_inside_passes():
    fp = _FP([(101.5, 70, 106, 80)], full=(97.0, 68, 108, 82))
    assert rect_inside(_rect(_edge_fn()(fp)), OUTLINE)


@pytest.mark.parametrize("pad_right, inside", [
    (119.0,        True),     # pad touches the outline exactly: non-strict, inside
    (119.001,      False),    # 0.001 mm beyond: the smallest excursion the 3 dp rounding keeps
    (118.999,      True),
    (119.0004,     True),     # < 0.0005 mm beyond rounds away -- pinned current behaviour
    (125.0,        False),    # a real overhang of copper
])
def test_pad_at_the_right_outline_edge(pad_right, inside):
    fp = _FP([(110, 70, pad_right, 71)])
    assert rect_inside(_rect(_edge_fn()(fp)), OUTLINE) is inside


@pytest.mark.parametrize("pad, inside", [
    ((100.0,   70, 102, 71), True),      # left edge: touching
    ((99.999,  70, 102, 71), False),     # left edge: 0.001 mm beyond
    ((105, 60.0,   106, 62), True),      # top edge: touching
    ((105, 59.999, 106, 62), False),
    ((105, 130, 106, 135.0),   True),    # bottom edge: touching
    ((105, 130, 106, 135.001), False),
])
def test_every_edge_is_a_non_strict_boundary_at_the_3dp_resolution(pad, inside):
    """The right edge is pinned above; the same boundary on the other three (the min
    sides go through a different rounding call, which an earlier mutation found)."""
    assert rect_inside(_rect(_edge_fn()(_FP([pad]))), OUTLINE) is inside


@pytest.mark.parametrize("pad", [(98.0, 70, 102, 71), (110, 58.0, 112, 62),
                                 (110, 130, 112, 140), (110, 70, 125, 71)])
def test_copper_past_any_of_the_four_edges_is_outside(pad):
    assert not rect_inside(_rect(_edge_fn()(_FP([pad]))), OUTLINE)


def test_one_pad_outside_is_enough():
    fp = _FP([(105, 70, 106, 71), (118, 70, 121, 71)])      # second pad crosses x_max
    assert not rect_inside(_rect(_edge_fn()(fp)), OUTLINE)


def test_a_footprint_with_no_pads_falls_back_to_the_placement_extent():
    """A logo / keepout-only footprint: no copper to judge, so use the body extent
    (placement_extent_bbox -> body_bbox's last-resort full bbox when it has no graphics
    either).  Pins the fallback so a pad-less part is never silently 'inside'."""
    fp = _FP([], full=(130.0, 70.0, 140.0, 80.0))
    assert _edge_fn()(fp) == (130.0, 70.0, 140.0, 80.0)
    assert not rect_inside(_rect(_edge_fn()(fp)), OUTLINE)


class TestBothPreflightScriptsUseIt:
    """The embedded scripts can't run here, so pin that each edge check consults
    edge_extent_bbox (and not the full bbox), and that the keepout-ZONE check still
    uses the full bbox."""

    @staticmethod
    def _script(fn):
        with patch("kicad_mcp.tools.pcb_autoroute.run_pcbnew_script") as a, \
                patch("kicad_mcp.tools.pcb_keepout.run_pcbnew_script") as k, \
                patch("kicad_mcp.tools.pcb_autoroute.validate_project_path", return_value=None), \
                patch("kicad_mcp.tools.pcb_keepout.validate_project_path", return_value=None):
            a.return_value = k.return_value = {"status": "ok"}
            if fn == "autoroute":
                from kicad_mcp.tools.pcb_autoroute import _run_pre_route_check
                _run_pre_route_check("/x/b.kicad_pcb")
                return a.call_args[0][0]
            from kicad_mcp.tools.pcb_keepout import _op_pre_route_check
            _op_pre_route_check("/x/b.kicad_pcb")
            return k.call_args[0][0]

    @pytest.mark.parametrize("which", ["autoroute", "keepout"])
    def test_edge_check_uses_the_pad_extent_and_zone_check_keeps_the_full_bbox(self, which):
        script = self._script(which)
        assert "ee = edge_extent_bbox(fp)" in script
        assert "rect_inside(edge_rect, outline)" in script
        assert "rect_inside(fp_rect, outline)" not in script        # old edge test gone
        assert "fp_bbox = fp.GetBoundingBox(False, False)" in script  # keepout overlap unchanged
        assert "pads extend outside board outline" in script
