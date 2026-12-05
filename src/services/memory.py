"""
Persistent memory stored as a JSON file (`company_memory.json`).

Shared by both architectures. Sections:
  decisions, action_items     - written by the workflow's MemoryTool
  created_calendar_events     - used to avoid duplicate events / attach invites
  sent_emails                 - used to avoid emailing someone twice
"""

import json
import os
from contextlib import contextmanager
from typing import Iterator

from src import config
from src.services.jsonfile import write_json_atomic

MEMORY_SECTIONS = ("decisions", "action_items", "created_calendar_events", "sent_emails")


def empty_memory() -> dict:
    return {section: [] for section in MEMORY_SECTIONS}


def load_memory() -> dict:
    """Load memory from disk, adding any missing section as an empty list."""
    if not os.path.exists(config.MEMORY_FILE):
        return empty_memory()

    with open(config.MEMORY_FILE, "r", encoding="utf-8") as file:
        memory = json.load(file)

    for section in MEMORY_SECTIONS:
        memory.setdefault(section, [])
    return memory


def save_memory(memory: dict) -> None:
    """Write memory atomically (a crash mid-write keeps the previous file)."""
    write_json_atomic(config.MEMORY_FILE, memory)


@contextmanager
def memory_transaction() -> Iterator[dict]:
    """
    Load the *current* memory, let the caller modify it, then save it.

    Use it for short, synchronous updates (no `await` inside the block): in an
    asyncio app no other coroutine can then run between the load and the save,
    so updates made by other runs in the meantime are never overwritten with a
    stale copy. (Separate *processes* writing the same file are not covered.)
    """
    memory = load_memory()
    yield memory
    save_memory(memory)
