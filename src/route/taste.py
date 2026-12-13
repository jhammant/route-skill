"""Learn whether delegated repository work was kept, using git metadata only."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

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


class BaseHistory:
    """Cache one repository's upstream history and patch index across all its units."""

    def __init__(self, repo: Path, base_sha: str, base_ref: str):
        self.repo = repo
        self.base_sha = base_sha
        self.base_ref = base_ref
        self._commits = None
        self._patch_index = None
        self._times = {}

    @property
    def commits(self) -> list[str]:
        if self._commits is None:
            self._commits = _lines(_git(self.repo, "rev-list", "--first-parent", "--reverse",
                                        f"{self.base_sha}..{self.base_ref}"))
        return self._commits

    def time(self, commit: str) -> float:
        if commit not in self._times:
            self._times[commit] = _commit_time(self.repo, commit)
        return self._times[commit]

    def _fast_forward_landing(self, tip: str) -> dict | None:
        reflog = _git(self.repo, "reflog", "show", "--format=%H%x00%ct", self.base_ref)
        if reflog.returncode != 0:
            return None
        for line in reversed(reflog.stdout.splitlines()):
            commit, _, raw_time = line.partition("\0")
            if commit != tip:
                continue
            try:
                landed_at = float(raw_time)
            except ValueError:
                return None
            if landed_at > self.time(tip):
                return {"commit": tip, "at": landed_at}
            return None
        return None

    def _direct_landing(self, tip: str) -> dict | None:
        ancestor = _git(self.repo, "merge-base", "--is-ancestor", tip, self.base_ref)
        if ancestor.returncode == 1:
            return None
        if ancestor.returncode != 0:
            raise GitInspectionError("ancestry unavailable")
        if tip in self.commits:
            return self._fast_forward_landing(tip) or {"commit": tip, "at": None}
        # The landing commit is the first commit on the base's first-parent line that contains the tip.
        # (`rev-list --first-parent --ancestry-path` can't see a tip that arrived through a merge's second
        # parent, i.e. every ordinary --no-ff merge.) Containment only grows along that line: bisect it.
        commits, low, high, found = self.commits, 0, len(self.commits) - 1, None
        while low <= high:
            middle = (low + high) // 2
            check = _git(self.repo, "merge-base", "--is-ancestor", tip, commits[middle])
            if check.returncode == 0:
                found, high = middle, middle - 1
            elif check.returncode == 1:
                low = middle + 1
            else:
                raise GitInspectionError("ancestry unavailable")
        if found is None:
            raise GitInspectionError("landing commit unavailable")
        return {"commit": commits[found], "at": self.time(commits[found])}

    @property
    def patch_index(self) -> dict[str, list[str]]:
        if self._patch_index is not None:
            return self._patch_index
        log = _git(self.repo, "log", "--first-parent", "--format=%x1e%H", "--patch", "--no-renames",
                   f"{self.base_sha}..{self.base_ref}")
        if log.returncode != 0:
            raise GitInspectionError("upstream patches unavailable")
        records = []
        for section in log.stdout.split("\x1e")[1:]:
            commit, _, patch = section.partition("\n")
            if commit and patch.strip():
                records.append((commit, patch))
        patches = ""
        for _, patch in records:
            patches += patch if patch.endswith("\n") else patch + "\n"
        ids = []
        if patches:
            result = _git(self.repo, "patch-id", "--stable", input_text=patches)
            if result.returncode != 0:
                raise GitInspectionError("upstream patch-id failed")
            ids = [line.split()[0] for line in result.stdout.splitlines() if line.strip()]
        if len(ids) != len(records):
            raise GitInspectionError("upstream patch index incomplete")
        index = {}
        for (commit, _), patch in zip(records, ids):
            index.setdefault(patch, []).append(commit)
        self._patch_index = index
        return index

    def landed(self, tip: str) -> dict | None:
        commits = _lines(_git(self.repo, "rev-list", f"{self.base_sha}..{tip}"))
        if not commits:
            return None
        direct = self._direct_landing(tip)
        if direct is not None:
            return direct
        matches = []
        for commit in commits:
            patch = _patch_id(self.repo, "show", "--pretty=format:", "--patch", "--no-renames", commit)
            candidates = self.patch_index.get(patch) if patch else None
            if not candidates:
                break
            matches.append(candidates[-1])
        else:
            return {"commit": matches[-1], "at": max(self.time(match) for match in matches)}
        patch = _patch_id(self.repo, "diff", self.base_sha, tip, "--")
        candidates = self.patch_index.get(patch) if patch else None
        if candidates:
            return {"commit": candidates[-1], "at": self.time(candidates[-1])}
        return None


def _positions(diff: str) -> list[tuple[int, int, int, int]]:
    hunks = []
    for line in diff.splitlines():
        match = HUNK.match(line)
        if match:
            old_start, old_count, new_start, new_count = match.groups()
            hunks.append((int(old_start), int(old_count or 1), int(new_start), int(new_count or 1)))
    return hunks


def _move_positions(positions: set[int], diff: str) -> set[int]:
    moved = set(positions)
    for old_start, old_count, _, new_count in reversed(_positions(diff)):
        next_positions = set()
        for position in moved:
            if old_count and old_start <= position < old_start + old_count:
                continue
            if old_count == 0 and position > old_start:
                position += new_count
            elif old_count and position >= old_start + old_count:
                position += new_count - old_count
            next_positions.add(position)
        moved = next_positions
    return moved


def _added_positions(repo: Path, base_sha: str, tip: str) -> dict[str, set[int]]:
    result = _git(repo, "diff", "--name-only", "-z", base_sha, tip, "--")
    if result.returncode != 0:
        raise GitInspectionError("changed paths unavailable")
    added = {}
    for path in [path for path in result.stdout.split("\0") if path]:
        diff = _git(repo, "diff", "--unified=0", "--no-renames", base_sha, tip, "--", path)
        if diff.returncode != 0:
            raise GitInspectionError("added lines unavailable")
        positions = set()
        for _, _, new_start, new_count in _positions(diff.stdout):
            positions.update(range(new_start, new_start + new_count))
        if positions:
            added[path] = positions
    return added


def _delegated_commit(repo: Path, commit: str, arm: str) -> bool:
    result = _git(repo, "show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", commit)
    if result.returncode != 0:
        raise GitInspectionError("commit author unavailable")
    identity = result.stdout.lower()
    markers = set(DELEGATED_MARKERS)
    markers.update(part for part in arm.lower().split("-") if part)
    return any(re.search(rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])", identity)
               for marker in markers if marker)


def _edited(repo: Path, base_sha: str, base_ref: str, tip: str, landed: dict, arm: str) -> bool:
    tracked = _added_positions(repo, base_sha, tip)
    for path, positions in list(tracked.items()):
        diff = _git(repo, "diff", "--unified=0", "--no-renames", tip, landed["commit"], "--", path)
        if diff.returncode != 0:
            raise GitInspectionError("landed line mapping unavailable")
        tracked[path] = _move_positions(positions, diff.stdout)
    total = sum(len(positions) for positions in tracked.values())
    if not total:
        return False
    paths = list(tracked)
    commits = _lines(_git(repo, "rev-list", "--first-parent", "--reverse",
                          f"{landed['commit']}..{base_ref}", "--", *paths))
    changed = 0
    for commit in commits:
        at = _commit_time(repo, commit)
        if at <= landed["at"]:
            continue
        if at > landed["at"] + EDIT_WINDOW:
            break
        parent = _commit(repo, f"{commit}^1")
        if parent is None:
            raise GitInspectionError("first parent unavailable")
        delegated = _delegated_commit(repo, commit, arm)
        for path in paths:
            if not tracked[path]:
                continue
            diff = _git(repo, "diff", "--unified=0", "--no-renames", parent, commit, "--", path)
            if diff.returncode != 0:
                raise GitInspectionError("owner edit diff unavailable")
            before = len(tracked[path])
            tracked[path] = _move_positions(tracked[path], diff.stdout)
            if not delegated:
                changed += before - len(tracked[path])
    return changed > total / 2


def _base_ref(run: dict) -> str | None:
    ref = run.get("base_ref")
    if not ref or ref == "HEAD" or HEX_REVISION.fullmatch(ref) or ref.startswith("-"):
        return None
    return ref if ref.startswith("refs/heads/") else f"refs/heads/{ref}"


def _unit_verdict(repo: Path, run: dict, unit: dict, history: BaseHistory, started: float, now: float,
                  integration_landed: dict | None, integration_failed: bool) -> tuple[str, dict]:
    integration = run.get("integration") or {}
    if unit.get("state") != "merged" and unit.get("id") not in set(integration.get("merged") or []):
        integration_landed, integration_failed = None, False
    branch = unit.get("branch")
    branch_tip = _branch_tip(repo, branch)
    tip = branch_tip or _commit(repo, unit.get("result_sha"))
    if tip is None:
        if integration_landed is None and integration_failed:
            raise GitInspectionError("integration inspection failed")
        if integration_landed is not None:
            landed = integration_landed
        else:
            return "pending", {"branch": branch, "branch_deleted": True, "observation": "result-sha-missing"}
    else:
        if tip == history.base_sha:
            return "no-change", {"branch": branch}
        landed = history.landed(tip)
        if landed is None and integration_landed is not None:
            landed = integration_landed
        elif landed is None and integration_failed:
            raise GitInspectionError("integration inspection failed")
        if landed is None:
            untouched = now - history.time(tip) >= ABANDON_AFTER
            verdict = "abandoned" if now - started >= ABANDON_AFTER and untouched else "pending"
            return verdict, {"branch": branch, "branch_deleted": branch_tip is None}
    detail = {"branch": branch, "landed_commit": landed["commit"], "landed_at": landed["at"]}
    if landed["at"] is None:
        return "pending", {**detail, "observation": "landing-time-unknown"}
    if now < landed["at"] + EDIT_WINDOW:
        return "pending", {**detail, "observation": "edit-window"}
    edited = tip is not None and _edited(repo, history.base_sha, history.base_ref, tip, landed, unit.get("arm") or "")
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
    history = BaseHistory(repo, base_sha, base_ref)
    integration = run.get("integration") or {}
    merged = set(integration.get("merged") or [])
    integration_tip = None
    if any(unit.get("state") == "merged" or unit.get("id") in merged for unit in run["units"]):
        integration_tip = (_branch_tip(repo, integration.get("branch"))
                           or _commit(repo, integration.get("result_sha")))
    integration_landed = None
    integration_failed = False
    if integration_tip and integration_tip != base_sha:
        try:
            integration_landed = history.landed(integration_tip)
        except GitInspectionError:
            integration_failed = True
    results = []
    for unit in run["units"]:
        if not isinstance(unit, dict):
            continue
        try:
            verdict, detail = _unit_verdict(repo, run, unit, history, run["started"], now,
                                            integration_landed, integration_failed)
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
