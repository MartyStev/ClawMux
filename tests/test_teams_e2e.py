"""
End-to-end Teams attachment download over real HTTP/TLS.

Runs a local stub of the Bot Framework connector (OAuth token endpoint,
/v3/attachments/{id} info, binary view endpoint and a direct downloadUrl
route) with a self-signed certificate, and drives the *real* TeamsAdapter
httpx client against it — no transport mocking. Only the inbound JWT
verification (an Azure-side boundary) is stubbed in the webhook step.
"""

import asyncio
import http.server
import ipaddress
import ssl
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import src.core.config as config_mod
from src.api.teams import teams_webhook_messages
from src.services.chat_adapter import ChannelEvent, ProviderRegistry
from src.services.teams import TeamsAdapter

FILE_BYTES = b"e2e report contents, not a mock!\n" * 10
UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


# ── TLS cert (self-signed, localhost) ─────────────────────────────────────────


def _make_cert(tmpdir: str) -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_path = str(Path(tmpdir) / "key.pem")
    crt_path = str(Path(tmpdir) / "cert.pem")
    Path(key_path).write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
        )
    )
    Path(crt_path).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return key_path, crt_path


# ── Stub connector ────────────────────────────────────────────────────────────


class _Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence stderr spam
        pass

    def _send(self, code: int, body: bytes, ctype: str, want_auth: bool = True) -> None:
        if want_auth and self.headers.get("authorization") != "Bearer stub-bot-token":
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/token":
            form = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
            assert "client_secret=stub-secret" in form and "grant_type=client_credentials" in form
            self._send(200, b'{"access_token":"stub-bot-token","expires_in":3600}', "application/json", want_auth=False)
        else:
            self._send(404, b"{}", "application/json", want_auth=False)

    def do_GET(self) -> None:
        port = self.server.server_address[1]  # type: ignore[attr-defined]
        if self.path == "/teams/v3/attachments/att-e2e":
            info = f'{{"name":"e2e_report.txt","type":"text/plain","originalBaseUrl":"https://localhost:{port}/dl"}}'.encode()
            self._send(200, info, "application/json")
        elif self.path == "/dl/views/original":
            self._send(200, FILE_BYTES, "text/plain")
        elif self.path == "/direct/report.bin":
            self._send(200, FILE_BYTES, "application/octet-stream")
        else:
            self._send(404, b"not found", "text/plain", want_auth=False)


@pytest.fixture(scope="module")
def stub_server():
    with tempfile.TemporaryDirectory() as tmpdir:
        key_path, crt_path = _make_cert(tmpdir)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(crt_path, key_path)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        yield SimpleNamespace(port=port, ca=crt_path, service_url=f"https://localhost:{port}/teams")
        server.shutdown()


@pytest.fixture()
def patched_settings(stub_server, tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod.settings, "teams_allowed_service_url_hosts", "localhost")
    monkeypatch.setattr(config_mod.settings, "workspace_base_path", str(tmp_path))
    monkeypatch.setattr(config_mod.settings, "attachment_max_size_mb", 1)
    return tmp_path


def _adapter(stub_server) -> TeamsAdapter:
    adapter = TeamsAdapter(
        app_id="stub-app",
        app_password="stub-secret",
        oauth_url=f"https://localhost:{stub_server.port}/token",
    )
    # Trust only our throwaway cert; everything else (real HTTP, TLS, streaming) is production code.
    adapter._http_client = httpx.AsyncClient(verify=ssl.create_default_context(cafile=stub_server.ca), timeout=15.0)
    return adapter


def test_e2e_download_via_connector_and_direct_url(patched_settings, stub_server):
    async def run():
        adapter = _adapter(stub_server)
        # In production the serviceUrl arrives with each inbound activity.
        adapter.register_service_url("conv-e2e", stub_server.service_url)
        files = await adapter.download_attachments(
            [
                # Attachment without downloadUrl → connector info + views/original
                {"id": "att-e2e", "name": "e2e_report.txt"},
                # Attachment with direct downloadUrl → single GET
                {
                    "id": "att-direct",
                    "name": "report.bin",
                    "content": {"downloadUrl": f"https://localhost:{stub_server.port}/direct/report.bin"},
                },
            ],
            conversation_id="conv-e2e",
            uuid=UUID,
        )
        await adapter.stop()
        return files

    files = asyncio.run(run())

    assert [f.filename for f in files] == ["e2e_report.txt", "report.bin"]
    for f in files:
        assert Path(f.host_path).read_bytes() == FILE_BYTES
        assert f.size_bytes == len(FILE_BYTES)
        assert f.host_path.startswith(str(patched_settings / UUID / "workspace" / "downloads"))
    assert files[0].mime_type.startswith("text/plain")
    assert files[0].container_path == f"{config_mod.settings.container_workspace_root}/downloads/e2e_report.txt"
    # Mode 0666 applied for the container user
    assert Path(files[1].host_path).stat().st_mode & 0o777 == 0o666


def test_e2e_webhook_registers_service_url_then_downloads(patched_settings, stub_server, monkeypatch):
    monkeypatch.setattr("src.api.teams.verify_inbound_token", lambda authorization: None)

    captured: list[ChannelEvent] = []

    class _Router:
        async def handle_event(self, event: ChannelEvent) -> None:
            captured.append(event)

    adapter = TeamsAdapter(
        app_id="stub-app",
        app_password="stub-secret",
        oauth_url=f"https://localhost:{stub_server.port}/token",
    )
    adapter._http_client = httpx.AsyncClient(verify=ssl.create_default_context(cafile=stub_server.ca), timeout=15.0)

    registry = ProviderRegistry()
    registry.register(adapter)
    app = SimpleNamespace(state=SimpleNamespace(router=_Router(), registry=registry))

    class _JSON:
        async def json(self):
            return {
                "type": "message",
                "id": "act-e2e",
                "serviceUrl": stub_server.service_url + "/",
                "from": {"id": "29:e2e-user"},
                "conversation": {"id": "conv-e2e"},
                "text": "отчёт во вложении",
                "attachments": [
                    {"contentType": "reference", "id": "att-e2e", "name": "e2e_report.txt", "content": {}},
                ],
            }

    request = SimpleNamespace(headers={}, app=app, json=_JSON().json)

    async def run():
        await teams_webhook_messages(request)
        await asyncio.sleep(0)  # let the fire-and-forget handler run
        files = await adapter.download_attachments(captured[0].attachments, captured[0].channel_id, UUID)
        await adapter.stop()
        return files

    files = asyncio.run(run())

    assert len(captured) == 1 and captured[0].attachments[0]["id"] == "att-e2e"
    assert adapter.get_service_url("conv-e2e") == stub_server.service_url  # registered by webhook
    assert files[0].filename == "e2e_report.txt"
    assert Path(files[0].host_path).read_bytes() == FILE_BYTES
