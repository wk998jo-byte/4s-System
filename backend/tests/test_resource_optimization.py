"""Regression coverage for request reuse, report compile reuse, and media access."""

from __future__ import annotations

from datetime import date, datetime, time
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.engine import sqlite_file_url
from app.db.models import AppStateRow, WeatherHourlyReadingRow
from app.main import create_app
from app.schemas.scc import AiCameraCreate
from app.services.media_store import LocalMediaStore, ReplitObjectMediaStore, reset_media_store_cache
from app.services.platform_store import AST, PlatformStore
from tests.conftest import auth_header


def _store(tmp_path: Path, monkeypatch) -> PlatformStore:
    for key in ("SEED_DEMO_CASES", "SEED_DEMO_USERS", "SEED_DEMO_FIXTURES"):
        monkeypatch.setenv(key, "false")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USERNAME", "")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "")
    get_settings.cache_clear()
    store = PlatformStore(database_url=sqlite_file_url(tmp_path / "optimize.db"))
    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 16, 12, tzinfo=AST)
    )
    monkeypatch.setattr(store, "_dispatch_compile_notifications", lambda packets: packets)
    return store


def _add_case(store: PlatformStore, project: str = "Jafurah") -> dict:
    return store.create_ai_camera(
        AiCameraCreate(
            project_id=next(
                p["id"] for p in store.catalog.get("project") if p["label"] == project
            ),
            location="Optimization test",
            occurred_on=date(2026, 11, 15),
            occurred_time=time(10),
            alert_summary="Optimization test",
            alert_type_id=store.catalog.get("alert_type")[0]["id"],
            category_id=store.catalog.get("ai_camera_category")[0]["id"],
            risk_level_id=store.catalog.get("risk_level")[0]["id"],
            detection_method_id=store.catalog.get("detection_method")[0]["id"],
            reported_by="Isolated test operator",
        )
    )


def test_report_compile_reuses_unchanged_packets_and_sees_new_cases(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    _add_case(store)
    calls = {"n": 0}
    original = store._compile_report_packets

    def counted():
        calls["n"] += 1
        return original()

    monkeypatch.setattr(store, "_compile_report_packets", counted)
    first = store._report_packets()
    second = store._report_packets()
    assert calls["n"] == 1
    assert [item.get("id") for item in first] == [item.get("id") for item in second]
    assert any(item.get("signed") or item.get("admin_signed") for item in first) is False

    _add_case(store, "Yanbu")
    third = store._report_packets()
    assert calls["n"] == 2
    assert third
    store._engine.dispose()
    get_settings.cache_clear()


def test_signed_report_state_is_not_hidden_by_compile_cache(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 23, 12, tzinfo=AST)
    )
    _add_case(store)
    packets = store._report_packets()
    weekly = next(
        (
            item
            for item in packets
            if item.get("kind") == "weekly"
            and item.get("scope") == "Jafurah"
            and item.get("status") not in {"Compiling", "No source data", "Scheduled"}
        ),
        None,
    )
    assert weekly is not None
    signed = store.sign_report(
        weekly["id"],
        actor="Dept HSE",
        signature="data:image/png;base64,aaa",
        role="dept_hse",
    )
    assert signed.get("signed")
    again = store.get_report_packet(weekly["id"])
    assert again and again.get("signed")
    store._engine.dispose()
    get_settings.cache_clear()


def test_notifications_stay_fresh_and_project_scoped(client: TestClient):
    admin = auth_header(client, "admin")
    first = client.get("/api/v1/notifications/overdue", headers=admin)
    assert first.status_code == 200
    body = first.json()
    assert "counts" in body and "items" in body
    second = client.get("/api/v1/notifications/overdue", headers=admin)
    assert second.status_code == 200
    assert second.json()["counts"]["all"] == body["counts"]["all"]

    operator = auth_header(client, "operator")
    scoped = client.get("/api/v1/notifications/overdue", headers=operator)
    assert scoped.status_code == 200
    assert "items" in scoped.json()


def test_media_cache_keeps_authorization_and_updated_bytes(client: TestClient, monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIA_BACKEND", "local")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    get_settings.cache_clear()
    reset_media_store_cache()

    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin"})
    assert login.status_code == 200
    token = login.json()["access_token"]
    media = login.json()["media_token"]
    headers = {"Authorization": f"Bearer {token}"}
    png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 16)
    uploaded = client.post(
        "/api/v1/uploads",
        headers=headers,
        files={"file": ("cache.png", BytesIO(png), "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    stored = uploaded.json()["stored_name"]
    path = f"/uploads/{stored}"

    assert client.get(path).status_code == 401
    first = client.get(f"{path}?media_token={media}")
    second = client.get(f"{path}?media_token={media}")
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.content == second.content == png
    assert first.headers.get("cache-control", "").startswith("private")

    refreshed = client.post("/api/v1/auth/media-token", headers=headers)
    assert refreshed.status_code == 200
    new_media = refreshed.json()["media_token"]
    assert client.get(f"{path}?media_token={media}").status_code == 200
    assert client.get(f"{path}?media_token={new_media}").status_code == 200

    media_as_bearer = client.get(
        "/api/v1/notifications/overdue",
        headers={"Authorization": f"Bearer {media}"},
    )
    assert media_as_bearer.status_code == 401

    operator = client.post(
        "/api/v1/auth/login", json={"username": "operator", "password": "operator"}
    )
    assert operator.status_code == 200
    operator_media = operator.json()["media_token"]
    denied = client.get(f"{path}?media_token={operator_media}")
    assert denied.status_code == 403
    assert denied.content != png

    missing = client.get(f"/uploads/does-not-exist.png?media_token={media}")
    assert missing.status_code == 404
    get_settings.cache_clear()
    reset_media_store_cache()


def test_local_media_cache_drops_replaced_bytes(tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "media")
    store.put_bytes("shot.png", b"one")
    assert store.get_bytes("shot.png") == b"one"
    assert store.get_bytes("shot.png") == b"one"
    store.put_bytes("shot.png", b"two")
    assert store.get_bytes("shot.png") == b"two"
    store.delete("shot.png")
    assert store.get_bytes("shot.png") is None


def test_replit_media_read_uses_one_download_and_then_cache() -> None:
    store = ReplitObjectMediaStore(key_prefix="uploads/")

    class FakeClient:
        def __init__(self) -> None:
            self.downloads = 0
            self.lists = 0
            self.exists_calls = 0

        def list(self, prefix: str, max_results: int = 1):
            self.lists += 1
            return []

        def exists(self, key: str) -> bool:
            self.exists_calls += 1
            return True

        def download_as_bytes(self, key: str) -> bytes:
            self.downloads += 1
            return b"image-bytes"

        def upload_from_bytes(self, key: str, data: bytes) -> None:
            return None

    fake = FakeClient()
    store._client = fake
    store.ensure_ready()
    store.ensure_ready()
    assert fake.lists == 1
    assert store.get_bytes("a.png") == b"image-bytes"
    assert store.get_bytes("a.png") == b"image-bytes"
    assert fake.downloads == 1
    assert fake.exists_calls == 0
    store.put_bytes("a.png", b"image-bytes")
    assert store.get_bytes("a.png") == b"image-bytes"
    assert fake.downloads == 2


def test_replit_media_missing_and_failed_reads_are_not_cached() -> None:
    store = ReplitObjectMediaStore(key_prefix="uploads/")

    class FakeClient:
        def __init__(self) -> None:
            self.downloads = 0
            self.mode = "missing"

        def download_as_bytes(self, key: str):
            self.downloads += 1
            if self.mode == "missing":
                raise FileNotFoundError(key)
            if self.mode == "fail":
                raise RuntimeError("storage unavailable")
            return b"recovered"

    fake = FakeClient()
    store._client = fake
    store._ready_checked = True
    assert store.get_bytes("missing.png") is None
    assert fake.downloads == 2
    fake.mode = "fail"
    assert store.get_bytes("missing.png") is None
    fake.mode = "ok"
    assert store.get_bytes("missing.png") == b"recovered"


def test_media_cache_does_not_keep_bytes_replaced_during_a_read(tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "media")
    store.put_bytes("shot.png", b"one")
    generation = store._cache_generation("shot.png")
    store.put_bytes("shot.png", b"two")
    store._cache_put("shot.png", b"one", generation)
    assert store.get_bytes("shot.png") == b"two"
    store.delete("shot.png")
    store._cache_put("shot.png", b"two", generation)
    assert store.get_bytes("shot.png") is None


def _count_compiles(store: PlatformStore, monkeypatch) -> dict:
    calls = {"n": 0}
    original = store._compile_report_packets

    def counted():
        calls["n"] += 1
        return original()

    monkeypatch.setattr(store, "_compile_report_packets", counted)
    return calls


def test_report_cache_rebuilds_after_schedule_weather_and_external_packet_changes(
    tmp_path, monkeypatch
):
    store = _store(tmp_path, monkeypatch)
    _add_case(store)
    calls = _count_compiles(store, monkeypatch)
    store._report_packets()
    store._report_packets()
    assert calls["n"] == 1

    store.save_platform_settings({"weeklyAt": "10:00"})
    store._report_packets()
    assert calls["n"] == 2

    with store._sessions() as session:
        session.add(
            WeatherHourlyReadingRow(
                id="wx-1",
                station_id="st-1",
                project="Jafurah",
                location="Pad",
                observed_on=date(2026, 11, 15),
                hour=8,
                temp_c=40.0,
                status="ok",
                updated_at=datetime(2026, 11, 15, 8, tzinfo=AST),
            )
        )
        session.commit()
    store._report_packets()
    assert calls["n"] == 3

    store.save_weather([])
    store._report_packets()
    assert calls["n"] == 4

    with store._sessions() as session:
        row = session.get(AppStateRow, "report_packets")
        packets = list(row.value) if row and isinstance(row.value, list) else []
        if packets:
            packets[0] = {**packets[0], "label": str(packets[0].get("label") or "") + " "}
            row.value = packets
            session.commit()
    store._report_packets()
    assert calls["n"] == 5
    store._engine.dispose()
    get_settings.cache_clear()


def test_weekly_compile_at_sunday_0900_riyadh_is_not_held_by_cache(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    clock = {"now": datetime(2026, 11, 22, 8, 59, tzinfo=AST)}
    monkeypatch.setattr(store, "_report_local_now", lambda: clock["now"])
    _add_case(store)
    before = [
        item
        for item in store._report_packets()
        if item.get("kind") == "weekly" and item.get("scope") == "Jafurah"
    ]
    assert before
    assert before[0]["status"] == "Compiling"

    clock["now"] = datetime(2026, 11, 22, 9, 0, tzinfo=AST)
    after = [
        item
        for item in store._report_packets()
        if item.get("id") == before[0]["id"]
    ]
    assert after
    assert after[0]["status"] != "Compiling"
    store._engine.dispose()
    get_settings.cache_clear()


def test_compile_notification_dispatch_runs_once_for_unchanged_packets(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 23, 12, tzinfo=AST)
    )
    calls = {"n": 0}

    def counted(packets):
        calls["n"] += 1
        return packets

    monkeypatch.setattr(store, "_dispatch_compile_notifications", counted)
    _add_case(store)
    first = store._report_packets()
    second = store._report_packets()
    assert calls["n"] == 1
    assert [item.get("id") for item in first] == [item.get("id") for item in second]
    assert len({item.get("id") for item in second}) == len(second)
    store._engine.dispose()
    get_settings.cache_clear()
