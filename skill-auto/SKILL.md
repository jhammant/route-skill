---
name: auto
description: Decide where a task should run and dispatch it immediately — no confirmation prompt. Use when the user types /auto or asks to just route and run a task without being asked first.
---

# /auto — decide and dispatch immediately

## Conductor

The starting session keeps Jon's intent, the conversation, permissions and
the final word to Jon. Choose planning, building and review separately.
Before planning a hard build, run `route best plan`. Before judging delegated
work, run `route best review --exclude-family <author's family>` (for example,
`openai` for Codex). In Codex, add `--host codex` to each command.
Hand the job to the winner with a self-contained brief and acceptance checks.
If it says `stay here`, do that job here. For long builds, check `route best long`
for a suggestion to move the whole job to another session.

## Host and executable

In Codex, pass `--host codex` on every task invocation; in Claude Code use
`--host claude`. `ROUTE_HOST` is an alternative when explicitly set. The
current host means "stay"; the other provider can receive a delegated task.
Use `route` and `auto` from the same installed package throughout a task,
including settlement. Check their resolved paths. Avoid stale checkout
executables and macOS `/sbin/route`.
Pass task text as a literal argument. Delegates do not inherit the parent
conversation; supply scope and acceptance checks, then review their results.

Same engine as `/route`, minus the confirmation step:

```sh
auto <task text>
```

The command classifies the task (shape + complexity tier), applies vetoes and
quota gating, lets the bandit pick among the surviving arms, prints the JSON
plan, and dispatches straight away — to `claude`, `codex`, `kimi`, `deepseek`,
`local-llm`, or `free-llm`, or `stay` when the task belongs here. Codex-to-Claude
delegation uses `claude --print --permission-mode auto`; other arms retain
their existing dispatch commands.

`deepseek` is the paid backstop: it is only eligible when no included, free or
local arm survives (a hard rule). When those alternatives are unavailable,
DeepSeek can take the task if it survives the remaining gates. It is gated by
its credit balance (quotamax's `backstop` block, or the skill's
`balance --json` as fallback) and vetoed by `--sensitive`/`--private` like
any remote pool.

Long-horizon tasks (`until all tests pass`, `every call site`, `whole
codebase`, `overnight`) floor the tier at `hard` and favour `codex`, which
runs GPT-6 Astra. Pass `--tier hard` when a task is plainly hours-long but
the cue did not fire.

If a delegate fails, the CLI retries once on the next stronger eligible
arm, respecting privacy, quota and pins. If it says `stay`, take over here.
Do not launch a second retry.

## Record the result

Use the **last attempt's** `decision_id`, model and effort. Each retry has a
new ID linked to the first. After checking the work, pick the matching command.

```sh
route settle --decision <id> --fix-passes <N> --merged
route outcome --decision <id> --outcome tests-passed
route outcome --decision <id> --outcome review-clean
route outcome --decision <id> --outcome accepted
route settle --decision <id> --abandoned --retry-task "<original brief>"
```

A successful exit means `completed` only. Ungraded attempts expire after
seven days without a penalty. Host acceptance alone carries half a trial.
Passed tests, a clean review or a merge carry a full trial. Count repair
passes honestly. Zero, one, two, three and four or more earn 1, 0.7, 0.4,
0.1 and 0. Abandonment earns zero. Report infrastructure or quota problems
as `--outcome infrastructure` or `--outcome capped` to keep them neutral.

For a delayed retry, pass the exact original brief in the original directory.
Without it Route can record the failure but cannot replay the task. Reuse the
ID to correct a grade. Omitting `--decision` **always creates another decision**.
Only use that form for a direct delegation, with `--shape`, `--tier`, the
actual `--arm`, `--model`, `--effort` and `--source codex|kimi|cs`.

A changed model name, version or quantisation starts from priors. Use
`route stats --history` to inspect old counts. If Route warns about impossible
counts, `route repair` backs them up before clamping them.

The router also nudges toward pools with quota about to expire unused and away
from pools on course to run out (`quota_adjustment` in the plan). The quota
probe has a 15 s timeout and a 5-minute cache. A plan with
`shape_confidence: low` should be re-run with its `suggest`ed `--shape/--tier`
or `--llm-shape`. Feature builds floor at `moderate`, or `hard` when they name
three distinct component kinds (route, endpoint, migration, webhook, worker,
test, flag). Similar settled tasks appear in `neighbours`; their evidence is
temporary, and the local hashed-token memory never federates.

When enabled with `jev = true` under `[classify]` in `~/.config/route/config.toml`
or `ROUTE_JEV=1`, Jev classification sends open task text to an outside service.
It never runs for private or sensitive tasks. Use `--no-jev` to skip it once.
`shape_source: jev` and `tier_source: jev` show which estimates came from Jev.

Codex runs in a `workspace-write` sandbox with the network off, local sockets
included, so a job whose tests open a port fails there. Pass `--allow-network` to
turn the network on for that one Codex run (`-c sandbox_workspace_write.network_access=true`;
`~/.codex/config.toml` is never changed). Use it only when the brief needs sockets
and touches nothing sensitive. It is refused with `--sensitive`, other pools ignore
it, and the plan records `allow_network: true`. Run the final test pass yourself either way.

> “privacy wise, I'm happy to use public models for most stuff, unless I explicitly say so.” — Jon, 13 Dec 2026

“Customer data”, “medical records” and `.env` only add a `private-topic` cue
to the plan. Hosted models stay eligible. Likely credentials trigger the
safety net and block Jev and `--allow-network`. Remove real secrets before
routing. For a public example, `--open` clears the credential match and
records `data_class_override`. It fails with `--sensitive`, `--private` or a
`sensitive.toml` path.

Rules that still apply in auto mode:

- `--pool` cannot pin another remote provider with `--private`, `--sensitive`,
  a path listed in `sensitive.toml`, or explicit `--needs-context`. This also
  applies to swarm and /ultra unit pins. A refusal exits 2 before dispatch,
  with no fallback or impression. Pin the host or a local pool instead.
- A remote pin can override a credential match alone and spend critical
  quota. Each produces a warning on stderr and a marker in `why`
  (`+pin-over-private-cue` or `+pin-at-critical`). Other inferred cues still
  yield to a pin. Host and local pins are unchanged.
- Without a pin, context, cross-repo, private and acceptance vetoes keep the
  task on the host. Sensitive tasks prefer local arms and exclude other remote
  providers. Critical quota removes an arm before selection. If none survive,
  open tasks stay on the host and sensitive tasks fail.
- `/auto` never triggers paid provisioning — no spinning up rented GPUs.

If you want to see the decision before it runs, use `/route` instead.

## A second Claude subscription, and handoff context

`claude-work` pools (`claude-work`, `claude-work-fable`, `claude-work-sonnet`)
are headless Claude Code workers on a second subscription. They dispatch
through [claude-work](https://github.com/jhammant/claude-work), which hands that account's token (stored by
`claude-work login`) to `claude` for that process only; the main login is
untouched. Workers start with no MCP servers. quotamax reports the account as
the `claude-work` pool and its Fable week as `claude-work:Fable`, so a spent
Fable week removes only the Fable arm. `claude-work-fable` starts unfavoured:
pin it with `--pool claude-work-fable` for hard units. Config:
`examples/claude-work-pools.toml`.

`--context` sets what a delegate gets beyond the task text:

- `brief` (default): nothing. Write the scope and the acceptance check into the task.
- `digest`: this conversation minus tool output (usually 2-10% of it, mid-turn
  messages included), written owner-only under the state dir and named at the
  top of the task. Works for every arm. It carries the conversation's text, so
  pass `--sensitive` when the conversation held private data.
- `fork`: the whole session via `--resume <id> --fork-session`, Claude Code
  arms only (others get a digest). Cheap only on the same account and model:
  the prompt cache is scoped to both, so a fork to `claude-work` bills every
  token of the session uncached. Use it when the reasoning trail matters.

The session defaults to `CLAUDE_CODE_SESSION_ID` (this one); `--session` picks
another. `route digest` prints a digest for handing to anything by hand.

## Swarms

If the plan's `swarm.suggested` is true, or you can see the task splits into
independent units that each have a check, write the manifest (one unit per
independent piece, each with its own `check`, plus shared interface notes in
`shared`) and run `route swarm` / `auto swarm`. Otherwise dispatch normally.
Don't swarm sequential work.

When the user says to swarm (or not to), pass `--swarm`/`--no-swarm` on the task
command; when they name a model for the swarm, pass `--pool`. An explicit
override beats detection, including quota caps on the hint. The manifest has
`name`, `repo` (default `.`), `base` (default `HEAD`), `shared`, and `units`.
Each unit needs a unique lowercase alphanumeric/hyphen `id` (1–32 characters,
not `hub`), `task`, and `check`. A unit may supply `shape`, `tier` and a `pool`
that overrides the swarm pool. The manifest or a unit may set `private`,
`sensitive` and `needs_context`. A unit cannot clear a run's remote restriction.

```bash
auto swarm manifest.json --host codex --plan-only
auto swarm manifest.json --host codex
auto swarm manifest.json --host codex --pool kimi
route swarm-log <swarm-id>
```

Use `--host claude` in Claude Code. `auto swarm` dispatches without confirmation;
`route swarm` asks once. Same-cell units reuse an arm until capacity is full,
then spill to another eligible arm or queue. Non-pin vetoes are held for you
to handle. Every member has its own worktree and branch, acceptance check,
and committed result; review the summary and branches afterward.

a-mail addresses are printed so the orchestrating session can message members
with its own amail tools. Members get a peer roster and hub, with group
broadcast when supported; `route swarm-log` reads the hub transcript. Use
`--no-amail` to disable it. Batch/stdin units have no channel. `--max-parallel`
(default 4), `--ttl` (120 minutes), `--unit-timeout` (3600 seconds), and
`--check-timeout` (600 seconds) bound the run. `--allow-network` is Codex-only
and refused for sensitive units. Swarm outcomes are already settled as one
trial per `(shape, tier, arm, model)` group. Do not settle units separately.
A failed unpinned unit can retry once in its worktree. Check `previous_attempt`
in the summary before taking further action.

**Watching a swarm:** Each swarm directory has an atomically updated, private
`status.json` following the `route-swarm-status/1` contract, with unit states,
running PIDs and channel message counts; it contains no tokens or credentials
paths. `route swarms` / `auto swarms` lists the last 24 hours, newest first;
use `--all` for older runs and `--json` for raw status records. A dead
coordinator appears as `stopped?` in the text view. atc shows swarms live.
