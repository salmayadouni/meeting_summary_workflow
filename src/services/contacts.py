"""Name -> email address book (`contacts.json`)."""

import json
import logging
import os

from src import config

logger = logging.getLogger(__name__)


def load_contacts() -> dict[str, str]:
    """Return the contacts mapping, or {} if the file does not exist."""
    if not os.path.exists(config.CONTACTS_FILE):
        logger.warning("Contacts file not found: %s", config.CONTACTS_FILE)
        return {}

    with open(config.CONTACTS_FILE, "r", encoding="utf-8") as file:
        return json.load(file)
