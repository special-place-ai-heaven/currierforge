# Ledger sync

`sync.py` records source pushes and their CI results in the shared ledger, `docs/wiki/Ledger.md` on the `wiki-ledger` branch. It changes only the section between two markers. It never verifies a milestone, and nobody should merge `wiki-ledger` into `main`.

| Workflow | Job |
| --- | --- |
| [Ledger push](../../.github/workflows/ledger-push.yml) | Runs on each push and does nothing. It has no permissions, checkout or secrets. Its run tells the writer that a push happened. |
| [Ledger sync](../../.github/workflows/ledger-sync.yml) | The only writer. It runs code from `main` when a CI or Ledger push run changes state, or when someone starts a catch-up by hand. |

## The automated section

The ledger needs these two lines once, each alone on its line and outside any code block. The tool never adds them.

```text
<!-- ledger-sync:start -->
<!-- ledger-sync:end -->
```

The last line of a filled section is a SHA-256 digest of everything above it. The tool checks it each time it reads the page, also after a conflict. If a marker is missing, repeated or misplaced, or the section was edited in any way, the job fails and writes nothing. This catches accidental edits. It does not prove who wrote the section, because anyone who can edit the page can also compute a new digest.

To recover, compare the section with the page's Git history and restore the last automatic version. If you delete everything between the markers instead, the rows on the page are lost and later events start a new table.

## What a row means

Each push has one row, with the newest first.

| Column | Content |
| --- | --- |
| Push observed (UTC) | When GitHub created the `signal` run, the push event from a catch-up, or both. `not observed` means that only CI was seen. |
| Branch or tag | The pushed name. GitHub's run data does not say which of the two it is. |
| Commit | The full SHA, linked to the source |
| CI result | The result, linked to that attempt, then the time of the first event that set it, and when the CI run was created. `no CI observed` means that no CI event has arrived. It does not say why. |

Results are `pending (queued)`, `pending (running)`, `success`, `failure` or `cancelled`. Other failures show their cause, such as `failure (timed_out)`. `neutral`, `skipped` and `stale` keep their own names and never count as success. A push without CI never shows as pending or success.

- **Reruns and late events.** A later CI attempt replaces an earlier one. Within an attempt, completed replaces running, and running replaces queued. Older or repeated events change nothing, and a new time alone does not cause a write.
- **Simultaneous edits.** Each write names the exact file revision it read. If someone saved in between, GitHub refuses it, and the tool reads the page and checks it again, up to 8 times. It never forces a write.
- **Retention.** The section keeps the 200 newest rows. Older rows remain in the Git history of `wiki-ledger`.

### How pushes are matched

GitHub gives the signal, the push event and the CI run no shared push ID. The tool puts them in one row only when the name and full SHA match and GitHub created them within 10 seconds of the first one. It sorts everything it knows by creation time, then kind, then ID, and gives each item to the earliest row that fits and has no item of that kind. It repeats this for every change, so the order in which events arrive does not matter.

Pushing the same commit to the same name again gives another row. Two limits remain:

- If the same commit is pushed to the same name twice within 10 seconds and one signal or CI run is missing, the CI result can appear on the wrong one of the two rows.
- If GitHub creates the runs of one push more than 10 seconds apart, that push gets two rows. In 49 pushes checked on two public repositories in December 2026, the gap was at most 1 second.

## Catch-up by hand

For one push that was missed, open **Actions**, **Ledger sync**, **Run workflow**. Keep the branch on `main` and enter the push's `push_id`. To list the candidates:

```text
gh api "repos/special-place-ai-heaven/currierforge/events?per_page=100" --jq '.[] | select(.type=="PushEvent") | [.payload.push_id, .payload.ref, .payload.head, .created_at] | @tsv'
```

The number is the only input. The tool takes the name, commit and time from GitHub's own event. It writes nothing if it does not find exactly one matching push, or if that push is out of scope, deletes a branch or has malformed data. A catch-up records the push only. It does not look up CI results.

This does not replace a service that receives every push. GitHub's event list is short, delayed and incomplete. In December 2026 it showed 7 push events for this repository while dozens of push runs existed. A push that creates a branch can appear as a create event instead, which this tool does not accept.

## What it does not record

- **Pushes that start no workflow.** `[skip ci]` in a commit message skips the signal as well as CI. So do disabled Actions and pushes made with the Actions token. GitHub also starts no tag runs when one push contains more than three tags.
- **Commits without the signal file.** GitHub uses the workflow files in the pushed commit. A branch that does not contain `ledger-push.yml` sends no signal. Its push appears only if CI runs.
- **Pushes outside the scope.** These are pushes to `wiki-ledger`, pushes by `github-actions[bot]` or `dependabot[bot]`, forks, pull request runs and deleted branches. Pushes by `openbotgit[bot]` are recorded.
- **Earlier pushes.** Nothing is filled in from before the merge, apart from a catch-up by hand.
- **Lost events.** If GitHub does not deliver an event, or all 8 tries fail, that state is missing until a later event for the same run. Rerun the failed Ledger sync job to try the same event again.

Recording every push, including skipped ones, needs a trusted receiver outside GitHub Actions. That is not part of this tool.

A row repeats what that branch's own CI reported. A branch can change its `ci.yml`, so `success` is not a review and not proof that the usual checks ran.

## Security

- The writer runs on hosted Windows with the workflow and script from `main`. It checks out only `tools/ledger` and the top-level files. It never checks out the pushed commit and uses no artifacts or caches.
- The writer's token has only `contents: write`. GitHub cannot limit that to one branch or file. The script always writes one fixed path on `wiki-ledger`, but a change to this workflow or script could write elsewhere. Review such changes with care, and consider branch protection for `main`.
- Event values and the catch-up number are read from GitHub's event file, checked before use and never placed in a shell command. Links are built from checked values. Special characters in branch names are encoded.
- A pushed branch can change its own copy of `ledger-push.yml`. The writer uses only the run's metadata from GitHub, so this can at most hide that push's signal.
- Errors do not print event text, ledger text or the token.

## Tests

From the repository root, with Python 3.12:

```text
python -B tools/ledger/test_sync.py
```

The tests use made-up events and an in-memory ledger. They do not contact GitHub.

## Independent review

Have someone other than the author check the following at one commit, and record its SHA:

1. Both workflows: triggers, `if` conditions, permissions, runner and the pinned checkout action.
2. That no step uses the pushed commit, its artifacts, event text or the catch-up number in a command.
3. The marker, digest, matching and ordering rules in `sync.py`, with the tests run on Windows and Linux.
4. That the only write is to `docs/wiki/Ledger.md` on `wiki-ledger`.

## Live check after approval

The writer works only from the default branch, so this can be checked only after the merge. The ledger owner approves it first.

1. Confirm the two markers, and save a copy of the ledger.
2. Push a harmless commit to a short-lived test branch made from the new `main`. Expect one row with a signal, and a CI result that goes from pending to success.
3. Compare the ledger with the saved copy. Everything outside the markers must be identical.
4. Rerun that CI run. Expect the same row with attempt 2.
5. Start another run and cancel it. Expect `cancelled`.
6. Push two commits close together. Expect two rows.
7. Edit a manual line while a run finishes. Expect both changes to survive.
8. Start a catch-up with a listed `push_id`. Expect the push in its existing row, or a new row if it was missing. Start one with `1`. Expect a failed job and no change.
9. Confirm that the tool's own commits on `wiki-ledger` start none of the three workflows.

To stop it, disable the Ledger sync and Ledger push workflows in GitHub Actions. The section can stay or be removed by hand.
