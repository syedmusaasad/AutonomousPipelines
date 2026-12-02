"""Dispatch: run one headless worker session as a disposable worker.

Each seat's model family picks its CLI (roles.cli_of):

  claude  `claude -p --output-format stream-json --verbose --agent pl-<role>
           --model <model> --effort <effort> --permission-mode dontAsk
           --allowed-tools <grants> --disallowed-tools <denies> ...`
  codex   `codex exec --json --model <model> -c model_reasoning_effort=<effort>
           --sandbox read-only | --dangerously-bypass-approvals-and-sandbox
           --cd <cwd> -o <last-message> -`
  agy     `agy --input-format stream-json --output-format stream-json --model <model>-<effort>
           --dangerously-skip-permissions --disable-slash-commands --settings <deny rules> -p ""`

All three read the brief on stdin (agy: one NDJSON `{"event":"user","message":{"content":...}}`
line). Codex and agy get the contract and role prompt ahead of the brief, since they have
no agent files. Sealed Codex seats run in the read-only sandbox; unsealed ones run
outside it (workspace-write makes .git read-only) under the generated execpolicy rules.
agy has no read-only mode that holds (its file tools are not confined by --sandbox or --mode),
so a sealed agy seat, and every agy trial arm, runs inside the bubblewrap mount namespace
(bwrap_argv): sealed = nothing writable but its scratch directory (agy's own state sits in a throwaway overlay); an arm
= its own directory too. Unsealed agy seats run with --dangerously-skip-permissions (headless
agy cannot prompt) plus deny rules for external posting, which agy still enforces. The JSON
event stream is written to a transcript file whose mtime is the liveness signal. Tokens and
cost come from the Claude `result` event, the Codex `turn.completed` events or the agy
`result` event (agy reports no cost).

Headless Claude Code start-up is kept lean (measured: about 2.4s -> 1.5s per launch on a
one-line prompt): non-essential traffic off, claude.ai connectors and every MCP server
outside --mcp-config off, no session persistence (the transcript file is the record),
and per-machine prompt sections moved out of the system prompt so every worker shares
one prompt-cache prefix.

PIPELINE_WORKER_BIN overrides both binaries (the suite uses a fake);
PIPELINE_CLAUDE_BIN / PIPELINE_CODEX_BIN / PIPELINE_AGY_BIN override one."""

import fnmatch
import glob
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import roles as roles_mod
from .util import now_iso, now_ts
from .usage import UsageAccumulator

DEFAULT_BINS = {"claude": "claude", "codex": "codex", "agy": "agy"}

# Environment for headless Claude Code workers: skip start-up network round trips that
# a disposable worker never uses, and keep the operator's claude.ai connectors (mail,
# drive, calendar...) out of every worker's tool list.
CLAUDE_HEADLESS_ENV = {
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    "DISABLE_AUTOUPDATER": "1",
}


def model_arg(model: str, effort: str = None) -> str:
    """Bare model id as the CLIs take it (a legacy 'provider/model#variant' is trimmed)."""
    return model.split("/", 1)[-1].split("#", 1)[0]


def agy_model(model: str, effort: str = None) -> str:
    """agy carries the effort in the model identifier (`agy models`: gemini-4-neon-medium), and
    refuses --effort next to such an id, so the pair is joined here."""
    base = model_arg(model)
    return f"{base}-{effort}" if effort else base


def agy_stdin(text: str) -> str:
    """agy reads no plain-text prompt on stdin; with --input-format stream-json it takes one NDJSON
    message per line and runs a turn for each. The brief is the one message."""
    return json.dumps({"event": "user", "message": {"content": text}}) + "\n"


def build_argv(*, binary: str, cli: str, agent: str, model: str, effort: str, cwd: Path = None,
               out_dir: Path = None, permissions: dict = None, sealed: bool = False,
               trial: bool = False, agents_file: Path = None, settings: dict = None) -> list:
    if cli == "claude":
        argv = [binary, "-p", "--output-format", "stream-json", "--verbose"]
        if agents_file is not None:  # trial arm: its agent is defined for this one invocation
            argv += ["--agents", str(agents_file)]
        argv += ["--agent", agent, "--model", model_arg(model)]
        if effort:
            argv += ["--effort", effort]
        argv += ["--permission-mode", "dontAsk"]
        perms = permissions or {}
        if perms.get("allow"):
            argv += ["--allowed-tools", ",".join(perms["allow"])]
        if perms.get("deny"):
            argv += ["--disallowed-tools", ",".join(perms["deny"])]
        argv += ["--strict-mcp-config", "--no-session-persistence",
                 "--exclude-dynamic-system-prompt-sections"]
        return argv
    if cli == "codex":
        argv = [binary, "exec", "--json", "--model", model_arg(model)]
        if effort:
            argv += ["-c", f'model_reasoning_effort="{effort}"']
        if sealed:
            argv += ["--sandbox", "read-only"]
        elif trial:
            # A trial arm's only writable root is its own directory (the --cd below), so it cannot
            # stage or commit into the enclosing repository even with an explicit path, nor write
            # anywhere else; /tmp and $TMPDIR are not writable roots either. Reads are unrestricted
            # (repository files, read-only git) and network access stays on (researcher arms).
            argv += ["--sandbox", "workspace-write",
                     "-c", "sandbox_workspace_write.network_access=true",
                     "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                     "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true"]
        else:
            argv += ["--dangerously-bypass-approvals-and-sandbox"]
        argv += ["--skip-git-repo-check", "--ephemeral"]
        if cwd is not None:
            argv += ["--cd", str(cwd)]
        if out_dir is not None:
            argv += ["-o", str(Path(out_dir) / "last-message.md")]
        argv.append("-")
        return argv
    if cli == "agy":
        argv = [binary, "--input-format", "stream-json", "--output-format", "stream-json",
                "--model", agy_model(model, effort), "--dangerously-skip-permissions", "--disable-slash-commands"]
        if settings:
            argv += ["--settings", json.dumps(settings)]
        argv += ["-p", ""]  # the prompt comes on stdin; -p only selects print mode
        return argv
    raise ValueError(f"unknown worker cli {cli!r}")


GIT_READ_ONLY = ("log", "show", "diff", "status", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file",
                 "blame", "shortlog", "describe", "name-rev", "show-ref", "for-each-ref", "merge-base",
                 "diff-tree", "diff-files", "diff-index", "count-objects", "whatchanged", "check-ignore",
                 "ls-remote", "grep", "var", "version", "help", "show-branch", "range-diff", "cherry",
                 "verify-commit", "verify-tag")

# The shim every trial arm finds first on PATH as `git`. It reads the subcommand past git's global
# options and refuses anything outside GIT_READ_ONLY, whatever -C, --git-dir or --work-tree point at
# (also -c, --exec-path and --output=, which could run code or write files). A read-only command runs the
# real git with optional locks off, so even `git status` leaves the index alone; GIT_CEILING_DIRECTORIES
# (which stops an unqualified `git` finding the enclosing repository) is lifted for those reads, so
# `git log` from the trial directory still reads the repository.
_GIT_GUARD = """#!{python}
import os, sys
REAL = {real!r}
READ_ONLY = {read_only!r}
args = sys.argv[1:]
i = 0
while i < len(args):
    a = args[i]
    if a in ("-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix"):
        i += 2
    elif a.split("=")[0] in ("--git-dir", "--work-tree", "--namespace", "--super-prefix") or a in (
            "--no-pager", "-p", "--paginate", "--bare", "--no-replace-objects", "--literal-pathspecs",
            "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs", "--no-optional-locks"):
        i += 1
    else:
        break
sub = args[i] if i < len(args) else ""
bad = [a for a in args[i + 1:] if a == "--output" or a.startswith("--output=") or a == "--no-index"]
if sub not in READ_ONLY or bad:
    sys.stderr.write("git: refused: this seat is sealed or a trial arm; only read-only git is allowed (%s), and nothing may be "
                     "staged or committed, whatever repository path is given.\\n" % ", ".join(READ_ONLY[:8] + ("...",)))
    sys.exit(126)
env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
env.pop("GIT_CEILING_DIRECTORIES", None)
os.execve(REAL, [REAL] + args, env)
"""


def install_git_guard(dest: Path, path_env: str) -> Path:
    """Write the git shim into `dest` and return `dest`: the directory a trial arm gets first on PATH.
    Returns None when no real git is found on `path_env` (the arm then has no git at all)."""
    real = shutil.which("git", path=path_env)
    if not real:
        return None
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    shim = dest / "git"
    shim.write_text(_GIT_GUARD.format(python=sys.executable, real=real, read_only=GIT_READ_ONLY))
    shim.chmod(0o755)
    return dest


_BWRAP_OK = {}


def bwrap_usable(overlay: bool = False) -> bool:
    """True when bubblewrap exists and can build the mount namespace bwrap_argv asks for
    (overlay=True: also the throwaway overlay a sealed seat's CLI state lives in)."""
    exe = shutil.which("bwrap")
    if not exe:
        return False
    key = (exe, overlay)
    if key not in _BWRAP_OK:
        probe = ["--overlay-src", "/etc", "--tmp-overlay", "/etc"] if overlay else []
        try:
            r = subprocess.run([exe, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "--cap-drop", "ALL",
                                *probe, "true"],
                               capture_output=True, timeout=30)
            _BWRAP_OK[key] = r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _BWRAP_OK[key] = False
    return _BWRAP_OK[key]


# Under $HOME a Claude arm may write only its own state: ~/.claude (sessions, projects, caches) and
# ~/.claude.json. Not ~/.config, ~/.cache or anything else. agy keeps its state (conversations,
# sign-in token, logs) in ~/.gemini/antigravity-cli; the rest of ~/.gemini (settings, credentials,
# trusted folders) is configuration and stays read-only.
CLAUDE_WRITABLE_HOME = (".claude", ".claude.json")
CLAUDE_READ_ONLY_IN_STATE = ("agents", "skills", "commands", "hooks", "plugins", "output-styles", "settings.json",
                             "settings.local.json", "CLAUDE.md", "keybindings.json")
AGY_STATE = ".gemini/antigravity-cli"
AGY_READ_ONLY_IN_STATE = ("builtin", "settings.json", "hooks.json", "mcp_config.json", "plugins", "skills")
BWRAP_STATE = {"claude": (CLAUDE_WRITABLE_HOME, ".claude", CLAUDE_READ_ONLY_IN_STATE),
               "agy": ((AGY_STATE,), AGY_STATE, AGY_READ_ONLY_IN_STATE)}


def bwrap_argv(argv: list, *, cwd: Path, tmp_dir: Path, home: str = None, cli: str = "claude",
               sealed: bool = False, config_dir: Path = None) -> list:
    """Wrap a worker's argv in a bubblewrap mount namespace: the whole filesystem is read-only except
    the worker's cwd, its private TMPDIR, and the CLI's own state under the home directory (never
    its agents, settings or hooks). The Bash and git denies are string patterns an interpreter walks
    around (Python running an absolute-path git, say); this is the barrier that holds whatever the
    worker executes: the enclosing repository's .git is read-only, so nothing can commit, stage or
    move a ref, and no file outside the writable roots can be written. Reads, network and the process
    table are untouched. sealed=True (a reviewer or scorer; agy only) drops the cwd from the writable
    roots: only the scratch directory can be written, the CLI's state directory is a throwaway overlay
    (its writes are discarded when the seat exits, so the operator's shared state never changes), and
    /tmp is left as it is (read-only) so the seat can still read what lives there. An unsealed agy
    trial arm gets the same overlay for its state directory, and the files agy would load as
    configuration (hooks.json, mcp_config.json, plugins, skills, settings.json) are read-only whether
    or not they exist (an empty read-only placeholder stands in for a missing one). Every sandbox
    gets its own pid namespace (with the host's process table visible, /proc/1/root is the host's root
    directory, writable for root, and walks around every read-only mount) and drops all capabilities. A sealed google seat
    keeps the network, so it additionally cannot reach what a host daemon would do on its behalf (every
    unix socket under /run, /tmp and the home directory is hidden: the docker socket first) or read the
    credentials a repository carries (config_dir: where the sanitized copies of the repository's git
    config are written; see repo_config_hides)."""
    home = Path(home or os.path.expanduser("~"))
    cwd, tmp_dir = Path(cwd).resolve(), Path(tmp_dir).resolve()
    state_names, state_root, state_ro = BWRAP_STATE[cli]
    # --cap-drop ALL: no capability inside the sandbox, so it cannot remount or unmount whatever the host's
    # AppArmor profile says. --unshare-pid (every sandbox): with the host's process table visible,
    # /proc/1/root is the host's root directory, writable for root, and walks around every read-only mount.
    out = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "--cap-drop", "ALL",
           "--die-with-parent", "--new-session"]
    found = shutil.which(argv[0])
    exe = Path(found).resolve() if found else Path(argv[0])
    under_tmp = lambda p: str(p) == "/tmp" or str(p).startswith("/tmp/")
    if not sealed and not (under_tmp(cwd) or under_tmp(tmp_dir) or under_tmp(exe)):
        out += ["--tmpfs", "/tmp"]  # a private /tmp (nothing in use lives there)
    state_dir = home / state_root
    state_paths = [home / n for n in state_names if (home / n).exists()]
    # agy (sealed seat or trial arm): the CLI needs a writable state directory to start (sign-in token,
    # conversations, logs), but neither may change the operator's shared one, which later production
    # dispatches load. It gets a throwaway overlay: reads see the real state, every write lands in
    # memory and is gone when the process exits. (Claude arms keep a writable ~/.claude.)
    overlay = cli == "agy"
    writable = ([] if sealed else [cwd]) + [tmp_dir]
    if not overlay:
        writable += state_paths
    if not sealed:
        # PIPELINE_TRIAL_RW: extra existing paths (os.pathsep-separated) the operator or the test suite
        # makes writable, e.g. the fake worker's call log. The worker cannot set its own launch
        # environment. A sealed seat honours none of them: its scratch directory is all it can write.
        writable += [Path(x).resolve() for x in os.environ.get("PIPELINE_TRIAL_RW", "").split(os.pathsep)
                     if x and Path(x).exists()]
    for w in writable:
        out += ["--bind", str(w), str(w)]
    if overlay:
        for sp in state_paths:
            out += ["--overlay-src", str(sp), "--tmp-overlay", str(sp)]
    # What configures or extends the CLI stays read-only even inside its own state directory: the
    # user-level agents, skills, commands, hooks, plugins, settings and CLAUDE.md. (Mounted after
    # the writable binds, so they win.) Everything else under $HOME, the global git config
    # (~/.gitconfig, ~/.config/git) included, is read-only already. A path that does not exist yet
    # is covered too (agy: hooks.json, mcp_config.json, plugins, skills may all be absent today): an
    # empty read-only placeholder is bound over it, so the arm cannot create what a later production
    # dispatch would load.
    if state_dir in writable or (overlay and state_dir in state_paths):
        for n in state_ro:
            p = state_dir / n
            if p.exists():
                out += ["--ro-bind", str(p), str(p)]
            elif overlay:
                if "." in n:  # a file (hooks.json, mcp_config.json): the empty, unwritable /dev/null
                    out += ["--ro-bind", "/dev/null", str(p)]
                else:  # a directory (plugins, skills): an empty read-only tmpfs
                    out += ["--tmpfs", str(p), "--remount-ro", str(p)]
    if sealed and cli == "agy":
        out += credential_hides(home)
        out += service_socket_hides(home, skip=[tmp_dir])
        if config_dir is not None:
            out += repo_config_hides(cwd, config_dir)
    return out + ["--"] + list(argv)


# A sealed google seat keeps the network (agy needs it), so it must not be able to push for lack of
# credentials, not only because the git shim refuses (an interpreter or an absolute-path git walks around
# the shim). Inside its sandbox these are empty or absent: git credential stores, the global git config
# (which may name a credential helper), the gh and hub configuration, ssh keys, netrc, the pipeline's own
# config directory (its GitHub token), and ssh/gpg agent sockets. What agy signs in with
# (~/.gemini/antigravity-cli, the GEMINI_/GOOGLE_/ANTIGRAVITY_ environment) is deliberately not listed.
CREDENTIAL_PATHS = (".git-credentials", ".config/git", ".gitconfig", ".config/gh", ".config/hub", ".ssh", ".netrc",
                    "_netrc", ".config/pipeline", ".cache/git", ".password-store", ".gnupg", ".config/glab-cli")
CREDENTIAL_SYSTEM_PATHS = ("/etc/gitconfig",)
AGENT_SOCKET_GLOBS = ("/tmp/ssh-*/agent.*", "/run/user/*/openssh_agent", "/run/user/*/keyring/ssh",
                      "/run/user/*/gnupg/S.gpg-agent*", "/run/user/*/gcr/ssh")
CREDENTIAL_ENV_NAMES = {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GITLAB_TOKEN",
                        "GL_TOKEN", "BITBUCKET_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
                        "NETRC", "GIT_SSH", "GIT_SSH_COMMAND", "GH_CONFIG_DIR", "GCM_CREDENTIAL_STORE", "GPG_AGENT_INFO"}
CREDENTIAL_ENV_KEEP = ("GEMINI_", "GOOGLE_", "ANTIGRAVITY_", "AGY_")
_CREDENTIAL_ENV_SUFFIX = re.compile(r"(?:^|_)(?:TOKEN|PAT|PASSWORD|SECRET)$")


def credential_hides(home: Path, environ: dict = None) -> list:
    """bwrap arguments that hide the credential stores (CREDENTIAL_PATHS under `home`, the system git config,
    agent sockets) from a sealed google seat: a directory becomes an empty read-only tmpfs, a file or socket
    an empty read-only /dev/null. Mounted last, so they win over every earlier bind."""
    environ = os.environ if environ is None else environ
    targets = [Path(home) / n for n in CREDENTIAL_PATHS] + [Path(x) for x in CREDENTIAL_SYSTEM_PATHS]
    sock = environ.get("SSH_AUTH_SOCK")
    if sock:
        targets.append(Path(sock))
    for g in AGENT_SOCKET_GLOBS:
        targets += [Path(x) for x in sorted(glob.glob(g))]
    out, seen = [], set()
    for t in targets:
        if str(t) in seen or not (t.exists() or t.is_symlink()):
            continue
        seen.add(str(t))
        if t.is_dir() and not t.is_symlink():
            out += ["--tmpfs", str(t), "--remount-ro", str(t)]
        else:
            out += ["--ro-bind", "/dev/null", str(t)]
    return out


# Unix sockets are reachable through a read-only mount, and a host daemon (docker, containerd, podman,
# systemd, dbus) does what it is asked for as root: a sealed seat would write the repository by asking the
# docker daemon to. Every socket under these roots is replaced by an empty read-only file. Abstract
# sockets and TCP services on localhost stay reachable (the seat needs the network): a recorded limit.
SOCKET_ROOTS = (("/run", 4), ("/var/run", 4), ("/tmp", 4), ("/var/tmp", 4), ("/dev/shm", 3))
SOCKET_HOME_DEPTH = 4
SOCKET_WALK_CAP = 40000
SOCKET_WALK_SKIP = {"proc", "sys", "node_modules"}


def find_unix_sockets(roots, cap: int = SOCKET_WALK_CAP) -> list:
    """Paths of the unix sockets under `roots` ((path, max depth) pairs); symlinks are not followed, a
    symlink to a socket is reported too. Bounded by `cap` directory entries."""
    found, seen_dirs, budget = [], set(), [cap]

    def walk(d: str, depth: int):
        if depth < 0 or budget[0] <= 0:
            return
        try:
            real = os.path.realpath(d)
            if real in seen_dirs:
                return
            seen_dirs.add(real)
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            return
        for e in entries:
            budget[0] -= 1
            try:
                if e.is_symlink():
                    if stat.S_ISSOCK(os.stat(e.path).st_mode):
                        found.append(e.path)
                elif e.is_dir(follow_symlinks=False):
                    if e.name not in SOCKET_WALK_SKIP:
                        walk(e.path, depth - 1)
                elif stat.S_ISSOCK(e.stat(follow_symlinks=False).st_mode):
                    found.append(e.path)
            except OSError:
                continue

    for root, depth in roots:
        walk(str(root), depth)
    return found


def service_socket_hides(home: Path, skip=()) -> list:
    """bwrap arguments hiding every unix socket under SOCKET_ROOTS and the home directory (except below
    the `skip` directories, the seat's own scratch area) behind an empty read-only /dev/null. A
    symlinked socket path is hidden together with its target."""
    skip = [str(Path(x).resolve()) for x in skip]
    out, done = [], set()
    for sock in find_unix_sockets(list(SOCKET_ROOTS) + [(str(home), SOCKET_HOME_DEPTH)]):
        for path in sorted({sock, os.path.realpath(sock)}):
            if path in done or any(path == k or path.startswith(k + os.sep) for k in skip):
                continue
            done.add(path)
            out += ["--ro-bind", "/dev/null", path]
    return out


_CONFIG_SECTION = re.compile(r'^\s*\[\s*([^\s\]"]+)(\s+"(?:[^"\\]|\\.)*")?\s*\](.*)$')
_CONFIG_DROP_SECTIONS = {"credential", "include", "includeif"}
_CONFIG_DROP_KEYS = re.compile(r"extraheader|sshcommand|askpass|password|token|secret|helper|cookie|credential|"
                               r"proxyauth|sslkey|sslcert|signingkey", re.I)
_URL_USERINFO = re.compile(r"(?<=://)[^/@\s\"']+@")


def sanitize_git_config(text: str) -> str:
    """A git config with the credentials removed: whole [credential], [include] and [includeIf] sections;
    every key naming a header, ssh command, askpass, password, token, secret, helper, cookie or key file;
    and the user:password@ part of every URL (remote.*.url, url.*.insteadOf, http.proxy, a section name).
    What is left is enough for git to read the repository (remotes, branches, core settings)."""
    lines = text.split("\n")
    out, i, drop = [], 0, False
    while i < len(lines):
        line = lines[i]
        i += 1
        while line.endswith("\\") and i < len(lines):  # a continued value is one logical line
            line += "\n" + lines[i]
            i += 1
        m = _CONFIG_SECTION.match(line)
        if m:
            drop = m.group(1).lower() in _CONFIG_DROP_SECTIONS
            if drop:
                continue
            rest = m.group(3).strip()
            line = line[:len(line) - len(m.group(3))]
            if rest and not rest.startswith(("#", ";")) and not _CONFIG_DROP_KEYS.search(rest.split("=")[0]):
                line += "\n\t" + rest  # `[a] key = v` on one line
        elif drop:
            continue
        elif line.strip() and not line.lstrip().startswith(("#", ";")) \
                and _CONFIG_DROP_KEYS.search(line.split("=", 1)[0]):
            continue
        out.append(_URL_USERINFO.sub("", line))
    return "\n".join(out)


def _git_dirs(cwd: Path) -> tuple:
    """(git dir, common dir) of the repository containing cwd, or (None, None)."""
    git = shutil.which("git")
    if not git:
        return None, None
    try:
        r = subprocess.run([git, "-C", str(cwd), "rev-parse", "--absolute-git-dir", "--git-common-dir"],
                           capture_output=True, text=True, timeout=30,
                           env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    lines = r.stdout.split("\n")
    if r.returncode != 0 or len(lines) < 2:
        return None, None
    gd, cd = Path(lines[0]), Path(lines[1])
    cd = cd if cd.is_absolute() else Path(cwd) / cd
    return gd.resolve(), cd.resolve()


def repo_config_hides(cwd: Path, dest: Path) -> list:
    """bwrap arguments for the git configuration of the repository around cwd (its git dir, its common dir
    when a linked worktree, and their submodule configs): each config file is replaced, inside the sandbox,
    by a sanitized copy (sanitize_git_config) written under `dest`, which the seat cannot write; FETCH_HEAD,
    which records the URL a fetch used, is emptied. The operator's files are not touched."""
    gd, cd = _git_dirs(cwd)
    if gd is None:
        return []
    dirs = list(dict.fromkeys([gd, cd]))
    targets = []
    for d in dirs:
        targets += [d / "config", d / "config.worktree"]
        if (d / "modules").is_dir():
            targets += sorted((d / "modules").glob("**/config"))
    out = []
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for n, t in enumerate(dict.fromkeys(targets)):
        if not t.is_file():
            continue
        copy = dest / f"config.{n}"
        copy.write_text(sanitize_git_config(t.read_text(errors="replace")))
        out += ["--ro-bind", str(copy.resolve()), str(t)]
    for d in dirs:
        if (d / "FETCH_HEAD").is_file():
            out += ["--ro-bind", "/dev/null", str(d / "FETCH_HEAD")]
    return out


def scrub_credential_env(env: dict) -> dict:
    """The environment a sealed google seat gets: no token or askpass or ssh-agent variable, and git told
    to read no global or system config and to use no credential helper (a second layer; the helper a
    repository's own .git/config names reads files hidden by credential_hides)."""
    out = {}
    for k, v in env.items():
        if k in CREDENTIAL_ENV_NAMES or k.startswith(("GIT_CONFIG_", "GCM_")) or k == "GIT_CONFIG":
            continue
        if _CREDENTIAL_ENV_SUFFIX.search(k) and not k.startswith(CREDENTIAL_ENV_KEEP):
            continue
        out[k] = v
    out.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                "GIT_TERMINAL_PROMPT": "0"})
    return out


def write_trial_agent(role: str, out_dir: Path, reg: dict) -> tuple:
    """A Claude trial arm runs as a dispatch-scoped agent, `pl-trial-<role>`, carrying the trial
    contract (no commits): the user-level `pl-<role>` file says to commit, and a seat that is not on
    Claude has no such file at all (they are rendered only for Claude seats, and the drift check
    forbids adding one). The definition is written into the arm's own output directory and handed
    over with `--agents`; nothing goes into the working directory or ~/.claude/agents, so no later
    dispatch of the same role in the same directory can find it, however the arm ended, and the
    registry stays untouched. Returns (agent name, definition file)."""
    name, definition = roles_mod.trial_agent(role, reg)
    path = Path(out_dir) / "agents.json"
    path.write_text(json.dumps({name: definition}, indent=1))
    return name, path


def worker_stdin(cli: str, role: str, brief: str, trial: bool = False) -> str:
    if cli in ("codex", "agy"):
        return roles_mod.inline_prompt(role, trial=trial).rstrip() + "\n\n---\n\n" + brief
    return brief


_LIMIT_WORDS = re.compile(r"usage limit|rate limit|hit your limit|limit reached|quota|resource_exhausted", re.I)


def is_quota_error(text: str) -> bool:
    """True when a transcript shows the subscription refused the run for usage limits:
    a Claude rate_limit_event whose status is "rejected", a Codex error/turn.failed
    event whose message names a usage or rate limit, or an agy `result` that did not succeed
    (or `error` event) whose error names a quota ("You have exhausted your quota on this model.",
    RESOURCE_EXHAUSTED)."""
    if not text:
        return False
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "rate_limit_event" and (ev.get("rate_limit_info") or {}).get("status") == "rejected":
            return True
        if t in ("error", "turn.failed"):
            msg = ev.get("message") or (ev.get("error") or {}).get("message") or ""
            if _LIMIT_WORDS.search(str(msg)):
                return True
        agy_ev = ev.get("event")
        if agy_ev == "error":
            if _LIMIT_WORDS.search(json.dumps(ev.get("error") or ev.get("message") or "")):
                return True
        elif agy_ev == "result":
            res = ev.get("result") or {}
            if isinstance(res, dict) and res.get("status") != "SUCCESS" \
                    and _LIMIT_WORDS.search(json.dumps(res.get("error") or "")):
                return True
    return False


def _agy_quota_texts(text: str) -> list:
    """The error text of every agy event that refused the run for a quota."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{") or '"event"' not in line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        res = ev.get("result") if ev.get("event") == "result" else None
        if ev.get("event") == "error":
            err = ev.get("error") or ev.get("message") or ""
        elif isinstance(res, dict) and res.get("status") != "SUCCESS":
            err = res.get("error") or ""
        else:
            continue
        err = err if isinstance(err, str) else json.dumps(err)
        if _LIMIT_WORDS.search(err):
            out.append(err)
    return out


def quota_reset(text: str, agy: bool = False):
    """When the usage limit resets, as the transcript states it (or None). Reads the whole text
    given, not a tail: diagnostics written after the refusal must not hide the reset time. agy=True:
    the transcript holds the prompt and tool output, so the reset time is read from the refusing event
    only; with none there, there is no reset time (None), never text found elsewhere."""
    for line in (text or "").splitlines():
        if '"rate_limit_event"' not in line:
            continue
        try:
            info = json.loads(line).get("rate_limit_info") or {}
        except (json.JSONDecodeError, AttributeError):
            continue
        if info.get("status") == "rejected" and info.get("resetsAt"):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(info["resetsAt"])))
    for err in _agy_quota_texts(text):  # agy: the reset wording sits in the refusing event's own error
        m = re.search(r"(?:try again in|resets? (?:in|at|after))\s+[^.\"\\]+", err, re.I)
        if m:
            return m.group(0)
    if agy:
        return None
    m = re.search(r"(?:try again in|resets? (?:in|at))\s+[^.\"\\]+", text or "", re.I)
    return m.group(0) if m else None


def worker_bin(cli: str = "claude") -> str:
    return (os.environ.get("PIPELINE_WORKER_BIN")
            or os.environ.get(f"PIPELINE_{cli.upper()}_BIN")
            or DEFAULT_BINS[cli])


_DELIVERABLE_STRIP = '.,;:!?()[]{}"\'`*<>'


def parse_deliverables(cwd, final_text: str) -> list:
    """Extract deliverable paths the worker registered in its own closing words.

    Scans only the LAST non-empty block of `final_text` (blocks are separated by
    blank lines) -- the worker's sign-off, not its narration. Each whitespace
    token is stripped of surrounding punctuation and checked against the
    filesystem: it must resolve to an existing regular file under `cwd` (absolute
    paths outside `cwd`, directories, and plain chatter words never match since
    they don't resolve to a real file there). Returns a deduped, sorted list of
    cwd-relative path strings."""
    cwd = Path(cwd)
    if not final_text:
        return []
    blocks = [b for b in re.split(r"\n\s*\n", final_text.strip()) if b.strip()]
    if not blocks:
        return []
    last_block = blocks[-1]
    try:
        cwd_resolved = cwd.resolve()
    except OSError:
        cwd_resolved = cwd
    found = set()
    for tok in re.findall(r"\S+", last_block):
        cleaned = tok.strip(_DELIVERABLE_STRIP)
        if not cleaned:
            continue
        p = Path(cleaned)
        if p.is_absolute():
            try:
                resolved = p.resolve()
            except OSError:
                continue
            try:
                rel = resolved.relative_to(cwd_resolved)
            except ValueError:
                continue
        else:
            rel = Path(cleaned)
            resolved = cwd / rel
        if resolved.is_file():
            found.add(rel.as_posix())
    return sorted(found)


def build_brief(*, task: str, role: str, cwd: Path, exits: list = (), extras: dict = None,
                previous_failure: str = None, preamble: str = None, budget_s: int = None) -> str:
    """Task facts only. The contract and discipline live in the role prompt (agent file)."""
    parts = []
    parts.append(f"WORKING DIRECTORY: {cwd}")
    parts.append(f"ROLE: {role}")
    if budget_s is not None:
        parts.append(
            f"TIME BUDGET: {budget_s}s. SHIP BY: {int(budget_s * 0.8)}s.\n"
            "Investigate only what the task names. At SHIP BY, stop investigating: land what exists\n"
            "(files written, commands run once each), write what remains to NOTES.md, and stop.\n"
            "The engine re-runs the EXIT predicates as the authority after you finish."
        )
    if extras:
        for k, v in extras.items():
            parts.append(f"{k}: {v}")
    if preamble:
        parts.append("\n## Plan context\n" + preamble.strip())
    parts.append("\n## Task\n" + task)  # verbatim: the worker gets the task text byte for byte
    if exits:
        parts.append("\n## EXIT predicates (the engine runs these after you finish; all must pass)")
        for e in exits:
            parts.append(f"- `{e}`")
    if previous_failure:
        parts.append("\n## Previous attempt failed. Attack this failure first.\n" + previous_failure.strip())
    out = "\n".join(parts)
    return out if out.endswith("\n") else out + "\n"


class DispatchResult:
    def __init__(self, **kw):
        self.outcome = kw.get("outcome")  # ok | failed | timeout | killed | outage | quota | tool_violation
        self.exit_code = kw.get("exit_code")
        self.wall_s = kw.get("wall_s", 0.0)
        self.tokens = kw.get("tokens", {"input": 0, "output": 0, "reasoning": 0, "total": 0})
        self.cost = kw.get("cost", 0.0)
        self.model = kw.get("model")
        self.session_id = kw.get("session_id")
        self.final_text = kw.get("final_text", "")
        self.error = kw.get("error")
        self.transcript = kw.get("transcript")
        self.pid = kw.get("pid")
        self.usage = kw.get("usage")  # New: independent usage with provenance
        self.deliverables = kw.get("deliverables")  # paths the worker registered, cwd-relative
        self.tool_violation = kw.get("tool_violation")  # {"tool", "grant"}: a withheld tool the worker used

    def as_row(self) -> dict:
        row = {
            "outcome": self.outcome, "exit_code": self.exit_code, "wall_s": round(self.wall_s, 2),
            "tokens": self.tokens, "cost": round(self.cost, 6), "model": self.model,
            "session_id": self.session_id, "error": self.error,
        }
        if self.usage is not None:
            row["usage"] = self.usage
        if self.deliverables is not None:
            row["deliverables"] = self.deliverables
        if self.tool_violation:
            row["tool_violation"] = self.tool_violation
        return row


def run_dispatch(*, brief: str, role: str, cwd: Path, out_dir: Path, timeout: int, env: dict = None,
                 model: str = None, effort: str = None, on_start=None, reg: dict = None,
                 trial: bool = False) -> DispatchResult:
    """Blocking: runs one worker to completion (or timeout). `on_start(pid, transcript)`
    is called right after spawn so the caller can journal dispatch.start. trial=True marks a
    trial arm: it gets the trial contract (never commit), git write commands are refused (a git
    shim first on PATH; a cwd-only filesystem sandbox: bubblewrap for Claude, Codex's own for Codex), and git cannot discover
    a repository above the arm's cwd."""
    reg = reg or roles_mod.load()
    s = roles_mod.seat(role, reg)
    model = model or s["model_q"]
    effective_effort = effort if effort is not None else s["effort"]
    out_dir.mkdir(parents=True, exist_ok=True)
    transcript = out_dir / "transcript.jsonl"
    brief_path = out_dir / "brief.md"
    brief_path.write_bytes(brief.encode("utf-8"))  # bytes: no newline translation
    (out_dir / "meta.json").write_text(json.dumps({
        "role": role, "model": model, "cli": roles_mod.cli_of(model, reg), "cwd": str(cwd), "started": now_iso(), "timeout": timeout,
    }, indent=1))

    cli = roles_mod.cli_of(model, reg)
    if trial and (Path(cwd).resolve() / ".git").exists():
        # The barriers rest on the arm's directory lying BELOW the repository: at a repository root
        # the sandbox's writable cwd would include .git itself. Refuse, never run weaker.
        result = DispatchResult(model=model, transcript=str(transcript), outcome="failed",
                                error=f"trial arm refused: its working directory {Path(cwd).resolve()} is a repository "
                                      "root (it contains .git); a trial arm must run in a directory below it")
        (out_dir / "result.json").write_text(json.dumps(result.as_row(), indent=1))
        return result
    perms = roles_mod.claude_permissions(role, reg, trial=trial) if cli == "claude" else None
    sealed = bool(s.get("sealed"))
    agent, agents_file = s["agent"], None
    if cli == "claude" and trial:
        agent, agents_file = write_trial_agent(role, out_dir, reg)  # trial contract; the seat may be on Codex
    stdin_path = out_dir / "stdin.md"
    stdin_text = worker_stdin(cli, role, brief, trial=trial)
    stdin_path.write_bytes(stdin_text.encode("utf-8"))
    feed_path = stdin_path
    if cli == "agy":  # the same text, as the one NDJSON message agy reads
        feed_path = out_dir / "stdin.ndjson"
        feed_path.write_bytes(agy_stdin(stdin_text).encode("utf-8"))
    argv = build_argv(binary=worker_bin(cli), cli=cli, agent=agent, model=model, effort=effective_effort,
                      cwd=Path(cwd).resolve(), out_dir=out_dir.resolve(), permissions=perms,
                      sealed=sealed, trial=trial,
                      agents_file=agents_file.resolve() if agents_file else None,
                      settings=roles_mod.agy_settings(role, reg) if cli == "agy" else None)
    full_env = dict(os.environ)
    if cli == "claude":
        full_env.update(CLAUDE_HEADLESS_ENV)
    full_env.update(env or {})
    agy_sealed = cli == "agy" and sealed
    if agy_sealed:
        full_env = scrub_credential_env(full_env)
    if (cli == "claude" and trial) or (cli == "agy" and (trial or sealed)):
        # Filesystem barrier (see bwrap_argv). Fails closed: without it a Claude arm could write the
        # repository through any interpreter, and agy has no read-only mode of its own, so the
        # seat does not run.
        what = "Claude trial arm" if cli == "claude" else ("agy sealed seat" if sealed else "agy trial arm")
        keep = "it read-only (scratch directory only)" if agy_sealed else "its writes inside the trial directory"
        if not (bwrap_usable(overlay=True) if cli == "agy" else bwrap_usable()):
            result = DispatchResult(model=model, transcript=str(transcript), outcome="failed",
                                    error=f"{what} needs a working `bwrap` (bubblewrap) to keep "
                                          f"{keep}; none is usable here")
            (out_dir / "result.json").write_text(json.dumps(result.as_row(), indent=1))
            return result
        tmp_dir = out_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        full_env["TMPDIR"] = str(tmp_dir.resolve())
        argv = bwrap_argv(argv, cwd=cwd, tmp_dir=tmp_dir, cli=cli, sealed=agy_sealed,
                          config_dir=out_dir / "sanitized-git" if agy_sealed else None)  # (agy: state in an overlay)
        # (a sealed agy seat also gets no credentials: bwrap_argv hides the stores, scrub_credential_env the variables)
    if agy_sealed and not trial:
        # A sealed google seat cannot write the local repository (read-only mounts), but `git push` of an
        # existing ref would update a remote without touching it: the git shim (first on PATH) refuses
        # every non-read-only subcommand, push included, whatever -C or --git-dir says.
        guard_dir = install_git_guard(out_dir / "guard-bin", full_env.get("PATH", os.defpath))
        if guard_dir:
            full_env["PATH"] = f"{guard_dir.resolve()}{os.pathsep}{full_env.get('PATH', os.defpath)}"
    if trial:
        # Unqualified git finds no repository from the arm's cwd upward, and the git shim (first on
        # PATH) refuses every write subcommand, explicit repository path or not. Codex arms add a
        # sandbox whose only writable root is the cwd (build_argv): the barrier for a git that is
        # not the shim.
        full_env["GIT_CEILING_DIRECTORIES"] = str(Path(cwd).resolve().parent)
        full_env["GIT_OPTIONAL_LOCKS"] = "0"
        guard_dir = install_git_guard(out_dir / "guard-bin", full_env.get("PATH", os.defpath))
        if guard_dir:
            full_env["PATH"] = f"{guard_dir.resolve()}{os.pathsep}{full_env.get('PATH', os.defpath)}"
    full_env["PIPELINE_ROLE"] = role
    full_env["PIPELINE_HEADLESS"] = "1"
    # agy cannot withhold a tool grant the seat lacks (web, subagents, ...): the dispatch watches the
    # event stream and the first use of one kills the worker (DECISION withheld-web-tools).
    withheld = roles_mod.agy_withheld_tools(role, reg) if cli == "agy" else {}
    # DECISION no-rollback: a violation discards the dispatch's result and touches nothing else. The
    # working tree is shared by concurrent phases and lanes, so the engine never undoes anything in it;
    # it stops the run for the operator (engine._dispatch raises the deliberate stop `tool_violation`).
    start = now_ts()
    result = DispatchResult(model=model, transcript=str(transcript))
    proc = None
    try:
        with open(transcript, "wb") as tf, open(feed_path, "rb") as sf:
            proc = subprocess.Popen(argv, stdin=sf, stdout=tf, stderr=subprocess.STDOUT,
                                    cwd=str(cwd), env=full_env, start_new_session=True)
            result.pid = proc.pid
            if on_start:
                on_start(proc.pid, transcript)
            try:
                if withheld:
                    code = _wait_watching(proc, transcript, timeout, withheld)
                else:
                    code = proc.wait(timeout=timeout)
                result.exit_code = code
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                result.exit_code = None
                result.outcome = "timeout"
    except FileNotFoundError as e:
        result.outcome = "failed"
        result.error = f"worker binary not found: {e}"
    except OSError as e:
        result.outcome = "outage"
        result.error = f"os error launching worker: {e}"
    result.wall_s = now_ts() - start
    parsed = parse_transcript(transcript)
    result.tokens = parsed["tokens"]
    result.cost = parsed["cost"]
    result.session_id = parsed["session_id"]
    result.final_text = parsed["final_text"]
    last = out_dir / "last-message.md"
    if not result.final_text and last.exists():
        result.final_text = last.read_text(errors="replace")
    result.usage = parsed.get("usage")  # New independent usage field
    result.deliverables = parse_deliverables(cwd, result.final_text)
    violation = agy_tool_violation(parsed.get("agy_tools") or [], withheld) if withheld else None
    if violation and result.outcome in (None, "timeout"):
        # A withheld tool was used (the watcher killed the worker, or it finished before the poll saw
        # it): the dispatch fails and nothing it produced is returned.
        tool, grant = violation
        result.tool_violation = {"tool": tool, "grant": grant}
        result.outcome = "tool_violation"
        result.final_text, result.deliverables = "", []
        killed = ("the worker was killed" if not getattr(proc, "group_survivors", False) else
                  "the worker's process group could NOT be fully killed (a member is still alive and may still "
                  "write to the working directory)")
        result.error = (f"tool violation: agy used `{tool}`, which the {role} seat does not have "
                        f"({grant}: false in the registry); {killed} and its result is discarded; "
                        "the working directory was left as it is")
    if result.outcome is None:
        if parsed["quota"] and (result.exit_code != 0 or parsed["agy_failed"]):
            # (agy can exit 0 with a failed `result` event that names the quota: still the usage limit)
            # The subscription's usage limit refused the run: neither the model's fault
            # nor a machine failure. There is no fallback seat; the phase waits for a retry.
            result.outcome = "quota"
            reset = quota_reset(parsed["raw"], agy=True) if cli == "agy" else quota_reset(parsed["tail"])
            result.error = f"subscription usage limit; resets {reset or 'unknown'}; tail: {parsed['tail'][-400:]}"
        elif result.exit_code == 0 and cli == "agy" and not parsed["agy_result"]:
            # agy always ends a run with a `result` event; exit 0 without one is not a finished run
            result.outcome = "failed"
            result.error = f"agy exited 0 without a result event; tail: {parsed['tail'][-600:]}"
        elif result.exit_code == 0 and not parsed["is_error"]:
            result.outcome = "ok"
        elif result.exit_code is not None and result.exit_code < 0:
            # killed by signal (sentry stall recovery, OOM, host): not the seat's fault
            result.outcome = "killed"
            result.error = f"worker killed by signal {-result.exit_code}; tail: {parsed['tail'][-600:]}"
        else:
            result.outcome = "failed"
            result.error = result.error or f"worker exit code {result.exit_code}; tail: {parsed['tail'][-600:]}"
    (out_dir / "result.json").write_text(json.dumps(result.as_row(), indent=1))
    return result


def agy_tool_violation(tools, withheld: dict):
    """(tool, grant) for the first of `tools` (agy tool names, in order of use) matching a withheld
    pattern in `withheld` ({fnmatch pattern: grant}), else None."""
    for tool in tools:
        for pat, grant in withheld.items():
            if fnmatch.fnmatchcase(tool, pat):
                return tool, grant
    return None


def _agy_tool_names(chunk: str) -> list:
    out = []
    for line in chunk.splitlines():
        line = line.strip()
        if '"step_update"' not in line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        su = ev.get("step_update") if isinstance(ev, dict) else None
        if isinstance(su, dict) and su.get("step_type") == "tool" and isinstance(su.get("tool_name"), str):
            out.append(su["tool_name"])
    return out


def _wait_watching(proc, transcript: Path, timeout: float, withheld: dict, poll: float = 0.2):
    """proc.wait(timeout) that also reads the transcript as it grows: the moment a tool step names a
    withheld tool the worker's process group is killed. Raises subprocess.TimeoutExpired like wait."""
    deadline = time.monotonic() + timeout
    pos, pending = 0, ""
    while True:
        try:
            with open(transcript, "rb") as f:
                f.seek(pos)
                data = f.read()
            pos += len(data)
            pending += data.decode("utf-8", errors="replace")
            cut = pending.rfind("\n") + 1  # only whole lines
            chunk, pending = pending[:cut], pending[cut:]
            if agy_tool_violation(_agy_tool_names(chunk), withheld):
                proc.group_survivors = not _kill_group(proc)
                return proc.poll()
        except OSError:
            pass
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            return proc.wait(timeout=min(poll, left))
        except subprocess.TimeoutExpired:
            continue


def _group_alive(pgid: int) -> bool:
    """True while any process is still a member of the process group `pgid` (a zombie awaiting reaping counts)."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_group(proc, grace: float = 10, settle: float = 5) -> bool:
    """Stop the worker's whole process group: SIGTERM, a grace period for the leader, then SIGKILL to the group
    whether or not the leader has gone (a child can outlive a leader that exits on SIGTERM). True when no member
    of the group is left alive; False when one survived the SIGKILL, so the caller must not report it killed."""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=settle)
    except subprocess.TimeoutExpired:
        pass
    deadline = time.monotonic() + settle
    while _group_alive(pgid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def parse_transcript(path: Path) -> dict:
    """Tokens, cost, session id, final text and executed shell commands from a worker
    transcript. Reads Claude Code stream-json, Codex --json, agy stream-json and legacy DevPass events."""
    tokens = {"input": 0, "output": 0, "reasoning": 0, "total": 0}
    empty = {"tokens": tokens, "cost": 0.0, "session_id": None, "final_text": "", "tail": "", "steps": 0,
             "quota": False, "usage": None, "is_error": False, "commands": [], "raw": "", "agy_failed": False,
             "agy_tools": [], "agy_result": False}
    try:
        raw = path.read_text(errors="replace")
    except OSError:
        return empty
    acc = UsageAccumulator()
    session_id = None
    texts = []
    commands = []
    is_error = False
    result_text = None
    agy_text = {}  # step_index -> text deltas
    agy_failed = False
    agy_tools = []  # tool_name of every agy tool step, in order
    agy_result = False  # an agy `result` event was seen
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        acc.feed_line(line)
        t = ev.get("type")
        session_id = (session_id or ev.get("session_id") or ev.get("thread_id") or ev.get("sessionID")
                      or ev.get("conversation_id"))
        agy_ev = ev.get("event")
        if agy_ev == "step_update":  # agy
            su = ev.get("step_update") or {}
            if su.get("step_type") == "tool" and isinstance(su.get("tool_name"), str):
                agy_tools.append(su["tool_name"])
            if su.get("step_type") == "agent_response" and su.get("text_delta"):
                agy_text.setdefault(su.get("step_index"), []).append(su["text_delta"])
            elif su.get("step_type") == "tool" and su.get("state") == "DONE" and su.get("tool_name") == "run_command":
                cmd = ((su.get("tool_info") or {}).get("parameters") or {}).get("CommandLine")
                if cmd:
                    commands.append(cmd)
            continue
        if agy_ev == "error":  # agy: a standalone error event fails the dispatch whatever the exit code
            agy_failed = is_error = True
            continue
        if agy_ev == "result":  # agy
            agy_result = True
            res = ev.get("result") or {}
            session_id = session_id or res.get("conversation_id") or None
            is_error = is_error or res.get("status") != "SUCCESS" or bool(res.get("finished_reason"))
            agy_failed = agy_failed or is_error
            if isinstance(res.get("response"), str) and res["response"].strip():
                result_text = res["response"]
            continue
        if t == "assistant":  # Claude
            for c in (ev.get("message") or {}).get("content") or []:
                if c.get("type") == "text" and c.get("text"):
                    texts.append(c["text"])
                elif c.get("type") == "tool_use" and c.get("name") == "Bash":
                    cmd = (c.get("input") or {}).get("command")
                    if cmd:
                        commands.append(cmd)
        elif t == "result":  # Claude
            is_error = bool(ev.get("is_error")) or ev.get("subtype") not in (None, "success")
            if isinstance(ev.get("result"), str):
                result_text = ev["result"]
        elif t in ("item.completed", "item.started"):  # Codex
            item = ev.get("item") or {}
            it = item.get("type") or item.get("item_type")
            if t == "item.completed" and it in ("agent_message", "assistant_message") and item.get("text"):
                texts.append(item["text"])
            elif t == "item.started" and it == "command_execution" and item.get("command"):
                commands.append(item["command"])
        elif t == "turn.failed":  # Codex
            is_error = True
        elif t == "text":  # legacy
            texts.append((ev.get("part") or {}).get("text", ""))
        elif t == "tool_use":  # legacy
            part = ev.get("part") or {}
            if part.get("tool") == "bash":
                inp = (part.get("state") or {}).get("input") or {}
                if isinstance(inp, dict) and inp.get("command"):
                    commands.append(inp["command"])
    snap = acc.snapshot()
    tokens = {"input": snap["input"], "output": snap["output"], "reasoning": snap["reasoning"]}
    tokens = {k: max(0, v) for k, v in tokens.items()}  # never negative, whatever the CLI reported
    tokens["total"] = tokens["input"] + tokens["output"] + tokens["reasoning"]
    usage = {
        "provider_total": snap["provider_total"],
        "input_tokens": snap["input"],
        "output_tokens": snap["output"],
        "reasoning_tokens": snap["reasoning"],
        "cache_read_tokens": snap["cache_read"],
        "cache_write_tokens": snap["cache_write"],
        "cost_usd": snap["cost"],
        "steps_completed": snap["steps"],
        "missing_fields": snap["missing_fields"],
        "telemetry_complete": snap["telemetry_complete"],
    }
    if agy_text:
        texts.append("".join(agy_text[max(agy_text, key=lambda k: (k is not None, k or 0))]))
    final_text = result_text if result_text else (texts[-1] if texts else "")
    return {
        "tokens": tokens, "cost": snap["cost"], "session_id": session_id, "final_text": final_text,
        "tail": raw[-2000:], "raw": raw, "agy_failed": agy_failed, "agy_tools": agy_tools, "agy_result": agy_result, "steps": snap["steps"], "quota": is_quota_error(raw), "usage": usage,
        "is_error": is_error, "commands": commands,
    }
