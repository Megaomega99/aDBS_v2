from fastapi.testclient import TestClient

from data_recorder import DataRecorder
from web_server import app


def test_health_endpoint_returns_ok() -> None:
    client = TestClient(app)
    response = client.get("/api/health", headers={"host": "localhost"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service"] == "adbs-backend"


def test_ready_endpoint_returns_status() -> None:
    client = TestClient(app)
    response = client.get("/api/ready", headers={"host": "localhost"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert "serial_connected" in payload


def test_start_recording_rejects_path_traversal_filename(tmp_path) -> None:
    recorder = DataRecorder(recordings_dir=str(tmp_path / "recordings"))

    result = recorder.start_recording("../../escape")

    assert result["success"] is False


def test_get_recording_path_rejects_absolute_path(tmp_path) -> None:
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    recorder = DataRecorder(recordings_dir=str(recordings_dir))

    outside_file = tmp_path / "outside.csv"
    outside_file.write_text("sample_index\n1\n", encoding="utf-8")

    assert recorder.get_recording_path(str(outside_file.resolve())) is None


def test_get_recording_path_rejects_parent_traversal(tmp_path) -> None:
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    recorder = DataRecorder(recordings_dir=str(recordings_dir))

    assert recorder.get_recording_path("../outside.csv") is None
