# Ledger sync

`sync.py` records CI results for source pushes in the shared ledger, `docs/wiki/Ledger.md` on the `wiki-ledger` branch. [ledger-sync.yml](../../.github/workflows/ledger-sync.yml) runs it when a CI run is requested, starts or completes. It changes only the section between its two markers. It never verifies a milestone, and nobody should merge `wiki-ledger` into `main`.

## Before you merge this

The ledger owner must add these two lines to `docs/wiki/Ledger.md` on `wiki-ledger` once, each alone on its line and outside any code block:

```text
<!-- ledger-sync:start -->
<!-- ledger-sync:end -->
```

The tool never adds them. If a marker is missing, repeated, reversed or not on its own line, or if someone edits the text between them, the job fails and writes nothing. To recover, remove everything between the markers. The next CI event starts a new table.

## What it records

Each CI run for a push has one row, with the newest run first.

| Column | Content |
| --- | --- |
| Updated (UTC) | GitHub's time for the event that first set this state |
| Branch or tag | The pushed name. GitHub's event does not say which of the two it is. |
| Commit | The full SHA, linked to the source |
| CI result | `pending (queued)`, `pending (running)`, `success`, `failure` or `cancelled`, linked to that attempt of the run |

Other failures show their cause, such as `failure (timed_out)`. `neutral`, `skipped` and `stale` keep their own names and never count as success. The result covers the whole CI workflow. Open the link for its jobs.

- **Reruns and late events.** A later attempt replaces an earlier one. Within an attempt, completed replaces running, and running replaces queued. Older or repeated events change nothing, and a new time alone does not cause a write.
- **Simultaneous edits.** Each write names the exact file revision it read. If someone saved in between, GitHub refuses it, and the tool reads the new file and tries again, up to 8 times. It never forces a write.
- **Retention.** The section keeps the 200 highest run IDs. Older rows remain in the Git history of `wiki-ledger`. Rerunning a CI run that has dropped out does not bring it back.

## What it does not record

- **Pushes without a CI run.** Examples are a commit message with `[skip ci]`, a deleted branch, a commit whose `ci.yml` is missing or invalid, disabled Actions, and pushes made with the Actions token.
- **Other activity.** Pull request runs, forks, other workflows, pushes to `wiki-ledger`, and pushes by `github-actions[bot]` or `dependabot[bot]`. Pushes by `openbotgit[bot]` are recorded.
- **Earlier pushes.** Nothing is filled in from before the workflow was merged.
- **Lost events.** If GitHub does not deliver an event, or all 8 tries fail, that state is missing until a later event for the same run. Rerun the failed Ledger sync job to try the same event again.

A row repeats what that branch's own CI reported. A branch can change its `ci.yml`, so `success` is not a review and not proof that the usual checks ran.

## Security

- The job runs on hosted Windows, uses the workflow and script from `main`, and checks out only `tools/ledger` and the top-level files. It never checks out the pushed commit and uses no artifacts or caches.
- The job token has only `contents: write`. GitHub cannot limit that to one branch or file. The script always writes one fixed path on `wiki-ledger`, but a change to this workflow or script could write elsewhere. Review such changes with care, and consider branch protection for `main`.
- Event values are checked before use and never placed in a shell command. Links are built from the checked SHA and run ID. Special characters in branch names are encoded.
- Errors do not print event text, ledger text or the token.

## Tests

From the repository root, with Python 3.12:

```text
python -B tools/ledger/test_sync.py
```

The tests use made-up events and an in-memory ledger. They do not contact GitHub.

## Independent review

Have someone other than the author check the following at one commit, and record its SHA:

1. The job's `if` conditions, permissions, runner and pinned checkout action.
2. That no step uses the pushed commit, its artifacts or event text in a command.
3. The marker, row and ordering rules in `sync.py`, with the tests run on Windows and Linux.
4. That the only write is to `docs/wiki/Ledger.md` on `wiki-ledger`.

## Live check after approval

`workflow_run` works only from the default branch, so this can be checked only after the merge. The ledger owner approves it first.

1. Add the markers, and save a copy of the ledger.
2. Push a harmless commit to a short-lived test branch. Expect one row that goes from pending to success, with the right SHA and links.
3. Compare the ledger with the saved copy. Everything outside the markers must be identical.
4. Rerun that CI run. Expect the same row with attempt 2.
5. Start another run and cancel it. Expect `cancelled`.
6. Push two commits close together. Expect two rows.
7. Edit a manual line while a run finishes. Expect both changes to survive.
8. Confirm that the tool's own commits on `wiki-ledger` start neither CI nor Ledger sync.

To stop it, disable the Ledger sync workflow in GitHub Actions. The section can stay or be removed by hand.
