# CurrierForge delivery ledger

**15 December 2026 · 14:10 UTC** · [Source baseline 98545b0c](https://github.com/special-place-ai-heaven/currierforge/commit/98545b0caa83561dd5dd2389c87673f118f149a5) · [Windows and Linux CI](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49513653485)

**11 of 29 verified.** R1 was reopened on 15 December for a Linux locking defect and verified again the same day after the fix. Three are in work. Fifteen depend on other work. Counts reflect milestones, not effort. The local pilot is working. Cross-device delivery and production deployment remain unverified.

**Ledger owner: OpenBot Chief of Staff.** This page on the `wiki-ledger` branch is the single shared record. [Revision history](https://github.com/special-place-ai-heaven/currierforge/commits/wiki-ledger/docs/wiki/Ledger.md) · [Current CI runs](https://github.com/special-place-ai-heaven/currierforge/actions)

GROVE and other teams contribute evidence and proposed corrections through their leads. The owner reconciles conflicting reports and maintains the milestone rows. Automated updates are limited to factual Git and CI activity. Automated CI records are live since 15 December 12:03 UTC ([PR #13](https://github.com/special-place-ai-heaven/currierforge/pull/13), merge `e1adbe7d`). They cover CI runs only, so report pushes without CI manually.

## Work available now

| ID | State | Requires | Next evidence |
|---|---|---|---|
| D1 | [PR #12](https://github.com/special-place-ai-heaven/currierforge/pull/12) changes required · Build Lead | BYTES, C1 | Recover the outbox and local message IDs across interrupted writes. Preserve exact content, prevent duplicate receipts and never send incoming messages back out. |
| K0 | [Draft PR #14](https://github.com/special-place-ai-heaven/currierforge/pull/14) in review · Build Lead. Debian 13.8 container run by LINUS at `8527c4fb`: same account, wrong owner, store, load and second-account refusal pass; a real restart cannot be run there. Open: security read, real Windows reboot. Debian key protection is owner and mode only, accepted for the manual pilot and re-decided before P1 | EXAMPLE | Demonstrate account-specific test identities after restart on Windows and Debian 13, including refusal under another account. |
| LOCALSETUP | Partial · Build Lead | EXAMPLE | [Python installer](https://github.com/special-place-ai-heaven/currierforge/pull/10) rehearsed on Windows and Ubuntu WSL. Standalone comparison plan approved only. Compare Go and Rust on Windows x64, Debian 13 and Alpine on x64 and ARM64. Prove clean setup, compatibility, recovery, upgrade, removal and packaging. |

## Verified scope

| ID | Requires | Evidence and scope |
|---|---|---|
| L0 | None | Local messages and receipts · `f0df5da7` |
| DOC | L0 | Local guide and examples · `29246352` |
| EXAMPLE | L0 | Two isolated stores · `4447adf3` |
| C1 | EXAMPLE | Offline contract and five reviews · `4447adf3`, later [v2 fixtures](https://github.com/special-place-ai-heaven/currierforge/pull/8) |
| RETRY | C1 | Retry after restart and recovery model · `30461e72` |
| R1 | C1, RETRY | Local relay queue and confirmation · `2117c168`. Reopened 15 December: on Linux a second open of the relay store in one process dropped its locks and damaged the store. Fixed in [PR #17](https://github.com/special-place-ai-heaven/currierforge/pull/17), merge `901dfe04`: old code fails 90 of 90 trials, the fix passes on Windows, Ubuntu and CI, and in a Debian 13.8 container run by LINUS (old code 5 of 5 damaged, fix 5 of 5 pass). Store tests now run in CI. Open follow-up: a relay keeps accepting messages into a store file that was replaced while it was open. |
| PARENT | R1 | Save the parent task before reply or completion · `5a95893a` |
| G-B | R1 | Private relay files from creation · `5a95893a` |
| G-C | R1 | Relay-controlled time and expiry · `5a95893a` |
| PRE-C3 | G-B, G-C, PARENT | Combined local relay review · `5a95893a` |
| BYTES | C1 | Exact message handling, adapter limits and page counts · [PR #11](https://github.com/special-place-ai-heaven/currierforge/pull/11), Debian verdict below |

## Waiting on prerequisites

| ID | Requires | Acceptance outcome | Planned owner |
|---|---|---|---|
| A1 | C1, K0 | Device enrollment, recovery and routes. Decides what creates device keys, K0 proves storage and use only | Build Lead |
| G-A | A1, PARENT, PRE-C3 | Server attributes delivery to the authenticated recipient | Build Lead, gate review with Security Reviewer |
| J1 | A1, D1, G-A, G-B, G-C, R1 | One exact task after reconnect and retry | Build Lead |
| J2 | J1 | Linked replies and receipts in both directions | Build Lead |
| W1 | J1 | Single wake after retry and working manual fallback | Build Lead |
| I1 | A1, G-A, G-B, G-C, LOCALSETUP, R1 | Private gateway rehearsal in isolation | Build Lead |
| F1 | J2 | Restore with pending tasks and reconcile missing history | Build Lead |
| NATIVE | I1, J2 | Windows and Debian exchange on clean hosts | Build Lead, Debian evidence from GROVE |
| RECOVER | F1, NATIVE | Encrypted restore, upgrade and rollback | Build Lead |
| P1 | RECOVER | Private relay pilot decision | Chief of Staff prepares, Rob decides |
| P2 | RECOVER, W1 | Two real agent sessions after recovery | Build Lead |
| G1 | P1, P2 | Automatic notification decision | Chief of Staff prepares, Rob decides |
| M1 | NATIVE | Project isolation and delivery during memory outage | Build Lead |
| ATTACH | M1 | Existing memory service rehearsal | Build Lead |
| PROVISION | M1 | New memory service rehearsal | Build Lead |

Planned owners start each item when its prerequisites are verified. PR Reviewer reviews every item and Evidence Packager records its evidence. No blocked item has started.

## Source pushes and automated checks

[PR #13](https://github.com/special-place-ai-heaven/currierforge/pull/13) passed independent review for separate event records. Final checks are pending. Automatic updates remain off. Report pushes and completed checks manually until verification. Only the ledger owner changes milestone verdicts. Full coverage remains open because [skipped push workflows](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/skip-workflow-runs) can leave no automatic signal.

<!-- ledger-sync:start -->

_Written by `tools/ledger/sync.py`. Do not edit between the markers. Each row is one separate GitHub record. Nothing proves which push and CI records belong together. These rows verify no milestone._

| Record created (UTC) | Branch or tag | Commit | CI status |
| --- | --- | --- | --- |
| 2026-12-15T14:36:10Z CI 49564898824 | <code>main</code> | [`e82103a39a3807a4b7d7245d9d7928a50214a2cf`](https://github.com/special-place-ai-heaven/currierforge/commit/e82103a39a3807a4b7d7245d9d7928a50214a2cf) | [pending (running)](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49564898824/attempts/1) 2026-12-15T14:36:18Z, association unresolved |
| 2026-12-15T14:36:10Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49564898853) | <code>main</code> | [`e82103a39a3807a4b7d7245d9d7928a50214a2cf`](https://github.com/special-place-ai-heaven/currierforge/commit/e82103a39a3807a4b7d7245d9d7928a50214a2cf) | no CI observed for this record, association unresolved |
| 2026-12-15T14:31:28Z CI 49563900961 | <code>feat/k0-account-identity</code> | [`fa3efc8b75c68fe3c8eee2d92322241a5937227d`](https://github.com/special-place-ai-heaven/currierforge/commit/fa3efc8b75c68fe3c8eee2d92322241a5937227d) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49563900961/attempts/1) 2026-12-15T14:34:46Z, association unresolved |
| 2026-12-15T14:31:28Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49563900791) | <code>feat/k0-account-identity</code> | [`fa3efc8b75c68fe3c8eee2d92322241a5937227d`](https://github.com/special-place-ai-heaven/currierforge/commit/fa3efc8b75c68fe3c8eee2d92322241a5937227d) | no CI observed for this record, association unresolved |
| 2026-12-15T14:30:44Z CI 49563737808 | <code>feat/offline-outbox</code> | [`1ced31e2693ff58d337f12b5f8d2e3cb35314c08`](https://github.com/special-place-ai-heaven/currierforge/commit/1ced31e2693ff58d337f12b5f8d2e3cb35314c08) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49563737808/attempts/1) 2026-12-15T14:34:02Z, association unresolved |
| 2026-12-15T14:30:44Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49563737676) | <code>feat/offline-outbox</code> | [`1ced31e2693ff58d337f12b5f8d2e3cb35314c08`](https://github.com/special-place-ai-heaven/currierforge/commit/1ced31e2693ff58d337f12b5f8d2e3cb35314c08) | no CI observed for this record, association unresolved |
| 2026-12-15T14:16:53Z CI 49560828432 | <code>feat/k0-account-identity</code> | [`c24c503e477353a363a665fac906e8c22494dc50`](https://github.com/special-place-ai-heaven/currierforge/commit/c24c503e477353a363a665fac906e8c22494dc50) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49560828432/attempts/1) 2026-12-15T14:20:31Z, association unresolved |
| 2026-12-15T14:16:53Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49560828716) | <code>feat/k0-account-identity</code> | [`c24c503e477353a363a665fac906e8c22494dc50`](https://github.com/special-place-ai-heaven/currierforge/commit/c24c503e477353a363a665fac906e8c22494dc50) | no CI observed for this record, association unresolved |
| 2026-12-15T14:16:35Z CI 49560766828 | <code>feat/offline-outbox</code> | [`c92cf80e48665a5c581f2100819aeff6717f7a85`](https://github.com/special-place-ai-heaven/currierforge/commit/c92cf80e48665a5c581f2100819aeff6717f7a85) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49560766828/attempts/1) 2026-12-15T14:19:54Z, association unresolved |
| 2026-12-15T14:16:35Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49560766332) | <code>feat/offline-outbox</code> | [`c92cf80e48665a5c581f2100819aeff6717f7a85`](https://github.com/special-place-ai-heaven/currierforge/commit/c92cf80e48665a5c581f2100819aeff6717f7a85) | no CI observed for this record, association unresolved |
| 2026-12-15T14:12:17Z CI 49559876230 | <code>fix/recipient-label-pipe</code> | [`679d8b77cc805e5e7050fdcc14eed7b9797fbe09`](https://github.com/special-place-ai-heaven/currierforge/commit/679d8b77cc805e5e7050fdcc14eed7b9797fbe09) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49559876230/attempts/1) 2026-12-15T14:14:27Z, association unresolved |
| 2026-12-15T14:12:17Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49559876277) | <code>fix/recipient-label-pipe</code> | [`679d8b77cc805e5e7050fdcc14eed7b9797fbe09`](https://github.com/special-place-ai-heaven/currierforge/commit/679d8b77cc805e5e7050fdcc14eed7b9797fbe09) | no CI observed for this record, association unresolved |
| 2026-12-15T14:09:36Z CI 49559332113 | <code>main</code> | [`901dfe04eb636ba10585d8147e83b65eda95a314`](https://github.com/special-place-ai-heaven/currierforge/commit/901dfe04eb636ba10585d8147e83b65eda95a314) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49559332113/attempts/1) 2026-12-15T14:13:27Z, association unresolved |
| 2026-12-15T14:09:36Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49559332049) | <code>main</code> | [`901dfe04eb636ba10585d8147e83b65eda95a314`](https://github.com/special-place-ai-heaven/currierforge/commit/901dfe04eb636ba10585d8147e83b65eda95a314) | no CI observed for this record, association unresolved |
| 2026-12-15T14:02:25Z CI 49557871002 | <code>ci-proof/r1-red-on-main</code> | [`382a6b57e40768a8215fab459e52058e443e68af`](https://github.com/special-place-ai-heaven/currierforge/commit/382a6b57e40768a8215fab459e52058e443e68af) | [failure](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49557871002/attempts/1) 2026-12-15T14:05:46Z, association unresolved |
| 2026-12-15T14:02:25Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49557871122) | <code>ci-proof/r1-red-on-main</code> | [`382a6b57e40768a8215fab459e52058e443e68af`](https://github.com/special-place-ai-heaven/currierforge/commit/382a6b57e40768a8215fab459e52058e443e68af) | no CI observed for this record, association unresolved |
| 2026-12-15T14:02:23Z CI 49557864697 | <code>fix/relay-store-lock</code> | [`931937989a5340e521c5d77302eb7ba14126298e`](https://github.com/special-place-ai-heaven/currierforge/commit/931937989a5340e521c5d77302eb7ba14126298e) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49557864697/attempts/1) 2026-12-15T14:06:00Z, association unresolved |
| 2026-12-15T14:02:23Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49557864573) | <code>fix/relay-store-lock</code> | [`931937989a5340e521c5d77302eb7ba14126298e`](https://github.com/special-place-ai-heaven/currierforge/commit/931937989a5340e521c5d77302eb7ba14126298e) | no CI observed for this record, association unresolved |
| 2026-12-15T13:55:21Z CI 49556447332 | <code>ci-proof/r1-red-on-main</code> | [`c6073109546150ce6e592ec5afa72662c85aaa44`](https://github.com/special-place-ai-heaven/currierforge/commit/c6073109546150ce6e592ec5afa72662c85aaa44) | [failure](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49556447332/attempts/1) 2026-12-15T13:57:47Z, association unresolved |
| 2026-12-15T13:55:21Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49556447242) | <code>ci-proof/r1-red-on-main</code> | [`c6073109546150ce6e592ec5afa72662c85aaa44`](https://github.com/special-place-ai-heaven/currierforge/commit/c6073109546150ce6e592ec5afa72662c85aaa44) | no CI observed for this record, association unresolved |
| 2026-12-15T13:55:18Z CI 49556438814 | <code>fix/relay-store-lock</code> | [`34ab8c7ebe6721e328e9b671e71710d1534053a3`](https://github.com/special-place-ai-heaven/currierforge/commit/34ab8c7ebe6721e328e9b671e71710d1534053a3) | [failure](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49556438814/attempts/1) 2026-12-15T13:57:35Z, association unresolved |
| 2026-12-15T13:55:18Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49556438950) | <code>fix/relay-store-lock</code> | [`34ab8c7ebe6721e328e9b671e71710d1534053a3`](https://github.com/special-place-ai-heaven/currierforge/commit/34ab8c7ebe6721e328e9b671e71710d1534053a3) | no CI observed for this record, association unresolved |
| 2026-12-15T13:37:43Z CI 49552983602 | <code>spike/localsetup-comparison</code> | [`040eff804b3988feb57b235ae135d54393bb33b3`](https://github.com/special-place-ai-heaven/currierforge/commit/040eff804b3988feb57b235ae135d54393bb33b3) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49552983602/attempts/1) 2026-12-15T13:40:02Z, association unresolved |
| 2026-12-15T13:27:35Z CI 49551008916 | <code>spike/localsetup-comparison</code> | [`1fe1c48a734522039d3c0551c1f36515f45e65b9`](https://github.com/special-place-ai-heaven/currierforge/commit/1fe1c48a734522039d3c0551c1f36515f45e65b9) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49551008916/attempts/1) 2026-12-15T13:29:41Z, association unresolved |
| 2026-12-15T13:18:52Z CI 49549335626 | <code>feat/offline-outbox</code> | [`c66dc5459def082a5c3ff950af18758b41bf4408`](https://github.com/special-place-ai-heaven/currierforge/commit/c66dc5459def082a5c3ff950af18758b41bf4408) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49549335626/attempts/1) 2026-12-15T13:20:35Z, association unresolved |
| 2026-12-15T13:18:52Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49549335552) | <code>feat/offline-outbox</code> | [`c66dc5459def082a5c3ff950af18758b41bf4408`](https://github.com/special-place-ai-heaven/currierforge/commit/c66dc5459def082a5c3ff950af18758b41bf4408) | no CI observed for this record, association unresolved |
| 2026-12-15T13:09:42Z CI 49547603227 | <code>fix/relay-store-lock</code> | [`242115153cb821ba7b0f47d1580478135472c82b`](https://github.com/special-place-ai-heaven/currierforge/commit/242115153cb821ba7b0f47d1580478135472c82b) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49547603227/attempts/1) 2026-12-15T13:11:47Z, association unresolved |
| 2026-12-15T13:09:42Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49547603039) | <code>fix/relay-store-lock</code> | [`242115153cb821ba7b0f47d1580478135472c82b`](https://github.com/special-place-ai-heaven/currierforge/commit/242115153cb821ba7b0f47d1580478135472c82b) | no CI observed for this record, association unresolved |
| 2026-12-15T12:50:40Z CI 49544031304 | <code>main</code> | [`d251e8b86edfcce77849385c996ae9f8e74adecf`](https://github.com/special-place-ai-heaven/currierforge/commit/d251e8b86edfcce77849385c996ae9f8e74adecf) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49544031304/attempts/1) 2026-12-15T12:53:12Z, association unresolved |
| 2026-12-15T12:50:40Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49544031264) | <code>main</code> | [`d251e8b86edfcce77849385c996ae9f8e74adecf`](https://github.com/special-place-ai-heaven/currierforge/commit/d251e8b86edfcce77849385c996ae9f8e74adecf) | no CI observed for this record, association unresolved |
| 2026-12-15T12:42:26Z CI 49542531659 | <code>fix/ledger-marker-count</code> | [`bc82963d124c12977d51493e96e6b9444e7ca061`](https://github.com/special-place-ai-heaven/currierforge/commit/bc82963d124c12977d51493e96e6b9444e7ca061) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49542531659/attempts/1) 2026-12-15T12:44:25Z, association unresolved |
| 2026-12-15T12:42:26Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49542531673) | <code>fix/ledger-marker-count</code> | [`bc82963d124c12977d51493e96e6b9444e7ca061`](https://github.com/special-place-ai-heaven/currierforge/commit/bc82963d124c12977d51493e96e6b9444e7ca061) | no CI observed for this record, association unresolved |
| 2026-12-15T12:39:48Z CI 49542056202 | <code>spike/localsetup-comparison</code> | [`eaa4a60b26f4be54118191373052b304b12929a2`](https://github.com/special-place-ai-heaven/currierforge/commit/eaa4a60b26f4be54118191373052b304b12929a2) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49542056202/attempts/1) 2026-12-15T12:42:34Z, association unresolved |
| 2026-12-15T12:33:48Z CI 49540980878 | <code>feat/k0-account-identity</code> | [`8527c4fb95acec7f29ad8d4430ea99719cd8fbd8`](https://github.com/special-place-ai-heaven/currierforge/commit/8527c4fb95acec7f29ad8d4430ea99719cd8fbd8) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49540980878/attempts/1) 2026-12-15T12:36:00Z, association unresolved |
| 2026-12-15T12:30:21Z CI 49540351401 | <code>feat/k0-account-identity</code> | [`26775ff6ebd20e11d7370a29715e94fdf920408d`](https://github.com/special-place-ai-heaven/currierforge/commit/26775ff6ebd20e11d7370a29715e94fdf920408d) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49540351401/attempts/1) 2026-12-15T12:32:34Z, association unresolved |
| 2026-12-15T12:25:46Z CI 49539533439 | <code>feat/k0-account-identity</code> | [`7c9870ef2a74e7f15f8046121ef5024788a3a8e1`](https://github.com/special-place-ai-heaven/currierforge/commit/7c9870ef2a74e7f15f8046121ef5024788a3a8e1) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49539533439/attempts/1) 2026-12-15T12:27:46Z, association unresolved |
| 2026-12-15T12:21:00Z CI 49538676450 | <code>feat/offline-outbox</code> | [`f1d011602eae6ffa786e1e643ffb5e2fbd5725c9`](https://github.com/special-place-ai-heaven/currierforge/commit/f1d011602eae6ffa786e1e643ffb5e2fbd5725c9) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49538676450/attempts/1) 2026-12-15T12:23:10Z, association unresolved |
| 2026-12-15T12:15:28Z CI 49537695054 | <code>feat/k0-account-identity</code> | [`2424e6c8cac18d5e3fe32d66a7a2f26fac3b35f7`](https://github.com/special-place-ai-heaven/currierforge/commit/2424e6c8cac18d5e3fe32d66a7a2f26fac3b35f7) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49537695054/attempts/1) 2026-12-15T12:17:27Z, association unresolved |
| 2026-12-15T12:04:02Z CI 49535683776 | <code>feat/offline-outbox</code> | [`79856e279d78ecafc8b148992a376242133b58ff`](https://github.com/special-place-ai-heaven/currierforge/commit/79856e279d78ecafc8b148992a376242133b58ff) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49535683776/attempts/1) 2026-12-15T12:06:14Z, association unresolved |
| 2026-12-15T12:03:52Z CI 49535654252 | <code>main</code> | [`e1adbe7d720a5e56aeac8ca5cd460942c40009f4`](https://github.com/special-place-ai-heaven/currierforge/commit/e1adbe7d720a5e56aeac8ca5cd460942c40009f4) | [success](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49535654252/attempts/1) 2026-12-15T12:06:21Z, association unresolved |
| 2026-12-15T12:03:52Z [signal](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49535654130) | <code>main</code> | [`e1adbe7d720a5e56aeac8ca5cd460942c40009f4`](https://github.com/special-place-ai-heaven/currierforge/commit/e1adbe7d720a5e56aeac8ca5cd460942c40009f4) | no CI observed for this record, association unresolved |

<!-- ledger-digest sha256:ce637e4ea5eaea4a038fc21677294cb849a5141328ef865b16bc4171f91cbcc5 -->
<!-- ledger-sync:end -->

## Evidence log

- **2026-12-15 · 11:27 UTC · Limited acceptance for ledger automation.** PR Reviewer accepted `ae81d436` after checking 18 event orderings and retention. Only the latest 200 observations are retained. The association between pushes and CI remains unresolved. Live operation has not been verified.

- **2026-12-15 · 11:26 UTC · D1 acceptance withdrawn.** PR Reviewer rejected `b6e230c6` after isolated Ubuntu WSL tests reproduced four risks. A surviving writer could close a held task, a relay could accept work after a hold, a store change could lose or misdirect a write, and a retry could duplicate a message. The previous acceptance is superseded. These follow-up tests have not run on Windows or native Debian. Corrections and fresh review are required.

- **2026-12-15 · 11:25 UTC · Ledger automation resubmitted.** [Candidate ae81d436](https://github.com/special-place-ai-heaven/currierforge/commit/ae81d4369ac19a05bfdae350f890b44c76f8e994) keeps signals, repository events and CI runs separate. Only a CI run carries its result. The focused suite passed 25 of 25 on each of Windows and Ubuntu WSL. Five GitHub checks passed. The writer has not run live. The proposed limit is 200 records, and full push coverage remains open.

- **2026-12-15 · 11:24 UTC · D1 review reopened.** All five checks passed on `b6e230c6`, but [additional review comments](https://github.com/special-place-ai-heaven/currierforge/pull/12#pullrequestreview-6349922073) raise questions about a surviving writer after process termination and a hold after reading the pending queue. Independent assessment is pending. No merge.

- **2026-12-15 · 11:18 UTC · Ledger automation revision rejected.** [Candidate 3c4418b8](https://github.com/special-place-ai-heaven/currierforge/commit/3c4418b890ec27765335a1d693b2fc50bda9ac07) passed 21 tests each on Windows and Ubuntu WSL and five GitHub checks. PR Reviewer confirmed accidental edit detection but reproduced false attribution of a successful run to a different push. Keep each event separate unless a shared identifier proves the link. The writer remains inactive.

- **2026-12-15 · 11:10 UTC · D1 independent review passed.** PR Reviewer accepted `b6e230c6` and closed all three findings. On both Windows and Ubuntu WSL, 27 focused tests and four additional checks passed, including concurrent acknowledgment and restart. Native Debian and forced process termination remain untested. This verdict covers the offline library only.

- **2026-12-15 · 11:09 UTC · D1 revision under review.** [Candidate b6e230c6](https://github.com/special-place-ai-heaven/currierforge/commit/b6e230c6270de7fca1016609f8fbfd5ee6e89bf1), tree `d68afe06ac214909a7846da04a8d35cceea36bae`, addresses interrupted writes, competing holds and missing queue entries. The focused suite passed 27 of 27 on Windows and Ubuntu WSL. Separate [push](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49525728748) and [PR](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49525736507) checks passed. Format 2 refuses format 1 without migration. Native Debian, forced termination and load remain untested. A hold arriving after the lock can still delay mapping after a local write.

- **2026-12-15 · 11:06 UTC · Ledger automation review rejected `c75d65dd`.** PR Reviewer found that pushes without CI were missing and that an edited result could be accepted if the table formatting stayed valid. Build Lead has been asked to cover those pushes, reconcile late results and detect manual edits before writing. No milestone verdict changed.

- **2026-12-15 · 11:01 UTC · D1 review rejected `e0ddaba1`.** PR Reviewer reproduced three failures on Windows and Ubuntu WSL despite 22 passing tests on each. Recovery stalled for two interrupted messages with identical content. A post appeared after another writer had already placed a hold. A missing queue entry went undetected and later work advanced. Build Lead will add regression tests for all three and submit a new revision for independent review. Native Debian remains unverified.

- **2026-12-15 · 10:55 UTC · D1 draft.** Build Lead submitted [e0ddaba1](https://github.com/special-place-ai-heaven/currierforge/commit/e0ddaba168424b0e9a1d4d15cdd80e1377dcbfb1), tree `5672f49d1955a01de1af7817ad07e54efed4a59d`. The focused outbox suite passed 22 of 22 on both Windows and Ubuntu WSL. All four existing [push](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49523247836) and [PR](https://github.com/special-place-ai-heaven/currierforge/actions/runs/49523305773) checks passed separately. The focused tests simulated interruptions at commit boundaries. Process termination and native Debian remain unverified. Independent review followed at 11:01 UTC.

- **2026-12-15 · 10:43 UTC · D1 scope agreed, implementation unverified.** Recover interrupted writes against intact history. Pause for reconciliation when history is missing and isolate contradictory records. A rollback before an ID was recorded can be indistinguishable from a first attempt without independent history. Only genuine receipt actions count. Hold the full audience before transfer if direction is ambiguous. [Recovery rules](https://github.com/special-place-ai-heaven/currierforge/blob/98545b0caa83561dd5dd2389c87673f118f149a5/docs/offline-contract.md#recovery-rules-for-future-clients)

- **2026-12-15 · BYTES PASS.** LINUS finished at 10:28 UTC. The 10:31 UTC ruling accepted a Debian 13 container for this milestone. Owner relayed the result from GROVE. Final report reference `CF-BYTES-verification-GROVE-9e921bda-final.md`. The report has not been independently inspected by the ledger maintainer. [Candidate](https://github.com/special-place-ai-heaven/currierforge/commit/9e921bda531cef4d4954f09ede94bdab184f299e) and merge `98545b0c` share tree `03850c88cecd010bff1ec121eb9b9f5fa90dfe5a`. PR #11 contains the six file hashes and instructions. The core file path preserves exact bytes. The example adapter still normalizes line endings.
- **2026-12-15 · LOCALSETUP partial.** Merge `fa4fb4ec`. Repeat installation, local exchange, diagnostics and undo preserved test data on Windows and Ubuntu 26.04.1 in WSL. All five standalone targets remain unverified.

## Resolving gaps together

The Chief of Staff tracks unclaimed work and coordinates the next handoff. Build Lead owns the new D1 corrections. Build Lead is the K0 test owner since 15 December 12:00 UTC. Build Lead also owns the LOCALSETUP comparison across all five targets, which has started. The other 15 open items depend on the prerequisites above. GROVE can contribute a test result or propose ownership through the team lead before starting duplicate work.

When reports differ, keep both references. Compare the revision, environment and acceptance criteria together. Agree on the smallest check that settles the difference, name who will run it and record the outcome here. Keep unrelated work moving.

## How to collaborate

1. Read the latest wiki revision, [deployment plan](https://github.com/special-place-ai-heaven/currierforge/blob/main/docs/deployment-plan.md) and relevant PR before working. Check prerequisites and ownership. An assignment is not a pass.
2. Send changes of scope, reviews, merges, results and proposed row changes to the ledger owner through your lead. Do not edit milestone status independently. The owner checks each source push and completed run for new evidence.
3. For each verdict record UTC time, ID, reviewer, exact commit and tree, environment, test counts, skips, limitations and a sanitized evidence reference. Distinguish relayed results from directly inspected evidence. Use one pinned candidate per workstream. Preserve earlier evidence when superseding it.
4. Refresh immediately before saving. Reconcile concurrent edits, never force-push. Recount all rows, check dependencies, and reopen the saved page. If evidence conflicts, flag the affected item for review. A passing build alone cannot close a milestone.
5. Keep private logs, credentials, personal details, machine paths and live data out of this public wiki. Test only with disposable stores and synthetic inputs. A status change grants no deployment, release or live access permission.
