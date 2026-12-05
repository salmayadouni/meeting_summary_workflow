"""Atomic JSON file writes (shared by memory and conversation storage)."""

import json
import os
import tempfile


def write_json_atomic(path: str, data) -> None:
    """
    Write to a temporary file in the same directory, then `os.replace`: a crash
    mid-write leaves the previous file intact instead of truncated JSON.
    """
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        os.unlink(tmp_path)
        raise
