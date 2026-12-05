"""
Persistent memory stored as a JSON file (`company_memory.json`).

Shared by both architectures. Sections:
  decisions, action_items     - written by the workflow's MemoryTool
  created_calendar_events     - used to avoid duplicate events / attach invites
  sent_emails                 - used to avoid emailing someone twice
"""

import json
import os

from src import config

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
    with open(config.MEMORY_FILE, "w", encoding="utf-8") as file:
        json.dump(memory, file, ensure_ascii=False, indent=2)
