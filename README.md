# kicad-mcp

This tool enables your AI agent to use [KiCad](https://www.kicad.org/) — the industry-standard open-source electronics design software — to design circuits and lay out printed circuit boards for you.

## What This Does

You describe what you need — "design a board for this ESP32 circuit" or "here's the schematic, lay out the PCB" — and your AI agent does the rest: drawing the schematic, choosing components, placing them on the board, routing traces, checking for errors, and producing manufacturing-ready files. All using the same KiCad that professional engineers use, with <!-- tool-count -->18<!-- /tool-count --> tools covering the full design workflow.

You don't need to know KiCad. You don't need to know what a PCB layout tool does. You just need an AI agent (like [Claude](https://claude.ai/)).

## Getting Started

Tell your AI agent:

> Go to https://github.com/blwfish/kicad-mcp and read the AGENT-INSTALL.md file. Follow the instructions to install and configure the KiCad MCP server on this machine.

Your agent will handle the rest — installing prerequisites, cloning the repo, downloading the autorouter, and registering itself. Once setup is complete, you can ask your agent to design PCBs.

**For best results:** Use Claude Opus (not Haiku or Sonnet) with the ability to spawn subagents. For autorouting, use [FreeRouter v2.6.0](https://github.com/freerouting/freerouting/releases/tag/v2.6.0) — it is 10–30× faster than v2.1.0 and deterministic, and one of the two versions this project is validated against (kicad-mcp adds two speed flags for it itself; it completes more boards than v2.2.3, uses more vias, and is the only one that can route a pad against a footprint keepout, such as the ICS-43434 microphone's ground ring. v2.2.3 is the other validated version, a supported fallback. v2.3–v2.5, e.g. v2.4.1 at about 2× slower on our suite, are not); see [AGENT-INSTALL.md](AGENT-INSTALL.md) for details. The combination of a capable model and parallel exploration (component research, placement suggestions) dramatically improves PCB design workflows. [Claude Code](https://claude.ai/code) provides automatic prompt caching that speeds up iterative design tasks.

**Our FreeRouter defaults come from a small sample.** The choice of v2.6.0 as the default, and the two speed flags kicad-mcp adds for it, rest on measurements of nine small firmware-generated 2-layer ESP32 boards (the largest had about 110 unrouted nets at the start) and two 4-layer boards (the larger with 160 nets), on one machine, with KiCad 10. They may be wrong for denser boards, more layers, or if you weigh speed, via count and completion differently. If you have data suggesting other defaults or options, we would like to hear it, especially if it contradicts ours: please [open an issue](https://github.com/blwfish/kicad-mcp/issues) or send a PR, with board size (layers, net count, rough dimensions), FreeRouter version, the flags you used, wall time, via count, total trace length and unrouted count, for each setting you compared.

**Client compatibility:** kicad-mcp exposes <!-- tool-count -->18<!-- /tool-count --> tools, well within every known MCP client limit. Claude Code, Cursor, and Gemini are all supported. Claude Code is recommended for its automatic prompt caching and subagent support. Smoke-tested against three local, non-Claude models via LM Studio (`qwen2.5-coder-14b`, `qwen3-32b`, `gemma-4-e4b`) — the critical safety rules (autoroute over hand-routing, library search over guessing names) held across every model size tested; see [AGENT-INSTALL.md](AGENT-INSTALL.md#client-compatibility) for details.

## What You Can Ask Your Agent To Do

- **Design a PCB from a description** — "I need a board with an ATmega328, three LEDs, and a USB-C connector"
- **Lay out a PCB from a schematic** — "Here's my schematic, create the board layout and route it"
- **Modify an existing board** — "Move the voltage regulator closer to the connector and re-route"
- **Check a design** — "Run DRC on my board and fix any issues"
- **Prepare for manufacturing** — "Panelize this board 2x5 with V-scores and generate the files"

The agent knows the full workflow — schematic → board sizing → component placement → routing → copper zones → verification — and will walk through it step by step.

See [docs/examples/](docs/examples/) for real boards designed this way — prompt, schematic, and routed PCB.

## Background

I built this because I need it. I'm not an electrical engineer — I build things for my model railroad that need custom PCBs, and I can't design circuits without this tool and Claude. This is how I actually get boards made: I describe what I need, Claude drives KiCad through this server, and I send the Gerbers to fab. It's not a demo or a hackathon project.

That means reliability matters. The test suite (2,000+ tests) exists because I depend on this working correctly when I sit down to design a board. Bugs in PCB layout tools turn into real problems — wrong footprints, shorted traces, boards that don't work when they arrive from the manufacturer.

I use Claude Code on a Mac. Other platforms *should* work — the code handles macOS, Windows, and Linux — but are untested. PRs for other agents and platforms will be considered.

If you hit a bug, [open an issue](https://github.com/blwfish/kicad-mcp/issues/new) — I'd rather know than not. Agents fail silently; you'll see "Claude is broken" rather than the real cause. (GitHub Discussions are intentionally off — issues are the single channel. See [CONTRIBUTING.md](CONTRIBUTING.md) for what makes a useful report.)

### What's Under the Hood

The server provides <!-- tool-count -->18<!-- /tool-count --> tools — 12 domain routers and 6 standalones:

- **`schematic`** — create and edit circuit schematics, place components, wire connections, labels, sheets
- **`pcb`** — board layout, footprint placement, nets, routing, copper zones, silkscreen management
- **`audit`** — placement verification, clearance checks, auto-fix, keepout zones, pre-route checks
- **`drc`** — KiCad DRC engine: run, autofix, history
- **`autoroute`** — FreeRouter integration: sync run, async start/poll/cancel, job list
- **`library`** — symbol and footprint library search and index rebuild
- **`project`** — project file management: list, open, structure, validate
- **`analyze`** — read-only analysis: connections, circuit patterns, BOM, netlist
- **`export`** — manufacturing output: Gerbers, BOM CSV, PCB thumbnail
- **`lcsc`** — LCSC/JLCPCB component search, footprint resolution, and part selection
- **`schematic_layout`** — topology-aware schematic placement
- **`design`** — firmware-driven design: import firmware, expand templates, generate schematics, suggest device cards. Supported MCUs, toolchains, firmware languages, and chips are a **narrow, explicit set** — see [what it can and cannot handle](docs/FIRMWARE_FRONTEND_SCOPE.md)
- **`build_pcb_from_schematic`** *(standalone)* — top-level schematic → board pipeline
- **`panelize_pcb`** *(standalone)* — manufacturing panelization
- **`estimate_board_size`** *(standalone)* — pre-PCB board size estimation
- **`suggest_placement`** *(standalone)* — connectivity-based component placement suggestions
- **`analyze_placement_telemetry`** *(standalone)* — placement quality scoring and telemetry analysis
- **`get_usage_guidance`** *(standalone)* — known issues and best practices; call once at the start of a session

The server uses [FastMCP](https://github.com/jlowin/fastmcp) and delegates PCB operations to KiCad's bundled Python via subprocess. Schematic operations use [kicad-sch-api](https://pypi.org/project/kicad-sch-api/).

### For Developers

```bash
# 2,000+ tests, no KiCad installation required — runs in ~30 seconds
pytest

# Lint
ruff check src/ tests/
```

Tests cover all <!-- tool-count -->18<!-- /tool-count --> tools across every module — schematic, PCB board setup, footprints, nets, routing, zones, silkscreen, planning, DRC, BOM, autorouting, netlist/patterns — plus utilities like the pcbnew subprocess bridge, component value parsing, and project file handling. Everything is unit-testable without a KiCad installation because PCB operations go through a single subprocess bridge (`run_pcbnew_script`) that's easy to mock.

See [AGENT-INSTALL.md](AGENT-INSTALL.md) for full technical details, architecture, contributing guidelines, and how to add new tools.

## Security

This MCP server runs KiCad operations on your behalf, including reading and writing PCB, schematic, and export files anywhere on your filesystem. You should be aware of the implications:

- **Unrestricted file access**: Tools accept arbitrary filesystem paths for PCBs, schematics, Gerber exports, and BOMs. The server can read and write any file your user account can access.
- **Subprocess execution**: PCB operations run KiCad's Python interpreter as subprocesses. Parameters are passed via JSON temp files to avoid injection, but the underlying mechanism executes code.
- **Local-only transport**: The server uses stdio transport (stdin/stdout). It does not bind any network socket and is not exposed to the network.
- **No secrets**: The server stores no credentials and makes no network connections beyond the local filesystem and KiCad CLI.

**This tool is intended for local development use on a single-user machine.** Do not expose it to untrusted networks or users.

## License

MIT
