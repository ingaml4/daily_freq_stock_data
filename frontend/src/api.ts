export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export function safeNext(value: unknown): string {
  const text = typeof value === "string" ? value : "";
  if (
    !text.startsWith("/") ||
    text.startsWith("//") ||
    text.includes("\\") ||
    /[\u0000-\u001f]/.test(text)
  ) {
    return "/signals/vol_spike";
  }
  try {
    const target = new URL(text, window.location.origin);
    return target.origin === window.location.origin &&
      target.pathname !== "/login"
      ? target.pathname + target.search + target.hash
      : "/signals/vol_spike";
  } catch {
    return "/signals/vol_spike";
  }
}

export async function requestJson<T>(
  path: string,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(path, {
    credentials: "same-origin",
    signal,
    headers: { Accept: "application/json" },
  });
  if (response.status === 401 && window.location.pathname !== "/login") {
    const next = window.location.pathname + window.location.search;
    window.location.assign("/login?next=" + encodeURIComponent(next));
    throw new ApiError("登录已过期，请重新登录", 401);
  }
  if (!response.ok) {
    const data = (await response.json().catch(() => null)) as {
      error?: string;
    } | null;
    throw new ApiError(
      data?.error || `请求失败（${response.status}）`,
      response.status,
    );
  }
  return response.json() as Promise<T>;
}

export function getJson<T>(
  path: string,
  params?: Record<string, string | number | undefined>,
  signal?: AbortSignal,
): Promise<T> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value !== undefined && value !== "") query.set(key, String(value));
  }
  return requestJson<T>(
    path + (query.size ? "?" + query.toString() : ""),
    signal,
  );
}

export interface LimitBoardSource {
  kind: string;
  code: string;
  source: string;
  observed_at: string | null;
}

export interface LimitBoardStock {
  secid: string;
  symbol: string;
  code: string;
  name: string;
  xueqiu_url: string;
  close: number | null;
  limit_price: number | null;
  seal_amount_yuan: number | null;
  seal_amount_observed_at: string | null;
  streak: number | null;
  streak_lower_bound: number;
  source_streak: number | null;
  verified_streak: number | null;
  streak_method: string;
  reason: string | null;
  themes: { key: string; name: string; sources: LimitBoardSource[] }[];
}

export interface LimitBoardTheme {
  key: string;
  name: string;
  count: number;
  first_board: number;
  relay: number;
  unknown_streak: number;
  highest_board: number | null;
  seal_amount_yuan: number | null;
  seal_amount_known_yuan: number | null;
  seal_amount_known_count: number;
  seal_amount_missing_count: number;
  highest_seal_anchor: LimitBoardStock | null;
  anchors: LimitBoardStock[];
  strength: { kind: string; label: string; evidence: string[] };
  sources: LimitBoardSource[];
  previous: { status: string; date: string; promoted: number | null; dropped: number | null } | null;
}

export interface LimitBoardData {
  schema_version: string;
  date: string | null;
  dates: string[];
  status: "ready" | "degraded" | "waiting";
  generated_at: string | null;
  publication_ready: boolean;
  coverage: {
    market_scope: string;
    expected: number | null;
    observed: number;
    permission_excluded: number;
    unsupported_excluded: number;
    eligible: number;
    classified: number;
    unknown: number;
    complete: boolean;
    calendar_verified: boolean;
    broken_pool_verified: boolean;
    source: string | null;
    observed_at: string | null;
    history_start: string | null;
    history_end: string | null;
  } | null;
  counts: { sealed: number; touched_not_sealed: number; unknown_streak: number; unattributed: number };
  ladders: { height: number; count: number; stocks: LimitBoardStock[] }[];
  unknown_streak: LimitBoardStock[];
  touched_not_sealed: LimitBoardStock[];
  unknown: LimitBoardStock[];
  themes: LimitBoardTheme[];
  previous: { date: string | null; status: string; promoted: LimitBoardStock[]; dropped: LimitBoardStock[]; reason: string | null } | null;
  gaps: string[];
  notes: string[];
  latest_available_date: string | null;
  publication: { state: string; generated_at: string | null };
}
