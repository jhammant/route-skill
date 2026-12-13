"""Usage caps a dispatched model reports: detect them, and remember them until they reset.

A model CLI that has run out of a usage window does not fail like a broken tool.
It prints one line ("You've hit your Fable limit · resets Nov 23 at 3pm
(Europe/London). ...") and exits. Read as ordinary output, that line is "the
planner printed no plan", and the same arm is asked again. ``detect_cap`` reads
it for what it is, from any role's output.

A detected cap is recorded in ``model-caps.json`` under the state dir until its
reset. ``apply_caps`` lays the live records over a quota snapshot as
``critical`` headroom, so ``route``, ``route auto`` and the next ``route ultra``
all skip that model window without asking the model again. claude-swarm keeps
the same kind of record for its own runs; it is read here too (never written).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from .eligibility import ARM_KEY, VETO_TARGET, WORK_ACCOUNT, gate_keys, in_claude_work_session, quota_provider
from .pools import Pool
from .storage import atomic_write, state_dir, state_lock

#: Only the last nonblank lines can establish a refusal on a failed exit.
TAIL_LINES = 12
#: An output this short may be a cap even when the CLI exited 0, if the cap is the
#: first thing it says; a longer one that exited 0 is a model that finished its work.
SHORT_OUTPUT = 1500
#: How long a cap with no readable reset is remembered (claude-swarm uses the same hour).
DEFAULT_SECONDS = 3600.0
#: A request-rate limit (HTTP 429) clears quickly; it only parks the arm briefly.
RATE_SECONDS = 600.0

_LOCK = threading.Lock()


def _clock() -> float:
    """Now, epoch seconds; one place so a test can hold the date still."""
    return time.time()


@dataclass(frozen=True)
class Cap:
    """One usage cap, as the CLI reported it."""

    #: The model the limit belongs to ("Fable"); "" when the message names none.
    model: str = ""
    #: The window ("weekly", "5-hour", "session", "usage", "rate"); "" when unnamed.
    window: str = ""
    #: When it resets, epoch seconds; None when the message does not say or cannot be read.
    resets_at: float | None = None
    #: The reset for people ("Nov 23 15:00"), or the CLI's own words when it could not be parsed.
    resets: str = ""
    #: The line that matched.
    message: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, row: dict) -> Cap:
        """A cap from a record that carries its fields (a swarm result's ``capped``, a quota event)."""
        return cls(model=str(row.get("model") or ""), window=str(row.get("window") or ""),
                   resets_at=row.get("resets_at") if isinstance(row.get("resets_at"), (int, float)) else None,
                   resets=str(row.get("resets") or ""), message=str(row.get("message") or ""))


# -- detection -------------------------------------------------------------------

_APOS = "(?:'|’)"
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
#: A reset as a CLI gives it: "resets Nov 23 at 3pm", "resets 3pm", "try again in 2h", "Your limit will reset at 3pm".
_WHEN = rf"(?:(?:at|in|on|by)\b|\d|{'|'.join(_MONTHS + _DAYS)}|today\b|tomorrow\b|tonight\b|later\b|soon\b|next\b)"
_RESETS = (rf"(?:resets?\s+{_WHEN}|(?:please\s+)?(?:re)?try (?:again|after|in)\b|available again\b"
           r"|your\b[^.\n]{0,40}\breset)")
#: Where a real cap line goes after the limit phrase. It stops there: the line ends, or a full stop, a
#: "·", a dash or the old "|<epoch>" follows ("... limit for Opus", "... limit for this week" may come
#: first). Or it goes straight on to the reset or to what to do ("- resets 3pm", ", upgrade to Pro"). Or
#: it names who the limit is for and then gives the reset ("Rate limit reached for gpt-6 in organization
#: org-1 on tokens per min. Please try again in 2s"). A sentence that carries on past the phrase ("Rate
#: limit reached: the client now backs off", "Daily limit reached for free users now returns 402",
#: "Usage limit reached handling is done") is a model describing its work.
_AFTER = (r"(?=(?:\s+for\s+[\w.:\-]+(?:\s+[\w.:\-]+){0,2})?\s*(?:$|[.!?](?:\s|$)|[·∙•|–—])"
          rf"|\s*[,;:-]?\s*(?:{_RESETS}|switch to\b|upgrade (?:to|your)\b)"
          rf"|\s+for\b[^\n]*?{_RESETS})")
#: The limit phrase opens the message.
_PATTERNS: tuple[tuple[re.Pattern, str], ...] = tuple((re.compile(pattern, re.I), window) for pattern, window in (
    # Claude Code and Codex: "You've hit your Fable limit", "You've hit your usage limit".
    (rf"you(?:{_APOS}| ha)ve (?:hit|reached|exceeded) (?:your|the) (?P<what>[\w.\- ]{{0,40}}?)\s*limit\b" + _AFTER, ""),
    # "5-hour limit reached", "Opus weekly limit reached", "Claude AI usage limit reached|1700000000".
    (r"(?P<what>(?:[\w.\-]+ ){0,3}?(?:usage|5-hour|five-hour|hourly|weekly|session|daily|monthly|rate))"
     r"\s+limit (?:reached|exceeded|hit)" + _AFTER, ""),
    # "You're out of extra usage · resets ...", "You're out of usage credits. Switch to another model to continue."
    (rf"you(?:{_APOS}| a)re out of (?:extra )?usage(?: credits)?\b" + _AFTER, "usage"),
    (rf"limit reached(?=\s*[.,;:|·∙•–—-]?\s*{_RESETS})", ""),
))
#: Error codes a CLI wraps in its own error line ("stream error: ... last status: 429 Too Many Requests",
#: 'error: {"type": "usage_limit_reached", ...}'). They are read anywhere in such a line and nowhere else:
#: the same tokens turn up in a project's test output, in a diff, in a plan and in a review finding.
_WRAPPED: tuple[tuple[re.Pattern, str], ...] = tuple((re.compile(pattern, re.I), window) for pattern, window in (
    (r"\busage_limit_reached\b", "usage"),
    (r"\b(?:insufficient_quota|you exceeded your current quota)\b", "usage"),
    (r"exceeded retry limit, last status: 429|\b429 too many requests\b(?=\s*(?:$|[.:;,{(\[|]))", "rate"),
))
#: Log furniture in front of the message: a timestamp, one terminal glyph, then "ERROR:", "API Error:" or
#: "warning:". Not a list bullet, a quote mark or a diff's "+": those open a model's own prose or a file it printed.
_LEAD = re.compile(r"^\s*(?:\[[^\]]{1,40}\]\s*)?(?:[^\w\s\x00-\x7f]{1,2}\s+)?"
                   r"(?:(?P<error>(?:\w+ ){0,2}error\w*:\s*)|warning:\s*)?", re.I)
#: Lines a CLI prints around its answer that are not the answer: "Warning: no stdin data received in 3s",
#: 'SessionEnd hook [...] failed: Hook cancelled'.
_FURNITURE = re.compile(r"^\s*(?:warning:|\w+ hook\b)", re.I)
_WINDOWS = {"5-hour": "5-hour", "five-hour": "5-hour", "hourly": "hourly", "weekly": "weekly",
            "session": "session", "daily": "daily", "monthly": "monthly", "rate": "rate", "usage": "usage"}
#: Words in "your ... limit" that are neither a model nor a window.
_NOISE = frozenset({"claude", "ai", "chatgpt", "codex", "openai", "plan", "current", "extra", "account", "model"})


def detect_cap_streams(streams: Iterable[TextIO], rc: int) -> Cap | None:
    """Scan entire logs in buffered reads. A single diagnostic can span many chunks.

    Match the captured path's stdout-then-stderr order. Failed exits use a
    rolling window of complete nonblank lines, never a fixed byte suffix.
    For success, keep only enough text to enforce the short-answer guard.
    """
    if rc == 0:
        output = ""
        for stream in streams:
            stream.seek(0)
            if output:
                output += "\n"
            while chunk := stream.read(64 * 1024):
                output = (output + chunk).lstrip()
                if len(output.rstrip()) > SHORT_OUTPUT:
                    return None
                # Track trailing whitespace in case it becomes internal to the answer.
                output = output[:SHORT_OUTPUT + 1]
        return detect_cap(output, rc)

    tail = deque(maxlen=TAIL_LINES)
    for stream in streams:
        stream.seek(0)
        for line in stream:
            tail.extend(part for part in line.splitlines() if part.strip())
    return _match_tail(tail, now=None)


def detect_cap(text: str | None, rc: int | None = None, *, now: float | None = None) -> Cap | None:
    """The usage cap a role's output ends on, or None.

    Works on any dispatched role's output. Two things are asked of it:

    * the line reads as the CLI's own message: the limit phrase opens it and
      ends its sentence or goes straight on to the reset (see ``_AFTER``), or
      it is the CLI's error line wrapping a quota error code;
    * the CLI was stopped by it. A CLI that failed (``rc`` non-zero or
      unknown) says so in one of its last ``TAIL_LINES`` lines. A CLI that
      exited 0 printed the cap *instead of* an answer, so it must be the first
      thing it said and the output short: a model that exited 0 after an
      answer of its own finished its work, whatever that answer says or quotes
      about limits.
    """
    if not text or not text.strip():
        return None
    lines = [line for line in text.splitlines() if line.strip()]
    if rc == 0:
        if len(text.strip()) > SHORT_OUTPUT:
            return None
        # Its own noise, then the first thing it said; whatever follows that is not read.
        lines = lines[:1 + next((index for index, line in enumerate(lines) if not _furniture(line)), len(lines))]
    return _match_tail(lines[-TAIL_LINES:], now)


def _match_tail(lines: list[str] | deque[str], now: float | None) -> Cap | None:
    for line in reversed(lines):
        for candidate, failed in _messages(line):
            cap = _match(candidate, now, failed)
            if cap is not None:
                return cap
    return None


def _furniture(line: str) -> bool:
    """Whether a line is the CLI's own noise around an answer: a warning, a hook report, an event with no text."""
    return bool(_FURNITURE.match(line)) or not _messages(line)


def _messages(line: str) -> list[tuple[str, bool]]:
    """(message, whether an error event carries it): the line itself, or the text of a ``--output-format json`` line."""
    stripped = line.strip()
    if stripped.startswith("{"):
        try:
            event = json.loads(stripped)
        except ValueError:
            return [(stripped, False)]
        if isinstance(event, dict):
            failed = event.get("is_error") is True or "error" in str(event.get("type") or "").lower()
            return [(value, failed or key == "error") for key in ("result", "message", "error")
                    if isinstance(value := event.get(key), str)]
    return [(stripped, False)]


def _match(line: str, now: float | None, failed: bool = False) -> Cap | None:
    lead = _LEAD.match(line)
    body = line[lead.end():]
    hits = [(pattern.match(body), window) for pattern, window in _PATTERNS]
    if failed or lead.group("error"):
        hits += [(pattern.search(body), window) for pattern, window in _WRAPPED]
    found, default_window = next((hit for hit in hits if hit[0]), (None, ""))
    if found is None:
        return None
    model, window = _model_and_window(found.groupdict().get("what") or "")
    # The reset follows the message; a wrapped error ("... usage_limit_reached") may carry it earlier.
    resets_at, resets = parse_reset(body[found.end():], now=now)
    if resets_at is None and not resets:
        resets_at, resets = parse_reset(body, now=now)
    return Cap(model=model, window=window or default_window, resets_at=resets_at, resets=resets,
               message=" ".join(line.split())[:400])


def _model_and_window(what: str) -> tuple[str, str]:
    window, model = "", []
    for word in what.split():
        lowered = word.lower()
        if lowered in _WINDOWS:
            window = window or _WINDOWS[lowered]
        elif lowered not in _NOISE:
            model.append(word)
    return " ".join(model), window


_RESET = re.compile(r"(?:\bresets\b|\breset(?=\s+(?:at|in|on)\b)|\btry again\b|\bavailable again\b)"
                    r"\s+(?P<how>in|at|on)?\s*(?P<when>[^\n]*)", re.I)
_EPOCH = re.compile(r"^\s*\|\s*(\d{9,13})\b")
_ZONE = re.compile(r"\(([A-Za-z][\w+\-]*(?:/[\w+\-]+)*)\)")
_UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*(w|d|h|m|s)(?:eeks?|ays?|(?:ou)?rs?|in(?:ute)?s?|ec(?:ond)?s?)?\b", re.I)
_SECONDS = {"w": 604800.0, "d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
_MONTH_DAY = re.compile(rf"\b({'|'.join(_MONTHS)})[a-z]*\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}})\b)?", re.I)
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({'|'.join(_MONTHS)})[a-z]*\.?(?:,?\s+(\d{{4}})\b)?", re.I)
_WEEKDAY = re.compile(rf"\b({'|'.join(_DAYS)})[a-z]*\b", re.I)
_CLOCK_12 = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b", re.I)
_CLOCK_24 = re.compile(r"\b(\d{1,2}):(\d{2})\b")


def parse_reset(text: str, *, now: float | None = None) -> tuple[float | None, str]:
    """(epoch seconds, text for people) for the reset a cap message gives; (None, raw words) when unread.

    Reads "resets Nov 23 at 3pm (Europe/London)", "resets 3pm", "resets Mon 9am",
    "try again in 3 days 4 hours", "try again at Nov 23rd, 2026 3:00 PM" and the
    old "...limit reached|1700000000". A time with no zone is the machine's own.
    """
    now = _clock() if now is None else now
    epoch = _EPOCH.match(text)
    if epoch:
        stamp = float(epoch.group(1))
        stamp = stamp / 1000 if stamp > 1e11 else stamp
        return stamp, format_reset(stamp)
    found = _RESET.search(text)
    if found is None:
        return None, ""
    when = found.group("when")
    zone_match = _ZONE.search(when)
    zone = _zone(zone_match.group(1)) if zone_match else None
    # The reset ends where the sentence does; what follows ("Switch to another model...") is advice.
    when = when[:zone_match.start()] if zone_match else re.split(r"\.(?:\s|$)|;|,\s+or\b|\s+to continue\b", when, maxsplit=1)[0]
    raw = " ".join(when.split()).strip(" .,")
    if (found.group("how") or "").lower() == "in":
        seconds = sum(float(n) * _SECONDS[unit.lower()] for n, unit in _UNIT.findall(when))
        return (now + seconds, format_reset(now + seconds)) if seconds > 0 else (None, raw)
    stamp = _absolute(when, zone, now)
    return (stamp, format_reset(stamp, zone)) if stamp is not None else (None, raw)


def _zone(name: str):
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, KeyError):  # an unknown or malformed zone name
        return None


def _absolute(when: str, zone, now: float) -> float | None:
    try:
        stamp = datetime.fromisoformat(when.strip().rstrip(".").replace("Z", "+00:00"))
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=zone) if zone else stamp.astimezone()).timestamp()
    except ValueError:
        pass
    here = datetime.fromtimestamp(now, zone) if zone else datetime.fromtimestamp(now).astimezone()
    hour = minute = None
    clock = _CLOCK_12.search(when)
    if clock:
        hour = int(clock.group(1)) % 12 + (12 if clock.group(3).lower() == "p" else 0)
        minute = int(clock.group(2) or 0)
    elif clock := _CLOCK_24.search(when):
        hour, minute = int(clock.group(1)), int(clock.group(2))
    if hour is not None and not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    month = day = year = None
    if dated := _MONTH_DAY.search(when):
        month, day, year = _MONTHS.index(dated.group(1).lower()) + 1, int(dated.group(2)), dated.group(3)
    elif dated := _DAY_MONTH.search(when):
        month, day, year = _MONTHS.index(dated.group(2).lower()) + 1, int(dated.group(1)), dated.group(3)
    at = {"hour": hour or 0, "minute": minute or 0, "second": 0, "microsecond": 0}
    try:
        if month is not None:
            stamp = here.replace(year=int(year) if year else here.year, month=month, day=day, **at)
            if not year and stamp < here - timedelta(days=1):
                stamp = stamp.replace(year=stamp.year + 1)
            return stamp.timestamp()
        weekday = _WEEKDAY.search(when)
        if weekday:
            ahead = (_DAYS.index(weekday.group(1).lower()) - here.weekday()) % 7
            stamp = (here + timedelta(days=ahead)).replace(**at)
            return (stamp if stamp > here else stamp + timedelta(days=7)).timestamp()
        if hour is None:
            return None
        stamp = here.replace(**at)
        return (stamp if stamp > here else stamp + timedelta(days=1)).timestamp()
    except ValueError:  # 31 Feb and the like
        return None


def format_reset(stamp: float | None, zone=None) -> str:
    """"Nov 23 15:00", in the zone the message named or else the machine's."""
    if stamp is None:
        return ""
    moment = datetime.fromtimestamp(stamp, zone) if zone else datetime.fromtimestamp(stamp).astimezone()
    return f"{moment:%b} {moment.day} {moment:%H:%M}"


def describe(row: dict) -> str:
    """"claude-work-fable hit its Fable limit (resets Nov 23 15:00)" for a cap record or a run's quota event."""
    limit = " ".join(part for part in (row.get("model"), row.get("window")) if part)
    kind = f"its {limit} limit" if limit else "a usage limit"
    subject = row.get("arm") or ", ".join(row.get("keys") or []) or "a model"
    return f"{subject} hit {kind}" + (f" (resets {row['resets']})" if row.get("resets") else "")


# -- what a cap exhausts -----------------------------------------------------------

def cap_keys(arm: str, pools: dict[str, Pool], cap: Cap) -> list[str]:
    """The quota keys a cap on ``arm`` spends, the arm's own key last.

    A cap that names a model spends that model's window in the arm's pool
    ("claude-work:Fable"), which also removes every other arm on that window. A
    cap that names none is the account's ("claude-work"), and removes every arm
    that spends it. The arm's own key is always included, so the arm that
    reported the cap is never asked again whatever its pool declares.
    """
    provider = quota_provider(arm, pools)
    keys: list[str] = []
    if provider:
        pool = pools.get(arm)
        scope = pool.quota_scope if pool is not None else ""
        if not cap.model:
            keys.append(provider)
        elif scope and scope.lower() == cap.model.lower():
            keys.append(f"{provider}:{scope}")
        else:
            keys.append(f"{provider}:{cap.model}")
    keys.append(ARM_KEY + arm)
    return keys


def exhausted_arms(keys: list[str], pools: dict[str, Pool]) -> list[str]:
    """Every arm one of these keys removes, in pool order."""
    wanted = {key.lower() for key in keys}
    return [arm for arm in pools if wanted & {key.lower() for key in gate_keys(arm, pools)}]


def mark(quota: dict, keys: list[str]) -> None:
    """Set these keys ``critical`` in a quota mapping, in place; a key that only differs in case is reused.

    A run's units share one mapping across threads; every write goes through
    here, under one lock, so two caps met at once cannot trip over each other.
    """
    with _LOCK:
        by_lower = {str(key).lower(): key for key in quota}
        for key in keys:
            quota[by_lower.get(key.lower(), key)] = "critical"


# -- the record --------------------------------------------------------------------

def caps_path() -> Path:
    return state_dir() / "model-caps.json"


def _stored_caps() -> list[dict]:
    try:
        rows = json.loads(caps_path().read_text(encoding="utf-8")).get("caps", [])
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("until"), (int, float))
            and isinstance(row.get("keys"), list)
            and all(isinstance(key, str) for key in row["keys"])]


def _write_caps(rows: list[dict], now: float) -> None:
    """Every replacement under the state lock drops windows that have reset."""
    live = [row for row in rows if row["until"] > now]
    atomic_write(caps_path(), json.dumps({"caps": live}, indent=2) + "\n")


def _portable(key: str) -> bool:
    """Whether a key means the same thing in every session.

    Inside a claude-work session the host arm ``claude`` spends the second
    account, so "the claude arm is capped" must neither leave such a session
    nor be believed inside one.
    """
    return not (key == ARM_KEY + VETO_TARGET and in_claude_work_session())


def record_cap(arm: str, pools: dict[str, Pool], cap: Cap, *, source: str = "", now: float | None = None) -> dict:
    """Remember a cap until it resets and return its record (``keys`` are what it spends).

    A newer record for the same arm replaces the older one. Writing is best
    effort: a state dir that cannot be written loses the memory, never the run.
    """
    now = _clock() if now is None else now
    keys = cap_keys(arm, pools, cap)
    fallback = RATE_SECONDS if cap.window == "rate" else DEFAULT_SECONDS
    until = cap.resets_at if cap.resets_at is not None and cap.resets_at > now else now + (
        fallback if cap.resets_at is None else 60.0)
    row = {"arm": arm, "keys": keys, "model": cap.model, "window": cap.window, "resets": cap.resets,
           "resets_at": cap.resets_at, "until": until, "message": cap.message, "source": source, "at": now}
    kept = {**row, "keys": [key for key in keys if _portable(key)]}
    try:
        with state_lock(state_dir()), _LOCK:
            rows = [old for old in _stored_caps() if old.get("arm") != arm] + [kept]
            _write_caps(rows, now)
    except OSError:
        pass  # Best effort even when the sidecar itself cannot be opened.
    return row


def clear_caps(target: str | None = None) -> list[dict]:
    """Forget route's own records (all, or those naming this arm or key); the ones removed.

    For when the detector was wrong or credit was bought before the reset.
    claude-swarm's records are its own and are not touched.
    """
    with state_lock(state_dir()), _LOCK:
        now = _clock()
        rows = _stored_caps()
        gone = [row for row in rows if row["until"] > now
                and (target is None or row.get("arm") == target or target in row["keys"])]
        if gone or any(row["until"] <= now for row in rows):
            _write_caps([row for row in rows if row not in gone], now)
    return gone


#: claude-swarm (``~/dev/oss/claude-work/bin/claude-swarm``) records a limit one of its tasks
#: hit as ``<state>/quota/<account>.cool.json``: ``{"<model alias>" | "*": <epoch until>}``.
SWARM_WORK_KEYCHAIN = "claude-work-oauth"


def _swarm_accounts() -> dict[str, str]:
    """{claude-swarm account: the quota pool it spends}, for the accounts route has a pool for.

    Only the account on the claude-work login is mapped: it is the one whose
    pool name route knows. With no readable config that is claude-swarm's
    default account, ``work``.
    """
    path = Path(os.environ.get("CLAUDE_SWARM_CONFIG") or Path.home() / ".config" / "claude-swarm" / "accounts.json")
    try:
        accounts = json.loads(path.read_text(encoding="utf-8")).get("accounts")
    except (OSError, ValueError, AttributeError):
        return {"work": WORK_ACCOUNT}
    return {str(row["name"]): WORK_ACCOUNT for row in (accounts if isinstance(accounts, list) else [])
            if isinstance(row, dict) and row.get("name") and row.get("keychain") == SWARM_WORK_KEYCHAIN}


def swarm_caps(now: float | None = None) -> list[dict]:
    """The limits claude-swarm has seen its accounts hit and that have not reset, as cap records."""
    now = _clock() if now is None else now
    state = Path(os.environ.get("CLAUDE_SWARM_STATE") or Path.home() / ".local" / "state" / "claude-swarm")
    rows = []
    for account, provider in _swarm_accounts().items():
        try:
            cooling = json.loads((state / "quota" / f"{account}.cool.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(cooling, dict):
            continue
        for alias, until in cooling.items():
            if isinstance(until, bool) or not isinstance(until, (int, float)) or until <= now:
                continue
            model = "" if alias == "*" else str(alias).capitalize()
            rows.append({"arm": None, "keys": [f"{provider}:{model}" if model else provider], "model": model,
                         "window": "", "resets": format_reset(until), "resets_at": float(until),
                         "until": float(until), "message": "", "source": f"claude-swarm:{account}", "at": None})
    return rows


def active_caps(now: float | None = None) -> list[dict]:
    """Every cap that has not reset: route's own records, then claude-swarm's."""
    now = _clock() if now is None else now
    return [row for row in _stored_caps() if row["until"] > now] + swarm_caps(now)


def standing_cap(arm: str, pools: dict[str, Pool], *, source: str = "", now: float | None = None) -> dict | None:
    """The live record that takes ``arm`` out, if there is one; only records whose source starts with ``source``.

    A swarm asks this, for its own records, before starting a unit: the units
    queued behind the one that met the cap are not sent to ask again.
    """
    rows = [row for row in active_caps(now) if str(row.get("source") or "").startswith(source)]
    if not rows:
        return None
    keys = {key.lower() for key in gate_keys(arm, pools) if _portable(key)}
    return next((row for row in rows if keys & {key.lower() for key in row["keys"]}), None)


def apply_caps(quota: dict, now: float | None = None) -> list[dict]:
    """Lay the live caps over a quota mapping as ``critical``; the records applied."""
    rows = active_caps(now)
    for row in rows:
        mark(quota, [key for key in row["keys"] if _portable(key)])
    return rows
