"""`get_usage_guidance` MCP tool.

Thin wiring of `mcp-agent-notes` (design-docs/mcp-agent-notes/SPEC.md) into
kicad-mcp's FastMCP idiom. `NOTES` is the durable, authored knowledge this
project wants any connecting assistant to know without rediscovering it live
— `SERVER_INSTRUCTIONS` in server.py renders a bounded slice of it into the
`initialize` handshake, and `get_usage_guidance` is the query-tool fallback
for clients that drop that field, plus the full-detail/topic/search surface
`instructions` deliberately can't hold (see render_instructions()'s own
docstring: it must stay small regardless of corpus size).

Distinct from the per-call escalation notes on `audit(operation="placement")`
(pcb_keepout.py) and `pcb(operation="add_trace"/"add_via")` (pcb.py) — those
are runtime, per-response signal (closer to mcp-events); this is static,
per-connection knowledge, authored ahead of time.
"""

from __future__ import annotations

from datetime import date

from fastmcp import FastMCP
from mcp_agent_notes import Note, NoteKind, Priority, find, strategy, tactics

from kicad_mcp.utils.freerouter_version import validated_description

CAPABILITY_STATEMENT = (
    'KiCad EDA — design schematics and lay out PCBs. Most tools are routers '
    'that dispatch on an `operation=` argument (e.g. '
    'pcb(operation="place_footprint"), drc(operation="autofix"), '
    'library(operation="search")); the rest are standalone '
    '(build_pcb_from_schematic, estimate_board_size, suggest_placement, '
    'panelize_pcb, get_usage_guidance).'
)

QUERY_TOOL_NAME = "get_usage_guidance"

# Dated 2026-09-20 (this migration) rather than backdated to when each rule
# was first written into AGENT-INSTRUCTIONS.md/SERVER_INSTRUCTIONS — `added`
# drives render_instructions()'s "recently added" surfacing, and these are
# newly-structured entries even though the underlying rules aren't new.
_MIGRATED = date(2026, 9, 20)

# The version in the FreeRouter note below comes from the same constant that gates the
# runtime warning, so the guidance and the gate cannot drift apart.
_FR_VALIDATED = validated_description()

NOTES: tuple[Note, ...] = (
    Note(
        id="never-hand-route",
        added=_MIGRATED,
        priority=Priority.CRITICAL,
        kind=NoteKind.TACTIC,
        summary=(
            "Never hand-route with pcb(operation='add_trace'/'add_via') for "
            "more than a touch-up — use autoroute(operation='run') instead."
        ),
        detail=(
            "LLMs cannot compute spatial clearances reliably by hand — "
            "manually placed traces routinely short nets or violate "
            "clearances. autoroute(operation='run') wraps FreeRouter and "
            "solves routing in seconds with zero violations. add_trace/"
            "add_via exist only for minor touch-ups after autorouting."
        ),
        tags=("routing",),
        addresses=(
            "trace placement fails clearance",
            "manual routing shorts a net",
            "how do I route a board",
            "add_trace",
            "add_via",
        ),
    ),
    Note(
        id="never-guess-library-names",
        added=_MIGRATED,
        priority=Priority.CRITICAL,
        kind=NoteKind.TACTIC,
        summary=(
            "Never guess library or footprint names from training data — "
            "they change between KiCad versions. Search first with "
            "library(operation='search')."
        ),
        tags=("library",),
        addresses=(
            "symbol not found",
            "footprint not found",
            "unknown lib_id",
            "library name wrong",
        ),
    ),
    Note(
        id="no-concurrent-pcb-writes",
        added=date(2026, 9, 22),
        priority=Priority.CRITICAL,
        kind=NoteKind.TACTIC,
        summary=(
            "Two mutating calls against the same PCB file within ONE server "
            "process now fail fast instead of corrupting it — but you must "
            "still serialize yourself across TWO separate kicad-mcp server "
            "processes (e.g. two agent sessions); that case is not protected."
        ),
        detail=(
            "A per-resolved-path in-process lock (utils/pcb_lock.py) now "
            "guards every mutating pcb/autoroute/drc(autofix)/"
            "audit(auto_fix_placement)/panelize_pcb/build_pcb_from_schematic "
            "call: a second mutating call on a path already locked returns "
            "{\"status\": \"error\", \"error\": \"...already in progress...\"} "
            "immediately (never blocks and waits — a queued autoroute pass "
            "can legitimately hold the lock for up to 30 minutes). Read-only "
            "calls (get_pad_positions, list_nets, list_footprints, drc(run), "
            "most audit(...) operations) never acquire it and stay safe to "
            "run in parallel or delegate to subagents, same as before.\n\n"
            "This is genuinely an in-process fix, not a general one. It "
            "does NOT cover: (1) two separate kicad-mcp server processes "
            "(e.g. two Claude Code sessions, each with their own "
            "stdio-connected server) pointed at the same file — a lock held "
            "in one process's memory is invisible to another process, and "
            "real cross-process file locking would need OS-level primitives "
            "(flock/fcntl/LockFileEx — three different models) that don't "
            "even agree with each other over NFS/SMB, and don't apply at "
            "all to a board in a Dropbox/OneDrive/iCloud-synced folder; (2) "
            "schematic(...) operations, which mutate an in-memory "
            "module-level object, not a file, until save() -- a different "
            "concurrency model, not locked by this mechanism at all. Across "
            "either of those boundaries, the original rule still applies: "
            "serialize yourself."
        ),
        tags=("pcb",),
        addresses=(
            "PCB file corrupted",
            "board file unreadable after edit",
            "parallel PCB edits",
            "already in progress",
            "lock busy",
            "two agent sessions same board",
        ),
    ),
    Note(
        id="verify-before-finishing",
        added=_MIGRATED,
        priority=Priority.HIGH,
        kind=NoteKind.TACTIC,
        summary=(
            "Verify with both audit(operation='all') and "
            "drc(operation='run') before declaring a board done — they "
            "check different things."
        ),
        detail=(
            "audit(operation='all') checks courtyard/keepout/clearance "
            "geometry directly; drc(operation='run') runs KiCad's own DRC "
            "engine, which also catches unrouted nets and schematic-parity "
            "errors that audit doesn't see. Neither alone is a complete "
            "check."
        ),
        tags=(),
        addresses=("is the board done", "final checks before manufacturing"),
    ),
    Note(
        id="audit-placement-blind-spot",
        added=_MIGRATED,
        priority=Priority.HIGH,
        kind=NoteKind.TACTIC,
        summary=(
            "audit(operation='placement') reporting clean does not mean "
            "the board is clean — it only checks keepout/board-edge "
            "geometry. Use audit(operation='all') for pad clearances and "
            "silkscreen too."
        ),
        detail=(
            "placement checks keepout-zone overlap and board-outline "
            "overhang only, using each footprint's bounding box. It does "
            "not check pad-to-pad clearance (operation='pad_clearances') "
            "or silkscreen overlap (operation='check_silkscreen_overlaps'). "
            "This is the same class of gap as FreeCAD's check_solid "
            "reporting clean on a Part::Compound with a bad child — a "
            "check that's correct for what it covers, but narrower than "
            "its name suggests."
        ),
        tags=("audit",),
        addresses=(
            "placement passed but DRC still fails",
            "board looks clean but has violations",
            "pad clearance violation after clean audit",
        ),
    ),
    Note(
        id="workflow-overview",
        added=_MIGRATED,
        priority=Priority.HIGH,
        kind=NoteKind.STRATEGY,
        summary=(
            "Typical flow: schematic -> estimate_board_size -> pcb setup -> "
            "place footprints -> assign nets -> autoroute -> audit+drc."
        ),
        detail=(
            "schematic(operation='create') -> library(operation='search') + "
            "schematic(operation='add_component'/'connect_pins_with_labels') "
            "-> schematic(operation='save'/'validate') -> "
            "estimate_board_size -> "
            "pcb(operation='create'/'set_outline'/'set_design_rules') -> "
            "place footprints (place_footprint or suggest_placement) -> "
            "assign nets (add_net/bulk_assign_pad_nets, or "
            "build_pcb_from_schematic for a schematic-driven board) -> "
            "autoroute(operation='run') -> audit(operation='all') + "
            "drc(operation='run') -> drc(operation='autofix') for any "
            "remaining violations -> panelize_pcb for a manufacturing "
            "panel."
        ),
        tags=(),
        addresses=(
            "where do I start",
            "how do I design a PCB from scratch",
            "workflow order",
        ),
    ),
    Note(
        id="prefer-schematic-driven-pipeline",
        added=_MIGRATED,
        priority=Priority.MEDIUM,
        kind=NoteKind.TACTIC,
        summary=(
            "For a schematic-driven board, prefer build_pcb_from_schematic "
            "over manually replicating placement + net assignment + "
            "routing."
        ),
        tags=("pcb", "schematic"),
        addresses=("build PCB from schematic", "manual net assignment"),
    ),
    Note(
        id="delegate-read-only-to-subagents",
        added=_MIGRATED,
        priority=Priority.MEDIUM,
        kind=NoteKind.TACTIC,
        summary=(
            "Delegate read-only lookups (library search, pad positions, "
            "net lists, DRC/audit runs) to subagents to keep the main "
            "context lean; keep mutating PCB calls serialized in the main "
            "session."
        ),
        tags=(),
        addresses=("context window filling up", "keep conversation lean"),
    ),
    Note(
        id="freerouter-newer-than-validated",
        added=date(2026, 10, 4),
        priority=Priority.MEDIUM,
        kind=NoteKind.TACTIC,
        summary=(
            f"FreeRouter versions other than {_FR_VALIDATED} are not validated here "
            "and FreeRouter 2.4.1 measured about 2x slower — autoroute results carry "
            "a `freerouter` field; if its status is 'newer_than_validated', expect "
            "long runs or use a validated version."
        ),
        detail=(
            f"The integration suite is validated against FreeRouter {_FR_VALIDATED}. "
            "On the full suite FreeRouter 2.4.1 took about 2.1x as long as 2.2.3 and "
            "tripped five test timeouts (issue #140); it routed correctly, only "
            "slowly. FreeRouter 2.6.0 at its defaults is about 1.4x on the suite and "
            "7.5x on the densest board (six fallback strategies plus an optimizer), so "
            "kicad-mcp starts it with --router.autorouter.fallback_strategies=none "
            "and --router.optimizer.improvement_threshold=5 (the first is not in "
            "FreeRouter's docs; the second is). The fallbacks matter on hard boards "
            "(a 4-layer 160-net board went 6 unrouted to 0 with them), so when a "
            "fast pass leaves anything unrouted ONE extra full-search pass runs with "
            "them on; the result carries `escalated` and each pass a `search` of "
            "fast, full or default. The suite then takes about 1.2-1.4x the time of "
            "2.2.3 (645-770 s vs 568 s), and the OUTPUT differs: on 11 boards 2.6.0 "
            "completes routes 2.2.3 leaves 1-9 connections open, with about 3-4% less "
            "copper, but 31-43% more vias on the 2-layer boards. If via count matters "
            "more than completion, 2.2.3 still works (FREEROUTER_JAR) -- but it cannot "
            "reach a pad that sits against a footprint keepout (the ICS-43434 "
            "microphone's ground ring), which 2.6.0 can; there the result is "
            "complete=False with a note saying so. Versions between 2.2.3 "
            "and 2.6.0 are unmeasured. "
            "autoroute(operation='start') returns a `freerouter` field in its submit "
            "response, so you can check it BEFORE the job's minutes are spent; "
            "autoroute(operation='run'), build_pcb_from_schematic and "
            "drc(operation='autofix') carry it in their results. The field is "
            "{version, status, validated_max, warning}; status is 'validated', "
            "'newer_than_validated' or 'unknown' (version banner unreadable — no "
            "warning is raised for unknown). If the newer version is not what the user "
            "intended, point FREEROUTER_JAR at a validated jar. An unvalidated version "
            "is a warning, not an error: nothing is refused."
        ),
        tags=("autoroute",),
        addresses=(
            "autoroute is slow",
            "autoroute timed out",
            "which FreeRouter version",
            "FreeRouter newer than validated",
            "freerouter warning in result",
        ),
    ),
    Note(
        id="firmware-design-narrow-envelope",
        added=_MIGRATED,
        priority=Priority.MEDIUM,
        kind=NoteKind.STRATEGY,
        summary=(
            "design's deterministic firmware import only covers a narrow, "
            "explicit envelope (specific MCUs/toolchains/pin styles) — "
            "outside it, author a design-intent via intent_template rather "
            "than expecting silent best-effort."
        ),
        tags=("design", "firmware"),
        addresses=(
            "firmware import failed",
            "design tool doesn't recognize my board",
            "unsupported MCU",
        ),
        location="docs/FIRMWARE_FRONTEND_SCOPE.md",
    ),
)


def register_usage_guidance_tools(mcp: FastMCP) -> None:
    """Register the `get_usage_guidance` query tool (mcp-agent-notes §8b)."""

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    def get_usage_guidance(
        operation: str = "strategy",
        *,
        topic: str | None = None,
        problem: str | None = None,
    ) -> str:
        """Query onboarding knowledge: known issues, best practices, workflow.

        Call `get_usage_guidance()` (operation="strategy", no topic) once at
        the start of a session — costs nothing, no side effects.

        Operations:
          strategy(topic=None) -> tiered overview of high-level guidance:
              full detail for universal/always-relevant notes, one-liners
              for topic-scoped ones. strategy(topic="routing") -> full
              detail for that one topic, regardless of relevance state.
          tactics(topic=None) -> list of tactical topics available.
              tactics(topic="pcb") -> full detail for that topic.
          find(problem="...") -> notes ranked by relevance to a free-text
              problem description (both strategy and tactic notes).
        """
        if operation == "strategy":
            return strategy(NOTES, topic=topic, active_topics=frozenset())
        if operation == "tactics":
            return tactics(NOTES, topic=topic)
        if operation == "find":
            if not problem:
                return "error: operation='find' requires 'problem'"
            return find(NOTES, problem)
        return f"error: unknown operation {operation!r}; valid: strategy|tactics|find"
