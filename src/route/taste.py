"""Learn whether delegated repository work was kept, using git metadata only."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from .outcomes import settle
from .router import Router
from .stats import Stats
from .storage import JsonStorage, state_dir, state_lock

ABANDON_AFTER = 14 * 86400
EDIT_WINDOW = 2 * 86400
WEIGHTS = {"kept": 0.5, "kept-edited": 0.25, "abandoned": 0.5}
TASTE_EVENTS = frozenset(WEIGHTS)
MACHINE_EVENTS = frozenset({
    "accepted", "verified", "tests-passed", "review-clean", "merged", "graded", "failed", "abandoned",
    *TASTE_EVENTS,
})
MACHINE_STATUSES = frozenset({
    "accepted", "verified", "graded", "failed", "capped", "infrastructure", "no-change",
})
DELEGATED_MARKERS = frozenset({"claude", "codex", "kimi", "deepseek", "route", "swarm", "ultra", "agent"})
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
REFLOG_TIME = re.compile(r"@\{(\d+)\}$")
SUBMODULE_MODE = "160000"
# What git's reflog says when a move made a commit on the base or fetched it, not when it landed work that existed.
UPSTREAM_MOVE = re.compile(r"(?:commit|cherry-pick|revert|am|pull|fetch|clone|rebase|merge)\b")
# A fast-forward that names a branch could have landed anybody's work. One by revision doesn't say whose it was.
FAST_FORWARD = re.compile(r"merge (?:(?P<revision>[0-9a-f]{7,64}|-|@\{-\d+\})|.+): Fast-forward$")
HEX_REVISION = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class GitInspectionError(RuntimeError):
    """A verdict is incomplete because git could not inspect the required history."""


def _since_days(text: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]*)d", text)
    if not match:
        raise ValueError("--since must be a positive number of days, such as 30d")
    return int(match.group(1))


def _json(path: Path) -> dict:
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        return row if isinstance(row, dict) else {}
    except (OSError, ValueError):
        return {}


def _timestamp(row: dict, path: Path) -> float:
    for key in ("started_at", "finished_at", "updated_at"):
        value = row.get(key)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.timestamp()
            except ValueError:
                pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _recorded_base(*rows: dict) -> str | None:
    for row in rows:
        value = row.get("base_ref")
        if value and not HEX_REVISION.fullmatch(value):
            return value
    for row in rows:
        value = row.get("base")
        if value and value != "HEAD" and not HEX_REVISION.fullmatch(value):
            return value
    return None


def _ultra_runs(root: Path) -> list[dict]:
    runs = []
    for path in sorted((root / "ultra").glob("*/summary.json")):
        summary = _json(path)
        if not summary:
            continue
        progress = _json(path.parent / "progress.json")
        swarm = _json(root / "swarms" / path.parent.name / "summary.json")
        details = {}
        for source in (swarm.get("units"), progress.get("units", {}).values()):
            for unit in source or []:
                if isinstance(unit, dict) and unit.get("id"):
                    details[unit["id"]] = unit
        units = []
        for unit in summary.get("units") or []:
            if not isinstance(unit, dict):
                continue
            merged = dict(details.get(unit.get("id"), {}))
            merged.update({key: value for key, value in unit.items() if value is not None})
            units.append(merged)
        runs.append({
            "kind": "ultra", "id": path.parent.name, "repo": summary.get("repo"),
            "base_ref": _recorded_base(summary, progress), "base_sha": summary.get("base_sha"),
            "started": _timestamp(progress, path), "units": units,
            "integration": summary.get("integration") or {},
        })
    return runs


def _swarm_runs(root: Path, exclude: set[str]) -> list[dict]:
    runs = []
    for path in sorted((root / "swarms").glob("*/manifest.json")):
        swarm_id = path.parent.name
        if swarm_id in exclude:
            continue
        manifest = _json(path)
        summary = _json(path.parent / "summary.json")
        status = _json(path.parent / "status.json")
        progress = _json(root / "ultra" / swarm_id / "progress.json")
        if not manifest or not summary:
            continue
        runs.append({
            "kind": "swarm", "id": swarm_id, "repo": manifest.get("repo") or progress.get("repo"),
            "base_ref": _recorded_base(manifest, progress),
            "base_sha": manifest.get("base") or progress.get("base_sha"),
            "started": _timestamp(status or progress, path), "units": summary.get("units") or [],
            "integration": progress.get("integration") or {},
        })
    return runs


def _git(repo: Path, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args], input=input_text, capture_output=True,
            text=True, errors="replace", timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitInspectionError(type(exc).__name__) from None


def _lines(result: subprocess.CompletedProcess) -> list[str]:
    if result.returncode != 0:
        raise GitInspectionError("revision traversal failed")
    return result.stdout.splitlines()


def _commit(repo: Path, revision: str | None) -> str | None:
    if not revision or revision.startswith("-"):
        return None
    result = _git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}")
    return result.stdout.strip() if result.returncode == 0 else None


def _branch_tip(repo: Path, branch: str | None) -> str | None:
    if not branch or branch.startswith("-"):
        return None
    return _commit(repo, f"refs/heads/{branch}")


def _result_tip(repo: Path, row: dict, live: str | None) -> str | None:
    # Only legacy runs without a recorded SHA can identify work by branch name alone.
    return _commit(repo, row["result_sha"]) if row.get("result_sha") else live


class Move(NamedTuple):
    """One entry of a branch's reflog."""

    commit: str
    at: float
    how: str  # git's own note, such as "commit: subject" or "merge topic: Fast-forward"


def _branch_moves(repo: Path, branch: str | None) -> list[Move]:
    """Where a branch has pointed, newest first. Empty without a reflog."""
    if not branch or branch.startswith("-"):
        return []
    ref = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
    reflog = _git(repo, "reflog", "show", "--date=unix", "--format=%H%x00%gd%x00%gs", ref)
    moves = []
    for line in reflog.stdout.split("\n") if reflog.returncode == 0 else []:
        commit, _, entry = line.partition("\0")
        selector, _, how = entry.partition("\0")
        moved = REFLOG_TIME.search(selector)
        if moved:
            moves.append(Move(commit, float(moved.group(1)), how))
    return moves


def _is_ancestor(repo: Path, tip: str, ref: str) -> bool:
    result = _git(repo, "merge-base", "--is-ancestor", tip, ref)
    if result.returncode not in (0, 1):
        raise GitInspectionError("ancestry unavailable")
    return result.returncode == 0


def _commit_time(repo: Path, revision: str) -> float:
    result = _git(repo, "show", "-s", "--format=%ct", revision)
    if result.returncode != 0:
        raise GitInspectionError("commit timestamp unavailable")
    try:
        return float(result.stdout.strip())
    except ValueError:
        raise GitInspectionError("invalid commit timestamp") from None


def _patch_id(repo: Path, *args: str) -> str | None:
    diff = _git(repo, *args)
    if diff.returncode != 0:
        raise GitInspectionError("patch unavailable")
    if not diff.stdout.strip():
        return None
    result = _git(repo, "patch-id", "--stable", input_text=diff.stdout)
    if result.returncode != 0:
        raise GitInspectionError("patch-id failed")
    return result.stdout.split()[0] if result.stdout.strip() else None


# For each path, the lines being followed: where each one is now, and the path and line where the work added it.
Tracked = dict[str, dict[int, tuple[str, int]]]


class Change(NamedTuple):
    """Where one path went between two commits; path is None when none of its lines survive."""

    path: str | None
    old_blob: str = ""
    new_blob: str = ""


class Work(NamedTuple):
    """One version of a unit, or of the branch that combined a run's units."""

    tip: str
    branch: str | None = None
    recorded: bool = False  # the run recorded this commit as its result


class Step(NamedTuple):
    """One commit on a work branch's own line, from the run's start to its tip."""

    commit: str
    parent: str
    caught_up: str | None = None  # the base commit it brought in, when it is not the work's own
    unclear: bool = False  # git can't say whether it is


class Landing(NamedTuple):
    """How work reached the base branch."""

    commit: str  # the first commit on the base's first-parent line that holds the work
    at: float | None  # when the base branch moved to it; None when the reflog does not say
    state: str | None = None  # what the base branch pointed at just after that move
    before: str | None = None  # and just before it
    source: str | None = None  # the commit that was matched to the base; the work may have changed on the way to it
    start: str | None = None  # the first commit on that line to bring part of it, when it came as several
    # Set when only the live branch landed and its history does not hold the recorded commit:
    # "rewritten" if the branch once held it (an amend or rebase), otherwise "unrelated".
    unmatched: str | None = None


class BaseHistory:
    """Cache one repository's upstream history and patch index across all its units.

    ``tip`` is a commit, not a branch name: other sessions may move the branch during a scan.
    """

    def __init__(self, repo: Path, base_sha: str, tip: str, base_ref: str | None = None):
        self.repo = repo
        self.base_sha = base_sha
        self.tip = tip
        self.base_ref = base_ref
        self._commits = None
        self._order = None
        self._moves = None
        self._patch_index = None
        self._times = {}
        self._authors = {}
        self._changes = {}
        self._levels = {}
        self._arrivals = {}
        self._added = {}
        self._traced = {}
        self._lines = {}
        self._holders = {}
        self._branches = {}
        self._base_lines = None

    @property
    def commits(self) -> list[str]:
        if self._commits is None:
            log = _git(self.repo, "log", "--first-parent", "--reverse", "-z",
                       "--format=%H%x00%ct%x00%an%x00%ae%x00%cn%x00%ce%x00%s",
                       f"{self.base_sha}..{self.tip}")
            if log.returncode != 0:
                raise GitInspectionError("revision traversal failed")
            # NUL-separated throughout: a subject can hold characters that Python treats as line breaks.
            fields = log.stdout.split("\0")[:-1]
            if len(fields) % 7:
                raise GitInspectionError("invalid commit metadata")
            commits = []
            for start in range(0, len(fields), 7):
                commit, timestamp, *author = fields[start:start + 7]
                try:
                    self._times[commit] = float(timestamp)
                except ValueError:
                    raise GitInspectionError("invalid commit metadata") from None
                self._authors[commit] = author
                commits.append(commit)
            self._commits = commits
        return self._commits

    @property
    def order(self) -> dict[str, int]:
        if self._order is None:
            self._order = {commit: index for index, commit in enumerate(self.commits)}
        return self._order

    @property
    def moves(self) -> list[Move]:
        """Where the base branch has pointed and when it moved there, newest first from the pinned tip."""
        if self._moves is None:
            moves = _branch_moves(self.repo, self.base_ref)
            pinned = next((index for index, move in enumerate(moves) if move.commit == self.tip), len(moves))
            self._moves = moves[pinned:]
        return self._moves

    def branch_moves(self, branch: str | None) -> list[Move]:
        if branch not in self._branches:
            self._branches[branch] = _branch_moves(self.repo, branch)
        return self._branches[branch]

    def _level(self, commit: str) -> int:
        """The index of the newest first-parent commit that the given commit contains, or -1."""
        if commit in self.order:
            return self.order[commit]
        if commit not in self._levels:
            missing = _lines(_git(self.repo, "rev-list", "--first-parent", "--count",
                                  self.tip, f"^{self.base_sha}", f"^{commit}"))
            self._levels[commit] = len(self.commits) - 1 - int(missing[0])
        return self._levels[commit]

    def _landing(self, landed: str, work: str) -> Landing:
        """Date the latest move that brought the work, held by first-parent commit ``landed``, to the base."""
        index, state = self.order[landed], None
        for commit, moved, _ in self.moves:
            # Work can also sit in a state that a reset, an amend or a merge took off the first-parent line.
            if self._level(commit) < index and (
                    work == landed or commit in self.order or not _is_ancestor(self.repo, work, commit)):
                if state:
                    return Landing(landed, *state, before=commit, source=landed, start=landed)
                break
            state = (moved, commit)
        # The reflog begins with the work already there (a clone, say), so nothing says when it arrived.
        return Landing(landed, None, source=landed, start=landed)

    def arrived(self, commit: str) -> float | None:
        """When the base branch moved to a first-parent commit, whatever time the commit itself carries."""
        if commit not in self._arrivals:
            self._arrivals[commit] = self._landing(commit, commit).at
        return self._arrivals[commit]

    def time(self, commit: str) -> float:
        if commit not in self._times:
            self._times[commit] = _commit_time(self.repo, commit)
        return self._times[commit]

    def delegated(self, commit: str, arm: str) -> bool:
        return _delegated_commit(self._authors[commit], arm)

    def changes(self, parent: str, commit: str, error: str) -> dict[str, Change]:
        key = (parent, commit)
        if key not in self._changes:
            self._changes[key] = _diff_changes(self.repo, parent, commit, error)
        return self._changes[key]

    def _direct_landing(self, tip: str) -> str | None:
        if tip not in self._holders:
            self._holders[tip] = self._first_holding(tip)
        return self._holders[tip]

    def _first_holding(self, tip: str) -> str | None:
        if not _is_ancestor(self.repo, tip, self.tip):
            return None
        if tip in self.order:
            return tip
        # The landing commit is the first commit on the base's first-parent line that contains the tip.
        # (`rev-list --first-parent --ancestry-path` can't see a tip that arrived through a merge's second
        # parent, i.e. every ordinary --no-ff merge.) Containment only grows along that line: bisect it.
        commits, low, high, found = self.commits, 0, len(self.commits) - 1, None
        while low <= high:
            middle = (low + high) // 2
            if _is_ancestor(self.repo, tip, commits[middle]):
                found, high = middle, middle - 1
            else:
                low = middle + 1
        if found is None:
            raise GitInspectionError("landing commit unavailable")
        return commits[found]

    @property
    def patch_index(self) -> dict[str, list[str]]:
        if self._patch_index is not None:
            return self._patch_index
        log = _git(self.repo, "log", "--first-parent", "--format=commit %H", "--patch", "--no-renames",
                   f"{self.base_sha}..{self.tip}")
        if log.returncode != 0:
            raise GitInspectionError("upstream patches unavailable")
        index = {}
        if log.stdout:
            # patch-id reads the "commit" lines as boundaries and names the commit beside each ID.
            result = _git(self.repo, "patch-id", "--stable", input_text=log.stdout)
            if result.returncode != 0:
                raise GitInspectionError("upstream patch-id failed")
            for line in result.stdout.splitlines():
                patch, commit = line.split()
                index.setdefault(patch, []).append(commit)
        self._patch_index = index
        return index

    def _patch_landing(self, work: Work, after: str | None = None) -> tuple[str, str] | None:
        """The first and last upstream commits of the latest complete copy of the work, after a direct merge if any."""
        floor = self.order[after] if after else -1
        # Leave out what the branch caught up with: those changes landed whether or not the work did.
        start = self.start(work)
        commits = _lines(_git(self.repo, "rev-list", "--parents", work.tip, f"^{self.base_sha}", f"^{start}"))
        patches, found = Counter(), None
        for line in commits:
            commit, *parents = line.split()
            patch = _patch_id(self.repo, "show", "--pretty=format:", "--patch", "--no-renames", commit)
            if patch is None and len(parents) > 1:
                continue  # A merge without changes of its own.
            if not self._copies(patch, floor):
                patches.clear()
                break
            patches[patch] += 1
        # A copy needs every commit. Replaying only some of them does not land the work again.
        last = floor
        while patches:
            copies = [self._copies(patch, last)[:count] for patch, count in patches.items()]
            if any(len(copy) < count for copy, count in zip(copies, patches.values())):
                break
            last = max(copy[-1] for copy in copies)
            found = min(copy[0] for copy in copies), last
        if not found or len(commits) > 1:
            squashed = self._copies(_patch_id(self.repo, "diff", "--no-renames", start, work.tip, "--"), floor)
            if squashed and (not found or squashed[-1] > found[1]):
                found = squashed[-1], squashed[-1]
        if not found and not after:
            # The first commits may have landed as they are, and only the rest of the work as a squash.
            shared = _git(self.repo, "merge-base", self.tip, work.tip).stdout.strip()
            if shared and shared != start and _is_ancestor(self.repo, start, shared):
                rest = self._copies(_patch_id(self.repo, "diff", "--no-renames", shared, work.tip, "--"), floor)
                found = (rest[0], rest[0]) if rest else None
        return (self.commits[found[0]], self.commits[found[1]]) if found else None

    def _copies(self, patch: str | None, floor: int) -> list[int]:
        """Where a patch occurs on the base's first-parent line after an index, oldest first."""
        return sorted(index for index in map(self.order.__getitem__, self.patch_index.get(patch, ()))
                      if index > floor) if patch else []

    @property
    def base_lines(self) -> dict[str, tuple[Move, str]]:
        """Every commit that was ever on the base's first-parent line, with the move that put it there and its subject.

        Fast-forwarding to a branch that had merged the base takes the base's own commits off today's line.
        """
        if self._base_lines is None:
            self._base_lines, found = {}, {}
            if self.moves:
                revisions = [*{move.commit for move in self.moves}, f"^{self.base_sha}"]
                log = _git(self.repo, "log", "--first-parent", "--ignore-missing", "-z", "--format=%H%x00%P%x00%s",
                           "--stdin", input_text="\n".join(revisions) + "\n")
                if log.returncode != 0:
                    raise GitInspectionError("base history unavailable")
                fields = log.stdout.split("\0")
                found = {commit: (parents.split(), subject)
                         for commit, parents, subject in zip(fields[::3], fields[1::3], fields[2::3])}
            for move in reversed(self.moves):
                commit = move.commit
                while commit in found and commit not in self._base_lines:
                    parents, subject = found[commit]
                    self._base_lines[commit] = move, subject
                    commit = parents[0] if parents else None
        return self._base_lines

    def _origin(self, commit: str, branch: str | None) -> str:
        """Whether a commit is the "work" of the branch, the "base"'s own, or "unclear".

        Position can't tell a commit the branch was rebased onto from an early part of the branch that the
        base was fast-forwarded to, so go by how the base first got it.
        """
        if self.base_ref is None:  # Compared with another branch, whatever both hold says nothing about the work.
            return "base" if commit in self.order else "work"
        if commit not in self.base_lines:
            return "work"
        move, subject = self.base_lines[commit]
        if move is self.moves[-1] and move.commit != commit:
            return "work"  # It was there before the reflog began, so nothing says how it came.
        if any(text.lower().startswith("merge ") and _names(branch, text) for text in (move.how, subject)):
            return "work"
        if re.search(rf"/{re.escape(self.base_ref.rsplit('/', 1)[-1])}(?=:|$)", move.how):
            return "base"  # Moved to a remote's copy of the base, such as origin/main.
        fast_forward = FAST_FORWARD.match(move.how)
        if fast_forward is None:
            return "base" if UPSTREAM_MOVE.match(move.how) else "work"
        made = any(held.commit == commit and held.how.startswith("commit") for held in self.branch_moves(branch))
        return "work" if fast_forward["revision"] or made else "unclear"

    def line(self, work: Work) -> list[Step]:
        """The work branch's own line since the run started, oldest first, with what it caught up with marked.

        Everything that asks which commits, lines or files are the work's own goes through here. The answer
        depends on where each commit came from, never on how much of the work has landed.
        """
        if work not in self._lines:
            steps = []
            for row in _lines(_git(self.repo, "rev-list", "--first-parent", "--parents", "--reverse",
                                   f"{self.base_sha}..{work.tip}")):
                commit, *parents = row.split()
                step = Step(commit, parents[0] if parents else self.base_sha)
                origin = self._origin(commit, work.branch)
                if origin != "work":
                    step = step._replace(caught_up=commit, unclear=origin == "unclear")
                elif len(parents) > 1:
                    # Merging the base into the branch brings in the base's commits, wherever the merge ends up.
                    brought = _lines(_git(self.repo, "rev-list", "--topo-order", *parents[1:], f"^{parents[0]}",
                                          f"^{self.base_sha}"))
                    step = step._replace(caught_up=next(
                        (other for other in brought if self._origin(other, work.branch) != "work"), None))
                steps.append(step)
            if work.recorded and all(step.caught_up for step in steps):
                # The run says that this is its work, so what is unclear must be. Failing that, all of it is.
                unclear = any(step.unclear for step in steps)
                steps = [Step(step.commit, step.parent) if step.unclear or not unclear else step for step in steps]
            self._lines[work] = steps
        return self._lines[work]

    def unclear(self, work: Work) -> bool:
        return any(step.unclear for step in self.line(work))

    def own(self, work: Work) -> list[Step]:
        return [step for step in self.line(work) if not step.caught_up]

    def start(self, work: Work) -> str:
        """The newest base commit that the work was built on."""
        return next((step.caught_up for step in reversed(self.line(work)) if step.caught_up), self.base_sha)

    def contains(self, work: Work) -> bool:
        return _is_ancestor(self.repo, work.tip, self.tip) or bool(self.own(work) and self._patch_landing(work))

    def _work_landing(self, work: Work) -> Landing | None:
        if not self.own(work):
            return None
        direct = self._direct_landing(work.tip)
        first = self._landing(direct, work.tip) if direct else None
        # The work can land again after a merge, or be merged only to tidy up once a squash has landed it.
        copy = self._patch_landing(work, direct) or (self._patch_landing(work) if direct else None)
        if not copy or copy[1] == direct:
            return first
        start, anchor = copy
        return self._landing(anchor, anchor)._replace(source=work.tip, start=start)

    def landed(self, work: Work, live: str | None = None) -> Landing | None:
        found = self._work_landing(work)
        if not live or live in (work.tip, self.base_sha) or (found and found.commit == self.commits[-1]):
            return found
        # A follow-up squash can hide the original patch on main, so look for later versions of the branch too.
        found = found or self._landed_between(work, live)
        later = self._work_landing(Work(live, work.branch))
        if found and later:
            return self.restored(work, found, later)
        if found or later is None or BaseHistory(self.repo, self.base_sha, live).contains(work):
            return found or later
        # An amended or rebased branch once held the recorded commit. A reused name did not.
        held = any(move.commit == work.tip for move in self.branch_moves(work.branch))
        return later._replace(unmatched="rewritten" if held else "unrelated")

    def _landed_between(self, work: Work, live: str) -> Landing | None:
        """Find the first version to land after an amend or a follow-up, when the branch has since moved on again."""
        held = [move.commit for move in self.branch_moves(work.branch)]
        if work.tip not in held:
            return None
        for commit in dict.fromkeys(reversed(held[:held.index(work.tip)])):
            landing = self._work_landing(Work(commit, work.branch)) if commit != live else None
            if landing and _is_ancestor(self.repo, work.tip, commit):
                return landing
            if landing and self.mostly_on(work, landing.state or landing.commit):
                return landing._replace(unmatched="rewritten")
        return None

    def restored(self, work: Work, found: Landing, later: Landing) -> Landing:
        """Use a later combined landing only if it brought back work that had left the base branch."""
        index = self.order[later.commit]
        if index <= self.order[found.commit]:
            return found
        gone = later.before or self.commits[index - 1]
        if self.mostly_on(work, gone) or not self.mostly_on(work, later.commit):
            return found
        return later._replace(unmatched=found.unmatched)

    def paths(self, work: Work) -> dict[str, str]:
        """Each path the work itself changed, with git's status letter for the change since the work's start."""
        changed = _changed_paths(self.repo, self.start(work), work.tip)
        own = self.own(work)
        if len(own) == len(self.line(work)):
            return changed
        touched = set().union(*(_changed_paths(self.repo, step.parent, step.commit) for step in own))
        return {path: status for path, status in changed.items() if path in touched}

    def surviving(self, work: Work, revision: str) -> tuple[int, int]:
        """How many lines the work added, and how many of them a revision still has.

        Work that added none (a move, a deletion, a binary file) is counted by its changed files instead.
        """
        added = self.added(work)
        if added:
            return _count(added), _count(self.traced(work, revision))
        paths = self.paths(work)
        changes = {old: change for old, change in
                   self.changes(self.start(work), work.tip, "changed paths unavailable").items()
                   if old in paths or change.path in paths}
        differs = _changed_paths(self.repo, work.tip, revision)
        kept = 0
        for old, change in changes.items():
            if change.path in (None, old):
                kept += old not in differs
            else:  # A moved file still counts once somebody has edited it at its new path.
                kept += old not in differs and differs.get(change.path) != "D"
        return len(changes), kept

    def mostly_on(self, work: Work, revision: str) -> bool:
        added, kept = self.surviving(work, revision)
        return kept > added / 2

    def added(self, work: Work) -> Tracked:
        """The lines that the work's own commits added, by where they are at its tip."""
        if work not in self._added:
            error = "added lines unavailable"
            added = _added_positions(self, self.base_sha, work.tip, error)
            own = self.own(work)
            if added and len(own) < len(self.line(work)):
                # The branch caught up with the base on the way: follow only the lines of its own commits.
                at, lines = self.base_sha, {}
                for step in own:
                    lines = _move_tracked(self, at, step.parent, lines, error)
                    lines = _move_tracked(self, step.parent, step.commit, lines, error)
                    for path, positions in _added_positions(self, step.parent, step.commit, error).items():
                        lines[path] = {**lines.get(path, {}), **positions}
                    at = step.commit
                lines = _move_tracked(self, at, work.tip, lines, error)
                added = {path: {line: origin for line, origin in positions.items() if line in lines.get(path, {})}
                         for path, positions in added.items()}
                added = {path: positions for path, positions in added.items() if positions}
            self._added[work] = added
        return self._added[work]

    def traced(self, work: Work, revision: str) -> Tracked:
        """Where a revision has the lines that the work added."""
        key = (work, revision)
        if key not in self._traced:
            self._traced[key] = _move_tracked(self, work.tip, revision, self.added(work),
                                              "landed line mapping unavailable")
        return self._traced[key]

    def _descent(self, tip: str, top: str) -> list[str] | None:
        """The commits from the work up to a later commit, oldest first, or None when that one lacks the work."""
        if tip == top:
            return []
        log = _git(self.repo, "log", "--ancestry-path", "-z",
                   "--format=%H%x00%P%x00%an%x00%ae%x00%cn%x00%ce%x00%s", f"{tip}..{top}")
        if log.returncode != 0:
            raise GitInspectionError("branch history unavailable")
        fields = log.stdout.split("\0")[:-1]
        if len(fields) % 7:
            raise GitInspectionError("invalid commit metadata")
        parents = {}
        for start in range(0, len(fields), 7):
            commit, listed, *author = fields[start:start + 7]
            parents[commit] = listed.split()
            self._authors[commit] = author
        steps, commit = [], top
        while commit in parents:
            steps.append(commit)
            commit = next((parent for parent in parents[commit] if parent == tip or parent in parents), None)
        return steps[::-1] if commit == tip else None

    def _steps(self, work: Work, landing: Landing, end: str) -> tuple[str, list[str]]:
        """The commits that could have changed the work on its way to ``end``, and the revision they start from."""
        if end not in self.order:
            steps = self._descent(work.tip, end)
            return (end, []) if steps is None else (work.tip, steps)
        landed = self.order[landing.commit]
        first = self.order[landing.start]
        oldest = self._direct_landing(self.own(work)[0].commit)
        if oldest:
            first = min(first, self.order[oldest])  # Part of the work can land before the rest.
        steps = self._descent(work.tip, landing.source)
        # Nobody can say who changed a rewritten branch before it landed.
        return ((self.commits[first], self.commits[first + 1:self.order[end] + 1]) if steps is None else
                (work.tip, self.commits[first:landed] + steps + self.commits[landed:self.order[end] + 1]))

    def owner_losses(self, work: Work, landing: Landing, end: str, arm: str) -> int:
        """How many of the work's lines the owner, not an agent, had removed by ``end``."""
        lost = _origins(self.added(work)) - _origins(self.traced(work, end))
        if not lost:
            return 0
        start, steps = self._steps(work, landing, end)
        present, removed_by = _origins(self.traced(work, start)), {}
        for commit in steps:
            now = _origins(self.traced(work, commit))
            for line in present - now:
                # The landing joins lines of history, so it can repeat a removal that somebody made on one of them.
                if commit != landing.commit or line not in removed_by:
                    removed_by[line] = commit
            present = now
        return sum(line in removed_by and not self.delegated(removed_by[line], arm) for line in lost)

    def returned(self, work: Work, landing: Landing) -> Landing | None:
        """Find where work that had left the base branch last came back, whoever brought it back."""
        touched = _lines(_git(self.repo, "--literal-pathspecs", "rev-list", "--first-parent",
                              f"{landing.commit}..{self.tip}", "--", *self.paths(work)))
        back = None
        for commit in touched:
            if self.mostly_on(work, commit):
                back = commit
            elif back:
                return self._landing(back, back)
        return None

    def undone(self, work: Work, landing: Landing) -> bool:
        """Whether every change the work made to a file had been taken back when it landed, whatever came after."""
        error, start, paths = "undone changes unavailable", self.start(work), self.paths(work)
        now = _changed_paths(self.repo, start, landing.state)
        changed = [old for old, change in self.changes(start, work.tip, error).items()
                   if old in paths or change.path in paths]
        removed = _added_positions(self, work.tip, start, error)
        back = _move_tracked(self, start, landing.state, removed, error)

        def taken_back(old: str) -> bool:
            if old not in now:
                return True
            if paths.get(old) == "D":  # Deleted or moved away: the file is there again.
                return now[old] != "D"
            lines = removed.get(old, {}).items()
            return bool(lines) and {origin for _, origin in lines} <= _origins(back)

        return bool(changed) and all(map(taken_back, changed))


def _names(branch: str | None, text: str) -> bool:
    return bool(branch) and re.search(rf"(?<![\w.-]){re.escape(branch)}(?![\w.-])", text) is not None


def _count(tracked: Tracked) -> int:
    return sum(len(positions) for positions in tracked.values())


def _origins(tracked: Tracked) -> set[tuple[str, int]]:
    return {origin for positions in tracked.values() for origin in positions.values()}


def _positions(diff: str) -> list[tuple[int, int, int, int]]:
    hunks = []
    for line in diff.splitlines():
        match = HUNK.match(line)
        if match:
            old_start, old_count, new_start, new_count = match.groups()
            hunks.append((int(old_start), int(old_count or 1), int(new_start), int(new_count or 1)))
    return hunks


def _move_positions(positions: dict[int, tuple[str, int]], diff: str) -> dict[int, tuple[str, int]]:
    moved = dict(positions)
    for old_start, old_count, _, new_count in reversed(_positions(diff)):
        next_positions = {}
        for position, origin in moved.items():
            if old_count and old_start <= position < old_start + old_count:
                continue
            if old_count == 0 and position > old_start:
                position += new_count
            elif old_count and position >= old_start + old_count:
                position += new_count - old_count
            next_positions[position] = origin
        moved = next_positions
    return moved


def _changed_paths(repo: Path, base_sha: str, tip: str) -> dict[str, str]:
    """Each path that differs, with git's status letter for it."""
    result = _git(repo, "diff", "--name-status", "--no-renames", "-z", base_sha, tip, "--")
    if result.returncode != 0:
        raise GitInspectionError("changed paths unavailable")
    fields = result.stdout.split("\0")[:-1]
    return dict(zip(fields[1::2], fields[::2]))


def _added_positions(history: BaseHistory, parent: str, commit: str, error: str) -> Tracked:
    """The lines that are new in a commit. Lines that only moved with their file are not."""
    added = {}
    for old, change in sorted(history.changes(parent, commit, error).items()):
        path = change.path or old
        diff = _git(history.repo, "--literal-pathspecs", "diff", "--unified=0", "--find-renames", parent, commit, "--",
                    *{old, path})
        if diff.returncode != 0:
            raise GitInspectionError(error)
        positions = {}
        for _, _, new_start, new_count in _positions(diff.stdout):
            positions.update((line, (path, line)) for line in range(new_start, new_start + new_count))
        if positions:
            added[path] = positions
    return added


def _delegated_commit(author: list[str], arm: str) -> bool:
    *identity_fields, subject = author
    if re.match(r"^(?:swarm|ultra)\([^\n)]+\):", subject):
        return True
    identity = "\0".join(identity_fields).lower()
    markers = set(DELEGATED_MARKERS)
    markers.update(part for part in arm.lower().split("-") if part)
    return any(re.search(rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])", identity)
               for marker in markers if marker)


def _diff_changes(repo: Path, parent: str, commit: str, error: str) -> dict[str, Change]:
    result = _git(repo, "diff", "--raw", "--no-abbrev", "-z", "--find-renames", parent, commit, "--")
    if result.returncode != 0:
        raise GitInspectionError(error)
    fields = iter(result.stdout.split("\0")[:-1])
    changes = {}
    try:
        for entry in fields:
            old_mode, new_mode, old_blob, new_blob, status = entry.removeprefix(":").split()
            old = next(fields)
            new = next(fields) if status.startswith("R") else old
            # A submodule has no blob to compare; moving its pointer replaces its only line.
            comparable = not status.startswith("D") and SUBMODULE_MODE not in (old_mode, new_mode)
            changes[old] = Change(new, old_blob, new_blob) if comparable else Change(None)
    except (StopIteration, ValueError):
        raise GitInspectionError(error) from None
    return changes


def _move_tracked(history: BaseHistory, parent: str, commit: str, tracked: Tracked, error: str) -> Tracked:
    if not tracked or parent == commit:
        return tracked
    changes = history.changes(parent, commit, error)
    moved = {}
    for path, positions in tracked.items():
        change = changes.get(path)
        if change is None:
            moved[path] = positions
            continue
        if change.path is None:
            continue
        if change.old_blob != change.new_blob:
            diff = _git(history.repo, "diff", "--unified=0", change.old_blob, change.new_blob, "--")
            if diff.returncode != 0:
                raise GitInspectionError(error)
            positions = _move_positions(positions, diff.stdout)
        if positions:
            moved[change.path] = positions
    return moved


def _edited(history: BaseHistory, work: Work, landing: Landing, arm: str) -> tuple[bool, bool]:
    """Whether the owner replaced most of the work inside the edit window, and whether most of it was gone after it."""
    deadline = landing.at + EDIT_WINDOW
    # The owner's edits can reach the base together with the work, inside a merge or a squash.
    end = landing.state
    if end not in history.order:  # That state has left the first-parent line, so go by the line itself.
        arrived = history.arrived(landing.commit)
        end = landing.commit if arrived is not None and arrived <= deadline else end
    changed = history.owner_losses(work, landing, end, arm)
    parent = end if end in history.order else landing.commit
    tracked = history.traced(work, parent)
    # Lines that agents replaced before the landing are nobody's edit, so they don't count at all.
    total = changed + _count(tracked)
    # Timestamps can tie or go backwards. Follow every intervening rename in
    # first-parent order, but charge only edits that reached the base inside the window.
    commits = history.commits[history.order[parent] + 1:]
    in_window = {commit for commit in commits if landing.at <= history.arrived(commit) <= deadline}
    for commit in commits:
        if not in_window or not tracked:
            break
        before = _count(tracked)
        tracked = _move_tracked(history, parent, commit, tracked, "owner edit diff unavailable")
        if commit in in_window and not history.delegated(commit, arm):
            changed += before - _count(tracked)
        in_window.discard(commit)
        parent = commit
    return changed > total / 2, total - _count(tracked) > total / 2


def _base_ref(run: dict) -> str | None:
    ref = run.get("base_ref")
    if not ref or ref == "HEAD" or HEX_REVISION.fullmatch(ref) or ref.startswith("-"):
        return None
    return ref if ref.startswith("refs/heads/") else f"refs/heads/{ref}"


class Integration(NamedTuple):
    """What is known about the branch that combined a run's units."""

    landing: Landing | None = None
    activity: float = 0.0
    failed: bool = False
    missing: bool = False  # its recorded commit no longer exists
    live_history: BaseHistory | None = None  # set when only the live branch says what was combined

    def holds(self, work: Work | None) -> bool:
        if self.live_history is None or work is None or not (self.missing or work.recorded):
            return True
        return self.live_history.contains(work)


def _branch_activity(history: BaseHistory, branch: str | None, live: str | None) -> float:
    """When a live branch was last worked on: a fast-forward can bring commits much older than itself."""
    if not live:
        return 0.0
    return max([history.time(live), *(move.at for move in history.branch_moves(branch)[:1])])


def _integration(repo: Path, run: dict, history: BaseHistory) -> Integration:
    recorded = run.get("integration") or {}
    try:
        live = _branch_tip(repo, recorded.get("branch"))
        tip = _result_tip(repo, recorded, live)
        missing = tip is None and bool(recorded.get("result_sha"))
        tip = tip or live
        if not tip or tip == history.base_sha:
            return Integration(missing=missing)
        work = Work(tip, recorded.get("branch"), recorded=bool(recorded.get("result_sha")) and not missing)
        return Integration(
            landing=history.landed(work, live),
            activity=max(history.time(tip), _branch_activity(history, recorded.get("branch"), live)), missing=missing,
            live_history=(BaseHistory(repo, history.base_sha, tip)
                          if missing or not recorded.get("result_sha") else None))
    except GitInspectionError:
        return Integration(failed=True)


def _landing_problem(history: BaseHistory, work: Work, landing: Landing, arm: str) -> str | None:
    """Why a landing is no evidence that the unit's own work was kept, or None when it is."""
    if landing.unmatched == "unrelated":
        return "landing-unmatched"
    if landing.at is None:
        return "landing-time-unknown"
    if history.unclear(work):
        return "own-work-unclear"
    added, kept = history.surviving(work, landing.state)
    if kept > added / 2:
        return None
    if landing.unmatched:
        return "landing-unmatched"
    if not kept and history.undone(work, landing):
        return "undone-before-landing"
    if not history.added(work):
        return None  # Deletions, moves and binary files have no lines to follow.
    if not kept:
        # A later merge can fold the old line of the base, with any edits, into one commit.
        return "no-lines-landed"
    # The owner's rewrites are edits to work that was kept. Anybody else's mean that most of it was thrown away.
    kept += history.owner_losses(work, landing, landing.state, arm)
    return None if kept > added / 2 else "few-lines-landed"


def _unit_verdict(repo: Path, run: dict, unit: dict, history: BaseHistory, started: float, now: float,
                  integration: Integration) -> tuple[str, dict]:
    recorded = run.get("integration") or {}
    if unit.get("state") != "merged" and unit.get("id") not in set(recorded.get("merged") or []):
        integration = Integration()
    branch, arm = unit.get("branch"), unit.get("arm") or ""
    branch_tip = _branch_tip(repo, branch)
    tip = _result_tip(repo, unit, branch_tip)
    if tip == history.base_sha:
        return "no-change", {"branch": branch}
    work = Work(tip, branch, recorded=bool(unit.get("result_sha"))) if tip else None
    landing = history.landed(work, branch_tip) if work else None
    if integration.landing and integration.holds(work):
        if landing is None or (landing.unmatched and not integration.landing.unmatched):
            landing = integration.landing
        elif not landing.unmatched and not integration.landing.unmatched:
            first, later = sorted((landing, integration.landing), key=lambda found: history.order[found.commit])
            # Merging the unit's own branch once its run has landed, to tidy up, lands nothing new.
            if first is landing or history.mostly_on(work, first.commit):
                landing = history.restored(work, first, later)
    detail = {"branch": branch, "branch_deleted": branch_tip is None}
    problem = None
    if landing:
        # Without the unit's commit nobody can say whether its work was still there when its run landed.
        problem = _landing_problem(history, work, landing, arm) if work else "result-sha-missing"
    if landing is None or problem == "undone-before-landing":
        if integration.failed:
            raise GitInspectionError("integration inspection failed")
        if not tip:
            return "pending", {**detail, "observation": "result-sha-missing"}
        if integration.missing:
            return "pending", {**detail, "observation": "integration-sha-missing"}
        if problem:
            detail["observation"] = problem
        last_activity = max(started, integration.activity, history.time(tip),
                            _branch_activity(history, branch, branch_tip), landing.at if landing else 0.0)
        if now - last_activity < ABANDON_AFTER:
            return "pending", detail
        # A rebase or conflict fix followed by a branch deletion leaves no commit to match. Without a recorded
        # commit, a branch that only holds the base's commits may have landed or may have been reset.
        if not history.own(work) or history.unclear(work) or history.mostly_on(work, history.tip):
            return "pending", {**detail, "observation": "landing-unmatched"}
        return "abandoned", detail
    detail = {"branch": branch, "landed_commit": landing.commit, "landed_at": landing.at}
    if problem:
        return "pending", {**detail, "observation": problem}
    if now < landing.at + EDIT_WINDOW:
        return "pending", {**detail, "observation": "edit-window"}
    edited, gone = _edited(history, work, landing, arm)
    # A revert is no edit once the work is back, and the window starts again from there.
    again = history.returned(work, landing) if gone else None
    if again is None:
        return "kept-edited" if edited else "kept", detail
    detail.update(landed_commit=again.commit, landed_at=again.at)
    if now < again.at + EDIT_WINDOW:
        return "pending", {**detail, "observation": "edit-window"}
    edited, _ = _edited(history, work, again, arm)
    return "kept-edited" if edited else "kept", detail


def _under_orbital(path: Path, orbital: Path) -> bool:
    return path == orbital or orbital in path.parents


def _scan_run(run: dict, now: float) -> tuple[list[dict], dict | None]:
    raw_repo = run.get("repo")
    if not isinstance(raw_repo, str) or not raw_repo:
        return [], {"kind": run["kind"], "run_id": run["id"], "reason": "missing-repo"}
    repo = Path(raw_repo).expanduser().resolve()
    orbital = (Path.home() / "dev" / "orbital").resolve()
    if _under_orbital(repo, orbital):
        return [], {"kind": run["kind"], "run_id": run["id"], "repo": str(repo), "reason": "orbital"}
    if not repo.is_dir():
        return [], {"kind": run["kind"], "run_id": run["id"], "repo": str(repo), "reason": "missing-repo"}
    probe = _git(repo, "rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return [], {"kind": run["kind"], "run_id": run["id"], "repo": str(repo), "reason": "not-git"}
    top = _git(repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        return [], {"kind": run["kind"], "run_id": run["id"], "repo": str(repo), "reason": "git-inspection"}
    repo = Path(top.stdout.strip()).resolve()
    common = _git(repo, "rev-parse", "--git-common-dir")
    if common.returncode != 0 or not common.stdout.strip():
        return [], {"kind": run["kind"], "run_id": run["id"], "repo": str(repo), "reason": "git-inspection"}
    common_path = Path(common.stdout.strip())
    if not common_path.is_absolute():
        common_path = repo / common_path
    if _under_orbital(repo, orbital) or _under_orbital(common_path.resolve(), orbital):
        return [], {"kind": run["kind"], "run_id": run["id"], "repo": str(repo), "reason": "orbital"}
    base_sha = _commit(repo, run.get("base_sha"))
    base_ref = _base_ref(run)
    base_tip = _commit(repo, base_ref) if base_ref else None
    if not base_sha or not base_ref or not base_tip:
        return [], {"kind": run["kind"], "run_id": run["id"], "repo": str(repo), "reason": "missing-base"}
    history = BaseHistory(repo, base_sha, base_tip, base_ref)
    merged = set((run.get("integration") or {}).get("merged") or [])
    combined = any(unit.get("state") == "merged" or unit.get("id") in merged for unit in run["units"])
    integration = _integration(repo, run, history) if combined else Integration()
    results = []
    for unit in run["units"]:
        if not isinstance(unit, dict):
            continue
        try:
            verdict, detail = _unit_verdict(repo, run, unit, history, run["started"], now, integration)
        except GitInspectionError as exc:
            verdict, detail = "unknown", {"observation": "git-inspection", "reason": str(exc)}
        results.append({
            "kind": run["kind"], "run_id": run["id"], "unit_id": unit.get("id"),
            "decision_id": unit.get("decision_id"), "arm": unit.get("arm"),
            "repo": str(repo), "verdict": verdict, **detail,
        })
    return results, None


def _already_settled(decision: dict) -> bool:
    events = set(decision.get("outcome_events") or [])
    return bool(events & MACHINE_EVENTS or decision.get("status") in MACHINE_STATUSES)


def _result_weight(decision: dict, verdict: str) -> float:
    share = 1.0
    if decision.get("swarm"):
        share = decision.get("trial_weight") or decision.get("swarm_share") or share
    return WEIGHTS[verdict] * share


def scan(*, since: str = "30d", dry_run: bool = False, directory: str | Path | None = None,
         now: float | None = None) -> dict:
    days = _since_days(since)
    root = Path(directory) if directory is not None else state_dir()
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    ultra = _ultra_runs(root)
    runs = [run for run in ultra if run["started"] >= cutoff]
    runs.extend(run for run in _swarm_runs(root, {run["id"] for run in ultra}) if run["started"] >= cutoff)

    results, skipped, errors = [], [], []
    for run in runs:
        rows, skip = _scan_run(run, now)
        if skip:
            skipped.append(skip)
        results.extend(rows)
        errors.extend({"run_id": row["run_id"], "unit_id": row.get("unit_id"),
                       "decision_id": row.get("decision_id"), "error": row.get("reason") or "git inspection failed"}
                      for row in rows if row["verdict"] == "unknown")

    stats = Stats(root)
    decisions = {row.get("decision_id"): row for row in stats.decisions() if row.get("decision_id")}
    router = None
    seen = set()
    for result in results:
        decision_id = result.get("decision_id")
        verdict = result["verdict"]
        result["weight"] = WEIGHTS.get(verdict, 0.0)
        result["recorded"] = False
        if not decision_id or decision_id in seen:
            result["action"] = "untracked" if not decision_id else "duplicate"
            continue
        seen.add(decision_id)
        decision = decisions.get(decision_id)
        if decision is None:
            result["action"] = "unknown-decision"
            continue
        result["weight"] = _result_weight(decision, verdict) if verdict in WEIGHTS else 0.0
        if verdict not in WEIGHTS:
            result["action"] = "observe-only"
        elif dry_run:
            result["action"] = "already-settled" if _already_settled(decision) else "would-record"
        else:
            try:
                with state_lock(root):
                    decision = stats.decision(decision_id)
                    result["weight"] = _result_weight(decision, verdict)
                    if _already_settled(decision):
                        result["action"] = "already-settled"
                        continue
                    if router is None:
                        router = Router(storage=JsonStorage(root / "bandits.json"))
                    settle(router, stats, decision_id, verdict, share=1.0,
                           within_swarm=decision.get("swarm"), taste_scan=True,
                           taste=verdict, taste_run=result["run_id"], taste_unit=result.get("unit_id"),
                           taste_scanned_at=now)
                    result.update(recorded=True, action="recorded")
            except (KeyError, OSError, ValueError) as exc:
                result["action"] = "error"
                result["error"] = str(exc)
                errors.append({"decision_id": decision_id, "error": str(exc)})
    counts = Counter(result["verdict"] for result in results)
    return {
        "since": since, "since_days": days, "dry_run": dry_run,
        "results": results, "skipped": skipped, "errors": errors,
        "counts": dict(sorted(counts.items())),
        "recorded": sum(result["recorded"] for result in results),
    }


def command(since: str, dry_run: bool, as_json: bool) -> int:
    report = scan(since=since, dry_run=dry_run)
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for skip in report["skipped"]:
            print(f"{skip['kind']}/{skip['run_id']}: skipped ({skip['reason']})")
        for row in report["results"]:
            decision = row.get("decision_id") or "no-decision"
            print(f"{row['verdict']}\t{row['kind']}/{row['run_id']}/{row.get('unit_id') or '?'}"
                  f"\t{decision}\t{row['action']}")
        if not report["skipped"] and not report["results"]:
            print("No ultra runs or swarms in the scan window.")
        print(f"Taste: {sum(report['counts'].values())} observed, {report['recorded']} recorded"
              + (" (dry run)" if dry_run else ""))
    return 1 if report["errors"] else 0
