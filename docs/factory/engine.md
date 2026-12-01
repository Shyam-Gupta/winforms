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

## Checks

Local checks run in the job worktree at the exact published head. The head is verified before and after each one, and
each result is cached under `.factory/checks/<head>/`, which the worktree cannot reach. Their definitions are read
from the base commit's `engine.toml` (F3), never from the change. Each timeout is capped at `step_minutes`.

1. **`[[checks]]`** (this repo: `build`, which runs `build.cmd`). These run in order.
2. **Targeted tests** (check id `tests`). This check runs only when the base `engine.toml` has `[tests]` or
   `[[test_targets]]`:

   ```toml
   [tests]
   require_for = ["src/**/*.cs", "src/**/*.vb"]   # changed code here must map to a target
   exempt = ["src/test/integration/**"]          # optional: excused from require_for
   retry_failures = true                          # optional (default true): re-run failed tests once at head
   baseline = true                                # optional (default true): run what still fails at the base
   max_retry = 50                                 # optional (default 50): more failed tests than this: no triage

   [[test_targets]]
   id = "winforms"
   paths = ["src/System.Windows.Forms/**", "src/test/unit/System.Windows.Forms/**"]
   project = "src/test/unit/System.Windows.Forms/System.Windows.Forms.Tests.csproj"
   timeout = 3600                                 # optional, seconds; capped at step_minutes
   ```

   **Validation.** Unknown keys, duplicate ids or projects, and empty or absolute globs are errors, as are globs
   containing `..`. A `project` must be a relative path with forward slashes, without `.` or `..` segments, and must
   end in `.csproj` or `.vbproj`. When targets are configured, `tests` is a reserved `[[checks]]` id.

   **Selection.** The changed files are `git diff --name-only base...head` (merge-base semantics), computed by the
   engine in the worktree. They are matched with the same glob rules as `human_review_paths`. Every target with at
   least one matching file is selected, in config order.

   **Running.** Each selected project runs whole, not per class, as
   `.dotnet\dotnet.exe test --project <project> --no-build -- --results-directory <dir> --report-trx ...`, with
   these settings:
   - the working directory is the worktree;
   - the environment is scrubbed, with `DOTNET_ROOT` and the front of `PATH` set to the worktree's `.dotnet`;
   - each project's log is written to `.factory/checks/<head>/tests-<id>.log`, and its TRX report to
     `tests-<id>-trx/` next to it.

   `--project` is used because `global.json` selects Microsoft.Testing.Platform, and in that mode `dotnet test` takes
   the project through `--project`.

   **Triage of failed tests.** A run that exits with "tests failed" (code 2) has its failed tests read from the TRX
   report, or from the log's `failed <name> (<duration>)` lines when there is no TRX. Then:
   1. **Retry** (`retry_failures`). The failed tests run once more at the head, filtered with `--filter-method`
      (the display name without its argument list; batched). A test that now passes is *flaky*.
   2. **Baseline** (`baseline`). The tests still failing run at `git merge-base base head`, in a detached worktree
      `.factory/baseline/<sha>` built with the trusted `build` check. A test whose exact display name also fails
      there is *pre-existing*. The worktree, its build and each run's failures are cached in
      `.factory/baseline/<sha>.json`, so other jobs on the same base reuse them.
   3. Only the remaining *new* failures fail the check, and only they go into the repair prompt.

   Missing information never passes: a crash, timeout or other exit code, a failed run with no identifiable test,
   fewer identified failures than the summary's `failed:` count, more than `max_retry` distinct failures in a project,
   or a baseline that cannot be checked out, built or run all fail the check with the reason. Retry and baseline logs
   go next to the head's (`tests-<id>-retry.log`, `tests-<id>-baseline.log`). For the merge of the local and base
   copies, turning `retry_failures` or `baseline` off and a lower `max_retry` are stricter, and the stricter wins.

   **Outcomes:**
   - No target is selected (for example, a docs-only change): the check passes with "no targeted tests selected".
   - A `require_for` file that is not exempt matches no target: the check fails with "no test target for …".
   - A mapped project is missing at head, resolves outside the worktree, or `.dotnet\dotnet.exe` is missing: the
     check fails with that reason.
   - Any project has new failures, or fails without identified tests, or times out: the check fails. The reason lists
     the projects with counts (for example "1 new failure; 3 flaky, 12 pre-existing at base <sha>"). The repair
     prompt gets the new failures' names and messages, or a bounded log excerpt when no test was identified.
   - Every project passes, or its failures are all flaky or pre-existing: the check passes with
     "passed: <projects>" and the triage counts.
   - An earlier check (the build) did not pass: the tests are not run, and the check reports "not run" (blocked).
     This counts as a failure, so the gate repairs or holds rather than waiting.

   **Caching.** A result is cached per head, selected project set and triage policy (including the base and the
   build definition), so a different selection at the same head reruns.

Failed checks feed the repair prompt, including the test excerpt. The gate summary comment lists each check, and for
`tests` it also gives the reason (which projects passed, or "no targeted tests selected") and, when tests were
triaged, the flaky and pre-existing test names (up to 20 per list).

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
| E0 | Package skeleton, CLI (`cycle`, `run`, `status`, `stop`, `resume`, `recheck`, `doctor`), strict `engine.toml`, lock-hash check | Done |
| E1 | State store under `.factory/`, intent journal, controller lease, startup recovery | Done |
| E2 | Forge operations on the fork, fake forge with fault injection, conformance suite | Done; live conformance is opt-in (`AF_LIVE=1`); its read-only checks passed once against the fork |
| E3 | Copilot CLI session runner, deny list, caps, result contract | Done |
| E4 | Build and test checks bound to the exact head | Done |
| E5 | Gate as a pure function | Done |
| E6 | Loop, intake and admission; `cycle`, `run`; doctor checks Copilot CLI flags and the fork remote | Done |
| E7 | Pilot on the fork | Done: `observe` dry run and a live `propose` run on five issues |

### Pilot evidence

- The engine is on fork `main` (`aef64700e`), so the base-branch `engine.toml` and checks exist there.
- `doctor` passed 11 of 11 checks on the dev box, with Copilot CLI 1.0.117.
- Issues were enabled on the fork, the `factory-ready` and `factory-hold` labels were created, and issues #3–#5 were seeded.
- An `observe` cycle (autonomy lowered in the working tree only) reported "would admit item #3", the oldest issue, within `max_jobs = 1`. It wrote nothing: no assignee, comment, branch, PR or job record.
- Live `propose` run: five randomly picked upstream `priority-2` issues were copied to the fork as #6–#10.
  - #6, #7 and #9 went through claim, fix, draft PR, build, targeted tests, independent review (approve), gate `ready`, mark-ready and the gate summary comment. They are PRs #11, #12 and #13, waiting for a person to merge.
  - #8 (replacing `WebClient` in VB `Network`) and #10 (VB ambiguity of `Control.Invoke` overloads) are held: the author reported that they need maintainer or API decisions.
  - Author plus reviewer usage was 39–56 AI credits per PR.
  - The Copilot CLI usage file, `--autopilot` with `-p`, and GraphQL mark-ready all worked as expected.
- Bugs found and fixed during the run:
  - The scrubbed environment dropped `OS`, so Arcade took its non-Windows path and `build.cmd` failed (`5b62e8869`).
  - There was no way to re-run checks after an environment failure, so `recheck` was added, and job builds now share the NuGet cache (`aa6fdef39`).
  - Desktop-dependent tests such as `ScreenTests` failed on every change, so targeted tests became baseline-aware (`e5fead769`).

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
- Targeted-test selection only matches paths. There is no project dependency graph, so a change to
  `System.Private.Windows.Core` runs the Core tests but not the WinForms tests that consume it. Test projects run
  whole: there is no per-class filtering, and there is no `max_projects` cap.
- Test triage matches tests by display name. A retry filters by method, so it reruns every case of a failed theory;
  in log-fallback mode (no TRX), a retry counts as flaky only if the whole filtered run passes. `max_retry` applies
  per project. Baseline worktrees under `.factory/baseline/` are never cleaned up automatically and hold a full
  build each; two controllers sharing one `.factory` are not coordinated on them.
- Only the test *selection* is trusted. `build.cmd`, the restored `.dotnet` SDK, MSBuild files and the test code all
  come from the head under test. This is why `eng/**`, `**/*.props`, `**/*.targets`, `**/*.csproj`, `global.json`,
  `scripts/agent-factory*/**` and `.agent-factory/**` are built-in F4 human-review paths: a change that edits them
  cannot pass the gate unattended. This repo's `engine.toml` adds `**/*.vbproj`, `**/*.cmd`, `**/*.ps1` and `**/*.sh`
  (including `build.cmd`) through `human_review_paths`. They are not on the built-in list.
- The checks diff against the job's recorded base (local git), while the gate's F4 path check uses the forge's
  changed-files list. Both use merge-base semantics, but they are separate sources.
