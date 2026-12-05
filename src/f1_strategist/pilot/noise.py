"""Detector determinista de entrada ininteligible (V17)."""

from __future__ import annotations

import re

from .router import normalize

_VOWELS = frozenset("aeiou")
_REPEATED = re.compile(r"(.)\1{4,}")


def looks_like_noise(text: str) -> bool:
    """True si el texto parece ruido de reconocimiento, nunca lanza excepciones."""
    if not isinstance(text, str):
        return False
    normalized = normalize(text)
    if not normalized:
        return False
    tokens = normalized.split()
    for token in tokens:
        if token.isalpha() and len(token) >= 3 and not _VOWELS.intersection(token):
            return True
    letters = [char for char in normalized if char.isalpha()]
    if letters:
        vowels = sum(1 for char in letters if char in _VOWELS)
        if vowels / len(letters) < 0.2:
            return True
    return _REPEATED.search(normalized.replace(" ", "")) is not None
