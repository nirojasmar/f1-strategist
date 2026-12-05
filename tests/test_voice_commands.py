"""Comandos de audio y confirmaciones por voz, antes del enrutador (V8)."""

from __future__ import annotations

import pytest

from f1_strategist.voice.commands import (
    AudioCommand,
    detect_audio_command,
    load_voice_intents,
    match_confirmation,
    parse_voice_intents,
)
from f1_strategist.voice.types import VoiceError


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("más despacio", AudioCommand.SLOWER),
        ("Un poco más despacio, por favor", AudioCommand.SLOWER),
        ("baja el ritmo", AudioCommand.SLOWER),
        ("más rápido", AudioCommand.FASTER),
        ("sube el ritmo", AudioCommand.FASTER),
        ("volumen arriba", AudioCommand.VOLUME_UP),
        ("sube el volumen", AudioCommand.VOLUME_UP),
        ("volumen abajo", AudioCommand.VOLUME_DOWN),
        ("baja el volumen", AudioCommand.VOLUME_DOWN),
    ],
)
def test_detect_audio_command(text: str, expected: AudioCommand) -> None:
    assert detect_audio_command(text) is expected


@pytest.mark.parametrize(
    "text",
    ["", "   ", "¿cuál es el gap?", "más o menos", "volumen", "rápido"],
)
def test_detect_audio_command_unknown(text: str) -> None:
    assert detect_audio_command(text) is None


def test_detect_audio_command_rejects_non_str() -> None:
    assert detect_audio_command(None) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("text", ["sí", "Sí, correcto", "correcto", "exacto", "eso es"])
def test_match_confirmation_yes(text: str) -> None:
    assert match_confirmation(text) is True


@pytest.mark.parametrize("text", ["no", "No, incorrecto", "incorrecto", "cancela", "nada"])
def test_match_confirmation_no(text: str) -> None:
    assert match_confirmation(text) is False


@pytest.mark.parametrize("text", ["", "¿cuál es el gap?", "sí pero no", "tal vez"])
def test_match_confirmation_unrelated(text: str) -> None:
    assert match_confirmation(text) is None


def test_load_voice_intents_is_cached_and_spanish() -> None:
    first = load_voice_intents("es")
    assert load_voice_intents("es") is first
    assert first.commands
    assert first.confirm
    assert first.deny


def test_load_voice_intents_unknown_language() -> None:
    with pytest.raises(VoiceError):
        load_voice_intents("xx")


def test_parse_voice_intents_rejects_unknown_command() -> None:
    data = {
        "commands": {"más despacio": "slower", "raro": "explode"},
        "confirmation": {"yes": ["sí"], "no": ["no"]},
    }
    with pytest.raises(VoiceError):
        parse_voice_intents(data, language="es")


def test_parse_voice_intents_requires_confirmation() -> None:
    with pytest.raises(VoiceError):
        parse_voice_intents({"commands": {"más despacio": "slower"}}, language="es")
