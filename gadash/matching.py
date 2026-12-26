"""Matching a name the model heard against the names a tenant already has, so
one client or field doesn't end up in reports under several spellings.

Only differences that can't change which one is meant are fixed automatically
(punctuation, spacing, "השדה של"-style wording for fields). Anything looser is
merely offered to the worker, who decides.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

_PUNCTUATION = re.compile(r"[\"'׳״`.,]")
_FIELD_WORDS = {"חלקה", "חלקת", "שדה", "בחלקה", "בחלקת", "בשדה"}
_SIMILAR = 0.8
MAX_SUGGESTIONS = 3


def _key(name: str, is_field: bool) -> str:
    words = _PUNCTUATION.sub("", name.replace("-", " ").replace("־", " ")).lower().split()
    if is_field:
        # "החלקה הצפונית" and "צפונית" are the same field. Names of people are
        # left alone: a leading ה can be part of the name.
        words = [w[1:] if len(w) > 3 and w.startswith("ה") else w for w in words]
        words = [w for w in words if w not in _FIELD_WORDS] or words
    return " ".join(words)


def canonical(name: str, known: dict, is_field: bool = False) -> str:
    """The existing spelling of `name` if it differs only trivially, else `name`
    unchanged. `known` maps each existing name to how often it is used."""
    if not name or name in known:
        return name
    key = _key(name, is_field)
    same = [k for k in known if _key(k, is_field) == key]
    return max(same, key=known.get) if same else name


def similar(name: str, known: dict, is_field: bool = False) -> list:
    """Existing names `name` might have meant, likeliest first. Empty if `name`
    already exists as written."""
    if not name or name in known:
        return []
    key = _key(name, is_field)
    words, digits = set(key.split()), re.findall(r"\d+", key)
    found = []
    for other in known:
        other_key = _key(other, is_field)
        # "חלקה 1" and "חלקה 2" look alike and are different places.
        if re.findall(r"\d+", other_key) != digits:
            continue
        other_words = set(other_key.split())
        partial = words <= other_words or other_words <= words
        ratio = SequenceMatcher(None, key, other_key).ratio()
        if partial or ratio >= _SIMILAR:
            found.append((partial, ratio, known[other], other))
    return [f[-1] for f in sorted(found, reverse=True)[:MAX_SUGGESTIONS]]
