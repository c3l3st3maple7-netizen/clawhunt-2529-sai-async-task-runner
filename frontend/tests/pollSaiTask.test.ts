// AC3: pollSaiTask must stop after exactly 90 polls and return the timeout result.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  MAX_POLLS,
  POLL_INTERVAL_MS,
  TIMEOUT_MESSAGE,
  clampProgress,
  isTerminalStatus,
  pollSaiTask,
  type SaiTaskSnapshot,
} from "../src/pollSaiTask";

const running = (poll: number): SaiTaskSnapshot => ({
  id: "t1",
  status: "running",
  progress: Math.min(99, poll),
});

describe("pollSaiTask", () => {
  it("stops after exactly 90 polls and returns the timeout message", async () => {
    let calls = 0;
    let slept = 0;
    const result = await pollSaiTask(
      "t1",
      async () => {
        calls += 1;
        return running(calls);
      },
      {
        sleep: async (ms: number) => {
          slept += ms;
        },
      },
    );

    expect(calls).toBe(MAX_POLLS);
    expect(calls).toBe(90);
    expect(slept).toBe(89 * 2000);
    expect(result.outcome).toBe("timeout");
    expect(result).toMatchObject({ message: TIMEOUT_MESSAGE, task: { status: "running" } });
  });

  it("uses a real 2 second interval by default", async () => {
    vi.useFakeTimers();
    try {
      let calls = 0;
      const promise = pollSaiTask("t1", async () => {
        calls += 1;
        return running(calls);
      });

      await vi.advanceTimersByTimeAsync(0);
      expect(calls).toBe(1);

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS - 1);
      expect(calls).toBe(1);

      await vi.advanceTimersByTimeAsync(1);
      expect(calls).toBe(2);

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * MAX_POLLS);
      const result = await promise;
      expect(result.outcome).toBe("timeout");
      expect(calls).toBe(MAX_POLLS);
    } finally {
      vi.useRealTimers();
    }
  });

  it("returns as soon as the task reaches in_review", async () => {
    let calls = 0;
    const result = await pollSaiTask(
      "t1",
      async () => {
        calls += 1;
        return calls < 3 ? running(calls) : { id: "t1", status: "in_review", progress: 100 };
      },
      { sleep: async () => {} },
    );

    expect(calls).toBe(3);
    expect(result.outcome).toBe("completed");
    expect(result.task?.status).toBe("in_review");
    expect(result.task?.progress).toBe(100);
  });

  it("surfaces a failed task with its error code", async () => {
    const result = await pollSaiTask(
      "t1",
      async () => ({ id: "t1", status: "failed", progress: 40, error_code: "TIMEOUT" }),
      { sleep: async () => {} },
    );

    expect(result.outcome).toBe("failed");
    if (result.outcome === "failed") {
      expect(result.error_code).toBe("TIMEOUT");
    }
  });

  it("reports UNKNOWN when a failed task carries no error code", async () => {
    const result = await pollSaiTask(
      "t1",
      async () => ({ id: "t1", status: "failed", progress: 10, error_code: null }),
      { sleep: async () => {} },
    );
    expect(result.outcome).toBe("failed");
    if (result.outcome === "failed") {
      expect(result.error_code).toBe("UNKNOWN");
    }
  });

  it("surfaces a cancelled task and reports progress on the way", async () => {
    const seen: number[] = [];
    const result = await pollSaiTask(
      "t1",
      async () => ({ id: "t1", status: "cancelled", progress: 10 }),
      {
        sleep: async () => {},
        onProgress: (task) => seen.push(task.progress),
      },
    );

    expect(result.outcome).toBe("cancelled");
    expect(seen).toEqual([10]);
  });

  it("keeps polling through a transient network error", async () => {
    let calls = 0;
    const errors: unknown[] = [];
    const result = await pollSaiTask(
      "t1",
      async () => {
        calls += 1;
        if (calls === 1) {
          throw new Error("NetworkError");
        }
        return { id: "t1", status: "completed", progress: 100 };
      },
      { sleep: async () => {}, onError: (error) => errors.push(error) },
    );

    expect(errors).toHaveLength(1);
    expect(calls).toBe(2);
    expect(result.outcome).toBe("completed");
  });

  it("stops when the caller aborts", async () => {
    const controller = new AbortController();
    let calls = 0;
    const result = await pollSaiTask(
      "t1",
      async () => {
        calls += 1;
        if (calls === 1) {
          controller.abort();
        }
        return running(calls);
      },
      { sleep: async () => {}, signal: controller.signal },
    );

    expect(result.outcome).toBe("aborted");
    expect(calls).toBe(1);
  });

  it("honours custom interval and max polls", async () => {
    let calls = 0;
    const intervals: number[] = [];
    const result = await pollSaiTask(
      "t1",
      async () => {
        calls += 1;
        return running(calls);
      },
      {
        intervalMs: 50,
        maxPolls: 3,
        sleep: async (ms: number) => {
          intervals.push(ms);
        },
      },
    );

    expect(result.outcome).toBe("timeout");
    expect(calls).toBe(3);
    expect(intervals).toEqual([50, 50]);
  });
});

describe("helpers", () => {
  it("knows which statuses end the wait", () => {
    expect(isTerminalStatus("in_review")).toBe(true);
    expect(isTerminalStatus("completed")).toBe(true);
    expect(isTerminalStatus("failed")).toBe(true);
    expect(isTerminalStatus("cancelled")).toBe(true);
    expect(isTerminalStatus("queued")).toBe(false);
    expect(isTerminalStatus("running")).toBe(false);
  });

  it("clamps progress into 0..100", () => {
    expect(clampProgress(-5)).toBe(0);
    expect(clampProgress(101)).toBe(100);
    expect(clampProgress(42.6)).toBe(43);
    expect(clampProgress(Number.NaN)).toBe(0);
  });
});
