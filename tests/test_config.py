from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from f1_strategist.config import (
    ApiConfig,
    AppConfig,
    ConfigError,
    MetricsConfig,
    SampleThresholds,
    apply_overrides,
    load_config,
)


def test_defaults_are_loopback_and_standard_port() -> None:
    cfg = AppConfig()
    assert cfg.telemetry.listen_address == "127.0.0.1"
    assert cfg.telemetry.listen_port == 20777
    assert cfg.telemetry.is_loopback_only
    assert cfg.capture.enabled
    assert cfg.metrics.publish_interval_s == 0.5
    assert cfg.metrics.history_max_laps == 100
    assert cfg.metrics.pace_window_laps == 5
    assert cfg.metrics.fuel_window_laps == 5
    assert cfg.metrics.min_samples_low == 3
    assert cfg.metrics.min_samples_ok == 5
    assert cfg.metrics.thresholds("fuel") == (2, 3)
    assert cfg.metrics.thresholds("pace") == (3, 5)
    assert cfg.metrics.thresholds("tyres") == (3, 5)
    assert cfg.metrics.traffic_gap_s == 1.0
    assert cfg.metrics.traffic_lap_fraction == 0.5
    assert cfg.metrics.gap_trend_window_s == 10.0
    assert cfg.metrics.damage_change_threshold_pct == 5
    assert cfg.metrics.fuel_effect_s_per_kg is None
    assert cfg.metrics.tyre_wear_limit_pct is None
    assert cfg.metrics.ers_capacity_joules is None


def test_load_toml(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[telemetry]\nlisten_address = "0.0.0.0"\nallowed_sources = ["192.168.1.20"]\n'
        "[capture]\nenabled = false\n"
        "[metrics]\npublish_interval_s = 0.25\nhistory_max_laps = 80\n"
        "pace_window_laps = 4\nfuel_window_laps = 3\nmin_samples_low = 2\n"
        "min_samples_ok = 4\ntraffic_gap_s = 1.2\ntraffic_lap_fraction = 0.4\n"
        "gap_trend_window_s = 8.0\ndamage_change_threshold_pct = 7\n"
        "fuel_effect_s_per_kg = 0.02\ntyre_wear_limit_pct = 75\n"
        "ers_capacity_joules = 4000000\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert not cfg.telemetry.is_loopback_only
    assert cfg.telemetry.allowed_sources == ["192.168.1.20"]
    assert not cfg.capture.enabled
    assert cfg.metrics.publish_interval_s == 0.25
    assert cfg.metrics.history_max_laps == 80
    assert cfg.metrics.pace_window_laps == 4
    assert cfg.metrics.fuel_window_laps == 3
    assert cfg.metrics.min_samples_low == 2
    assert cfg.metrics.min_samples_ok == 4
    assert cfg.metrics.traffic_gap_s == 1.2
    assert cfg.metrics.traffic_lap_fraction == 0.4
    assert cfg.metrics.gap_trend_window_s == 8.0
    assert cfg.metrics.damage_change_threshold_pct == 7
    assert cfg.metrics.fuel_effect_s_per_kg == 0.02
    assert cfg.metrics.tyre_wear_limit_pct == 75
    assert cfg.metrics.ers_capacity_joules == 4000000


def test_family_thresholds_override_only_the_selected_family(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "[metrics]\npace_window_laps = 4\n[metrics.min_samples.pace]\nlow = 2\nok = 4\n",
        encoding="utf-8",
    )

    metrics = load_config(path).metrics

    assert metrics.thresholds("pace") == (2, 4)
    assert metrics.thresholds("fuel") == (2, 3)
    assert metrics.thresholds("tyres") == (3, 5)


def test_example_config_loads_with_family_defaults() -> None:
    config = load_config(Path(__file__).parents[1] / "config" / "config.example.toml")

    assert config.metrics.thresholds("fuel") == (2, 3)
    assert config.metrics.thresholds("pace") == (3, 5)


def test_thresholds_rejects_unknown_family() -> None:
    with pytest.raises(ValueError, match="unknown"):
        MetricsConfig().thresholds("unknown")


def test_sample_thresholds_are_immutable() -> None:
    thresholds = SampleThresholds(low=2, ok=3)
    field = "low"

    with pytest.raises(ValidationError):
        setattr(thresholds, field, 3)


def test_optional_metrics_parameters_accept_none() -> None:
    cfg = MetricsConfig(
        fuel_effect_s_per_kg=None,
        tyre_wear_limit_pct=None,
        ers_capacity_joules=None,
    )

    assert cfg.fuel_effect_s_per_kg is None
    assert cfg.tyre_wear_limit_pct is None
    assert cfg.ers_capacity_joules is None


@pytest.mark.parametrize(
    "toml",
    [
        '[telemetry]\nlisten_address = "no-es-ip"\n',
        "[telemetry]\nlisten_port = 70000\n",
        '[telemetry]\nallowed_sources = ["999.1.1.1"]\n',
        "[telemetry]\nclave_desconocida = 1\n",
        "[metrics]\nclave_desconocida = 1\n",
        "[metrics]\npublish_interval_s = 0\n",
        "[metrics]\nhistory_max_laps = 0\n",
        "[metrics]\npace_window_laps = 0\n",
        "[metrics]\nfuel_window_laps = -1\n",
        "[metrics]\nmin_samples_low = 0\n",
        "[metrics]\nmin_samples_ok = 2\nmin_samples_low = 3\n",
        "[metrics.min_samples.fuel]\nlow = 3\nok = 2\n",
        "[metrics.min_samples.fuell]\nlow = 2\nok = 3\n",
        "[metrics.min_samples.fuel]\nlow = 2\n",
        "[metrics.min_samples.fuel]\nok = 3\n",
        "[metrics.min_samples.fuel]\nlow = 0\nok = 3\n",
        "[metrics.min_samples.fuel]\nlow = 2\nok = 3\nextra = 1\n",
        "[metrics]\ntraffic_gap_s = -0.1\n",
        "[metrics]\ntraffic_lap_fraction = 1.1\n",
        "[metrics]\ngap_trend_window_s = -1\n",
        "[metrics]\ndamage_change_threshold_pct = 101\n",
        "[metrics]\nfuel_effect_s_per_kg = -0.1\n",
        "[metrics]\ntyre_wear_limit_pct = -1\n",
        "[metrics]\ners_capacity_joules = 0\n",
        "[metrics]\npublish_interval_s = inf\n",
        "[metrics]\npublish_interval_s = nan\n",
        "[metrics]\ngap_trend_window_s = inf\n",
        "[metrics]\ners_capacity_joules = inf\n",
        "[metrics]\nhistory_max_laps = 101\n",
        "[metrics]\npace_window_laps = 4\n",
        "[metrics]\nfuel_window_laps = 2\n",
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, toml: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(toml, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "no-existe.toml")


def test_overrides_are_validated() -> None:
    cfg = apply_overrides(AppConfig(), listen_address="0.0.0.0", listen_port=30000)
    assert cfg.telemetry.listen_port == 30000
    with pytest.raises(ConfigError):
        apply_overrides(AppConfig(), listen_address="basura")


def test_voice_api_and_new_pilot_parameters_default_off() -> None:
    cfg = AppConfig()

    assert cfg.voice.enabled is False
    assert cfg.voice.language == "es"
    assert cfg.voice.volume == 1.0
    assert cfg.voice.rate == 1.0
    assert cfg.voice.ptt_udp_action == 1
    assert cfg.voice.speak_informational is False
    assert cfg.api.enabled is False
    assert cfg.api.host == "127.0.0.1"
    assert cfg.api.port == 8765
    assert cfg.api.token is None
    assert cfg.api.state_hz == 10
    assert cfg.agent.mute_keeps_critical is True
    assert cfg.pilot.mandatory_rule_min_laps == 6
    assert cfg.pilot.catch_horizon_laps == 5


def test_voice_and_api_sections_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("F1_API_TOKEN", raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        "[voice]\nenabled = true\nvolume = 0.5\nrate = 1.5\nptt_udp_action = 12\n"
        "speak_informational = true\n"
        '[api]\nenabled = true\nhost = "0.0.0.0"\nport = 9000\n'
        'token = "secret-token"\nstate_hz = 20\nmax_clients = 2\n',
        encoding="utf-8",
    )

    cfg = load_config(path)

    assert cfg.voice.enabled is True
    assert cfg.voice.volume == 0.5
    assert cfg.voice.rate == 1.5
    assert cfg.voice.ptt_udp_action == 12
    assert cfg.voice.speak_informational is True
    assert cfg.api.enabled is True
    assert cfg.api.port == 9000
    assert cfg.api.state_hz == 20
    assert cfg.api.max_clients == 2
    assert cfg.api.resolved_token == "secret-token"


def test_non_loopback_api_requires_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("F1_API_TOKEN", raising=False)
    path = tmp_path / "config.toml"
    path.write_text('[api]\nhost = "0.0.0.0"\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="api.token"):
        load_config(path)


def test_api_token_can_come_from_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("F1_API_TOKEN", "env-token")
    path = tmp_path / "config.toml"
    path.write_text('[api]\nhost = "192.168.1.5"\n', encoding="utf-8")

    assert load_config(path).api.resolved_token == "env-token"


def test_blank_api_token_from_env_is_rejected_off_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("F1_API_TOKEN", "   ")
    path = tmp_path / "config.toml"
    path.write_text('[api]\nhost = "0.0.0.0"\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="api.token"):
        load_config(path)


def test_api_token_never_appears_in_representations() -> None:
    cfg = AppConfig(api=ApiConfig(token=SecretStr("api-secret-value")))

    assert "api-secret-value" not in repr(cfg)
    assert "api-secret-value" not in repr(cfg.api)
    assert "api-secret-value" not in str(cfg.model_dump())
    assert "api-secret-value" not in cfg.model_dump_json()


@pytest.mark.parametrize(
    "toml",
    [
        "[voice]\nptt_udp_action = 0\n",
        "[voice]\nptt_udp_action = 13\n",
        "[voice]\nvolume = -0.1\n",
        "[voice]\nvolume = 1.1\n",
        "[voice]\nrate = 0.4\n",
        "[voice]\nrate = 2.1\n",
        "[voice]\ninterrupt_ms = 0\n",
        "[voice]\nmax_age_s = 0\n",
        "[voice]\nmax_utterance_s = 0\n",
        "[voice]\nmin_stt_confidence = -0.1\n",
        "[voice]\nconfirm_below = 1.1\n",
        "[voice]\nmin_stt_confidence = 0.9\nconfirm_below = 0.5\n",
        "[voice]\nno_speech_threshold = -0.1\n",
        "[voice]\nno_speech_threshold = 1.1\n",
        "[voice]\nclave_desconocida = 1\n",
        '[api]\nhost = "no-es-ip"\n',
        '[api]\nhost = "0.0.0.0"\ntoken = "   "\n',
        "[api]\nport = 70000\n",
        "[api]\nstate_hz = 9\n",
        "[api]\nstate_hz = 21\n",
        "[api]\nmax_clients = 0\n",
        "[api]\nclient_queue = 0\n",
        "[api]\nclave_desconocida = 1\n",
    ],
)
def test_invalid_voice_and_api_config_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str
) -> None:
    monkeypatch.delenv("F1_API_TOKEN", raising=False)
    path = tmp_path / "config.toml"
    path.write_text(toml, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)
