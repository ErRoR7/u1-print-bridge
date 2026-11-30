"""Regression tests for code-review fixes (v1.0.25)."""
from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import db, moonraker, ntfy, spoolman, workers
from backend.app import app
from backend.config import config

WORKER = Path(__file__).resolve().parent.parent.parent / "slicer" / "worker.py"


@pytest.fixture()
def worker():
    spec = importlib.util.spec_from_file_location("slicer_worker_review", WORKER)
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


def _seed_awaiting(job_id: str = "j1", plates: int = 2):
    c = db.open_db(str(Path(config.DATA_DIR) / "jobs.db"))
    db.create_job(c, job_id, title="Part", source_url="https://example.com/a.3mf",
                  source_type="other", status="awaiting_confirm")
    palette = [
        {"slot": 0, "hex": "FF0000", "material": "PLA"},
        {"slot": 1, "hex": "0000FF", "material": "PLA"},
    ]
    plan = [
        {"slot": 0, "required_hex": "FF0000", "required_material": "PLA", "toolhead": "T0", "spool": None},
        {"slot": 1, "required_hex": "0000FF", "required_material": "PLA", "toolhead": "T1", "spool": None},
    ]
    db.update_job(c, job_id, palette_json=json.dumps(palette),
                  plan_json=json.dumps(plan), plates=plates)
    c.close()


def test_confirm_persists_settings_before_slicing_status(client, monkeypatch):
    """All confirmed fields must be committed BEFORE status='slicing' so the
    slicer worker can never claim the job with stale/default settings."""
    _seed_awaiting("race1")
    monkeypatch.setattr(moonraker, "preflight_state", lambda *a, **k: "standby")
    monkeypatch.setattr(moonraker, "toolhead_filaments", lambda *a, **k: [
        {"toolhead": "T0", "color_hex": "#112233", "material": "PLA"},
        {"toolhead": "T1", "color_hex": "#445566", "material": "PETG"},
    ])

    snapshot_at_slicing = {}
    real_set_status = db.set_status

    def spy_set_status(conn, job_id, new_status):
        if new_status == "slicing":
            row = db.get_job(conn, job_id)
            snapshot_at_slicing["slot_toolheads"] = json.loads(row["slot_toolheads_json"])
            snapshot_at_slicing["copies"] = row["copies"]
            snapshot_at_slicing["quality"] = row["quality"]
            snapshot_at_slicing["overrides"] = json.loads(row["overrides_json"])
            snapshot_at_slicing["first_layer_check"] = row["first_layer_check"]
            snapshot_at_slicing["plate"] = row["plate"]
        return real_set_status(conn, job_id, new_status)

    monkeypatch.setattr(db, "set_status", spy_set_status)

    r = client.post("/api/jobs/race1/confirm", json={
        "slot_spools": {},
        "slot_toolheads": {"0": 1, "1": 0},
        "plate": 1,
        "copies": 3,
        "quality": "fine",
        "overrides": {"infill_density": 25},
        "first_layer_check": True,
    })
    assert r.status_code == 202
    assert snapshot_at_slicing == {
        "slot_toolheads": {"0": 1, "1": 0},
        "copies": 3,
        "quality": "fine",
        "overrides": {"infill_density": 25},
        "first_layer_check": 1,
        "plate": 1,
    }


@pytest.mark.parametrize("payload", [
    {"plate": True, "slot_toolheads": {"0": 0, "1": 1}},
    {"plate": 0, "slot_toolheads": {"0": True, "1": 1}},
    {"plate": 0, "slot_toolheads": {"0": 0, "1": 1}, "slot_spools": {"0": True}},
    {"plate": 0, "slot_toolheads": {"0": 0, "1": 1}, "scale": {"x": True, "y": 1, "z": 1}},
])
def test_confirm_rejects_booleans_for_numeric_fields(client, monkeypatch, payload):
    _seed_awaiting("bool1")
    monkeypatch.setattr(moonraker, "preflight_state", lambda *a, **k: "standby")
    r = client.post("/api/jobs/bool1/confirm", json=payload)
    assert r.status_code == 422


def test_slicer_process_job_preserves_original_input_path(worker, tmp_path, monkeypatch):
    """process_job must not overwrite input_path in the DB with intermediate
    artifacts (sanitized/scaled/copies), so re-slicing and reprint stay clean."""
    monkeypatch.setattr(worker, "DATA_DIR", tmp_path)
    monkeypatch.setattr(worker, "FILAMENT_DIR", tmp_path)
    (tmp_path / "filament_PLA.json").write_text(json.dumps({
        "name": "PLA", "filament_settings_id": "SM_PLA", "filament_colour": ["#FFFFFF"],
    }))
    proc_path = tmp_path / "process.json"
    proc_path.write_text(json.dumps({"layer_height": "0.2", "initial_layer_print_height": "0.2"}))
    monkeypatch.setattr(worker, "PROCESS_PROFILE", str(proc_path))
    monkeypatch.setattr(worker, "PROCESS_PROFILES", {"standard": str(proc_path)})

    jdir = tmp_path / "jobs" / "job1"
    jdir.mkdir(parents=True)
    orig = jdir / "upload.3mf"
    model = (
        '<?xml version="1.0"?><model unit="millimeter"><resources>'
        '<object id="1" type="model"><mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
        '<vertex x="10" y="10" z="0"/><vertex x="0" y="0" z="10"/>'
        '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
        '</resources><build><item objectid="1"/></build></model>'
    )
    with zipfile.ZipFile(orig, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", model)

    db_path = tmp_path / "jobs.db"
    conn = db.open_db(str(db_path))
    db.create_job(conn, "job1", title="Box", source_url=None, source_type="upload", status="slicing")
    db.update_job(conn, "job1", input_path=str(orig),
                  scale_json=json.dumps({"x": 2.0, "y": 2.0, "z": 2.0}),
                  copies=2, palette_json=json.dumps([{"slot": 0, "hex": None, "material": "PLA"}]),
                  plan_json=json.dumps([{"slot": 0, "required_hex": None, "required_material": "PLA"}]),
                  slot_toolheads_json=json.dumps({"0": 0}))

    gcode = jdir / "plate_1.gcode"
    gcode.write_text("; estimated printing time = 5m\nG1 X10 Y10 E1\n")
    monkeypatch.setattr(worker, "run_slice", lambda *a, **k: (True, "", gcode, 0))

    worker.process_job(conn, "job1")
    row = db.get_job(conn, "job1")
    assert row["status"] == "uploading"
    assert row["input_path"] == str(orig)
    conn.close()


def test_upload_monitor_filament_low_sends_single_formatted_ntfy(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "NTFY_TOPIC", "u1-test")
    monkeypatch.setattr(config, "NTFY_SERVER", "https://ntfy.example")

    db_path = str(tmp_path / "jobs.db")
    conn = db.open_db(db_path)
    db.create_job(conn, "low1", title="Dragon", source_url="https://x", source_type="other", status="uploading")
    db.update_job(
        conn, "low1",
        plan_json=json.dumps([{"slot": 0, "toolhead": "T0", "required_material": "PLA", "spool": None}]),
        slot_spools_json=json.dumps({"0": 7}),
        estimates_json=json.dumps({"filament_g": 120.0, "filament_g_by_tool": {"T0": 120.0}}),
    )
    conn.close()

    monkeypatch.setattr(moonraker, "preflight_state", lambda *a, **k: "standby")
    monkeypatch.setattr(spoolman, "get_spools", lambda *a, **k: [
        {"id": 7, "name": "Red PLA", "material": "PLA", "remaining_g": 40.0, "color_hex": "FF0000"},
    ])
    sent = []

    def fake_send(server, topic, title, body, tags=None, priority=3, click=None, **kw):
        sent.append((title, body))
        return True

    monkeypatch.setattr(ntfy, "send", fake_send)

    workers.upload_monitor(db_path, "low1")

    assert len(sent) == 1
    title, body = sent[0]
    assert "not enough filament" in title.lower()
    assert "{need}" not in body and "{have}" not in body
    assert "120g" in body and "40g" in body and "Red PLA" in body and "T0" in body

    conn = db.open_db(db_path)
    row = db.get_job(conn, "low1")
    assert row["status"] == "failed"
    assert row["error_code"] == "filament_low"
    error_logs = [e for e in json.loads(row["log_json"]) if e["level"] == "error"]
    assert len(error_logs) == 1
    conn.close()


def test_ntfy_send_attachment_sanitizes_multiline_headers(tmp_path, monkeypatch):
    img = tmp_path / "shot.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    captured = {}

    class Resp:
        def raise_for_status(self):
            pass

    def fake_put(url, **kwargs):
        captured["headers"] = kwargs["headers"]
        return Resp()

    monkeypatch.setattr(httpx, "put", fake_put)
    ok = ntfy.send("https://ntfy.sh", "u1", "Line1\nLine2", "Body line 1\r\nBody line 2",
                   attach_path=str(img))
    assert ok is True
    assert "\n" not in captured["headers"]["Title"] and "\r" not in captured["headers"]["Title"]
    assert "\n" not in captured["headers"]["Message"] and "\r" not in captured["headers"]["Message"]


def test_moonraker_camera_urls_handles_absolute_stream_url(monkeypatch):
    monkeypatch.setattr(moonraker, "webcams", lambda *a, **k: [{
        "name": "cam",
        "enabled": True,
        "stream_url": "http://192.168.68.242/webcam/webrtc",
        "snapshot_url": "http://192.168.68.242/webcam/snapshot.jpg",
    }])
    res = moonraker.camera_urls("http://192.168.68.242:7125")
    assert res["stream_url"] == "http://192.168.68.242/webcam/stream.mjpg"
    assert res["snapshot_url"] == "http://192.168.68.242/webcam/snapshot.jpg"


def test_db_update_job_rejects_unknown_column(tmp_path):
    conn = db.open_db(str(tmp_path / "jobs.db"))
    db.create_job(conn, "j1", title="x", source_url=None, source_type="upload")
    with pytest.raises(ValueError, match="unknown job column"):
        db.update_job(conn, "j1", nonexistent_col="boom")
    conn.close()


def test_camera_snapshot_disables_proxy(monkeypatch):
    monkeypatch.setattr(moonraker, "camera_urls", lambda *a, **k: {
        "snapshot_url": "http://192.168.68.242/webcam/snapshot.jpg",
    })
    seen = {}

    class Resp:
        content = b"\xff\xd8\xff\xd9"
        def raise_for_status(self):
            pass

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return Resp()

    monkeypatch.setattr(httpx, "get", fake_get)
    assert workers._camera_snapshot() == b"\xff\xd8\xff\xd9"
    assert seen.get("trust_env") is False
