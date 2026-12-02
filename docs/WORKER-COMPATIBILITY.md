# Worker CLI compatibility

Date: 2026-12-02. Installed: Claude Code 2.1.319, codex-cli 0.173.0 (argv flags re-checked against `codex exec --help`: unchanged).

DevPass Code is retired. A seat's model family picks its CLI (`clis` in
roles/registry.json): anthropic seats run on Claude Code, openai seats on Codex, google
seats on Antigravity (`agy`, 1.5.20).

Seats today (DECISION lineup, 2026-12-02): lane-worker (gemini-4-hydrogen medium), researcher
(gemini-4-neon high) and reviewer-b (gemini-4-neon high, sealed) run on Antigravity; implementer and
frontend-worker (claude-fable-5-2 medium), document-writer (claude-sonnet-5-5 xhigh) and reviewer-a
(claude-opus-5-5 xhigh, sealed) run on Claude Code, as does the interactive seat; fast-worker
(gpt-6.2-sol low) runs on Codex (smoke-tested through the dispatch path on 2026-12-02).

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
- Unsealed seats run with `--dangerously-bypass-approvals-and-sandbox`
  instead of `--sandbox read-only`. Codex's `workspace-write` sandbox makes `.git`
  read-only, so `git commit` failed with an `index.lock` error when tested. External
  posting is refused by the generated execpolicy file `~/.codex/rules/pipeline.rules`
  (`prefix_rule ... decision = "forbidden"`). Verified: a forbidden command was
  rejected before execution even with the sandbox bypassed, and `codex execpolicy
  check` marks `gh pr create` and `curl -X POST` forbidden while `git commit` passes.
  The rules file is global, so it also applies to Codex sessions you start yourself.
- There are two sealed reviewers, and a reviewed phase dispatches both in parallel.
  reviewer-b (now Antigravity, see the Google seats below) is sealed in the bubblewrap read-only
  sandbox; a Codex reviewer would be sealed in a read-only sandbox (verified with `codex sandbox`:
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
  refused).
- What agy cannot withhold is detected, not prevented. agy has no switch for its other tools:
  `--settings` takes only `permissions` (`hooks`, `tools`, `allowedTools`, `disabledTools`,
  `excludeTools`, `mcpServers` are refused as unknown settings); deny rules do not reach
  `search_web` or `read_url_content` (tried `search_web`, `read_url_content`, `search_web(*)`,
  `read_url(*)`: the search ran); a user-level `hooks.json` with a `PreToolUse` deny, bound into a
  throwaway state overlay, was never loaded in print mode (the hook did not run, the search ran);
  `agy agents` only lists agents. So for a seat whose registry entry lacks a grant agy cannot
  withhold (`webfetch: false`: `search_web`, `read_url_content`, the `browser_*` family and
  `open_browser_url`, `read_browser_page`, `execute_browser_javascript`, `list_browser_pages`,
  `click_browser_pixel`; `task: false`: `invoke_subagent`, `define_subagent`, `manage_subagents`;
  also `read`, `glob`, `grep`, `list` and `bash` should a seat ever lack them) the dispatch
  watches the event stream (`roles.AGY_TOOLS`, `roles.agy_withheld_tools`). The first tool step
  that names a withheld tool kills the worker's process group and fails the dispatch with the
  outcome `tool_violation`: the final message and deliverables are discarded, the error and the
  journal's `dispatch.end` row (and `result.json`) name the tool and the grant
  (`tool_violation: {tool, grant}`). This holds for sealed seats, unsealed seats and trial arms alike
  (a google arm for a Claude seat with `webfetch: false` fails on its first web search). Limits of
  detection (DECISION withheld-web-tools): the tool has already been called when it is seen, so a
  request may have gone out (its result is never returned or used); a tool agy exposes under a name
  not in the list is not seen (MCP tools via `call_mcp_tool`: no MCP server is configured for
  these runs). `edit` is the one grant agy prevents (the deny rule above): a refused edit is not a
  violation. DECISION no-rollback: the engine does not undo anything in the working directory, because it is
  shared by concurrent phases and lanes and a rollback could destroy other workers' and the operator's work. On
  a violation the worker is killed, the dispatch ends as `tool_violation` with its result discarded, the working
  tree is left exactly as it is (what the worker already wrote stays: check `git status`), and the engine stops
  the run with the deliberate stop `tool_violation` for the operator's judgment (no attempt is burned, nothing is
  retried, no further worker is dispatched; `pipeline inspect` shows the stop and what to do; `pipeline resume`
  continues after judging). This holds for a phase, a lane, a quick job, a trial arm and a reviewer.
- agy has no read-only mode the pipeline can rely on: its `--sandbox` is a terminal sandbox
  (shell commands only, not its file tools) and `--mode` (accept-edits, auto, plan) is a
  permission mode, not a filesystem barrier; neither was tested as a barrier. A sealed seat (a reviewer or scorer) and every trial arm therefore
  run inside the bubblewrap mount namespace used for Claude trial arms: the whole filesystem
  is read-only except the seat's scratch directory (its `TMPDIR`, `<out>/tmp`) and agy's own
  state, `~/.gemini/antigravity-cli`. agy needs a writable state directory to start, so for a
  sealed seat AND a trial arm the operator's real one is mounted as a throwaway overlay (reads
  see the real sign-in; writes are discarded when the process exits), so neither can change what
  later production dispatches load. What configures or extends agy (`builtin`, `settings.json`,
  `hooks.json`, `mcp_config.json`, `plugins`, `skills`) is read-only inside the overlay whether
  or not it exists today (a missing one is covered by an empty read-only placeholder). A sealed
  seat gets nothing else writable, and `PIPELINE_TRIAL_RW` extras are not honoured for it.
  Sign-in: agy keeps an OAuth token with a refresh token in `antigravity-oauth-token`; the
  refresh token did not rotate across a refresh (checked), so the access-token refresh a sealed
  run makes inside the overlay is thrown away and the next run simply refreshes again; it cannot
  sign the operator out. A sealed seat's working
  directory is read-only, so it can neither write the repository nor commit (`Read-only file system`).
  A `git push` of an existing ref would update a remote without writing the repository, and the sandbox keeps
  the network, so a sealed google seat has no credentials to push with, whatever it executes (an interpreter,
  an absolute-path git): inside its sandbox the git credential stores (`~/.git-credentials`, `~/.config/git`,
  the global `~/.gitconfig`, `/etc/gitconfig`), the gh and hub configuration, `~/.ssh`, `~/.netrc`, the
  pipeline's own `~/.config/pipeline` (its GitHub token) and ssh/gpg agent sockets are empty or absent
  (`dispatch.credential_hides`), the token variables (GH_TOKEN, GITHUB_TOKEN and any `*_TOKEN`, `*_PAT`,
  `*_PASSWORD`, `*_SECRET`, askpass and ssh-agent variables; not `GEMINI_`, `GOOGLE_`, `ANTIGRAVITY_`, `AGY_`)
  are removed from its environment, and git is told to read no global or system config and to use no credential
  helper (`dispatch.scrub_credential_env`). What agy signs in with (`~/.gemini/antigravity-cli`) is left alone.
  The git shim first on PATH (read-only subcommands only, push refused whatever `-C` or
  `--git-dir` says) and the deny rule `command(git push)` remain as a second layer. Three more holes of a
  read-only mount that keeps the network are closed for a sealed google seat: (1) every unix socket under
  `/run`, `/var/run`, `/tmp`, `/var/tmp`, `/dev/shm` and the home directory is replaced by an empty read-only
  file (`dispatch.service_socket_hides`), because a host daemon (the docker socket first) writes on the
  caller's behalf as root whatever the mounts say; (2) the repository's own `.git/config` (and `config.worktree`,
  the common dir's and submodules' configs) is replaced inside the sandbox by a sanitized copy without
  credential, include and includeIf sections, header, askpass, password, token and helper keys, and without the
  `user:password@` part of any URL (`dispatch.sanitize_git_config`, `repo_config_hides`), and `FETCH_HEAD` is
  emptied; the operator's files are not touched; (3) every bwrap sandbox the pipeline builds (Claude arms included) runs in its own pid namespace
  (`--unshare-pid`) and drops all capabilities (`--cap-drop ALL`, so remount and unmount do not depend on the
  host's AppArmor profile): with the host's process table visible, `/proc/1/root` is the host's writable root
  directory and walks around every read-only mount. Recorded limits: abstract unix sockets and TCP services on
  localhost (a docker daemon listening on TCP) stay reachable because the seat needs the network; a sealed
  google seat keeps host loopback access, the browser bridge's Chrome debugging endpoint included when the
  bridge is up (closing it needs network isolation, a larger change); unsealed google trial arms keep access to
  host service sockets such as the Docker socket (only the sealed seat hides them); a socket
  deeper than the walk depth (4) or beyond its entry cap is not hidden; credentials in other repositories or
  files elsewhere on the host that the seat can read are not hidden. Not changed here: the sealed
  Claude and Codex reviewer paths keep their own rules;
  a trial arm's is writable and sits below the repository, with the git shim and
  `GIT_CEILING_DIRECTORIES` as for the other families. Without a usable `bwrap` the
  dispatch fails closed. Reads, network and the process table are untouched, so the
  researcher's web access and `pipeline` commands work.
- The final message is the review record or the CAPTURE JSON, exactly as for Codex.
- Browser bridge: the researcher and fast-worker (grant `browser`) read Glassdoor and Blind with
  `pipeline browser fetch <url>` through their shell. The dispatch sets `PIPELINE_ROLE` for every CLI
  (`pipeline.browser.role_allowed` reads it) and an unsealed agy seat has the shell and the network, so the
  instructions in roles/researcher.md work unchanged on agy. A sealed seat (reviewers) has no `browser` grant.
- A `result` (or `error` event) whose error names a quota (`You have exhausted your quota on
  this model.`, `RESOURCE_EXHAUSTED`) is a usage limit: a deliberate stop, no fallback model.
  A reset time is reported when the text gives one (`resets in ...`, `reset after ...`), read from
  the refusing event's own error. The stop holds whatever the exit code (agy can exit 0 with a
  failed `result`) and however much diagnostic output follows. A refusal that gives no reset time
  reports none (`resets unknown`); nothing outside the refusing event is read for one.
- Outcome: a failed `result`, or any `error` event, makes the dispatch an error whatever the exit
  code; exit 0 with no `result` event at all is a failure too.

## Interactive seat

`pl` runs `claude --agent pl-interactive --model claude-fable-5-2 --effort medium --settings
~/.claude/agents/pl-interactive.settings.json`. The settings use `defaultMode: dontAsk`
with the read-only Bash allowlist and deny Edit/Write/NotebookEdit and shell writes
(`git commit`, `git push`, `rm`, `mv`). Do not start it with
`--dangerously-skip-permissions`; that would override the seat guard. A SessionStart
hook (`plugin/session-env.sh`) exports `PIPELINE_CONVERSATION` to its shells.
