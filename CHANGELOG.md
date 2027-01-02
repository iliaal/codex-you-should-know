# Changelog

## [Unreleased]

### Fixed

- Preserve Codex and `omp` review outcomes even when a provider reports a
  token counter that SQLite cannot represent. Drop only invalid counters,
  identify them in check diagnostics, and keep valid usage and the review
  budget. Status sums representable counters exactly even when a history or
  model's total exceeds SQLite's signed 64-bit range.

- Require explicit `ysk N` note replies when a complete oversized Codex
  transcript record obscures the latest assistant message. Bare digits are
  passed through rather than accidentally consuming an answer to a question.

- Retain reported token usage and the consumed review-budget slot when an
  `omp` reply reports usage despite a refusal, interruption or backoff.
  A backoff still names the blocked model in diagnostics, but does not
  attribute earlier usage to that model. An unstarted refusal without usage
  still consumes no budget.
- Pass `CODEX_CA_CERTIFICATE` to the Codex reviewer. Behind a TLS-inspecting
  proxy whose certificate was set only there, reviews failed with a
  connection error, although Codex itself could connect.
- Keep a finding awaiting confirmation when the reviewer's provider answers
  with a server error, for example HTTP 500 or 529 in `omp` and 520 in Codex.
  These counted as an unknown failure, which withdrew the finding.
- Pause automatic checks in `omp` after a provider error that names a rate
  limit only by its status, such as `429 status code (no body)`.

### Performance

- Skip terminal-code stripping for ASCII string tool results with ASCII
  string call IDs (or missing IDs) while checking whether the latest Codex
  assistant message is waiting for a reply. Checking synthetic inventory
  review logs with 48 colorized tool outputs of 32, 64 and 128 KiB used
  79.7%, 81.6% and 76.1% less CPU (median paired reductions, seven runs,
  Python 3.12).
  For 48 plain ASCII outputs of 64 and 128 KiB, the paired reductions were
  19.7% and 20.0% with noisier timings; short and non-ASCII/list controls
  showed no consistent difference. The full review reader, reply decision
  and malformed-record errors are unchanged.

- Drop custom-message content from the in-memory `omp` branch index when it
  would never produce a visible transcript frame (display is not true or
  excludeFromContext is true). Preparing review prompts for synthetic inventory
  extension reports with 32, 64 and 128 hidden messages used 64.9%, 77.7% and
  86.2% less traced peak Python memory, respectively (five paired runs, Python
  3.12), with matching prompts, excerpts and checkpoints. Visible custom and
  ordinary tool-result controls retained the same peak memory.

- Release the raw and decoded JSON line buffers before yielding a parsed
  transcript record. Reading a synthetic 18-batch shipment export with
  `read_snapshot()` used 20.5–30.5% less traced peak Python memory on ASCII,
  multilingual and mixed Codex logs (five paired runs, Python 3.12), with
  identical excerpts, offsets and checkpoints. Short logs and ordinary
  `omp` branch-index memory did not show a comparable reduction.

- Avoid rebuilding and encoding the entire Python confirmation prompt at each
  excerpt search step. Preparing synthetic multilingual shipment confirmations
  reduced traced peak memory from 1,255,962 to 778,667 bytes (38.0% less) at
  default context size and from 2,530,011 to 1,480,121 bytes (41.5% less) at
  the larger configured size, with identical prompts and evidence excerpts.
- Validate reviewer text against compiled control-character patterns rather than
  inspecting every character in Python. Decoding and validating synthetic
  inventory-review findings, clear results and confirmations used 59.9% less
  CPU for short excerpts and 17.8% less for 16 KB tool-heavy excerpts (median
  paired reductions); accepted text, errors, and evidence checks match.

- Retain only the role in the branch index for already-ignored `omp`
  developer, manual execution, hook, file mention and summary messages.
  Reading and preparing a review prompt for a synthetic 80-batch inventory
  session with manual Bash/Python output used 63.7% less traced peak memory
  (6,702,102 to 2,432,822 bytes); excerpts, prompts and checkpoints match.
- Drop invisible content blocks from the in-memory `omp` branch index for
  user, assistant, tool-result and custom messages while preserving visible
  text, assistant tool calls, and malformed content checks. A synthetic
  96-turn inventory-review session with thinking and image blocks reduced
  median traced peak memory by 60.2% (7.67 MB to 3.05 MB), with identical
  excerpts and checkpoints.
- Drop unused `details` metadata from the in-memory `omp` branch index for
  recognized user, assistant, tool-result, custom-role and custom-message
  entries. The raw transcript, visible frames and checkpoint hashes remain
  unchanged. A synthetic 96-task inventory review with structured tool
  results reduced median traced peak memory from 8,169,097 to 2,533,953
  bytes (69.0% less).
- Cap retained known-topic history in bounded JSON batches instead of
  repeatedly serializing larger history prefixes. Preparing identical review
  prompts with 600 and 2,400 synthetic inventory-review topics used 47.1% and
  32.6% less CPU (median paired reductions), respectively.

## [0.4.0] - 2026-12-28

### Added

- Added an `oh-my-pi` (`omp`) extension (`omp/you-should-know.ts`), so you can run You Should Know in `omp` TUI sessions with an alert band above the editor, single-key actions (`1`/`2`/`0`), a detail overlay and `/ysk`, sharing topic memory and `config.toml` with Codex. Reviews run in-process on the active session model and are billed to its provider: the Codex CLI is not needed and the `model` setting in `config.toml` is ignored. Each review sends the session context plus the review prompt, capped at 16 × `max_context_chars` bytes, without prompt-cache reuse. It comes with a marketplace catalog, a `package.json` manifest, an `omp` session reader and an `omp` CLI subcommand; existing Codex hooks, bundle contents and state schema are unchanged. To install, run `omp plugin marketplace add iliaal/codex-you-should-know` and `omp plugin install you-should-know@you-should-know`, then restart `omp`.

### Fixed

- Keep each `status` and `notes` report on one SQLite read snapshot.
  A concurrent review could otherwise make totals disagree with recent
  checks, or make a just-confirmed candidate disappear from both lists.

- A failed package rebuild restores the previous owned output. If restoration
  also fails, the previous package is kept in a separate recovery directory
  and its path is reported. If publishing succeeds but removing the backup
  or staging directory fails, the builder reports success and warns with the
  cleanup path instead of reporting a failed build.
- On Linux, headless Codex detection skips command-line reads for non-Codex
  ancestors, so an unavailable or long wrapper argument list no longer hides
  an otherwise identifiable `codex exec` or `codex review` process. Native
  Codex arguments and the nearest-host boundary are still checked.

- `ysk on` and `ysk on project` report when the other mute still blocks
  reviews in this session, instead of claiming reviews are enabled.

- When a reviewer reaches its deadline in the middle of a rate-limit stderr
  line, do not treat an undelimited trailing `Retry-After` number as complete.
  The rate limit is still reported and the normal fallback cooldown applies;
  complete lines, EOF and explicitly delimited delays retain their handling.

- Rejected-evidence diagnostics prefer an exact occurrence of the displayed
  quote before searching for approximate anchors. A quote rejected for its
  source no longer appears to have changed text in repetitive logs; evidence
  validation and rejection reasons are unchanged.

- A finding that awaits confirmation is kept when Codex reports a busy model, a
  full context window, used-up credits or a spend cap. It was withdrawn before.
- `status` names the cause of those Codex errors, and of a missing model,
  instead of `unknown`.
- Findings in colored tool output, such as a red `FAILED` line, reach you
  instead of failing the check: terminal escape sequences and stray control bytes
  are removed from the conversation before review, so quotes can match it.
- Bare answers such as `3` reach the assistant when its choices are headings or
  labels (`### Option 1`, `**A:** Keep`) or its closing question ends in a quote
  or parenthesis, instead of dismissing the note.
- Checking the assistant's message for choices no longer slows down on long runs
  of blank lines: a message with 20,000 took 5 ms instead of 12 s (median of
  3 runs) on Linux x86-64 (Intel Xeon at 2.10 GHz).

- Marking a queued note known or dismissed also removes its pending alert.
  The next notification hook remains read-only if there is nothing else to show.

- A verified development installation reports success even if removing the old
  backup fails, with a warning that identifies the leftover directory. Failed
  backup preparation retains its original error if cleanup also fails. Cleanup
  of the development bundle staging directory likewise warns without changing
  a successful build or masking an earlier build error.

### Performance

- Once the initial review selects its note and topic history, reuse that
  prompt prefix and its UTF-8 byte cost while clipping the conversation.
  Local synthetic Japanese shipment-log reviews with a stub reviewer,
  `max_context_chars=140000`, and 200 tool results/600 known topics or
  350 results/300 topics took median 18.55 instead of 22.75 ms and 21.53
  instead of 24.94 ms (31 interleaved pairs, Python 3.12, Linux x86-64 AMD
  EPYC 9V74; excluding inference). Short and no-history controls showed
  no reliable CPU gain. Prompts, retained history and clipping
  boundaries are unchanged.

- When a byte-budgeted initial or confirmation prompt needs clipping, reuse
  fully retained, marker-free source frames directly and stop budgeting older
  activity once the remaining character budget is exhausted. On local
  synthetic Japanese warehouse-log reviews with a stub reviewer and
  `max_context_chars=200000`, 400, 1,000 and 2,000 tool results took
  21.89 instead of 29.94 ms, 47.97 instead of 78.48 ms, and 59.11 instead
  of 120.75 ms respectively (21 alternating pairs, Linux x86-64 AMD EPYC
  9V74, Python 3.12; reviewer inference excluded). ASCII and shorter
  non-clipping controls showed no reliable improvement. Prompts, evidence
  frames and clipping boundaries are unchanged.
- When the full initial review prompt exceeds its UTF-8 byte budget with
  previous notes, remove the oldest note summaries by their encoded byte
  lengths instead of rebuilding the conversation prompt for each removal.
  Local synthetic reviews of Japanese dispatch logs with 40 saved notes
  and a stub reviewer took 6.08 instead of 11.39 ms (80 tool results) and
  26.25 instead of 46.58 ms (85), on Linux x86-64 AMD EPYC 9V74, Python 3.12
  (17 alternating pairs per workload). Shorter transcripts and histories
  without note trimming showed no reliable gain. Prompts, retained notes,
  known topics and their order are unchanged.
- When the empty-conversation prompt with known/dismissed topics exceeds the
  history byte budget (after pruning older note summaries as needed), find the
  fitting topic prefix without repeatedly reserializing shorter lists. A local
  synthetic review with 600 retained topics and a stub reviewer took 20.78
  instead of 197.50 ms (17 pairs, Linux x86-64 AMD EPYC 9V74, Python 3.12);
  smaller histories had no reliable gain. Prompts and topic order are unchanged.
- Skip reading and hashing all retained session IDs during Stop and status
  cleanup when there are no review lock files. In a local Linux x86-64
  rehearsal (AMD EPYC 9V74, Python 3.12), a Stop hook with 10,000 retained
  sessions and its final check disabled took 35.71 instead of 48.72 ms,
  including Python startup. Lock retention and database cleanup are unchanged.

- The Codex reply-disambiguation scan avoids materializing transcript frames
  when the visible label and body are both ASCII. A synthetic tool-heavy
  session with 240 80 KB tool results used 255,973 instead of 411,251 bytes
  of peak traced Python allocation (38% less); the 120-result, 4 KB control
  used 21,104 instead of 28,151 bytes (25% less), on Linux x86-64
  (AMD EPYC 9V74, Python 3.12). No reliable wall-time gain in the larger
  case; Unicode validation and full review transcript framing are unchanged.
- When review or confirmation prompts exceed the final UTF-8 byte budget,
  reuse each conversation's parsed frames, protected message indexes and body
  sizes across the clipping search. In local synthetic checks with a stub
  reviewer and multilingual tool output, confirmation at the default 60,000
  character context took 22.81 instead of 29.41 ms; a review at a configured
  140,000 character context took 39.71 instead of 59.54 ms (17 paired runs,
  Linux x86-64 AMD EPYC 9V74, Python 3.12). ASCII controls that fit the byte
  budget showed no reliable gain. Prompts and review outcomes are unchanged.
- Finding and confirmation validation stream framed transcript blocks, stopping
  once all quotes and required sources match. With citations halfway through
  a 57,433-character tool-heavy transcript, confirmation validation fell from
  637.04 to 389.69 µs and peak traced Python allocation from 112,889 to 2,517
  bytes (Python 3.11.18, AMD EPYC 9V74 Linux x86-64). Late citations showed no
  clear time change. Quote and source checks are unchanged.
- When clipping transcript or reviewer-excerpt text, search only around each
  cut for an existing truncation marker instead of scanning the preceding
  text. A local synthetic review with 240 80 KB tool results and a stub
  reviewer took 143.82 instead of 159.85 ms (21 pairs, Linux x86-64 AMD EPYC
  9V74, Python 3.12); a 120-result, 4 KB control showed no reliable gain.
  Review prompts and truncation boundaries are unchanged.
- When the latest Codex assistant reply does not end with a question, stop
  scanning choices once two labels match. With synthetic 80- and 240-item
  numbered review summaries, the transcript-reading reply check fell from
  0.282 to 0.159 ms and from 0.505 to 0.178 ms respectively (17 paired runs
  of 1,000 checks, Linux x86-64 AMD EPYC 9V74, Python 3.12). Full prompt-hook
  elapsed time and short, one-label and no-label controls showed no reliable
  gain. Choice detection is unchanged.
- Initial Codex and `omp` review prompts read only the topic, summary and
  status of the latest 40 notes, without loading their detailed explanations
  or evidence. In a synthetic local check with 40 detailed saved notes, eight
  tool results and a stub reviewer, peak traced Python allocation fell from
  869,630 to 756,367 bytes (13%, Linux x86-64 AMD EPYC 9V74, Python 3.12).
  Empty history is unchanged; no reliable time gain. Prompts, note details
  and storage are unchanged.

Exit Codex sessions using the plugin before updating. Start a new session afterward and review and trust any hooks marked modified in `/hooks`.

## [0.3.10] - 2026-12-17

### For contributors

- Pick nesting-test depths that overflow the running Python's JSON limit, so the
  suite and `python3 scripts/dev_update.py` pass on Python 3.14, where 10,000 levels
  can parse. Result-file cases skip when their 64 KiB cap can't hold enough nesting.

### Fixed

- Preserve the complete tool output or message when its framed transcript text
  fits within the review context limit.

- Remove installed keyboard shortcuts even when a multiline TOML value holds
  a copy of their generated blocks. The copied text is preserved byte for byte.

- A pending notification no longer changes the recorded project or display-hook
  timestamp during an automatically skipped headless Codex run.

- Empty display-hook polls and automatically skipped headless polls no longer
  upgrade the local database schema. Pending notes still deliver on an eligible poll.

### Performance

- Resolve repeated saved working directories once when selecting sessions for
  `status --cwd`. On Linux x86-64 (Python 3.12.16), a report from 1,800 sessions
  across 12 projects took 71.09 ms instead of 104.82 ms (15 paired runs).
  The report is unchanged, and symlink changes still take effect on the next call.
- Load `hashlib`, `tomllib` and the assessment helpers (with `difflib`) only when a hook needs them, so `notify` polls and prompt hooks without an active note skip them. On Linux x86-64 (Intel Xeon, Python 3.13.5), a `notify` poll with no queued note took 48.58 ms instead of 56.31 ms (medians of 600 interleaved runs), and a prompt hook with no active note took 50.67 ms instead of 60.12 ms (400 runs). In a 19-call hook sequence, output and stored rows matched the previous release (timestamps excluded).
- Define `Config`, `Finding` and `Session` as named tuples instead of dataclasses, and run the bare `hook` and `notify` commands without building the argument parser, so hooks load neither `dataclasses` nor `inspect` on Python 3.11 to 3.14 (on 3.14 the parser's help formatter imports both). On Linux x86-64 (Intel Xeon @ 2.10GHz, Python 3.13.18), the per-tool review hook took 43.51 ms instead of 62.94 ms when cadence skipped the check, and a `notify` poll with no queued note took 39.75 ms instead of 58.42 ms (medians of 300 interleaved runs each; on Python 3.14.6, 43.79 ms instead of 64.98 ms and 40.08 ms instead of 60.88 ms). Output and stored row counts matched the previous code over 28 hook calls.

Exit Codex sessions using the plugin before updating. Start a new session afterward and review and trust any hooks marked modified in `/hooks`.

## [0.3.9] - 2026-12-14

### Fixed

- Skip database writes on empty notification polls. If SQLite is busy, the display hook leaves queued notes for the next poll or turn end instead of blocking the tool and showing a lock warning.

### Performance

- Check the current note ID first when suppressing a repeated topic, keeping the full scan for older IDs and misses. A synthetic local check for the last of 2,000 notes took 1.32 ms instead of 2.46 ms on AMD EPYC 9V74 Linux x86-64 (Python 3.12.16, stubbed reviewer). Deduplication decisions are unchanged.
- Load the reviewer backend in the review hook only after a check passes the enabled, mute, `final_check` and cadence and cooldown skips, which end most PostToolUse checks by default. On Linux x86-64 (Intel Xeon @ 2.30GHz, Python 3.13.18), the per-tool review hook took 57.08 ms instead of 64.49 ms when cadence skipped the check (medians of 600 interleaved runs each).

- Reuse path resolutions within each notes or candidate listing, without caching
  paths across calls. Listing a project with 100 returned notes and 1,200
  candidates using `notes --all --cwd` took 72.56 ms instead of 179.16 ms on
  AMD EPYC 9V74 Linux x86-64 (Python 3.12.16). JSON output is unchanged.

Exit Codex sessions using the plugin before updating. Start a new session afterward and review and trust any hooks marked modified in `/hooks`.

## [0.3.8] - 2026-12-13

### Fixed

- Reopen an up-to-date database without locking it for schema migrations, reducing contention when Codex sessions run hooks at the same time.

Exit Codex sessions using the plugin before updating. Start a new session afterward and review and trust any hooks marked modified in `/hooks`.

## [0.3.7] - 2026-12-12

### Fixed

- Pass bare answers such as `3` to the assistant when its latest message ends with a full-width (`？`) or Arabic (`؟`) question mark, instead of treating them as note actions.
- Use the saved note without rereading the transcript for explicit mark-known, dismiss, and chat replies, avoiding unrelated transcript errors. On Linux x86-64, the prompt hook for `ysk 3` in a conversation with 2,000 tool results took 61.18 ms instead of 86.52 ms. Bare replies and the details menu still check the conversation.
- Retry an initial review once with instructions to use shorter verbatim quotes when its evidence is absent from the conversation excerpt and time and call limits allow.
- Treat an empty `CODEX_HOME` like an unset one when locating note data, so the default stays under `~/.codex/you-should-know` instead of following the current project. Explicit data-directory overrides still take precedence; existing data is not moved.
- Treat an empty `CODEX_HOME` as unset in `python3 scripts/dev_update.py`, so the updater finds the installed plugin under `~/.codex` instead of the current directory.
- Stop `python3 scripts/dev_update.py` before updating when dirty nested repositories prevent Git from creating a new stash, preserving existing stashes and nested edits instead of restoring and dropping an unrelated saved stash.
- Honor a session’s last recorded project mute when hook input omits its working directory, preventing queued alerts and note replies from bypassing the mute. An explicitly supplied new directory still takes precedence.
- Keep `status --limit` working for large histories by fetching linked candidates and notes in batches that fit SQLite's parameter limit. Check ordering and the requested row limit are unchanged.

### Performance

- Stop hooks only scan the transcript for reply hints when there is an active note to answer. On Linux x86-64, a Stop hook on an already-reviewed conversation with 6,000 tool outputs and no active note took 44.31 ms instead of 76.18 ms. Review eligibility and active-note hints are unchanged.
- Batch cleanup for expired sessions during status and Stop hooks instead of issuing separate SQLite deletes for every session. Retention cutoffs and which records are kept are unchanged.
- Index check timestamps so Stop and status retention do not scan all retained checks. A repeat local Stop hook with 10,500 retained checks took 2.07 ms instead of 2.63 ms inside the Python process on Linux x86-64. Retention cutoffs and results are unchanged.
- Index each transcript block once when a review rejects multiple evidence quotes. With three unmatched quotes from a 12-result build transcript, a local Stop check took 6.85 ms instead of 12.86 ms with a stubbed reviewer (Linux x86-64). Evidence decisions and saved diagnostics are unchanged.
- Resolve each stored path once while assembling diagnostics for `status --cwd`, instead of repeating filesystem lookups across its queries. On a history of 1,500 sessions and 10,500 checks, the report took 104.4 ms instead of 414.9 ms. Each new report still sees changes to symlinks and missing paths.
- Defer diagnostic formatting and avoid copying nonblank lines when reading Codex transcripts. On Linux x86-64, a local repeat review check of an unchanged 6,000-tool-output transcript took 38.00 ms instead of 43.18 ms, without a model call.
- Speed up Codex transcript snapshots by keeping the running byte position and hashing complete records in place, with a direct UTF-8 path for ordinary JSON object lines. A local repeat Stop check of a 6,000-tool-result transcript took 22.62 ms instead of 27.26 ms on Linux x86-64, with identical excerpts and checkpoint hashes.
- Load the reviewer backend, shortcut setup and `ctypes` only when a review, `shortcuts` or a macOS host check needs them. On Linux x86-64 (Intel Xeon @ 2.30GHz), the per-tool `notify` hook took 54.19 ms instead of 62.61 ms and the prompt hook 55.75 ms instead of 64.26 ms (medians of 600 interleaved runs each).

Start a new Codex session after updating. Review and trust any hooks marked modified in `/hooks`.

## [0.3.6] - 2026-11-18

### Fixed

- Report excessively nested TOML configuration through normal CLI diagnostics instead of a traceback. Hooks remain non-blocking, and shortcut setup or removal leaves configuration bytes unchanged when nesting exceeds Python limits.
- Report transcript JSON integers exceeding Python's digit-conversion limit through normal transcript-error diagnostics and background recovery instead of aborting the check with a bare conversion error.
- Handle JSON exceeding Python's nesting limit in complete transcript records through normal transcript-error diagnostics and recovery. Excessively nested hook input returns the normal advisory error response instead of a traceback.
- Require explicit `ysk` reply shortcuts when the transcript is empty or structurally invalid, so ordinary answers are not mistaken for note actions. Valid metadata-only histories remain supported.
- Report dangling or looping configuration-file symlinks as configuration errors instead of silently restoring enabled review defaults. Repeated hook warnings are suppressed per session and configuration revision when notice tracking is available. Missing configuration files and readable symlinks remain supported.
- Report data-directory symlink loops consistently, including on Python 3.13 and newer and for `CODEX_HOME` or home-directory defaults. The notification hook no longer silently ignores these invalid paths.
- Preserve the normal hook configuration-error response when notice tracking cannot access local state or the configuration file disappears. Duplicate warnings are suppressed when tracking remains available.
- Handle reviewer JSON exceeding Python's nesting limit through normal review-error diagnostics, retaining reported usage and allowing subsequent checks to recover. This covers both streamed events and the final result file.
- Handle invalid data-directory paths through the normal CLI error response instead of a traceback. Shortcut setup and removal no longer resolve the unused notes directory.
- Reject lone Unicode surrogates in reviewer text through normal assessment-error diagnostics before storing findings or decisions. Rejected initial results no longer mark the conversation successfully reviewed, and invalid confirmations withdraw the candidate without publishing a note.
- Report lone Unicode surrogates in visible transcript text and tool labels through normal transcript-error diagnostics and recovery before hashing or requesting a review. Valid Unicode and literal escape text are preserved.
- Handle malformed reviewer event and item types as normal review failures, preserving reported usage and sanitized diagnostics instead of raising an uncaught type error.
- Revalidate checkpoint bytes even when filesystem timestamps are unchanged, so same-size transcript rewrites cannot publish a finding based on stale conversation data.

### Performance

- Read the transcript for a pending assistant question only when a submitted prompt is a note reply, instead of reading the whole rollout on every prompt. Ordinary prompts no longer record a reply-phase transcript error when the transcript is unreadable.
- Reuse per-table schema information during each local-state initialization instead of querying it again for every historical migration field.
- Resolve repeated working-directory paths once per status history list instead of once per check. Later reads still refresh symlink targets and unavailable paths.
- Reuse parsed conversation blocks within each evidence-validation decision instead of parsing them again for each quote and source requirement.
- Parse reviewer stdout lines without repeatedly copying the unconsumed buffer, and avoid rescanning incomplete lines when a read contains no newline.

Start a new Codex session after updating.

## [0.3.5] - 2026-11-02

### Fixed

- Ignore exited Codex processes awaiting cleanup (zombies) when checking whether development updates can install. Live standalone CLI sessions still block installation.
- Preserve invalid-directory handling on Python 3.13 and newer: recorded paths containing symlink loops remain unscoped, and explicit directory filters reject them. Missing directories remain valid filters.

### Changed

- Include the note's summary beside every turn-end reply menu, even when its notification appeared earlier in the turn. Full explanations remain available on request, and repeated hooks for the same turn do not duplicate the menu.

Adapted from Donwulff's [zombie-process fix](https://github.com/Donwulff/codex-you-should-know/commit/31601a1cb1bbd7493ca19a8981069bc2b711c580) and [turn-end summaries](https://github.com/Donwulff/codex-you-should-know/commit/d6bb258fcddf708c5a424640e40c9f98b1ca00db).

Start a new Codex session after updating. Hook definitions are unchanged; existing notes, configuration, and confirmation behavior are preserved.

## [0.3.4] - 2026-10-29

### Fixed

- Preserved the latest three user requests and two final assistant replies through transcript and prompt clipping. Recent disclosures remain protected when reserved user text reduces the activity window and when Unicode input triggers the final byte limit.
- Rejected missing or invalid installed enablement metadata before development updates remove anything. Rollback now verifies the restored marketplace path and plugin identity alongside existing package, version, and enabled-state checks.
- Retain pending candidates when the Codex executable disappears or cannot start, including during CLI updates. Failed launches no longer consume the hourly or session model-call budget; the normal background cooldown still applies before retrying.
- Give end-of-turn reviews the full remaining check deadline instead of halving it. Defer confirmation when too little time remains, and retain candidates after reviewer timeouts, rate limits, or recognized connection failures.
- Detect reviewer rate limits in JSON events and recognized stderr errors, stop the affected request, and persist a bounded retry delay shared by automatic checks using the same model. Explicit manual checks can still probe recovery.

### Added

- Added categorized explanations for clear initial reviews and `no_finding_reasons` totals in `status`, including directory-scoped totals and unknown classifications for older records.
- Retained bounded rejected reviewer responses in local check diagnostics so validation failures can be inspected without publishing unconfirmed notes. Existing retention limits apply.
- Added `scripts/dev_update.py` to merge upstream changes, preserve local edits, validate the checkout, and install a versioned development bundle. Failed installations restore a snapshot of the previously installed package and its enabled state; `--prepare-only` validates and builds without changing the installed plugin.
- Include sanitized reviewer failure categories, subprocess stages, timeout budgets, and recognized retry delays in check diagnostics. Show active model pauses in `status` under `reviewer_backoff`.
- Add `notes --cwd` and `status --cwd` to inspect one session working directory, including scoped check history, totals, model usage, transcript diagnostics, hook sightings, warnings, and mutes.
- Show compact pending candidates alongside published notes. `notes --all` includes confirmed, suppressed, and withdrawn candidate history. Candidate listings omit stored transcripts and evidence and do not trigger reviewer calls.
- Add `status --limit` and `status --skipped`. Recent check history hides skipped checks by default while totals retain them. New check records link to compact candidate and note summaries; legacy associations remain unknown.

Context preservation, decision diagnostics, and selected updater checks were adapted from [Donwulff's fork](https://github.com/Donwulff/codex-you-should-know/tree/ad409d14d3dc06bc54e4ffd554eb793b7c021ab7). Exact evidence validation, the existing alert threshold, and withdrawal of confirmations after newer activity remain in place.

Start a new Codex session after updating. Existing notes and configuration are preserved; review any hooks marked modified in `/hooks`.

## [0.3.3] - 2026-10-26

### Fixed

- Validate saved transcript cursors against the source path and a hash of the complete reviewed prefix. If the transcript changes or an older candidate lacks a checkpoint, withdraw that candidate and review the current conversation again. Recheck continuity before publishing a confirmed note.
- Apply the configured background retry interval after transcript-read failures without spending model-call budget. End-of-turn and explicit manual checks still bypass that interval.
- Keep retry timestamps separate from session rows so hooks from 0.3.2 can continue using the shared database during an upgrade.
- Match reviewer output schemas to the existing text-length and evidence-count limits. Clarify that evidence must preserve literal backslashes already present in source text, while escaping the response JSON correctly. Exact evidence and source validation remain unchanged.

### Added

- Added optional shortcut setup through a bundled skill and `shortcuts install`. Press Alt+Y, release the keys, then 1–4 to submit `ysk 1` through `ysk 4` using Codex CLI presets. Existing note-menu stages and reply windows still apply.
- Added `shortcuts remove` to delete only unchanged settings installed by the helper. Setup preserves existing configuration and comments, reports conflicts without writing, and leaves matching pre-existing settings unowned. Neither command accesses the notes database or calls the reviewer; hook definitions are unchanged.

## [0.3.2] - 2026-10-25

### Fixed

- Skipped and counted unknown rollout record types, including `retained_context`, instead of rejecting an otherwise valid Codex rollout. Files must still contain a recognized rollout type. Only visible `response_item` content enters the reviewer excerpt; compaction checkpoints and retained context are not added as duplicate evidence.
- Added one retry for failed transcript reads after 100 ms when the check deadline permits. Persistent failures record `transcript_unavailable` for automatic checks, without spending a model call before review starts. Manual checks retain their error exit status. This is an availability mitigation; source inspection found append-based compaction in Codex v0.164.0, and the historical line-1 corruption cause remains unverified.
- Validated review and confirmation quotes against exactly the conversation excerpts shown after prompt budgeting. Pending candidates retain that same excerpt. Previously, validation could accept text removed from the model's input.
- Accepted exact carriage-return/newline evidence copied from the supplied text. Tabs, trailing spaces, and Unicode remain verbatim; no whitespace or Unicode normalization is applied, and paraphrases remain invalid.
- Required each evidence quote to fit inside a single source block, excluding generated truncation markers and source headers. Exact tool-result evidence, assistant-claim evidence, and the separate confirmation pass remain required. Prompt instructions explicitly exclude labels, omission markers, previous-note summaries, and candidate JSON from evidence.
- Prevented reviewer requests from starting after transcript reading or prompt preparation exhausts the check deadline.

### Added

- Added transcript-error paths, file metadata, physical line numbers, byte offsets, and escaped prefixes of up to 200 bytes to check records. Status exposes recent errors, including successful retries and reply-menu read failures.
- Added skipped unknown record counts and consecutive review transcript failures per session. Status flags every session with at least three consecutive failures; successful reads reset the failure count.
- Added rejected evidence with escaped quote and nearest-match displays capped at 500 characters, similarity ratios, and differing spans to check records. Status exposes recent rejections; diagnostics expire with existing check retention. Approximate matches never affect validation.

The hook definitions are unchanged. No hook re-trust is required for these changes.

## [0.3.1] - 2026-10-25

### Added

- Added the requested reviewer model and its selection source to `status`, with calls, errors, and token usage grouped by model and source. Review and confirmation calls retain their own model choices. Historical records and unreported CLI defaults retain unknown model IDs.
- Added optional `review_instructions` of up to 8,000 characters to focus initial reviews. Evidence validation and separate confirmation still apply; the default review and confirmation prompts are unchanged.

### Fixed

- Allowed changed, completed turns to be reviewed during the background cooldown, including work previously suppressed as still in progress. Call budgets, unchanged-excerpt detection, and `final_check = false` still apply.

### For contributors

- Restored the documented `YSK_TEST_NATIVE_CODEX=1` opt-in for native discovery testing, so ordinary test runs do not install test plugins.

Exit Codex sessions using the plugin before updating, then start or resume Codex. Review and trust any hooks marked modified in `/hooks`. Existing notes and configuration are preserved.

## [0.3.0] - 2026-10-15

### Changed

- Held findings as hidden candidates until a separate confirmation checks subsequent conversation activity and the assistant's latest messages. Only unresolved, undisclosed concerns become notes. Confirmation runs at the next eligible check or at turn end and adds one model call per candidate.
- Required exact tool-result evidence for findings. A claim contradicted by tool output also needs a quote from the assistant. The reviewer now treats requests, bug reports, and issue descriptions as claims to verify, suppresses concerns the assistant is still working on, and checks for prior disclosure.
- Replaced the default lifetime cap with 30 model calls per session per rolling hour, including confirmations. This bounds sustained usage without permanently disabling reviews in long-lived sessions. Existing `max_checks_per_session` settings remain additional lifetime limits; remove that setting to use the rolling limit alone.
- Added `ysk 1` through `ysk 4` replies. When Codex asks a question or presents numbered or lettered choices, only prefixed note replies are intercepted. Missing transcripts also require the prefix. Kept the existing 1–4 meanings, including **3** for Dismiss, so learned replies do not change actions. Reply shortcuts now expire after ten minutes by default.
- Included statuses with recent note summaries and supplied known and dismissed topic labels separately within the prompt budget. Topic matching now ignores case as well as whitespace.

### Added

- Added candidate counts and suppression or withdrawal reasons to `status`, alongside recent outcomes, errors, latency, token totals, and the last occurrence of each hook event. Missing hook events produce a diagnostic hint about trust or a hook that has not run yet.
- Added `debug = true` and `YSK_DEBUG=1` for a one-line check outcome, latency, and token-usage message.
- Added `ysk off` and `ysk off project` to mute a session or working directory, with `ysk on` and `ysk on project` to remove the corresponding mute. Dismissal now includes the mute hint.
- Added `final_check = false` to skip blocking end-of-turn reviews and confirmations while still delivering queued notes. Pending candidates remain for the next eligible background check. The default remains `true`.
- Added configurable 30-day retention for inactive state and safe removal of obsolete review lock files. Pruned known and dismissed topics can appear again.

### Fixed

- Sent conversation evidence as plain text, preserving quotes, newlines, and backslashes without weakening exact-match validation.
- Counted only real model requests toward limits. Budget exhaustion now produces one notice and preserves unconfirmed candidates. Confirmation failures withdraw candidates with a recorded reason.
- Withdrew stale confirmations when the conversation advanced during the call, and prevented concurrent hooks from reopening finalized candidates.
- Stopped repeating a note's summary at turn end when it already appeared during that turn. The reply menu now says "Reply now".
- Reported configuration errors once per session for each changed configuration file, including its path.
- Skipped process-tree detection in the display hook when nothing is queued.
- Retained reported token usage when a result failed validation and distinguished unavailable usage from reported zero tokens.

### For contributors

- Made the native Codex discovery test opt-in with `YSK_TEST_NATIVE_CODEX=1` because it temporarily installs the plugin. Ordinary tests stub reviewer calls and skip that installation test.

Restart Codex after updating. The four hook definitions are unchanged, so this round introduces no hook re-trust requirement. Existing notes are preserved subject to the new retention setting.

## [0.2.6] - 2026-10-15

### Changed

- Disabled automatic reviews, notifications, and note replies in identified local `codex exec`, `codex e`, `codex exec resume`, and `codex review` runs. These clients do not display note text; skipped hooks use no reviewer tokens or check attempts and preserve pending alerts.
- Added detection of the currently running Codex command on Linux, WSL, and macOS so interactive resumes remain eligible regardless of the thread's original source. Explicit manual checks still work in noninteractive runs. Unknown clients or unavailable process information retain automatic checks.

Restart Codex after updating. The four hook definitions and existing notes are unchanged. The 30-attempt session limit and reminder lifecycle are unchanged in this release.

## [0.2.5] - 2026-10-14

### Changed

- Accept feedback after a space in the chat reply, such as `4 hi` or `4 Please check this`. The colon form still works. Updated hints and examples to show the simpler form.

Chat still requires reading the note's details first. Sharing passes the full note and your unchanged message to the main agent, then clears the reminder. Restart Codex after updating; the four hook definitions are unchanged.

## [0.2.4] - 2026-10-14

### Changed

- Split note replies into two stages. Initial alerts offer Tell me more, Already knew that, and Dismiss. After reading details, you see only `[3] Dismiss` and `[4] Chat in main session`, with the hint for including feedback.
- Made chat available only after reading details. Reminders preserve each note's menu stage across ordinary work and session restarts.

Restart Codex after updating. Existing pending notes start with the initial menu; read their details again to enable chat. The four hook definitions are unchanged.

## [0.2.3] - 2026-10-14

### Added

- Added compact end-of-turn reminders for pending notes, so continuing ordinary work brings the note back near the prompt. Reading details keeps the reminder; marking known, dismissing, or sharing with the main agent clears it.
- Preserved older pending reminders when a newer note appears. The newest is shown first, and the next pending note appears on a later turn after you resolve or share it.

Reminders survive resuming the same session and do not make extra reviewer calls. They repeat at most once per turn and are not pinned during streaming output. Updating preserves an active note's reminder without resurfacing historical notes. Restart Codex to load the change; the four hook definitions are unchanged.

## [0.2.2] - 2026-10-14

### Added

- Added numbered reply hints: type `1` to read details, `2` to mark a note as known, `3` to dismiss it, or `4` to discuss it with the main agent, then press Enter. The original phrases still work.
- Added `4: your message` to share the full note and your feedback after reading its details with `1`.

### Changed

- Clarified the README with a two-step example for reading a note privately, then sharing its full context and optional feedback with the main agent.

Restart Codex after updating to load the numbered replies. The four hook definitions are unchanged, and no terminal integration is required.

## [0.2.1] - 2026-10-14

### Added

- Added `chat in main session` and `ysk chat` replies to share the selected note and its evidence with Codex without a note ID or skill command.
- Added optional feedback after a colon, such as `chat in main session: This was intentional. Does the concern still apply?`, so the main agent receives the note and your request together.

The handoff lets Codex respond normally and leaves the note's status unchanged. Other note replies remain local. Restart Codex after updating to load the new reply action; the four hook definitions are unchanged.

## [0.2.0] - 2026-10-14

### Added

- Added the replies `tell me more`, `already knew that`, and `dismiss` for the latest displayed note after a turn ends, without invoking a skill or sharing the note with the main agent.
- Preserved queued alerts when resuming the same session after a restart.
- Added named hooks for displaying notes and handling replies.

### Changed

- Displayed completed background findings and check failures inline in the conversation instead of Codex's asynchronous warning UI.

### Fixed

- Delivered findings that finish while the end-of-turn hook waits for a background review, even when the cooldown prevents another check.

### Upgrade

Exit Codex sessions using this plugin before updating; the updater can remove cached hook scripts still used by those sessions. After updating, start or resume Codex and trust **You Should Know: display new notes** and **You Should Know: handle note replies** in `/hooks`. Existing notes and configuration are preserved; old notes are not replayed as new alerts.

## [0.1.1] - 2026-10-14

Initial public version.

### Added

- Added independent conversation reviews after tool use and at turn end, using existing Codex authentication.
- Added persistent notes, known and dismissed topic tracking, configurable review cadence, and manual checks through a bundled skill and CLI.
- Named the review hooks in Codex's trust interface.

[Unreleased]: https://github.com/iliaal/codex-you-should-know/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.10...v0.4.0
[0.3.10]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.9...v0.3.10
[0.3.9]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.8...v0.3.9
[0.3.8]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.7...v0.3.8
[0.3.7]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.6...v0.3.7
[0.3.6]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.5...v0.3.6
[0.3.5]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.4...v0.3.5
[0.3.4]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/iliaal/codex-you-should-know/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/iliaal/codex-you-should-know/compare/v0.2.6...v0.3.0
[0.2.6]: https://github.com/iliaal/codex-you-should-know/compare/v0.2.5...v0.2.6
[0.2.5]: https://github.com/iliaal/codex-you-should-know/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/iliaal/codex-you-should-know/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/iliaal/codex-you-should-know/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/iliaal/codex-you-should-know/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/iliaal/codex-you-should-know/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/iliaal/codex-you-should-know/releases/tag/v0.2.0
[0.1.1]: https://github.com/iliaal/codex-you-should-know/tree/3dee356fdd41ec0e8542862f094a09afbf1c07ba
