"""Keep the session budget private. forecast.py is hashed into every trial, so this module keeps its name."""

import re


def mask_budget(text):
    """Hide the desk's remaining session budget when a command lists processes."""
    # A narrow terminal may truncate the listing right after the duration.
    return re.sub(r"(\btimeout[\s\x00]+-k[\s\x00]+2[\s\x00]+)\d+\.\d{3}\b", r"\1[hidden]", text)
