# Agent factory engine

The engine is the claim/review/merge loop that the vendored harness (`scripts/agent-factory/`, see
[adoption.md](adoption.md)) does not include yet. It lives in `scripts/agent-factory-engine/` (package `af_engine`) and
is configured by `.agent-factory/engine.toml`. Code and usage: [the package README](../../scripts/agent-factory-engine/README.md).

## What it does

One `factory-ready` issue becomes one job:

```text
intake → claim → fix → publish → test → gate ⇄ review / repair → propose → ready → waiting → (merge) → close → release → done
```

Each cycle advances every job by at most one recoverable step. Intake admits open issues on the fork that carry the
ready label, in the order the forge returns them (oldest first). It skips items already tracked, items carrying the
hold label, and items someone else has claimed, up to `max_jobs` active jobs. At `propose` the engine marks the draft
PR ready and posts a gate summary comment. When a person merges the PR, the engine closes the issue, releases the
claim and removes the worktree. If the PR is closed unmerged, the engine releases the claim and parks the job for a
person. Parked jobs are still watched for a merge or close. `auto` parks retry with exponential backoff
(`retry_minutes`, doubling, capped at 6 hours) and become `human` after `max_attempts`. An exception in one job is
recorded and retried without stopping the cycle.

Every forge write is preceded by a durable intent (F10). On start the engine reconciles each pending intent against
the forge before doing anything new (F12). A job that cannot continue is parked with a reason and a class: `auto`
(the engine retries) or `human` (a person must act). An unreadable job record blocks new work rather than being
ignored.

## Safety rules

- **Fork only.** Writes go only to URLs in `[forge] allow` (default: `https://github.com/Shyam-Gupta/winforms`).
  `https://github.com/dotnet/winforms` is always refused, even if listed.
- **Human-review paths (F4)** are built in and can only be extended by `[guardrails] human_review_paths`:
  `.agent-factory/**`, `.github/**`, `eng/**`, `azure-pipelines*.yml`, `scripts/agent-factory/**`,
  `scripts/agent-factory-engine/**`, `docs/constitution.md`, `docs/factory/**`, `**/PublicAPI.*.txt`, `**/*.props`,
  `**/*.targets`, `global.json`, `NuGet.config`, `**/*.csproj`.
- **Denied tools.** Every session gets a minimum `--deny-tool` list (git push/merge/remote, gh, az, curl, wget,
  Invoke-WebRequest, Invoke-RestMethod); roles can add to it, never remove.
- **Independent review (F2).** Author and reviewer must be configured with different models.
- **One controller.** An exclusive OS file lock on `.factory/controller.lock` is held for the process lifetime; a
  second controller fails fast, and a crash releases the lock.
- **Strict config.** Unknown keys, wrong types and unknown values in `engine.toml` are errors.

## Autonomy

| Level | Engine may |
|---|---|
| `observe` (default) | Write nothing, run no sessions; report what it would do |
| `propose` (this repo) | Claim, run sessions, open a draft PR, gate it, mark it ready for review; a person merges |
| `merge-low-risk` | Also merge exact-head changes within the low-risk size limits, if `merge_strategy = "direct"` |
| `merge-within-policy` | Also merge any change the gate allows, if `merge_strategy = "direct"` |

`paused = true` stops new work; `halt = true` stops the engine entirely. The engine reads both from the working tree
and from `engine.toml` on the base branch of the fork remote (F3), and either copy can pause or halt it. The same goes
for the rest of the policy: it uses the lower autonomy level, the smaller limits, the union of human-review paths, and
the base branch's `[[checks]]`. If the base branch has no `engine.toml`, the gate refuses.

## Publishing

The engine pushes only `factory/<job>` branches, and only to `[forge] remote` (default `fork`). Before every push it
checks that the remote's fetch and push URLs normalize to `[forge] url`, and refuses otherwise. It uses
`--force-with-lease` only on its own job branch, and only against the head it last pushed. Sessions never push:
`git push` is on the deny list.

## Divergence from upstream agent-factory

- **Lives in the fork,** as a separate package next to the vendored harness, instead of in the upstream engine.
  Vendored files are untouched so `harness.lock` stays valid; doctor and the tests verify the lock hash.
- **Native Windows controller.** WinForms builds need Windows, so the controller runs on the Windows dev box, not WSL.
  The lease uses `msvcrt.locking`; directory fsync after rename is skipped on Windows.
- **No separate-OS-user containment yet.** Sessions will run as the same user; forge credentials are kept out of the
  session environment only (planned for E3, recorded as a known gap).
- **Forge URL comes from `engine.toml`,** not `profile.toml`'s `[repository] url`, which still names dotnet/winforms
  for the vendored validator.
- **The harness lock hash is over the bytes on disk.** On this checkout that means CRLF line endings
  (`core.autocrlf = true`); an LF checkout of the same commit would not match.

## Phase status

| Phase | Scope | Status |
|---|---|---|
| E0 | Package skeleton, CLI (`cycle`, `run`, `status`, `stop`, `resume`, `doctor`), strict `engine.toml`, lock-hash check | Done |
| E1 | State store under `.factory/`, intent journal, controller lease, startup recovery | Done |
| E2 | Forge operations on the fork, fake forge with fault injection, conformance suite | Done; live conformance is opt-in (`AF_LIVE=1`); its read-only checks passed once against the fork |
| E3 | Copilot CLI session runner, deny list, caps, result contract | Done |
| E4 | Build and test checks bound to the exact head | Done |
| E5 | Gate as a pure function | Done |
| E6 | Loop, intake and admission; `cycle`, `run`; doctor checks Copilot CLI flags and the fork remote | Done |
| E7 | Pilot on the fork | In progress: `observe` dry run done; live `propose` run not yet done |

### Pilot evidence

- The engine is on fork `main` (`aef64700e`), so the base-branch `engine.toml` and checks exist there.
- `doctor` passed 11 of 11 checks on the dev box, with Copilot CLI 1.0.117.
- Issues were enabled on the fork, the `factory-ready` and `factory-hold` labels were created, and issues #3–#5 were seeded.
- An `observe` cycle (autonomy lowered in the working tree only) reported "would admit item #3", the oldest issue, within `max_jobs = 1`. It wrote nothing: no assignee, comment, branch, PR or job record.
- Still to do: a live `propose` run (draft PR, checks, independent review, ready for review). After it, confirm the Copilot CLI usage-file format, `--autopilot` combined with `-p`, and GraphQL mark-ready.

## Known gaps

- Marking a PR ready (GraphQL), merging and the other `GitHubForge` writes have only been exercised against
  `FakeForge`. The live conformance suite has not been run.
- The Copilot CLI usage file format and its credit units are assumed, not verified against a real session. A session
  whose usage cannot be read, including a failed one, makes the gate hold the job for a person (F7).
- The push guard checks remote URLs only. It does not contain git credential helpers or `url.*.insteadOf` rewrites,
  and sessions run as the same OS user as the controller.
- A job held for a person keeps its `max_jobs` slot until it is resumed, released or finished.
- If the engine crashes after a publish lands but before the intent clears, recovery advances the job from the forge's
  view. The next cycle then fills in the published head and change number again.
- Intake order is whatever order the forge's item listing returns.
