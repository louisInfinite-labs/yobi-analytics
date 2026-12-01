# F37 and Oshi Status / SEO: Git release plan

## Status (2026-12-01): steps 1 to 3 are done; step 4 is open

| Step | Result |
|---|---|
| 1. Oshi Status / SEO | PR #179, merged into `develop` with merge commit `3526165` (tree `854cfbe`) |
| 2. F37 commits | on `feat/f37_actual_start_on_this_day`, up to `3ef961c` |
| 3. `develop` into F37 | merge commit `292ad69` (tree `e3f3647`), pushed; CI run 46403870836 passed |
| 3a. Release blockers (writer switch, F2, F4) | committed after `292ad69` (approved 2026-12-01): one commit for code, tests and the CI list, one for the documents. CI results are on the pull request |
| 4. Review and merge PR #176 | **open**: Draft, no independent review recorded |

Left out of Git on purpose and kept on disk: `HOMEPAGE_SWITCH_DEFAULT_MAIN_OSHI.txt`, `tests/f37_test_backend/`.

Every step that commits, pushes, opens or updates a pull request, triggers CI or merges needs your approval. The rest of this page is the original plan,
with facts read before it ran.

## Where the work is now

| Line of work | Place | State |
|---|---|---|
| F37 | this checkout, `feat/f37_actual_start_on_this_day`, head `13b717e` (local and GitHub) | PR #176: Draft, into `develop`, 4 commits. **Most of the current F37 work is uncommitted**, so the PR is outdated |
| Oshi Status / SEO | folder `yobi-analytics-oshi-status-text`, `fix/oshi_status_explanatory_text`, head `857a079` | 12 changed files, **all uncommitted**; branch not on GitHub |
| `develop` | GitHub, `857a079` | 4 commits past F37's base `ac889f0`: two documents |

No file is changed by more than one of the three. A rehearsal in a throwaway copy (no remote, nothing committed) put F37 and then Oshi Status / SEO on
`develop` with no conflict, and every test file CI lists was present.

## Rules that protect the uncommitted work

- Do not merge PR #176 as it is.
- Until both lines are committed: no `stash`, `checkout -- <file>`, `restore`, `reset`, `clean`, discard button or branch switch in either folder, and do
  not delete or move either folder.
- Do not rebase the F37 branch: it is already on GitHub. Merge `develop` into it instead.
- Commit by choosing the listed files. Never "stage all".

## Step 0: backup (changes nothing in Git)

```powershell
$Backup = "$env:F37_WORK\git-backup-$(Get-Date -Format yyyyMMdd-HHmm)"; New-Item -ItemType Directory $Backup | Out-Null
foreach ($Tree in 'yobi-analytics', 'yobi-analytics-oshi-status-text') {
  $Path = Join-Path $env:F37_CHECKOUTS $Tree
  git -C $Path diff --binary HEAD "--output=$Backup\$Tree.patch"
  git -C $Path ls-files --others --exclude-standard | Set-Content "$Backup\$Tree.untracked.txt"
  if (Get-Content "$Backup\$Tree.untracked.txt") { tar -C $Path -cf "$Backup\$Tree.untracked.tar" -T "$Backup\$Tree.untracked.txt" }
}
Get-ChildItem $Backup
```

`F37_WORK` is a folder outside the repository; `F37_CHECKOUTS` is the folder holding both checkouts. The patch holds changes to tracked files; the archive holds new files. Ignored files (such as `.env`) are in neither.

## Step 1: Oshi Status / SEO, its own pull request (recommended first)

It is already accepted on the Test site and does not depend on F37.

1. In the `yobi-analytics-oshi-status-text` folder, commit its 12 changed files on `fix/oshi_status_explanatory_text`.
   Suggested message: `fix(oshi-status): remove the explanatory text and update the Home title`.
2. Push the branch and open a pull request into `develop`.
3. After CI passes and your review, merge it.

If SourceTree does not open that folder (it is a linked worktree), these are the same actions:

```powershell
git -C "$env:F37_CHECKOUTS\yobi-analytics-oshi-status-text" add -u
```

```powershell
git -C "$env:F37_CHECKOUTS\yobi-analytics-oshi-status-text" status --short
```

```powershell
git -C "$env:F37_CHECKOUTS\yobi-analytics-oshi-status-text" commit -m "fix(oshi-status): remove the explanatory text and update the Home title"
```

```powershell
git -C "$env:F37_CHECKOUTS\yobi-analytics-oshi-status-text" push -u origin fix/oshi_status_explanatory_text
```

## Step 2: commit F37 on its existing branch

In this folder, on `feat/f37_actual_start_on_this_day`. Suggested groups (one commit is also acceptable; only the branch head has to pass CI):

| Commit | Files |
|---|---|
| `test: block outside network access in local test runs` | `scripts/testing/`, `tests/conftest.py`, `tests/notifications/`, `tests/test_offline_guard.py`, `scripts/local_api_server.py`, `frontend/dashboard/e2e/helpers/offline*`, `frontend/dashboard/e2e/offline-env/`, `frontend/dashboard/e2e/guard/`, the changed and new `frontend/dashboard/playwright*.config.ts`, `frontend/dashboard/vite.offline.config.ts`, `frontend/dashboard/vitest.config.ts`, `frontend/dashboard/src/test/offlineGuard.test.ts`, `docs/testing/V1_PRODUCTION_E2E_SMOKE_TEST.md`, `docs/incidents/` |
| `fix(f37): backend date rule, public read route, guarded writes` | the changed files under `src/`, and the changed or new tests under `tests/api/`, `tests/collection/`, `tests/stores/`, `tests/tracking/`, `tests/f37_validation/`, plus `tests/f37_events.py` and `tests/test_api_gateway_routes.py` |
| `feat(f37): On this day view fixes and wording` | the changed or new files under `frontend/dashboard/src/` (except `offlineGuard.test.ts`) and `frontend/dashboard/e2e/on-this-day/` |
| `chore(f37): backfill and rollback tools, package builder, CI, documents` | `scripts/backfill/`, `scripts/deploy/build_f37_api_candidate.py`, `tests/scripts/backfill/`, `.github/workflows/pr-ci.yml`, `docs/f37-*.md` |

**Leave out** (keep on disk):

| Path | Why |
|---|---|
| `HOMEPAGE_SWITCH_DEFAULT_MAIN_OSHI.txt` | Your own file, not part of F37 |
| `tests/f37_test_backend/` | Harness of the cancelled separate AWS test environment; no CI job or committed file needs it. Includes a saved Holodex response. Keep or delete later |

The exact file lists of the rehearsal are kept outside the repository. Afterwards, only the two left-out paths may remain:

```powershell
git status --short
```

## Step 3: bring `develop` (with Oshi Status / SEO) into the F37 branch

After step 1 is merged and step 2 is committed:

```powershell
git fetch origin
```

```powershell
git merge --no-ff origin/develop
```

Expected: no conflict. If there is one, stop (`git merge --abort`) and report it. Then push the branch; PR #176 updates itself.

## Step 4: review and merge PR #176

1. Check the title and description: public read access, earlier calendar years only, website switch off by default, nothing deployed.
2. Confirm CI on the head that includes the [writer switch](f37-writer-switch.md) and the other step 3a fixes.
3. Have it reviewed by someone who did not write it, then take it out of Draft and merge into `develop`.

Merging deploys nothing. The Production release is a separate approval: [f37-release-plan.md](f37-release-plan.md). Keep both folders until both merges are done.
