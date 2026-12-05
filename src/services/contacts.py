"""
Name -> email address book (`contacts.json`, `{"Name": "email@domain"}`), and the one
place where a person's name is resolved to an address.

Every component (agent, fixed workflow, Calendar MCP server, intent routing) resolves
names through `resolve_contact`, so they all agree:

- case-insensitive and whitespace-tolerant: "  casey   MARTIN " is "Casey Martin";
- a first name matches a contact stored with a full name ("Casey" → "Casey Martin"), and a
  full name matches a contact stored with only the first name ("Casey Martin" → "Casey"),
  but only when exactly one contact matches;
- several matching contacts → "ambiguous": the caller must ask the user, never pick one;
- an address is only ever taken from the file: nothing is guessed or invented.

The file is read on every call (no cache), so edits apply to the next lookup.
"""

import json
import logging
import os
from dataclasses import dataclass, field

from src import config

logger = logging.getLogger(__name__)

FOUND, NOT_FOUND, AMBIGUOUS = "found", "not_found", "ambiguous"


def load_contacts() -> dict[str, str]:
    """
    Return the contacts mapping, or {} if the file does not exist.
    Entries that are not "name": "address" strings (or whose address has no "@") are ignored.
    """
    if not os.path.exists(config.CONTACTS_FILE):
        logger.warning("Contacts file not found: %s", config.CONTACTS_FILE)
        return {}

    with open(config.CONTACTS_FILE, "r", encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        logger.warning("Contacts file is not a JSON object; no contact loaded")
        return {}

    contacts = {}
    for name, address in data.items():
        if isinstance(name, str) and isinstance(address, str) and name.strip() and "@" in address:
            contacts[" ".join(name.split())] = address.strip()
        else:
            logger.warning("Ignoring an invalid contacts.json entry")
    return contacts


def normalise_name(name: str | None) -> str:
    """Case- and whitespace-insensitive form of a person's name."""
    return " ".join(str(name or "").split()).casefold()


@dataclass(frozen=True)
class ContactMatch:
    status: str                     # found | not_found | ambiguous
    query: str
    name: str | None = None         # the contact's name as stored (when found)
    email: str | None = None
    candidates: list[str] = field(default_factory=list)   # contact names (when ambiguous)

    @property
    def found(self) -> bool:
        return self.status == FOUND

    def explanation(self) -> str:
        if self.status == AMBIGUOUS:
            return (f"Several contacts match {self.query!r}: {', '.join(self.candidates)}. "
                    f"Ask the user which one they mean.")
        if self.status == NOT_FOUND:
            return f"{self.query!r} is not in the contacts file."
        return f"{self.query!r} is {self.name} <{self.email}>."


def resolve_contact(name: str, contacts: dict[str, str] | None = None) -> ContactMatch:
    """Resolve a person's name to exactly one contact (see the module docstring)."""
    contacts = load_contacts() if contacts is None else contacts
    query = " ".join(str(name or "").split())
    wanted = normalise_name(query)
    if not wanted:
        return ContactMatch(NOT_FOUND, query)

    def one_or_ambiguous(names: list[str]) -> ContactMatch | None:
        if len(names) == 1:
            return ContactMatch(FOUND, query, names[0], contacts[names[0]].strip())
        if len(names) > 1:
            return ContactMatch(AMBIGUOUS, query, candidates=sorted(names))
        return None

    exact = one_or_ambiguous([n for n in contacts if normalise_name(n) == wanted])
    if exact:
        return exact

    first = wanted.split()[0]
    by_first_name = [
        n for n in contacts
        if (len(wanted.split()) == 1 and normalise_name(n).split()[0] == first)          # "Casey" → "Casey Martin"
        or (len(normalise_name(n).split()) == 1 and normalise_name(n) == first)            # "Casey Martin" → "Casey"
    ]
    return one_or_ambiguous(by_first_name) or ContactMatch(NOT_FOUND, query)
