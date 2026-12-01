"""Plan grammar. Line-based, parsed, enforced: a capability not written into a plan
does not run.

    ## Phase N: Name (role)        one phase, one role. role=gate -> operator sentinel
    EXIT: <shell predicate>        engine runs after worker; phase cannot complete while it fails
    AFTER: 1, 2                    explicit deps; phases whose deps are met run concurrently
    TIMEOUT: <seconds>             per phase (per dispatch attempt)
    LANES: <items-file>            fan out one dispatch per non-empty line of the file
    CEILING: <n>                   max concurrent lanes, or hard iteration cap with ITERATE
    REVIEW: cross                  two sealed reviewers (Claude Code + Antigravity) after EXIT; either can block (`on` accepted)
    SURFACE: <glob> <surface>      score prose artifacts against a register standard
    GATE: <sentinel-path>          (gate phases) the file the operator must write
    ATTEMPTS: <n>                  worker attempts before the phase burns (default 2)
    MODEL: <provider/model>        pin the model (trials only; seats otherwise come from the registry)
    TRIAL: arm                     (with MODEL) a trial arm: runs under the trial protections (never commits,
                                    git writes refused, filesystem sandbox, dispatch-scoped agent); only
                                    `pipeline trial` writes it. A MODEL pin alone is just a pinned model
    EFFORT: low|medium|high|xhigh  override the seat's effort/reasoning variant for this phase
    ITERATE: on                    Ralph-loop: fresh session per iteration, no prompt/failure carryover;
                                    requires CEILING and at least one EXIT; forbids LANES
    PROGRESS: <shell predicate>    optional; exit 0 = iteration advanced (default: built-in signal)
    CAPTURE: <relative-path>       the engine saves the worker's final JSON message to this WORKDIR path
                                    (for sealed seats that cannot write files)

Everything else under a phase heading is the brief: task facts handed to the worker.
Free text before the first heading is the plan preamble (shared context). The
preamble may carry `WORKDIR: <path>` (worker cwd; default is the plan's directory)
and `DECISION <name>: ...` lines recording named operator decisions."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

HEADING = re.compile(r"^##\s*Phase\s+(\d+)\s*:\s*(.+?)\s*\((\w[\w-]*)\)\s*$")
DIRECTIVE = re.compile(r"^([A-Z][A-Z-]*):\s*(.*?)\s*$")
KNOWN = {"EXIT", "AFTER", "TIMEOUT", "LANES", "CEILING", "REVIEW", "SURFACE", "GATE", "ATTEMPTS", "MODEL", "EFFORT",
         "ITERATE", "PROGRESS", "COST-CEILING", "LANDING", "CAPTURE", "TRIAL"}

# The effort levels a plan may name. The one definition; plan-check (workflows.check_plan)
# then narrows it to the levels the phase's CLI accepts (roles.EFFORTS).
PLAN_EFFORTS = ("low", "medium", "high", "xhigh")

DEFAULT_TIMEOUT = 1800
DEFAULT_ATTEMPTS = 2
DEFAULT_CEILING = 2
GATE_ROLE = "gate"

DELIBERATION_MARKERS = ("figure out", "design the", "decide how", "decide whether",
                         "consider whether", "pick the best approach", "determine which")


class PlanError(ValueError):
    pass


@dataclass
class Phase:
    number: int
    name: str
    role: str
    brief: str = ""
    exits: list = field(default_factory=list)
    after: list = field(default_factory=list)
    after_explicit: bool = False
    timeout: int = DEFAULT_TIMEOUT
    lanes: str = None
    ceiling: int = DEFAULT_CEILING
    ceiling_explicit: bool = False
    review: str = None
    surfaces: list = field(default_factory=list)  # [(glob, surface)]
    gate: str = None
    attempts: int = DEFAULT_ATTEMPTS
    landing: bool = False
    model: str = None
    trial: bool = False  # TRIAL: arm -- set only by trial_plan; selects the trial protections
    effort: str = None
    iterate: bool = False
    iterate_progress: str = None
    capture: str = None  # engine saves the worker's final JSON message to this workdir-relative path
    line: int = 0

    @property
    def key(self) -> str:
        return str(self.number)

    @property
    def is_gate(self) -> bool:
        return self.role == GATE_ROLE

    def gate_sentinel(self, plan_dir: Path) -> Path:
        """The sentinel path the engine waits on: a relative GATE is relative to the
        plan file's directory (not WORKDIR); an absolute GATE is used as written."""
        g = Path(self.gate)
        return Path(os.path.abspath(g if g.is_absolute() else Path(plan_dir) / g))

    def default_gate_sentinel(self, plan_dir: Path) -> Path:
        return plan_dir / f".gate-{self.number}"


@dataclass
class Plan:
    path: Path
    preamble: str
    phases: list
    title: str = ""

    def by_number(self, n) -> Phase:
        for p in self.phases:
            if p.number == int(n):
                return p
        raise KeyError(n)

    @property
    def dir(self) -> Path:
        return self.path.parent

    @property
    def workdir(self) -> Path:
        for ln in self.preamble.splitlines():
            m = re.match(r"^WORKDIR:\s*(\S+)\s*$", ln.strip())
            if m:
                p = Path(m.group(1)).expanduser()
                return p if p.is_absolute() else (self.dir / p).resolve()
        return self.dir

    @property
    def decisions(self) -> list:
        return [ln.strip() for ln in self.preamble.splitlines() if ln.strip().startswith("DECISION ")]


def parse_text(text: str, path: Path = Path("plan.md")) -> Plan:
    phases: list = []
    preamble: list = []
    title = ""
    cur: Phase = None
    brief_lines: list = []

    def flush():
        if cur is not None:
            cur.brief = "\n".join(brief_lines).strip()

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\n")
        m = HEADING.match(line)
        if m:
            flush()
            n, name, role = int(m.group(1)), m.group(2), m.group(3)
            if any(p.number == n for p in phases):
                raise PlanError(f"line {lineno}: duplicate phase number {n}")
            cur = Phase(number=n, name=name, role=role, line=lineno)
            phases.append(cur)
            brief_lines = []
            continue
        if cur is None:
            if line.startswith("# ") and not title:
                title = line[2:].strip()
            preamble.append(line)
            continue
        if line.startswith("## "):
            raise PlanError(f"line {lineno}: malformed phase heading {line!r}; expected '## Phase N: Name (role)'")
        d = DIRECTIVE.match(line)
        if d and d.group(1) in KNOWN:
            key, val = d.group(1), d.group(2)
            _apply(cur, key, val, lineno)
            continue
        brief_lines.append(line)
    flush()

    plan = Plan(path=path, preamble="\n".join(preamble).strip(), phases=phases, title=title)
    _resolve(plan)
    return plan


def _apply(ph: Phase, key: str, val: str, lineno: int) -> None:
    if key == "EXIT":
        if not val:
            raise PlanError(f"line {lineno}: empty EXIT predicate")
        ph.exits.append(val)
    elif key == "AFTER":
        nums = [x.strip() for x in re.split(r"[,\s]+", val) if x.strip()]
        try:
            ph.after = [int(x) for x in nums]
        except ValueError:
            raise PlanError(f"line {lineno}: AFTER wants phase numbers, got {val!r}")
        ph.after_explicit = True
    elif key == "TIMEOUT":
        ph.timeout = _int(val, lineno, "TIMEOUT", minimum=1)
    elif key == "LANES":
        if not val:
            raise PlanError(f"line {lineno}: LANES wants an items file")
        ph.lanes = val
    elif key == "CEILING":
        ph.ceiling = _int(val, lineno, "CEILING", minimum=1)
        ph.ceiling_explicit = True
    elif key == "REVIEW":
        # `cross` is the spelling: two sealed reviewers on different model families after
        # EXIT passes; either can block. `on` is accepted and means the same.
        if val not in ("on", "cross"):
            raise PlanError(f"line {lineno}: REVIEW supports only 'cross' (or 'on'), got {val!r}")
        ph.review = "on"
    elif key == "SURFACE":
        parts = val.split()
        if len(parts) != 2:
            raise PlanError(f"line {lineno}: SURFACE wants '<glob> <surface>'")
        ph.surfaces.append((parts[0], parts[1]))
    elif key == "GATE":
        ph.gate = val
    elif key == "ATTEMPTS":
        ph.attempts = _int(val, lineno, "ATTEMPTS", minimum=1)
    elif key == "MODEL":
        if not val:
            raise PlanError(f"line {lineno}: MODEL wants provider/model")
        ph.model = val
    elif key == "TRIAL":
        if val != "arm":
            raise PlanError(f"line {lineno}: TRIAL must be 'arm', got {val!r}")
        ph.trial = True
    elif key == "EFFORT":
        if val not in PLAN_EFFORTS:
            raise PlanError(f"line {lineno}: EFFORT must be {'|'.join(PLAN_EFFORTS)}, got {val!r}")
        ph.effort = val
    elif key == "CAPTURE":
        if not val or Path(val).is_absolute() or ".." in Path(val).parts:
            raise PlanError(f"line {lineno}: CAPTURE wants a path relative to WORKDIR, got {val!r}")
        ph.capture = val
    elif key == "ITERATE":
        if val != "on":
            raise PlanError(f"line {lineno}: ITERATE supports only 'on', got {val!r}")
        ph.iterate = True
    elif key == "PROGRESS":
        if not val:
            raise PlanError(f"line {lineno}: PROGRESS wants a shell predicate")
        ph.iterate_progress = val
    elif key == "LANDING":
        if val != "on":
            raise PlanError(f"line {lineno}: LANDING accepts only 'on'")
        ph.landing = True
    elif key == "COST-CEILING":
        raise PlanError(f"line {lineno}: COST-CEILING is reserved for a future directive")


def _int(val, lineno, key, minimum):
    try:
        n = int(val)
    except ValueError:
        raise PlanError(f"line {lineno}: {key} wants an integer, got {val!r}")
    if n < minimum:
        raise PlanError(f"line {lineno}: {key} must be >= {minimum}")
    return n


def _resolve(plan: Plan) -> None:
    """Default deps are strict sequence (each phase after the previous one in file order).
    Validate deps exist, no self/forward cycles, gate phases have no worker directives."""
    prev = None
    numbers = {p.number for p in plan.phases}
    for p in plan.phases:
        if not p.after_explicit:
            p.after = [prev] if prev is not None else []
        for a in p.after:
            if a not in numbers:
                raise PlanError(f"phase {p.number} (line {p.line}): AFTER references unknown phase {a}")
            if a == p.number:
                raise PlanError(f"phase {p.number} (line {p.line}): AFTER references itself")
        if p.is_gate:
            if p.exits or p.lanes or p.review or p.surfaces:
                raise PlanError(f"phase {p.number} (line {p.line}): gate phases take no EXIT/LANES/REVIEW/SURFACE")
            if not p.gate:
                p.gate = str(p.default_gate_sentinel(plan.dir))
            if p.iterate:
                raise PlanError(f"phase {p.number} (line {p.line}): ITERATE not allowed on gate phases")
        else:
            if p.gate:
                raise PlanError(f"phase {p.number} (line {p.line}): GATE only applies to (gate) phases")
            if p.trial and not p.model:
                raise PlanError(f"phase {p.number} (line {p.line}): TRIAL: arm needs a MODEL: pin")
        if p.iterate:
            if p.lanes:
                raise PlanError(f"phase {p.number} (line {p.line}): ITERATE and LANES cannot be combined on a phase")
            if not p.ceiling_explicit:
                raise PlanError(f"phase {p.number} (line {p.line}): ITERATE requires CEILING")
            if not p.exits:
                raise PlanError(f"phase {p.number} (line {p.line}): ITERATE requires at least one EXIT")
        prev = p.number
    # cycle check
    order = topo_order(plan)
    if len(order) != len(plan.phases):
        stuck = [p for p in plan.phases if p.number not in set(order)]
        while True:  # drop phases that merely wait on the cycle, keep the members
            dep = {a for p in stuck for a in p.after}
            kept = [p for p in stuck if p.number in dep]
            if len(kept) == len(stuck):
                break
            stuck = kept
        where = ", ".join(f"phase {p.number} '{p.name}' (line {p.line})" for p in stuck)
        raise PlanError(f"plan has a dependency cycle through {where}")


def topo_order(plan: Plan) -> list:
    done, order = set(), []
    remaining = {p.number: set(p.after) for p in plan.phases}
    while remaining:
        ready = sorted(n for n, deps in remaining.items() if deps <= done)
        if not ready:
            break
        for n in ready:
            order.append(n)
            done.add(n)
            del remaining[n]
    return order


def parse_file(path) -> Plan:
    path = Path(path).resolve()
    if not path.exists():
        raise PlanError(f"plan not found: {path}")
    plan = parse_text(path.read_text(), path)
    if not plan.phases:
        raise PlanError(f"{path}: line 1: no phases found; expected a heading '## Phase N: Name (role)'")
    _apply_quick_brief(plan, path)
    return plan


QUICK_BRIEF_SIDECAR = "plan.brief"


def _apply_quick_brief(plan: Plan, path: Path) -> None:
    """Out-of-band brief for quick runs. quick writes the task verbatim to `plan.brief`
    beside the generated plan in the engine-owned quick store; that file, found only
    there, is the phase brief byte for byte and is never parsed as grammar. No text
    inside a plan file can select this: a plan anywhere else parses exactly as written."""
    from . import paths  # local: keeps plan.py importable without estate configuration
    sidecar = path.with_name(QUICK_BRIEF_SIDECAR)
    if path.name != "plan.md" or not sidecar.is_file():
        return
    if path.parent.parent.resolve() != paths.quick_dir().resolve():
        return
    plan.phases[0].brief = sidecar.read_bytes().decode("utf-8", errors="replace")


def deliberation_warnings(plan: Plan) -> list:
    """One warning line per phase whose brief contains a deliberation marker."""
    out = []
    for ph in plan.phases:
        if ph.is_gate:
            continue
        low = ph.brief.lower()
        hit = next((m for m in DELIBERATION_MARKERS if m in low), None)
        if hit:
            out.append(f"phase {ph.number} brief contains deliberation marker {hit!r}: pre-made decisions survive; open-ended briefs have timed out on this estate. Pre-decide the choice or accept the risk.")
    return out


def validate_roles(plan: Plan, known_roles: set) -> None:
    for p in plan.phases:
        if p.is_gate:
            continue
        if p.role not in known_roles:
            raise PlanError(f"phase {p.number} (line {p.line}): unknown role {p.role!r}; known: {sorted(known_roles)}")
