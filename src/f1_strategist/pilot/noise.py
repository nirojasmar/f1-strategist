"""Detector determinista de entrada ininteligible (V17)."""

from __future__ import annotations

import re

from .router import normalize

_VOWELS = frozenset("aeiou")
_REPEATED = re.compile(r"(.)\1{4,}")
# Siglas y códigos habituales de F1 que no son ruido aunque no tengan vocales.
_ACRONYMS = frozenset(
    {"drs", "vsc", "rpm", "ers", "kph", "mph", "f1", "mgu", "sc", "abs", "gps", "var", "fps"}
)
_SHORT_CODE = re.compile(r"(?:p\d{1,2}|q[1-3])")
_SOFT_PUNCTUATION = frozenset("¿?¡!.,:;…")


def looks_like_noise(text: str) -> bool:
    """True si el texto parece ruido de reconocimiento, nunca lanza excepciones."""
    if not isinstance(text, str):
        return False
    meaningful = [char for char in text if not char.isspace() and char not in _SOFT_PUNCTUATION]
    if not meaningful:
        return True
    normalized = normalize(text)
    if not normalized:
        return True
    symbols = sum(1 for char in meaningful if not char.isalnum())
    if symbols / len(meaningful) > 0.5:
        return True
    tokens = normalized.split()
    recognized = False
    for token in tokens:
        if token in _ACRONYMS or _SHORT_CODE.fullmatch(token) is not None:
            recognized = True
            continue
        if token.isalpha() and len(token) >= 3 and not _VOWELS.intersection(token):
            return True
    letters = [char for char in normalized if char.isalpha()]
    if not letters:
        # Solo dígitos: válido únicamente si acompaña a una sigla conocida ("f1 25").
        return not recognized
    spoken = "".join(
        token
        for token in tokens
        if token.isalpha() and token not in _ACRONYMS and _SHORT_CODE.fullmatch(token) is None
    )
    if spoken:
        vowels = sum(1 for char in spoken if char in _VOWELS)
        if vowels / len(spoken) < 0.2:
            return True
    return _REPEATED.search(normalized.replace(" ", "")) is not None
