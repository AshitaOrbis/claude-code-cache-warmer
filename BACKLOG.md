# Backlog

Deferred improvements from the 2026-06-11 GPT-5.5 Pro review
(`reviews/gpt-5.5-pro-review-2026-06-11.md`):

- [x] **Env replication** (cw-1): replicate a safe allowlist of prefix-affecting
  env vars from `/proc/<pid>/environ` of the live process instead of hardcoding
  the TTL var; record claude version/mtime at discovery and skip on drift.
  (`replicated_env` + `claude_binary_fingerprint`; binary-drift skip in
  `process_candidate`; fork env logged per warm.)
- [x] **PTY redesign over tmux** (cw-2): the keepalive *submission* is now
  confirmed deterministically from the fork's own JSONL transcript
  (`submit-confirmed`: a real `user` record carrying the run-nonce proves Claude
  Code committed the turn), not by screen-scraping the pane. The JSONL is the
  source of truth; the pane is only a secondary "still un-sent?" signal for the
  bounded Enter-resubmit, and once the JSONL confirms submission we never nudge
  Enter again (no duplicate turns). Pre-submit TUI-dialog handling (folder-trust
  / resume-summary / MCP-approval) stays pane-based by necessity — those dialogs
  have no JSONL representation before the first turn. JSONL parsers extracted to
  `lib/jsonl.py` (testable); fallback path preserved.
- [x] **Compaction-aware baseline** (cw-3): `live_expected_tokens` resets the
  baseline at every `isCompactSummary` boundary, so a just-compacted session is
  no longer false-`short_request`'d (falls back to the no-baseline check when no
  post-compaction usage turn exists yet).
- [x] **PTY redesign** (cw-2, duplicate of the entry above): JSONL-marker submit
  detection replaces pane-scrape-as-truth; tmux is the process sandbox + the
  pre-submit dialog handler only. See the cw-2 entry above for detail.
- [x] **Test suite + CI** (cw-4): `tests/` with JSONL fixtures (real user
  activity, headless one-shot, keepalive-only fork artifact, compacted /
  no-post-turn baselines, fork reply with sidechain / usage-less error turns,
  malformed records) and `tests/run.sh` (23 assertions) exercising the
  parsing/classification/submit-detection logic — the core that decides whether
  to fork a live session and how to score the result. Testable logic extracted
  to `lib/jsonl.py` + `lib/classify.sh`. CI (`.github/workflows/ci.yml`) runs
  shellcheck (`--severity=warning -x`), shfmt format-check (lib/ + tests/),
  `py_compile`, and the test suite. shellcheck/shfmt verified clean locally.
- [x] **SECURITY.md** (cw-5): threat model (armed-fork permission inheritance,
  config-as-code, candidate-discovery ambiguity) + compatibility matrix
  (distro / Bash / tmux / Claude Code / python3 / jq / systemd).
- [x] **measure-ttl.py filters** (cw-6): `--since` (ISO or N[d|h|m]), `--model`,
  `--project`, `--by-model` per-context bucketing; excludes archived/marker fork
  logs and `<synthetic>` turns; sparse-sample warnings.
- [x] **install.sh** (cw-7): resolves absolute tool paths into the unit `PATH=`
  (systemd PATH differs from interactive shells); `ExecStart` calls `bash` with
  the script path double-quote-escaped for exotic repo paths.
- [x] **Structured receipts** (cw-8): appends per-warm JSON receipts (ts, sid,
  nonce, usage tokens, outcome, class, expected) to
  `~/.cache/cache-warmer/receipts.jsonl` via `jq`.

## v3 (replay) follow-ups — added 2026-07-02

- [x] install.sh: install prefix-proxy.service + repoint cache-warmer.service
      to replay-warmer.sh (currently manual) — v3 is now the DEFAULT engine;
      v2 needs `--engine v2` and is refused on Claude Code >= 2.1.198 without
      `--force-v2`. Rendering + version gating live in `lib/units.sh` so they
      are testable.
- [x] **Execute the v3 installer once on a clean box.** The unit CONTENT is
      unit-tested; `./install.sh` itself has never been run end-to-end since
      the rewrite (it writes systemd units, so no test suite may run it). Until
      someone does, treat the v3 install path as untested-in-anger: verify the
      two units come up, the proxy answers `/warmer-health`, and a real session
      routed through it produces a capture.
      DONE 2026-09-18T18:16:30Z (bq-2753), at 0dddb8d on the maintainer's
      Linux box (Claude Code 2.1.277, Node 24.14.0, systemd user units).
      Not a pristine box: it replaced older hand-written units that were
      installed but disabled. `./install.sh` exited 0 in about 1 s;
      `prefix-proxy.service` and `cache-warmer.timer` both came up
      active and enabled, and the timer's first `replay-warmer.sh` run exited
      0 (ENABLED=0). `GET /warmer-health` answered 200 with the nonce from
      `.health-nonce`. One `claude -p` session routed through
      `ANTHROPIC_BASE_URL=http://127.0.0.1:8377` produced one promoted
      `req-*-msg.json` capture (mode 600, no auth-like header persisted), and
      `/warmer-health/json` went from `degraded/no_capture_yet` (503) to
      `ok, captures: 1` (200).
- [x] Tests/CI for replay-warmer.sh gating + warm-replay.py (v2 test suite
      covers the fork engine only) — `tests/run-v3.sh`, hermetic (temp HOME,
      temp capture store, local fake SSE server, stub replay); wired into CI
      alongside shellcheck for `replay-warmer.sh`.
- [x] **Run the live replay gate** (`CW_LIVE=1 tests/live-replay-gate.sh
      <capture>`): prove a `max_tokens`-capped replay still reads the full
      cached prefix. Offline tests cannot cover this, and the capping path is
      not production-trusted until it passes.
      PASS 2026-09-18T18:17:39Z (bq-2753), one run, at 0dddb8d. The capture was
      a fresh `claude-opus-5` request (adaptive thinking, 12 tools, 2
      messages) whose original send wrote 33,920 tokens to the 1 h cache. It
      was replayed 17 s later with the same account's OAuth token. Receipt:
      `http 200, cache_read 33920, cache_creation 0, input_tokens 2,
      output_tokens 1, cap 1 ("capped 64000 -> 1"), aborted false`, so
      coverage was 99.99%. This covers the non-aborted cap path only, and one
      model and thinking mode. The budget-thinking abort path is still the
      unmeasured item below.
- [ ] **Capture retention when both halves are stopped.** Retention now
      lives in the proxy and in the warmer's pre-ENABLED prune, but neither
      runs once both are stopped, and `--uninstall` leaves the store in place.
      On the maintainer's box that left about 2,100 July captures (564 MB of
      conversation bodies) on disk for two months after an older proxy was
      drained and its timer disabled (seen 2026-09-18). Candidate fix:
      `--uninstall` prunes the store, or asks before leaving it.
- [ ] **Measure disconnect billing**: what a client hang-up at `message_start`
      actually costs. Until then no fixed per-warm output-token figure goes in
      the docs.
- [ ] Evaluate OTEL_LOG_RAW_API_BODIES as a proxy-less capture source
      (headers still need a source; replay requires exact anthropic-beta +
      x-claude-code-session-id)
- [ ] Evaluate --exclude-dynamic-system-prompt-sections as a fork-warming
      revival path (requires ALL live sessions launched with it)
- [ ] Capture-store hardening: per-session single-file rotation instead of
      accumulate-and-prune
- [ ] ~~Proactive OAuth refresh in warm-replay.py~~ — DELIBERATELY DEFERRED
      (2026-07-02): access tokens live 8 h and Claude Code refreshes them
      lazily, so a fully idle box can sit unauthenticated (~45 min gap
      observed; every warm in it 401s). Refreshing from the warmer risks
      racing the CLI's own refresh-token rotation → full logout, which is
      worse than a missed warm. The v0.4.1 rollback-retry covers short
      blips; a token gap that long outlives the 1 h cache TTL anyway, so
      those caches are unrecoverable regardless. Revisit only if that
      calculus changes.
