# Worker CLI compatibility

Date: 2026-11-07. Installed: Claude Code 2.1.319, codex-cli 0.167.0.

DevPass Code is retired. A seat's model family picks its CLI (`clis` in
roles/registry.json): anthropic seats run on Claude Code, openai seats on Codex, google
seats on Antigravity (`agy`, 1.5.20).

## Claude Code seats (`claude -p`)

```
claude -p --output-format stream-json --verbose
  --agent pl-<role> --model <model> --effort <effort>
  --permission-mode dontAsk --allowed-tools <grants> --disallowed-tools <denies>
  --strict-mcp-config --no-session-persistence --exclude-dynamic-system-prompt-sections
```

- The brief is piped on stdin. `--allowed-tools`, `--disallowed-tools` and
  `--mcp-config` take variadic values, so a prompt passed as a trailing argument
  gets read as one of their values. With the prompt on stdin, nothing follows them.
- `stream-json` writes events as they happen, so the transcript's mtime stays a live
  liveness signal for the sentry. Plain `-p` text output writes nothing until the end.
- `dontAsk` refuses anything outside the role's grants instead of prompting. Verified
  as root: allowed `Write` and `Bash` work outside the cwd; a `--disallowed-tools`
  rule with spaces inside a comma-separated list is refused
  (`system/permission_denied`).
- Agent files (`~/.claude/agents/pl-<role>.md`) carry the contract and role prompt;
  `pipeline render-agents` writes them, and the drift guard diffs them.
- Tokens and cost come from the final `result` event. A `rate_limit_event` with
  `status: "rejected"` is a subscription usage limit; the engine stops the run as
  `usage_limit` and records `resetsAt`.

### Start-up speed

Measured on this host with `claude-haiku-5-5` and a one-line prompt, 2-3 runs each:

| configuration | wall |
|---|---|
| `claude -p` defaults | 2.41 s |
| `--strict-mcp-config` only | 2.36 s |
| + `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` + `--no-session-persistence` | 1.51 s |

The API time for that prompt was about 1.0 s, so a default headless launch spends about
1.4 s on its own start-up. The non-essential-traffic switch removes most of it.
Workers also set `ENABLE_CLAUDEAI_MCP_SERVERS=false`, so the operator's claude.ai
connectors (mail, drive, calendar) are not loaded into every worker's tool list, and
`DISABLE_AUTOUPDATER=1`.
`--exclude-dynamic-system-prompt-sections` moves per-machine sections out of the
system prompt, so dispatches share one cached prompt prefix.

`--bare` would skip more start-up work, but it reads only `ANTHROPIC_API_KEY`, never
the subscription's OAuth login, so it is not used.

## Codex seats (`codex exec`)

```
codex exec --json --model gpt-6.1-sol -c model_reasoning_effort="high"
  --sandbox read-only --skip-git-repo-check --ephemeral --cd <cwd> -o <dir>/last-message.md -
```

- Codex has no agent files: the contract and role prompt lead the stdin prompt,
  followed by the brief.
- Unsealed seats (fast-worker) run with `--dangerously-bypass-approvals-and-sandbox`
  instead of `--sandbox read-only`. Codex's `workspace-write` sandbox makes `.git`
  read-only, so `git commit` failed with an `index.lock` error when tested. External
  posting is refused by the generated execpolicy file `~/.codex/rules/pipeline.rules`
  (`prefix_rule ... decision = "forbidden"`). Verified: a forbidden command was
  rejected before execution even with the sandbox bypassed, and `codex execpolicy
  check` marks `gh pr create` and `curl -X POST` forbidden while `git commit` passes.
  The rules file is global, so it also applies to Codex sessions you start yourself.
- There are two sealed reviewers, and a reviewed phase dispatches both in parallel.
  reviewer-b (Codex) is sealed in a read-only sandbox (verified with `codex sandbox`:
  reads work, writes fail with "Read-only file system"). reviewer-a (Claude Code) runs
  under `--permission-mode dontAsk` with Edit, Write, NotebookEdit and the sealed shell
  commands (`git commit`, `git push`, `rm`, `mv`) denied; it has a rendered agent file
  like every Claude seat. For each, the engine saves the final message as that
  reviewer's `$REVIEW_OUT/review.md`, after deleting any earlier record, so only that
  dispatch's answer counts. Either reviewer can block.
- Tokens come from `turn.completed` events. Codex reports no cost. An `error` or
  `turn.failed` event that names a usage or rate limit counts as a usage limit.

## Google seats (`agy`)

```
agy --input-format stream-json --output-format stream-json --model gemini-4-neon-medium
  --dangerously-skip-permissions --disable-slash-commands --settings '<deny rules>' -p ""
```

Checked against the installed binary (`agy --help`, `agy models`):

- The effort is part of the model identifier. `agy models` lists `gemini-4-neon` and
  `gemini-4-hydrogen` as `-low`, `-medium`, `-high` and `-xhigh`; the pipeline joins the
  registry model and the seat's effort (`gemini-4-neon` + `medium` = `gemini-4-neon-medium`).
  `--effort` next to such an id is refused ("conflicts with --effort"), an id without a
  suffix next to `--effort` works but the pipeline never uses it, and an unlisted id exits 1
  with the list of available models. Accepted efforts: low, medium, high, xhigh.
- The brief goes on stdin as one NDJSON line, `{"event":"user","message":{"content":"..."}}`,
  with `-p ""` (`-p` needs an argument, and a non-empty one is refused next to
  `--input-format stream-json`). Plain-text stdin is not read. This avoids the 128 KiB argv limit.
- agy has no agent files: the contract and role prompt lead the brief, as for Codex.
- Output is `init`, `step_update` and `result` events. The final message is
  `result.response`; shell commands are the DONE `run_command` steps; tokens are
  `result.usage` (`input_tokens` is the fresh input, `cache_read_tokens` is separate,
  `output_tokens` includes `thinking_tokens`; no cost is reported). A `result` whose
  `status` is not `SUCCESS` is a failure (a refused model id exits 1).
- Unsealed seats run with `--dangerously-skip-permissions` (headless agy cannot prompt) and
  the external-posting patterns as `--settings` deny rules, which agy still enforces under
  that flag (verified: a denied `gh pr comment` is refused and the next command runs).
  A seat whose registry grant has `edit: false` also gets the deny rule `write_file(/)`, which
  agy applies to all its file-writing tools (verified: write_to_file and the edit tools are
  refused). Limit: agy has no switch for its web tools (`search_web`, `read_url_content`);
  deny rules do not reach them (tried: `search_web`, `read_url_content`, `read_url(*)`, and the
  `hooks` and tool-list settings keys, which `--settings` rejects). `webfetch: false` is
  therefore not enforceable on an agy seat; the role prompt is all that says so.
- agy has no read-only mode the pipeline can rely on: its `--sandbox` is a terminal sandbox
  (shell commands only, not its file tools) and `--mode` (accept-edits, auto, plan) is a
  permission mode, not a filesystem barrier; neither was tested as a barrier. A sealed seat (a reviewer or scorer) and every trial arm therefore
  run inside the bubblewrap mount namespace used for Claude trial arms: the whole filesystem
  is read-only except the seat's scratch directory (its `TMPDIR`, `<out>/tmp`) and agy's own
  state, `~/.gemini/antigravity-cli` (with its `builtin`, `plugins`, `skills`, `settings.json`,
  `hooks.json` and `mcp_config.json` read-only) for an unsealed trial arm. A sealed seat gets
  nothing else writable: agy needs a writable state directory to start, so the operator's real
  one is mounted as a throwaway overlay (reads see the real sign-in; writes are discarded when
  the seat exits), and `PIPELINE_TRIAL_RW` extras are not honoured. A sealed seat's working
  directory is read-only, so it can neither write the repository nor commit (`Read-only file system`);
  a trial arm's is writable and sits below the repository, with the git shim and
  `GIT_CEILING_DIRECTORIES` as for the other families. Without a usable `bwrap` the
  dispatch fails closed. Reads, network and the process table are untouched, so the
  researcher's web access and `pipeline` commands work.
- The final message is the review record or the CAPTURE JSON, exactly as for Codex.
- A `result` (or `error` event) whose error names a quota (`You have exhausted your quota on
  this model.`, `RESOURCE_EXHAUSTED`) is a usage limit: a deliberate stop, no fallback model.
  A reset time is reported when the text gives one (`resets in ...`, `reset after ...`), read from
  the refusing event's own error. The stop holds whatever the exit code (agy can exit 0 with a
  failed `result`) and however much diagnostic output follows.

## Interactive seat

`pl` runs `claude --agent pl-interactive --model claude-fable-5-2 --effort medium --settings
~/.claude/agents/pl-interactive.settings.json`. The settings use `defaultMode: dontAsk`
with the read-only Bash allowlist and deny Edit/Write/NotebookEdit and shell writes
(`git commit`, `git push`, `rm`, `mv`). Do not start it with
`--dangerously-skip-permissions`; that would override the seat guard. A SessionStart
hook (`plugin/session-env.sh`) exports `PIPELINE_CONVERSATION` to its shells.
