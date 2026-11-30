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
python -m af_engine --root ..\.. cycle             # one pass (E0/E1: lease + recovery only, exits 3)
```

Exit codes: `0` ok, `1` failure (doctor check failed, lease held, unknown job), `2` usage or config error, `3` loop not
implemented yet.

## Test

```powershell
cd scripts\agent-factory-engine
python -m unittest discover -s tests -v
```

## Status

| Phase | Scope | Status |
|---|---|---|
| E0 | CLI skeleton, strict `engine.toml`, harness lock check, `doctor` | Done |
| E1 | State store, intent journal, controller lease, recovery | Done (forge reconcile is stubbed as `unknown` until E2) |
| E2–E7 | Forge ops, sessions, checks, gate, loop, pilot | Not started |
