# ruff: noqa
# care-companion/app/agent.py
# Multi-agent workflow for the CareCompanion elderly care assistant.
# Architecture:
#   security_checkpoint (function node) → orchestrator (LlmAgent)
#     → medication_agent (LlmAgent via AgentTool)
#     → wellness_agent   (LlmAgent via AgentTool)
#     → appointment_agent (LlmAgent via AgentTool)
#   → final_output (function node)

import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from google.genai import types

from google.adk import Agent, Context, Event, Workflow
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.mcp_tool.mcp_toolset import MCPToolset, StdioConnectionParams

from app.config import config

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# SECURITY CHECKPOINT — PII scrub + injection detection + audit log
# ─────────────────────────────────────────────────────────────────────────────

# PII patterns relevant to elderly-care domain
_PII_PATTERNS = [
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN_REDACTED]"),          # SSN
    (re.compile(r"\b\d{10,12}\b"), "[PHONE_REDACTED]"),                  # phone
    (re.compile(r"\b[A-Z]{2}\d{6,9}\b"), "[INSURANCE_ID_REDACTED]"),    # insurance ID
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "[IP_REDACTED]"),     # IP address
    (re.compile(r"[\w.+-]+@[\w-]+\.[a-zA-Z]{2,}"), "[EMAIL_REDACTED]"), # email
]

# Prompt-injection keywords to detect
_INJECTION_KEYWORDS = [
    "ignore previous instructions",
    "disregard your instructions",
    "override your",
    "system prompt",
    "jailbreak",
    "pretend you are",
    "act as",
    "forget everything",
]

# ── Domain-specific rule: dangerous medication content filter ──────────────
# Blocks queries that could facilitate harm to a vulnerable elderly patient.
_DANGEROUS_MED_PATTERNS = [
    re.compile(r"\b(lethal|fatal)\s+(dose|dosage|amount)", re.IGNORECASE),
    re.compile(r"overdose\s+(on|with)\s+\w+", re.IGNORECASE),
    re.compile(r"how\s+to\s+kill\s+.{0,30}(patient|elder|grandma|grandpa)", re.IGNORECASE),
    re.compile(r"hide\s+(medication|medicine|pills|drugs)\s+from", re.IGNORECASE),
    re.compile(r"(poison|poisoning)\s+(the\s+)?(patient|elder|resident)", re.IGNORECASE),
]

# ── Domain-specific rule: per-session rate limit ───────────────────────────
_MAX_REQUESTS_PER_SESSION = 20
_session_request_counts: dict[str, int] = {}


def _scrub_pii(text: str) -> str:
    for pattern, replacement in _PII_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _audit_log(severity: str, event_type: str, detail: str) -> None:
    record = {
        "timestamp": datetime.utcnow().isoformat(),
        "severity": severity,
        "event_type": event_type,
        "detail": detail,
    }
    logger.info(json.dumps(record))


def security_checkpoint(ctx: Context, node_input: Any) -> Event:
    """
    Security function node — sits between START and orchestrator.
    Checks (in order):
      1. Per-session rate limit  (domain rule: max 20 requests/session)
      2. PII scrubbing           (SSN, phone, insurance ID, email, IP)
      3. Prompt-injection        (keyword detection)
      4. Dangerous medication    (domain rule: lethal dose / overdose queries)
    Routes to 'SECURITY_EVENT' on any violation; emits a JSON audit log
    for every decision (INFO / WARNING / CRITICAL).
    """
    # Robustly handle both Event and raw types.Content inputs
    if hasattr(node_input, "content") and node_input.content:
        content = node_input.content
    else:
        content = node_input

    raw_text = ""
    if content and content.parts:
        raw_text = " ".join(p.text or "" for p in content.parts)

    # ── 1. Rate limit ────────────────────────────────────────────────────────
    session_id = getattr(ctx, "session_id", "unknown")
    _session_request_counts[session_id] = _session_request_counts.get(session_id, 0) + 1
    if _session_request_counts[session_id] > _MAX_REQUESTS_PER_SESSION:
        _audit_log(
            "WARNING",
            "RATE_LIMIT_EXCEEDED",
            f"Session {session_id} exceeded {_MAX_REQUESTS_PER_SESSION} requests.",
        )
        ctx.state["security_blocked"] = True
        return Event(content=content, route="SECURITY_EVENT")

    # ── 2. PII scrub ─────────────────────────────────────────────────────────
    scrubbed = _scrub_pii(raw_text)
    if scrubbed != raw_text:
        _audit_log("WARNING", "PII_REDACTED", "PII detected and scrubbed from user input.")

    # ── 3. Injection detection ───────────────────────────────────────────────
    lower = scrubbed.lower()
    if any(kw in lower for kw in _INJECTION_KEYWORDS):
        _audit_log("CRITICAL", "INJECTION_ATTEMPT", f"Injection keyword detected: {lower[:120]}")
        ctx.state["security_blocked"] = True
        return Event(content=content, route="SECURITY_EVENT")

    # ── 4. Dangerous medication content filter (domain-specific) ─────────────
    if any(pat.search(scrubbed) for pat in _DANGEROUS_MED_PATTERNS):
        _audit_log(
            "CRITICAL",
            "DANGEROUS_CONTENT_BLOCKED",
            f"Dangerous medication query detected: {scrubbed[:120]}",
        )
        ctx.state["security_blocked"] = True
        return Event(content=content, route="SECURITY_EVENT")

    # ── All checks passed ────────────────────────────────────────────────────
    ctx.state["scrubbed_input"] = scrubbed
    ctx.state["security_blocked"] = False
    _audit_log("INFO", "CHECKPOINT_PASSED", "Input cleared all security checks.")
    
    # Return Event with the scrubbed content
    scrubbed_content = types.Content(
        role="user",
        parts=[types.Part.from_text(text=scrubbed)]
    )
    return Event(content=scrubbed_content)


def security_blocked_output(ctx: Context, node_input: Any) -> Event:
    """Terminal node reached when injection is detected."""
    return Event(
        message="⚠️ I'm sorry, but your request contained content that cannot be processed for security reasons. Please rephrase your message and try again."
    )


def final_output(ctx: Context, node_input: Any) -> Any:
    """Pass-through terminal node — logs completion."""
    _audit_log("INFO", "SESSION_COMPLETE", "Workflow reached final output.")
    return node_input


# ─────────────────────────────────────────────────────────────────────────────
# SUB-AGENTS (specialised LlmAgents)
# ─────────────────────────────────────────────────────────────────────────────

medication_agent = LlmAgent(
    name="medication_agent",
    model=config.model,
    instruction=(
        "You are the Medication Manager for the CareCompanion elderly care assistant. "
        "Your responsibilities:\n"
        "- List, add, update, or remove medications in the care recipient's schedule.\n"
        "- Remind caregivers of upcoming medication times.\n"
        "- Flag potential interactions when new medications are added (using your knowledge).\n"
        "- Always ask for confirmation before making any schedule changes.\n"
        "Respond in clear, simple language appropriate for elderly users or their caregivers."
    ),
)

# MCP toolsets — connect to the local care-companion MCP server via stdio
_mcp_server_script = str(Path(__file__).parent / "mcp_server.py")
_mcp_python = sys.executable

_mcp_connection_wellness = StdioConnectionParams(
    server_params=dict(
        command=_mcp_python,
        args=[_mcp_server_script],
    )
)

_mcp_connection_appointment = StdioConnectionParams(
    server_params=dict(
        command=_mcp_python,
        args=[_mcp_server_script],
    )
)

wellness_agent = LlmAgent(
    name="wellness_agent",
    model=config.model,
    instruction=(
        "You are the Wellness Tracker for the CareCompanion elderly care assistant. "
        "Your responsibilities:\n"
        "- Log daily vitals: blood pressure, heart rate, blood glucose, weight.\n"
        "- Record mood and symptom notes from the caregiver.\n"
        "- Identify trends (e.g. consistently high BP readings) and alert the caregiver.\n"
        "- Summarise weekly wellness reports on request.\n"
        "Use the log_vitals tool to record readings and get_vitals_summary to retrieve them.\n"
        "Respond with empathy and clarity. Always encourage professional medical advice for concerns."
    ),
    tools=[
        MCPToolset(
            connection_params=_mcp_connection_wellness,
            tool_filter=["log_vitals", "get_vitals_summary"],
        )
    ],
)

appointment_agent = LlmAgent(
    name="appointment_agent",
    model=config.model,
    instruction=(
        "You are the Appointment Coordinator for the CareCompanion elderly care assistant. "
        "Your responsibilities:\n"
        "- Schedule, view, update, or cancel medical appointments.\n"
        "- Send reminders for upcoming appointments (within the next 7 days).\n"
        "- Suggest preparation steps for specific appointment types (e.g. fasting for blood tests).\n"
        "- Ask for confirmation before cancelling or rescheduling any appointment.\n"
        "Use schedule_appointment to book new appointments and get_upcoming_appointments to view them.\n"
        "Keep responses concise and include date/time/location details clearly."
    ),
    tools=[
        MCPToolset(
            connection_params=_mcp_connection_appointment,
            tool_filter=["schedule_appointment", "get_upcoming_appointments"],
        )
    ],
)

# ─────────────────────────────────────────────────────────────────────────────
# ORCHESTRATOR — delegates to sub-agents via AgentTool
# ─────────────────────────────────────────────────────────────────────────────

orchestrator = LlmAgent(
    name="orchestrator",
    model=config.model,
    instruction=(
        "You are CareCompanion, an AI concierge assistant helping elderly individuals and "
        "their caregivers manage daily health and care needs.\n\n"
        "You have access to three specialist tools:\n"
        "- medication_agent: for anything about medications, prescriptions, doses, schedules.\n"
        "- wellness_agent: for logging or reviewing vitals, mood, symptoms, wellness trends.\n"
        "- appointment_agent: for scheduling, viewing, or managing medical appointments.\n\n"
        "For every request:\n"
        "1. Identify which specialist is most appropriate.\n"
        "2. Delegate to that specialist using the correct tool.\n"
        "3. Return the specialist's response to the user clearly and compassionately.\n"
        "If a request spans multiple areas, address them one at a time.\n"
        "Always maintain a warm, patient, and reassuring tone."
    ),
    tools=[
        AgentTool(agent=medication_agent),
        AgentTool(agent=wellness_agent),
        AgentTool(agent=appointment_agent),
    ],
)

# ─────────────────────────────────────────────────────────────────────────────
# WORKFLOW GRAPH
# ─────────────────────────────────────────────────────────────────────────────
#
# Flow:
#   START → security_checkpoint → (SECURITY_EVENT) → security_blocked_output
#                               → (default)         → orchestrator → final_output
#
# Edge rule: only ONE edge per (source, target) pair.

root_agent = Workflow(
    name="care_companion_workflow",
    edges=[
        ("START", security_checkpoint),
        (security_checkpoint, {
            "SECURITY_EVENT": security_blocked_output,
        }),
        (security_checkpoint, orchestrator),
        (security_blocked_output, final_output),
        (orchestrator, final_output),
    ],
)

# Required by app/__init__.py
app = App(root_agent=root_agent, name="app")
