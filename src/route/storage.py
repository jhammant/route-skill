"""Local evidence storage. Lock a stable sidecar, never the file being replaced."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import threading
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from pathlib import Path

APP_NAME = "route"


def atomic_write(path: Path, text: str | bytes) -> None:
    """Replace a local state file atomically, with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text if isinstance(text, bytes) else text.encode("utf-8", errors="surrogateescape"))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def state_dir() -> Path:
    """Where counts, decision logs and federation state live."""
    override = os.environ.get("ROUTE_STATE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / APP_NAME


def config_dir() -> Path:
    """Where pools.toml / priors.toml / config.toml overrides live."""
    override = os.environ.get("ROUTE_CONFIG_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / APP_NAME


_locks = threading.local()


@contextmanager
def state_lock(directory: Path):
    """Serialize a whole read/modify/write, including nested settlement calls."""
    directory = directory.resolve()
    key = (os.getpid(), directory)
    held = vars(_locks).setdefault("held", set())
    if key in held:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".evidence.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        held.add(key)
        try:
            _finish_update(directory)
            yield
        finally:
            held.remove(key)


_JOURNAL = ".evidence.pending"
_EVIDENCE_FILES = {"bandits.json", "decisions.jsonl", "task-memory.json"}


def _finish_update(directory: Path) -> None:
    """Replay complete file images. Replacing an already published image is safe."""
    journal = directory / _JOURNAL
    if journal.exists():
        writes = json.loads(journal.read_text(encoding="utf-8"))
        if not isinstance(writes, dict) or not writes.keys() <= _EVIDENCE_FILES:
            raise ValueError(f"invalid evidence journal {journal}")
        for name, text in writes.items():
            atomic_write(directory / name, text)
        journal.unlink()


def recover(directory: Path) -> None:
    """Pure previews need no lock file unless there is an interrupted commit."""
    if (directory / _JOURNAL).exists():
        with state_lock(directory):
            pass


@contextmanager
def settlement_update(directory: Path):
    """Publish a grade across counters, decision log and memory, even after a crash.

    Stage one replacement per file. Once the journal exists, the next reader
    or writer can finish the whole update before calculating another delta.
    """
    with state_lock(directory):
        writes = {}
        _locks.staged = (directory.resolve(), writes)
        try:
            yield
        finally:
            del _locks.staged
        if writes:
            atomic_write(directory / _JOURNAL, json.dumps(writes))
            _finish_update(directory)


def evidence_write(path: Path, text: str) -> None:
    batch = getattr(_locks, "staged", None)
    if batch and path.name in _EVIDENCE_FILES and path.parent.resolve() == batch[0]:
        batch[1][path.name] = text
    else:
        atomic_write(path, text)


def evidence_key(arm: str, model: str) -> str:
    """Unqualified arm names in existing files belong to the legacy dataset."""
    return f"{arm}|{model}"


def _number(value) -> bool:
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max


def _problems(data: dict) -> dict[tuple[str, str], str]:
    """Validate totals AND observations after subtracting seeds, per arm."""
    slots = set()
    for key, counts in data.items():
        cell, _, event = key.rpartition(":")
        if cell.startswith(("route:", "bench:")) and event in ("impression", "accepted", "seed", "completed", "verified"):
            for name in counts:
                slots.add((cell, name.removesuffix(":rewards") if event == "seed" else name))
    problems = {}
    for cell, name in sorted(slots):
        seeds = data.get(f"{cell}:seed", {})
        n = data.get(f"{cell}:impression", {}).get(name, 0)
        w = data.get(f"{cell}:accepted", {}).get(name, 0)
        sn, sw = seeds.get(name, 0), seeds.get(f"{name}:rewards", 0)
        audit = [data.get(f"{cell}:{event}", {}).get(name, 0) for event in ("completed", "verified")]
        if not all(map(_number, (n, w, sn, sw, *audit))):
            problems[cell, name] = "invalid, negative or non-finite count"
        elif (name in seeds) != (f"{name}:rewards" in seeds) or sw > sn:
            problems[cell, name] = "invalid or incomplete seed"
        elif n + 1e-9 < sn or w + 1e-9 < sw:
            problems[cell, name] = "total below seed"
        elif w - sw > n - sn + 1e-9:
            problems[cell, name] = "more rewards than impressions after subtracting seeds"
    return problems


class JsonStorage:
    """Fractional counters. A transaction refreshes from disk under the lock.

    Readers see a complete snapshot. Plain arm keys remain readable for audit
    and repair, but only model-qualified keys are used by live routers.
    """

    def __init__(self, path: str | Path | None = None, *, persist: bool = True) -> None:
        self.path = Path(path) if path is not None else state_dir() / "bandits.json"
        self.persist = persist
        self._data: dict | None = None
        self._editing = False
        self._stamp = None
        self.problems: dict[tuple[str, str], str] = {}

    def snapshot(self) -> JsonStorage:
        snapshot = JsonStorage(self.path, persist=False)
        snapshot._data = deepcopy(self._load())
        snapshot.problems = self.problems.copy()
        return snapshot

    def _load(self, *, refresh: bool = False) -> dict:
        if self._editing or not self.persist:
            if self._data is None:
                self._data = {}
            return self._data
        recover(self.path.parent)
        try:
            stat = self.path.stat()
            stamp = stat.st_ino, stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            stamp = None
        if refresh or self._data is None or self._stamp != stamp:
            raw = json.loads(self.path.read_text(encoding="utf-8")) if stamp else {}
            if not isinstance(raw, dict) or any(not isinstance(v, dict) for v in raw.values()):
                raise ValueError(f"invalid counter file {self.path}, refusing to overwrite it")
            problems = _problems(raw)
            for (cell, name), reason in problems.items():
                if (cell, name) not in self.problems:
                    print(f"route: quarantined {cell} {name}: {reason}. Run route repair.", file=sys.stderr)
            self.problems = problems
            self._data, self._stamp = raw, stamp
        return self._data

    @contextmanager
    def transaction(self):
        """Commit all counter changes together. No file writes for previews."""
        with state_lock(self.path.parent) if self.persist else nullcontext():
            if self._editing:
                yield self._data
                return
            data = self._load(refresh=True)
            before = deepcopy(data)
            self._editing = True
            try:
                yield data
                if data != before:
                    if self.persist:
                        evidence_write(self.path, json.dumps(data, sort_keys=True))
                        self._stamp = object()
                    self.problems = _problems(data)
            except BaseException:
                self._data = before
                raise
            finally:
                self._editing = False

    def incr(self, key: str, arm: str, by: float = 1) -> None:
        with self.transaction() as data:
            bucket = data.setdefault(key, {})
            bucket[arm] = bucket.get(arm, 0) + by

    def counts(self, key: str) -> dict[str, float]:
        return dict(self._load().get(key, {}))

    def quarantined(self, cell: str) -> set[str]:
        self._load()
        return {slot for name, slot in self.problems if name == cell}

    def keys(self, prefix: str = "") -> list[str]:
        return sorted(k for k in self._load() if k.startswith(prefix))

    def repair(self) -> dict:
        """Clamp damaged counters only after saving the original bytes."""
        with self.transaction() as data:
            if not self.problems:
                return {"repaired": 0, "backup": None}
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix="bandits.json.", suffix=".bak")
            with os.fdopen(fd, "wb") as backup:
                backup.write(self.path.read_bytes())
                backup.flush()
                os.fsync(backup.fileno())

            def clean(key, arm):
                value = data.get(key, {}).get(arm, 0)
                return value if _number(value) else 0

            for cell, arm in self.problems:
                seed = f"{cell}:seed"
                imps, rewards = f"{cell}:impression", f"{cell}:accepted"
                for event in ("completed", "verified"):
                    key = f"{cell}:{event}"
                    if arm in data.get(key, {}):
                        data[key][arm] = clean(key, arm)
                sn = clean(seed, arm)
                sw = min(sn, clean(seed, f"{arm}:rewards"))
                if arm in data.get(seed, {}) or f"{arm}:rewards" in data.get(seed, {}):
                    data[seed].update({arm: sn, f"{arm}:rewards": sw})
                n = max(sn, clean(imps, arm))
                w = min(sw + (n - sn), max(sw, clean(rewards, arm)))
                data.setdefault(imps, {})[arm] = n
                data.setdefault(rewards, {})[arm] = w
            return {"repaired": len(self.problems), "backup": name}
