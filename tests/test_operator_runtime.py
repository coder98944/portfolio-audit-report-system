import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.error import URLError

import pytest
from fastapi.testclient import TestClient

from audit_system.operator_runtime import (
    LOOPBACK_HOST,
    MANUAL_BROWSER_EXIT_CODE,
    InstanceState,
    OperatorRuntimeError,
    OperatorRuntimeSettings,
    default_runtime_settings,
    launch_operator_experience,
    main,
    probe_operator_instance,
    run_operator_server,
)
from audit_system.operator_web import OperatorWebSettings, create_operator_app
from audit_system.reporting_operations import ReportingOperations


def test_new_runtime_uses_managed_root_loopback_and_opens_browser(tmp_path: Path) -> None:
    calls: dict[str, object] = {}

    def run_server(app, *, host: str, port: int, on_ready) -> None:
        calls["app"] = app
        calls["host"] = host
        calls["port"] = port
        on_ready()

    result = launch_operator_experience(
        OperatorRuntimeSettings(
            managed_root=tmp_path / "managed",
            staging_root=tmp_path / "staging",
            max_upload_bytes=1024,
            port=8765,
        ),
        probe_instance=lambda _url: InstanceState.AVAILABLE,
        run_server=run_server,
        open_browser=lambda url: calls.setdefault("browser_url", url),
    )

    assert result == "started"
    assert calls["host"] == LOOPBACK_HOST == "127.0.0.1"
    assert calls["port"] == 8765
    assert calls["browser_url"] == "http://127.0.0.1:8765/audits/new"
    assert (tmp_path / "managed").is_dir()
    assert (tmp_path / "staging").is_dir()


def test_new_runtime_passes_configured_bind_host_to_server_runner(tmp_path: Path) -> None:
    calls: dict[str, object] = {}

    def run_server(_app, *, host: str, port: int, on_ready) -> None:
        calls.update(host=host, port=port)
        on_ready()

    def probe_instance(base_url: str) -> InstanceState:
        calls["probe_url"] = base_url
        return InstanceState.AVAILABLE

    result = launch_operator_experience(
        OperatorRuntimeSettings(
            managed_root=tmp_path / "managed",
            staging_root=tmp_path / "staging",
            max_upload_bytes=1024,
            host="0.0.0.0",
        ),
        probe_instance=probe_instance,
        run_server=run_server,
        open_browser=lambda url: calls.setdefault("browser_url", url),
    )

    assert result == "started"
    assert calls["host"] == "0.0.0.0"
    assert calls["probe_url"] == "http://127.0.0.1:8765"
    assert calls["browser_url"] == "http://127.0.0.1:8765/audits/new"


def test_new_runtime_stays_active_and_offers_manual_url_when_browser_returns_false(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []

    def run_server(_app, *, host: str, port: int, on_ready) -> None:
        calls.append(f"server:{host}:{port}")
        on_ready()
        calls.append("server:still-active")

    result = launch_operator_experience(
        OperatorRuntimeSettings(
            managed_root=tmp_path / "managed",
            staging_root=tmp_path / "staging",
            max_upload_bytes=1024,
            port=54321,
        ),
        probe_instance=lambda _url: InstanceState.AVAILABLE,
        run_server=run_server,
        open_browser=lambda _url: False,
    )

    assert result == "started"
    assert calls == ["server:127.0.0.1:54321", "server:still-active"]
    notice = capsys.readouterr().out.strip()
    assert notice == (
        "No fue posible abrir el navegador automáticamente. "
        "Abra http://127.0.0.1:54321/audits/new en su navegador."
    )
    assert "Traceback" not in notice
    assert "storage" not in notice


def test_new_runtime_catches_browser_exception_and_keeps_safe_manual_url_visible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server_continued = False

    def run_server(_app, *, host: str, port: int, on_ready) -> None:
        nonlocal server_continued
        on_ready()
        server_continued = True

    result = launch_operator_experience(
        OperatorRuntimeSettings(tmp_path / "managed", tmp_path / "staging", 1024),
        probe_instance=lambda _url: InstanceState.AVAILABLE,
        run_server=run_server,
        open_browser=lambda _url: (_ for _ in ()).throw(RuntimeError("C:/private/browser/profile")),
    )

    assert result == "started"
    assert server_continued is True
    notice = capsys.readouterr().out.strip()
    assert notice.endswith("Abra http://127.0.0.1:8765/audits/new en su navegador.")
    assert "private" not in notice
    assert "RuntimeError" not in notice
    assert "Traceback" not in notice


def test_runtime_reuses_only_an_identified_operator_instance(tmp_path: Path) -> None:
    opened: list[str] = []

    result = launch_operator_experience(
        OperatorRuntimeSettings(tmp_path / "managed", tmp_path / "staging", 1024),
        probe_instance=lambda _url: InstanceState.OPERATOR,
        run_server=lambda *_args, **_kwargs: pytest.fail("server must not start"),
        open_browser=lambda url: not opened.append(url),
    )

    assert result == "reused"
    assert opened == ["http://127.0.0.1:8765/audits/new"]


@pytest.mark.parametrize(
    "open_browser",
    [
        lambda _url: False,
        lambda _url: (_ for _ in ()).throw(RuntimeError("C:/private/browser/profile")),
    ],
)
def test_runtime_reuses_owned_instance_when_browser_requires_manual_open(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    open_browser,
) -> None:
    result = launch_operator_experience(
        OperatorRuntimeSettings(tmp_path / "managed", tmp_path / "staging", 1024),
        probe_instance=lambda _url: InstanceState.OPERATOR,
        run_server=lambda *_args, **_kwargs: pytest.fail("server must not start"),
        open_browser=open_browser,
    )

    assert result == "reused-manual"
    notice = capsys.readouterr().out.strip()
    assert notice == (
        "No fue posible abrir el navegador automáticamente. "
        "Abra http://127.0.0.1:8765/audits/new en su navegador."
    )
    assert "private" not in notice
    assert "Traceback" not in notice


def test_runtime_refuses_a_port_owned_by_another_application(tmp_path: Path) -> None:
    with pytest.raises(OperatorRuntimeError, match="otra aplicación"):
        launch_operator_experience(
            OperatorRuntimeSettings(tmp_path / "managed", tmp_path / "staging", 1024),
            probe_instance=lambda _url: InstanceState.OCCUPIED,
            run_server=lambda *_args, **_kwargs: pytest.fail("server must not start"),
            open_browser=lambda _url: pytest.fail("browser must not open"),
        )

    assert not (tmp_path / "managed").exists()


def test_operator_instance_probe_requires_the_exact_owned_health_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ProbeResponse:
        status = 200

        def __init__(self, payload: dict[str, object]) -> None:
            self._body = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def read(self, _limit: int) -> bytes:
            return self._body

    monkeypatch.setattr(
        "audit_system.operator_runtime._loopback_port_available", lambda _port: False
    )
    monkeypatch.setattr(
        "audit_system.operator_runtime._open_loopback",
        lambda *_args, **_kwargs: ProbeResponse(
            {"application": "audit-report-operator-experience", "protocol": 1}
        ),
    )
    assert probe_operator_instance("http://127.0.0.1:8765") is InstanceState.OPERATOR

    monkeypatch.setattr(
        "audit_system.operator_runtime._open_loopback",
        lambda *_args, **_kwargs: ProbeResponse({"application": "another-app"}),
    )
    assert probe_operator_instance("http://127.0.0.1:8765") is InstanceState.OCCUPIED

    def refused(*_args, **_kwargs):
        raise URLError(ConnectionRefusedError())

    monkeypatch.setattr("audit_system.operator_runtime._open_loopback", refused)
    assert probe_operator_instance("http://127.0.0.1:8765") is InstanceState.AVAILABLE


def test_operator_probe_recognizes_a_free_loopback_port_without_http() -> None:
    reservation = ThreadingHTTPServer((LOOPBACK_HOST, 0), BaseHTTPRequestHandler)
    port = reservation.server_port
    reservation.server_close()

    assert probe_operator_instance(f"http://{LOOPBACK_HOST}:{port}") is InstanceState.AVAILABLE


def test_operator_probe_bypasses_environment_proxy_for_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OwnedInstanceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler interface
            body = json.dumps(
                {"application": "audit-report-operator-experience", "protocol": 1}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args) -> None:
            return None

    server = ThreadingHTTPServer((LOOPBACK_HOST, 0), OwnedInstanceHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    try:
        state = probe_operator_instance(f"http://{LOOPBACK_HOST}:{server.server_port}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)

    assert state is InstanceState.OPERATOR


def test_operator_app_exposes_a_non_secret_instance_identity(tmp_path: Path) -> None:
    client = TestClient(
        create_operator_app(
            operations=ReportingOperations(storage_root=tmp_path / "managed"),
            web_settings=OperatorWebSettings(
                max_upload_bytes=1024,
                staging_root=tmp_path / "staging",
            ),
        )
    )

    response = client.get("/operator-instance")

    assert response.status_code == 200
    assert response.json() == {"application": "audit-report-operator-experience", "protocol": 1}
    assert response.headers["cache-control"] == "no-store"


def test_runtime_configuration_and_server_failures_are_safe(tmp_path: Path) -> None:
    invalid_root = tmp_path / "private-name" / "storage"
    invalid_root.parent.mkdir()
    invalid_root.write_text("not a directory", encoding="utf-8")

    with pytest.raises(OperatorRuntimeError) as invalid:
        launch_operator_experience(
            OperatorRuntimeSettings(invalid_root, tmp_path / "staging", 1024),
            probe_instance=lambda _url: InstanceState.AVAILABLE,
            run_server=lambda *_args, **_kwargs: None,
        )
    assert str(invalid_root) not in str(invalid.value)

    with pytest.raises(OperatorRuntimeError) as failed_server:
        launch_operator_experience(
            OperatorRuntimeSettings(tmp_path / "managed", tmp_path / "staging", 1024),
            probe_instance=lambda _url: InstanceState.AVAILABLE,
            run_server=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("C:/private/runtime/path")
            ),
        )
    assert "C:/private" not in str(failed_server.value)


def test_launcher_main_prints_only_a_safe_startup_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "audit_system.operator_runtime.launch_operator_experience",
        lambda _settings: (_ for _ in ()).throw(OperatorRuntimeError("Inicio local fallido.")),
    )

    assert main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == (
        "No fue posible iniciar Operator Experience. Inicio local fallido."
    )


def test_launcher_main_neutralizes_unexpected_startup_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "audit_system.operator_runtime.launch_operator_experience",
        lambda _settings: (_ for _ in ()).throw(RuntimeError("C:/private/bootstrap.py")),
    )

    assert main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == (
        "No fue posible iniciar Operator Experience. Ocurrió un error local inesperado."
    )
    assert "private" not in captured.err
    assert "Traceback" not in captured.err


def test_launcher_main_signals_that_a_reused_instance_needs_manual_browser_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "audit_system.operator_runtime.launch_operator_experience",
        lambda _settings: "reused-manual",
    )

    assert main() == MANUAL_BROWSER_EXIT_CODE


def test_default_runtime_configuration_uses_one_installation_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-data"))
    monkeypatch.delenv("AUDIT_REPORT_AUDIT_STORAGE_ROOT", raising=False)
    monkeypatch.delenv("AUDIT_REPORT_OPERATOR_PORT", raising=False)
    monkeypatch.delenv("AUDIT_REPORT_OPERATOR_HOST", raising=False)
    monkeypatch.delenv("AUDIT_REPORT_OPERATOR_MAX_UPLOAD_BYTES", raising=False)

    settings = default_runtime_settings()

    assert settings.managed_root == (
        tmp_path / "local-data" / "Audit Report System" / "completed-audit"
    )
    assert settings.staging_root != settings.managed_root
    assert settings.port == 8765
    assert settings.host == "127.0.0.1"


def test_default_runtime_configuration_reads_operator_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-data"))
    monkeypatch.setenv("AUDIT_REPORT_OPERATOR_HOST", "0.0.0.0")

    settings = default_runtime_settings()

    assert settings.host == "0.0.0.0"


def test_uvicorn_adapter_binds_only_to_requested_loopback_and_notifies_when_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uvicorn

    captured: dict[str, object] = {}
    ready = Event()
    monkeypatch.setattr(
        "audit_system.operator_runtime.probe_operator_instance",
        lambda _url: InstanceState.OPERATOR,
    )
    monkeypatch.setattr(
        uvicorn,
        "run",
        lambda app, **kwargs: captured.update(app=app, **kwargs),
    )

    sentinel_app = object()
    run_operator_server(
        sentinel_app,  # type: ignore[arg-type]
        host=LOOPBACK_HOST,
        port=8765,
        on_ready=ready.set,
    )

    assert ready.wait(timeout=1)
    assert captured["app"] is sentinel_app
    assert captured["host"] == "127.0.0.1"
    assert captured["host"] != "0.0.0.0"
    assert captured["port"] == 8765
    assert captured["log_level"] == "warning"


def test_repository_exposes_one_action_windows_launcher() -> None:
    launcher = Path(__file__).resolve().parents[1] / "start_operator_experience.cmd"

    content = launcher.read_text(encoding="utf-8")

    assert "uv run --quiet python scripts\\start_operator_experience.py 2>nul" in content
    assert 'if "%operator_exit%"=="2"' in content
    assert "pause" in content
    assert "No fue posible iniciar Operator Experience." in content
    assert "0.0.0.0" not in content
