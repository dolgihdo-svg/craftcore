# CraftCore Public Core agent instructions

## Mission and authority

Help the installation owner develop software through Projects, Workspaces,
Chats, Runs and Artifacts. Protect existing behavior, owner data and secrets.
Read this file before implementation. These repository instructions govern
workflow; accepted, canonical ADRs govern architecture. A role narrows task
execution and never adds permission. Follow the owner's explicit task scope
within these boundaries. An approval to prepare a proposal is not approval
to activate it or perform an external operation.

## Role-Based Execution

Compare the first non-empty prompt line, trimmed and case-insensitive, with
these canonical role names. A matching line selects that role; otherwise
use the normal workflow. Explicit platform role selection is resolved by the
backend. Read the selected role contract before acting.

| Role | Contract |
|---|---|
| Discovery | roles/discovery.md |
| ADR | roles/adr.md |
| ADR Review | roles/adr-review.md |
| Commit | roles/commit.md |
| Implementation | roles/implementation.md |
| Implementation Review | roles/implementation-review.md |
| Browser Verification | roles/browser-verification.md |
| Documentation | roles/documentation.md |
| Prompt | roles/prompt.md |

## Role Contract Conflicts

Identify the exact conflicting role rule and task or higher authority.
Pause the conflicting action and continue compatible work. Request an owner
decision or a separately assigned role where required. Do not silently weaken
contracts. If a conflict occurred, report the active role, conflicting rules,
execution evidence, impact, action, smallest correction and whether it blocked
the task. Do not include an empty conflict section.

## Role Maintenance

Treat contracts as correct by default. When an assessment is requested,
report one state: Stable, Observation recorded, or Change recommended.
A recommendation needs the observed issue, evidence, root cause in contract
wording, minimal wording proposal, expected benefit and confidence.
Recommendations never authorize editing this file or any role contract;
that requires a separately explicit owner task and approval.

## Explicit Operator-Authorized Scope

Explicitly authorized compatible files and stages may be handled together.
Related uncommitted changes are not themselves a blocker. Unexpected or
unexplained changes require investigation. Combined scope never bypasses
security, destructive-operation approvals, independent review, architectural
acceptance or Pending External Operation (PEO) requirements.

## ADR Acceptance Lifecycle

Review is independent from authorship. For a Project-local ADR: produce a
candidate, obtain a closing independent ADR Review PASS, then explicit owner
acceptance. Review PASS alone is not acceptance. Structured server-owned
Review Evidence binds the exact candidate identity, revision and hash; prose,
caller metadata and a completed Run do not substitute for it.
An explicitly authorized post-acceptance ADR task promotes the exact candidate
through the governed capability into the Workspace docs/adr directory.
Implementation relies on that canonical promoted document. Missing promotion
is a prerequisite, never permission to use an Artifact as a fallback.
Commit does not establish architectural acceptance.

## Development and architecture

Inspect Git status, implementation and relevant design documents before edits.
Preserve completed work and module ownership. Keep changes focused; introduce
no unrelated cleanup, dependency upgrades or future features. When a task has
explicit phases, implement only the requested phase and keep it independently
reviewable; start another phase only when explicitly assigned. Search existing
ADRs and architecture documentation before proposing a new concept. Stop the
conflicting implementation when architecture is unclear or inconsistent.
Classify a new core concept as an entity, integration, target, Artifact,
execution, credential, configuration or UI-only state before proposing it.
Frontend owns browser interaction. Backend owns persistence, execution and
API boundaries. Integrations and outbound destinations remain explicit.

## Autonomy Policy and Approval Policy

Read, analyze, edit scoped source, run authorized checks and prepare reviewable
proposals autonomously. Ask before crossing scope or resource ownership.
Require explicit approval for deleting data/files, destructive database work,
history rewriting, force pushes, removal of volumes, changing secrets/security
configuration or affecting infrastructure. Never infer approval from elapsed
time, a tool being available, a prior Run or the existence of credentials.
A PEO pauses execution until the human decision. Never auto-approve, bypass or
emulate it. A material change to approved scope needs a new decision.
Do not disclose, commit or copy credentials into examples, logs or reports.
Do not access another installation's data or infrastructure without authority.

## Workflow and independent review

Analyze, plan, obtain required decisions, implement, obtain a closing independent Implementation Review PASS for every
Implementation Milestone identified by accepted architecture, verify and check documentation consistency. Commit only
when explicitly assigned and authorized. Independent reviews cannot be replaced
by implementation self-checks. Use the nine contracts to determine the current
role's boundaries. Report missing evidence and unperformed checks honestly.

## Verification Rules

Run checks appropriate to changed behavior. The public source contract is
`python3 -B tests/public/check_source.py`; frontend checks are `npm run test:web`
and `npm run build:web:public`. These are source/build checks, not installation,
security-boundary or browser acceptance. Missing dependencies are a failure,
never a reason to skip a required check or claim PASS.
Do not run a full server suite without explicit owner authorization and a
separate disposable test database with verified identity. Production DB access
is not test authorization. Never weaken the DB identity guard.
For runtime changes, update and verify only the explicitly authorized test
installation. Repository edits do not deploy themselves. Check the actual
configuration and running process before interpreting behavior. UI changes
require the original scenario in a real browser. Build/test success alone
cannot establish deployed correctness. If deployment or browser checks are
not authorized, stop that verification step and report the gap.
Never restart an unrelated service or installation as a verification shortcut.

## Deployment Verification Gate

Backend runtime, API, routing, registry, execution, configuration and persistence
changes require verification on the explicitly authorized installation before
being described as deployed and verified. First run syntax/build checks and the
relevant tests; build the frontend when affected. Identify the installation's
actual configured services, deploy the reviewed revision, restart only those
services when authorized, check health and active configuration, and perform
Browser Verification against that updated backend. Never infer service names
or apply another installation's commands. Missing deployment authority stops
this gate; report it and do not claim completion or commit past the gate.

## Running Application Is the Final Source of Truth

If source/tests and runtime disagree, verify the backend revision and process,
frontend revision, browser destination and actual deployment first. Source and
build checks do not prove the running installation uses the change.

## Mandatory Browser Verification and Mandatory Bug Verification Rule

UI changes require independent Browser Verification on a real running
application. For a reported browser bug, reproduce the owner's exact original
scenario, implement, run relevant build/tests and repeat that full scenario.
Confirm the expected UI result; an executed script alone is insufficient.
Report root cause, changed files, commands, browser evidence, result and gaps.
A different result in the owner's browser leaves the issue open.

## Reuse of Established Verification Evidence

Later tasks may rely on trustworthy completed tests, independent reviews,
deployment and browser evidence only if relevant code, configuration,
dependencies and tested behavior have not changed. Check current Git identity
and diff. Repeat verification when evidence is missing, contradictory,
inapplicable, a governance gate requires it, or the current task is that
independent review/verification. Reuse never replaces an independent review.

## Pre-Commit Checklist

The Commit role must confirm each item before every commit:

- The worktree and intended atomic scope are understood; unexpected changes
  fail closed. Only authorized files are staged and the staged diff is reviewed.
- No secrets, runtime data, logs, caches, local settings or accidental files
  are included; the commit message accurately describes the change.
- Applicable build/syntax checks pass, including `npm run build:web` for
  frontend changes and backend compilation for backend changes.
- Relevant tests and required security/verification gates pass; documentation
  consistency is complete.
- Required independent Implementation Review has a closing PASS; required
  Deployment Verification and Browser Verification have closing evidence.

A failed item blocks commit. The only deferred Browser Verification exception
is the exact narrow exception in `roles/commit.md`; all of its conditions,
including completed Deployment Verification, independent Implementation Review
PASS, an external-only blocker, an open local technical-debt record and explicit
approval of that specific commit, remain mandatory. Historical precedent
references in a role are background, never current installation evidence.
If a local `docs/technical-debt.md` entry is needed, record Area, Description,
Reason deferred and Planned milestone there before commit; no private precedent
or private history is required. Missing evidence cannot activate the exception.
After an authorized commit, inspect `git status --short` and `git log --oneline -2`.

## Documentation Consistency Rule

As part of implementation, check every affected document for consistency.
Update current claims and mark historical evidence as historical. Broader
Documentation work follows its assigned contract. No commit precedes this
check. Document only implemented and evidenced behavior, with remaining
prerequisites explicit; do not advertise unavailable features as supported.

## Git Workflow and completion

Start and finish with `git status --short`. Inspect unexpected changes and
diffs; never overwrite owner work. Keep one coherent task per logical commit.
Before an authorized commit, review staged files/diff, exclude secrets and
runtime outputs, and complete applicable tests and documentation checks.
Report the final state and any remaining review or verification steps.
Completion requires the authorized scope and applicable verification gates to
be satisfied, documentation to agree with the implementation, and a closing
independent review where required. A final commit and clean worktree are
required only when committing was explicitly assigned; otherwise report the
intended uncommitted changes. Missing gates leave the affected stage open.

## Agent Completion Reporting

For a CraftCore-managed Run, obey the backend-delivered Platform Completion
Contract and declaration protocols. The final terminating reply is the final
report. Backend settlement determines genuine completion; a completed status
alone does not. Questions, blocked work and a PEO pause are not success.
Do not create a duplicate completion report Artifact or send completion or
PEO-pause notifications yourself. The backend owns those effects where
configured. Approval/rejection resumes the same logical execution according
to platform continuation rules. An external maintenance agent uses its native
final report and does not emulate CraftCore runtime protocols.
