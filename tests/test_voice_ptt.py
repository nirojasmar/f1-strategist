"""Pruebas de push-to-talk por BUTN y teclado (V7)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from typing import Any, cast

import pytest

from f1_strategist.config import VoiceConfig
from f1_strategist.packets import PacketHeader
from f1_strategist.parser import EnumValue, EventDetail, EventPacket
from f1_strategist.voice.ptt import (
    PttEvent,
    PttEventKind,
    PushToTalk,
    ptt_button_mask,
)


def _packet(mask: int, *, session_uid: int = 1, name: str = "buttons") -> EventPacket:
    header = PacketHeader(2025, 25, 1, 26, 1, 3, session_uid, 0.0, 0, 0, 0, 255)
    return EventPacket(header, EnumValue("BUTN", name), EventDetail((mask,)))


def _collect(events: list[PttEvent | None]) -> list[PttEvent]:
    return [event for event in events if event is not None]


def test_udp_action_uses_bits_20_to_31() -> None:
    assert ptt_button_mask(1) == 0x00100000
    assert ptt_button_mask(2) == 0x00200000
    assert ptt_button_mask(12) == 0x80000000
    for bad in (0, 13, True):
        with pytest.raises(ValueError):
            ptt_button_mask(bad)


def test_press_release_and_repeated_packets_emit_one_pair() -> None:
    ptt = PushToTalk(VoiceConfig())
    button = ptt_button_mask(1)
    events = _collect(
        [
            ptt.on_packet(_packet(button), now_s=0.0),
            ptt.on_packet(_packet(button), now_s=0.5),
            ptt.on_packet(_packet(0), now_s=1.0),
            ptt.on_packet(_packet(0), now_s=1.1),
        ]
    )
    assert [(event.kind, event.source) for event in events] == [
        (PttEventKind.START, "udp"),
        (PttEventKind.END, "udp"),
    ]
    assert events[0].now_s == 0.0
    assert events[1].now_s == 1.1
    assert ptt.pressed is False


def test_bounce_within_debounce_is_ignored() -> None:
    ptt = PushToTalk(VoiceConfig(), debounce_s=0.05)
    button = ptt_button_mask(1)
    events = _collect(
        [
            ptt.on_packet(_packet(button), now_s=0.0),
            ptt.on_packet(_packet(0), now_s=0.005),
            ptt.on_packet(_packet(button), now_s=0.010),
            ptt.on_packet(_packet(0), now_s=1.0),
            ptt.tick(1.1),
        ]
    )
    assert [event.kind for event in events] == [PttEventKind.START, PttEventKind.END]
    assert events[1].now_s == 1.1
    assert ptt.pressed is False


def test_debounced_release_is_finished_by_tick() -> None:
    ptt = PushToTalk(VoiceConfig(), debounce_s=0.02)
    button = ptt_button_mask(1)
    assert ptt.on_packet(_packet(button), now_s=0.0) is not None
    assert ptt.on_packet(_packet(0), now_s=0.005) is None
    assert ptt.tick(0.02) is None
    event = ptt.tick(0.03)
    assert event is not None
    assert (event.kind, event.source, event.now_s) == (PttEventKind.END, "udp", 0.03)


def test_lost_release_is_cut_at_max_utterance_and_waits_for_release() -> None:
    ptt = PushToTalk(VoiceConfig(max_utterance_s=1.0))
    button = ptt_button_mask(1)
    assert ptt.on_packet(_packet(button), now_s=0.0) is not None
    assert ptt.tick(0.5) is None
    timeout = ptt.tick(1.0)
    assert timeout is not None
    assert (timeout.kind, timeout.source) == (PttEventKind.END, "timeout")
    # El botón sigue pulsado: no se reinicia hasta que llegue el soltado.
    assert ptt.on_packet(_packet(button), now_s=1.1) is None
    assert ptt.on_packet(_packet(0), now_s=1.2) is None
    assert ptt.pressed is False
    restart = ptt.on_packet(_packet(button), now_s=2.0)
    assert restart is not None
    assert restart.kind == PttEventKind.START


def test_other_button_and_other_events_are_ignored() -> None:
    ptt = PushToTalk(VoiceConfig(ptt_udp_action=1))
    assert ptt.on_packet(_packet(ptt_button_mask(2)), now_s=0.0) is None
    assert ptt.on_packet(_packet(0, name="fastest_lap"), now_s=0.1) is None
    assert ptt.pressed is False


def test_key_is_a_backup_and_both_inputs_hold_until_both_release() -> None:
    ptt = PushToTalk(VoiceConfig())
    button = ptt_button_mask(1)
    assert ptt.on_key(True, now_s=0.0) is not None
    assert ptt.on_packet(_packet(button), now_s=0.1) is None
    assert ptt.on_key(False, now_s=0.2) is None
    assert ptt.pressed is True
    assert ptt.on_packet(_packet(0), now_s=0.5) is None
    release = ptt.tick(0.52)
    assert release is not None
    assert (release.kind, release.source) == (PttEventKind.END, "udp")
    assert ptt.pressed is False


def test_session_reset_closes_an_open_capture() -> None:
    ptt = PushToTalk(VoiceConfig())
    button = ptt_button_mask(1)
    assert ptt.on_packet(_packet(button), now_s=0.0) is not None
    reset = ptt.reset_session()
    assert reset is not None
    assert (reset.kind, reset.source) == (PttEventKind.END, "session")
    assert ptt.pressed is False
    assert ptt.on_packet(_packet(button), now_s=1.0) is not None


def test_session_uid_change_closes_the_previous_session() -> None:
    ptt = PushToTalk(VoiceConfig())
    button = ptt_button_mask(1)
    assert ptt.on_packet(_packet(button, session_uid=1), now_s=0.0) is not None
    changed = ptt.on_packet(_packet(button, session_uid=2), now_s=2.0)
    assert changed is not None
    assert (changed.kind, changed.source) == (PttEventKind.END, "session")
    assert ptt.pressed is False
    assert ptt.on_packet(_packet(button, session_uid=2), now_s=2.1) is not None


def test_release_bounce_after_long_hold_still_waits_for_debounce() -> None:
    ptt = PushToTalk(VoiceConfig(), debounce_s=0.05)
    button = ptt_button_mask(1)
    assert ptt.on_packet(_packet(button), now_s=0.0) is not None
    assert ptt.on_packet(_packet(0), now_s=1.0) is None
    assert ptt.on_packet(_packet(button), now_s=1.01) is None
    assert ptt.pressed is True
    assert ptt.on_packet(_packet(0), now_s=3.0) is None
    event = ptt.tick(3.06)
    assert event is not None
    assert event.kind == PttEventKind.END


def test_first_press_after_session_change_is_not_lost() -> None:
    ptt = PushToTalk(VoiceConfig())
    button = ptt_button_mask(1)
    assert ptt.on_packet(_packet(0, session_uid=1), now_s=0.0) is None
    start = ptt.on_packet(_packet(button, session_uid=2), now_s=1.0)
    assert start is not None
    assert (start.kind, start.source, start.now_s) == (PttEventKind.START, "udp", 1.0)


def test_session_change_is_seen_on_non_event_packets() -> None:
    ptt = PushToTalk(VoiceConfig())
    button = ptt_button_mask(1)
    assert ptt.on_packet(_packet(button, session_uid=1), now_s=0.0) is not None
    header = PacketHeader(2025, 25, 1, 26, 1, 3, 2, 0.0, 0, 0, 0, 255)
    other = cast(Any, SimpleNamespace(header=header))
    event = ptt.on_packet(other, now_s=1.0)
    assert event is not None
    assert (event.kind, event.source) == (PttEventKind.END, "session")
    assert ptt.pressed is False


def test_on_key_updates_the_session_reset_timestamp() -> None:
    ptt = PushToTalk(VoiceConfig())
    assert ptt.on_key(True, now_s=5.0) is not None
    reset = ptt.reset_session()
    assert reset is not None
    assert reset.now_s == 5.0


def test_ptt_event_is_immutable_and_validated() -> None:
    event = PttEvent(PttEventKind.START, 1.0)
    with pytest.raises(FrozenInstanceError):
        event.now_s = 2.0  # type: ignore[misc]
    with pytest.raises(ValueError):
        PttEvent("start", 1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PttEvent(PttEventKind.START, float("nan"))
    with pytest.raises(ValueError):
        PttEvent(PttEventKind.START, 1.0, " ")
