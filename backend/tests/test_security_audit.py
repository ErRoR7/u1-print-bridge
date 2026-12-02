"""Security audit regression tests (v1.0.27).

Covers:
- Zip-bomb central-directory header spoofing in threedmf and slicer/worker
- Multicast + IPv4-mapped IPv6 SSRF blocking in fetchers._check_url_public
- MakerWorld cross-domain redirect cookie stripping & private-IP redirect block
- Converter job_id path-traversal rejection & download size cap
- Moonraker camera_urls non-http(s) (javascript:) rejection
- API security headers + SameSite=strict / Secure cookie flags
- API FileResponse path-containment guard (refuses paths outside DATA_DIR)
- /api/printables/files hostname check (no substring routing)
- slicer/worker._set column allowlist
"""
from __future__ import annotations

import importlib.util
import json
import struct
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import converter, db, fetchers, moonraker, ntfy, spoolman, threedmf
from backend.app import app
from backend.config import config

WORKER = Path(__file__).resolve().parent.parent.parent / "slicer" / "worker.py"


@pytest.fixture()
def worker():
    spec = importlib.util.spec_from_file_location("slicer_worker_sec_audit", WORKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "NTFY_TOPIC", "")
    monkeypatch.setattr(moonraker, "health", lambda *a, **k: {"ok": False, "latency_ms": None, "detail": "mocked"})
    monkeypatch.setattr(spoolman, "health", lambda *a, **k: {"ok": False, "latency_ms": None, "detail": "mocked"})
    monkeypatch.setattr(ntfy, "health", lambda *a, **k: {"ok": True, "latency_ms": None, "detail": "mocked"})
    with TestClient(app) as c:
        yield c


class _SpoofedZip:
    """Simulates a ZIP member whose declared ZipInfo.file_size is tiny (1 B)
    while the decompressed stream actually yields `real_payload`."""

    def __init__(self, member: str, real_payload: bytes):
        self._member = member
        self._payload = real_payload
        self._info = zipfile.ZipInfo(member)
        self._info.file_size = 1

    def getinfo(self, name: str) -> zipfile.ZipInfo:
        assert name == self._member
        return self._info

    def open(self, info, mode="r"):
        import io
        return io.BytesIO(self._payload)


def test_threedmf_read_zip_member_enforces_actual_stream_bytes():
    zf = _SpoofedZip("3D/3dmodel.model", b"A" * 200_000)
    with pytest.raises(threedmf.InspectorError, match="decompressed limit"):
        threedmf._read_zip_member(zf, "3D/3dmodel.model", max_bytes=1024)


def test_worker_read_zip_member_enforces_actual_stream_bytes(worker):
    zf = _SpoofedZip("3D/3dmodel.model", b"A" * 200_000)
    with pytest.raises(ValueError, match="decompressed limit"):
        worker._read_zip_member(zf, "3D/3dmodel.model", max_bytes=1024)


@pytest.mark.parametrize("url", [
    "http://224.0.0.1/model.3mf",
    "http://239.255.255.250/upnp",
    "http://[ff02::1]/model.3mf",
    "http://[::ffff:127.0.0.1]/admin",
    "http://100.64.0.1/tailscale",
])
def test_check_url_public_blocks_multicast_cgnat_and_v4mapped(url):
    with pytest.raises(fetchers.FetchError, match="non-public"):
        fetchers._check_url_public(url)


def test_makerworld_redirect_strips_cookie_off_domain(monkeypatch):
    seen = []

    class _FakeResp:
        def __init__(self, status_code, headers=None, content=b""):
            self.status_code = status_code
            self.headers = headers or {}
            self.content = content

    responses = [
        _FakeResp(302, {"location": "https://8.8.8.8/presigned.3mf"}),
        _FakeResp(200, {"content-type": "application/octet-stream"}, b"PK\x03\x04ok"),
    ]

    def fake_get(url, **kwargs):
        seen.append((url, dict(kwargs.get("headers") or {}), kwargs.get("follow_redirects")))
        return responses.pop(0)

    monkeypatch.setattr(fetchers.httpx, "get", fake_get)
    resp = fetchers._get_makerworld_safe(
        "https://makerworld.com/api/v1/design-service/instance/1/f3mf",
        session_cookie="session=supersecret",
    )
    assert resp.status_code == 200
    assert len(seen) == 2
    assert seen[0][1].get("Cookie") == "session=supersecret"
    assert seen[0][2] is False
    assert "Cookie" not in seen[1][1]  # stripped when redirected off makerworld.com


def test_makerworld_redirect_to_private_ip_blocked(monkeypatch):
    class _FakeResp:
        status_code = 302
        headers = {"location": "http://192.168.1.1/admin"}

    monkeypatch.setattr(fetchers.httpx, "get", lambda *a, **k: _FakeResp())
    with pytest.raises(fetchers.FetchError, match="non-public"):
        fetchers._get_makerworld_safe(
            "https://makerworld.com/en/models/1-test",
            session_cookie="session=supersecret",
        )


def test_converter_rejects_traversal_job_id(tmp_path, monkeypatch):
    src = tmp_path / "in.3mf"
    src.write_bytes(b"PK\x03\x04")
    dst = tmp_path / "out.3mf"

    class _PostResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"job_id": "../../etc/passwd"}

    class _FakeClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            return _PostResp()

    monkeypatch.setattr(converter.httpx, "Client", _FakeClient)
    with pytest.raises(converter.ConverterError, match="valid job_id"):
        converter.convert_file("http://converter:8080", src, dst)


def test_moonraker_camera_urls_rejects_javascript_scheme(monkeypatch):
    monkeypatch.setattr(moonraker, "webcams", lambda *a, **k: [{
        "name": "cam",
        "enabled": True,
        "stream_url": "javascript:alert(1)",
        "snapshot_url": "javascript:alert(2)",
    }])
    res = moonraker.camera_urls("http://192.168.68.242:7125")
    assert res["snapshot_url"] == ""
    assert res["webrtc_url"] == ""
    assert res["stream_url"].startswith("http://192.168.68.242/")


def test_api_security_headers_and_strict_cookie(client, monkeypatch):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    assert r.headers.get("referrer-policy") == "no-referrer"
    assert "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")

    monkeypatch.setattr(config, "BRIDGE_API_TOKEN", "tok123")
    r_html = client.get("/", headers={"x-forwarded-proto": "https"})
    set_cookie = r_html.headers.get("set-cookie", "").lower()
    assert "samesite=strict" in set_cookie
    assert "httponly" in set_cookie
    assert "secure" in set_cookie


def test_api_file_endpoints_refuse_paths_outside_data_dir(client, tmp_path):
    outside = tmp_path.parent / "secret_outside_file.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n")
    try:
        c = db.open_db(str(Path(config.DATA_DIR) / "jobs.db"))
        db.create_job(c, "jsec1", title="x", source_url=None, source_type="upload")
        db.update_job(
            c, "jsec1",
            thumbnail_path=str(outside),
            final_snapshot_path=str(outside),
            first_layer_snapshot_path=str(outside),
            timelapse_path=str(outside),
        )
        c.close()

        for suffix in ("thumbnail", "snapshot", "first-layer-snapshot", "timelapse"):
            assert client.get(f"/api/jobs/jsec1/{suffix}").status_code == 404
    finally:
        outside.unlink(missing_ok=True)


def test_printables_files_rejects_spoofed_host(client):
    r = client.post("/api/printables/files",
                    json={"url": "https://evil.example/?printables.com/model/12345"})
    assert r.status_code == 422


def test_worker_set_rejects_unknown_column(worker, tmp_path):
    conn = db.open_db(str(tmp_path / "jobs.db"))
    db.create_job(conn, "j1", title="x", source_url=None, source_type="upload")
    with pytest.raises(ValueError, match="unknown job column"):
        worker._set(conn, "j1", bad_col="nope")
    conn.close()


def test_bbox_stl_binary_streaming(tmp_path):
    stl = tmp_path / "tri.stl"
    header = b"\x00" * 80 + struct.pack("<I", 1)
    tri = struct.pack(
        "<12fH",
        0.0, 0.0, 1.0,
        0.0, 0.0, 0.0,
        15.0, 0.0, 0.0,
        0.0, 25.0, 10.0,
        0,
    )
    stl.write_bytes(header + tri)
    assert threedmf._bbox_stl(stl) == {"x": 15.0, "y": 25.0, "z": 10.0}


def test_pin_url_to_ip_rewrites_host_and_sets_sni():
    url, hdrs, ext = fetchers._pin_url_to_ip("https://cdn.example.com:8443/a.3mf?x=1", "93.184.216.34")
    assert url == "https://93.184.216.34:8443/a.3mf?x=1"
    assert hdrs == {"Host": "cdn.example.com:8443"}
    assert ext == {"sni_hostname": "cdn.example.com"}

    url6, hdrs6, ext6 = fetchers._pin_url_to_ip("https://cdn.example.com/a.3mf", "2606:2800:220:1::1")
    assert url6 == "https://[2606:2800:220:1::1]/a.3mf"
    assert hdrs6 == {"Host": "cdn.example.com"}
    assert ext6 == {"sni_hostname": "cdn.example.com"}

    # Literal IP is untouched.
    assert fetchers._pin_url_to_ip("http://8.8.8.8/a.3mf", "8.8.8.8") == ("http://8.8.8.8/a.3mf", {}, {})


def test_download_stream_pins_hostname_to_validated_ip(tmp_path, monkeypatch):
    dest = tmp_path / "model.3mf"
    monkeypatch.setattr(
        fetchers.socket, "getaddrinfo",
        lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    captured = {}

    class _FakeResp:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def iter_bytes(self, _chunk=65536):
            yield b"PK\x03\x04pinned"

        def close(self):
            pass

    class _FakeClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def build_request(self, method, url, *, headers=None, extensions=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["extensions"] = extensions
            return object()

        def send(self, req, stream=False):
            captured["stream"] = stream
            return _FakeResp()

    monkeypatch.setattr(fetchers.httpx, "Client", _FakeClient)
    fetchers._download_stream("https://cdn.example.com/model.3mf", dest)
    assert dest.read_bytes() == b"PK\x03\x04pinned"
    assert captured["url"] == "https://93.184.216.34/model.3mf"
    assert captured["headers"] == {"Host": "cdn.example.com"}
    assert captured["extensions"] == {"sni_hostname": "cdn.example.com"}
    assert captured["stream"] is True


@pytest.mark.parametrize("rel_path", [
    "Dockerfile.api",
    "backend/Dockerfile",
    "slicer/Dockerfile",
])
def test_dockerfiles_run_as_non_root(rel_path):
    root = Path(__file__).resolve().parent.parent.parent
    text = (root / rel_path).read_text(encoding="utf-8")
    user_lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("USER ")]
    assert user_lines, f"{rel_path} has no USER directive"
    assert not user_lines[-1].endswith("root") and not user_lines[-1].endswith(":0")

