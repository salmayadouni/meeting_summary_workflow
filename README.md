# Meeting Notes Workflow

An agentic pipeline that turns raw meeting notes into structured actions — automatically.

Paste your notes, and the workflow extracts decisions, creates calendar events with Google Meet links, writes personalised emails for every attendee and absent person, and delivers a summary. Every email is reviewed by a human before it is sent.

---

## Pipeline Overview

```
Raw meeting notes (input)
       │
       ▼
┌─────────────────┐
│  ExtractorNode  │  LLM (GPT-4o) — parses notes into structured JSON
└────────┬────────┘
         │
         ▼
┌─────────────────┐
│   MemoryNode    │  Tool — saves decisions & tasks, avoid to. have deduplicated events
└────────┬────────┘
         │
         ▼
┌─────────────────┐
│  CalendarNode   │  Tool — creates Google Calendar events
│                 │         generates a real Meet link for Zoom events
│                 │         deletes cancelled events by exact title
└────────┬────────┘
         │
         ▼
┌──────────────────────┐
│  EmailComposerNode   │  Tool — writes one personalised email per person
│                      │         (attendees + absent people)
│                      │         injects Meet link if available
└──────────┬───────────┘
           │
           ▼
┌──────────────────────┐
│  EmailSenderNode     │  Tool — shows each email as a preview
│                      │         Y → send  |  N → revise  |  C → cancel
└──────────┬───────────┘
           │
           ▼
┌─────────────────┐
│  FormatterNode  │  LLM (GPT-4o) — writes final summary to show
└────────┬────────┘
         │
         ▼
    summary (ouptut)
```

---

## Project Structure

```
meeting_workflow/
│
├── main.py                      # Entry point — reads notes, runs the workflow, prints summary
├── workflow.py                  # Assembles all nodes, topics, and the EventDrivenWorkflow
├── config.py                    # All constants: file paths, Google scopes, API key
├── auth.py                      # Shared Google OAuth helper (Calendar + Gmail)
├── prompts.py                   # System prompts for ExtractorNode and FormatterNode
│
└── tools/
    ├── __init__.py              # Package exports (clean imports in workflow.py)
    ├── memory_tool.py           # Persists decisions & tasks, deduplicates calendar events
    ├── calendar_tool.py         # Google Calendar: create events, Meet links, delete cancelled
    ├── email_composer_tool.py   # Writes one email per person via OpenAI
    └── email_sender_tool.py     # Human-in-the-loop review + Gmail API send
```



## Data Flow

The six nodes communicate through **Graphite topics** (event-driven message buses).  
Each node subscribes to one topic and publishes to the next.

```
input_topic → extracted_topic → memory_topic → calendar_topic → composed_topic → email_topic → output_topic
```

One additional file bridges nodes that are not adjacent in the pipeline:

**`temp_pipeline_data.json`** — written by `CalendarNode`, read by both `EmailComposerNode` and `EmailSenderNode`. It carries the full extracted data and the Google Meet link so those nodes don't have to re-parse upstream messages.

---


## How It Works — Key Behaviours

**Zoom → Google Meet**  
If a calendar event's location is exactly `"Zoom"`, the Calendar API automatically generates a real Google Meet link. That link is stored in `temp_pipeline_data.json` and injected into every email and the final summary.

**Memory & deduplication**  
`MemoryNode` reads `company_memory.json` before creating any event. If an event with the same title and date already exists in memory, it is skipped. This means running the workflow twice on the same notes will not create duplicate calendar events.

**Human-in-the-loop emails**  
Before each email is sent, the full preview is printed to the terminal:
- **Y** — send immediately via Gmail API
- **N** — provide feedback in plain text, OpenAI rewrites the email, preview shown again
- **C** — skip this recipient entirely

**Absent people**  
Anyone mentioned in the notes but not listed as present is treated as absent. They receive a slightly different email: "you missed today's meeting — here's what happened and what you need to do."

**Next meeting**  
If a next meeting is mentioned in the notes, it is automatically added to the calendar events list (if not already there) and its Meet link (if Zoom) is included in every email and the final summary.

---



## Example Input

```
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

## Example Output 

```
Meeting summary: Atlas Release Planning — March 3, 2026

Present: Robin, Casey, Jordan
Absent: Morgan

Decisions:
- Ship the new onboarding flow in two phases.
- Cancel Friday's demo while the staging environment is migrated.

Action items:
- Casey: fix the login timeout bug by March 4.
- Jordan: deliver the final mock-ups by March 5.
- Morgan: finish the usage dashboard by March 6.
- Robin: review the release notes and send feedback by March 6.

Next meeting: March 10, 2026 at 10:00 on Zoom.
```