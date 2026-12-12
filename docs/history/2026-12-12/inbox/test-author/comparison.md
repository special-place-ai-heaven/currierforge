# CurrierForge inbox output comparison

> Historical snapshot from 12 December 2026. Local paths and run identifiers have been anonymized. Results apply to the build tested at the time.

One synthetic inbox contained three short bodies and one 59,400-byte body. A fifth post belonged to a different recipient. Both pinned builds read identical data for the same recipient. The benchmark cloned the store before the new interface first ran, then posted one identical new short message to each store.

| Scenario | Visible events returned | Calls | Output bytes | Output tokens |
| --- | ---: | ---: | ---: | ---: |
| Initial legacy read | 4 | 1 | 60,223 | 11,585 |
| Initial inbox metadata | 4 | 1 | 787 | 351 |
| Initial inbox and one short fetch | 4 | 2 | 987 | 433 |
| Initial inbox and all four fetches | 4 | 5 | 61,010 | 11,936 |
| No new events, legacy repeat | 4 | 1 | 60,223 | 11,585 |
| No new events, inbox after saved position | 0 | 1 | 0 | 0 |
| One new event, legacy read | 5 | 1 | 60,428 | 11,672 |
| One new event, inbox metadata | 1 | 1 | 301 | 155 |
| One new event, inbox and fetch | 1 | 2 | 506 | 242 |

The first full catch-up cost 351 more output tokens with the inbox and all four fetches. Both paths delivered identical full content. The empty poll cost zero output tokens after saving progress. When one message arrived, inbox and fetch together used 242 output tokens and delivered its full body. The legacy read used 11,672 tokens and repeated the previous four bodies. Output tokens use the `o200k_base` tokenizer separately on each command output. Command input and elapsed time are outside the comparison.

[SQLite SQL and query plans](comparison.json) show a primary-key seek strictly past the saved sequence, and unique message-ID index lookups for the anchor, exact fetch and parent joins. Pagination stops after the requested number of visible events. A suffix with many hidden rows can still require more rows to be examined. The candidate tests page through 210 visible records interleaved with 210 hidden records and check order, limits and a zero-byte terminator.

To reproduce from this directory, export the baseline from Git first. The comparison uses the original core as the candidate. The Terminal Commander job `Run 8e9094a` exited 0 on native Windows.

```powershell
git -c core.autocrlf=false -C ../../../../.. archive --format=zip --output=cf-baseline.zip 10f395a9 -- currierforge.py
Expand-Archive ../../../../../cf-baseline.zip -DestinationPath ./frozen-final
python.exe -B .\compare_inbox.py .\frozen-final\currierforge.py ../../../../../currierforge.py --base-sha256 a3ce5e94c443ff49ef6b944a2ee3ab795188d0f79a860cadb6df1bbccc84f6d8 --candidate-sha256 ef39aae99ca033798b8b2263b7a96ab636c64bcfaa96d867f9e2f1f310c42493
```
