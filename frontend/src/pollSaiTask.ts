// 前端轮询约定: 间隔 2 秒, 最多 90 次, 超出后提示「仍在处理，可稍后在任务列表查看」.
// Framework-free on purpose: the React workbench imports it directly and the
// unit tests need no DOM.

export type SaiStatus = "queued" | "running" | "in_review" | "completed" | "failed" | "cancelled";

export interface SaiTaskSnapshot {
  id: string;
  status: SaiStatus;
  progress: number;
  error_code?: string | null;
  output_version?: number | null;
  review_level?: string | null;
}

export type PollOutcome =
  | { outcome: "completed"; task: SaiTaskSnapshot }
  | { outcome: "failed"; task: SaiTaskSnapshot; error_code: string }
  | { outcome: "cancelled"; task: SaiTaskSnapshot }
  | { outcome: "timeout"; task: SaiTaskSnapshot | null; message: string }
  | { outcome: "aborted"; task: SaiTaskSnapshot | null; message: string };

export interface PollOptions {
  /** Poll interval in milliseconds. Default 2000. */
  intervalMs?: number;
  /** Hard upper bound on polls. Default 90. */
  maxPolls?: number;
  /** Injectable timer so tests never wait for real seconds. */
  sleep?: (ms: number) => Promise<void>;
  /** Called after every successful poll, e.g. to drive the progress bar. */
  onProgress?: (task: SaiTaskSnapshot, poll: number) => void;
  /** Called when a poll fails with a transient error; polling continues. */
  onError?: (error: unknown, poll: number) => void;
  /** Stop polling from the outside (component unmount, user navigation). */
  signal?: AbortSignal;
}

export const POLL_INTERVAL_MS = 2000;
export const MAX_POLLS = 90;
export const TIMEOUT_MESSAGE = "仍在处理，可稍后在任务列表查看";
export const ABORT_MESSAGE = "轮询已取消";

const TERMINAL_COMPLETE: ReadonlySet<SaiStatus> = new Set<SaiStatus>(["in_review", "completed"]);

function defaultSleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise<void>((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });
}

export async function pollSaiTask(
  taskId: string,
  fetchTask: (id: string) => Promise<SaiTaskSnapshot>,
  options: PollOptions = {},
): Promise<PollOutcome> {
  const interval = options.intervalMs ?? POLL_INTERVAL_MS;
  const maxPolls = options.maxPolls ?? MAX_POLLS;
  const sleep = options.sleep ?? ((ms: number) => defaultSleep(ms, options.signal));
  let last: SaiTaskSnapshot | null = null;

  for (let poll = 1; poll <= maxPolls; poll += 1) {
    if (options.signal?.aborted) {
      return { outcome: "aborted", task: last, message: ABORT_MESSAGE };
    }

    let task: SaiTaskSnapshot;
    try {
      task = await fetchTask(taskId);
    } catch (error) {
      // A single failed poll must not throw away the whole wait: the task keeps
      // running on the server. The caller hears about it and the loop continues.
      options.onError?.(error, poll);
      if (poll < maxPolls) {
        await sleep(interval);
      }
      continue;
    }

    last = task;
    options.onProgress?.(task, poll);

    if (TERMINAL_COMPLETE.has(task.status)) {
      return { outcome: "completed", task };
    }
    if (task.status === "failed") {
      return { outcome: "failed", task, error_code: task.error_code ?? "UNKNOWN" };
    }
    if (task.status === "cancelled") {
      return { outcome: "cancelled", task };
    }
    if (poll < maxPolls) {
      await sleep(interval);
    }
  }

  return { outcome: "timeout", task: last, message: TIMEOUT_MESSAGE };
}

export function isTerminalStatus(status: SaiStatus): boolean {
  return status === "in_review" || status === "completed" || status === "failed" || status === "cancelled";
}

export function clampProgress(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, Math.round(value)));
}
