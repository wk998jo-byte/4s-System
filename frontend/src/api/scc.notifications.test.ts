import { afterEach, describe, expect, it, vi } from "vitest";

const session = vi.hoisted(() => ({ token: "token-a" }));

vi.mock("../auth/session", () => ({
  getToken: () => session.token,
  getMediaToken: () => "media",
  setMediaToken: () => undefined,
}));

import { fetchOverdueNotifications } from "./scc";

describe("fetchOverdueNotifications", () => {
  afterEach(() => {
    session.token = "token-a";
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("shares one in-flight notification request", async () => {
    let calls = 0;
    let release: (value: unknown) => void = () => undefined;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        calls += 1;
        await gate;
        return {
          ok: true,
          status: 200,
          json: async () => ({ items: [], counts: { all: 0, esc: 0, over: 0, soon: 0 } }),
        };
      }),
    );

    const first = fetchOverdueNotifications();
    const second = fetchOverdueNotifications();
    release(undefined);
    await Promise.all([first, second]);
    expect(calls).toBe(1);
  });

  it("loads again after a change while a request is in flight", async () => {
    let calls = 0;
    let release: (value: unknown) => void = () => undefined;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        calls += 1;
        if (calls === 1) await gate;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            items: [],
            counts: { all: calls, esc: 0, over: 0, soon: 0 },
          }),
        };
      }),
    );

    const first = fetchOverdueNotifications();
    const fresh = fetchOverdueNotifications({ fresh: true });
    release(undefined);
    const [, latest] = await Promise.all([first, fresh]);
    expect(calls).toBe(2);
    expect(latest.counts.all).toBe(2);
  });

  it("does not share an in-flight notification read after the session token changes", async () => {
    let calls = 0;
    const auths: string[] = [];
    let release: (value: unknown) => void = () => undefined;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: { headers?: Record<string, string> }) => {
        calls += 1;
        const auth = init?.headers?.Authorization || "";
        auths.push(auth);
        if (auth.includes("token-a")) await gate;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            items: [{ id: auth }],
            counts: { all: auth.includes("token-b") ? 2 : 1, esc: 0, over: 0, soon: 0 },
          }),
        };
      }),
    );

    session.token = "token-a";
    const first = fetchOverdueNotifications();
    await Promise.resolve();
    session.token = "token-b";
    const second = fetchOverdueNotifications();
    release(undefined);
    const [previous, next] = await Promise.all([first, second]);
    expect(calls).toBe(2);
    expect(auths.some((value) => value.includes("token-a"))).toBe(true);
    expect(auths.some((value) => value.includes("token-b"))).toBe(true);
    expect(previous.counts.all).toBe(1);
    expect(next.counts.all).toBe(2);
    expect(next.items[0]?.id).toContain("token-b");
  });
});
