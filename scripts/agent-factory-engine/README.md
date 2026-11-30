# agent-factory-engine

The claim/review/merge engine (`af_engine`) for this repository's agent factory. It turns a `factory-ready` issue on
the fork into a gated pull request: claim, author session, publish, checks, independent review, repair, gate. It
follows the upstream agent-factory specs (loop, state, forge, gate, session) and lives next to the vendored harness
in `scripts/agent-factory/`, which it never modifies. See [docs/factory/engine.md](../../docs/factory/engine.md).

Python 3.11+, standard library only. Configuration: [`.agent-factory/engine.toml`](../../.agent-factory/engine.toml)
(strict: unknown keys are errors). State: `<root>/.factory/` (git-ignored).

## Run

From this directory (or with it on `PYTHONPATH`):

```powershell
cd scripts\agent-factory-engine
python -m af_engine --root ..\.. doctor            # host and repository prerequisites
python -m af_engine --root ..\.. status            # jobs, stages, parked reasons
python -m af_engine --root ..\.. stop <job>        # park a job for a person (keeps the claim)
python -m af_engine --root ..\.. resume <job>      # unpark a job
python -m af_engine --root ..\.. recheck <job> [--reset-repairs]   # discard cached checks at the job's head; re-run them
python -m af_engine --root ..\.. cycle             # one pass: lease, recovery, advance each job one step, intake
python -m af_engine --root ..\.. run --interval 300 [--max-cycles N]   # repeat; stops when .factory\stop exists
```

`cycle` reads policy from both the working tree and the base branch on the fork remote (F3) and applies the stricter
of the two. At `observe` it writes nothing and prints what it would do. Each job moves one recoverable step per cycle:

```text
claim → fix → publish → test → gate ⇄ review/repair → propose → ready → waiting → (merge) → close → release → done
```

Every forge write is journaled (intent → write → clear). The engine pushes only `factory/<job>` branches, and only to
`[forge] remote` after checking that its push URL is `[forge] url`. It never merges at `propose`: it marks the PR ready
and posts a gate summary, and a person merges. Local checks come from `[[checks]]` in the base branch's engine.toml.
After they pass, the targeted-tests check (`[tests]` and `[[test_targets]]`, also read from the base branch) runs
whole test projects, chosen by mapping the job's changed files to projects, with
`.dotnet\dotnet.exe test --project <p> --no-build`. A changed `require_for` file that no target covers fails the
check. See [docs/factory/engine.md](../../docs/factory/engine.md#checks).

Exit codes: `0` ok, `1` failure (doctor check failed, lease held, unknown job, a job error in the cycle, base branch
unreadable), `2` usage or config error (including a forge URL that is not allowed).

## Test

```powershell
cd scripts\agent-factory-engine
python -m unittest discover -s tests -v
```

## Status

| Phase | Scope | Status |
|---|---|---|
| E0 | CLI skeleton, strict `engine.toml`, harness lock check, `doctor` | Done |
| E1 | State store, intent journal, controller lease, recovery | Done |
| E2 | Forge ops (`GitHubForge`), `FakeForge` with fault injection, reconcile | Done; live conformance tests are opt-in (`AF_LIVE=1`) |
| E3 | Copilot CLI session runner | Done |
| E4 | Exact-head local checks | Done |
| E5 | Gate | Done |
| E6 | Loop, intake, admission, publish, `cycle`/`run` | Done; see known gaps in engine.md |
| E7 | Pilot on the fork | Not started |
