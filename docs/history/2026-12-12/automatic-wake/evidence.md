# CurrierForge offline sender experiment

> Historical snapshot from 12 December 2026. Local paths and run identifiers have been anonymized. Results apply to the build tested at the time.

**A wrapped synthetic post produced one local wake record.** The independent reviewer approved the pinned experiment with notes for offline recording only. Real OpenBot delivery, an idle recipient starting work, and recipient task handling remain unverified. Keep this experiment outside the separate local bus replacement. Draft · Independent review

## What passed

- Eight tests passed on native Windows and eight on Ubuntu 26.04.1 LTS under WSL. Both suites exited 0 with no skips. Standalone posting produced one task and zero wake records. The wrapped post produced one task and one SQLite wake record, including after an identical retry. Retrying after a recorder failure or an uncertain acceptance eventually left one record for the same event and recipient. Verification · Baseline receipts · Windows receipt · WSL receipt
- Idle, receipt-only and untracked work authorized zero attempts. A held request stayed held through duplicate and mixed pages and a restart. Explicit approval allowed one recording while the caller's saved position stayed intact. The hold applies to recording. The task is already open in the source inbox. Independent review

## Defects reproduced independently on both platforms

- **Late completion can still produce a wake record.** A DONE receipt committed before reconciliation suppressed the attempt. When DONE committed after the check but before the recorder insert, the drain still exited 0 and accepted one record for the completed task. A real receiver would need to recheck whether the task still needs handling.
- **A conflicting request key can stay pending.** Reusing an already committed sender and request key with different body bytes made the wrapped post exit 1. Two fresh drains each exited 0 with no outcome and one pending intent. The original task remained the only source event, with zero wake attempts or acceptances. A future adapter would need to distinguish a confirmed key conflict from a commit it cannot yet find. Reproduction and scope

## Frozen inputs and limits

The sender, test, existing one-shot pilot ZIP and its evidence report matched all four manifest pins. The ZIP core and helper matched their embedded-member pins. The draft, manifest and review matched their separately supplied hashes. The checkout at `currierforge-inbox` remains at `10f395a9d7a11a85314fea7797ddc4162d9bb2e8` with its original three tracked edits. Its diff against frozen tree `69d98e6ba436fff4e11dee7205752a093da15547` exited 0. Candidate pins · Pinned sender · Pinned tests · Existing one-shot pilot ZIP

Existing suite jobs `Run 9904a07` and `Run 99ba7b9` exited 0. Independent probe jobs `Run 46c40e7` and `Run b207fd6` also exited 0 and reproduced both defects. The result establishes local SQLite recording only. End-to-end deduplication and behavior on a real recipient remain open.
