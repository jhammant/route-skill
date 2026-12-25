"""route / auto / stats / federate / benchmark — the command line.

``route <task>`` decides and explains, then waits for confirmation.
``auto <task>`` decides and dispatches immediately. Dispatch hands to the
existing skills (``codex``, ``kimi``, ``local-llm``) or returns ``stay``
for Claude — it never reimplements what those already do, and it never
triggers paid provisioning.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from copy import copy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from . import __version__
from .benchmark import (
    BENCHMARK_DISCOUNT,
    SUITES,
    enable_seed,
    local_llm_throughput_path,
    run_benchmark,
    seed_priors,
)
from .complexity import TIERS, estimate_complexity, is_long_horizon
from .eligibility import GateResult, PlanningError, SensitiveRoutingError, fetch_quota, gate, is_remote
from .federate import (
    FederationState,
    aggregate,
    assert_payload_clean,
    export,
    export_throughput,
    merge_exports,
    pull,
    push,
    status,
)
from .pools import Pool, fallback_rank, load_pools, pools_for_host
from .memory import TaskMemory
from .outcomes import OUTCOME_EVENTS, escalate, score_from_fix_passes, settle, validate_score
from .router import Router, cell_name, load_priors
from .digest import CONTEXT_LEVELS, DEFAULT_MAX_CHARS, find_transcript, build_digest, prepare_handoff
from .eligibility import fetch_usage, probably_private, quota_keys, quota_provider, quotamax_available
from .sensitive import detect_sensitive
from .shapes import SHAPES, ShapeClassification, classify_with_confidence
from . import best, caps, jevclass, roster, taste
from .ship import RunResult, ShipAbort, build_pr_body, ship
from .stats import report_quota, Decision, Stats, report_cells, report_throughput
from .storage import JsonStorage, state_dir, state_lock
from .surplus import load_surplus_k, weekly_adjustment
from .swarm import arm_capacity, detect_swarm

_PRIVATE_TOPIC_RE = re.compile(
    r"\.env\b|\b(?:private data|personal data|pii|customer data|medical|financial records)\b",
    re.IGNORECASE,
)


def _build_router() -> Router:
    fed = FederationState()
    storage = JsonStorage()
    pools = load_pools()
    models = {arm: pool.model.ident() for arm, pool in pools.items()}
    # Community priors (0.4x) and, if `benchmark --seed` was used, benchmark
    # priors (0.3x) both seed the live cells; own observations grow past them.
    community: dict[str, dict[str, tuple[float, float]]] = fed.community_priors(models)
    for context, arms in seed_priors(storage, models=models).items():
        cell = community.setdefault(context, {})
        for arm, (a, b) in arms.items():
            have_a, have_b = cell.get(arm, (0.0, 0.0))
            cell[arm] = (have_a + a, have_b + b)
    priors = load_priors().with_aliases({name: pool.prior_like for name, pool in pools.items()})
    return Router(storage=storage, priors=priors, models=models, community=community)


@dataclass
class PlanContext:
    pools: dict[str, Pool]
    result: GateResult
    decision: Decision
    template: str
    task_on_stdin: bool
    router: Router


def plan_task(text: str, opts: argparse.Namespace, *, quota=None, exclude=(),
              record: bool = True) -> tuple[dict, PlanContext]:
    """Plan without dispatching; record=False leaves routing state untouched."""
    args = opts
    if not text.strip():
        raise PlanningError("empty task", 2)
    host = args.host
    pools = pools_for_host(load_pools(), host)
    classification = (ShapeClassification(args.shape, "high", "explicit") if args.shape else
                      classify_with_confidence(text, use_llm=args.llm_shape))
    long_horizon = is_long_horizon(text)
    horizon = "long" if long_horizon else "short"
    if quota is None:
        quota = ({} if args.no_quota else
                 fetch_quota() if record else fetch_quota(cache_result=False))
    # Quota gating is fail-open by contract, but a silent no-op is how a
    # 97%-used pool keeps getting picked. Say so in the plan.
    if args.no_quota:
        quota_status = "skipped"
    elif quota:
        quota_status = "live"
    elif not quotamax_available():
        quota_status = "unavailable: quotamax not on PATH — no arm removed"
    else:
        quota_status = "unavailable: quotamax returned no data — no arm removed"

    open_data = getattr(args, "open_data", False)
    if open_data and (args.sensitive or args.private):
        raise PlanningError("--open contradicts --sensitive/--private: pick one", 2)
    marked_sensitive = detect_sensitive(text, flag=args.sensitive)
    # A unit can opt out of swarm sensitivity only when pinned to the host or a local arm.
    if getattr(args, "run_sensitive", False) and (args.pool not in pools or is_remote(args.pool, pools, host)):
        marked_sensitive = True
    if open_data and marked_sensitive:
        # sensitive.toml is the user's own explicit config: it outranks a per-task flag.
        raise PlanningError("--open cannot override a path listed in sensitive.toml; "
                            "edit that file if the path is no longer sensitive", 2)
    # A pin can override a credential match for routing. Only --open clears
    # the match for Jev and networking. Explicit signals take precedence.
    private_cue = not marked_sensitive and probably_private(text)
    safety_net_overridden = open_data and private_cue
    auto_sensitive = not open_data and private_cue
    sensitive = marked_sensitive or auto_sensitive

    def apply_gate(shape: str) -> GateResult:
        try:
            return gate(text, shape, pools, quota=quota, pool_pin=args.pool, private=args.private,
                        sensitive=marked_sensitive, private_cue=auto_sensitive, no_acceptance=args.no_acceptance,
                        needs_context=args.needs_context, cross_repo=args.cross_repo, host=host, open_data=open_data)
        except PlanningError:
            raise
        except (SensitiveRoutingError, ValueError) as exc:
            raise PlanningError(str(exc)) from exc

    # A pin is shape-independent. Refuse unsafe ones before sending anything to Jev.
    result = apply_gate(classification.shape) if args.pool else None
    if getattr(args, "allow_network", False) and sensitive:
        raise PlanningError("--allow-network cannot be combined with a sensitive task", 2)

    # Optional Jev classifier (off unless ROUTE_JEV=1 or config.toml [classify] jev = true). It sends
    # the task text to an outside service, so it runs only now that the data class is known, and never
    # for a sensitive or private task. An explicit --shape / --tier is never second-guessed.
    jev_reading = None
    if ((not args.shape or not args.tier) and not sensitive and not args.private
            and not getattr(args, "no_jev", False) and jevclass.enabled()):
        jev_reading = jevclass.classify(text)
    if not args.shape:
        classification = jevclass.refine_shape(classification, jev_reading, text)
    shape = classification.shape
    if args.tier:
        tier, tier_source = args.tier, "explicit"
    elif jev_reading is not None and jev_reading.tier:
        tier, tier_source = estimate_complexity(text, estimate=jev_reading.tier), "jev"
    else:
        tier, tier_source = estimate_complexity(text), "estimate"

    if result is None:
        result = apply_gate(shape)
    router = _build_router()
    if not record:
        router = copy(router)
        router.storage = router.storage.snapshot()
    try:
        result.eligible = router.available(shape, tier, result.eligible)
    except ValueError as exc:
        raise PlanningError(str(exc), 2) from exc
    survivors = [arm for arm in result.eligible if arm not in exclude]
    if survivors:
        result.eligible = survivors
    memory = TaskMemory()
    adjustments = {arm: 0.0 for arm in result.eligible}
    neighbours = []
    if result.veto is not None:
        chosen = result.veto.target
        why = f"veto:{result.veto.name}"
        for marker, warning in result.pin_warnings.items():
            print(f"route: warning: {warning}", file=sys.stderr)
            why += f"+{marker}"
    else:
        # Sensitive work PREFERS local arms over claude: free, private, and
        # the data physically never leaves the machine.
        prefer = [a for a in result.eligible if not pools[a].remote] if sensitive else None
        # A plan is not execution evidence: dispatch or settlement owns the trial.
        observed = router.observed_counts(shape, tier)
        candidates = prefer or result.eligible
        k = load_surplus_k()
        for arm in candidates:
            adjustments[arm] = weekly_adjustment(quota_keys(arm, pools), quota, k)
        if record or memory.salt_path.is_file():
            neighbours = memory.neighbours(text, shape, candidates, models=router.models)
        ranks = roster.active_ranks(roster.role_for(shape, tier, horizon), pools, preview=not record,
                                    probe=not args.no_quota)
        chosen = router.select(shape, tier, result.eligible, prefer=prefer,
                               record_impression=False, neighbours=neighbours, quota_adjustment=adjustments,
                               model_ranks=ranks or {a: fallback_rank(pools[a]) for a in candidates},
                               prefer_strength=bool(ranks))
        why = "posterior" if any(sum(v) for v in observed.values()) else "prior"
        if long_horizon and not args.tier:
            why += "+long-horizon"
        if prefer and chosen in prefer:
            why += "+sensitive:local-preferred"
        if auto_sensitive:
            why += "(auto-detected)"
        if adjustments[chosen] > 0:
            why += f"+surplus:{chosen}"
        elif adjustments[chosen] < 0:
            why += f"-pressure:{chosen}"

    decision = Decision(cell=cell_name(shape, tier), shape=shape, tier=tier,
                        eligible=result.eligible, chosen=chosen, why=why, host=host, horizon=horizon,
                        model=pools[chosen].model.ident(), effort=pools[chosen].effort,
                        source=getattr(args, "source", "route"), data_class=result.data_class,
                        no_quota=args.no_quota, context=getattr(args, "context", "brief"),
                        allow_network=getattr(args, "allow_network", False))
    if record:
        Stats().record_decision(decision)
        memory.remember(decision.decision_id, text, shape, tier, chosen, model=decision.model)

    plan = {
        "decision_id": decision.decision_id,
        "host": host,
        "model": decision.model,
        "effort": decision.effort,
        "shape": shape,
        "tier": tier,
        "horizon": horizon,
        "cell": cell_name(shape, tier),
        "data_class": result.data_class,
        "eligible": result.eligible,
        "removed_by_quota": result.removed_by_quota,
        "removed_by_cost": result.removed_by_cost,
        "quota": quota_status,
        "chosen": chosen,
        "why": why,
        "shape_confidence": classification.confidence,
        "shape_source": classification.source,
        "tier_source": tier_source,
        "quota_adjustment": adjustments,
        "surplus_bonus": adjustments,  # deprecated signed alias for one release
        "neighbours": neighbours,
    }
    if _PRIVATE_TOPIC_RE.search(text):
        plan["cues"] = ["private-topic"]
    if classification.confidence == "low":
        plan["suggest"] = "pass --shape <shape> --tier <tier>"
    if result.removed_by_sensitivity:
        plan["removed_by_sensitivity"] = result.removed_by_sensitivity
    capped = [row for row in getattr(quota, "caps", None) or []]
    if capped:
        # On the record: a model said it was out of usage, so its arms are out until the reset.
        plan["usage_caps"] = [{"removes": row["keys"], "resets": row.get("resets") or None,
                               "seen_by": row.get("source") or None} for row in capped]
    if result.veto is not None:
        plan["veto"] = {"name": result.veto.name, "reason": result.veto.reason}
    if getattr(args, "allow_network", False):
        plan["allow_network"] = True  # on the record: this run may reach the network
    if open_data:
        # on the record: the user declared the data public, and whether that overrode the safety net
        plan["data_class_override"] = {"flag": "--open", "content_safety_net_matched": safety_net_overridden}
    hint = detect_swarm(text, shape)
    cap = arm_capacity(hint.units, chosen, pools, quota)
    plan["swarm"] = {**asdict(hint), "cap": cap,
                     "suggested": hint.suggested and cap >= 2}
    if hint.suggested and cap < 2:
        headroom = quota.get(quota_provider(chosen, pools)) or "comfortable"
        plan["swarm"]["reason"] = f"quota: {chosen} headroom {headroom}"
    override = getattr(args, "swarm", None)
    if override is not None:
        plan["swarm"].update(suggested=override,
                             reason="user:--swarm" if override else "user:--no-swarm")
    template, task_on_stdin = pools[chosen].dispatch_for(shape)
    return plan, PlanContext(pools, result, decision, template, task_on_stdin, router)


def decide(args: argparse.Namespace, *, auto: bool) -> int:
    text = " ".join(args.task).strip()
    args.source = "auto" if auto else "route"
    try:
        plan, ctx = plan_task(text, args)
    except PlanningError as exc:
        print(f"route: {exc}", file=sys.stderr)
        return exc.exit_code
    pools = ctx.pools
    chosen, host = plan["chosen"], plan["host"]
    handoff = None
    if chosen != host and getattr(args, "context", "brief") != "brief":
        pool = pools[chosen]
        handoff = prepare_handoff(args.context, text, ctx.template, session_id=args.session,
                                  claude_cli=pool.claude_cli, plan_only=args.plan_only)
        plan["context"] = {"requested": args.context, "level": handoff.level, "note": handoff.note}
    print(json.dumps(plan, indent=2, sort_keys=True), flush=True)
    if plan["swarm"]["suggested"]:
        hint = plan["swarm"]
        print(f"swarm: this splits into ~{hint['units']} independent units (cap {hint['cap']}). "
              "Write a manifest and run: auto swarm <manifest.json>")

    if args.plan_only:
        print("dispatch: plan only (nothing launched)")
        return 0

    if chosen == host:
        print("dispatch: stay (this task belongs here)")
        return 0

    return _attempt(ctx, text, auto=auto, handoff=handoff)


def _attempt(ctx: PlanContext, text: str, *, auto: bool, handoff=None, previous_rc: int = 0) -> int:
    pools, router, decision = ctx.pools, ctx.router, ctx.decision
    chosen, shape, tier = decision.chosen, decision.shape, decision.tier
    template, task_on_stdin = ctx.template, ctx.task_on_stdin
    brief = text
    if handoff is not None:
        text, template = handoff.text, handoff.template
    if decision.allow_network:
        if chosen == "codex":
            template = with_network(template)
            print("dispatch: network allowed for this codex run (--allow-network)")
        else:
            print(f"dispatch: --allow-network only applies to codex; {chosen} runs as configured")
    if not auto:
        rendered = (f"{template}  # task on stdin" if task_on_stdin
                    else template.replace("{task}", shlex.quote(text)))
        try:
            answer = input(f"dispatch to {chosen} via `{rendered}`? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("not dispatched")
            return previous_rc

    router.observe(shape, tier, chosen, [a for a, p in pools.items() if p.accepts(shape)])
    stats = Stats()
    stats.annotate(decision.decision_id, impression_recorded=True, dispatched=True,
                   fingerprint=TaskMemory().fingerprint(brief),
                   context=handoff.level if handoff is not None else "brief")

    usage_before = fetch_usage() if not decision.no_quota else {}
    started = time.monotonic()
    rc = _dispatch(template, text, target=chosen, stdin=task_on_stdin)
    wall_clock_s = round(time.monotonic() - started, 1)
    quota = _quota_cost(chosen, usage_before, fetch_usage() if usage_before else {}, pools=pools)
    outcome = _exit_outcome(rc)
    result = settle(router, stats, decision.decision_id, outcome, automatic=True, exit_code=rc,
                    wall_clock_s=wall_clock_s, quota=quota)
    print(f"outcome: {result['recorded']} (exit {rc}, recorded).")
    print(f"settle: route settle --decision {decision.decision_id} --fix-passes N [--merged|--abandoned]")
    if quota:
        moved = ", ".join(
            f"{label} {quota['before'][label]:g}% -> {quota['after'][label]:g}% ({delta:+g})"
            for label, delta in quota["delta"].items()
        )
        print(f"quota: {quota['provider']} {moved}")
    elif not decision.no_quota:
        print(f"quota: not tracked for {chosen}" + ("" if quota_provider(chosen, pools) else " (no quota pool)"))
    row = stats.decision(decision.decision_id)
    if (rc or row.get("abandoned") or row["status"] == "failed") and rc not in (130, -signal.SIGINT):
        return _retry(row, brief, auto=auto, previous_rc=rc)
    return rc


def _quota_cost(arm: str, before: dict, after: dict, *, pools: dict | None = None) -> dict | None:
    """Before/after usage for the arm's quota pool; None when not measurable."""
    provider = quota_provider(arm, pools)
    if not provider or provider not in before or provider not in after:
        return None
    b, a = before[provider], after[provider]
    delta = {label: round(a[label] - b[label], 2) for label in b if label in a}
    if not delta:
        return None
    return {"provider": provider, "before": b, "after": a, "delta": delta}


def _exit_outcome(rc: int) -> str:
    if rc == 0:
        return "completed"
    if rc == 75:
        return "capped"
    if rc < 0 or rc in (124, 126, 127, 130, 137, 143):
        return "infrastructure"
    return "failed"


def _stronger(row: dict, text: str) -> PlanContext | None:
    """Intersect the original eligible set with today's gates. Never widen a pin."""
    if row.get("parent_id") or row["why"].startswith("veto:"):
        return None
    host, shape, tier, failed = row["host"], row["shape"], row["tier"], row["chosen"]
    pools = pools_for_host(load_pools(), host)
    sensitive = row.get("data_class") == "sensitive" or detect_sensitive(text)
    try:
        result = gate(text, shape, pools, host=host, sensitive=sensitive, private_cue=probably_private(text),
                      quota={} if row["no_quota"] else fetch_quota())
    except SensitiveRoutingError:
        return None
    if result.veto:
        return None
    eligible = [a for a in result.eligible if a in row["eligible"] and
                (a == host or pools[a].dispatch_for(shape)[0])]
    router = _build_router()
    eligible = router.available(shape, tier, eligible)
    horizon = row.get("horizon") or ("long" if is_long_horizon(text) else "short")
    arm = escalate(router, shape, tier, failed, eligible, pools, recorded=True, horizon=horizon,
                   probe=not row["no_quota"])
    if not arm:
        return None
    decision = Decision(row["cell"], shape, tier, eligible, arm, f"escalation:{failed}",
                        model=pools[arm].model.ident(), effort=pools[arm].effort,
                        parent_id=row["decision_id"], escalations=1, host=host, source=row["source"], horizon=horizon,
                        no_quota=row["no_quota"], data_class=result.data_class,
                        allow_network=row["allow_network"] and result.data_class != "sensitive")
    template, stdin = pools[arm].dispatch_for(shape)
    return PlanContext(pools, result, decision, template, stdin, router)


def _retry(row: dict, text: str | None, *, auto: bool, previous_rc: int = 0) -> int:
    """Recheck gates, reserve one child under lock, then release before running it."""
    if (not row.get("dispatched") or row.get("parent_id") or row.get("escalations")
            or row["why"].startswith("veto:") or row.get("swarm")):
        return previous_rc
    if not text:
        print("route: supply --retry-task with the original brief to retry. Task text is never saved.",
              file=sys.stderr)
        return previous_rc
    retry = _stronger(row, text)
    if retry is None:
        return previous_rc
    decision, arm = retry.decision, retry.decision.chosen
    stats = Stats()
    with state_lock(state_dir()):
        current = stats.decision(row["decision_id"])
        if current.get("escalations") or (current.get("final_score") or 0) > 0:
            return previous_rc
        stats.annotate(row["decision_id"], escalations=1, retry_id=decision.decision_id)
        stats.record_decision(decision)
        TaskMemory().remember(decision.decision_id, text, decision.shape, decision.tier, arm, model=decision.model)
    print(json.dumps(asdict(decision)), flush=True)
    if arm == row["host"]:
        print("dispatch: stay (retry here on the host)")
        return previous_rc
    return _attempt(retry, text, auto=auto, previous_rc=previous_rc)


# Codex's workspace-write sandbox has no network, so a job that opens even a local test
# socket fails there. This turns it on for one run, never in ~/.codex/config.toml.
CODEX_NETWORK = "-c sandbox_workspace_write.network_access=true"


def with_network(template: str) -> str:
    """The codex dispatch template with network access for this run only."""
    if "codex exec" not in template or CODEX_NETWORK in template:
        return template
    return template.replace("codex exec", f"codex exec {CODEX_NETWORK}", 1)


def _kill_delegate(proc: subprocess.Popen) -> None:
    """Kill a tracked delegate with everything it spawned: it leads its own session."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass  # Not a leader after all, or already gone: the leader itself still gets killed.
    proc.kill()


def _dispatch(template: str | list[str], task: str, *, target: str | None = None,
              stdin: bool = False, cwd: str | Path | None = None,
              env: dict[str, str] | None = None, log: str | Path | None = None,
              timeout: float | None = None, on_start: Callable[[int], None] | None = None,
              on_cap: Callable[[caps.Cap], None] | None = None) -> int:
    """Detect refusals once. Swarm and ultra supply on_cap to record run-specific details."""
    if not template:
        print("dispatch: no command configured for this pool", file=sys.stderr)
        return 127
    tokens = shlex.split(template) if isinstance(template, str) else list(template)
    if stdin:
        # The task travels on stdin, never argv (deepseek batch: `ask -`).
        argv = tokens
    else:
        argv = [task if tok == "{task}" else tok for tok in tokens]
        if "{task}" not in tokens:
            argv.append(task)
    started = time.monotonic()
    try:
        # A delegated agent must see itself as host if it invokes route again,
        # and know it is a worker so it never fans out or prompts on its own.
        child_env = dict(os.environ)
        child_env.update(env or {})
        child_env["ROUTE_WORKER"] = "1"
        if target in ("claude", "codex"):
            child_env["ROUTE_HOST"] = target
        # A delegate that does not take its task on stdin gets /dev/null there:
        # `codex exec` reads "additional input" from any open stdin and would
        # otherwise wait forever on the parent's pipe or terminal.
        kwargs = {"input": task, "text": True} if stdin else {"stdin": subprocess.DEVNULL}
        if cwd is not None:
            kwargs["cwd"] = cwd
        if timeout is not None:
            kwargs["timeout"] = timeout
        with ExitStack() as stack:
            if log is not None:
                kwargs["stdout"] = stack.enter_context(Path(log).open("w+", encoding="utf-8", errors="replace"))
                kwargs["stderr"] = subprocess.STDOUT
            elif target and on_start is not None:
                # Keep tracked output off pipes: a descendant can keep a pipe open
                # after its parent exits. Scan and replay both channels.
                for channel in ("stdout", "stderr"):
                    kwargs[channel] = stack.enter_context(
                        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace"))
            if on_start is None:
                if target and log is None:
                    kwargs.update(capture_output=True, text=True, errors="replace")
                proc = subprocess.run(argv, env=child_env, **kwargs)
            else:
                input_text = kwargs.pop("input", None)
                wait_timeout = kwargs.pop("timeout", None)
                # A tracked delegate is headless: it leads its own session so a
                # cancel can stop it with every shell and test runner it spawned
                # (killpg), without reaching the user's shell, and it never waits
                # on the terminal.
                kwargs["stdin"] = subprocess.PIPE if stdin else subprocess.DEVNULL
                with subprocess.Popen(argv, env=child_env, start_new_session=True, **kwargs) as proc:
                    try:
                        on_start(proc.pid)
                        proc.communicate(input=input_text, timeout=wait_timeout)
                    except BaseException:
                        _kill_delegate(proc)
                        proc.communicate()
                        raise
            if target:
                if log is not None:
                    cap = caps.detect_cap_streams([kwargs["stdout"]], proc.returncode)
                elif on_start is not None:
                    cap = caps.detect_cap_streams([kwargs["stdout"], kwargs["stderr"]], proc.returncode)
                    for stream, destination in ((kwargs["stdout"], sys.stdout), (kwargs["stderr"], sys.stderr)):
                        stream.seek(0)
                        shutil.copyfileobj(stream, destination)
                        destination.flush()
                else:
                    stdout = getattr(proc, "stdout", "") or ""
                    stderr = getattr(proc, "stderr", "") or ""
                    print(stdout, end="", flush=True)
                    print(stderr, file=sys.stderr, end="", flush=True)
                    cap = caps.detect_cap(stdout + "\n" + stderr, proc.returncode)
                if cap:
                    if on_cap is not None:
                        on_cap(cap)
                    else:
                        caps.record_cap(target, load_pools(), cap, source="dispatch")
                    return 75
    except subprocess.TimeoutExpired:
        print(f"dispatch: timed out after {timeout}s", file=sys.stderr)
        return 124
    except OSError as exc:
        print(f"dispatch failed: {exc}", file=sys.stderr)
        return 127
    if log is None:
        print(f"dispatch: exit {proc.returncode} in {time.monotonic() - started:.1f}s")
    return proc.returncode


def cmd_stats(args: argparse.Namespace) -> int:
    router = _build_router()
    if args.throughput:
        rows = report_throughput(Stats())
    elif args.quota:
        rows = report_quota(Stats())
    else:
        rows = report_cells(router, history=args.history)
        if args.arm:
            rows = [row for row in rows if row["arm"] == args.arm]
    print(json.dumps(rows, indent=2, sort_keys=True))
    return 0


def cmd_repair(args: argparse.Namespace) -> int:
    print(json.dumps(JsonStorage().repair()))
    return 0


def _outcome_decision(args: argparse.Namespace, stats: Stats) -> dict:
    if args.decision is not None:
        decision = stats.decision(args.decision)
        for name, field in (("shape", "shape"), ("tier", "tier"), ("arm", "chosen"),
                            ("model", "model"), ("effort", "effort"), ("source", "source")):
            value = getattr(args, name, None)
            if value is not None and value != decision.get(field):
                raise ValueError(f"--{name} does not match decision {args.decision}")
        return decision
    if not all((args.shape, args.tier, args.arm)):
        raise ValueError("outcome needs --decision or all of --shape, --tier and --arm")
    pool = load_pools().get(args.arm)
    if pool is None:
        raise ValueError(f"unknown arm: {args.arm}")
    source = "cs" if args.arm.startswith("claude-work") else args.arm
    model = pool.model.ident() if args.model in (None, pool.model.name) else args.model
    direct = Decision(cell_name(args.shape, args.tier), args.shape, args.tier, [args.arm],
                      args.arm, "direct", model=model, effort=args.effort or pool.effort,
                      source=args.source or source)
    stats.record_decision(direct)
    return asdict(direct)


def cmd_outcome(args: argparse.Namespace) -> int:
    stats, router = Stats(), _build_router()
    merged = getattr(args, "merged", False)
    outcome = args.outcome or ""
    score = args.score
    if outcome == "abandoned":
        args.abandoned = True
    if args.abandoned or (args.fix_passes is not None and score is None):
        score = score_from_fix_passes(args.fix_passes or 0, abandoned=args.abandoned)
    if args.abandoned:
        outcome = "abandoned"
    elif merged:
        outcome = "merged"
    fields = {}
    if score is not None:
        fields.update(fix_passes=args.fix_passes, abandoned=args.abandoned)
    if outcome == "merged":
        fields["merged"] = True
    with state_lock(state_dir()):
        decision = _outcome_decision(args, stats)
        if args.retry_task and TaskMemory().fingerprint(args.retry_task) != decision.get("fingerprint"):
            raise ValueError("retry requires the original brief and working directory")
        result = settle(router, stats, decision["decision_id"], outcome, score=score,
                        share=getattr(args, "weight", 1.0),
                        within_swarm=getattr(args, "within_swarm", None), **fields)
    print(json.dumps(result), flush=True)
    if (outcome in ("failed", "abandoned") and args.decision and not decision.get("swarm")
            and decision.get("exit_code") is not None):
        return _retry(decision, args.retry_task, auto=decision.get("source") == "auto")
    return 0


def cmd_reseed(args: argparse.Namespace) -> int:
    """Move every live cell's seed to the current rule table; keep observations."""
    router = _build_router()
    pools = load_pools()
    arms_for_shape = {
        shape: [name for name, pool in pools.items() if pool.accepts(shape)]
        for shape in SHAPES
    }
    changes = router.reseed(arms_for_shape, apply=not args.dry_run)
    print(json.dumps({
        "applied": not args.dry_run,
        "changed": len(changes),
        "changes": changes,
    }, indent=2))
    return 0


def cmd_federate(args: argparse.Namespace) -> int:
    router = _build_router()
    pools = load_pools()
    fed = FederationState()
    if args.federate_cmd == "export":
        payload = export(router, pools, fed)
        if args.throughput:
            payload["throughput"] = export_throughput(Stats())["throughput"]
            assert_payload_clean(payload)
        print(json.dumps(payload, indent=2, sort_keys=True))
        print("# nothing was shared — this is exactly what `push` would send",
              file=sys.stderr)
    elif args.federate_cmd == "push":
        payload = export(router, pools, fed)
        if args.throughput:
            payload["throughput"] = export_throughput(Stats())["throughput"]
        try:
            path = push(payload, fed, opt_in=args.yes)
        except PermissionError as exc:
            print(f"route federate push: {exc}", file=sys.stderr)
            return 1
        print(f"wrote submission: {path}")
        print("submit it to the community repo; CI rebuilds the aggregate nightly.")
    elif args.federate_cmd == "pull":
        result = pull(args.source, fed, trust=args.trust)
        print(json.dumps(result, sort_keys=True))
    elif args.federate_cmd == "merge":
        payloads = []
        for name in args.files:
            payloads.append(json.loads(Path(name).read_text(encoding="utf-8")))
        if not payloads:
            print("route federate merge: give at least one export file", file=sys.stderr)
            return 2
        # Beta posteriors compose by ADDITION: alpha=sigma, beta=sigma.
        print(json.dumps(merge_exports(*payloads), indent=2, sort_keys=True))
    elif args.federate_cmd == "aggregate":
        if not args.files:
            print("route federate aggregate: give a directory of exports", file=sys.stderr)
            return 2
        payload = aggregate(args.files[0])
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            print(f"wrote community aggregate: {out_path}")
        else:
            print(json.dumps(payload, indent=2, sort_keys=True))
    elif args.federate_cmd == "status":
        print(json.dumps(status(router, pools, fed), indent=2, sort_keys=True))
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    pools = load_pools()
    if args.arm:
        arms = [args.arm]
    elif args.compare:
        arms = [a.strip() for a in args.compare.split(",") if a.strip()]
    else:
        arms = list(pools)
    unknown = [a for a in arms if a not in pools]
    if unknown:
        print(f"route benchmark: unknown arm(s) {unknown}", file=sys.stderr)
        return 2
    suites = [args.suite] if args.suite else list(SUITES)
    results = run_benchmark(
        arms,
        suites,
        pools,
        storage=JsonStorage(),
        stats=Stats(),
        local_llm_path=local_llm_throughput_path(),
    )
    seeded = False
    if args.seed:
        # Merge benchmark evidence into live priors at 0.3x — below the 0.4x
        # community weight. Synthetic evidence never outranks real work.
        enable_seed()
        seeded = True
    print(json.dumps({
        "results": [asdict(r) for r in results],
        "namespace": "bench:{shape}:{tier}",
        "seeded": seeded,
        "seed_discount": BENCHMARK_DISCOUNT if seeded else None,
    }, indent=2, sort_keys=True))
    return 0


def _run_cmd(argv: list[str]) -> RunResult:
    """Real runner for ship: one subprocess, captured, never a shell."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True)
    except OSError as exc:
        return RunResult(127, "", str(exc))
    return RunResult(proc.returncode, proc.stdout, proc.stderr)


def _confirm(prompt: str) -> bool:
    try:
        answer = input(f"{prompt} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def cmd_ship(args: argparse.Namespace) -> int:
    task_desc = " ".join(args.task_desc).strip()
    body = build_pr_body(
        shape=args.shape or "(unrouted)",
        tier=args.tier or "?",
        arm=args.arm or "?",
        why=args.why or "?",
        verification=args.verification or "?",
        task=task_desc,
    )
    try:
        result = ship(
            reader=_run_cmd,
            runner=_run_cmd,
            confirm=_confirm,
            display=print,
            repo=args.repo,
            base=args.base,
            draft=args.draft,
            open_pr=args.pr,
            title=args.title or task_desc,
            body=body,
            show_diff=args.diff,
        )
    except ShipAbort as exc:
        print(f"route ship: {exc}", file=sys.stderr)
        return 1
    for message in result.messages:
        print(message)
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    if not args.session:
        print("route digest: no session (set CLAUDE_CODE_SESSION_ID or pass --session)", file=sys.stderr)
        return 2
    path = find_transcript(args.session)
    if path is None:
        print(f"route digest: no transcript for session {args.session}", file=sys.stderr)
        return 1
    sys.stdout.write(build_digest(path, args.session, max_chars=args.max_chars))
    return 0


def cmd_best(args: argparse.Namespace) -> int:
    result = best.recommend(
        best.ROLE_NAMES[args.role], load_pools(), fetch_quota(cache_result=False),
        host=args.host, exclude_family=args.exclude_family, pin=args.pool,
        sensitive=detect_sensitive(Path.cwd(), flag=args.sensitive),
        host_only=args.private or args.needs_context,
    )
    return best.display(result, args.json)


def cmd_caps(args: argparse.Namespace) -> int:
    """``route caps``: the usage caps models have reported and that have not reset; ``--clear`` forgets them."""
    from . import caps

    if args.clear is not None:
        gone = caps.clear_caps(args.clear or None)
        print(f"cleared {len(gone)} usage cap record(s)" + (": " + ", ".join(
            row.get("arm") or ", ".join(row["keys"]) for row in gone) if gone else ""))
        return 0
    rows = caps.active_caps()
    if args.json_out:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no usage caps on record")
        return 0
    print("removes\tlimit\tresets\tseen by")
    for row in rows:
        limit = " ".join(part for part in (row.get("model"), row.get("window")) if part) or "usage"
        print(f"{', '.join(row['keys'])}\t{limit}\t{row.get('resets') or 'unknown'}\t{row.get('source') or '-'}")
    return 0


def cmd_ultra(args: argparse.Namespace) -> int:
    """``route ultra "<goal>"``, ``route ultra status [RUN_ID]`` or ``route ultra cancel RUN_ID``."""
    from .ultra import run_ultra, ultra_cancel, ultra_status

    words = list(args.goal)
    if words and words[0] == "teams":
        if len(words) > 1:
            raise ValueError("usage: route ultra teams [--json]")
        from .ultra_team import list_teams

        return list_teams(args.json_out)
    if args.research is not None and words:
        # Checked before status/cancel: `ultra cancel RUN --research q` must not cancel anything.
        raise ValueError("--research takes the question as its own argument; drop the positional words")
    if words and words[0] == "status":
        if len(words) > 2:
            raise ValueError("usage: route ultra status [RUN_ID]")
        return ultra_status(words[1] if len(words) == 2 else None)
    if words and words[0] == "cancel":
        if len(words) != 2:
            raise ValueError("usage: route ultra cancel RUN_ID")
        return ultra_cancel(words[1])
    if args.research is not None and args.team is not None:
        raise ValueError("--research and --team cannot be combined: one question, one mode")
    if args.pin and (args.research is not None or args.team is not None):
        raise ValueError("--pool pins a build run; --research and --team choose their own analysts")
    if (args.private or args.sensitive or args.needs_context) and (args.research is not None or args.team is not None):
        raise ValueError("--private, --sensitive and --needs-context apply only to ultra builds")
    if args.research is not None:
        from .ultra_research import run_research

        return run_research(args.research, repo=args.repo, context=args.context, session=args.session,
                            max_parts=args.max_parts, max_parallel=args.max_parallel, plan_only=args.plan_only,
                            allow_lower=args.allow_lower, json_out=args.json_out, host=args.host)
    if args.team is not None:
        from .ultra_team import load_layouts, run_team

        # argparse cannot tell `--team LAYOUT "question"` from `--team "question"`: a known layout
        # name is a layout; otherwise, with no positional words, the value is the question itself.
        layout: str | None = args.team or None
        question = " ".join(words).strip()
        if layout is not None and layout not in load_layouts() and not words:
            question, layout = layout, None
        return run_team(question, layout=layout, urls=tuple(args.urls or ()), repo=args.repo,
                        team_size=args.team_size, rounds=args.rounds, intensity=args.intensity, fix=args.fix,
                        context=args.context, session=args.session, max_parallel=args.max_parallel,
                        plan_only=args.plan_only, allow_lower=args.allow_lower, json_out=args.json_out,
                        host=args.host)
    goal = " ".join(words).strip()
    if not goal:
        raise ValueError('route ultra needs a goal: route ultra "<goal>"')
    return run_ultra(goal, repo=args.repo if args.repo is not None else ".", base=args.base,
                     context=args.context, session=args.session,
                     max_units=args.max_units, max_parallel=args.max_parallel, plan_only=args.plan_only,
                     allow_lower=args.allow_lower, json_out=args.json_out, host=args.host,
                     pin=tuple(args.pin), private=args.private, sensitive=args.sensitive,
                     needs_context=args.needs_context)


def _parser(prog: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command")

    t = sub.add_parser("task", help="route a task (default)")
    _add_task_flags(t)

    dg = sub.add_parser("digest", help="print a session's handoff digest (conversation minus tool output)")
    dg.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"),
                    help="session ID (default: CLAUDE_CODE_SESSION_ID, i.e. this one)")
    dg.add_argument("--max-chars", type=_positive_int, default=DEFAULT_MAX_CHARS)
    dg.set_defaults(func=cmd_digest)

    cp = sub.add_parser("caps", help="usage caps models have reported (routing skips them until they reset)")
    cp.add_argument("--clear", nargs="?", const="", default=None, metavar="ARM_OR_KEY",
                    help="forget route's own records: all of them, or those for one arm or quota key "
                         "(after buying credit, or when a cap was read wrongly)")
    cp.add_argument("--json", dest="json_out", action="store_true")
    cp.set_defaults(func=cmd_caps)

    swarm = sub.add_parser("swarm", help="dispatch independently checked units across model pools")
    swarm.add_argument("manifest", help="JSON manifest path, or - for stdin")
    swarm.add_argument("--host", choices=["claude", "codex"],
                       default=os.environ.get("ROUTE_HOST", "claude"))
    swarm.add_argument("--plan-only", action="store_true")
    swarm.add_argument("--pool", help="pin units that do not name their own pool")
    swarm.add_argument("--no-amail", action="store_true")
    swarm.add_argument("--ttl", type=_ttl_arg, default=120, metavar="MIN")
    swarm.add_argument("--max-parallel", type=_positive_int, default=4, metavar="N")
    swarm.add_argument("--unit-timeout", type=_positive_int, default=3600, metavar="S")
    swarm.add_argument("--check-timeout", type=_positive_int, default=600, metavar="S")
    swarm.add_argument("--allow-network", action="store_true", help="codex only; refused with sensitive units")
    _add_safety_flags(swarm)
    swarm.add_argument("--no-quota", action="store_true")
    swarm_log = sub.add_parser("swarm-log", help="read a swarm's hub channel log")
    swarm_log.add_argument("swarm_id")
    swarms = sub.add_parser("swarms", help="list recent swarm status")
    swarms.add_argument("--json", action="store_true", help="print raw status records")
    swarms.add_argument("--all", action="store_true", help="include swarms older than 24 hours")

    roster_parser = sub.add_parser("roster", help="inspect and approve model rankings by role")
    roster_parser.add_argument("action", nargs="?", choices=("refresh", "hold", "apply"))
    roster_parser.add_argument("--json", action="store_true")
    roster_parser.set_defaults(func=lambda args: roster.command(args.action, args.json))

    b = sub.add_parser("best", help="show the strongest eligible arm for a role without dispatching")
    b.add_argument("role", choices=best.ROLE_NAMES)
    b.add_argument("--json", action="store_true")
    b.add_argument("--exclude-family", default="", metavar="F", help="exclude the author's model family")
    b.add_argument("--host", choices=["claude", "codex"], default=os.environ.get("ROUTE_HOST", "claude"))
    b.add_argument("--pool", help="restrict the choice to this pool without bypassing gates")
    _add_safety_flags(b)
    b.set_defaults(func=cmd_best)

    taste_parser = sub.add_parser("taste", help="learn from whether dispatched work was kept")
    taste_sub = taste_parser.add_subparsers(dest="taste_command", required=True)
    taste_scan = taste_sub.add_parser("scan", help="inspect ultra and swarm branches without changing the repos")
    taste_scan.add_argument("--since", default="30d", metavar="Nd", help="scan runs from the last N days (default: 30d)")
    taste_scan.add_argument("--dry-run", action="store_true", help="report verdicts without recording outcomes")
    taste_scan.add_argument("--json", action="store_true")
    taste_scan.set_defaults(func=lambda args: taste.command(args.since, args.dry_run, args.json))

    s = sub.add_parser("stats")
    s.add_argument("--arm")
    s.add_argument("--history", action="store_true", help="also show retired models and legacy counts")
    sub.add_parser("repair", help="back up and clamp impossible counts").set_defaults(func=cmd_repair)
    s.add_argument("--throughput", action="store_true")
    s.add_argument("--quota", action="store_true", help="per arm: quota cost per dispatch and per accepted result")
    s.set_defaults(func=cmd_stats)

    o = sub.add_parser("outcome", help="record what happened")
    o.add_argument("--decision", help="stable decision id from the plan")
    o.add_argument("--shape", choices=SHAPES)
    o.add_argument("--tier", choices=TIERS)
    o.add_argument("--arm")
    o.add_argument("--model", type=_identifier, help="actual model identity for a direct delegation")
    o.add_argument("--effort", type=_identifier, help="actual reasoning effort for a direct delegation")
    o.add_argument("--source", type=_identifier, help="direct caller, e.g. codex, kimi or cs")
    feedback = o.add_mutually_exclusive_group()
    feedback.add_argument("--outcome", choices=list(OUTCOME_EVENTS))
    feedback.add_argument("--score", type=_score_arg, help="execution-verified quality in [0, 1]")
    feedback.add_argument("--fix-passes", type=_fix_passes_arg)
    o.add_argument("--abandoned", "--rewritten", action="store_true", help="abandoned or rewritten: score 0")
    o.set_defaults(func=cmd_outcome)

    settle = sub.add_parser("settle", help="settle a decision with execution-grounded feedback")
    settle.add_argument("--decision", required=True)
    for command in (o, settle):
        command.add_argument("--retry-task", help="original brief for a delayed failed or abandoned dispatch")
    settle.add_argument("--fix-passes", type=_fix_passes_arg)
    state = settle.add_mutually_exclusive_group()
    state.add_argument("--merged", action="store_true", help="record that the diff was accepted")
    state.add_argument("--abandoned", "--rewritten", action="store_true", help="abandoned or rewritten: score 0")
    # route ultra grades the units of the swarm it ran; hidden because nothing else should.
    settle.add_argument("--within-swarm", dest="within_swarm", default=None, help=argparse.SUPPRESS)
    settle.add_argument("--weight", type=_weight_arg, default=1.0, help=argparse.SUPPRESS)
    # A unit merged with findings left: its real pass count, and a grade below a clean merge's.
    settle.add_argument("--score", type=_score_arg, default=None, help=argparse.SUPPRESS)
    settle.set_defaults(func=cmd_outcome, shape=None, tier=None, arm=None, outcome=None)

    u = sub.add_parser("ultra", help="plan, build, review, fix and integrate a goal on the best models with quota")
    u.add_argument("goal", nargs="*", help='the goal as one argument; or "status [RUN_ID]" / "cancel RUN_ID" / '
                                             '"teams"; with --team, the question')
    u.add_argument("--research", metavar="QUESTION", default=None,
                   help="answer a question instead of building a goal: read-only agents research the parts "
                        "in parallel and one report is written (--base and --max-units are ignored)")
    u.add_argument("--team", nargs="?", const="", default=None, metavar="LAYOUT",
                   help='review a target with a team of read-only analysts: "--team LAYOUT \'question\'" uses '
                        'a layout (see "route ultra teams"), "--team \'question\'" lets a planner design the team; '
                        "claims are cross-examined by another model family and one report is written")
    u.add_argument("--url", dest="urls", action="append", metavar="URL", default=None,
                   help="--team: a URL the analysts review (repeatable)")
    u.add_argument("--team-size", dest="team_size", type=_positive_int, default=None, metavar="N",
                   help="--team: keep the first N analysts of the layout (or ask the planner for N)")
    u.add_argument("--rounds", type=_non_negative_int, default=None, metavar="N",
                   help="--team: critic rounds that may add missing analysts (0 allowed)")
    intensity = u.add_mutually_exclusive_group()
    intensity.add_argument("--thorough", dest="intensity", action="store_const", const="full", default=None,
                           help="--team: the full team, three verifiers per claim, two critic rounds")
    intensity.add_argument("--lean", dest="intensity", action="store_const", const="lean",
                           help="--team: three analysts, one verifier per claim, no critic")
    u.add_argument("--fix", action="store_true",
                   help="--team: hand the code blockers to a build run on a branch (layouts with fix = true, "
                        "--repo must be a git work tree); never merges or pushes")
    u.add_argument("--repo", default=None,
                   help="repository to build in (default: current directory); with --research or --team, a "
                        "directory the agents may read (default: none)")
    u.add_argument("--base", default="HEAD", help="revision the units and ultra/<run-id> start from")
    u.add_argument("--context", choices=["brief", "digest"], default="brief",
                   help="what workers get beyond the goal: brief (nothing) or digest (this conversation "
                        "minus tool output, screened for credentials and configured sensitive paths)")
    u.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"),
                   help="session to digest (default: CLAUDE_CODE_SESSION_ID, i.e. this one)")
    u.add_argument("--max-units", type=_positive_int, default=10, metavar="N")
    u.add_argument("--max-parts", type=_positive_int, default=6, metavar="N",
                   help="--research: at most this many sub-questions")
    u.add_argument("--max-parallel", type=_positive_int, default=6, metavar="N")
    _add_safety_flags(u)
    u.add_argument("--pool", dest="pin", action="append", default=[], metavar="ARM",
                   help="pin the planner, workers, fixers and integrator to this pool (repeatable, e.g. "
                        "--pool claude-work); reviewers still come from another model family, and a run "
                        "holds rather than leave the pinned pools")
    u.add_argument("--plan-only", action="store_true", help="plan and choose arms, dispatch nothing")
    u.add_argument("--allow-lower-models", dest="allow_lower", action="store_true",
                   help="let Sonnet/Kimi-class arms in when no Fable/Opus/Codex-class arm has quota")
    u.add_argument("--json", dest="json_out", action="store_true", help="print summary.json instead of summary.md")
    u.add_argument("--host", choices=["claude", "codex"], default=os.environ.get("ROUTE_HOST", "claude"))
    u.set_defaults(func=cmd_ultra)

    r = sub.add_parser("reseed", help="move live cells' priors to the current rule table, keeping observations")
    r.add_argument("--dry-run", action="store_true", help="show what would change without writing")
    r.set_defaults(func=cmd_reseed)

    f = sub.add_parser("federate")
    f.add_argument("federate_cmd", choices=["export", "push", "pull", "status", "merge", "aggregate"])
    f.add_argument("files", nargs="*",
                   help="merge: export files to sum; aggregate: directory of exports")
    f.add_argument("--out", help="aggregate: write the community aggregate here")
    f.add_argument("--yes", action="store_true", help="opt in to sharing (push only)")
    f.add_argument("--from", "--source", dest="source", default="",
                   help="community prior file or URL (pull)")
    f.add_argument("--trust", choices=["community", "team"], default="community")
    f.add_argument("--throughput", action="store_true", help="include the throughput dataset")
    f.set_defaults(func=cmd_federate)

    b = sub.add_parser("benchmark", help="manufacture evidence instead of waiting for it")
    b.add_argument("--arm", help="benchmark one arm (e.g. a model just downloaded)")
    b.add_argument("--suite", choices=list(SUITES), help="run one suite")
    b.add_argument("--seed", action="store_true",
                   help="merge results into live priors at 0.3x (below the 0.4x community weight)")
    b.add_argument("--compare", help="comma-separated arms, head-to-head on the same tasks")
    b.set_defaults(func=cmd_benchmark)

    sh = sub.add_parser("ship", help="push the task branch and open a PR with routing provenance")
    sh.add_argument("--pr", action="store_true",
                    help="open a PR via gh (default: push and print the compare URL)")
    sh.add_argument("--repo", help="target owner/name — forks first when you lack push access")
    sh.add_argument("--base", help="PR base branch (default: the repo's default branch)")
    sh.add_argument("--draft", action="store_true", help="open the PR as a draft")
    sh.add_argument("--diff", action="store_true", help="show the full diff, not just --stat")
    sh.add_argument("--title", default="", help="PR title (default: the task description)")
    sh.add_argument("--shape", default="", help="provenance: routed shape")
    sh.add_argument("--tier", default="", help="provenance: complexity tier")
    sh.add_argument("--arm", default="", help="provenance: arm that did the work")
    sh.add_argument("--why", default="", help="provenance: why that arm was chosen")
    sh.add_argument("--verification", default="", help="provenance: e.g. '62 tests pass'")
    sh.add_argument("task_desc", nargs="*", help="the task description, carried into the PR body")
    sh.set_defaults(func=cmd_ship)
    return p


def _add_safety_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--private", action="store_true", help="veto: data must not leave the machine")
    p.add_argument("--sensitive", action="store_true", help="keep work on the host or local pools")
    p.add_argument("--needs-context", action="store_true", help="veto: needs this conversation")


def _add_task_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("task", nargs="*")
    p.add_argument("--host", choices=["claude", "codex"],
                   default=os.environ.get("ROUTE_HOST", "claude"),
                   help="current agent; context-dependent work stays here (default: ROUTE_HOST or claude)")
    p.add_argument("--plan-only", action="store_true", help="show routing without prompting or dispatching")
    p.add_argument("--pool", help="pin a pool explicitly — beats inference")
    p.add_argument("--shape", choices=SHAPES, help="override shape classification")
    p.add_argument("--tier", choices=TIERS, help="override complexity tier")
    _add_safety_flags(p)
    p.add_argument("--allow-network", action="store_true",
                   help="codex only, this run only: let the sandbox use the network, including local "
                        "test sockets (workspace-write has it off). Refused with --sensitive")
    p.add_argument("--open", dest="open_data", action="store_true",
                   help="declare the task public and override a credential match. Recorded in the plan. "
                        "Cannot override --sensitive, --private or a sensitive.toml path")
    p.add_argument("--no-acceptance", action="store_true", help="veto: no clear acceptance check")
    p.add_argument("--context", choices=CONTEXT_LEVELS, default="brief",
                   help="what a delegate gets beyond the task text: brief (nothing, default), digest "
                        "(this conversation minus tool output, ~2-10%% of it) or fork (the whole session, "
                        "Claude Code arms only; cheap only on the same account and model)")
    p.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"),
                   help="session to digest or fork (default: CLAUDE_CODE_SESSION_ID, i.e. this one)")
    p.add_argument("--cross-repo", action="store_true", help="veto: cross-repo orchestration")
    llm = p.add_mutually_exclusive_group()
    llm.add_argument("--llm-shape", action="store_true", help="resolve low-confidence shapes with the local LLM")
    llm.add_argument("--no-llm", action="store_true", help="skip the local-LLM shape tiebreak (default)")
    p.add_argument("--no-jev", action="store_true",
                   help="skip the Jev classifier for this task, when it is turned on (ROUTE_JEV / config.toml)")
    p.add_argument("--no-quota", action="store_true", help="skip quotamax")
    swarm = p.add_mutually_exclusive_group()
    swarm.add_argument("--swarm", dest="swarm", action="store_true", default=None,
                       help="suggest a swarm, even when quota limits concurrency")
    swarm.add_argument("--no-swarm", dest="swarm", action="store_false",
                       help="suppress swarm suggestions")


def _identifier(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+:@-]{0,127}", text) or text.endswith(":rewards"):
        raise argparse.ArgumentTypeError("expected a short identifier")
    return text


def _score_arg(text: str) -> float:
    try:
        return validate_score(float(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _weight_arg(text: str) -> float:
    """A unit's share of its swarm's aggregate trial: in (0, 1]."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("weight must be a number") from None
    if not 0 < value <= 1:
        raise argparse.ArgumentTypeError("weight must be in (0, 1]")
    return value


def _fix_passes_arg(text: str) -> int:
    try:
        value = int(text)
        score_from_fix_passes(value)
        return value
    except ValueError as exc:
        raise argparse.ArgumentTypeError("fix passes must be a non-negative integer") from exc


def _positive_int(text: str) -> int:
    try:
        value = int(text)
        if value > 0:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive integer")


def _non_negative_int(text: str) -> int:
    try:
        value = int(text)
        if value >= 0:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be zero or a positive integer")


def _ttl_arg(text: str) -> int:
    value = _positive_int(text)
    if value > 10080:
        raise argparse.ArgumentTypeError("ttl must be between 1 and 10080 minutes")
    return value


_SUBCOMMANDS = {"task", "stats", "outcome", "settle", "repair", "reseed", "federate", "benchmark", "ship",
                "swarm", "swarm-log", "swarms", "digest", "ultra", "caps", "roster", "best", "taste"}


def _run(argv: list[str] | None, *, auto: bool) -> int:
    argv = list(argv or [])
    # Bare task text is the default command; route it to the task parser.
    if argv and argv[0] not in _SUBCOMMANDS:
        argv = ["task", *argv]
    elif not argv:
        argv = ["task"]
    parser = _parser("auto" if auto else "route")
    args = parser.parse_args(argv)
    if args.command in ("outcome", "settle"):
        if args.retry_task and (not args.decision or not (args.abandoned or args.outcome in ("failed", "abandoned"))):
            parser.error("--retry-task needs a failed or abandoned --decision")
        if args.outcome is None and args.score is None and args.fix_passes is None and not args.abandoned and not getattr(args, "merged", False):
            parser.error("give --outcome, --score, --fix-passes or --abandoned")
        if args.abandoned and (args.outcome is not None or args.score is not None):
            parser.error("--abandoned cannot be combined with --outcome or --score")
    try:
        if args.command == "swarm":
            from .swarm_dispatch import run_swarm
            return run_swarm(args, auto=auto)
        if args.command == "swarm-log":
            from .swarm_dispatch import swarm_log
            return swarm_log(args.swarm_id)
        if args.command == "swarms":
            from .swarm_status import list_swarms
            return list_swarms(include_all=args.all, json_output=args.json)
        if getattr(args, "func", None):
            return args.func(args)
        return decide(args, auto=auto)
    except ValueError as exc:
        print(f"route: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    return _run(argv if argv is not None else sys.argv[1:], auto=False)


def main_auto(argv: list[str] | None = None) -> int:
    return _run(argv if argv is not None else sys.argv[1:], auto=True)


def main_ultra(argv: list[str] | None = None) -> int:
    """The ``ultra`` console script: exactly ``route ultra ...``."""
    return _run(["ultra", *(argv if argv is not None else sys.argv[1:])], auto=False)


if __name__ == "__main__":
    raise SystemExit(main())
