# CurrierForge decision replay evidence

> Historical snapshot from 12 December 2026. Local paths and run identifiers have been anonymized. Results apply to the build tested at the time.

**The deterministic replay passed on Windows and WSL. The four-case local Qwen trial failed. It provides no evidence of production savings.**

## Request and frozen inputs

Compare incremental inbox polling with its ordinary decision step (B) against the same poll with two shortcuts (C). The shortcuts stop an empty poll from the expected store or fetch one preauthorized exact ID from a complete page. A, the full-history control, used hour ordering, could replay older bodies, and had no saved position. It started 27 CurrierForge processes, with three store faults stopped before launch. Its workload differs from B and C. Frozen design · Experiment draft

The checkout at `currierforge-inbox` remains at base commit `10f395a9d7a11a85314fea7797ddc4162d9bb2e8`, with three unstaged files in the core, tests and CLI reference. The current diff against frozen tree `69d98e6ba436fff4e11dee7205752a093da15547` exited 0. All seven candidate hashes and all 13 files in both the frozen copy and checkout matched. The draft, independent review and model ledger SHA-256 hashes matched the handoff. The source and raw-receipt audit jobs exited 0. Source pins · Candidate pins · Independent verification

## Verified results

- **Deterministic replay.** The same 29 scenarios ran on Windows and Ubuntu 24.04 under WSL. Each platform passed eight source and gate tests and three saved-receipt checks. B and C agreed on ordered messages, exact fetched bytes, saved positions, approval and error outcomes, and unchanged database bytes. Both started 43 CurrierForge processes per platform. C skipped 7 of 30 simulated decision calls. In the busy case both kept every call. The replay invoked zero models. Windows ledger · WSL ledger
- **Retries, approvals and older work.** A retry repeated the same delivery before advancing. The failed-fetch fixture injected a fault into a saved command receipt. Pending approval dispatched no fetch, and a distinct denied-approval receipt is missing. Ambiguous and failed reads held the saved position. The older open task stayed visible in a separate query. An empty incremental poll says only that the poll returned no new work. Windows ledger · Independent review
- **Local Qwen trial.** On Windows, B started four model processes and recorded 284 runtime-reported prompt tokens. C started two and recorded 141. All six processes exited 0, yet all six outputs failed the exact contract because they included `[end of text]`. Both arms answered STOP for a locked store even with the suffix ignored. The expected decision was DEFER. C stopped locally on the clean empty case and alone fetched the exact authorized 37-byte body and advanced. B errored on both. C used five CurrierForge starts to B's four. The model run and independent receipt checks both exited 1. Rejections recorded errors and held positions. Successful ordinary recovery from those errors remains unverified. Raw model ledger · Independent CLI token recount · Verification receipts

## Residual risk and open checks

- **Supported receipts can stall both arms.** Independent probes reproduced two failures. A legitimate SEEN fetch exits 0 with a READ audit line alone, which both arms rejected as missing a raw event ID. Both arms also rejected a historically valid sender with surrounding spaces. The frozen late-receipt case uses DONE, so it leaves the SEEN path uncovered. Independent review
- **File continuity is weaker than history continuity.** Missing, replaced and truncated stores held their positions in the fixtures. An independent probe restored unrelated empty content into the same file. An unanchored poll qualified for STOP, while a saved anchor absent from the restored history produced exit 1. Live routing, real authorization, concurrent delivery, native Debian and production request counts or billing were outside this evidence. Initial wake and final work were outside the measurements. Independent review · Independent verification

**For a later decision.** The smallest additional deterministic checks cover SEEN, legacy sender padding, same-file restore and an explicit denial. The real-model result remains a failed comparison with different outcomes in each arm.
