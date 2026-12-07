"""Normalización de texto para voz (V2).

Convierte cifras y abreviaturas de los textos del ingeniero en palabras que un
TTS pronuncie bien en español. La transformación es pura y determinista: el
léxico se carga una vez desde ``voice/lexicon/<idioma>.toml`` y a partir de ahí
no hay E/S ni reloj. Ninguna cifra se inventa ni se pierde.
"""

from __future__ import annotations

import re
import tomllib
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType
from typing import Any

from .types import VoiceError

_PACKAGE = "f1_strategist.voice"
_SUPPORTED_LANGUAGES = ("es",)

_UNITS = (
    "cero",
    "uno",
    "dos",
    "tres",
    "cuatro",
    "cinco",
    "seis",
    "siete",
    "ocho",
    "nueve",
    "diez",
    "once",
    "doce",
    "trece",
    "catorce",
    "quince",
    "dieciséis",
    "diecisiete",
    "dieciocho",
    "diecinueve",
    "veinte",
    "veintiuno",
    "veintidós",
    "veintitrés",
    "veinticuatro",
    "veinticinco",
    "veintiséis",
    "veintisiete",
    "veintiocho",
    "veintinueve",
)
_TENS = {
    30: "treinta",
    40: "cuarenta",
    50: "cincuenta",
    60: "sesenta",
    70: "setenta",
    80: "ochenta",
    90: "noventa",
}
_HUNDREDS = (
    "",
    "ciento",
    "doscientos",
    "trescientos",
    "cuatrocientos",
    "quinientos",
    "seiscientos",
    "setecientos",
    "ochocientos",
    "novecientos",
)

#: Singular completo (con artículo) y plural de cada unidad admitida.
_UNIT_FORMS: dict[str, tuple[str, str]] = {
    "s": ("un segundo", "segundos"),
    "kg": ("un kilo", "kilos"),
    "%": ("uno por ciento", "por ciento"),
    "km/h": ("un kilómetro por hora", "kilómetros por hora"),
    "°c": ("un grado centígrado", "grados centígrados"),
    "vuelta": ("una vuelta", "vueltas"),
    "vueltas": ("una vuelta", "vueltas"),
}
_UNIT_PATTERN = "|".join(sorted((re.escape(unit) for unit in _UNIT_FORMS), key=len, reverse=True))

_NUMBER_UNIT_RE = re.compile(
    rf"(?<![\w.,])([+-]?\d+(?:[.,]\d+)?)\s*({_UNIT_PATTERN})(?!\w)",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"(?<![\w.,])([+-]?\d+(?:[.,]\d+)?)(?!\w|[.,]\d)")
_POSITION_RE = re.compile(r"(?<!\w)p(\d{1,2})(?!\w)", re.IGNORECASE)
_COMPOUND_RE = re.compile(r"(?<!\w)c(\d{1,2})(?!\w)", re.IGNORECASE)
_WORD_RE = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*", re.UNICODE)


@dataclass(frozen=True, slots=True)
class Lexicon:
    """Pronunciaciones de un idioma: término en minúsculas sin acentos → texto."""

    language: str
    terms: Mapping[str, str]

    def __post_init__(self) -> None:
        if not isinstance(self.language, str) or not self.language:
            raise VoiceError("Léxico inválido: falta el idioma")
        if not isinstance(self.terms, Mapping):
            raise VoiceError("Léxico inválido: 'terms' debe ser una tabla")
        folded: dict[str, str] = {}
        for key, value in self.terms.items():
            if not isinstance(key, str) or not key.strip():
                raise VoiceError("Léxico inválido: clave vacía")
            if not isinstance(value, str) or not value.strip():
                raise VoiceError(f"Léxico inválido: pronunciación vacía para {key!r}")
            folded[_fold(key)] = value
        object.__setattr__(self, "terms", MappingProxyType(folded))


def _fold(text: str) -> str:
    """Minúsculas sin acentos, para comparar términos del léxico."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _require_language(language: str) -> None:
    if language not in _SUPPORTED_LANGUAGES:
        available = ", ".join(_SUPPORTED_LANGUAGES)
        raise VoiceError(f"Idioma no soportado: {language!r}; disponibles: {available}")


def _lexicon_from_data(data: Mapping[str, Any], *, language: str) -> Lexicon:
    extra = set(data) - {"language", "terms"}
    if extra:
        names = ", ".join(sorted(extra))
        raise VoiceError(f"Léxico inválido para {language!r}: claves desconocidas {names}")
    declared = data.get("language", language)
    if declared != language:
        raise VoiceError(f"Léxico inválido para {language!r}: declara el idioma {declared!r}")
    terms = data.get("terms")
    if not isinstance(terms, Mapping):
        raise VoiceError(f"Léxico inválido para {language!r}: falta la tabla [terms]")
    return Lexicon(language=language, terms=terms)


@lru_cache(maxsize=8)
def load_lexicon(language: str = "es") -> Lexicon:
    """Carga ``voice/lexicon/<idioma>.toml``; el resultado queda en caché."""
    _require_language(language)
    resource = files(_PACKAGE).joinpath("lexicon", f"{language}.toml")
    try:
        text = resource.read_text(encoding="utf-8")
    except OSError as exc:
        raise VoiceError(f"No se pudo leer el léxico de {language!r}: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise VoiceError(f"Léxico TOML inválido para {language!r}: {exc}") from exc
    return _lexicon_from_data(data, language=language)


def _below_100(value: int) -> str:
    if value < len(_UNITS):
        return _UNITS[value]
    tens, unit = divmod(value, 10)
    words = _TENS[tens * 10]
    return f"{words} y {_UNITS[unit]}" if unit else words


def _below_1000(value: int) -> str:
    if value == 100:
        return "cien"
    hundreds, rest = divmod(value, 100)
    parts: list[str] = []
    if hundreds:
        parts.append(_HUNDREDS[hundreds])
    if rest:
        parts.append(_below_100(rest))
    return " ".join(parts) or "cero"


def _apocope(words: str) -> str:
    """``uno`` → ``un`` delante de ``mil`` o ``millones``."""
    if words == "veintiuno":
        return "veintiún"
    if words.endswith(" veintiuno"):
        return f"{words[:-10]} veintiún"
    if words.endswith(" uno"):
        return f"{words[:-4]} un"
    return words


def _integer_to_words(value: int) -> str:
    if value < 1000:
        return _below_1000(value)
    if value < 1_000_000:
        thousands, rest = divmod(value, 1000)
        head = "mil" if thousands == 1 else f"{_apocope(_integer_to_words(thousands))} mil"
        return f"{head} {_integer_to_words(rest)}" if rest else head
    millions, rest = divmod(value, 1_000_000)
    head = "un millón" if millions == 1 else f"{_apocope(_integer_to_words(millions))} millones"
    return f"{head} {_integer_to_words(rest)}" if rest else head


def _digits_to_words(digits: str) -> str:
    return " ".join(_UNITS[int(digit)] for digit in digits)


def _int_part_to_words(part: str) -> str:
    if len(part) > 1 and part.startswith("0"):
        return _digits_to_words(part)
    if len(part) > 9:
        return _digits_to_words(part)
    return _integer_to_words(int(part))


def number_to_words(value: int | str, *, language: str = "es") -> str:
    """Escribe una cifra en español sin cambiar sus dígitos.

    Acepta enteros o cadenas con coma o punto decimal. Las cifras con ceros a la
    izquierda o más de nueve dígitos se leen dígito a dígito para no perder nada.
    """
    _require_language(language)
    if isinstance(value, bool):
        raise VoiceError(f"Número inválido: {value!r}")
    if isinstance(value, int):
        if abs(value) > 999_999_999:
            return (
                f"menos {_digits_to_words(str(-value))}"
                if value < 0
                else _digits_to_words(str(value))
            )
        return f"menos {_integer_to_words(-value)}" if value < 0 else _integer_to_words(value)
    if not isinstance(value, str):
        raise VoiceError(f"Número inválido: {value!r}")
    raw = value.strip()
    negative = raw.startswith("-")
    positive = raw.startswith("+")
    body = raw[1:] if negative or positive else raw
    if not body:
        raise VoiceError(f"Número inválido: {value!r}")
    if body.count(",") + body.count(".") > 1:
        raise VoiceError(f"Número inválido: {value!r}")
    if "," in body or "." in body:
        int_part, _, fraction = body.replace(".", ",").partition(",")
        if not int_part.isdigit() or not fraction.isdigit():
            raise VoiceError(f"Número inválido: {value!r}")
        words = f"{_int_part_to_words(int_part)} coma {_digits_to_words(fraction)}"
    else:
        if not body.isdigit():
            raise VoiceError(f"Número inválido: {value!r}")
        words = _int_part_to_words(body)
    if negative:
        return f"menos {words}"
    if positive:
        return f"más {words}"
    return words


def _is_one(raw: str) -> bool:
    return raw.lstrip("+-") == "1"


def _render_unit(raw: str, unit: str) -> str:
    singular, plural = _UNIT_FORMS[unit.casefold()]
    if _is_one(raw):
        prefix = ""
        if raw.startswith("-"):
            prefix = "menos "
        elif raw.startswith("+"):
            prefix = "más "
        return f"{prefix}{singular}"
    return f"{number_to_words(raw)} {plural}"


def _spoken_measure(match: re.Match[str]) -> str:
    return _render_unit(match.group(1), match.group(2))


def _spoken_number(match: re.Match[str]) -> str:
    return number_to_words(match.group(1))


def _spoken_position(match: re.Match[str]) -> str:
    return f"posición {number_to_words(match.group(1))}"


def _spoken_compound(match: re.Match[str]) -> str:
    return f"compuesto C {number_to_words(match.group(1))}"


def _apply_lexicon(text: str, lexicon: Lexicon) -> str:
    if not lexicon.terms:
        return text

    def replace_word(match: re.Match[str]) -> str:
        return lexicon.terms.get(_fold(match.group(0)), match.group(0))

    return _WORD_RE.sub(replace_word, text)


def _resolve_lexicon(language: str, lexicon: Lexicon | Mapping[str, str] | None) -> Lexicon:
    _require_language(language)
    if lexicon is None:
        return load_lexicon(language)
    if isinstance(lexicon, Lexicon):
        if lexicon.language != language:
            raise VoiceError(f"Léxico de {lexicon.language!r} no sirve para {language!r}")
        return lexicon
    return Lexicon(language=language, terms=lexicon)


def to_spoken(
    text: str,
    *,
    language: str = "es",
    lexicon: Lexicon | Mapping[str, str] | None = None,
) -> str:
    """Devuelve ``text`` listo para pronunciar, sin tocar sus cifras."""
    if not isinstance(text, str):
        raise VoiceError("El texto debe ser una cadena")
    active = _resolve_lexicon(language, lexicon)
    spoken = _apply_lexicon(text, active)
    spoken = _POSITION_RE.sub(_spoken_position, spoken)
    spoken = _COMPOUND_RE.sub(_spoken_compound, spoken)
    spoken = _NUMBER_UNIT_RE.sub(_spoken_measure, spoken)
    return _NUMBER_RE.sub(_spoken_number, spoken)


__all__ = ["Lexicon", "load_lexicon", "number_to_words", "to_spoken"]
