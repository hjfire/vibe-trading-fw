import { authHeaders } from "@/lib/apiAuth";
import { fetchWithTimeout } from "@/lib/apiTransport";
import type { KLineData, Period, PeriodType } from "klinecharts";
import { isCustomSpec, specMs, specPeriodShape } from "./customInterval";

/** Thin client for the chart's bar feed. Kept in its own module (not the
 *  upstream `api.ts`) so daily upstream syncs never conflict.
 *
 *  It speaks the TradingView **UDF** protocol (`/api/udf/history`), which is why
 *  the translation layer below exists: the page thinks in KLineChart's units
 *  (epoch **milliseconds**, `interval=1m`, row-wise bars) and the protocol
 *  thinks in its own (epoch **seconds**, `resolution=1`, column-wise arrays).
 *  Both ends of that difference have bitten charts before — a seconds/ms mixup
 *  puts the axis at 1970 — so the conversion is done in this one function and
 *  nowhere else in the codebase. `agent/src/api/udf_routes.py` serves the same
 *  bars as the old `/market/kline` route (it calls `_kline_sync` directly);
 *  only the wire format changed, which is what makes the switch safe.
 */

export type IntervalKey = "1m" | "5m" | "15m" | "30m" | "60m" | "1D" | "1W" | "1M";

/** 周期串的拼写域。类型底层就是 `string`，不做穷举；目录里真会出现的两族＝八档内置 ∪ `isCustomSpec` 认可的串。 */
export type AnyInterval = string;

export const INTERVALS: { label: string; key: IntervalKey }[] = [
  { label: "1分", key: "1m" },
  { label: "5分", key: "5m" },
  { label: "15分", key: "15m" },
  { label: "30分", key: "30m" },
  { label: "60分", key: "60m" },
  { label: "日线", key: "1D" },
  { label: "周线", key: "1W" },
  { label: "月线", key: "1M" },
];

/** 这枚串是不是那八档内置之一。守卫从 `INTERVALS` 那张建表派生，不在这里再抄
 *  一遍八枚串——本仓已经有 `INTERVALS`／`INTERVAL_MS`／`RESOLUTION_BY_INTERVAL`／
 *  `customInterval.BUILTIN_SPECS` 四份内置表，第五份就是下一次漂移。放在
 *  `INTERVALS` 之后是因为 `const` 初始化按求值顺序跑。 */
export function isBuiltinInterval(value: string): value is IntervalKey {
  return INTERVALS.some((item) => item.key === value);
}

/**
 * Daily-and-coarser periods, and what KLineChart calls each of them.
 *
 * One table for both directions of the translation on purpose (local custom ㉜):
 * the key -> period mapping sat in the chart page and the period -> key mapping
 * in this file, which is precisely how a third coarse button could end up
 * drawing weekly candles while asking the backend for daily bars. 项目档案.md
 * entry 46 is the same story told about one rule spelled four times.
 *
 * The server builds `1W`/`1M` by folding its own daily bars (see
 * `_AGG_DAILY_PER_BAR` in market_routes.py), so nothing here depends on a source
 * that speaks "weekly" — and nothing does, which is why coverage is every symbol
 * the daily button covers.
 */
const CALENDAR_PERIODS: { key: IntervalKey; type: PeriodType }[] = [
  { key: "1D", type: "day" },
  { key: "1W", type: "week" },
  { key: "1M", type: "month" },
];

/** Daily-or-coarser: these need no intraday source, so every symbol can show them.
 *
 *  内置那一半仍然查 `CALENDAR_PERIODS`；自定义那一半查不了表——那张表只有八枚内置
 *  键，它答不出「`2D` 算不算日历道」。判据只能落在单位上：`D`／`W`／`M` 都是服务端
 *  从同一份日线答案折出来的（`interval_spec` 的折叠基档），不需要第二份分钟源；
 *  `m` 要。坏串（`specPeriodShape` 给 null）不许自称日历道，否则它就绕过了分钟源这道门。 */
export function isCalendarInterval(key: AnyInterval): boolean {
  if (isBuiltinInterval(key)) return CALENDAR_PERIODS.some((c) => c.key === key);
  const shape = specPeriodShape(key);
  return shape !== null && shape.type !== "minute";
}

/** The period object `chart.setPeriod` wants for a toolbar key.
 *
 *  内置走旧逻辑（日历查表、分钟取 `parseInt`），自定义走 `specPeriodShape`——表里
 *  没有 `2D` 这一行，也就没有可查的东西。坏串退回 `{type:"day",span:1}`，与本文件
 *  既有的「degrade to the one period every instrument can serve」同调。 */
export function intervalToPeriod(key: AnyInterval): Period {
  const calendar = CALENDAR_PERIODS.find((c) => c.key === key);
  if (calendar) return { type: calendar.type, span: 1 };
  if (isBuiltinInterval(key)) return { type: "minute", span: parseInt(key, 10) };
  const shape = specPeriodShape(key);
  if (shape) return shape;
  return { type: "day", span: 1 };
}

export interface KlineResponse {
  status: string;
  symbol: string;
  interval: string;
  source: string;
  bars: KLineData[];
  /** ISO day of the newest bar, exchange calendar. Only with `session=latest`. */
  session_date?: string;
  /** Close of the session before the one returned, or null when the fetch
   *  window did not reach back that far. Only with `session=latest`. */
  prev_close?: number | null;
  error?: string;
}

/** UDF spellings of this page's interval keys (`/config.supported_resolutions`).
 *  The protocol names intraday bars by bare minutes and calendar bars by a unit
 *  letter, so the table is the whole translation — no string munging, because
 *  munging is how `1M` (monthly) becomes `1m` (one minute). */
export const RESOLUTION_BY_INTERVAL: Record<IntervalKey, string> = {
  "1m": "1",
  "5m": "5",
  "15m": "15",
  "30m": "30",
  "60m": "60",
  "1D": "D",
  "1W": "W",
  "1M": "M",
};

/** Every chart in this app asks for 前复权, so a rule written about the screen
 *  has to say the same word; `close` is only the same number on the same basis. */
export const DEFAULT_ADJUST = "qfq" as const;

/**
 * Millisecond span of each toolbar period. Monthly is a 30-day block, matching
 * `periodStringFromMs`/`tfToMs` in `pineResample` so the two ends of the
 * period<->ms mapping agree on what "M" costs.
 */
export const INTERVAL_MS: Record<IntervalKey, number> = {
  "1m": 60_000,
  "5m": 300_000,
  "15m": 900_000,
  "30m": 1_800_000,
  "60m": 3_600_000,
  "1D": 86_400_000,
  "1W": 604_800_000,
  "1M": 30 * 86_400_000,
};

/** 内置查表；自定义串的 market 拼写同时就是 UDF resolution（`2D`／`120m`／`3W`
 *  都被服务端 `parse_resolution` 认），所以这里没有字符串 munging——`1M`（月）
 *  被 lower 成 `1m`（一分钟）就是这条线上的旧事故。 */
export function resolutionOf(interval: AnyInterval): string {
  return isBuiltinInterval(interval) ? RESOLUTION_BY_INTERVAL[interval] : interval;
}

/** 内置查 `INTERVAL_MS`；自定义档不在那张表里（表只有八枚键），所以只能算：
 *  `specMs` 按单位换算，坏串退回日线那一档的跨度。 */
export function intervalMsOf(interval: AnyInterval): number {
  if (isBuiltinInterval(interval)) return INTERVAL_MS[interval];
  return specMs(interval) ?? INTERVAL_MS["1D"];
}

/** 会话与 URL 里读出来的串都要过这道门：文法坏串与跨度越界串都退 `1D`，不静默带着它去取数（越界那半判在 `isCustomSpec`）。 */
export function normalizeInterval(value: unknown): AnyInterval {
  if (typeof value !== "string") return "1D";
  return isBuiltinInterval(value) || isCustomSpec(value) ? value : "1D";
}

/**
 * Pick a supported period strictly finer than the chart's own, to back
 * `request.security_lower_tf`. The runtime cannot synthesize sub-bar detail
 * from coarse candles, so a producer has to fetch a lower series on its own —
 * and only a period this page can actually request is useful (Phase 5b MTF.4's
 * "有则传" injection channel stays honest: it is fed only what we can really get).
 *
 * When the script named a timeframe (`requestedMs`, from `tfToMs`), choose the
 * supported key nearest it that is still finer than the chart; otherwise fall
 * back to the finest period. Returns `null` when the chart is already the
 * finest we can load (a 1-minute chart has no lower sub-bar here) or when the
 * request is not actually a lower timeframe — the caller then passes no
 * `lowerBars`, and the builtin degrades to an empty array as before.
 */
export function pickLowerInterval(
  chartKey: IntervalKey,
  requestedMs?: number,
): IntervalKey | null {
  const chartMs = INTERVAL_MS[chartKey];
  const finer = (Object.keys(INTERVAL_MS) as IntervalKey[])
    .filter((k) => INTERVAL_MS[k] < chartMs)
    .sort((a, b) => INTERVAL_MS[a] - INTERVAL_MS[b]);
  if (finer.length === 0) return null;
  if (requestedMs !== undefined && Number.isFinite(requestedMs)) {
    if (requestedMs >= chartMs) return null; // not lower than the chart after all
    let best = finer[0];
    let bestErr = Math.abs(INTERVAL_MS[best] - requestedMs);
    for (const k of finer) {
      const err = Math.abs(INTERVAL_MS[k] - requestedMs);
      if (err < bestErr) {
        best = k;
        bestErr = err;
      }
    }
    return best;
  }
  return finer[0]; // finest available
}

/** The columnar part of a `/history` answer, protocol-shaped. */
export interface UdfHistoryColumns {
  /** Bar times, unix **seconds** — the protocol's unit, not the page's. */
  t?: number[];
  o?: number[];
  h?: number[];
  l?: number[];
  c?: number[];
  v?: number[];
}

/** One `/api/udf/history` answer, in the protocol's own shape. */
export interface UdfHistoryResponse extends UdfHistoryColumns {
  s: "ok" | "error" | "no_data" | string;
  errmsg?: string;
  /** Only with `s: "no_data"`: seconds of the newest bar further back. */
  nextTime?: number;
  session_date?: string;
  prev_close?: number | null;
  source?: string;
}

/** Columnar UDF arrays -> KLineChart's row-wise bars, seconds -> milliseconds. */
export function columnsToBars(data: UdfHistoryColumns): KLineData[] {
  const times = data.t ?? [];
  const at = (column?: number[]) => column ?? [];
  return times.map((sec, i) => ({
    timestamp: sec * 1000,
    open: at(data.o)[i] ?? 0,
    high: at(data.h)[i] ?? 0,
    low: at(data.l)[i] ?? 0,
    close: at(data.c)[i] ?? 0,
    volume: at(data.v)[i] ?? 0,
  }));
}

export interface QuoteRow {
  symbol: string;
  ok: boolean;
  last?: number;
  change_pct?: number;
  timestamp?: number;
  error?: string;
}

/** Map a KLineChart Period back to the backend interval string. */
export function periodToInterval(period: Period): AnyInterval {
  const calendar = CALENDAR_PERIODS.find((c) => c.type === period.type);
  if (calendar) {
    // 倍数得跟着进串：`span === 1` 拼回去恰好是表里那枚内置键（`1D`／`1W`／`1M`），
    // 而 `2W` 这种档位表里根本没有 ⇒ 这一支只能是拼串，不是查表。
    return `${period.span}${calendar.key.slice(1)}`;
  }
  if (period.type !== "minute") {
    // `second` / `hour` / `year` have no button on this page. Degrade to the one
    // period every instrument can serve rather than reading `span: 1` off a
    // yearly period and fetching 1-minute bars for it.
    return "1D";
  }
  const map: Record<number, IntervalKey> = { 1: "1m", 5: "5m", 15: "15m", 30: "30m", 60: "60m" };
  // 分钟侧只有一条 `??` 出口：表里那五枚的拼写一个字节都不动，不在表里的（含 `span > 60`
  // 的倍数档 `120m`，`map` 最大那枚键就是 `60`）由它按 market 的拼法拼出来，不是查表。
  return map[period.span] ?? `${period.span}m`;
}

/**
 * Fetch one page of bars over the UDF protocol.
 *
 * The signature is the old `/market/kline` one on purpose: the chart page, the
 * screener and four page tests all speak `interval` / `before` / `count` /
 * `bars`, and the only thing that changed is the wire. `before` (epoch ms,
 * strictly older) becomes `to` (epoch s, not inclusive); `count` becomes
 * `countback`, which the protocol defines as beating `from` — so paging stays a
 * single unambiguous request shape instead of a window the server might read
 * differently.
 *
 * `no_data` is not an error and not an empty page: it is "nothing in this
 * window, the nearest bar further back is at `nextTime`". Callers already treat
 * an empty `bars` as "stop paging", so it collapses here rather than inventing
 * a fourth status for one caller to re-expand.
 */
export async function fetchKline(params: {
  symbol: string;
  interval: AnyInterval;
  count?: number;
  adjust?: "none" | "qfq" | "hfq";
  before?: number | null;
  /** "latest" narrows a minute interval to its newest trading session and
   *  answers `session_date` + `prev_close` (the 分时 view). */
  session?: "" | "latest";
  signal?: AbortSignal;
}): Promise<KlineResponse> {
  const q = new URLSearchParams();
  q.set("symbol", params.symbol);
  q.set("resolution", resolutionOf(params.interval));
  q.set("countback", String(params.count ?? 500));
  q.set("adjust", params.adjust ?? DEFAULT_ADJUST);
  if (params.before) q.set("to", String(Math.floor(params.before / 1000)));
  if (params.session) q.set("session", params.session);
  const { ok, status, body } = await fetchWithTimeout(
    `/api/udf/history?${q.toString()}`,
    { headers: authHeaders(), signal: params.signal },
    async (res) => ({
      ok: res.ok,
      status: res.status,
      body: (await res.json().catch(() => ({}))) as Partial<UdfHistoryResponse> & { detail?: string },
    }),
  );
  if (!ok) {
    throw new Error(body.errmsg || body.detail || `HTTP ${status}`);
  }
  if (body.s === "error") {
    // The protocol answers a broken request with HTTP 200 and `s: "error"`, so
    // the status code cannot be the only failure check here — and the message
    // is the data route's own ("sina minute bars have no path for 0700.HK…"),
    // which is the difference between the user restarting OpenD and hunting a
    // network problem that does not exist.
    throw new Error(body.errmsg || "history failed");
  }
  const bars = body.s === "ok" ? columnsToBars(body) : [];
  return {
    status: body.s ?? "ok",
    symbol: params.symbol,
    interval: params.interval,
    source: body.source ?? "",
    bars,
    // Both keys are only ever present on a `session=latest` answer, and
    // `prev_close: null` is that case's honest "I could not see yesterday" —
    // normalising a missing number to 0 here would print +0.00%.
    session_date: typeof body.session_date === "string" && body.session_date ? body.session_date : undefined,
    prev_close: typeof body.prev_close === "number" && Number.isFinite(body.prev_close) ? body.prev_close : null,
  };
}

/** Batch quotes for the watchlist (GET /market/quote). Per-symbol failures
 *  arrive as in-row ok=false entries, never as a thrown error. */
export async function fetchQuotes(symbols: string[]): Promise<QuoteRow[]> {
  const q = new URLSearchParams();
  q.set("symbols", symbols.join(","));
  const { ok, status, body } = await fetchWithTimeout(
    `/market/quote?${q.toString()}`,
    { headers: authHeaders() },
    async (res) => ({
      ok: res.ok,
      status: res.status,
      body: (await res.json().catch(() => ({}))) as { quotes?: QuoteRow[]; error?: string; detail?: string },
    }),
  );
  if (!ok) {
    throw new Error(body.error || body.detail || `HTTP ${status}`);
  }
  return Array.isArray(body.quotes) ? body.quotes : [];
}
