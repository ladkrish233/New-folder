from pathlib import Path

from traceviewer.config import Config, load_config


def test_default_listen_addresses():
    config = load_config(env={})
    assert config.otlp_listen_addr == ":4318"
    assert config.ui_listen_addr == ":8080"


def test_env_overrides_listen_addresses():
    config = load_config(
        env={"OTLP_LISTEN_ADDR": "0.0.0.0:4317", "UI_LISTEN_ADDR": "127.0.0.1:9000"}
    )
    assert config.otlp_listen_addr == "0.0.0.0:4317"
    assert config.ui_listen_addr == "127.0.0.1:9000"


def test_db_path_env_override():
    config = load_config(env={"DB_PATH": "/tmp/custom.db"})
    assert config.db_path == "/tmp/custom.db"


def test_default_db_path_falls_back_to_writable_location():
    config = load_config(env={})
    parent = Path(config.db_path).parent
    assert parent.exists() or _can_create(parent)


def test_retention_and_max_bytes_default_to_none():
    config = load_config(env={})
    assert config.retention_days is None
    assert config.max_bytes is None


def test_retention_and_max_bytes_parsed_as_ints():
    config = load_config(env={"RETENTION_DAYS": "7", "MAX_BYTES": "1048576"})
    assert config.retention_days == 7
    assert config.max_bytes == 1048576


def test_invalid_int_raises():
    import pytest

    with pytest.raises(ValueError):
        load_config(env={"RETENTION_DAYS": "not-a-number"})


def test_healthz_path_defaults_to_8080_port():
    config = load_config(env={})
    assert config.ui_host == "127.0.0.1"
    assert config.ui_port == 8080
    assert config.otlp_host == "127.0.0.1"
    assert config.otlp_port == 4318


def test_config_is_dataclass():
    assert isinstance(load_config(env={}), Config)


def _can_create(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        return True
    except OSError:
        return False
