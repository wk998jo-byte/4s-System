"""Data integrity regressions. Every write uses a disposable SQLite database."""

from datetime import date, datetime, time

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.engine import sqlite_file_url
from app.db.models import AppStateRow, ContactRow, UserRow, WeatherHourlyReadingRow
from app.main import create_app
from app.schemas.scc import AiCameraCreate, HwRegisterCreate
from app.services.auth import hash_password
from app.services.platform_store import AST, PlatformStore
from tests.test_phase4_production import _patch_store


@pytest.fixture()
def store(tmp_path, monkeypatch):
    for key in ("SEED_DEMO_CASES", "SEED_DEMO_USERS", "SEED_DEMO_FIXTURES"):
        monkeypatch.setenv(key, "false")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USERNAME", "")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "")
    get_settings.cache_clear()
    result = PlatformStore(database_url=sqlite_file_url(tmp_path / "accuracy.db"))
    monkeypatch.setattr(result, "_report_local_now", lambda: datetime(2026, 11, 15, 12, tzinfo=AST))
    # No email/outbox effects from report compilation in tests.
    monkeypatch.setattr(result, "_dispatch_compile_notifications", lambda packets: packets)
    yield result
    result._engine.dispose()
    get_settings.cache_clear()


def add_case(store, project="Jafurah", day=date(2026, 11, 15)):
    return store.create_ai_camera(AiCameraCreate(
        project_id=next(p["id"] for p in store.catalog.get("project") if p["label"] == project),
        location="Isolated test", occurred_on=day, occurred_time=time(10),
        alert_summary="Isolated accuracy test",
        alert_type_id=store.catalog.get("alert_type")[0]["id"],
        category_id=store.catalog.get("ai_camera_category")[0]["id"],
        risk_level_id=store.catalog.get("risk_level")[0]["id"],
        detection_method_id=store.catalog.get("detection_method")[0]["id"],
        reported_by="Isolated test operator",
    ))


def test_empty_inventory_transfers_reports_and_dashboard(store):
    hw = store.get_hw()
    assert hw["all_projects"] == 0
    assert sum(sum(v.values()) for v in hw["project_counts"].values()) == 0
    assert sum(sum(v.values()) for v in hw["department_counts"].values()) == 0
    assert hw["project_counts"]  # retain selectable projects and device categories
    assert store.get_hw_register() == {"items": [], "total": 0}
    assert store.get_hw_transfers() == {"items": [], "register": []}
    for _ in range(2):
        reports = store.reports(user={"role": "admin"})
        assert reports["packets"] == []
        assert reports["report_counts"] == {
            "stored_packets": 0,
            "generated": {"daily": 0, "weekly": 0, "monthly": 0},
        }
    with store._sessions() as session:
        assert session.get(AppStateRow, "report_packets") is None
        assert session.get(AppStateRow, "hw_transfers") is None
    for view in ("overall", "projects", "departments"):
        overview = store.dashboard(period="all", view=view)
        assert overview["kpis"]["total"] == 0
        assert all(v == 0 for v in overview["by_status"].values())


def test_legacy_empty_calendar_packets_are_retained_not_completed(store):
    projects = ["Jafurah", "Yanbu", "MGS", "Ras Tanura"]
    old = [
        *store._rebuild_daily_packets([], projects),
        *store._rebuild_weekly_packets([], projects),
        *store._rebuild_monthly_packets([], projects),
    ]
    # 30 days × 5 scopes + 6 weeks × 5 + 6 months × 5
    assert len(old) == 210
    store._save_report_packets(old)
    reports = store.reports()
    # Lists hide everything before 2026-11-15 (1 day + 1 week + 1 month × 5 scopes).
    assert len(reports["packets"]) == 15
    assert {p["id"] for p in reports["packets"]} <= {p["id"] for p in old}
    assert all(
        (p["b"] if p["kind"] == "monthly" else p["a"]) >= "2026-11-15"
        for p in reports["packets"]
    )
    assert {p["status"] for p in reports["packets"]} == {"No source data"}
    assert reports["report_counts"]["generated"] == {"daily": 0, "weekly": 0, "monthly": 0}
    assert store._report_ready_notifications() == []
    with pytest.raises(ValueError, match="not been generated"):
        store.sign_report(old[30]["id"], actor="Test HSE", signature="test.png", role="dept_hse")
    with store._sessions() as session:
        assert len(session.get(AppStateRow, "report_packets").value) == 210


def test_real_data_compiles_only_matching_periods_and_persists_counts(store):
    add_case(store)
    reports = store.reports()
    packets = reports["packets"]
    # One active day/week/month × (project + All projects); no empty calendar filler.
    # History starts 2026-11-15; fixture "now" is that same day so week/month still compile.
    assert len(packets) == 6
    assert {p["kind"] for p in packets} == {"daily", "weekly", "monthly"}
    assert {p["scope"] for p in packets} == {"Jafurah", "All projects"}
    assert {p["a"] for p in packets if p["kind"] == "daily"} == {"2026-11-15"}
    assert {p["a"] for p in packets if p["kind"] == "weekly"} == {"2026-11-15"}
    assert {p["a"] for p in packets if p["kind"] == "monthly"} == {"2026-11-01"}
    assert all(p["status"] == "Compiling" for p in packets if p["kind"] == "daily")
    assert all(p["status"] == "Compiling" for p in packets if p["kind"] == "weekly")
    assert all(p["status"] == "Compiling" for p in packets if p["kind"] == "monthly")
    assert reports["report_counts"]["generated"] == {"daily": 0, "weekly": 0, "monthly": 0}
    with store._sessions() as session:
        assert session.get(AppStateRow, "report_packets").value == packets
    assert store.reports()["packets"] == packets


def test_empty_calendar_periods_never_send_compile_notifications(store, monkeypatch):
    deliveries = []
    monkeypatch.setattr("app.services.report_mail.send_report_ready_notice",
                        lambda **kwargs: deliveries.append(kwargs))
    monkeypatch.setattr(store, "_dispatch_compile_notifications",
                        PlatformStore._dispatch_compile_notifications.__get__(store))
    store._save_report_packets([
        *store._rebuild_weekly_packets([], ["Jafurah"]),
        *store._rebuild_monthly_packets([], ["Jafurah"]),
    ])
    store.reports()
    assert deliveries == []


def test_daily_cutoff_and_monthly_signatures_remain_functional(store, monkeypatch):
    add_case(store, day=date(2026, 11, 15))
    dailies = [p for p in store.reports()["packets"] if p["kind"] == "daily"]
    assert dailies
    assert all(p["status"] == "Compiling" for p in dailies)
    monkeypatch.setattr(store, "_report_local_now", lambda: datetime(2026, 11, 15, 23, 59, tzinfo=AST))
    dailies = [p for p in store.reports()["packets"] if p["kind"] == "daily"]
    assert all(p["status"] == "Generated" for p in dailies)
    add_case(store, day=date(2026, 10, 25))
    # October stays in storage for sign-off tests, but is hidden from report lists.
    assert not any(
        p.get("a") == "2026-10-01" for p in store.reports()["packets"] if p["kind"] == "monthly"
    )
    monthly = next(
        p
        for p in store._report_packets()
        if p["kind"] == "monthly" and p["a"] == "2026-10-01" and p["scope"] == "Jafurah"
    )
    first = store.sign_report(monthly["id"], actor="Test HSE", signature="hse.png", role="dept_hse")
    assert first["status"] == "Awaiting Admin review"
    with pytest.raises(ValueError, match="review"):
        store.sign_report(
            monthly["id"], actor="Test PM", signature="early.png", role="receiver"
        )
    reviewed = store.sign_report(
        monthly["id"], actor="Test Admin", signature="admin.png", role="admin"
    )
    assert reviewed["status"] == "Awaiting PM approval"
    signed = store.sign_report(
        monthly["id"], actor="Test PM", signature="pm.png", role="receiver"
    )
    assert signed["status"] == "Signed"
    assert store.get_report_packet(signed["id"]) == signed


def test_report_history_hides_packets_before_nov_15(store):
    add_case(store, day=date(2026, 11, 10))
    add_case(store, day=date(2026, 11, 15))
    packets = store.reports()["packets"]
    assert packets
    assert all(
        (p["b"] if p["kind"] == "monthly" else p["a"]) >= "2026-11-15"
        for p in packets
        if p["kind"] in {"daily", "weekly", "monthly"}
    )
    assert "2026-11-10" not in {p["a"] for p in packets if p["kind"] == "daily"}
    assert "2026-11-08" not in {p["a"] for p in packets if p["kind"] == "weekly"}
    # Storage still retains the earlier source week/day.
    stored = store._report_packets()
    assert "2026-11-10" in {p["a"] for p in stored if p["kind"] == "daily"}


def test_weekly_signature_and_scoped_reports_remain_functional(store, monkeypatch):
    # Advance past Sat 21 Nov so the Nov 15–21 week is finalized and visible.
    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 22, 12, tzinfo=AST)
    )
    add_case(store, day=date(2026, 11, 15))
    add_case(store, project="Yanbu", day=date(2026, 11, 16))
    scoped = store.reports(user={"projects": ["Yanbu"]})["packets"]
    # Scoped users see Yanbu packs only — never All projects.
    assert scoped
    assert all(p["scope"] == "Yanbu" for p in scoped)
    yanbu_weekly = next(p for p in scoped if p["kind"] == "weekly")
    assert yanbu_weekly["status"] == "Awaiting HSE signature"
    # Project weekly: Dept HSE approves alone (no Admin step).
    with pytest.raises(ValueError, match="All projects"):
        store.sign_report(
            yanbu_weekly["id"], actor="Test Admin", signature="admin.png", role="admin"
        )
    approved = store.sign_report(
        yanbu_weekly["id"], actor="Test HSE", signature="hse.png", role="dept_hse"
    )
    assert approved["status"] == "Signed"
    assert approved.get("signed")
    assert not approved.get("admin_signed")
    # All projects weekly: either Admin or HSE may sign first; both required.
    all_weekly = next(
        p
        for p in store.reports()["packets"]
        if p["kind"] == "weekly" and p["scope"] == "All projects"
    )
    with pytest.raises(ValueError, match="Only Dept HSE or Admin"):
        store.sign_report(
            all_weekly["id"], actor="Test PM", signature="pm.png", role="receiver"
        )
    admin_first = store.sign_report(
        all_weekly["id"], actor="Test Admin", signature="admin.png", role="admin"
    )
    assert admin_first["status"] == "Awaiting HSE signature"
    assert admin_first.get("admin_signed")
    assert not admin_first.get("signed")
    signed = store.sign_report(
        all_weekly["id"], actor="Test HSE", signature="hse.png", role="dept_hse"
    )
    assert signed["status"] == "Signed"
    assert signed.get("signed")
    assert signed.get("admin_signed")


def test_admin_gets_weekly_report_sign_notifications(store, monkeypatch):
    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 22, 12, tzinfo=AST)
    )
    add_case(store, day=date(2026, 11, 15))
    store.reports()  # compile packets
    admin = {"role": "admin", "projects": ["*"]}
    # Admin notices appear as soon as All-projects weekly is awaiting (HSE optional first).
    notes = store.overdue_notifications(admin)
    report_notes = [n for n in notes["items"] if n["state"] == "report"]
    assert report_notes
    assert all(n["record_label"] == "Weekly report" for n in report_notes)
    assert all(n.get("project") == "All projects" for n in report_notes)
    assert notes["counts"]["report"] == len(report_notes)
    for packet in store.reports()["packets"]:
        if packet.get("kind") != "weekly" or packet.get("scope") != "All projects":
            continue
        if not packet.get("admin_signed"):
            store.sign_report(
                packet["id"], actor="Test Admin", signature="admin.png", role="admin"
            )
    cleared = store.overdue_notifications(admin)
    assert cleared["counts"]["report"] == 0
    assert all(n["state"] != "report" for n in cleared["items"])


def test_weekly_compiling_is_not_signable(store):
    add_case(store, day=date(2026, 11, 15))
    weekly = next(p for p in store.reports()["packets"] if p["kind"] == "weekly")
    assert weekly["status"] == "Compiling"
    with pytest.raises(ValueError, match="not been generated"):
        store.sign_report(weekly["id"], actor="Test HSE", signature="hse.png", role="dept_hse")


def test_signed_and_issued_history_survives_empty_source_and_old_windows(store):
    stamp = {"by": "Test HSE", "signature": "signature.png", "at": "2020-01-01T00:00:00Z"}
    old = [
        {"id": "WR-ARCHIVE", "kind": "weekly", "scope": "Jafurah", "a": "2020-01-01",
         "b": "2020-01-07", "status": "Signed", "signed": stamp, "admin_signed": stamp,
         "label": "Archive"},
        {"id": "MR-ARCHIVE", "kind": "monthly", "scope": "Jafurah", "a": "2020-01-01",
         "b": "2020-01-31", "status": "Issued", "signed": stamp, "pm_signed": stamp,
         "issued": {"by": "Test admin", "at": "2020-02-01"}, "label": "Archive"},
    ]
    store._save_report_packets(old)
    # Pre-history packs stay stored but are hidden from lists/notifications.
    assert store.reports()["packets"] == []
    assert store._report_packets_snapshot() == []
    assert {p["id"] for p in store._report_packets()} >= {"WR-ARCHIVE", "MR-ARCHIVE"}


def test_weather_only_reports_use_real_readings_not_station_definitions(store):
    def weather_row(row_id, day, **kwargs):
        return WeatherHourlyReadingRow(
            id=row_id, station_id="WS-JF-01", project="Jafurah", location="Isolated test",
            observed_on=day, hour=7, updated_at=datetime(2026, 11, 15, tzinfo=AST), **kwargs,
        )
    with store._sessions() as session:
        session.add(weather_row("stub", date(2026, 11, 9), status="missing"))
        session.commit()
    assert store.reports()["packets"] == []
    with store._sessions() as session:
        session.add(weather_row("actual", date(2026, 11, 15), status="ok", temp_c=0))
        session.commit()
    packets = store.reports()["packets"]
    assert len(packets) == 6  # daily/weekly/monthly × (Jafurah + All)
    assert {p["a"] for p in packets if p["kind"] == "daily"} == {"2026-11-15"}


def test_hw_import_accepts_departments_and_location_aliases(store):
    from io import BytesIO

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["Device", "Serial Number", "Status", "Project"])
    ws.append(["GPS", "GPS-DEPT-1", "Installed", "Logistics"])
    ws.append(["GPS", "GPS-DEPT-2", "In Stock", "Salasil RMD"])
    ws.append(["GPS", "GPS-DEPT-3", "Installed", "YANBU"])
    ws.append(["GPS", "GPS-DEPT-7", "Installed", "Logistic"])
    ws.append(["GPS", "GPS-DEPT-4", "Installed", "Medical Devision"])
    ws.append(["GPS", "GPS-DEPT-5", "Installed", "4S Dept"])
    ws.append(["GPS", "GPS-DEPT-6", "Installed", "Unknown Yard"])
    buf = BytesIO()
    wb.save(buf)
    result = store.import_hw_register_excel(buf.getvalue())
    assert result["added"] == 5
    assert result["imported"] == 5
    assert any("Unknown Yard" in err for err in result["skipped_errors"])
    assert any("Logistic" in err for err in result["skipped_errors"])
    hw = store.get_hw()
    assert hw["department_counts"]["Logistics"]["GPS"] == 1
    assert hw["department_counts"]["Salasil RMD Yard"]["GPS"] == 1
    assert hw["department_counts"]["4S Department"]["GPS"] == 1
    assert hw["project_counts"]["Yanbu"]["GPS"] == 1
    assert hw["project_counts"]["Medical Division"]["GPS"] == 1
    serials = {item["serial"]: item["project"] for item in store.get_hw_register()["items"]}
    assert serials["GPS-DEPT-1"] == "Logistics"
    assert serials["GPS-DEPT-2"] == "Salasil RMD Yard"
    assert serials["GPS-DEPT-3"] == "Yanbu"


def test_admin_added_department_is_accepted_on_hw_import(store):
    from io import BytesIO

    from openpyxl import Workbook

    store.catalog.add("department", "Khurais")
    wb = Workbook()
    ws = wb.active
    ws.append(["Device", "Serial Number", "Status", "Project"])
    ws.append(["GPS", "GPS-KHURAIS-1", "Installed", "KHURAIS"])
    buf = BytesIO()
    wb.save(buf)
    result = store.import_hw_register_excel(buf.getvalue())
    assert result["added"] == 1
    assert result["skipped_errors"] == []
    assert store.get_hw()["department_counts"]["Khurais"]["GPS"] == 1
    assert store.get_hw_register()["items"][0]["project"] == "Khurais"


def test_admin_added_departments_stay_active_after_catalog_seed(store):
    from app.db.models import ListItemRow

    with store._sessions() as session:
        session.add(
            ListItemRow(
                id="dept-custom-khurais",
                list_type="department",
                label="Khurais",
                is_active=True,
                sort_order=99,
            )
        )
        session.commit()
    store._seed_asset_classifications()
    labels = {
        item["label"]: item["is_active"]
        for item in store.catalog.get("department", active_only=False)
    }
    assert labels.get("Khurais") is True
    assert labels.get("Logistics") is True


def test_register_and_inventory_round_trip(store):
    created = store.add_hw_register_item(HwRegisterCreate(
        device="Smart Watch", serial="TEST-SW-1", status="Assigned", project="Yanbu",
    ))
    assert created["hw"]["all_projects"] == 1
    assert store.get_hw()["project_counts"]["Yanbu"]["Smart Watch"] == 1
    assert store.get_hw_register()["items"][0]["status"] == "Assigned"
    store.update_hw_register_status(created["item"]["id"], "Lost")
    assert store.get_hw_register()["items"][0]["status"] == "Lost"
    assert store.get_hw()["all_projects"] == 1
    with pytest.raises(ValueError):
        store.update_hw_register_status(created["item"]["id"], "Invented")

def test_weekly_weather_aggregation_does_not_invent_daily_readings(store):
    sources = {("Jafurah", "2026-11-08", "weekly_weather"), ("Jafurah", "2026-11-14", "weekly_weather")}
    assert not store._packet_has_source({
        "kind": "daily", "scope": "All projects", "a": "2026-11-08", "b": "2026-11-08",
    }, sources)
    assert store._packet_has_source({
        "kind": "weekly", "scope": "Jafurah", "a": "2026-11-08", "b": "2026-11-14",
    }, sources)
    assert store._packet_has_source({
        "kind": "monthly", "scope": "Jafurah", "a": "2026-11-01", "b": "2026-11-30",
    }, sources)


def test_weekly_weather_auto_logs_after_week_ends(store, monkeypatch):
    # Fixture "now" is Sun 15 Nov — prior week Sun 8–Sat 14 is already finalized.
    with store._sessions() as session:
        session.add(
            WeatherHourlyReadingRow(
                id="auto-wx-1",
                station_id="WS-JF-01",
                project="Jafurah",
                location="Riyas Laydown",
                observed_on=date(2026, 11, 10),
                hour=10,
                temp_c=36.0,
                rh_percent=40.0,
                heat_index=38.0,
                status="ok",
                updated_at=datetime(2026, 11, 10, 10, tzinfo=AST),
            )
        )
        session.commit()
    created = store.ensure_auto_weather_weekly_logs()
    assert len(created) == 1
    assert created[0]["project"] == "Jafurah"
    assert created[0]["weekStartIso"] == "2026-11-08"
    assert created[0]["submittedBy"] == "System (auto)"
    assert created[0]["hoursLogged"] >= 1
    # Idempotent — never duplicates or overwrites.
    assert store.ensure_auto_weather_weekly_logs() == []
    listed = store.list_weather_weekly_logs(["Jafurah"])
    assert len(listed) == 1
    assert listed[0]["id"] == created[0]["id"]
    # Current in-progress week is not auto-logged yet.
    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 14, 12, tzinfo=AST)
    )
    with store._sessions() as session:
        session.add(
            WeatherHourlyReadingRow(
                id="auto-wx-early",
                station_id="WS-JF-01",
                project="Jafurah",
                location="Riyas Laydown",
                observed_on=date(2026, 11, 14),
                hour=9,
                temp_c=34.0,
                rh_percent=35.0,
                heat_index=35.0,
                status="ok",
                updated_at=datetime(2026, 11, 14, 9, tzinfo=AST),
            )
        )
        session.commit()
    # Saturday noon is before default Sunday 09:00 compile — week still open.
    assert store.ensure_auto_weather_weekly_logs() == []


def test_weekly_compiles_sunday_morning_after_saturday_week_end(store, monkeypatch):
    """Sun–Sat data window; compile on next Sunday at weeklyAt (default 09:00)."""
    # Week under test: Sun 15 – Sat 21 Nov. Compile = Sun 22 Nov 09:00 AST.
    add_case(store, day=date(2026, 11, 15))
    add_case(store, day=date(2026, 11, 21))
    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 22, 8, 59, tzinfo=AST)
    )
    early = next(
        p
        for p in store.reports()["packets"]
        if p["kind"] == "weekly" and p["a"] == "2026-11-15" and p["scope"] == "Jafurah"
    )
    assert early["b"] == "2026-11-21"
    assert early["status"] == "Compiling"

    monkeypatch.setattr(
        store, "_report_local_now", lambda: datetime(2026, 11, 22, 9, 0, tzinfo=AST)
    )
    ready = next(
        p
        for p in store.reports()["packets"]
        if p["kind"] == "weekly" and p["a"] == "2026-11-15" and p["scope"] == "Jafurah"
    )
    assert ready["b"] == "2026-11-21"
    assert ready["status"] == "Awaiting HSE signature"
    # Sunday-dated work belongs to the next week, not this pack.
    add_case(store, day=date(2026, 11, 22))
    sunday_week = next(
        p
        for p in store.reports()["packets"]
        if p["kind"] == "weekly" and p["a"] == "2026-11-22" and p["scope"] == "Jafurah"
    )
    assert sunday_week["b"] == "2026-11-28"
    assert sunday_week["status"] == "Compiling"


def test_transfer_is_saved_not_synthesized_and_receipt_survives_reload(store):
    created = store.create_hw_transfer({
        "from": "Warehouse", "to": "Jafurah", "type": "Smart Helmet",
        "kind": "delivery", "qty": 1, "serials": ["TEST-SH-1"], "receiver": "Test receiver",
    }, actor="Test sender")
    assert len(store.get_hw_transfers()["items"]) == 1
    assert store.get_hw_transfers()["items"][0] == created["item"]
    received = store.receive_hw_transfer(created["item"]["id"], actor="Test receiver")
    assert received["status"] == "received"
    assert store.get_hw_transfers()["items"][0]["status"] == "received"
    with pytest.raises(KeyError):
        store.receive_hw_transfer("NONEXISTENT", actor="Test receiver")
    with pytest.raises(ValueError):
        store.create_hw_transfer({"qty": 2, "serials": ["one"]}, actor="Test")


def test_reporting_does_not_change_protected_company_data(store):
    with store._sessions() as session:
        session.add(UserRow(
            id="fixture-admin", username="fixture-admin", display_name="Test admin", role="admin",
            password_hash="isolated-test-hash", projects=["Jafurah"], is_active=True,
        ))
        session.add(ContactRow(
            id="fixture-contact", project_id="fixture-project", project="Jafurah",
            category="key_project_personnel", name="Test contact",
            contact_number="test-contact", email="fixture@example.invalid",
        ))
        session.add(AppStateRow(key="protected_test_marker", value=True))
        kp = session.get(AppStateRow, "key_personnel")
        kp.value = {"Test project": {"groups": [{"name": "Test group", "rows": [{"name": "Test person"}]}]}}
        session.commit()

    def snapshot():
        with store._sessions() as session:
            return {
                "personnel": session.get(AppStateRow, "key_personnel").value,
                "contacts": [(r.id, r.name, r.contact_number, r.email) for r in session.query(ContactRow).all()],
                "users": [(r.id, r.role, r.password_hash, r.projects) for r in session.query(UserRow).all()],
                "projects": store.catalog.get("project"), "departments": store.catalog.get("department"),
                "classifications": store.asset_meta(),
            }
    before = snapshot()
    store.reports()
    store.get_hw()
    store.get_hw_transfers()
    assert snapshot() == before


def test_authenticated_api_empty_states_and_saved_transfer_permissions(store, monkeypatch):
    with store._sessions() as session:
        for role in ("admin", "operator", "receiver"):
            session.add(UserRow(
                id=f"api-test-{role}", username=f"api-test-{role}", display_name=f"Test {role}",
                role=role, password_hash=hash_password("IsolatedTestOnly2026!"), is_active=True,
                projects=None if role == "admin" else ["Jafurah"],
            ))
        session.commit()
    _patch_store(monkeypatch, store)
    with TestClient(create_app()) as client:
        def headers(role):
            login = client.post("/api/v1/auth/login", json={
                "username": f"api-test-{role}", "password": "IsolatedTestOnly2026!",
            })
            assert login.status_code == 200, login.text
            return {"Authorization": f"Bearer {login.json()['access_token']}"}
        admin, operator, receiver = headers("admin"), headers("operator"), headers("receiver")
        assert client.get("/api/v1/hw", headers=admin).json()["all_projects"] == 0
        assert client.get("/api/v1/hw/register", headers=admin).json()["items"] == []
        assert client.get("/api/v1/hw/transfers", headers=admin).json()["items"] == []
        reports = client.get("/api/v1/reports", headers=admin)
        assert reports.status_code == 200
        assert reports.json()["packets"] == []
        assert client.get("/api/v1/dashboard/overview?period=all", headers=admin).json()["kpis"]["total"] == 0
        payload = {"from": "Warehouse", "to": "Jafurah", "type": "Smart Helmet",
                   "kind": "delivery", "qty": 1, "serials": ["API-TEST-1"]}
        assert client.post("/api/v1/hw/transfers", json=payload, headers=operator).status_code == 403
        saved = client.post("/api/v1/hw/transfers", json=payload, headers=admin)
        assert saved.status_code == 201, saved.text
        assert client.get("/api/v1/hw/transfers", headers=admin).json()["items"] == saved.json()["items"]
        assert client.post("/api/v1/hw/transfers/MISSING/receive", headers=admin).status_code == 403
        missing = client.post("/api/v1/hw/transfers/MISSING/receive", headers=receiver)
        assert missing.status_code == 404
        received = client.post(f"/api/v1/hw/transfers/{saved.json()['item']['id']}/receive", headers=receiver)
        assert received.status_code == 200
        register = store.add_hw_register_item(HwRegisterCreate(
            device="Smart Helmet", serial="API-TEST-1", status="In Stock", project="Jafurah",
        ))
        path = f"/api/v1/hw/register/{register['item']['id']}/status"
        assert client.patch(path, json={"status": "Lost"}, headers=operator).status_code == 403
        changed = client.patch(path, json={"status": "Lost"}, headers=admin)
        assert changed.status_code == 200
        assert client.get("/api/v1/hw/register", headers=admin).json()["items"][0]["status"] == "Lost"
