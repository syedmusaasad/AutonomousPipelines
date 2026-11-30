"""Role registry: role -> model seat, effort, tool grants, prompt. Each model family maps
to the CLI that runs it (registry `clis`): anthropic seats run on Claude Code, openai
seats on Codex, google seats on Antigravity (agy). Renders Claude Code agent files and
the Codex execpolicy rules (generated; hand-edits fail the drift guard). There are no
fallback models."""

import json
import os
import re
from pathlib import Path

from . import paths

REGISTRY = paths.roles_dir() / "registry.json"
REVIEWERS = ("reviewer-a", "reviewer-b")
DISPATCHABLE = ("implementer", "fast-worker", "lane-worker", "researcher", "document-writer", "frontend-worker") + REVIEWERS
REQUIRED = ("interactive",) + DISPATCHABLE
AGENT_PREFIX = "pl-"
CLIS = ("claude", "codex", "agy")
# agy: the effort is part of the model identifier (`agy models` lists gemini-4-neon-low|medium|high|xhigh),
# so only the levels those identifiers carry are accepted (its --effort help also names `max`; no
# identifier on this account carries it).
EFFORTS = {"claude": ("low", "medium", "high", "xhigh", "max"), "codex": ("minimal", "low", "medium", "high", "xhigh"),
           "agy": ("low", "medium", "high", "xhigh")}
RETIRED_FIELDS = ("fallback", "quota_fallback")

# Engine eyes and controls for the interactive seat (operator decision 2026-11-10): it
# may see everything about a run and trigger every supported run-control command.
# Held back on purpose: `pipeline engine` (internal), `render-agents` and `trial-apply`
# (they rewrite this seat's own permissions and the operator's model seats), `gc --sweep`
# (deletes run data), `suite` and `tui`.
PIPELINE_COMMANDS = (
    "run *", "run", "quick *", "quick", "status *", "status", "finish *",
    "pipeline run *", "pipeline quick *", "pipeline finish *",
    "pipeline status *", "pipeline status", "pipeline inspect *", "pipeline conv *", "pipeline conv",
    "pipeline defects *", "pipeline defects", "pipeline bench", "pipeline trial-report *", "pipeline cold-get *",
    "pipeline resume *", "pipeline stop *", "pipeline adopt *",
    "pipeline plan-check *", "pipeline plan-write *", "pipeline validate *", "pipeline materialize *", "pipeline trial *",
    "pipeline sentry --once", "pipeline gc --dry-run", "pipeline gc --dry-run *",
    "pipeline check-agents", "pipeline check-agents *", "pipeline browser status",
    "pipeline --help", "pipeline -h", "pipeline * --help",
)
READONLY_SHELL = (
    "ls *", "ls", "cat *", "cat", "grep *", "grep", "head *", "head", "tail *", "tail", "wc *", "wc",
    "git status*", "git log*", "git diff*", "git show*",
    "git -C * status*", "git -C * log*", "git -C * diff*", "git -C * show*",
    "ps *", "ps", "which *", "which", "df *", "df", "du *", "du", "readlink *", "readlink", "type *", "type",
    "date", "date *", "codex login status",
)
# Read-only gh for the seat: view and list only. Not `gh api`, `gh search`, or anything that
# creates, edits, comments, merges, closes, deletes, uploads or changes auth or config.
READONLY_GH = tuple(
    v for sub in ("pr view", "pr list", "pr diff", "pr checks", "pr status", "issue view", "issue list",
                  "issue status", "repo view", "release view", "release list", "run view", "run list")
    for v in (f"gh {sub} *", f"gh {sub}")
)
INTERACTIVE_DENY_BASH = ("pipeline gc *--sweep*", "pipeline engine *", "pipeline render-agents*", "pipeline trial-apply *")

INTERACTIVE_ALLOWED_BASH = PIPELINE_COMMANDS + READONLY_SHELL + READONLY_GH + ("find *", "find", "echo *", "echo")

EXTERNAL_CHANNEL_PATTERNS = (
    # No role can post to external channels. Denied at the bash-permission level and
    # restated in every role prompt.
    "gh pr comment*", "gh issue comment*", "gh pr create*", "gh issue create*",
    "gh release create*", "gh release delete*", "gh release delete-asset*", "gh release edit*",
    "gh release upload*", "gh release download*",
    "curl -X POST*", "curl --data*", "curl -d*", "curl -F*", "wget --post*",
    "slack*", "tweet*", "mail *", "sendmail*", "twilio*",
)


class RegistryError(ValueError):
    pass


def load(path: Path = None) -> dict:
    path = path or REGISTRY
    reg = json.loads(Path(path).read_text())
    validate(reg)
    return reg


def family_of(model: str, reg: dict) -> str:
    bare = model.split("/", 1)[-1]
    for fam, prefixes in reg["families"].items():
        if any(bare.startswith(p) for p in prefixes):
            return fam
    return "unknown:" + bare


def cli_of(model: str, reg: dict) -> str:
    """The CLI that runs `model`: the registry maps each family to one CLI."""
    fam = family_of(model, reg)
    cli = reg.get("clis", {}).get(fam)
    if cli not in CLIS:
        raise RegistryError(f"model {model} (family {fam}) has no CLI in registry clis")
    return cli


def is_premium(model: str, reg: dict) -> bool:
    """True if an optional registry `models` table tags `model` premium. Kept for trial
    reports over older registries; the current registry has no tiers."""
    bare = model.split("/", 1)[-1]
    entry = reg.get("models", {}).get(bare)
    return bool(entry) and entry.get("premium") is True


def validate(reg: dict) -> None:
    roles = reg.get("roles", {})
    missing = set(REQUIRED) - set(roles)
    if missing:
        raise RegistryError(f"registry missing roles: {sorted(missing)}")
    for name, r in roles.items():
        for k in ("model", "effort", "tools"):
            if k not in r:
                raise RegistryError(f"role {name}: missing {k}")
        for k in RETIRED_FIELDS:
            if k in r:
                raise RegistryError(f"role {name}: {k} is retired; seats have no fallback models")
        cli = cli_of(r["model"], reg)
        if r["effort"] not in EFFORTS[cli]:
            raise RegistryError(f"role {name}: effort {r['effort']!r} is not a {cli} effort {EFFORTS[cli]}")
        if r.get("external_post", False):
            raise RegistryError(f"role {name}: external_post must be false")
        if name in REVIEWERS:
            if not r.get("sealed"):
                raise RegistryError(f"role {name}: reviewers must be sealed")
            if r["tools"].get("edit"):
                raise RegistryError(f"role {name}: sealed reviewers get no edit grant")
    if len({family_of(roles[n]["model"], reg) for n in REVIEWERS}) < 2:
        raise RegistryError("reviewers must span at least two model families")
    try:
        from . import browser
        browser.validate(reg)
    except ValueError as e:
        raise RegistryError(str(e))
    if cli_of(roles["interactive"]["model"], reg) != "claude":
        raise RegistryError("interactive seat must run on Claude Code (agent file + settings)")


def _split_arm(s: str) -> tuple:
    """'model@effort' -> (model, effort); bare 'model' -> (model, None)."""
    if "@" in s:
        model, effort = s.rsplit("@", 1)
        return model, effort
    return s, None


def qualified(model: str, reg: dict = None) -> str:
    """Model ids are passed to the CLI as-is; a legacy 'provider/model' keeps only model."""
    return model.split("/", 1)[-1]


def seat(role: str, reg: dict = None) -> dict:
    reg = reg or load()
    if role not in reg["roles"]:
        raise RegistryError(f"unknown role {role!r}")
    r = dict(reg["roles"][role])
    r["name"] = role
    r["model_q"] = qualified(r["model"], reg)
    r["family"] = family_of(r["model"], reg)
    r["cli"] = cli_of(r["model"], reg)
    r["agent"] = AGENT_PREFIX + role
    return r


def reviewer_roles(reg: dict = None) -> tuple:
    """The two sealed reviewer seats; both review every reviewed phase."""
    reg = reg or load()
    for r in REVIEWERS:
        if r not in reg["roles"]:
            raise RegistryError(f"no {r} seat")
    return REVIEWERS


def prompt_path(role: str) -> Path:
    return paths.roles_dir() / f"{role}.md"


def role_prompt(role: str) -> str:
    p = prompt_path(role)
    if not p.exists():
        raise RegistryError(f"no prompt for role {role}: {p}")
    return p.read_text()


def worker_contract() -> str:
    return (paths.roles_dir() / "CONTRACT.md").read_text()


# A trial arm's output is scratch material that must never reach a branch. The production
# contract and the role prompts tell workers to commit their deliverable, so a trial arm gets
# this override ahead of both (a trial-specific contract) and the git write commands refused.
TRIAL_OVERRIDE = """\
# TRIAL ARM: this overrides the worker contract and role prompt below

You are a candidate arm in a model trial. Your output is scored, then discarded.

- NEVER commit. Run no `git add`, `git commit`, `git push`, `git stash`, `git reset`, `git checkout`
  or any other git command that writes. Git write commands are refused for you.
- Wherever the contract or your role prompt below says to commit, to stage files, to report a commit
  hash or subject, or to push: do none of it. Leave your files uncommitted on disk and end your final
  message with the path(s) of your deliverable instead of a commit.
- Everything else in the contract and role prompt still applies.
"""

# git subcommands a trial arm never runs (anything that writes the index, refs, objects, worktree or
# config). Claude arms have these denied as Bash rules, with or without global options before the
# subcommand; the git shim (dispatch.install_git_guard) refuses everything outside its read-only
# allowlist whatever -C or --git-dir says. Read-only git (log, show, diff, status...) still works.
TRIAL_GIT_WRITE_SUBS = ("add", "commit", "push", "stash", "reset", "checkout", "rebase", "merge", "cherry-pick",
                        "am", "tag", "rm", "mv", "restore", "switch", "clean", "apply", "update-ref", "commit-tree",
                        "write-tree", "hash-object", "read-tree", "update-index", "fetch", "pull", "branch",
                        "config", "init", "clone", "worktree", "submodule", "revert", "symbolic-ref", "gc",
                        "prune", "filter-branch", "notes", "replace", "reflog")
TRIAL_GIT_DENY = tuple(f"git {sub}{tail}" for sub in TRIAL_GIT_WRITE_SUBS for tail in (" *", "")) \
    + tuple(f"git * {sub}{tail}" for sub in TRIAL_GIT_WRITE_SUBS for tail in (" *", "")) \
    + ("*/git *", "*--git-dir*", "*--work-tree*", "*GIT_DIR=*", "*GIT_WORK_TREE=*", "*GIT_INDEX_FILE=*", "git -c *")


def trial_contract() -> str:
    """The worker contract as a trial arm sees it: the no-commit override leads."""
    return TRIAL_OVERRIDE.rstrip() + "\n\n---\n\n" + worker_contract().rstrip() + "\n"


# ---- Claude Code agent files + permissions (generated; drift-guarded) --------

# registry tool grant -> Claude Code tool names
CLAUDE_TOOLS = {
    "read": ("Read",), "glob": ("Glob",), "grep": ("Grep",), "list": (),
    "bash": ("Bash",), "edit": ("Edit", "Write", "NotebookEdit"),
    "webfetch": ("WebFetch", "WebSearch"), "task": ("Agent",),
}
SEALED_BASH_DENY = ("git commit *", "git push *", "rm *", "mv *")


def claude_tools(s: dict) -> list:
    out = []
    for grant, names in CLAUDE_TOOLS.items():
        if s["tools"].get(grant):
            out.extend(names)
    out.append("TodoWrite")
    return out


def claude_permissions(role: str, reg: dict, trial: bool = False) -> dict:
    """allow/deny rule lists for a Claude seat. Used both as headless CLI flags
    (--allowed-tools/--disallowed-tools under --permission-mode dontAsk: anything not
    allowed is refused, never asked) and as the interactive seat's settings file."""
    s = seat(role, reg)
    tools = claude_tools(s)
    deny = [f"Bash({p})" for p in EXTERNAL_CHANNEL_PATTERNS]
    if role == "interactive":
        allow = [t for t in tools if t != "Bash"] + [f"Bash({v})" for v in INTERACTIVE_ALLOWED_BASH]
        deny = (["Edit", "Write", "NotebookEdit"] + [f"Bash({p})" for p in SEALED_BASH_DENY + INTERACTIVE_DENY_BASH]
                + deny)
    else:
        allow = tools
        if s.get("sealed"):
            deny = ["Edit", "Write", "NotebookEdit"] + [f"Bash({p})" for p in SEALED_BASH_DENY] + deny
    if trial:
        deny = deny + [f"Bash({p})" for p in TRIAL_GIT_DENY if f"Bash({p})" not in deny]
    return {"allow": allow, "deny": deny}


def interactive_settings(reg: dict = None) -> dict:
    """Claude Code settings for the interactive seat: dontAsk, so anything outside the
    read-only allowlist is refused (the seat guard) instead of prompting."""
    reg = reg or load()
    perms = claude_permissions("interactive", reg)
    return {"permissions": {"defaultMode": "dontAsk", "allow": perms["allow"], "deny": perms["deny"]}}


def _agent_body(role: str, trial: bool) -> str:
    body = role_prompt(role)
    if role != "interactive":
        body = (trial_contract() if trial else worker_contract()).rstrip() + "\n\n" + body
    return body


def trial_agent(role: str, reg: dict) -> tuple:
    """(name, definition) of the dispatch-scoped Claude agent a trial arm runs as: the trial
    contract (never commit) ahead of the role prompt, under a name no production dispatch uses.
    The definition goes to the CLI as `--agents <file in the arm's output directory>`: it is never
    written into the working directory or ~/.claude/agents, so it cannot outlive the dispatch or
    be picked up by a later one. Model and effort come from the argv."""
    s = seat(role, reg)
    return AGENT_PREFIX + "trial-" + role, {
        "description": f"Trial arm of the {role} seat (generated per dispatch; never persisted). {s.get('purpose', '')}".strip(),
        "prompt": _agent_body(role, True).rstrip() + "\n",
        "tools": claude_tools(s),
    }


def render_agent(role: str, reg: dict, pin_model: bool = True, trial: bool = False) -> str:
    """The Claude agent file for a seat. pin_model=False leaves model and effort out of the
    front matter (the dispatch argv supplies them): the content then no longer depends on which
    model or effort a trial arm runs, so concurrent arms can share one file."""
    s = seat(role, reg)
    body = _agent_body(role, trial)
    front = {
        "name": s["agent"],
        "description": f"GENERATED by `pipeline render-agents` from roles/registry.json; do not hand-edit. {s.get('purpose','')}",
        "model": s["model_q"],
        "effort": s["effort"],
        "tools": ", ".join(claude_tools(s)),
    }
    if not pin_model:
        del front["model"], front["effort"]
    return "---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in front.items()) + "---\n" + body.rstrip() + "\n"


def inline_prompt(role: str, trial: bool = False) -> str:
    """Codex and agy seats get no agent files: the contract and role prompt lead every brief."""
    return (trial_contract() if trial else worker_contract()).rstrip() + "\n\n" + role_prompt(role).rstrip() + "\n"


codex_prompt = inline_prompt


def _prefix_tokens(pattern: str) -> list:
    return pattern.rstrip("*").split()


# registry tool grant -> the agy tools that exercise it (fnmatch patterns over the `tool_name` of agy's
# stream-json `step_update` tool steps; the names come from the `init` event's tool list).
AGY_TOOLS = {
    "webfetch": ("search_web", "read_url_content", "browser_*", "open_browser_url", "read_browser_page",
                 "execute_browser_javascript", "capture_browser_*", "list_browser_pages", "click_browser_pixel"),
    "task": ("invoke_subagent", "define_subagent", "manage_subagents"),
    "read": ("view_file",), "glob": ("find_by_name",), "grep": ("grep_search",), "list": ("list_dir",),
    "bash": ("run_command", "send_command_input"),
}
# Grants agy CAN withhold: `edit` through the deny rule `write_file(/)` (verified against the real binary:
# the edit tools are refused, never run). Every other grant a seat lacks is enforced by detection only.
AGY_PREVENTED = ("edit",)


def agy_withheld_tools(role: str, reg: dict) -> dict:
    """{tool-name pattern: grant} for the grants this seat lacks that agy cannot withhold (see
    AGY_PREVENTED). The dispatch watches agy's event stream for them: the first use kills the worker
    and fails the dispatch (DECISION withheld-web-tools)."""
    s = seat(role, reg)
    return {pat: grant for grant, pats in AGY_TOOLS.items() if not s["tools"].get(grant) for pat in pats}


def agy_settings(role: str, reg: dict) -> dict:
    """agy session settings: workers run with --dangerously-skip-permissions (agy's headless
    mode cannot prompt), so what a seat may not do is refused by explicit deny rules, which agy
    still applies under that flag (verified against the real binary): external-channel posting
    for every seat, and agy's file-writing tools (`write_file(/)` covers write_to_file, the edit
    tools and sed_file) for a seat whose registry grant has edit=false, as the Claude seats deny
    Edit/Write/NotebookEdit. agy has no switch for its other tools (`search_web`, `read_url_content`,
    the browser and subagent tools): `--settings` takes only permissions, deny rules do not reach
    them, and a user-level hooks.json is not loaded in print mode. Those grants are enforced by
    detection instead (agy_withheld_tools; see docs/WORKER-COMPATIBILITY.md)."""
    s = seat(role, reg)
    deny = [f"command({' '.join(_prefix_tokens(p))})" for p in EXTERNAL_CHANNEL_PATTERNS]
    if not s["tools"].get("edit"):
        deny.append("write_file(/)")
    if s.get("sealed"):
        deny.append("command(git push)")  # as the sealed Claude path denies `git push *`
    return {"permissions": {"deny": deny}}


def codex_rules() -> str:
    """Codex execpolicy: unsealed Codex seats run outside the sandbox (its workspace-write
    mode makes .git read-only, so commits fail); these forbidden prefixes still apply."""
    lines = ["# GENERATED by `pipeline render-agents` from pipeline/roles.py; do not hand-edit.",
             "# No pipeline seat posts to external channels."]
    for p in EXTERNAL_CHANNEL_PATTERNS:
        toks = ", ".join(json.dumps(t) for t in _prefix_tokens(p))
        lines.append(f'prefix_rule(pattern = [{toks}], decision = "forbidden", '
                     f'justification = "pipeline: no external posting")')
    return "\n".join(lines) + "\n"


CODEX_RULES = "pipeline.rules"


def codex_rules_dir() -> Path:
    override = os.environ.get("PIPELINE_CODEX_RULES_DIR")
    return Path(override) if override else Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "rules"


def rendered_agents(reg: dict = None) -> dict:
    reg = reg or load()
    out = {f"{AGENT_PREFIX}{role}.md": render_agent(role, reg)
           for role in reg["roles"] if cli_of(reg["roles"][role]["model"], reg) == "claude"}
    out[INTERACTIVE_SETTINGS] = json.dumps(interactive_settings(reg), indent=2) + "\n"
    return out


INTERACTIVE_SETTINGS = "pl-interactive.settings.json"


def agents_dir() -> Path:
    override = os.environ.get("PIPELINE_AGENTS_DIR")
    return Path(override) if override else Path.home() / ".claude" / "agents"


def write_agents(dest: Path = None, reg: dict = None) -> list:
    dest = dest or agents_dir()
    dest.mkdir(parents=True, exist_ok=True)
    files = rendered_agents(reg)
    written = []
    for name, text in files.items():
        (dest / name).write_text(text)
        written.append(dest / name)
    # a seat that moved off Claude leaves no stale agent file behind
    for stale in dest.glob(f"{AGENT_PREFIX}*.md"):
        if stale.name not in files:
            stale.unlink()
    return written


def write_codex_rules(dest: Path = None) -> Path:
    dest = dest or codex_rules_dir()
    dest.mkdir(parents=True, exist_ok=True)
    (dest / CODEX_RULES).write_text(codex_rules())
    return dest / CODEX_RULES


def drift(dest: Path = None, reg: dict = None) -> list:
    """Files whose on-disk content differs from the regenerated content (or are missing)."""
    dest = dest or agents_dir()
    files = rendered_agents(reg)
    bad = []
    for name, text in files.items():
        p = dest / name
        if not p.exists() or p.read_text() != text:
            bad.append(str(p))
    bad += [str(p) for p in sorted(dest.glob(f"{AGENT_PREFIX}*.md")) if p.name not in files]
    return bad


# ---- user-level allow rules: the seat keeps its eyes however it was launched ----
#
# `pl` passes the seat's settings file. A session resumed with plain `claude --resume`
# keeps the agent and its "don't ask" mode but loses that file, and with it every allowed
# command. These allow rules (pipeline commands and read-only shell; the only write is
# `pipeline plan-write`, which writes plan.md files that pass plan-check) also live in
# the user's Claude settings so the seat can still see and steer the engine. Deny rules and the write guard stay in the seat's own settings.

def user_allow_rules() -> list:
    return [f"Bash({v})" for v in PIPELINE_COMMANDS + READONLY_SHELL + READONLY_GH]


def user_settings_path() -> Path:
    override = os.environ.get("PIPELINE_CLAUDE_SETTINGS")
    return Path(override) if override else Path.home() / ".claude" / "settings.json"


def write_user_settings(path: Path = None) -> Path:
    """Add missing allow rules to the user's Claude settings; everything else is kept."""
    path = path or user_settings_path()
    cfg = json.loads(path.read_text()) if path.exists() and path.read_text().strip() else {}
    allow = cfg.setdefault("permissions", {}).setdefault("allow", [])
    missing = [r for r in user_allow_rules() if r not in allow]
    if missing:
        allow.extend(missing)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, indent=2) + "\n")
    return path


def user_settings_drift(path: Path = None) -> list:
    path = path or user_settings_path()
    try:
        allow = (json.loads(path.read_text()).get("permissions") or {}).get("allow") or []
    except (OSError, ValueError):
        allow = []
    return [] if all(r in allow for r in user_allow_rules()) else [f"{path} (pipeline allow rules missing)"]


def codex_rules_drift(dest: Path = None) -> list:
    p = (dest or codex_rules_dir()) / CODEX_RULES
    return [] if p.exists() and p.read_text() == codex_rules() else [str(p)]
