import { describe, expect, test } from "bun:test";
import * as fs from "node:fs";
import * as path from "node:path";
import defaultExtension, {
	BAND_OPTIONS_ROW,
	clipWidth,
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
		scriptPath?: string;
		runEphemeralTurn?: ((options: any) => Promise<any>) | undefined;
		models?: { current?: () => { provider: string; id: string } | undefined };
		setTimeout?: (cb: () => void, ms: number) => unknown;
		clearTimer?: (handle: unknown) => void;
	},
) {
	const handlers = new Map<string, Array<(event: any, ctx: any) => any>>();
	const commands = new Map<string, (args: string, ctx: any) => Promise<void>>();
	const appendedEntries: Array<{ customType: string; data: any }> = [];
	const sendMessageCalls: any[] = [];
	const sendUserMessageCalls: any[] = [];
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
		sendMessage(msg: any) {
			sendMessageCalls.push(msg);
		},
		sendUserMessage(msg: any) {
			sendUserMessageCalls.push(msg);
		},
	};

	const ctx: any = {
		mode: overrides?.mode ?? "tui",
		hasUI: overrides?.hasUI ?? true,
		cwd: overrides?.cwd ?? "/tmp/project",
		agent: { kind: overrides?.agentKind ?? "main", id: "Main", name: "main", depth: 0 },
		setTimeout: overrides?.setTimeout ?? (() => nextTimerId++),
		clearTimer: overrides?.clearTimer ?? (() => {}),
		...(overrides && "runEphemeralTurn" in overrides ? { runEphemeralTurn: overrides.runEphemeralTurn } : {}),
		...(overrides?.models ? { models: overrides.models } : {}),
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

	createYouShouldKnowExtension({
		runChild: runner,
		scriptPath: overrides?.scriptPath ?? "/fake/you_should_know.py",
	})(pi);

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
		ctx, calls, notifications, widgets, setEditorCalls, pasteCalls, appendedEntries, sendMessageCalls,
		sendUserMessageCalls, activeKeyHandlers,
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

	test("clipWidth counts terminal cells and keeps graphemes whole", () => {
		expect([5, 6, 7].map(width => clipWidth("日本語", width))).toEqual(["日本…", "日本語", "日本語"]);
		expect([2, 3, 4].map(width => clipWidth("abc", width))).toEqual(["a…", "abc", "abc"]);
		expect([1, 2, 3, 4].map(width => clipWidth("👩‍💻👩‍💻", width))).toEqual(["…", "…", "👩‍💻…", "👩‍💻👩‍💻"]);
		expect([0, 1].map(width => clipWidth("日本語", width))).toEqual(["", "…"]);
	});

	test("detail rows fit the view in cells, so omp cuts none of a wide or tabbed note", async () => {
		const summary = "移行処理でlocaleカラムが削除されました";
		const explanation = "移行処理はusers.localeカラムを削除しましたが、要約では何も削除されていないと説明されていました。";
		const evidence = ["\t\t\tif (config.theme && config.font) saveTheme(config);", "👩‍💻".repeat(30)];
		const h = createHarness(req =>
			req.args.includes("active")
				? okJson({ notes: [{ id: "n1", topic: "t1", summary, expanded: false }], notices: [] })
				: okJson({ id: "n1", summary, explanation, evidence }));
		await h.emit("session_start");
		const views = new Map<number, string[]>();
		h.setOnCustomOverlay(overlay => {
			for (const width of [1, 3, 4, 40, 41]) views.set(width, overlay.render(width));
			overlay.handleInput("\x1b");
		});
		expect(h.pressKey({ id: "1" })).toBe(true);
		await h.flush();
		expect(views.size).toBe(5);
		for (const [width, rows] of views) {
			// omp draws a tab as 3 cells.
			for (const row of rows) expect(Bun.stringWidth(row.replaceAll("\t", "   "))).toBeLessThanOrEqual(width);
		}
		for (const width of [40, 41]) {
			const rows = views.get(width)!;
			const shown = rows.map(row => row.replace(/^> /, "")).join("").replace(/\s/g, "");
			for (const text of [summary, explanation, ...evidence]) expect(shown).toContain(text.replace(/\s/g, ""));
			expect(rows).toContain(">          if (config.theme &&");
			for (const row of rows.filter(r => r.includes("💻"))) expect(row).toMatch(/^> (👩‍💻)+$/u);
		}
		// Too narrow for a wide character after the "> " prefix: one marked row, not an endless loop.
		expect(views.get(3)!.at(-3)).toBe("> …");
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

function reviewReq(id: number, extra: Record<string, unknown> = {}): Record<string, unknown> {
	return { ysk: "review_request", id, kind: "finding", prompt: "p", timeout_seconds: 30, max_context_bytes: 960_000, backoff: {}, ...extra };
}

function writeOmpTranscriptFixture(filePath: string, suffix = ""): void {
	const rows = [
		{ type: "session", version: 3, id: "sess-real", timestamp: "2026-12-21T00:00:00Z", cwd: path.dirname(filePath) },
		{ type: "message", id: "e1", parentId: null, message: { role: "user", content: `Update settings safely.${suffix}` } },
		{ type: "message", id: "e2", parentId: "e1", message: { role: "assistant", content: [{ type: "toolCall", id: "tc1", name: "write", arguments: { path: "settings.json" } }], stopReason: "toolUse" } },
		{ type: "message", id: "e3", parentId: "e2", message: { role: "toolResult", toolCallId: "tc1", content: [{ type: "text", text: `Wrote settings.json dropping theme and font.${suffix}` }] } },
		{ type: "message", id: "e4", parentId: "e3", message: { role: "assistant", content: [{ type: "text", text: "Done." }], stopReason: "stop" } },
	];
	fs.writeFileSync(filePath, `${rows.map(r => JSON.stringify(r)).join("\n")}\n`, "utf8");
}

function createProtocolDriver(requestsToSend: Array<Record<string, unknown>>, finalResult: ChildResult = okJson({ status: "clear" })) {
	const receivedReplies: Array<Record<string, unknown>> = [];
	const runner: ChildRunner = request => {
		if (!request.args.includes("event") || !request.onLine) {
			return { promise: Promise.resolve(okJson({ notes: [], notices: [] })), kill() {} };
		}
		let idx = 0;
		let killed = false;
		let resolveOuter!: (res: ChildResult) => void;
		const promise = new Promise<ChildResult>(resolve => { resolveOuter = resolve; });
		const sendNext = () => {
			if (killed) return;
			if (idx >= requestsToSend.length) { resolveOuter(finalResult); return; }
			const routed = request.onLine!(JSON.stringify(requestsToSend[idx++]!), replyLine => {
				receivedReplies.push(JSON.parse(replyLine));
				queueMicrotask(sendNext);
			});
			expect(routed).toBe(true);
		};
		queueMicrotask(sendNext);
		return {
			promise,
			kill() { killed = true; request.onAbort?.(); resolveOuter({ exitCode: 143, stdout: "", stderr: "", timedOut: false, killed: true }); },
		};
	};
	return { runner, receivedReplies };
}

async function waitUntil(pred: () => boolean, timeoutMs = 5000): Promise<void> {
	const deadline = Date.now() + timeoutMs;
	while (!pred()) {
		if (Date.now() >= deadline) throw new Error("Timed out waiting for condition");
		await new Promise(resolve => globalThis.setTimeout(resolve, 10));
	}
}

describe("omp in-process side-turn reviewer", () => {
	test("Stop review with real Python engine follows session model, /model switch, options, and usage without session mutations", async () => {
		const root = path.resolve(import.meta.dir, "..");
		const scriptPath = path.join(root, "scripts", "you_should_know.py");
		const tmpDir = fs.mkdtempSync(path.join("/tmp", "ysk-omp-sideturn-"));
		const dataDir = path.join(tmpDir, "data");
		const sessionFile = path.join(tmpDir, "session.jsonl");
		writeOmpTranscriptFixture(sessionFile);
		const prevDataDir = process.env.YSK_DATA_DIR;
		process.env.YSK_DATA_DIR = dataDir;
		try {
			let currentModel = { provider: "anthropic", id: "claude-opus-4-6" };
			const seenOptions: any[] = [];
			let callNo = 0;
			const h = createHarness(() => okJson({}), {
				customRunner: defaultChildRunner,
				scriptPath,
				sessionId: "sess-real",
				sessionFile,
				cwd: tmpDir,
				branch: [{ id: "e1" }, { id: "e4" }],
				setTimeout: (cb, ms) => globalThis.setTimeout(cb, ms),
				clearTimer: handle => globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>),
				models: { current: () => currentModel },
				runEphemeralTurn: async opts => {
					seenOptions.push(opts);
					callNo += 1;
					if (callNo === 1) {
						opts.onUsage({ usage: { input: 100, cacheRead: 25, output: 15 } });
						opts.onUsage({ usage: { input: 40, cacheRead: 5, output: 10 } });
						return {
							replyText: JSON.stringify({
								no_finding: null,
								finding: { topic: "settings.json dropped keys", summary: "Writing settings.json dropped theme and font.", explanation: "Tool output showed keys were lost.", evidence: ["Wrote settings.json dropping theme and font."], agent_still_working: false, assistant_claim: false },
							}),
							assistantMessage: { stopReason: "stop", usage: { input: 40, cacheRead: 5, output: 10 } },
						};
					}
					if (callNo === 2) {
						opts.onUsage({ usage: { input: 80, cacheRead: 10, output: 20 } });
						return {
							replyText: JSON.stringify({ confirmed: true, reason: "Still unresolved.", evidence: ["Wrote settings.json dropping theme and font."] }),
							assistantMessage: { stopReason: "stop", usage: { input: 80, cacheRead: 10, output: 20 } },
						};
					}
					opts.onUsage({ usage: { input: 50, cacheRead: 0, output: 12 } });
					return {
						replyText: JSON.stringify({ finding: null, no_finding: { category: "no_concern", reason: "No new concern." } }),
						assistantMessage: { stopReason: "stop", usage: { input: 50, cacheRead: 0, output: 12 } },
					};
				},
			});

			await h.emit("session_start");
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => h.widgets.has(WIDGET_KEY));

			expect(h.renderBand(100)?.[0]).toBe("Heads up · Writing settings.json dropped theme and font.");
			expect(seenOptions).toHaveLength(2);
			for (const opts of seenOptions) {
				expect(opts).toMatchObject({ tools: false, minimizeEffort: true, maxTokens: 8192, maxContextBytes: 960_000, dedupeReply: false, replyMaxBytes: 65_536 });
				expect(opts.conversationKey).toMatch(/^ysk:sess-real:\d+$/);
				expect(typeof opts.onUsage).toBe("function");
				expect(opts.signal).toBeInstanceOf(AbortSignal);
				expect("purpose" in opts).toBe(false);
				expect("history" in opts).toBe(false);
			}
			expect(h.appendedEntries).toHaveLength(0);
			expect(h.sendMessageCalls).toHaveLength(0);
			expect(h.sendUserMessageCalls).toHaveLength(0);

			currentModel = { provider: "openai", id: "gpt-5" };
			writeOmpTranscriptFixture(sessionFile, " [turn 2]");
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => callNo === 3);
			await h.runCommand("ysk", "status");
			const status = JSON.parse(h.notifications.at(-1)!.message);
			const byModel = new Map<string, any>(status.model_usage.map((r: any) => [r.model, r]));
			expect(byModel.get("anthropic/claude-opus-4-6")).toMatchObject({ model_source: "host", model_calls: 2, input_tokens: 220, cached_input_tokens: 40, output_tokens: 45 });
			expect(byModel.get("openai/gpt-5")).toMatchObject({ model_source: "host", model_calls: 1, input_tokens: 50, output_tokens: 12 });
		} finally {
			if (prevDataDir === undefined) delete process.env.YSK_DATA_DIR;
			else process.env.YSK_DATA_DIR = prevDataDir;
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	test("reported usage before a model-switch backoff consumes the final review budget", async () => {
		const root = path.resolve(import.meta.dir, "..");
		const tmpDir = fs.mkdtempSync(path.join("/tmp", "ysk-omp-backoff-usage-"));
		const dataDir = path.join(tmpDir, "data");
		const sessionFile = path.join(tmpDir, "session.jsonl");
		writeOmpTranscriptFixture(sessionFile);
		const prevDataDir = process.env.YSK_DATA_DIR;
		process.env.YSK_DATA_DIR = dataDir;
		try {
			fs.mkdirSync(dataDir);
			fs.writeFileSync(path.join(dataDir, "config.toml"), "max_checks_per_session = 2\n");
			let activeModel = { provider: "provider", id: "limited" };
			let called = 0;
			const results: any[] = [];
			const runner: ChildRunner = request => {
				const child = defaultChildRunner(request);
				if (!request.args.includes("event")) return child;
				return {
					kill: () => child.kill(),
					promise: child.promise.then(result => {
						results.push(JSON.parse(result.stdout));
						return result;
					}),
				};
			};
			const h = createHarness(() => okJson({}), {
				customRunner: runner,
				scriptPath: path.join(root, "scripts", "you_should_know.py"),
				sessionId: "sess-backoff-usage",
				sessionFile,
				cwd: tmpDir,
				branch: [{ id: "e1" }, { id: "e4" }],
				setTimeout: (cb, ms) => globalThis.setTimeout(cb, ms),
				clearTimer: handle => globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>),
				models: { current: () => activeModel },
				runEphemeralTurn: async opts => {
					called += 1;
					if (called === 1) throw new Error("HTTP 429 rate limit; retry-after: 300");
					opts.onUsage({ usage: { input: 22, cacheRead: 4, output: 3 } });
					activeModel = { provider: "provider", id: "limited" };
					throw new Error("Active model changed during ephemeral turn; retry.");
				},
			});
			await h.emit("session_start");
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => results.length === 1);
			expect(results[0]).toMatchObject({ status: "error" });

			activeModel = { provider: "provider", id: "open" };
			writeOmpTranscriptFixture(sessionFile, " [turn 2]");
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => results.length === 2);
			expect(results[1]).toMatchObject({
				status: "skipped", reason: "reviewer rate limit backoff",
				usage: { input_tokens: 22, cached_input_tokens: 4, output_tokens: 3 },
				model: null, model_source: "host",
			});

			activeModel = { provider: "provider", id: "open" };
			writeOmpTranscriptFixture(sessionFile, " [turn 3]");
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => results.length === 3);
			expect(results[2]).toMatchObject({ status: "skipped", reason: "budget exhausted" });
			expect(called).toBe(2);
			await h.runCommand("ysk", "status");
			const status = JSON.parse(h.notifications.at(-1)!.message);
			expect(status.model_usage.find((row: any) => row.model === null)).toMatchObject({
				model_source: "host", model_calls: 1, input_tokens: 22,
				cached_input_tokens: 4, output_tokens: 3, usage_unknown_calls: 0,
			});
		} finally {
			if (prevDataDir === undefined) delete process.env.YSK_DATA_DIR;
			else process.env.YSK_DATA_DIR = prevDataDir;
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}
	});

	test("event model is read at child spawn time rather than review queue time", async () => {
		let currentModel = { provider: "anthropic", id: "claude-opus-4-6" };
		const deferreds: DeferredChild[] = [];
		const customRunner: ChildRunner = request => {
			let resolve!: (res: ChildResult) => void;
			const promise = new Promise<ChildResult>(r => { resolve = r; });
			const entry: DeferredChild = { request, killed: false, resolve };
			deferreds.push(entry);
			return { promise, kill() { entry.killed = true; resolve({ exitCode: null, stdout: "", stderr: "", timedOut: false, killed: true }); } };
		};
		const h = createHarness(() => okJson({}), { customRunner, models: { current: () => currentModel } });
		await h.emit("tool_result", { toolCallId: "t1", isError: false });
		await h.emit("turn_end");
		expect(JSON.parse(deferreds[0]!.request.stdin!).model).toBe("anthropic/claude-opus-4-6");

		await h.emit("agent_end", { willContinue: false });
		currentModel = { provider: "openai", id: "gpt-5" };
		deferreds[0]!.resolve(okJson({ status: "skipped" }));
		await h.flush();
		deferreds[1]!.resolve(okJson({ notes: [], notices: [] }));
		await h.flush();
		expect(JSON.parse(deferreds[2]!.request.stdin!).model).toBe("openai/gpt-5");
		deferreds[2]!.resolve(okJson({ status: "clear" }));
	});

	test("maxTokens rejection retries once without maxTokens on rotated key and memoizes provider/id", async () => {
		for (const variant of [
			"Model openai-codex/gpt-5 (openai-codex-responses) does not support maxTokens for ephemeral turns.",
			"Model anthropic/claude-budget (anthropic) requires budget thinking and cannot preserve maxTokens for ephemeral turns.",
		]) {
			let activeModel = variant.includes("openai-codex")
				? { provider: "openai-codex", id: "gpt-5" }
				: { provider: "anthropic", id: "claude-budget" };
			const calls: any[] = [];
			const driver = createProtocolDriver([reviewReq(1), reviewReq(2, { kind: "confirmation" })]);
			const h = createHarness(() => okJson({}), {
				customRunner: driver.runner,
				models: { current: () => activeModel },
				runEphemeralTurn: async opts => {
					calls.push(opts);
					if (calls.length === 1) throw new Error(variant);
					return { replyText: '{"ok":true}', assistantMessage: { stopReason: "stop" } };
				},
			});
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => driver.receivedReplies.length === 2);

			expect(calls).toHaveLength(3);
			expect(calls[0]!.maxTokens).toBe(8192);
			expect("maxTokens" in calls[1]!).toBe(false);
			expect(calls[1]!.conversationKey).not.toBe(calls[0]!.conversationKey);
			expect("maxTokens" in calls[2]!).toBe(false);
			expect(driver.receivedReplies.every(r => r.ok === true)).toBe(true);

			activeModel = { provider: "google", id: "gemini-3" };
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => driver.receivedReplies.length === 4);
			expect(calls[3]!.maxTokens).toBe(8192);
		}
	});

	test("model/session changed rotates key, re-reads current(), retries up to 2 times then yields model_changed", async () => {
		for (const msg of [
			"Active model changed during ephemeral turn; retry.",
			"Active session changed during ephemeral turn; retry.",
		]) {
			let activeModel = { provider: "anthropic", id: "claude-opus-4-6" };
			const seenKeys: string[] = [];
			let attempts = 0;
			const recoverDriver = createProtocolDriver([reviewReq(1)]);
			const h1 = createHarness(() => okJson({}), {
				customRunner: recoverDriver.runner,
				models: { current: () => activeModel },
				runEphemeralTurn: async opts => {
					seenKeys.push(opts.conversationKey);
					if (++attempts === 1) { activeModel = { provider: "openai", id: "gpt-5" }; throw new Error(msg); }
					return { replyText: "{}", assistantMessage: { stopReason: "stop" } };
				},
			});
			await h1.emit("agent_end", { willContinue: false });
			await waitUntil(() => recoverDriver.receivedReplies.length === 1);
			expect(attempts).toBe(2);
			expect(seenKeys[1]).not.toBe(seenKeys[0]);
			expect(recoverDriver.receivedReplies[0]).toMatchObject({ ok: true, model: "openai/gpt-5" });

			const exhaustKeys: string[] = [];
			const exhaustDriver = createProtocolDriver([reviewReq(1)]);
			const h2 = createHarness(() => okJson({}), {
				customRunner: exhaustDriver.runner,
				models: { current: () => ({ provider: "anthropic", id: "claude-opus-4-6" }) },
				runEphemeralTurn: async opts => { exhaustKeys.push(opts.conversationKey); throw new Error(msg); },
			});
			await h2.emit("agent_end", { willContinue: false });
			await waitUntil(() => exhaustDriver.receivedReplies.length === 1);
			expect(exhaustKeys).toHaveLength(3);
			expect(new Set(exhaustKeys).size).toBe(3);
			expect(exhaustDriver.receivedReplies[0]).toMatchObject({ ok: false, category: "model_changed" });
		}
	});

	test("stopReason gate rejects non-stop completions without forwarding reply text and rotates key", async () => {
		const reasons: Array<string | undefined> = ["length", "toolUse", "error", "aborted", undefined, "mystery"];
		const driver = createProtocolDriver(reasons.map((_, i) => reviewReq(i + 1)));
		let idx = 0;
		const seenKeys: string[] = [];
		const h = createHarness(() => okJson({}), {
			customRunner: driver.runner,
			models: { current: () => ({ provider: "anthropic", id: "claude-sonnet-4-6" }) },
			runEphemeralTurn: async opts => {
				seenKeys.push(opts.conversationKey);
				const stopReason = reasons[idx++];
				return {
					replyText: '{"finding":null,"no_finding":{"category":"no_concern","reason":"valid json"}}',
					assistantMessage: stopReason === undefined ? {} : { stopReason },
				};
			},
		});
		await h.emit("agent_end", { willContinue: false });
		await waitUntil(() => driver.receivedReplies.length === reasons.length);
		expect(new Set(seenKeys).size).toBe(reasons.length);
		for (const reply of driver.receivedReplies) {
			expect(reply).toMatchObject({ ok: false, category: "incomplete" });
			expect("reply_text" in reply).toBe(false);
		}
	});

	test("backoff gate blocks limited model on retry, evidence-retry, and confirmation while allowing other model", async () => {
		const future = Math.floor(Date.now() / 1000) + 300;
		const backoff = { "provider/limited": future };
		let activeModel = { provider: "provider", id: "open" };
		const calledModels: string[] = [];
		const driver = createProtocolDriver([reviewReq(1, { backoff }), reviewReq(2, { kind: "confirmation", backoff })]);
		const h = createHarness(() => okJson({}), {
			customRunner: driver.runner,
			models: { current: () => activeModel },
			runEphemeralTurn: async opts => {
				calledModels.push(`${activeModel.provider}/${activeModel.id}`);
				if (calledModels.length === 1) {
					opts.onUsage({ usage: { input: 22, cacheRead: 4, output: 3 } });
					activeModel = { provider: "provider", id: "limited" };
					throw new Error("Active model changed during ephemeral turn; retry.");
				}
				return { replyText: "{}", assistantMessage: { stopReason: "stop" } };
			},
		});
		await h.emit("agent_end", { willContinue: false });
		await waitUntil(() => driver.receivedReplies.length === 2);
		expect(driver.receivedReplies[0]).toMatchObject({ ok: false, category: "backoff", model: "provider/limited", retry_at: future, usage: { input_tokens: 22, cached_input_tokens: 4, output_tokens: 3 } });
		expect(driver.receivedReplies[1]).toMatchObject({ ok: false, category: "backoff", model: "provider/limited", retry_at: future });
		expect(driver.receivedReplies[1]!.usage).toEqual({});
		expect(calledModels).toEqual(["provider/open"]);

		activeModel = { provider: "provider", id: "open" };
		const driver2 = createProtocolDriver([reviewReq(1, { backoff })]);
		const h2 = createHarness(() => okJson({}), {
			customRunner: driver2.runner,
			models: { current: () => activeModel },
			runEphemeralTurn: async () => {
				calledModels.push(`${activeModel.provider}/${activeModel.id}`);
				return { replyText: "{}", assistantMessage: { stopReason: "stop" } };
			},
		});
		await h2.emit("agent_end", { willContinue: false });
		await waitUntil(() => driver2.receivedReplies.length === 1);
		expect(driver2.receivedReplies[0]).toMatchObject({ ok: true, model: "provider/open" });
		expect(calledModels).toEqual(["provider/open", "provider/open"]);
	});

	test("abort via killAndAwaitChildren on clear, branch, tree, switch, and shutdown aborts side turn", async () => {
		for (const trigger of ["session_clear", "session_branch", "session_tree", "session_switch", "session_shutdown"] as const) {
			let capturedSignal: AbortSignal | undefined;
			let childKilled = false;
			const runner: ChildRunner = request => {
				if (!request.args.includes("event") || !request.onLine) {
					return { promise: Promise.resolve(okJson({ notes: [], notices: [] })), kill() {} };
				}
				let resolveOuter!: (res: ChildResult) => void;
				const promise = new Promise<ChildResult>(resolve => { resolveOuter = resolve; });
				queueMicrotask(() => { request.onLine!(JSON.stringify(reviewReq(1)), () => {}); });
				return {
					promise,
					kill() { childKilled = true; resolveOuter({ exitCode: 143, stdout: "", stderr: "", timedOut: false, killed: true }); },
				};
			};
			const h = createHarness(() => okJson({}), {
				customRunner: runner,
				models: { current: () => ({ provider: "anthropic", id: "claude-opus-4-6" }) },
				runEphemeralTurn: opts => new Promise((_, reject) => {
					capturedSignal = opts.signal;
					opts.signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
				}),
			});
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => capturedSignal !== undefined);
			expect(capturedSignal!.aborted).toBe(false);
			await h.emit(trigger);
			expect(capturedSignal!.aborted).toBe(true);
			expect(childKilled).toBe(true);
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);
		}
	});

	test("unavailable, tools_unsupported, context_limit, error categories, timeout, and epoch rotation", async () => {
		for (const mode of ["no-fn", "no-model"] as const) {
			let turnCalls = 0;
			const driver = createProtocolDriver(
				[reviewReq(1)],
				{ exitCode: 69, stdout: JSON.stringify({ status: "unavailable" }), stderr: "", timedOut: false, killed: false },
			);
			const h = createHarness(() => okJson({}), {
				customRunner: driver.runner,
				models: { current: () => (mode === "no-model" ? undefined : { provider: "anthropic", id: "claude-opus-4-6" }) },
				runEphemeralTurn: mode === "no-fn" ? undefined : async () => { turnCalls += 1; return { replyText: "{}", assistantMessage: { stopReason: "stop" } }; },
			});
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => driver.receivedReplies.length === 1);
			await h.flush();
			expect(turnCalls).toBe(0);
			expect(driver.receivedReplies[0]).toMatchObject({ ok: false, category: "unavailable" });
			expect(h.widgets.has(WIDGET_KEY)).toBe(false);
			expect(h.notifications).toHaveLength(0);
		}

		const cases: Array<[string, string]> = [
			["Model cursor/auto (cursor) does not support tools: false for ephemeral turns.", "tools_unsupported"],
			["Model bedrock/claude (bedrock) cannot support tools: false with historical tool calls.", "tools_unsupported"],
			["Ephemeral turn context exceeds the configured 960000-byte limit.", "context_limit"],
			["HTTP 429 Too Many Requests; retry-after: 60", "error"],
			["HTTP 401 unauthorized invalid_api_key", "error"],
			["stream disconnected by peer", "error"],
			["unclassified provider failure", "error"],
		];
		const driver = createProtocolDriver(cases.map((_, i) => reviewReq(i + 1)));
		let idx = 0;
		const seenOpts: any[] = [];
		const h = createHarness(() => okJson({}), {
			customRunner: driver.runner,
			models: { current: () => ({ provider: "anthropic", id: "claude-opus-4-6" }) },
			runEphemeralTurn: async opts => { seenOpts.push(opts); throw new Error(cases[idx++]![0]); },
		});
		await h.emit("agent_end", { willContinue: false });
		await waitUntil(() => driver.receivedReplies.length === cases.length);
		expect(seenOpts).toHaveLength(cases.length);
		expect(seenOpts.every(o => o.tools === false)).toBe(true);
		expect(new Set(seenOpts.map(o => o.conversationKey)).size).toBe(cases.length);
		expect(driver.receivedReplies.map(r => r.category)).toEqual(cases.map(c => c[1]));

		let timeoutCb: (() => void) | null = null;
		const timeoutDriver = createProtocolDriver([reviewReq(1, { timeout_seconds: 5 })]);
		const hTimeout = createHarness(() => okJson({}), {
			customRunner: timeoutDriver.runner,
			models: { current: () => ({ provider: "anthropic", id: "claude-opus-4-6" }) },
			setTimeout: cb => { timeoutCb = cb; return 1; },
			clearTimer: () => {},
			runEphemeralTurn: opts => new Promise((_, reject) => {
				opts.signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
				queueMicrotask(() => timeoutCb?.());
			}),
		});
		await hTimeout.emit("agent_end", { willContinue: false });
		await waitUntil(() => timeoutDriver.receivedReplies.length === 1);
		expect(timeoutDriver.receivedReplies[0]).toMatchObject({ ok: false, category: "timeout" });
	});

	test("rotates conversationKey after engine-rejected replies and non-clean exits, but preserves it after clean success", async () => {
		const runTwoReviews = async (firstResult: ChildResult, firstReplyText: string): Promise<[string, string]> => {
			let run = 0;
			const keys: string[] = [];
			const runner: ChildRunner = request => {
				if (!request.args.includes("event") || !request.onLine) {
					return { promise: Promise.resolve(okJson({ notes: [], notices: [] })), kill() {} };
				}
				const cur = ++run;
				let resolveOuter!: (res: ChildResult) => void;
				const promise = new Promise<ChildResult>(resolve => { resolveOuter = resolve; });
				queueMicrotask(() => {
					request.onLine!(JSON.stringify(reviewReq(1)), () => {
						resolveOuter(cur === 1 ? firstResult : okJson({ status: "clear" }));
					});
				});
				return { promise, kill() { resolveOuter({ exitCode: 143, stdout: "", stderr: "", timedOut: false, killed: true }); } };
			};
			const h = createHarness(() => okJson({}), {
				customRunner: runner,
				models: { current: () => ({ provider: "anthropic", id: "claude-opus-4-6" }) },
				runEphemeralTurn: async opts => {
					keys.push(opts.conversationKey);
					return {
						replyText: keys.length === 1 ? firstReplyText : '{"finding":null,"no_finding":{"category":"no_concern","reason":"ok"}}',
						assistantMessage: { stopReason: "stop" },
					};
				},
			});
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => keys.length === 1);
			await h.flush();
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => keys.length === 2);
			return [keys[0]!, keys[1]!];
		};

		// 27a: host completes with stopReason "stop", engine rejects reply with exit 0 + status "error".
		const badReplies = [
			"",
			"   \n\t ",
			"Here is my prose review without JSON.",
			'{"finding":',
			"[1, 2, 3]",
			"42",
			'{"a":1,"a":2}',
			'{"finding":NaN}',
			"x".repeat(65_537),
			'{"wrong":true}',
		];
		for (const replyText of badReplies) {
			const [k1, k2] = await runTwoReviews(okJson({ status: "error", reason: "rejected" }), replyText);
			expect(k2).not.toBe(k1);
		}

		// 27a live-engine spot check: real Python engine rejects empty stopReason:stop reply and rotates key.
		const root = path.resolve(import.meta.dir, "..");
		const tmpDir = fs.mkdtempSync(path.join("/tmp", "ysk-omp-rot-"));
		const sessionFile = path.join(tmpDir, "session.jsonl");
		writeOmpTranscriptFixture(sessionFile);
		const prevDataDir = process.env.YSK_DATA_DIR;
		process.env.YSK_DATA_DIR = path.join(tmpDir, "data");
		try {
			const liveKeys: string[] = [];
			const h = createHarness(() => okJson({}), {
				customRunner: defaultChildRunner,
				scriptPath: path.join(root, "scripts", "you_should_know.py"),
				sessionId: "sess-rot",
				sessionFile,
				cwd: tmpDir,
				branch: [{ id: "e1" }, { id: "e4" }],
				setTimeout: (cb, ms) => globalThis.setTimeout(cb, ms),
				clearTimer: handle => globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>),
				models: { current: () => ({ provider: "anthropic", id: "claude-opus-4-6" }) },
				runEphemeralTurn: async opts => {
					liveKeys.push(opts.conversationKey);
					return {
						replyText: liveKeys.length === 1 ? "" : '{"finding":null,"no_finding":{"category":"no_concern","reason":"ok"}}',
						assistantMessage: { stopReason: "stop" },
					};
				},
			});
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => liveKeys.length === 1);
			await h.flush();
			await h.emit("agent_end", { willContinue: false });
			await waitUntil(() => liveKeys.length === 2);
			expect(liveKeys[1]).not.toBe(liveKeys[0]);
		} finally {
			if (prevDataDir === undefined) delete process.env.YSK_DATA_DIR;
			else process.env.YSK_DATA_DIR = prevDataDir;
			fs.rmSync(tmpDir, { recursive: true, force: true });
		}

		// 27b: clean success ("clear" or "finding") keeps the same conversationKey.
		for (const status of ["clear", "finding"] as const) {
			const [k1, k2] = await runTwoReviews(okJson({ status }), '{"finding":null,"no_finding":{"category":"no_concern","reason":"ok"}}');
			expect(k2).toBe(k1);
		}

		// 27c: exit 65, 69, 143, non-zero, timedOut, or non-JSON stdout rotates conversationKey.
		const badChildResults: ChildResult[] = [
			{ exitCode: 65, stdout: JSON.stringify({ status: "transcript_unavailable" }), stderr: "", timedOut: false, killed: false },
			{ exitCode: 69, stdout: JSON.stringify({ status: "unavailable" }), stderr: "", timedOut: false, killed: false },
			{ exitCode: 143, stdout: JSON.stringify({ status: "error" }), stderr: "", timedOut: false, killed: false },
			{ exitCode: 1, stdout: "", stderr: "boom", timedOut: false, killed: false },
			{ exitCode: null, stdout: "", stderr: "", timedOut: true, killed: false },
			{ exitCode: 0, stdout: "not valid json", stderr: "", timedOut: false, killed: false },
		];
		for (const badResult of badChildResults) {
			const [k1, k2] = await runTwoReviews(badResult, '{"ok":true}');
			expect(k2).not.toBe(k1);
		}
	});
});
