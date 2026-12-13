---
name: route
description: Decide where a task should run — Claude, Codex, Kimi, DeepSeek, a local model, or the free-llm proxy — from task shape, complexity, and live quota. Explains the decision and waits for confirmation before dispatching. Use when the user types /route or asks where a task should run.
---

# /route — decide and explain, wait for confirmation

## Conductor

The starting session keeps Jon's intent, the conversation, permissions and
the final word to Jon. Choose planning, building and review separately.
Before planning a hard build, run `route best plan`. Before judging delegated
work, run `route best review --exclude-family <author's family>` (for example,
`openai` for Codex). In Codex, add `--host codex` to each command.
Once confirmed, send the winner a self-contained brief and acceptance checks.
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

Run the routing engine on the user's task:

```sh
route <task text>
```

The command prints a JSON plan: `shape`, `tier`, `horizon` (`long` when the
task reads as hours of many-step work), `eligible` arms after veto and quota
gating, the `chosen` arm, and `why` (`veto:<name>`, `prior`, or `posterior`,
with `+long-horizon` when the cue floored the tier at `hard`).

Then:

1. **Explain the decision to the user in one short paragraph** — shape, tier,
   any veto that fired, which arms quota removed, and whether the choice came
   from the rule-table prior or from observed evidence.
2. If the plan says `dispatch: stay` (chosen arm matches the current host), do
   the task here. No dispatch confirmation is needed.
3. Otherwise the CLI asks for confirmation before dispatching. Surface its
   prompt to the user; dispatch only on an explicit yes. The CLI shells out to
   `claude --print --permission-mode auto` when delegating from Codex to Claude,
   or the existing `/codex`, `/kimi`, `/deepseek`, `/local-llm`, or `/free-llm`
   skills. Keep their existing dispatch commands.
4. **Grade the attempt you checked.** If an unpinned delegate fails, the
   CLI can ask to retry once on the next stronger eligible arm. Surface the
   prompt and wait for confirmation. Respect privacy and pins. If the retry
   says `stay`, do the work here.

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

**What the plan JSON tells you** (mention anything unusual when you explain the decision):

- `quota_adjustment`: a signed nudge per eligible arm. `+surplus:<arm>` means
  its pool is on course to leave quota unused at reset; `-pressure:<arm>` means
  it's on course to run out, or quotamax says `constrained`. Bounded at ±0.15;
  it never overrides a veto or the quota gate. Quota is probed with a 15 s
  timeout and cached for 5 minutes.
- `neighbours`: similar past tasks (local memory, never federated; all task
  tokens stored only as salted hashes) and how each arm scored on them. They
  count for this decision only.
- `shape_confidence: low` with a `suggest`: the classifier wasn't sure. Re-run
  with the suggested `--shape/--tier`, or `--llm-shape`, before dispatching.
  `shape_source: jev` / `tier_source: jev` mean the optional Jev classifier set them
  (`--no-jev` skips it once).
  Feature builds floor at `moderate`, or `hard` with three distinct component
  kinds (route, endpoint, migration, webhook, worker, test, flag).
- `removed_by_cost`: paid arms (deepseek) are only eligible when no included,
  free or local arm survives. That's a hard rule, not a sampling preference.

`--pool <name>` beats inference, `--no-acceptance` and `--cross-repo`.
Pinning another remote provider with `--private`, `--sensitive`, a configured
sensitive path or explicit `--needs-context` exits 2 without dispatch,
fallback or an impression. Pin the host or a local pool instead. This also
applies to swarm and /ultra unit pins. A remote pin over a credential
match alone or at critical quota still runs, with a warning on stderr and
`+pin-over-private-cue` or `+pin-at-critical` in `why`.

> “privacy wise, I'm happy to use public models for most stuff, unless I explicitly say so.” — Jon, 13 Dec 2026

“Customer data”, “medical records” and `.env` only add a `private-topic` cue
to the plan. Hosted models stay eligible. Use `--private` to keep unpinned
work on the host.

`--sensitive` sets the dataClass to `sensitive`: remote providers other than the
current host are vetoed at the eligibility stage, including `deepseek` and
`free`. The host and local arms survive, and local is PREFERRED — sensitive
work belongs on your own metal. A path allowlist in `~/.config/route/sensitive.toml`
(`paths = ["~/dev/clients/*"]`) marks tasks naming those files sensitive
without the flag. If nothing eligible survives, routing fails loudly — it
never falls back to a remote arm.

The `deepseek` arm is the **backstop**: pay-as-you-go real money via the
`/deepseek` skill (`code --dir . --model deepseek-v4-pro` for coding shapes,
`ask - --model deepseek-flash` with the task on stdin for batch). Its coding
prior remains Beta(4, 6); the `removed_by_cost` rule above enforces its backstop
role before sampling. Quota gating is the credit balance: quotamax's `backstop` block
(`available`/`low`), falling back to the skill's `balance --json` (exit 0 =
eligible); `--no-quota` skips the balance check but retains the cost rule.
Because it is remote, the sensitivity and privacy gates apply to it too.

The `free` arm: a fourth cost class (`free`, alongside `included`/`paid`/`local`)
that dispatches through the free-llm proxy on `127.0.0.1:8080` — hosted free
tiers at £0/month, rate-limited and REMOTE. It takes `batch:*` work plus
`coding:test`/`coding:review` only, and is eligible only while the proxy's
`/healthz` answers. Several free tiers train on submitted prompts, so
sensitive data is excluded from `free` before quota or the bandit are
consulted.

The safety net treats likely credentials as sensitive. Remove real secrets
before routing. If a public example triggers the check, `--open` clears the
match for routing, Jev and networking. The plan records `data_class_override`.
`--open` fails with `--sensitive`, `--private` or a `sensitive.toml` path.

Classification uses local rules by default. Setting `jev = true` under
`[classify]` in `~/.config/route/config.toml` or setting `ROUTE_JEV=1` enables
Jev classification. It sends open task text to an outside service and never
runs for private or sensitive tasks. Delegation sends the task to the selected
arm. Raw task text never persists in task memory. Federation exports shapes,
model identities and counts, never task text, hashes, file paths or repo
names. `route federate export` previews that payload and shares nothing.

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
route swarm manifest.json --host codex --plan-only
route swarm manifest.json --host codex
route swarm-log <swarm-id>
```

Use `--host claude` in Claude Code. `route swarm` asks once for the whole swarm;
`auto swarm` dispatches immediately. Same-cell units reuse a model until its
capacity is full, then spill to another eligible arm or queue. Non-pin vetoes
are held for you to handle. Each member runs in its own worktree and branch,
gets checked and commits its result. Review the summary and branches afterward.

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
