# Safety incident: a guard test invoked real `git push`, `git fetch` and AWS CLI (2026-11-26)

Status: contained the same day. No remote change was found.

## What happened

While verifying a new offline test guard, the assistant (Claude) deliberately disabled one protection (subprocess handling) and reran the guard's self-tests,
to show they would fail. The self-tests probed with **real commands**. With the protection off, they ran for real, between about 16:56 and 17:06 JST:

| Command | Reach |
|---|---|
| `git fetch origin` | GitHub, with the owner's Git credentials |
| `git -C . push` | GitHub, with the owner's Git credentials; nothing to send because the branch matched the remote |
| `aws sts get-caller-identity` | AWS STS, with the literal fake key `testing` (config files pointed at nothing); output not captured, rejection expected |
| `curl https://example.invalid` and a shell form | name lookup of a reserved name |
| `node -e 0`, `echo` | local only |

## Rules broken

The standing instruction was no push (Git freeze) and no contact with Production. A push command was invoked. The AWS call used no real credential.

## Evidence of impact

- GitHub repository activity, read the same day: last change 2026-11-25T02:27:16Z (an earlier authorised push). Pull request 176 head unchanged and still
  Draft; no CI run on 2026-11-26.
- No remote-tracking ref moved (local reflog). `FETCH_HEAD` timestamps cannot attribute a fetch, because SourceTree was running and also fetches.
- Not checked: AWS-side records (by the owner's decision, no audit solely for this incident).

## Cause

The author wrote probes that were harmless only while the guard worked, then switched the guard off without first reviewing what each probe would do.

## Fix

1. A simulated outside world (`scripts/testing/outside_simulation.py`, `frontend/dashboard/e2e/helpers/offlineSimulation.cjs`) now lies under the guard in
   test sessions: with the guard off, outside traffic is answered locally and only Python and read-only local `git` can start.
2. Probes no longer name real services or programs; program probes point at an executable that does not exist; events are simulated.
3. The guard's `git` rule became an allowlist; its self-check sends nothing.
4. The mutation check refuses to run unless the simulated layer is in place.

## Rule going forward

A test of a safety control must be harmless when that control fails. Review every probe before any run with a protection disabled.

## Related events the same day

- Eight smoke-suite runs reached Production DynamoDB (reads attempted), Holodex and possibly YouTube from the developer checkout. The offline guard above
  also covers that path.
