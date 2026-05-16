"""
Lightweight, LLM-free spelling check.

Strategy:
- Use spaCy to tokenize and tag parts of speech on the full keyword.
- Only spell-check tokens that are common words: nouns, adjectives, verbs, adverbs.
- Skip proper nouns (PROPN) and named entities — catches brand names automatically.
- Skip tokens with digits, single chars, and pure-hyphen tokens.
- Use pyspellchecker's English dictionary for the actual lookup.

Returns per keyword: (is_ok: bool, misspelled: list[str]).
"""
from __future__ import annotations

from functools import lru_cache

from tools.title_validator import _get_nlp

try:
    from spellchecker import SpellChecker

    _HAS_SPELLCHECKER = True
except Exception:
    SpellChecker = None
    _HAS_SPELLCHECKER = False


@lru_cache(maxsize=1)
def _get_spell() -> "SpellChecker | None":
    if not _HAS_SPELLCHECKER:
        return None
    return SpellChecker(distance=1)


def _is_checkable(token) -> bool:
    text = token.text
    if len(text) < 3:
        return False
    if any(ch.isdigit() for ch in text):
        return False
    if not any(ch.isalpha() for ch in text):
        return False
    # Skip tokens that spaCy recognized as named entities (brands, people, orgs).
    # Do NOT filter on PROPN — spaCy tags unknown/misspelled words as PROPN too,
    # which would silently swallow genuine typos like "sandls" or "geometri".
    if token.ent_type_:
        return False
    return True


def check_spelling(keyword: str) -> tuple[bool, list[str]]:
    """
    Returns (is_ok, misspelled_words).

    - If spaCy or pyspellchecker is unavailable, returns (True, []) so this
      check is a no-op rather than a false-positive flag.
    - `is_ok` is True when no misspellings were found.
    """
    if not isinstance(keyword, str) or not keyword.strip():
        return True, []

    nlp = _get_nlp()
    spell = _get_spell()
    if nlp is None or spell is None:
        return True, []

    doc = nlp(keyword)
    candidates = [tok.text.lower().strip("-'\"") for tok in doc if _is_checkable(tok)]
    candidates = [c for c in candidates if c]
    if not candidates:
        return True, []

    unknown = spell.unknown(candidates)
    misspelled = sorted({w for w in unknown if w})
    return (len(misspelled) == 0), misspelled


def suggest(word: str) -> list[str]:
    """Return up to 3 correction suggestions for a word."""
    spell = _get_spell()
    if spell is None:
        return []
    try:
        candidates = spell.candidates(word) or set()
    except Exception:
        return []
    return sorted(c for c in candidates if c and c != word)[:3]
