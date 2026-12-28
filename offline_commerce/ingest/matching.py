"""Decide whether two pieces of text describe the same business."""

import re

# Words that say nothing about which business it is.
FILLER = {
    "a", "and", "at", "az", "arizona", "by", "co", "company", "corp", "in", "inc", "llc",
    "ltd", "of", "phoenix", "the",
}  # fmt: skip
SAME_NAME = 0.6


def name_words(name: str) -> set[str]:
    found = set(re.findall(r"\w+", re.sub(r"['’]", "", name.lower())))
    return found - FILLER or found


def same_name(a: str, b: str) -> bool:
    """Whether one name is mostly contained in the other."""
    a_words, b_words = name_words(a), name_words(b)
    if not a_words or not b_words:
        return False
    return len(a_words & b_words) / min(len(a_words), len(b_words)) >= SAME_NAME
