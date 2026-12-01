# F37 "On this day": release preparation report (2026-11-30 JST)

## Current state (after the blocker fixes, 2026-12-01)

| Question | Answer |
|---|---|
| Git | PR #179 merged into `develop` (`3526165`). PR #176 Draft, not merged. The 2026-12-01 fixes are committed after `292ad69` |
| CI | passed on `292ad69` (run 46403870836); the result for the later commits is on the pull request |
| Production website | `da73b2a92d814483` (read 2026-11-30); F37 absent |
| Test site | `ba349e0d76aa88a1`, F37 on, **synthetic data**, built before the fixes |
| Code findings | F1 to F4 [fixed](f37-security-review.md), not deployed; the review is not independent |
| IAM permissions | **not verified** |
| Ready for independent review? | **Yes**, once CI passes on the pushed head; the review must name that commit |
| Ready for a Production release? | **No.** Independent review, IAM verification, API deployment, real-API and real-data checks are open |

The remaining order is in [the release plan](f37-release-plan.md), "Safe sequence from here".

### Local verification of 2026-12-01 (simulated AWS, no network)

| Check | Result |
|---|---|
| Backend: everything under `tests/` except the untracked local harness | **4,976 passed, 0 failed, 3 skipped** (2 need POSIX, 1 a source file only on `develop`) |
| Frontend unit tests | 3,936 passed, 1 failed (`creatorDisplayOrderParity`, known, not in CI's list) |
| Type check, lint | passed; lint without errors |
| Browser: safety guard / On this day / against the real backend code | 15 of 15 / 57 of 57 / 66 of 66. The last suite first ran 63 of 66: one keyboard test pressed "down" on December, the last month; the test now presses "up" then |
| Rebuilt packages against today's live packages, switch unset and on | all checks passed; with data holding starts, the new writer packages keep all of them and the backfill run ids |
| API release package, 1,051 requests per data set | same answers as the branch, no server error, only read calls; the app's request code read the successful answers |
| Deliberately broken safety lines (15) | each caught by a test (one needed a new test) |

---

Everything below records the state **before** the Git integration and is kept as history.

## Verdict

| Question | Answer |
|---|---|
| Ready for commit, review and CI? | **Yes.** It needs your approval for the Git steps ([plan](f37-git-release-plan.md)) |
| Ready for a Production release? | **No.** The API route is not deployed, IAM is unconfirmed, nothing has run against the real API or real data, and CI has not run |
| Production Test version | `9ae5802ffce31101` (build `20261130T011353Z`), https://oshiyobi-prod-test.web.app, **synthetic data** |
| Production | Unchanged: `863fb6841ef884e8`; its 8 checked public files match the 2026-11-27 record |

**Synthetic-data and simulated-AWS results do not verify the Production API.**

Nothing was committed, pushed, merged or run in CI. No AWS resource or Production data was changed, and AWS was not contacted in this round. `HEAD` is still
`13b717e`; the stashes are unchanged; the Oshi Status / SEO folder holds the same 12 changes as the release it was approved in.

## Changes in this round

| Area | Change |
|---|---|
| Japanese wording | `過去の年の同じ日の動画を表示`, `過去の年の同じ日に該当する動画はありません`. The visible button label `過去の今日` is unchanged |
| 500-result note | `Showing the newest 500 results`, `僅顯示最新的 500 筆`, `新しい順に500件を表示中`. A backend test now checks that exactly the newest 500 are returned |
| Accessibility defect found and fixed | The button's accessible name did not contain its visible text, so speaking "On this day" could not activate it. The name is now `<label>: <description>` in each language; the tooltip and appearance are unchanged |
| Obsolete files | Removed 8 untracked files of the replaced sign-in and standalone-API designs (3 modules, 2 test files, 1 test helper, 2 IAM documents), their 2 CI lines and 1 ignore rule. Only each other, those lines and one "must not be used" test referred to them; no live route used them. Copies: evidence folder, `removed\` |
| Tests | Keyboard and accessible-name browser test (3 sizes x 3 languages), wording tests, newest-500 assertion, the same keyboard check in the live acceptance script |
| Documents | [Git release plan](f37-git-release-plan.md) (new), [Production plan](f37-release-plan.md) (release order, IAM checks, rate limiting, real-data acceptance, frontend parity gate), checklist updated |

## Test results

| Check | Result |
|---|---|
| **Full backend suite**, isolated Git copy with no remote, one complete run (08:55 to 09:15 JST) | **5,068 passed, 0 failed, 1 skipped** |
| The skipped test (needs a source file that is only on `develop`) | its file run separately with that file: 59 of 59 |
| Test count against the previous run (5,196) | lower by exactly the 127 tests of the removed files |
| Frontend unit tests, F37 | 3,925 passed, 1 failed (known, below) |
| Frontend unit tests, integrated (`develop` + F37 + Oshi Status / SEO) | 3,933 passed, 1 failed (the same) |
| Type check and build, F37 and integrated; lint, F37 | passed; lint has the same 31 warnings as before, no errors |
| Default build, F37 and integrated, 3 sizes x 3 languages | no On this day control, text or request |
| Safety-guard browser tests | 15 of 15 |
| On this day browser tests (desktop, tablet, phone) | **57 of 57**. First run 54 of 57: one assertion in a test I changed still expected the old tooltip |
| Browser tests against the real backend code on simulated AWS | 66 of 66 |
| Existing-site browser regression | 54 passed, 112 failed: the same 112 as the saved `develop` baseline, none new |
| Test data against the backend date logic | 5,856 answers, no difference |
| Standard Test site check | local 14 of 14, **live 15 of 15** |
| F37 acceptance (desktop, tablet, phone; English, Chinese, Japanese) | local 168 of 168, **live 168 of 168** |
| Deployed files | 20 of 20 identical to the build |
| Oshi Status and SEO | same titles, head tags, headings and text as the approved release; only the On this day button added |
| Integration rehearsal (nothing committed) | no conflict; every test file CI lists present; every new or changed test file listed |
| Release packages | API candidate rebuilt from the saved live package: same hash `WlnxCvmM...`. The 5 writer candidates still carry the current code |

Compatibility of the candidate API with the live API code (80 identical requests over 35 routes, simulated AWS) is from 2026-11-29; the API code has not
changed since.

### Known failures, not caused by F37

- `creatorDisplayOrderParity.test.ts`: one creator list differs from another by one entry. F37 does not touch those files.
- 112 existing-site browser tests fail the same way on `develop`; cause not diagnosed.
- Neither is in CI's test lists, so they will not show there. They remain unfixed.

## Not verified

- The real API Gateway, Lambda, IAM, CORS on errors, real data volume, latency and throttling.
- CI on Linux.
- Physical devices, Safari, Firefox and screen readers (only Chromium with emulated sizes; the accessible names were checked through the browser).
- Whether `develop` contains everything the live Production site serves (gate before any Production frontend release).
- AWS state after 2026-11-29.

## Blocked: needs your approval

The exact steps are in the two plans.

| Order | Step | Needs |
|---|---|---|
| 1 | Back up both folders; Oshi Status / SEO: commit, push, PR into `develop`, CI, merge | Git |
| 2 | F37: commit on its branch, merge `develop` into it, push (updates PR #176), CI, review, merge. Never merge PR #176 as it is now | Git |
| 3 | IAM verification (read only) | an AWS account administrator |
| 4 | API: code, then the public GET route, with a route limit of 5 per second, burst 10 | Production API |
| 5 | Real-data acceptance, uploads (R1 to R7) | reading the real API |
| 6 | Writer functions B0 to B3 | Production functions |
| 7 | Backfill: dry run, probe, pilot, batches (optional) | data writes, YouTube quota |
| 8 | Real-data acceptance, livestreams (R1 to R9) | as above |
| 9 | Production frontend with the switch on | Production Hosting |

## Owner decisions still open

| Topic | Current state |
|---|---|
| The new accessible name (`On this day: Show videos ...`) | applied; confirm, or ask for different wording |
| Chinese wording `歷年今日`, `顯示往年同一天的影片`, `僅顯示最新的 500 筆` | your sign-off |
| Month and day as numbers | kept |
| 22px controls on desktop and tablet (meet the WCAG 2.2 AA spacing exception), 32px on phones | kept |
| Icon-only button while open, 768 to 1600px | confirm in acceptance |
| `tests/f37_test_backend/` (cancelled test environment) | kept, left out of the commit set |
| `docs/incidents/` record | included in the commit set; drop it if you prefer |

## Other limitations

- Until the writers are deployed every livestream counts as undated.
- The route is read-only because of its code, not because of IAM; there is no response cache.
- An open page does not fetch a new daily catalog for a date already shown until the view is reopened or the date changes.
- Topic Tags still scroll sideways where they do not all fit.
- Test site: the video player is blocked, error states cannot be triggered by hand, the red badge covers some card text.

## Deployment record

| Released (UTC) | Version | Build | Note |
|---|---|---|---|
| 2026-11-27 07:18 | `a04669aa86024f42` | `20261127T071258Z` | Approved Oshi Status / SEO result, no F37 |
| 2026-11-29 05:20 | `bf98b2965ab21bce` | `20261129T041811Z` | F37 with the date rule |
| 2026-11-29 16:09 | `24bb92e484929063` | `20261129T155501Z` | F37 readiness fixes (rollback target) |
| 2026-11-30 01:27 | `9ae5802ffce31101` | `20261130T011353Z` | **Current** |

Evidence, scripts and backups are kept outside the repository.
