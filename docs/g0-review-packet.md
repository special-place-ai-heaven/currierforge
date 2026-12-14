# G0 review packet

This packet prepares the review that the [offline contract](offline-contract.md#independent-review-before-integration) requires before any relay or sync development. It adds no rule of its own. Where the contract is silent, the packet says so and leaves the point to the owner.

The review has not started. No reviewer has accepted anything.

## What the contract requires

Quoted from the offline contract:

> The G0 review requires five independent reviewers to accept the same commit, tree, fixture digest and expected results. Run the offline examples and independent tests on disposable Windows and native Debian 13 installations. Record commit, tree, interpreter, commands, exit codes, skipped cases and redacted results. Review the byte representation, replay ordering, clean setup, both directions, per-recipient completion, project isolation and denied routes. Resolve disagreements and rerun affected cases against the same candidate. Missing checks or skipped platforms stay open.

> This gate precedes relay and sync development. Later integration tests must repeat the scenario with real delivery and recovery. No part of this fixture enables pairing, changes the installed CLI or authorizes a deployment.

## The candidate

One commit is reviewed. Every reviewer checks out that commit and nothing else.

- **Commit and tree.** The candidate is the commit that the review request names by its full ID, together with the tree ID that `git rev-parse COMMIT^{tree}` prints for it. A document cannot contain the ID of the commit that holds it, so the request carries both IDs and each reviewer records them.
- **Files under review.** The candidate differs from its parent only in documents. These files decide the results and are unchanged by this packet. The blob IDs and the digest below belong to the version 1 fixture as it is today. If vectors are added before the review, they change and this packet is updated with them:

| File | Git blob ID |
| --- | --- |
| `tests/deployment/fixtures/v1.json` | `849a89f49d6c6d5e6bf675383172e951ded2cb98` |
| `tests/deployment/contract.py` | `4804f5039cc5d6b2d124c5f099ef8b42afc694b9` |
| `tests/deployment/scenario.py` | `a80352257327b954cdca7c2a0f46621319120a06` |
| `tests/deployment/test_offline.py` | `acfab8e553fe9303a0572169757054acd90a62c0` |
| `currierforge.py` | `f015b3a551d9245e812583c78d4a937d24d901a6` |

- **Fixture digest.** The contract names a fixture digest and gives no procedure. This packet proposes one that gives the same value on every system: the SHA-256 of the bytes that Git stores for the fixture at the candidate. Hash the stored bytes, not the checked-out file, because a checkout may change line endings. Use the Python command below on every system, with `python3` on Debian. A shell pipe is not safe: Windows PowerShell re-encodes piped output and gives a different value.

```text
python -c "import hashlib, subprocess; print(hashlib.sha256(subprocess.check_output(['git', 'show', 'COMMIT:tests/deployment/fixtures/v1.json'])).hexdigest())"
```

Expected digest: `80fa939f5654fa0c22b9c83d57755b798ff9dc702b18c9a110a4306cedf9f9bb`.

- **Expected results.** From the repository root, with Python 3.11 or newer:

| Command (`python3` on Debian) | Expected |
| --- | --- |
| `python -B -m tests.deployment.scenario A0` | Exit 0, and JSON fields `"case":"A0"` and `"status":"pass"` |
| `python -B -m tests.deployment.scenario A1` | Exit 0, and JSON fields `"case":"A1"` and `"status":"pass"` |
| `python -B -m unittest -v tests.deployment.test_offline` | Exit 0, 87 tests, no failure and no error |

One run on Windows with Python 3.12 gave these results while this packet was written. That run is not a review. Skips are platform dependent: each reviewer records every skipped case by name, and a skip is never counted as a pass.

## What each reviewer does

Each reviewer works alone and sends one record. The record leaves out message text, local paths and generated IDs, as the contract requires.

1. Start from a disposable installation: Windows, and native Debian 13. A container or a Linux subsystem on Windows is not native Debian 13.
2. Clone, check out the candidate, and record the commit ID, the tree ID and the fixture digest.
3. Run the three commands above on each system. Record the interpreter version, each command, each exit code, the status field and every skipped case.
4. Review the seven subjects below against the contract text and the fixture, not against the test results alone.
5. State accept or reject for each subject, with the reason for each reject.

| Subject | What to check | Where |
| --- | --- | --- |
| Byte representation | The canonical encoding, the exact body bytes with CRLF, a separator line and a final LF, and the size limits at their edges | A1 contract, field limits, boundaries |
| Replay ordering | An identical retry returns the original; a changed retry conflicts; positions and confirmations advance only over a contiguous applied prefix | Delivery page, confirmation, steps |
| Clean setup | The examples run from a new clone with no accounts, network or earlier state, and two stores stay separate | A0, run instructions |
| Both directions | A task one way with a linked answer and completion, and a question the other way with its answer | Task, answer, question vectors |
| Per-recipient completion | One recipient finishing does not finish the task for another recipient | Multi-recipient task and receipts |
| Project isolation | An identically named actor in another project is refused, on messages and on receipts | Routing, authority |
| Denied routes | A missing edge, an ambiguous label, a revoked or reassigned device, a wrong actor and a stale revision are each refused with the fixed error | Routing, authority, review |

## Pass criteria

- All five reviewers accept the same commit, tree, fixture digest and expected results.
- Both platforms are covered. A missing check or a skipped platform leaves G0 open.
- A disagreement is resolved, and the affected cases are rerun against the same candidate. A change to the candidate starts the review again on the new commit for the affected cases.
- Passing G0 allows relay and sync development to start. It enables no pairing, changes no installed command and authorizes no deployment.

## What the contract leaves undefined

These are not filled in here. Each needs the owner's decision before reviewers are named.

| Open point | Why it matters | Recommendation |
| --- | --- | --- |
| Who counts as an independent reviewer | The contract uses the word and does not define it. It does not say whether a reviewer may be an agent, whether the author of the candidate is excluded, or how the five must differ from one another | Exclude everyone who wrote or tested the candidate. Require that no two reviewers share a model and a harness. Have each work without seeing another's record |
| What "independent tests" means | It can mean the repository's tests run independently, or tests each reviewer writes | Each reviewer runs the repository's tests and adds at least one check of their own for a subject they choose |
| The fixture digest procedure | None is written down | The command above |
| A threshold below five | None is given | Keep five of five |
| Access to native Debian 13 | The contract requires it and a subsystem does not satisfy it | The owner provides disposable Debian 13 systems or runs that part |

## What this review does not cover

The version 1 fixture gives every actor one device, and no two actors share a device. It has no seat, no session ID and no handover envelope. The [deployment proposal](deployment-plan.md#4-seats-actors-and-sessions) now decides several actors per device, per-seat pairing and a handover envelope. A G0 pass on this candidate therefore reviews the message, replay and routing contract as the fixture states it today, and says nothing about those three.

Two ways forward, for the owner:

| Option | Effect |
| --- | --- |
| Review this candidate now, then review the added vectors when they exist | Relay work can be prepared sooner. The affected cases are reviewed twice |
| Add fixture vectors for seats, sessions and the handover body first, then review once | One review covers what will be built. It needs a change to the fixture and its tests before G0, which is not a document change |

Recommendation: the second. Five reviewers on a contract that is already known to change is the more expensive mistake.
