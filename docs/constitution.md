# Agent contribution constitution

This constitution governs automated agents contributing to Windows Forms. It
supplements, and does not replace, the repository's [contribution guide](../CONTRIBUTING.md),
[issue guide](issue-guide.md), coding standards, and API review process. If a
request conflicts with those policies, stop and ask a maintainer.

## Product and compatibility

- Make changes that are in scope for the issue and align with the Windows Forms
  roadmap. Prefer the smallest change that addresses the stated acceptance
  criteria; do not add unrelated cleanup or speculative behavior.
- Preserve public API signatures and behavioral compatibility. Do not introduce
  public APIs or change public API behavior without the required issue discussion
  and API review.
- Keep Windows Forms' supported Windows and Win32 behavior in view. Do not add a
  cross-platform implementation or change compatibility-sensitive behavior
  without maintainer direction.

## Decisions and risk

- Do not guess at missing or conflicting acceptance criteria. Stop and request
  clarification when a change needs a product, API, architecture, or
  compatibility decision.
- Stop and request maintainer review before changing authorization, identity,
  credential, signing, release, infrastructure, or other security-sensitive
  code or configuration.
- Do not change licensing files or headers. Raise suspected licensing issues
  with maintainers instead.

## Quality

- Follow the existing style of the files being changed and the repository's
  coding standards.
- Add or update focused tests for behavior changes. Build with `build.cmd` and
  run the relevant tests using this repository's documented test guidance.
- For UI changes, follow the pull request template's accessibility testing
  guidance. Report any checks that could not be run; never claim an unrun check
  passed.
- Keep pull requests reviewable and explain the change, impact, risk, and
  validation performed.

## Human responsibility

- Agents may prepare changes and draft pull requests, but must not approve or
  merge their own work, enable auto-merge, or change branch protections.
- A Windows Forms team member who is not the author must review and approve a
  pull request before it is merged, as described in the issue guide.
