"""FastAPI's own OpenTelemetry stays off, whatever the environment asks of it (server/app.py, TELEMETRY_OFF:
no_telemetry.FASTAPI_TELEMETRY_OFF)."""

import pytest
from starlette.testclient import TestClient

from datoolkit.no_telemetry import FASTAPI_TELEMETRY_OFF
from datoolkit.server.app import TELEMETRY_OFF, create_app


def _providers() -> tuple[str, str, str]:
    """The kinds of OpenTelemetry's three global providers: the API's no-op ones, as no_telemetry.seal() pins
    them when the package is imported (proxies before that)."""
    from opentelemetry import _logs, metrics, trace

    return (type(trace.get_tracer_provider()).__name__, type(metrics.get_meter_provider()).__name__,
            type(_logs.get_logger_provider()).__name__)


def test_the_servers_set_up_no_telemetry_when_the_environment_asks_for_it(tmp_path, monkeypatch):
    """FastAPI set up OTLP exporters from the environment when FASTAPI_OTEL_AUTO_CONFIGURE was true
    (by default in 0.142): with the OpenTelemetry SDK installed, the requests the window and the phone
    make went as spans to the endpoint named, plain http included; without it 0.142.0 didn't start.
    Here the environment asks for all of it, at an endpoint on this machine: the server starts and
    answers, and nothing is set up to trace, measure or log anything."""
    for name, value in {"FASTAPI_OTEL_AUTO_CONFIGURE": "true", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
                        "OTEL_TRACES_EXPORTER": "otlp", "OTEL_METRICS_EXPORTER": "otlp",
                        "OTEL_LOGS_EXPORTER": "otlp"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    before = _providers()
    assert all(kind.lstrip("_").startswith(("Proxy", "NoOp")) for kind in before), before

    def make(emit):
        from datoolkit.config import Config
        from datoolkit.engine import Engine
        return Engine(Config(), emit, tmp_path / "rt", save_config=lambda c: None)

    app = create_app("tok", make, companion_dir=tmp_path / "companion")
    with TestClient(app) as client:              # its lifespan ran: where FastAPI sets exporters up
        assert client.get("/api/state", headers={"X-Token": "tok"}).status_code == 200
        assert client.get("/api/state").status_code == 403
    assert _providers() == before
    assert TELEMETRY_OFF is FASTAPI_TELEMETRY_OFF and set(TELEMETRY_OFF.values()) == {False}
    for each in (app, app.state.companion.app):
        config = getattr(each, "_telemetry", None)          # FastAPI 0.142 and later
        if config is None:
            pytest.skip("this FastAPI has no telemetry of its own")
        assert {key: config[key] for key in TELEMETRY_OFF} == TELEMETRY_OFF
