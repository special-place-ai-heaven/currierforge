# Ledger sync

`sync.py` records pushes and CI runs, as separate rows, in the shared ledger, `docs/wiki/Ledger.md` on the `wiki-ledger` branch. It changes only the section between two markers. It never verifies a milestone, and nobody should merge `wiki-ledger` into `main`.

| Workflow | Job |
| --- | --- |
| [Ledger push](../../.github/workflows/ledger-push.yml) | Runs on each push and does nothing. It has no permissions, checkout or secrets. Its run tells the writer that a push happened. |
| [Ledger sync](../../.github/workflows/ledger-sync.yml) | The only writer. It runs code from `main` when a CI run changes state, when a Ledger push run completes, or when someone starts a catch-up by hand. |

## The automated section

The ledger needs these two lines once, each alone on its line and outside any code block. The tool never adds them.

```text
<!-- ledger-sync:start -->
<!-- ledger-sync:end -->
```

A line counts as a marker only if it holds nothing but one HTML comment that starts with `ledger-sync:`, so a sentence may mention or quote a marker. If such a line is extra, misspelled, indented or inside a code block, the tool writes nothing.

The last line of a filled section is a SHA-256 digest of everything above it. The tool checks it each time it reads the page, also after a conflict. If a marker is missing, repeated or misplaced, or the section was edited in any way, the job fails and writes nothing. This catches accidental edits. It does not prove who wrote the section, because anyone who can edit the page can also compute a new digest.

To recover, compare the section with the page's Git history and restore the last automatic version. If you delete everything between the markers instead, the rows on the page are lost and later events start a new table.

## What a row means

Each row is one GitHub record, with the newest first. One push can give up to three rows:

| Record | Meaning | Identified by |
| --- | --- | --- |
| `signal` | A Ledger push run completed, so a push happened. | Its run ID, linked |
| `push` | A push event that someone added by hand. | Its `push_id` |
| `CI` | A CI run for a push. | Its run ID. The status links to the attempt. |

**Rows are never linked.** GitHub gives these records no shared push ID. The same name, commit or a similar time does not prove that they come from the same push, because a commit can be pushed to the same name more than once. Every row therefore says `association unresolved`. Do not count rows as pushes, and do not read a CI result as the result of a signal or push row.

| Column | Content |
| --- | --- |
| Record created (UTC) | GitHub's creation time, then the record |
| Branch or tag | A `push` row has the exact ref, such as `refs/heads/main` or `refs/tags/v1`. The other rows have only the short name from the run. GitHub's run data does not say whether that is a branch or a tag. |
| Commit | The full SHA, linked to the source |
| CI status | On a `CI` row, the result and the time of the first event that set it. On other rows, `no CI observed for this record`. That does not mean that CI did not run. Look for separate `CI` rows. |

CI results are `pending (queued)`, `pending (running)`, `success`, `failure` or `cancelled`. Other failures show their cause, such as `failure (timed_out)`. `neutral`, `skipped` and `stale` keep their own names and never count as success.

- **Reruns and late events.** A later CI attempt replaces an earlier one in the row of that run. Within an attempt, completed replaces running, and running replaces queued. Older or repeated events change nothing, and a new time alone does not cause a write.
- **Signals.** Only a completed Ledger push run is recorded. Failed and cancelled runs count too, because the push happened either way. This saves writer jobs, but the row appears only after that run has waited for a runner and finished. If GitHub does not deliver the completed event, there is no signal row.
- **Simultaneous edits.** Each write names the exact file revision it read. If someone saved in between, GitHub refuses it, and the tool reads the page and checks it again, up to 8 times. It never forces a write.
- **Retention.** The section keeps the 200 newest rows. Older rows remain in the Git history of `wiki-ledger`.

## Catch-up by hand

For one push that was missed, open **Actions**, **Ledger sync**, **Run workflow**. Keep the branch on `main` and enter the push's `push_id`. To list the candidates:

```text
gh api "repos/special-place-ai-heaven/currierforge/events?per_page=100" --jq '.[] | select(.type=="PushEvent") | [.payload.push_id, .payload.ref, .payload.head, .created_at] | @tsv'
```

The number is the only input. The tool takes the ref, commit and time from GitHub's own event. It writes nothing if it does not find exactly one matching push, or if that push is out of scope, deletes a branch or has malformed data. A catch-up adds one `push` row. It does not look up CI results or connect the row to others.

This does not replace a service that receives every push. GitHub's event list is short, delayed and incomplete. In December 2026 it showed 7 push events for this repository while dozens of push runs existed. A push that creates a branch can appear as a create event instead, which this tool does not accept.

## What it does not record

- **Pushes that start no workflow.** `[skip ci]` in a commit message skips the signal as well as CI. So do disabled Actions and pushes made with the Actions token. GitHub also starts no tag runs when one push contains more than three tags.
- **Commits without the signal file.** GitHub uses the workflow files in the pushed commit. A branch that does not contain `ledger-push.yml` sends no signal. If CI runs, only a `CI` row appears.
- **Pushes outside the scope.** These are pushes to `wiki-ledger`, pushes by `github-actions[bot]` or `dependabot[bot]`, forks, pull request runs and deleted branches. Pushes by `openbotgit[bot]` are recorded.
- **Earlier pushes.** Nothing is filled in from before the merge, apart from a catch-up by hand.
- **Lost events.** If GitHub does not deliver an event, or all 8 tries fail, that state is missing until a later event for the same run. Rerun the failed Ledger sync job to try the same event again.

Recording every push, including skipped ones, and proving which CI run belongs to which push, needs a trusted receiver outside GitHub Actions. That is not part of this tool.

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
3. The marker, digest and ordering rules in `sync.py`, and that no row takes data from another record. Run the tests on Windows and Linux.
4. That the only write is to `docs/wiki/Ledger.md` on `wiki-ledger`.

## Live check after approval

The writer works only from the default branch, so this can be checked only after the merge. The ledger owner approves it first.

1. Confirm the two markers, and save a copy of the ledger.
2. Push a harmless commit to a short-lived test branch made from the new `main`. Expect one `signal` row and one `CI` row that goes from pending to success. Both say `association unresolved`.
3. Compare the ledger with the saved copy. Everything outside the markers must be identical.
4. Rerun that CI run. Expect the same `CI` row with attempt 2.
5. Start another run and cancel it. Expect `cancelled`.
6. Push two commits close together. Expect two `signal` rows and two `CI` rows.
7. Edit a manual line while a run finishes. Expect both changes to survive.
8. Start a catch-up with a listed `push_id`. Expect one `push` row with the exact ref. Start one with `1`. Expect a failed job and no change.
9. Confirm that the tool's own commits on `wiki-ledger` start none of the three workflows.

To stop it, disable the Ledger sync and Ledger push workflows in GitHub Actions. The section can stay or be removed by hand.
