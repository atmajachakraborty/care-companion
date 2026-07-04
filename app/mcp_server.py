# care-companion/app/mcp_server.py
# MCP server (stdio transport) exposing 5 domain-specific tools for
# the CareCompanion elderly care assistant.
#
# Tools:
#   1. log_vitals           — records daily health metrics
#   2. get_vitals_summary   — retrieves recent vitals log
#   3. get_medication_schedule — returns current medication schedule
#   4. schedule_appointment — books a new medical appointment
#   5. get_upcoming_appointments — lists appointments in next N days

import json
import sys
from datetime import datetime, timedelta
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from app.config import config  # noqa: F401 — loads .env & sets GOOGLE_GENAI_USE_VERTEXAI

# ─────────────────────────────────────────────────────────────────────────────
# In-memory stores (replace with a database in production)
# ─────────────────────────────────────────────────────────────────────────────

_vitals_log: list[dict] = []
_medication_schedule: list[dict] = [
    {
        "name": "Lisinopril",
        "dose": "10 mg",
        "frequency": "Once daily",
        "time": "08:00",
        "notes": "Take with water",
    },
    {
        "name": "Metformin",
        "dose": "500 mg",
        "frequency": "Twice daily",
        "time": "08:00 and 20:00",
        "notes": "Take with food",
    },
]
_appointments: list[dict] = [
    {
        "id": "appt-001",
        "doctor": "Dr. Priya Sharma",
        "specialty": "Cardiology",
        "date": (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d"),
        "time": "10:30",
        "location": "City Heart Clinic, Room 204",
        "notes": "Bring recent ECG report",
    },
]

# ─────────────────────────────────────────────────────────────────────────────
# MCP Server Definition
# ─────────────────────────────────────────────────────────────────────────────

server = Server("care-companion-mcp")


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="log_vitals",
            description=(
                "Records a set of daily health vitals for the care recipient. "
                "Accepts blood_pressure, heart_rate, blood_glucose, weight, mood, and notes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "blood_pressure": {
                        "type": "string",
                        "description": "e.g. '120/80 mmHg'",
                    },
                    "heart_rate": {
                        "type": "integer",
                        "description": "Beats per minute",
                    },
                    "blood_glucose": {
                        "type": "number",
                        "description": "mg/dL",
                    },
                    "weight": {
                        "type": "number",
                        "description": "Weight in kg",
                    },
                    "mood": {
                        "type": "string",
                        "enum": ["excellent", "good", "fair", "poor", "very_poor"],
                        "description": "Caregiver-assessed mood",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Any additional observations",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="get_vitals_summary",
            description=(
                "Returns recent vitals log entries. "
                "Specify 'days' to limit how far back to look (default 7)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Number of days to look back (default 7)",
                        "default": 7,
                    }
                },
            },
        ),
        Tool(
            name="get_medication_schedule",
            description="Returns the current medication schedule for the care recipient.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="schedule_appointment",
            description=(
                "Books a new medical appointment for the care recipient. "
                "Requires doctor name, date (YYYY-MM-DD), time (HH:MM), and location."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "doctor": {
                        "type": "string",
                        "description": "Full name of the doctor or specialist",
                    },
                    "specialty": {
                        "type": "string",
                        "description": "Medical specialty (e.g. Cardiology, Neurology)",
                    },
                    "date": {
                        "type": "string",
                        "description": "Appointment date in YYYY-MM-DD format",
                    },
                    "time": {
                        "type": "string",
                        "description": "Appointment time in HH:MM format",
                    },
                    "location": {
                        "type": "string",
                        "description": "Clinic or hospital name and room",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Preparation instructions or special notes",
                    },
                },
                "required": ["doctor", "date", "time", "location"],
            },
        ),
        Tool(
            name="get_upcoming_appointments",
            description=(
                "Lists all upcoming appointments within the next N days. "
                "Default window is 7 days."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Days ahead to check (default 7)",
                        "default": 7,
                    }
                },
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    if name == "log_vitals":
        entry = {
            "timestamp": datetime.utcnow().isoformat(),
            **{k: v for k, v in arguments.items() if v is not None},
        }
        _vitals_log.append(entry)
        return [TextContent(type="text", text=f"✅ Vitals logged at {entry['timestamp']}:\n{json.dumps(entry, indent=2)}")]

    elif name == "get_vitals_summary":
        days = arguments.get("days", 7)
        cutoff = datetime.utcnow() - timedelta(days=days)
        recent = [
            v for v in _vitals_log
            if datetime.fromisoformat(v["timestamp"]) >= cutoff
        ]
        if not recent:
            return [TextContent(type="text", text=f"No vitals recorded in the last {days} days.")]
        return [TextContent(type="text", text=json.dumps(recent, indent=2))]

    elif name == "get_medication_schedule":
        if not _medication_schedule:
            return [TextContent(type="text", text="No medications currently scheduled.")]
        lines = ["📋 Current Medication Schedule:"]
        for med in _medication_schedule:
            lines.append(
                f"  • {med['name']} {med['dose']} — {med['frequency']} at {med['time']}"
                + (f" ({med['notes']})" if med.get("notes") else "")
            )
        return [TextContent(type="text", text="\n".join(lines))]

    elif name == "schedule_appointment":
        appt_id = f"appt-{len(_appointments) + 1:03d}"
        appt = {
            "id": appt_id,
            "doctor": arguments["doctor"],
            "specialty": arguments.get("specialty", "General"),
            "date": arguments["date"],
            "time": arguments["time"],
            "location": arguments["location"],
            "notes": arguments.get("notes", ""),
        }
        _appointments.append(appt)
        return [TextContent(
            type="text",
            text=(
                f"✅ Appointment booked (ID: {appt_id}):\n"
                f"  Doctor: {appt['doctor']} ({appt['specialty']})\n"
                f"  When:   {appt['date']} at {appt['time']}\n"
                f"  Where:  {appt['location']}\n"
                + (f"  Notes:  {appt['notes']}" if appt["notes"] else "")
            ),
        )]

    elif name == "get_upcoming_appointments":
        days = arguments.get("days", 7)
        today = datetime.utcnow().date()
        cutoff = today + timedelta(days=days)
        upcoming = [
            a for a in _appointments
            if today <= datetime.strptime(a["date"], "%Y-%m-%d").date() <= cutoff
        ]
        if not upcoming:
            return [TextContent(type="text", text=f"No appointments in the next {days} days.")]
        lines = [f"📅 Upcoming appointments (next {days} days):"]
        for a in upcoming:
            lines.append(
                f"  • {a['date']} {a['time']} — {a['doctor']} ({a['specialty']}) @ {a['location']}"
                + (f"\n    Notes: {a['notes']}" if a.get("notes") else "")
            )
        return [TextContent(type="text", text="\n".join(lines))]

    else:
        return [TextContent(type="text", text=f"Unknown tool: {name}")]


# ─────────────────────────────────────────────────────────────────────────────
# Entry point (run as stdio MCP server)
# ─────────────────────────────────────────────────────────────────────────────

async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
