# Meeting Notes Workflow

Turns raw, messy meeting notes into follow-up actions: personalised summary emails for
every attendee and absent person, Google Calendar updates (next meeting with a Meet
link, cancelled events removed) and a short summary ready to post in a team chat.
**No email is sent without a human approving it.**

It is a personal project exploring two ways of orchestrating an LLM application:
a **fixed, event-driven pipeline** and a **dynamic tool-calling agent**. Both share the same
services, memory and MCP integrations.

---

## Features

- **Information extraction** from unstructured notes: attendees, absent people, decisions, action items, events, next meeting.
- **Personalised emails**: each person gets their own tasks; absent people get a "here's what you missed" version.
- **Human in the loop**: every email is previewed. You can **Send**, **Revise** (give feedback and the LLM rewrites it) or **Cancel**.
- **Google Calendar**: creates events and invites people. A Google Meet link is generated when the location is online ("Zoom", "Meet", "online"). Cancelled events are deleted by exact title.
- **Calendar invite attachment** (agent): emails carry an `.ics` file for the next meeting.
- **Persistent memory** (`company_memory.json`): avoids creating the same event twice and emailing the same person twice about the same meeting.
- **Real-time web UI** (agent): progress, tool calls and email previews streamed with Server-Sent Events.
- **MCP integration**: Gmail and Google Calendar are reached through two small MCP servers rather than called directly.

---

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        UI["Web UI<br/>frontend/index.html"]
        CLI["Terminal<br/>main.py"]
    end

    subgraph Backend["src/"]
        API["FastAPI + SSE<br/>api/app.py"]
        AGENT["Dynamic agent<br/>agent/meeting_agent.py"]
        WF["Fixed pipeline<br/>workflow/pipeline.py"]
        SVC["Shared services<br/>memory · deduplication · contacts<br/>ics · email · calendar"]
        SES["UI sessions &amp;<br/>email confirmation<br/>session.py"]
        MCPC["MCP client<br/>integrations/mcp_client.py"]
    end

    subgraph MCP["mcp_servers/"]
        CAL["Calendar server :8082"]
        GM["Gmail server :8083"]
    end

    OPENAI[(OpenAI API)]
    GOOGLE[(Google Calendar<br/>&amp; Gmail APIs)]
    FILES[("JSON files<br/>memory · contacts")]

    UI -- "POST /run (SSE)<br/>POST /confirm" --> API --> AGENT
    CLI --> WF
    AGENT --> SVC
    WF --> SVC
    AGENT --> SES
    WF --> SES
    SES -. "SSE events" .-> API
    AGENT --> OPENAI
    WF --> OPENAI
    SVC --> FILES
    SVC --> MCPC
    MCPC -- "MCP over streamable HTTP" --> CAL
    MCPC -- "MCP over streamable HTTP" --> GM
    CAL --> GOOGLE
    GM --> GOOGLE
```

### 1. Fixed workflow (CLI): `main.py` → `src/workflow/`

A Graphite (`grafi`) `EventDrivenWorkflow`. Six nodes run in a fixed order; each one subscribes to a topic and publishes to the next.

```mermaid
flowchart TD
    IN([meeting notes]) --> E["ExtractorNode<br/>GPT-4o → structured JSON"]
    E -- extracted_topic --> M["MemoryNode<br/>store decisions/tasks, skip known events"]
    M -- memory_topic --> C["CalendarNode<br/>create events + next meeting, delete cancelled"]
    C -- calendar_topic --> EC["EmailComposerNode<br/>GPT-4o, one email per person"]
    EC -- composed_topic --> ES["EmailSenderNode<br/>terminal review Y / N / C, send"]
    ES -- email_topic --> F["FormatterNode<br/>GPT-4o → chat-ready summary"]
    F --> OUT([summary printed])
```

`CalendarNode` also writes `temp_pipeline_data.json`, which `EmailSenderNode` reads to get the extracted data (title, date) that is no longer in its input message.

### 2. Dynamic agent (web app): `src/api/` → `src/agent/`

GPT-4o gets the raw notes, a system prompt and six tools, and decides which tools to call and in which order. `MeetingAgent` runs the loop and dispatches each call to a handler. The handlers delegate to `src/services`.

| Tool | What it does |
|---|---|
| `check_email_sent` | Fuzzy duplicate check against emails already recorded in memory |
| `send_email_with_confirmation` | Preview in the browser → Send / Revise / Cancel → Gmail (with `.ics` invite) |
| `record_email_sent` | Store a fingerprint of the meeting for that person |
| `create_calendar_event` / `delete_calendar_event` | Google Calendar through MCP |
| `format_summary` | Final summary shown in the UI |

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as FastAPI (/run, /confirm)
    participant G as MeetingAgent
    participant L as OpenAI GPT-4o
    participant M as Gmail MCP server

    B->>A: POST /run {meeting_notes}
    A-->>B: SSE session_id
    A->>G: run(notes) in a background task
    loop until the LLM stops
        G->>L: messages + tool schemas
        L-->>G: tool calls
        G-->>B: SSE tool_call
        alt send_email_with_confirmation
            G-->>B: SSE confirm_email (preview)
            B->>A: POST /confirm {answer: Y | N + feedback | C}
            A->>G: resolve the pending Future
            opt N (revise)
                G->>L: rewrite with feedback (gpt-4o-mini)
            end
            G->>M: send_email (+ .ics)
        end
        G-->>B: SSE tool_result
    end
    G-->>B: SSE result, done
```

### Fixed workflow vs dynamic agent

| | Fixed workflow | Dynamic agent |
|---|---|---|
| Entry point | `python main.py [notes.txt]` | `uvicorn src.api.app:app` + browser |
| Control flow | Hard-coded node order | Decided by the LLM at run time |
| Framework | Graphite event-driven workflow | Plain OpenAI function-calling loop |
| Email review | Terminal | Browser modal over SSE |
| Email text | Composed by a dedicated LLM node | Written by the agent, revised on request |
| Duplicate emails | Exact match on name + meeting title + date | Fuzzy fingerprint similarity (≥ 0.75) |
| Calendar invite in email | No (Meet link in the body) | Yes (`.ics` attachment) |
| Strengths | Predictable, easy to test and reason about | Adapts to the notes (only calls the tools they require) |
| Weaknesses | Every step always runs | Behaviour depends on the model following the prompt |

---

## Project structure

```text
meeting_summary_workflow/
├── main.py                      # CLI entry point → fixed workflow
├── src/
│   ├── config.py                # file paths, MCP URLs/ports, OAuth scopes, API key (.env)
│   ├── session.py               # UI session registry + Send/Revise/Cancel confirmation (browser or terminal)
│   ├── api/
│   │   └── app.py               # FastAPI: serves the UI, /run (SSE), /confirm, /health
│   ├── agent/                   # dynamic architecture
│   │   ├── meeting_agent.py     # MeetingAgent: LLM loop + tool dispatch
│   │   ├── prompts.py           # system prompt, email-revision prompt
│   │   └── tool_schemas.py      # OpenAI function-calling schemas
│   ├── workflow/                # fixed architecture
│   │   ├── pipeline.py          # Graphite topics, nodes and workflow
│   │   ├── prompts.py           # extractor and formatter prompts
│   │   └── tools/               # one Graphite tool per non-LLM node
│   │       ├── memory_tool.py
│   │       ├── calendar_tool.py
│   │       ├── email_composer_tool.py
│   │       └── email_sender_tool.py
│   ├── services/                # framework-independent logic shared by both architectures
│   │   ├── memory.py            # load/save company_memory.json
│   │   ├── deduplication.py     # normalisation, fingerprints, similarity
│   │   ├── contacts.py          # contacts.json lookup
│   │   ├── ics.py               # .ics invite generation
│   │   ├── email_service.py     # send via Gmail MCP server
│   │   └── calendar_service.py  # create/delete via Calendar MCP server
│   └── integrations/
│       ├── google_auth.py       # OAuth token load/refresh/consent
│       └── mcp_client.py        # call one tool on an MCP server
├── mcp_servers/
│   ├── calendar_server.py       # FastMCP server → Google Calendar API (port 8082)
│   └── gmail_server.py          # FastMCP server → Gmail API (port 8083)
├── frontend/index.html          # single-page UI (vanilla JS, SSE)
├── tests/                       # offline unittest suite
├── pyproject.toml / uv.lock
└── .env.example
```

**Dependency direction:** `api` → `agent` / `workflow` → `services` → `integrations`. Nothing in `services` depends on a framework (FastAPI, Graphite), so both architectures reuse it.

---

## Tech stack

Python 3.11 · [uv](https://docs.astral.sh/uv/) · OpenAI API (GPT-4o, GPT-4o-mini) · Graphite (`grafi`) event-driven workflows · FastAPI + Uvicorn, Server-Sent Events · Model Context Protocol (`mcp`, FastMCP, streamable HTTP) · Google Calendar & Gmail APIs (OAuth 2.0) · vanilla HTML/JS frontend · `unittest` + `unittest.mock`.

---

## How the MCP servers talk to Google

1. `src/integrations/mcp_client.call_mcp(url, tool, args)` opens a **streamable-HTTP MCP session**, calls one tool, parses the JSON result and closes the session. It raises `RuntimeError` if the tool reports an error.
2. `mcp_servers/calendar_server.py` exposes `create_calendar_event(title, date, time, location, attendees)` and `delete_calendar_event(title)`. Attendee names are resolved to emails with `contacts.json`. Events are one hour long, in `Europe/Zurich`, and invitations are sent to the attendees.
3. `mcp_servers/gmail_server.py` exposes `send_email(to_address, subject, body, ics_content="")`. It builds a MIME message, attaches the `.ics` if one is given, and sends it from the authenticated account.
4. Both servers call `get_google_credentials()`. It reuses `token.json`, refreshes it if it has expired, and otherwise opens the browser OAuth consent flow using `credentials.json`.

The servers own the Google credentials. The rest of the application only knows the MCP tool names and their arguments.

---

## Setup

**Prerequisites:** Python 3.11, [uv](https://docs.astral.sh/uv/), an OpenAI API key, and a Google Cloud project with the **Gmail API** and **Google Calendar API** enabled.

```bash
uv sync                               # create .venv from uv.lock
cp .env.example .env                  # then set OPENAI_API_KEY
```

Local files at the project root (all git-ignored):

| File | Content |
|---|---|
| `credentials.json` | OAuth client ID of type *Desktop app*, downloaded from Google Cloud Console |
| `contacts.json` | `{"Alice": "alice@example.com", "Bob": "bob@example.com"}`. Names must match how people are written in the notes |
| `token.json` | Created automatically after the first OAuth consent |
| `company_memory.json` | Created automatically |

## Running

Start both MCP servers (in two terminals). The first run opens a browser window for Google consent.

```bash
uv run python mcp_servers/calendar_server.py
uv run python mcp_servers/gmail_server.py
```

**Web app (dynamic agent):**

```bash
uv run uvicorn src.api.app:app --reload
# open http://localhost:8000
```

**CLI (fixed workflow):**

```bash
uv run python main.py notes.txt       # or with no argument, paste notes and press Enter twice
```

## Tests

```bash
uv run python -m unittest discover -s tests -t . -v
```

The suite runs **fully offline**. OpenAI clients and the MCP client are replaced by mocks, data files are redirected to a temporary directory, and a dummy API key is forced. The tests cannot send emails, touch a calendar or modify your memory file. They cover:

- text normalisation, meeting fingerprints and similarity
- `.ics` generation
- the agent's tool dispatch, duplicate detection, memory persistence, the full Send / Revise / Cancel flow and the LLM loop
- API validation, `/confirm`, SSE streaming and serving the frontend
- the workflow tools (memory deduplication, calendar node, composer helpers, sender review)

The LLM prompts themselves and the real Google and MCP calls are **not** tested automatically.

---

## Example input

```text
Meeting: Atlas Release Planning — March 3, 2026
Attendees: Robin (product), Casey (engineering), Jordan (design)
Absent: Morgan (data)

We decided to ship the new onboarding flow in two phases, because the API changes will not be ready before the release.
Morgan was absent but will finish the usage dashboard by March 6.
Jordan will deliver the final mock-ups by March 5.
Casey will fix the login timeout bug by March 4.
Robin needs to review the release notes and send feedback by March 6.

We also decided to cancel Friday's demo, since the staging environment is being migrated.

Next meeting: March 10 at 10:00 on Zoom.
```

---

## Limitations

This is a prototype for a single user running locally, not a production service.

- **Local JSON files** for memory and contacts. Writes are read-modify-write without locking, and the workflow's hand-off file `temp_pipeline_data.json` is global, so concurrent runs can interfere with each other.
- **People are identified by name only.** Two people with the same name are treated as one, and a name must match `contacts.json` exactly.
- **Hard-coded context:** the extractor prompt says "Current year: 2026", the calendar timezone is `Europe/Zurich`, events last one hour, and the team name "Binome" appears in prompts and email signatures.
- **In-memory sessions:** UI sessions live in a process-local dict, so only a single Uvicorn worker is supported.
- **No authentication** on the web API.
- The workflow's `MemoryTool` appends decisions and action items on every run, even for the same notes.

### Known issues (found during the refactoring, intentionally *not* fixed there)

1. **The CLI workflow crashes before sending the first email.** `EmailSenderTool.process_email` passes `current_data=` to `MemoryTool.email_already_sent` / `record_sent_email`, which don't accept it, so it raises a `TypeError`. This is reproduced by `test_known_bug_process_email_passes_unsupported_argument` (an expected failure).
2. **The agent's duplicate detection compares different fingerprints.** The `check_email_sent` schema only exposes name, title and date, but `record_email_sent` can store attendees, decisions and tasks. A check against such a record of the *same* meeting scores about 0.25 (below 0.75), so the duplicate is missed. Meanwhile, *different* meetings with similar titles ("Binome team meeting" vs "Binome team sync") score 0.74. The meeting date is not used.
3. **The `.ics` fallback can pick the wrong event.** If the LLM omits the next-meeting fields, the invite uses the *last* event cached in memory, which may come from a previous meeting. Its time and location are ignored, so it falls back to 09:00 and TBD.
4. **SSE timeout during email review.** If no event arrives for 120 s (for example, the user takes longer to review an email), the stream ends with "Agent timed out." and the agent task is left waiting on a confirmation that can no longer arrive. This was found by reading the code, not tested.
5. The Calendar MCP server calls `time.sleep(1)` inside an `async` tool, which blocks its event loop. It also uses the deprecated `datetime.utcnow()`.

### Possible improvements

- Fix the known issues above, each with a regression test.
- Identify people by email or ID instead of name. Use the meeting date and a consistent fingerprint for deduplication.
- Replace the JSON files with SQLite and pass the workflow's data between nodes instead of through a temp file.
- Add a confirmation timeout and cancellation for abandoned sessions.
- Evaluate prompt quality with a small labelled set of meeting notes.
