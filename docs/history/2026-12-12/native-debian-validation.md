# CurrierForge native Debian validation

> Historical snapshot from 12 December 2026. Local paths and run identifiers have been anonymized. Results apply to the build tested at the time.

The project owner relayed Grok’s external results on 12 December 2026 at 15:04 CET. They address the native Debian check listed as pending in the preserved Debian repair evidence. No local native Debian rerun or live use was performed, and this note grants no authorization.

**Package identity.** Grok reported matching ZIP, app and suite hashes. Chief of Staff compared the supplied hash fragments against the local archive tied to commit `c4c093eabbccd75cd6b6d98e86bf109294281d8a`. The external run used the source archive without Git metadata. I confirmed the local ZIP and its app and suite digests against the preserved repair evidence, and confirmed the local commit resolves to tree `4c2040da1f68cf8393e83d244592161bff13947d`. Source ZIP · Local pins

**Externally reported results**

- **Native Debian 13, Python 3.13.5, SQLite 3.46.1.** 32 passed, 4 platform skips, 0 failed. The quick start passed. An 80-post comparison with baseline `4bf56685` found no regressions.
- **Concurrency and upgrades.** 72 parallel posts, 24 reads and 288 receipts. The v2 upgrade race and eight v1 upgrades produced no busy errors. Database integrity and foreign-key checks were clean.
- **Five concerns resolved in the external run.** Post ID recovery, routing-label validation, orphan receipt handling with legacy status compatibility, timestamp errors and `--since` cutoffs.
- **Two conditional results.** Use `read --open --all-hours` to include older pending work. Raw consumers need LF byte framing and `BODY-LINES`. All 22 framing checks passed under that contract.
- **Low-severity caveats.** Readers using `splitlines()` can misread raw boundaries. `ack`, `done` and `seen` can exit 120 on `/dev/full` after committing. Some Unicode labels can still appear blank. Grok reported no high- or medium-severity defects.
