# CurrierForge local integrations

The core CLI and its standard-library tests run on Windows and Linux. The files below preserve local integration work and experiments with their own prerequisites. CI runs only the core tests on GitHub-hosted Ubuntu and Windows.

| Path | Purpose | Prerequisites |
| --- | --- | --- |
| [One-shot wake check](../tools/wake/wake_check.py) | Reads one recipient's inbox, an exact event, or open work. It holds the saved position if the store changes during the check. | An existing local version 3 CurrierForge store in SQLite DELETE journal mode. Use only a disposable store when running the tests. |
| [Migration reference](../examples/local-migration/) | Imports legacy hourly history into CurrierForge and records a guarded pause, switch and rollback. Includes the launcher and caller wrappers from the original Windows and WSL integration. | A compatible legacy installation and its reviewed helper and protocol, a private staging directory on the same ext4 filesystem, and a reviewed configuration for the chosen host. Use synthetic data for rehearsals. |
| [Automatic wake experiment](../examples/experimental/automatic-wake/wake_sender.py) | Posts to an explicit disposable store and records a wake in a local SQLite recorder. The same key lets retry recognize a prior recording. | Python and an explicit fixture store and source path. Real notification delivery and receiver behavior were outside the experiment. |
| [Decision replay experiment](../examples/experimental/decision-replay/replay.py) | Replays synthetic inbox cases and compares full reads, incremental reads and local decisions that can omit a callback. | Python 3.11 or later, the matching core source, and a fresh output file. The optional model mode requires a local classifier and model. The deterministic replay uses neither. |

From the repository root, run the CI command with Python on your path.

~~~sh
python -B -m unittest -v test_currierforge
~~~

Run the optional integration tests individually from the repository root with `python -B <test file>`. Each suite creates its own synthetic messages. Keep any manual rehearsal output and stores in a scratch directory.

| Test file | Where it runs |
| --- | --- |
| [One-shot wake check](../tools/wake/test_wake_check.py) | Windows or Linux with Python. |
| [Writer overlap](../tools/wake/test_writer_overlap.py) | Windows or Linux with Python. |
| [Migration and rollback](../examples/local-migration/test_local_switch.py) | Linux or WSL with Bash and Python time zone data. Set `CURRIERFORGE_TEST_EXT4` to a writable ext4 directory if the system temporary directories are on another filesystem. Set `CURRIERFORGE_TEST_LEGACY_DIR` to an offline fixture with `bus.sh`, `BUS-PROTOCOL.md` and the three original callers under `callers/` for the cases that exercise the old reader and queue. |
| [Windows callers](../examples/local-migration/test_windows_callers.py) | Native Windows Python with WSL and Git for Windows. Set `CURRIERFORGE_TEST_WSL_DISTRO` to a test distribution with Bash and Python 3. Set `CURRIERFORGE_TEST_GIT_BASH` if Git Bash is installed in a custom location. |
| [Automatic wake](../examples/experimental/automatic-wake/test_automatic_wake.py) | Windows or Linux with Python and the local test recorder. |
| [Decision replay](../examples/experimental/decision-replay/test_replay.py) | Windows or Linux with Python 3.11 or later. |

## Local inputs

- Wake check and automatic wake take an explicit fixture store, a path to the core Python file, and its reviewed SHA-256. The one-shot check also needs one recipient label. Sender test modes use a local recorder and synthetic IDs.
- The migration importer also takes the legacy helper's reviewed SHA-256. The switch reads a hash-pinned version 1 review with the legacy and private staging paths, hashes for the core, legacy helper and protocol, a placement time zone, a staged launcher, and three caller entries with their staged and installed locations and hashes. An optional `guard` object, with a path and a SHA-256, makes the switch copy the guard under the switch root and record `guard_sha256`. Without that object an existing switch stays as it is: unguarded stores are unchanged, and a store that already has a sidecar is refused until a review includes the guard hash. An existing installation adds the guard by rolling back and switching again with a review that names the guard. The new review is not applied in place. The launcher records a store in that switch state the first time it sees a regular sidecar. No list yet means the guard stays opt-in. A listed store fails closed when the sidecar is later missing. examples/debian-adapter/cf_bus.py is not wired to the guard. Supply your own values for a disposable rehearsal.
- Set `CURRIERFORGE_SWITCH_ROOT` for the WSL launcher. The Windows and Git Bash wrappers also need `CURRIERFORGE_WSL_DISTRO` and the absolute Linux path in `CURRIERFORGE_WSL_LAUNCHER`. For the CMD wrapper, the distro name starts with an ASCII letter or digit and may also contain dots, underscores or hyphens. Set `CURRIERFORGE_LEGACY_WINDOWS_ALIAS` only when that path should map to the default store. Use separate caller paths for a rehearsal. A leading `--token-file` is forwarded unchanged, so the path has to be one the launcher can open.
- For offline replay, pass the path to the reviewed core with --source, its SHA-256 with --source-sha256, and a new file with --output. Optional model or tokenizer inputs come from local files you provide.

## Findings from the original rehearsals

- The original wake check could hold a read transaction while waiting for a second reader. An ordinary post could time out with no message ID. The revised check performs validation in the read-only reader and can ask the caller to retry from the same saved position.
- Earlier migration drafts accepted duplicate standalone receipts, lost some explicit Windows paths, or missed a delayed message in the default read window. Activation retry also once certified a mixed installation. The reviewed repair checks both original import identities, recorded directories, caller files and database state. Rollback stays fenced after a possible new write. The rehearsals exercised process interruption. Host power loss was outside the test scope.
- The automatic wake experiment demonstrated acceptance by a local recorder and retry deduplication. Real wake delivery and handling remain unverified.
- The deterministic replay preserved the incremental inbox results while omitting some synthetic decision calls. A local model trial failed the result contract and misclassified a locked store. That trial does not establish equivalent behavior or production savings.
