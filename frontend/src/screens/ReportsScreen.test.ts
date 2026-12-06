import { describe, it, expect } from "vitest";
import { buildDailyReports, buildWeeklyReports, buildMonthlyReports, generatedReportCount } from "./ReportsScreen";
import type { ReportPacket } from "../api/scc";

const packet = (kind: string, status: string): ReportPacket => ({
  id: `${kind}-real`, kind, scope: kind === "daily" ? "All projects" : "Jafurah",
  a: "2026-10-01", b: kind === "daily" ? "2026-10-01" : "2026-10-31", label: "Test period", status,
});

describe("report lists use persisted packets, not browser calendars", () => {
  it("has zero daily, weekly and monthly reports for zero saved packets", () => {
    expect(buildDailyReports([], [], ["Jafurah", "All projects"])).toEqual([]);
    expect(buildWeeklyReports([], [], ["Jafurah"])).toEqual([]);
    expect(buildMonthlyReports([], [], ["Jafurah"])).toEqual([]);
  });
  it("does not promote source cases into generated reports without a saved packet", () => {
    expect(buildDailyReports([], [{ date: "2026-10-01" } as never], ["All projects"])).toEqual([]);
  });
  it("keeps retained empty periods out of completed report counters", () => {
    const packets = ["daily", "weekly", "monthly"].map((k) => ({ ...packet(k, "No source data"), generated_at: "2026-11-01" }));
    const rows = [
      ...buildDailyReports(packets, [], ["All projects"]),
      ...buildWeeklyReports(packets, [], ["Jafurah"]),
      ...buildMonthlyReports(packets, [], ["Jafurah"]),
    ];
    expect(rows).toHaveLength(3);
    expect(rows.every((r) => r.status === "No source data")).toBe(true);
    expect(generatedReportCount(rows)).toBe(0);
  });
  it("distinguishes scheduled/compiling packets from generated packets", () => {
    const rows = buildDailyReports([packet("daily", "Scheduled")], [], ["All projects"]);
    expect(rows[0].compiling).toBe(true);
    expect(rows[0].status).toBe("Scheduled");
    expect(generatedReportCount(rows)).toBe(0);
    const generated = buildDailyReports(
      [{ ...packet("daily", "Generated"), generated_at: "2026-10-02" }],
      [],
      ["All projects"],
    );
    expect(generatedReportCount(generated)).toBe(1);
  });
  it("preserves signature and historical issue evidence", () => {
    const hse = { by: "Test HSE", signature: "hse.png", at: "2026-11-01" };
    const admin = { by: "Test Admin", signature: "admin.png", at: "2026-11-02" };
    const pm = { by: "Test PM", signature: "pm.png", at: "2026-11-03" };
    // Project monthly needs HSE + Admin review, then PM approval.
    const monthly = {
      ...packet("monthly", "Signed"),
      signed: hse,
      admin_signed: admin,
      pm_signed: pm,
    };
    expect(buildMonthlyReports([monthly], [], ["Jafurah"])[0].status).toBe("Signed");
    expect(buildMonthlyReports([monthly], [], ["Jafurah"])[0].packet?.signed).toEqual(hse);
    expect(buildMonthlyReports([monthly], [], ["Jafurah"])[0].packet?.admin_signed).toEqual(
      admin,
    );
    expect(buildMonthlyReports([monthly], [], ["Jafurah"])[0].packet?.pm_signed).toEqual(pm);
    const issued = {
      ...monthly,
      status: "Issued",
      issued: { by: "Test", to: "Test", at: "2026-11-01" },
    };
    const row = buildMonthlyReports([issued], [], ["Jafurah"])[0];
    expect(row.status).toBe("Issued");
    expect(row.packet?.issued).toEqual(issued.issued);
    expect(row.packet?.signed).toEqual(hse);
    expect(row.packet?.admin_signed).toEqual(admin);
    expect(row.packet?.pm_signed).toEqual(pm);
    expect(generatedReportCount([row])).toBe(1);
  });
  it("project weekly completes with HSE alone; All-projects weekly needs both, either order", () => {
    const hse = { by: "Test HSE", signature: "hse.png", at: "2026-11-01" };
    const admin = { by: "Test Admin", signature: "admin.png", at: "2026-11-02" };
    const projectAwaiting = {
      ...packet("weekly", "Awaiting HSE signature"),
      scope: "Yanbu",
    };
    expect(buildWeeklyReports([projectAwaiting], [], ["Yanbu"])[0].status).toBe(
      "Awaiting HSE signature",
    );
    const projectHse = { ...projectAwaiting, signed: hse, status: "Signed" };
    expect(buildWeeklyReports([projectHse], [], ["Yanbu"])[0].status).toBe("Signed");
    expect(
      generatedReportCount([buildWeeklyReports([projectHse], [], ["Yanbu"])[0]]),
    ).toBe(1);

    const allAwaiting = {
      ...packet("weekly", "Awaiting signatures"),
      id: "WR-ALL",
      scope: "All projects",
    };
    expect(
      buildWeeklyReports([allAwaiting], [], ["All projects"])[0].status,
    ).toBe("Awaiting signatures");
    const allAdminFirst = {
      ...allAwaiting,
      admin_signed: admin,
      status: "Awaiting HSE signature",
    };
    expect(buildWeeklyReports([allAdminFirst], [], ["All projects"])[0].status).toBe(
      "Awaiting HSE signature",
    );
    const allHse = {
      ...allAwaiting,
      signed: hse,
      status: "Awaiting Admin signature",
    };
    expect(buildWeeklyReports([allHse], [], ["All projects"])[0].status).toBe(
      "Awaiting Admin signature",
    );
    const allBoth = { ...allHse, admin_signed: admin, status: "Signed" };
    expect(buildWeeklyReports([allBoth], [], ["All projects"])[0].status).toBe(
      "Signed",
    );
  });
  it("project monthly is HSE + Admin review then PM; All-projects monthly is HSE + Admin", () => {
    const hse = { by: "Test HSE", signature: "hse.png", at: "2026-11-01" };
    const admin = { by: "Test Admin", signature: "admin.png", at: "2026-11-02" };
    const pm = { by: "Test PM", signature: "pm.png", at: "2026-11-03" };

    const project = {
      ...packet("monthly", "Awaiting signatures"),
      scope: "Jafurah",
    };
    expect(buildMonthlyReports([project], [], ["Jafurah"])[0].status).toBe(
      "Awaiting signatures",
    );
    const projectHse = { ...project, signed: hse };
    expect(buildMonthlyReports([projectHse], [], ["Jafurah"])[0].status).toBe(
      "Awaiting Admin review",
    );
    const projectReviews = { ...projectHse, admin_signed: admin };
    expect(buildMonthlyReports([projectReviews], [], ["Jafurah"])[0].status).toBe(
      "Awaiting PM approval",
    );
    const projectDone = { ...projectReviews, pm_signed: pm };
    expect(buildMonthlyReports([projectDone], [], ["Jafurah"])[0].status).toBe(
      "Signed",
    );

    const all = {
      ...packet("monthly", "Awaiting signatures"),
      id: "MR-ALL",
      scope: "All projects",
    };
    expect(buildMonthlyReports([all], [], ["All projects"])[0].status).toBe(
      "Awaiting signatures",
    );
    const allHse = { ...all, signed: hse };
    expect(buildMonthlyReports([allHse], [], ["All projects"])[0].status).toBe(
      "Awaiting Admin review",
    );
    const allDone = { ...allHse, admin_signed: admin };
    expect(buildMonthlyReports([allDone], [], ["All projects"])[0].status).toBe(
      "Signed",
    );
  });
  it("respects scoped project lists without fabricating other projects", () => {
    expect(buildWeeklyReports([packet("weekly", "Generated")], [], ["Yanbu"])).toEqual([]);
    expect(buildDailyReports([packet("daily", "Generated")], [], ["Yanbu"])).toEqual([]);
  });
  it("lists All-projects packs when authorized and per-project packs separately", () => {
    const packets: ReportPacket[] = [
      { ...packet("daily", "Generated"), id: "DR-ALL", scope: "All projects", generated_at: "2026-10-02" },
      { ...packet("daily", "Generated"), id: "DR-YAN", scope: "Yanbu", generated_at: "2026-10-02" },
      { ...packet("daily", "Generated"), id: "DR-MGS", scope: "MGS", generated_at: "2026-10-02" },
      { ...packet("weekly", "Generated"), id: "WR-ALL", scope: "All projects" },
      { ...packet("weekly", "Generated"), id: "WR-YAN", scope: "Yanbu" },
      { ...packet("weekly", "Generated"), id: "WR-MGS", scope: "MGS" },
      { ...packet("monthly", "Generated"), id: "MR-ALL", scope: "All projects" },
      { ...packet("monthly", "Generated"), id: "MR-MGS", scope: "MGS" },
    ];
    const daily = buildDailyReports(packets, [], ["Yanbu", "All projects"]);
    expect(daily.map((r) => r.scope).sort()).toEqual(["All projects", "Yanbu"]);
    const weekly = buildWeeklyReports(packets, [], ["Yanbu", "All projects"]);
    expect(weekly.map((r) => r.scope).sort()).toEqual(["All projects", "Yanbu"]);
    expect(buildDailyReports(packets, [], ["Yanbu"]).map((r) => r.scope)).toEqual(["Yanbu"]);
  });
  it("MGS-only access never sees All projects packs", () => {
    const packets: ReportPacket[] = [
      { ...packet("daily", "Generated"), id: "DR-ALL", scope: "All projects", generated_at: "2026-10-02" },
      { ...packet("daily", "Generated"), id: "DR-MGS", scope: "MGS", generated_at: "2026-10-02" },
      { ...packet("weekly", "Generated"), id: "WR-ALL", scope: "All projects" },
      { ...packet("weekly", "Generated"), id: "WR-MGS", scope: "MGS" },
      { ...packet("monthly", "Generated"), id: "MR-ALL", scope: "All projects" },
      { ...packet("monthly", "Generated"), id: "MR-MGS", scope: "MGS" },
    ];
    expect(buildDailyReports(packets, [], ["MGS"]).map((r) => r.scope)).toEqual(["MGS"]);
    expect(buildWeeklyReports(packets, [], ["MGS"]).map((r) => r.scope)).toEqual(["MGS"]);
    expect(buildMonthlyReports(packets, [], ["MGS"]).map((r) => r.scope)).toEqual(["MGS"]);
  });
});
