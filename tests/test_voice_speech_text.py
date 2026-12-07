from __future__ import annotations

from typing import Any, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from f1_strategist.voice.speech_text import (
    Lexicon,
    load_lexicon,
    number_to_words,
    to_spoken,
)
from f1_strategist.voice.types import VoiceError

_UNITS = {
    "cero": 0,
    "uno": 1,
    "un": 1,
    "dos": 2,
    "tres": 3,
    "cuatro": 4,
    "cinco": 5,
    "seis": 6,
    "siete": 7,
    "ocho": 8,
    "nueve": 9,
    "diez": 10,
    "once": 11,
    "doce": 12,
    "trece": 13,
    "catorce": 14,
    "quince": 15,
    "dieciséis": 16,
    "diecisiete": 17,
    "dieciocho": 18,
    "diecinueve": 19,
    "veinte": 20,
    "veintiuno": 21,
    "veintiún": 21,
    "veintidós": 22,
    "veintitrés": 23,
    "veinticuatro": 24,
    "veinticinco": 25,
    "veintiséis": 26,
    "veintisiete": 27,
    "veintiocho": 28,
    "veintinueve": 29,
}
_TENS = {
    "treinta": 30,
    "cuarenta": 40,
    "cincuenta": 50,
    "sesenta": 60,
    "setenta": 70,
    "ochenta": 80,
    "noventa": 90,
}
_HUNDREDS = {
    "cien": 100,
    "ciento": 100,
    "doscientos": 200,
    "trescientos": 300,
    "cuatrocientos": 400,
    "quinientos": 500,
    "seiscientos": 600,
    "setecientos": 700,
    "ochocientos": 800,
    "novecientos": 900,
}
_WORDS = {**_UNITS, **_TENS, **_HUNDREDS}
_DIGITS = {
    "cero": "0",
    "uno": "1",
    "dos": "2",
    "tres": "3",
    "cuatro": "4",
    "cinco": "5",
    "seis": "6",
    "siete": "7",
    "ocho": "8",
    "nueve": "9",
}


def _parse_spanish(text: str) -> int:
    """Parser inverso independiente del módulo, solo para la prueba."""
    negative = text.startswith("menos ")
    total = 0
    current = 0
    for word in (text[6:] if negative else text).split():
        if word == "y":
            continue
        if word == "mil":
            total += (current or 1) * 1_000
            current = 0
        elif word in ("millón", "millones"):
            total += (current or 1) * 1_000_000
            current = 0
        else:
            current += _WORDS[word]
    return -(total + current) if negative else total + current


def _parse_decimal(text: str) -> str:
    whole_text, _, fraction_text = text.partition(" coma ")
    whole = _parse_spanish(whole_text)
    digits = "".join(_DIGITS[word] for word in fraction_text.split())
    return f"{whole},{digits}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "gap 1,8 s, P3, C3, 12,4 kg",
            "gap uno coma ocho segundos, posición tres, compuesto C tres, doce coma cuatro kilos",
        ),
        ("1.8 s", "uno coma ocho segundos"),
        ("0,05 s", "cero coma cero cinco segundos"),
        ("1,80 s", "uno coma ocho cero segundos"),
        ("0 vueltas", "cero vueltas"),
        ("1 vuelta", "una vuelta"),
        ("12 vueltas", "doce vueltas"),
        ("1 s", "un segundo"),
        ("1 kg", "un kilo"),
        ("54 %", "cincuenta y cuatro por ciento"),
        ("1 %", "uno por ciento"),
        ("320 km/h", "trescientos veinte kilómetros por hora"),
        ("23 °C", "veintitrés grados centígrados"),
        ("P3", "posición tres"),
        ("P10", "posición diez"),
        ("C3", "compuesto C tres"),
        ("-1,8 s", "menos uno coma ocho segundos"),
        ("+5 s", "más cinco segundos"),
        ("12500", "doce mil quinientos"),
        ("21000 kg", "veintiún mil kilos"),
        ("31000", "treinta y un mil"),
        ("2500000", "dos millones quinientos mil"),
        ("-7", "menos siete"),
        ("3,5 bares", "tres coma cinco bares"),
        ("MP4", "MP4"),
        ("sin cifras ni unidades", "sin cifras ni unidades"),
        ("", ""),
    ],
)
def test_to_spoken_table(text: str, expected: str) -> None:
    assert to_spoken(text) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "cero"),
        (16, "dieciséis"),
        (100, "cien"),
        (101, "ciento uno"),
        (1000, "mil"),
        (12500, "doce mil quinientos"),
        (21000, "veintiún mil"),
        (1000000, "un millón"),
        (-3, "menos tres"),
        ("007", "cero cero siete"),
        ("1,2345", "uno coma dos tres cuatro cinco"),
    ],
)
def test_number_to_words(value: int | str, expected: str) -> None:
    assert number_to_words(value) == expected


def test_bundled_lexicon_replaces_terms() -> None:
    assert to_spoken("Perez abre DRS en el sector 2") == ("pérez abre de erre ese en el sector dos")


def test_explicit_lexicon_is_used() -> None:
    assert to_spoken("Perez", lexicon={"perez": "pérez"}) == "pérez"
    assert to_spoken("PÉREZ", lexicon={"perez": "pérez"}) == "pérez"


def test_bundled_lexicon_is_cached() -> None:
    assert load_lexicon("es") is load_lexicon("es")
    assert "perez" in load_lexicon().terms


def test_invalid_lexicon_values_are_rejected() -> None:
    with pytest.raises(VoiceError, match="pronunciación vacía"):
        Lexicon(language="es", terms={"x": " "})
    with pytest.raises(VoiceError, match="clave vacía"):
        Lexicon(language="es", terms={" ": "x"})
    with pytest.raises(VoiceError, match="pronunciación vacía"):
        to_spoken("x", lexicon=cast(Any, {"x": 1}))
    with pytest.raises(VoiceError, match="'terms' debe ser una tabla"):
        Lexicon(language="es", terms=cast(Any, ["x"]))


def test_unsupported_language_is_rejected() -> None:
    with pytest.raises(VoiceError, match="Idioma no soportado"):
        load_lexicon("fr")
    with pytest.raises(VoiceError, match="Idioma no soportado"):
        to_spoken("hola", language="fr")
    with pytest.raises(VoiceError, match="no sirve"):
        to_spoken("hola", lexicon=Lexicon(language="en", terms={}))


def test_mgu_terms_with_hyphen_are_expanded() -> None:
    assert to_spoken("Fallo en MGU-K y MGU-H") == ("Fallo en eme ge u ka y eme ge u hache")


def test_veintiuno_apocope_in_thousands() -> None:
    assert to_spoken("121000") == "ciento veintiún mil"
    assert to_spoken("21000 kg") == "veintiún mil kilos"


@given(
    st.lists(
        st.integers(min_value=-999_999_999, max_value=999_999_999),
        min_size=1,
        max_size=20,
    )
)
def test_integer_numbers_survive(values: list[int]) -> None:
    raw = " | ".join(str(value) for value in values)
    spoken = to_spoken(raw)
    assert [_parse_spanish(part) for part in spoken.split(" | ")] == values


@given(
    st.lists(
        st.tuples(
            st.integers(min_value=-9999, max_value=9999),
            st.text(alphabet="0123456789", min_size=1, max_size=4),
        ),
        min_size=1,
        max_size=15,
    )
)
def test_decimal_numbers_survive(pairs: list[tuple[int, str]]) -> None:
    tokens = [f"{whole},{fraction}" for whole, fraction in pairs]
    spoken = to_spoken(" | ".join(tokens))
    assert [_parse_decimal(part) for part in spoken.split(" | ")] == tokens


@given(st.text(max_size=200))
def test_arbitrary_text_never_raises(text: str) -> None:
    assert isinstance(to_spoken(text), str)
