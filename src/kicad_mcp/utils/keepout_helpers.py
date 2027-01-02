"""
Shared pcbnew helper code embedded in subprocess scripts.

This module provides a single source of truth for the Python code that runs
inside KiCad's Python 3.9 subprocess (via pcbnew_bridge). The code is stored
as string constants because it gets embedded into dynamically generated
pcbnew scripts — it cannot be imported as a normal module.

Usage in f-string scripts:
    script = f\"\"\"
    import pcbnew, json, os
    {KEEPOUT_HELPER}
    {COURTYARD_BBOX_HELPER}
    {LIB_SEARCH_HELPER}
    ...
    \"\"\"

If you modify these helpers, all consumers pick up the change automatically.

The pure-geometry primitives (rects_overlap, rect_inside, overlap_area,
signed_gap_mm, aabb_overlap, aabb_inside) live in ``utils.geometry`` and
are made available to embedded scripts by prepending
:data:`~kicad_mcp.utils.geometry.GEOMETRY_HELPER` to KEEPOUT_HELPER.  Both
the Python-side ``import`` and the embedded-script string reference the
same source.
"""

from kicad_mcp.utils.geometry import GEOMETRY_HELPER
from kicad_mcp.utils.netlist_parser import POWER_NET_HELPER

# ---------------------------------------------------------------------------
# Keepout zone helpers
# Provides: extract_keepouts(), get_board_outline(), and (via GEOMETRY_HELPER)
#           rects_overlap(), overlap_area(), rect_inside(), signed_gap_mm()
# Requires: pcbnew in scope (imported inside functions)
# ---------------------------------------------------------------------------
KEEPOUT_HELPER = GEOMETRY_HELPER + """
def extract_keepouts(board):
    import pcbnew
    keepouts = []
    def process_zone(zone, source, source_ref=""):
        if not zone.GetIsRuleArea():
            return None
        bbox = zone.GetBoundingBox()
        layers = []
        for lid in zone.GetLayerSet().Seq():
            layers.append(board.GetLayerName(lid))
        poly_set = zone.Outline()
        pts = []
        if poly_set.OutlineCount() > 0:
            ol = poly_set.Outline(0)
            for i in range(ol.PointCount()):
                pt = ol.CPoint(i)
                pts.append([round(pcbnew.ToMM(pt.x), 3), round(pcbnew.ToMM(pt.y), 3)])
        # Narrow to AttributeError — older pcbnew versions may not expose
        # m_Uuid. Anything else (RuntimeError, etc.) propagates rather than
        # silently producing an empty UUID that breaks downstream dedup.
        if hasattr(zone, 'm_Uuid'):
            uuid_str = zone.m_Uuid.AsString()
        else:
            uuid_str = ""
        return {
            "source": source,
            "source_ref": source_ref,
            "uuid": uuid_str,
            "layers": layers,
            "constraints": {
                "no_tracks": zone.GetDoNotAllowTracks(),
                "no_vias": zone.GetDoNotAllowVias(),
                "no_pads": zone.GetDoNotAllowPads(),
                "no_footprints": zone.GetDoNotAllowFootprints(),
                # KiCad 10 renamed GetDoNotAllowCopperPour → GetDoNotAllowZoneFills
                "no_copper_pour": (zone.GetDoNotAllowZoneFills()
                                   if hasattr(zone, "GetDoNotAllowZoneFills")
                                   else zone.GetDoNotAllowCopperPour()),
            },
            "bounding_box": {
                "x_min_mm": round(pcbnew.ToMM(bbox.GetX()), 3),
                "y_min_mm": round(pcbnew.ToMM(bbox.GetY()), 3),
                "x_max_mm": round(pcbnew.ToMM(bbox.GetRight()), 3),
                "y_max_mm": round(pcbnew.ToMM(bbox.GetBottom()), 3),
            },
            "polygon_pts_mm": pts,
        }
    for zone in board.Zones():
        info = process_zone(zone, "board")
        if info:
            keepouts.append(info)
    for fp in board.GetFootprints():
        # Guard fp.Zones() — absent on older pcbnew API. Other
        # AttributeErrors propagate rather than silently dropping all
        # footprint-level keepouts.
        if hasattr(fp, 'Zones'):
            for zone in fp.Zones():
                info = process_zone(zone, "footprint", fp.GetReference())
                if info:
                    keepouts.append(info)
    return keepouts

_BLOCKED_CONSTRAINT_LABELS = {
    "no_tracks": "tracks",
    "no_vias": "vias",
    "no_pads": "pads",
    "no_footprints": "footprints",
    "no_copper_pour": "copper_pour",
}

def blocked_constraints(c):
    \"\"\"Return labels for True-valued constraint keys.

    Explicit mapping rather than `k.replace("no_", "")` so a new constraint
    key without the "no_" prefix (or one with "no_" in a different position)
    fails loudly instead of silently producing a wrong label.
    \"\"\"
    return [_BLOCKED_CONSTRAINT_LABELS[k] for k, v in c.items()
            if v and k in _BLOCKED_CONSTRAINT_LABELS]

def get_board_outline(board):
    import pcbnew
    edge_cuts_id = board.GetLayerID("Edge.Cuts")
    xs, ys = [], []
    for drawing in board.GetDrawings():
        if drawing.GetLayer() == edge_cuts_id:
            start = drawing.GetStart()
            end = drawing.GetEnd()
            xs.extend([pcbnew.ToMM(start.x), pcbnew.ToMM(end.x)])
            ys.extend([pcbnew.ToMM(start.y), pcbnew.ToMM(end.y)])
    if not xs:
        return None
    return {
        "x_min_mm": round(min(xs), 3),
        "y_min_mm": round(min(ys), 3),
        "x_max_mm": round(max(xs), 3),
        "y_max_mm": round(max(ys), 3),
        "width_mm": round(max(xs) - min(xs), 3),
        "height_mm": round(max(ys) - min(ys), 3),
    }

"""

# ---------------------------------------------------------------------------
# Courtyard bounding box helpers
#
# Two flavors are exposed because different embedded scripts want different
# return types: COURTYARD_BBOX_HELPER returns a dict with named fields,
# COURTYARD_BBOX_TUPLE_HELPER returns a tuple plus POWER_NETS/signal_net_count.
# Both share the same underlying geometry through _GET_BBOX_TUPLE_BODY — a
# single source of truth for "compute the courtyard bbox of a footprint."
# ---------------------------------------------------------------------------
_GET_BBOX_TUPLE_BODY = """
def _get_courtyard_bbox_tuple(fp):
    x_min = float("inf"); y_min = float("inf")
    x_max = float("-inf"); y_max = float("-inf")
    found = False
    for item in fp.GraphicalItems():
        # Layer-ID comparison, not a display-name substring match: KiCad 10
        # renamed the courtyard layer's DISPLAY name from "F.CrtYd"/"B.CrtYd"
        # to "F.Courtyard"/"B.Courtyard" (verified against a real KiCad 10.0.3
        # install) -- "CrtYd" is not a substring of "Courtyard", so this
        # helper silently found ZERO courtyard graphics on KiCad 10 and always
        # fell through to the less-accurate pad-bbox fallback below. The
        # sibling BODY_EXTENT_HELPER in this same file already uses the
        # layer-ID constants for this exact reason.
        if item.GetLayer() in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
            found = True
            bbox = item.GetBoundingBox()
            x_min = min(x_min, pcbnew.ToMM(bbox.GetX()))
            y_min = min(y_min, pcbnew.ToMM(bbox.GetY()))
            x_max = max(x_max, pcbnew.ToMM(bbox.GetRight()))
            y_max = max(y_max, pcbnew.ToMM(bbox.GetBottom()))
    if found:
        return (round(x_min, 3), round(y_min, 3), round(x_max, 3), round(y_max, 3))
    for pad in fp.Pads():
        found = True
        pos = pad.GetPosition(); size = pad.GetSize()
        x = pcbnew.ToMM(pos.x); y = pcbnew.ToMM(pos.y)
        w = pcbnew.ToMM(size.x); h = pcbnew.ToMM(size.y)
        x_min = min(x_min, x - w/2); y_min = min(y_min, y - h/2)
        x_max = max(x_max, x + w/2); y_max = max(y_max, y + h/2)
    if found:
        return (round(x_min, 3), round(y_min, 3), round(x_max, 3), round(y_max, 3))
    return None
"""

COURTYARD_BBOX_HELPER = _GET_BBOX_TUPLE_BODY + """
def get_courtyard_bbox(fp):
    bbox = _get_courtyard_bbox_tuple(fp)
    if bbox is None:
        return None
    return {"x_min_mm": bbox[0], "y_min_mm": bbox[1],
            "x_max_mm": bbox[2], "y_max_mm": bbox[3]}
"""

COURTYARD_BBOX_TUPLE_HELPER = POWER_NET_HELPER + _GET_BBOX_TUPLE_BODY + """
get_courtyard_bbox = _get_courtyard_bbox_tuple

def signal_net_count(fp):
    # Count distinct non-power, non-empty nets attached to this footprint.
    # Power classification uses the canonical is_power_net (prefix match),
    # not a hand-typed set — the prior inline POWER_NETS missed nets like
    # "+12V_FILTERED" or "VSS_A" that match by prefix.
    nets = set()
    for pad in fp.Pads():
        n = pad.GetNetname()
        if n and not is_power_net(n):
            nets.add(n)
    return len(nets)
"""

# ---------------------------------------------------------------------------
# Courtyard-collision predicate -- "do these two footprints' courtyards overlap?"
# the way KiCad DRC's courtyards_overlap decides it: on the real courtyard
# POLYGONS, front-vs-front / back-vs-back only. A courtyard is not its bounding
# box: the ESP32 module's is T-shaped (an antenna wing over a narrower body,
# 1438 mm^2 inside a 2023 mm^2 bbox), and a bbox test reports every part seated
# in the notches beside the body as overlapping it. Verified equal to DRC on
# KiCad 9.0.9 and 10.0.3 at overlap 0.1 mm / overlap <=10 um / touching / gap
# (touching counts as CLEAR in both), and that DRC ignores opposite-side pairs.
# Requires: pcbnew. Passed to nudge_overlapping_footprints as collide_fn.
# ---------------------------------------------------------------------------
COURTYARD_COLLIDE_HELPER = """
def courtyards_collide(fa, fb):
    la = pcbnew.F_CrtYd if fa.GetLayer() == pcbnew.F_Cu else pcbnew.B_CrtYd
    lb = pcbnew.F_CrtYd if fb.GetLayer() == pcbnew.F_Cu else pcbnew.B_CrtYd
    if la != lb:
        return False  # DRC never compares a front courtyard with a back one
    pa = fa.GetCourtyard(la)
    pb = fb.GetCourtyard(lb)
    if pa.OutlineCount() == 0 or pb.OutlineCount() == 0:
        return True  # no courtyard polygon to judge by: keep the caller's bbox verdict
    return bool(pa.Collide(pb, 0))
"""

# ---------------------------------------------------------------------------
# Footprint-nudge helper — SINGLE SOURCE OF TRUTH for the "push overlapping
# footprints apart" operation, shared by the autoroute and DRC-fix placement
# steps (previously two drifted copies; the autoroute copy ignored the board
# outline and nudged against stale bboxes, so it could shove parts past
# Edge.Cuts — h-autoroute-nudge).
# Requires: pcbnew, and get_courtyard_bbox / signal_net_count from
# COURTYARD_BBOX_TUPLE_HELPER. Overlap + containment are inlined so it carries
# no other helper dependency. nudge_overlapping_footprints -> (count, refs);
# nudge_overlapping_footprints_detailed -> (count, refs, moves), where moves is one
# {reference, from, to, rotation} per moved footprint (issue #197) -- the former is a
# thin wrapper over the latter so there is ONE implementation of the nudge.
# ---------------------------------------------------------------------------
NUDGE_PLACEMENT_HELPER = """
def _board_outline_mm(board):
    if hasattr(board, "GetBoardEdgesBoundingBox"):
        bb = board.GetBoardEdgesBoundingBox()
        if bb.GetWidth() > 0:
            return (pcbnew.ToMM(bb.GetX()), pcbnew.ToMM(bb.GetY()),
                    pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom()))
    return None


def nudge_overlapping_footprints_detailed(board, spacing=0.5, max_passes=3, bbox_fn=None, collide_fn=None):
    # Move overlapping footprints apart, never outside the board outline, and
    # refresh each mover's bbox so later pairs in the same pass see the new
    # position. Returns (move_count, moved_refs, moves): moves has one entry per
    # footprint that moved -- {reference, from: [x, y] (position BEFORE the first
    # nudge), to: [x, y] (position after the last), rotation (degrees, unchanged by
    # the nudge)} -- in mm, sorted by reference, so a caller whose placement comes
    # from a script can adopt the moves back into it.
    # bbox_fn(fp) -> (xmin, ymin, xmax, ymax) mm or None: the extent to separate.
    # Default (None) is the footprint courtyard, which is what drc(autofix) wants;
    # the autoroute preflight passes placement_extent_bbox instead.
    # collide_fn(fp_a, fp_b) -> bool: optional second opinion on a pair whose
    # extents overlap. It can only REMOVE a pair (a bbox overlap that is not a real
    # collision), never add one; drc(autofix) passes courtyards_collide so only
    # overlaps KiCad's own DRC reports get nudged.
    extent = bbox_fn if bbox_fn is not None else get_courtyard_bbox
    outline = _board_outline_mm(board)

    def _overlap(a, b):  # non-strict AABB overlap (touching counts)
        return a[0] <= b[2] and a[2] >= b[0] and a[1] <= b[3] and a[3] >= b[1]

    def _inside(nb):
        return outline is None or (nb[0] >= outline[0] and nb[1] >= outline[1]
                                   and nb[2] <= outline[2] and nb[3] <= outline[3])

    moved_refs = []
    moves = {}
    move_count = 0
    for _pass in range(max_passes):
        fp_data = []
        for fp in board.GetFootprints():
            bbox = extent(fp)
            if bbox is None:
                continue
            fp_data.append({"ref": fp.GetReference(), "fp": fp,
                            "bbox": bbox, "nets": signal_net_count(fp)})
        pairs = [(fp_data[i], fp_data[j])
                 for i in range(len(fp_data)) for j in range(i + 1, len(fp_data))
                 if _overlap(fp_data[i]["bbox"], fp_data[j]["bbox"])
                 and (collide_fn is None
                      or collide_fn(fp_data[i]["fp"], fp_data[j]["fp"]))]
        if not pairs:
            break
        moved = False
        for a, b in pairs:
            # move the less-connected footprint; deterministic tie-break by ref
            mover, anchor = (a, b) if (a["nets"], a["ref"]) <= (b["nets"], b["ref"]) else (b, a)
            mb = mover["bbox"]; ab = anchor["bbox"]
            ox = min(mb[2], ab[2]) - max(mb[0], ab[0])
            oy = min(mb[3], ab[3]) - max(mb[1], ab[1])
            if ox < 0 or oy < 0:  # a prior move this pass already separated them
                continue
            old = mover["fp"].GetPosition()
            old_x = pcbnew.ToMM(old.x); old_y = pcbnew.ToMM(old.y)
            cand = []
            axes = ((ox, 0), (oy, 1)) if ox <= oy else ((oy, 1), (ox, 0))
            for overlap, axis in axes:
                d = overlap + spacing
                if axis == 0:
                    s = 1 if (mb[0] + mb[2]) >= (ab[0] + ab[2]) else -1
                    cand.extend([(s * d, 0), (-s * d, 0)])
                else:
                    s = 1 if (mb[1] + mb[3]) >= (ab[1] + ab[3]) else -1
                    cand.extend([(0, s * d), (0, -s * d)])
            w = mb[2] - mb[0]; h = mb[3] - mb[1]
            off_x = old_x - (mb[0] + w / 2); off_y = old_y - (mb[1] + h / 2)
            for ddx, ddy in cand:
                nx = old_x + ddx; ny = old_y + ddy
                nb = (nx - off_x - w / 2, ny - off_y - h / 2,
                      nx - off_x + w / 2, ny - off_y + h / 2)
                if _inside(nb):
                    mover["fp"].SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(nx), pcbnew.FromMM(ny)))
                    mover["bbox"] = nb
                    move_count += 1
                    moved = True
                    moved_refs.append(mover["ref"])
                    rec = moves.get(mover["ref"])
                    if rec is None:
                        rot = mover["fp"].GetOrientationDegrees() if hasattr(mover["fp"], "GetOrientationDegrees") else None
                        rec = {"reference": mover["ref"], "from": [round(old_x, 6), round(old_y, 6)],
                               "rotation": rot}
                        moves[mover["ref"]] = rec
                    rec["to"] = [round(nx, 6), round(ny, 6)]
                    break
        if not moved:
            break
    return move_count, moved_refs, [moves[r] for r in sorted(moves)]


def nudge_overlapping_footprints(board, spacing=0.5, max_passes=3, bbox_fn=None, collide_fn=None):
    # (move_count, moved_refs): the original two-value form, for callers that only
    # need counts (drc(autofix)). Delegates to the detailed form.
    count, refs, _moves = nudge_overlapping_footprints_detailed(
        board, spacing, max_passes, bbox_fn, collide_fn)
    return count, refs
"""

# ---------------------------------------------------------------------------
# Library search helper
# Provides: lib_search_paths list, find_lib(lib_name) -> path or None
# Requires: os in scope
# ---------------------------------------------------------------------------
LIB_SEARCH_HELPER = """
_kicad_app = os.environ.get("KICAD_APP_PATH", "/Applications/KiCad/KiCad.app")
lib_search_paths = [
    _kicad_app + "/Contents/SharedSupport/footprints",
    os.path.expanduser("~/Documents/KiCad/footprints"),
    "/usr/share/kicad/footprints",
]

if os.name == "nt" and os.environ.get("KICAD_DEFAULT_BIN"):
    _root = os.path.dirname(os.path.normpath(os.environ["KICAD_DEFAULT_BIN"]))
    lib_search_paths.insert(0, os.path.join(_root, "share", "kicad", "footprints"))

def find_lib(lib_name):
    for sp in lib_search_paths:
        candidate = os.path.join(sp, lib_name + ".pretty")
        if os.path.isdir(candidate):
            return candidate
    return None
"""


# Shared body-extent measurement (single source for "the body bbox excluding the
# antenna keepout"), used by BOTH the placement collection loop and the
# board-size estimator. Uses version-stable layer-ID CONSTANTS, so it needs no
# board and sidesteps the KiCad-9 "F.CrtYd" -> KiCad-10 "F.Courtyard" rename.
BODY_EXTENT_HELPER = """
def body_bbox(fp, has_keepout):
    # Body bbox (xmin, ymin, xmax, ymax mm) EXCLUDING rule-area zones, so an
    # antenna keepout is free to overhang the board edge (spec §2). pads + the
    # Fab/Silk[/Courtyard] outline; courtyard is the outer bound for ordinary
    # parts but is EXCLUDED for keepout parts (on RF modules it wraps the antenna
    # keepout). Text skipped (reference/value bloat ~2x). Falls back to the full
    # body bbox if a footprint has neither pads nor body graphics.
    body = set([pcbnew.F_Fab, pcbnew.B_Fab, pcbnew.F_SilkS, pcbnew.B_SilkS])
    if not has_keepout:
        body.add(pcbnew.F_CrtYd)
        body.add(pcbnew.B_CrtYd)
    bx0 = by0 = float("inf")
    bx1 = by1 = float("-inf")
    for pad in fp.Pads():
        pb = pad.GetBoundingBox()
        bx0 = min(bx0, pcbnew.ToMM(pb.GetX())); by0 = min(by0, pcbnew.ToMM(pb.GetY()))
        bx1 = max(bx1, pcbnew.ToMM(pb.GetRight())); by1 = max(by1, pcbnew.ToMM(pb.GetBottom()))
    for it in fp.GraphicalItems():
        if it.GetLayer() in body and not hasattr(it, "GetText"):
            ib = it.GetBoundingBox()
            bx0 = min(bx0, pcbnew.ToMM(ib.GetX())); by0 = min(by0, pcbnew.ToMM(ib.GetY()))
            bx1 = max(bx1, pcbnew.ToMM(ib.GetRight())); by1 = max(by1, pcbnew.ToMM(ib.GetBottom()))
    if bx0 == float("inf"):
        bb = fp.GetBoundingBox(False, False)
        bx0, by0 = pcbnew.ToMM(bb.GetX()), pcbnew.ToMM(bb.GetY())
        bx1, by1 = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom())
    return bx0, by0, bx1, by1
"""

# "Area this footprint occupies" as the AUTOPLACER defines it: body_bbox with the
# keepout-aware courtyard rule. The pre-route check and its auto-fix nudge use
# this -- NOT the courtyard's bounding box -- so they cannot disagree with the
# placer. On an RF module the library courtyard is a T-shaped polygon (antenna
# wing over a narrower body; U1 on the expander board: bbox 48.6x41.6 mm vs a
# 19x18.7 mm body). Its BOUNDING BOX swallows the notches beside the body where
# the placer deliberately seats neighbours, so a bbox-based check flags them and
# the nudge tears the layout apart (issues #150/#151) -- even though KiCad DRC,
# which tests the real polygon, reports no overlap. The antenna keepout itself is
# still enforced separately by the keepout-zone check.
# Self-contained: carries body_bbox, requires only pcbnew in scope.
PLACEMENT_EXTENT_HELPER = BODY_EXTENT_HELPER + """
def placement_extent_bbox(fp):
    has_keepout = (any(z.GetIsRuleArea() for z in fp.Zones())
                   if hasattr(fp, "Zones") else False)
    x0, y0, x1, y1 = body_bbox(fp, has_keepout)
    return (round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3))
"""

# "Is this footprint on the board?" for the pre-route BOARD-EDGE check (issue #198):
# the bounding box of the footprint's PADS, i.e. its copper.  The full footprint
# bbox (GetBoundingBox) includes the antenna keepout rule area (ESP32 module: 20 mm
# past the edge), silk and fab outlines, and connector bodies, none of which is a
# placement error: an antenna keepout is MEANT to lie off the board and connectors
# are designed to overhang (measured on two real 4-layer boards: pads inside the
# outline by 0.7-4.9 mm in every case where the full bbox was 3-20 mm outside).
# What a fabricator and KiCad DRC care about is copper, so a part is "outside" when
# its pads are.  A footprint with no pads (a logo, a keepout-only footprint) falls
# back to placement_extent_bbox.  Used ONLY for the edge check; keepout-zone overlap
# still uses the full bbox.  Requires PLACEMENT_EXTENT_HELPER's placement_extent_bbox
# and pcbnew in scope -- this string carries both.
EDGE_EXTENT_HELPER = PLACEMENT_EXTENT_HELPER + """
def edge_extent_bbox(fp):
    x0 = y0 = float("inf")
    x1 = y1 = float("-inf")
    for pad in fp.Pads():
        pb = pad.GetBoundingBox()
        x0 = min(x0, pcbnew.ToMM(pb.GetX())); y0 = min(y0, pcbnew.ToMM(pb.GetY()))
        x1 = max(x1, pcbnew.ToMM(pb.GetRight())); y1 = max(y1, pcbnew.ToMM(pb.GetBottom()))
    if x0 == float("inf"):
        return placement_extent_bbox(fp)
    return (round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3))
"""
