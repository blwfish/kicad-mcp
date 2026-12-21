"""KiCad MCP server — entry point and tool registration."""

import logging
import platform

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from kicad_mcp.utils.path_validation import path_argument_error
from mcp_agent_notes import render_instructions

from kicad_mcp.tools.usage_guidance import (
    CAPABILITY_STATEMENT,
    NOTES,
    QUERY_TOOL_NAME,
    register_usage_guidance_tools,
)

logger = logging.getLogger(__name__)

# Delivered to EVERY MCP client over the protocol (Claude, Gemini, Cursor, …) —
# the one cross-agent channel that needs no file-reading. Built from NOTES
# (kicad_mcp.tools.usage_guidance) via mcp-agent-notes so the same authored
# knowledge backs both this bounded handshake blob and the full-detail/topic/
# search query tool (see design-docs/mcp-agent-notes/SPEC.md). The complete
# operating guide lives in AGENT-INSTRUCTIONS.md; the operation reference in
# TOOLS.md.
SERVER_INSTRUCTIONS = (
    render_instructions(
        NOTES,
        capability_statement=CAPABILITY_STATEMENT,
        query_tool_name=QUERY_TOOL_NAME,
    )
    + "\n\nSee AGENT-INSTRUCTIONS.md for the full workflow, TOOLS.md for the operation reference."
)


class WindowsPathGuard(Middleware):
    async def on_call_tool(self, context, call_next):
        if error := path_argument_error(context.message.arguments):
            raise ToolError(error)
        return await call_next(context)


def create_server() -> FastMCP:
    """Create and configure the KiCad MCP server."""
    mcp = FastMCP("KiCad", instructions=SERVER_INSTRUCTIONS)
    if platform.system() == "Windows":
        mcp.add_middleware(WindowsPathGuard())

    # PCB domain router (phase 4: replaces 27 individual pcb_* tools)
    from kicad_mcp.tools.pcb import register_pcb_tools
    from kicad_mcp.tools.pcb_keepout import register_pcb_keepout_tools
    from kicad_mcp.tools.pcb_autoroute import register_pcb_autoroute_tools
    from kicad_mcp.tools.pcb_panelize import register_pcb_panelize_tools
    from kicad_mcp.tools.pcb_planning import register_pcb_planning_tools
    from kicad_mcp.tools.pcb_pipeline import register_pipeline_tools

    register_pcb_tools(mcp)
    register_pcb_keepout_tools(mcp)
    register_pcb_autoroute_tools(mcp)
    register_pcb_panelize_tools(mcp)
    register_pcb_planning_tools(mcp)
    register_pipeline_tools(mcp)

    # Domain routers (phase 1: library + analyze + export)
    from kicad_mcp.tools.library import register_library_tools
    from kicad_mcp.tools.analyze import register_analyze_tools
    from kicad_mcp.tools.export import register_export_tools

    register_library_tools(mcp)
    register_analyze_tools(mcp)
    register_export_tools(mcp)

    # Domain routers (phase 2: project + drc + autoroute)
    from kicad_mcp.tools.project import register_project_tools
    from kicad_mcp.tools.drc import register_drc_tools

    register_project_tools(mcp)
    register_drc_tools(mcp)

    # Domain routers (phase 3: audit)
    # Note: register_pcb_keepout_tools is imported above and already called.

    # Schematic router (phase 5: replaces 32 individual schematic tools + find_component_connections)
    from kicad_mcp.tools.schematic import register_schematic_router

    register_schematic_router(mcp)

    # Telemetry analyze tool (read-only access to feedback infrastructure)
    from kicad_mcp.tools.telemetry_analyze import register_telemetry_analyze_tools

    register_telemetry_analyze_tools(mcp)

    # LCSC/JLCPCB component intelligence
    from kicad_mcp.tools.lcsc import register_lcsc_tools

    register_lcsc_tools(mcp)

    # Topology-aware schematic placement (per docs/SPEC_Schematic_Placement.md)
    from kicad_mcp.tools.schematic_layout import register_schematic_layout_tools

    register_schematic_layout_tools(mcp)

    # Firmware-spec front end (firmware -> design-intent -> partial schematic)
    from kicad_mcp.tools.design import register_design_tools

    register_design_tools(mcp)

    # Schema-visible usage guidance (fallback for clients that drop `instructions`)
    register_usage_guidance_tools(mcp)

    logger.info("KiCad MCP server initialized with all tool modules")
    return mcp


def main() -> None:
    """Start the KiCad MCP server."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    logger.info("Starting KiCad MCP server...")
    server = create_server()
    server.run()


if __name__ == "__main__":
    main()
