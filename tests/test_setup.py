import httpx
import pytest

from app.config import load_settings
from tests.servers import running_server


def test_health_is_ok_when_postgres_is_reachable(gateway_url):
    response = httpx.get(f"{gateway_url}/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_is_503_when_postgres_is_unreachable():
    nothing_listens_here = "postgresql://gateway:gateway@127.0.0.1:1/gateway"

    with running_server("app.main:app", 8101, {"DATABASE_URL": nothing_listens_here}) as url:
        response = httpx.get(f"{url}/health", timeout=10.0)

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_echo_stub_follows_the_tool_contract(stubs_url):
    response = httpx.post(f"{stubs_url}/echo", json={"input": {"message": "hello"}})

    assert response.status_code == 200
    assert response.json() == {"output": {"message": "hello"}}


def test_settings_come_from_environment_variables(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@example.test:5432/db")
    monkeypatch.setenv("TOOL_TIMEOUT_SECONDS", "1.5")
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "7")
    monkeypatch.setenv("RETRY_BASE_DELAY_SECONDS", "0.1")
    monkeypatch.setenv("RETRY_MAX_DELAY_SECONDS", "2")
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "25")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "2")

    settings = load_settings()

    assert settings.database_url == "postgresql://user:secret@example.test:5432/db"
    assert settings.tool_timeout_seconds == 1.5
    assert settings.retry_max_attempts == 7
    assert (settings.retry_base_delay_seconds, settings.retry_max_delay_seconds) == (0.1, 2.0)
    assert settings.rate_limit_per_minute == 25
    assert settings.rate_limit_window_seconds == 2.0


def test_settings_have_defaults_except_the_database_address(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@example.test:5432/db")
    for name in ("TOOL_TIMEOUT_SECONDS", "RETRY_MAX_ATTEMPTS", "RATE_LIMIT_PER_MINUTE", "RATE_LIMIT_WINDOW_SECONDS"):
        monkeypatch.delenv(name, raising=False)

    settings = load_settings()

    assert settings.tool_timeout_seconds == 5.0
    assert settings.retry_max_attempts == 3
    assert settings.rate_limit_per_minute == 10
    assert settings.rate_limit_window_seconds == 60.0


@pytest.mark.parametrize(
    ("name", "value"),
    [("RATE_LIMIT_PER_MINUTE", "0"), ("RATE_LIMIT_WINDOW_SECONDS", "0"), ("RETRY_MAX_ATTEMPTS", "0")],
)
def test_a_setting_that_would_switch_a_protection_off_is_refused(monkeypatch, name, value):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@example.test:5432/db")
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError):
        load_settings()
