"""Local runtime adapter for one-action Operator Experience startup."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from threading import Thread
from typing import Literal, Protocol
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
from urllib.request import Request as UrlRequest

from fastapi import FastAPI

from audit_system.operator_web import OperatorWebSettings, create_operator_app
from audit_system.reporting_operations import ReportingOperations

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MANUAL_BROWSER_EXIT_CODE = 2
# Configurable transport ceiling, deliberately not a contractual workbook-size limit.
DEFAULT_MAX_UPLOAD_BYTES = 100 * 1024 * 1024


class InstanceState(StrEnum):
    AVAILABLE = "available"
    OPERATOR = "operator"
    OCCUPIED = "occupied"


class OperatorRuntimeError(RuntimeError):
    """Safe runtime failure suitable for the local launcher."""


class ServerRunner(Protocol):
    def __call__(
        self,
        app: FastAPI,
        *,
        host: str,
        port: int,
        on_ready: Callable[[], None],
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class OperatorRuntimeSettings:
    """Installation-level settings that never become audit form inputs."""

    managed_root: Path
    staging_root: Path
    max_upload_bytes: int
    port: int = 8765
    host: str = LOOPBACK_HOST

    def __post_init__(self) -> None:
        if self.max_upload_bytes <= 0:
            raise ValueError("max_upload_bytes must be positive")
        if not 1 <= self.port <= 65535:
            raise ValueError("port must be between 1 and 65535")


def launch_operator_experience(
    settings: OperatorRuntimeSettings,
    *,
    probe_instance: Callable[[str], InstanceState] | None = None,
    run_server: ServerRunner | None = None,
    open_browser: Callable[[str], object] = webbrowser.open,
) -> Literal["started", "reused", "reused-manual"]:
    """Open an existing owned instance or run one new loopback instance."""

    base_url = f"http://{LOOPBACK_HOST}:{settings.port}"
    operator_url = f"{base_url}/audits/new"
    selected_probe = probe_instance or probe_operator_instance
    instance_state = selected_probe(base_url)
    if instance_state is InstanceState.OPERATOR:
        if _open_browser_or_offer_manual_url(operator_url, open_browser=open_browser):
            return "reused"
        return "reused-manual"
    if instance_state is InstanceState.OCCUPIED:
        raise OperatorRuntimeError(
            "No se pudo iniciar Operator Experience porque otra aplicación usa el puerto local."
        )

    try:
        _prepare_directory(settings.managed_root)
        _prepare_directory(settings.staging_root)
    except OSError as error:
        raise OperatorRuntimeError(
            "La configuración de almacenamiento local no está disponible."
        ) from error
    app = create_operator_app(
        operations=ReportingOperations(storage_root=settings.managed_root),
        web_settings=OperatorWebSettings(
            max_upload_bytes=settings.max_upload_bytes,
            staging_root=settings.staging_root,
        ),
    )
    selected_runner = run_server or run_operator_server

    def open_when_ready() -> None:
        _open_browser_or_offer_manual_url(operator_url, open_browser=open_browser)

    try:
        selected_runner(
            app,
            host=settings.host,
            port=settings.port,
            on_ready=open_when_ready,
        )
    except (OSError, RuntimeError, SystemExit) as error:
        raise OperatorRuntimeError(
            "No se pudo levantar el servidor local en el puerto configurado."
        ) from error
    return "started"


def _open_browser_or_offer_manual_url(
    operator_url: str, *, open_browser: Callable[[str], object]
) -> bool:
    """Keep the owned runtime usable when automatic browser opening is unavailable."""

    try:
        opened = bool(open_browser(operator_url))
    except Exception:
        opened = False
    if not opened:
        print(
            "No fue posible abrir el navegador automáticamente. "
            f"Abra {operator_url} en su navegador."
        )
    return opened


def probe_operator_instance(base_url: str) -> InstanceState:
    """Identify our loopback instance without treating any occupied port as owned."""

    parsed = urlsplit(base_url)
    if parsed.hostname != LOOPBACK_HOST or parsed.port is None:
        return InstanceState.OCCUPIED
    if _loopback_port_available(parsed.port):
        return InstanceState.AVAILABLE
    request = UrlRequest(f"{base_url}/operator-instance", method="GET")
    try:
        with _open_loopback(request, timeout=1.0) as response:
            body = response.read(1025)
            if response.status != 200 or len(body) > 1024:
                return InstanceState.OCCUPIED
    except URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            return InstanceState.AVAILABLE
        return InstanceState.OCCUPIED
    except (OSError, TimeoutError):
        return InstanceState.OCCUPIED
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return InstanceState.OCCUPIED
    if payload == {"application": "audit-report-operator-experience", "protocol": 1}:
        return InstanceState.OPERATOR
    return InstanceState.OCCUPIED


def _loopback_port_available(port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((LOOPBACK_HOST, port))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def _open_loopback(request: UrlRequest, *, timeout: float):
    """Open a loopback probe without routing it through environment proxies."""

    return build_opener(ProxyHandler({})).open(request, timeout=timeout)


def default_runtime_settings() -> OperatorRuntimeSettings:
    """Build one installation configuration without exposing it in the audit form."""

    local_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_data) if local_data else Path.cwd() / "artifacts"
    managed_root = Path(
        os.environ.get(
            "AUDIT_REPORT_AUDIT_STORAGE_ROOT",
            base / "Audit Report System" / "completed-audit",
        )
    )
    staging_root = Path(tempfile.gettempdir()) / "audit-report-operator-experience" / "staging"
    try:
        port = int(os.environ.get("AUDIT_REPORT_OPERATOR_PORT", str(DEFAULT_PORT)))
        max_upload_bytes = int(
            os.environ.get("AUDIT_REPORT_OPERATOR_MAX_UPLOAD_BYTES", str(DEFAULT_MAX_UPLOAD_BYTES))
        )
    except ValueError as error:
        raise OperatorRuntimeError("La configuración local no es válida.") from error
    return OperatorRuntimeSettings(
        managed_root=managed_root,
        staging_root=staging_root,
        max_upload_bytes=max_upload_bytes,
        port=port,
        host=os.environ.get("AUDIT_REPORT_OPERATOR_HOST", LOOPBACK_HOST),
    )


def run_operator_server(
    app: FastAPI,
    *,
    host: str,
    port: int,
    on_ready: Callable[[], None],
) -> None:
    """Run uvicorn on the fixed loopback seam and notify once it identifies itself."""

    import uvicorn

    base_url = f"http://{host}:{port}"

    def notify_when_ready() -> None:
        for _attempt in range(100):
            if probe_operator_instance(base_url) is InstanceState.OPERATOR:
                on_ready()
                return
            time.sleep(0.05)

    Thread(target=notify_when_ready, name="operator-browser-launch", daemon=True).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")


def main() -> int:
    """Safe terminal/shortcut entrypoint for the local application."""

    try:
        result = launch_operator_experience(default_runtime_settings())
    except (OperatorRuntimeError, ValueError) as error:
        print(f"No fue posible iniciar Operator Experience. {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    except Exception:
        print(
            "No fue posible iniciar Operator Experience. Ocurrió un error local inesperado.",
            file=sys.stderr,
        )
        return 1
    if result == "reused-manual":
        return MANUAL_BROWSER_EXIT_CODE
    return 0


def _prepare_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError("configured local storage is not a directory")
