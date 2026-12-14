# G0 review packet

This packet prepares the review that the [offline contract](offline-contract.md#independent-review-before-integration) requires before any relay or sync development. Where the contract is silent, the packet records the owner's decision or says that the point is open.

The review ran on 2026-12-14. A first round on an earlier candidate returned findings, which were fixed. On the next candidate, commit `0bcae7e474df97881ace8d8884c09bec3e644182`, five of five reviewers accepted. That commit carries the blob IDs, digests and expected results below. This packet stays as the record of what was reviewed and as the procedure for a later review: a change to a file under review needs a new candidate and a new review of the affected cases.

## What the contract requires

Quoted from the offline contract:

> The G0 review requires five independent reviewers to accept the same commit, tree, fixture digest and expected results. Run the offline examples and independent tests on disposable Windows and native Debian 13 installations. Record commit, tree, interpreter, commands, exit codes, skipped cases and redacted results. Review the byte representation, replay ordering, clean setup, both directions, per-recipient completion, project isolation and denied routes. Resolve disagreements and rerun affected cases against the same candidate. Missing checks or skipped platforms stay open.

> This gate precedes relay and sync development. Later integration tests must repeat the scenario with real delivery and recovery. No part of this fixture enables pairing, changes the installed CLI or authorizes a deployment.

## Who is an independent reviewer

Decided by the owner on 2026-12-14:

- The five reviewers come from at least three model families.
- None of them is an author of the work under review. The authors are the build lead, the implementer and the test author of the candidate.
- Each reviewer works on a fresh checkout of the candidate.

## What counts as Debian 13

Decided by the owner on 2026-12-14: a Debian 13 container counts as the Debian 13 platform for this gate. The contract says "native Debian 13 installations". For G0 that wording is met by a disposable Debian 13 container with its own Python 3 and a fresh checkout. The record states that a container was used and names the Debian and Python versions. This ruling applies to this gate only. The later release gates in the deployment proposal keep their own platform requirements.

## The candidate

One commit is reviewed. Every reviewer checks out that commit and nothing else.

- **Commit and tree.** The candidate is the commit that the review request names by its full ID, together with the tree ID that `git rev-parse COMMIT^{tree}` prints for it. A document cannot contain the ID of the commit that holds it, so the request carries both IDs and each reviewer records them.
- **Files under review.** These files decide the results. A reviewer checks each blob ID with `git rev-parse COMMIT:PATH`.

| File | Git blob ID |
| --- | --- |
| `tests/deployment/fixtures/v1.json` | `849a89f49d6c6d5e6bf675383172e951ded2cb98` |
| `tests/deployment/fixtures/v2.json` | `6ac6c71da2a94296973561c8541efccadc7831d0` |
| `tests/deployment/contract.py` | `0324287cc4c9a19dabc2164d9bb7fe072c1551f4` |
| `tests/deployment/scenario.py` | `30f9c20788ff8c5b1c8b7a60ec6813fb821828be` |
| `tests/deployment/test_offline.py` | `f862a562c1c443860e7eeab0852d6f87af3854ff` |
| `currierforge.py` | `f015b3a551d9245e812583c78d4a937d24d901a6` |

- **Fixture digests.** The contract names a fixture digest and gives no procedure. The digest is the SHA-256 of the bytes that Git stores for each fixture at the candidate. Hash the stored bytes, not the checked-out file, because a checkout may change line endings. Use the Python command below on every system, with `python3` on Debian. A shell pipe is not safe: Windows PowerShell re-encodes piped output and gives a different value.

```text
python -c "import hashlib, subprocess; print(hashlib.sha256(subprocess.check_output(['git', 'show', 'COMMIT:tests/deployment/fixtures/v1.json'])).hexdigest())"
python -c "import hashlib, subprocess; print(hashlib.sha256(subprocess.check_output(['git', 'show', 'COMMIT:tests/deployment/fixtures/v2.json'])).hexdigest())"
```

| Fixture | Expected digest |
| --- | --- |
| `v1.json` | `80fa939f5654fa0c22b9c83d57755b798ff9dc702b18c9a110a4306cedf9f9bb` |
| `v2.json` | `6ffa0fd6c06d976fa87eafc3c439815d5bd0100e1d459b4a03f45c611d27a954` |

- **Expected results.** From the repository root, with Python 3.11 or newer:

| Command (`python3` on Debian) | Expected |
| --- | --- |
| `python -B -m tests.deployment.scenario A0` | Exit 0, and JSON fields `"case":"A0"` and `"status":"pass"` |
| `python -B -m tests.deployment.scenario A1` | Exit 0, and JSON fields `"case":"A1"` and `"status":"pass"` |
| `python -B -m tests.deployment.scenario V2` | Exit 0, and JSON fields `"case":"V2"` and `"status":"pass"` |
| `python -B -m unittest -v tests.deployment.test_offline` | Exit 0, 103 tests, no failure and no error |

The recorded runs that state these results are in the pull request that added the version 2 vectors. Those runs are not a review. Skips are platform dependent: each reviewer records every skipped case by name, and a skip is never counted as a pass.

## What each reviewer does

Each reviewer works alone and sends one record. The record leaves out message text, local paths and generated IDs, as the contract requires.

1. Start from a disposable installation: Windows, and Debian 13. A Debian 13 container counts as the Debian 13 platform for this gate, by the owner's decision above. A Linux subsystem on Windows running another distribution does not.
2. Clone, check out the candidate, and record the commit ID, the tree ID, the blob IDs and both fixture digests.
3. Run the four commands above on each system. Record the interpreter version, each command, each exit code, the status field and every skipped case.
4. Review the subjects below against the contract text and the fixtures, not against the test results alone.
5. State accept or reject for each subject, with the reason for each reject.

Subjects the contract names:

| Subject | What to check | Where |
| --- | --- | --- |
| Byte representation | The canonical encoding, the exact body bytes with CRLF, a separator line and a final LF, and the size limits at their edges | A1 contract, field limits, boundaries |
| Replay ordering | An identical retry returns the original; a changed retry conflicts; positions and confirmations advance only over a contiguous applied prefix | Delivery page, confirmation, steps |
| Clean setup | The examples run from a new clone with no accounts, network or earlier state, and two stores stay separate | A0, run instructions |
| Both directions | A task one way with a linked answer and completion, and a question the other way with its answer | Task, answer, question vectors |
| Per-recipient completion | One recipient finishing does not finish the task for another recipient | Multi-recipient task and receipts |
| Project isolation | An identically named actor in another project is refused, on messages and on receipts | Routing, authority |
| Denied routes | A missing edge, an ambiguous label, a revoked or reassigned device, a wrong actor and a stale revision are each refused with the fixed error | Routing, authority, review |

Subjects the version 2 vectors add. They belong to the same seven subjects and are listed so that none is missed:

| Subject | What to check | Where in `v2.json` |
| --- | --- | --- |
| Several seats on one device | Each seat sends only as its own labels and receives only its own deliveries; a label on two receiving seats is refused; a revoked seat is refused while its sibling works; a revoked device stops all its seats | `registration`, `routes`, `inbox` |
| Seat scope | A page or confirmation for one seat, presented by another seat on the same device, is refused and moves nothing. Version 1 ordering and limits hold per seat | Seat page and confirmation tests |
| Sessions | A client never names its session ID; an ended or revoked session is refused; a session is refused on a revoked seat or device, from another seat and in another project; an ID is never reused; finishing needs an acknowledgement; an acknowledged task stays with its session until the owner reassigns it, and the old holder is then refused | `sessions`, `session_cases`, `readings` |
| Handover body | Repository, branch, pushed commit and uncommitted flag, with a summary that is message text and may span lines; a malformed body is invalid; a branch name that git's ref-format rules refuse is invalid, never a missing commit; a commit that is not on the branch is held for reconciliation and changes nothing; the body rides inside a version 1 task | `handover` |
| Scenario V2 bites | With a checker that accepts every case swapped in, scenario V2 exits 1 with status `fail` | `test_an_accept_everything_stand_in_fails_scenario_v2` |
| Routes fail closed | A project with devices and no routes listed is refused with the fixed error, never an exception | `test_a_project_with_devices_and_no_edges_is_forbidden` |
| Envelope stays version 1 | No message carries a seat or session field; only page and confirmation records are version 2 | `events` |

## Pass criteria

- All five reviewers accept the same commit, tree, fixture digests and expected results.
- Both platforms are covered. A missing check or a skipped platform leaves G0 open.
- A disagreement is resolved, and the affected cases are rerun against the same candidate. A change to the candidate starts the review again on the new commit for the affected cases.
- Passing G0 allows relay and sync development to start. It enables no pairing, changes no installed command and authorizes no deployment.

## Evidence files

The files in `tests/deployment/evidence/` are records of earlier runs. Each covers one commit and none describes the current tree. The accepted candidate `0bcae7e4` differs from `de63fadc` only in this packet and two evidence files.

| File | Commit it ran on | What it records |
| --- | --- | --- |
| `fixture-v2-red.txt` | `05d7a714` plus the first test files | Before the version 2 checker existed |
| `fixture-v2-green.txt` | `48973780` | First candidate, 94 tests |
| `fixture-v2-review-red.txt` | `59550824` | Findings of the first pull request review |
| `fixture-v2-review-green.txt` | `4e9c4305` | After that review, 98 tests |
| `fixture-v2-g0-red.txt` | `53d5ae0c` | Findings of G0 round one |
| `fixture-v2-g0-green.txt` | `de63fadc` | The code and tests of the accepted candidate `0bcae7e4`, 103 tests |
| `fixture-v2-notes.txt` | `fd089225` | After the review: the digest tests hash the stored blob, 105 tests. `tests/deployment/test_offline.py` then has blob `38b98e8fae3834565544bd8d73b8172df52a37a2`, which differs from the reviewed one in the table above |

## What stays open

| Open point | Why it matters | Recommendation |
| --- | --- | --- |
| What "independent tests" means | It can mean the repository's tests run independently, or tests each reviewer writes | Each reviewer runs the repository's tests and adds at least one check of their own for a subject they choose |
| A threshold below five | None is given | Keep five of five |
| The readings in `v2.json` | The plan text is short on unfinished work. The fixture states its reading in `readings`: work is bound to a session by ACK, `seen` does not bind it, and a missing commit is `reconcile`. A reassignment in the vectors names a session of the same actor on the same seat; reassignment across seats is not modelled | Reviewers accept or reject the readings explicitly |

## What this review does not cover

The vectors are offline. A pass says nothing about network delivery, authentication, pairing, the console, durable remote storage or notifications. `relay.py` in this repository still enforces one actor per device and is not part of the candidate's change. Mutual TLS and pairing receive their own security review before they are built.
