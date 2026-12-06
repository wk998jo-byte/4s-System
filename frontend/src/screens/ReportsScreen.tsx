import { useCallback, useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import {
  fetchReports,
  fetchWeatherHourly,
  fetchWeatherWeeklyLogs,
  fetchWeatherWeeklyPreview,
  openNotificationsPanel,
  resolveMediaUrl,
  signReport,
  uploadImage,
  type CaseSummary,
  type ReportPacket,
  type ReportsPayload,
  type WeatherHourlyTable,
  type WeatherWeeklyLogDto,
} from "../api/scc";
import { useAuth } from "../auth/AuthContext";
import { SecureMediaImg } from "../components/SecureMediaImg";
import { errorMessage } from "../lib/errors";
import { printReportRoot } from "../lib/reportPrint";
import { useProjectAccess } from "../lib/useProjectAccess";
import {
  buildMonthlyWeatherMaxes,
  msToKmh,
  weeklyLogWindToKmh,
  type DailyStationWeather,
  type MonthlyStationWeatherMax,
  type WeeklyWeatherLog,
} from "../lib/weatherReport";
import bqLogo from "../assets/bq-logo.png";

function formatDailyWeatherDateLabel(dateIso: string) {
  const day = new Date(`${dateIso}T00:00:00`);
  if (Number.isNaN(day.getTime())) return dateIso;
  const mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${day.getDate()} ${mon[day.getMonth()]} ${day.getFullYear()}`;
}

/** Map saved hourly log tables into the daily-report weather section (logged hours only). */
function dailyWeatherFromHourly(
  dateIso: string,
  tables: WeatherHourlyTable[],
): DailyStationWeather[] {
  const day = new Date(`${dateIso}T00:00:00`);
  const { week } = sundayWeekParts(day);
  const dateLabel = formatDailyWeatherDateLabel(dateIso);
  return tables
    .filter((table) => table.hours.some((row) => row.status === "ok"))
    .map((table) => ({
      project: table.project,
      location: table.location,
      dateIso: table.dateIso || dateIso,
      dateLabel,
      week,
      hours: table.hours.map((row) => ({
        hour: row.hour,
        timeLabel: row.timeLabel,
        status: row.status,
        wind: msToKmh(row.wind),
        temp: row.temp,
        rh: row.rh,
        co2: row.co2,
        pm25: row.pm25,
        pm10: row.pm10,
        heatIndex: row.heatIndex,
        category: row.category
          ? {
              level: row.category.level,
              name: row.category.name,
              prevention: row.category.prevention,
            }
          : undefined,
        remarks: row.remarks,
        loggedBy: row.loggedBy || undefined,
      })),
    }));
}

function asWeeklyLog(dto: WeatherWeeklyLogDto): WeeklyWeatherLog {
  return weeklyLogWindToKmh({
    id: dto.id,
    project: dto.project,
    week: dto.week,
    weekStartIso: dto.weekStartIso,
    weekEndIso: dto.weekEndIso,
    weekLabel: dto.weekLabel,
    location: dto.location,
    stationCount: dto.stationCount,
    hoursLogged: dto.hoursLogged,
    hoursExpected: dto.hoursExpected,
    maxTemp: dto.maxTemp,
    maxHumidity: dto.maxHumidity,
    maxHeatIndex: dto.maxHeatIndex,
    highestCategory: dto.highestCategory,
    submittedBy: dto.submittedBy,
    submittedAtLabel: dto.submittedAtLabel,
    remarks: dto.remarks,
    daysByStation: dto.daysByStation,
  });
}

type ReportTab = "daily" | "weekly" | "monthly";

type BuiltReport = {
  id: string;
  kind: ReportTab;
  periodLabel: string;
  periodIso: string;
  periodEndIso?: string;
  scope: string;
  records: number;
  open: number;
  underReview: number;
  closed: number;
  overdue: number;
  highRisk: number;
  generatedLabel: string;
  status: string;
  statusTone: "compiling" | "generated" | "awaiting" | "ready" | "issued" | "signed";
  compiling: boolean;
  cases: CaseSummary[];
  packet?: ReportPacket;
};

const MONTHS = [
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
];
const MONTH_FULL = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

const TYPE_FULL: Record<string, string> = {
  ai_camera: "AI Camera Observation",
  dashcam: "Dashcam Observation",
  speed: "Speed Violation",
  sos: "SOS Alert",
  itqan: "ITQAN Violation",
};

const TYPE_ROWS = [
  { key: "ai_camera", label: "AI Camera Observations" },
  { key: "sos", label: "SOS Alerts (Wearables)" },
  { key: "row", label: "ROW (Zone) Violations" },
  { key: "speed_light", label: "Light Vehicle Speed Violations" },
  { key: "speed_heavy", label: "Heavy Vehicle Speed Violations" },
  { key: "dashcam", label: "Dashcam Violations" },
  { key: "itqan", label: "ITQAN Violations" },
] as const;

const SLA_HOURS: Record<string, number> = { High: 24, Medium: 72, Low: 168 };

function caseField(row: CaseSummary, key: string) {
  const v = row.fields?.[key];
  return v == null ? "" : String(v);
}

function isRowViolation(row: CaseSummary) {
  return row.record_type === "speed" && /row/i.test(caseField(row, "speed_violation_type"));
}

function isHeavySpeed(row: CaseSummary) {
  return (
    row.record_type === "speed" &&
    !isRowViolation(row) &&
    /heavy/i.test(caseField(row, "vehicle_type"))
  );
}

function isLightSpeed(row: CaseSummary) {
  return (
    row.record_type === "speed" &&
    !isRowViolation(row) &&
    !/heavy/i.test(caseField(row, "vehicle_type"))
  );
}

function matchesTypeRow(row: CaseSummary, key: (typeof TYPE_ROWS)[number]["key"]) {
  switch (key) {
    case "ai_camera":
      return row.record_type === "ai_camera";
    case "sos":
      return row.record_type === "sos";
    case "row":
      return isRowViolation(row);
    case "speed_light":
      return isLightSpeed(row);
    case "speed_heavy":
      return isHeavySpeed(row);
    case "dashcam":
      return row.record_type === "dashcam";
    case "itqan":
      return row.record_type === "itqan";
  }
}

function formatGeneratedAt(now = new Date()) {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Riyadh",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).formatToParts(now);
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "00";
  return `Generated (GMT+3) ${get("year")}-${get("month")}-${get("day")} ${get("hour")}:${get("minute")}:${get("second")}`;
}

function formatDay(iso: string) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  if (!m) return iso;
  return `${Number(m[3])} ${MONTHS[Number(m[2]) - 1]} ${m[1]}`;
}

function riskKey(row: CaseSummary) {
  return (row.risk_level || "").replace(/\s*Risk$/i, "").trim() || "Low";
}

function isOverdue(row: CaseSummary, now = Date.now()) {
  if (row.status === "closed") return false;
  const limit = SLA_HOURS[riskKey(row)] ?? 72;
  const created = new Date(row.created_at).getTime();
  if (!Number.isFinite(created)) return false;
  return (now - created) / 3600000 > limit;
}

function isHighRisk(row: CaseSummary) {
  return /high/i.test(row.risk_level || "");
}

function scopeOf(row: CaseSummary) {
  if (row.project) return row.project;
  if (row.department) return `Dept: ${row.department}`;
  return "—";
}

function statusLabel(status: string) {
  if (status === "under_process") return "Under Review";
  if (status === "open") return "Open";
  if (status === "closed") return "Closed";
  return status;
}

function downloadBlob(filename: string, blob: Blob) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

function csvEscape(value: string) {
  if (/[",\n]/.test(value)) return `"${value.replace(/"/g, '""')}"`;
  return value;
}

function buildExcelCsv(report: BuiltReport) {
  const lines = ['"Case ID","Date","Type","Scope","Risk","Status"'];
  const sorted = [...report.cases].sort((a, b) =>
    `${b.date}${b.created_at}`.localeCompare(`${a.date}${a.created_at}`),
  );
  for (const row of sorted) {
    const time = row.created_at?.includes("T")
      ? row.created_at.slice(11, 16)
      : "";
    const date = time ? `${row.date} ${time}` : row.date;
    const risk =
      row.record_type === "sos" ? "NA" : (row.risk_level || "").replace(/\s*Risk$/i, "") || "—";
    lines.push(
      [
        row.case_id,
        date,
        TYPE_FULL[row.record_type] ?? row.record_type,
        scopeOf(row),
        risk,
        statusLabel(row.status),
      ]
        .map((v) => csvEscape(String(v)))
        .join(","),
    );
  }
  return lines.join("\n");
}

function ReportDocIcon() {
  return (
    <svg width="28" height="28" viewBox="0 0 24 24" fill="none" aria-hidden>
      <path
        d="M7 3h7l5 5v13a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"
        stroke="currentColor"
        strokeWidth="1.8"
      />
      <path d="M14 3v5h5M8 13h8M8 17h6" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
    </svg>
  );
}

function DownloadIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden>
      <path d="M12 3v12M8 11l4 4 4-4M5 21h14" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
    </svg>
  );
}

function normalizeDailyAt(value: unknown): string {
  const raw = String(value ?? "23:59").trim();
  const match = /^(\d{1,2}):(\d{2})(?::\d{2})?$/.exec(raw);
  if (!match) return "23:59";
  const h = Math.min(23, Math.max(0, Number(match[1])));
  const m = Math.min(59, Math.max(0, Number(match[2])));
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
}

function scheduleFromSettings(settings?: Record<string, unknown> | null) {
  return {
    dailyAt: normalizeDailyAt(settings?.dailyAt),
    weeklyDay: String(settings?.weeklyDay ?? "Sunday").trim() || "Sunday",
    weeklyAt: normalizeDailyAt(settings?.weeklyAt ?? "09:00"),
    monthlyDay: Math.min(10, Math.max(1, Number(settings?.monthlyDay ?? 1) || 1)),
  };
}

/** Keep only packs the viewer may see. All projects requires explicit grant in projectNames. */
function packetVisibleToAccess(
  scope: string,
  projectNames: readonly string[],
): boolean {
  if (scope === "All projects") {
    return projectNames.includes("All projects");
  }
  if (!projectNames.length) return false;
  return projectNames.includes(scope);
}

export function buildDailyReports(
  packets: ReportPacket[] = [],
  cases: CaseSummary[] = [],
  projectNames: readonly string[] = [],
): BuiltReport[] {
  // Only persisted API packets are reports; the browser never invents periods.
  // One packet per day × scope (4 projects + All projects when authorized).
  const dailyPackets = packets.filter((p) => p.kind === "daily");
  return dailyPackets
    .filter((p) => packetVisibleToAccess(p.scope, projectNames))
    .sort(
      (a, b) =>
        String(b.a || "").localeCompare(String(a.a || "")) ||
        a.scope.localeCompare(b.scope),
    )
    .map((p) => {
      const day = (p.a || p.label || "").slice(0, 10);
      const built = summarizeScoped("daily", p.id, p.scope, day, day, cases, p);
      return {
        ...built,
        // Keep the single-day label (not a from–to range).
        periodLabel: formatDay(day),
      };
    });
}

function casesInScope(
  cases: CaseSummary[],
  scope: string | null | undefined,
  fromIso: string,
  toIso: string,
) {
  const scopeName = (scope || "").trim();
  return cases.filter((row) => {
    const d = row.date?.slice(0, 10);
    if (!d || d < fromIso || d > toIso) return false;
    if (!scopeName || scopeName === "All projects") return true;
    // Project-scoped reports only include records assigned to that project.
    return (row.project || "").trim() === scopeName;
  });
}

/** Sunday-start week number; week 1 contains 1 January (matches backend week_from_date). */
function sundayWeekParts(day: Date): { year: number; week: number } {
  const value = new Date(day.getFullYear(), day.getMonth(), day.getDate());
  const jan1 = new Date(value.getFullYear(), 0, 1);
  const week1Sunday = new Date(jan1);
  week1Sunday.setDate(jan1.getDate() - ((jan1.getDay() + 7) % 7));
  if (value < week1Sunday) {
    return sundayWeekParts(new Date(value.getFullYear() - 1, 11, 31));
  }
  const diffDays = Math.floor((value.getTime() - week1Sunday.getTime()) / 86400000);
  return { year: value.getFullYear(), week: Math.floor(diffDays / 7) + 1 };
}

function monthlyNeedsPmApproval(scope: string | null | undefined): boolean {
  const name = (scope || "").trim();
  return Boolean(name) && name !== "All projects";
}

function monthlySignatureStatus(packet?: ReportPacket, scope?: string): string {
  const needsPm = monthlyNeedsPmApproval(scope ?? packet?.scope);
  const hseSigned = Boolean(packet?.signed);
  const adminSigned = Boolean(packet?.admin_signed);
  const pmSigned = Boolean(packet?.pm_signed);
  if (needsPm) {
    if (hseSigned && adminSigned && pmSigned) return "Signed";
    if (!hseSigned && !adminSigned && !pmSigned) return "Awaiting signatures";
    if (!hseSigned) return "Awaiting HSE review";
    if (!adminSigned) return "Awaiting Admin review";
    return "Awaiting PM approval";
  }
  if (hseSigned && adminSigned) return "Signed";
  if (!hseSigned && !adminSigned) return "Awaiting signatures";
  if (!hseSigned) return "Awaiting HSE review";
  return "Awaiting Admin review";
}

function monthlyIsComplete(packet: ReportPacket | undefined, scope: string): boolean {
  if (!packet?.signed || !packet.admin_signed) return false;
  if (!monthlyNeedsPmApproval(scope)) return true;
  return Boolean(packet.pm_signed);
}

/** Admin review confirmation is only on the All projects weekly pack. */
function weeklyNeedsAdminReview(scope: string | null | undefined): boolean {
  return (scope || "").trim() === "All projects";
}

function weeklySignatureStatus(packet?: ReportPacket, scope?: string): string {
  const needsAdmin = weeklyNeedsAdminReview(scope ?? packet?.scope);
  const hseSigned = Boolean(packet?.signed);
  const adminSigned = Boolean(packet?.admin_signed);
  if (needsAdmin) {
    if (hseSigned && adminSigned) return "Signed";
    if (!hseSigned && !adminSigned) return "Awaiting signatures";
    if (!hseSigned) return "Awaiting HSE signature";
    return "Awaiting Admin signature";
  }
  return hseSigned ? "Signed" : "Awaiting HSE signature";
}

function weeklyIsComplete(packet: ReportPacket | undefined, scope: string): boolean {
  if (!packet?.signed) return false;
  if (!weeklyNeedsAdminReview(scope)) return true;
  return Boolean(packet.admin_signed);
}

function summarizeScoped(
  kind: ReportTab,
  id: string,
  scope: string,
  fromIso: string,
  toIso: string,
  cases: CaseSummary[],
  packet?: ReportPacket,
): BuiltReport {
  const rows = casesInScope(cases, scope, fromIso, toIso);
  const packetStatus = packet?.status || "";
  // Do not use /sign/ here — it also matches "Signed".
  const compiling = /progress|compil|scheduled/i.test(packetStatus);
  const noSource = packetStatus === "No source data";
  const issued = Boolean(packet?.issued);
  const monthlyComplete = monthlyIsComplete(packet, scope);
  const weeklyComplete = weeklyIsComplete(packet, scope);
  const signed =
    kind === "monthly"
      ? monthlyComplete
      : kind === "weekly"
        ? weeklyComplete
        : Boolean(packet?.signed) || /^signed$/i.test(packetStatus);
  // Weekly/monthly status is always derived from who signed — never trust stale labels.
  const status =
    noSource ? "No source data" : issued ? "Issued" : packetStatus === "Scheduled" ? "Scheduled" : kind === "monthly"
      ? compiling
        ? "Compiling"
        : monthlySignatureStatus(packet, scope)
      : kind === "weekly"
        ? compiling
          ? "Compiling"
          : weeklySignatureStatus(packet, scope)
      : compiling
        ? "Compiling"
        : packet?.status || "Generated";
  const awaiting =
    kind === "monthly"
      ? !compiling && !noSource && !issued && !monthlyComplete
      : kind === "weekly"
        ? !compiling && !noSource && !weeklyComplete
        : /awaiting/i.test(packetStatus) &&
          !(packet?.signed || /^signed$/i.test(packetStatus));
  const a = new Date(`${fromIso}T00:00:00`);
  const periodLabel =
    kind === "monthly"
      ? `${MONTH_FULL[a.getMonth()]} ${a.getFullYear()}`
      : kind === "daily"
        ? formatDay(fromIso)
        : `${formatDay(fromIso)} – ${formatDay(toIso)}`;
  return {
    id,
    kind,
    periodLabel,
    periodIso: fromIso,
    periodEndIso: toIso,
    scope,
    records: rows.length,
    open: rows.filter((r) => r.status === "open").length,
    underReview: rows.filter((r) => r.status === "under_process").length,
    closed: rows.filter((r) => r.status === "closed").length,
    overdue: rows.filter((r) => isOverdue(r)).length,
    highRisk: rows.filter((r) => isHighRisk(r)).length,
    generatedLabel: noSource ? "No source data" : compiling
      ? "In progress"
      : packet?.generated_at ? `${formatDay(packet.generated_at)} · auto` : "Not generated",
    status,
    statusTone: issued ? "issued" : signed
      ? "signed"
      : awaiting
        ? "awaiting"
        : compiling
          ? "compiling"
          : "generated",
    compiling,
    cases: rows,
    packet:
      (kind === "monthly" || kind === "weekly") && packet
        ? {
            ...packet,
            status,
            issued: packet.issued,
          }
        : packet,
  };
}

export function buildWeeklyReports(
  packets: ReportPacket[],
  cases: CaseSummary[],
  projectNames: readonly string[],
): BuiltReport[] {
  const weeklyPackets = packets.filter((p) => p.kind === "weekly");
  return weeklyPackets
    .filter((p) => packetVisibleToAccess(p.scope, projectNames))
    .sort((a, b) => b.a.localeCompare(a.a) || a.scope.localeCompare(b.scope))
    .map((p) => summarizeScoped("weekly", p.id, p.scope, p.a, p.b, cases, p));
}

export function buildMonthlyReports(
  packets: ReportPacket[],
  cases: CaseSummary[],
  projectNames: readonly string[],
): BuiltReport[] {
  const monthlyPackets = packets.filter((p) => p.kind === "monthly");
  return monthlyPackets
    .filter((p) => packetVisibleToAccess(p.scope, projectNames))
    .sort((a, b) => b.a.localeCompare(a.a) || a.scope.localeCompare(b.scope))
    .map((p) => summarizeScoped("monthly", p.id, p.scope, p.a, p.b, cases, p));
}

export function generatedReportCount(reports: BuiltReport[]): number {
  return reports.filter((r) => r.status !== "No source data" && !r.compiling &&
    Boolean(
      r.packet?.generated_at ||
        r.packet?.signed ||
        r.packet?.pm_signed ||
        r.packet?.admin_signed ||
        r.packet?.issued,
    )).length;
}

function typeStats(cases: CaseSummary[]) {
  return TYPE_ROWS.map((item) => {
    const rows = cases.filter((r) => matchesTypeRow(r, item.key));
    return {
      label: item.label,
      total: rows.length,
      open: rows.filter((r) => r.status === "open").length,
      underReview: rows.filter((r) => r.status === "under_process").length,
      closed: rows.filter((r) => r.status === "closed").length,
    };
  });
}

function overdueCases(cases: CaseSummary[]) {
  return cases.filter((row) => isOverdue(row));
}

function formatCoverDateRange(fromIso: string, toIso?: string) {
  const fmt = (iso: string) => {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
    if (!m) return iso;
    return `${MONTHS[Number(m[2]) - 1]} ${String(Number(m[3])).padStart(2, "0")} ${m[1]}`;
  };
  if (!toIso) return fmt(fromIso);
  return `${fmt(fromIso)} - ${fmt(toIso)}`;
}

function observationImageUrl(row: CaseSummary): string | null {
  for (const key of [
    "observation_picture",
    "violation_picture",
    "fms_evidence",
    "close_out_picture",
    "worker_picture",
    "itqan_record_picture",
  ]) {
    const raw = caseField(row, key);
    if (!raw) continue;
    const url = resolveMediaUrl(raw);
    if (url) return url;
  }
  return null;
}

function observationDescription(row: CaseSummary): string {
  return (
    caseField(row, "alert_summary") ||
    caseField(row, "observation_details") ||
    caseField(row, "description") ||
    caseField(row, "remarks") ||
    row.title ||
    "—"
  );
}

function observationCloseOut(row: CaseSummary): string {
  return (
    caseField(row, "close_out_action") ||
    caseField(row, "close_out_report") ||
    (row.status === "closed" ? "Closed" : "Pending close-out")
  );
}

function observationLocation(row: CaseSummary): string {
  return (
    caseField(row, "location") ||
    caseField(row, "position") ||
    caseField(row, "camera_location") ||
    scopeOf(row)
  );
}

function observationRiskLabel(row: CaseSummary): string {
  if (row.record_type === "sos") return "NA";
  const risk = (row.risk_level || "").replace(/\s*Risk$/i, "").trim();
  if (/positive/i.test(risk) || /positive/i.test(row.title || "")) return "Positive";
  return risk || "—";
}

function documentNoForScope(scope: string) {
  const code = (scope || "SCC")
    .replace(/[^A-Za-z0-9]+/g, "")
    .slice(0, 3)
    .toUpperCase()
    .padEnd(3, "X");
  return `BQ-SCC - ${code}`;
}

function riskStats(cases: CaseSummary[]) {
  return (
    [
      { key: "High", deadline: "24 hours" },
      { key: "Medium", deadline: "3 days" },
      { key: "Low", deadline: "7 days" },
    ] as const
  ).map((item) => {
    const rows = cases.filter((r) => riskKey(r) === item.key && r.record_type !== "sos");
    const closed = rows.filter((r) => r.status === "closed");
    const overdue = rows.filter((r) => isOverdue(r)).length;
    return {
      risk: `${item.key} Risk`,
      records: rows.length,
      closedOnTime: closed.length,
      overdue,
      deadline: item.deadline,
    };
  });
}

function WeatherLogViewer({
  log,
  onClose,
}: {
  log: WeeklyWeatherLog;
  onClose: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const ui = (
    <div
      className="scrim"
      role="presentation"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        className="drawer drawer-page drawer-record report-drawer-panel wx-log-drawer"
        role="dialog"
        aria-modal="true"
        aria-label={`Weekly weather log ${log.id}`}
      >
        <div className="drawer-hd report-drawer-hd">
          <div>
            <div className="sub">
              {log.id} · submitted by {log.submittedBy}, {log.submittedAtLabel}
            </div>
            <h2>
              Weekly weather log · {log.project} · Week {log.week}
            </h2>
          </div>
          <button type="button" className="iconbtn" aria-label="Close" onClick={onClose}>
            ×
          </button>
        </div>
        <div className="drawer-body report-drawer-body">
          {log.daysByStation.map((station) => (
            <div className="tbl-wrap wx-week-wrap" key={station.location}>
              <table className="wx-week-table">
                <thead>
                  <tr>
                    <th rowSpan={2}>Location</th>
                    <th rowSpan={2}>Project</th>
                    <th rowSpan={2}>Week</th>
                    <th rowSpan={2}>Date</th>
                    <th className="th-wind">Wind speed</th>
                    <th className="th-temp">Temperature</th>
                    <th className="th-rh">Relative humidity</th>
                    <th className="th-co2">CO2 (PPM)</th>
                    <th className="th-pm">PM10</th>
                    <th rowSpan={2} className="th-hi">
                      Heat index
                    </th>
                    <th rowSpan={2} className="th-rem">
                      Category / prevention
                    </th>
                    <th rowSpan={2}>Hours logged</th>
                  </tr>
                  <tr>
                    <th className="th-wind">Highest (km/h)</th>
                    <th className="th-temp">Highest (°C)</th>
                    <th className="th-rh">Max humidity (%)</th>
                    <th className="th-co2">Highest (ppm)</th>
                    <th className="th-pm">Highest</th>
                  </tr>
                </thead>
                <tbody>
                  {station.days.map((day, index) => (
                    <tr key={day.dateIso}>
                      {index === 0 ? (
                        <>
                          <td rowSpan={station.days.length}>{station.location}</td>
                          <td rowSpan={station.days.length}>{log.project}</td>
                          <td rowSpan={station.days.length}>
                            Week {log.week}
                            <br />
                            <small className="muted">
                              Table {station.tableIndex} of {station.tableCount}
                            </small>
                          </td>
                        </>
                      ) : null}
                      <td>{day.dayLabel}</td>
                      {day.hoursLogged > 0 ? (
                        <>
                          <td className="mono">{day.wind}</td>
                          <td className="mono">{day.temp}</td>
                          <td className="mono">{day.rh}</td>
                          <td className="mono">{day.co2}</td>
                          <td className="mono">{day.pm10}</td>
                          <td className={`mono hi-cell c${day.category.level}`}>
                            {day.heatIndex}
                          </td>
                          <td className="cat-cell">
                            <span className={`hicat c${day.category.level}`}>
                              {day.category.name}
                            </span>{" "}
                            {day.category.prevention}
                          </td>
                          <td className="mono">
                            {day.hoursLogged} / {day.hoursExpected}
                          </td>
                        </>
                      ) : (
                        <td colSpan={8} className="muted">
                          No readings logged
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ))}
          {log.remarks ? (
            <div className="note wx-remarks-note">
              <b>Remarks / corrective actions:</b> {log.remarks}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );

  return createPortal(ui, document.body);
}

function isSignatureImage(value: string | null | undefined): boolean {
  const v = (value || "").trim();
  if (!v) return false;
  return (
    v.startsWith("/uploads/") ||
    v.startsWith("data:image") ||
    v.startsWith("blob:") ||
    /^https?:\/\//i.test(v) ||
    /\.(png|jpe?g|gif|webp|bmp)$/i.test(v)
  );
}

function ReportViewer({
  report,
  weatherLog,
  dailyWeather,
  dailyWeatherLoaded,
  monthlyWeather,
  signMode = false,
  onClose,
  onSigned,
}: {
  report: BuiltReport;
  weatherLog: WeeklyWeatherLog | null;
  dailyWeather: DailyStationWeather[];
  dailyWeatherLoaded: boolean;
  monthlyWeather: MonthlyStationWeatherMax[];
  signMode?: boolean;
  onClose: () => void;
  onSigned?: (packet: ReportPacket) => void;
}) {
  const { user } = useAuth();
  const [sigFile, setSigFile] = useState<File | null>(null);
  const [sigPreview, setSigPreview] = useState<string | null>(null);
  const [signing, setSigning] = useState(false);
  const [signError, setSignError] = useState<string | null>(null);

  useEffect(() => {
    if (!sigFile) {
      setSigPreview(null);
      return;
    }
    const url = URL.createObjectURL(sigFile);
    setSigPreview(url);
    return () => URL.revokeObjectURL(url);
  }, [sigFile]);

  const weeklyNeedsAdmin = weeklyNeedsAdminReview(report.scope);
  const weeklyAwaiting =
    report.kind === "weekly" && /awaiting/i.test(report.status);
  const canSignWeeklyHse =
    signMode &&
    weeklyAwaiting &&
    !report.packet?.signed &&
    user?.role === "dept_hse" &&
    Boolean(user.capabilities.sign_reports || user.capabilities.sign_weekly_reports);
  const canSignWeeklyAdmin =
    signMode &&
    weeklyNeedsAdmin &&
    weeklyAwaiting &&
    Boolean(report.packet?.signed) &&
    !report.packet?.admin_signed &&
    user?.role === "admin" &&
    Boolean(user.capabilities.sign_weekly_reports);
  const monthlyNeedsPm = monthlyNeedsPmApproval(report.scope);
  const monthlyAwaiting =
    report.kind === "monthly" && /awaiting/i.test(report.status);
  const canSignMonthlyHse =
    signMode &&
    monthlyAwaiting &&
    !report.packet?.signed &&
    user?.role === "dept_hse" &&
    Boolean(user.capabilities.sign_reports || user.capabilities.sign_monthly_reports);
  const canSignMonthlyAdmin =
    signMode &&
    monthlyAwaiting &&
    !report.packet?.admin_signed &&
    user?.role === "admin" &&
    Boolean(user.capabilities.sign_monthly_reports);
  const canSignMonthlyPm =
    signMode &&
    monthlyNeedsPm &&
    monthlyAwaiting &&
    Boolean(report.packet?.signed) &&
    Boolean(report.packet?.admin_signed) &&
    !report.packet?.pm_signed &&
    (user?.role === "receiver" || user?.role === "project_pm") &&
    Boolean(user.capabilities.sign_monthly_reports);
  const canSignHere =
    canSignWeeklyHse ||
    canSignWeeklyAdmin ||
    canSignMonthlyHse ||
    canSignMonthlyAdmin ||
    canSignMonthlyPm;

  async function submitSignature() {
    if (!canSignHere || !sigFile || signing) return;
    setSigning(true);
    setSignError(null);
    try {
      const uploaded = await uploadImage(sigFile);
      const packet = await signReport(report.id, uploaded.url);
      onSigned?.(packet);
    } catch (err) {
      setSignError(errorMessage(err));
    } finally {
      setSigning(false);
    }
  }

  const weeklySignedImageUrl = isSignatureImage(report.packet?.signed?.signature)
    ? resolveMediaUrl(report.packet?.signed?.signature)
    : null;
  const adminSignedImageUrl = isSignatureImage(report.packet?.admin_signed?.signature)
    ? resolveMediaUrl(report.packet?.admin_signed?.signature)
    : null;
  const pmSignedImageUrl = isSignatureImage(report.packet?.pm_signed?.signature)
    ? resolveMediaUrl(report.packet?.pm_signed?.signature)
    : null;
  const title =
    report.kind === "daily"
      ? "SCC Daily Report"
      : report.kind === "weekly"
        ? "SCC Weekly Report"
        : "SCC Monthly Report";
  const byType = typeStats(report.cases);
  const byRisk = riskStats(report.cases);
  const overdueRows = useMemo(() => overdueCases(report.cases), [report.cases]);
  const coverDateRange = formatCoverDateRange(
    report.periodIso,
    report.periodEndIso,
  );
  const generatedAt = formatGeneratedAt();
      const distribution =
    report.kind === "monthly"
      ? monthlyNeedsPm
        ? "Dept HSE · Admin · Project PM"
        : "Dept HSE · Admin"
      : report.kind === "weekly"
        ? weeklyNeedsAdmin
          ? "Dept HSE · Admin"
          : "Dept HSE"
        : "SCC Supervisor";
  const subtitlePeriod =
    report.kind === "monthly" ? report.periodLabel : formatDay(report.periodIso);
  const sortedCases = useMemo(
    () =>
      [...report.cases].sort((a, b) =>
        `${a.date}${a.created_at}`.localeCompare(`${b.date}${b.created_at}`),
      ),
    [report.cases],
  );
  const weekParts = useMemo(() => {
    const day = new Date(`${report.periodIso}T00:00:00`);
    return Number.isNaN(day.getTime())
      ? { year: new Date().getFullYear(), week: report.cases[0]?.week_number || 1 }
      : sundayWeekParts(day);
  }, [report.periodIso, report.cases]);
  const coverYear =
    /^(\d{4})/.exec(report.periodIso)?.[1] || String(weekParts.year);
  const coverBandTitle =
    report.kind === "weekly"
      ? `SCC Report Week NO. (${weekParts.week}), ${weekParts.year}`
      : report.kind === "monthly"
        ? `SCC Report Month (${report.periodLabel || subtitlePeriod}), ${coverYear}`
        : `SCC Report Day (${formatDay(report.periodIso)}), ${coverYear}`;
  const coverKindTitle =
    report.kind === "weekly"
      ? "Weekly Report"
      : report.kind === "monthly"
        ? "Monthly Report"
        : "Daily Report";
  const hseSigned = Boolean(report.packet?.signed);
  const adminSigned = Boolean(report.packet?.admin_signed);
  const pmSigned = Boolean(report.packet?.pm_signed);
  const hseReviewerName = report.packet?.signed?.by || "Dept HSE";
  const adminReviewerName = report.packet?.admin_signed?.by || "Admin";
  const pmReviewerName = report.packet?.pm_signed?.by || "Project PM";
  const hseReviewerStatus = hseSigned
    ? report.kind === "monthly"
      ? "Reviewed"
      : "Approved"
    : report.kind === "monthly"
      ? "Awaiting Dept HSE review"
      : "Awaiting Dept HSE approval";
  const adminReviewerStatus = adminSigned
    ? report.kind === "monthly"
      ? "Reviewed"
      : "Review confirmed"
    : report.kind === "monthly"
      ? "Awaiting Admin review"
      : "Awaiting Admin confirmation";
  const pmReviewerStatus = pmSigned ? "Approved" : "Awaiting Project PM approval";

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  function exportExcel() {
    const csv = buildExcelCsv(report);
    downloadBlob(
      `${report.id}.csv`,
      new Blob([csv], { type: "text/csv;charset=utf-8" }),
    );
  }

  function exportPdf() {
    const node = document.getElementById("report-print-root");
    if (!node) return;
    printReportRoot(node, report.id);
  }

  const ui = (
    <div
      className="scrim"
      role="presentation"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        className="drawer drawer-page drawer-record report-drawer-panel"
        role="dialog"
        aria-modal="true"
        aria-label={title}
      >
        <div className="drawer-hd report-drawer-hd">
          <div>
            <div className="sub">
              {report.id} · {report.scope}
            </div>
            <h2>{title}</h2>
          </div>
          <div className="drawer-hd-meta report-drawer-actions">
            <span className={`report-status ${report.statusTone}`}>{report.status}</span>
            <button type="button" className="btn sm report-export excel" onClick={exportExcel}>
              <DownloadIcon /> Excel
            </button>
            <button type="button" className="btn sm report-export pdf" onClick={exportPdf}>
              <DownloadIcon /> PDF
            </button>
            <button type="button" className="iconbtn" aria-label="Close" onClick={onClose}>
              ×
            </button>
          </div>
        </div>
        <div className="drawer-body report-drawer-body">
          <article className="report-doc" id="report-print-root">
              <>
                <section className="report-cover">
                  <div className="report-cover-top">
                    <div className="report-cover-company">BIN QURAYA COMPANY LIMITED</div>
                    <div className="report-cover-logos">
                      <img className="report-doc-logo" src={bqLogo} alt="Bin Quraya" />
                    </div>
                  </div>
                  <div className="report-cover-titles">
                    <h1>Bin Quraya Company Limited</h1>
                    <h2>Safety Command Center (SCC)</h2>
                    <h3>{report.scope}</h3>
                    <h4>{coverKindTitle}</h4>
                  </div>
                  <div className="report-cover-frame">
                    <div className="report-cover-band">{coverBandTitle}</div>
                    <div className="report-cover-body">
                      <p className="report-cover-hint">
                        Weather monitoring, observation summary, and full record details follow.
                      </p>
                      <p className="report-cover-meta-line">{generatedAt}</p>
                      <p className="report-cover-meta-line">Distribution · {distribution}</p>
                    </div>
                    <table className="report-cover-sign-table">
                      <tbody>
                        <tr>
                          <th>Rev</th>
                          <td>00</td>
                          <th>Date</th>
                          <td>{coverDateRange}</td>
                          <th>Prepared by</th>
                          <td>BQCL SCC Team</td>
                        </tr>
                        {report.kind === "monthly" || report.kind === "weekly" ? (
                          <tr>
                            <th>Prepared by</th>
                            <td>
                              <div className="report-cover-sig-slot">
                                <span>BQCL SCC Team</span>
                                <small>System compiled</small>
                              </div>
                            </td>
                            <th>
                              {report.kind === "monthly"
                                ? "Reviewed by — HSE Dept."
                                : "Approved by — HSE Dept."}
                            </th>
                            <td>
                              <div className="report-cover-sig-slot">
                                {hseSigned && weeklySignedImageUrl ? (
                                  <SecureMediaImg
                                    className="report-signature-img"
                                    src={weeklySignedImageUrl}
                                    alt="Dept HSE signature"
                                  />
                                ) : null}
                                <span>{hseReviewerName}</span>
                                <small>{hseReviewerStatus}</small>
                              </div>
                            </td>
                            {report.kind === "monthly" ? (
                              <>
                                <th>Reviewed by — Admin</th>
                                <td>
                                  <div className="report-cover-sig-slot">
                                    {adminSigned && adminSignedImageUrl ? (
                                      <SecureMediaImg
                                        className="report-signature-img"
                                        src={adminSignedImageUrl}
                                        alt="Admin signature"
                                      />
                                    ) : null}
                                    <span>{adminReviewerName}</span>
                                    <small>{adminReviewerStatus}</small>
                                  </div>
                                </td>
                              </>
                            ) : weeklyNeedsAdmin ? (
                              <>
                                <th>Confirmed by — Admin</th>
                                <td>
                                  <div className="report-cover-sig-slot">
                                    {adminSigned && adminSignedImageUrl ? (
                                      <SecureMediaImg
                                        className="report-signature-img"
                                        src={adminSignedImageUrl}
                                        alt="Admin signature"
                                      />
                                    ) : null}
                                    <span>{adminReviewerName}</span>
                                    <small>{adminReviewerStatus}</small>
                                  </div>
                                </td>
                              </>
                            ) : (
                              <>
                                <th colSpan={1}> </th>
                                <td colSpan={1}> </td>
                              </>
                            )}
                          </tr>
                        ) : null}
                        {report.kind === "monthly" && monthlyNeedsPm ? (
                          <tr>
                            <th>Approved by — Project PM</th>
                            <td colSpan={5}>
                              <div className="report-cover-sig-slot">
                                {pmSigned && pmSignedImageUrl ? (
                                  <SecureMediaImg
                                    className="report-signature-img"
                                    src={pmSignedImageUrl}
                                    alt="Project PM signature"
                                  />
                                ) : null}
                                <span>{pmReviewerName}</span>
                                <small>{pmReviewerStatus}</small>
                              </div>
                            </td>
                          </tr>
                        ) : null}
                        {report.kind === "monthly" || report.kind === "weekly" ? null : (
                          <tr>
                            <th colSpan={2}>Prepared by</th>
                            <td colSpan={2}>
                              <div className="report-cover-sig-slot">
                                <span>BQCL SCC Team</span>
                                <small>Auto-compiled</small>
                              </div>
                            </td>
                            <th colSpan={1}>Review By — SCC Supervisor</th>
                            <td colSpan={1}>
                              <div className="report-cover-sig-slot">
                                <span>SCC Supervisor</span>
                                <small>Auto-compiled</small>
                              </div>
                            </td>
                          </tr>
                        )}
                        <tr>
                          <td colSpan={6} className="report-cover-docno">
                            Document No. — {documentNoForScope(report.scope)}
                          </td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </section>

                <section className="report-section-page">
                  {report.kind === "daily" && dailyWeatherLoaded ? (
                    <>
                      <h3 className="report-sec">Weather monitoring · hourly readings</h3>
                      {dailyWeather.length ? (
                        dailyWeather.map((station) => (
                          <div
                            key={`${station.project}-${station.location}`}
                            className="report-wx-block"
                          >
                            <p className="report-wx-sub">
                              <b>{station.location}</b> · {station.project} · {station.dateLabel} ·
                              Week {station.week}
                            </p>
                            <div className="table-wrap report-wx-scroll">
                              <table className="report-table report-wx-hourly">
                                <thead>
                                  <tr>
                                    <th>Time</th>
                                    <th className="num">Wind (km/h)</th>
                                    <th className="num">Temp (°C)</th>
                                    <th className="num">RH (%)</th>
                                    <th className="num">CO2 (ppm)</th>
                                    <th className="num">PM2.5</th>
                                    <th className="num">PM10</th>
                                    <th className="num">Heat index</th>
                                    <th>Category</th>
                                    <th>Remarks / corrective actions</th>
                                    <th>Logged by</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {station.hours.map((row) =>
                                    row.status === "ok" ? (
                                      <tr key={row.hour}>
                                        <td>{row.timeLabel}</td>
                                        <td className="num">{row.wind}</td>
                                        <td className="num">{row.temp}</td>
                                        <td className="num">{row.rh}</td>
                                        <td className="num">{row.co2}</td>
                                        <td className="num">{row.pm25}</td>
                                        <td className="num">{row.pm10}</td>
                                        <td className="num">
                                          <b>{row.heatIndex}</b>
                                        </td>
                                        <td>{row.category?.name}</td>
                                        <td>{row.remarks}</td>
                                        <td>{row.loggedBy}</td>
                                      </tr>
                                    ) : (
                                      <tr key={row.hour}>
                                        <td>{row.timeLabel}</td>
                                        <td colSpan={10} className="muted">
                                          {row.status === "upcoming"
                                            ? "Not due yet"
                                            : "No reading logged"}
                                        </td>
                                      </tr>
                                    ),
                                  )}
                                </tbody>
                              </table>
                            </div>
                          </div>
                        ))
                      ) : (
                        <p className="report-truncation-note">
                          No hourly weather readings logged for this day.
                        </p>
                      )}
                    </>
                  ) : null}

                  {report.kind === "weekly" && weatherLog ? (
                    <>
                      <h3 className="report-sec">Weather monitoring · highest readings per day</h3>
                      {weatherLog.daysByStation.map((station) => (
                        <div key={station.location} className="report-wx-block">
                          <p className="report-wx-sub">
                            <b>{station.location}</b> · {weatherLog.project} · Week{" "}
                            {weatherLog.week}
                          </p>
                          <table className="report-table">
                            <thead>
                              <tr>
                                <th>Day</th>
                                <th className="num">Hours logged</th>
                                <th className="num">Max wind (km/h)</th>
                                <th className="num">Max temp (°C)</th>
                                <th className="num">Max humidity (%)</th>
                                <th className="num">Max CO2 (ppm)</th>
                                <th className="num">Max PM10</th>
                                <th className="num">Max heat index</th>
                                <th>Category</th>
                              </tr>
                            </thead>
                            <tbody>
                              {station.days.map((day) => (
                                <tr key={day.dateIso}>
                                  <td>{day.dayLabel}</td>
                                  {day.hoursLogged > 0 ? (
                                    <>
                                      <td className="num">
                                        {day.hoursLogged} / {day.hoursExpected}
                                      </td>
                                      <td className="num">{day.wind}</td>
                                      <td className="num">{day.temp}</td>
                                      <td className="num">{day.rh}</td>
                                      <td className="num">{day.co2}</td>
                                      <td className="num">{day.pm10}</td>
                                      <td className="num">
                                        <b>{day.heatIndex}</b>
                                      </td>
                                      <td>{day.category.name}</td>
                                    </>
                                  ) : (
                                    <td colSpan={8} className="muted">
                                      No readings logged
                                    </td>
                                  )}
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      ))}
                    </>
                  ) : null}

                  {report.kind === "monthly" ? (
                    <>
                      <h3 className="report-sec">Weather monitoring</h3>
                      {monthlyWeather.length ? (
                        <table className="report-table report-wx-monthly">
                          <thead>
                            <tr>
                              <th>Station</th>
                              <th className="num">Hours logged</th>
                              <th className="num">Max temp °C</th>
                              <th className="num">Max heat index</th>
                              <th>Category</th>
                              <th className="num">Max wind km/h</th>
                              <th className="num">Max humidity %</th>
                              <th className="num">Max PM10</th>
                            </tr>
                          </thead>
                          <tbody>
                            {monthlyWeather.map((row) => (
                              <tr key={row.station}>
                                <td>{row.station}</td>
                                {row.hoursLogged > 0 ? (
                                  <>
                                    <td className="num">{row.hoursLogged}</td>
                                    <td className="num">{row.maxTemp}</td>
                                    <td className="num">
                                      <b>{row.maxHeatIndex}</b>
                                    </td>
                                    <td>{row.category.name}</td>
                                    <td className="num">{row.maxWind}</td>
                                    <td className="num">{row.maxHumidity}</td>
                                    <td className="num">{row.maxPm10}</td>
                                  </>
                                ) : (
                                  <td colSpan={7} className="muted">
                                    No readings logged this month
                                  </td>
                                )}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      ) : (
                        <p className="report-truncation-note">
                          No weather readings logged this month.
                        </p>
                      )}
                    </>
                  ) : null}

                  {report.kind === "weekly" && !weatherLog ? (
                    <>
                      <h3 className="report-sec">Weather monitoring</h3>
                      <p className="report-truncation-note">
                        No weekly weather log attached for this project week.
                      </p>
                    </>
                  ) : null}

                  {report.kind === "daily" && !dailyWeatherLoaded ? (
                    <>
                      <h3 className="report-sec">Weather monitoring</h3>
                      <p className="report-truncation-note">Loading hourly weather readings…</p>
                    </>
                  ) : null}

                  <h3 className="report-sec">Observation summary</h3>
                  <div className="kpis">
                    {(
                      [
                        ["Records", report.records],
                        ["Open", report.open],
                        ["Under Review", report.underReview],
                        ["Closed", report.closed],
                        ["Overdue", report.overdue],
                        ["High risk", report.highRisk],
                      ] as const
                    ).map(([label, value]) => (
                      <div className="kpi" key={label}>
                        <span>{label}</span>
                        <b>{value}</b>
                      </div>
                    ))}
                  </div>

                  <h3 className="report-sec">Observations and violations by type</h3>
                  <table className="report-table">
                    <thead>
                      <tr>
                        <th>Type</th>
                        <th className="num">Total</th>
                        <th className="num">Open</th>
                        <th className="num">Under Review</th>
                        <th className="num">Closed</th>
                      </tr>
                    </thead>
                    <tbody>
                      {byType.map((row) => (
                        <tr key={row.label}>
                          <td>{row.label}</td>
                          <td className="num">{row.total}</td>
                          <td className="num">{row.open}</td>
                          <td className="num">{row.underReview}</td>
                          <td className="num">{row.closed}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>

                  <h3 className="report-sec">Risk level</h3>
                  <table className="report-table">
                    <thead>
                      <tr>
                        <th>Risk</th>
                        <th className="num">Records</th>
                        <th className="num">Closed on time</th>
                        <th className="num">Overdue</th>
                        <th>Deadline</th>
                      </tr>
                    </thead>
                    <tbody>
                      {byRisk.map((row) => (
                        <tr key={row.risk}>
                          <td>{row.risk}</td>
                          <td className="num">{row.records}</td>
                          <td className="num">{row.closedOnTime}</td>
                          <td className="num">{row.overdue}</td>
                          <td>{row.deadline}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>

                  <h3 className="report-sec">All records in period</h3>
                  <table className="report-table">
                    <thead>
                      <tr>
                        <th>Case ID</th>
                        <th>Date</th>
                        <th>Type</th>
                        <th>Scope</th>
                        <th>Risk</th>
                        <th>Status</th>
                      </tr>
                    </thead>
                    <tbody>
                      {sortedCases.length ? (
                        sortedCases.map((row) => (
                          <tr key={row.id}>
                            <td className="mono">{row.case_id}</td>
                            <td>{formatDay(row.date)}</td>
                            <td>{TYPE_FULL[row.record_type] ?? row.record_type}</td>
                            <td>{scopeOf(row)}</td>
                            <td>{observationRiskLabel(row)}</td>
                            <td>{statusLabel(row.status)}</td>
                          </tr>
                        ))
                      ) : (
                        <tr>
                          <td colSpan={6}>No records in this period.</td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </section>

                {sortedCases.map((row) => {
                  const img = observationImageUrl(row);
                  const closed = row.status === "closed";
                  return (
                    <section key={row.id} className="report-obs-page">
                      <div className="report-obs-top">
                        <div className="report-cover-company">BIN QURAYA COMPANY LIMITED</div>
                        <img className="report-doc-logo sm" src={bqLogo} alt="Bin Quraya" />
                      </div>
                      <table className="report-obs-meta">
                        <thead>
                          <tr>
                            <th>Department</th>
                            <th>Contractor</th>
                            <th>Location</th>
                            <th>Date</th>
                            <th>Risk level</th>
                            <th>Status</th>
                          </tr>
                        </thead>
                        <tbody>
                          <tr>
                            <td>{row.department || row.project || report.scope}</td>
                            <td>BQ</td>
                            <td>{observationLocation(row)}</td>
                            <td>{formatDay(row.date)}</td>
                            <td>{observationRiskLabel(row)}</td>
                            <td className={closed ? "report-status-closed" : undefined}>
                              {statusLabel(row.status)}
                            </td>
                          </tr>
                        </tbody>
                      </table>
                      <p className="report-obs-case">
                        <span className="mono">{row.case_id}</span>
                        <span>{TYPE_FULL[row.record_type] ?? row.record_type}</span>
                      </p>
                      {img ? (
                        <div className="report-obs-photo">
                          <SecureMediaImg src={img} alt={`${row.case_id} evidence`} />
                        </div>
                      ) : (
                        <p className="report-truncation-note">No picture attached to this record.</p>
                      )}
                      <div className="report-obs-details">
                        <h4>Observation details</h4>
                        <p>
                          <b>Description:</b> {observationDescription(row)}
                        </p>
                        <p>
                          <b>Close out action:</b> {observationCloseOut(row)}
                        </p>
                      </div>
                    </section>
                  );
                })}

                <section className="report-section-page">
                  <h3 className="report-sec">Overdue items</h3>
                  <table className="report-table">
                    <thead>
                      <tr>
                        <th>Case ID</th>
                        <th>Type</th>
                        <th>Risk</th>
                        <th>Status</th>
                        <th>Scope</th>
                      </tr>
                    </thead>
                    <tbody>
                      {overdueRows.length ? (
                        overdueRows.map((row) => (
                          <tr key={row.id}>
                            <td className="mono">{row.case_id}</td>
                            <td>{TYPE_FULL[row.record_type] ?? row.record_type}</td>
                            <td>{observationRiskLabel(row)}</td>
                            <td>{statusLabel(row.status)}</td>
                            <td>{scopeOf(row)}</td>
                          </tr>
                        ))
                      ) : (
                        <tr>
                          <td colSpan={5}>No overdue items in this period.</td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </section>
              </>
          </article>
        </div>
        {canSignHere ? (
          <div className="drawer-ft report-sign-ft">
            <div className="report-sign-upload">
              <label className="fld-ctl">
                <span className="lbl">
                  Digital signature <span className="req">*</span>
                </span>
                <span className="dropzone">
                  <input
                    type="file"
                    accept="image/jpeg,image/png,image/gif,image/webp,image/bmp"
                    onChange={(e) => setSigFile(e.target.files?.[0] ?? null)}
                  />
                  <strong>Upload your signature picture</strong>
                  <span>{sigFile?.name || "PNG or JPG of your handwritten / digital signature"}</span>
                </span>
              </label>
              {sigPreview ? (
                <div className="report-sign-preview">
                  <img src={sigPreview} alt="Signature preview" />
                </div>
              ) : null}
            </div>
            {signError ? <p className="state error">{signError}</p> : null}
            <div className="register-actions">
              <button type="button" className="btn ghost" onClick={onClose} disabled={signing}>
                Cancel
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={!sigFile || signing}
                onClick={() => void submitSignature()}
              >
                {signing
                  ? canSignMonthlyPm || canSignWeeklyHse
                    ? "Approving…"
                    : canSignMonthlyHse ||
                        canSignMonthlyAdmin ||
                        canSignWeeklyAdmin
                      ? "Reviewing…"
                      : "Signing…"
                  : canSignMonthlyPm
                    ? "Approve report"
                    : canSignMonthlyHse || canSignMonthlyAdmin
                      ? "Mark reviewed"
                      : canSignWeeklyAdmin
                        ? "Confirm review"
                        : canSignWeeklyHse
                          ? "Approve report"
                          : "Sign report"}
              </button>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );

  return createPortal(ui, document.body);
}

export function ReportsScreen({
  reportId,
  openSign = false,
}: {
  reportId?: string;
  openSign?: boolean;
} = {}) {
  const { user } = useAuth();
  const [data, setData] = useState<ReportsPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<ReportTab>("daily");
  const [viewing, setViewing] = useState<BuiltReport | null>(null);
  const [signingReportId, setSigningReportId] = useState<string | null>(null);
  const [viewingWeather, setViewingWeather] = useState<WeeklyWeatherLog | null>(null);
  const [weatherLogs, setWeatherLogs] = useState<WeeklyWeatherLog[]>([]);
  const [deepLinkHandled, setDeepLinkHandled] = useState(false);

  const loadReports = useCallback(() => {
    fetchReports()
      .then(setData)
      .catch((err) => setError(errorMessage(err)));
  }, []);

  const loadWeatherLogs = useCallback(() => {
    fetchWeatherWeeklyLogs()
      .then((res) => setWeatherLogs(res.items.map(asWeeklyLog)))
      .catch(() => setWeatherLogs([]));
  }, []);

  useEffect(() => {
    loadReports();
    loadWeatherLogs();
  }, [loadReports, loadWeatherLogs]);

  useEffect(() => {
    const onSettings = () => loadReports();
    window.addEventListener("scc-settings-changed", onSettings);
    return () => window.removeEventListener("scc-settings-changed", onSettings);
  }, [loadReports]);

  const cases = data?.details ?? [];
  const packets = data?.packets ?? [];
  const schedule = useMemo(
    () => scheduleFromSettings(data?.settings ?? null),
    [data?.settings],
  );
  const catalogProjects = useMemo(() => {
    // Catalog projects from the reports payload (real project labels only).
    const fromSummary = (data?.by_project ?? [])
      .map((row) => String(row.project || "").trim())
      .filter(Boolean);
    if (fromSummary.length) return fromSummary;
    return [
      ...new Set(
        packets
          .filter(
            (p) =>
              p.kind === "monthly" &&
              p.scope &&
              p.scope !== "All projects",
          )
          .map((p) => String(p.scope).trim()),
      ),
    ];
  }, [data?.by_project, packets]);
  // Daily / weekly / monthly: scoped users see assigned projects only;
  // unrestricted users also see the All-projects pack.
  const projectAccess = useProjectAccess(catalogProjects);
  const projectNames = useMemo(() => {
    if (projectAccess.isProjectScoped) return projectAccess.accessProjects;
    return [...catalogProjects, "All projects"];
  }, [projectAccess.isProjectScoped, projectAccess.accessProjects, catalogProjects]);

  const daily = useMemo(
    () => buildDailyReports(packets, cases, projectNames),
    [packets, cases, projectNames],
  );
  const weekly = useMemo(
    () => buildWeeklyReports(packets, cases, projectNames),
    [packets, cases, projectNames],
  );
  const monthly = useMemo(
    () => buildMonthlyReports(packets, cases, projectNames),
    [packets, cases, projectNames],
  );
  const [viewingWeatherLog, setViewingWeatherLog] = useState<WeeklyWeatherLog | null>(null);
  const [viewingDailyWeather, setViewingDailyWeather] = useState<DailyStationWeather[]>([]);
  const [dailyWeatherLoaded, setDailyWeatherLoaded] = useState(false);

  useEffect(() => {
    if (!reportId || deepLinkHandled || !data) return;
    const match =
      weekly.find((row) => row.id === reportId) ||
      monthly.find((row) => row.id === reportId) ||
      daily.find((row) => row.id === reportId);
    if (!match) return;
    setTab(match.kind);
    setViewing(match);
    if (openSign) setSigningReportId(match.id);
    setDeepLinkHandled(true);
  }, [reportId, openSign, deepLinkHandled, data, daily, weekly, monthly]);

  useEffect(() => {
    if (!viewing || viewing.kind !== "weekly") {
      setViewingWeatherLog(null);
      return;
    }
    const existing = weatherLogs.find(
      (log) => log.project === viewing.scope && log.weekStartIso === viewing.periodIso,
    );
    if (existing) {
      setViewingWeatherLog(existing);
      return;
    }
    let cancelled = false;
    fetchWeatherWeeklyPreview(viewing.scope, viewing.periodIso)
      .then((dto) => {
        if (!cancelled) setViewingWeatherLog(asWeeklyLog(dto));
      })
      .catch(() => {
        if (!cancelled) setViewingWeatherLog(null);
      });
    return () => {
      cancelled = true;
    };
  }, [viewing, weatherLogs]);

  useEffect(() => {
    if (!viewing || viewing.kind !== "daily") {
      setViewingDailyWeather([]);
      setDailyWeatherLoaded(false);
      return;
    }
    // Per-project daily → that project only; All projects → catalog projects.
    const projects =
      viewing.scope && viewing.scope !== "All projects"
        ? [viewing.scope]
        : catalogProjects.length > 0
          ? catalogProjects
          : ["Jafurah", "MGS", "Yanbu", "Ras Tanura"];
    let cancelled = false;
    setDailyWeatherLoaded(false);
    Promise.all(
      projects.map((project) =>
        fetchWeatherHourly(project, viewing.periodIso).then((res) => res.tables),
      ),
    )
      .then((tablesByProject) => {
        if (cancelled) return;
        setViewingDailyWeather(
          dailyWeatherFromHourly(viewing.periodIso, tablesByProject.flat()),
        );
        setDailyWeatherLoaded(true);
      })
      .catch(() => {
        if (cancelled) return;
        setViewingDailyWeather([]);
        setDailyWeatherLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, [viewing, catalogProjects]);

  const viewingMonthlyWeather = useMemo(() => {
    if (!viewing || viewing.kind !== "monthly") return [];
    const endIso = viewing.periodEndIso || viewing.periodIso;
    return buildMonthlyWeatherMaxes(viewing.scope, viewing.periodIso, endIso);
  }, [viewing]);

  const awaitingSign = weekly.filter((r) => r.statusTone === "awaiting").length;
  const monthlyAwaiting = monthly.filter((r) => r.statusTone === "awaiting").length;
  const monthlySigned = monthly.filter((r) => r.statusTone === "signed").length;

  const rows = tab === "daily" ? daily : tab === "weekly" ? weekly : monthly;

  if (error) return <p className="state error">{error}</p>;
  if (!data) return <p className="state">Loading reports…</p>;

  return (
    <section className="page v1-dash reports-v1">
      <section className="v1-banner">
        <div className="v1-banner-icon">
          <ReportDocIcon />
        </div>
        <div className="v1-banner-copy">
          <h1>
            SCC <em>REPORTS</em>
          </h1>
          <p>
            Auto-generated daily, weekly and monthly <i>•</i> Weekly approved by
            Dept HSE <i>•</i> All-projects weekly confirmed by Admin <i>•</i>{" "}
            Monthly reviewed by HSE &amp; Admin, approved by Project PM
          </p>
        </div>
      </section>

      <div className="v1-grid g4 reports-flow">
        <article className="v1-kpi">
          <div className="t">Daily · {schedule.dailyAt}</div>
          <div className="v" style={{ fontSize: 18 }}>
            System compiles the daily log
          </div>
          <div className="s">One pack per project + All projects · same day</div>
        </article>
        <article className="v1-kpi">
          <div className="t">
            Weekly · {schedule.weeklyDay} {schedule.weeklyAt}
          </div>
          <div className="v" style={{ fontSize: 18 }}>
            Weekly log compiled per project + All
          </div>
          <div className="s">
            Data Sunday–Saturday · compiles after week end
          </div>
        </article>
        <article className="v1-kpi">
          <div className="t">Sign-off</div>
          <div className="v" style={{ fontSize: 18 }}>
            HSE approves weekly · Admin confirms All-projects
          </div>
          <div className="s">
            {awaitingSign} weekly report{awaitingSign === 1 ? "" : "s"} awaiting
            signature
          </div>
        </article>
        <article className="v1-kpi">
          <div className="t">Monthly · day {schedule.monthlyDay}</div>
          <div className="v" style={{ fontSize: 18 }}>
            HSE &amp; Admin review · PM approves
          </div>
          <div className="s">
            {monthlyAwaiting} awaiting · {monthlySigned} signed
          </div>
        </article>
      </div>

      <div className="reports-tabs" role="tablist" aria-label="Report period">
        {(
          [
            ["daily", "Daily reports", generatedReportCount(daily)],
            ["weekly", "Weekly reports", generatedReportCount(weekly)],
            ["monthly", "Monthly reports", generatedReportCount(monthly)],
          ] as const
        ).map(([id, label, count]) => (
          <button
            key={id}
            type="button"
            role="tab"
            className={tab === id ? "on" : undefined}
            aria-selected={tab === id}
            onClick={() => setTab(id)}
          >
            {label} <em>{count}</em>
          </button>
        ))}
      </div>
      <p className="state">
        Counts show generated reports, including signed or historically issued reports.
        {" "}{data?.report_counts?.stored_packets ?? packets.length} saved periods.
        {" "}Scheduled/compiling periods and periods without source data are not completed reports.
      </p>

      <article className="v1-card table-panel review-table-card">
        {!rows.length ? (
          <p className="state">No {tab} reports yet.</p>
        ) : (
          <div className="table-wrap reports-list-scroll">
            <table className="tbl review-tbl reports-tbl">
              <thead>
                <tr>
                  <th>Report no.</th>
                  <th>Period</th>
                  <th>Scope</th>
                  <th>Records</th>
                  <th>Open</th>
                  <th>Overdue</th>
                  <th>Generated</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id}>
                    <td>
                      <span className="id">{row.id}</span>
                    </td>
                    <td>{row.periodLabel}</td>
                    <td>{row.scope}</td>
                    <td>{row.records}</td>
                    <td>{row.open}</td>
                    <td>
                      {row.overdue > 0 ? (
                        <button
                          type="button"
                          className="linkish overdue-link"
                          onClick={() => openNotificationsPanel("over")}
                        >
                          {row.overdue}
                        </button>
                      ) : (
                        0
                      )}
                    </td>
                    <td className="muted">{row.generatedLabel}</td>
                    <td>
                      <div className="report-status-cell">
                        <span className={`report-status ${row.statusTone}`}>{row.status}</span>
                        {row.kind === "weekly" &&
                        (row.packet?.signed?.at || row.packet?.admin_signed?.at) ? (
                          <small className="report-signed-at muted">
                            {[
                              row.packet?.signed?.at
                                ? `HSE ${formatDay(row.packet.signed.at)}`
                                : null,
                              row.packet?.admin_signed?.at
                                ? `Admin ${formatDay(row.packet.admin_signed.at)}`
                                : null,
                            ]
                              .filter(Boolean)
                              .join(" · ")}
                          </small>
                        ) : null}
                        {row.kind === "monthly" &&
                        (row.packet?.signed?.at ||
                          row.packet?.admin_signed?.at ||
                          row.packet?.pm_signed?.at) ? (
                          <small className="report-signed-at muted">
                            {[
                              row.packet?.signed?.at
                                ? `HSE ${formatDay(row.packet.signed.at)}`
                                : null,
                              row.packet?.admin_signed?.at
                                ? `Admin ${formatDay(row.packet.admin_signed.at)}`
                                : null,
                              row.packet?.pm_signed?.at
                                ? `PM ${formatDay(row.packet.pm_signed.at)}`
                                : null,
                            ]
                              .filter(Boolean)
                              .join(" · ")}
                          </small>
                        ) : null}
                      </div>
                    </td>
                    <td>
                      <div className="reports-row-actions">
                        <button
                          type="button"
                          className="btn sm"
                          onClick={() => setViewing(row)}
                        >
                          View
                        </button>
                        {row.kind === "weekly" &&
                        row.statusTone === "awaiting" &&
                        !row.packet?.signed &&
                        user?.role === "dept_hse" &&
                        (user.capabilities.sign_reports ||
                          user.capabilities.sign_weekly_reports) ? (
                          <button
                            type="button"
                            className="btn sm primary"
                            title="Open weekly report to approve as Dept HSE"
                            onClick={() => {
                              setSigningReportId(row.id);
                              setViewing(row);
                            }}
                          >
                            Approve
                          </button>
                        ) : null}
                        {row.kind === "weekly" &&
                        weeklyNeedsAdminReview(row.scope) &&
                        row.statusTone === "awaiting" &&
                        Boolean(row.packet?.signed) &&
                        !row.packet?.admin_signed &&
                        user?.role === "admin" &&
                        user.capabilities.sign_weekly_reports ? (
                          <button
                            type="button"
                            className="btn sm primary"
                            title="Open All-projects weekly report to confirm Admin review"
                            onClick={() => {
                              setSigningReportId(row.id);
                              setViewing(row);
                            }}
                          >
                            Confirm
                          </button>
                        ) : null}
                        {row.kind === "monthly" &&
                        row.statusTone === "awaiting" &&
                        !row.packet?.signed &&
                        user?.role === "dept_hse" &&
                        (user.capabilities.sign_reports ||
                          user.capabilities.sign_monthly_reports) ? (
                          <button
                            type="button"
                            className="btn sm primary"
                            title="Open monthly report to mark reviewed as Dept HSE"
                            onClick={() => {
                              setSigningReportId(row.id);
                              setViewing(row);
                            }}
                          >
                            Review
                          </button>
                        ) : null}
                        {row.kind === "monthly" &&
                        row.statusTone === "awaiting" &&
                        !row.packet?.admin_signed &&
                        user?.role === "admin" &&
                        user.capabilities.sign_monthly_reports ? (
                          <button
                            type="button"
                            className="btn sm primary"
                            title="Open monthly report to mark reviewed as Admin"
                            onClick={() => {
                              setSigningReportId(row.id);
                              setViewing(row);
                            }}
                          >
                            Review
                          </button>
                        ) : null}
                        {row.kind === "monthly" &&
                        monthlyNeedsPmApproval(row.scope) &&
                        row.statusTone === "awaiting" &&
                        Boolean(row.packet?.signed) &&
                        Boolean(row.packet?.admin_signed) &&
                        !row.packet?.pm_signed &&
                        (user?.role === "receiver" || user?.role === "project_pm") &&
                        user.capabilities.sign_monthly_reports ? (
                          <button
                            type="button"
                            className="btn sm primary"
                            title="Open monthly report to approve as Project PM"
                            onClick={() => {
                              setSigningReportId(row.id);
                              setViewing(row);
                            }}
                          >
                            Approve
                          </button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </article>

      <section className="reports-wx-section">
        <div className="reports-wx-head">
          <h2>Weekly weather logs</h2>
          <p>Submitted from Weather Monitoring and attached to each project&apos;s weekly report.</p>
        </div>
        {!weatherLogs.length ? (
          <p className="state">No weekly weather logs yet.</p>
        ) : (
          <div className="table-wrap">
            <table className="tbl review-tbl reports-tbl reports-wx-tbl">
              <thead>
                <tr>
                  <th>Log no.</th>
                  <th>Project</th>
                  <th>Week</th>
                  <th>Hours logged</th>
                  <th>Max temp</th>
                  <th>Max humidity</th>
                  <th>Max heat index</th>
                  <th>Highest category</th>
                  <th>Submitted by</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {weatherLogs.map((log) => (
                  <tr
                    key={log.id}
                    className="clk"
                    onClick={() => setViewingWeather(log)}
                  >
                    <td>
                      <span className="id">{log.id}</span>
                    </td>
                    <td>{log.project}</td>
                    <td>{log.weekLabel}</td>
                    <td>
                      {log.hoursLogged} / {log.hoursExpected}
                    </td>
                    <td>{log.maxTemp}°C</td>
                    <td>{log.maxHumidity}%</td>
                    <td>
                      <b>{log.maxHeatIndex}</b>
                    </td>
                    <td>
                      <span className={`hicat c${log.highestCategory.level}`}>
                        {log.highestCategory.name}
                      </span>
                    </td>
                    <td>
                      {log.submittedBy}
                      <br />
                      <small className="muted">{log.submittedAtLabel}</small>
                    </td>
                    <td>
                      <span className="report-status signed">Attached to weekly report</span>
                    </td>
                    <td>
                      <button
                        type="button"
                        className="btn sm"
                        onClick={(e) => {
                          e.stopPropagation();
                          setViewingWeather(log);
                        }}
                      >
                        View
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {viewing ? (
        <ReportViewer
          report={viewing}
          weatherLog={viewingWeatherLog}
          dailyWeather={viewingDailyWeather}
          dailyWeatherLoaded={dailyWeatherLoaded}
          monthlyWeather={viewingMonthlyWeather}
          signMode={signingReportId === viewing.id}
          onClose={() => {
            setViewing(null);
            setSigningReportId(null);
            if (reportId && typeof window !== "undefined") {
              // Drop deep-link query so closing doesn't reopen the same report.
              window.location.hash = "#/reports";
            }
          }}
          onSigned={(packet) => {
            setSigningReportId(null);
            const status = packet.status || "Signed";
            const nextTone = /awaiting/i.test(status)
              ? "awaiting"
              : /signed/i.test(status)
                ? "signed"
                : "generated";
            setViewing((prev) =>
              prev
                ? {
                    ...prev,
                    packet,
                    status,
                    statusTone: nextTone,
                  }
                : null,
            );
            loadReports();
          }}
        />
      ) : null}
      {viewingWeather ? (
        <WeatherLogViewer log={viewingWeather} onClose={() => setViewingWeather(null)} />
      ) : null}
    </section>
  );
}
