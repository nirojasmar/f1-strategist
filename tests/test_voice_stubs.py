"""Stubs de voz de las sesiones: desactivados y sin efectos hasta V8."""

from __future__ import annotations

from f1_strategist.playback import PlaybackSession
from f1_strategist.ports import SessionPort
from f1_strategist.session import CaptureSession
from f1_strategist.voice.types import VoiceState


def _assert_disabled(session: CaptureSession | PlaybackSession) -> None:
    # Comprobación estructural: el stub debe satisfacer el protocolo SessionPort.
    port: SessionPort = session
    assert port.voice_snapshot().state is VoiceState.DISABLED

    port.set_voice(mute=True, volume=0.5, rate=1.5)

    snapshot = port.voice_snapshot()
    assert snapshot.state is VoiceState.DISABLED
    assert snapshot.muted is False
    assert snapshot.volume == 1.0
    assert snapshot.rate == 1.0


def test_capture_session_voice_stubs_are_disabled() -> None:
    _assert_disabled(CaptureSession.__new__(CaptureSession))


def test_playback_session_voice_stubs_are_disabled() -> None:
    _assert_disabled(PlaybackSession.__new__(PlaybackSession))
