"""SCC operational store backed by SQLite (or DATABASE_URL).

Unauthenticated prototype. PostgreSQL is supported if DATABASE_URL is set.
"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import hashlib
import secrets
from secrets import token_urlsafe
from threading import RLock
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, text
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.db.engine import make_engine, make_session_factory, resolve_database_url
from app.db.models import (
    AppStateRow,
    AssetClassificationRow,
    AuditEventRow,
    CaseRow,
    ContactRow,
    ListItemRow,
    SessionRow,
    UserRow,
    WeatherHourlyReadingRow,
    WeatherWeeklyLogRow,
)
from app.services.auth import (
    ROLES,
    SEED_USERS,
    capabilities,
    hash_password,
    validate_password_strength,
    verify_password,
)
from app.services.catalog import CONTACT_CATEGORIES, Catalog
from app.services.project_access import (
    ALL_PROJECTS_SENTINEL,
    can_access_project,
    can_view_report,
    can_view_transfer,
    has_explicit_all_projects,
    project_scope,
)
from app.services.itqan_import import (
    itqan_violation_label,
    normalise_badge,
    parse_itqan_sheet,
    parse_violation_datetime,
    source_type_for_violation,
)
from app.services.uploads import ensure_demo_image
from app.services.week import week_from_date

try:
    AST = ZoneInfo("Asia/Riyadh")
except ZoneInfoNotFoundError:
    AST = timezone(timedelta(hours=3))
# Reports UI / notifications only show packets from this date onward.
# Older packs remain stored (and signable by id) but are hidden from lists.
REPORT_HISTORY_START = date(2026, 11, 15)
ITQAN_CLOSE_OUT = "The Violation has been uploaded in ITQAN"
ITQAN_STATUS_DEFAULT = "Under Announcement"
RECOVERY_CODE_TTL_MINUTES = 15
RECOVERY_MAX_ATTEMPTS = 5
RECOVERY_RESEND_SECONDS = 60
RECOVERY_REQUEST_MESSAGE = (
    "If the account details match, a recovery code will be emailed shortly."
)
RECOVERY_RESET_ERROR = "Invalid or expired recovery code. Request a new code."
ITQAN_SOURCE_LABELS = {
    "dashcam": "Dashcam Observation",
    "speed": "Speed Violation",
}
DASHCAM_TO_ITQAN_VIOLATION = {
    "mobile phone use": "Using Mobile Phone",
    "using phone": "Using Mobile Phone",
    "seat belt": "Not Using Seat Belt",
    "over passengers": "Negligence / Reckless Driving",
    "tampering": "Tampering with Device",
    "camera covered": "Tampering with Device",
    "smoking": "Negligence / Reckless Driving",
}
LIST_FIELD_KEYS = {
    "alert_type": ["alert_type"],
    "risk_level": ["risk_level"],
    "dashcam_observation_type": ["violation_type"],
    "ai_camera_category": ["category"],
    "speed_violation_type": ["speed_violation_type"],
    "detection_method": ["detection_method"],
    "vehicle_type": ["vehicle_type"],
    "model": ["model"],
    "dashcam_alert_summary": ["alert_summary"],
    "sos_source": ["source"],
    "itqan_violation_type": ["violation_type"],
    "itqan_status": ["itqan_status"],
}
WEATHER_HOURS = [
    "7:00 AM",
    "9:00 AM",
    "10:00 AM",
    "12:00 PM",
    "1:00 PM",
    "2:00 PM",
]
WEATHER_DAY_HOURS = (7, 8, 9, 10, 11, 12, 13, 14)
WEATHER_STATIONS = [
    {"id": "WS-JF-01", "project": "Jafurah", "loc": "Riyas Laydown"},
    {"id": "WS-YB-01", "project": "Yanbu", "loc": "Tank Farm Gate"},
    {"id": "WS-YB-02", "project": "Yanbu", "loc": "Marine Area"},
    {"id": "WS-MG-01", "project": "MGS", "loc": "Pump Station 2"},
    {"id": "WS-RT-01", "project": "Ras Tanura", "loc": "North Pier"},
]


def _heat_category(h: float) -> dict:
    """Heat-index danger bands aligned with the Weather Monitoring reference chart."""
    if h >= 52:
        return {
            "level": 4,
            "name": "Extreme Danger",
            "prevention": (
                "Work/rest 20:10. 1 cup water every 10 minutes. "
                "Apply progressive controls (Sec. 13.4.2(F)). Heat stroke imminent."
            ),
        }
    if h >= 39:
        return {
            "level": 3,
            "name": "Danger",
            "prevention": (
                "Work/rest 30:10 under shade. 1 cup water every 15 minutes. "
                "Heat cramps, exhaustion or stroke likely with prolonged exposure."
            ),
        }
    if h >= 30:
        return {
            "level": 2,
            "name": "Extreme Caution",
            "prevention": (
                "Work/rest 50:10. Buddy system — no working alone. "
                "1 cup water every 20 minutes."
            ),
        }
    if h >= 25:
        return {
            "level": 1,
            "name": "Caution",
            "prevention": (
                "Normal/scheduled work-rest. Visual monitoring in direct sun "
                "and heavy work. 1 cup water every 20 minutes."
            ),
        }
    return {
        "level": 0,
        "name": "Normal",
        "prevention": "1 cup of water every 20 minutes (1 cup = 250 ml).",
    }


def _calc_heat_index(temp: float, rh: float) -> float:
    return round(
        temp
        + (max(0.0, rh - 40) * 0.08)
        + (max(0.0, temp - 32) * 0.35),
        1,
    )


def _sunday_week_bounds(day: date) -> tuple[date, date]:
    # Python weekday: Mon=0 … Sun=6. Sunday-start week used by Weather V1.
    start = day - timedelta(days=(day.weekday() + 1) % 7)
    end = start + timedelta(days=6)
    return start, end


def _report_packet_visible_in_history(packet: dict, *, start: date | None = None) -> bool:
    """True when a report packet should appear in lists/notifications.

    Daily/weekly: period start on/after the history start.
    Monthly: keep months that overlap the start date (so November stays when
    start is mid-month).
    """
    floor = start or REPORT_HISTORY_START
    floor_iso = floor.isoformat()
    kind = str(packet.get("kind") or "")
    a = str(packet.get("a") or "").strip()
    b = str(packet.get("b") or "").strip()
    if kind == "monthly":
        return bool(b) and b >= floor_iso
    if kind in {"daily", "weekly"}:
        return bool(a) and a >= floor_iso
    return True


def _project_code(name: str, index: int = 0) -> str:
    letters = "".join(ch for ch in name.upper() if ch.isalpha())
    code = (letters[:3] or f"P{index + 1}").ljust(3, "X")[:3]
    return code


def _hour_label(hour: int) -> str:
    suffix = "PM" if hour >= 12 else "AM"
    h12 = 12 if hour % 12 == 0 else hour % 12
    return f"{h12}:00 {suffix}"


def _format_short_day(d: date) -> str:
    mon = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]
    return f"{d.day} {mon[d.month - 1]}"


def _format_day_name(d: date) -> str:
    return ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][d.weekday()]


def _format_submitted_at(dt: datetime) -> str:
    local = dt.astimezone(AST) if dt.tzinfo else dt.replace(tzinfo=timezone.utc).astimezone(AST)
    mon = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]
    return (
        f"{local.day} {mon[local.month - 1]} {local.year}, "
        f"{local.hour:02d}:{local.minute:02d}"
    )


def _speed_summary(kind: str, vehicle: str, permitted: float, recorded: float) -> str:
    exceedance = recorded - permitted
    weight = "light" if "light" in vehicle.lower() else "heavy"
    if kind.upper() == "ROW":
        place = "within the Right of Way (ROW)"
    else:
        place = "on a public road"
    return (
        f"The driver of a {weight} vehicle exceeded the permitted speed limit {place}. "
        f"Permitted speed: {permitted:g} km/h. Recorded speed: {recorded:g} km/h. "
        f"Exceedance: {exceedance:g} km/h."
    )


def _speed_risk_from_exceedance(exceedance: float) -> str:
    if exceedance <= 10:
        return "Low Risk"
    if exceedance <= 20:
        return "Medium Risk"
    return "High Risk"


def _as_speed_kmh(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _refresh_speed_derived_fields(fields: dict, *, risk_level: str | None = None) -> str | None:
    """Keep exceedance, alert summary, and risk aligned with stored speeds."""
    permitted = _as_speed_kmh(fields.get("permitted_speed_kmh"))
    recorded = _as_speed_kmh(fields.get("vehicle_speed_kmh"))
    if permitted is None or recorded is None:
        return risk_level
    exceedance = recorded - permitted
    fields["permitted_speed_kmh"] = permitted
    fields["vehicle_speed_kmh"] = recorded
    fields["exceedance_kmh"] = exceedance
    kind = str(fields.get("speed_violation_type") or "")
    vehicle = str(fields.get("vehicle_type") or "")
    summary = _speed_summary(kind, vehicle, permitted, recorded)
    fields["alert_summary"] = summary
    return _speed_risk_from_exceedance(exceedance)


def _case_dict(row: CaseRow) -> dict:
    created = row.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return {
        "id": row.id,
        "case_id": row.case_id,
        "record_type": row.record_type,
        "status": row.status,
        "project": row.project,
        "department": row.department,
        "title": row.title,
        "date": row.occurred_on.isoformat(),
        "week_year": row.week_year,
        "week_number": row.week_number,
        "risk_level": row.risk_level,
        "created_at": created,
        "fields": dict(row.fields or {}),
    }


def _contact_dict(row: ContactRow) -> dict:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "project": row.project,
        "category": row.category,
        "name": row.name,
        "job_title": row.job_title,
        "role": row.role,
        "contact_number": row.contact_number,
        "email": row.email,
    }


class PlatformStore:
    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = database_url or "sqlite+pysqlite:///:memory:"
        self._engine = make_engine(self.database_url)
        self._sessions = make_session_factory(self._engine)
        self.catalog = Catalog(self._sessions)
        self._lock = RLock()
        self._report_compile_cache: tuple[str, list[dict]] | None = None
        self._report_compile_generation = 0
        self._ensure_state()

    def storage_label(self) -> str:
        url = (self.database_url or "").lower()
        if url.startswith("postgresql") or url.startswith("postgres"):
            return "postgresql"
        if ":memory:" in url:
            return "sqlite_memory"
        return "sqlite"

    def ping_database(self) -> None:
        """Lightweight connectivity check for readiness probes."""
        with self._sessions() as session:
            session.execute(text("SELECT 1"))

    def _ensure_state(self) -> None:
        with self._sessions() as session:
            if session.get(AppStateRow, "case_seq") is None:
                session.add(AppStateRow(key="case_seq", value=1800))
            if session.get(AppStateRow, "weather") is None:
                session.add(AppStateRow(key="weather", value=self._empty_weather()))
            if session.get(AppStateRow, "hw") is None:
                session.add(
                    AppStateRow(
                        key="hw",
                        value={
                            "project": self._empty_hw_project(),
                            "department": self._empty_hw_dept(),
                            "updated_at": None,
                        },
                    )
                )
            session.commit()
        self._migrate_sos_devices_split()
        self._migrate_hw_catalog_v1()
        self._migrate_itqan_status_finished()
        # Synthetic HW counts / named Key Personnel: off in production unless
        # SEED_DEMO_FIXTURES=true (independent of case demos).
        if get_settings().demo_fixtures_enabled:
            self._seed_hw_inventory_v1()
            self._seed_hw_department_v1()
        else:
            self._mark_hw_fixtures_skipped()
        self._migrate_ai_camera_locations_v1()
        self._seed_asset_classifications()
        self._seed_users()
        self._migrate_legacy_null_all_projects_v1()
        self._ensure_sla_deadlines()
        self._seed_key_personnel_v1()
        self._seed_key_personnel_mgs_v2()
        self._seed_key_personnel_yanbu_v3()
        self._seed_key_personnel_ras_tanura_v4()
        self._seed_key_personnel_dhahran_v5()
        self._seed_key_personnel_dhahran_trim_v6()
        # Demo operational cases (SLA/dashcam/speed/SOS/ITQAN) — never in production
        # unless SEED_DEMO_CASES is explicitly enabled.
        if get_settings().demo_cases_enabled:
            self._seed_sla_demo_cases()
            self._seed_dashcam_demo_cases()
            self._seed_speed_demo_cases()
            self._seed_sos_demo_cases()
            self._seed_itqan_demo_cases()

    def _add_seed_user_row(self, session, item: dict) -> None:
        session.add(
            UserRow(
                id=str(uuid4()),
                username=item["username"],
                display_name=item["display_name"],
                badge_number=item.get("badge_number"),
                role=item["role"],
                password_hash=hash_password(item["password"]),
                is_active=True,
                projects=item.get("projects"),
            )
        )

    def _bootstrap_admin_if_configured(self, session) -> bool:
        """Create one admin from env when the user table is empty (production).

        Returns True if an admin was created. Does not use hardcoded passwords.
        """
        settings = get_settings()
        username = (settings.bootstrap_admin_username or "").strip().lower()
        password = settings.bootstrap_admin_password or ""
        if not username or not password:
            return False
        validate_password_strength(password)
        session.add(
            UserRow(
                id=str(uuid4()),
                username=username,
                display_name=(settings.bootstrap_admin_display_name or "Admin").strip()
                or "Admin",
                badge_number=(settings.bootstrap_admin_badge or "A-001").strip()
                or "A-001",
                role="admin",
                password_hash=hash_password(password),
                must_change_password=True,
                is_active=True,
                projects=None,
            )
        )
        return True

    def _seed_users(self) -> None:
        settings = get_settings()
        with self._lock, self._sessions() as session:
            if session.query(UserRow).count() == 0:
                if settings.demo_users_enabled:
                    for item in SEED_USERS:
                        self._add_seed_user_row(session, item)
                else:
                    # Production / locked-down mode: optional env bootstrap only.
                    # Never insert weak default accounts. Existing DBs untouched.
                    self._bootstrap_admin_if_configured(session)
                session.commit()
                return
            # Backfill seed badge numbers / missing prototype users (dev/demo only).
            # Never create default demo accounts in production, and never alter
            # passwords of existing operational users.
            if settings.demo_users_enabled:
                for item in SEED_USERS:
                    row = (
                        session.query(UserRow)
                        .filter(UserRow.username == item["username"])
                        .one_or_none()
                    )
                    if row is None:
                        self._add_seed_user_row(session, item)
                    elif not row.badge_number and item.get("badge_number"):
                        row.badge_number = item["badge_number"]
            # Legacy admin UI briefly saved "project_pm"; that is the same role as receiver.
            session.query(UserRow).filter(UserRow.role == "project_pm").update(
                {UserRow.role: "receiver"}
            )
            session.commit()

    def _user_out(self, row: UserRow) -> dict:
        projects = getattr(row, "projects", None)
        if isinstance(projects, list):
            projects = [str(p) for p in projects]
        else:
            projects = None
        email = getattr(row, "email", None)
        return {
            "id": row.id,
            "username": row.username,
            "display_name": row.display_name,
            "badge_number": row.badge_number,
            "email": (str(email).strip() if email else None) or None,
            "role": row.role,
            "capabilities": capabilities(row.role),
            "projects": projects,
            "must_change_password": bool(
                getattr(row, "must_change_password", False)
            ),
        }

    def _normalize_projects(self, value) -> list[str] | None:
        """Normalize project assignments.

        ``None`` / empty → missing (deny for non-admin).
        Explicit All-projects → ``["*"]``.
        Otherwise a cleaned label list.
        """
        if value is None:
            return None
        if not isinstance(value, list):
            return None
        if has_explicit_all_projects(value):
            return [ALL_PROJECTS_SENTINEL]
        cleaned = [
            str(item).strip()
            for item in value
            if str(item).strip() and str(item).strip() != ALL_PROJECTS_SENTINEL
        ]
        return cleaned or None

    def _migrate_legacy_null_all_projects_v1(self) -> None:
        """Encode legacy Admin-UI All-projects (null/[]) as explicit ``["*"]``.

        Does not invent access for new accounts created after this flag is set:
        those keep ``projects=null`` until an Admin assigns projects or All.
        """
        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "projects_all_sentinel_v1") is not None:
                return
            changed = False
            for row in session.query(UserRow).filter(UserRow.role != "admin").all():
                projects = getattr(row, "projects", None)
                if projects is None or (
                    isinstance(projects, list) and len(projects) == 0
                ):
                    row.projects = [ALL_PROJECTS_SENTINEL]
                    changed = True
            session.add(AppStateRow(key="projects_all_sentinel_v1", value=True))
            if changed:
                session.commit()
            else:
                session.commit()

    def login(self, username: str, password: str) -> dict:
        with self._lock, self._sessions() as session:
            row = (
                session.query(UserRow)
                .filter(UserRow.username == username.strip().lower())
                .one_or_none()
            )
            if not row:
                raise ValueError("Username not found.")
            if not row.is_active:
                raise ValueError("This account is inactive.")
            if not verify_password(password, row.password_hash):
                raise ValueError("Incorrect password.")
            now = datetime.now(timezone.utc)
            settings = get_settings()
            ttl = max(5, int(settings.session_ttl_minutes))
            media_ttl = max(5, int(settings.media_token_ttl_minutes))
            token = token_urlsafe(32)
            media_token = token_urlsafe(32)
            session.add(
                SessionRow(
                    token=token,
                    user_id=row.id,
                    created_at=now,
                    expires_at=now + timedelta(minutes=ttl),
                    purpose="api",
                )
            )
            session.add(
                SessionRow(
                    token=media_token,
                    user_id=row.id,
                    created_at=now,
                    expires_at=now + timedelta(minutes=media_ttl),
                    purpose="media",
                )
            )
            session.commit()
            return {
                "access_token": token,
                "token_type": "bearer",
                "user": self._user_out(row),
                "media_token": media_token,
            }

    def issue_media_token(self, user_id: str) -> str:
        """Mint a fresh attachment token for <img src> (replaces prior media tokens)."""
        with self._lock, self._sessions() as session:
            user = session.get(UserRow, user_id)
            if not user or not user.is_active:
                raise ValueError("User not found or inactive.")
            now = datetime.now(timezone.utc)
            media_ttl = max(5, int(get_settings().media_token_ttl_minutes))
            # Preserve existing valid media tokens across browser tabs.
            # They expire normally and logout still revokes them.
            media_token = token_urlsafe(32)
            session.add(
                SessionRow(
                    token=media_token,
                    user_id=user_id,
                    created_at=now,
                    expires_at=now + timedelta(minutes=media_ttl),
                    purpose="media",
                )
            )
            session.commit()
            return media_token

    def logout(self, token: str) -> None:
        """Invalidate the given token and any sibling media tokens for that user."""
        with self._lock, self._sessions() as session:
            row = session.get(SessionRow, token)
            if not row:
                return
            user_id = row.user_id
            session.delete(row)
            # Drop short-lived media tokens for the same user on logout.
            for sibling in (
                session.query(SessionRow)
                .filter(
                    SessionRow.user_id == user_id,
                    SessionRow.purpose == "media",
                )
                .all()
            ):
                session.delete(sibling)
            session.commit()

    def _session_is_expired(self, session_row: SessionRow) -> bool:
        """True when the session must be rejected.

        Upgrade note: rows created before expires_at existed have NULL expires_at
        and are treated as expired so operators re-authenticate under the new TTL.
        """
        expires = session_row.expires_at
        if expires is None:
            return True
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) > expires

    @staticmethod
    def _hash_recovery_code(code: str) -> str:
        return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()

    def _save_recovery_state(self, session, state, payload: dict) -> None:
        if state:
            state.value = payload
            flag_modified(state, "value")
        else:
            session.add(AppStateRow(key="password_recovery", value=payload))
        session.commit()

    def _clear_recovery_code(self, uname: str) -> None:
        with self._lock, self._sessions() as session:
            state = session.get(AppStateRow, "password_recovery")
            if not state or not isinstance(state.value, dict):
                return
            payload = dict(state.value)
            if payload.pop(uname, None) is None:
                return
            self._save_recovery_state(session, state, payload)

    def request_password_recovery(self, username: str, email: str) -> dict:
        """Email a one-time code when username + email match.

        The reply is identical for unknown accounts, mismatched emails, resend
        cooldowns and delivery failures, so it never reveals whether an account
        exists. The only distinct failure is global: SMTP not configured.
        """
        from app.services.mailer import (
            MailDeliveryError,
            send_plain_email,
            smtp_configured,
        )

        if not smtp_configured():
            # Nothing is stored and nothing is written to disk.
            raise MailDeliveryError(
                "Password recovery email is not available. Contact an administrator."
            )
        neutral = {"ok": True, "message": RECOVERY_REQUEST_MESSAGE}
        uname = (username or "").strip().lower()
        email_in = (email or "").strip().lower()
        if not uname or not email_in or "@" not in email_in:
            return neutral
        now = datetime.now(timezone.utc)
        with self._lock, self._sessions() as session:
            row = (
                session.query(UserRow)
                .filter(UserRow.username == uname)
                .one_or_none()
            )
            stored_email = (
                str(getattr(row, "email", None) or "").strip().lower() if row else ""
            )
            if (
                not row
                or not row.is_active
                or not stored_email
                or stored_email != email_in
            ):
                return neutral
            state = session.get(AppStateRow, "password_recovery")
            payload = dict(state.value) if state and isinstance(state.value, dict) else {}
            prior = payload.get(uname)
            if isinstance(prior, dict):
                try:
                    requested = datetime.fromisoformat(str(prior.get("requested_at")))
                    if requested.tzinfo is None:
                        requested = requested.replace(tzinfo=timezone.utc)
                    # Re-requesting must not be a way to reset the attempt counter.
                    if (now - requested).total_seconds() < RECOVERY_RESEND_SECONDS:
                        return neutral
                except (TypeError, ValueError):
                    pass
            code = f"{secrets.randbelow(1_000_000):06d}"
            payload[uname] = {
                "email": stored_email,
                "code_hash": self._hash_recovery_code(code),
                "expires_at": (
                    now + timedelta(minutes=RECOVERY_CODE_TTL_MINUTES)
                ).isoformat(),
                "requested_at": now.isoformat(),
                "attempts": 0,
            }
            self._save_recovery_state(session, state, payload)
            display = row.display_name
        try:
            send_plain_email(
                to_email=stored_email,
                to_name=display,
                subject="SCC Platform password recovery code",
                body=(
                    f"Hello {display},\n\n"
                    f"Your password recovery code is: {code}\n\n"
                    f"It expires in {RECOVERY_CODE_TTL_MINUTES} minutes and can be used once. "
                    "If you did not request this, ignore this email.\n"
                ),
            )
        except MailDeliveryError:
            # Undeliverable code: discard it. Same reply, so nothing is disclosed.
            self._clear_recovery_code(uname)
        return neutral

    def reset_password_with_recovery_code(
        self, username: str, email: str, code: str, new_password: str
    ) -> dict:
        validate_password_strength(new_password)
        uname = (username or "").strip().lower()
        email_in = (email or "").strip().lower()
        code_in = (code or "").strip()
        if not uname or not email_in or not code_in:
            raise ValueError(RECOVERY_RESET_ERROR)
        with self._lock, self._sessions() as session:
            row = (
                session.query(UserRow)
                .filter(UserRow.username == uname)
                .one_or_none()
            )
            state = session.get(AppStateRow, "password_recovery")
            payload = dict(state.value) if state and isinstance(state.value, dict) else {}
            entry = payload.get(uname) if row is not None and row.is_active else None
            # Unknown user, no pending code, expired, locked out and wrong code all
            # end in the same message so the reply never reveals which case it was.
            if not isinstance(entry, dict):
                raise ValueError(RECOVERY_RESET_ERROR)
            attempts = int(entry.get("attempts") or 0)
            if attempts >= RECOVERY_MAX_ATTEMPTS:
                payload.pop(uname, None)
                self._save_recovery_state(session, state, payload)
                raise ValueError(RECOVERY_RESET_ERROR)
            try:
                expires_at = datetime.fromisoformat(str(entry.get("expires_at") or ""))
            except ValueError:
                expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > expires_at:
                payload.pop(uname, None)
                self._save_recovery_state(session, state, payload)
                raise ValueError(RECOVERY_RESET_ERROR)
            stored_email = str(getattr(row, "email", None) or "").strip().lower()
            code_ok = secrets.compare_digest(
                str(entry.get("code_hash") or "").encode(),
                self._hash_recovery_code(code_in).encode(),
            )
            email_ok = bool(stored_email) and all(
                secrets.compare_digest(candidate.encode(), email_in.encode())
                for candidate in (stored_email, str(entry.get("email") or ""))
            )
            if not (code_ok and email_ok):
                entry["attempts"] = attempts + 1
                payload[uname] = entry
                self._save_recovery_state(session, state, payload)
                raise ValueError(RECOVERY_RESET_ERROR)
            row.password_hash = hash_password(new_password)
            row.must_change_password = False
            # One-time code: consume it, and sign the account out everywhere
            # (API and media tokens) so a stolen session cannot outlive the reset.
            payload.pop(uname, None)
            session.query(SessionRow).filter(SessionRow.user_id == row.id).delete(
                synchronize_session=False
            )
            self._save_recovery_state(session, state, payload)
            session.refresh(row)
            return self._user_out(row)

    def change_password(
        self, user_id: str, current_password: str, new_password: str
    ) -> dict:
        validate_password_strength(new_password)
        if current_password == new_password:
            raise ValueError("New password must be different from the current password.")
        with self._lock, self._sessions() as session:
            row = session.get(UserRow, user_id)
            if not row or not row.is_active:
                raise KeyError(user_id)
            if not verify_password(current_password, row.password_hash):
                raise ValueError("Current password is incorrect.")
            row.password_hash = hash_password(new_password)
            row.must_change_password = False
            session.commit()
            session.refresh(row)
            return self._user_out(row)

    def user_from_token(
        self, token: str, *, allow_media: bool = False
    ) -> dict | None:
        """Resolve a session token to a user.

        API routes must use allow_media=False (default) so attachment-only
        media tokens cannot call operational endpoints.
        """
        with self._lock, self._sessions() as session:
            session_row = session.get(SessionRow, token)
            if not session_row:
                return None
            purpose = getattr(session_row, "purpose", None) or "api"
            if purpose == "media" and not allow_media:
                return None
            if purpose not in {"api", "media"}:
                return None
            if self._session_is_expired(session_row):
                session.delete(session_row)
                session.commit()
                return None
            user = session.get(UserRow, session_row.user_id)
            if not user or not user.is_active:
                return None
            return self._user_out(user)

    def list_users(self) -> list[dict]:
        with self._sessions() as session:
            rows = session.query(UserRow).order_by(UserRow.username).all()
            return [self._user_out(row) for row in rows]

    def create_user(self, payload) -> dict:
        role = payload.role.strip().lower()
        if role not in ROLES:
            raise ValueError(
                "Role must be admin, operator, dept_hse, or Project PM (receiver)."
            )
        username = payload.username.strip().lower()
        projects = self._normalize_projects(getattr(payload, "projects", None))
        email_raw = getattr(payload, "email", None)
        email = (str(email_raw).strip() if email_raw is not None else "") or None
        with self._lock, self._sessions() as session:
            exists = (
                session.query(UserRow).filter(UserRow.username == username).one_or_none()
            )
            if exists:
                raise ValueError("That username is already in use.")
            validate_password_strength(payload.password)
            row = UserRow(
                id=str(uuid4()),
                username=username,
                display_name=payload.display_name.strip(),
                badge_number=payload.badge_number.strip(),
                email=email,
                role=role,
                password_hash=hash_password(payload.password),
                must_change_password=True,
                is_active=True,
                projects=projects,
            )
            session.add(row)
            session.commit()
            return self._user_out(row)

    def update_user(
        self, user_id: str, payload, *, actor_id: str | None = None
    ) -> dict:
        role = payload.role.strip().lower()
        if role not in ROLES:
            raise ValueError(
                "Role must be admin, operator, dept_hse, or Project PM (receiver)."
            )
        username = payload.username.strip().lower()
        display_name = payload.display_name.strip()
        badge = payload.badge_number.strip()
        new_password = (payload.password or "").strip()
        projects = self._normalize_projects(getattr(payload, "projects", None))
        email_raw = getattr(payload, "email", None)
        email = (str(email_raw).strip() if email_raw is not None else "") or None
        with self._lock, self._sessions() as session:
            row = session.get(UserRow, user_id)
            if not row:
                raise KeyError(user_id)
            if row.role == "admin":
                # Other admins are not editable; only the signed-in admin can edit themselves.
                if actor_id != user_id:
                    raise ValueError("Other admin accounts cannot be edited.")
                if role != "admin":
                    raise ValueError("Admin roles cannot be changed.")
                role = "admin"
            clash = (
                session.query(UserRow)
                .filter(UserRow.username == username, UserRow.id != user_id)
                .one_or_none()
            )
            if clash:
                raise ValueError("That username is already in use.")
            if row.role == "admin" and role != "admin":
                admin_count = (
                    session.query(UserRow).filter(UserRow.role == "admin").count()
                )
                if admin_count <= 1:
                    raise ValueError("You cannot demote the last Admin account.")
            old_name = row.display_name
            old_badge = row.badge_number
            row.username = username
            row.display_name = display_name
            row.badge_number = badge
            row.email = email
            row.role = role
            row.projects = projects
            if new_password:
                validate_password_strength(new_password)
                row.password_hash = hash_password(new_password)
                # Admin-set temp password for someone else → force change next login.
                row.must_change_password = actor_id != user_id
            session.commit()
            session.refresh(row)
            updated = self._user_out(row)
        from app.schemas.auth import format_user_label

        old_label = format_user_label(old_name, old_badge)
        new_label = format_user_label(display_name, badge)
        if old_label != new_label:
            self._retarget_user_display_name(old_label, new_label)
        if old_name and old_name != new_label:
            # Older records stored plain display names before badge - Name.
            self._retarget_user_display_name(old_name, new_label)
        return updated

    def delete_user(
        self, user_id: str, confirm: bool, *, actor_id: str | None = None
    ) -> None:
        if not confirm:
            raise ValueError("Delete requires confirmation.")
        with self._lock, self._sessions() as session:
            row = session.get(UserRow, user_id)
            if not row:
                raise KeyError(user_id)
            if actor_id and user_id == actor_id:
                raise ValueError("You cannot delete the account you are signed in with.")
            if row.role == "admin":
                admin_count = (
                    session.query(UserRow).filter(UserRow.role == "admin").count()
                )
                if admin_count <= 1:
                    raise ValueError("You cannot delete the last Admin account.")
            # Hard-delete the login account only. Case field names stay as stored text.
            session.query(SessionRow).filter(SessionRow.user_id == user_id).delete()
            session.delete(row)
            session.commit()

    def _retarget_user_display_name(self, old: str, new: str) -> None:
        if not old or old == new:
            return
        actor_keys = (
            "reported_by",
            "uploaded_by",
            "close_out_submitted_by",
            "closed_by",
            "rejected_by",
            "deleted_by",
        )
        with self._lock, self._sessions() as session:
            rows = session.query(CaseRow).all()
            for row in rows:
                fields = dict(row.fields or {})
                changed = False
                for key in actor_keys:
                    if fields.get(key) == old:
                        fields[key] = new
                        changed = True
                if changed:
                    row.fields = fields
                    flag_modified(row, "fields")
            session.commit()

    def _insert_case(self, record: dict) -> dict:
        with self._lock, self._sessions() as session:
            session.add(
                CaseRow(
                    id=record["id"],
                    case_id=record["case_id"],
                    record_type=record["record_type"],
                    status=record["status"],
                    project=record["project"],
                    department=record["department"],
                    title=record["title"],
                    occurred_on=date.fromisoformat(record["date"]),
                    week_year=record["week_year"],
                    week_number=record["week_number"],
                    risk_level=record["risk_level"],
                    created_at=record["created_at"],
                    is_deleted=False,
                    fields=record["fields"],
                )
            )
            session.commit()
        return record

    def _patch_case(self, case_id: str, record_type: str, mutator) -> dict | None:
        with self._lock, self._sessions() as session:
            row = (
                session.query(CaseRow)
                .filter(CaseRow.id == case_id, CaseRow.record_type == record_type)
                .one_or_none()
            )
            if not row:
                return None
            current = _case_dict(row)
            mutator(current)
            row.status = current["status"]
            row.fields = current["fields"]
            flag_modified(row, "fields")
            session.commit()
            session.refresh(row)
            return _case_dict(row)

    def _empty_weather(self) -> list[dict]:
        sheets = []
        for slot in range(1, 5):
            sheets.append(
                {
                    "slot": slot,
                    "project_id": None,
                    "project": None,
                    "location": None,
                    "observed_on": None,
                    "week_number": None,
                    "readings": [
                        {
                            "time": hour,
                            "wind_speed_ms": None,
                            "temperature_c": None,
                            "rh_percent": None,
                            "co2_ppm": None,
                            "pm25": None,
                            "pm10": None,
                            "heat_index": None,
                            "remarks": None,
                        }
                        for hour in WEATHER_HOURS
                    ],
                }
            )
        return sheets

    def _empty_hw_project(self) -> dict[str, dict[str, int]]:
        sites = [item["label"] for item in self.catalog.get("hw_site")]
        types = [item["label"] for item in self.catalog.get("scc_device_type")]
        return {site: {dtype: 0 for dtype in types} for site in sites}

    def _migrate_sos_devices_split(self) -> None:
        """Replace legacy combined 'SOS Devices' with Smart Helmet + Smart Watch."""
        # V1 wearable deployment split used when only a combined SOS bucket exists.
        deploy = {
            "Jafurah": {"Smart Helmet": 1348, "Smart Watch": 0},
            "Yanbu": {"Smart Helmet": 0, "Smart Watch": 423},
            "MGS": {"Smart Helmet": 0, "Smart Watch": 35},
            "Ras Tanura": {"Smart Helmet": 0, "Smart Watch": 44},
        }
        with self._lock, self._sessions() as session:
            rows = (
                session.query(ListItemRow)
                .filter(ListItemRow.list_type == "scc_device_type")
                .order_by(ListItemRow.sort_order, ListItemRow.label)
                .all()
            )
            by_label = {row.label: row for row in rows}
            sos = by_label.get("SOS Devices")
            if sos is not None:
                # Insert replacements at the SOS sort position, then remove SOS.
                base_order = sos.sort_order
                if "Smart Helmet" not in by_label:
                    session.add(
                        ListItemRow(
                            id=str(uuid4()),
                            list_type="scc_device_type",
                            label="Smart Helmet",
                            is_active=True,
                            sort_order=base_order,
                        )
                    )
                if "Smart Watch" not in by_label:
                    session.add(
                        ListItemRow(
                            id=str(uuid4()),
                            list_type="scc_device_type",
                            label="Smart Watch",
                            is_active=True,
                            sort_order=base_order + 1,
                        )
                    )
                session.delete(sos)
                # Shift later items so ordering stays clean.
                for row in rows:
                    if row.label == "SOS Devices":
                        continue
                    if row.sort_order > base_order:
                        row.sort_order += 1

            hw = session.get(AppStateRow, "hw")
            if hw:
                value = dict(hw.value or {})
                project = dict(value.get("project") or {})
                changed = sos is not None
                # Synthetic V1 wearable matrix is demo-only. Production must keep
                # empty counts empty so a restart never repopulates cleared HW.
                allow_demo_deploy = get_settings().demo_fixtures_enabled
                for site, counts in list(project.items()):
                    site_counts = dict(counts or {})
                    sos_n = int(site_counts.pop("SOS Devices", 0) or 0)
                    helmet = int(site_counts.get("Smart Helmet", 0) or 0)
                    watch = int(site_counts.get("Smart Watch", 0) or 0)
                    split = deploy.get(site)
                    if (
                        allow_demo_deploy
                        and split
                        and helmet == 0
                        and watch == 0
                        and sos_n == 0
                    ):
                        # Empty wearables → apply V1 site deployment profile (dev/demo).
                        helmet = split["Smart Helmet"]
                        watch = split["Smart Watch"]
                        changed = True
                    elif sos_n:
                        if split and split["Smart Watch"] and not split["Smart Helmet"]:
                            watch += sos_n
                        elif split and split["Smart Helmet"] and not split["Smart Watch"]:
                            helmet += sos_n
                        elif split:
                            total = split["Smart Helmet"] + split["Smart Watch"]
                            h_add = round(sos_n * split["Smart Helmet"] / total) if total else sos_n
                            helmet += h_add
                            watch += sos_n - h_add
                        else:
                            helmet += sos_n
                        changed = True
                    if "SOS Devices" in (counts or {}):
                        changed = True
                    site_counts["Smart Helmet"] = helmet
                    site_counts["Smart Watch"] = watch
                    project[site] = site_counts
                if changed:
                    value["project"] = project
                    hw.value = value
                    flag_modified(hw, "value")
            session.commit()

    def _ensure_list_labels(self, list_type: str, labels: list[str]) -> None:
        """Add any missing catalog labels (keeps existing rows)."""
        with self._lock, self._sessions() as session:
            existing = {
                row.label
                for row in session.query(ListItemRow)
                .filter(ListItemRow.list_type == list_type)
                .all()
            }
            sort_order = session.query(ListItemRow).filter(ListItemRow.list_type == list_type).count()
            changed = False
            for label in labels:
                if label in existing:
                    continue
                session.add(
                    ListItemRow(
                        id=str(uuid4()),
                        list_type=list_type,
                        label=label,
                        is_active=True,
                        sort_order=sort_order,
                    )
                )
                sort_order += 1
                changed = True
            if changed:
                session.commit()

    def _list_tombstones(self) -> dict[str, list[str]]:
        with self._sessions() as session:
            row = session.get(AppStateRow, "list_delete_tombstones")
            if not row or not isinstance(row.value, dict):
                return {}
            out: dict[str, list[str]] = {}
            for key, value in row.value.items():
                if isinstance(value, list):
                    out[str(key)] = [
                        str(item).strip()
                        for item in value
                        if str(item).strip()
                    ]
            return out

    def _save_list_tombstones(self, payload: dict[str, list[str]]) -> None:
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "list_delete_tombstones")
            if row:
                row.value = payload
            else:
                session.add(AppStateRow(key="list_delete_tombstones", value=payload))
            session.commit()

    def _remember_list_tombstone(self, list_type: str, label: str) -> None:
        clean = (label or "").strip()
        if not clean:
            return
        tombs = self._list_tombstones()
        current = list(tombs.get(list_type) or [])
        if clean not in current:
            current.append(clean)
            tombs[list_type] = current
            self._save_list_tombstones(tombs)

    def _forget_list_tombstone(self, list_type: str, label: str) -> None:
        clean = (label or "").strip()
        if not clean:
            return
        tombs = self._list_tombstones()
        current = [item for item in (tombs.get(list_type) or []) if item != clean]
        if current == (tombs.get(list_type) or []):
            return
        if current:
            tombs[list_type] = current
        else:
            tombs.pop(list_type, None)
        self._save_list_tombstones(tombs)

    def _sync_list_labels(self, list_type: str, labels: list[str]) -> None:
        """Align catalog with seed labels (order + membership).

        Respects admin disables (does not reactivate) and hard deletes
        (tombstoned labels are not re-created on startup).
        """
        tombstoned = set(self._list_tombstones().get(list_type) or [])
        wanted = [
            label.strip()
            for label in labels
            if label and label.strip() and label.strip() not in tombstoned
        ]
        wanted_set = set(wanted)
        with self._lock, self._sessions() as session:
            rows = (
                session.query(ListItemRow)
                .filter(ListItemRow.list_type == list_type)
                .all()
            )
            by_label = {row.label: row for row in rows}
            changed = False
            for index, label in enumerate(wanted):
                row = by_label.get(label)
                if row is None:
                    session.add(
                        ListItemRow(
                            id=str(uuid4()),
                            list_type=list_type,
                            label=label,
                            is_active=True,
                            sort_order=index,
                        )
                    )
                    changed = True
                    continue
                # Keep admin disables; only refresh sort order for actives.
                if row.is_active and row.sort_order != index:
                    row.sort_order = index
                    changed = True
            for row in rows:
                if row.label not in wanted_set and row.is_active:
                    row.is_active = False
                    changed = True
            if changed:
                session.commit()

    def _migrate_itqan_status_finished(self) -> None:
        """Rename the ITQAN status list value Closed to Finished, and stored records."""
        with self._lock, self._sessions() as session:
            finished = (
                session.query(ListItemRow)
                .filter(
                    ListItemRow.list_type == "itqan_status",
                    ListItemRow.label == "Finished",
                )
                .one_or_none()
            )
            closed = (
                session.query(ListItemRow)
                .filter(
                    ListItemRow.list_type == "itqan_status",
                    ListItemRow.label == "Closed",
                )
                .one_or_none()
            )
            changed = False
            if closed is not None and finished is None:
                closed.label = "Finished"
                changed = True
            elif closed is not None and finished is not None and closed.is_active:
                closed.is_active = False
                changed = True
            rows = (
                session.query(CaseRow)
                .filter(CaseRow.record_type == "itqan")
                .all()
            )
            for row in rows:
                fields = dict(row.fields or {})
                if fields.get("itqan_status") != "Closed":
                    continue
                fields["itqan_status"] = "Finished"
                row.fields = fields
                flag_modified(row, "fields")
                changed = True
            if changed:
                session.commit()

    def _migrate_hw_catalog_v1(self) -> None:
        """Normalize legacy HW type labels and ensure V1 sites/types exist."""
        renames = {
            "AI Cameras": "AI Camera",
            "AVL": "GPS",
            "Dashcams": "Dashcam",
            "Weather Stations": "Weather Station",
            "SOS Devices": "Smart Helmet",
        }
        with self._lock, self._sessions() as session:
            for old, new in renames.items():
                row = (
                    session.query(ListItemRow)
                    .filter(
                        ListItemRow.list_type == "scc_device_type",
                        ListItemRow.label == old,
                    )
                    .one_or_none()
                )
                if row is None:
                    continue
                clash = (
                    session.query(ListItemRow)
                    .filter(
                        ListItemRow.list_type == "scc_device_type",
                        ListItemRow.label == new,
                    )
                    .one_or_none()
                )
                if clash:
                    session.delete(row)
                else:
                    row.label = new
            hw = session.get(AppStateRow, "hw")
            if hw:
                value = dict(hw.value or {})
                project = dict(value.get("project") or {})
                for site, counts in list(project.items()):
                    site_counts = dict(counts or {})
                    for old, new in renames.items():
                        if old in site_counts:
                            site_counts[new] = int(site_counts.get(new, 0) or 0) + int(
                                site_counts.pop(old) or 0
                            )
                    project[site] = site_counts
                value["project"] = project
                hw.value = value
                flag_modified(hw, "value")
            session.commit()

        from app.services.catalog import LIST_SEEDS

        self._ensure_list_labels("scc_device_type", LIST_SEEDS["scc_device_type"])
        self._ensure_list_labels("hw_site", LIST_SEEDS["hw_site"])

    def _seed_asset_classifications(self) -> None:
        """Load BQ asset register into DB and sync category/type list seeds."""
        from pathlib import Path

        from app.services.catalog import LIST_SEEDS

        data_path = Path(__file__).resolve().parents[2] / "data" / "BQ_Asset_Classification.xlsx"
        with self._lock, self._sessions() as session:
            existing = session.query(AssetClassificationRow).count()
            if existing == 0 and data_path.exists():
                try:
                    from openpyxl import load_workbook
                except ImportError as exc:
                    raise RuntimeError(
                        "openpyxl is required to import BQ_Asset_Classification.xlsx"
                    ) from exc
                wb = load_workbook(data_path, read_only=True, data_only=True)
                ws = wb.active
                rows_iter = ws.iter_rows(values_only=True)
                header = next(rows_iter, None)
                del header
                batch: list[AssetClassificationRow] = []
                seen: set[str] = set()
                for row in rows_iter:
                    if not row or not row[0]:
                        continue
                    number = str(row[0]).strip()
                    category = str(row[1] or "").strip()
                    asset_type = str(row[2] or "").strip()
                    if not number or number in seen or not category or not asset_type:
                        continue
                    seen.add(number)
                    batch.append(
                        AssetClassificationRow(
                            asset_number=number,
                            asset_category=category,
                            asset_type=asset_type,
                        )
                    )
                if batch:
                    session.add_all(batch)
                    session.commit()

            categories = sorted(
                {
                    row.asset_category
                    for row in session.query(AssetClassificationRow.asset_category).distinct()
                }
            )
            types = sorted(
                {
                    row.asset_type
                    for row in session.query(AssetClassificationRow.asset_type).distinct()
                }
            )
        if categories:
            self._ensure_list_labels("vehicle_type", categories)
        else:
            self._ensure_list_labels("vehicle_type", LIST_SEEDS["vehicle_type"])
        if types:
            self._ensure_list_labels("model", types)
        else:
            self._ensure_list_labels("model", LIST_SEEDS["model"])
        self._sync_list_labels(
            "dashcam_observation_type", LIST_SEEDS["dashcam_observation_type"]
        )
        self._sync_list_labels(
            "dashcam_alert_summary", LIST_SEEDS["dashcam_alert_summary"]
        )
        self._sync_list_labels("ai_camera_category", LIST_SEEDS["ai_camera_category"])
        # Keep admin-added departments; only insert missing seed labels.
        self._ensure_list_labels("department", LIST_SEEDS["department"])

    def list_assets(
        self,
        q: str | None = None,
        category: str | None = None,
        asset_type: str | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        with self._sessions() as session:
            query = session.query(AssetClassificationRow)
            if category:
                query = query.filter(AssetClassificationRow.asset_category == category)
            if asset_type:
                query = query.filter(AssetClassificationRow.asset_type == asset_type)
            if q:
                like = f"%{q.strip()}%"
                query = query.filter(AssetClassificationRow.asset_number.ilike(like))
            rows = (
                query.order_by(AssetClassificationRow.asset_number)
                .limit(max(1, min(limit, 10000)))
                .all()
            )
            return [
                {
                    "asset_number": row.asset_number,
                    "asset_category": row.asset_category,
                    "asset_type": row.asset_type,
                }
                for row in rows
            ]

    def add_asset(self, asset_number: str, asset_category: str, asset_type: str) -> dict:
        """Register a new asset number against an existing category and type."""
        number = (asset_number or "").strip()
        category = (asset_category or "").strip()
        kind = (asset_type or "").strip()
        if not number:
            raise ValueError("Asset number is required.")
        if not category:
            raise ValueError("Asset category is required.")
        if not kind:
            raise ValueError("Asset type is required.")
        categories = {
            str(item.get("label") or "").strip()
            for item in self.catalog.get("vehicle_type")
            if item.get("is_active", True)
        }
        types = {
            str(item.get("label") or "").strip()
            for item in self.catalog.get("model")
            if item.get("is_active", True)
        }
        if category not in categories:
            raise ValueError("Choose an asset category from the current list.")
        if kind not in types:
            raise ValueError("Choose an asset type from the current list.")
        with self._lock, self._sessions() as session:
            existing = (
                session.query(AssetClassificationRow)
                .filter(func.lower(AssetClassificationRow.asset_number) == number.lower())
                .first()
            )
            if existing is not None:
                raise ValueError("That asset number is already in the asset list.")
            session.add(
                AssetClassificationRow(
                    asset_number=number,
                    asset_category=category,
                    asset_type=kind,
                )
            )
            session.commit()
        return {
            "asset_number": number,
            "asset_category": category,
            "asset_type": kind,
        }

    def asset_meta(self) -> dict:
        with self._sessions() as session:
            rows = session.query(AssetClassificationRow).all()
        categories: dict[str, set[str]] = {}
        for row in rows:
            categories.setdefault(row.asset_category, set()).add(row.asset_type)
        return {
            "count": len(rows),
            "categories": [
                {"label": cat, "types": sorted(types)}
                for cat, types in sorted(categories.items())
            ],
        }

    def _mark_hw_fixtures_skipped(self) -> None:
        """Record that production skipped HW demo seeds (idempotent; no data writes)."""
        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "hw_demo_fixtures_skipped_v1") is None:
                session.add(AppStateRow(key="hw_demo_fixtures_skipped_v1", value=True))
                session.commit()

    def _seed_hw_inventory_v1(self) -> None:
        """Load the V1 SCC Hardware inventory into DB when inventory is still tiny/demo."""
        if not get_settings().demo_fixtures_enabled:
            return
        device_totals = [
            ("AI Camera", 68),
            ("Edge Server", 11),
            ("Router", 20),
            ("NVR", 12),
            ("Smart Helmet", 1348),
            ("Smart Watch", 502),
            ("Weather Station", 5),
            ("GPS", 1979),
            ("Dashcam", 668),
            ("Weight Sensor", 93),
            ("PWAS", 13),
        ]
        project_share = {
            "Jafurah": 0.422,
            "Yanbu": 0.187,
            "Dhahran": 0.09,
            "MGS": 0.075,
            "Salasil": 0.055,
            "Ras Tanura": 0.05,
            "Rig Move": 0.04,
            "Medical Division": 0.035,
            "Aramco Emergency Job": 0.028,
            "Safaniya": 0.018,
        }
        expected = sum(n for _, n in device_totals)
        current = self.get_hw().get("all_projects") or 0
        # Only replace undersized demo inventories; keep real edits once populated.
        if current >= expected * 0.8:
            return
        sites = [item["label"] for item in self.catalog.get("hw_site")]
        if not sites:
            sites = list(project_share.keys())
        matrix: dict[str, dict[str, int]] = {
            site: {dtype: 0 for dtype, _ in device_totals} for site in sites
        }
        ai_camera_sites = [
            "Jafurah",
            "Yanbu",
            "Ras Tanura",
            "MGS",
            "Salasil",
            "Dhahran",
        ]
        for dtype, total in device_totals:
            if dtype == "AI Camera":
                # AI cameras only exist at the six allowed project sites.
                targets = [site for site in ai_camera_sites if site in matrix] or ai_camera_sites
                share_sum = sum(project_share.get(site, 0) for site in targets) or 1
                used = 0
                for i, site in enumerate(targets):
                    if i == len(targets) - 1:
                        n = max(0, total - used)
                    else:
                        n = max(0, round(total * (project_share.get(site, 0) / share_sum)))
                        used += n
                    matrix[site][dtype] = n
                continue
            used = 0
            for i, site in enumerate(sites):
                share = project_share.get(site, 1 / max(len(sites), 1))
                if i == len(sites) - 1:
                    n = max(0, total - used)
                else:
                    n = max(0, round(total * share))
                    used += n
                matrix[site][dtype] = n
        # Wearables keep the intentional site split from V1.
        wearable_split = {
            "Jafurah": {"Smart Helmet": 1348, "Smart Watch": 0},
            "Yanbu": {"Smart Helmet": 0, "Smart Watch": 423},
            "MGS": {"Smart Helmet": 0, "Smart Watch": 35},
            "Ras Tanura": {"Smart Helmet": 0, "Smart Watch": 44},
        }
        for site, counts in matrix.items():
            split = wearable_split.get(site)
            if split:
                counts["Smart Helmet"] = split["Smart Helmet"]
                counts["Smart Watch"] = split["Smart Watch"]
            else:
                counts["Smart Helmet"] = 0
                counts["Smart Watch"] = 0
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "hw")
            value = {
                "project": matrix,
                "department": (row.value or {}).get("department")
                if row
                else self._empty_hw_dept(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if row:
                # Preserve department block if present.
                if row.value and isinstance(row.value.get("department"), dict):
                    value["department"] = row.value["department"]
                row.value = value
                flag_modified(row, "value")
            else:
                session.add(AppStateRow(key="hw", value=value))
            session.commit()

    def _seed_hw_department_v1(self) -> None:
        """Seed department device counts from the admin department list when empty."""
        if not get_settings().demo_fixtures_enabled:
            return
        state = self._align_hw(self._hw_state())
        dept = state.get("department") or {}
        current = sum(sum(int(n or 0) for n in counts.values()) for counts in dept.values())
        if current > 0:
            return
        departments = [item["label"] for item in self.catalog.get("department")]
        if not departments:
            return
        # Department inventory is GPS + Dashcam only — AI cameras stay on project sites.
        device_totals = [("GPS", 1980), ("Dashcam", 668)]
        matrix = self._empty_hw_dept()
        for dtype, total in device_totals:
            used = 0
            for i, name in enumerate(departments):
                if dtype not in matrix[name]:
                    matrix[name][dtype] = 0
                if i == len(departments) - 1:
                    n = max(0, total - used)
                else:
                    n = max(0, round(total / len(departments)))
                    used += n
                matrix[name][dtype] = n
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "hw")
            value = {
                "project": {
                    site: dict(counts) for site, counts in state["project"].items()
                },
                "department": matrix,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if row:
                row.value = value
                flag_modified(row, "value")
            else:
                session.add(AppStateRow(key="hw", value=value))
            session.commit()

    def _empty_hw_dept(self) -> dict[str, dict[str, int]]:
        types = [item["label"] for item in self.catalog.get("scc_device_type")]
        if not types:
            types = ["GPS", "Dashcam", "AI Camera", "Smart Helmet", "Smart Watch", "Weather Station"]
        return {
            item["label"]: {dtype: 0 for dtype in types}
            for item in self.catalog.get("department")
        }

    def next_case_id(self) -> str:
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "case_seq")
            current = int(row.value) if row else 1800
            current += 1
            if row:
                row.value = current
            else:
                session.add(AppStateRow(key="case_seq", value=current))
            session.commit()
            return f"SCC-{current:04d}"

    def next_itqan_case_id(self) -> str:
        yy = datetime.now(AST).year % 100
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "itqan_case_seq")
            current = int(row.value) if row else 1100
            current += 1
            if row:
                row.value = current
            else:
                session.add(AppStateRow(key="itqan_case_seq", value=current))
            session.commit()
            return f"ITQ-{yy:02d}-{current:04d}"

    def next_itqan_ref(self) -> str:
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "itqan_ref_seq")
            current = int(row.value) if row else 146000
            current += 1
            if row:
                row.value = current
            else:
                session.add(AppStateRow(key="itqan_ref_seq", value=current))
            session.commit()
            return f"ITQ-{current}"

    @staticmethod
    def _itqan_violation_from_source(record: dict) -> str:
        if record.get("record_type") == "speed":
            return "Speeding"
        raw = str((record.get("fields") or {}).get("violation_type") or "").strip()
        mapped = DASHCAM_TO_ITQAN_VIOLATION.get(raw.lower())
        return mapped or "Distracted Driving"

    @staticmethod
    def _case_status_for_itqan(itqan_status: str) -> str:
        return "closed" if itqan_status in {"Finished", "Closed"} else "under_process"

    def _require_assign(self, payload) -> tuple[str | None, str | None]:
        if payload.assign_to == "project":
            if not payload.project_id:
                raise ValueError("Project is required when Assign to is Project.")
            return self.catalog.label("project", payload.project_id), None
        if not payload.department_id:
            raise ValueError("Department is required when Assign to is Department.")
        return None, self.catalog.label("department", payload.department_id)

    def _check_rental(self, rental: bool, iqama: str | None) -> str | None:
        if rental and not (iqama and iqama.strip()):
            raise ValueError("Iqama Number is required when Rental driver is Yes.")
        return iqama.strip() if iqama else None

    def create_ai_camera(self, payload) -> dict:
        project = self.catalog.label("project", payload.project_id)
        if not project:
            raise ValueError("Unknown or inactive project.")
        alert_type = self.catalog.label("alert_type", payload.alert_type_id)
        if not alert_type:
            raise ValueError("Unknown or inactive alert type.")
        category = self.catalog.label("ai_camera_category", payload.category_id)
        if not category:
            raise ValueError("Unknown or inactive category.")
        if category.strip().lower().startswith("other"):
            other = (getattr(payload, "category_other", None) or "").strip()
            if not other:
                raise ValueError("Please describe the Other category.")
            category = other
        risk_level = None
        if (alert_type or "").strip().lower() != "positive":
            risk_level = self.catalog.label("risk_level", payload.risk_level_id or "")
            if not risk_level:
                raise ValueError("Risk level is required for this alert type.")
        year, week = week_from_date(payload.occurred_on)
        record = {
            "id": str(uuid4()),
            "case_id": self.next_case_id(),
            "record_type": "ai_camera",
            "status": "open",
            "project": project,
            "department": None,
            "title": payload.alert_summary[:80],
            "date": payload.occurred_on.isoformat(),
            "week_year": year,
            "week_number": week,
            "risk_level": risk_level,
            "created_at": datetime.now(timezone.utc),
            "fields": {
                "location": payload.location,
                "occurred_time": payload.occurred_time.strftime("%H:%M"),
                "alert_summary": payload.alert_summary,
                "alert_type": alert_type,
                "category": category,
                "detection_method": self.catalog.label(
                    "detection_method", payload.detection_method_id
                ),
                "reported_by": payload.reported_by,
                "observation_picture": (payload.observation_picture or "").strip() or None,
                "camera_id": (payload.camera_id or "").strip() or None,
                "safelife_update": bool(payload.updated_in_safelife),
                "safelife_ref": (
                    (payload.safelife_reference or "").strip()
                    if payload.updated_in_safelife
                    else None
                ),
                # No skip-reason on register: No → Pending until a SafeLife ref is entered
                # (allowed at close-out or after the case is Closed).
                "safelife_skip_reason": None,
            },
        }
        return self._insert_case(record)

    def create_dashcam(self, payload) -> dict:
        project, department = self._require_assign(payload)
        iqama = self._check_rental(payload.rental_driver, payload.iqama_number)
        violation = self.catalog.label(
            "dashcam_observation_type", payload.violation_type_id
        )
        if not violation:
            raise ValueError("Unknown or inactive violation type.")
        if violation.strip().lower().startswith("other"):
            other = (getattr(payload, "violation_other", None) or "").strip()
            if not other:
                raise ValueError("Please describe the Other violation type.")
            violation = other
        year, week = week_from_date(payload.occurred_on)
        record = {
            "id": str(uuid4()),
            "case_id": self.next_case_id(),
            "record_type": "dashcam",
            "status": "open",
            "project": project,
            "department": department,
            "title": payload.alert_summary[:80],
            "date": payload.occurred_on.isoformat(),
            "week_year": year,
            "week_number": week,
            "risk_level": self.catalog.label("risk_level", payload.risk_level_id),
            "created_at": datetime.now(timezone.utc),
            "fields": {
                "assign_to": payload.assign_to,
                "vehicle_type": self.catalog.label("vehicle_type", payload.vehicle_type_id),
                "model": self.catalog.label("model", payload.model_id),
                "asset_number": payload.asset_number,
                "driver_name": payload.driver_name,
                "driver_badge_number": (
                    "" if payload.rental_driver else (payload.driver_badge_number or "").strip()
                ),
                "rental_driver": payload.rental_driver,
                "iqama_number": iqama,
                "occurred_time": payload.occurred_time.strftime("%H:%M"),
                "violation_type": violation,
                "alert_summary": payload.alert_summary,
                "reported_by": payload.reported_by,
                "violation_picture": (payload.violation_picture or "").strip() or None,
                "upload_to_itqan": bool(getattr(payload, "upload_to_itqan", True)),
                "itqan_skip_reason": (
                    None
                    if bool(getattr(payload, "upload_to_itqan", True))
                    else ((getattr(payload, "itqan_skip_reason", None) or "").strip() or None)
                ),
            },
        }
        return self._insert_case(record)

    def create_speed(self, payload) -> dict:
        project, department = self._require_assign(payload)
        iqama = self._check_rental(payload.rental_driver, payload.iqama_number)
        kind = self.catalog.label("speed_violation_type", payload.speed_violation_type_id) or ""
        vehicle = self.catalog.label("vehicle_type", payload.vehicle_type_id) or ""
        exceedance = payload.vehicle_speed_kmh - payload.permitted_speed_kmh
        summary = _speed_summary(
            kind, vehicle, payload.permitted_speed_kmh, payload.vehicle_speed_kmh
        )
        year, week = week_from_date(payload.occurred_on)
        record = {
            "id": str(uuid4()),
            "case_id": self.next_case_id(),
            "record_type": "speed",
            "status": "open",
            "project": project,
            "department": department,
            "title": summary[:80],
            "date": payload.occurred_on.isoformat(),
            "week_year": year,
            "week_number": week,
            "risk_level": _speed_risk_from_exceedance(exceedance),
            "created_at": datetime.now(timezone.utc),
            "fields": {
                "assign_to": payload.assign_to,
                "speed_violation_type": kind,
                "vehicle_type": vehicle,
                "model": self.catalog.label("model", payload.model_id),
                "asset_number": payload.asset_number,
                "driver_name": payload.driver_name,
                "driver_badge_number": (
                    "" if payload.rental_driver else (payload.driver_badge_number or "").strip()
                ),
                "rental_driver": payload.rental_driver,
                "iqama_number": iqama,
                "location_coordinates": payload.location_coordinates,
                "occurred_time": payload.occurred_time.strftime("%H:%M"),
                "permitted_speed_kmh": payload.permitted_speed_kmh,
                "vehicle_speed_kmh": payload.vehicle_speed_kmh,
                "exceedance_kmh": exceedance,
                "alert_summary": summary,
                "reported_by": payload.reported_by,
                "fms_evidence": (payload.fms_evidence or "").strip() or None,
                "upload_to_itqan": bool(getattr(payload, "upload_to_itqan", True)),
                "itqan_skip_reason": (
                    None
                    if bool(getattr(payload, "upload_to_itqan", True))
                    else (
                        (getattr(payload, "itqan_skip_reason", None) or "").strip()
                        or None
                    )
                ),
            },
        }
        return self._insert_case(record)

    def create_sos(self, payload, actor: str | None = None) -> dict:
        project = self.catalog.label("project", payload.project_id)
        if not project:
            raise ValueError("Unknown or inactive project.")
        created = payload.sos_created_at
        year, week = week_from_date(created.date())
        delta = payload.seen_at - payload.sos_created_at
        record = {
            "id": str(uuid4()),
            "case_id": self.next_case_id(),
            "record_type": "sos",
            "status": "open",
            "project": project,
            "department": None,
            "title": payload.worker_name_badge,
            "date": created.date().isoformat(),
            "week_year": year,
            "week_number": week,
            "risk_level": None,
            "created_at": datetime.now(timezone.utc),
            "fields": {
                "worker_name_badge": payload.worker_name_badge,
                "sos_created_at": payload.sos_created_at.isoformat(),
                "seen_at": payload.seen_at.isoformat(),
                "time_to_see_seconds": int(delta.total_seconds()),
                "location": payload.location,
                "source": self.catalog.label("sos_source", payload.source_id),
                "reported_by": (actor or "").strip() or None,
            },
        }
        return self._insert_case(record)

    def close_out_ai_camera(self, case_id: str, payload, actor: str | None = None) -> dict | None:
        def mutate(record: dict) -> None:
            if record["status"] != "open":
                raise ValueError("Close-out can only be submitted while the record is Open.")
            record["status"] = "under_process"
            record["fields"]["hseo_name_badge"] = payload.hseo_name_badge.strip()
            category = str(record["fields"].get("category") or "").strip().lower()
            positive = category.startswith("positive")
            if positive:
                # Positive observations close with the HSEO name only.
                record["fields"]["close_out_action"] = "Positive observation"
                record["fields"]["close_out_picture"] = None
            else:
                action = (getattr(payload, "close_out_action", None) or "").strip()
                picture = (getattr(payload, "close_out_picture", None) or "").strip()
                if not action:
                    raise ValueError("Close-out action is required.")
                if not picture:
                    raise ValueError("Close-out picture is required.")
                record["fields"]["close_out_action"] = action
                record["fields"]["close_out_picture"] = picture
            record["fields"]["close_out_submitted_by"] = actor or "Operator"
            # Resubmit after Admin return → clear prior reject notice.
            record["fields"].pop("reject_reason", None)
            record["fields"].pop("rejected_by", None)
            record["fields"].pop("rejected_at", None)
            # Optional SafeLife at close-out: if provided, mark Updated.
            sl_ref = (getattr(payload, "safelife_reference", None) or "").strip()
            if sl_ref:
                record["fields"]["safelife_ref"] = sl_ref
                record["fields"]["safelife_update"] = True
                record["fields"]["safelife_skip_reason"] = None

        return self._patch_case(case_id, "ai_camera", mutate)

    def set_ai_camera_safelife(
        self, case_id: str, payload, actor: str | None = None
    ) -> dict | None:
        """Attach / update SafeLife reference on an AI Camera case (including Closed)."""

        def mutate(record: dict) -> None:
            sl_ref = (getattr(payload, "safelife_reference", None) or "").strip()
            if not sl_ref:
                raise ValueError("SafeLife reference is required.")
            record["fields"]["safelife_ref"] = sl_ref
            record["fields"]["safelife_update"] = True
            record["fields"]["safelife_skip_reason"] = None
            if actor:
                record["fields"]["safelife_updated_by"] = actor
            record["fields"]["safelife_updated_at"] = datetime.now(
                timezone.utc
            ).isoformat()

        return self._patch_case(case_id, "ai_camera", mutate)

    def confirm_driver(
        self, case_id: str, record_type: str, payload, actor: str | None = None
    ) -> dict | None:
        if record_type not in {"dashcam", "speed"}:
            raise ValueError("Confirm Driver applies to DashCam and Speed only.")

        def mutate(record: dict) -> None:
            if record["status"] != "open":
                raise ValueError("Confirm Driver can only be submitted while the record is Open.")
            fields = record["fields"]
            upload = getattr(payload, "upload_to_itqan", None)
            if upload is None:
                upload = bool(fields.get("upload_to_itqan", True))
            else:
                upload = bool(upload)
            fields["upload_to_itqan"] = upload
            if upload:
                proof = (getattr(payload, "itqan_proof", None) or "").strip()
                if not proof:
                    raise ValueError("ITQAN upload proof is required when uploading to ITQAN.")
                fields["itqan_upload_proof"] = proof
                fields["itqan_skip_reason"] = None
                fields["close_out_action"] = ITQAN_CLOSE_OUT
            else:
                reason = (getattr(payload, "itqan_skip_reason", None) or "").strip()
                if not reason:
                    reason = (fields.get("itqan_skip_reason") or "").strip()
                if not reason:
                    raise ValueError("Reason for not uploading to ITQAN is required.")
                fields["itqan_skip_reason"] = reason
                fields["itqan_upload_proof"] = None
                fields["close_out_action"] = f"Not uploaded to ITQAN · {reason}"
            # Confirm / ITQAN upload must never overwrite the original reporter.
            uploader = (actor or getattr(payload, "uploaded_by", None) or "").strip()
            if not uploader:
                uploader = (payload.uploaded_by or "").strip()
            fields["uploaded_by"] = uploader
            fields["confirmed_at"] = datetime.now(timezone.utc).isoformat()
            if uploader:
                fields["close_out_submitted_by"] = uploader
            # Resubmit after Admin return → clear prior reject notice.
            fields.pop("reject_reason", None)
            fields.pop("rejected_by", None)
            fields.pop("rejected_at", None)
            record["status"] = "under_process"

        # ITQAN records are no longer created here: they come from the ITQAN
        # sheet import (or a manual ITQAN entry) on the ITQAN Violations page.
        return self._patch_case(case_id, record_type, mutate)

    def _assert_unique_itqan_ref(
        self, itqan_ref: str, *, exclude_id: str | None = None
    ) -> None:
        """ITQAN refs are globally unique (next_itqan_ref is a global sequence).

        Existing duplicates are left in place; new creates/edits are rejected.
        """
        ref = (itqan_ref or "").strip()
        if not ref:
            raise ValueError("ITQAN reference is required.")
        with self._sessions() as session:
            rows = (
                session.query(CaseRow)
                .filter(
                    CaseRow.record_type == "itqan",
                    CaseRow.is_deleted.is_(False),
                )
                .all()
            )
            for row in rows:
                if exclude_id and row.id == exclude_id:
                    continue
                existing = str((row.fields or {}).get("itqan_ref") or "").strip()
                if existing == ref:
                    raise ValueError(
                        f"ITQAN reference '{ref}' is already in use."
                    )

    def create_itqan(self, payload, actor: str | None = None) -> dict:
        project, department = self._require_assign(payload)
        vehicle = self.catalog.label("vehicle_type", payload.vehicle_type_id)
        violation = self.catalog.label("itqan_violation_type", payload.violation_type_id)
        itqan_status = self.catalog.label("itqan_status", payload.itqan_status_id)
        if not vehicle:
            raise ValueError("Unknown or inactive vehicle type.")
        if not violation:
            raise ValueError("Unknown or inactive ITQAN violation type.")
        if not itqan_status:
            raise ValueError("Unknown or inactive ITQAN status.")
        ref = payload.itqan_ref.strip()
        with self._lock:
            self._assert_unique_itqan_ref(ref)
            year, week = week_from_date(payload.occurred_on)
            occurred_dt = datetime.combine(
                payload.occurred_on, payload.occurred_time, tzinfo=AST
            )
            pic = (payload.itqan_record_picture or "").strip() or None
            record = {
                "id": str(uuid4()),
                "case_id": self.next_itqan_case_id(),
                "record_type": "itqan",
                "status": self._case_status_for_itqan(itqan_status),
                "project": project,
                "department": department,
                "title": violation[:80],
                "date": payload.occurred_on.isoformat(),
                "week_year": year,
                "week_number": week,
                "risk_level": None,
                "created_at": datetime.now(timezone.utc),
                "fields": {
                    "assign_to": payload.assign_to,
                    "itqan_ref": ref,
                    "itqan_status": itqan_status,
                    "violation_type": violation,
                    "vehicle_type": vehicle,
                    "driver_name": payload.driver_name.strip(),
                    "driver_badge_number": payload.driver_badge_number.strip(),
                    "occurred_time": payload.occurred_time.strftime("%H:%M"),
                    "source": "Manual entry",
                    "source_case_id": None,
                    "source_record_type": None,
                    "source_case_label": None,
                    "itqan_upload_proof": pic,
                    "reported_by": (actor or payload.reported_by).strip(),
                    "registered_at": occurred_dt.astimezone(timezone.utc).isoformat(),
                },
            }
            return self._insert_case(record)

    def update_itqan_status(
        self, case_id: str, payload, actor: str | None = None
    ) -> dict | None:
        status_label = self.catalog.label("itqan_status", payload.itqan_status_id)
        if not status_label:
            raise ValueError("Unknown or inactive ITQAN status.")

        def mutate(record: dict) -> None:
            if record["record_type"] != "itqan":
                raise ValueError("ITQAN status updates apply to ITQAN records only.")
            prev = (record["fields"] or {}).get("itqan_status")
            record["fields"]["itqan_status"] = status_label
            record["status"] = self._case_status_for_itqan(status_label)
            record["fields"]["itqan_status_updated_at"] = datetime.now(
                timezone.utc
            ).isoformat()
            if actor:
                record["fields"]["itqan_status_updated_by"] = actor
            hist = list(record["fields"].get("status_history") or [])
            hist.append(
                {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "by": actor or "Admin",
                    "from": prev,
                    "to": status_label,
                }
            )
            record["fields"]["status_history"] = hist[-40:]

        return self._patch_case(case_id, "itqan", mutate)

    @staticmethod
    def _itqan_scope_from_sheet(raw: str) -> tuple[str | None, str | None]:
        """Split the sheet's free-text Project column into (project, department)."""
        text = (raw or "").strip()
        if not text or text.lower() in {"null", "n/a", "na", "none", "-"}:
            return None, None
        low = text.lower()
        if any(word in low for word in ("department", "section", "division", "workshop")):
            return None, text
        return text, None

    def _build_itqan_record(
        self,
        *,
        case_id: str,
        ref: str,
        status_label: str,
        sheet: dict,
        occurred: datetime,
        source: dict | None,
        actor: str | None,
    ) -> dict:
        """ITQAN record for an imported sheet row.

        When a Dashcam/Speed record was matched the record looks exactly like the
        previous auto-linked ones (source link, proof, reporter/uploader);
        otherwise it is built from the sheet alone.
        """
        sheet_type = source_type_for_violation(sheet.get("violation_type", ""))
        now = datetime.now(timezone.utc)
        occurred_utc = occurred.replace(tzinfo=AST).astimezone(timezone.utc)
        extra = {
            "imported_from_sheet": True,
            "itqan_remark": (sheet.get("remark") or "").strip() or None,
            "itqan_position": (sheet.get("position") or "").strip() or None,
            "itqan_door_no": (sheet.get("door_no") or "").strip() or None,
            "itqan_frequency": (sheet.get("frequency") or "").strip() or None,
        }
        if source is not None:
            fields = dict(source.get("fields") or {})
            source_type = source["record_type"]
            violation = self._itqan_violation_from_source(source)
            proof = (fields.get("itqan_upload_proof") or "").strip() or None
            if proof and not (
                proof.startswith("/uploads/")
                or proof.startswith("http")
                or proof.startswith("data:")
            ):
                proof = ensure_demo_image(
                    proof.rsplit(".", 1)[0] or f"itqan-from-{source.get('case_id')}",
                    hue=25 + (hash(source.get("case_id") or "") % 80),
                )
            occurred_on = date.fromisoformat(source["date"])
            year, week = week_from_date(occurred_on)
            return {
                "id": str(uuid4()),
                "case_id": case_id,
                "record_type": "itqan",
                "status": self._case_status_for_itqan(status_label),
                "project": source.get("project"),
                "department": source.get("department"),
                "title": violation[:80],
                "date": source["date"],
                "week_year": year,
                "week_number": week,
                "risk_level": source.get("risk_level"),
                "created_at": now,
                "fields": {
                    "assign_to": "project" if source.get("project") else "department",
                    "itqan_ref": ref,
                    "itqan_status": status_label,
                    "violation_type": violation,
                    "vehicle_type": str(
                        fields.get("vehicle_type")
                        or sheet.get("vehicle_type")
                        or "Light Vehicle"
                    ),
                    "driver_name": fields.get("driver_name"),
                    "driver_badge_number": fields.get("driver_badge_number"),
                    "occurred_time": str(fields.get("occurred_time") or "00:00")[:5],
                    "source": ITQAN_SOURCE_LABELS.get(source_type, source_type),
                    "source_case_id": source["id"],
                    "source_record_type": source_type,
                    "source_case_label": source.get("case_id"),
                    "itqan_upload_proof": proof,
                    "reported_by": fields.get("reported_by") or actor or "Operator",
                    "uploaded_by": fields.get("uploaded_by") or actor or None,
                    "registered_at": fields.get("confirmed_at") or now.isoformat(),
                    "linked_from": source.get("case_id"),
                    **extra,
                },
            }
        project, department = self._itqan_scope_from_sheet(sheet.get("project", ""))
        violation = itqan_violation_label(sheet.get("violation_type", ""))
        year, week = week_from_date(occurred.date())
        return {
            "id": str(uuid4()),
            "case_id": case_id,
            "record_type": "itqan",
            "status": self._case_status_for_itqan(status_label),
            "project": project,
            "department": department,
            "title": violation[:80],
            "date": occurred.date().isoformat(),
            "week_year": year,
            "week_number": week,
            "risk_level": None,
            "created_at": now,
            "fields": {
                "assign_to": "project" if project else "department",
                "itqan_ref": ref,
                "itqan_status": status_label,
                "violation_type": violation,
                "vehicle_type": (sheet.get("vehicle_type") or "").strip() or "Light Vehicle",
                "driver_name": (sheet.get("driver_name") or "").strip() or "—",
                "driver_badge_number": (sheet.get("badge") or "").strip(),
                "occurred_time": occurred.strftime("%H:%M"),
                "source": ITQAN_SOURCE_LABELS.get(sheet_type, sheet_type),
                "source_case_id": None,
                "source_record_type": None,
                "source_case_label": None,
                "itqan_upload_proof": None,
                "reported_by": actor or "Admin",
                "uploaded_by": None,
                "registered_at": occurred_utc.isoformat(),
                **extra,
            },
        }

    def import_itqan_sheet(
        self, content: bytes, filename: str = "", actor: str | None = None
    ) -> dict:
        """Create / update ITQAN records from an ITQAN tracking-violations sheet.

        * Reference No already in ITQAN  -> status (only) is updated from the sheet.
        * New Reference No               -> record created; linked to the confirmed
          Dashcam/Speed record with the same driver badge and date/time (speeding
          rows match Speed, all others Dashcam).
        * Old auto-created ITQAN rows (ITQ-nnnnnn refs) for a matching source are
          adopted: they get the sheet's reference and status instead of a duplicate.
        Dashcam/Speed forms and their Uploaded / Not uploaded labels are untouched.
        """
        sheet_rows = parse_itqan_sheet(content, filename)
        if not sheet_rows:
            raise ValueError("The sheet has no ITQAN rows to import.")
        statuses = {
            str(item["label"]).strip().lower(): str(item["label"]).strip()
            for item in self.catalog.get("itqan_status")
            if item.get("is_active")
        }
        statuses.setdefault("closed", statuses.get("finished", "Finished"))
        now_iso = datetime.now(timezone.utc).isoformat()
        by = actor or "Admin"
        result = {
            "total": len(sheet_rows),
            "created": 0,
            "linked": 0,
            "status_updated": 0,
            "unchanged": 0,
            "duplicates_in_file": 0,
            "errors": [],
        }

        def fail(row: dict, message: str) -> None:
            if len(result["errors"]) < 100:
                result["errors"].append(
                    {
                        "row": row.get("row_number"),
                        "reference": row.get("reference") or "",
                        "message": message,
                    }
                )

        with self._lock, self._sessions() as session:
            itqan_rows = (
                session.query(CaseRow)
                .filter(CaseRow.record_type == "itqan", CaseRow.is_deleted.is_(False))
                .all()
            )
            by_ref: dict[str, CaseRow] = {}
            by_id: dict[str, CaseRow] = {}
            for row in itqan_rows:
                by_id[row.id] = row
                ref = str((row.fields or {}).get("itqan_ref") or "").strip()
                if ref:
                    by_ref.setdefault(ref, row)

            # Confirmed Dashcam/Speed close-outs that can still be matched.
            pool: dict[tuple[str, str], list[CaseRow]] = {}
            for src in (
                session.query(CaseRow)
                .filter(
                    CaseRow.record_type.in_(("dashcam", "speed")),
                    CaseRow.is_deleted.is_(False),
                )
                .all()
            ):
                sf = src.fields or {}
                if sf.get("upload_to_itqan") is False:
                    continue
                if not (sf.get("itqan_upload_proof") or sf.get("confirmed_at")):
                    continue
                linked_id = sf.get("itqan_case_id")
                if linked_id:
                    old = by_id.get(linked_id)
                    old_fields = (old.fields or {}) if old else {}
                    # Only adopt legacy auto-generated rows, never imported/manual ones.
                    if (
                        old is None
                        or old_fields.get("imported_from_sheet")
                        or not re.fullmatch(r"ITQ-\d+", str(old_fields.get("itqan_ref") or ""))
                    ):
                        continue
                keys = {
                    normalise_badge(sf.get("driver_badge_number")),
                    normalise_badge(sf.get("iqama_number")),
                } - {""}
                for key in keys:
                    pool.setdefault((src.record_type, key), []).append(src)
            used_sources: set[str] = set()

            def find_source(
                sheet: dict, occurred: datetime, *, allow_linked: bool = True
            ) -> CaseRow | None:
                stype = source_type_for_violation(sheet.get("violation_type", ""))
                best: tuple[int, CaseRow] | None = None
                for cand in pool.get((stype, normalise_badge(sheet.get("badge"))), []):
                    if cand.id in used_sources or cand.occurred_on != occurred.date():
                        continue
                    if not allow_linked and (cand.fields or {}).get("itqan_case_id"):
                        continue
                    raw_time = str((cand.fields or {}).get("occurred_time") or "")[:5]
                    try:
                        hh, mm = (int(x) for x in raw_time.split(":"))
                        diff = abs((hh * 60 + mm) - (occurred.hour * 60 + occurred.minute))
                    except ValueError:
                        diff = 0 if not raw_time else 9999
                    if diff <= 90 and (best is None or diff < best[0]):
                        best = (diff, cand)
                return best[1] if best else None

            seq_row = session.get(AppStateRow, "itqan_case_seq")
            seq = int(seq_row.value) if seq_row else 1100
            yy = datetime.now(AST).year % 100
            seen_refs: set[str] = set()

            def link_source(src: CaseRow, itqan_id: str, ref: str) -> None:
                used_sources.add(src.id)
                sf = dict(src.fields or {})
                sf["itqan_case_id"] = itqan_id
                sf["itqan_ref"] = ref
                src.fields = sf
                flag_modified(src, "fields")

            for sheet in sheet_rows:
                ref = (sheet.get("reference") or "").strip()
                if not ref:
                    fail(sheet, "Reference No is missing.")
                    continue
                if ref in seen_refs:
                    result["duplicates_in_file"] += 1
                    continue
                seen_refs.add(ref)
                raw_status = (sheet.get("status") or "").strip()
                status_label = statuses.get(raw_status.lower()) if raw_status else None
                if raw_status and status_label is None:
                    fail(sheet, f"Unknown status '{raw_status}'.")
                    continue
                occurred = parse_violation_datetime(sheet.get("violation_date", ""))
                existing = by_ref.get(ref)

                if existing is not None:
                    changed = False
                    fields = dict(existing.fields or {})
                    if status_label and fields.get("itqan_status") != status_label:
                        hist = list(fields.get("status_history") or [])
                        hist.append(
                            {
                                "at": now_iso,
                                "by": by,
                                "from": fields.get("itqan_status"),
                                "to": status_label,
                                "via": "import",
                            }
                        )
                        fields["status_history"] = hist[-40:]
                        fields["itqan_status"] = status_label
                        fields["itqan_status_updated_at"] = now_iso
                        fields["itqan_status_updated_by"] = by
                        existing.status = self._case_status_for_itqan(status_label)
                        result["status_updated"] += 1
                        changed = True
                    if not fields.get("source_case_id") and occurred is not None:
                        src = find_source(sheet, occurred, allow_linked=False)
                        if src is not None:
                            fields.update(
                                {
                                    "source_case_id": src.id,
                                    "source_record_type": src.record_type,
                                    "source_case_label": src.case_id,
                                    "linked_from": src.case_id,
                                    "source": ITQAN_SOURCE_LABELS.get(src.record_type),
                                    "itqan_upload_proof": (src.fields or {}).get(
                                        "itqan_upload_proof"
                                    )
                                    or fields.get("itqan_upload_proof"),
                                }
                            )
                            link_source(src, existing.id, ref)
                            result["linked"] += 1
                            changed = True
                    if changed:
                        existing.fields = fields
                        flag_modified(existing, "fields")
                    else:
                        result["unchanged"] += 1
                    continue

                if occurred is None:
                    fail(
                        sheet,
                        f"Violation Date '{sheet.get('violation_date', '')}' is not "
                        "dd/mm/yyyy hh:mm AM/PM.",
                    )
                    continue
                if not (sheet.get("badge") or sheet.get("driver_name")):
                    fail(sheet, "Violator Name / Badge No is missing.")
                    continue

                src = find_source(sheet, occurred)
                if src is not None and src.fields.get("itqan_case_id"):
                    # Adopt the legacy auto-created ITQAN row instead of duplicating.
                    old = by_id[src.fields["itqan_case_id"]]
                    fields = dict(old.fields or {})
                    prev_status = fields.get("itqan_status")
                    final = status_label or prev_status or ITQAN_STATUS_DEFAULT
                    fields.update(
                        {
                            "itqan_ref": ref,
                            "itqan_status": final,
                            "imported_from_sheet": True,
                            "itqan_remark": (sheet.get("remark") or "").strip() or None,
                            "itqan_position": (sheet.get("position") or "").strip() or None,
                            "itqan_door_no": (sheet.get("door_no") or "").strip() or None,
                            "itqan_frequency": (sheet.get("frequency") or "").strip() or None,
                        }
                    )
                    if prev_status != final:
                        hist = list(fields.get("status_history") or [])
                        hist.append(
                            {
                                "at": now_iso,
                                "by": by,
                                "from": prev_status,
                                "to": final,
                                "via": "import",
                            }
                        )
                        fields["status_history"] = hist[-40:]
                        fields["itqan_status_updated_at"] = now_iso
                        fields["itqan_status_updated_by"] = by
                        old.status = self._case_status_for_itqan(final)
                    old.fields = fields
                    flag_modified(old, "fields")
                    by_ref[ref] = old
                    link_source(src, old.id, ref)
                    result["linked"] += 1
                    continue

                seq += 1
                record = self._build_itqan_record(
                    case_id=f"ITQ-{yy:02d}-{seq:04d}",
                    ref=ref,
                    status_label=status_label or ITQAN_STATUS_DEFAULT,
                    sheet=sheet,
                    occurred=occurred,
                    source=_case_dict(src) if src is not None else None,
                    actor=actor,
                )
                row = CaseRow(
                    id=record["id"],
                    case_id=record["case_id"],
                    record_type="itqan",
                    status=record["status"],
                    project=record["project"],
                    department=record["department"],
                    title=record["title"],
                    occurred_on=date.fromisoformat(record["date"]),
                    week_year=record["week_year"],
                    week_number=record["week_number"],
                    risk_level=record["risk_level"],
                    created_at=record["created_at"],
                    is_deleted=False,
                    fields=record["fields"],
                )
                session.add(row)
                by_ref[ref] = row
                by_id[row.id] = row
                result["created"] += 1
                if src is not None:
                    link_source(src, row.id, ref)
                    result["linked"] += 1

            if seq_row:
                seq_row.value = seq
            else:
                session.add(AppStateRow(key="itqan_case_seq", value=seq))
            session.commit()
        return result

    def close_sos(self, case_id: str, payload, actor: str | None = None) -> dict | None:
        def mutate(record: dict) -> None:
            if record["status"] != "open":
                raise ValueError("Only Open SOS alerts can be closed.")
            record["status"] = "closed"
            record["fields"]["alarm"] = payload.alarm.strip()
            pic = (getattr(payload, "worker_picture", None) or "").strip()
            record["fields"]["worker_picture"] = pic or None
            record["fields"]["picture_shared_by"] = payload.picture_shared_by
            record["fields"]["closure_closed_at"] = payload.closed_at.isoformat()
            record["fields"]["close_out_report"] = payload.close_out_report
            closer = (actor or "").strip() or "Operator"
            record["fields"]["closed_by"] = closer
            # Older SOS rows had no reported_by; credit the closer for registration too.
            if not record["fields"].get("reported_by"):
                record["fields"]["reported_by"] = closer

        return self._patch_case(case_id, "sos", mutate)

    def approve_case(self, case_id: str, actor: str) -> dict | None:
        with self._lock, self._sessions() as session:
            row = session.get(CaseRow, case_id)
            if not row or row.is_deleted:
                return None
            if row.record_type == "sos":
                raise ValueError("SOS alerts close without Admin approval.")
            if row.status != "under_process":
                raise ValueError("Only Under Process records can be approved.")
            row.status = "closed"
            fields = dict(row.fields or {})
            fields["closed_by"] = actor
            fields["approved_at"] = datetime.now(timezone.utc).isoformat()
            row.fields = fields
            flag_modified(row, "fields")
            session.commit()
            session.refresh(row)
            return _case_dict(row)

    def reject_case(self, case_id: str, reason: str, actor: str) -> dict | None:
        reason = reason.strip()
        if not reason:
            raise ValueError("A reject reason is required.")
        with self._lock, self._sessions() as session:
            row = session.get(CaseRow, case_id)
            if not row or row.is_deleted:
                return None
            if row.record_type == "sos":
                raise ValueError("SOS alerts close without Admin approval.")
            if row.status != "under_process":
                raise ValueError("Only Under Process records can be rejected.")
            row.status = "open"
            fields = dict(row.fields or {})
            fields["reject_reason"] = reason
            fields["rejected_by"] = actor
            fields["rejected_at"] = datetime.now(timezone.utc).isoformat()
            row.fields = fields
            flag_modified(row, "fields")
            session.commit()
            session.refresh(row)
            return _case_dict(row)

    def delete_case(self, case_id: str, confirm: bool, actor: str) -> dict | None:
        if not confirm:
            raise ValueError("Delete requires confirmation.")
        with self._lock, self._sessions() as session:
            row = session.get(CaseRow, case_id)
            if not row or row.is_deleted:
                return None
            row.is_deleted = True
            fields = dict(row.fields or {})
            fields["deleted_by"] = actor
            fields["deleted_at"] = datetime.now(timezone.utc).isoformat()
            row.fields = fields
            flag_modified(row, "fields")
            session.commit()
            return _case_dict(row)

    _ADMIN_EDITABLE_FIELDS: dict[str, set[str]] = {
        "ai_camera": {
            "location",
            "occurred_time",
            "alert_summary",
            "alert_type",
            "category",
            "detection_method",
            "observation_picture",
        },
        "dashcam": {
            "violation_type",
            "vehicle_type",
            "model",
            "asset_number",
            "driver_name",
            "driver_badge_number",
            "occurred_time",
            "alert_summary",
            "iqama_number",
            "rental_driver",
            "violation_picture",
        },
        "speed": {
            "speed_violation_type",
            "vehicle_type",
            "model",
            "asset_number",
            "driver_name",
            "driver_badge_number",
            "occurred_time",
            "location_coordinates",
            "permitted_speed_kmh",
            "vehicle_speed_kmh",
            "iqama_number",
            "rental_driver",
            "fms_evidence",
        },
        "sos": {
            "worker_name_badge",
            "location",
            "source",
            "sos_created_at",
            "seen_at",
            "close_out_report",
        },
        "itqan": {
            "violation_type",
            "vehicle_type",
            "driver_name",
            "driver_badge_number",
            "itqan_ref",
            "itqan_status",
            "occurred_time",
        },
    }

    # Original evidence attachments — only replaceable while the case is Open.
    _OPEN_ONLY_ATTACHMENT_FIELDS: frozenset[str] = frozenset(
        {
            "observation_picture",
            "violation_picture",
            "fms_evidence",
        }
    )

    def update_case_admin(self, case_id: str, payload) -> dict | None:
        with self._lock, self._sessions() as session:
            row = session.get(CaseRow, case_id)
            if not row or row.is_deleted:
                return None
            allowed = self._ADMIN_EDITABLE_FIELDS.get(row.record_type, set())
            fields = dict(row.fields or {})
            incoming = dict(payload.fields or {})
            if row.status != "open" and any(
                key in self._OPEN_ONLY_ATTACHMENT_FIELDS for key in incoming
            ):
                raise ValueError(
                    "Attachments can only be changed while the record is Open."
                )
            for key, value in incoming.items():
                if key not in allowed:
                    continue
                if isinstance(value, str):
                    value = value.strip()
                    fields[key] = value or None
                else:
                    fields[key] = value

            if row.record_type == "itqan" and "itqan_ref" in incoming:
                new_ref = str(fields.get("itqan_ref") or "").strip()
                self._assert_unique_itqan_ref(new_ref, exclude_id=case_id)

            if payload.project is not None:
                project = payload.project.strip()
                row.project = project or None
                if row.project and row.record_type in {"dashcam", "speed"}:
                    row.department = None
            if payload.department is not None:
                department = payload.department.strip()
                row.department = department or None
                if row.department and row.record_type in {"dashcam", "speed"}:
                    row.project = None
            if payload.risk_level is not None:
                risk = payload.risk_level.strip()
                row.risk_level = risk or None
            if payload.occurred_on is not None:
                row.occurred_on = payload.occurred_on
                year, week = week_from_date(payload.occurred_on)
                row.week_year = year
                row.week_number = week
            speed_recalculated = False
            if row.record_type == "speed" and (
                "permitted_speed_kmh" in incoming
                or "vehicle_speed_kmh" in incoming
                or "speed_violation_type" in incoming
                or "vehicle_type" in incoming
            ):
                derived_risk = _refresh_speed_derived_fields(
                    fields, risk_level=row.risk_level
                )
                speed_recalculated = True
                if derived_risk is not None and payload.risk_level is None:
                    row.risk_level = derived_risk

            if payload.title is not None:
                title = payload.title.strip()
                if not title:
                    raise ValueError("Title cannot be empty.")
                row.title = title
            elif speed_recalculated and fields.get("alert_summary"):
                row.title = str(fields["alert_summary"])[:200]
            elif "alert_summary" in incoming and incoming.get("alert_summary"):
                summary = str(incoming["alert_summary"]).strip()
                if summary:
                    row.title = summary[:200]

            row.fields = fields
            flag_modified(row, "fields")
            session.commit()
            session.refresh(row)
            return _case_dict(row)

    def filter_cases_for_user(
        self, rows: list[dict], user: dict | None
    ) -> list[dict]:
        if not user:
            return rows
        allowed = project_scope(user)
        if allowed is None:
            return rows
        if not allowed:
            # Missing / invalid assignment: only keep unscoped rows.
            return [row for row in rows if not row.get("project")]
        return [
            row
            for row in rows
            if not row.get("project") or row.get("project") in allowed
        ]

    def record_upload_owner(self, stored_name: str, user_id: str) -> None:
        """Remember who uploaded a file (orphan ACL)."""
        name = (stored_name or "").strip()
        uid = (user_id or "").strip()
        if not name or not uid:
            return
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "upload_owners")
            owners = dict((row.value if row else None) or {})
            owners[name] = uid
            if row is None:
                session.add(AppStateRow(key="upload_owners", value=owners))
            else:
                row.value = owners
                flag_modified(row, "value")
            session.commit()

    def user_can_access_upload(self, user: dict | None, stored_name: str) -> bool:
        """Whether the signed-in user may read an attachment file.

        Admins always may. If the file is referenced on one or more cases, the
        user must be allowed to see at least one of those cases (project scope).
        Unreferenced (orphan) files are readable only by the uploader or admin.
        """
        if not user:
            return False
        if user.get("role") == "admin":
            return True
        needle = f"/uploads/{stored_name}"
        matches: list[dict] = []
        for row in self.list_cases():
            blob = str(row.get("fields") or {})
            if needle in blob or stored_name in blob:
                matches.append(row)
        if matches:
            visible = self.filter_cases_for_user(matches, user)
            return bool(visible)
        # Orphan / not yet linked: uploader only.
        with self._sessions() as session:
            row = session.get(AppStateRow, "upload_owners")
            owners = dict((row.value if row else None) or {})
        owner_id = owners.get(stored_name)
        return bool(owner_id and owner_id == user.get("id"))

    def list_cases(
        self,
        record_type: str | None = None,
        status: str | None = None,
        project: str | None = None,
    ) -> list[dict]:
        with self._sessions() as session:
            query = session.query(CaseRow).filter(CaseRow.is_deleted.is_(False))
            if record_type:
                query = query.filter(CaseRow.record_type == record_type)
            if status:
                query = query.filter(CaseRow.status == status)
            if project:
                query = query.filter(CaseRow.project == project)
            rows = query.order_by(CaseRow.created_at.desc()).all()
            return [_case_dict(row) for row in rows]

    def get_case(self, case_id: str) -> dict | None:
        with self._sessions() as session:
            row = session.get(CaseRow, case_id)
            if not row or row.is_deleted:
                return None
            data = _case_dict(row)
        return self._heal_itqan_attribution(data)

    def _heal_itqan_attribution(self, record: dict) -> dict:
        """Restore registrant vs uploader on linked ITQAN rows created before the split."""
        if record.get("record_type") != "itqan":
            return record
        fields = dict(record.get("fields") or {})
        source_id = str(fields.get("source_case_id") or "").strip()
        if not source_id:
            return record
        with self._sessions() as session:
            source = session.get(CaseRow, source_id)
            if not source or source.is_deleted:
                return record
            src_fields = dict(source.fields or {})
        original = str(src_fields.get("reported_by") or "").strip()
        uploader = str(
            src_fields.get("uploaded_by")
            or fields.get("uploaded_by")
            or ""
        ).strip()
        changed = False
        if original and fields.get("reported_by") != original:
            fields["reported_by"] = original
            changed = True
        if uploader and fields.get("uploaded_by") != uploader:
            fields["uploaded_by"] = uploader
            changed = True
        if not changed:
            return record
        record["fields"] = fields
        with self._lock, self._sessions() as session:
            row = session.get(CaseRow, record["id"])
            if row and not row.is_deleted:
                row.fields = fields
                flag_modified(row, "fields")
                session.commit()
        return record

    def period_bounds(
        self,
        period: str,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[date, date]:
        """Resolve dashboard/report period to inclusive Asia/Riyadh calendar dates."""
        today = datetime.now(AST).date()
        key = (period or "").strip().lower()
        if key == "custom":
            if not start_date or not end_date:
                raise ValueError("Custom period requires start_date and end_date.")
            if start_date > end_date:
                raise ValueError("start_date must be on or before end_date.")
            return start_date, end_date
        if key == "all":
            # Full authorized history — wide inclusive bounds in AST calendar days.
            return date(1970, 1, 1), date(2100, 12, 31)
        if key == "last_week":
            offset = (today.weekday() + 1) % 7
            this_sunday = today - timedelta(days=offset)
            start = this_sunday - timedelta(days=7)
            return start, this_sunday - timedelta(days=1)
        if key == "this_month":
            return today.replace(day=1), today
        if key == "this_week":
            offset = (today.weekday() + 1) % 7
            start = today - timedelta(days=offset)
            return start, today
        raise ValueError(
            "Unknown period. Use this_week, last_week, this_month, custom, or all."
        )

    def in_period(self, row: dict, start: date, end: date) -> bool:
        value = date.fromisoformat(row["date"])
        return start <= value <= end

    def _apply_view(
        self,
        rows: list[dict],
        view: str,
        project: str | None,
        department: str | None,
    ) -> list[dict]:
        if view == "projects":
            rows = [row for row in rows if row.get("project")]
            if project:
                rows = [row for row in rows if row["project"] == project]
        elif view == "departments":
            rows = [row for row in rows if row.get("department")]
            if department:
                rows = [row for row in rows if row["department"] == department]
        elif view == "overall":
            # Project/department filters apply in overall view too (Phase 2 FAIL).
            if project:
                rows = [row for row in rows if row.get("project") == project]
            if department:
                rows = [row for row in rows if row.get("department") == department]
        else:
            raise ValueError("View must be overall, projects, or departments.")
        return rows

    def dashboard(
        self,
        period: str = "this_week",
        view: str = "overall",
        project: str | None = None,
        department: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        user: dict | None = None,
    ) -> dict:
        start, end = self.period_bounds(period, start_date, end_date)
        allowed_set = project_scope(user) if user else None
        # Unauthorized project filter must not fall back to all projects.
        denied_project = bool(
            allowed_set is not None
            and project
            and (not allowed_set or project not in allowed_set)
        )
        base_rows = self.filter_cases_for_user(self.list_cases(), user)
        if denied_project:
            scoped: list[dict] = []
        else:
            scoped = self._apply_view(base_rows, view, project, department)
        rows = [row for row in scoped if self.in_period(row, start, end)]
        by_type = {"ai_camera": 0, "dashcam": 0, "speed": 0, "sos": 0, "itqan": 0}
        by_status = {"open": 0, "under_process": 0, "closed": 0}
        by_project: dict[str, int] = {}
        for row in rows:
            by_type[row["record_type"]] = by_type.get(row["record_type"], 0) + 1
            by_status[row["status"]] = by_status.get(row["status"], 0) + 1
            if row["project"]:
                by_project[row["project"]] = by_project.get(row["project"], 0) + 1
        confirm = [
            row
            for row in scoped
            if row["record_type"] in {"dashcam", "speed"} and row["status"] == "open"
        ]
        # ITQAN imports are reviewed on the ITQAN page, not Admin Review & Records.
        review = [
            row
            for row in scoped
            if row["status"] == "under_process" and row.get("record_type") != "itqan"
        ]
        open_sos = [
            row
            for row in scoped
            if row["record_type"] == "sos" and row["status"] == "open"
        ]
        aged = []
        cutoff = datetime.now(AST).date() - timedelta(days=7)
        for row in scoped:
            if (
                row["record_type"] == "ai_camera"
                and row["status"] == "open"
                and date.fromisoformat(row["date"]) <= cutoff
            ):
                aged.append(row)
        series = []
        today = datetime.now(AST).date()
        for i in range(7, -1, -1):
            day = today - timedelta(days=i * 7)
            year, week = week_from_date(day)
            counts = {"ai_camera": 0, "dashcam": 0, "speed": 0, "sos": 0, "itqan": 0}
            for row in scoped:
                if (
                    row.get("week_year") == year
                    and row.get("week_number") == week
                    and row["record_type"] in counts
                ):
                    counts[row["record_type"]] += 1
            series.append({"week": week, "week_year": year, **counts})
        by_department: dict[str, int] = {}
        for row in rows:
            if row.get("department"):
                by_department[row["department"]] = by_department.get(row["department"], 0) + 1
        weather = self._weather_summary(
            view=view,
            project=project,
            allowed_projects=set(allowed_set) if allowed_set is not None else None,
        )
        catalog_projects = [item["label"] for item in self.catalog.get("project")]
        if allowed_set is not None:
            projects = [p for p in catalog_projects if p in allowed_set]
            if not projects:
                projects = sorted(allowed_set)
        else:
            projects = catalog_projects
        return {
            "prototype": True,
            "authentication": "disabled",
            "storage": self.storage_label(),
            "period": period,
            "view": view,
            "project": project,
            "department": department,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "projects": projects,
            "departments": [item["label"] for item in self.catalog.get("department")],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "kpis": {
                "total": len(rows),
                **by_type,
                **{f"status_{key}": value for key, value in by_status.items()},
            },
            "by_status": by_status,
            "by_project": by_project,
            "by_department": by_department,
            "series_8_weeks": series,
            "needs_attention": {
                "confirm_driver": {
                    "count": len(confirm),
                    "case_id": confirm[0]["id"] if confirm else None,
                },
                "admin_review": {
                    "count": len(review),
                    "case_id": review[0]["id"] if review else None,
                },
                "open_sos": {
                    "count": len(open_sos),
                    "case_id": open_sos[0]["id"] if open_sos else None,
                },
                "ai_camera_open_over_7_days": {
                    "count": len(aged),
                    "case_id": aged[0]["id"] if aged else None,
                },
            },
            "latest": rows[:6],
            "weather_summary": weather,
            "category": self._category_stats(rows),
        }

    def _weather_summary(
        self,
        view: str = "overall",
        project: str | None = None,
        allowed_projects: set[str] | None = None,
    ) -> dict | None:
        """Highest weather readings from filled tables, scoped by dashboard project filter."""
        sheets = [
            sheet
            for sheet in self.get_weather()
            if sheet.get("observed_on")
            and (
                sheet.get("project_id")
                or sheet.get("location")
                or any(
                    reading.get(key) is not None
                    for reading in sheet.get("readings") or []
                    for key in (
                        "wind_speed_ms",
                        "temperature_c",
                        "rh_percent",
                        "co2_ppm",
                        "pm25",
                        "pm10",
                        "heat_index",
                    )
                )
            )
        ]
        if view == "projects" and project:
            sheets = [sheet for sheet in sheets if sheet.get("project") == project]
        elif allowed_projects:
            sheets = [
                sheet
                for sheet in sheets
                if not sheet.get("project") or sheet.get("project") in allowed_projects
            ]
        if not sheets:
            return None

        def max_metric(key: str) -> float | None:
            values = [
                reading[key]
                for sheet in sheets
                for reading in sheet.get("readings") or []
                if isinstance(reading.get(key), (int, float))
            ]
            return max(values) if values else None

        if view == "projects" and project and len(sheets) == 1:
            sheet = sheets[0]
            return {
                "project": sheet.get("project"),
                "location": sheet.get("location"),
                "observed_on": sheet.get("observed_on"),
                "scope": "project",
                "wind_speed_ms": max_metric("wind_speed_ms"),
                "temperature_c": max_metric("temperature_c"),
                "rh_percent": max_metric("rh_percent"),
                "heat_index": max_metric("heat_index"),
            }

        latest_on = max(
            (sheet["observed_on"] for sheet in sheets if sheet.get("observed_on")),
            default=None,
        )
        projects = sorted(
            {
                sheet["project"]
                for sheet in sheets
                if sheet.get("project")
            }
        )
        if view == "projects" and project:
            locations = sorted(
                {
                    sheet["location"]
                    for sheet in sheets
                    if sheet.get("location")
                }
            )
            return {
                "project": project,
                "location": ", ".join(locations) if locations else None,
                "observed_on": latest_on,
                "scope": "project",
                "wind_speed_ms": max_metric("wind_speed_ms"),
                "temperature_c": max_metric("temperature_c"),
                "rh_percent": max_metric("rh_percent"),
                "heat_index": max_metric("heat_index"),
            }

        return {
            "project": "All weather tables" if len(projects) != 1 else projects[0],
            "location": (
                f"{len(sheets)} tables"
                if len(sheets) > 1
                else next((sheet.get("location") for sheet in sheets), None)
            ),
            "observed_on": latest_on,
            "scope": "all",
            "wind_speed_ms": max_metric("wind_speed_ms"),
            "temperature_c": max_metric("temperature_c"),
            "rh_percent": max_metric("rh_percent"),
            "heat_index": max_metric("heat_index"),
        }

    def _category_stats(self, rows: list[dict]) -> dict:
        def slice_type(kind: str) -> list[dict]:
            return [row for row in rows if row["record_type"] == kind]

        ai = slice_type("ai_camera")
        dash = slice_type("dashcam")
        speed = slice_type("speed")
        sos = slice_type("sos")

        def status_counts(items: list[dict]) -> dict[str, int]:
            counts = {"open": 0, "under_process": 0, "closed": 0}
            for item in items:
                counts[item["status"]] += 1
            return counts

        exceedances = [
            item["fields"].get("exceedance_kmh", 0) for item in speed
        ]
        times = [
            item["fields"].get("time_to_see_seconds")
            for item in sos
            if item["fields"].get("time_to_see_seconds") is not None
        ]
        return {
            "ai_camera": {
                **status_counts(ai),
                "positive": sum(
                    1
                    for item in ai
                    if item["fields"].get("alert_type") == "Positive"
                ),
            },
            "dashcam": {
                **status_counts(dash),
                "high_risk": sum(1 for item in dash if item.get("risk_level") == "High Risk"),
            },
            "speed": {
                **status_counts(speed),
                "average_exceedance": (sum(exceedances) / len(exceedances)) if exceedances else 0,
                "bands": {
                    "up_to_10": sum(1 for value in exceedances if value <= 10),
                    "11_to_20": sum(1 for value in exceedances if 11 <= value <= 20),
                    "over_20": sum(1 for value in exceedances if value > 20),
                },
            },
            "sos": {
                "open": status_counts(sos)["open"],
                "closed": status_counts(sos)["closed"],
                "average_time_to_see_seconds": (sum(times) / len(times)) if times else 0,
                "fastest_seconds": min(times) if times else None,
                "slowest_seconds": max(times) if times else None,
            },
        }

    def get_weather(self) -> list[dict]:
        with self._sessions() as session:
            row = session.get(AppStateRow, "weather")
            sheets = row.value if row else self._empty_weather()
            return [dict(sheet) for sheet in sheets]

    def save_weather(self, sheets: list) -> list[dict]:
        saved = []
        for incoming in sheets:
            slot = incoming.slot
            filled = bool(incoming.project_id or incoming.location or incoming.observed_on)
            if filled and not (incoming.project_id and incoming.location and incoming.observed_on):
                raise ValueError(
                    "Project, Location and Date are required in each table you fill."
                )
            week = None
            project = None
            if incoming.observed_on:
                _y, week = week_from_date(incoming.observed_on)
            if incoming.project_id:
                project = self.catalog.label("project", incoming.project_id)
            readings = incoming.readings or [
                {
                    "time": hour,
                    "wind_speed_ms": None,
                    "temperature_c": None,
                    "rh_percent": None,
                    "co2_ppm": None,
                    "pm25": None,
                    "pm10": None,
                    "heat_index": None,
                    "remarks": None,
                }
                for hour in WEATHER_HOURS
            ]
            sheet = {
                "slot": slot,
                "project_id": incoming.project_id,
                "project": project,
                "location": incoming.location,
                "observed_on": incoming.observed_on.isoformat() if incoming.observed_on else None,
                "week_number": week,
                "readings": [item.model_dump() if hasattr(item, "model_dump") else item for item in readings],
            }
            saved.append(sheet)
        saved.sort(key=lambda item: item["slot"])
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "weather")
            if row:
                row.value = saved
            else:
                session.add(AppStateRow(key="weather", value=saved))
            session.commit()
        return saved

    def list_weather_stations(self, project: str | None = None) -> list[dict]:
        rows = WEATHER_STATIONS
        if project and project != "All":
            rows = [s for s in rows if s["project"] == project]
        return [dict(s) for s in rows]

    def get_weather_hourly(
        self,
        project: str,
        observed_on: date,
    ) -> list[dict]:
        stations = [s for s in WEATHER_STATIONS if s["project"] == project]
        with self._sessions() as session:
            saved = (
                session.query(WeatherHourlyReadingRow)
                .filter(
                    WeatherHourlyReadingRow.project == project,
                    WeatherHourlyReadingRow.observed_on == observed_on,
                )
                .all()
            )
            by_key = {(r.station_id, r.hour): r for r in saved}

        tables = []
        now = datetime.now(AST)
        today = now.date()
        for index, station in enumerate(stations, start=1):
            hours = []
            for hour in WEATHER_DAY_HOURS:
                row = by_key.get((station["id"], hour))
                upcoming = observed_on > today or (
                    observed_on == today and hour > now.hour
                )
                # Upcoming hours stay locked even if a prior save wrote a stub row.
                if upcoming:
                    hours.append(
                        {
                            "hour": hour,
                            "timeLabel": _hour_label(hour),
                            "status": "upcoming",
                        }
                    )
                elif row:
                    hours.append(
                        {
                            "hour": hour,
                            "timeLabel": _hour_label(hour),
                            "status": row.status,
                            "wind": row.wind_ms,
                            "temp": row.temp_c,
                            "rh": row.rh_percent,
                            "co2": row.co2_ppm,
                            "pm25": row.pm25,
                            "pm10": row.pm10,
                            "heatIndex": row.heat_index,
                            "category": (
                                {
                                    "level": row.category_level or 0,
                                    "name": row.category_name or "Normal",
                                    "prevention": _heat_category(
                                        row.heat_index or 0
                                    ).get("prevention", ""),
                                }
                                if row.heat_index is not None
                                else _heat_category(0)
                            ),
                            "remarks": row.remarks or "",
                            "loggedBy": row.logged_by,
                        }
                    )
                else:
                    hours.append(
                        {
                            "hour": hour,
                            "timeLabel": _hour_label(hour),
                            "status": "missing",
                        }
                    )
            tables.append(
                {
                    "stationId": station["id"],
                    "project": station["project"],
                    "location": station["loc"],
                    "tableIndex": index,
                    "tableCount": len(stations),
                    "dateIso": observed_on.isoformat(),
                    "hours": hours,
                }
            )
        return tables

    def save_weather_hourly(self, payload) -> list[dict]:
        observed_on = payload.observed_on
        station_id = payload.station_id.strip()
        project = payload.project.strip()
        location = payload.location.strip()
        if not any(s["id"] == station_id and s["project"] == project for s in WEATHER_STATIONS):
            # Allow unknown station ids only if project/location provided (future stations).
            if not project or not location:
                raise ValueError("Unknown weather station.")
        now = datetime.now(timezone.utc)
        local_now = datetime.now(AST)
        logged_by = (payload.logged_by or "").strip() or None

        with self._lock, self._sessions() as session:
            for cell in payload.readings:
                hour = int(cell.hour)
                if hour not in WEATHER_DAY_HOURS:
                    raise ValueError(f"Hour {hour} is outside the 7:00–14:00 window.")
                # Reject future hours so a save cannot unlock the rest of the day.
                if observed_on > local_now.date() or (
                    observed_on == local_now.date() and hour > local_now.hour
                ):
                    continue
                existing = (
                    session.query(WeatherHourlyReadingRow)
                    .filter(
                        WeatherHourlyReadingRow.station_id == station_id,
                        WeatherHourlyReadingRow.observed_on == observed_on,
                        WeatherHourlyReadingRow.hour == hour,
                    )
                    .one_or_none()
                )
                temp = cell.temp
                rh = cell.rh
                heat = cell.heat_index
                if heat is None and temp is not None and rh is not None:
                    heat = _calc_heat_index(float(temp), float(rh))
                cat = _heat_category(float(heat or 0)) if heat is not None else None
                has_values = any(
                    v is not None
                    for v in (cell.wind, temp, rh, cell.co2, cell.pm25, cell.pm10, heat)
                )
                status = cell.status if cell.status in {"ok", "missing"} else (
                    "ok" if has_values else "missing"
                )
                # Do not create empty shells for hours nobody entered — keeps
                # Logged-by scoped to hours that were actually saved.
                if existing is None and not has_values and status == "missing":
                    continue
                if existing is None:
                    existing = WeatherHourlyReadingRow(
                        id=str(uuid4()),
                        station_id=station_id,
                        project=project,
                        location=location,
                        observed_on=observed_on,
                        hour=hour,
                    )
                    session.add(existing)
                existing.project = project
                existing.location = location
                existing.wind_ms = cell.wind
                existing.temp_c = temp
                existing.rh_percent = rh
                existing.co2_ppm = cell.co2
                existing.pm25 = cell.pm25
                existing.pm10 = cell.pm10
                existing.heat_index = heat
                existing.category_level = cat["level"] if cat else None
                existing.category_name = cat["name"] if cat else None
                existing.remarks = cell.remarks
                existing.status = status
                # Per-hour logger only: use the cell's logger when provided.
                # Never stamp the request-level name onto empty / untouched hours.
                cell_logger = (getattr(cell, "logged_by", None) or "").strip() or None
                if cell_logger:
                    existing.logged_by = cell_logger
                elif has_values and not existing.logged_by:
                    existing.logged_by = logged_by
                elif not has_values and status == "missing":
                    existing.logged_by = None
                existing.updated_at = now
            session.commit()
        return self.get_weather_hourly(project, observed_on)

    def _day_max_from_rows(
        self,
        rows: list[WeatherHourlyReadingRow],
        day: date,
    ) -> dict:
        ok_rows = [r for r in rows if r.status == "ok"]
        expected = len(WEATHER_DAY_HOURS)
        if not ok_rows:
            return {
                "dateIso": day.isoformat(),
                "dayLabel": f"{_format_day_name(day)} {_format_short_day(day)}",
                "hoursLogged": 0,
                "hoursExpected": expected,
                "wind": 0,
                "temp": 0,
                "rh": 0,
                "co2": 0,
                "pm10": 0,
                "heatIndex": 0,
                "category": _heat_category(0),
            }
        wind = max((r.wind_ms or 0) for r in ok_rows)
        temp = max((r.temp_c or 0) for r in ok_rows)
        rh = max((r.rh_percent or 0) for r in ok_rows)
        co2 = max((r.co2_ppm or 0) for r in ok_rows)
        pm25 = max((r.pm25 or 0) for r in ok_rows)
        pm10 = max((r.pm10 or 0) for r in ok_rows)
        heat = max((r.heat_index or 0) for r in ok_rows)
        peak = max(ok_rows, key=lambda r: (r.heat_index or 0, r.hour))
        return {
            "dateIso": day.isoformat(),
            "dayLabel": f"{_format_day_name(day)} {_format_short_day(day)}",
            "hoursLogged": len(ok_rows),
            "hoursExpected": expected,
            "wind": round(wind, 1),
            "temp": round(temp, 1),
            "rh": rh,
            "co2": co2,
            "pm25": pm25,
            "pm10": pm10,
            "heatIndex": round(heat, 1),
            "peakHour": peak.hour,
            "category": _heat_category(heat),
        }

    def get_weather_day_maxes(
        self,
        date_from: date,
        date_to: date,
        project: str | None = None,
        projects: list[str] | None = None,
    ) -> list[dict]:
        """Daily highest readings from logged hourly rows only (no synthetic data)."""
        if date_to < date_from:
            date_from, date_to = date_to, date_from
        with self._sessions() as session:
            q = session.query(WeatherHourlyReadingRow).filter(
                WeatherHourlyReadingRow.observed_on >= date_from,
                WeatherHourlyReadingRow.observed_on <= date_to,
                WeatherHourlyReadingRow.status == "ok",
            )
            if project:
                q = q.filter(WeatherHourlyReadingRow.project == project)
            elif projects is not None:
                if not projects:
                    return []
                q = q.filter(WeatherHourlyReadingRow.project.in_(projects))
            rows = q.all()

        by_station_day: dict[tuple[str, date], list[WeatherHourlyReadingRow]] = {}
        for row in rows:
            by_station_day.setdefault((row.station_id, row.observed_on), []).append(row)

        station_meta = {s["id"]: s for s in WEATHER_STATIONS}
        out: list[dict] = []
        for (station_id, day), day_rows in by_station_day.items():
            day_max = self._day_max_from_rows(day_rows, day)
            if day_max["hoursLogged"] <= 0:
                continue
            meta = station_meta.get(station_id)
            out.append(
                {
                    "stationId": station_id,
                    "project": day_rows[0].project,
                    "location": day_rows[0].location
                    or (meta["loc"] if meta else station_id),
                    **day_max,
                }
            )
        out.sort(key=lambda item: (item["dateIso"], item["project"], item["location"]), reverse=True)
        return out

    def build_weather_weekly_preview(
        self,
        project: str,
        week_start: date,
    ) -> dict:
        week_start, week_end = _sunday_week_bounds(week_start)
        stations = [s for s in WEATHER_STATIONS if s["project"] == project]
        if not stations:
            raise ValueError("Unknown project for weather weekly log.")
        year, week = week_from_date(week_end)
        seen: list[str] = []
        for s in WEATHER_STATIONS:
            if s["project"] not in seen:
                seen.append(s["project"])
        project_index = seen.index(project) if project in seen else 0

        with self._sessions() as session:
            rows = (
                session.query(WeatherHourlyReadingRow)
                .filter(
                    WeatherHourlyReadingRow.project == project,
                    WeatherHourlyReadingRow.observed_on >= week_start,
                    WeatherHourlyReadingRow.observed_on <= week_end,
                )
                .all()
            )
        by_station_day: dict[tuple[str, date], list[WeatherHourlyReadingRow]] = {}
        for row in rows:
            by_station_day.setdefault((row.station_id, row.observed_on), []).append(row)

        days_by_station = []
        hours_logged = 0
        hours_expected = 0
        max_temp = 0.0
        max_humidity = 0.0
        max_heat = 0.0
        highest = _heat_category(0)
        for table_index, station in enumerate(stations, start=1):
            days = []
            for i in range(7):
                day = week_start + timedelta(days=i)
                day_rows = by_station_day.get((station["id"], day), [])
                day_max = self._day_max_from_rows(day_rows, day)
                days.append(day_max)
                hours_logged += day_max["hoursLogged"]
                hours_expected += day_max["hoursExpected"]
                if day_max["hoursLogged"] <= 0:
                    continue
                max_temp = max(max_temp, float(day_max["temp"]))
                max_humidity = max(max_humidity, float(day_max["rh"]))
                if float(day_max["heatIndex"]) >= max_heat:
                    max_heat = float(day_max["heatIndex"])
                    highest = day_max["category"]
            days_by_station.append(
                {
                    "location": station["loc"],
                    "tableIndex": table_index,
                    "tableCount": len(stations),
                    "days": days,
                }
            )

        log_id = f"WWL-{week}-{_project_code(project, project_index)}"
        return {
            "id": log_id,
            "project": project,
            "week": week,
            "weekYear": year,
            "weekStartIso": week_start.isoformat(),
            "weekEndIso": week_end.isoformat(),
            "weekLabel": f"Week {week} · {_format_short_day(week_start)}",
            "location": stations[0]["loc"],
            "stationCount": len(stations),
            "hoursLogged": hours_logged,
            "hoursExpected": hours_expected,
            "maxTemp": round(max_temp, 1),
            "maxHumidity": max_humidity,
            "maxHeatIndex": round(max_heat, 1),
            "highestCategory": highest,
            "remarks": "",
            "submittedBy": "",
            "submittedAtLabel": "",
            "daysByStation": days_by_station,
            "submitted": False,
        }

    def list_weather_weekly_logs(self, projects: list[str] | None = None) -> list[dict]:
        # Finalize any completed weeks before listing (same gate as weekly reports).
        self.ensure_auto_weather_weekly_logs()
        with self._sessions() as session:
            query = session.query(WeatherWeeklyLogRow).order_by(
                WeatherWeeklyLogRow.week_start.desc(),
                WeatherWeeklyLogRow.project.asc(),
            )
            if projects:
                query = query.filter(WeatherWeeklyLogRow.project.in_(projects))
            rows = query.all()
            return [self._weekly_log_dict(row) for row in rows]

    def get_weather_weekly_log(self, log_id: str) -> dict | None:
        with self._sessions() as session:
            row = session.get(WeatherWeeklyLogRow, log_id)
            return self._weekly_log_dict(row) if row else None

    def ensure_auto_weather_weekly_logs(self) -> list[dict]:
        """Persist weekly weather logs once a week ends (no manual submit needed).

        Uses the same Administration weeklyDay + weeklyAt gate as weekly reports.
        Only creates missing logs when hourly readings exist; never overwrites a
        human-submitted weekly log.
        """
        settings = self.get_platform_settings()
        weekly_day = str(settings.get("weeklyDay") or "Sunday")
        hour, minute = self._parse_daily_at(settings.get("weeklyAt") or "09:00")
        now = self._report_local_now()
        today = now.date()
        past_cutoff = (now.hour * 60 + now.minute) >= (hour * 60 + minute)
        compile_offset = self._weekday_offset_from_week_end(weekly_day)
        current_sunday, _ = _sunday_week_bounds(today)
        projects = list(dict.fromkeys(s["project"] for s in WEATHER_STATIONS))
        created: list[dict] = []
        # Current week + prior three: auto-log only weeks that have finalized.
        for week_offset in range(0, 4):
            week_start = current_sunday - timedelta(days=7 * week_offset)
            week_end = week_start + timedelta(days=6)
            compile_day = week_end + timedelta(days=compile_offset)
            finalized = today > compile_day or (
                today == compile_day and past_cutoff
            )
            if not finalized:
                continue
            for project in projects:
                row = self._auto_persist_weather_weekly(project, week_start)
                if row is not None:
                    created.append(row)
        return created

    def _auto_persist_weather_weekly(
        self, project: str, week_start: date
    ) -> dict | None:
        try:
            preview = self.build_weather_weekly_preview(project, week_start)
        except ValueError:
            return None
        if int(preview.get("hoursLogged") or 0) <= 0:
            return None
        now = datetime.now(timezone.utc)
        with self._lock, self._sessions() as session:
            existing = session.get(WeatherWeeklyLogRow, preview["id"])
            if existing is None:
                existing = (
                    session.query(WeatherWeeklyLogRow)
                    .filter(
                        WeatherWeeklyLogRow.project == project,
                        WeatherWeeklyLogRow.week_start
                        == date.fromisoformat(preview["weekStartIso"]),
                    )
                    .one_or_none()
                )
            if existing is not None:
                return None
            row = WeatherWeeklyLogRow(
                id=preview["id"],
                project=preview["project"],
                week_year=preview["weekYear"],
                week_number=preview["week"],
                week_start=date.fromisoformat(preview["weekStartIso"]),
                week_end=date.fromisoformat(preview["weekEndIso"]),
                location=preview["location"],
                station_count=preview["stationCount"],
                hours_logged=preview["hoursLogged"],
                hours_expected=preview["hoursExpected"],
                max_temp=preview["maxTemp"],
                max_humidity=preview["maxHumidity"],
                max_heat_index=preview["maxHeatIndex"],
                highest_category=preview["highestCategory"],
                remarks="",
                submitted_by="System (auto)",
                submitted_at=now,
                days_by_station=preview["daysByStation"],
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return self._weekly_log_dict(row)

    def submit_weather_weekly(self, payload) -> dict:
        preview = self.build_weather_weekly_preview(payload.project, payload.week_start)
        now = datetime.now(timezone.utc)
        remarks = (payload.remarks or "").strip()
        submitted_by = (payload.submitted_by or "").strip()
        if not submitted_by:
            raise ValueError("Submitted by is required.")
        with self._lock, self._sessions() as session:
            existing = session.get(WeatherWeeklyLogRow, preview["id"])
            if existing is None:
                existing = WeatherWeeklyLogRow(id=preview["id"])
                session.add(existing)
            existing.project = preview["project"]
            existing.week_year = preview["weekYear"]
            existing.week_number = preview["week"]
            existing.week_start = date.fromisoformat(preview["weekStartIso"])
            existing.week_end = date.fromisoformat(preview["weekEndIso"])
            existing.location = preview["location"]
            existing.station_count = preview["stationCount"]
            existing.hours_logged = preview["hoursLogged"]
            existing.hours_expected = preview["hoursExpected"]
            existing.max_temp = preview["maxTemp"]
            existing.max_humidity = preview["maxHumidity"]
            existing.max_heat_index = preview["maxHeatIndex"]
            existing.highest_category = preview["highestCategory"]
            existing.remarks = remarks
            existing.submitted_by = submitted_by
            existing.submitted_at = now
            existing.days_by_station = preview["daysByStation"]
            session.commit()
            session.refresh(existing)
            return self._weekly_log_dict(existing)

    def _weekly_log_dict(self, row: WeatherWeeklyLogRow) -> dict:
        return {
            "id": row.id,
            "project": row.project,
            "week": row.week_number,
            "weekYear": row.week_year,
            "weekStartIso": row.week_start.isoformat(),
            "weekEndIso": row.week_end.isoformat(),
            "weekLabel": f"Week {row.week_number} · {_format_short_day(row.week_start)}",
            "location": row.location,
            "stationCount": row.station_count,
            "hoursLogged": row.hours_logged,
            "hoursExpected": row.hours_expected,
            "maxTemp": row.max_temp,
            "maxHumidity": row.max_humidity,
            "maxHeatIndex": row.max_heat_index,
            "highestCategory": row.highest_category or _heat_category(0),
            "remarks": row.remarks or "",
            "submittedBy": row.submitted_by,
            "submittedAtLabel": _format_submitted_at(row.submitted_at),
            "daysByStation": row.days_by_station or [],
            "submitted": True,
        }

    def _seed_key_personnel_v1(self) -> None:
        """Persist Key Personnel packs once so Replit / SQLite keeps them."""
        from app.services.key_personnel_seed import (
            default_key_personnel_packs,
            empty_key_personnel_packs,
        )

        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "key_personnel_seeded_v1") is not None:
                return
            existing = session.get(AppStateRow, "key_personnel")
            # Production: structural empty packs only — never named demo contacts.
            if not get_settings().demo_fixtures_enabled:
                if existing is None or not isinstance(existing.value, dict):
                    session.add(
                        AppStateRow(
                            key="key_personnel", value=empty_key_personnel_packs()
                        )
                    )
                session.add(AppStateRow(key="key_personnel_seeded_v1", value=True))
                session.commit()
                return
            defaults = default_key_personnel_packs()
            if existing is None or not isinstance(existing.value, dict):
                session.add(AppStateRow(key="key_personnel", value=defaults))
            else:
                merged = dict(existing.value)
                for project_id, pack in defaults.items():
                    current = merged.get(project_id)
                    # Fill missing projects, or replace empty Jafurah placeholders.
                    if not isinstance(current, dict):
                        merged[project_id] = pack
                        continue
                    if project_id == "Jafurah":
                        names = {
                            str(row.get("name") or "")
                            for group in (current.get("groups") or [])
                            if isinstance(group, dict)
                            for row in (group.get("rows") or [])
                            if isinstance(row, dict)
                        }
                        if "Jason Michael" not in names:
                            # Keep any hotline the admin already typed.
                            pack = dict(pack)
                            pack["hotline"] = str(current.get("hotline") or "")
                            merged[project_id] = pack
                    elif project_id not in merged:
                        merged[project_id] = pack
                existing.value = merged
                flag_modified(existing, "value")
            session.add(AppStateRow(key="key_personnel_seeded_v1", value=True))
            session.commit()

    def _seed_key_personnel_mgs_v2(self) -> None:
        """Fill the MGS pack once (keeps any admin hotline already typed)."""
        from app.services.key_personnel_seed import mgs_pack

        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "key_personnel_seeded_mgs_v2") is not None:
                return
            if not get_settings().demo_fixtures_enabled:
                session.add(AppStateRow(key="key_personnel_seeded_mgs_v2", value=True))
                session.commit()
                return
            existing = session.get(AppStateRow, "key_personnel")
            packs = dict(existing.value) if existing and isinstance(existing.value, dict) else {}
            current = packs.get("MGS")
            names = {
                str(row.get("name") or "")
                for group in ((current or {}).get("groups") or [])
                if isinstance(group, dict)
                for row in (group.get("rows") or [])
                if isinstance(row, dict)
            }
            if "Zaid Nawwaf AlEitan" not in names:
                pack = mgs_pack()
                if isinstance(current, dict) and str(current.get("hotline") or "").strip():
                    pack = dict(pack)
                    pack["hotline"] = str(current.get("hotline") or "")
                packs["MGS"] = pack
                if existing:
                    existing.value = packs
                    flag_modified(existing, "value")
                else:
                    session.add(AppStateRow(key="key_personnel", value=packs))
            session.add(AppStateRow(key="key_personnel_seeded_mgs_v2", value=True))
            session.commit()

    def _seed_key_personnel_yanbu_v3(self) -> None:
        """Fill the Yanbu pack once (keeps any admin hotline already typed)."""
        from app.services.key_personnel_seed import yanbu_pack

        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "key_personnel_seeded_yanbu_v3") is not None:
                return
            if not get_settings().demo_fixtures_enabled:
                session.add(
                    AppStateRow(key="key_personnel_seeded_yanbu_v3", value=True)
                )
                session.commit()
                return
            existing = session.get(AppStateRow, "key_personnel")
            packs = dict(existing.value) if existing and isinstance(existing.value, dict) else {}
            current = packs.get("Yanbu")
            names = {
                str(row.get("name") or "")
                for group in ((current or {}).get("groups") or [])
                if isinstance(group, dict)
                for row in (group.get("rows") or [])
                if isinstance(row, dict)
            }
            if "Enjamamul Haque" not in names:
                pack = yanbu_pack()
                if isinstance(current, dict) and str(current.get("hotline") or "").strip():
                    pack = dict(pack)
                    pack["hotline"] = str(current.get("hotline") or "")
                packs["Yanbu"] = pack
                if existing:
                    existing.value = packs
                    flag_modified(existing, "value")
                else:
                    session.add(AppStateRow(key="key_personnel", value=packs))
            session.add(AppStateRow(key="key_personnel_seeded_yanbu_v3", value=True))
            session.commit()

    def _seed_key_personnel_ras_tanura_v4(self) -> None:
        """Fill the Ras Tanura pack once (keeps any admin hotline already typed)."""
        from app.services.key_personnel_seed import ras_tanura_pack

        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "key_personnel_seeded_ras_tanura_v4") is not None:
                return
            if not get_settings().demo_fixtures_enabled:
                session.add(
                    AppStateRow(
                        key="key_personnel_seeded_ras_tanura_v4", value=True
                    )
                )
                session.commit()
                return
            existing = session.get(AppStateRow, "key_personnel")
            packs = (
                dict(existing.value)
                if existing and isinstance(existing.value, dict)
                else {}
            )
            current = packs.get("Ras Tanura")
            names = {
                str(row.get("name") or "")
                for group in ((current or {}).get("groups") or [])
                if isinstance(group, dict)
                for row in (group.get("rows") or [])
                if isinstance(row, dict)
            }
            if "Sirajul Islam" not in names:
                pack = ras_tanura_pack()
                if isinstance(current, dict) and str(current.get("hotline") or "").strip():
                    pack = dict(pack)
                    pack["hotline"] = str(current.get("hotline") or "")
                packs["Ras Tanura"] = pack
                if existing:
                    existing.value = packs
                    flag_modified(existing, "value")
                else:
                    session.add(AppStateRow(key="key_personnel", value=packs))
            session.add(
                AppStateRow(key="key_personnel_seeded_ras_tanura_v4", value=True)
            )
            session.commit()

    def _seed_key_personnel_dhahran_v5(self) -> None:
        """Add empty Dhahran pack once so the tab exists before data is filled."""
        from app.services.key_personnel_seed import empty_project_pack

        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "key_personnel_seeded_dhahran_v5") is not None:
                return
            existing = session.get(AppStateRow, "key_personnel")
            packs = (
                dict(existing.value)
                if existing and isinstance(existing.value, dict)
                else {}
            )
            current = packs.get("Dhahran")
            if not isinstance(current, dict):
                packs["Dhahran"] = empty_project_pack("Dhahran")
                if existing:
                    existing.value = packs
                    flag_modified(existing, "value")
                else:
                    session.add(AppStateRow(key="key_personnel", value=packs))
            session.add(
                AppStateRow(key="key_personnel_seeded_dhahran_v5", value=True)
            )
            session.commit()

    def _seed_key_personnel_dhahran_trim_v6(self) -> None:
        """Dhahran-only: drop Saudi Aramco PMT group and hospital list once."""
        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "key_personnel_seeded_dhahran_v6") is not None:
                return
            existing = session.get(AppStateRow, "key_personnel")
            packs = (
                dict(existing.value)
                if existing and isinstance(existing.value, dict)
                else {}
            )
            current = packs.get("Dhahran")
            if isinstance(current, dict):
                pack = dict(current)
                groups = pack.get("groups")
                if isinstance(groups, list):
                    pack["groups"] = [
                        g
                        for g in groups
                        if not (
                            isinstance(g, dict)
                            and str(g.get("name", "")) == "Saudi Aramco PMT"
                        )
                    ]
                pack["hospitals"] = []
                packs["Dhahran"] = pack
                if existing:
                    existing.value = packs
                    flag_modified(existing, "value")
                else:
                    session.add(AppStateRow(key="key_personnel", value=packs))
            session.add(
                AppStateRow(key="key_personnel_seeded_dhahran_v6", value=True)
            )
            session.commit()

    def get_key_personnel(self) -> dict:
        self._seed_key_personnel_v1()
        self._seed_key_personnel_mgs_v2()
        self._seed_key_personnel_yanbu_v3()
        self._seed_key_personnel_ras_tanura_v4()
        self._seed_key_personnel_dhahran_v5()
        self._seed_key_personnel_dhahran_trim_v6()
        with self._sessions() as session:
            row = session.get(AppStateRow, "key_personnel")
            if row and isinstance(row.value, dict):
                return {str(k): dict(v) for k, v in row.value.items() if isinstance(v, dict)}
        from app.services.key_personnel_seed import (
            default_key_personnel_packs,
            empty_key_personnel_packs,
        )

        if get_settings().demo_fixtures_enabled:
            return default_key_personnel_packs()
        return empty_key_personnel_packs()

    def save_key_personnel(self, packs: dict) -> dict:
        if not isinstance(packs, dict) or not packs:
            raise ValueError("Key personnel payload must be a project map.")
        cleaned: dict = {}
        for project_id, pack in packs.items():
            if not isinstance(pack, dict):
                continue
            cleaned[str(project_id)] = dict(pack)
        if not cleaned:
            raise ValueError("No valid project packs provided.")
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "key_personnel")
            if row:
                row.value = cleaned
                flag_modified(row, "value")
            else:
                session.add(AppStateRow(key="key_personnel", value=cleaned))
            if session.get(AppStateRow, "key_personnel_seeded_v1") is None:
                session.add(AppStateRow(key="key_personnel_seeded_v1", value=True))
            session.commit()
        return self.get_key_personnel()

    def list_contacts(self, project_id: str | None = None) -> list[dict]:
        with self._sessions() as session:
            query = session.query(ContactRow)
            if project_id:
                query = query.filter(ContactRow.project_id == project_id)
            return [_contact_dict(row) for row in query.all()]

    def add_contact(self, payload) -> dict:
        if payload.category not in CONTACT_CATEGORIES:
            raise ValueError("Unknown contact category.")
        project = self.catalog.label("project", payload.project_id)
        if not project:
            raise ValueError("Unknown project.")
        item = {
            "id": str(uuid4()),
            "project_id": payload.project_id,
            "project": project,
            "category": payload.category,
            "name": payload.name,
            "job_title": payload.job_title,
            "role": payload.role,
            "contact_number": payload.contact_number,
            "email": payload.email,
        }
        with self._lock, self._sessions() as session:
            session.add(
                ContactRow(
                    id=item["id"],
                    project_id=item["project_id"],
                    project=item["project"],
                    category=item["category"],
                    name=item["name"],
                    job_title=item["job_title"],
                    role=item["role"],
                    contact_number=item["contact_number"],
                    email=item["email"],
                )
            )
            session.commit()
        return item

    def update_contact(self, contact_id: str, payload) -> dict | None:
        if payload.category not in CONTACT_CATEGORIES:
            raise ValueError("Unknown contact category.")
        with self._lock, self._sessions() as session:
            row = session.get(ContactRow, contact_id)
            if not row:
                return None
            row.category = payload.category
            row.name = payload.name.strip()
            row.job_title = (payload.job_title or "").strip() or None
            row.role = (payload.role or "").strip() or None
            row.contact_number = (payload.contact_number or "").strip() or None
            row.email = (payload.email or "").strip() or None
            session.commit()
            session.refresh(row)
            return _contact_dict(row)

    def delete_contact(self, contact_id: str) -> dict | None:
        with self._lock, self._sessions() as session:
            row = session.get(ContactRow, contact_id)
            if not row:
                return None
            item = _contact_dict(row)
            session.delete(row)
            session.commit()
            return item

    def _hw_state(self) -> dict:
        with self._sessions() as session:
            row = session.get(AppStateRow, "hw")
            if row:
                return dict(row.value)
        return {
            "project": self._empty_hw_project(),
            "department": self._empty_hw_dept(),
            "updated_at": None,
        }

    def _ai_camera_sites(self) -> list[str]:
        return [
            "Jafurah",
            "Yanbu",
            "Ras Tanura",
            "MGS",
            "Salasil",
            "Dhahran",
        ]

    def _redistribute_ai_cameras(
        self,
        project: dict[str, dict[str, int]],
        dept: dict[str, dict[str, int]],
    ) -> bool:
        """Keep AI Camera counts only on the six allowed project sites; never on departments."""
        allowed = self._ai_camera_sites()
        allowed_set = set(allowed)
        share = {
            "Jafurah": 0.422,
            "Yanbu": 0.187,
            "Dhahran": 0.09,
            "MGS": 0.075,
            "Salasil": 0.055,
            "Ras Tanura": 0.05,
        }
        total = 0
        dirty = False
        for site, counts in project.items():
            n = int(counts.get("AI Camera", 0) or 0)
            total += n
            if site not in allowed_set and n:
                dirty = True
        for counts in dept.values():
            n = int(counts.get("AI Camera", 0) or 0)
            total += n
            if n:
                dirty = True
            if int(counts.get("AI Camera", 0) or 0) != 0:
                counts["AI Camera"] = 0
                dirty = True
        if not dirty:
            return False

        for counts in project.values():
            counts["AI Camera"] = 0
        for counts in dept.values():
            counts["AI Camera"] = 0

        targets = [site for site in allowed if site in project] or list(allowed)
        for site in targets:
            project.setdefault(site, {})
            if "AI Camera" not in project[site]:
                # Ensure key exists for sites created only for redistribution.
                project[site] = dict(project[site])
        share_sum = sum(share.get(site, 0) for site in targets) or 1
        used = 0
        for i, site in enumerate(targets):
            if i == len(targets) - 1:
                n = max(0, total - used)
            else:
                n = max(0, round(total * (share.get(site, 0) / share_sum)))
                used += n
            project[site]["AI Camera"] = n
        return True

    def _migrate_ai_camera_locations_v1(self) -> None:
        """One-time + idempotent: AI cameras only at six project sites, never departments."""
        state = self._align_hw(self._hw_state())
        project = {
            site: dict(counts) for site, counts in state["project"].items()
        }
        dept = {
            name: dict(counts) for name, counts in state["department"].items()
        }
        if not self._redistribute_ai_cameras(project, dept):
            return
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "hw")
            value = {
                "project": project,
                "department": dept,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if row:
                row.value = value
                flag_modified(row, "value")
            else:
                session.add(AppStateRow(key="hw", value=value))
            session.commit()

    def _align_hw(self, state: dict) -> dict:
        project = self._empty_hw_project()
        dept = self._empty_hw_dept()
        saved_project = state.get("project") or {}
        saved_dept = state.get("department") or {}
        for site, counts in project.items():
            previous = dict(saved_project.get(site) or {})
            # Legacy combined bucket → helmet unless watch-only deploy site handled in migrate.
            if "SOS Devices" in previous and "Smart Helmet" not in previous:
                previous["Smart Helmet"] = int(previous.get("Smart Helmet", 0) or 0) + int(
                    previous.get("SOS Devices", 0) or 0
                )
            for dtype in counts:
                counts[dtype] = int(previous.get(dtype, 0) or 0)
        # Keep any extra sites that exist in saved data (still normalize AI cameras after).
        for site, previous in saved_project.items():
            if site in project:
                continue
            project[site] = {
                dtype: int((previous or {}).get(dtype, 0) or 0)
                for dtype in next(iter(project.values()), {"AI Camera": 0})
            }
            if "AI Camera" not in project[site]:
                project[site]["AI Camera"] = int((previous or {}).get("AI Camera", 0) or 0)
        legacy_dept = {"avl": "GPS", "dashcam": "Dashcam"}
        type_aliases = {label.lower(): label for label in next(iter(dept.values()), {})}
        type_aliases.update({old.lower(): new for old, new in legacy_dept.items()})
        # Keep inventory for admin-added departments even if temporarily inactive.
        for name, previous in saved_dept.items():
            if name in dept:
                continue
            dept[name] = {
                dtype: 0
                for dtype in next(iter(dept.values()), {"GPS": 0})
            }
        for name, counts in dept.items():
            previous = dict(saved_dept.get(name) or {})
            # Normalize legacy / mismatched keys onto current catalog labels.
            normalized: dict[str, int] = {}
            for raw_key, raw_val in previous.items():
                canon = type_aliases.get(str(raw_key).lower(), str(raw_key))
                normalized[canon] = normalized.get(canon, 0) + int(raw_val or 0)
            for old_key, new_key in legacy_dept.items():
                if old_key in previous and new_key not in normalized:
                    normalized[new_key] = int(previous.get(old_key, 0) or 0)
            for key in counts:
                counts[key] = int(normalized.get(key, 0) or 0)
        self._redistribute_ai_cameras(project, dept)
        return {
            "project": project,
            "department": dept,
            "updated_at": state.get("updated_at"),
        }

    def get_hw(self, user: dict | None = None) -> dict:
        raw = self._hw_state()
        dirty = self._ai_camera_inventory_dirty(raw)
        state = self._align_hw(raw)
        project = {site: dict(counts) for site, counts in state["project"].items()}
        dept = {name: dict(counts) for name, counts in state["department"].items()}
        allowed = project_scope(user)
        if dirty and allowed is None:
            self._persist_hw_state(project, dept)
            updated = datetime.now(timezone.utc).isoformat()
        else:
            updated = state.get("updated_at")
        if allowed is not None:
            project = {site: counts for site, counts in project.items() if site in allowed}
            # Department inventory has no project ownership and cannot be
            # attributed to an assigned project safely.
            dept = {}
            updated = None
        totals = {}
        grand = 0
        for site, counts in project.items():
            totals[site] = sum(counts.values())
            grand += totals[site]
        return {
            "prototype": True,
            "last_updated_at": updated,
            "project_counts": project,
            "project_totals": totals,
            "all_projects": grand,
            "department_counts": dept,
        }

    def _ai_camera_inventory_dirty(self, raw: dict) -> bool:
        allowed = set(self._ai_camera_sites())
        for site, counts in (raw.get("project") or {}).items():
            if int((counts or {}).get("AI Camera", 0) or 0) and site not in allowed:
                return True
        for counts in (raw.get("department") or {}).values():
            if int((counts or {}).get("AI Camera", 0) or 0):
                return True
        return False

    def _persist_hw_state(
        self,
        project: dict[str, dict[str, int]],
        dept: dict[str, dict[str, int]],
    ) -> None:
        value = {
            "project": project,
            "department": dept,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "hw")
            if row:
                row.value = value
                flag_modified(row, "value")
            else:
                session.add(AppStateRow(key="hw", value=value))
            session.commit()

    def save_hw(self, payload) -> dict:
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "hw")
            raw = dict(row.value) if row else {
                "project": {},
                "department": {},
                "updated_at": None,
            }
            state = self._align_hw(raw)
            project = {site: dict(counts) for site, counts in state["project"].items()}
            dept = {name: dict(counts) for name, counts in state["department"].items()}
            for site, counts in payload.project_counts.items():
                if site in project:
                    project[site].update(counts)
            for name, counts in payload.department_counts.items():
                if name in dept:
                    dept[name].update(counts)
            self._redistribute_ai_cameras(project, dept)
            value = {
                "project": project,
                "department": dept,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if row:
                row.value = value
            else:
                session.add(AppStateRow(key="hw", value=value))
            session.commit()
        return self.get_hw()

    def hw_register_template_path(self) -> Path:
        path = (
            Path(__file__).resolve().parents[2]
            / "data"
            / "SCC_HW_Device_Register_Template.xlsx"
        )
        if not path.is_file():
            raise FileNotFoundError("HW device register template is missing.")
        return path

    def get_hw_register(self, user: dict | None = None) -> dict:
        with self._sessions() as session:
            row = session.get(AppStateRow, "hw_register")
            items = []
            if row and isinstance(row.value, dict):
                raw_items = row.value.get("items")
                if isinstance(raw_items, list):
                    for item in raw_items:
                        if not isinstance(item, dict):
                            continue
                        device = str(item.get("device") or "")
                        status = str(item.get("status") or "")
                        coerced = dict(item)
                        coerced["status"] = self._hw_coerce_status_for_device(
                            device, status
                        )
                        items.append(coerced)
        items = [item for item in items if can_access_project(user, item.get("project"))]
        return {"items": items, "total": len(items)}

    def _save_hw_register_items(self, items: list[dict]) -> None:
        value = {
            "items": items,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "hw_register")
            if row:
                row.value = value
            else:
                session.add(AppStateRow(key="hw_register", value=value))
            session.commit()

    def update_hw_register_status(self, item_id: str, status: str) -> dict:
        with self._lock:
            items = self.get_hw_register()["items"]
            item = next((r for r in items if r.get("id") == item_id), None)
            if item is None:
                raise KeyError(item_id)
            if status not in set(self._hw_status_aliases().values()) or (
                status == "Assigned" and not self._hw_is_wearable(str(item.get("device") or ""))
            ):
                raise ValueError("Choose a valid status for this device.")
            item["status"] = status
            item["updatedIso"] = datetime.now(timezone.utc).isoformat()
            self._save_hw_register_items(items)
        return {"item": item, "items": items, "total": len(items)}

    def add_hw_register_item(self, payload) -> dict:
        """Append one Device Register row and bump project inventory."""
        device = str(getattr(payload, "device", "") or "").strip()
        serial = str(getattr(payload, "serial", "") or "").strip()
        status = str(getattr(payload, "status", "") or "").strip()
        project = str(getattr(payload, "project", "") or "").strip()
        system = str(getattr(payload, "system", "") or "").strip()
        if not device or not serial or not status or not project:
            raise ValueError("Device, serial, status, and project are required.")
        aliases = self._hw_device_aliases()
        device = aliases.get(device.lower(), device)
        status = self._hw_coerce_status_for_device(
            device, self._hw_status_aliases().get(status.lower(), status)
        )
        if status == "Assigned" and not self._hw_is_wearable(device):
            raise ValueError(
                "Status “Assigned” is only allowed for Smart Helmet and Smart Watch."
            )
        resolved = self._resolve_hw_location(project)
        if resolved is None:
            raise ValueError(f"Unknown project or department “{project}”.")
        project, location_kind = resolved
        if device == "AI Camera" and (
            location_kind != "project" or project not in {
                "Jafurah",
                "Yanbu",
                "Ras Tanura",
                "MGS",
                "Salasil",
                "Dhahran",
            }
        ):
            raise ValueError(
                "AI cameras can only be at Jafurah, Yanbu, Ras Tanura, MGS, Salasil, or Dhahran."
            )
        existing = self.get_hw_register()["items"]
        for item in existing:
            if str(item.get("serial") or "").strip().lower() == serial.lower():
                raise ValueError(f"Serial “{serial}” is already in the register.")
        if not system:
            catalog = {
                str(item.get("label") or "").strip(): str(item.get("notes") or "4S")
                for item in self.catalog.get("scc_device_type")
            }
            system = catalog.get(device, "4S")
        now_iso = datetime.now(timezone.utc).isoformat()
        row = {
            "id": f"DEV-{serial}",
            "device": device,
            "system": system,
            "serial": serial,
            "status": status,
            "project": project,
            "lastSignal": None,
            "registeredIso": now_iso,
            "updatedIso": now_iso,
        }
        items = [*existing, row]
        items.sort(key=lambda item: str(item.get("serial") or ""))
        self._save_hw_register_items(items)

        self._ensure_list_labels("department", list(self._HW_SCREENSHOT_DEPARTMENTS))
        state = self._align_hw(self._hw_state())
        project_counts = {
            site: dict(counts) for site, counts in state["project"].items()
        }
        dept_counts = {
            name: dict(counts) for name, counts in state["department"].items()
        }
        self._adjust_hw_location_count(
            project_counts, dept_counts, project, device, 1
        )
        self._redistribute_ai_cameras(project_counts, dept_counts)
        with self._lock, self._sessions() as session:
            hw_row = session.get(AppStateRow, "hw")
            value = {
                "project": project_counts,
                "department": dept_counts,
                "updated_at": now_iso,
            }
            if hw_row:
                hw_row.value = value
            else:
                session.add(AppStateRow(key="hw", value=value))
            session.commit()
        return {
            "item": row,
            "items": items,
            "total": len(items),
            "hw": self.get_hw(),
        }

    def _hw_device_aliases(self) -> dict[str, str]:
        aliases = {
            "ai cameras": "AI Camera",
            "ai camera": "AI Camera",
            "edge servers": "Edge Server",
            "edge server": "Edge Server",
            "routers": "Router",
            "router": "Router",
            "nvrs": "NVR",
            "nvr": "NVR",
            "smart helmets": "Smart Helmet",
            "smart helmet": "Smart Helmet",
            "smart watches": "Smart Watch",
            "smart watch": "Smart Watch",
            "weather stations": "Weather Station",
            "weather station": "Weather Station",
            "avl": "GPS",
            "gps": "GPS",
            "dashcams": "Dashcam",
            "dashcam": "Dashcam",
            "weight sensors": "Weight Sensor",
            "weight sensor": "Weight Sensor",
            "pwas": "PWAS",
            "sos devices": "Smart Helmet",
        }
        for item in self.catalog.get("scc_device_type"):
            label = str(item.get("label") or "").strip()
            if label:
                aliases[label.lower()] = label
        return aliases

    def _hw_status_aliases(self) -> dict[str, str]:
        allowed = {
            "Installed",
            "Assigned",
            "In Stock",
            "Under Maintenance",
            "Damaged",
            "Lost",
        }
        aliases = {name.lower(): name for name in allowed}
        aliases.update(
            {
                "in-stock": "In Stock",
                "stock": "In Stock",
                "maintenance": "Under Maintenance",
                "under maintainance": "Under Maintenance",
            }
        )
        return aliases

    @staticmethod
    def _hw_is_wearable(device: str) -> bool:
        return device in {"Smart Helmet", "Smart Watch"}

    def _hw_coerce_status_for_device(self, device: str, status: str) -> str:
        """Assigned is only valid for Smart Helmet / Smart Watch."""
        if status == "Assigned" and not self._hw_is_wearable(device):
            return "In Stock"
        return status

    def _adjust_hw_project_count(
        self,
        project_counts: dict[str, dict[str, int]],
        site: str,
        device: str,
        delta: int,
    ) -> None:
        if site not in project_counts or device not in project_counts[site]:
            return
        project_counts[site][device] = max(
            0, int(project_counts[site].get(device) or 0) + delta
        )

    def _adjust_hw_department_count(
        self,
        dept_counts: dict[str, dict[str, int]],
        name: str,
        device: str,
        delta: int,
    ) -> None:
        if name not in dept_counts:
            types = [item["label"] for item in self.catalog.get("scc_device_type")]
            dept_counts[name] = {dtype: 0 for dtype in types}
        if device not in dept_counts[name]:
            dept_counts[name][device] = 0
        dept_counts[name][device] = max(
            0, int(dept_counts[name].get(device) or 0) + delta
        )

    # Spreadsheet / fleet labels that should resolve to a hardware site or department.
    _HW_LOCATION_ALIASES: dict[str, str] = {
        "salasil rmd": "Salasil RMD Yard",
        "salasil rmd yard": "Salasil RMD Yard",
        "rmd-salasil": "Salasil RMD Yard",
        "rmd salasil": "Salasil RMD Yard",
        "salasil-fab": "Salasil Fabrication Shop",
        "salasil -fab": "Salasil Fabrication Shop",
        "salasil fab": "Salasil Fabrication Shop",
        "fabrication": "Salasil Fabrication Shop",
        "4s dept": "4S Department",
        "4s department": "4S Department",
        "medical devision": "Medical Division",
        "medical division": "Medical Division",
        "medical devision - jafurah": "Jafurah",
        "medical devision-rt": "Ras Tanura",
        "medical devision-mgs": "MGS",
        "medical devision- mgs": "MGS",
        "medical devision - sanad 1212": "Medical Division",
        "yanbu - emergency": "Yanbu",
        "transport": "Transportation",
        "procurment": "Procurement",
        "workshop administration": "Workshop",
        "workshop adminstration": "Workshop",
        "aramco emergency job": "Aramco Emergency Job",
        "mgs riyadh": "MGS",
    }

    _HW_SCREENSHOT_DEPARTMENTS: tuple[str, ...] = (
        "Salasil RMD Yard",
        "Dhahran Yard",
        "Salasil Fabrication Shop",
        "Rig Move",
        "Facility",
        "Pipe Dolly",
        "Logistics",
        "Medical Division",
        "Transportation",
        "4S Department",
        "Construction",
        "IT",
        "Workshop",
        "HR",
        "Zuluf",
        "Procurement",
        "Safaniya",
    )

    @staticmethod
    def _hw_location_key(value: object) -> str:
        """Same text, ignoring case and surrounding spaces."""
        return str(value or "").strip().casefold()

    def _resolve_hw_location(self, raw: object) -> tuple[str, str] | None:
        """Map an import location to (canonical label, 'project' | 'department')."""
        text = str(raw or "").strip()
        if not text:
            return None
        key = self._hw_location_key(text)
        candidate = self._HW_LOCATION_ALIASES.get(key, text)
        cand_key = self._hw_location_key(candidate)

        sites = [
            str(item.get("label") or "").strip()
            for item in self.catalog.get("hw_site")
        ]
        # Any department on the admin list, including newly added names.
        depts = [
            str(item.get("label") or "").strip()
            for item in self.catalog.get("department", active_only=False)
        ]
        for label in self._HW_SCREENSHOT_DEPARTMENTS:
            if label not in depts:
                depts.append(label)

        site_map = {self._hw_location_key(label): label for label in sites if label}
        dept_map = {self._hw_location_key(label): label for label in depts if label}
        # Names that exist as both a hardware site and a department stay on the site.
        if cand_key in site_map:
            return site_map[cand_key], "project"
        if cand_key in dept_map:
            return dept_map[cand_key], "department"
        return None

    def _adjust_hw_location_count(
        self,
        project_counts: dict[str, dict[str, int]],
        dept_counts: dict[str, dict[str, int]],
        location: str,
        device: str,
        delta: int,
    ) -> None:
        resolved = self._resolve_hw_location(location)
        if resolved is None:
            if location in dept_counts:
                self._adjust_hw_department_count(dept_counts, location, device, delta)
            else:
                self._adjust_hw_project_count(project_counts, location, device, delta)
            return
        label, kind = resolved
        if kind == "department":
            self._adjust_hw_department_count(dept_counts, label, device, delta)
        else:
            self._adjust_hw_project_count(project_counts, label, device, delta)

    def import_hw_register_excel(self, content: bytes) -> dict:
        """Parse Device Register Excel and merge into HW register + dashboard counts."""
        try:
            from openpyxl import load_workbook
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "openpyxl is required to import the HW device register."
            ) from exc
        from io import BytesIO

        wb = load_workbook(BytesIO(content), data_only=True)
        ws = wb[wb.sheetnames[0]]
        headers: dict[str, int] = {}
        for col in range(1, (ws.max_column or 0) + 1):
            raw = ws.cell(1, col).value
            if raw is None:
                continue
            key = str(raw).strip().lower().replace("_", " ")
            headers[key] = col
        device_col = headers.get("device")
        serial_col = headers.get("serial number") or headers.get("serial")
        status_col = headers.get("status")
        project_col = headers.get("project") or headers.get("project / location")
        if not all([device_col, serial_col, status_col, project_col]):
            raise ValueError(
                "Template must include Device, Serial Number, Status, and Project columns."
            )

        self._ensure_list_labels("department", list(self._HW_SCREENSHOT_DEPARTMENTS))
        device_aliases = self._hw_device_aliases()
        status_aliases = self._hw_status_aliases()
        system_by_device = {
            "AI Camera": "4S",
            "Edge Server": "4S",
            "Router": "4S",
            "NVR": "4S",
            "Smart Helmet": "4S",
            "Smart Watch": "4S",
            "Weather Station": "4S",
            "GPS": "FMS",
            "Dashcam": "FMS",
            "Weight Sensor": "FMS",
            "PWAS": "PWAS",
        }

        parsed: list[dict] = []
        errors: list[str] = []
        seen_serials: set[str] = set()
        for row_idx in range(2, (ws.max_row or 1) + 1):
            device_raw = ws.cell(row_idx, device_col).value
            serial_raw = ws.cell(row_idx, serial_col).value
            status_raw = ws.cell(row_idx, status_col).value
            project_raw = ws.cell(row_idx, project_col).value
            if all(v is None or str(v).strip() == "" for v in (device_raw, serial_raw, status_raw, project_raw)):
                continue
            # Skip instruction rows under the sample data.
            device_text = str(device_raw or "").strip()
            if device_text.lower().startswith("device:") or device_text.lower().startswith("status:"):
                continue
            serial = str(serial_raw or "").strip()
            if not serial:
                errors.append(f"Row {row_idx}: serial number is required.")
                continue
            if serial.lower() in seen_serials:
                errors.append(f"Row {row_idx}: duplicate serial “{serial}” in file.")
                continue
            seen_serials.add(serial.lower())
            device = device_aliases.get(device_text.lower())
            if not device:
                errors.append(f"Row {row_idx}: unknown device “{device_text}”.")
                continue
            status = status_aliases.get(str(status_raw or "").strip().lower())
            if not status:
                errors.append(f"Row {row_idx}: unknown status “{status_raw}”.")
                continue
            if status == "Assigned" and not self._hw_is_wearable(device):
                errors.append(
                    f"Row {row_idx}: status “Assigned” is only allowed for "
                    f"Smart Helmet and Smart Watch (got “{device}”)."
                )
                continue
            resolved = self._resolve_hw_location(project_raw)
            if resolved is None:
                project = str(project_raw or "").strip()
                errors.append(f"Row {row_idx}: unknown project “{project}”.")
                continue
            project, location_kind = resolved
            if device == "AI Camera" and (
                location_kind != "project"
                or project not in {
                    "Jafurah",
                    "Yanbu",
                    "Ras Tanura",
                    "MGS",
                    "Salasil",
                    "Dhahran",
                }
            ):
                errors.append(
                    f"Row {row_idx}: AI cameras can only be at Jafurah, Yanbu, "
                    f"Ras Tanura, MGS, Salasil, or Dhahran (got “{project}”)."
                )
                continue
            now_iso = datetime.now(timezone.utc).isoformat()
            parsed.append(
                {
                    "id": f"DEV-{serial}",
                    "device": device,
                    "system": system_by_device.get(device, "4S"),
                    "serial": serial,
                    "status": status,
                    "project": project,
                    "lastSignal": None,
                    "registeredIso": now_iso,
                    "updatedIso": now_iso,
                }
            )

        if errors and not parsed:
            raise ValueError("; ".join(errors[:5]))

        existing = self.get_hw_register()["items"]
        by_serial = {
            str(item.get("serial") or "").strip().lower(): dict(item)
            for item in existing
            if str(item.get("serial") or "").strip()
        }
        state = self._align_hw(self._hw_state())
        project_counts = {
            site: dict(counts) for site, counts in state["project"].items()
        }
        dept_counts = {
            name: dict(counts) for name, counts in state["department"].items()
        }
        added = 0
        updated = 0
        for item in parsed:
            key = item["serial"].lower()
            prev = by_serial.get(key)
            if prev is None:
                self._adjust_hw_location_count(
                    project_counts,
                    dept_counts,
                    item["project"],
                    item["device"],
                    1,
                )
                by_serial[key] = item
                added += 1
                continue
            old_project = str(prev.get("project") or "")
            old_device = str(prev.get("device") or "")
            if old_project != item["project"] or old_device != item["device"]:
                self._adjust_hw_location_count(
                    project_counts, dept_counts, old_project, old_device, -1
                )
                self._adjust_hw_location_count(
                    project_counts,
                    dept_counts,
                    item["project"],
                    item["device"],
                    1,
                )
            # Keep the original registration timestamp for period as-of counts.
            registered = (
                prev.get("registeredIso")
                or prev.get("updatedIso")
                or item.get("registeredIso")
            )
            merged = {
                **prev,
                **item,
                "id": prev.get("id") or item["id"],
                "registeredIso": registered,
            }
            by_serial[key] = merged
            updated += 1

        items = list(by_serial.values())
        items.sort(key=lambda row: str(row.get("serial") or ""))
        self._save_hw_register_items(items)

        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "hw")
            value = {
                "project": project_counts,
                "department": dept_counts,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            if row:
                row.value = value
            else:
                session.add(AppStateRow(key="hw", value=value))
            session.commit()

        return {
            "imported": len(parsed),
            "added": added,
            "updated": updated,
            "skipped_errors": errors[:20],
            "items": items,
            "hw": self.get_hw(),
        }

    def reports(self, user: dict | None = None) -> dict:
        rows = self.list_cases()
        catalog_projects = [item["label"] for item in self.catalog.get("project")]
        allowed_set = project_scope(user)
        if allowed_set is not None:
            rows = [row for row in rows if can_access_project(user, row.get("project"))]
            catalog_projects = [p for p in catalog_projects if p in allowed_set]
        by_project = []
        for name in catalog_projects:
            subset = [row for row in rows if row["project"] == name]
            by_project.append(
                {
                    "project": name,
                    "ai_camera": sum(1 for row in subset if row["record_type"] == "ai_camera"),
                    "dashcam": sum(1 for row in subset if row["record_type"] == "dashcam"),
                    "speed": sum(1 for row in subset if row["record_type"] == "speed"),
                    "sos": sum(1 for row in subset if row["record_type"] == "sos"),
                    "open": sum(1 for row in subset if row["status"] == "open"),
                    "under_process": sum(1 for row in subset if row["status"] == "under_process"),
                    "closed": sum(1 for row in subset if row["status"] == "closed"),
                    "total": len(subset),
                }
            )
        departments = []
        for item in self.catalog.get("department"):
            subset = [row for row in rows if row["department"] == item["label"]]
            departments.append(
                {
                    "department": item["label"],
                    "dashcam": sum(1 for row in subset if row["record_type"] == "dashcam"),
                    "speed": sum(1 for row in subset if row["record_type"] == "speed"),
                    "total": len(subset),
                }
            )
        packets = self._report_packets() if allowed_set is None or allowed_set else []
        packets = [
            packet
            for packet in packets
            if can_view_report(user, packet)
            and _report_packet_visible_in_history(packet)
        ]
        settings = self.get_platform_settings()
        if allowed_set is not None:
            # Scoped users only receive schedule settings (not distribution contacts).
            settings = {
                key: settings[key]
                for key in ("dailyAt", "weeklyDay", "weeklyAt", "monthlyDay")
                if key in settings
            }
        return {
            "prototype": True,
            "by_project": by_project,
            "by_department": departments,
            "details": rows,
            "packets": packets,
            "report_counts": {
                "stored_packets": len(packets),
                "generated": {
                    kind: sum(
                        1 for p in packets
                        if p.get("kind") == kind
                        and str(p.get("status") or "") not in {
                            "Compiling", "Scheduled", "No source data"
                        }
                        and bool(p.get("generated_at") or self._packet_has_approval(p))
                    )
                    for kind in ("daily", "weekly", "monthly")
                },
            },
            "settings": settings,
        }

    def _default_platform_settings(self) -> dict:
        return {
            "sla": {
                "High": {"hours": 24, "label": "24 h"},
                "Medium": {"hours": 72, "label": "3 days"},
                "Low": {"hours": 168, "label": "7 days"},
                "dueSoon": 0.75,
                "escalate": 2,
            },
            "safelifeDefault": True,
            "itqanDefault": True,
            "safelifeAsk": True,
            "itqanAsk": True,
            "notifyOperator": True,
            "notifyAdmin": True,
            "notifyHSE": True,
            "dailyAt": "23:59",
            # Weekly data window stays Sunday–Saturday; compile day/time are the
            # first matching weekday at/after that Saturday (e.g. Sunday 09:00 AST).
            "weeklyDay": "Sunday",
            "weeklyAt": "09:00",
            "monthlyDay": 1,
            # Editable in Administration → Report schedule. Test email overrides
            # HSE + Admin + PM inboxes so you can verify delivery on one address.
            "reportTestEmail": "rose.subait@binquraya.com",
            "reportHseEmail": "",
            "reportHseName": "Dept HSE",
            # Single Admin inbox for weekly co-sign email notices (in-app goes to all admins).
            "reportAdminEmail": "",
            "reportAdminName": "Admin",
            "reportDistribution": {
                "Jafurah": {
                    "name": "[PM name], Jafurah Project",
                    "email": "",
                },
                "MGS": {"name": "[PM name], MGS Project", "email": ""},
                "Yanbu": {"name": "[PM name], Yanbu Project", "email": ""},
                "Ras Tanura": {
                    "name": "[PM name], Ras Tanura Project",
                    "email": "",
                },
            },
        }

    def _ensure_sla_deadlines(self) -> None:
        """Fill missing SLA keys only — never overwrite admin-configured hours."""
        current = self.get_platform_settings()
        sla = dict(current.get("sla") or {})
        defaults = self._default_platform_settings()["sla"]
        changed = False
        for key in ("High", "Medium", "Low"):
            default = defaults[key]
            entry = dict(sla.get(key) or {})
            if entry.get("hours") is None:
                entry["hours"] = default["hours"]
                entry["label"] = default.get("label") or f"{default['hours']} hours"
                changed = True
            elif not entry.get("label"):
                hours = int(entry["hours"])
                if hours == default["hours"]:
                    entry["label"] = default.get("label") or f"{hours} hours"
                elif hours % 24 == 0:
                    days = hours // 24
                    entry["label"] = f"{days} day{'s' if days != 1 else ''}"
                else:
                    entry["label"] = f"{hours} hours"
                changed = True
            sla[key] = entry
        if sla.get("dueSoon") is None:
            sla["dueSoon"] = defaults.get("dueSoon", 0.75)
            changed = True
        if sla.get("escalate") is None:
            sla["escalate"] = defaults.get("escalate", 2)
            changed = True
        if changed:
            self.save_platform_settings({"sla": sla})

    def _seed_sla_demo_cases(self) -> None:
        """Backdated open AI Camera rows so Overdue / Due soon / Escalated can be verified."""
        with self._sessions() as session:
            if session.get(AppStateRow, "sla_demo_seeded_v2") is not None:
                return
        projects = [item["label"] for item in self.catalog.get("project") if item.get("is_active")]
        if not projects:
            projects = ["Jafurah", "MGS", "Yanbu"]
        now = datetime.now(timezone.utc)
        demos = [
            # High 24h · overdue (~6h past deadline)
            {
                "title": "[SLA TEST] High overdue — needs close-out",
                "risk": "High Risk",
                "age_h": 30,
                "project": projects[0],
                "location": "Pad A — SLA overdue",
                "status": "open",
            },
            # High 24h · escalated (2× = 48h)
            {
                "title": "[SLA TEST] High escalated to Dept HSE",
                "risk": "High Risk",
                "age_h": 55,
                "project": projects[0],
                "location": "Pad B — SLA escalated",
                "status": "open",
            },
            # Medium 72h · overdue
            {
                "title": "[SLA TEST] Medium overdue",
                "risk": "Medium Risk",
                "age_h": 80,
                "project": projects[1 % len(projects)],
                "location": "Yard — SLA overdue",
                "status": "under_process",
            },
            # Medium 72h · escalated (2× = 144h)
            {
                "title": "[SLA TEST] Medium escalated",
                "risk": "Medium Risk",
                "age_h": 150,
                "project": projects[1 % len(projects)],
                "location": "Gate 2 — SLA escalated",
                "status": "open",
            },
            # Low 168h · due soon (after 75% = 126h)
            {
                "title": "[SLA TEST] Low due soon reminder",
                "risk": "Low Risk",
                "age_h": 140,
                "project": projects[2 % len(projects)],
                "location": "Workshop — due soon",
                "status": "open",
            },
            # Low 168h · overdue
            {
                "title": "[SLA TEST] Low overdue",
                "risk": "Low Risk",
                "age_h": 180,
                "project": projects[2 % len(projects)],
                "location": "Laydown — SLA overdue",
                "status": "open",
            },
        ]
        for demo in demos:
            created = now - timedelta(hours=float(demo["age_h"]))
            occurred = created.date()
            year, week = week_from_date(occurred)
            self._insert_case(
                {
                    "id": str(uuid4()),
                    "case_id": self.next_case_id(),
                    "record_type": "ai_camera",
                    "status": demo["status"],
                    "project": demo["project"],
                    "department": None,
                    "title": demo["title"][:80],
                    "date": occurred.isoformat(),
                    "week_year": year,
                    "week_number": week,
                    "risk_level": demo["risk"],
                    "created_at": created,
                    "fields": {
                        "location": demo["location"],
                        "occurred_time": created.strftime("%H:%M"),
                        "alert_summary": demo["title"],
                        "alert_type": "Unsafe Act",
                        "category": "General Safety & Health Provisions",
                        "detection_method": "AI",
                        "reported_by": "Operator",
                        "observation_picture": None,
                        "camera_id": "CAM-SLA-01",
                        "safelife_update": False,
                        "safelife_ref": None,
                        "sla_demo": True,
                    },
                }
            )
        with self._lock, self._sessions() as session:
            session.add(AppStateRow(key="sla_demo_seeded_v2", value=True))
            session.commit()

    def _seed_dashcam_demo_cases(self) -> None:
        """Populate dashcam log + charts, including SLA overdue / due soon rows."""
        with self._sessions() as session:
            if session.get(AppStateRow, "dashcam_demo_seeded_v2") is not None:
                return
            # Replace noisy v1 demos (old open rows flooded overdue notifications).
            demo_rows = (
                session.query(CaseRow)
                .filter(CaseRow.record_type == "dashcam")
                .all()
            )
            for row in demo_rows:
                fields = row.fields or {}
                if fields.get("dashcam_demo"):
                    session.delete(row)
            old = session.get(AppStateRow, "dashcam_demo_seeded_v1")
            if old:
                session.delete(old)
            session.commit()
        projects = [item["label"] for item in self.catalog.get("project") if item.get("is_active")]
        departments = [
            item["label"] for item in self.catalog.get("department") if item.get("is_active")
        ]
        if not projects:
            projects = ["Jafurah", "MGS", "Yanbu", "Ras Tanura"]
        if not departments:
            departments = ["Transportation", "Workshop", "Logistics"]
        violations = [
            item["label"]
            for item in self.catalog.get("dashcam_observation_type")
            if item.get("is_active")
        ] or ["Camera Covered", "Tampering", "Smoking", "Using Phone", "Seat Belt"]
        vehicles = [
            item["label"] for item in self.catalog.get("vehicle_type") if item.get("is_active")
        ] or ["Light Vehicle", "Heavy Vehicle"]
        models = [
            item["label"] for item in self.catalog.get("model") if item.get("is_active")
        ] or ["Bus", "Pickup", "Car", "Van", "Truck"]
        risks = ["High Risk", "Medium Risk", "Low Risk"]
        now = datetime.now(timezone.utc)

        # Chart fillers: older opens get ITQAN so they don't spam SLA notifications.
        # Pending close-out = recent opens + dedicated SLA rows (age_h set).
        demos: list[dict] = [
            {"days": 1, "hh": 9, "status": "open", "risk": "High Risk", "viol": 3, "veh": 0, "model": 2, "assign": "project", "summary": "Phone use at junction", "driver": "Khalid M", "badge": "D210"},
            {"days": 2, "hh": 14, "status": "open", "risk": "Medium Risk", "viol": 4, "veh": 1, "model": 4, "assign": "project", "summary": "Seat belt not fastened — haul road", "driver": "Fahad S", "badge": "D211"},
            {"days": 3, "hh": 11, "status": "open", "risk": "Low Risk", "viol": 2, "veh": 0, "model": 1, "assign": "department", "summary": "Smoking inside cabin", "driver": "Nasser A", "badge": "D212"},
            {"days": 5, "hh": 10, "status": "under_process", "risk": "Medium Risk", "viol": 0, "veh": 1, "model": 0, "assign": "project", "summary": "Camera covered — under review", "driver": "Salem R", "badge": "D213", "itqan": True},
            {"days": 7, "hh": 16, "status": "closed", "risk": "High Risk", "viol": 1, "veh": 0, "model": 3, "assign": "project", "summary": "Tampering — camera replaced", "driver": "Yousef H", "badge": "D214", "itqan": True},
            {"days": 9, "hh": 11, "status": "closed", "risk": "Low Risk", "viol": 4, "veh": 0, "model": 2, "assign": "department", "summary": "Seat belt reminder closed", "driver": "Majed B", "badge": "D215", "itqan": True},
            {"days": 12, "hh": 13, "status": "under_process", "risk": "Medium Risk", "viol": 3, "veh": 1, "model": 4, "assign": "project", "summary": "Using phone while reversing", "driver": "Ibrahim T", "badge": "D216", "itqan": True},
            {"days": 14, "hh": 7, "status": "closed", "risk": "High Risk", "viol": 0, "veh": 1, "model": 4, "assign": "project", "summary": "Lens obstructed on truck", "driver": "Hassan Q", "badge": "D217", "itqan": True},
            {"days": 18, "hh": 15, "status": "closed", "risk": "Medium Risk", "viol": 2, "veh": 0, "model": 1, "assign": "department", "summary": "Smoking — coaching complete", "driver": "Omar Z", "badge": "D218", "itqan": True},
            {"days": 21, "hh": 12, "status": "under_process", "risk": "Low Risk", "viol": 4, "veh": 0, "model": 2, "assign": "project", "summary": "Seat belt lag after start", "driver": "Rami K", "badge": "D219", "itqan": True},
            {"days": 25, "hh": 10, "status": "closed", "risk": "High Risk", "viol": 1, "veh": 1, "model": 0, "assign": "project", "summary": "Cable check complete", "driver": "Badr N", "badge": "D220", "itqan": True},
            {"days": 28, "hh": 8, "status": "closed", "risk": "Medium Risk", "viol": 3, "veh": 0, "model": 3, "assign": "department", "summary": "Phone use — workshop run", "driver": "Tariq L", "badge": "D221", "itqan": True},
            {"days": 35, "hh": 17, "status": "closed", "risk": "Low Risk", "viol": 2, "veh": 1, "model": 4, "assign": "project", "summary": "Smoking near fuel bay", "driver": "Waleed F", "badge": "D222", "itqan": True},
            {"days": 42, "hh": 9, "status": "closed", "risk": "Medium Risk", "viol": 0, "veh": 0, "model": 1, "assign": "project", "summary": "Camera cover cleared", "driver": "Sami J", "badge": "D223", "itqan": True},
            {"days": 50, "hh": 14, "status": "closed", "risk": "High Risk", "viol": 1, "veh": 1, "model": 4, "assign": "department", "summary": "Dashcam reconnect closed", "driver": "Adel P", "badge": "D224", "itqan": True},
            {"days": 58, "hh": 11, "status": "closed", "risk": "Low Risk", "viol": 4, "veh": 0, "model": 2, "assign": "project", "summary": "Seat belt — archived", "driver": "Hani C", "badge": "D225", "itqan": True},
            {"days": 68, "hh": 16, "status": "closed", "risk": "Medium Risk", "viol": 3, "veh": 0, "model": 0, "assign": "project", "summary": "Phone use — older week", "driver": "Ziad E", "badge": "D226", "itqan": True},
            {"days": 80, "hh": 8, "status": "closed", "risk": "High Risk", "viol": 0, "veh": 1, "model": 4, "assign": "department", "summary": "Camera covered — Q3 close", "driver": "Faisal G", "badge": "D227", "itqan": True},
            # SLA demos (open, no ITQAN) — High 24h / Medium 72h / Low 168h
            {"days": 0, "hh": 6, "status": "open", "risk": "High Risk", "viol": 3, "veh": 0, "model": 2, "assign": "project", "summary": "[SLA] Dashcam High overdue", "driver": "SLA High", "badge": "SLA-H", "age_h": 30, "loc": "Gate 1 — SLA overdue"},
            {"days": 0, "hh": 6, "status": "open", "risk": "High Risk", "viol": 1, "veh": 1, "model": 4, "assign": "project", "summary": "[SLA] Dashcam High escalated", "driver": "SLA Esc", "badge": "SLA-E", "age_h": 55, "loc": "Pad C — SLA escalated"},
            {"days": 0, "hh": 6, "status": "open", "risk": "Medium Risk", "viol": 4, "veh": 0, "model": 1, "assign": "department", "summary": "[SLA] Dashcam Medium overdue", "driver": "SLA Med", "badge": "SLA-M", "age_h": 80, "loc": "Yard — SLA overdue"},
            {"days": 0, "hh": 6, "status": "open", "risk": "Low Risk", "viol": 2, "veh": 0, "model": 3, "assign": "project", "summary": "[SLA] Dashcam Low due soon", "driver": "SLA Soon", "badge": "SLA-S", "age_h": 140, "loc": "Workshop — due soon"},
            {"days": 0, "hh": 6, "status": "open", "risk": "Low Risk", "viol": 0, "veh": 1, "model": 0, "assign": "project", "summary": "[SLA] Dashcam Low overdue", "driver": "SLA Low", "badge": "SLA-L", "age_h": 180, "loc": "Laydown — SLA overdue"},
        ]

        for index, demo in enumerate(demos):
            age_h = demo.get("age_h")
            if age_h is not None:
                created = now - timedelta(hours=float(age_h))
            else:
                created = now - timedelta(days=int(demo["days"]), hours=int(demo["hh"]))
            occurred = created.date()
            year, week = week_from_date(occurred)
            use_project = demo["assign"] == "project"
            project = projects[index % len(projects)] if use_project else None
            department = (
                None if use_project else departments[index % len(departments)]
            )
            viol = violations[int(demo["viol"]) % len(violations)]
            vehicle = vehicles[int(demo["veh"]) % len(vehicles)]
            model = models[int(demo["model"]) % len(models)]
            summary = str(demo["summary"])
            fields: dict = {
                "assign_to": demo["assign"],
                "vehicle_type": vehicle,
                "model": model,
                "asset_number": f"DC-{1800 + index:04d}",
                "driver_name": demo["driver"],
                "driver_badge_number": demo["badge"],
                "rental_driver": False,
                "iqama_number": None,
                "occurred_time": created.strftime("%H:%M"),
                "violation_type": viol,
                "alert_summary": summary,
                "reported_by": "Operator" if index % 2 == 0 else "Admin",
                "violation_picture": None,
                "upload_to_itqan": True,
                "itqan_skip_reason": None,
                "dashcam_demo": True,
            }
            if demo.get("itqan"):
                fields["itqan_upload_proof"] = f"demo-itqan-{index}.png"
                fields["uploaded_by"] = "Operator"
                fields["close_out_action"] = ITQAN_CLOSE_OUT
                fields["confirmed_at"] = (created + timedelta(hours=4)).isoformat()
                fields["close_out_submitted_by"] = "Operator"
            self._insert_case(
                {
                    "id": str(uuid4()),
                    "case_id": self.next_case_id(),
                    "record_type": "dashcam",
                    "status": demo["status"],
                    "project": project,
                    "department": department,
                    "title": summary[:80],
                    "date": occurred.isoformat(),
                    "week_year": year,
                    "week_number": week,
                    "risk_level": demo["risk"] if demo["risk"] in risks else "Medium Risk",
                    "created_at": created,
                    "fields": fields,
                }
            )
        with self._lock, self._sessions() as session:
            session.add(AppStateRow(key="dashcam_demo_seeded_v2", value=True))
            session.commit()

    def _seed_speed_demo_cases(self) -> None:
        """Populate speed log + charts, including SLA overdue / due soon rows."""
        with self._sessions() as session:
            if session.get(AppStateRow, "speed_demo_seeded_v2") is not None:
                return
            demo_rows = (
                session.query(CaseRow)
                .filter(CaseRow.record_type == "speed")
                .all()
            )
            for row in demo_rows:
                fields = row.fields or {}
                if fields.get("speed_demo"):
                    session.delete(row)
            old = session.get(AppStateRow, "speed_demo_seeded_v1")
            if old is not None:
                session.delete(old)
            session.commit()
        projects = [item["label"] for item in self.catalog.get("project") if item.get("is_active")]
        departments = [
            item["label"] for item in self.catalog.get("department") if item.get("is_active")
        ]
        if not projects:
            projects = ["Jafurah", "MGS", "Yanbu", "Ras Tanura"]
        if not departments:
            departments = ["Transportation", "Workshop", "Logistics"]
        kinds = [
            item["label"]
            for item in self.catalog.get("speed_violation_type")
            if item.get("is_active")
        ] or ["ROW", "Public Road"]
        vehicles = [
            item["label"] for item in self.catalog.get("vehicle_type") if item.get("is_active")
        ] or ["Light Vehicle", "Heavy Vehicle"]
        models = [
            item["label"] for item in self.catalog.get("model") if item.get("is_active")
        ] or ["Bus", "Pickup", "Car", "Van", "Truck"]
        risks = ["High Risk", "Medium Risk", "Low Risk"]
        now = datetime.now(timezone.utc)

        # kind_i: 0 Public Road (120), 1 ROW (40) — prefer public first when available
        public_i = next((i for i, k in enumerate(kinds) if "public" in k.lower()), 0)
        row_i = next((i for i, k in enumerate(kinds) if "row" in k.lower()), len(kinds) - 1)

        demos: list[dict] = [
            # Chart / log fillers (older opens closed out so they don't spam SLA)
            {"days": 1, "hh": 8, "status": "open", "kind": public_i, "veh": 0, "model": 2, "perm": 120, "rec": 130, "assign": "project", "driver": "Khalid M", "badge": "SP210", "pos": 0},
            {"days": 2, "hh": 11, "status": "open", "kind": row_i, "veh": 1, "model": 4, "perm": 40, "rec": 52, "assign": "project", "driver": "Fahad S", "badge": "SP211", "pos": 1},
            {"days": 3, "hh": 15, "status": "open", "kind": public_i, "veh": 0, "model": 1, "perm": 120, "rec": 138, "assign": "department", "driver": "Nasser A", "badge": "SP212", "pos": 0},
            {"days": 5, "hh": 9, "status": "under_process", "kind": public_i, "veh": 1, "model": 4, "perm": 120, "rec": 145, "assign": "project", "driver": "Salem R", "badge": "SP213", "pos": 2, "itqan": True},
            {"days": 7, "hh": 14, "status": "closed", "kind": row_i, "veh": 0, "model": 2, "perm": 40, "rec": 48, "assign": "project", "driver": "Yousef H", "badge": "SP214", "pos": 0, "itqan": True},
            {"days": 9, "hh": 10, "status": "closed", "kind": public_i, "veh": 0, "model": 3, "perm": 120, "rec": 125, "assign": "department", "driver": "Majed B", "badge": "SP215", "pos": 3, "itqan": True},
            {"days": 12, "hh": 16, "status": "under_process", "kind": row_i, "veh": 1, "model": 0, "perm": 40, "rec": 58, "assign": "project", "driver": "Ibrahim T", "badge": "SP216", "pos": 1, "itqan": True},
            {"days": 14, "hh": 7, "status": "closed", "kind": public_i, "veh": 1, "model": 4, "perm": 120, "rec": 150, "assign": "project", "driver": "Hassan Q", "badge": "SP217", "pos": 2, "itqan": True},
            {"days": 18, "hh": 13, "status": "closed", "kind": public_i, "veh": 0, "model": 1, "perm": 120, "rec": 133, "assign": "department", "driver": "Omar Z", "badge": "SP218", "pos": 0, "itqan": True},
            {"days": 21, "hh": 12, "status": "under_process", "kind": row_i, "veh": 0, "model": 2, "perm": 40, "rec": 45, "assign": "project", "driver": "Rami K", "badge": "SP219", "pos": 0, "itqan": True},
            {"days": 25, "hh": 9, "status": "closed", "kind": public_i, "veh": 1, "model": 4, "perm": 120, "rec": 142, "assign": "project", "driver": "Badr N", "badge": "SP220", "pos": 1, "itqan": True},
            {"days": 28, "hh": 17, "status": "closed", "kind": row_i, "veh": 0, "model": 3, "perm": 40, "rec": 62, "assign": "department", "driver": "Tariq L", "badge": "SP221", "pos": 2, "itqan": True},
            {"days": 35, "hh": 11, "status": "closed", "kind": public_i, "veh": 0, "model": 2, "perm": 120, "rec": 128, "assign": "project", "driver": "Waleed F", "badge": "SP222", "pos": 0, "itqan": True},
            {"days": 42, "hh": 8, "status": "closed", "kind": public_i, "veh": 1, "model": 0, "perm": 120, "rec": 136, "assign": "project", "driver": "Sami J", "badge": "SP223", "pos": 3, "itqan": True},
            {"days": 50, "hh": 14, "status": "closed", "kind": row_i, "veh": 1, "model": 4, "perm": 40, "rec": 55, "assign": "department", "driver": "Adel P", "badge": "SP224", "pos": 1, "itqan": True},
            {"days": 58, "hh": 10, "status": "closed", "kind": public_i, "veh": 0, "model": 1, "perm": 120, "rec": 148, "assign": "project", "driver": "Hani C", "badge": "SP225", "pos": 0, "itqan": True},
            {"days": 68, "hh": 15, "status": "closed", "kind": row_i, "veh": 0, "model": 2, "perm": 40, "rec": 50, "assign": "project", "driver": "Ziad E", "badge": "SP226", "pos": 0, "itqan": True},
            {"days": 80, "hh": 9, "status": "closed", "kind": public_i, "veh": 1, "model": 4, "perm": 120, "rec": 155, "assign": "department", "driver": "Faisal G", "badge": "SP227", "pos": 2, "itqan": True},
            # SLA demos (open, no ITQAN) — High 24h / Medium 72h / Low 168h
            {"days": 0, "hh": 6, "status": "open", "kind": public_i, "veh": 0, "model": 2, "perm": 120, "rec": 145, "assign": "project", "driver": "SLA High", "badge": "SLA-SH", "pos": 0, "age_h": 30, "loc": "Highway 95 — SLA overdue"},
            {"days": 0, "hh": 6, "status": "open", "kind": row_i, "veh": 1, "model": 4, "perm": 40, "rec": 68, "assign": "project", "driver": "SLA Esc", "badge": "SLA-SE", "pos": 1, "age_h": 55, "loc": "ROW Zone B — SLA escalated"},
            {"days": 0, "hh": 6, "status": "open", "kind": public_i, "veh": 0, "model": 1, "perm": 120, "rec": 135, "assign": "department", "driver": "SLA Med", "badge": "SLA-SM", "pos": 0, "age_h": 80, "loc": "Access road — SLA overdue"},
            {"days": 0, "hh": 6, "status": "open", "kind": row_i, "veh": 0, "model": 2, "perm": 40, "rec": 48, "assign": "project", "driver": "SLA Soon", "badge": "SLA-SS", "pos": 0, "age_h": 140, "loc": "ROW Gate — due soon"},
            {"days": 0, "hh": 6, "status": "open", "kind": public_i, "veh": 1, "model": 4, "perm": 120, "rec": 128, "assign": "project", "driver": "SLA Low", "badge": "SLA-SL", "pos": 2, "age_h": 180, "loc": "Public road — SLA overdue"},
        ]

        for index, demo in enumerate(demos):
            age_h = demo.get("age_h")
            if age_h is not None:
                created = now - timedelta(hours=float(age_h))
            else:
                created = now - timedelta(days=int(demo["days"]), hours=int(demo["hh"]))
            occurred = created.date()
            year, week = week_from_date(occurred)
            use_project = demo["assign"] == "project"
            project = projects[index % len(projects)] if use_project else None
            department = (
                None if use_project else departments[index % len(departments)]
            )
            kind = kinds[int(demo["kind"]) % len(kinds)]
            vehicle = vehicles[int(demo["veh"]) % len(vehicles)]
            model = models[int(demo["model"]) % len(models)]
            permitted = float(demo["perm"])
            recorded = float(demo["rec"])
            exceedance = recorded - permitted
            risk = _speed_risk_from_exceedance(exceedance)
            summary = _speed_summary(kind, vehicle, permitted, recorded)
            if age_h is not None:
                tag = "escalated" if float(age_h) > 48 and risk == "High Risk" else (
                    "due soon" if risk == "Low Risk" and float(age_h) < 168 else "overdue"
                )
                title = f"[SLA] Speed {risk.replace(' Risk', '')} {tag}"
                summary = f"{title}. {summary}"
            else:
                title = summary
            fields: dict = {
                "assign_to": demo["assign"],
                "speed_violation_type": kind,
                "vehicle_type": vehicle,
                "model": model,
                "asset_number": f"SP-{1900 + index:04d}",
                "driver_name": demo["driver"],
                "driver_badge_number": demo["badge"],
                "rental_driver": index % 7 == 0,
                "iqama_number": f"2{100000000 + index}" if index % 7 == 0 else None,
                "location_coordinates": demo.get("loc") or f"26.{index % 9}, 49.{index % 9}",
                "occurred_time": created.strftime("%H:%M"),
                "permitted_speed_kmh": permitted,
                "vehicle_speed_kmh": recorded,
                "exceedance_kmh": exceedance,
                "alert_summary": summary,
                "reported_by": "Operator" if index % 2 == 0 else "Admin",
                "fms_evidence": ensure_demo_image(f"demo-fms-{index}", hue=200 + index * 17),
                "speed_demo": True,
            }
            if demo.get("itqan"):
                fields["itqan_upload_proof"] = f"demo-speed-itqan-{index}.png"
                fields["uploaded_by"] = "Operator"
                fields["close_out_action"] = ITQAN_CLOSE_OUT
                fields["confirmed_at"] = (created + timedelta(hours=4)).isoformat()
                fields["close_out_submitted_by"] = "Operator"
            self._insert_case(
                {
                    "id": str(uuid4()),
                    "case_id": self.next_case_id(),
                    "record_type": "speed",
                    "status": demo["status"],
                    "project": project,
                    "department": department,
                    "title": title[:80],
                    "date": occurred.isoformat(),
                    "week_year": year,
                    "week_number": week,
                    "risk_level": risk if risk in risks else "Medium Risk",
                    "created_at": created,
                    "fields": fields,
                }
            )
        with self._lock, self._sessions() as session:
            session.add(AppStateRow(key="speed_demo_seeded_v2", value=True))
            session.commit()

    def _seed_sos_demo_cases(self) -> None:
        """Populate wearables SOS log + charts, including 2h SLA overdue rows."""
        with self._sessions() as session:
            if session.get(AppStateRow, "sos_demo_seeded_v2") is not None:
                return
            for row in session.query(CaseRow).filter(CaseRow.record_type == "sos").all():
                fields = row.fields or {}
                if fields.get("sos_demo"):
                    session.delete(row)
            old = session.get(AppStateRow, "sos_demo_seeded_v1")
            if old is not None:
                session.delete(old)
            session.commit()
        projects = [item["label"] for item in self.catalog.get("project") if item.get("is_active")]
        if not projects:
            projects = ["Jafurah", "MGS", "Yanbu", "Ras Tanura"]
        sources = [
            item["label"] for item in self.catalog.get("sos_source") if item.get("is_active")
        ] or ["Smart Helmet", "Smart Watch"]
        locations = [
            "TCF Riyas",
            "Riyas Laydown",
            "Jafurah South",
            "Pad 4",
            "Gate 1",
            "Workshop",
            "Laydown",
            "Yard",
        ]
        workers = [
            ("Arslan Ahmad / 4412", "Arslan Ahmad"),
            ("Khalid M / D210", "Khalid M"),
            ("Fahad S / D211", "Fahad S"),
            ("Nasser A / D212", "Nasser A"),
            ("Salem R / D213", "Salem R"),
            ("Yousef H / D214", "Yousef H"),
            ("Majed B / D215", "Majed B"),
            ("Ibrahim T / D216", "Ibrahim T"),
            ("Hassan Q / D217", "Hassan Q"),
            ("Omar Z / D218", "Omar Z"),
        ]
        now = datetime.now(timezone.utc)

        # SOS SLA = 2h from created_at. due soon >1.5h, overdue >2h, escalated >4h.
        demos: list[dict] = [
            {"days": 0, "hh": 1, "see_s": 45, "status": "open", "src": 0, "loc": 0, "worker": 0, "age_h": 3.0, "sla": "overdue"},
            {"days": 0, "hh": 2, "see_s": 90, "status": "open", "src": 1, "loc": 1, "worker": 1, "age_h": 5.0, "sla": "escalated"},
            {"days": 0, "hh": 3, "see_s": 25, "status": "open", "src": 0, "loc": 2, "worker": 2, "age_h": 1.7, "sla": "due soon"},
            {"days": 1, "hh": 9, "see_s": 40, "status": "closed", "src": 0, "loc": 0, "worker": 3, "alarm": "False Alarm"},
            {"days": 1, "hh": 14, "see_s": 120, "status": "closed", "src": 1, "loc": 3, "worker": 4, "alarm": "False Alarm"},
            {"days": 2, "hh": 10, "see_s": 55, "status": "closed", "src": 0, "loc": 1, "worker": 5, "alarm": "True Alarm"},
            {"days": 2, "hh": 16, "see_s": 200, "status": "closed", "src": 0, "loc": 4, "worker": 6, "alarm": "False Alarm"},
            {"days": 3, "hh": 8, "see_s": 30, "status": "closed", "src": 1, "loc": 5, "worker": 7, "alarm": "False Alarm"},
            {"days": 4, "hh": 11, "see_s": 75, "status": "closed", "src": 0, "loc": 0, "worker": 8, "alarm": "False Alarm"},
            {"days": 5, "hh": 13, "see_s": 18, "status": "closed", "src": 0, "loc": 2, "worker": 9, "alarm": "False Alarm"},
            {"days": 7, "hh": 9, "see_s": 95, "status": "closed", "src": 1, "loc": 6, "worker": 0, "alarm": "False Alarm"},
            {"days": 9, "hh": 15, "see_s": 140, "status": "closed", "src": 0, "loc": 1, "worker": 1, "alarm": "False Alarm"},
            {"days": 12, "hh": 10, "see_s": 50, "status": "closed", "src": 0, "loc": 7, "worker": 2, "alarm": "False Alarm"},
            {"days": 14, "hh": 7, "see_s": 220, "status": "closed", "src": 1, "loc": 0, "worker": 3, "alarm": "False Alarm"},
            {"days": 18, "hh": 12, "see_s": 35, "status": "closed", "src": 0, "loc": 3, "worker": 4, "alarm": "True Alarm"},
            {"days": 21, "hh": 14, "see_s": 60, "status": "closed", "src": 0, "loc": 1, "worker": 5, "alarm": "False Alarm"},
            {"days": 25, "hh": 9, "see_s": 80, "status": "closed", "src": 1, "loc": 4, "worker": 6, "alarm": "False Alarm"},
            {"days": 28, "hh": 16, "see_s": 42, "status": "closed", "src": 0, "loc": 0, "worker": 7, "alarm": "False Alarm"},
            {"days": 35, "hh": 11, "see_s": 110, "status": "closed", "src": 0, "loc": 2, "worker": 8, "alarm": "False Alarm"},
            {"days": 42, "hh": 8, "see_s": 28, "status": "closed", "src": 1, "loc": 5, "worker": 9, "alarm": "False Alarm"},
            {"days": 50, "hh": 13, "see_s": 70, "status": "closed", "src": 0, "loc": 1, "worker": 0, "alarm": "False Alarm"},
            {"days": 58, "hh": 10, "see_s": 155, "status": "closed", "src": 0, "loc": 6, "worker": 1, "alarm": "False Alarm"},
            {"days": 68, "hh": 15, "see_s": 48, "status": "closed", "src": 1, "loc": 0, "worker": 2, "alarm": "False Alarm"},
            {"days": 80, "hh": 9, "see_s": 33, "status": "closed", "src": 0, "loc": 3, "worker": 3, "alarm": "False Alarm"},
        ]

        for index, demo in enumerate(demos):
            age_h = demo.get("age_h")
            if age_h is not None:
                created = now - timedelta(hours=float(age_h))
            else:
                created = now - timedelta(days=int(demo["days"]), hours=int(demo["hh"]))
            see_s = int(demo["see_s"])
            seen_at = created + timedelta(seconds=see_s)
            occurred = created.date()
            year, week = week_from_date(occurred)
            project = projects[index % len(projects)]
            source = sources[int(demo["src"]) % len(sources)]
            location = locations[int(demo["loc"]) % len(locations)]
            worker_badge, worker_name = workers[int(demo["worker"]) % len(workers)]
            title = worker_badge
            if demo.get("sla"):
                title = f"[SLA] SOS {demo['sla']} — {worker_name}"
            fields: dict = {
                "worker_name_badge": worker_badge,
                "sos_created_at": created.isoformat(),
                "seen_at": seen_at.isoformat(),
                "time_to_see_seconds": see_s,
                "location": location,
                "source": source,
                "reported_by": "Operator" if index % 2 == 0 else "Admin",
                "sos_demo": True,
            }
            if demo["status"] == "closed":
                fields["alarm"] = demo.get("alarm") or "False Alarm"
                fields["worker_picture"] = ensure_demo_image(
                    f"demo-sos-worker-{index}", hue=160 + index * 23
                )
                fields["picture_shared_by"] = "Site HSE / 9001"
                fields["closed_at"] = (created + timedelta(hours=1)).isoformat()
                fields["close_out_report"] = "Demo close-out — worker accounted for."
                fields["close_out_submitted_by"] = "Operator"
            else:
                # Open SOS rows still get a small thumb in the log (like Dashcam).
                fields["worker_picture"] = ensure_demo_image(
                    f"demo-sos-open-{index}", hue=140 + index * 19
                )
            self._insert_case(
                {
                    "id": str(uuid4()),
                    "case_id": self.next_case_id(),
                    "record_type": "sos",
                    "status": demo["status"],
                    "project": project,
                    "department": None,
                    "title": title[:80],
                    "date": occurred.isoformat(),
                    "week_year": year,
                    "week_number": week,
                    "risk_level": None,
                    "created_at": created,
                    "fields": fields,
                }
            )
        with self._lock, self._sessions() as session:
            session.add(AppStateRow(key="sos_demo_seeded_v2", value=True))
            session.commit()

    def _seed_itqan_demo_cases(self) -> None:
        """ITQAN log: sync from confirmed Dashcam/Speed + weighted demo volume."""
        with self._sessions() as session:
            if session.get(AppStateRow, "itqan_demo_seeded_v2") is not None:
                return
            for row in session.query(CaseRow).filter(CaseRow.record_type == "itqan").all():
                session.delete(row)
            old = session.get(AppStateRow, "itqan_demo_seeded_v1")
            if old is not None:
                session.delete(old)
            # Clear source→ITQAN links so sync can recreate with resolvable thumbs.
            for row in session.query(CaseRow).filter(
                CaseRow.record_type.in_(("dashcam", "speed"))
            ).all():
                fields = dict(row.fields or {})
                if fields.pop("itqan_case_id", None) is not None or "itqan_ref" in fields:
                    fields.pop("itqan_ref", None)
                    row.fields = fields
                    flag_modified(row, "fields")
            session.commit()

        # Dashcam/Speed rows are no longer auto-linked into ITQAN (sheet import does that).
        projects = [item["label"] for item in self.catalog.get("project") if item.get("is_active")]
        departments = [
            item["label"] for item in self.catalog.get("department") if item.get("is_active")
        ]
        if not projects:
            projects = ["Jafurah", "MGS", "Yanbu", "Ras Tanura"]
        if not departments:
            departments = ["Logistics", "Transportation"]
        scopes = [(p, None) for p in projects] + [
            (None, d) for d in departments if d in {"Logistics", "Transportation", "Workshop"}
        ] or [(projects[0], None)]
        violations = [
            ("Speeding", "Speed Violation", 0.55),
            ("Using Mobile Phone", "Dashcam Observation", 0.14),
            ("Not Using Seat Belt", "Dashcam Observation", 0.10),
            ("Tampering with Device", "Dashcam Observation", 0.08),
            ("Negligence / Reckless Driving", "Manual entry", 0.07),
            ("Distracted Driving", "Dashcam Observation", 0.06),
        ]
        statuses = [
            ("Under Safety", 0.31),
            ("Under HR Action", 0.19),
            ("Under Payroll", 0.08),
            ("Under Announcement", 0.01),
            ("Finished", 0.41),
        ]
        drivers = [
            ("Rajendrakumar Makwana", "81665"),
            ("Fahad S", "D211"),
            ("Nasser A", "D212"),
            ("Salem R", "D213"),
            ("Yousef H", "D214"),
            ("Majed B", "D215"),
            ("Ibrahim T", "D216"),
            ("Hassan Q", "D217"),
            ("Omar Z", "D218"),
            ("Rami K", "D219"),
        ]
        now = datetime.now(AST)
        demo_n = 72
        for index in range(demo_n):
            # Weighted pick without random module dependency beyond index hash.
            h = (index * 37 + 11) % 1000
            v_acc = 0.0
            violation, source, _ = violations[0]
            for label, src, w in violations:
                v_acc += w * 1000
                if h < v_acc:
                    violation, source = label, src
                    break
            h2 = (index * 53 + 7) % 1000
            s_acc = 0.0
            itqan_status = statuses[0][0]
            for label, w in statuses:
                s_acc += w * 1000
                if h2 < s_acc:
                    itqan_status = label
                    break
            if index > 45 and itqan_status != "Finished" and index % 3 == 0:
                itqan_status = "Finished"
            project, department = scopes[index % len(scopes)]
            driver, badge = drivers[index % len(drivers)]
            vehicle = "Heavy Vehicle" if index % 2 == 0 else "Light Vehicle"
            days = (index * 2) % 90
            hh = 7 + (index * 3) % 12
            mm = (index * 7) % 60
            occurred = (now - timedelta(days=days)).date()
            created = datetime.combine(occurred, time(hh, mm), tzinfo=AST).astimezone(
                timezone.utc
            )
            year, week = week_from_date(occurred)
            proof = ensure_demo_image(f"demo-itqan-{index}", hue=10 + index * 13)
            self._insert_case(
                {
                    "id": str(uuid4()),
                    "case_id": self.next_itqan_case_id(),
                    "record_type": "itqan",
                    "status": self._case_status_for_itqan(itqan_status),
                    "project": project,
                    "department": department,
                    "title": violation[:80],
                    "date": occurred.isoformat(),
                    "week_year": year,
                    "week_number": week,
                    "risk_level": None,
                    "created_at": created,
                    "fields": {
                        "assign_to": "project" if project else "department",
                        "itqan_ref": self.next_itqan_ref(),
                        "itqan_status": itqan_status,
                        "violation_type": violation,
                        "vehicle_type": vehicle,
                        "driver_name": driver,
                        "driver_badge_number": badge,
                        "occurred_time": f"{hh:02d}:{mm:02d}",
                        "source": source,
                        "source_case_id": None,
                        "source_record_type": None,
                        "source_case_label": None,
                        "itqan_upload_proof": proof,
                        "reported_by": "Operator" if index % 2 == 0 else "Admin",
                        "registered_at": created.isoformat(),
                        "itqan_demo": True,
                    },
                }
            )
        with self._lock, self._sessions() as session:
            session.add(AppStateRow(key="itqan_demo_seeded_v2", value=True))
            session.commit()

    def get_platform_settings(self) -> dict:
        with self._sessions() as session:
            row = session.get(AppStateRow, "platform_settings")
            if not row:
                return self._default_platform_settings()
            merged = self._default_platform_settings()
            if isinstance(row.value, dict):
                merged.update(row.value)
                if isinstance(row.value.get("sla"), dict):
                    merged["sla"] = {
                        **self._default_platform_settings()["sla"],
                        **row.value["sla"],
                    }
                if isinstance(row.value.get("reportDistribution"), dict):
                    defaults = self._default_platform_settings()["reportDistribution"]
                    dist = dict(defaults)
                    for project, entry in row.value["reportDistribution"].items():
                        if not isinstance(entry, dict):
                            continue
                        prev = dict(dist.get(project) or {})
                        dist[str(project)] = {
                            "name": str(entry.get("name") or prev.get("name") or ""),
                            "email": str(entry.get("email") or prev.get("email") or "").strip(),
                        }
                    merged["reportDistribution"] = dist
            return merged

    @staticmethod
    def _setting_bool(settings: dict, key: str, default: bool = True) -> bool:
        """Coerce persisted setting values to a real bool (handles 'false' / 0)."""
        if key not in settings:
            return default
        value = settings.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.strip().lower() not in {"", "0", "false", "no", "off"}
        return bool(value) if value is not None else default

    @staticmethod
    def _reporter_aliases(user: dict | None) -> set[str]:
        from app.schemas.auth import format_user_label

        if not user:
            return set()
        name = str(user.get("display_name") or "").strip()
        badge = str(user.get("badge_number") or "").strip()
        username = str(user.get("username") or "").strip()
        return {
            value.lower()
            for value in (
                format_user_label(name, badge),
                name,
                badge,
                username,
            )
            if value
        }

    @staticmethod
    def _case_reported_by(row: dict) -> str:
        fields = row.get("fields") or {}
        if not isinstance(fields, dict):
            return ""
        return str(
            fields.get("reported_by")
            or fields.get("uploaded_by")
            or fields.get("close_out_submitted_by")
            or ""
        ).strip()

    @staticmethod
    def _reporter_matches(reported_by: str, aliases: set[str]) -> bool:
        raw = (reported_by or "").strip().lower()
        if not raw or not aliases:
            return False
        if raw in aliases:
            return True
        return any(alias in raw or raw in alias for alias in aliases if len(alias) >= 2)

    def _report_packets_snapshot(self) -> list[dict]:
        """Read stored report packets without rebuilding / re-sending compile mail."""
        with self._sessions() as session:
            row = session.get(AppStateRow, "report_packets")
            if row and isinstance(row.value, list):
                items = [dict(item) for item in row.value if isinstance(item, dict)]
            else:
                items = []
        # Normalize weekly/monthly status from signatures so stale labels
        # never surface in notifications or other snapshot consumers.
        source_days = self._report_source_days()
        for item in items:
            if item.get("kind") in {"daily", "weekly", "monthly"} and not (
                self._packet_has_source(item, source_days) or self._packet_has_approval(item)
            ):
                item["status"] = "No source data"
                continue
            if str(item.get("status") or "").lower().startswith("compil"):
                continue
            if item.get("kind") == "weekly":
                item["status"] = self._weekly_signature_status(
                    hse_signed=bool(item.get("signed")),
                    admin_signed=bool(item.get("admin_signed")),
                    scope=item.get("scope"),
                )
                continue
            if item.get("kind") != "monthly":
                continue
            if item.get("issued"):
                item["status"] = "Issued"
                continue
            item["status"] = self._monthly_signature_status(
                hse_signed=bool(item.get("signed")),
                admin_signed=bool(item.get("admin_signed")),
                pm_signed=bool(item.get("pm_signed")),
                scope=item.get("scope"),
            )
        return [
            item for item in items if _report_packet_visible_in_history(item)
        ]

    @staticmethod
    def _monthly_needs_pm_approval(scope: object) -> bool:
        """Project monthlies need PM approval; All projects is HSE + Admin review only."""
        name = str(scope or "").strip()
        return bool(name) and name != "All projects"

    def _monthly_signature_status(
        self,
        *,
        hse_signed: bool,
        admin_signed: bool,
        pm_signed: bool,
        scope: object = None,
    ) -> str:
        # HSE + Admin mark reviewed; Project PM marks approved (project scopes only).
        needs_pm = self._monthly_needs_pm_approval(scope)
        if needs_pm:
            if hse_signed and admin_signed and pm_signed:
                return "Signed"
            if not hse_signed and not admin_signed and not pm_signed:
                return "Awaiting signatures"
            if not hse_signed:
                return "Awaiting HSE review"
            if not admin_signed:
                return "Awaiting Admin review"
            return "Awaiting PM approval"
        if hse_signed and admin_signed:
            return "Signed"
        if not hse_signed and not admin_signed:
            return "Awaiting signatures"
        if not hse_signed:
            return "Awaiting HSE review"
        return "Awaiting Admin review"

    @staticmethod
    def _weekly_requires_admin_review(scope: object) -> bool:
        """Admin confirms review only on the All projects weekly pack."""
        return str(scope or "").strip() == "All projects"

    def _weekly_signature_status(
        self, *, hse_signed: bool, admin_signed: bool, scope: object = None
    ) -> str:
        # Dept HSE approves every weekly pack; Admin only reviews All projects.
        needs_admin = self._weekly_requires_admin_review(scope)
        if needs_admin:
            if hse_signed and admin_signed:
                return "Signed"
            if not hse_signed and not admin_signed:
                return "Awaiting signatures"
            if not hse_signed:
                return "Awaiting HSE signature"
            return "Awaiting Admin signature"
        if hse_signed:
            return "Signed"
        return "Awaiting HSE signature"

    def _report_ready_notifications(
        self,
        *,
        kinds: set[str] | None = None,
        projects: list[str] | None = None,
        for_role: str | None = None,
    ) -> list[dict]:
        """In-app notices when compiled report packs are awaiting signature."""
        allowed_kinds = kinds or {"weekly", "monthly"}
        allowed_projects = (
            {str(p) for p in projects if str(p).strip()}
            if isinstance(projects, list)
            else None
        )
        items: list[dict] = []
        now = datetime.now(timezone.utc)
        for packet in self._report_packets_snapshot():
            kind = str(packet.get("kind") or "")
            if kind not in allowed_kinds:
                continue
            status = str(packet.get("status") or "")
            if not status.startswith("Awaiting"):
                continue
            if kind == "weekly":
                # Each role only sees packs still waiting on their own signature.
                if for_role == "dept_hse" and packet.get("signed"):
                    continue
                if for_role == "admin":
                    # Admin confirms All projects weekly; either HSE or Admin may sign first.
                    if not self._weekly_requires_admin_review(packet.get("scope")):
                        continue
                    if packet.get("admin_signed"):
                        continue
                if for_role is None:
                    needs_admin = self._weekly_requires_admin_review(packet.get("scope"))
                    if packet.get("signed") and (
                        not needs_admin or packet.get("admin_signed")
                    ):
                        continue
            if kind == "monthly":
                if packet.get("issued"):
                    continue
                needs_pm = self._monthly_needs_pm_approval(packet.get("scope"))
                # Each role only sees packs still waiting on their own signature.
                if for_role == "dept_hse" and packet.get("signed"):
                    continue
                if for_role == "admin":
                    if packet.get("admin_signed"):
                        continue
                if for_role in {"receiver", "project_pm"}:
                    if not needs_pm:
                        continue
                    # PM approves only after HSE + Admin have reviewed.
                    if (
                        not packet.get("signed")
                        or not packet.get("admin_signed")
                        or packet.get("pm_signed")
                    ):
                        continue
                if for_role is None:
                    if packet.get("signed") and packet.get("admin_signed") and (
                        not needs_pm or packet.get("pm_signed")
                    ):
                        continue
            scope = str(packet.get("scope") or "—")
            if allowed_projects is not None and scope not in allowed_projects:
                continue
            generated = packet.get("compile_notified_at") or packet.get("generated_at")
            age_h = 0.0
            if generated:
                try:
                    generated_at = datetime.fromisoformat(
                        str(generated).replace("Z", "+00:00")
                    )
                    if generated_at.tzinfo is None:
                        generated_at = generated_at.replace(tzinfo=timezone.utc)
                    age_h = max(0.0, (now - generated_at).total_seconds() / 3600.0)
                except ValueError:
                    age_h = 0.0
            label = str(packet.get("label") or packet.get("id") or kind.title())
            kind_label = "Weekly report" if kind == "weekly" else "Monthly report"
            items.append(
                {
                    "id": str(packet.get("id") or f"report-{kind}-{scope}"),
                    "case_id": str(packet.get("id") or label),
                    "record_type": "report",
                    "record_label": kind_label,
                    "project": scope if kind == "monthly" or scope != "—" else None,
                    "department": None,
                    "location": None,
                    "risk_level": None,
                    "risk_key": None,
                    "status": status,
                    "status_label": status,
                    "state": "report",
                    "state_label": "ready to sign",
                    "detail": f"{scope} · {label} · compiled · awaiting signature",
                    "age_hours": round(age_h, 1),
                    "over_hours": 0.0,
                    "left_hours": 0.0,
                    "deadline_hours": 0.0,
                    "href_hint": "reports",
                }
            )
        items.sort(key=lambda item: item["age_hours"], reverse=True)
        return items

    def _hse_report_ready_notifications(self, user: dict | None = None) -> list[dict]:
        """Dept HSE: assigned weekly + monthly packs awaiting HSE approval."""
        allowed = project_scope(user)
        return self._report_ready_notifications(
            kinds={"weekly", "monthly"},
            for_role="dept_hse",
            projects=sorted(allowed) if allowed is not None else None,
        )

    def _admin_report_ready_notifications(self, user: dict | None = None) -> list[dict]:
        """Admin: weekly All-projects confirm + monthly review notices."""
        del user  # Admins see every pack still needing Admin review/confirm.
        return self._report_ready_notifications(
            kinds={"weekly", "monthly"},
            for_role="admin",
            projects=None,
        )

    def _pm_report_ready_notifications(self, user: dict | None = None) -> list[dict]:
        """Project PM: monthly packs awaiting PM approval (after HSE + Admin review)."""
        projects = project_scope(user)
        return self._report_ready_notifications(
            kinds={"monthly"},
            projects=sorted(projects) if projects is not None else None,
            for_role="receiver",
        )

    def save_platform_settings(self, payload: dict) -> dict:
        current = self.get_platform_settings()
        next_value = {**current, **(payload or {})}
        if isinstance(payload.get("sla"), dict):
            next_value["sla"] = {**current.get("sla", {}), **payload["sla"]}
        if isinstance(payload.get("reportDistribution"), dict):
            merged_dist = dict(current.get("reportDistribution") or {})
            for project, entry in payload["reportDistribution"].items():
                if not isinstance(entry, dict):
                    continue
                prev = dict(merged_dist.get(project) or {})
                merged_dist[str(project)] = {
                    "name": str(entry.get("name") if entry.get("name") is not None else prev.get("name") or ""),
                    "email": str(
                        entry.get("email") if entry.get("email") is not None else prev.get("email") or ""
                    ).strip(),
                }
            next_value["reportDistribution"] = merged_dist
        if "reportTestEmail" in (payload or {}):
            next_value["reportTestEmail"] = str(payload.get("reportTestEmail") or "").strip()
        if "reportHseEmail" in (payload or {}):
            next_value["reportHseEmail"] = str(payload.get("reportHseEmail") or "").strip()
        if "reportHseName" in (payload or {}):
            next_value["reportHseName"] = str(payload.get("reportHseName") or "Dept HSE").strip()
        if "reportAdminEmail" in (payload or {}):
            next_value["reportAdminEmail"] = str(
                payload.get("reportAdminEmail") or ""
            ).strip()
        if "reportAdminName" in (payload or {}):
            next_value["reportAdminName"] = str(
                payload.get("reportAdminName") or "Admin"
            ).strip() or "Admin"
        for flag in ("notifyOperator", "notifyAdmin", "notifyHSE"):
            if flag in (payload or {}):
                next_value[flag] = self._setting_bool(payload, flag, True)
            else:
                next_value[flag] = self._setting_bool(next_value, flag, True)
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "platform_settings")
            if row:
                row.value = next_value
            else:
                session.add(AppStateRow(key="platform_settings", value=next_value))
            session.commit()
        return self.get_platform_settings()

    def _project_code(self, name: str, index: int) -> str:
        if (name or "").strip() == "All projects":
            return "ALL"
        letters = "".join(ch for ch in (name or "").upper() if ch.isalpha())
        return (letters[:3] or f"P{index + 1}").ljust(3, "X")[:3]

    @staticmethod
    def _report_scopes(projects: list[str]) -> list[str]:
        """Per-project packs plus one All-projects pack (same look, broader scope)."""
        return [*(projects or []), "All projects"]

    def _sunday_week_bounds(self, day) -> tuple:
        """Return (Sunday, Saturday) for the week containing day."""
        days_since_sunday = (day.weekday() + 1) % 7
        week_start = day - timedelta(days=days_since_sunday)
        week_end = week_start + timedelta(days=6)
        return week_start, week_end

    def _weekly_report_id(self, day, project_name: str, index: int) -> str:
        year, week = week_from_date(day)
        code = self._project_code(project_name, index)
        return f"WR-{year}-W{week:02d}-{code}"

    def _report_local_now(self) -> datetime:
        return datetime.now(AST)

    def _report_source_days(self) -> set[tuple[str, str, str]]:
        """Actual operational dates/scopes, not generated calendar periods."""
        days = {
            (str(row.get("project") or ""), str(row["date"])[:10], "case")
            for row in self.list_cases()
        }
        with self._sessions() as session:
            days.update(
                (r.project, r.observed_on.isoformat(), "weather")
                for r in session.query(WeatherHourlyReadingRow).all()
                if r.status == "ok" and any(v is not None for v in (
                    r.wind_ms, r.temp_c, r.rh_percent, r.co2_ppm, r.pm25, r.pm10, r.heat_index
                ))
            )
            for r in session.query(WeatherWeeklyLogRow).all():
                if r.hours_logged:
                    days.add((r.project, r.week_start.isoformat(), "weekly_weather"))
                    days.add((r.project, r.week_end.isoformat(), "weekly_weather"))
        for sheet in self.get_weather():
            day = sheet.get("observed_on")
            if day and any(
                any(reading.get(k) is not None for k in (
                    "wind_speed_ms", "temperature_c", "rh_percent", "co2_ppm", "pm25", "pm10", "heat_index"
                ))
                for reading in (sheet.get("readings") or [])
                if isinstance(reading, dict)
            ):
                days.add((str(sheet.get("project") or ""), str(day)[:10], "weather"))
        return days

    @staticmethod
    def _packet_has_source(packet: dict, source_days: set[tuple[str, str, str]]) -> bool:
        scope = str(packet.get("scope") or "")
        all_scope = scope == "All projects"
        return any(
            str(packet.get("a") or "") <= day <= str(packet.get("b") or "")
            and not (packet.get("kind") == "daily" and source == "weekly_weather")
            and (all_scope or scope == project)
            for project, day, source in source_days
        )

    @staticmethod
    def _packet_has_approval(packet: dict) -> bool:
        return bool(
            packet.get("signed")
            or packet.get("pm_signed")
            or packet.get("admin_signed")
            or packet.get("issued")
        )

    def _parse_daily_at(self, raw: object) -> tuple[int, int]:
        text = str(raw or "23:59").strip() or "23:59"
        match = re.match(r"^(\d{1,2}):(\d{2})$", text)
        if not match:
            return 23, 59
        hour = min(23, max(0, int(match.group(1))))
        minute = min(59, max(0, int(match.group(2))))
        return hour, minute

    def _rebuild_daily_packets(
        self, existing: list[dict], projects: list[str]
    ) -> list[dict]:
        """Build daily schedule candidates per project + All projects.

        Before the Administration dailyAt cutoff, today stays Compiling.
        At/after cutoff (and for every past day), status becomes Generated and
        generated_at is stamped so the report remains viewable.
        """
        settings = self.get_platform_settings()
        hour, minute = self._parse_daily_at(settings.get("dailyAt"))
        now = self._report_local_now()
        today = now.date()
        past_cutoff = (now.hour * 60 + now.minute) >= (hour * 60 + minute)
        by_id = {
            str(item.get("id") or ""): dict(item)
            for item in existing
            if isinstance(item, dict)
        }
        by_scope_day = {
            (str(item.get("scope") or ""), str(item.get("a") or "")[:10]): dict(item)
            for item in existing
            if isinstance(item, dict) and item.get("scope") and item.get("a")
        }
        rebuilt: list[dict] = []
        scopes = self._report_scopes(projects)
        # Evaluate the recent window without treating its dates as saved reports.
        for offset in range(30):
            day = today - timedelta(days=offset)
            day_key = day.strftime("%Y%m%d")
            day_iso = day.isoformat()
            is_today = day == today
            compiling = is_today and not past_cutoff
            status = "Compiling" if compiling else "Generated"
            generated_at = None
            if not compiling:
                generated_at = datetime(
                    day.year, day.month, day.day, hour, minute, tzinfo=AST
                ).isoformat()
            for index, name in enumerate(scopes):
                code = self._project_code(name, index)
                report_id = f"DR-{day_key}-{code}"
                # Migrate legacy single All-projects id DR-YYYYMMDD.
                legacy_all_id = f"DR-{day_key}" if name == "All projects" else None
                prev = (
                    by_id.get(report_id)
                    or (by_id.get(legacy_all_id) if legacy_all_id else None)
                    or by_scope_day.get((name, day_iso))
                    or {}
                )
                item = {
                    **prev,
                    "id": report_id,
                    "kind": "daily",
                    "scope": name,
                    "label": day_iso,
                    "status": status,
                    "a": day_iso,
                    "b": day_iso,
                    "signed": prev.get("signed"),
                    "issued": prev.get("issued"),
                    "generated_at": prev.get("generated_at") or generated_at,
                }
                # Never reopen a day that already finalized.
                if str(prev.get("status") or "") == "Generated" and compiling:
                    item["status"] = "Generated"
                    item["generated_at"] = prev.get("generated_at") or generated_at
                rebuilt.append(item)
        return rebuilt

    def _report_compile_key(self) -> str:
        """Fingerprint source rows, schedule, and the AST minute."""
        settings = self.get_platform_settings()
        schedule = {
            key: settings.get(key)
            for key in ("dailyAt", "weeklyDay", "weeklyAt", "monthlyDay")
        }
        now = self._report_local_now()
        with self._sessions() as session:
            cases = [
                (
                    row.id,
                    row.status,
                    row.project,
                    row.department,
                    row.occurred_on.isoformat() if row.occurred_on else "",
                    bool(row.is_deleted),
                    row.record_type,
                    row.title,
                    repr(row.fields or {}),
                )
                for row in session.query(CaseRow).all()
            ]
            weather = [
                (
                    row.id,
                    row.project,
                    row.observed_on.isoformat() if row.observed_on else "",
                    row.status,
                    str(row.updated_at or ""),
                )
                for row in session.query(WeatherHourlyReadingRow).all()
            ]
            logs = [
                (row.id, row.project, row.week_start.isoformat(), row.hours_logged)
                for row in session.query(WeatherWeeklyLogRow).all()
            ]
            weather_state = session.get(AppStateRow, "weather")
            sheets = weather_state.value if weather_state else None
            stored = session.get(AppStateRow, "report_packets")
            packets = stored.value if stored and isinstance(stored.value, list) else []
        payload = {
            "minute": now.strftime("%Y-%m-%dT%H:%M"),
            "schedule": schedule,
            "cases": sorted(cases),
            "weather": sorted(weather),
            "logs": sorted(logs),
            "sheets": sheets,
            "packets": packets,
            "generation": self._report_compile_generation,
        }
        raw = repr(payload).encode("utf-8", "replace")
        return hashlib.sha256(raw).hexdigest()

    def _report_packets(self) -> list[dict]:
        with self._lock:
            cache_key = self._report_compile_key()
            cached = self._report_compile_cache
            if cached and cached[0] == cache_key:
                return deepcopy(cached[1])
            packets = self._compile_report_packets()
            self._report_compile_cache = (self._report_compile_key(), deepcopy(packets))
            return packets

    def _compile_report_packets(self) -> list[dict]:
        projects = [item["label"] for item in self.catalog.get("project")]

        with self._sessions() as session:
            row = session.get(AppStateRow, "report_packets")
            packets = list(row.value) if row and isinstance(row.value, list) else []

        # Auto-submit completed weekly weather logs before source detection so
        # weather-only weeks attach to weekly report packs without a button press.
        self.ensure_auto_weather_weekly_logs()

        # Schedule windows are candidates only. Never create packets for empty
        # periods. Keep every saved packet, including older and signed history.
        source_days = self._report_source_days()
        rebuilt_daily = self._rebuild_daily_packets(
            [p for p in packets if p.get("kind") == "daily"],
            projects,
        )
        rebuilt_weekly = self._rebuild_weekly_packets(
            [p for p in packets if p.get("kind") == "weekly"],
            projects,
        )
        rebuilt_monthly = self._rebuild_monthly_packets(
            [p for p in packets if p.get("kind") == "monthly"],
            projects,
        )

        existing_by_id = {str(p.get("id") or ""): p for p in packets}
        result = {key: dict(value) for key, value in existing_by_id.items()}
        for item in rebuilt_daily + rebuilt_weekly + rebuilt_monthly:
            previous = existing_by_id.get(str(item.get("id") or ""))
            has_source = self._packet_has_source(item, source_days)
            if not has_source and not previous:
                continue
            if previous and self._packet_has_approval(previous):
                # Never rewrite signatures or historical issue evidence.
                result[item["id"]] = dict(previous)
                continue
            if not has_source:
                item["status"] = "No source data"
            result[item["id"]] = item
        # Drop legacy daily All ids (DR-YYYYMMDD) once DR-YYYYMMDD-ALL exists.
        for pid in list(result):
            if (
                result[pid].get("kind") == "daily"
                and result[pid].get("scope") == "All projects"
                and re.fullmatch(r"DR-\d{8}", str(pid) or "")
                and f"{pid}-ALL" in result
            ):
                result.pop(pid, None)
        packets = list(result.values())
        for item in packets:
            if item.get("kind") in {"daily", "weekly", "monthly"} and not (
                self._packet_has_source(item, source_days) or self._packet_has_approval(item)
            ):
                item["status"] = "No source data"
        packets = self._dispatch_compile_notifications(packets)
        for item in packets:
            if isinstance(item, dict):
                item.pop("_prev_status", None)
        if packets != list(existing_by_id.values()):
            self._save_report_packets(packets)
        return packets

    def _weekday_offset_from_week_end(self, name: str) -> int:
        """Days after Saturday (week end) when the weekly pack should compile.

        Saturday=0 (end of the Sun–Sat window), Sunday=1 (next morning), … Friday=6.
        """
        order = [
            "Saturday",
            "Sunday",
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
        ]
        clean = str(name or "Sunday").strip().title()
        if clean not in order:
            clean = "Sunday"
        return order.index(clean)

    def _calendar_month_shift(self, day: date, months: int) -> date:
        month_index = day.year * 12 + (day.month - 1) + months
        year = month_index // 12
        month = month_index % 12 + 1
        return date(year, month, 1)

    def _month_last_day(self, day: date) -> date:
        nxt = self._calendar_month_shift(day, 1)
        return nxt - timedelta(days=1)

    def _rebuild_weekly_packets(
        self, existing: list[dict], projects: list[str]
    ) -> list[dict]:
        """Build weekly schedule candidates per project + All, not completed reports.

        Data window is always Sunday–Saturday. Pack stays Compiling until
        Administration weeklyDay at weeklyAt on/after that Saturday (e.g. next
        Sunday 09:00 AST), then Dept HSE / Admin co-sign as configured.
        """
        settings = self.get_platform_settings()
        weekly_day = str(settings.get("weeklyDay") or "Sunday")
        hour, minute = self._parse_daily_at(settings.get("weeklyAt") or "09:00")
        now = self._report_local_now()
        today = now.date()
        past_cutoff = (now.hour * 60 + now.minute) >= (hour * 60 + minute)
        compile_offset = self._weekday_offset_from_week_end(weekly_day)

        by_id = {
            str(item.get("id") or ""): dict(item)
            for item in existing
            if isinstance(item, dict)
        }
        by_scope_range = {
            (
                str(item.get("scope") or ""),
                str(item.get("a") or ""),
                str(item.get("b") or ""),
            ): dict(item)
            for item in existing
            if isinstance(item, dict) and item.get("scope")
        }

        rebuilt: list[dict] = []
        current_sunday, _ = self._sunday_week_bounds(today)
        for week_offset in range(6):
            week_start = current_sunday - timedelta(days=7 * week_offset)
            week_end = week_start + timedelta(days=6)
            compile_day = week_end + timedelta(days=compile_offset)
            a = week_start.isoformat()
            b = week_end.isoformat()
            _, week_no = week_from_date(week_end)
            finalized = today > compile_day or (today == compile_day and past_cutoff)
            for index, name in enumerate(self._report_scopes(projects)):
                report_id = self._weekly_report_id(week_end, name, index)
                prev = by_id.get(report_id) or by_scope_range.get((name, a, b)) or {}
                if not prev and week_offset == 0:
                    prev = next(
                        (
                            dict(p)
                            for p in existing
                            if str(p.get("scope") or "") == name
                            and str(p.get("id") or "").startswith(f"WR-{today.year}-")
                            and "-W" not in str(p.get("id") or "")
                        ),
                        {},
                    )
                hse_signed = prev.get("signed")
                # Admin review stamps only apply to All projects weekly.
                admin_signed = (
                    prev.get("admin_signed")
                    if self._weekly_requires_admin_review(name)
                    else None
                )
                if not finalized:
                    status = "Compiling"
                    hse_signed = None
                    admin_signed = None
                    generated_at = None
                else:
                    status = self._weekly_signature_status(
                        hse_signed=bool(hse_signed),
                        admin_signed=bool(admin_signed),
                        scope=name,
                    )
                    generated_at = datetime(
                        compile_day.year,
                        compile_day.month,
                        compile_day.day,
                        hour,
                        minute,
                        tzinfo=AST,
                    ).isoformat()
                compile_notified_at = prev.get("compile_notified_at")
                if not finalized:
                    compile_notified_at = None
                item = {
                    **prev,
                    "id": report_id,
                    "kind": "weekly",
                    "scope": name,
                    "label": f"Week {week_no:02d} · {name}",
                    "status": status,
                    "a": a,
                    "b": b,
                    "signed": hse_signed,
                    "admin_signed": admin_signed,
                    "issued": prev.get("issued"),
                    "generated_at": prev.get("generated_at") or generated_at,
                    "compile_notified_at": compile_notified_at,
                    "_prev_status": str(prev.get("status") or ""),
                }
                rebuilt.append(item)
        return rebuilt

    def _rebuild_monthly_packets(
        self, existing: list[dict], projects: list[str]
    ) -> list[dict]:
        """Build monthly schedule candidates per project, not completed reports.

        After Administration monthlyDay of the following month the packet moves
        Compiling → Awaiting signatures. Dept HSE and Admin mark reviewed;
        Project PM then approves (project scopes). Status tracks who is still
        needed, then Signed when complete. (Issue / Issued is disabled.)
        """
        settings = self.get_platform_settings()
        monthly_day = min(10, max(1, int(settings.get("monthlyDay") or 1)))
        now = self._report_local_now()
        today = now.date()

        by_id = {
            str(item.get("id") or ""): dict(item)
            for item in existing
            if isinstance(item, dict)
        }
        by_scope_month = {
            (str(item.get("scope") or ""), str(item.get("a") or "")[:7]): dict(item)
            for item in existing
            if isinstance(item, dict) and item.get("scope") and item.get("a")
        }

        rebuilt: list[dict] = []
        current_month_start = today.replace(day=1)
        for month_offset in range(6):
            month_start = self._calendar_month_shift(current_month_start, -month_offset)
            month_end = self._month_last_day(month_start)
            next_month = self._calendar_month_shift(month_start, 1)
            ready_day = min(monthly_day, self._month_last_day(next_month).day)
            ready_on = date(next_month.year, next_month.month, ready_day)
            finalized = today >= ready_on
            month_label = month_start.strftime("%B %Y")
            a = month_start.isoformat()
            b = month_end.isoformat()
            for index, name in enumerate(self._report_scopes(projects)):
                code = self._project_code(name, index)
                report_id = (
                    f"MR-{month_start.year}-{month_start.month:02d}-{code}"
                )
                prev = (
                    by_id.get(report_id)
                    or by_scope_month.get((name, a[:7]))
                    or {}
                )
                hse_signed = prev.get("signed")
                admin_signed = prev.get("admin_signed")
                pm_signed = (
                    prev.get("pm_signed")
                    if self._monthly_needs_pm_approval(name)
                    else None
                )
                # Current / not-yet-due months stay Compiling.
                if not finalized:
                    status = "Compiling"
                    hse_signed = None
                    admin_signed = None
                    pm_signed = None
                    generated_at = None
                else:
                    status = self._monthly_signature_status(
                        hse_signed=bool(hse_signed),
                        admin_signed=bool(admin_signed),
                        pm_signed=bool(pm_signed),
                        scope=name,
                    )
                    generated_at = prev.get("generated_at") or datetime(
                        ready_on.year,
                        ready_on.month,
                        ready_on.day,
                        0,
                        0,
                        tzinfo=AST,
                    ).isoformat()
                compile_notified_at = prev.get("compile_notified_at")
                if not finalized:
                    compile_notified_at = None
                item = {
                    **prev,
                    "id": report_id,
                    "kind": "monthly",
                    "scope": name,
                    "label": month_label,
                    "status": status,
                    "a": a,
                    "b": b,
                    "signed": hse_signed,
                    "admin_signed": admin_signed,
                    "pm_signed": pm_signed,
                    "issued": None,
                    "generated_at": generated_at,
                    "compile_notified_at": compile_notified_at,
                    "_prev_status": str(prev.get("status") or ""),
                }
                rebuilt.append(item)
        return rebuilt

    def _hse_notify_inbox(self) -> dict | None:
        """Dept HSE inbox for compile notices (test override wins)."""
        settings = self.get_platform_settings()
        test = str(settings.get("reportTestEmail") or "").strip()
        name = str(settings.get("reportHseName") or "Dept HSE").strip() or "Dept HSE"
        email = test or str(settings.get("reportHseEmail") or "").strip()
        if not email:
            return None
        return {"name": name, "email": email}

    def _admin_notify_inbox(self) -> dict | None:
        """Single Admin inbox for weekly co-sign email notices (test override wins)."""
        settings = self.get_platform_settings()
        test = str(settings.get("reportTestEmail") or "").strip()
        name = str(settings.get("reportAdminName") or "Admin").strip() or "Admin"
        email = test or str(settings.get("reportAdminEmail") or "").strip()
        if not email:
            return None
        return {"name": name, "email": email}

    def _pm_notify_inbox(self, scope: str) -> dict | None:
        """Project PM inbox for that scope (test override wins)."""
        settings = self.get_platform_settings()
        test = str(settings.get("reportTestEmail") or "").strip()
        dist = self.resolve_monthly_distribution(scope)
        name = str(dist.get("name") or f"[PM name], {scope} Project")
        # resolve_monthly_distribution already applies test override to email.
        email = str(dist.get("email") or "").strip() or test
        if not email:
            return None
        return {"name": name, "email": email}

    def _dispatch_compile_notifications(self, packets: list[dict]) -> list[dict]:
        """Email when weekly/monthly packets first become awaiting signature.

        - Weekly: one HSE digest + one Admin digest (single configured Admin email).
        - Monthly: one HSE email for all new packs + one PM email per project.
        """
        from app.services.report_mail import send_report_ready_notice

        newly_weekly: list[dict] = []
        newly_monthly: list[dict] = []
        for item in packets:
            kind = item.get("kind")
            if kind not in {"weekly", "monthly"}:
                item.pop("_prev_status", None)
                continue
            status = str(item.get("status") or "")
            prev_status = str(item.pop("_prev_status", "") or "")
            awaiting = status.startswith("Awaiting")
            newly = awaiting and prev_status in {"", "Compiling", "No source data"}
            if not newly or item.get("compile_notified_at"):
                continue
            if kind == "weekly":
                newly_weekly.append(item)
            else:
                newly_monthly.append(item)

        now_iso = datetime.now(timezone.utc).isoformat()

        def mark(items: list[dict], deliveries: list[dict]) -> None:
            for item in items:
                item["compile_notified_at"] = now_iso
                item["compile_notify"] = {"at": now_iso, "deliveries": deliveries}

        settings = self.get_platform_settings()
        notify_hse = self._setting_bool(settings, "notifyHSE", True)
        notify_admin = self._setting_bool(settings, "notifyAdmin", True)

        # --- Weekly: HSE digest + single Admin digest ---
        if newly_weekly:
            deliveries: list[dict] = []
            report_payload = [
                {
                    "id": p.get("id"),
                    "scope": p.get("scope"),
                    "label": p.get("label"),
                }
                for p in newly_weekly
            ]
            hse = self._hse_notify_inbox() if notify_hse else None
            if hse:
                try:
                    deliveries.append(
                        send_report_ready_notice(
                            to_email=hse["email"],
                            to_name=hse["name"],
                            kind="weekly",
                            role_hint="Dept HSE",
                            reports=report_payload,
                        )
                    )
                except Exception:
                    pass
            elif not notify_hse:
                deliveries.append({"mode": "skipped", "reason": "notifyHSE off"})
            admin_inbox = self._admin_notify_inbox() if notify_admin else None
            if admin_inbox:
                try:
                    deliveries.append(
                        send_report_ready_notice(
                            to_email=admin_inbox["email"],
                            to_name=admin_inbox["name"],
                            kind="weekly",
                            role_hint="Admin",
                            reports=report_payload,
                        )
                    )
                except Exception:
                    pass
            elif not notify_admin:
                deliveries.append({"mode": "skipped", "reason": "notifyAdmin off"})
            if deliveries:
                mark(newly_weekly, deliveries)

        # --- Monthly: one HSE digest + one PM email per project ---
        if newly_monthly:
            hse = self._hse_notify_inbox() if notify_hse else None
            hse_delivery = None
            if hse:
                try:
                    hse_delivery = send_report_ready_notice(
                        to_email=hse["email"],
                        to_name=hse["name"],
                        kind="monthly",
                        role_hint="Dept HSE",
                        reports=[
                            {
                                "id": p.get("id"),
                                "scope": p.get("scope"),
                                "label": p.get("label"),
                            }
                            for p in newly_monthly
                        ],
                    )
                except Exception:
                    hse_delivery = None

            for item in newly_monthly:
                deliveries: list[dict] = []
                if hse_delivery:
                    deliveries.append(hse_delivery)
                # All-projects monthly packs are HSE-facing; skip per-project PM mail.
                scope_name = str(item.get("scope") or "")
                pm = (
                    None
                    if scope_name == "All projects"
                    else self._pm_notify_inbox(scope_name)
                )
                if pm:
                    try:
                        deliveries.append(
                            send_report_ready_notice(
                                to_email=pm["email"],
                                to_name=pm["name"],
                                kind="monthly",
                                role_hint="Project PM",
                                reports=[
                                    {
                                        "id": item.get("id"),
                                        "scope": item.get("scope"),
                                        "label": item.get("label"),
                                    }
                                ],
                            )
                        )
                    except Exception:
                        pass
                # Mark notified if at least HSE digest or this project's PM mail went out.
                if deliveries:
                    item["compile_notified_at"] = now_iso
                    item["compile_notify"] = {"at": now_iso, "deliveries": deliveries}

        return packets

    def _save_report_packets(self, packets: list[dict]) -> None:
        self._report_compile_cache = None
        self._report_compile_generation += 1
        with self._lock, self._sessions() as session:
            row = session.get(AppStateRow, "report_packets")
            if row:
                row.value = packets
            else:
                session.add(AppStateRow(key="report_packets", value=packets))
            session.commit()

    def get_report_packet(self, report_id: str) -> dict | None:
        for item in self._report_packets():
            if item.get("id") == report_id:
                return dict(item)
        return None

    def find_saved_report_packet(self, report_id: str) -> dict | None:
        """Authoritative scope lookup without compilation, writes or email."""
        with self._sessions() as session:
            row = session.get(AppStateRow, "report_packets")
            packets = row.value if row and isinstance(row.value, list) else []
            return next((dict(p) for p in packets if p.get("id") == report_id), None)

    def find_saved_hw_transfer(self, transfer_id: str) -> dict | None:
        """Read an existing transfer without invoking development fixtures."""
        with self._sessions() as session:
            row = session.get(AppStateRow, "hw_transfers")
            state = row.value if row and isinstance(row.value, dict) else {}
            return next((dict(r) for r in state.get("items", []) if r.get("id") == transfer_id), None)

    def resolve_monthly_distribution(self, scope: str) -> dict:
        """Return {name, email} for a project's monthly distribution (test override wins)."""
        settings = self.get_platform_settings()
        dist = settings.get("reportDistribution") or {}
        entry = dist.get(scope) if isinstance(dist, dict) else None
        if not isinstance(entry, dict):
            entry = {}
        name = str(entry.get("name") or f"[PM name], {scope} Project").strip()
        email = str(entry.get("email") or "").strip()
        test = str(settings.get("reportTestEmail") or "").strip()
        if test:
            email = test
        return {"name": name, "email": email, "test_override": bool(test)}

    def sign_report(self, report_id: str, *, actor: str, signature: str, role: str) -> dict:
        with self._lock:
            return self._sign_report_locked(
                report_id, actor=actor, signature=signature, role=role
            )

    def _sign_report_locked(
        self, report_id: str, *, actor: str, signature: str, role: str
    ) -> dict:
        packets = self._report_packets()
        sig = (signature or "").strip()
        if not sig:
            raise ValueError("A digital signature image is required to sign the report.")
        for item in packets:
            if item.get("id") == report_id:
                if item.get("status") in {"No source data", "Scheduled", "Compiling"}:
                    raise ValueError("This report has not been generated and cannot be signed yet.")
                kind = item.get("kind")
                if kind == "weekly":
                    needs_admin = self._weekly_requires_admin_review(item.get("scope"))
                    if role == "admin":
                        if not needs_admin:
                            raise ValueError(
                                "Admin review confirmation is only for the All projects weekly report."
                            )
                    elif role != "dept_hse":
                        raise ValueError(
                            "Only Dept HSE or Admin can sign weekly reports."
                        )
                    if str(item.get("status") or "") == "Compiling":
                        raise ValueError(
                            "This weekly report is still compiling and cannot be signed yet."
                        )
                    fully_signed = bool(item.get("signed")) and (
                        not needs_admin or bool(item.get("admin_signed"))
                    )
                    if str(item.get("status") or "") == "Signed" and fully_signed:
                        raise ValueError("This weekly report is already fully signed.")
                    stamp = {
                        "by": actor,
                        "signature": sig,
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                    if role == "dept_hse":
                        if item.get("signed"):
                            raise ValueError(
                                "This weekly report is already approved by Dept HSE."
                            )
                        item["signed"] = stamp
                    else:
                        # Admin may confirm before or after Dept HSE on All projects.
                        if item.get("admin_signed"):
                            raise ValueError(
                                "This weekly report is already confirmed by Admin."
                            )
                        item["admin_signed"] = stamp
                    item["status"] = self._weekly_signature_status(
                        hse_signed=bool(item.get("signed")),
                        admin_signed=bool(item.get("admin_signed")),
                        scope=item.get("scope"),
                    )
                    self._save_report_packets(packets)
                    return item
                if kind == "monthly":
                    needs_pm = self._monthly_needs_pm_approval(item.get("scope"))
                    if role not in {"dept_hse", "admin", "receiver", "project_pm"}:
                        raise ValueError(
                            "Only Dept HSE, Admin, or Project PM can sign monthly reports."
                        )
                    if role in {"receiver", "project_pm"} and not needs_pm:
                        raise ValueError(
                            "Project PM approval applies to project monthly reports only."
                        )
                    if str(item.get("status") or "") == "Compiling":
                        raise ValueError(
                            "This monthly report is still compiling and cannot be signed yet."
                        )
                    fully_signed = bool(item.get("signed")) and bool(
                        item.get("admin_signed")
                    ) and (not needs_pm or bool(item.get("pm_signed")))
                    if str(item.get("status") or "") == "Signed" and fully_signed:
                        raise ValueError("This monthly report is already fully signed.")
                    stamp = {
                        "by": actor,
                        "signature": sig,
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                    if role == "dept_hse":
                        if item.get("signed"):
                            raise ValueError(
                                "This monthly report is already reviewed by Dept HSE."
                            )
                        item["signed"] = stamp
                    elif role == "admin":
                        if item.get("admin_signed"):
                            raise ValueError(
                                "This monthly report is already reviewed by Admin."
                            )
                        item["admin_signed"] = stamp
                    else:
                        if not item.get("signed") or not item.get("admin_signed"):
                            raise ValueError(
                                "Dept HSE and Admin must review this monthly report before PM approval."
                            )
                        if item.get("pm_signed"):
                            raise ValueError(
                                "This monthly report is already approved by Project PM."
                            )
                        item["pm_signed"] = stamp
                    item["status"] = self._monthly_signature_status(
                        hse_signed=bool(item.get("signed")),
                        admin_signed=bool(item.get("admin_signed")),
                        pm_signed=bool(item.get("pm_signed")),
                        scope=item.get("scope"),
                    )
                    item["issued"] = None
                    self._save_report_packets(packets)
                    return item
                raise ValueError("This report type cannot be signed.")
        raise KeyError(report_id)

    def _build_monthly_excel_csv(self, item: dict) -> bytes:
        scope = str(item.get("scope") or "")
        a = str(item.get("a") or "")
        b = str(item.get("b") or "")
        rows = [
            row
            for row in self.list_cases()
            if (
                not scope
                or scope == "All projects"
                or row.get("project") == scope
            )
            and a
            and b
            and a <= str(row.get("date") or "") <= b
        ]
        rows.sort(
            key=lambda r: f"{r.get('date') or ''}{r.get('created_at') or ''}",
            reverse=True,
        )
        lines = ['"Case ID","Date","Type","Scope","Risk","Status"']

        def esc(value: object) -> str:
            text = str(value or "")
            if any(ch in text for ch in '",\n'):
                return '"' + text.replace('"', '""') + '"'
            return text

        for row in rows:
            created = str(row.get("created_at") or "")
            time_part = created[11:16] if "T" in created else ""
            day = str(row.get("date") or "")
            date_cell = f"{day} {time_part}".strip() if time_part else day
            risk = row.get("risk_level") or "—"
            if row.get("record_type") == "sos":
                risk = "NA"
            lines.append(
                ",".join(
                    [
                        esc(row.get("case_id")),
                        esc(date_cell),
                        esc(row.get("record_type")),
                        esc(row.get("project") or scope),
                        esc(risk),
                        esc(row.get("status")),
                    ]
                )
            )
        return ("\n".join(lines) + "\n").encode("utf-8")

    def _build_monthly_pdf_report(self, item: dict) -> bytes:
        """Build a PDF that mirrors the on-screen monthly report (fast, server-side)."""
        from app.services.monthly_report_pdf import build_monthly_report_pdf

        scope = str(item.get("scope") or "")
        a = str(item.get("a") or "")
        b = str(item.get("b") or "")
        rows = [
            row
            for row in self.list_cases()
            if (
                not scope
                or scope == "All projects"
                or row.get("project") == scope
            )
            and a
            and b
            and a <= str(row.get("date") or "") <= b
        ]
        rows.sort(
            key=lambda r: f"{r.get('date') or ''}{r.get('created_at') or ''}",
            reverse=True,
        )
        dist = self.resolve_monthly_distribution(scope)
        return build_monthly_report_pdf(
            item=item,
            rows=rows,
            distribution_name=str(dist.get("name") or ""),
        )

    def issue_report(
        self,
        report_id: str,
        *,
        actor: str,
        recipient: str | None = None,
        excel_bytes: bytes | None = None,
        excel_filename: str | None = None,
        pdf_bytes: bytes | None = None,
        pdf_filename: str | None = None,
    ) -> dict:
        del report_id, actor, recipient, excel_bytes, excel_filename, pdf_bytes, pdf_filename
        raise ValueError(
            "Issuing monthly reports is disabled. Reports are complete once Dept HSE and Admin have reviewed"
            " and Project PM has approved (project monthlies)."
        )

    def _closeout_deadline_pending(self, row: dict) -> bool:
        """True while the close-out / confirm-driver / SOS close deadline still applies."""
        status = row.get("status")
        if status == "closed":
            return False
        record_type = row.get("record_type")
        fields = row.get("fields") or {}
        if record_type == "ai_camera":
            if status != "open":
                return False
            if fields.get("close_out_action") or fields.get("close_out_picture"):
                return False
            return True
        if record_type in {"dashcam", "speed"}:
            if status != "open":
                return False
            if fields.get("itqan_upload_proof") or fields.get("close_out_action"):
                return False
            return True
        if record_type == "sos":
            return status == "open"
        return status == "open"

    def _reject_notifications(self, user: dict | None) -> list[dict]:
        """Notify only the operator who submitted close-out when Admin returns a case."""
        if not user or user.get("role") != "operator":
            return []
        aliases = self._reporter_aliases(user)
        if not aliases:
            return []
        type_labels = {
            "ai_camera": "AI Camera Observation",
            "dashcam": "Dashcam Observation",
            "speed": "Speed Violation",
            "sos": "SOS Alert",
        }
        now = datetime.now(timezone.utc)
        items: list[dict] = []
        for row in self.filter_cases_for_user(self.list_cases(), user):
            if row.get("status") != "open":
                continue
            if row.get("record_type") not in {"ai_camera", "dashcam", "speed"}:
                continue
            fields = row.get("fields") or {}
            if not isinstance(fields, dict):
                continue
            reason = str(fields.get("reject_reason") or "").strip()
            if not reason:
                continue
            closer = str(fields.get("close_out_submitted_by") or "").strip()
            if not self._reporter_matches(closer, aliases):
                continue
            rejected_by = str(fields.get("rejected_by") or "Admin").strip() or "Admin"
            rejected_raw = fields.get("rejected_at") or row.get("created_at")
            try:
                if isinstance(rejected_raw, datetime):
                    rejected_at = rejected_raw
                else:
                    rejected_at = datetime.fromisoformat(
                        str(rejected_raw).replace("Z", "+00:00")
                    )
                if rejected_at.tzinfo is None:
                    rejected_at = rejected_at.replace(tzinfo=timezone.utc)
                age_h = max(0.0, (now - rejected_at).total_seconds() / 3600.0)
            except (TypeError, ValueError):
                age_h = 0.0
            place = (
                fields.get("location")
                or row.get("project")
                or row.get("department")
                or "—"
            )
            items.append(
                {
                    "id": row["id"],
                    "case_id": row["case_id"],
                    "record_type": row["record_type"],
                    "record_label": type_labels.get(
                        row["record_type"], row["record_type"]
                    ),
                    "project": row.get("project"),
                    "department": row.get("department"),
                    "location": fields.get("location"),
                    "risk_level": row.get("risk_level"),
                    "risk_key": str(row.get("risk_level") or "Medium")
                    .replace(" Risk", "")
                    .strip()
                    or "Medium",
                    "status": row["status"],
                    "status_label": "Open",
                    "state": "reject",
                    "state_label": "Returned",
                    "detail": f"{place} · Returned by {rejected_by}: {reason}",
                    "age_hours": round(age_h, 1),
                    "over_hours": 0.0,
                    "left_hours": 0.0,
                    "deadline_hours": 0.0,
                    "reported_by": closer,
                }
            )
        return items

    def overdue_notifications(self, user: dict | None = None) -> dict:
        """Close-out deadline reminders (due soon), overdue, and 2× escalations."""
        settings = self.get_platform_settings()
        sla = settings.get("sla") or {}
        due_soon = float(sla.get("dueSoon") or 0.75)
        escalate = float(sla.get("escalate") or 2)
        type_labels = {
            "ai_camera": "AI Camera Observation",
            "dashcam": "Dashcam Observation",
            "speed": "Speed Violation",
            "sos": "SOS Alert",
        }
        status_labels = {
            "open": "Open",
            "under_process": "Under Review",
            "closed": "Closed",
        }
        now = datetime.now(timezone.utc)
        items: list[dict] = []
        for row in self.filter_cases_for_user(self.list_cases(), user):
            # Close-out deadline alerts only while close-out / confirm / SOS close
            # is still pending. Submitting close-out clears the notification.
            if not self._closeout_deadline_pending(row):
                continue
            risk = row.get("risk_level") or "Medium Risk"
            risk_key = str(risk).replace(" Risk", "").strip() or "Medium"
            if row.get("record_type") == "sos":
                hours = 2.0
            else:
                hours = float(
                    (sla.get(risk_key) or sla.get("Medium") or {}).get("hours") or 72
                )
            created = row.get("created_at")
            if isinstance(created, datetime):
                created_at = created
            else:
                try:
                    created_at = datetime.fromisoformat(
                        str(created).replace("Z", "+00:00")
                    )
                except ValueError:
                    continue
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            age_h = (now - created_at).total_seconds() / 3600.0
            state = "ok"
            if age_h > hours * escalate:
                state = "esc"
            elif age_h > hours:
                state = "over"
            elif age_h > hours * due_soon:
                state = "soon"
            if state == "ok":
                continue
            fields = row.get("fields") or {}
            over_h = max(0.0, age_h - hours)
            left_h = max(0.0, hours - age_h)
            place = fields.get("location") or row.get("project") or row.get("department") or "—"
            if state == "esc":
                detail = f"{place} · {risk} · {status_labels.get(row['status'], row['status'])} · escalated to Dept HSE"
                state_label = "escalated"
            elif state == "over":
                detail = f"{place} · {risk} · {status_labels.get(row['status'], row['status'])} · overdue close-out"
                state_label = "overdue"
            else:
                detail = f"{place} · {risk} · {status_labels.get(row['status'], row['status'])} · reminder before deadline"
                state_label = "due soon"
            items.append(
                {
                    "id": row["id"],
                    "case_id": row["case_id"],
                    "record_type": row["record_type"],
                    "record_label": type_labels.get(
                        row["record_type"], row["record_type"]
                    ),
                    "project": row.get("project"),
                    "department": row.get("department"),
                    "location": fields.get("location"),
                    "risk_level": risk,
                    "risk_key": risk_key,
                    "status": row["status"],
                    "status_label": status_labels.get(row["status"], row["status"]),
                    "state": state,
                    "state_label": state_label,
                    "detail": detail,
                    "age_hours": round(age_h, 1),
                    "over_hours": round(over_h, 1),
                    "left_hours": round(left_h, 1),
                    "deadline_hours": hours,
                    "reported_by": self._case_reported_by(row),
                }
            )

        system_counts = {
            "esc": sum(1 for item in items if item["state"] == "esc"),
            "over": sum(1 for item in items if item["state"] == "over"),
            "soon": sum(1 for item in items if item["state"] == "soon"),
            "all": len(items),
        }

        role = (user or {}).get("role") or ""
        notify_op = self._setting_bool(settings, "notifyOperator", True)
        notify_admin = self._setting_bool(settings, "notifyAdmin", True)
        notify_hse = self._setting_bool(settings, "notifyHSE", True)
        # Admin: overdue + escalated + weekly reports awaiting Admin co-sign
        # Dept HSE: escalated + compiled weekly/monthly report notices
        # Operator: due soon / overdue / escalated for records THEY registered only
        # Project PM (receiver): monthly reports awaiting signature only
        if role == "dept_hse":
            items = (
                [item for item in items if item["state"] == "esc"]
                if notify_hse
                else []
            )
            if notify_hse:
                items.extend(self._hse_report_ready_notifications(user))
        elif role == "admin":
            items = (
                [item for item in items if item["state"] in {"over", "esc"}]
                if notify_admin
                else []
            )
            if notify_admin:
                items.extend(self._admin_report_ready_notifications(user))
        elif role == "operator":
            if not notify_op:
                items = []
            else:
                aliases = self._reporter_aliases(user)
                items = [
                    item
                    for item in items
                    if item["state"] in {"soon", "over", "esc"}
                    and self._reporter_matches(str(item.get("reported_by") or ""), aliases)
                ]
                # Admin returned close-out → only the operator who submitted it.
                items.extend(self._reject_notifications(user))
        elif role in {"receiver", "project_pm"}:
            items = self._pm_report_ready_notifications(user)

        items.sort(key=lambda item: item["age_hours"], reverse=True)
        return {
            "items": items,
            "counts": {
                "esc": sum(1 for item in items if item["state"] == "esc"),
                "over": sum(1 for item in items if item["state"] == "over"),
                "soon": sum(1 for item in items if item["state"] == "soon"),
                "report": sum(1 for item in items if item["state"] == "report"),
                "reject": sum(1 for item in items if item["state"] == "reject"),
                "all": len(items),
            },
            "system_counts": system_counts,
            "notify": {
                "operator": notify_op,
                "admin": notify_admin,
                "hse": notify_hse,
            },
            "deadlines": {
                "High": (sla.get("High") or {}).get("hours", 24),
                "Medium": (sla.get("Medium") or {}).get("hours", 72),
                "Low": (sla.get("Low") or {}).get("hours", 168),
                "SOS": 2,
                "dueSoon": due_soon,
                "escalate": escalate,
            },
        }

    def get_hw_transfers(self, user: dict | None = None) -> dict:
        with self._sessions() as session:
            row = session.get(AppStateRow, "hw_transfers")
            if row and isinstance(row.value, dict):
                state = row.value
                if project_scope(user) is None:
                    return state
                return {
                    "items": [r for r in state.get("items", []) if can_view_transfer(user, r)],
                    "register": [r for r in state.get("register", []) if can_view_transfer(user, r)],
                }
        empty = {"items": [], "register": []}
        # A read of empty production transfers must not create fixture state.
        if project_scope(user) is not None or not get_settings().demo_fixtures_enabled:
            return empty
        sample = {
            "items": [
                {
                    "id": "TRF-0007",
                    "kind": "delivery",
                    "from": "Warehouse",
                    "to": "Jafurah",
                    "type": "Smart Helmet",
                    "qty": 5,
                    "status": "transit",
                }
            ],
            "register": [],
        }
        with self._lock, self._sessions() as session:
            if session.get(AppStateRow, "hw_transfers") is None:
                session.add(AppStateRow(key="hw_transfers", value=sample))
                session.commit()
        return sample

    def create_hw_transfer(self, payload: dict, *, actor: str) -> dict:
        """Save a real transfer before the UI includes it in counters."""
        qty = payload.get("qty")
        serials = payload.get("serials")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ValueError("Quantity must be a positive integer.")
        if not isinstance(serials, list) or any(not isinstance(s, str) or not s.strip() for s in serials):
            raise ValueError("Serial numbers are required.")
        serials = [s.strip() for s in serials]
        if len(serials) != qty or len({s.lower() for s in serials}) != qty:
            raise ValueError("Provide one unique serial number per device.")
        projects = {r["label"] for r in self.catalog.get("hw_site")}
        source = str(payload.get("from") or "").strip()
        target = str(payload.get("to") or "").strip()
        device = str(payload.get("type") or "").strip()
        kind = str(payload.get("kind") or "")
        if target not in projects or source not in projects | {"Warehouse"} or source == target:
            raise ValueError("Choose valid, different transfer locations.")
        if device not in {r["label"] for r in self.catalog.get("scc_device_type")}:
            raise ValueError("Choose a valid device category.")
        if kind not in {"delivery", "shift"}:
            raise ValueError("Choose delivery or shift.")
        if device == "AI Camera" and target not in self._ai_camera_sites():
            raise ValueError("AI cameras can only be sent to supported camera sites.")
        item = {
            "id": f"TRF-{uuid4().hex[:12].upper()}",
            "atIso": datetime.now(timezone.utc).isoformat(),
            "kind": kind, "from": source, "to": target,
            "type": device, "qty": qty, "serials": serials,
            "reason": str(payload.get("reason") or "").strip(),
            "sender": actor, "receiver": str(payload.get("receiver") or "").strip(),
            "status": "transit",
        }
        with self._lock:
            state = dict(self.get_hw_transfers())
            state["items"] = [item, *list(state.get("items") or [])]
            with self._sessions() as session:
                row = session.get(AppStateRow, "hw_transfers")
                if row:
                    row.value = state
                else:
                    session.add(AppStateRow(key="hw_transfers", value=state))
                session.commit()
        return {"item": item, "items": state["items"]}

    def receive_hw_transfer(self, transfer_id: str, *, actor: str) -> dict:
        state = self.get_hw_transfers()
        items = list(state.get("items") or [])
        for item in items:
            if item.get("id") == transfer_id:
                if item.get("status") == "received":
                    return item
                item["status"] = "received"
                item["received_by"] = actor
                item["received_at"] = datetime.now(timezone.utc).isoformat()
                with self._lock, self._sessions() as session:
                    row = session.get(AppStateRow, "hw_transfers")
                    if row:
                        value = dict(row.value or {})
                        value["items"] = items
                        row.value = value
                    session.commit()
                return item
        raise KeyError(transfer_id)

    def _user_badge_map(self) -> dict[str, str | None]:
        from app.schemas.auth import format_user_label

        with self._sessions() as session:
            mapping: dict[str, str | None] = {}
            for row in session.query(UserRow).all():
                label = format_user_label(row.display_name, row.badge_number)
                mapping[label] = row.badge_number
                mapping[row.display_name] = row.badge_number
            return mapping

    def _admin_display_names(self) -> set[str]:
        """Display names that should be hidden from Operator Performance.

        If the same display name exists as both admin and operator, keep it —
        this page attributes work by name, and operator activity must remain visible.
        """
        from app.schemas.auth import format_user_label

        with self._sessions() as session:
            admins = {
                format_user_label(row.display_name, row.badge_number)
                for row in session.query(UserRow).filter(UserRow.role == "admin").all()
            }
            admins |= {
                row.display_name
                for row in session.query(UserRow).filter(UserRow.role == "admin").all()
            }
            operators = {
                format_user_label(row.display_name, row.badge_number)
                for row in session.query(UserRow)
                .filter(UserRow.role == "operator")
                .all()
            }
            operators |= {
                row.display_name
                for row in session.query(UserRow)
                .filter(UserRow.role == "operator")
                .all()
            }
            return admins - operators

    def _operator_badge_map(self) -> dict[str, str | None]:
        """Canonical operator label -> badge (for API consumers)."""
        return dict(self._operator_identity_maps()[1])

    def _operator_identity_maps(
        self,
    ) -> tuple[dict[str, str], dict[str, str | None]]:
        """alias/plain/label -> canonical `badge - Name`, and canonical -> badge."""
        from app.schemas.auth import format_user_label

        alias_to_canonical: dict[str, str] = {}
        badge_by_canonical: dict[str, str | None] = {}
        with self._sessions() as session:
            for row in session.query(UserRow).filter(UserRow.role == "operator").all():
                label = format_user_label(row.display_name, row.badge_number)
                badge_by_canonical[label] = row.badge_number
                alias_to_canonical[label] = label
                if row.display_name:
                    alias_to_canonical[row.display_name] = label
        return alias_to_canonical, badge_by_canonical

    def _performance_activity_events(self, rows: list[dict]) -> list[dict]:
        events: list[dict] = []
        type_label = {
            "ai_camera": "AI Camera",
            "dashcam": "DashCam",
            "speed": "Speed",
            "sos": "SOS",
        }
        for row in rows:
            fields = row["fields"] or {}
            place = row["project"] or row["department"] or "—"
            kind = type_label.get(row["record_type"], row["record_type"])
            created = (
                row["created_at"].isoformat()
                if hasattr(row["created_at"], "isoformat")
                else str(row["created_at"])
            )
            events.append(
                {
                    "at": created,
                    "operator": fields.get("reported_by") or "Unknown",
                    "action": "Registered",
                    "case_id": row["case_id"],
                    "details": f"Registered {kind} · {place}",
                    "record_type": row["record_type"],
                    "project": row.get("project"),
                }
            )
            if fields.get("uploaded_by") or fields.get("itqan_upload_proof"):
                events.append(
                    {
                        "at": fields.get("confirmed_at") or created,
                        "operator": fields.get("uploaded_by")
                        or fields.get("close_out_submitted_by")
                        or fields.get("reported_by")
                        or "Unknown",
                        "action": "Uploaded to ITQAN",
                        "case_id": row["case_id"],
                        "details": f"Confirm Driver & Submit · {place}",
                        "record_type": row["record_type"],
                        "project": row.get("project"),
                    }
                )
            if row["record_type"] == "ai_camera" and fields.get("close_out_action"):
                events.append(
                    {
                        "at": fields.get("approved_at") or created,
                        "operator": fields.get("close_out_submitted_by")
                        or fields.get("reported_by")
                        or "Unknown",
                        "action": "Close-out",
                        "case_id": row["case_id"],
                        "details": f"AI Camera close-out · {place}",
                        "record_type": row["record_type"],
                        "project": row.get("project"),
                    }
                )
            if row["record_type"] == "sos" and row["status"] == "closed":
                events.append(
                    {
                        "at": fields.get("closure_closed_at") or created,
                        "operator": fields.get("closed_by")
                        or fields.get("reported_by")
                        or "Unknown",
                        "action": "Closed",
                        "case_id": row["case_id"],
                        "details": f"SOS closed · {place}",
                        "record_type": row["record_type"],
                        "project": row.get("project"),
                    }
                )
            if fields.get("reject_reason"):
                events.append(
                    {
                        "at": created,
                        "operator": fields.get("rejected_by") or "Admin",
                        "action": "Edited",
                        "case_id": row["case_id"],
                        "details": f"Rejected close-out · {place}",
                        "record_type": row["record_type"],
                        "project": row.get("project"),
                    }
                )
        events.sort(key=lambda item: str(item["at"]), reverse=True)
        return events

    def operator_performance(
        self,
        period: str = "this_week",
        start_date: date | None = None,
        end_date: date | None = None,
        operator: str | None = None,
        record_type: str | None = None,
        project: str | None = None,
        action: str | None = None,
    ) -> dict:
        start, end = self.period_bounds(period, start_date, end_date)
        all_rows = self.list_cases()
        rows = [row for row in all_rows if self.in_period(row, start, end)]
        if record_type:
            rows = [row for row in rows if row["record_type"] == record_type]
        if project:
            rows = [row for row in rows if row.get("project") == project]

        admin_names = self._admin_display_names()
        alias_to_canonical, badge_by_canonical = self._operator_identity_maps()
        operators: dict[str, dict] = {}

        def resolve_operator(name: str | None) -> str | None:
            raw = (name or "").strip()
            if not raw:
                return None
            return alias_to_canonical.get(raw)

        def is_activity_actor(name: str | None) -> bool:
            # Activity log keeps historical names, including deleted operators.
            raw = (name or "").strip()
            if not raw:
                return False
            canonical = alias_to_canonical.get(raw, raw)
            return canonical not in admin_names and raw not in admin_names

        def bucket_for(name: str) -> dict | None:
            canonical = resolve_operator(name)
            if not canonical:
                return None
            return operators.setdefault(
                canonical,
                {
                    "operator": canonical,
                    "badge_number": badge_by_canonical.get(canonical),
                    "ai_camera": 0,
                    "dashcam": 0,
                    "speed": 0,
                    "sos": 0,
                    "uploaded": 0,
                    "close_outs": 0,
                    "registered": 0,
                    "last_activity": None,
                },
            )

        for row in rows:
            fields = row["fields"] or {}
            reporter = fields.get("reported_by") or "Unknown"
            created = (
                row["created_at"].isoformat()
                if hasattr(row["created_at"], "isoformat")
                else str(row["created_at"])
            )
            bucket = bucket_for(reporter)
            if bucket is not None:
                bucket[row["record_type"]] = bucket.get(row["record_type"], 0) + 1
                bucket["registered"] += 1
                bucket["last_activity"] = max(
                    filter(None, [bucket["last_activity"], created])
                )

            if fields.get("uploaded_by") or fields.get("itqan_upload_proof"):
                uploader = fields.get("uploaded_by") or reporter
                up_bucket = bucket_for(uploader)
                if up_bucket is not None:
                    up_bucket["uploaded"] += 1
                    stamp = fields.get("confirmed_at") or created
                    up_bucket["last_activity"] = max(
                        filter(None, [up_bucket["last_activity"], stamp])
                    )

            if row["record_type"] == "ai_camera" and fields.get("close_out_action"):
                closer = fields.get("close_out_submitted_by") or reporter
                close_bucket = bucket_for(closer)
                if close_bucket is not None:
                    close_bucket["close_outs"] += 1
                    close_bucket["last_activity"] = max(
                        filter(None, [close_bucket["last_activity"], created])
                    )
            if row["record_type"] == "sos" and row["status"] == "closed":
                closer = fields.get("closed_by") or reporter
                close_bucket = bucket_for(closer)
                if close_bucket is not None:
                    close_bucket["close_outs"] += 1
                    stamp = fields.get("closure_closed_at") or created
                    close_bucket["last_activity"] = max(
                        filter(None, [close_bucket["last_activity"], stamp])
                    )

        operator_canonical = resolve_operator(operator) if operator else None
        if operator:
            operators = {
                name: bucket
                for name, bucket in operators.items()
                if name == operator_canonical or name == operator
            }

        table = []
        for bucket in operators.values():
            total = (
                bucket["registered"]
                + bucket["uploaded"]
                + bucket["close_outs"]
            )
            table.append({**bucket, "total_actions": total})
        table.sort(key=lambda item: item["total_actions"], reverse=True)

        events = []
        for item in self._performance_activity_events(rows):
            raw_op = item.get("operator")
            if not is_activity_actor(raw_op):
                continue
            canonical = resolve_operator(raw_op) or raw_op
            events.append({**item, "operator": canonical})
        if operator:
            events = [
                item
                for item in events
                if item["operator"] == operator_canonical
                or item["operator"] == operator
            ]
        if action:
            events = [item for item in events if item["action"] == action]
        if project:
            events = [item for item in events if item.get("project") == project]
        if record_type:
            events = [item for item in events if item.get("record_type") == record_type]

        def actor_matches(name: str | None, target: str | None) -> bool:
            canonical = resolve_operator(name)
            if not canonical:
                return False
            if not target:
                return True
            target_canonical = resolve_operator(target) or target
            return canonical == target_canonical

        def count_metrics(
            source: list[dict], operator_name: str | None = None
        ) -> dict[str, int]:
            registered = 0
            observations = 0
            ai = 0
            dash = 0
            speed = 0
            uploaded = 0
            close_outs = 0
            for row in source:
                fields = row["fields"] or {}
                reporter = fields.get("reported_by")
                if actor_matches(reporter, operator_name):
                    registered += 1
                    if row["record_type"] == "ai_camera":
                        ai += 1
                        observations += 1
                    elif row["record_type"] == "dashcam":
                        dash += 1
                        observations += 1
                    elif row["record_type"] == "speed":
                        speed += 1
                uploader = fields.get("uploaded_by") or (
                    reporter if fields.get("itqan_upload_proof") else None
                )
                if uploader and (
                    fields.get("uploaded_by") or fields.get("itqan_upload_proof")
                ):
                    if actor_matches(uploader, operator_name):
                        uploaded += 1
                if row["record_type"] == "ai_camera" and fields.get("close_out_action"):
                    closer = fields.get("close_out_submitted_by") or reporter
                    if actor_matches(closer, operator_name):
                        close_outs += 1
                if row["record_type"] == "sos" and row["status"] == "closed":
                    closer = fields.get("closed_by") or reporter
                    if actor_matches(closer, operator_name):
                        close_outs += 1
            return {
                "registered": registered,
                "observations": observations,
                "ai_camera": ai,
                "dashcam": dash,
                "speed": speed,
                "uploaded": uploaded,
                "close_outs": close_outs,
            }

        series = []
        today = datetime.now(AST).date()
        for i in range(7, -1, -1):
            day = today - timedelta(days=i * 7)
            year, week = week_from_date(day)
            week_rows = [
                row
                for row in all_rows
                if row.get("week_year") == year and row.get("week_number") == week
            ]
            if record_type:
                week_rows = [
                    row for row in week_rows if row["record_type"] == record_type
                ]
            if project:
                week_rows = [row for row in week_rows if row.get("project") == project]
            metrics = count_metrics(week_rows, operator)
            series.append(
                {
                    "week": week,
                    "week_year": year,
                    "registered": metrics["registered"],
                    "uploaded": metrics["uploaded"],
                    "close_outs": metrics["close_outs"],
                }
            )

        # Previous comparable window for deltas.
        span_days = max((end - start).days + 1, 1)
        prev_end = start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=span_days - 1)
        prev_rows = [
            row for row in all_rows if self.in_period(row, prev_start, prev_end)
        ]
        if record_type:
            prev_rows = [row for row in prev_rows if row["record_type"] == record_type]
        if project:
            prev_rows = [row for row in prev_rows if row.get("project") == project]

        def pct(current: int, previous: int) -> int:
            if not previous:
                return 100 if current else 0
            return round(((current - previous) / previous) * 100)

        current = count_metrics(rows, operator)
        previous = count_metrics(prev_rows, operator)
        kpis = {
            "registered": {
                "value": current["registered"],
                "delta": pct(current["registered"], previous["registered"]),
                "hint": "Observations, violations and SOS alerts",
            },
            "observations": {
                "value": current["observations"],
                "delta": pct(current["observations"], previous["observations"]),
                "hint": f"AI Camera {current['ai_camera']}, DashCam {current['dashcam']}",
            },
            "speed": {
                "value": current["speed"],
                "delta": pct(current["speed"], previous["speed"]),
                "hint": "Registered by Operators",
            },
            "uploaded": {
                "value": current["uploaded"],
                "delta": pct(current["uploaded"], previous["uploaded"]),
                "hint": "Confirm Driver & Submit completed",
            },
            "close_outs": {
                "value": current["close_outs"],
                "delta": pct(current["close_outs"], previous["close_outs"]),
                "hint": "AI Camera close-out and SOS closed",
            },
        }

        # Filter dropdown: known operators (identity map) ∪ anyone in this period.
        current_operators = set(badge_by_canonical.keys()) | set(operators.keys())
        operator_names = sorted(name for name in current_operators if name)
        projects = sorted(
            {row["project"] for row in all_rows if row.get("project")}
        )

        return {
            "prototype": True,
            "period": period,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "compare_start": prev_start.isoformat(),
            "compare_end": prev_end.isoformat(),
            "kpis": kpis,
            "series_8_weeks": series,
            "operators": table,
            "activity": [
                {
                    "at": item["at"],
                    "operator": item["operator"],
                    "action": item["action"],
                    "case_id": item["case_id"],
                    "details": item["details"],
                }
                for item in events[:40]
            ],
            "filters": {
                "operators": [name for name in operator_names if name],
                "projects": projects,
                "actions": [
                    "Registered",
                    "Uploaded to ITQAN",
                    "Close-out",
                    "Closed",
                    "Edited",
                ],
                "record_types": [
                    {"id": "ai_camera", "label": "AI Camera"},
                    {"id": "dashcam", "label": "DashCam"},
                    {"id": "speed", "label": "Speed"},
                    {"id": "sos", "label": "SOS"},
                ],
            },
        }


    def rename_list_item(
        self,
        list_type: str,
        item_id: str,
        label: str,
        *,
        is_active: bool | None = None,
    ) -> dict:
        current = self.catalog.get_item(list_type, item_id)
        if not current:
            raise KeyError(item_id)
        updated = self.catalog.update(
            list_type, item_id, label, is_active=is_active
        )
        if current["label"] != updated["label"]:
            self._retarget_list_label(list_type, current["label"], updated["label"])
        return updated

    def add_list_item(self, list_type: str, label: str) -> dict:
        item = self.catalog.add(list_type, label)
        self._forget_list_tombstone(list_type, item["label"])
        return item

    def delete_list_item(self, list_type: str, item_id: str) -> dict:
        deleted = self.catalog.delete(list_type, item_id)
        self._remember_list_tombstone(list_type, deleted.get("label") or "")
        return deleted

    def _rename_map_key(self, mapping: dict, old: str, new: str) -> dict:
        if old not in mapping or old == new:
            return mapping
        renamed = dict(mapping)
        renamed[new] = renamed.pop(old)
        return renamed

    def _retarget_list_label(self, list_type: str, old: str, new: str) -> None:
        with self._lock, self._sessions() as session:
            if list_type == "project":
                session.query(CaseRow).filter(CaseRow.project == old).update(
                    {CaseRow.project: new}
                )
                session.query(ContactRow).filter(ContactRow.project == old).update(
                    {ContactRow.project: new}
                )
            if list_type == "department":
                session.query(CaseRow).filter(CaseRow.department == old).update(
                    {CaseRow.department: new}
                )
            if list_type == "risk_level":
                session.query(CaseRow).filter(CaseRow.risk_level == old).update(
                    {CaseRow.risk_level: new}
                )
            field_keys = LIST_FIELD_KEYS.get(list_type, [])
            if field_keys:
                for row in session.query(CaseRow).all():
                    fields = dict(row.fields or {})
                    changed = False
                    for key in field_keys:
                        if fields.get(key) == old:
                            fields[key] = new
                            changed = True
                    if changed:
                        row.fields = fields
                        flag_modified(row, "fields")
            if list_type in {"project", "hw_site", "department", "scc_device_type"}:
                hw = session.get(AppStateRow, "hw")
                if hw:
                    value = dict(hw.value or {})
                    project = dict(value.get("project") or {})
                    dept = dict(value.get("department") or {})
                    if list_type in {"project", "hw_site"}:
                        project = self._rename_map_key(project, old, new)
                    if list_type == "department":
                        dept = self._rename_map_key(dept, old, new)
                    if list_type == "scc_device_type":
                        project = {
                            site: self._rename_map_key(dict(counts), old, new)
                            for site, counts in project.items()
                        }
                    value["project"] = project
                    value["department"] = dept
                    hw.value = value
                    flag_modified(hw, "value")
            if list_type == "project":
                weather = session.get(AppStateRow, "weather")
                if weather:
                    sheets = []
                    for sheet in weather.value or []:
                        item = dict(sheet)
                        if item.get("project") == old:
                            item["project"] = new
                        sheets.append(item)
                    weather.value = sheets
                    flag_modified(weather, "value")
            session.commit()

    def record_audit(
        self,
        *,
        actor_name: str,
        action: str,
        category: str,
        summary: str,
        actor_user_id: str | None = None,
        details: dict | None = None,
        case_id: str | None = None,
    ) -> dict:
        row = AuditEventRow(
            id=str(uuid4()),
            occurred_at=datetime.now(timezone.utc),
            actor_user_id=actor_user_id,
            actor_name=actor_name.strip() or "Admin",
            action=action,
            category=category,
            summary=summary.strip(),
            details=details or {},
            case_id=case_id,
        )
        with self._lock, self._sessions() as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return self._audit_out(row)

    def list_admin_audit(self, *, limit: int = 200) -> list[dict]:
        capped = max(1, min(int(limit or 200), 500))
        with self._sessions() as session:
            rows = (
                session.query(AuditEventRow)
                .order_by(AuditEventRow.occurred_at.desc())
                .limit(capped)
                .all()
            )
            return [self._audit_out(row) for row in rows]

    def _audit_out(self, row: AuditEventRow) -> dict:
        occurred = row.occurred_at
        if occurred is not None and occurred.tzinfo is None:
            occurred = occurred.replace(tzinfo=timezone.utc)
        return {
            "id": row.id,
            "occurred_at": occurred.isoformat() if occurred else None,
            "actor_user_id": row.actor_user_id,
            "actor_name": row.actor_name,
            "action": row.action,
            "category": row.category,
            "summary": row.summary,
            "details": row.details or {},
            "case_id": row.case_id,
        }


platform_store = PlatformStore(database_url=resolve_database_url())
