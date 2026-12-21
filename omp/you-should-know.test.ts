import { describe, expect, test } from "bun:test";
import * as fs from "node:fs";
import * as path from "node:path";
import defaultExtension, {
	BAND_OPTIONS_ROW,
	type ChildRequest,
	type ChildResult,
	type ChildRunner,
	createYouShouldKnowExtension,
	defaultChildRunner,
	DETAIL_OPTIONS_ROW,
	INTERACTIVE_TIMEOUT_MS,
	REVIEW_TIMEOUT_MS,
	STATE_ENTRY_TYPE,
	WIDGET_KEY,
} from "./you-should-know";

interface FakeKey {
	id: string;
	kind?: "press" | "repeat" | "release";
	afterPaste?: boolean;
}
interface DeferredChild {
	request: ChildRequest;
	killed: boolean;
	resolve: (result: ChildResult) => void;
}
interface OverlaySession {
	render(width: number): string[];
	handleInput(data: string): void;
	options?: { overlay?: boolean; signal?: AbortSignal };
}

function okJson(obj: unknown): ChildResult {
	return { exitCode: 0, stdout: JSON.stringify(obj), stderr: "", timedOut: false, killed: false };
}

function createHarness(
	responder: (req: ChildRequest) => ChildResult | Promise<ChildResult>,
	overrides?: {
		mode?: "tui" | "rpc" | "print" | "json";
		hasUI?: boolean;
		hasComposer?: boolean;
		agentKind?: "main" | "sub";
		sessionId?: string;
		sessionFile?: string | undefined;
		cwd?: string;
		branch?: Array<Record<string, unknown>>;
		customRunner?: ChildRunner;
	},
) {
	const handlers = new Map<string, Array<(event: any, ctx: any) => any>>();
	const commands = new Map<string, (args: string, ctx: any) => Promise<void>>();
	const appendedEntries: Array<{ customType: string; data: any }> = [];
	const calls: ChildRequest[] = [];
	const notifications: Array<{ message: string; type?: string }> = [];
	const widgets = new Map<string, { content: any; options: any }>();
	const setEditorCalls: string[] = [];
	const pasteCalls: string[] = [];
	const activeKeyHandlers = new Set<(key: FakeKey) => boolean>();
	let nextTimerId = 1;
	let editorText = "";
	let keyHandlerRegistrations = 0;
	let branch: Array<Record<string, unknown>> = overrides?.branch ?? [{ id: "e1", type: "message", parentId: null }];
	let onCustomOverlay: ((overlay: OverlaySession) => void) | null = null;

	const runner: ChildRunner =
		overrides?.customRunner ??
		(request => {
			calls.push(request);
			let killed = false;
			let resolveOuter!: (res: ChildResult) => void;
			const promise = new Promise<ChildResult>(resolve => { resolveOuter = resolve; });
			Promise.resolve()
				.then(() => responder(request))
				.then(res => resolveOuter(killed ? { ...res, killed: true } : res));
			return { promise, kill() { killed = true; } };
		});

	const pi: any = {
		on(event: string, handler: (event: any, ctx: any) => any) {
			handlers.set(event, [...(handlers.get(event) ?? []), handler]);
		},
		registerCommand(name: string, opts: { handler: (args: string, ctx: any) => Promise<void> }) {
			commands.set(name, opts.handler);
		},
		appendEntry(customType: string, data: any) {
			appendedEntries.push({ customType, data });
			branch = [...branch, { id: `custom-${appendedEntries.length}`, type: "custom", customType, data }];
		},
	};

	const ctx: any = {
		mode: overrides?.mode ?? "tui",
		hasUI: overrides?.hasUI ?? true,
		cwd: overrides?.cwd ?? "/tmp/project",
		agent: { kind: overrides?.agentKind ?? "main", id: "Main", name: "main", depth: 0 },
		setTimeout: () => nextTimerId++,
		clearTimer: () => {},
		sessionManager: {
			getBranch: () => branch,
			getSessionId: () => overrides?.sessionId ?? "sess-1",
			getSessionFile: () =>
				overrides && "sessionFile" in overrides ? overrides.sessionFile : "/tmp/omp-session.jsonl",
		},
		ui: {
			composer:
				(overrides?.hasComposer ?? true)
					? {
							addKeyHandler(handler: (key: FakeKey) => boolean) {
								keyHandlerRegistrations += 1;
								activeKeyHandlers.add(handler);
								return () => { activeKeyHandlers.delete(handler); };
							},
						}
					: undefined,
			setWidget(key: string, content: any, options?: any) {
				if (content === undefined) widgets.delete(key);
				else widgets.set(key, { content, options });
			},
			getEditorText: () => editorText,
			setEditorText(text: string) { setEditorCalls.push(text); editorText = text; },
			pasteToEditor(text: string) { pasteCalls.push(text); editorText += text; },
			notify(message: string, type?: string) { notifications.push({ message, type }); },
			custom(factory: any, options?: any) {
				return new Promise((resolve, reject) => {
					let closed = false;
					const done = (v: any) => { if (!closed) { closed = true; resolve(v); } };
					options?.signal?.addEventListener("abort", () => { if (!closed) { closed = true; reject(new Error("aborted")); } }, { once: true });
					options?.onHandle?.({ get closed() { return closed; }, close() { closed = true; }, isFocused() { return !closed; } });
					const rows = factory(
						{ requestRender() {}, size: () => ({ columns: 80, rows: 24 }), suspend: (fn: any) => fn() },
						{},
						{},
						done,
					);
					onCustomOverlay?.({ render: w => rows.render(w), handleInput: d => rows.handleInput?.(d), options });
				});
			},
		},
	};

	createYouShouldKnowExtension({ runChild: runner, scriptPath: "/fake/you_should_know.py" })(pi);

	async function emit(eventName: string, event: any = { type: eventName }) {
		let last: any;
		for (const handler of handlers.get(eventName) ?? []) last = await handler(event, ctx);
		return last;
	}
	function pressKey(key: FakeKey): boolean {
		for (const handler of activeKeyHandlers) if (handler(key)) return true;
		return false;
	}
	function renderBand(width = 80): string[] | null {
		const widget = widgets.get(WIDGET_KEY);
		if (!widget) return null;
		const rows = typeof widget.content === "function" ? widget.content({}, {}) : widget.content;
		return Array.isArray(rows) ? rows : rows.render(width);
	}
	async function flush(turns = 12): Promise<void> {
		for (let i = 0; i < turns; i += 1) await Promise.resolve();
	}

	return {
		ctx, calls, notifications, widgets, setEditorCalls, pasteCalls, appendedEntries, activeKeyHandlers,
		getKeyHandlerRegistrations: () => keyHandlerRegistrations,
		setEditorTextRaw: (text: string) => { editorText = text; },
		setBranch: (next: Array<Record<string, unknown>>) => { branch = next; },
		setOnCustomOverlay: (fn: ((overlay: OverlaySession) => void) | null) => { onCustomOverlay = fn; },
		emit, pressKey, renderBand, flush,
		runCommand: async (name: string, args: string) => { await commands.get(name)!(args, ctx); },
	};
}

describe("omp You Should Know extension", () => {
	test("renders two-row band aboveEditor and sanitizes/clips narrow summaries", async () => {
		const note = { id: "n1", topic: "settings dropped", summary: "Settings write dropped keys\nsecret\tctrl", expanded: false };
		const h = createHarness(() => okJson({ notes: [note], notices: [] }));
		await h.emit("session_start");
		expect(h.widgets.get(WIDGET_KEY)?.options).toEqual({ placement: "aboveEditor" });
		expect(h.renderBand(100)).toEqual(["Heads up · Settings write dropped keys secret ctrl", BAND_OPTIONS_ROW]);
		const narrow = h.renderBand(25)!;
		expect(narrow).toHaveLength(2);
		expect(narrow[0]!.length).toBeLessThanOrEqual(25);
		expect(narrow[0]!.endsWith("…")).toBe(true);
		expect(narrow[1]!.length).toBeLessThanOrEqual(25);
	});

	test("band key 2 marks known, removes widget, does not touch editor", async () => {
		let active = [{ id: "n1", topic: "t1", summary: "Summary one.", expanded: false }];
		const h = createHarness(req => {
			if (req.args.includes("active")) return okJson({ notes: active, notices: [] });
			if (req.args.includes("act")) { active = []; return okJson({ id: "n1", status: "known" }); }
			return okJson({});
		});
		await h.emit("session_start");
		expect(h.renderBand(80)).toEqual(["Heads up · Summary one.", BAND_OPTIONS_ROW]);
		expect(h.pressKey({ id: "2" })).toBe(true);
		await h.flush();
		const actCalls = h.calls.filter(c => c.args.includes("act"));
		expect(actCalls).toHaveLength(1);
		expect(actCalls[0]!.args).toEqual(["/fake/you_should_know.py", "omp", "act", "--id", "n1", "--action", "known"]);
		expect(actCalls[0]!.timeoutMs).toBe(INTERACTIVE_TIMEOUT_MS);
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		expect(h.setEditorCalls).toEqual([]);
		expect(h.pasteCalls).toEqual([]);
	});

	test("band keys pass through when editor is non-empty, no note pending, or non-matching keys", async () => {
		const h = createHarness(() => okJson({ notes: [{ id: "n1", topic: "t1", summary: "Summary one.", expanded: false }], notices: [] }));
		await h.emit("session_start");
		const before = h.calls.length;
		h.setEditorTextRaw("abc");
		expect(h.pressKey({ id: "1" })).toBe(false);
		h.setEditorTextRaw(" ");
		expect(h.pressKey({ id: "2" })).toBe(false);
		expect(h.widgets.has(WIDGET_KEY)).toBe(true);

		h.setEditorTextRaw("");
		for (const key of [
			{ id: "3" }, { id: "shift+1" }, { id: "ctrl+1" }, { id: "a" },
			{ id: "2", kind: "release" as const }, { id: "2", kind: "repeat" as const }, { id: "2", afterPaste: true },
		]) {
			expect(h.pressKey(key)).toBe(false);
		}
		expect(h.calls.length).toBe(before);

		const empty = createHarness(() => okJson({ notes: [], notices: [] }));
		await empty.emit("session_start");
		expect(empty.pressKey({ id: "0" })).toBe(false);
	});

	test("key 1 opens detail overlay, Chat populates empty or non-empty editor safely and skips note without incrementing ignore", async () => {
		for (const initialEditor of ["", "existing draft "]) {
			const notes = [{ id: "n1", topic: "t1", summary: "Dropped keys.", expanded: false }];
			const h = createHarness(req => {
				if (req.args.includes("active")) {
					const skipped = req.args.includes("--skip") ? req.args.slice(req.args.indexOf("--skip") + 1) : [];
					return okJson({ notes: notes.filter(n => !skipped.includes(n.id)), notices: [] });
				}
				if (req.args.includes("more")) {
					return okJson({ id: "n1", summary: "Dropped keys.", explanation: "Theme and font were omitted.", evidence: ["Wrote settings.json dropping theme."] });
				}
				if (req.args.includes("chat")) {
					return okJson({ id: "n1", summary: "Dropped keys.", explanation: "Theme and font were omitted.", evidence: ["Wrote settings.json dropping theme."], chat_text: "CHAT_CONTEXT_BODY" });
				}
				return okJson({});
			});
			await h.emit("session_start");
			let renderedDetail: string[] = [];
			h.setOnCustomOverlay(overlay => {
				expect(overlay.options?.overlay).toBe(true);
				renderedDetail = overlay.render(80);
				overlay.handleInput("\x1b[200~1\x1b[201~");
				overlay.handleInput("x");
				if (initialEditor) h.setEditorTextRaw(initialEditor);
				overlay.handleInput("2");
			});
			expect(h.pressKey({ id: "1" })).toBe(true);
			await h.flush();

			const detailText = renderedDetail.join("\n");
			expect(detailText).toContain("Dropped keys.");
			expect(detailText).toContain("Theme and font were omitted.");
			expect(detailText).toContain("> Wrote settings.json dropping theme.");
			expect(detailText).toContain(DETAIL_OPTIONS_ROW);
			if (initialEditor === "") {
				expect(h.setEditorCalls).toEqual(["CHAT_CONTEXT_BODY"]);
				expect(h.pasteCalls).toEqual([]);
			} else {
				expect(h.setEditorCalls).toEqual([]);
				expect(h.pasteCalls).toEqual(["CHAT_CONTEXT_BODY"]);
				expect(h.ctx.ui.getEditorText()).toBe("existing draft CHAT_CONTEXT_BODY");
			}
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);
			expect(h.appendedEntries.at(-1)?.data).toEqual({ ignoredInARow: 0, skip: ["n1"] });
		}
	});

	test("detail overlay handles Understood (1), Dismiss (0), and Esc back to band", async () => {
		for (const [input, expectedAction] of [["1", "known"], ["0", "dismissed"], ["\x1b", null]] as const) {
			let active = [{ id: "n1", topic: "t1", summary: "Note summary.", expanded: false }];
			const h = createHarness(req => {
				if (req.args.includes("active")) return okJson({ notes: active, notices: [] });
				if (req.args.includes("more")) return okJson({ id: "n1", summary: "Note summary.", explanation: "Details.", evidence: ["Quote."] });
				if (req.args.includes("act")) { active = []; return okJson({ id: "n1", status: expectedAction }); }
				return okJson({});
			});
			await h.emit("session_start");
			h.setOnCustomOverlay(overlay => overlay.handleInput(input));
			expect(h.pressKey({ id: "1" })).toBe(true);
			await h.flush();
			const actCalls = h.calls.filter(c => c.args.includes("act"));
			if (expectedAction === null) {
				expect(actCalls).toHaveLength(1);
				expect(h.renderBand(80)?.[0]).toBe("Heads up · Note summary.");
			} else {
				expect(actCalls).toHaveLength(2);
				expect(actCalls[1]!.args).toContain(expectedAction);
				expect(h.widgets.has(WIDGET_KEY)).toBe(false);
			}
		}
	});

	test("inactive modes, missing UI/composer, subagent sessions, and focused subagent view", async () => {
		for (const cfg of [{ mode: "rpc" as const }, { mode: "print" as const }, { mode: "json" as const }, { hasUI: false }, { hasComposer: false }, { agentKind: "sub" as const }]) {
			const h = createHarness(() => okJson({ notes: [], notices: [] }), cfg);
			await h.emit("session_start");
			await h.emit("tool_result", { toolCallId: "t1", isError: false });
			await h.emit("turn_end");
			await h.emit("agent_end", { willContinue: false });
			await h.emit("input", { text: "ysk off", source: "interactive" });
			await h.runCommand("ysk", "status");
			expect(h.calls).toHaveLength(0);
			expect(h.widgets.size).toBe(0);
			expect(h.getKeyHandlerRegistrations()).toBe(0);
			expect(h.notifications).toHaveLength(0);
		}
		const h = createHarness(() => okJson({ notes: [{ id: "n1", topic: "t1", summary: "Main note.", expanded: false }], notices: [] }));
		await h.emit("session_start");
		expect(h.widgets.has(WIDGET_KEY)).toBe(true);
		await h.emit("agent_view_changed", { agentId: "0-Explore", previousAgentId: undefined, sessionId: "sub" });
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		expect(h.pressKey({ id: "2" })).toBe(false);
		await h.emit("input", { text: "subagent message", source: "interactive" });
		expect(h.appendedEntries).toHaveLength(0);
		await h.emit("agent_view_changed", { agentId: undefined, previousAgentId: "0-Explore", sessionId: "sess-1" });
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Main note.");
	});

	test("tool_result counting, turn_end batching, agent_end willContinue, and single-child coalescing", async () => {
		const deferreds: DeferredChild[] = [];
		const customRunner: ChildRunner = request => {
			let resolve!: (res: ChildResult) => void;
			const promise = new Promise<ChildResult>(r => { resolve = r; });
			const entry: DeferredChild = { request, killed: false, resolve };
			deferreds.push(entry);
			return { promise, kill() { entry.killed = true; resolve({ exitCode: null, stdout: "", stderr: "", timedOut: false, killed: true }); } };
		};
		const h = createHarness(() => okJson({}), { customRunner, branch: [{ id: "leaf-1", type: "message", parentId: null }] });

		await h.emit("tool_result", { toolCallId: "t1", isError: false });
		await h.emit("tool_result", { toolCallId: "t2", isError: true });
		await h.emit("tool_result", { toolCallId: "t3", parentToolCallId: "t1", isError: false });
		await h.emit("turn_end");
		expect(deferreds).toHaveLength(1);
		expect(deferreds[0]!.request.timeoutMs).toBe(REVIEW_TIMEOUT_MS);
		expect(JSON.parse(deferreds[0]!.request.stdin!)).toEqual({
			session_id: "sess-1", hook_event_name: "PostToolUse", transcript_path: "/tmp/omp-session.jsonl",
			leaf_id: "leaf-1", cwd: "/tmp/project", tool_count: 2, ignored_in_a_row: 0,
		});

		h.setBranch([{ id: "leaf-1" }, { id: "leaf-2" }]);
		await h.emit("tool_result", { toolCallId: "t4", isError: false });
		await h.emit("turn_end");
		await h.emit("tool_result", { toolCallId: "t5", isError: false });
		await h.emit("tool_result", { toolCallId: "t6", isError: false });
		await h.emit("turn_end");
		await h.emit("agent_end", { willContinue: true });
		expect(deferreds).toHaveLength(1);

		h.setBranch([{ id: "leaf-1" }, { id: "leaf-2" }, { id: "leaf-3" }]);
		await h.emit("agent_end", { willContinue: false });
		expect(deferreds).toHaveLength(1);

		deferreds[0]!.resolve(okJson({ status: "skipped" }));
		await h.flush();
		expect(deferreds).toHaveLength(2);
		expect(deferreds[1]!.request.args).toContain("active");
		deferreds[1]!.resolve(okJson({ notes: [], notices: [] }));
		await h.flush();
		expect(deferreds).toHaveLength(3);
		expect(JSON.parse(deferreds[2]!.request.stdin!)).toMatchObject({ hook_event_name: "PostToolUse", tool_count: 3, leaf_id: "leaf-3" });
		deferreds[2]!.resolve(okJson({ status: "clear" }));
		await h.flush();
		deferreds[3]!.resolve(okJson({ notes: [], notices: [] }));
		await h.flush();
		expect(deferreds).toHaveLength(5);
		expect(JSON.parse(deferreds[4]!.request.stdin!)).toMatchObject({ hook_event_name: "Stop", leaf_id: "leaf-3" });
		deferreds[4]!.resolve(okJson({ status: "clear" }));
	});

	test("input handles mute productions, slash commands, ignores, backoff saturation at 8, reset, and restore", async () => {
		const notes = Array.from({ length: 10 }, (_, i) => ({ id: `n${i + 1}`, topic: `t${i + 1}`, summary: `Note ${i + 1}`, expanded: false }));
		let failMute = false;
		const h = createHarness(req => {
			if (req.args.includes("active")) {
				const skipped = req.args.includes("--skip") ? req.args.slice(req.args.indexOf("--skip") + 1) : [];
				return okJson({ notes: notes.filter(n => !skipped.includes(n.id)), notices: [] });
			}
			if (req.args.includes("event")) {
				const body = JSON.parse(req.stdin!);
				if (body.hook_event_name === "UserPromptSubmit") {
					return failMute
						? { exitCode: 1, stdout: "", stderr: "boom", timedOut: false, killed: false }
						: okJson({ continue: false, systemMessage: `Handled ${body.prompt}` });
				}
				return okJson({ status: "clear" });
			}
			return okJson({ id: "n10", status: "known" });
		});

		await h.emit("session_start");
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Note 1");
		expect(await h.emit("input", { text: "/ysk status", source: "interactive" })).toBeUndefined();
		expect(await h.emit("input", { text: "/help", source: "interactive" })).toBeUndefined();
		expect(h.appendedEntries).toHaveLength(0);

		expect(await h.emit("input", { text: "ysk off", source: "interactive" })).toEqual({ handled: true });
		expect(h.notifications.at(-1)?.message).toBe("Handled ysk off");
		expect(h.calls.filter(c => c.args.includes("event")).at(-1)?.timeoutMs).toBe(INTERACTIVE_TIMEOUT_MS);

		failMute = true;
		expect(await h.emit("input", { text: "ysk on project", source: "interactive" })).toBeUndefined();
		expect(h.notifications.at(-1)?.type).toBe("warning");
		failMute = false;

		for (let i = 1; i <= 9; i += 1) {
			const callsBefore = h.calls.length;
			expect(await h.emit("input", { text: `ordinary prompt ${i}`, source: "interactive" })).toBeUndefined();
			expect(h.calls.length).toBe(callsBefore);
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);
			expect(h.appendedEntries.at(-1)?.data.ignoredInARow).toBe(Math.min(i, 8));
			await h.emit("agent_end", { willContinue: false });
			await h.flush();
		}
		const stops = h.calls
			.filter(c => c.args.includes("event") && JSON.parse(c.stdin!).hook_event_name === "Stop")
			.map(c => JSON.parse(c.stdin!).ignored_in_a_row);
		expect(stops).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 8]);

		await h.emit("session_start");
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Note 10");
		await h.emit("agent_end", { willContinue: false });
		await h.flush();
		expect(JSON.parse(h.calls.filter(c => c.args.includes("event")).at(-1)!.stdin!).ignored_in_a_row).toBe(8);

		expect(h.pressKey({ id: "2" })).toBe(true);
		await h.flush();
		expect(h.appendedEntries.at(-1)?.data.ignoredInARow).toBe(0);
	});

	test("two notes queued shows second only after first is resolved", async () => {
		let notes = [
			{ id: "n1", topic: "t1", summary: "First note.", expanded: false },
			{ id: "n2", topic: "t2", summary: "Second note.", expanded: false },
		];
		const h = createHarness(req => {
			if (req.args.includes("active")) return okJson({ notes, notices: [] });
			notes = notes.slice(1);
			return okJson({ id: "n1", status: "dismissed" });
		});
		await h.emit("session_start");
		expect(h.renderBand(80)?.[0]).toBe("Heads up · First note.");
		expect(h.pressKey({ id: "0" })).toBe(true);
		await h.flush();
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Second note.");
	});

	test("session_switch rebinds; session_clear/branch/tree kills children and skips pre-existing notes while showing later ones", async () => {
		let killedCount = 0;
		let notes = [{ id: "old-1", topic: "old", summary: "Pre-clear note.", expanded: false }];
		const customRunner: ChildRunner = request => {
			if (request.args.includes("event")) {
				let resolve!: (res: ChildResult) => void;
				const promise = new Promise<ChildResult>(r => { resolve = r; });
				return { promise, kill() { killedCount += 1; resolve({ exitCode: null, stdout: "", stderr: "", timedOut: false, killed: true }); } };
			}
			const skipped = request.args.includes("--skip") ? request.args.slice(request.args.indexOf("--skip") + 1) : [];
			return { promise: Promise.resolve(okJson({ notes: notes.filter(n => !skipped.includes(n.id)), notices: [] })), kill() {} };
		};
		const h = createHarness(() => okJson({}), { customRunner });

		await h.emit("session_start");
		expect(h.getKeyHandlerRegistrations()).toBe(1);
		expect(h.activeKeyHandlers.size).toBe(1);
		expect(h.widgets.has(WIDGET_KEY)).toBe(true);

		await h.emit("session_switch", { reason: "new" });
		expect(h.getKeyHandlerRegistrations()).toBe(2);
		expect(h.activeKeyHandlers.size).toBe(1);

		await h.emit("agent_end", { willContinue: false });
		await h.emit("session_clear");
		expect(killedCount).toBe(1);
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		expect(h.appendedEntries.at(-1)?.data.skip).toContain("old-1");

		notes = [...notes, { id: "new-2", topic: "new", summary: "Post-clear note.", expanded: false }];
		await h.emit("session_start");
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Post-clear note.");

		await h.emit("session_branch");
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		expect(h.appendedEntries.at(-1)?.data.skip).toContain("new-2");

		notes = [...notes, { id: "new-3", topic: "t3", summary: "Tree note.", expanded: false }];
		await h.emit("session_start");
		await h.emit("session_tree");
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		expect(h.appendedEntries.at(-1)?.data.skip).toContain("new-3");

		await h.emit("session_shutdown");
		expect(h.activeKeyHandlers.size).toBe(0);
	});

	test("omp act failures, bad JSON, timeouts warn and keep note visible; exit 65/69 shows no band", async () => {
		for (const failure of [
			{ exitCode: 66, stdout: "", stderr: "stale", timedOut: false, killed: false },
			{ exitCode: 0, stdout: "{not json", stderr: "", timedOut: false, killed: false },
			{ exitCode: null, stdout: "", stderr: "", timedOut: true, killed: true },
		]) {
			const h = createHarness(req =>
				req.args.includes("active")
					? okJson({ notes: [{ id: "n1", topic: "t1", summary: "Stay visible.", expanded: false }], notices: [] })
					: failure,
			);
			await h.emit("session_start");
			expect(h.pressKey({ id: "2" })).toBe(true);
			await h.flush();
			expect(h.notifications.at(-1)?.type).toBe("warning");
			expect(h.widgets.has(WIDGET_KEY)).toBe(true);
			expect(h.appendedEntries).toHaveLength(0);
		}
		for (const code of [69, 65]) {
			const h = createHarness(req =>
				req.args.includes("event")
					? { exitCode: code, stdout: JSON.stringify({ status: "transcript_unavailable" }), stderr: "", timedOut: false, killed: false }
					: okJson({ notes: [], notices: [] }),
			);
			await h.emit("agent_end", { willContinue: false });
			await h.flush();
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		}
	});

	test("/ysk command runs status, notes, off/on, and rejects invalid arguments", async () => {
		const h = createHarness(req => {
			if (req.args.includes("status")) return okJson({ sessions: [], total_checks: 0 });
			if (req.args.includes("notes")) return okJson({ notes: [], candidates: [] });
			if (req.args.includes("event")) return okJson({ continue: false, systemMessage: `Muted via ${JSON.parse(req.stdin!).prompt}` });
			return okJson({ notes: [], notices: [] });
		});
		await h.runCommand("ysk", 'status --cwd "/tmp/my dir" --limit 5 --skipped');
		const statusCall = h.calls.find(c => c.args.includes("status"))!;
		expect(statusCall.args).toEqual(["/fake/you_should_know.py", "status", "--cwd", "/tmp/my dir", "--limit", "5", "--skipped"]);
		expect(statusCall.timeoutMs).toBe(INTERACTIVE_TIMEOUT_MS);
		expect(JSON.parse(h.notifications.at(-1)!.message)).toEqual({ sessions: [], total_checks: 0 });

		await h.runCommand("ysk", "notes");
		expect(JSON.parse(h.notifications.at(-1)!.message)).toEqual({ notes: [], candidates: [] });
		await h.runCommand("ysk", "off project");
		expect(h.notifications.at(-1)?.message).toBe("Muted via ysk off project");

		const beforeBad = h.calls.length;
		for (const bad of ["", "bogus", "status --limit 0", "status --cwd", "off extra"]) {
			await h.runCommand("ysk", bad);
			expect(h.notifications.at(-1)?.type).toBe("warning");
		}
		expect(h.calls.length).toBe(beforeBad);
	});

	test("default export is a function with type-only host imports and valid packaging", () => {
		expect(typeof defaultExtension).toBe("function");
		const root = path.resolve(import.meta.dir, "..");
		const source = fs.readFileSync(path.join(root, "omp/you-should-know.ts"), "utf8");
		expect(source).not.toMatch(/import\s+(?!type\s)[^;]*@oh-my-pi/);
		const pkg = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
		expect(pkg.omp.extensions).toEqual(["./omp/you-should-know.ts"]);
		const marketplace = JSON.parse(fs.readFileSync(path.join(root, ".omp-plugin/marketplace.json"), "utf8"));
		expect(marketplace.name).toBe("you-should-know");
		expect(marketplace.owner.name).toBe("Ilia Alshanetsky");
		expect(marketplace.plugins[0].name).toBe("you-should-know");
		expect(marketplace.plugins[0].source).toBe("./");
	});

	test("defaultChildRunner executes real Python engine end-to-end and enforces timeouts", async () => {
		const root = path.resolve(import.meta.dir, "..");
		const script = path.join(root, "scripts", "you_should_know.py");
		const tmpDir = fs.mkdtempSync(path.join("/tmp", "ysk-omp-bun-"));
		try {
			const res = await defaultChildRunner({
				command: process.env.YSK_PYTHON || "python3",
				args: [script, "--data-dir", tmpDir, "omp", "active", "--session", "bun-smoke"],
				timeoutMs: INTERACTIVE_TIMEOUT_MS,
				setTimeout: (cb, ms) => globalThis.setTimeout(cb, ms),
				clearTimer: h => globalThis.clearTimeout(h as ReturnType<typeof setTimeout>),
			}).promise;
			expect(res.exitCode).toBe(0);
			expect(res.timedOut).toBe(false);
			expect(JSON.parse(res.stdout)).toEqual({ notes: [], notices: [] });

			const slow = await defaultChildRunner({
				command: process.env.YSK_PYTHON || "python3",
				args: ["-c", "import time; time.sleep(5)"],
				timeoutMs: 50,
				setTimeout: (cb, ms) => globalThis.setTimeout(cb, ms),
				clearTimer: h => globalThis.clearTimeout(h as ReturnType<typeof setTimeout>),
			}).promise;
			expect(slow.timedOut).toBe(true);
			expect(slow.killed).toBe(false);
		} finally {
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	test("stale refreshBand cannot resurrect ignored note and openDetail aborts when subagent focuses mid-fetch", async () => {
		const deferreds: DeferredChild[] = [];
		const customRunner: ChildRunner = request => {
			let resolve!: (res: ChildResult) => void;
			const promise = new Promise<ChildResult>(r => { resolve = r; });
			const entry: DeferredChild = { request, killed: false, resolve };
			deferreds.push(entry);
			return { promise, kill() { entry.killed = true; resolve({ exitCode: null, stdout: "", stderr: "", timedOut: false, killed: true }); } };
		};
		const h = createHarness(() => okJson({}), { customRunner });
		let overlayOpened = false;
		h.setOnCustomOverlay(() => { overlayOpened = true; });

		const start = h.emit("session_start");
		await h.flush();
		deferreds[0]!.resolve(okJson({ notes: [{ id: "n1", topic: "t1", summary: "Note 1", expanded: false }], notices: [] }));
		await start;

		// Start a background review that triggers refreshBand, then ignore n1 before refresh resolves.
		await h.emit("agent_end", { willContinue: false });
		await h.flush();
		deferreds[1]!.resolve(okJson({ status: "clear" }));
		await h.flush();
		// deferreds[2] is the in-flight active fetch. Ignore n1 now:
		await h.emit("input", { text: "keep working", source: "interactive" });
		deferreds[2]!.resolve(okJson({ notes: [{ id: "n1", topic: "t1", summary: "Note 1", expanded: false }], notices: [] }));
		await h.flush();
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);

		// Now load n2, press 1, focus subagent while `more` is in flight -> overlay must NOT open.
		const restart = h.emit("session_start");
		await h.flush();
		deferreds.at(-1)!.resolve(okJson({ notes: [{ id: "n2", topic: "t2", summary: "Note 2", expanded: false }], notices: [] }));
		await restart;
		expect(h.pressKey({ id: "1" })).toBe(true);
		await h.flush();
		await h.emit("agent_view_changed", { agentId: "0-Sub", previousAgentId: undefined, sessionId: "sub" });
		deferreds.at(-1)!.resolve(okJson({ id: "n2", summary: "Note 2", explanation: "Expl", evidence: ["q"] }));
		await h.flush();
		expect(overlayOpened).toBe(false);
	});

	test("focused subagent spawns zero children, records pending tools and Stop, then flushes on return", async () => {
		const note = { id: "n1", topic: "t1", summary: "Existing note.", expanded: false };
		const h = createHarness(req => {
			if (req.args.includes("active")) return okJson({ notes: [note], notices: [] });
			return okJson({ status: "clear" });
		});
		await h.emit("session_start");
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Existing note.");
		const callsBeforeFocus = h.calls.length;
		const keyRegsBeforeFocus = h.getKeyHandlerRegistrations();

		// Focus subagent, then run tool_result, turn_end, and terminal agent_end.
		await h.emit("agent_view_changed", { agentId: "0-Explore", previousAgentId: undefined, sessionId: "sub" });
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		const setWidgetCalls: Array<{ key: string; content: any }> = [];
		const origSetWidget = h.ctx.ui.setWidget;
		h.ctx.ui.setWidget = (key: string, content: any, options?: any) => {
			setWidgetCalls.push({ key, content });
			origSetWidget(key, content, options);
		};

		await h.emit("tool_result", { toolCallId: "t1", isError: false });
		await h.emit("tool_result", { toolCallId: "t2", isError: true });
		await h.emit("tool_result", { toolCallId: "t3", parentToolCallId: "t1", isError: false });
		await h.emit("turn_end");
		await h.emit("agent_end", { willContinue: false });
		await h.flush();

		expect(h.calls.length).toBe(callsBeforeFocus);
		expect(setWidgetCalls).toHaveLength(0);
		expect(h.getKeyHandlerRegistrations()).toBe(keyRegsBeforeFocus);
		expect(h.pressKey({ id: "2" })).toBe(false);

		// Return to main view: band restored, one Stop child, one omp active child.
		h.ctx.ui.setWidget = origSetWidget;
		const callsBeforeReturn = h.calls.length;
		await h.emit("agent_view_changed", { agentId: undefined, previousAgentId: "0-Explore", sessionId: "sess-1" });
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Existing note.");
		await h.flush();

		const returnCalls = h.calls.slice(callsBeforeReturn);
		const stopCalls = returnCalls.filter(
			c => c.args.includes("event") && JSON.parse(c.stdin!).hook_event_name === "Stop",
		);
		const activeCalls = returnCalls.filter(c => c.args.includes("active"));
		const postToolCalls = returnCalls.filter(
			c => c.args.includes("event") && JSON.parse(c.stdin!).hook_event_name === "PostToolUse",
		);
		expect(stopCalls).toHaveLength(1);
		expect(activeCalls).toHaveLength(1);
		expect(postToolCalls).toHaveLength(0);

		// Next turn_end flushes the previously counted 2 direct tools as one PostToolUse child.
		const callsBeforeNextTurn = h.calls.length;
		await h.emit("turn_end");
		await h.flush();
		const nextTurnCalls = h.calls.slice(callsBeforeNextTurn);
		const nextPostTool = nextTurnCalls.filter(
			c => c.args.includes("event") && JSON.parse(c.stdin!).hook_event_name === "PostToolUse",
		);
		expect(nextPostTool).toHaveLength(1);
		expect(JSON.parse(nextPostTool[0]!.stdin!).tool_count).toBe(2);
	});

	test("focus change while review child is in flight defers refreshBand and keeps published note", async () => {
		const deferreds: DeferredChild[] = [];
		const customRunner: ChildRunner = request => {
			let resolve!: (res: ChildResult) => void;
			const promise = new Promise<ChildResult>(r => { resolve = r; });
			const entry: DeferredChild = { request, killed: false, resolve };
			deferreds.push(entry);
			return {
				promise,
				kill() {
					entry.killed = true;
					resolve({ exitCode: null, stdout: "", stderr: "", timedOut: false, killed: true });
				},
			};
		};
		const h = createHarness(() => okJson({}), { customRunner });
		const start = h.emit("session_start");
		await h.flush();
		deferreds[0]!.resolve(okJson({ notes: [], notices: [] }));
		await start;

		// Start a Stop review in main view, then focus subagent while it is still running.
		await h.emit("agent_end", { willContinue: false });
		await h.flush();
		expect(deferreds).toHaveLength(2);
		await h.emit("agent_view_changed", { agentId: "0-Explore", previousAgentId: undefined, sessionId: "sub" });

		// In-flight review completes and publishes a note while subagent is focused -> no omp active spawned yet.
		deferreds[1]!.resolve(okJson({ status: "finding", note: { id: "pub-1" } }));
		await h.flush();
		expect(deferreds).toHaveLength(2);
		expect(h.widgets.has(WIDGET_KEY)).toBe(false);

		// Returning to main runs omp active once and surfaces the published note.
		await h.emit("agent_view_changed", { agentId: undefined, previousAgentId: "0-Explore", sessionId: "sess-1" });
		await h.flush();
		expect(deferreds).toHaveLength(3);
		expect(deferreds[2]!.request.args).toContain("active");
		deferreds[2]!.resolve(
			okJson({ notes: [{ id: "pub-1", topic: "t", summary: "Published mid-focus.", expanded: false }], notices: [] }),
		);
		await h.flush();
		expect(h.renderBand(80)?.[0]).toBe("Heads up · Published mid-focus.");
	});

	test("toggling focused view twice without tool activity spawns no child and invents no pending Stop", async () => {
		const h = createHarness(() => okJson({ notes: [], notices: [] }));
		await h.emit("session_start");
		const before = h.calls.length;

		await h.emit("agent_view_changed", { agentId: "0-Explore", previousAgentId: undefined, sessionId: "sub" });
		await h.emit("agent_view_changed", { agentId: undefined, previousAgentId: "0-Explore", sessionId: "sess-1" });
		await h.emit("agent_view_changed", { agentId: "0-Explore", previousAgentId: undefined, sessionId: "sub" });
		await h.emit("agent_view_changed", { agentId: undefined, previousAgentId: "0-Explore", sessionId: "sess-1" });
		await h.flush();

		expect(h.calls.length).toBe(before);
	});

	test("agent_end with willContinue true while focused records nothing and sends nothing on return", async () => {
		const h = createHarness(() => okJson({ notes: [], notices: [] }));
		await h.emit("session_start");
		const before = h.calls.length;

		await h.emit("agent_view_changed", { agentId: "0-Explore", previousAgentId: undefined, sessionId: "sub" });
		await h.emit("agent_end", { willContinue: true });
		await h.flush();
		expect(h.calls.length).toBe(before);

		await h.emit("agent_view_changed", { agentId: undefined, previousAgentId: "0-Explore", sessionId: "sess-1" });
		await h.flush();
		expect(h.calls.length).toBe(before);
	});

	test("muted session_clear, session_branch, and session_tree persist pre-clear notes via --include-muted and show later notes after unmute", async () => {
		for (const eventName of ["session_clear", "session_branch", "session_tree"] as const) {
			let muted = false;
			let notes = [{ id: "pre-1", topic: "t-pre", summary: "Pre-clear note.", expanded: false }];
			const h = createHarness(req => {
				if (req.args.includes("event")) {
					const payload = JSON.parse(req.stdin!);
					if (payload.hook_event_name === "UserPromptSubmit") {
						const normalized = String(payload.prompt).trim().toLowerCase();
						if (normalized === "ysk off") muted = true;
						if (normalized === "ysk on") muted = false;
						return okJson({ continue: false, systemMessage: muted ? "Muted" : "Unmuted" });
					}
					return okJson({ status: "clear" });
				}
				const includeMuted = req.args.includes("--include-muted");
				if (muted && !includeMuted) return okJson({ notes: [], notices: [] });
				const skipIdx = req.args.indexOf("--skip");
				const skipped: string[] = [];
				if (skipIdx >= 0) {
					for (let i = skipIdx + 1; i < req.args.length && !req.args[i]!.startsWith("--"); i += 1) {
						skipped.push(req.args[i]!);
					}
				}
				return okJson({ notes: notes.filter(n => !skipped.includes(n.id)), notices: [] });
			});

			await h.emit("session_start");
			expect(h.renderBand(80)?.[0]).toBe("Heads up · Pre-clear note.");

			expect(await h.emit("input", { text: "ysk off", source: "interactive" })).toEqual({ handled: true });
			expect(muted).toBe(true);
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);

			const beforeReset = h.calls.length;
			await h.emit(eventName);
			const resetActiveCalls = h.calls.slice(beforeReset).filter(c => c.args.includes("active"));
			expect(resetActiveCalls.map(c => c.args.includes("--include-muted"))).toEqual([true, false]);
			expect(h.appendedEntries.at(-1)?.data.skip).toContain("pre-1");
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);

			const beforeUnmute = h.calls.length;
			expect(await h.emit("input", { text: "ysk on", source: "interactive" })).toEqual({ handled: true });
			expect(muted).toBe(false);
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);
			const unmuteActiveCalls = h.calls.slice(beforeUnmute).filter(c => c.args.includes("active"));
			expect(unmuteActiveCalls).toHaveLength(1);
			expect(unmuteActiveCalls[0]!.args).not.toContain("--include-muted");
			expect(unmuteActiveCalls[0]!.args).toContain("--skip");

			await h.emit("agent_end", { willContinue: false });
			await h.flush();
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);

			notes = [...notes, { id: "post-1", topic: "t-post", summary: "Post-clear note.", expanded: false }];
			const beforePost = h.calls.length;
			await h.emit("agent_end", { willContinue: false });
			await h.flush();
			expect(h.renderBand(80)?.[0]).toBe("Heads up · Post-clear note.");
			expect(
				h.calls.slice(beforePost).filter(c => c.args.includes("active")).every(c => !c.args.includes("--include-muted")),
			).toBe(true);
		}
	});

	test("returning to main with pending refresh collapses into pending Stop (one Stop, one active) and runs one active without Stop", async () => {
		for (const withPendingStop of [true, false]) {
			const deferreds: DeferredChild[] = [];
			const customRunner: ChildRunner = request => {
				let resolve!: (res: ChildResult) => void;
				const promise = new Promise<ChildResult>(r => { resolve = r; });
				const entry: DeferredChild = { request, killed: false, resolve };
				deferreds.push(entry);
				return {
					promise,
					kill() {
						entry.killed = true;
						resolve({ exitCode: null, stdout: "", stderr: "", timedOut: false, killed: true });
					},
				};
			};
			const h = createHarness(() => okJson({}), { customRunner });
			const start = h.emit("session_start");
			await h.flush();
			deferreds[0]!.resolve(okJson({ notes: [], notices: [] }));
			await start;

			for (let i = 0; i < 6; i += 1) await h.emit("tool_result", { toolCallId: `t${i}`, isError: false });
			await h.emit("turn_end");
			await h.flush();
			expect(deferreds).toHaveLength(2);

			await h.emit("agent_view_changed", { agentId: "0-Explore", previousAgentId: undefined, sessionId: "sub" });
			if (withPendingStop) {
				await h.emit("tool_result", { toolCallId: "t-sub", isError: false });
				await h.emit("turn_end");
				await h.emit("agent_end", { willContinue: false });
			}
			deferreds[1]!.resolve(okJson({ status: withPendingStop ? "pending" : "finding", note: { id: "pt-1" } }));
			await h.flush();
			expect(deferreds).toHaveLength(2);

			await h.emit("agent_view_changed", { agentId: undefined, previousAgentId: "0-Explore", sessionId: "sess-1" });
			await h.flush();
			const expectedSummary = withPendingStop ? "Published by Stop." : "Published by PostToolUse.";
			for (let i = 2; i < deferreds.length; i += 1) {
				const req = deferreds[i]!.request;
				deferreds[i]!.resolve(
					req.args.includes("active")
						? okJson({ notes: [{ id: "n-after", topic: "t", summary: expectedSummary, expanded: false }], notices: [] })
						: okJson({ status: "finding", note: { id: "n-after" } }),
				);
				await h.flush();
			}
			const afterReturn = deferreds
				.slice(2)
				.map(d => (d.request.args.includes("active") ? "active" : JSON.parse(d.request.stdin!).hook_event_name));
			expect(afterReturn).toEqual(withPendingStop ? ["Stop", "active"] : ["active"]);
			expect(h.renderBand(80)?.[0]).toBe(`Heads up · ${expectedSummary}`);
		}
	});
});
