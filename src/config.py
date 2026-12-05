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
TEMP_FILE        = str(PROJECT_ROOT / "temp_pipeline_data.json")   # hand-off between workflow nodes
CREDENTIALS_FILE = str(PROJECT_ROOT / "credentials.json")          # Google OAuth client secret
TOKEN_FILE       = str(PROJECT_ROOT / "token.json")                # cached Google OAuth token

FRONTEND_DIR     = PROJECT_ROOT / "frontend"
AGENT_UI_DIR     = FRONTEND_DIR / "agent"      # served by src/api/app.py
WORKFLOW_UI_DIR  = FRONTEND_DIR / "workflow"   # served by src/api/workflow_app.py

# ── MCP servers ──────────────────────────────────────────────
CALENDAR_MCP_PORT = 8082
GMAIL_MCP_PORT    = 8083
CALENDAR_MCP_URL  = f"http://localhost:{CALENDAR_MCP_PORT}/mcp"
GMAIL_MCP_URL     = f"http://localhost:{GMAIL_MCP_PORT}/mcp"

# ── Google OAuth scopes ──────────────────────────────────────
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.send",
]

# ── API keys ─────────────────────────────────────────────────
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
