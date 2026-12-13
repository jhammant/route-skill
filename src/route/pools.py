"""Arm registry — config-driven so a new model is a config entry, not code.

Shipped arms: ``claude``, ``codex``, ``kimi``, ``deepseek``, ``local-batch``,
``local-agent``, ``free``. Users override or extend via ``~/.config/route/pools.toml``; each arm
declares the shapes it accepts, whether it needs a repo, whether it is remote,
its cost class, and its pinned model identity (model + quant + version — a
``qwen3.6-27b`` at 4-bit and at bf16 must never merge into one arm).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from .shapes import SHAPES
from .storage import config_dir

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

#: Fallback order for escalation — later is stronger.
STRENGTH_ORDER: tuple[str, ...] = ("free", "local-batch", "local-agent", "kimi", "deepseek", "codex", "claude")

_CODING = tuple(s for s in SHAPES if s.startswith("coding:"))
_BATCH = tuple(s for s in SHAPES if s.startswith("batch:"))

#: free-llm-skill: a local OpenAI-compatible proxy pooling hosted free tiers.
FREE_LLM_ENDPOINT = "http://127.0.0.1:8080/v1"
FREE_LLM_HEALTH = "http://127.0.0.1:8080/healthz"

#: What ``codex exec`` runs when ``~/.codex/config.toml`` does not say.
#: GPT-6 Astra (released 2026-09-03) is the ChatGPT-subscription default
#: and leads on long-horizon terminal work (Terminal-Bench 4.0: 57.7 vs
#: Fable 5.1 at 55.8) while tying or trailing on single-shot coding.
CODEX_DEFAULT_MODEL = "gpt-6-astra"

#: The Claude Code skill wrapping DeepSeek's pay-as-you-go API — the
#: backstop arm: when Claude/Codex/Kimi quota is gone, work still has
#: somewhere to go, but it costs real money, so it never leads.
DEEPSEEK_SKILL = str(Path.home() / ".claude" / "skills" / "deepseek" / "scripts" / "deepseek")


def _codex_settings(config_path: str | Path | None = None) -> tuple[Model, str]:
    """The model ``codex exec`` will actually use — read, not assumed.

    ``codex exec`` inherits ``model`` from ``$CODEX_HOME/config.toml``
    (``~/.codex`` by default). The arm's pinned identity must match what
    ran, or counts learned under one model silently merge into the next
    (a ``gpt-5.6-sol`` posterior is not evidence about ``gpt-6-astra``).
    Any read or parse failure falls back to ``CODEX_DEFAULT_MODEL``.
    """
    if config_path is None:
        home = os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
        config_path = Path(home) / "config.toml"
    try:
        raw = tomllib.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    name, effort = raw.get("model"), raw.get("model_reasoning_effort")
    return (Model(name.strip() if isinstance(name, str) and name.strip() else CODEX_DEFAULT_MODEL),
            effort.strip() if isinstance(effort, str) and effort.strip() else "default")


def codex_model(config_path: str | Path | None = None) -> Model:
    return _codex_settings(config_path)[0]


@dataclass(frozen=True)
class Model:
    """Pinned model identity: name + quant + version, never just a name."""

    name: str
    quant: str = ""
    version: str = ""

    def ident(self) -> str:
        if not self.name.strip() or self.name == "unknown":
            return "unknown"
        # Reserve the middle field for quantisation. A quant and a version
        # with the same spelling must never describe the same model.
        parts = [self.name]
        if self.quant:
            parts.extend((self.quant, self.version))
        elif self.version:
            parts.append(self.version)
        ident = "@".join(parts)
        if (all("@" not in p for p in parts) and not ident.endswith(":rewards")
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+:@-]{0,127}", ident)):
            return ident
        # Avoid folding two paths or aliases into one federation-safe label.
        return "model-" + hashlib.sha256(repr(parts).encode()).hexdigest()


@dataclass(frozen=True)
class Pool:
    name: str
    shapes: tuple[str, ...]
    needs_repo: bool = False
    remote: bool = False
    cost: str = "included"  # included | paid | local | free
    strength: int = 0
    dispatch: str = ""  # command template for REAL work; {task} is substituted
    #: Separate command for ``batch:*`` shapes when one tool splits by shape
    #: family (deepseek: `code` for coding, `ask` for batch). The task goes
    #: on STDIN, never argv — a batch prompt can be far too long for argv.
    batch_dispatch: str = ""
    #: Single-prompt command used by `route benchmark`. Distinct from
    #: dispatch because real-work commands often take a file and a template
    #: (local-llm batch) and cannot answer a bare prompt. Empty means the
    #: pool cannot be benchmarked by shelling out.
    probe: str = ""
    #: OpenAI-compatible base URL for a local server (LM Studio, Ollama,
    #: free-llm). When set, ``--endpoint <value>`` is appended to dispatch
    #: and probe, so one tool can back several arms (local-batch-lmstudio
    #: vs local-batch-ollama) and the bandit learns which backend wins.
    endpoint: str = ""
    #: Health URL probed before the arm is eligible (the free-llm proxy's
    #: /healthz). Empty means always considered; unreachable means simply
    #: not eligible, never an error.
    health_url: str = ""
    #: ``"<tool> <subcommand>"`` that must appear in ``<tool> --help`` for the
    #: arm to be eligible; a missing subcommand removes the arm.
    requires_subcommand: str = ""
    #: Command run in the task's directory before the arm is eligible. A
    #: non-zero exit, a missing tool or a timeout removes the arm, so it fails
    #: closed. For arms that can only take some projects: a remote build
    #: cluster asks "may this repo be sent there, and can it be built there?"
    #: (``hrun check . --quiet``). Never part of dispatch: it must be quick
    #: and must not change anything.
    precheck: str = ""
    model: Model = field(default_factory=lambda: Model(name="unknown"))
    #: Server-authoritative fan-out limit (Kimi's /usages parallel.limit is
    #: 30 on ADVANCED). A swarm is a property of DISPATCH, never a separate
    #: arm — the bandit picks the pool, the concurrency planner picks n.
    parallel_limit: int = 1
    #: quotamax pool this arm spends. None means the built-in mapping by arm
    #: name (``eligibility.QUOTA_PROVIDER``); "" means untracked. Several arms
    #: can share one pool: claude-work and claude-work-fable both spend the
    #: second Claude subscription.
    quota_provider: str | None = None
    #: A per-model window inside that pool ("Fable"). The arm is also gated on
    #: it, so a spent Fable week removes the Fable arm and leaves the Opus one.
    quota_scope: str = ""
    #: Borrow another arm's rule-table priors where the table doesn't name this
    #: one. A new Claude-account arm starts where ``claude`` does, not at
    #: Beta(unfavoured), and evidence moves it from there.
    prior_like: str = ""
    #: The dispatch is the Claude Code CLI (``claude``/``claude-work``), so it
    #: can resume a forked parent session and take a per-swarm a-mail MCP config.
    claude_cli: bool = False
    #: Override inferred provider lineage when a custom arm needs independent review.
    family: str = ""
    #: Manual model tier for this arm (3 = the strongest models, 2 = strong, 1 = mechanical, 0 = weak).
    #: Set it in pools.toml when a model's name says nothing about its standing (a new release, a new
    #: vendor, a local model that has caught up). None: use the role roster, then the model name.
    rank: int | None = None
    effort: str = "default"

    def __post_init__(self) -> None:
        if self.endpoint:
            suffix = f" --endpoint {self.endpoint}"
            if self.dispatch:
                object.__setattr__(self, "dispatch", self.dispatch + suffix)
            if self.probe:
                object.__setattr__(self, "probe", self.probe + suffix)

    def accepts(self, shape: str) -> bool:
        return shape in self.shapes

    def dispatch_for(self, shape: str) -> tuple[str, bool]:
        """(command template, task-on-stdin) for a shape.

        Most arms have one command for everything; an arm with a
        ``batch_dispatch`` uses it for ``batch:*`` shapes instead, with the
        task piped on stdin rather than substituted into argv.
        """
        if shape.startswith("batch:") and self.batch_dispatch:
            return self.batch_dispatch, True
        return self.dispatch, False


def fallback_rank(pool: Pool) -> int:
    """An explicit pools.toml rank wins; otherwise pinned tier words outrank arm defaults."""
    return pool.rank if pool.rank is not None else name_rank(pool)


def name_rank(pool: Pool) -> int:
    """The original model tier, independent of any manual override."""
    name, model = pool.name.lower(), pool.model.name.lower()
    words = set(re.findall(r"[a-z0-9]+", model))
    if "fable" in words:
        return 3
    if "opus" in words:
        return 2
    if words & {"sonnet", "kimi"}:
        return 1
    if "haiku" in words:
        return 0
    # Codex's pinned OpenAI model retains its existing rank-two tier.
    if name == "codex" and (words & {"gpt", "codex"}
                             or any(re.fullmatch(r"o\d+", word) for word in words)):
        return 2
    if model in {"", "unknown", "claude"}:
        if name in {"claude-work", "claude", "codex"}:
            return 2
        if name == "kimi":
            return 1
    return 0


def pool_family(pool: Pool) -> str:
    """Keep model lineage across account names and router/cloud vendor prefixes."""
    if pool.family:
        return pool.family
    name, model = pool.name.lower(), pool.model.name.lower()
    words = set(re.findall(r"[a-z0-9]+", model))
    if name.startswith("claude") or words & {"anthropic", "claude"}:
        return "anthropic"
    if (name == "codex" or words & {"openai", "gpt", "codex", "o"}
            or any(re.fullmatch(r"o\d+", word) for word in words)):
        return "openai"
    if name.startswith("kimi") or words & {"moonshot", "moonshotai", "kimi"}:
        return "moonshot"
    if name.startswith("deepseek") or "deepseek" in words:
        return "deepseek"
    if pool.cost == "local":
        return "local"
    if name == "free":
        return "free"
    return "other"


def _rank(name: str, spec: dict) -> int | None:
    """An explicit ultra tier from pools.toml, or None to infer it from the model name."""
    if "rank" not in spec:
        return None
    rank = spec["rank"]
    if isinstance(rank, bool) or not isinstance(rank, int) or not 0 <= rank <= 3:
        raise ValueError(f"pools.toml: {name} rank must be a whole number from 0 to 3, got {rank!r}")
    return rank


def _provider_model(arm: str) -> str:
    """Read the provider's configured model only when Route has no override."""
    if arm == "claude":
        path, parse, key = Path.home() / ".claude/settings.json", json.loads, "model"
    else:
        path, parse, key = Path.home() / ".kimi-code/config.toml", tomllib.loads, "default_model"
    try:
        settings = parse(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    model = settings.get(key) if isinstance(settings, dict) else None
    return model.strip() if isinstance(model, str) and model.strip() else "unknown"


def _default_pools() -> dict[str, Pool]:
    def strength(name: str) -> int:
        return STRENGTH_ORDER.index(name)

    codex, effort = _codex_settings()
    return {
        "claude": Pool(
            name="claude",
            shapes=SHAPES,
            remote=True,
            cost="included",
            strength=strength("claude"),
            dispatch="",  # "stay" — the task is already here
        ),
        "codex": Pool(
            name="codex",
            shapes=_CODING,
            needs_repo=True,
            remote=True,
            cost="included",  # subscription quota, not pay-as-you-go
            strength=strength("codex"),
            dispatch="codex exec --sandbox workspace-write {task}",
            probe="codex exec {task}",
            model=codex,
            effort=effort,
            parallel_limit=4,
        ),
        "kimi": Pool(
            name="kimi",
            shapes=_CODING + ("research", "writing"),
            remote=True,
            cost="included",  # subscription quota, not pay-as-you-go
            strength=strength("kimi"),
            dispatch="kimi -p {task}",
            probe="kimi -p {task}",
            parallel_limit=30,  # /usages parallel.limit, ADVANCED
        ),
        "deepseek": Pool(
            name="deepseek",
            # The backstop: pay-as-you-go, so it must never beat a healthy
            # included pool — but when Claude/Codex/Kimi quota is gone, work
            # still lands here instead of failing. Coding on v4-pro (strong
            # reasoning/coding), batch on flash (fast and cheap).
            shapes=_CODING + _BATCH,
            remote=True,
            cost="paid",
            strength=strength("deepseek"),
            dispatch=f"{DEEPSEEK_SKILL} code --dir . --model deepseek-v4-pro {{task}}",
            batch_dispatch=f"{DEEPSEEK_SKILL} ask - --model deepseek-flash",
            model=Model(name="deepseek", version="v4-pro+flash"),
        ),
        "local-batch": Pool(
            name="local-batch",
            shapes=_BATCH,
            remote=False,
            cost="local",
            strength=strength("local-batch"),
            dispatch="local-llm batch {task}",
            probe="local-llm ask {task}",
            model=Model(name="qwen3.6-27b", quant="4bit"),
            parallel_limit=2,
        ),
        "local-agent": Pool(
            name="local-agent",
            shapes=_CODING + ("research", "writing"),
            remote=False,
            cost="local",
            strength=strength("local-agent"),
            dispatch="local-llm agent {task}",
            requires_subcommand="local-llm agent",
            probe="local-llm ask {task}",
            model=Model(name="qwen3.6-27b", quant="4bit"),
            parallel_limit=2,
        ),
        "free": Pool(
            name="free",
            # Batch work primarily, plus the simplest coding shapes. Free-tier
            # models are materially weaker: never refactor, debug, or
            # orchestration.
            shapes=_BATCH + ("coding:test", "coding:review"),
            # REMOTE: the proxy is local but the providers are third parties,
            # and several free tiers train on submitted prompts.
            remote=True,
            cost="free",
            strength=strength("free"),
            dispatch="local-llm batch {task}",
            probe="local-llm ask {task}",
            endpoint=FREE_LLM_ENDPOINT,
            health_url=FREE_LLM_HEALTH,
            model=Model(name="free-llm-pool"),
            # The proxy self-limits to provider rate limits — do not stack
            # fan-out on top of it.
            parallel_limit=4,
        ),
    }


def load_pools(path: str | Path | None = None) -> dict[str, Pool]:
    """Shipped arms, overlaid with the user's pools.toml if present."""
    pools = _default_pools()
    path = Path(path) if path is not None else config_dir() / "pools.toml"
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    for name, spec in (raw.get("pools") or {}).items():
        shapes = tuple(spec.get("shapes", ()))
        unknown = [s for s in shapes if s not in SHAPES]
        if unknown:
            raise ValueError(f"pools.toml: {name} declares unknown shapes {unknown}")
        model_spec = spec.get("model") or {}
        effort = spec.get("effort") or model_spec.get("effort")
        if not effort:
            match = re.search(r"(?:--effort[= ]|model_reasoning_effort=)[\'\"]?([\w-]+)",
                              str(spec.get("dispatch", "")))
            effort = match[1] if match else pools["codex"].effort if name == "codex" else "default"
        pools[name] = Pool(
            name=name,
            shapes=shapes,
            needs_repo=bool(spec.get("needs_repo", False)),
            remote=bool(spec.get("remote", False)),
            cost=str(spec.get("cost", "included")),
            strength=int(spec.get("strength", 0)),
            dispatch=str(spec.get("dispatch", "")),
            batch_dispatch=str(spec.get("batch_dispatch", "")),
            probe=str(spec.get("probe", "")),
            endpoint=str(spec.get("endpoint", "")),
            health_url=str(spec.get("health_url", "")),
            requires_subcommand=str(spec.get("requires_subcommand", "")),
            precheck=str(spec.get("precheck", "")),
            model=Model(
                name=str(model_spec.get("name", "unknown")),
                quant=str(model_spec.get("quant", "")),
                version=str(model_spec.get("version", "")),
            ),
            parallel_limit=int(spec.get("parallel_limit", 1)),
            quota_provider=(str(spec["quota_provider"]) if "quota_provider" in spec else None),
            quota_scope=str(spec.get("quota_scope", "")),
            prior_like=str(spec.get("prior_like", "")),
            claude_cli=bool(spec.get("claude_cli", False)),
            family=str(spec.get("family", "")),
            rank=_rank(name, spec),
            effort=str(effort),
        )
        if pools[name].prior_like and pools[name].prior_like == name:
            raise ValueError(f"pools.toml: {name} cannot take its priors from itself")
    for arm in ("claude", "kimi"):
        pool = pools[arm]
        if pool.model.ident() == "unknown":
            pools[arm] = replace(pool, model=replace(pool.model, name=_provider_model(arm)))
    return pools


def pools_for_host(pools: dict[str, Pool], host: str) -> dict[str, Pool]:
    """Keep provider identities and learned counts; change only the local host role."""
    if host not in ("claude", "codex") or host not in pools:
        raise ValueError(f"unsupported host: {host}")
    result = dict(pools)
    result[host] = replace(result[host], shapes=SHAPES, dispatch="", needs_repo=False)
    if host == "codex" and "claude" in result and not result["claude"].dispatch:
        result["claude"] = replace(result["claude"],
            dispatch="claude --print --permission-mode auto {task}")
    return result
