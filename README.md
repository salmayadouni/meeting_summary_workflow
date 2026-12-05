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
- **Calendar invite attachment** (agent): emails carry an `.ics` file for the next meeting, built from the meeting the LLM passes or, failing that, the event created earlier in the same run.
- **Persistent memory** (`company_memory.json`): avoids creating the same event twice and emailing the same person twice about the same meeting.
- **Real-time web UI** (agent): progress, tool calls and email previews streamed with Server-Sent Events.
- **Conversations with memory** (agent): ask follow-up questions ("Why wasn't Bob emailed?") or request follow-up actions ("Send the summary to Casey too") in the same chat. Answers come from the notes, the summary and the application's own records of what was executed.
- **MCP integration**: Gmail and Google Calendar are reached through two small MCP servers rather than called directly.

---

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        UI["Agent web UI :8000<br/>frontend/agent/"]
        PUI["Pipeline web UI :8001<br/>frontend/workflow/"]
        CLI["Terminal<br/>main.py"]
    end

    subgraph Backend["src/"]
        API["Agent server<br/>api/app.py"]
        WAPI["Workflow server<br/>api/workflow_app.py"]
        CONV["Conversations<br/>conversation/<br/>store · intent · runner · records"]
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
    CFILES[("conversations/*.json<br/>messages · runs · actions")]

    UI -- "POST /conversations/{id}/messages (SSE)<br/>POST /confirm" --> API --> CONV --> AGENT
    CONV --> CFILES
    CONV --> OPENAI
    PUI -- "POST /run (SSE)<br/>POST /confirm" --> WAPI --> WF
    CLI --> WF
    AGENT --> SVC
    WF --> SVC
    AGENT --> SES
    WF --> SES
    SES -. "SSE events" .-> API
    SES -. "SSE events" .-> WAPI
    AGENT --> OPENAI
    WF --> OPENAI
    SVC --> FILES
    SVC --> MCPC
    MCPC -- "MCP over streamable HTTP" --> CAL
    MCPC -- "MCP over streamable HTTP" --> GM
    CAL --> GOOGLE
    GM --> GOOGLE
```

There are **two web interfaces**, one per architecture, each served by its own FastAPI server.
Both servers expose `/run` and `/confirm/{id}`, so they run on different ports. The agent UI uses the
conversation endpoints (see [Conversations](#conversations-agent-ui)).

| Interface | File | Server | Port | Architecture |
|---|---|---|---|---|
| Agent UI: multi-turn chat (New chat, history sidebar), live "thinking" notes, tool-call cards, answers | `frontend/agent/index.html` | `src/api/app.py` | 8000 | dynamic agent |
| Pipeline UI: input panel, six-node pipeline panel, summary output | `frontend/workflow/index.html` | `src/api/workflow_app.py` | 8001 | fixed workflow |

Both show the same Send / Revise / Cancel email preview and share `/health` and `/confirm` (`src/api/common.py`).

### 1. Fixed workflow (CLI or pipeline web UI): `main.py` / `src/api/workflow_app.py` → `src/workflow/`

A Graphite (`grafi`) `EventDrivenWorkflow`, built fresh for each run. Six nodes run in a fixed order; each one subscribes to a topic and publishes to the next.

```mermaid
flowchart TD
    IN([meeting notes]) --> E["ExtractorNode<br/>GPT-4o → structured JSON"]
    E -- extracted_topic --> M["MemoryNode<br/>store decisions/tasks, skip known events"]
    M -- memory_topic --> C["CalendarNode<br/>create events + next meeting, delete cancelled"]
    C -- calendar_topic --> EC["EmailComposerNode<br/>GPT-4o, one email per person"]
    EC -- composed_topic --> ES["EmailSenderNode<br/>review Y / N / C (terminal or browser), send"]
    ES -- email_topic --> F["FormatterNode<br/>GPT-4o → chat-ready summary"]
    F --> OUT([summary: terminal or web UI])
```

**One workflow per run.** `build_workflow()` creates new topics, nodes and tools for every run
(`invoke_pipeline(notes)`), about a millisecond of work. The pipeline used to be a set of module-level
objects, which caused two bugs. Graphite's topic queues create an `asyncio.Condition` once, and it binds to
the first event loop that waits on it, so a run from a second event loop in the same process hung forever.
And `invoke()` resets every topic of the workflow it runs, so when two runs overlapped on one server
(two browser tabs), the second run wiped the first run's in-flight events and the first one ended
without a summary. Both are covered by regression tests.

**All run data travels in the messages.** `CalendarNode` publishes `{extracted_data, calendar_result, next_meeting_link}`; `EmailComposerNode` publishes its emails *plus* that same context; `EmailSenderNode` reads the meeting title and date from its own input. Two runs therefore never share intermediate data. (They used to go through a global `temp_pipeline_data.json`, which the last `CalendarNode` to run overwrote, so a concurrent run could record or summarise the wrong meeting. That file is no longer read or written; an old copy at the project root can be deleted.)

In the web version, the run's `conversation_id` is the UI session id, so `EmailSenderNode` sends its previews to that browser tab instead of the terminal. Unlike the agent server, there is no per-event timeout: the user can take as long as needed to review an email. Closing the tab cancels the run.

### 2. Dynamic agent (web app): `src/api/` → `src/agent/`

GPT-4o gets the raw notes, a system prompt and six tools (three that change something, two read-only, one internal), and decides which tools to call and in which order. `MeetingAgent` runs the loop and dispatches each call to a handler. The handlers delegate to `src/services`.

| Tool | What it does |
|---|---|
| `send_email_with_confirmation` | Duplicate check → preview in the browser → Send / Revise / Cancel → Gmail (with `.ics` invite) → record the outcome |
| `create_calendar_event` / `delete_calendar_event` | Google Calendar through MCP |
| `list_contacts` / `lookup_contact` | **Read-only**: names in `contacts.json` (no addresses) / how one name resolves (found, ambiguous with candidates, not found). No MCP call, nothing written |
| `format_summary` | The meeting summary (Markdown), shown once in the UI with the outcome section appended |

Each tool is classified in `agent/tool_schemas.py` (`TOOL_EFFECTS`: `read`, `write`, `internal`), and
the permission rules use these sets (`READ_ONLY_TOOLS`, `WRITE_TOOLS`), so a future read tool (meeting
history, email history, calendar lookup) only needs a schema, an argument model, a handler and the
`read` label to become available to questions, never to gain write access.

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
            G->>G: email_ledger.claim(): duplicate? → skipped (no preview)
            G-->>B: SSE confirm_email (preview)
            B->>A: POST /confirm {answer: Y | N + feedback | C}
            A->>G: resolve the pending Future
            opt N (revise)
                G->>L: rewrite with feedback (gpt-4o-mini)
            end
            G->>M: send_email (+ .ics)
            M-->>G: status sent → record "sent" (only now)
        end
        G-->>B: SSE tool_result
    end
    G-->>B: SSE result, done
```

**Duplicate detection.** A meeting's fingerprint is `(ISO date, normalised title)`, for example
`("2026-05-04", "binome team meeting")`. It is computed the same way when checking and when
recording, directly from the `meeting_title` and `meeting_date` stored for each email. Dates written as
`2026-05-04`, `May 4, 2026` or `May 4th 2026` are equivalent. An email counts as already sent when
the person matches, the dates match (if both are known) and the titles are at least 75 % similar
(`difflib`), which tolerates the LLM wording the title slightly differently. Attendees, decisions and
tasks are deliberately not part of the fingerprint because they are phrased differently on every run.

**Deduplication is enforced in code, not by the prompt.** The LLM decides *whom* to email and *what* to
write; it no longer has `check_email_sent` / `record_email_sent` tools that it could forget, reorder or
call with different arguments. `send_email_with_confirmation` runs a fixed sequence
(`src/services/email_ledger.py`):

1. **Claim**: check memory and the emails currently in progress. A duplicate returns `skipped`
   immediately, with a reason, and the user is not asked anything. Otherwise the email is reserved
   *in the same synchronous step* (no `await` in between), so two concurrent runs cannot both pass.
2. **Review**: Send / Revise / Cancel, unchanged. Cancelling records nothing; a later run asks again.
3. **Send and record**: the outcome decides what is written to `sent_emails`:

| Gmail MCP outcome | Returned to the LLM | Recorded | A later run… |
|---|---|---|---|
| `{"status": "sent"}` | `sent` | `status: "sent"`, kind, recipient, subject, Gmail message id, timestamp, `email_id` | skips (`already_sent`), unless the user explicitly asks for another email (see below) |
| Tool error reported by the server | `failed` | nothing: Gmail answered, the email was not sent | may retry |
| Connection lost, timeout, unexpected reply, run cancelled mid-send | `unknown_outcome` | `status: "unknown"` + error | skips (`outcome_unknown`) and asks the user to check the Sent folder |
| Sent, but the memory file cannot be written | `sent` + `warning` | nothing (logged) | may send again |

4. **Release** the reservation, whatever happened (including cancellation).

**Accidental duplicates vs intentional follow-ups.** An email already sent must not stop the user from
contacting the same person about the same meeting again on purpose (a reminder, a follow-up, updated or
corrected information, a resend), but it must still stop *accidental* duplicates, such as the same
notes processed twice. The difference is who asks and who confirms:

| Situation | Who decides | Result |
|---|---|---|
| Meeting notes processed (again) | code: meeting-notes runs never allow follow-ups, whatever `email_kind` the model picks | `skipped` (`already_sent`), no preview, with the previous email's date/subject and a hint that the user can ask explicitly |
| Follow-up request that does not ask for *another* email ("send the summary to Casey") | intent classifier: `another_email: false` | `skipped` (`already_sent`) |
| The user explicitly asks for another email ("send him another reminder", "email her anyway", "send the corrected version") | classifier: `another_email: true` (or the agent proposes `email_kind` ≠ `initial` in a follow-up request) | **resend approval**: the preview says the person was already emailed and shows the previous email (date, subject, kind, address, count); **Send again** is required |
| A previous attempt has an unknown outcome | code | always `skipped` (`outcome_unknown`): never retried automatically, even on request |
| An email to the same person and meeting is being reviewed or sent elsewhere | code (in-flight reservation) | always `skipped` (`in_progress`) |

The model can *propose* a follow-up (`email_kind`: `reminder`, `follow_up`, `update`, `correction`,
`resend`), but it cannot bypass the protection: follow-ups exist only in a user's follow-up request,
only for the people that request refers to (`not_allowed` otherwise), and only after the user's
explicit resend approval, which the backend enforces:

- Every preview carries a new `approval_id` (`confirm_email` event). `/confirm` refuses (409) an answer
  carrying another preview's id, so a delayed or replayed answer can never approve a different email,
  or the revised version of the same one, and an approval cannot be used twice.
- For a resend, "Send" is only accepted with this preview's `approval_id` **and** `resend_confirmed:
  true`; a plain `{"answer": "Y"}` (an older client, a replayed request) is refused. Revise produces a
  new preview that needs a new "Send again"; Cancel sends nothing. The check is repeated in
  `src/session.py` after the answer arrives, whoever delivered it.
- Each send appends its own entry (`kind`, `email_id`, and `follows`: the `email_id`, Gmail message id
  and timestamp of the email it follows). The original entry is never modified. Entries written before
  kinds existed count as initial emails.

Memory writes go through `memory_transaction()`: re-read the file, append, write atomically
(temp file + `os.replace`). The fixed workflow's sender now records the same way, so a long human
review no longer overwrites memory written by another run with a stale copy.

**Calendar invite.** The `.ics` is built from the `next_meeting_*` arguments. If the LLM omits the title
or date, the agent uses the last event *it created in the same run*, never an older event from memory.
Missing time and location default to 09:00 and TBD. With nothing reliable to attach, the email is sent
without an invite.

**Tool-argument validation.** The JSON schemas tell the model what to send; `src/agent/tool_args.py`
checks what it actually sent, with one small Pydantic model per tool, *before* any handler runs.
Malformed JSON, a non-object, a missing or empty required field, a wrong type, an invalid value
(`recipient_type` other than attendee/absent, a calendar date that is not `YYYY-MM-DD`, a time that is
not `HH:MM`) and unknown tool names are all answered with a structured result
(`{"status": "invalid_arguments" | "unknown_tool", "errors": [...], "detail": "No action was taken…"}`)
that the model can use to correct the call. Nothing is sent, created, deleted or recorded, and the run
continues. Strings are stripped and unknown extra fields ignored. A test keeps the models and the JSON
schemas in sync.

**Iteration budget.** Each loop iteration is one LLM call plus the tools it requests. The loop runs at
most `AGENT_MAX_ITERATIONS` times (default 20, set in `.env`; a normal run needs about one per email
plus a few for the calendar and summary). If the model is still requesting tools at that point, the run
stops before calling anything else: the browser receives an `error` event (`"code": "max_iterations"`)
then `done`, the session is closed, and actions already completed (emails sent, events created) stay
done and recorded. The SSE stream now always ends with `done`, including after an error or a timeout.

**Message input (agent UI).** The submit lifecycle lives in `frontend/agent/chat.js` (no DOM, so it is
unit-tested with Node): empty or whitespace-only input is ignored; the input is cleared as soon as a
message is submitted and the message appears in the history as a user bubble; only one run at a time
(a second submit, e.g. a double click, is refused) while the next message can already be typed; if the
server never accepted the message (network or HTTP error) the bubble is removed and the text is put
back, unless something new was typed meanwhile.

**Session lifecycle.** The stream waits at most 120 s for each agent event, and that includes the
user's review of an email. When the stream ends early (timeout, or the browser tab is closed), the
agent task and any pending confirmation are cancelled and the session is removed, so nothing keeps
running in the background.

### Conversations (agent UI)

**Before:** a `UISession` lived exactly as long as one SSE stream. It held the stream's queue and the
pending email approval, and was deleted when the stream ended. Each message started an agent with an
empty context, and the sidebar "history" was only an HTML snapshot in the browser. The server kept
no record of what a run had done, so a follow-up question could not be answered.

**Now** conversation state, execution state and transport are separate:

| Concept | Identifier | Lifetime | Where |
|---|---|---|---|
| Conversation: ordered user/assistant messages, its runs | `conversation_id` (one per chat) | until deleted; `conversations/<id>.json` | `conversation/store.py`, `models.py` |
| Run: one per user message; intent, status, error | `run_id` | inside its conversation | `conversation/models.py` |
| Action record: tool, validated args, status, reason, approval (decision, revisions), compact result, timestamps | `action_id` | inside its run | `conversation/recorder.py` |
| UI session: SSE queue + pending email approval | `session_id` | one stream | `session.py` (unchanged) |
| LLM orchestration | | one run | `agent/meeting_agent.py`, `conversation/service.py` |

Action statuses: `pending` · `awaiting_approval` · `completed` · `skipped` · `cancelled` · `failed` ·
`unknown_outcome`. Run statuses: `running` · `completed` · `failed` · `interrupted`.

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as FastAPI
    participant S as ConversationStore
    participant R as ConversationRunner
    participant I as intent.classify
    participant G as MeetingAgent / answer call

    B->>A: POST /conversations (New chat)
    A->>S: create → conversation_id
    B->>A: POST /conversations/{id}/messages {content}
    A->>S: begin_run (409 if a run is in progress)
    A-->>B: SSE session (session_id, conversation_id, run_id)
    A->>R: run(text) in a background task
    R->>I: first message that looks like notes → new_meeting (no LLM call)<br/>otherwise gpt-4o-mini → JSON intent
    alt new_meeting
        R->>G: meeting tools · every action recorded
    else question
        R->>G: ONE completion WITHOUT tools + compact state → answer
    else action
        R->>G: only the tools the user named · every action recorded
    else unclear
        R-->>B: clarification question
    end
    R->>S: assistant messages, run status (completed / failed / interrupted)
    A-->>B: SSE … assistant_message / result … done
```

**Intents are enforced in code.** The classifier (`gpt-4o-mini`, JSON output) only labels the
message. `conversation/intent.py` decides what each label may do, and `MeetingAgent._execute`
re-checks the allowed tools before every call:

| Intent | Tools offered and allowed | Notes |
|---|---|---|
| `new_meeting` | all meeting tools | same flow as before; a long first message (≥ 200 chars or ≥ 4 lines) skips the classifier |
| `question` | **read-only tools only** (`list_contacts`, `lookup_contact`) | cannot send, create or delete anything, whatever the model replies: write tools are not offered, and `conversation/service.py` and `MeetingAgent._execute` refuse them (`not_allowed`, recorded) if the model asks anyway |
| `action` | the operations the user named (`send_email` → `send_email_with_confirmation`, …) + read-only tools | validation, deduplication and email approval apply as usual; any other tool is refused (`not_allowed`) and recorded. An email goes only to the `recipients` the classifier resolved ("him", "her", "it" are resolved from the previous 6 messages and the chat's email records); `another_email` allows a follow-up behind a resend approval (see [above](#2-dynamic-agent-web-app-srcapi--srcagent)) |
| `unclear` | none | a clarification question is returned |

It fails closed: a classifier error or invalid JSON, an action with no named operation, an action
before any meeting has been processed, an email request whose recipient could not be resolved, or a
recipient who is neither in this chat, in the meeting notes nor in the contacts all lead to a
clarification question.

**Accurate replies.** The state given to the model says which records belong to *earlier* messages,
and the prompts spell out what each status means: an action done in this request (a tool result with
status `sent`), one done earlier (`completed` record), one skipped by the ledger (nothing sent at that
time; `previous` gives the date and subject of the email that was sent before, possibly in another chat),
one cancelled by the user, and one never attempted (no record). The model must not claim an email was
sent without a record or tool result saying so.

**Contacts** (`services/contacts.py`). Every component (agent, fixed workflow, Calendar MCP server,
intent routing) resolves names with `resolve_contact`: case-insensitive and whitespace-tolerant
(`"  casey   MARTIN "` is `Casey Martin`); a first name matches a single full-name contact, and the reverse.
Two or more matches → **ambiguous**: no email preview, the result lists the candidates and the user
is asked which one. No match → `not found`. An address is only ever taken from the file. The file is
re-read on every lookup (edits apply at once); invalid entries are ignored with a warning.

**One grounded summary per run.** The agent's `format_summary` text is the run's only summary: one
`result` event, one stored message (the model's closing sentence is not a second summary; the
`format_summary` call stays in the action records). The model writes the meeting content only;
`agent/outcomes.py` appends **"Actions taken by the assistant"**, generated from the action records:
each email as *sent* / *not sent (reason)* / *outcome unknown*, each calendar event *created* /
*not created (reason)* / *deleted*, and "No calendar event was created: a meeting mentioned in the
notes is not in your calendar" when nothing was created. A sentence in the model's prose such as
"the meeting was scheduled" can therefore never stand without the records saying what happened.

**Agent chat UI** (`frontend/agent/index.html`, pure logic in `frontend/agent/chat.js`):

- *Layout*: the sidebar and the input stay in place, and only the message list scrolls (`min-height: 0`
  on the flex column, which otherwise grows past the viewport and is clipped). New content scrolls the
  list only if you are already near the bottom; your own message always does.
- *Long messages* are collapsed with **Show more / Show less**, never cut.
- *Markdown* (summaries, answers, clarifications): headings, bold, italic, inline code, bullet and
  numbered lists (nested), paragraphs and line breaks. The text is HTML-escaped **first**, then only
  that fixed set of tags is generated: no link, image, attribute or raw HTML from the model.
- *Tool cards* are matched by `call_id` and show the recorded status (`tool_result.action`): running,
  awaiting approval, sent / created / deleted / completed, skipped, cancelled, failed, outcome unknown,
  with a one-line reason when it did not succeed. Click a card for its (sanitised) arguments and result.
- *Reopening a chat* from the sidebar rebuilds it from `GET /conversations/{id}` (messages, action
  records, one summary per run, also for chats saved before this change); the browser snapshot is only
  a fallback when the server no longer has the conversation.

**What the LLM sees on a follow-up** (`conversation/context.py`): the latest meeting's notes (≤ 6,000
chars) and summary (≤ 3,000), every action record (tool, validated arguments with the email body cut
to 400 chars, status, reason, approval, and a *compact* result: raw service responses are never
stored), recent run statuses, and the last 10 chat messages (notes are referenced, not repeated).
Secret-looking keys and values (tokens, API keys, `Authorization`) are redacted
(`conversation/sanitize.py`). Credentials never reach the agent anyway: OAuth tokens stay in the MCP
servers. The answer prompt requires answers from the records only, saying so when something is not
recorded. Only the final answer is shown or stored, never the model's reasoning.

**Failures are recorded as they happened.** An LLM error or exhausted budget gives a `failed` run
with its error. A closed tab or a timeout gives an `interrupted` run: an email still awaiting approval
becomes `cancelled` with that reason, and an action in flight becomes `unknown_outcome`. A run left
`running` by a server stop is marked `interrupted` the next time the conversation is loaded. The
conversation is then free for the next message.

**API.** `POST /conversations` → `{conversation_id}` · `GET /conversations/{id}` → messages, runs and
records · `POST /conversations/{id}/messages {content}` → SSE (adds
`{"type": "assistant_message", "kind": "answer" | "clarification"}` to the events listed for `/run`).
`POST /run {meeting_notes}` still works as before: it creates a conversation and processes the notes as
a meeting.

**In the UI**, user and assistant messages appear in order. Answers and clarification questions are
labelled bubbles, the agent's progress notes are dashed, tool calls are cards, and the summary is a
card. You can keep asking questions without reloading, and **New chat** starts a new conversation
with an empty context.

### Fixed workflow vs dynamic agent

| | Fixed workflow | Dynamic agent |
|---|---|---|
| Entry points | `python main.py [notes.txt]`, or `uvicorn src.api.workflow_app:app --port 8001` + browser | `uvicorn src.api.app:app` + browser |
| Control flow | Hard-coded node order | Decided by the LLM at run time |
| Framework | Graphite event-driven workflow | Plain OpenAI function-calling loop |
| Email review | Terminal (CLI) or browser modal (pipeline UI) | Browser modal over SSE |
| Email text | Composed by a dedicated LLM node | Written by the agent, revised on request |
| Duplicate emails | Exact match on name + meeting title + date, checked in code | Same name + same date + title similarity ≥ 0.75, checked in code (`email_ledger`) |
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
│   ├── session.py               # UI sessions (one SSE stream), run cleanup, Send/Revise/Cancel confirmation
│   ├── clock.py                 # "now" in APP_TIMEZONE, reference-date block for prompts
│   ├── api/
│   │   ├── app.py               # agent server (:8000): agent UI, /conversations…, /run (SSE)
│   │   ├── workflow_app.py      # workflow server (:8001): pipeline UI, /run (SSE)
│   │   └── common.py            # shared: /health, /confirm, request models, SSE format
│   ├── agent/                   # dynamic architecture
│   │   ├── meeting_agent.py     # MeetingAgent: LLM loop, tool dispatch, iteration budget
│   │   ├── prompts.py           # system prompt, email-revision prompt
│   │   ├── tool_args.py         # Pydantic validation of tool arguments
│   │   └── tool_schemas.py      # OpenAI function-calling schemas
│   ├── conversation/            # multi-turn chat on top of the agent
│   │   ├── models.py            # Conversation, Run, ActionRecord, statuses
│   │   ├── store.py             # in-memory + conversations/<id>.json, one run at a time per chat
│   │   ├── intent.py            # intent routing, enforced tool permissions
│   │   ├── service.py           # ConversationRunner: route → execute → record
│   │   ├── recorder.py          # execution records from tool calls
│   │   ├── context.py           # what the LLM sees on a follow-up (budgeted)
│   │   ├── sanitize.py          # redact secrets, cut long values
│   │   └── prompts.py           # classifier, answer and action prompts
│   ├── workflow/                # fixed architecture
│   │   ├── pipeline.py          # Graphite topics, nodes and workflow
│   │   ├── prompts.py           # extractor and formatter prompts
│   │   └── tools/               # one Graphite tool per non-LLM node
│   │       ├── memory_tool.py
│   │       ├── calendar_tool.py
│   │       ├── email_composer_tool.py
│   │       └── email_sender_tool.py
│   ├── services/                # framework-independent logic shared by both architectures
│   │   ├── memory.py            # load/save company_memory.json (atomic writes, transactions)
│   │   ├── deduplication.py     # normalisation, (date, title) fingerprints, similarity
│   │   ├── email_ledger.py      # enforced email dedup: claim → record outcome → release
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
├── frontend/
│   ├── agent/index.html         # agent UI (vanilla JS, SSE)
│   ├── agent/chat.js            # input lifecycle + SSE parsing (unit-tested with Node)
│   └── workflow/index.html      # pipeline UI (vanilla JS, SSE)
├── tests/                       # offline unittest suite
├── pyproject.toml / uv.lock    # dependencies (single source of truth) / exact locked versions
└── .env.example
```

**Dependency direction:** `api` → `conversation` → `agent` / `workflow` → `services` → `integrations`. Nothing in `services` depends on a framework (FastAPI, Graphite), so both architectures reuse it.

---

## Tech stack

Python 3.11 · [uv](https://docs.astral.sh/uv/) · OpenAI API (GPT-4o, GPT-4o-mini) · Graphite (`grafi`) event-driven workflows · FastAPI + Uvicorn, Server-Sent Events · Model Context Protocol (`mcp`, FastMCP, streamable HTTP) · Google Calendar & Gmail APIs (OAuth 2.0) · vanilla HTML/JS frontend · `unittest` + `unittest.mock`.

---

## How the MCP servers talk to Google

1. `src/integrations/mcp_client.call_mcp(url, tool, args)` opens a **streamable-HTTP MCP session**, calls one tool, parses the JSON result and closes the session. It raises `RuntimeError` (with the tool's message) if the tool reports an error.
2. `mcp_servers/calendar_server.py` exposes `create_calendar_event(title, date, time, location, attendees)` and `delete_calendar_event(title)`. Attendee names are resolved to emails with `contacts.json`. Events are one hour long, in `APP_TIMEZONE` (default `Europe/Zurich`), and invitations are sent to the attendees.
3. `mcp_servers/gmail_server.py` exposes `send_email(to_address, subject, body, ics_content="")`. It builds a MIME message, attaches the `.ics` if one is given, and sends it from the authenticated account.
4. Both servers call `get_google_credentials()`. It reuses `token.json`, refreshes it if it has expired, and otherwise opens the browser OAuth consent flow using `credentials.json`.

The servers own the Google credentials. The rest of the application only knows the MCP tool names and their arguments.

**Network exposure.** The MCP servers have no authentication: whoever can reach them can send email and edit the calendar *as you*. They therefore listen on the loopback interface only (`MCP_HOST = "127.0.0.1"` in `src/config.py`, used by both the servers and the client URLs). Because the host is passed to the `FastMCP(...)` constructor, FastMCP also enables its DNS-rebinding protection: requests whose `Host`/`Origin` header is not `127.0.0.1`, `localhost` or `[::1]` are refused with `421`, so a malicious web page open in your browser cannot drive the servers through a rebound domain name.

This fits a **local, single-user** app, where the only legitimate client runs on the same machine. It is *not* an access-control mechanism: any process running on the same machine (any local user, any script) can still call the tools. If the servers were ever split across machines or shared, loopback binding would have to be replaced by real authentication (e.g. OAuth bearer tokens or mutual TLS) and TLS, not simply re-opened to `0.0.0.0`.

The Google client library is synchronous, while FastMCP runs tools on an asyncio event loop. Every blocking call (credential refresh, HTTP request) therefore runs in a worker thread with `asyncio.to_thread`, and the wait for the Meet link uses `asyncio.sleep`, so a slow Google call never freezes the server.

## Dates and timezone

LLMs do not know today's date, and the extractor used to be told "Current year: 2026". Now
`src/clock.py` builds a reference block **at the start of every run** (never at import time, so a server
running for days never works with a stale date):

```text
Reference date: today is Saturday 2026-12-05 (timezone Europe/Zurich).
Current week (Monday to Sunday): Monday 2026-11-30 to Sunday 2026-12-06; its Friday is 2026-12-04. Next week starts on Monday 2026-12-07.
Date rules: if the notes state the meeting date, interpret relative expressions … from the meeting date; otherwise from today. …
```

The agent receives it at the end of its system message; the fixed workflow puts it before the notes in
the extractor's input (that node's system prompt is built once, at import). The week boundaries are
computed in code, so "before the weekend" maps to an explicit date instead of the model's own
calendar arithmetic.

One setting, `APP_TIMEZONE` (default `Europe/Zurich`, validated at start-up), decides what "today" is,
the timezone of created calendar events and the time in `.ics` invites. The invites now carry UTC
times (`DTSTART:20260511T080000Z` for 10:00 in Zurich in May); they used to carry "floating" times,
which each recipient's calendar placed at 10:00 *in their own timezone*.

---

## Setup

**Prerequisites:** Python 3.11, [uv](https://docs.astral.sh/uv/), an OpenAI API key, and a Google Cloud project with the **Gmail API** and **Google Calendar API** enabled.

```bash
uv sync                               # create .venv from uv.lock (includes the dev group used by the tests)
cp .env.example .env                  # then set OPENAI_API_KEY
```

Dependencies are declared in `pyproject.toml` and pinned in `uv.lock`; there is no `requirements.txt`.
Add or remove a dependency with `uv add <package>` / `uv remove <package>`, which update both files.
`httpx` is in the `dev` group because `fastapi.testclient` needs it.

Local files at the project root (all git-ignored):

| File | Content |
|---|---|
| `credentials.json` | OAuth client ID of type *Desktop app*, downloaded from Google Cloud Console |
| `contacts.json` | `{"Alice": "alice@example.com", "Bob": "bob@example.com"}`. Matched case-insensitively; a first name matches a full name if only one contact has it |
| `token.json` | Created automatically after the first OAuth consent |
| `company_memory.json` | Created automatically |

## Running

Start both MCP servers (in two terminals). The first run opens a browser window for Google consent.

```bash
uv run python mcp_servers/calendar_server.py
uv run python mcp_servers/gmail_server.py
```

**Agent web UI (dynamic agent):**

```bash
uv run uvicorn src.api.app:app --port 8000
# open http://localhost:8000
```

**Pipeline web UI (fixed workflow):**

```bash
uv run uvicorn src.api.workflow_app:app --port 8001
# open http://localhost:8001
```

Both can run at the same time, against the same MCP servers and memory file.

**CLI (fixed workflow):**

```bash
uv run python main.py notes.txt       # or with no argument, paste notes and press Enter twice
```

## Tests

```bash
uv run python -m unittest discover -s tests -t . -v
```

Every automated test is **offline**. A dummy API key is forced, data files are redirected to a temporary directory, and no test can send an email, touch a calendar or modify your memory file.

| Category | Files | What is real | What is faked |
|---|---|---|---|
| Unit tests | `test_deduplication.py`, `test_ics.py`, `test_mcp_security.py` | pure functions, MCP server settings | nothing needed |
| Mocked integration tests | `test_agent.py`, `test_tool_args.py`, `test_conversation.py`, `test_follow_up_emails.py`, `test_contacts.py`, `test_read_only_tools.py`, `test_grounded_summary.py`, `test_api.py`, `test_workflow_tools.py`, `test_workflow_app.py`, `test_clock.py` | agent loop and tool dispatch, both FastAPI servers and their UIs, SSE streams, session cleanup, the full Graphite pipeline, memory files | OpenAI clients, `call_mcp` |
| MCP server tests | `test_calendar_server.py`, `test_gmail_server.py` | MCP tool code, MIME building, event-loop responsiveness | Google client (with simulated latency) |
| Local protocol integration | `test_mcp_transport.py` | MCP client ↔ Calendar MCP server over streamable HTTP on localhost | Google client |
| Frontend logic | `test_frontend.py` → `tests/frontend/*.test.js` (Node's built-in runner, no npm) | chat input lifecycle, SSE parsing, safe Markdown (XSS cases), action statuses, auto-scroll, Show more, conversation restore (`frontend/agent/chat.js`); inline scripts of both pages parse | browser DOM (skipped if Node is absent) |
| **Real external API tests** | **none automated** | OpenAI, Gmail, Google Calendar, OAuth | n/a |

Tests named `test_regression_*` reproduce a bug that has since been fixed.

**Manual check against the real APIs** (sends a real email and creates a real event; use your own address in `contacts.json`):
1. Start both MCP servers and the web app, and paste the example notes below.
2. Check that the email preview appears, then click Revise, then Send, and that the email arrives with an `invite.ics`.
3. Check that the "Team Sync" event exists with a Meet link and that "Weekly Check-in" was deleted.
4. Run the same notes again: each email should come back `skipped` (`already_sent`) without a preview.
   In the same chat, ask "Who did not get an email, and why?" (answered from the records, no tool card,
   nothing sent), then "Send the summary to <someone who was cancelled>" (one preview, only the email
   tool is offered). **New chat** must not know the previous meeting.
   Then ask for a follow-up to someone who *was* emailed: "Send Casey another reminder about the login
   fix" (or, after an answer mentioning Casey, "Yes, please send another email" / "Email him anyway").
   The preview must say Casey was already emailed, show the previous email's date and subject, and
   offer **Send again**; Cancel must send nothing, Revise must show a new preview that again needs
   **Send again**, and after sending, `company_memory.json` must contain a second entry with
   `"kind": "reminder"` and a `follows` link, the first entry unchanged. "Send it to Taylor" (nobody in
   the meeting or contacts) must get a clarification question.
   Chat UI: paste long notes, scroll up while the run continues (the list must not jump), check that
   the input stays visible, that **Show more** expands your message, that the summary renders headings
   and lists with an "Actions taken by the assistant" section matching the tool cards, and that a
   cancelled email's card says *cancelled*. Ask "Which contacts do I have?" (one `list_contacts` card,
   nothing sent). Reload the page and reopen the chat from the sidebar: one summary, same statuses.
5. Run `uv run python main.py notes.txt` and answer `Y` / `N` / `C` in the terminal.
6. Start the pipeline UI (`uv run uvicorn src.api.workflow_app:app --port 8001`), open http://localhost:8001 with new notes, and review the email preview in the browser.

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

- **Local JSON files** for memory and contacts. Writes re-read the file and replace it atomically, which is safe between runs in one process (one event loop) but not between *processes* (e.g. the CLI and a web server writing at the same moment).
- **People are identified by name only.** Two contacts with the same full name cannot both be stored; a first name shared by several contacts is *ambiguous* and needs the full name. Nicknames and spelling variants ("Rob" for "Robin") are not matched. The Calendar server silently leaves out an attendee it cannot resolve (the event is still created).
- **Hard-coded context:** events last one hour, and the team name "Binome" appears in prompts and email signatures. (The date and timezone are no longer hard-coded: see [Dates and timezone](#dates-and-timezone).) Whether the model resolves relative deadlines correctly from the reference dates it is given is not tested automatically: that would need the real model.
- **Single process:** UI sessions, the "one run per conversation" guard and the email in-flight reservations live in the process, so only a single Uvicorn worker is supported.
- **Conversations** are JSON files (`conversations/`, git-ignored, never deleted automatically). They contain meeting notes and email drafts. Reopened chats are rebuilt from the server; the sidebar list and a rendered snapshot (fallback) are kept in the browser's `localStorage`, so a conversation whose file was deleted can be viewed but not continued.
- **Intent routing depends on a classifier.** Misclassification is contained by code (questions get no tools, actions only the named ones, emails still need approval), but a mislabelled request can still be refused or need a clarification. The quality of real answers and classifications, including how well "him", "her" or "another one" are resolved, is not tested automatically (it needs the real model); the tests check what the code does with the classifier's answer.
- **Follow-up emails.** A recipient is checked against the chat's email records, the meeting notes and the contacts by (first) name, so two people with the same first name are not told apart. A group request ("remind everyone who was absent") works only if the classifier lists the names. Every follow-up needs its own "Send again" in the browser (or `Y` after the warning in the terminal); there is no limit on how many reminders the user may send. An email whose outcome is unknown can only be sent again after its entry is removed from `company_memory.json`, as before.
- **No authentication** on the web API or the MCP servers. Both MCP servers are bound to `127.0.0.1` (see [Network exposure](#how-the-mcp-servers-talk-to-google)), which keeps them off the network but does not authenticate local processes.
- **The Markdown renderer is deliberately small**: no tables, links, block quotes or code blocks (shown as plain text).
- **Outcome section wording is fixed** (English), and the model's own prose is not rewritten: a false claim in it is contradicted by the section below it, not removed.
- The workflow's `MemoryTool` appends decisions and action items on every run, even for the same notes.
- **Pipeline UI progress is coarse.** `workflow.invoke()` only yields the final output, so the pipeline
  panel does not show real per-node progress. As in the original server, that output is reported under
  the first node ("ExtractorNode", "Summary ready · N lines"), and all nodes switch to done when the
  summary arrives.

- **Email idempotency is best effort, not exactly-once.** Gmail's send API has no idempotency key, so
  after a lost connection the app cannot know whether the email left; it then records `unknown` and
  refuses to re-send until a human checks (the entry must be removed from `company_memory.json` to
  retry). The in-flight reservation is per process: two *processes* (e.g. the CLI and the web app
  at the same moment) are not protected from each other, and memory writes from separate processes
  are not locked. A crash between Gmail's confirmation and the memory write loses the record, so the
  email could be sent again.
- **Duplicate detection is heuristic.** Character similarity handles reworded titles ("Binome team mtg" scores 0.88) but not reordered ones ("Team meeting (Binome)" scores 0.60, so the email would be sent again after human review). Two different meetings on the same day with near-identical titles would be treated as one. The CLI workflow uses a stricter exact match on name, title and date.
- **120 s per agent event**, including the time the user takes to review an email. After that the run is cancelled and must be restarted.
- If the LLM omits the next-meeting fields and sends emails *before* creating the calendar event (the order the system prompt asks for), those emails have no `.ics`.

### Possible improvements

- Identify people by email or ID instead of name, and use one duplicate rule in both architectures.
- Replace the JSON files with SQLite (multi-process safety, queries over history).
- Give email review its own (longer) timeout, separate from the 120 s agent-event timeout.
- Evaluate prompt quality with a small labelled set of meeting notes.
