"""Registro de voz en SQLite (esquema v12): migración, ida y vuelta y privacidad."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from f1_strategist.config import RecordingConfig
from f1_strategist.fingerprint import compute_voice_fingerprint
from f1_strategist.recorder import SessionRecorder
from f1_strategist.store import (
    MIGRATIONS,
    SCHEMA_VERSION,
    SessionInfo,
    SessionStore,
    SpeechEventRecord,
    StoredSpeechEvent,
    StoredVoiceUtterance,
    VoiceUtteranceRecord,
    apply_migrations,
)
from tests.test_recorder import _BlockingStore, _history, _metrics, _session_id, _snapshot
from tests.test_recorder import _wait_until as wait_until


def _session(**overrides: object) -> SessionInfo:
    values: dict[str, object] = {
        "session_uid": 0xF125,
        "source": "live",
        "started_at_utc": "2026-11-05T10:00:00Z",
        "track": "monza",
        "session_type": "race",
    }
    values.update(overrides)
    return SessionInfo(**values)  # type: ignore[arg-type]


def _utterance(utterance_id: str = "u-1", **overrides: object) -> VoiceUtteranceRecord:
    values: dict[str, object] = {
        "utterance_id": utterance_id,
        "confidence": 0.92,
        "duration_s": 1.4,
        "stt_s": 0.35,
        "language": "es",
        "text": "¿Cuánto combustible queda?",
        "action": "ask",
        "query_id": "q-1",
    }
    values.update(overrides)
    return VoiceUtteranceRecord(**values)  # type: ignore[arg-type]


def _speech(speech_id: str = "s-1", **overrides: object) -> SpeechEventRecord:
    values: dict[str, object] = {
        "speech_id": speech_id,
        "priority": "answer",
        "outcome": "spoken",
        "first_audio_s": 0.18,
        "total_s": 1.2,
        "alert_id": "alert-1",
        "query_id": "q-1",
    }
    values.update(overrides)
    return SpeechEventRecord(**values)  # type: ignore[arg-type]


def _stored_utterance(seq: int = 1, **overrides: object) -> StoredVoiceUtterance:
    values: dict[str, object] = {
        "seq": seq,
        "t_sim_s": 12.5,
        "utterance_id": "u-1",
        "confidence": 0.92,
        "duration_s": 1.4,
        "stt_s": 0.35,
        "language": "es",
        "text": "¿Cuánto combustible queda?",
        "action": "ask",
        "query_id": "q-1",
    }
    values.update(overrides)
    return StoredVoiceUtterance(**values)  # type: ignore[arg-type]


def _stored_speech(seq: int = 1, **overrides: object) -> StoredSpeechEvent:
    values: dict[str, object] = {
        "seq": seq,
        "t_sim_s": 13.0,
        "speech_id": "s-1",
        "priority": "answer",
        "outcome": "spoken",
        "first_audio_s": 0.18,
        "total_s": 1.2,
        "alert_id": "alert-1",
        "query_id": "q-1",
    }
    values.update(overrides)
    return StoredSpeechEvent(**values)  # type: ignore[arg-type]


def test_v11_database_migrates_to_voice_schema_without_losing_data(tmp_path: Path) -> None:
    path = tmp_path / "v11.db"
    connection = sqlite3.connect(path)
    try:
        apply_migrations(connection, MIGRATIONS[:-1])
        connection.execute(
            "INSERT INTO sessions (session_uid, source, started_at_utc, pilot_fingerprint) "
            "VALUES ('123', 'live', '2026-11-05T10:00:00Z', ?)",
            ("p" * 64,),
        )
        connection.commit()
    finally:
        connection.close()

    with SessionStore.open(path) as store:
        session = store.get_session(1)
        assert session is not None
        assert session.pilot_fingerprint == "p" * 64
        assert session.voice_fingerprint is None
        assert list(store.iter_voice_utterances(1)) == []
        assert list(store.iter_speech_events(1)) == []
        assert store.connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        tables = {
            str(row[0])
            for row in store.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"voice_utterances", "speech_events"} <= tables


def test_voice_utterances_round_trip_and_rewrite_without_duplicates(tmp_path: Path) -> None:
    with SessionStore.open(tmp_path / "sessions.db") as store:
        session_id = store.create_session(_session())
        store.add_voice_utterances(session_id, [_stored_utterance(), _stored_utterance(2)])
        store.add_voice_utterances(
            session_id,
            [_stored_utterance(text="Sin datos de combustible.", action="answer")],
        )

        rows = list(store.iter_voice_utterances(session_id))
        assert [row.seq for row in rows] == [1, 2]
        assert rows[0].text == "Sin datos de combustible."
        assert rows[0].action == "answer"
        assert rows[0].query_id == "q-1"
        assert rows[0].confidence == 0.92
        assert rows[1].utterance_id == "u-1"


def test_speech_events_round_trip_and_rewrite_without_duplicates(tmp_path: Path) -> None:
    with SessionStore.open(tmp_path / "sessions.db") as store:
        session_id = store.create_session(_session())
        store.add_speech_events(session_id, [_stored_speech(), _stored_speech(2)])
        store.add_speech_events(
            session_id,
            [_stored_speech(outcome="failed", error="synthesizer unavailable", alert_id=None)],
        )

        rows = list(store.iter_speech_events(session_id))
        assert [row.seq for row in rows] == [1, 2]
        assert rows[0].outcome == "failed"
        assert rows[0].error == "synthesizer unavailable"
        assert rows[0].alert_id is None
        assert rows[0].priority == "answer"
        assert rows[0].first_audio_s == 0.18


def test_offline_recorder_writes_voice_rows_and_reingest_has_no_duplicates(
    tmp_path: Path,
) -> None:
    with SessionStore.open(tmp_path / "sessions.db") as store:
        recorder = SessionRecorder(
            store,
            RecordingConfig(batch_size=1, flush_interval_s=0.01),
            source="ingest",
            voice_deterministic=True,
        )
        recorder.observe(1.0, 1.0, _snapshot(), _metrics(), _history())
        recorder.record_voice((_utterance(),), (_speech(),), 12.5)
        recorder.record_voice((_utterance("u-2", query_id=None),), (), 13.0)
        recorder.stop()
        session_id = _session_id(recorder)

        session = store.get_session(session_id)
        assert session is not None
        assert session.source == "ingest"
        assert session.voice_fingerprint is not None
        assert len(session.voice_fingerprint) == 64

        utterances = list(store.iter_voice_utterances(session_id))
        events = list(store.iter_speech_events(session_id))
        assert [row.seq for row in utterances] == [1, 2]
        assert [row.utterance_id for row in utterances] == ["u-1", "u-2"]
        assert utterances[1].text == "¿Cuánto combustible queda?"
        assert [row.seq for row in events] == [1]

        # Reingesta idempotente: la misma secuencia se reescribe, no se duplica.
        store.add_voice_utterances(session_id, utterances)
        store.add_speech_events(session_id, events)
        assert len(list(store.iter_voice_utterances(session_id))) == 2
        assert len(list(store.iter_speech_events(session_id))) == 1


def test_voice_fingerprint_ignores_ids_times_and_latencies() -> None:
    first = _stored_utterance(seq=1, t_sim_s=1.0, utterance_id="u-1", stt_s=0.1)
    second = _stored_utterance(seq=9, t_sim_s=99.0, utterance_id="u-9", stt_s=2.5)
    assert compute_voice_fingerprint((first,)) == compute_voice_fingerprint((second,))
    assert compute_voice_fingerprint((first,)) != compute_voice_fingerprint(
        (_stored_utterance(text="Otra pregunta."),)
    )


def test_recorder_hides_recognized_text_when_text_recording_is_disabled(
    tmp_path: Path,
) -> None:
    with SessionStore.open(tmp_path / "sessions.db") as store:
        recorder = SessionRecorder(
            store,
            RecordingConfig(batch_size=1, flush_interval_s=0.01),
            pilot_record_text=False,
        )
        recorder.observe(1.0, 1.0, _snapshot(), _metrics(), _history())
        recorder.record_voice((_utterance(),), (_speech(),), 12.5)
        recorder.stop()
        session_id = _session_id(recorder)

        utterances = list(store.iter_voice_utterances(session_id))
        assert len(utterances) == 1
        assert utterances[0].text is None
        assert utterances[0].query_id == "q-1"
        session = store.get_session(session_id)
        assert session is not None
        # Sin voz determinista no se publica una huella que no se puede reproducir.
        assert session.voice_fingerprint is None


def test_store_does_not_persist_audio_or_secrets(tmp_path: Path) -> None:
    with SessionStore.open(tmp_path / "sessions.db") as store:
        session_id = store.create_session(_session())
        store.add_voice_utterances(session_id, [_stored_utterance()])
        columns = {
            str(row["name"])
            for row in store.connection.execute("PRAGMA table_info(voice_utterances)")
        }
        assert "audio" not in columns
        assert "audio_blob" not in columns
        assert "token" not in columns
        raw = store.connection.execute(
            "SELECT text, action, query_id FROM voice_utterances WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        assert raw is not None
        assert "secret" not in str(tuple(raw))


def test_record_voice_drops_without_advancing_sequences_when_queue_is_full() -> None:
    store = _BlockingStore()
    recorder = SessionRecorder(
        store, RecordingConfig(queue_size=1, batch_size=1, flush_interval_s=0.01)
    )
    try:
        recorder.observe(1.0, 1.0, _snapshot(), _metrics(), _history())
        assert store.transaction_entered.wait(timeout=3.0)
        recorder.record_voice((_utterance("u-1"),), (), 1.0)
        recorder.record_voice((_utterance("u-2"),), (), 2.0)
        assert recorder.dropped_batches > 0
        assert recorder.incomplete
        store.release_transaction.set()
        wait_until(lambda: bool(store.voice_utterances))
        recorder.record_voice((_utterance("u-3"),), (), 3.0)
    finally:
        store.release_transaction.set()
        recorder.stop()

    assert [row.utterance_id for _, row in store.voice_utterances] == ["u-1", "u-3"]
    assert [row.seq for _, row in store.voice_utterances] == [1, 2]


def test_ingest_capture_records_voice_and_reingest_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from f1_strategist.config import AppConfig
    from f1_strategist.recorder import ingest_capture
    from tests.test_recorder import _capture

    path = _capture(tmp_path, monkeypatch)

    with SessionStore.open(tmp_path / "sessions.db") as store:
        first = ingest_capture(
            path,
            store,
            AppConfig(),
            voice_utterances=((12.5, _utterance()),),
            speech_events=((12.5, _speech()),),
            voice_deterministic=True,
        )
        session = store.get_session(first.session_id)
        assert session is not None
        assert session.voice_fingerprint is not None
        assert len(session.voice_fingerprint) == 64
        utterances = list(store.iter_voice_utterances(first.session_id))
        events = list(store.iter_speech_events(first.session_id))
        assert len(utterances) == 1
        assert len(events) == 1

        second = ingest_capture(
            path,
            store,
            AppConfig(),
            voice_utterances=((12.5, _utterance()),),
            speech_events=((12.5, _speech()),),
            voice_deterministic=True,
        )

        assert second.skipped
        assert list(store.iter_voice_utterances(second.session_id)) == utterances
        assert list(store.iter_speech_events(second.session_id)) == events
