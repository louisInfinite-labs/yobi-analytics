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
