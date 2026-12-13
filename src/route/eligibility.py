"""Vetoes (step 2) and quota gating (steps 3-4).

Vetoes are hard gates, not scores: any veto short-circuits to ``claude``
regardless of quota or complexity. Quota gates *availability* — an arm whose
pool reports ``critical`` headroom is REMOVED from eligibility, never merely
penalised. The bandit decides quality among what survives.

Sensitive data (SPEC-ship section 1) is also an eligibility-stage veto, but
a different shape: remote third-party pools (``codex``, ``kimi``, ``free``,
``deepseek``) are removed, while ``claude`` AND the local arms survive —
local is the only arm where sensitive data is safe by construction, and it is
PREFERRED at selection. If nothing survives, ``gate`` raises rather than
falling back to a remote arm.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from dataclasses import dataclass, field, replace

from .pools import DEEPSEEK_SKILL, Pool
from .shapes import FALLBACK_SHAPE
from .surplus import parse_pace, parse_weekly

#: The pool every veto short-circuits to.
VETO_TARGET = "claude"

#: dataClass values: ``open`` (default) or ``sensitive`` (SPEC-ship section 1).
DATA_OPEN = "open"
DATA_SENSITIVE = "sensitive"


#: Set by claude-work sessions. Inside one, the ``claude`` binary spends the
#: second subscription, so the host arm is gated on that pool, and the shared
#: quota cache (owned by the host account's sessions) is read but never written.
CLAUDE_WORK_ACCOUNT = "CLAUDE_WORK_ACCOUNT"
#: The quotamax pool the second account spends; also the ``account`` tag a
#: claude-work session stamps on its own live ``quotamax agent`` payload.
WORK_ACCOUNT = "claude-work"


def in_claude_work_session() -> bool:
    """True inside a claude-work worker: its quota is the second account's."""
    return os.environ.get(CLAUDE_WORK_ACCOUNT) == "1"


class PlanningError(ValueError):
    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


class SensitiveRoutingError(Exception):
    """A sensitive task has no eligible arm.

    Raised instead of falling back: silently routing sensitive work to a
    remote arm is the exact failure the flag exists to prevent.
    """


@dataclass(frozen=True)
class Veto:
    name: str
    reason: str
    target: str = VETO_TARGET


_NEEDS_CONTEXT_RE = re.compile(
    r"\b(this (conversation|chat|thread)|as (we )?discussed|the above|"
    r"what we were (doing|working on)|earlier in this)\b",
    re.IGNORECASE,
)
_CROSS_REPO_RE = re.compile(
    r"\b(cross[- ]repo|multi[- ]repo|across (repos|repositories|directories|projects)|"
    r"multiple (repos|repositories|directories)|several (repos|directories))\b",
    re.IGNORECASE,
)
# Only credential patterns affect routing. Topic words are informational in the plan.
_CREDENTIAL_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"\bgh[pousr]_[A-Za-z0-9]{30,}|"
    r"\bxox[abprs]-[A-Za-z0-9-]{10,}|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}|"
    r"\b[\w-]*(?:password|passwd|secret|token|api[_-]?key|credential)s?"
    r"(?:\s*=\s*[\"']?|\s*:\s*[\"'])(?=[^\s\"']{12,})(?=[^\s\"']*\d)[^\s\"']+",
    re.IGNORECASE,
)
_NO_ACCEPTANCE_RE = re.compile(
    r"\b(no (clear )?(acceptance|way to verify)|can'?t (be )?verif|unverifiable)\b",
    re.IGNORECASE,
)


def probably_private(text: str) -> bool:
    """Check for pasted credentials. A miss never proves the task is public."""
    return bool(_CREDENTIAL_RE.search(text or ""))


def detect_veto(
    text: str,
    *,
    shape: str | None = None,
    pool_pin: str | None = None,
    private: bool = False,
    no_acceptance: bool = False,
    needs_context: bool = False,
    cross_repo: bool = False,
    skip_private: bool = False,
    trust_open: bool = False,
) -> Veto | None:
    """Evaluate hard gates before anything else. First veto wins.

    A pin that passed the gate's safety check beats inferred cues.
    ``skip_private`` suppresses the private-data safety net when the caller
    handles sensitivity itself (the sensitive dataClass), so later vetoes —
    e.g. orchestration — still surface. ``trust_open`` (the user's ``--open``)
    skips only the content regex; an explicit ``private`` flag still vetoes.
    """
    if pool_pin:
        return Veto("user-pin", f"user pinned pool '{pool_pin}'", target=pool_pin)
    if needs_context or _NEEDS_CONTEXT_RE.search(text):
        return Veto("needs-context", "needs this conversation's context — no other pool has it")
    if cross_repo or _CROSS_REPO_RE.search(text):
        return Veto("cross-repo", "cross-repo / multi-directory orchestration — remote pools are dir-sandboxed")
    if not skip_private and (private or (not trust_open and probably_private(text))):
        return Veto("private-data", "private data must not leave the machine")
    if no_acceptance or _NO_ACCEPTANCE_RE.search(text):
        return Veto("no-acceptance", "no clear acceptance check — can't verify a hand-off")
    if shape == FALLBACK_SHAPE:
        return Veto("orchestration", "orchestration never routes away")
    return None


def probe_health(url: str, timeout: float = 1.0) -> bool:
    """GET a health endpoint with a short timeout. True only on a 2xx.

    Fail-safe by contract: any error — connection refused, timeout, DNS,
    malformed URL — means unreachable, and unreachable is never an error.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            return 200 <= resp.status < 300
    except (OSError, ValueError):
        return False


@functools.lru_cache(maxsize=None)
def subcommand_available(spec: str) -> bool:
    """True when ``<tool> --help`` lists ``<tool> <subcommand>`` (e.g. "local-llm agent").

    Fail-safe: a missing tool or a help failure means unavailable.
    """
    tool = spec.split()[0]
    try:
        proc = subprocess.run([tool, "--help"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return spec in (proc.stdout + proc.stderr)


PRECHECK_TIMEOUT = 20.0


def precheck_passes(command: str, cwd: str | None = None, timeout: float = PRECHECK_TIMEOUT) -> bool:
    """True when a pool's ``precheck`` command exits 0 in the task's directory.

    Fail-closed: a missing tool, a malformed command, a timeout or any
    non-zero exit means the arm may not take this task. Run without a shell,
    so the command is one program and its arguments, nothing more.
    """
    try:
        argv = shlex.split(command)
        if not argv:
            return False
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def pool_ready(pool: Pool) -> bool:
    """Check the live prerequisites of a candidate before promoting it."""
    return ((not pool.health_url or probe_health(pool.health_url))
            and (not pool.requires_subcommand or subcommand_available(pool.requires_subcommand))
            and (not pool.precheck or precheck_passes(pool.precheck)))


def eligible_for(shape: str, pools: dict[str, Pool]) -> list[str]:
    """Step 3: arms that accept this shape at all, registry order.

    An arm with a ``health_url`` (the free-llm proxy) is eligible only while
    the endpoint answers — an unreachable proxy simply removes the arm. An arm
    with ``requires_subcommand`` is removed while that subcommand is missing.
    An arm with a ``precheck`` is removed unless that command passes in the
    current directory, which is where the task will run.
    """
    return [name for name, pool in pools.items() if pool.accepts(shape) and pool_ready(pool)]


def _bucket(percent_used: float) -> str:
    return 'critical' if percent_used >= 95 else 'low' if percent_used >= 80 else 'ok'


def parse_quota(payload: dict | list) -> dict[str, str]:
    """Normalise quotamax JSON to {pool: headroom}.

    Accepts {"codex": "ok"}, {"codex": {"headroom": "ok"}}, or either nested
    under a "pools" key. Headroom values: ok | low | critical.
    """
    if isinstance(payload, list):
        out = {}
        for provider in payload:
            if not isinstance(provider, dict) or not provider.get('ok'):
                continue
            # A limit with a ``scope`` is one model's window (claude-work's
            # Fable week). It gates "<id>:<scope>" only, so a spent Fable week
            # leaves the account's other arms eligible.
            percents: dict[str, list[float]] = {}
            for limit in provider.get('limits', []):
                reset = limit.get('resetsAt')
                try:
                    if reset and datetime.fromisoformat(reset.replace('Z', '+00:00')) <= datetime.now(timezone.utc):
                        continue
                except (ValueError, TypeError):
                    continue
                percent = limit.get('percent')
                if isinstance(percent, (int, float)) and provider.get('id'):
                    key = f"{provider['id']}:{limit['scope']}" if limit.get('scope') else provider['id']
                    percents.setdefault(key, []).append(percent)
            for key, values in percents.items():
                out[key] = _bucket(max(values))
        return out
    if isinstance(payload, dict) and 'headroom' in payload:
        if not payload.get('ok'):
            return {}
        # The agent view describes whichever account ran it: the host's unless tagged.
        account = payload.get('account') or 'claude'
        out = {account: str(payload['headroom']).lower()}
        for window in payload.get('scoped') or []:
            if isinstance(window, dict) and window.get('label') and isinstance(window.get('percentUsed'), (int, float)):
                out[f"{account}:{window['label']}"] = _bucket(window['percentUsed'])
        return out
    data = payload.get("pools", payload) if isinstance(payload, dict) else {}
    out: dict[str, str] = {}
    for pool, value in data.items():
        if pool in ("backstop", "pace", "advice"):
            continue  # structured metadata, never a pool's headroom
        if isinstance(value, dict):
            value = value.get("headroom", value.get("status", "ok"))
        out[str(pool)] = str(value).lower()
    return out


def parse_parallelism(*payloads) -> dict[str, int]:
    """Keep advice with the account or provider that actually supplied it."""
    limits = {}

    def add(key, row):
        if not isinstance(row, dict) or row.get("ok") is False:
            return
        advice = row.get("advice")
        value = advice.get("parallelism") if isinstance(advice, dict) else None
        if isinstance(key, str) and key and type(value) is int and value > 0:
            limits[key] = value

    for payload in payloads:
        if isinstance(payload, list):
            for provider in payload:
                if isinstance(provider, dict) and provider.get("ok"):
                    add(provider.get("id"), provider)
        elif isinstance(payload, dict):
            if payload.get("ok"):
                add(payload.get("account") or "claude", payload)
            pools = payload.get("pools", payload)
            if isinstance(pools, dict):
                for key, row in pools.items():
                    add(key, row)
    return limits


def quotamax_available(cmd: tuple[str, ...] = ("quotamax", "agent", "--json")) -> bool:
    """Can the quota probe run at all? Fail-open is allowed, silent is not."""
    return shutil.which(cmd[0]) is not None


class QuotaSnapshot(dict):
    """Headroom mapping, with capacity and weekly pace retained from the same probes.

    ``caps`` are the usage caps models have reported and that have not reset
    (see ``caps``); their keys are already ``critical`` in the mapping.
    """

    def __init__(self, headroom: dict[str, str], weekly: dict[str, dict], *,
                 parallelism: dict[str, int] | None = None, pace: dict[str, dict] | None = None):
        super().__init__(headroom)
        self.weekly = weekly
        self.parallelism = parallelism or {}
        self.pace = pace or {}
        self.caps: list[dict] = []


QUOTA_CACHE_SECONDS = 300


def _cached_quota_payloads(timeout: float, *, cache_result: bool = True):
    """quotamax payloads, cached for QUOTA_CACHE_SECONDS under the state dir.

    `quotamax agent` rescans transcripts and can take well over 5 s; when the probe
    timed out the router silently lost all quota awareness (no gating, no surplus or
    pressure adjustment). A five-minute cache keeps routing fast and quota-aware.
    Only successful probes are cached, and never by a claude-work session: its
    ``quotamax agent`` view is the second account's, which would poison the host's.
    For the same reason a live probe taken inside such a session is tagged with
    the account it describes: the cached view (written by the host) still parses
    as ``claude``, while the live one parses as ``claude-work`` so the host arm,
    which spends that account, is gated on what was actually observed.
    """
    from .storage import state_dir

    cache = state_dir() / "quota-cache.json"
    try:
        cached = json.loads(cache.read_text())
        if time.time() - float(cached.get("at", 0)) < QUOTA_CACHE_SECONDS:
            return cached["payloads"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    with ThreadPoolExecutor(max_workers=2) as pool:
        payloads = list(pool.map(lambda c: _run_json(c, timeout),
            [("quotamax", "agent", "--json"), ("quotamax", "providers", "--json")]))
    if in_claude_work_session() and isinstance(payloads[0], dict):
        payloads[0] = {**payloads[0], "account": WORK_ACCOUNT}
    if cache_result and not in_claude_work_session() and payloads and payloads[0] is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"at": time.time(), "payloads": payloads}))
        except OSError:
            pass
    return payloads


def fetch_quota(cmd: tuple[str, ...] = ("quotamax", "agent", "--json"), timeout: float = 15.0,
                *, cache_result: bool = True) -> dict[str, str]:
    """Live quota from quotamax. Fail-open: any error means no quota data.

    The deepseek backstop is the exception to fail-open: it costs real money
    on every call, so unless its balance is positively confirmed OK it is
    gated out — see ``deepseek_headroom``.
    """
    if cmd == ("quotamax", "agent", "--json"):
        payloads = (_cached_quota_payloads(timeout) if cache_result else
                    _cached_quota_payloads(timeout, cache_result=False))
        quota = {key: value for payload in payloads if payload is not None
                 for key, value in parse_quota(payload).items()}
        if "deepseek" not in quota:
            quota["deepseek"] = deepseek_headroom(payloads[0], timeout=min(timeout, 2.0))
        snapshot = QuotaSnapshot(quota, parse_weekly(*payloads),
                                 parallelism=parse_parallelism(*payloads), pace=parse_pace(payloads[0]))
        # quotamax reads percentages; a model that has said "you've hit your limit" is spent
        # whatever the percentage says (or when quotamax reports no window for it at all).
        from .caps import apply_caps

        snapshot.caps = apply_caps(snapshot)
        return snapshot
    return _fetch_quota(cmd, timeout)


def deepseek_headroom(payload, *, timeout: float = 2.0, runner=subprocess.run) -> str:
    """DeepSeek backstop headroom: 'ok' or 'critical' — never merely 'low'.

    quotamax exposes ``backstop: {provider, available, balanceUsd, low}``;
    unavailable credit or a balance below the floor means INELIGIBLE. When
    quotamax predates the backstop field, fall back to the skill's own
    ``balance --json``: exit 0 means eligible; below floor (3), error (1),
    timeout, or a missing skill all mean not — the arm spends real money,
    so an unconfirmable balance is a 'no'.
    """
    backstop = payload.get("backstop") if isinstance(payload, dict) else None
    if isinstance(backstop, dict):
        available = bool(backstop.get("available", True))
        low = bool(backstop.get("low", False))
        return "ok" if available and not low else "critical"
    try:
        proc = runner([DEEPSEEK_SKILL, "balance", "--json"],
                      capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return "critical"
    return "ok" if proc.returncode == 0 else "critical"


def _run_json(cmd: tuple[str, ...], timeout: float):
    """Run a command and parse its stdout as JSON; None on any failure."""
    try:
        proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # quotamax intentionally exits nonzero for constrained/critical headroom.
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return None


def _fetch_quota(cmd: tuple[str, ...], timeout: float) -> dict[str, str]:
    payload = _run_json(cmd, timeout)
    return parse_quota(payload) if payload is not None else {}


#: arm -> quotamax provider id. Local arms have no quota and no entry.
#: ``deepseek`` is the pay-as-you-go backstop: its "quota" is the credit
#: balance reported via quotamax's ``backstop`` block (or the skill's own
#: ``balance --json`` when quotamax predates it), folded into a headroom
#: value by ``deepseek_headroom``.
QUOTA_PROVIDER: dict[str, str] = {"claude": "claude", "codex": "codex", "kimi": "kimi", "deepseek": "deepseek"}


def quota_provider(arm: str, pools: dict[str, Pool] | None = None) -> str | None:
    """The quotamax pool an arm spends: its pools.toml ``quota_provider``, else the built-in map.

    Inside a claude-work session the host arm ``claude`` IS the second account,
    so it is gated on ``claude-work`` rather than on the host account it never spends.
    """
    if arm == VETO_TARGET and in_claude_work_session():
        return WORK_ACCOUNT
    pool = (pools or {}).get(arm)
    if pool is not None and pool.quota_provider is not None:
        return pool.quota_provider or None
    return QUOTA_PROVIDER.get(arm)


def quota_keys(arm: str, pools: dict[str, Pool] | None = None) -> list[str]:
    """Every quota key that can remove an arm: its pool, plus its model window if it has one."""
    provider = quota_provider(arm, pools)
    if provider is None:
        return []
    pool = (pools or {}).get(arm)
    scope = pool.quota_scope if pool is not None else ""
    return [provider, f"{provider}:{scope}"] if scope else [provider]


#: Prefix of the quota key that removes one arm by name: an arm that reported a usage
#: cap is spent whether or not its pool declares the window the cap belongs to.
ARM_KEY = "arm:"


def gate_keys(arm: str, pools: dict[str, Pool] | None = None) -> list[str]:
    """Every key whose ``critical`` removes the arm: its quota keys, then the arm's own cap key."""
    return quota_keys(arm, pools) + [ARM_KEY + arm]


def parse_usage(agent, providers) -> dict[str, dict[str, float]]:
    """Raw percentages, {provider: {limit_label: percent}}, from both quotamax views.

    ``parse_quota`` buckets usage into ok/low/critical for gating; this keeps
    the numbers so a dispatch can be costed as before/after deltas.
    """
    out: dict[str, dict[str, float]] = {}
    if isinstance(agent, dict) and agent.get("ok"):
        claude = {}
        for label in ("session", "weekly"):
            window = agent.get(label)
            if isinstance(window, dict) and isinstance(window.get("percentUsed"), (int, float)):
                claude[label] = float(window["percentUsed"])
        if claude:
            out["claude"] = claude
    if isinstance(providers, list):
        for provider in providers:
            if not isinstance(provider, dict) or not provider.get("ok") or not provider.get("id"):
                continue
            limits = {
                str(limit.get("label", "limit")): float(limit["percent"])
                for limit in provider.get("limits", [])
                if isinstance(limit, dict) and isinstance(limit.get("percent"), (int, float))
            }
            if limits:
                out[str(provider["id"])] = limits
    return out


def fetch_usage(timeout: float = 5.0) -> dict[str, dict[str, float]]:
    """Live usage percentages from quotamax. Fail-open: {} when unavailable."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        agent, providers = pool.map(
            lambda c: _run_json(c, timeout),
            [("quotamax", "agent", "--json"), ("quotamax", "providers", "--json")],
        )
    return parse_usage(agent, providers)


def apply_quota(
    eligible: list[str],
    quota: dict[str, str],
    *,
    quota_pool: dict[str, str | list[str] | None] | None = None,
) -> list[str]:
    """Step 4: remove arms whose pool (or model window) reports critical headroom.

    ``quota_pool`` maps arm -> quotamax pool name, or a list of keys (pool
    plus model window, from ``quota_keys``); arms mapped to None (local
    models) have no quota and always survive.
    """
    mapping = quota_pool or QUOTA_PROVIDER
    out = []
    for arm in eligible:
        keys = mapping.get(arm)
        keys = [keys] if isinstance(keys, str) else (keys or [])
        if any(quota.get(key) == "critical" for key in keys):
            continue
        out.append(arm)
    return out


@dataclass
class GateResult:
    """The survivors of steps 2-4, plus why."""

    veto: Veto | None
    eligible: list[str]
    removed_by_quota: list[str] = field(default_factory=list)
    data_class: str = DATA_OPEN
    removed_by_sensitivity: list[str] = field(default_factory=list)
    removed_by_cost: list[str] = field(default_factory=list)
    pin_warnings: dict[str, str] = field(default_factory=dict)


def apply_backstop(eligible: list[str], pools: dict[str, Pool]) -> list[str]:
    """Metered arms are a fallback only, after all other availability gates."""
    if any(pools[arm].cost in ("included", "free", "local") for arm in eligible):
        return [arm for arm in eligible if pools[arm].cost != "paid"]
    return list(eligible)


def is_remote(arm: str, pools: dict[str, Pool], host: str) -> bool:
    return arm != host and pools[arm].remote


def sensitive_veto(
    eligible: list[str], pools: dict[str, Pool], *, host: str = VETO_TARGET
) -> tuple[list[str], list[str]]:
    """The sensitive-data gate, applied at the ELIGIBILITY stage.

    Remote third-party pools (``codex``, ``kimi``, ``free``, ``deepseek``)
    are REMOVED — a veto, not a score. ``claude`` stays (the task is already
    there) and local arms stay: they are the only arms where sensitive data
    is safe by construction, because it physically never leaves the machine.
    """
    survivors = [a for a in eligible if not is_remote(a, pools, host)]
    removed = [a for a in eligible if a not in survivors]
    return survivors, removed


def check_pin(pin: str, pools: dict[str, Pool], *, host: str, private: bool = False,
              sensitive: bool = False, needs_context: bool = False, private_cue: bool = False,
              quota: dict[str, str] | None = None) -> dict[str, str]:
    """Refuse unsafe remote pins. Return marker -> warning for permitted overrides."""
    if pin not in pools:
        raise PlanningError(f"unknown pinned pool: {pin}")
    if not is_remote(pin, pools, host):
        return {}
    for active, flag in ((private, "--private"), (sensitive, "--sensitive"),
                         (needs_context, "--needs-context")):
        if active:
            source = " (flag or sensitive.toml)" if flag == "--sensitive" else ""
            raise PlanningError(
                f"cannot pin remote pool '{pin}' with {flag}{source}. Pin the host ({host}) or a local pool, "
                "or drop the flag if it was wrong.", 2)
    warnings = {}
    if private_cue:
        warnings["pin-over-private-cue"] = f"pin to '{pin}' overrides a private content cue (possible credential)"
    if quota and any(quota.get(key) == "critical" for key in gate_keys(pin, pools)):
        warnings["pin-at-critical"] = f"pinned pool '{pin}' is at critical quota"
    return warnings


def gate(
    text: str,
    shape: str,
    pools: dict[str, Pool],
    *,
    quota: dict[str, str] | None = None,
    pool_pin: str | None = None,
    private: bool = False,
    sensitive: bool = False,
    private_cue: bool | None = None,
    no_acceptance: bool = False,
    needs_context: bool = False,
    cross_repo: bool = False,
    host: str = VETO_TARGET,
    open_data: bool = False,
) -> GateResult:
    """Steps 2-4 in order: veto, eligibility, quota.

    When ``sensitive`` (an explicit signal only — see ``sensitive.py``), the
    private-data content regex is subsumed: instead of pinning the task to
    ``claude``, remote third-party arms are vetoed at the eligibility stage
    and local arms are kept, so sensitive work can prefer the machine it is
    already on. If that leaves nothing, raise — never fall back to remote.
    """
    if host not in pools:
        raise ValueError(f"unknown host pool: {host}")
    warnings = {}
    if pool_pin:
        cue = probably_private(text) if private_cue is None else private_cue
        warnings = check_pin(pool_pin, pools, host=host, private=private, sensitive=sensitive,
                             needs_context=needs_context, quota=quota, private_cue=cue and not open_data)
    # Only the content guess can be overridden by a pin. Keep its usual data class.
    sensitive = sensitive or bool(private_cue)
    veto = detect_veto(
        text,
        shape=shape,
        pool_pin=pool_pin,
        private=private,
        no_acceptance=no_acceptance,
        needs_context=needs_context,
        cross_repo=cross_repo,
        # The sensitive dataClass handles private data better than the regex
        # safety net (keep claude AND local-*, prefer local), so it subsumes
        # the private-data veto — later vetoes still apply.
        skip_private=sensitive,
        # --open clears a credential match on public examples.
        trust_open=open_data,
    )
    if veto is not None:
        if veto.name != "user-pin":
            veto = replace(veto, target=host)
        return GateResult(
            veto=veto,
            eligible=[veto.target],
            data_class=DATA_SENSITIVE if sensitive else DATA_OPEN,
            pin_warnings=warnings,
        )
    eligible = eligible_for(shape, pools)
    removed_sensitive: list[str] = []
    if sensitive:
        eligible, removed_sensitive = sensitive_veto(eligible, pools, host=host)
    if quota:
        survivors = apply_quota(eligible, quota, quota_pool={arm: gate_keys(arm, pools) for arm in eligible})
        removed = [a for a in eligible if a not in survivors]
        eligible = survivors
    else:
        removed = []
    survivors = apply_backstop(eligible, pools)
    removed_cost = [arm for arm in eligible if arm not in survivors]
    eligible = survivors
    if not eligible:
        if sensitive:
            raise SensitiveRoutingError(
                "sensitive task has no eligible arm: remote arms "
                f"{removed_sensitive or '[]'} are vetoed for sensitive data, "
                f"quota removed {removed or '[]'}, and no local arm accepts "
                f"'{shape}'. Refusing to fall back to a remote arm — that is "
                "the failure the sensitive flag exists to prevent."
            )
        # Nobody can take it — stay here rather than route into the void.
        return GateResult(veto=Veto("no-survivors", "no eligible arm survived quota gating", target=host), eligible=[host])
    return GateResult(
        veto=None,
        eligible=eligible,
        removed_by_quota=removed,
        data_class=DATA_SENSITIVE if sensitive else DATA_OPEN,
        removed_by_sensitivity=removed_sensitive,
        removed_by_cost=removed_cost,
    )
