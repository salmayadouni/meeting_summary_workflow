"""
Project-wide configuration: file locations, service URLs, OAuth scopes and API keys.

Data files live at the project root (they are git-ignored). Paths are absolute,
so the app, the CLI and the MCP servers find them whatever the working directory.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Variables already set in the shell take precedence over .env.
load_dotenv(PROJECT_ROOT / ".env")

# ── Local data files ─────────────────────────────────────────
MEMORY_FILE      = str(PROJECT_ROOT / "company_memory.json")       # persistent memory (both architectures)
CONTACTS_FILE    = str(PROJECT_ROOT / "contacts.json")             # {"Name": "email@domain"}
CREDENTIALS_FILE = str(PROJECT_ROOT / "credentials.json")          # Google OAuth client secret
TOKEN_FILE       = str(PROJECT_ROOT / "token.json")                # cached Google OAuth token
CONVERSATIONS_DIR = str(PROJECT_ROOT / "conversations")          # agent chats: messages, runs, action records

FRONTEND_DIR     = PROJECT_ROOT / "frontend"
AGENT_UI_DIR     = FRONTEND_DIR / "agent"      # served by src/api/app.py
WORKFLOW_UI_DIR  = FRONTEND_DIR / "workflow"   # served by src/api/workflow_app.py

# ── MCP servers ──────────────────────────────────────────────
# The MCP servers act with the user's Google credentials and have no
# authentication of their own, so they listen on the loopback interface only:
# reachable from this machine, not from the network. This suits a local,
# single-user app; it is NOT a substitute for authentication if the servers
# were ever deployed on a shared host or across machines (see README).
MCP_HOST          = "127.0.0.1"   # explicit IPv4 loopback: "localhost" may resolve to ::1 first
MCP_PATH          = "/mcp"
CALENDAR_MCP_PORT = 8082
GMAIL_MCP_PORT    = 8083
CALENDAR_MCP_URL  = f"http://{MCP_HOST}:{CALENDAR_MCP_PORT}{MCP_PATH}"
GMAIL_MCP_URL     = f"http://{MCP_HOST}:{GMAIL_MCP_PORT}{MCP_PATH}"

# ── Google OAuth scopes ──────────────────────────────────────
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.send",
]

# ── API keys ─────────────────────────────────────────────────
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")


def _positive_int(name: str, default: int) -> int:
    """Read a positive integer from the environment; fail fast at start-up on a bad value."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}") from None
    if value < 1:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}")
    return value


# ── Time ─────────────────────────────────────────────────────
# IANA timezone used for "today" in prompts, calendar events and .ics invites.
APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Europe/Zurich")


# ── Agent limits ─────────────────────────────────────────────
# One iteration = one LLM call (+ the tool calls it requests). A normal run needs
# roughly one per email, plus calendar and summary steps; the cap only stops a
# model that keeps calling tools without ever finishing.
AGENT_MAX_ITERATIONS = _positive_int("AGENT_MAX_ITERATIONS", 20)
