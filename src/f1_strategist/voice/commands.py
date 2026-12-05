"""Comandos de audio reconocidos antes del enrutador (Fase 8, V8).

El catálogo vive en ``voice/intents/<idioma>.toml`` y se evalúa de forma pura y
determinista: normaliza el texto y busca frases completas por tokens. Los
efectos (volumen, velocidad) los aplica ``VoiceEngine``; aquí no hay E/S de
audio ni reloj.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from importlib.resources import files
from typing import Any

from ..pilot.router import normalize
from .types import VoiceError

__all__ = [
    "AudioCommand",
    "VoiceIntents",
    "detect_audio_command",
    "load_voice_intents",
    "match_confirmation",
]


class AudioCommand(StrEnum):
    """Ajuste de audio pedido por voz."""

    SLOWER = "slower"
    FASTER = "faster"
    VOLUME_UP = "volume_up"
    VOLUME_DOWN = "volume_down"


@dataclass(frozen=True, slots=True)
class VoiceIntents:
    """Frases del idioma para comandos de audio y confirmaciones."""

    commands: tuple[tuple[tuple[str, ...], AudioCommand], ...]
    confirm: frozenset[tuple[str, ...]]
    deny: frozenset[tuple[str, ...]]


def _tokens(phrase: str) -> tuple[str, ...]:
    return tuple(normalize(phrase).split())


def _parse_phrase_list(value: Any, *, language: str, field: str) -> frozenset[tuple[str, ...]]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise VoiceError(f"{language}: '{field}' debe ser una lista de frases")
    phrases = frozenset(_tokens(item) for item in value)
    if any(not item for item in phrases):
        raise VoiceError(f"{language}: '{field}' contiene una frase vacía")
    return phrases


def parse_voice_intents(data: dict[str, Any], *, language: str) -> VoiceIntents:
    """Valida el TOML de comandos de voz sin tocar el sistema de archivos."""
    raw_commands = data.get("commands")
    if not isinstance(raw_commands, dict) or not raw_commands:
        raise VoiceError(f"{language}: falta la tabla [commands]")
    commands: list[tuple[tuple[str, ...], AudioCommand]] = []
    for phrase, value in raw_commands.items():
        if not isinstance(phrase, str) or not isinstance(value, str):
            raise VoiceError(f"{language}: comando inválido en [commands]")
        try:
            command = AudioCommand(value)
        except ValueError as exc:
            raise VoiceError(f"{language}: comando de audio desconocido {value!r}") from exc
        tokens = _tokens(phrase)
        if not tokens:
            raise VoiceError(f"{language}: frase de comando vacía")
        commands.append((tokens, command))
    commands.sort(key=lambda item: len(item[0]), reverse=True)

    confirmation = data.get("confirmation")
    if not isinstance(confirmation, dict):
        raise VoiceError(f"{language}: falta la tabla [confirmation]")
    confirm = _parse_phrase_list(confirmation.get("yes"), language=language, field="yes")
    deny = _parse_phrase_list(confirmation.get("no"), language=language, field="no")
    return VoiceIntents(commands=tuple(commands), confirm=confirm, deny=deny)


@cache
def load_voice_intents(language: str = "es") -> VoiceIntents:
    """Carga y valida ``voice/intents/<idioma>.toml``."""
    root = files(__package__).joinpath("intents")
    available = {
        entry.name[: -len(".toml")]: entry
        for entry in root.iterdir()
        if entry.name.endswith(".toml")
    }
    resource = available.get(language)
    if resource is None:
        names = ", ".join(sorted(available)) or "ninguno"
        raise VoiceError(f"Idioma de voz no soportado: {language!r}; disponibles: {names}")
    try:
        data = tomllib.loads(resource.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise VoiceError(f"Catálogo de voz inválido para {language!r}: {exc}") from exc
    return parse_voice_intents(data, language=language)


def _contains(tokens: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
    width = len(phrase)
    return any(tokens[index : index + width] == phrase for index in range(len(tokens) - width + 1))


def detect_audio_command(text: str, *, language: str = "es") -> AudioCommand | None:
    """Devuelve el comando de audio contenido en ``text``, si lo hay."""
    if not isinstance(text, str):
        return None
    tokens = tuple(normalize(text).split())
    if not tokens:
        return None
    for phrase, command in load_voice_intents(language).commands:
        if _contains(tokens, phrase):
            return command
    return None


def match_confirmation(text: str, *, language: str = "es") -> bool | None:
    """Interpreta un sí/no; ``None`` si el texto no confirma ni niega."""
    if not isinstance(text, str):
        return None
    tokens = tuple(normalize(text).split())
    if not tokens:
        return None
    intents = load_voice_intents(language)
    if tokens in intents.confirm:
        return True
    if tokens in intents.deny:
        return False
    return None
