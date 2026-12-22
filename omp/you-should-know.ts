import { spawn } from "node:child_process";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type {
	ExtensionAPI,
	ExtensionCommandContext,
	ExtensionContext,
	ExtensionOverlayHandle,
	ExtensionRows,
} from "@oh-my-pi/pi-coding-agent";

export const WIDGET_KEY = "you-should-know";
export const STATE_ENTRY_TYPE = "com.iliaal.you-should-know.state";
export const BAND_OPTIONS_ROW = "1: Learn more   2: Knew this already   0: Dismiss";
export const DETAIL_OPTIONS_ROW = "1: Understood   2: Chat in main session   0: Dismiss   Esc: Back";
export const REVIEW_TIMEOUT_MS = 120_000;
export const INTERACTIVE_TIMEOUT_MS = 10_000;

const MUTE_PROMPTS = new Set(["ysk off", "ysk on", "ysk off project", "ysk on project"]);
const MAX_IGNORED = 8;
const MAX_TOOL_COUNT = 1000;
const SIDE_TURN_MAX_TOKENS = 8192;
const SIDE_TURN_REPLY_MAX_BYTES = 65_536;
const MAX_SIDE_TURN_ATTEMPTS = 4;
const MAX_MODEL_CHANGE_RETRIES = 2;
const DEFAULT_MAX_CONTEXT_BYTES = 960_000;
const USAGE_MESSAGE =
	"Usage: /ysk status [--cwd PATH] [--limit N] [--skipped] | notes [--all] [--cwd PATH] | off [project] | on [project]";
const GRAPHEMES = new Intl.Segmenter(undefined, { granularity: "grapheme" });
// omp cuts rows wider than the view and draws a tab as 3 cells, which Bun.stringWidth counts as 0.
const TAB_SPACES = "   ";
const DEFAULT_SCRIPT_PATH = path.resolve(
	path.dirname(fileURLToPath(import.meta.url)),
	"..",
	"scripts",
	"you_should_know.py",
);

export interface ActiveNote {
	id: string;
	topic: string;
	summary: string;
	expanded: boolean;
}
interface NoteDetail {
	id: string;
	summary: string;
	explanation: string;
	evidence: string[];
}
export interface ChildRequest {
	command: string;
	args: string[];
	stdin?: string;
	cwd?: string;
	timeoutMs: number;
	setTimeout: (callback: () => void, ms: number) => unknown;
	clearTimer: (handle: unknown) => void;
	onLine?: (line: string, send: (data: string) => void) => boolean;
	onAbort?: () => void;
}
export interface ChildResult {
	exitCode: number | null;
	stdout: string;
	stderr: string;
	timedOut: boolean;
	killed: boolean;
}
export interface RunningChild {
	promise: Promise<ChildResult>;
	kill(): void;
}
export type ChildRunner = (request: ChildRequest) => RunningChild;
export interface ExtensionOptions {
	runChild?: ChildRunner;
	scriptPath?: string;
	pythonBin?: string;
}

type DetailChoice = "known" | "chat" | "dismissed" | "close";
interface QueuedReview {
	toolCount: number;
	stop: boolean;
	sessionId: string;
	transcriptPath: string;
	leafId: string;
	cwd: string;
}
interface BandKeyEvent {
	id: string;
	kind?: "press" | "repeat" | "release";
	afterPaste?: boolean;
}
interface SideTurnUsage { input?: number; cacheRead?: number; output?: number; }
interface SideTurnAssistantMessage { stopReason?: string; usage?: SideTurnUsage; }
interface SideTurnOptions {
	promptText: string;
	tools: false;
	minimizeEffort: boolean;
	maxTokens?: number;
	maxContextBytes: number;
	conversationKey: string;
	dedupeReply: false;
	replyMaxBytes: number;
	onUsage: (message: SideTurnAssistantMessage) => void;
	signal: AbortSignal;
}
interface SideTurnResult { replyText: string; assistantMessage?: SideTurnAssistantMessage; }
type HostContext = ExtensionContext & {
	runEphemeralTurn?: (options: SideTurnOptions) => Promise<SideTurnResult>;
	models?: { current?: () => { provider?: unknown; id?: unknown } | undefined };
};
interface HostReviewRequest {
	id: number;
	prompt: string;
	timeoutSeconds: number;
	maxContextBytes: number;
	backoff: Record<string, number>;
}
type HostReviewReply = Record<string, unknown>;
type RejectionKind = "unavailable" | "model_changed" | "max_tokens" | "tools_unsupported" | "context_limit" | "aborted" | "error";

export function normalizePrompt(text: string): string {
	return text.trim().toLowerCase().split(/\s+/).join(" ").replace(/[.!?]+$/, "");
}

export function sanitizeSingleLine(text: string): string {
	return text.replace(/[\x00-\x1f\x7f]+/g, " ").trim();
}

/** UTF-16 length of the longest run of whole graphemes from the start of `text` that fits in `cells`. */
function fitLength(text: string, cells: number): number {
	let used = 0;
	for (const { segment, index } of GRAPHEMES.segment(text)) {
		used += Bun.stringWidth(segment);
		if (used > cells) return index;
	}
	return text.length;
}

export function clipWidth(text: string, width: number): string {
	const limit = Math.floor(width);
	if (limit <= 0) return "";
	if (fitLength(text, limit) === text.length) return text;
	return text.slice(0, fitLength(text, limit - 1)) + "…";
}

function wrapText(text: string, width: number, prefix = ""): string[] {
	const limit = Math.max(1, Math.floor(width));
	const bodyWidth = Math.max(1, limit - prefix.length);
	const out: string[] = [];
	for (const rawLine of text.replace(/\r\n?/g, "\n").split("\n")) {
		const clean = rawLine.replace(/\t/g, TAB_SPACES).replace(/[\x00-\x1f\x7f]/g, " ");
		if (!clean.length) {
			out.push(clipWidth(prefix, limit));
			continue;
		}
		let start = 0;
		while (start < clean.length) {
			// When not even one grapheme fits, take the rest: clipWidth marks it with "…".
			let end = start + (fitLength(clean.slice(start), bodyWidth) || clean.length - start);
			if (end < clean.length) {
				const split = clean.lastIndexOf(" ", end);
				if (split > start) end = split;
			}
			out.push(clipWidth(prefix + clean.slice(start, end).trimEnd(), limit));
			start = end;
			while (start < clean.length && clean[start] === " ") start += 1;
		}
	}
	return out;
}

function parseCommandArgs(raw: string): string[] | null {
	const tokens: string[] = [];
	let current = "";
	let inToken = false;
	let quote: "'" | '"' | null = null;
	for (let i = 0; i < raw.length; i += 1) {
		const ch = raw[i]!;
		if (quote !== null) {
			if (ch === "\\" && quote === '"' && i + 1 < raw.length) current += raw[++i]!;
			else if (ch === quote) quote = null;
			else current += ch;
			continue;
		}
		if (ch === "'" || ch === '"') {
			quote = ch;
			inToken = true;
		} else if (ch === "\\" && i + 1 < raw.length) {
			current += raw[++i]!;
			inToken = true;
		} else if (/\s/.test(ch)) {
			if (inToken) {
				tokens.push(current);
				current = "";
				inToken = false;
			}
		} else {
			current += ch;
			inToken = true;
		}
	}
	if (quote !== null) return null;
	if (inToken) tokens.push(current);
	return tokens;
}

function parseYskCommand(raw: string): { kind: "engine"; argv: string[] } | { kind: "mute"; prompt: string } | null {
	const tokens = parseCommandArgs(raw);
	if (!tokens || tokens.length === 0) return null;
	const sub = tokens[0]!.toLowerCase();
	if (sub === "off" || sub === "on") {
		if (tokens.length === 1) return { kind: "mute", prompt: `ysk ${sub}` };
		if (tokens.length === 2 && tokens[1]!.toLowerCase() === "project") {
			return { kind: "mute", prompt: `ysk ${sub} project` };
		}
		return null;
	}
	if (sub !== "status" && sub !== "notes") return null;
	const argv = [sub];
	for (let i = 1; i < tokens.length; i += 1) {
		const token = tokens[i]!;
		if (sub === "status" && token === "--skipped") argv.push("--skipped");
		else if (sub === "notes" && token === "--all") argv.push("--all");
		else if (token === "--cwd" && i + 1 < tokens.length && tokens[i + 1]) argv.push("--cwd", tokens[++i]!);
		else if (sub === "status" && token === "--limit" && i + 1 < tokens.length && /^[1-9]\d*$/.test(tokens[i + 1]!)) {
			argv.push("--limit", tokens[++i]!);
		} else return null;
	}
	return { kind: "engine", argv };
}

export function defaultChildRunner(request: ChildRequest): RunningChild {
	let timedOut = false;
	let killed = false;
	let settled = false;
	let timeoutTimer: unknown;
	let forceKillTimer: unknown;
	const child = spawn(request.command, request.args, {
		cwd: request.cwd,
		stdio: ["pipe", "pipe", "pipe"],
		env: process.env,
	});
	let stdout = "";
	let stderr = "";
	let lineBuf = "";
	child.stdout?.setEncoding("utf8");
	child.stderr?.setEncoding("utf8");
	const send = (data: string): void => {
		if (settled || killed) return;
		try { child.stdin?.write(data); } catch {}
	};
	const dispatchLine = (line: string, hadNewline: boolean): void => {
		if (request.onLine?.(line, send)) return;
		stdout += hadNewline ? `${line}\n` : line;
	};
	if (request.onLine) {
		child.stdin?.on("error", () => {});
		child.stdout?.on("data", (chunk: string) => {
			lineBuf += chunk;
			let idx = lineBuf.indexOf("\n");
			while (idx !== -1) {
				const line = lineBuf.slice(0, idx);
				lineBuf = lineBuf.slice(idx + 1);
				dispatchLine(line, true);
				idx = lineBuf.indexOf("\n");
			}
		});
	} else {
		child.stdout?.on("data", (chunk: string) => { stdout += chunk; });
	}
	child.stderr?.on("data", (chunk: string) => { stderr += chunk; });

	const terminate = (fromTimeout = false) => {
		if (settled) return;
		if (!fromTimeout) killed = true;
		try { request.onAbort?.(); } catch {}
		try { child.stdin?.end(); } catch {}
		try { child.kill("SIGTERM"); } catch {}
		if (forceKillTimer === undefined) {
			forceKillTimer = request.setTimeout(() => {
				if (!settled) try { child.kill("SIGKILL"); } catch {}
			}, 1000);
		}
	};

	const promise = new Promise<ChildResult>(resolve => {
		const finish = (exitCode: number | null) => {
			if (settled) return;
			settled = true;
			if (request.onLine && lineBuf.length > 0) {
				const tail = lineBuf;
				lineBuf = "";
				dispatchLine(tail, false);
			}
			if (timeoutTimer !== undefined) request.clearTimer(timeoutTimer);
			if (forceKillTimer !== undefined) request.clearTimer(forceKillTimer);
			resolve({ exitCode, stdout, stderr, timedOut, killed });
		};
		timeoutTimer = request.setTimeout(() => {
			if (settled) return;
			timedOut = true;
			terminate(true);
		}, request.timeoutMs);
		child.on("error", err => {
			stderr = stderr ? `${stderr}\n${err.message}` : err.message;
			finish(127);
		});
		child.on("close", code => finish(code));
		try {
			if (request.stdin !== undefined) child.stdin?.write(request.stdin);
			if (!request.onLine) child.stdin?.end();
		} catch {}
	});
	return { promise, kill: () => terminate(false) };
}

function isActiveContext(ctx: ExtensionContext | ExtensionCommandContext | undefined): ctx is ExtensionContext {
	return Boolean(ctx && ctx.mode === "tui" && ctx.hasUI === true && ctx.ui?.composer && ctx.agent?.kind === "main");
}

function parseJsonObject(text: string): Record<string, unknown> | null {
	try {
		const parsed: unknown = JSON.parse(text);
		return parsed && typeof parsed === "object" && !Array.isArray(parsed)
			? (parsed as Record<string, unknown>)
			: null;
	} catch {
		return null;
	}
}

function isCleanReviewResult(result: ChildResult, parsed: Record<string, unknown> | null): boolean {
	return !result.timedOut && !result.killed && result.exitCode === 0 && parsed !== null && parsed.status !== "error";
}

function getLeafId(ctx: ExtensionContext): string | undefined {
	const branch = ctx.sessionManager?.getBranch?.();
	if (!Array.isArray(branch) || branch.length === 0) return undefined;
	const last = branch[branch.length - 1] as { id?: unknown } | undefined;
	return typeof last?.id === "string" && last.id.length > 0 ? last.id : undefined;
}

function readPersistedState(ctx: ExtensionContext): { ignoredInARow: number; skip: Set<string> } {
	const branch = ctx.sessionManager?.getBranch?.();
	if (!Array.isArray(branch)) return { ignoredInARow: 0, skip: new Set() };
	for (let i = branch.length - 1; i >= 0; i -= 1) {
		const entry = branch[i] as { type?: unknown; customType?: unknown; data?: unknown } | undefined;
		if (entry?.type !== "custom" || entry.customType !== STATE_ENTRY_TYPE) continue;
		const data = entry.data as { ignoredInARow?: unknown; skip?: unknown } | undefined;
		if (!data || typeof data !== "object") continue;
		const raw = data.ignoredInARow;
		const ignoredInARow =
			typeof raw === "number" && Number.isInteger(raw) ? Math.min(Math.max(0, raw), MAX_IGNORED) : 0;
		const skip = new Set<string>();
		if (Array.isArray(data.skip)) {
			for (const item of data.skip) {
				if (typeof item === "string" && item.length > 0) skip.add(item);
			}
		}
		return { ignoredInARow, skip };
	}
	return { ignoredInARow: 0, skip: new Set() };
}

function parseActiveNotes(obj: Record<string, unknown>): { notes: ActiveNote[]; notices: string[] } | null {
	if (!Array.isArray(obj.notes) || !Array.isArray(obj.notices)) return null;
	const notes: ActiveNote[] = [];
	for (const item of obj.notes) {
		if (!item || typeof item !== "object" || Array.isArray(item)) return null;
		const r = item as Record<string, unknown>;
		if (typeof r.id !== "string" || typeof r.topic !== "string" || typeof r.summary !== "string" || typeof r.expanded !== "boolean") {
			return null;
		}
		notes.push({ id: r.id, topic: r.topic, summary: r.summary, expanded: r.expanded });
	}
	if (!obj.notices.every(item => typeof item === "string")) return null;
	return { notes, notices: obj.notices as string[] };
}

function parseNoteDetail(obj: Record<string, unknown>): NoteDetail | null {
	if (
		typeof obj.id !== "string" ||
		typeof obj.summary !== "string" ||
		typeof obj.explanation !== "string" ||
		!Array.isArray(obj.evidence) ||
		!obj.evidence.every(item => typeof item === "string")
	) {
		return null;
	}
	return { id: obj.id, summary: obj.summary, explanation: obj.explanation, evidence: obj.evidence as string[] };
}

function readCurrentModel(ctx: ExtensionContext): string | undefined {
	const model = (ctx as HostContext).models?.current?.();
	if (!model || typeof model.provider !== "string" || typeof model.id !== "string") return undefined;
	const provider = model.provider.trim();
	const id = model.id.trim();
	return provider && id ? `${provider}/${id}` : undefined;
}

function parseReviewRequest(line: string): HostReviewRequest | null {
	const obj = parseJsonObject(line);
	if (!obj || obj.ysk !== "review_request") return null;
	const id = typeof obj.id === "number" && Number.isSafeInteger(obj.id) ? obj.id : 0;
	const prompt = typeof obj.prompt === "string" ? obj.prompt : "";
	const timeoutSeconds =
		typeof obj.timeout_seconds === "number" && Number.isFinite(obj.timeout_seconds) && obj.timeout_seconds > 0
			? obj.timeout_seconds
			: 90;
	const maxContextBytes =
		typeof obj.max_context_bytes === "number" &&
		Number.isSafeInteger(obj.max_context_bytes) &&
		obj.max_context_bytes > 0
			? obj.max_context_bytes
			: DEFAULT_MAX_CONTEXT_BYTES;
	const backoff: Record<string, number> = {};
	if (obj.backoff && typeof obj.backoff === "object" && !Array.isArray(obj.backoff)) {
		for (const [key, value] of Object.entries(obj.backoff as Record<string, unknown>)) {
			if (typeof value === "number" && Number.isFinite(value) && value > 0) backoff[key] = value;
		}
	}
	return { id, prompt, timeoutSeconds, maxContextBytes, backoff };
}

function classifySideTurnError(err: unknown, message: string): RejectionKind {
	if (message === "No active model on session" || /\bno active model\b/i.test(message)) return "unavailable";
	if (
		message === "Active model changed during ephemeral turn; retry." ||
		message === "Active session changed during ephemeral turn; retry."
	) {
		return "model_changed";
	}
	if (message.includes("does not support maxTokens") || message.includes("cannot preserve maxTokens")) {
		return "max_tokens";
	}
	if (message.includes("does not support tools: false") || message.includes("cannot support tools: false")) {
		return "tools_unsupported";
	}
	if (message.includes("Ephemeral turn context exceeds the configured")) return "context_limit";
	if (err instanceof Error && err.name === "AbortError") return "aborted";
	return "error";
}

function mapDetailInput(data: string): DetailChoice | null {
	if (data === "1" || data === "\x1b[49u" || data === "\x1b[49;1u") return "known";
	if (data === "2" || data === "\x1b[50u" || data === "\x1b[50;1u") return "chat";
	if (data === "0" || data === "\x1b[48u" || data === "\x1b[48;1u") return "dismissed";
	if (data === "\x1b" || data === "\x1b[27u" || data === "\x1b[27;1u") return "close";
	return null;
}

export function createYouShouldKnowExtension(options: ExtensionOptions = {}) {
	const runChild = options.runChild ?? defaultChildRunner;
	const scriptPath = options.scriptPath ?? DEFAULT_SCRIPT_PATH;

	return function youShouldKnowExtension(pi: ExtensionAPI): void {
		let generation = 0;
		let refreshSeq = 0;
		let pendingTools = 0;
		let pendingStop = false;
		let pendingRefresh = false;
		let refreshInFlight: Promise<void> | null = null;
		let ignoredInARow = 0;
		let skip = new Set<string>();
		let currentNote: ActiveNote | null = null;
		let subagentFocused = false;
		let detailOpen = false;
		let actionToken = 0;
		let actionInFlight = false;
		let reviewToken = 0;
		let reviewInFlight = false;
		let queuedReview: QueuedReview | null = null;
		let conversationEpoch = 0;
		const maxTokensUnsupported = new Set<string>();
		let removeKeyHandler: (() => void) | undefined;
		let detailAbort: AbortController | null = null;
		let detailHandle: ExtensionOverlayHandle | null = null;
		const activeChildren = new Set<RunningChild>();

		const pythonBin = (): string => options.pythonBin ?? (process.env.YSK_PYTHON?.trim() || "python3");

		const persistState = (): void => {
			try {
				pi.appendEntry(STATE_ENTRY_TYPE, {
					ignoredInARow: Math.min(Math.max(0, ignoredInARow), MAX_IGNORED),
					skip: [...skip],
				});
			} catch {}
		};

		const closeDetailOverlay = (): void => {
			const abort = detailAbort;
			const handle = detailHandle;
			detailAbort = null;
			detailHandle = null;
			detailOpen = false;
			try { abort?.abort(); } catch {}
			try { handle?.close(); } catch {}
		};

		const killAndAwaitChildren = async (): Promise<void> => {
			const running = [...activeChildren];
			for (const child of running) {
				try { child.kill(); } catch {}
			}
			await Promise.allSettled(running.map(child => child.promise));
		};

		const runSideTurnRequest = async (
			ctx: ExtensionContext,
			sessionId: string,
			req: HostReviewRequest,
			childSignal: AbortSignal,
		): Promise<HostReviewReply> => {
			let hasUsage = false;
			let inputTokens = 0;
			let cachedInputTokens = 0;
			let outputTokens = 0;
			const addUsage = (message: SideTurnAssistantMessage | undefined): void => {
				const u = message?.usage;
				if (!u || typeof u !== "object") return;
				const inp = typeof u.input === "number" && Number.isFinite(u.input) && u.input >= 0 ? Math.trunc(u.input) : undefined;
				const out = typeof u.output === "number" && Number.isFinite(u.output) && u.output >= 0 ? Math.trunc(u.output) : undefined;
				if (inp === undefined || out === undefined) return;
				const cached = typeof u.cacheRead === "number" && Number.isFinite(u.cacheRead) && u.cacheRead >= 0 ? Math.trunc(u.cacheRead) : 0;
				hasUsage = true;
				inputTokens += inp;
				cachedInputTokens += cached;
				outputTokens += out;
			};
			const usagePayload = (): Record<string, number> =>
				hasUsage ? { input_tokens: inputTokens, cached_input_tokens: cachedInputTokens, output_tokens: outputTokens } : {};
			const fail = (category: string, message: string, model: string | null, extra?: { retry_at?: number }): HostReviewReply => ({
				ysk: "review_reply",
				id: req.id,
				ok: false,
				category,
				message: sanitizeSingleLine(message).slice(0, 500),
				model,
				usage: usagePayload(),
				...(extra ?? {}),
			});
			const failAndRotate = (category: string, message: string, model: string | null): HostReviewReply => {
				conversationEpoch += 1;
				return fail(category, message, model);
			};

			const runEphemeralTurn = (ctx as HostContext).runEphemeralTurn;
			if (typeof runEphemeralTurn !== "function") {
				return failAndRotate("unavailable", "Host does not support ctx.runEphemeralTurn", readCurrentModel(ctx) ?? null);
			}
			if (childSignal.aborted) return failAndRotate("aborted", "Review aborted", readCurrentModel(ctx) ?? null);

			const requestAbort = new AbortController();
			let timedOut = false;
			const timer = ctx.setTimeout(() => { timedOut = true; requestAbort.abort(); }, Math.max(1, Math.floor(req.timeoutSeconds * 1000)));
			const signal = AbortSignal.any([childSignal, requestAbort.signal]);
			const checkCancelled = (model: string | null, msg = ""): HostReviewReply | null => {
				if (childSignal.aborted) return failAndRotate("aborted", msg || "Review aborted", model);
				if (timedOut || requestAbort.signal.aborted) return failAndRotate("timeout", msg || "Host review timed out", model);
				return null;
			};
			let modelChangeRetries = 0;
			let maxTokensRetried = false;
			let lastModel: string | null = null;
			try {
				for (let attempt = 0; attempt < MAX_SIDE_TURN_ATTEMPTS; attempt += 1) {
					const cancelled = checkCancelled(lastModel);
					if (cancelled) return cancelled;
					const model = readCurrentModel(ctx);
					if (model === undefined) return failAndRotate("unavailable", "No active model on session", null);
					lastModel = model;
					const retryAt = req.backoff[model];
					if (typeof retryAt === "number" && retryAt > Date.now() / 1000) return fail("backoff", "", model, { retry_at: retryAt });
					const includeMaxTokens = !maxTokensUnsupported.has(model);
					let attemptUsageReported = false;
					// Passing onUsage without purpose or history suppresses omp's session-file
					// model_usage journal entry; dedupeReply:false and 64 KiB keep JSON intact.
					const turnOptions: SideTurnOptions = {
						promptText: req.prompt,
						tools: false,
						minimizeEffort: true,
						...(includeMaxTokens ? { maxTokens: SIDE_TURN_MAX_TOKENS } : {}),
						maxContextBytes: req.maxContextBytes,
						conversationKey: `ysk:${sessionId}:${conversationEpoch}`,
						dedupeReply: false,
						replyMaxBytes: SIDE_TURN_REPLY_MAX_BYTES,
						onUsage: message => { attemptUsageReported = true; addUsage(message); },
						signal,
					};
					try {
						const result = await runEphemeralTurn.call(ctx, turnOptions);
						if (!attemptUsageReported) addUsage(result?.assistantMessage);
						const afterCancel = checkCancelled(model);
						if (afterCancel) return afterCancel;
						const stopReason = result?.assistantMessage?.stopReason;
						if (stopReason !== "stop") {
							const label = typeof stopReason === "string" && stopReason ? stopReason : "missing";
							return failAndRotate("incomplete", `Ephemeral turn stopped with reason: ${label}`, model);
						}
						return {
							ysk: "review_reply",
							id: req.id,
							ok: true,
							reply_text: typeof result.replyText === "string" ? result.replyText : "",
							model,
							usage: usagePayload(),
						};
					} catch (err) {
						const message = err instanceof Error ? err.message : String(err);
						const errCancel = checkCancelled(model, message);
						if (errCancel) return errCancel;
						const kind = classifySideTurnError(err, message);
						if (kind === "model_changed") {
							conversationEpoch += 1;
							if (modelChangeRetries < MAX_MODEL_CHANGE_RETRIES && attempt + 1 < MAX_SIDE_TURN_ATTEMPTS) {
								modelChangeRetries += 1;
								continue;
							}
							return fail("model_changed", message, model);
						}
						if (kind === "max_tokens") {
							maxTokensUnsupported.add(model);
							conversationEpoch += 1;
							if (includeMaxTokens && !maxTokensRetried && attempt + 1 < MAX_SIDE_TURN_ATTEMPTS) {
								maxTokensRetried = true;
								continue;
							}
							return fail("error", message, model);
						}
						return failAndRotate(kind, message || "Ephemeral turn failed", kind === "unavailable" ? null : model);
					}
				}
				return failAndRotate("error", "Ephemeral turn exceeded maximum attempts", lastModel);
			} finally {
				ctx.clearTimer(timer as ReturnType<ExtensionContext["setTimeout"]>);
			}
		};

		const runEngine = async (
			ctx: ExtensionContext,
			engineArgs: string[],
			timeoutMs: number,
			stdin?: string,
			reviewSessionId?: string,
		): Promise<ChildResult> => {
			const reviewAbort = reviewSessionId !== undefined ? new AbortController() : null;
			const onLine =
				reviewSessionId !== undefined && reviewAbort !== null
					? (line: string, send: (data: string) => void): boolean => {
							const req = parseReviewRequest(line);
							if (!req) return false;
							void runSideTurnRequest(ctx, reviewSessionId, req, reviewAbort.signal)
								.then(reply => {
									if (!reviewAbort.signal.aborted) send(`${JSON.stringify(reply)}\n`);
								})
								.catch(() => {
									if (!reviewAbort.signal.aborted) {
										send(
											`${JSON.stringify({
												ysk: "review_reply",
												id: req.id,
												ok: false,
												category: "error",
												message: "Host review handler failed",
												model: null,
												usage: {},
											})}\n`,
										);
									}
								});
							return true;
						}
					: undefined;
			const rawChild = runChild({
				command: pythonBin(),
				args: [scriptPath, ...engineArgs],
				stdin,
				cwd: ctx.cwd,
				timeoutMs,
				setTimeout: (cb, ms) => ctx.setTimeout(cb, ms),
				clearTimer: handle => ctx.clearTimer(handle as ReturnType<ExtensionContext["setTimeout"]>),
				...(onLine ? { onLine, onAbort: () => reviewAbort?.abort() } : {}),
			});
			const child: RunningChild = reviewAbort
				? {
						promise: rawChild.promise,
						kill() {
							reviewAbort.abort();
							rawChild.kill();
						},
					}
				: rawChild;
			activeChildren.add(child);
			try {
				return await child.promise;
			} finally {
				reviewAbort?.abort();
				activeChildren.delete(child);
			}
		};

		const renderBand = (ctx: ExtensionContext): void => {
			if (!isActiveContext(ctx)) return;
			if (!currentNote || subagentFocused) {
				ctx.ui.setWidget(WIDGET_KEY, undefined);
				return;
			}
			const summaryLine = `Heads up · ${sanitizeSingleLine(currentNote.summary)}`;
			ctx.ui.setWidget(
				WIDGET_KEY,
				() => ({ render: (w: number) => [clipWidth(summaryLine, w), clipWidth(BAND_OPTIONS_ROW, w)] }) satisfies ExtensionRows,
				{ placement: "aboveEditor" },
			);
		};

		const fetchActive = async (
			ctx: ExtensionContext,
			includeSkip: boolean,
			includeMuted = false,
		): Promise<{ notes: ActiveNote[]; notices: string[] } | null> => {
			const sessionId = ctx.sessionManager?.getSessionId?.();
			if (!sessionId) return null;
			const args = ["omp", "active", "--session", sessionId];
			if (ctx.cwd) args.push("--cwd", ctx.cwd);
			if (includeMuted) args.push("--include-muted");
			if (includeSkip && skip.size > 0) args.push("--skip", ...skip);
			const result = await runEngine(ctx, args, INTERACTIVE_TIMEOUT_MS);
			if (result.killed && !result.timedOut) return null;
			const parsed = !result.timedOut && result.exitCode === 0 ? parseJsonObject(result.stdout) : null;
			const active = parsed ? parseActiveNotes(parsed) : null;
			if (!active) {
				ctx.ui.notify("You Should Know: could not refresh active notes.", "warning");
				return null;
			}
			return active;
		};

		const refreshBand = (ctx: ExtensionContext, gen: number): Promise<void> => {
			if (!isActiveContext(ctx) || gen !== generation) return Promise.resolve();
			if (subagentFocused) { pendingRefresh = true; return Promise.resolve(); }
			if (refreshInFlight !== null) { pendingRefresh = true; return refreshInFlight; }
			const run = (async () => {
				try {
					do {
						pendingRefresh = false;
						const seq = ++refreshSeq;
						const active = await fetchActive(ctx, true);
						if (gen !== generation) return;
						if (subagentFocused) { pendingRefresh = true; return; }
						if (active && seq === refreshSeq) {
							for (const notice of active.notices) ctx.ui.notify(notice, "warning");
							currentNote = active.notes.find(note => !skip.has(note.id)) ?? null;
							renderBand(ctx);
						}
					} while (pendingRefresh && gen === generation && !subagentFocused && isActiveContext(ctx));
				} finally {
					if (refreshInFlight === run) refreshInFlight = null;
				}
			})();
			refreshInFlight = run;
			return run;
		};

		const runAct = async (
			ctx: ExtensionContext,
			noteId: string,
			action: "more" | "known" | "dismissed" | "chat",
		): Promise<Record<string, unknown> | null> => {
			const result = await runEngine(ctx, ["omp", "act", "--id", noteId, "--action", action], INTERACTIVE_TIMEOUT_MS);
			if (result.killed && !result.timedOut) return null;
			const parsed = !result.timedOut && result.exitCode === 0 ? parseJsonObject(result.stdout) : null;
			if (!parsed) {
				ctx.ui.notify(`You Should Know: action "${action}" failed.`, "warning");
				return null;
			}
			return parsed;
		};

		const resetIgnoredIfNeeded = (): void => {
			if (ignoredInARow !== 0) {
				ignoredInARow = 0;
				persistState();
			}
		};

		const applyDisposition = async (
			ctx: ExtensionContext,
			gen: number,
			note: ActiveNote,
			action: "known" | "dismissed",
		): Promise<void> => {
			const parsed = await runAct(ctx, note.id, action);
			if (gen !== generation) return;
			if (!parsed) {
				renderBand(ctx);
				return;
			}
			resetIgnoredIfNeeded();
			refreshSeq += 1;
			currentNote = null;
			ctx.ui.setWidget(WIDGET_KEY, undefined);
			await refreshBand(ctx, gen);
		};

		const applyChat = async (ctx: ExtensionContext, gen: number, note: ActiveNote): Promise<void> => {
			const parsed = await runAct(ctx, note.id, "chat");
			if (gen !== generation) return;
			if (!parsed || typeof parsed.chat_text !== "string") {
				if (parsed) ctx.ui.notify("You Should Know: missing chat text from engine.", "warning");
				renderBand(ctx);
				return;
			}
			if (ctx.ui.getEditorText() === "") ctx.ui.setEditorText(parsed.chat_text);
			else ctx.ui.pasteToEditor(parsed.chat_text);
			skip.add(note.id);
			persistState();
			refreshSeq += 1;
			currentNote = null;
			ctx.ui.setWidget(WIDGET_KEY, undefined);
			await refreshBand(ctx, gen);
		};

		const openDetail = async (ctx: ExtensionContext, gen: number, note: ActiveNote): Promise<void> => {
			const parsed = await runAct(ctx, note.id, "more");
			if (gen !== generation || subagentFocused) return;
			const detail = parsed ? parseNoteDetail(parsed) : null;
			if (!detail) {
				if (parsed) ctx.ui.notify("You Should Know: invalid detail payload from engine.", "warning");
				renderBand(ctx);
				return;
			}
			resetIgnoredIfNeeded();
			if (subagentFocused) return;
			const abort = new AbortController();
			detailAbort = abort;
			detailOpen = true;
			let choice: DetailChoice = "close";
			try {
				choice = await ctx.ui.custom<DetailChoice>(
					(_ui, _theme, _keybindings, done) => {
						let settled = false;
						return {
							render(width: number): string[] {
								const lines = [
									...wrapText(`You Should Know · ${sanitizeSingleLine(detail.summary)}`, width),
									"",
									...wrapText(detail.explanation, width),
									"",
									clipWidth("Evidence:", width),
								];
								for (const quote of detail.evidence) lines.push(...wrapText(quote, width, "> "));
								lines.push("", clipWidth(DETAIL_OPTIONS_ROW, width));
								return lines;
							},
							handleInput(data: string): void {
								const mapped = mapDetailInput(data);
								if (mapped !== null && !settled) {
									settled = true;
									done(mapped);
								}
							},
						} satisfies ExtensionRows;
					},
					{ overlay: true, signal: abort.signal, onHandle: handle => { detailHandle = handle; } },
				);
			} catch {
				choice = "close";
			} finally {
				if (detailAbort === abort) {
					detailAbort = null;
					detailHandle = null;
					detailOpen = false;
				}
			}
			if (gen !== generation) return;
			if (choice === "close") renderBand(ctx);
			else if (choice === "chat") await applyChat(ctx, gen, note);
			else await applyDisposition(ctx, gen, note, choice);
		};

		const handleBandAction = async (keyId: "0" | "1" | "2", ctx: ExtensionContext, gen: number): Promise<void> => {
			if (actionInFlight || !currentNote || gen !== generation) return;
			const note = currentNote;
			const myToken = ++actionToken;
			actionInFlight = true;
			try {
				if (keyId === "1") await openDetail(ctx, gen, note);
				else await applyDisposition(ctx, gen, note, keyId === "2" ? "known" : "dismissed");
			} catch {
				if (gen === generation && isActiveContext(ctx)) {
					ctx.ui.notify("You Should Know: unexpected error handling note action.", "warning");
					renderBand(ctx);
				}
			} finally {
				if (actionToken === myToken) actionInFlight = false;
			}
		};

		const bindKeyHandler = (ctx: ExtensionContext): void => {
			removeKeyHandler?.();
			removeKeyHandler = ctx.ui.composer?.addKeyHandler((key: BandKeyEvent) => {
				if (
					subagentFocused ||
					detailOpen ||
					actionInFlight ||
					currentNote === null ||
					key.kind === "release" ||
					key.kind === "repeat" ||
					key.afterPaste ||
					ctx.ui.getEditorText() !== "" ||
					(key.id !== "0" && key.id !== "1" && key.id !== "2")
				) {
					return false;
				}
				void handleBandAction(key.id, ctx, generation);
				return true;
			});
		};

		const drainReviewQueue = async (ctx: ExtensionContext, gen: number): Promise<void> => {
			if (reviewInFlight || subagentFocused) return;
			const myToken = ++reviewToken;
			reviewInFlight = true;
			try {
				while (gen === generation && queuedReview !== null && !subagentFocused) {
					const work = queuedReview;
					const spawnModel = readCurrentModel(ctx);
					const base: Record<string, unknown> = {
						session_id: work.sessionId,
						transcript_path: work.transcriptPath,
						leaf_id: work.leafId,
						cwd: work.cwd,
						ignored_in_a_row: Math.min(Math.max(0, ignoredInARow), MAX_IGNORED),
						...(spawnModel !== undefined ? { model: spawnModel } : {}),
					};
					let payload: Record<string, unknown>;
					if (work.toolCount > 0) {
						const toolCount = Math.min(MAX_TOOL_COUNT, work.toolCount);
						work.toolCount = 0;
						if (!work.stop) queuedReview = null;
						payload = { ...base, hook_event_name: "PostToolUse", tool_count: toolCount };
					} else if (work.stop) {
						queuedReview = null;
						payload = { ...base, hook_event_name: "Stop" };
					} else {
						queuedReview = null;
						continue;
					}
					const result = await runEngine(
						ctx,
						["omp", "event"],
						REVIEW_TIMEOUT_MS,
						`${JSON.stringify(payload)}\n`,
						work.sessionId,
					);
					const parsed = !result.timedOut && result.exitCode === 0 ? parseJsonObject(result.stdout) : null;
					if (gen === generation && !isCleanReviewResult(result, parsed)) conversationEpoch += 1;
					if (gen !== generation || (result.killed && !result.timedOut)) break;
					// Exit 65/69/143 are recorded by the engine (transcript error, unavailable, or abort).
					if (result.exitCode === 65 || result.exitCode === 69 || result.exitCode === 143) continue;
					if (!parsed) {
						ctx.ui.notify("You Should Know: background review failed.", "warning");
						continue;
					}
					await refreshBand(ctx, gen);
				}
			} catch {
				if (gen === generation) conversationEpoch += 1;
				if (gen === generation && isActiveContext(ctx)) {
					ctx.ui.notify("You Should Know: background review encountered an error.", "warning");
				}
			} finally {
				if (reviewToken === myToken) {
					reviewInFlight = false;
					if (gen === generation && !subagentFocused && isActiveContext(ctx)) {
						if (queuedReview !== null) void drainReviewQueue(ctx, generation);
						else if (pendingRefresh) void refreshBand(ctx, generation);
					}
				}
			}
		};

		const enqueueReview = (ctx: ExtensionContext, toolCount: number, isStop: boolean): boolean => {
			const sessionId = ctx.sessionManager?.getSessionId?.();
			const transcriptPath = ctx.sessionManager?.getSessionFile?.();
			const leafId = getLeafId(ctx);
			if (!sessionId || !transcriptPath || !leafId) return false;
			queuedReview = {
				toolCount: Math.min(MAX_TOOL_COUNT, (queuedReview?.toolCount ?? 0) + toolCount),
				stop: Boolean(queuedReview?.stop || isStop),
				sessionId,
				transcriptPath,
				leafId,
				cwd: ctx.cwd,
			};
			void drainReviewQueue(ctx, generation);
			return true;
		};

		const resetSessionState = async (ctx: ExtensionContext, rebind: boolean, invalidateExisting: boolean): Promise<void> => {
			if (!isActiveContext(ctx)) return;
			generation += 1;
			conversationEpoch += 1;
			refreshSeq += 1;
			actionToken += 1;
			const gen = generation;
			closeDetailOverlay();
			if (rebind) {
				removeKeyHandler?.();
				removeKeyHandler = undefined;
				subagentFocused = false;
			}
			pendingTools = 0;
			pendingStop = false;
			pendingRefresh = false;
			refreshInFlight = null;
			currentNote = null;
			actionInFlight = false;
			queuedReview = null;
			ctx.ui.setWidget(WIDGET_KEY, undefined);
			await killAndAwaitChildren();
			if (gen !== generation) return;
			const restored = readPersistedState(ctx);
			ignoredInARow = restored.ignoredInARow;
			skip = restored.skip;
			if (rebind || !removeKeyHandler) bindKeyHandler(ctx);
			if (invalidateExisting) {
				const existing = await fetchActive(ctx, false, true);
				if (gen !== generation) return;
				if (existing) {
					for (const notice of existing.notices) ctx.ui.notify(notice, "warning");
					if (existing.notes.length > 0) {
						let changed = false;
						for (const note of existing.notes) {
							if (!skip.has(note.id)) {
								skip.add(note.id);
								changed = true;
							}
						}
						if (changed) persistState();
					}
				}
			}
			await refreshBand(ctx, gen);
		};

		const runMute = async (ctx: ExtensionContext, gen: number, promptText: string): Promise<boolean> => {
			const sessionId = ctx.sessionManager?.getSessionId?.();
			if (!sessionId) return false;
			const result = await runEngine(
				ctx,
				["omp", "event"],
				INTERACTIVE_TIMEOUT_MS,
				JSON.stringify({ session_id: sessionId, hook_event_name: "UserPromptSubmit", cwd: ctx.cwd, prompt: promptText }),
			);
			if (gen !== generation || (result.killed && !result.timedOut)) return false;
			const parsed = !result.timedOut && result.exitCode === 0 ? parseJsonObject(result.stdout) : null;
			if (!parsed) {
				ctx.ui.notify("You Should Know: mute control failed.", "warning");
				return false;
			}
			if (typeof parsed.systemMessage === "string" && parsed.systemMessage) ctx.ui.notify(parsed.systemMessage, "info");
			await refreshBand(ctx, gen);
			return true;
		};

		const safe = <E, R = void>(fn: (event: E, ctx: ExtensionContext) => R | Promise<R>, fallback: R) => {
			return async (event: E, ctx: ExtensionContext): Promise<R> => {
				try {
					return await fn(event, ctx);
				} catch {
					return fallback;
				}
			};
		};

		pi.on("session_start", safe((_e, ctx) => resetSessionState(ctx, true, false), undefined));
		pi.on("session_switch", safe((_e, ctx) => resetSessionState(ctx, true, false), undefined));
		pi.on("session_clear", safe((_e, ctx) => resetSessionState(ctx, false, true), undefined));
		pi.on("session_branch", safe((_e, ctx) => resetSessionState(ctx, false, true), undefined));
		pi.on("session_tree", safe((_e, ctx) => resetSessionState(ctx, false, true), undefined));
		pi.on("session_shutdown", safe(async (_e, ctx) => {
			generation += 1;
			conversationEpoch += 1;
			closeDetailOverlay();
			removeKeyHandler?.();
			removeKeyHandler = undefined;
			pendingTools = 0;
			pendingStop = false;
			pendingRefresh = false;
			refreshInFlight = null;
			currentNote = null;
			queuedReview = null;
			if (isActiveContext(ctx)) ctx.ui.setWidget(WIDGET_KEY, undefined);
			await killAndAwaitChildren();
		}, undefined));
		pi.on("agent_view_changed", safe((event, ctx) => {
			if (!isActiveContext(ctx)) return;
			if (event.agentId !== undefined) {
				const wasFocused = subagentFocused;
				subagentFocused = true;
				closeDetailOverlay();
				if (!wasFocused) ctx.ui.setWidget(WIDGET_KEY, undefined);
			} else {
				const wasFocused = subagentFocused;
				subagentFocused = false;
				renderBand(ctx);
				if (!wasFocused) return;
				const shouldStop = pendingStop;
				pendingStop = false;
				const willReview = shouldStop ? enqueueReview(ctx, 0, true) : queuedReview !== null;
				if (!shouldStop && queuedReview !== null) void drainReviewQueue(ctx, generation);
				if (!willReview && pendingRefresh) void refreshBand(ctx, generation);
			}
		}, undefined));
		pi.on("tool_result", (event, ctx) => {
			try {
				if (isActiveContext(ctx) && event.parentToolCallId === undefined) pendingTools += 1;
			} catch {}
			return undefined;
		});
		pi.on("turn_end", safe((_e, ctx) => {
			if (!isActiveContext(ctx) || subagentFocused || pendingTools <= 0) return;
			const count = pendingTools;
			pendingTools = 0;
			enqueueReview(ctx, count, false);
		}, undefined));
		pi.on("agent_end", safe((event, ctx) => {
			if (!isActiveContext(ctx) || event.willContinue === true) return;
			if (subagentFocused) {
				pendingStop = true;
				return;
			}
			const count = pendingTools;
			pendingTools = 0;
			enqueueReview(ctx, count, true);
		}, undefined));
		pi.on("input", safe(async (event, ctx) => {
			if (!isActiveContext(ctx) || subagentFocused || detailOpen) return undefined;
			if (event.source === "rpc" || event.source === "extension") return undefined;
			const text = typeof event.text === "string" ? event.text : "";
			if (MUTE_PROMPTS.has(normalizePrompt(text))) {
				return (await runMute(ctx, generation, text)) ? { handled: true } : undefined;
			}
			if (text.trimStart().startsWith("/")) return undefined;
			if (currentNote !== null) {
				refreshSeq += 1;
				skip.add(currentNote.id);
				currentNote = null;
				ctx.ui.setWidget(WIDGET_KEY, undefined);
				ignoredInARow = Math.min(ignoredInARow + 1, MAX_IGNORED);
				persistState();
			}
			return undefined;
		}, undefined));

		pi.registerCommand("ysk", {
			description: "Inspect You Should Know status/notes or mute/unmute reviews",
			handler: async (args, ctx) => {
				try {
					if (!isActiveContext(ctx) || subagentFocused) return;
					const parsed = parseYskCommand(args);
					if (!parsed) {
						ctx.ui.notify(USAGE_MESSAGE, "warning");
						return;
					}
					if (parsed.kind === "mute") {
						await runMute(ctx, generation, parsed.prompt);
						return;
					}
					const result = await runEngine(ctx, parsed.argv, INTERACTIVE_TIMEOUT_MS);
					if (result.killed && !result.timedOut) return;
					if (result.timedOut || result.exitCode !== 0) {
						ctx.ui.notify(`You Should Know: ${result.stderr.trim() || "command failed"}`, "warning");
						return;
					}
					ctx.ui.notify(result.stdout.trim() || "{}", "info");
				} catch {
					if (isActiveContext(ctx)) ctx.ui.notify("You Should Know: command encountered an error.", "warning");
				}
			},
		});
	};
}

export default function youShouldKnowExtension(pi: ExtensionAPI): void {
	createYouShouldKnowExtension()(pi);
}
