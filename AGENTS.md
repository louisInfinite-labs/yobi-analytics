## Execution ownership and strict scope lock

- ChatGPT/Codex is responsible only for writing tasks and independently accepting or rejecting Claude Code results.
- Claude Code is responsible for implementation, focused verification and local commits only when the current user task explicitly authorizes them.
- Every task is strictly limited to the exact objective, branch and findings explicitly named in the current user request.
- Do not search for unrelated problems, perform opportunistic fixes, refactor adjacent code, add unrelated tests, or modify files that are not necessary for the current objective.
- Findings outside the current scope must only be reported. Do not fix them without a new explicit user instruction.
- Run only checks directly required by the files changed and the current task.
- Do not run a full suite, scanners, broad browser matrices, mutation or negative-control batches, background monitors, or a complete pre-push gate unless the current user task explicitly requires them.
- A documentation-only correction does not require rerunning the full test suite when production code, tests, contracts, migrations and permissions are unchanged. Run only the directly required document, encoding, diff and live-ruleset checks.
- Do not automatically apply the mandatory pre-push gate to every small follow-up correction. Apply it only when the current task is the final pre-push acceptance or explicitly requests that gate.
- When the user requests cancellation, stop the named work immediately and clean up only the processes and temporary resources created by that work.
- Never expand a task “for completeness”. Completion means only the exact requested scope has been implemented and verified.
- Do not claim completion when the new change conflicts with existing production logic, contracts, permanent documentation or current branch behaviour. Report the conflict and stop unless resolving it is explicitly within scope.

## Three-role delivery workflow

Every development task goes through three stages before the final report: Developer, then QA, then Reviewer. A failed stage goes back: fix, retest, re-review. The scope lock above still applies.

- Developer: inspect before editing; make the smallest complete change; update affected tests (unit and E2E), fixtures, translations, CI lists and docs; search for references to removed behaviour; check the diff; run lint, type checks and focused tests.
- QA: verify behaviour against the requirements, not the developer's claims; cover success, failure, empty and boundary states, plus responsive layout, accessibility and EN / zh-TW / JA where relevant; check the Test site when the task deploys; keep emulation separate from physical iPhone verification.
- Reviewer: review the whole diff and PR scope, regressions, security, obsolete references, missing tests, unresolved risks, QA evidence, required CI on the final head, acceptance records and that Production was not touched without authorization. Verdict: APPROVED or BLOCKED.
- Use separate subagents for QA and Reviewer when available. Otherwise do separate passes and do not claim independent verification.
- CI still running is reported as BLOCKED / CI PENDING, never PASS or MERGED. Never bypass required checks.

Final report: (1) Developer PASS/FAIL with summary, (2) QA PASS/FAIL with evidence, (3) Reviewer APPROVED/BLOCKED, (4) branch, commit, PR, CI and merge SHA, (5) Test and Production deployment status, (6) outstanding issues or NONE, (7) verdict COMPLETE / BLOCKED / PENDING. Send progress reports only when user input is needed or a material blocker occurs.
