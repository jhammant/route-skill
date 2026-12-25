"""``route ultra``: plan a goal, build it as a swarm on the best models with quota,
review each unit from another model family, fix what the repros confirm,
integrate on the run's own branch and report.

Everything the run does to the repository happens in worktrees under the state
dir and on branches named for the run. The user's checked-out branch, the base
branch and every remote are never written: merging ``ultra/<run-id>`` is the one
step left to a person, and summary.md spells out the command. Nothing here ever
asks for approval.
"""

from __future__ import annotations

import contextlib
import io
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from . import caps, cli
from .complexity import is_long_horizon
from .digest import digest_preamble, write_digest
from .eligibility import check_pin, gate_keys, is_remote, quota_provider
from .outcomes import score_from_fix_passes
from .pools import Pool, pool_family, pools_for_host
from .roster import role_for
from .sensitive import detect_sensitive
from .storage import atomic_write, state_dir
from .swarm import provider_slots
from .swarm_dispatch import (artefact_pathspecs, has_result_commit, is_artefact, never_committed, render_brief,
                             resolve_base_ref, run_swarm_manifest, signal_tree, stage_argv, swarm_dir,
                             ungraded_outcome, worker_state)
from .swarm_status import utc_now
from .ultra_plan import Plan, PlanError, lint_plan, merge_overlaps, parse_plan, planner_prompt, to_manifest
from .ultra_review import (SEVERITIES, Finding, confirm, fix_prompt, merge_prompt, needs_review, parse_review,
                           resolved, review_prompt, unit_diff)
from .ultra_safety import run_checked, screen_digest
from .ultra_select import (candidates, dispatch_template, model_label, model_rank, pick, review_independence,
                           pinned, set_pin)

RUN_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
SCHEMA = "route-ultra-progress/1"
MAX_FIX_PASSES = 2
#: Passes a unit can earn after those, one at a time: its check has to pass and the pass has
#: to leave fewer confirmed findings open than the one before it did.
EXTRA_FIX_PASSES = 2
#: What a unit merged with low findings left earns, as a share of a clean merge after the same passes.
PARTIAL_SHARE = 0.5
#: Seconds. Module constants so a test (or an operator) can shorten them.
PLANNER_TIMEOUT = 1800
REVIEW_TIMEOUT = 1800
FIX_TIMEOUT = 3600
#: A unit rebuilt on another arm after its worker hit a usage cap gets what the swarm gave the first.
UNIT_TIMEOUT = 3600
CHECK_TIMEOUT = 600
#: How long a cancel waits for SIGTERM to work before it sends SIGKILL.
CANCEL_GRACE = 5.0
FINISHED = frozenset({"done", "failed", "planned", "cancelled", "interrupted"})


def ultra_dir(run_id: str) -> Path:
    """Where one run's plan, manifest, progress, logs, worktrees and summary live."""
    return state_dir() / "ultra" / run_id


def new_run_id(goal: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:24].rstrip("-") or "ultra"
    return f"{slug}-{datetime.now(timezone.utc):%Y%m%d%H%M%S}"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, errors="replace")


class Run:
    """One run's directory and progress.json, written before every step acts.

    A watcher (``route ultra status``) and a canceller only ever see this file,
    so it carries every PID the run started and each unit's current state.
    ``session`` is the Claude Code session that started the run, so a watcher in
    another window can leave it alone.
    Mutations and saves share a reentrant lock; direct/nested progress edits
    must also hold ``lock`` so serialization never races another unit's update.
    """

    def __init__(self, run_id: str, goal: str, repo: Path, base: str, host: str, session: str | None = None):
        self.id = run_id
        self.dir = ultra_dir(run_id)
        self.lock = threading.RLock()
        self._arm_slots: dict[str, threading.BoundedSemaphore] = {}
        self._worktree_lock = threading.Lock()
        self.provider_slots: dict[str, threading.Semaphore] = {}
        self.stopping = threading.Event()
        #: The run's live quota mapping (set by the run once it has one), so a cap can be
        #: marked from code that was not handed it.
        self.quota: dict | None = None
        #: Why the run could not go on, once every arm that could plan was at a usage cap.
        self.stranded = ""
        self.progress: dict = {
            "schema": SCHEMA, "run_id": run_id, "goal": goal, "repo": str(repo), "base": base,
            "base_sha": None, "host": host, "session": session, "pid": os.getpid(), "state": "starting", "step": "",
            "started_at": utc_now(), "updated_at": None, "finished_at": None, "exit_code": None,
            "context": {}, "planner": None, "plan_problems": [], "pids": [], "units": {}, "held": [],
            "integration": {}, "open": None, "notes": [], "quota_events": [], "quota_standing": [],
        }

    def save(self) -> None:
        with self.lock:
            self.progress["updated_at"] = utc_now()
            atomic_write(self.dir / "progress.json", json.dumps(self.progress, indent=2) + "\n")

    def step(self, state: str, step: str = "") -> None:
        with self.lock:
            self.progress.update(state=state, step=step)
            self.save()

    def note(self, text: str) -> None:
        with self.lock:
            self.progress["notes"].append(text)
            print(f"ultra: {text}", flush=True)
            self.save()

    def unit(self, unit_id: str, **fields) -> dict:
        with self.lock:
            row = self.progress["units"].setdefault(unit_id, {"id": unit_id, "state": "planned", "fix_passes": 0})
            row.update(fields)
            self.save()
            return row

    def track(self, pid: int) -> None:
        with self.lock:
            self.progress["pids"].append(pid)
            self.save()

    def untrack(self, pid: int) -> None:
        with self.lock:
            self.progress["pids"] = [p for p in self.progress["pids"] if p != pid]
            self.save()

    def finish(self, state: str, exit_code: int) -> None:
        with self.lock:
            self.progress.update(state=state, exit_code=exit_code, finished_at=utc_now(), pids=[])
            self.save()

    def cap_hit(self, role: str, doing: str, arm: str, cap: caps.Cap, pools: dict[str, Pool],
                quota: dict | None = None) -> dict:
        """Record that ``arm`` reported a usage cap while ``doing`` something; the run's quota event.

        The cap's keys go ``critical`` in the run's quota mapping, so no later
        pick in this run returns the arm or anything on the same model window,
        and the cap is remembered for later runs (``caps.record_cap``).
        """
        quota = self.quota if quota is None else quota
        record = caps.record_cap(arm, pools, cap, source=f"ultra:{self.id}:{role}")
        if quota is not None:
            caps.mark(quota, record["keys"])
        event = {"at": utc_now(), "role": role, "doing": doing, "arm": arm, "model": cap.model,
                 "window": cap.window, "resets": cap.resets, "resets_at": cap.resets_at, "keys": record["keys"],
                 "also_out": [other for other in caps.exhausted_arms(record["keys"], pools) if other != arm],
                 "message": cap.message, "fallback": None, "fallback_model": ""}
        with self.lock:
            self.progress["quota_events"].append(event)
            self.save()
        return event

    def capped_since(self, arm: str, pools: dict[str, Pool]) -> dict | None:
        """The quota event that has taken ``arm`` out of this run, if a cap met so far covers it.

        An arm chosen before the cap was met (a queued part, a verifier) asks
        this before it starts, so a spent window is not asked again.
        """
        keys = {key.lower() for key in gate_keys(arm, pools)}
        with self.lock:
            return next((event for event in self.progress["quota_events"]
                         if keys & {key.lower() for key in event["keys"]}), None)

    def cap_next(self, event: dict, arm: str | None, pools: dict[str, Pool]) -> None:
        """Say, once and on stderr, what the capped role does now: move to ``arm``, or stop."""
        with self.lock:
            event.update(fallback=arm, fallback_model=model_label(pools[arm]) if arm in pools else "")
            self.save()
        print(f"ultra: {quota_event_line(event)}", file=sys.stderr, flush=True)

    def arm_slot(self, arm: str, pool: Pool) -> threading.BoundedSemaphore:
        """Share one dispatch cap across roles; never wait while holding the progress lock."""
        with self.lock:
            if arm not in self._arm_slots:
                # Match the swarm's minimum of one for a non-positive configured limit.
                self._arm_slots[arm] = threading.BoundedSemaphore(max(1, pool.parallel_limit))
            return self._arm_slots[arm]

    @contextlib.contextmanager
    def dispatch_slot(self, arm: str, pools: dict[str, Pool]):
        """Respect both the arm's limit and the account shared by its siblings."""
        slot = self.provider_slots.get(quota_provider(arm, pools))
        with self.arm_slot(arm, pools[arm]), slot or contextlib.nullcontext():
            yield


def _resolve_base(repo: Path, base: str) -> str | None:
    if base.startswith("-"):
        return None
    probe = _git(repo, "rev-parse", "--is-inside-work-tree")
    if probe.returncode or probe.stdout.strip() != "true":
        return None
    sha = _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    return sha.stdout.strip() if sha.returncode == 0 else None


def _dispatch(run: Run, arm: str, pools: dict[str, Pool], host: str, prompt: str, cwd: Path,
              log_name: str, timeout: float, on_cap: Callable[[caps.Cap], None] | None = None) -> tuple[int, str]:
    """Run one model on a prompt in a directory, logging to the run dir; (exit code, output)."""
    log = run.dir / "logs" / log_name
    template = dispatch_template(arm, pools, host=host)
    pid_box: list[int] = []

    def started(pid: int) -> None:
        pid_box.append(pid)
        run.track(pid)

    # cli._dispatch keeps its subprocess, environment and log local to this call;
    # it has no shared lease/counter and does not enforce Pool.parallel_limit itself.
    with run.dispatch_slot(arm, pools):
        try:
            rc = cli._dispatch(template, prompt, target=arm, cwd=cwd, log=log, timeout=timeout,
                               on_start=started, on_cap=on_cap)
        finally:
            for pid in pid_box:
                run.untrack(pid)
    try:
        return rc, log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rc, ""


# -- usage caps ------------------------------------------------------------------

def quota_event_line(event: dict) -> str:
    """One line for a quota event: what was capped, when it resets, and what the role did next."""
    doing = event.get("doing") or event.get("role") or "the work"
    if event.get("fallback"):
        label = f" ({event['fallback_model']})" if event.get("fallback_model") else ""
        return f"{caps.describe(event)}; {doing} on {event['fallback']}{label} instead"
    return f"{caps.describe(event)}; no other arm left for {doing}"


def quota_lines(progress: dict) -> list[str]:
    """What status and the summaries say about quota: caps hit in the run, then arms skipped for a known one."""
    lines = [quota_event_line(event) for event in progress.get("quota_events") or []]
    for row in progress.get("quota_standing") or []:
        limit = " ".join(part for part in (row.get("model"), row.get("window")) if part)
        lines.append(f"skipped {', '.join(row['arms'])}: already at {'its ' + limit if limit else 'a usage'} limit"
                     + (f" until {row['resets']}" if row.get("resets") else "")
                     + (f" (seen by {row['source']})" if row.get("source") else ""))
    return lines


def note_standing_caps(run: Run, pools: dict[str, Pool], quota: dict) -> None:
    """Attach the run's quota mapping, and flag the arms a cap from an earlier run has already removed.

    The records come with the quota snapshot (route's own and claude-swarm's);
    a run that silently planned on its second choice would look like a bug.
    """
    run.quota = quota
    run.provider_slots = provider_slots(quota)
    standing = []
    for row in getattr(quota, "caps", None) or []:
        arms = caps.exhausted_arms(row["keys"], pools)
        if arms:
            standing.append({"arms": arms, "keys": row["keys"], "model": row.get("model", ""),
                             "window": row.get("window", ""), "resets": row.get("resets", ""),
                             "resets_at": row.get("resets_at"), "source": row.get("source", "")})
    with run.lock:
        run.progress["quota_standing"] = standing
        run.save()
    for line in quota_lines({"quota_standing": standing}):
        print(f"ultra: {line}", file=sys.stderr, flush=True)


def capped_out(run: Run, doing: str, pools: dict[str, Pool], quota: dict, host: str, allow_lower: bool) -> str:
    """Why nothing can take over ``doing``: what was capped, when it resets, and how to rerun."""
    with run.lock:
        events = list(run.progress.get("quota_events") or [])
    seen: dict[str, str] = {}
    for event in events:
        seen.setdefault(event["arm"], caps.describe(event))
    resets = sorted({(event["resets_at"], event["resets"]) for event in events if event.get("resets_at")})
    # --pool pins this run; a pool outside the pin that still has quota is the first thing to try.
    unpinned = [arm for arm in candidates(pools, quota, host=host, allow_lower=allow_lower, role="planning")
                if arm not in pinned([arm], "planner")]
    # --allow-lower-models is for the Sonnet/Kimi class; a free or local arm is not a planner to suggest.
    lower = [] if allow_lower else [arm for arm in candidates(pools, quota, host=host, allow_lower=True,
                                                              role="planning")
                                    if model_rank(pools[arm], "planning") >= 1]
    advice = (f"Rerun with --pool {unpinned[0]}" if unpinned else
              f"Rerun with --allow-lower-models ({lower[0]} has quota)" if lower else "")
    if resets:
        advice = (f"{advice}, or wait for the reset ({resets[0][1]})" if advice else
                  f"No other model has quota: rerun after the reset ({resets[0][1]})")
    return f"no model left for {doing}: " + "; ".join(seen.values()) + f". {advice or 'No other model has quota'}."


def _set_aside(log: Path, arm: str) -> None:
    """Keep a capped attempt's log beside the one the next arm writes."""
    try:
        os.replace(log, log.with_name(f"{log.stem}.capped-{arm}{log.suffix}"))
    except OSError:
        pass


def _dispatch_role(run: Run, role: str, doing: str, arm: str, pools: dict[str, Pool], quota: dict, host: str,
                   prompt: str, cwd: Path, log_name: str, timeout: float, again) -> tuple[str | None, int, str]:
    """``_dispatch`` that survives a usage cap: (the arm that answered or None, exit code, output).

    When the arm's output is a cap, its window is marked spent for the run and
    the role moves to whatever ``again()`` picks next; the capped arm is never
    asked twice. None means every candidate was capped, and the output
    returned is the last cap message.
    """
    tried: set[str] = set()
    while True:
        tried.add(arm)
        detected: list[caps.Cap] = []
        rc, text = _dispatch(run, arm, pools, host, prompt, cwd, log_name, timeout, detected.append)
        if not detected:
            return arm, rc, text
        _set_aside(run.dir / "logs" / log_name, arm)
        event = run.cap_hit(role, doing, arm, detected[0], pools, quota)
        following = again()
        if following in tried:
            following = None
        run.cap_next(event, following, pools)
        if following is None:
            return None, rc, text
        arm = following


@contextlib.contextmanager
def _throwaway(repo: Path, path: Path, rev: str, *, lock):
    """A detached worktree removed afterwards, with metadata changes serialized per run.

    Git can scan a sibling worktree's commondir while another thread removes it.
    """
    with lock:
        added = _git(repo, "worktree", "add", "--detach", str(path), rev)
    if added.returncode:
        raise RuntimeError(f"could not create worktree at {path}: {added.stderr.strip()}")
    try:
        yield path
    finally:
        with lock:
            _git(repo, "worktree", "remove", "--force", str(path))


def _head(worktree: Path) -> str | None:
    head = _git(worktree, "rev-parse", "--verify", "HEAD")
    return head.stdout.strip() if head.returncode == 0 and getattr(head, "stdout", None) else None


class CommitError(RuntimeError):
    """A result that could not be kept: wrong branch, or git refused the commit."""


MOVED = "its check moved the branch it ran on"


def _on_branch(worktree: Path, branch: str, base_sha: str | None = None) -> str | None:
    """Why the worktree is not on ``branch`` (descending from the base), or None.

    A linked worktree shares the repository's refs, so a model told to work in
    it can still check out main or the base branch; every commit and merge the
    orchestrator makes is preceded by this check so nothing lands anywhere but
    on a branch the run owns.
    """
    head = _git(worktree, "symbolic-ref", "-q", "HEAD")
    current = head.stdout.strip() if head.returncode == 0 else ""
    if current != f"refs/heads/{branch}":
        return f"worktree is on {current or 'a detached HEAD'}, not refs/heads/{branch}"
    if base_sha and _git(worktree, "merge-base", "--is-ancestor", base_sha, "HEAD").returncode:
        return f"{branch} no longer descends from the base {base_sha[:12]}"
    return None


def _commit_if_changed(worktree: Path, message: str, *, branch: str | None = None,
                       base_sha: str | None = None, only: list[str] | None = None) -> bool:
    """Commit whatever changed; True when a commit was made, False when there was nothing to keep.

    Build artefacts are never staged, so a tree where nothing else changed has
    nothing to keep: a check that left ``__pycache__`` behind is not a change.
    With ``only``, those files are the whole commit, whatever else changed.

    Raises CommitError when the worktree is not on ``branch`` or git refused:
    a fix that exists only in a working tree is not a result, and the caller
    must not report one.
    """
    if branch is not None:
        reason = _on_branch(worktree, branch, base_sha)
        if reason:
            raise CommitError(reason)
    status = _git(worktree, "status", "--porcelain")
    if status.returncode:
        raise CommitError(f"git status failed: {status.stderr.strip()}")
    if not status.stdout.strip():
        return False
    paths = ["--", *only] if only else []
    literal = ["--literal-pathspecs"] if only else []
    added = _git(worktree, *literal, *(["add", "-f", *paths] if only else stage_argv()))
    if added.returncode:
        raise CommitError(f"git add failed: {added.stderr.strip()}")
    if _git(worktree, *literal, "diff", "--cached", "--quiet", *paths).returncode == 0:
        return False
    commit = _git(worktree, *literal, "commit", "-q", "-m", message, *paths)
    if commit.returncode:
        raise CommitError(f"git commit failed: {(commit.stderr or commit.stdout).strip()}")
    return True


# -- scope ---------------------------------------------------------------------

def _changed_paths(worktree: Path, base_sha: str) -> list[str]:
    """Repo-relative paths the unit's branch changed since the base (committed work only)."""
    diff = _git(worktree, "diff", "--name-only", base_sha, "HEAD")
    if diff.returncode:
        return []
    return [line.strip() for line in diff.stdout.splitlines() if line.strip()]


def out_of_scope(changed: list[str], touches: list[str], allowed: list[str] = ()) -> list[str]:
    """Changed paths the plan did not give the unit: a touch that is a directory covers everything
    under it, and paths ultra itself added (reviewer regression tests) are never counted."""
    prefixes = tuple(f"{touch.strip('/')}/" for touch in touches if touch.strip("/"))
    exact = {touch.strip("/") for touch in touches}
    return [path for path in changed
            if path not in exact and not path.startswith(prefixes) and path not in set(allowed)]


def _record_scope(run: Run, unit: dict, row: dict, base_sha: str) -> list[str]:
    """Record what a unit changed outside its planned touches; informative, never a failure."""
    with run.lock:
        state = run.progress["units"].get(unit["id"], {})
        reviews = [*state.get("prior_reviews", []), state.get("review") or {}]
    worktree = Path(row["worktree"])
    strayed = out_of_scope(_changed_paths(worktree, base_sha), unit.get("touches", []),
                           [path for review in reviews for path in review.get("carried_tests", [])])
    head = _git(worktree, "rev-parse", "--verify", "HEAD")
    run.unit(unit["id"], out_of_scope=strayed,
             result_sha=head.stdout.strip() if head.returncode == 0 and getattr(head, "stdout", None) else None)
    return strayed


# -- context -------------------------------------------------------------------

def _context(run: Run, context: str, session: str | None) -> str:
    """The note every prompt carries about the conversation; brief carries nothing.

    A suspected credential or configured sensitive path causes the digest
    to be deleted and the run to fall back to brief.
    """
    record = {"requested": context, "level": "brief", "note": ""}
    with run.lock:
        run.progress["context"] = record
    if context == "brief":
        run.save()
        return ""
    if not session:
        with run.lock:
            record["note"] = "no session id (set CLAUDE_CODE_SESSION_ID or pass --session)"
            run.save()
        return ""
    try:
        path = write_digest(session)
    except OSError as exc:
        with run.lock:
            record["note"] = f"digest unavailable: {exc}"
            run.save()
        return ""
    reason = screen_digest(path.read_text(encoding="utf-8", errors="replace"))
    if reason:
        path.unlink(missing_ok=True)
        with run.lock:
            record["note"] = f"digest refused ({reason}); workers get the goal only"
            run.note(f"context digest -> brief: {reason}")
        return ""
    with run.lock:
        record.update(level="digest", note=f"digest at {path}", path=str(path))
        run.save()
    return digest_preamble(path)


# -- plan ----------------------------------------------------------------------

def _plan_once(run: Run, planner: str, pools: dict[str, Pool], quota: dict, host: str, allow_lower: bool,
               prompt: str, repo: Path, base_sha: str, max_units: int,
               attempt: int) -> tuple[Plan | None, list[str], str | None]:
    """One planning attempt: (plan, problems, the arm that planned). The arm is None, with the
    reason as the only problem, when every arm that could plan turned out to be at a usage cap."""
    def again() -> str | None:
        arm = pick("planner", pools, quota, host=host, allow_lower=allow_lower)
        if arm is not None:
            with run.lock:
                run.progress["planner"] = arm
            run.step("planning", f"planner {arm} (attempt {attempt})")
        return arm

    with _throwaway(repo, run.dir / f"plan-{attempt}", base_sha, lock=run._worktree_lock) as worktree:
        planner, rc, text = _dispatch_role(run, "planner", "planning", planner, pools, quota, host, prompt, worktree,
                                           f"plan-{attempt}.log", PLANNER_TIMEOUT, again)
    if planner is None:
        run.stranded = capped_out(run, "planning", pools, quota, host, allow_lower)
        return None, [run.stranded], None
    if rc == 124:
        return None, ["planner timed out"], planner
    try:
        plan = merge_overlaps(parse_plan(text))
    except PlanError as exc:
        return None, [str(exc)], planner
    problems = lint_plan(plan, max_units=max_units)
    return (plan, [], planner) if not problems else (None, problems, planner)


def _plan(run: Run, planner: str, pools: dict[str, Pool], quota: dict, host: str, allow_lower: bool, goal: str,
          repo: Path, base: str, base_sha: str, max_units: int,
          context_note: str) -> tuple[Plan | None, list[str]]:
    """Plan, and on problems re-plan once with them appended; the planner sees its own mistakes.

    A planner at a usage cap has made no mistake to learn from: the attempt
    moves to the next arm instead (``_dispatch_role``) and is not the re-plan.
    ``progress["planner"]`` names the arm that last planned. When no arm was
    left to, the only problem is that reason and ``run.stranded`` carries it.
    """
    prompt = planner_prompt(goal, repo=repo, base=base, max_units=max_units, context_note=context_note)
    run.step("planning", f"planner {planner} (attempt 1)")
    plan, problems, planner = _plan_once(run, planner, pools, quota, host, allow_lower, prompt, repo, base_sha,
                                         max_units, 1)
    if plan is not None or planner is None:
        return plan, problems
    with run.lock:
        run.progress["plan_problems"] = list(problems)
    run.note("re-planning once: " + "; ".join(problems))
    run.step("planning", f"planner {planner} (attempt 2)")
    retry = prompt + ("\n\n# Problems with your previous plan (fix all of them)\n\n"
                      + "\n".join(f"- {problem}" for problem in problems) + "\n")
    plan, problems, planner = _plan_once(run, planner, pools, quota, host, allow_lower, retry, repo, base_sha,
                                         max_units, 2)
    if plan is None and planner is not None:
        with run.lock:
            run.progress["plan_problems"].extend(problems)
    return plan, problems


def _print_plan(plan: Plan, arms: dict[str, str], held: list[dict], planner: str, json_out: bool) -> None:
    if json_out:
        print(json.dumps({"plan": plan.to_dict(), "arms": arms, "held": held, "planner": planner}, indent=2))
        return
    print(f"plan: {plan.name} ({len(plan.units)} units; goal check: {plan.goal_check})")
    print("unit\ttier\tarm\tcheck\ttouches")
    for unit in plan.units:
        print(f"{unit.id}\t{unit.tier or '-'}\t{arms.get(unit.id, 'held')}\t{unit.check}\t{', '.join(unit.touches)}")
    for row in held:
        print(f"held: {row['id']}: {row['reason']}")


# -- review and fix ------------------------------------------------------------

def _read_regular_file(path: Path) -> bytes | None:
    """The bytes of a regular file reached without following a symlink, else None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def _write_new_file(path: Path, data: bytes) -> bool:
    """Create ``path`` with ``data``; False when anything is already there (link or file)."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except OSError:
        return False
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return True


def _tracked(worktree: Path, paths: list[str]) -> list[str]:
    """Those of ``paths`` that git holds as regular files in the worktree's index, in the order given.

    Git is the only record of what is on a unit's branch. A file that was
    written or copied but never committed (build output, anything an ignore
    rule covers) is not part of the unit, so it is not listed as one of its
    tests and its path is never handed to a git command.
    """
    if not paths:
        return []
    listed = _git(worktree, "--literal-pathspecs", "ls-files", "-s", "-z", "--", *paths)
    if listed.returncode:
        raise CommitError(f"git ls-files failed: {listed.stderr.strip()}")
    held = set()
    for entry in listed.stdout.split("\0"):
        mode, _, path = entry.partition("\t")
        if mode.startswith("100"):
            held.add(path)
    return [path for path in paths if path in held]


def _carry_review_tests(review_wt: Path, unit_wt: Path, unit_id: str, *, branch: str | None = None) -> list[str]:
    """New test files the reviewer wrote travel to the unit's branch, so repros can run there.

    Only untracked regular files under test directories qualify, reached and
    written without following symlinks and only inside the two worktrees: a
    reviewer cannot edit the unit's code or its existing tests through this
    door, and a link it plants (to a credential file, say) is not copied.
    Build output from running those tests stays behind. The commit holds those
    tests alone: the unit's check may have rewritten a tracked file since the
    commit the reviewer read.
    """
    status = _git(review_wt, "status", "--porcelain", "--untracked-files=all")
    review_root, unit_root = review_wt.resolve(), unit_wt.resolve()
    carried = []
    for line in status.stdout.splitlines():
        if not line.startswith("?? "):
            continue
        rel = line[3:].strip().strip('"')
        if not rel.startswith(("tests/", "test/")) or ".." in Path(rel).parts or is_artefact(rel):
            continue
        source, target = review_wt / rel, unit_wt / rel
        if source.is_symlink() or not source.is_file() or source.resolve() != review_root / rel:
            continue
        if target.is_symlink() or target.exists() or target.resolve() != unit_root / rel:
            continue
        data = _read_regular_file(source)
        if data is None:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if _write_new_file(target, data):
            carried.append(rel)
    if carried:
        try:
            _commit_if_changed(unit_wt, f"ultra({unit_id}): review tests", branch=branch, only=carried)
        except CommitError:
            # Tests that are not on the branch would not reach the merge; leave the tree as it was.
            _git(unit_wt, "reset", "-q", "--", *carried)
            for rel in carried:
                (unit_wt / rel).unlink(missing_ok=True)
            raise
    return carried


def _another_reviewer(tried: list[str], author: str, pools: dict[str, Pool], quota: dict, host: str,
                      allow_lower: bool) -> str | None:
    """A second reviewer after the first failed to deliver: cross-family if there is one."""
    others = candidates(pools, quota, host=host, allow_lower=allow_lower, role="review",
                        exclude_arms=set(tried) | {author})
    if not others:
        return None
    family = pool_family(pools[author]) if author in pools else ""
    foreign = [arm for arm in others if pool_family(pools[arm]) != family]
    return (foreign or others)[0]


def _review_unit(run: Run, unit: dict, row: dict, pools: dict[str, Pool], quota: dict, host: str,
                 allow_lower: bool, repo: Path, base_sha: str) -> list[Finding] | None:
    """Review the current branch tip. Return confirmed findings, or None if no reviewer delivered.

    None is a failed review, recorded as such on the unit: a crashed, timed-out
    or incoherent reviewer has not cleared anything. One other reviewer gets a
    try first, when there is one.
    """
    unit_id, worktree = unit["id"], Path(row["worktree"])
    with run.lock:
        state = run.progress["units"].get(unit_id, {})
        fixers = state.get("fixers", [])
        prior = list(state.get("prior_reviews", []))
        if state.get("review"):
            prior.append(state["review"])
    author = fixers[-1] if fixers else row["arm"]
    log_stem = f"review-{unit_id}" + (f"-fix-{len(fixers)}" if fixers else "")
    diff = unit_diff(worktree, base_sha)
    if not fixers and not needs_review(unit, diff):
        run.unit(unit_id, review={"skipped": "trivial change"})
        return []
    reviewer = pick("reviewer", pools, quota, host=host, author_arm=author, allow_lower=allow_lower)
    tried: list[str] = []
    failures: list[str] = []

    def another() -> str | None:
        return _another_reviewer(tried, author, pools, quota, host, allow_lower)

    while reviewer is not None:
        tried.append(reviewer)
        run.step("reviewing", f"{unit_id} by {reviewer} ({review_independence(author, reviewer, pools)})")
        try:
            with _throwaway(repo, run.dir / "review" / unit_id, row["branch"],
                            lock=run._worktree_lock) as review_wt:
                # A reviewer at a usage cap has reviewed nothing: the review moves to the next
                # arm (another family first) and that is not one of the two tries.
                answered, rc, text = _dispatch_role(
                    run, "reviewer", f"reviewing {unit_id}", reviewer, pools, quota, host, review_prompt(unit, diff),
                    review_wt, f"{log_stem}-{len(tried)}.log", REVIEW_TIMEOUT, another)
                if answered is None:
                    failures.append("no reviewer with quota (usage caps)")
                    break
                reviewer = tried[-1] = answered
                independence = review_independence(author, reviewer, pools)
                findings = parse_review(rc, text)
                carried = _carry_review_tests(review_wt, worktree, unit_id, branch=row.get("branch"))
        except (OSError, RuntimeError, ValueError) as exc:
            failures.append(f"{reviewer}: {exc}")
            run.note(f"review of {unit_id} by {reviewer} failed: {exc}")
            reviewer = another() if len(tried) < 2 else None
            continue
        confirmed, advisory = confirm(findings, worktree, timeout=CHECK_TIMEOUT)
        run.unit(unit_id, prior_reviews=prior, review={
            "reviewer": reviewer, "independence": independence, "agent_rc": rc, "findings": len(findings),
            "confirmed": [finding.to_dict() for finding in confirmed],
            "advisory": [finding.to_dict() for finding in advisory], "carried_tests": carried,
            "attempts": list(tried), "note": "; ".join(failures)})
        if carried and base_sha:
            # The tests are a new commit on the unit's branch; the commit recorded for the unit follows it.
            _record_scope(run, unit, row, base_sha)
        return confirmed
    if not failures:
        failures.append("no reviewer with quota")
    reason = "review failed: " + "; ".join(failures)
    run.unit(unit_id, state="review failed", reason=reason, prior_reviews=prior,
             review={"attempts": tried, "failed": failures})
    return None


def _pick_fixer(pass_no: int, previous: list[str], author: str, pools: dict[str, Pool], quota: dict,
                host: str, allow_lower: bool, tier: str, horizon: str) -> str | None:
    """The author fixes first; the second pass goes to a different model.

    An author that could not fix its own work gets a sibling from its family
    (same strengths, fresh eyes); a stranger that failed gives way to the best arm left.
    """
    if pass_no == 1 or not previous:
        return pick("fixer", pools, quota, host=host, author_arm=author, allow_lower=allow_lower,
                    tier=tier, horizon=horizon)
    first = previous[-1]
    usable = pinned(candidates(pools, quota, host=host, allow_lower=allow_lower,
                               role=role_for("coding:debug", tier, horizon)), "fixer")
    others = [arm for arm in usable if arm != first]
    if not others:
        # The first fixer again, unless it has since hit a usage cap (which takes it out of ``usable``).
        return first if first in usable else None
    if first == author:
        family = pool_family(pools[author])
        same = [arm for arm in others if pool_family(pools[arm]) == family]
        return same[0] if same else others[0]
    return others[0]


def _check_output(log: str) -> str:
    """The acceptance-check tail the swarm appended to the unit's log."""
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    marker = text.rfind("\nAcceptance check:")
    return text[marker + 1:] if marker >= 0 else text[-6000:]


def _add_findings(known: list[Finding], found: list[Finding]) -> list[Finding]:
    """``known`` plus what a later review ``found``, with nothing lost.

    Only the same finding seen again (same title, same repro) is folded into
    one entry, and that entry takes the worse of the two severities. Two
    findings that one command happens to show are still two findings.
    """
    merged = list(known)
    for finding in found:
        same = next((index for index, old in enumerate(merged)
                     if (old.title, old.repro) == (finding.title, finding.repro)), None)
        if same is None:
            merged.append(finding)
        elif SEVERITIES.index(finding.severity) < SEVERITIES.index(merged[same].severity):
            merged[same] = finding
    return merged


def _review_tests(run: Run, unit_id: str, worktree: Path) -> list[str]:
    """The test files reviewers added to the unit's branch that are still there.

    Only regular files that resolve inside the worktree and that git tracks
    count: a path recorded at one review is not trusted again later, when a
    fixer may have put a link in its way or taken the file off the branch.
    """
    with run.lock:
        state = run.progress["units"].get(unit_id, {})
        reviews = [*state.get("prior_reviews", []), state.get("review") or {}]
    root, added = worktree.resolve(), set()
    for review in reviews:
        for path in review.get("carried_tests", []):
            target = worktree / path
            if not target.is_symlink() and target.is_file() and target.resolve() == root / path:
                added.add(path)
    return _tracked(worktree, sorted(added))


def _own_branch(row: dict, base_sha: str) -> Path:
    """The unit's worktree, once it is known to be on the unit's own branch; CommitError otherwise.

    What follows resets and rewrites that branch, so it is never done to a
    tree that might be something else.
    """
    worktree, branch = Path(row["worktree"]), row.get("branch")
    problem = _on_branch(worktree, branch, base_sha or None) if branch else "the unit has no branch of its own"
    if problem:
        raise CommitError(problem)
    return worktree


def _back_to_commit(row: dict, base_sha: str, rev: str = "HEAD") -> None:
    """Put a unit's worktree back to what its last commit (or ``rev``) holds, build artefacts aside.

    A fixer stopped by a usage cap can leave half an edit behind. Nobody has
    reviewed it and no check has passed with it, so it must not be checked or
    committed together with what the unit keeps.
    """
    worktree = _own_branch(row, base_sha)
    for argv in (("reset", "-q", "--hard", rev), ("clean", "-q", "-fd", "--", ".", *artefact_pathspecs())):
        done = _git(worktree, *argv)
        if done.returncode:
            raise CommitError(f"git {argv[0]} failed: {done.stderr.strip()}")


def _check_without(unit: dict, row: dict, tests: list[str], base_sha: str, *, keep: bool) -> int:
    """The exit code of the unit's check on a commit that leaves ``tests`` out.

    The check runs on that commit itself, not on a tree with files moved
    aside, so what passes is what would merge. The worktree is first put back
    to its last commit: an earlier run of the check may have rewritten the
    very files that are to be taken out. The commit holds nothing but the
    removals. It stays only when ``keep`` and the check passed; otherwise the
    branch goes back to where it was. The check is the repo's own script and can
    switch branches, so the worktree is looked at again before that reset.
    """
    _back_to_commit(row, base_sha)
    worktree = Path(row["worktree"])
    before = _head(worktree)
    removed = _git(worktree, "--literal-pathspecs", "rm", "-q", "--", *tests)
    commit = removed if removed.returncode else _git(
        worktree, "--literal-pathspecs", "commit", "-q", "-m",
        f"ultra({unit['id']}): leave out the tests reviewers added", "--", *tests)
    if commit.returncode:
        _git(_own_branch(row, base_sha), "reset", "-q", "--hard", before)
        raise CommitError(f"the reviewers' tests could not be taken out: {(commit.stderr or commit.stdout).strip()}")
    tip = _head(worktree)
    rc = run_checked(unit["check"], worktree, timeout=CHECK_TIMEOUT).rc
    moved = _head(worktree) != tip
    if rc or moved or not keep:
        back = _git(_own_branch(row, base_sha), "reset", "-q", "--hard", before)
        if back.returncode:
            raise CommitError(f"the reviewers' tests could not be put back: {back.stderr.strip()}")
    if moved:
        raise CommitError(MOVED)
    return rc


def _check_kept(run: Run, unit: dict, row: dict, findings: list[Finding], base_sha: str, *,
                commit: bool) -> tuple[int, dict | None]:
    """The unit's check on the commit it would be kept at: 0 or the exit code it fails with.

    The worktree is first put back to its last commit. Then:

    - only low findings left: the unit would merge, without any test the
      reviewers added. Some of those fail while the findings are open, a
      repro need not say which, and one failing test in the result fails the
      goal check for every unit. So the check has to pass on the commit
      without them. With ``commit`` that commit is kept, and the second value
      says which tests were left out and the commit that still has them;
    - a medium or high finding left: the unit would stay on its own branch,
      tests and all. A failure that goes away without the reviewers' tests is
      those findings showing, which is already known and does not count.

    What passed is only the commit that was checked. A check that moves the
    branch gets it put back, and the unit is not kept (CommitError).
    """
    _back_to_commit(row, base_sha)
    worktree = Path(row["worktree"])
    tests = _review_tests(run, unit["id"], worktree)
    before = _head(worktree)
    if tests and all(finding.severity == "low" for finding in findings):
        rc = _check_without(unit, row, tests, base_sha, keep=commit)
        return rc, ({"paths": tests, "from": before} if commit and not rc else None)
    result = run_checked(unit["check"], worktree, timeout=CHECK_TIMEOUT)
    if _head(worktree) != before:
        back = _git(_own_branch(row, base_sha), "reset", "-q", "--hard", before)
        raise CommitError(MOVED + (f", and it could not be put back: {back.stderr.strip()}" if back.returncode else ""))
    if result.rc and tests and _check_without(unit, row, tests, base_sha, keep=False) == 0:
        return 0, None
    return result.rc, None


def _severities(findings: list[Finding]) -> str:
    """How many findings of each severity, worst first: ``1 high, 2 low``."""
    counts = {level: sum(1 for finding in findings if finding.severity == level) for level in SEVERITIES}
    return ", ".join(f"{count} {level}" for level, count in counts.items() if count)


def _fix_unit(run: Run, unit: dict, row: dict, confirmed: list[Finding], pools: dict[str, Pool],
              quota: dict, host: str, allow_lower: bool, base_sha: str = "") -> bool:
    """Up to MAX_FIX_PASSES rounds of repair, checks and fresh review, then EXTRA_FIX_PASSES
    more while the unit keeps getting better. True when the unit can go into the result.

    Every finding that was ever confirmed is re-run after every pass, not only
    the ones the fixer was told about: a second fix can undo the first, and a
    repro that times out or is refused has not passed.

    A unit that still has confirmed findings when the passes run out is not
    thrown away if its check passes on the commit it would be kept at (see
    ``_check_kept``). With only low findings left it goes into the result
    without the tests the reviewers added, with the findings recorded as
    ``outstanding``. With a medium or high one left it becomes ``open``:
    kept, tests and all, for the run's -open branch, never in the result.
    """
    unit_id, worktree, author = unit["id"], Path(row["worktree"]), row["arm"]
    check_output = None if row["accepted"] else _check_output(row["log"])
    outstanding = list(confirmed)
    fixers: list[str] = []
    reason = ""
    tier = unit.get("tier") or "moderate"
    horizon = "long" if is_long_horizon(unit.get("task", "")) else "short"
    # An accepted unit arrives here from its review; one whose check failed has had none.
    reviewed = bool(row["accepted"])
    reviewed_tip = _head(worktree) if reviewed else None
    open_before = len(outstanding) if reviewed else None
    improving, kept = False, True
    for pass_no in range(1, MAX_FIX_PASSES + EXTRA_FIX_PASSES + 1):
        if pass_no > MAX_FIX_PASSES and not improving:
            break
        fixer = _pick_fixer(pass_no, fixers, author, pools, quota, host, allow_lower, tier, horizon)
        if fixer is None:
            reason = "no fixer with quota"
            break
        fixers.append(fixer)
        run.unit(unit_id, state="fixing", fix_passes=pass_no, fixers=list(fixers))
        run.step("fixing", f"{unit_id} pass {pass_no} by {fixer}")
        prompt = fix_prompt(unit, check_output=check_output, confirmed=outstanding, pass_no=pass_no)
        before = _head(worktree)
        # A fixer at a usage cap fixed nothing: the pass goes to the next fixer, and is still this pass.
        answered, rc, _ = _dispatch_role(
            run, "fixer", f"fixing {unit_id}", fixer, pools, quota, host, prompt, worktree,
            f"fix-{unit_id}-{pass_no}.log", FIX_TIMEOUT,
            lambda: _pick_fixer(pass_no, fixers[:-1], author, pools, quota, host, allow_lower, tier, horizon))
        if answered is None:
            fixers.pop()
            run.unit(unit_id, fix_passes=pass_no - 1, fixers=list(fixers))
            reason = "no fixer with quota (usage caps)"
            if before and _head(worktree) != before:
                # A capped fixer committed part of its work itself. That commit may undo an earlier
                # fix, and no finding was run again on it, so it is not part of the unit either.
                try:
                    _back_to_commit(row, base_sha, before)
                except CommitError as exc:
                    reason, kept = f"{reason}; the unit could not be put back: {exc}", False
            break
        if answered != fixer:
            fixers[-1] = answered
            run.unit(unit_id, fixers=list(fixers))
        result = run_checked(unit["check"], worktree, timeout=CHECK_TIMEOUT)
        check_output = None if result.rc == 0 else result.output
        _, outstanding = resolved(confirmed, worktree, timeout=CHECK_TIMEOUT)
        try:
            _commit_if_changed(worktree, f"ultra({unit_id}): fix pass {pass_no}", branch=row.get("branch"))
        except CommitError as exc:
            reason = f"fix pass {pass_no} could not be kept: {exc}"
            kept = False
            break
        if base_sha:
            _record_scope(run, unit, row, base_sha)
        if rc != 0:
            reason = f"fixer exited {rc}"
        else:
            if result.rc == 0 and not outstanding:
                findings = _review_unit(run, unit, row, pools, quota, host, allow_lower,
                                        Path(run.progress["repo"]), base_sha)
                if findings is None:
                    return False
                reviewed, reviewed_tip = True, _head(worktree)
                if not findings:
                    run.unit(unit_id, state="fixed", reason=None, outstanding=[])
                    return True
                outstanding = findings
                confirmed = [*confirmed, *findings]
            reason = (f"check exit {result.rc}" if result.rc else "") + (
                ("; " if result.rc else "") + f"{len(outstanding)} confirmed finding(s) remain" if outstanding else "")
        improving = rc == 0 and result.rc == 0 and open_before is not None and len(outstanding) < open_before
        open_before = len(outstanding) if reviewed else None
    if kept and outstanding:
        # The last check ran before the last review, and a review can add a failing test:
        # the decision to keep the unit is made on the commit that would be kept.
        try:
            # Fixers changed the unit after its last review. A missing review never counts as
            # a clean one, so somebody looks at what they left before it merges.
            unseen = _head(worktree) != reviewed_tip and all(finding.severity == "low" for finding in outstanding)
            failing, left_out = _check_kept(run, unit, row, outstanding, base_sha, commit=not unseen)
            if unseen and not failing:
                # That check may have rewritten a tracked file. What the review finds is run in this
                # worktree, and has to show on the commit, not be hidden by what the check left.
                _back_to_commit(row, base_sha)
                findings = _review_unit(run, unit, row, pools, quota, host, allow_lower,
                                        Path(run.progress["repo"]), base_sha)
                if findings is None:
                    return False
                outstanding = _add_findings(outstanding, findings)
                failing, left_out = _check_kept(run, unit, row, outstanding, base_sha, commit=True)
        except CommitError as exc:
            reason = f"the unit could not be kept: {exc}"
        else:
            left = [finding.to_dict() for finding in outstanding]
            if failing:
                if check_output is None:
                    reason = f"check exit {failing} after the last review; {len(left)} confirmed finding(s) remain"
            elif any(finding.severity != "low" for finding in outstanding):
                run.unit(unit_id, state="open", outstanding=left,
                         reason=f"{len(left)} confirmed finding(s) remain ({_severities(outstanding)})")
                return False
            else:
                if left_out and base_sha:
                    _record_scope(run, unit, row, base_sha)
                run.unit(unit_id, state="fixed", outstanding=left, tests_left_out=left_out,
                         reason=f"{len(left)} low finding{'s' if len(left) != 1 else ''} left open")
                return True
    run.unit(unit_id, state="failed", reason=reason or "unresolved after fix passes",
             outstanding=[finding.to_dict() for finding in outstanding])
    return False


def _rebuild_unit(run: Run, unit: dict, row: dict, manifest: dict, pools: dict[str, Pool], quota: dict,
                  host: str, allow_lower: bool, base_sha: str) -> bool:
    """Build a unit again after its worker hit a usage cap; False when no arm is left to.

    The swarm ran the unit on an arm that answered with a cap message, so
    nothing was built and nothing was checked. The next worker arm gets the
    same brief in the same worktree, then the unit's check; its result stands
    as the unit's (``row`` is updated in place) and review and fixes follow as
    for any other unit. This is the build, not a fix pass.
    """
    unit_id, worktree, capped_arm = unit["id"], Path(row["worktree"]), row["arm"]
    doing = f"building {unit_id}"

    def again() -> str | None:
        return pick("worker", pools, quota, tier=unit.get("tier") or "moderate", host=host, allow_lower=allow_lower,
                    shape=unit.get("shape"), horizon="long" if is_long_horizon(unit.get("task", "")) else "short")

    event = run.cap_hit("worker", doing, capped_arm, caps.Cap.from_dict(row["capped"]), pools, quota)
    arm = again()
    run.cap_next(event, arm, pools)
    rc = None
    log = run.dir / "logs" / f"build-{unit_id}.log"
    if arm is not None:
        run.unit(unit_id, arm=arm, state="rebuilding", reason=None, rebuilt_after_cap=capped_arm)
        run.step("running", f"{unit_id} again on {arm} ({capped_arm} hit a usage cap)")
        brief = render_brief(manifest, SimpleNamespace(unit=unit, channel_capable=False), [])
        arm, rc, _ = _dispatch_role(run, "worker", doing, arm, pools, quota, host, brief, worktree, log.name,
                                    UNIT_TIMEOUT, again)
    if arm is None:
        run.unit(unit_id, state="failed", reason=f"not built: {capped_out(run, doing, pools, quota, host, allow_lower)}")
        return False
    result = run_checked(unit["check"], worktree, timeout=CHECK_TIMEOUT)
    with log.open("a", encoding="utf-8") as output:
        output.write(f"\nAcceptance check: {unit['check']}\n{result.output}")
    try:
        committed = _commit_if_changed(worktree, f"ultra({unit_id}): {arm} result", branch=row.get("branch"))
        if not committed and (missing := never_committed(worktree)):
            raise CommitError(missing)
        committed = committed or has_result_commit(worktree, base_sha)
    except (CommitError, OSError, subprocess.CalledProcessError) as exc:
        run.unit(unit_id, state="failed", reason=f"result could not be kept: {exc}", agent_rc=rc, log=str(log))
        return False
    state = worker_state(rc, result.rc, committed)
    reason = f"worker exited {rc}" if rc else "check failed" if result.rc else None
    row.update(arm=arm, state=state, accepted=state == "accepted", committed=committed,
               agent_rc=rc, log=str(log), rebuilt_after_cap=capped_arm)
    run.unit(unit_id, arm=arm, state=state, agent_rc=rc, log=str(log), reason=reason, rebuilt_after_cap=capped_arm)
    _record_scope(run, unit, row, base_sha)
    return True


# -- integrate and settle ------------------------------------------------------

def _integrate(run: Run, plan: Plan, rows: dict[str, dict], sound: set[str], repo: Path, base_sha: str,
               pools: dict[str, Pool], quota: dict, host: str, allow_lower: bool, goal: str) -> dict:
    """Merge every sound unit onto ultra/<run-id>, then run the goal check there. Units with nothing open go
    first, each group in plan order: one with a finding never takes a clean one's place in a conflict.

    Before every merge and commit the worktree must still be on that branch,
    descending from the base; if anything moved it (a model that checked out
    main, say) integration stops rather than touch whatever is checked out.
    """
    branch, path = f"ultra/{run.id}", run.dir / "integration"
    unchanged = [unit.id for unit in plan.units if rows.get(unit.id, {}).get("state") == "no-change"]
    result = {"branch": branch, "worktree": str(path), "merged": [], "no_change": unchanged, "goal_check": plan.goal_check,
              "goal_check_passed": False, "goal_check_rc": None, "goal_check_output": "", "fix": None}
    with run.lock:
        run.progress["integration"] = result
    run.step("integrating", f"creating {branch}")
    added = _git(repo, "worktree", "add", "-b", branch, str(path), base_sha)
    if added.returncode:
        with run.lock:
            result["error"] = f"could not create {branch}: {added.stderr.strip()}"
            run.save()
        return result
    with run.lock:
        outstanding = {uid for uid, state in run.progress.get("units", {}).items() if state.get("outstanding")}
    for unit in sorted((one for one in plan.units if one.id in sound), key=lambda one: one.id in outstanding):
        reason = _on_branch(path, branch, base_sha)
        if reason:
            with run.lock:
                result["error"] = f"integration stopped: {reason}"
            run.unit(unit.id, state="unmerged", reason=reason)
            continue
        problem = _merge_unit(run, unit.to_dict(), rows[unit.id]["branch"], path, branch, base_sha,
                              pools, quota, host, allow_lower, goal)
        if problem:
            run.unit(unit.id, state="conflict", reason=problem[:240])
            continue
        with run.lock:
            result["merged"].append(unit.id)
        run.unit(unit.id, state="merged")
    with run.lock:
        # Keep both report lists in plan order regardless of merge order.
        result["merged"] = [unit.id for unit in plan.units if unit.id in result["merged"]]
        result["unmerged"] = [unit.id for unit in plan.units if unit.id not in result["merged"]
                              and unit.id not in unchanged]
        head = _git(path, "rev-parse", "--verify", "HEAD")
        if head.returncode == 0 and getattr(head, "stdout", None):
            result["result_sha"] = head.stdout.strip()
    if result.get("error"):
        run.save()
        return result
    run.step("integrating", "goal check")
    check = run_checked(plan.goal_check, path, timeout=CHECK_TIMEOUT)
    if check.rc != 0:
        integrator = pick("integrator", pools, quota, host=host, allow_lower=allow_lower)
        if integrator is not None:
            run.step("integrating", f"goal check failed (exit {check.rc}); fix pass by {integrator}")
            unit = {"id": "integration", "task": f"{goal}\n\n(The units are merged on branch {branch}; "
                    "make the whole goal pass its check.)", "check": plan.goal_check}
            integrator, rc, _ = _dispatch_role(
                run, "integrator", "fixing the goal check", integrator, pools, quota, host,
                fix_prompt(unit, check_output=check.output, confirmed=[], pass_no=1), path, "integration-fix.log",
                FIX_TIMEOUT, lambda: pick("integrator", pools, quota, host=host, allow_lower=allow_lower))
            # None: every integrator was at a usage cap, so there is no fix to keep or re-check.
            if integrator is not None:
                with run.lock:
                    result["fix"] = {"arm": integrator, "agent_rc": rc}
                try:
                    _commit_if_changed(path, f"ultra({run.id}): integration fix", branch=branch, base_sha=base_sha)
                except CommitError as exc:
                    # The goal check must speak for the branch, so an unkept fix is not re-checked.
                    with run.lock:
                        result["error"] = f"integration fix not kept: {exc}"
                else:
                    check = run_checked(plan.goal_check, path, timeout=CHECK_TIMEOUT)
    with run.lock:
        head = _git(path, "rev-parse", "--verify", "HEAD")
        result.update(goal_check_passed=check.rc == 0, goal_check_rc=check.rc, goal_check_output=check.output[-4000:],
                      result_sha=(head.stdout.strip() if head.returncode == 0 and getattr(head, "stdout", None)
                                  else result.get("result_sha")))
        run.save()
    return result


def _conflicted(path: Path) -> list[str]:
    """Paths the in-progress merge left unresolved."""
    listing = _git(path, "diff", "--name-only", "--diff-filter=U")
    return [line.strip() for line in listing.stdout.splitlines() if line.strip()]


_MARKER = re.compile(rb"^(<{7}|={7}|>{7})( |$)", re.M)


def _has_markers(path: Path, rels: list[str]) -> list[str]:
    """Files among ``rels`` that still carry conflict markers (a deleted file is resolved)."""
    hit = []
    for rel in rels:
        data = _read_regular_file(path / rel)
        if data is not None and _MARKER.search(data):
            hit.append(rel)
    return hit


def _restore(path: Path, branch: str, before: str) -> None:
    """Put the integration worktree back where it was before a merge was attempted.

    The reset only happens while the worktree is still on the run's branch: a
    model that checked out main in it must not have main reset underneath it,
    and ``_integrate`` stops at the next branch check anyway.
    """
    _git(path, "merge", "--abort")
    if _git(path, "rev-parse", "HEAD").stdout.strip() != before and _on_branch(path, branch) is None:
        _git(path, "reset", "-q", "--hard", before)


def _merge_unit(run: Run, unit: dict, unit_branch: str, path: Path, branch: str, base_sha: str,
                pools: dict[str, Pool], quota: dict, host: str, allow_lower: bool, goal: str,
                *, resolve: bool = True) -> str | None:
    """Merge one unit branch into the integration worktree; the reason when it could not be.

    Artefact-only conflicts (a worker that committed its ``__pycache__``) are
    settled by dropping those paths: no model wrote them. A real conflict gets
    the integrator ONE pass in the live merge; anything short of a clean result
    with the unit's branch as an ancestor is undone, so the branch never carries
    half a merge. With ``resolve`` off no model is asked: a real conflict is
    undone and reported.
    """
    unit_id = unit["id"]
    before = _git(path, "rev-parse", "HEAD").stdout.strip()
    merge = _git(path, "merge", "--no-ff", "-m", f"ultra({run.id}): merge {unit_id}", unit_branch)
    if merge.returncode == 0:
        return None
    conflicted = _conflicted(path)
    if not conflicted:
        _restore(path, branch, before)
        detail = (merge.stdout + merge.stderr).strip().splitlines()
        return "merge failed: " + (detail[-1] if detail else "")
    artefacts = [rel for rel in conflicted if is_artefact(rel)]
    if artefacts:
        # Neither side wrote these by hand; the merge goes on without them.
        _git(path, "rm", "-q", "--cached", "--", *artefacts)
        for rel in artefacts:
            (path / rel).unlink(missing_ok=True)
        run.note(f"{unit_id}: {len(artefacts)} artefact conflict(s) dropped: " + ", ".join(artefacts[:5]))
    remaining = [rel for rel in conflicted if rel not in artefacts]
    resolver = None
    if remaining:
        if not resolve:
            _restore(path, branch, before)
            return "merge conflict: " + ", ".join(remaining)[:160]
        resolver = pick("integrator", pools, quota, host=host, allow_lower=allow_lower)
        if resolver is None:
            _restore(path, branch, before)
            return "merge conflict: " + ", ".join(remaining)[:160] + " (no integrator with quota)"
        run.unit(unit_id, state="resolving", resolver=resolver)
        run.step("integrating", f"{unit_id} conflicts on {len(remaining)} path(s); one pass by {resolver}")
        first = resolver
        resolver, _, _ = _dispatch_role(
            run, "integrator", f"resolving {unit_id}", resolver, pools, quota, host,
            merge_prompt(unit, branch=branch, conflicted=remaining, goal=goal), path, f"merge-{unit_id}.log",
            FIX_TIMEOUT, lambda: pick("integrator", pools, quota, host=host, allow_lower=allow_lower))
        if resolver is None:
            _restore(path, branch, before)
            return "merge conflict: " + ", ".join(remaining)[:160] + " (no integrator with quota: usage caps)"
        if resolver != first:
            run.unit(unit_id, resolver=resolver)
        markers = _has_markers(path, remaining)
        if markers:
            _restore(path, branch, before)
            return f"merge conflict: {resolver} left conflict markers in " + ", ".join(markers)[:160]
    reason = _on_branch(path, branch, base_sha)
    if reason is None:
        if _git(path, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
            # Still mid-merge: stage what was resolved (artefacts excluded) and commit it.
            _git(path, *stage_argv())
            if _git(path, "ls-files", "-u").stdout.strip():
                reason = "paths left unresolved: " + ", ".join(_conflicted(path))[:160]
            else:
                who = f" ({resolver} resolved {', '.join(remaining)[:120]})" if resolver else ""
                commit = _git(path, "commit", "-q", "-m", f"ultra({run.id}): merge {unit_id}{who}")
                if commit.returncode:
                    reason = f"git commit failed: {(commit.stderr or commit.stdout).strip()[:160]}"
        if reason is None and _git(path, "merge-base", "--is-ancestor", unit_branch, "HEAD").returncode:
            reason = f"{unit_branch} is not in the result"
    if reason is not None:
        _restore(path, branch, before)
        return f"merge conflict: {reason}"
    return None


def _open_branch(run: Run, plan: Plan, rows: dict[str, dict], repo: Path, base_sha: str, integration: dict,
                 pools: dict[str, Pool], quota: dict, host: str, allow_lower: bool, goal: str) -> dict | None:
    """Keep the units that pass their own check but still have a medium or high finding.

    They go onto ``ultra/<run-id>-open``, which starts from the result, so the
    work is one merge away once the findings are dealt with; the result itself
    never carries them. ``open-findings.json`` in the run directory says what
    is left on each, with the command that shows it. No model is asked to
    settle a conflict here: a unit that does not merge stays on its own branch,
    and the file says so. None when no unit is open.
    """
    with run.lock:
        waiting = {unit_id: dict(state) for unit_id, state in run.progress["units"].items()
                   if state["state"] == "open"}
    if not waiting:
        return None
    branch, path = f"ultra/{run.id}-open", run.dir / "open"
    start = base_sha if integration.get("error") else integration.get("result_sha") or base_sha
    result = {"branch": branch, "worktree": str(path), "starts_from": start, "merged": [], "unmerged": [],
              "findings_file": str(run.dir / "open-findings.json"), "goal_check_passed": None, "result_sha": None}
    with run.lock:
        run.progress["open"] = result
    run.step("integrating", f"creating {branch}")
    added = _git(repo, "worktree", "add", "-b", branch, str(path), start)
    if added.returncode:
        with run.lock:
            result["error"] = f"could not create {branch}: {added.stderr.strip()}"
    units = {unit.id: unit.to_dict() for unit in plan.units}
    for unit in plan.units:
        if unit.id not in waiting:
            continue
        problem = result.get("error") or _on_branch(path, branch, base_sha) or _merge_unit(
            run, units[unit.id], rows[unit.id]["branch"], path, branch, base_sha, pools, quota, host, allow_lower,
            goal, resolve=False)
        with run.lock:
            result["unmerged" if problem else "merged"].append(unit.id)
        if problem:
            run.note(f"{unit.id} is not on {branch} ({problem[:160]}); it is on {rows[unit.id]['branch']}")
    if result["merged"]:
        run.step("integrating", f"goal check on {branch}")
        check = run_checked(plan.goal_check, path, timeout=CHECK_TIMEOUT)
        with run.lock:
            result.update(goal_check_passed=check.rc == 0, result_sha=_head(path))
    atomic_write(run.dir / "open-findings.json", json.dumps({
        "run_id": run.id, "branch": branch, "starts_from": start,
        "units": [{"id": unit_id, "branch": state.get("branch"), "result_sha": state.get("result_sha"),
                   "on_open_branch": unit_id in result["merged"], "findings": state.get("outstanding") or []}
                  for unit_id, state in waiting.items()]}, indent=2) + "\n")
    run.save()
    return result


def _settle(run: Run, rows: dict[str, dict]) -> None:
    """Only a merged unit whose integration passed the goal check can earn credit.

    The swarm fixed each attempt's share before review. Settlement reads it
    under lock from the decision, including the original model identity.
    A unit merged with findings still open is graded, never recorded as merged
    or accepted. It keeps its real pass count and gets half the score a clean
    merge after that many passes would: above abandoned work, below a win.
    """
    goal_passed = run.progress.get("integration", {}).get("goal_check_passed", False)
    for unit_id, row in rows.items():
        state = run.progress["units"][unit_id]
        neutral = ungraded_outcome(row)
        if neutral:
            with run.lock:
                state.update(settled=False, settle_note=f"{neutral}; not graded")
            continue
        accepted = state["state"] == "merged" and goal_passed
        passes = state.get("fix_passes", 0)
        if accepted and state.get("outstanding"):
            argv = ["settle", "--decision", row["decision_id"], "--fix-passes", str(passes),
                    "--score", str(round(score_from_fix_passes(passes) * PARTIAL_SHARE, 10))]
        else:
            argv = ["settle", "--decision", row["decision_id"], "--fix-passes", str(passes),
                    "--merged" if accepted else "--abandoned"]
        argv += ["--within-swarm", run.id]
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                rc = cli.main(argv)
            except Exception as exc:  # settlement must never undo a finished build
                with run.lock:
                    rc, state["settle_error"] = 1, str(exc)
        with run.lock:
            state["settled"] = rc == 0
    run.save()


# -- summary -------------------------------------------------------------------

def _summary(run: Run, goal: str, plan: Plan | None, arms: dict[str, str], integration: dict,
             usage_before: dict, usage_after: dict, exit_code: int) -> dict:
    units = []
    for unit_id, state in run.progress["units"].items():
        review = state.get("review") or {}
        reviews = [*state.get("prior_reviews", []), review]
        # A repeated finding can move to advisory once its repro passes.
        confirmed = {(f["title"], f["repro"]) for item in reviews for f in item.get("confirmed", [])}
        advisory = {(f["title"], f["repro"]) for item in reviews for f in item.get("advisory", [])}
        units.append({
            "id": unit_id, "decision_id": state.get("decision_id"),
            "arm": state.get("arm"), "tier": state.get("tier"), "state": state["state"],
            "reviewer": review.get("reviewer"), "independence": review.get("independence"),
            "confirmed_findings": len(confirmed),
            "advisory_findings": len(advisory - confirmed),
            "fix_passes": state.get("fix_passes", 0), "reason": state.get("reason"),
            "branch": state.get("branch"), "result_sha": state.get("result_sha"),
            "settled": state.get("settled"),
            "open_findings": list(state.get("outstanding") or []),
            "tests_left_out": state.get("tests_left_out"),
            "out_of_scope": list(state.get("out_of_scope") or []),
            "rebuilt_after_cap": state.get("rebuilt_after_cap"),
        })
    quota = {}
    for provider in sorted(set(usage_before) | set(usage_after)):
        before, after = usage_before.get(provider, {}), usage_after.get(provider, {})
        quota[provider] = {label: {"before": before.get(label), "after": after.get(label)}
                           for label in sorted(set(before) | set(after))}
    return {
        "run_id": run.id, "goal": goal, "repo": run.progress["repo"], "base": run.progress["base"],
        "base_ref": run.progress.get("base_ref"),
        "base_sha": run.progress["base_sha"], "state": run.progress["state"], "exit_code": exit_code,
        "planner": run.progress.get("planner"), "context": run.progress.get("context"),
        "plan": plan.to_dict() if plan else None, "plan_problems": run.progress.get("plan_problems", []),
        "units": units, "held": run.progress.get("held", []), "integration": integration,
        "open": run.progress.get("open"), "quota": quota,
        "merge_command": (f"git merge --no-ff {integration['branch']}" if integration.get("branch")
                          and (integration.get("merged") or integration.get("fix")) else None),
        "run_dir": str(run.dir), "notes": run.progress.get("notes", []),
        "quota_events": run.progress.get("quota_events", []),
        "quota_standing": run.progress.get("quota_standing", []),
    }


def quota_section(summary: dict) -> list[str]:
    """The "Quota events" block every ultra summary carries when a usage cap shaped the run."""
    events = quota_lines(summary)
    return ["", "Quota events:"] + [f"- {line}" for line in events] if events else []


def goal_check_verdict(integration: dict, planned: int) -> str:
    """What the goal check proved, counting units: a pass on a partial merge is not a pass on the goal."""
    merged, unmerged = integration.get("merged") or [], integration.get("unmerged") or []
    if integration.get("goal_check_rc") is None:
        return "not run"
    verdict = ("passed" if integration.get("goal_check_passed")
               else f"FAILED (exit {integration.get('goal_check_rc')})")
    unchanged = integration.get("no_change") or []
    if unchanged:
        verdict += f" with {len(merged)} merged and {len(unchanged)} no-change ({', '.join(unchanged)})"
    else:
        verdict += f" on {len(merged)} of {planned} units"
    if unmerged:
        verdict += f" ({len(unmerged)} not merged: {', '.join(unmerged)})"
    return verdict


def _restore_command(left_out: dict) -> str:
    """The command that brings back tests left out of a result, safe to paste whatever the files are called."""
    paths = left_out["paths"]
    literal = "--literal-pathspecs " if any(path.startswith(":") or set(path) & set("*?[\\") for path in paths) else ""
    return f"git {literal}checkout {(left_out['from'] or '')[:12]} -- {' '.join(shlex.quote(path) for path in paths)}"


def _summary_md(summary: dict) -> str:
    integration = summary["integration"] or {}
    planned = len((summary.get("plan") or {}).get("units") or summary["units"])
    lines = [f"# ultra {summary['run_id']}", "", f"Goal: {summary['goal']}", "",
             f"Repo: {summary['repo']} at {summary['base']} ({(summary['base_sha'] or '')[:12]})"]
    if summary.get("planner"):
        lines.append(f"Planner: {summary['planner']}")
    context = summary.get("context") or {}
    if context.get("requested") and context["requested"] != "brief":
        lines.append(f"Context: {context['requested']} -> {context['level']}: {context['note']}")
    if integration.get("branch"):
        passed = integration.get("goal_check_passed")
        unmerged = integration.get("unmerged") or []
        lines += ["", f"Integration branch: {integration['branch']}", f"Worktree: {integration['worktree']}",
                  f"Goal check `{integration['goal_check']}`: " + goal_check_verdict(integration, planned)
                  + (f"; integration fix pass by {integration['fix']['arm']}" if integration.get("fix") else "")]
        if integration.get("error"):
            lines.append(f"Integration error: {integration['error']}")
        if unmerged:
            lines.append(f"Result: INCOMPLETE: {len(unmerged)} of {planned} units not merged; "
                         "the goal check only covers the rest")
        elif passed:
            counts = f"all {planned} units merged"
            if integration.get("no_change"):
                counts = f"{len(integration['merged'])} merged, {len(integration['no_change'])} no-change"
            left = sum(len(unit.get("open_findings") or []) for unit in summary["units"])
            lines.append(f"Result: complete: {counts} and the goal check passed" if not left else
                         f"Result: merged with findings open: {counts} and the goal check passed, "
                         f"with {left} low finding{'s' if left != 1 else ''} left open")
        else:
            lines.append("Result: the goal check failed on the integration branch")
    held = summary.get("open")
    if held:
        on_it = ", ".join(held["merged"]) or "none"
        check = {True: "passed", False: "FAILED", None: "not run"}[held.get("goal_check_passed")]
        lines += ["", f"Open branch: {held['branch']} (units: {on_it})",
                  "These units pass their own checks but still have a medium or high finding, so they are "
                  f"not in the result. The branch starts from the result; goal check there: {check}.",
                  f"What is left on each: {held['findings_file']}"]
        if held.get("unmerged"):
            lines.append(f"Not on it, because they did not merge there: {', '.join(held['unmerged'])}. "
                         "Each is on its own branch, named in that file.")
        if held.get("error"):
            lines.append(f"Open branch error: {held['error']}")
    if summary["plan_problems"]:
        lines += ["", "Plan problems: " + "; ".join(summary["plan_problems"])]
    lines += quota_section(summary)
    if summary["units"]:
        lines += ["", "| unit | arm | review | confirmed | fix passes | out of scope | state |",
                  "|---|---|---|---|---|---|---|"]
        for unit in summary["units"]:
            review = (f"{unit['reviewer']} ({unit['independence']})" if unit.get("reviewer") else "-")
            state = unit["state"] + (f": {unit['reason']}" if unit.get("reason") else "")
            strayed = unit.get("out_of_scope") or []
            scope = ", ".join(strayed[:4]) + (f" (+{len(strayed) - 4} more)" if len(strayed) > 4 else "") or "-"
            lines.append(f"| {unit['id']} | {unit['arm'] or '-'} | {review} | {unit['confirmed_findings']} "
                         f"| {unit['fix_passes']} | {scope} | {state} |")
    for row in summary["held"]:
        lines.append(f"| {row['id']} | held | - | - | - | - | {row['reason']} |")
    open_findings = [(unit, finding) for unit in summary["units"] for finding in unit.get("open_findings") or []]
    if open_findings:
        lines += ["", "Open findings (each command fails while the bug is there):"]
        lines += [f"- {unit['id']} ({unit['state']}) [{finding['severity']}] {finding['title']}: `{finding['repro']}`"
                  for unit, finding in open_findings]
        left_out = [unit for unit in summary["units"] if unit.get("tests_left_out")]
        if left_out:
            lines += ["", "The tests the reviewers added to these units are not in the result: some fail while the "
                      "findings are open. To get them back:"]
            lines += [f"- {unit['id']}: `{_restore_command(unit['tests_left_out'])}`" for unit in left_out]
    if summary["quota"]:
        lines += ["", "Quota (percent used, before -> after):"]
        for provider, labels in summary["quota"].items():
            moved = ", ".join(f"{label} {v['before']} -> {v['after']}" for label, v in labels.items())
            lines.append(f"- {provider}: {moved}")
    if summary.get("merge_command"):
        lines += ["", "To take the result onto your branch (ultra never does this itself):", "",
                  "```bash", summary["merge_command"], "```"]
    if summary["notes"]:
        lines += ["", "Notes:"] + [f"- {note}" for note in summary["notes"][:8]]
    lines += ["", f"Run directory: {summary['run_dir']}", f"Exit: {summary['exit_code']}"]
    return "\n".join(lines) + "\n"


def _report(run: Run, goal: str, plan: Plan | None, arms: dict[str, str], integration: dict,
            usage_before: dict, exit_code: int, json_out: bool) -> int:
    state = "done" if exit_code == 0 else "failed"
    run.finish(state, exit_code)
    usage_after = cli.fetch_usage()
    summary = _summary(run, goal, plan, arms, integration, usage_before, usage_after, exit_code)
    atomic_write(run.dir / "summary.json", json.dumps(summary, indent=2) + "\n")
    text = _summary_md(summary)
    atomic_write(run.dir / "summary.md", text)
    print(json.dumps(summary, indent=2) if json_out else text, flush=True)
    return exit_code


# -- the run -------------------------------------------------------------------

def run_ultra(goal: str, *, repo: str | Path = ".", base: str = "HEAD", context: str = "brief",
              session: str | None = None, max_units: int = 10, max_parallel: int = 6,
              plan_only: bool = False, allow_lower: bool = False, json_out: bool = False,
              host: str = "claude", pin: tuple[str, ...] | list[str] = (),
              private: bool = False, sensitive: bool = False, needs_context: bool = False) -> int:
    """Exit 0 when the goal passes, every unit merged or needed no change and no
    confirmed finding is left open; 1 when anything failed or is still open;
    2 when it could not plan or nothing was usable."""
    goal = goal.strip()
    if not goal:
        print("route ultra: empty goal", file=sys.stderr)
        return 2
    if context not in ("brief", "digest"):
        print(f"route ultra: --context must be brief or digest, not {context}", file=sys.stderr)
        return 2
    repo_path = Path(repo).expanduser().resolve()
    base_sha = _resolve_base(repo_path, base)
    if base_sha is None:
        print(f"route ultra: {repo_path} is not a git work tree with commit {base!r}", file=sys.stderr)
        return 2
    flags = {"private": private, "sensitive": detect_sensitive(goal, flag=sensitive), "needs_context": needs_context}
    safety = {key: True for key, active in flags.items() if active}
    if pin:
        known = pools_for_host(cli.load_pools(), host)
        unknown = sorted(set(pin) - set(known))
        if unknown:
            print(f"route ultra: --pool names no such pool: {', '.join(unknown)} (pools: {', '.join(sorted(known))})",
                  file=sys.stderr)
            return 2
        try:
            for arm in pin:
                check_pin(arm, known, host=host, **safety)
        except cli.PlanningError as exc:
            print(f"route ultra: {exc}", file=sys.stderr)
            return exc.exit_code
    set_pin(pin)
    run = Run(new_run_id(goal), goal, repo_path, base, host, session)
    with run.lock:
        run.progress["pin"] = sorted(set(pin))
    try:
        run.dir.mkdir(parents=True, mode=0o700)
        (run.dir / "logs").mkdir(mode=0o700)
    except FileExistsError:
        print(f"route ultra: run {run.id} already exists at {run.dir}", file=sys.stderr)
        return 2
    with run.lock:
        run.progress["base_sha"] = base_sha
        run.progress["base_ref"] = resolve_base_ref(repo_path, base)
        run.save()
    print(f"ultra: run {run.id} at {run.dir}", flush=True)
    try:
        return _execute(run, goal, repo_path, base, base_sha, context, session, max_units, max_parallel,
                        plan_only, allow_lower, json_out, host, safety)
    except cli.PlanningError as exc:
        with run.lock:
            run.progress["notes"].append(str(exc))
        run.finish("failed", exc.exit_code)
        print(f"route ultra: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        run.finish("interrupted", 130)
        print("ultra: interrupted", file=sys.stderr)
        return 130


def _give_up(run: Run, reason: str, json_out: bool, usage_before: dict, plan: Plan | None = None) -> int:
    """Exit 2: nothing was built, and the summary says why."""
    run.note(reason)
    return _report(run, run.progress["goal"], plan, {}, {}, usage_before, 2, json_out)


def _safe_pools(pools: dict[str, Pool], host: str) -> dict[str, Pool]:
    return {arm: pool for arm, pool in pools.items() if not is_remote(arm, pools, host)}


def _execute(run: Run, goal: str, repo: Path, base: str, base_sha: str, context: str, session: str | None,
             max_units: int, max_parallel: int, plan_only: bool, allow_lower: bool, json_out: bool,
             host: str, safety: dict[str, bool] | None = None) -> int:
    pools = pools_for_host(cli.load_pools(), host)
    # Reviewers and cap retries can ignore a worker pin. Restrict all roles for a protected run.
    if safety:
        pools = _safe_pools(pools, host)
    quota = cli.fetch_quota()
    usage_before = cli.fetch_usage()
    with run.lock:
        run.progress["headroom"] = dict(quota)
    note_standing_caps(run, pools, quota)
    context_note = _context(run, context, session)

    planner = pick("planner", pools, quota, host=host, allow_lower=allow_lower)
    if planner is None:
        return _give_up(run, "no usable model has quota to plan (try --allow-lower-models)", json_out, usage_before)
    with run.lock:
        run.progress["planner"] = planner
    plan, problems = _plan(run, planner, pools, quota, host, allow_lower, goal, repo, base, base_sha, max_units,
                           context_note)
    with run.lock:
        planner = run.progress["planner"]  # a usage cap may have moved planning to another arm
    if plan is None:
        reason = "could not plan: " + "; ".join(problems)
        if run.stranded:
            # Every arm that could plan is at a usage cap: say so where a failed command is read.
            print(f"route ultra: {reason}", file=sys.stderr, flush=True)
        return _give_up(run, reason, json_out, usage_before)

    # A planner can introduce a sensitive path absent from the goal. Check its pins
    # even for --plan-only, then carry the protection into the swarm and later roles.
    plan.safety.update(safety or {})
    if detect_sensitive("\n".join([plan.shared, *(unit.task for unit in plan.units)])):
        plan.safety["sensitive"] = True
    run.step("assigning", "choosing an arm per unit")
    arms: dict[str, str] = {}
    for unit in plan.units:
        arm = pick("worker", pools, quota, tier=unit.tier or "moderate", host=host, allow_lower=allow_lower,
                   shape=unit.shape, horizon="long" if is_long_horizon(unit.task) else "short")
        if arm is None:
            with run.lock:
                run.progress["held"].append({"id": unit.id, "reason": "no usable model has quota"})
            run.unit(unit.id, state="held", tier=unit.tier, reason="no usable model has quota")
        else:
            if plan.safety:
                check_pin(arm, pools, host=host, **plan.safety)
            arms[unit.id] = arm
            run.unit(unit.id, arm=arm, tier=unit.tier, state="planned")
    atomic_write(run.dir / "plan.json", json.dumps(
        {"plan": plan.to_dict(), "arms": arms, "held": run.progress["held"], "planner": planner}, indent=2) + "\n")
    if plan_only:
        _print_plan(plan, arms, run.progress["held"], planner, json_out)
        run.finish("planned", 0)
        return 0
    if not arms:
        return _give_up(run, "no usable model has quota for any unit", json_out, usage_before, plan)

    manifest = to_manifest(plan, repo=repo, base=base_sha, swarm_id=run.id, arms=arms)
    manifest["base_ref"] = run.progress.get("base_ref")
    if plan.safety:
        pools = _safe_pools(pools, host)
    if context_note:
        manifest["shared"] = f"{context_note}\n\n{manifest['shared']}".strip()
    atomic_write(run.dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    run.step("running", f"swarm {run.id}: {len(arms)} unit(s), up to {max_parallel} in parallel")
    try:
        swarm = run_swarm_manifest(manifest, host=host, max_parallel=max_parallel, check_timeout=CHECK_TIMEOUT,
                                   defer_acceptance=True)
    except RuntimeError as exc:
        return _give_up(run, f"swarm did not run: {exc}", json_out, usage_before, plan)
    with run.lock:
        run.progress["swarm_dir"] = str(swarm_dir(run.id))
    rows = {row["id"]: row for row in swarm["units"]}
    for row in swarm.get("held", []):
        with run.lock:
            run.progress["held"].append(row)
        run.unit(row["id"], state="held", reason=row["reason"])
    for unit_id, row in rows.items():
        state = row.get("state", "accepted" if row["accepted"] else "failed")
        reason = None if state != "failed" else (
            caps.describe({**row["capped"], "arm": row["arm"]}) if row.get("capped")
            else row.get("commit_error") or (f"worker exited {row['agent_rc']}" if row["agent_rc"] else "check failed"))
        run.unit(unit_id, state=state, decision_id=row["decision_id"],
                 branch=row["branch"], worktree=row["worktree"], log=row["log"], agent_rc=row["agent_rc"],
                 reason=reason)

    units = {unit.id: unit.to_dict() for unit in plan.units}
    for unit_id, row in rows.items():
        _record_scope(run, units[unit_id], row, base_sha)

    def review_and_fix(unit_id: str, row: dict) -> bool:
        # Each job owns one unit/worktree. Pools stay read-only; quota only ever gains a
        # ``critical`` key when an arm reports a usage cap. Settlement's router counters are
        # only updated after all jobs finish.
        if row.get("capped") and not _rebuild_unit(run, units[unit_id], row, manifest, pools, quota, host,
                                                   allow_lower, base_sha):
            return False
        if row.get("state") == "no-change" or row["agent_rc"] != 0 or row.get("commit_error"):
            return False
        if not row["accepted"]:
            return _fix_unit(run, units[unit_id], row, [], pools, quota, host, allow_lower, base_sha)
        confirmed = _review_unit(run, units[unit_id], row, pools, quota, host, allow_lower, repo, base_sha)
        if confirmed is None:
            return False  # review failed: nothing is known to fix, and nothing was cleared
        return not confirmed or _fix_unit(run, units[unit_id], row, confirmed, pools, quota, host, allow_lower,
                                         base_sha)

    run.step("reviewing", "")
    with ThreadPoolExecutor(max_workers=max_parallel) as executor:
        futures = [(unit_id, executor.submit(review_and_fix, unit_id, row)) for unit_id, row in rows.items()]
        sound = {unit_id for unit_id, future in futures if future.result()}

    integration = _integrate(run, plan, rows, sound, repo, base_sha, pools, quota, host, allow_lower, goal)
    _open_branch(run, plan, rows, repo, base_sha, integration, pools, quota, host, allow_lower, goal)
    run.step("settling", "")
    _settle(run, rows)
    finished = set(integration["merged"]) | set(integration.get("no_change", []))
    # A merged unit with a finding left is in the result, and the run still has something open.
    with run.lock:
        clean = not any(state.get("outstanding") for state in run.progress["units"].values())
    exit_code = 0 if (integration["goal_check_passed"] and clean
                      and finished == {unit.id for unit in plan.units}) else 1
    return _report(run, goal, plan, arms, integration, usage_before, exit_code, json_out)


# -- status and cancel ---------------------------------------------------------

def _load_progress(run_id: str | None) -> tuple[dict | None, str]:
    """The run's progress.json (latest run when no ID), or a reason there is none."""
    if run_id is not None:
        if not RUN_ID.fullmatch(run_id):
            return None, "invalid run ID"
        paths = [ultra_dir(run_id) / "progress.json"]
    else:
        paths = sorted((state_dir() / "ultra").glob("*/progress.json"),
                       key=lambda path: path.stat().st_mtime, reverse=True)
    for path in paths:
        try:
            progress = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(progress, dict) and progress.get("schema") == SCHEMA:
            return progress, ""
    return None, (f"no ultra run {run_id}" if run_id else "no ultra runs yet")


def _zombie(pid: int) -> bool:
    """A process that has exited but not been reaped still answers signals; ps tells it apart."""
    try:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                               timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return state.strip().startswith("Z")


def _alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return not _zombie(pid)


def _stop_processes(pids: list) -> tuple[list[int], list[int]]:
    """SIGTERM every live process (with its group when it leads one), wait, then SIGKILL the rest.

    Returns (stopped, survivors). A delegate's shells and test runners share its
    group, so signalling the group is what makes a cancel reach them.
    """
    targets = []
    for pid in pids:
        if pid in targets or pid == os.getpid() or not _alive(pid):
            continue
        if signal_tree(pid, signal.SIGTERM):
            targets.append(pid)
    deadline = time.monotonic() + CANCEL_GRACE
    while any(_alive(pid) for pid in targets) and time.monotonic() < deadline:
        time.sleep(0.1)
    for pid in targets:
        # The sweep reaches group members that outlived a leader which already answered SIGTERM.
        signal_tree(pid, signal.SIGKILL)
    deadline = time.monotonic() + 1.0
    while any(_alive(pid) for pid in targets) and time.monotonic() < deadline:
        time.sleep(0.05)
    return targets, [pid for pid in targets if _alive(pid)]


def ultra_status(run_id: str | None = None) -> int:
    progress, reason = _load_progress(run_id)
    if progress is None:
        print(f"route ultra status: {reason}", file=sys.stderr)
        return 1
    state = progress["state"]
    if state not in FINISHED and not _alive(progress.get("pid")):
        state = f"{state} (stopped?)"
    print(f"run {progress['run_id']}: {state}" + (f" — {progress['step']}" if progress.get("step") else ""))
    print(f"goal: {progress['goal']}")
    print(f"started {progress['started_at']}, updated {progress['updated_at']}")
    if progress["units"]:
        print("unit\tarm\tstate\tfix passes\treason")
        for row in progress["units"].values():
            print(f"{row['id']}\t{row.get('arm') or '-'}\t{row['state']}\t{row.get('fix_passes', 0)}"
                  f"\t{row.get('reason') or ''}")
    for line in quota_lines(progress):
        print(f"quota: {line}")
    integration = progress.get("integration") or {}
    if integration.get("branch"):
        planned = len([row for row in progress["units"].values() if row["state"] != "held"])
        verdict = goal_check_verdict(integration, planned)
        print(f"integration: {integration['branch']}: goal check "
              + ("pending" if verdict == "not run" else verdict))
    held = progress.get("open") or {}
    if held.get("branch"):
        print(f"open: {held['branch']}: {', '.join(held.get('merged') or []) or 'no units'} "
              f"(findings left: {held.get('findings_file')})")
    return 0


def ultra_cancel(run_id: str) -> int:
    """Stop a run: its orchestrator first, then every model process it recorded, with their groups.

    The progress file is re-read before it is marked cancelled: a run that
    finished while its processes were being checked keeps its own verdict.
    """
    progress, reason = _load_progress(run_id)
    if progress is None:
        print(f"route ultra cancel: {reason}", file=sys.stderr)
        return 1
    if progress["state"] in FINISHED:
        print(f"run {run_id} already finished: {progress['state']}")
        return 0
    pids = [progress.get("pid")] + list(progress.get("pids", []))
    try:
        status = json.loads((swarm_dir(run_id) / "status.json").read_text(encoding="utf-8"))
        pids += [row.get("pid") for row in status.get("units", [])]
    except (OSError, ValueError, AttributeError):
        pass
    stopped, survivors = _stop_processes(pids)
    latest, _ = _load_progress(run_id)
    if latest is not None and latest["state"] in FINISHED:
        print(f"run {run_id} finished meanwhile: {latest['state']}; stopped {len(stopped)} process(es)")
        return 0
    progress = latest or progress
    progress.update(state="cancelled", exit_code=130, finished_at=utc_now(), updated_at=utc_now(), pids=[])
    atomic_write(ultra_dir(run_id) / "progress.json", json.dumps(progress, indent=2) + "\n")
    print(f"run {run_id} cancelled; stopped {len(stopped)} process(es)"
          + (f"; {len(survivors)} did not confirm exit: {survivors}" if survivors else ""))
    return 0
