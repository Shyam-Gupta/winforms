# Agent factory engine

The engine is the claim/review/merge loop that the vendored harness (`scripts/agent-factory/`, see
[adoption.md](adoption.md)) does not include yet. It lives in `scripts/agent-factory-engine/` (package `af_engine`) and
is configured by `.agent-factory/engine.toml`. Code and usage: [the package README](../../scripts/agent-factory-engine/README.md).

## What it does

One `factory-ready` issue becomes one job:

```text
intake → claim → fix → publish → test → review → (repair → test → review)* → gate → ready-for-review → close
```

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

`paused = true` stops new work; `halt = true` stops the engine entirely. Both are read from the profile.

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
| E1 | State store under `.factory/`, intent journal, controller lease, startup recovery | Done; reconcile is stubbed as `unknown` (parks jobs) until E2 |
| E2 | Forge operations on the fork, fake forge with fault injection, conformance suite | Not started |
| E3 | Copilot CLI session runner, deny list, caps, result contract | Not started |
| E4 | Build and test checks bound to the exact head | Not started |
| E5 | Gate as a pure function | Not started |
| E6 | Loop, intake and admission | Not started (`cycle` exits 3) |
| E7 | Pilot on the fork | Not started |
