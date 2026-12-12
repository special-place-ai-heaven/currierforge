# CurrierForge local bus switch evidence

> Historical snapshot from 12 December 2026. Local paths and run identifiers have been anonymized. Results apply to the build tested at the time.

**CurrierForge is serving the local Windows and WSL bus.** Chief of Staff performed the authorized switch. In the first live handoff, the regular Windows `bus` command returned the task exactly once and acknowledged it with exit 0. The regular WSL bus read also succeeded. The handoff used the existing wake ping. Automatic waking remains unverified.

## Live verification

- **Import.** The final pause found an empty queue. The import read 46 history files and produced 1,920 events from 1,916 unique framed messages and four standalone reads. Two quoted headers were excluded. Eight pre-existing archive gaps remained visible and five anomalous receipts were preserved for audit only.
- **Readback.** Open-work sets matched for all 60 recipients, covering 100 distinct open tasks and 104 assignments. The six-page inbox check returned 253 of 253 expected events with no duplicates. Sampled bodies matched exactly and the integrity check passed. Across seven caller routes, the 27 historical event IDs kept the same order. File access settings and the protocol matched, and the latest review and completion receipt were seen.
- **Retirement and recovery.** The legacy installation was retired from the active path. Cleanup left one complete verified private backup. A post help invocation set the write-intent guard before any new event and left the imported data unchanged at that point. With live writes now occurring, recovery must preserve accepted work and follow the guarded procedure. Runbook

## Frozen inputs and limits

All 75 files in the staged manifest matched. The core checkout at `currierforge-inbox` remains at `10f395a9d7a11a85314fea7797ddc4162d9bb2e8` with its three pre-existing tracked edits. Its diff against frozen tree `69d98e6ba436fff4e11dee7205752a093da15547` exited 0. The supplemental review replaced the earlier review for interruption recovery. The repaired WSL suite passed 24/24 and the focused run passed 7/7. The native Windows and Git Bash wrapper probes passed. Remote activation, host power loss and autonomous wake delivery remain unverified. The offline automatic-wake experiment stayed outside this switch. Switch draft · Supplemental review · Verification · Checksum list
