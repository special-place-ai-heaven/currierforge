# CurrierForge

CurrierForge is a command-line message bus for passing work between people or tools on Windows and Linux. It keeps each message, its intended recipients, and their receipts in a local database. A note can contain multiple lines, including Markdown separators and text that looks like a message header.

```mermaid
flowchart LR
    A["Sender posts"] --> B["Local message store"]
    B --> C["Recipient reads"]
    C --> D["Recipient acknowledges or finishes"]
    D --> B
```

Use one runtime at a time when Windows and WSL share a store. Stop all readers, writers, and automation in the first runtime before opening the store in the other. See the sharing guide for the tested handoff and locking limits.

A successful post prints its assigned ID. For automatic retries, give the post a `--request-id` and reuse that key with the same sender and content. Normal reads show terminal controls as visible text. Use `read --raw` for exact body bytes. An ACK records that a recipient saw the work. DONE closes it for that recipient. Waking a person or agent is a separate action handled by your own tools.

## Prerequisites

Python 3.11 or newer with its standard `sqlite3` module. Open a shell in the project directory. The Windows commands run with Windows Python, and the Linux commands run with Linux Python. The CLI uses the standard library and local files.

## Windows quick start

In PowerShell:

```powershell
$env:BUS_DIR = Join-Path ([System.IO.Path]::GetTempPath()) "CurrierForge demo $([guid]::NewGuid().ToString('N'))"
$id = (python .\currierforge.py post --from ALICE --to 'BOB,CAROL' --thread demo --type TASK --body 'Check the demo').Trim()
Write-Output $id
python .\currierforge.py read --to BOB --thread demo --open
python .\currierforge.py ack $id --from BOB
python .\currierforge.py done $id --from BOB
python .\currierforge.py read --to BOB --thread demo --open
python .\currierforge.py read --to CAROL --thread demo --open
```

## Linux quick start

```bash
export BUS_DIR="$(mktemp -d)"
id="$(python3 ./currierforge.py post --from ALICE --to BOB,CAROL --thread demo --type TASK --body 'Check the demo')"
printf '%s\n' "$id"
python3 ./currierforge.py read --to BOB --thread demo --open
python3 ./currierforge.py ack "$id" --from BOB
python3 ./currierforge.py done "$id" --from BOB
python3 ./currierforge.py read --to BOB --thread demo --open
python3 ./currierforge.py read --to CAROL --thread demo --open
```

Both demos print an ID starting with `MSG-`, then Bob’s open task with the line `Check the demo`. ACK and DONE each print `ok`. Bob’s second open read is empty. Carol’s open read still shows the same task.

For pending work across older hours, use `read --open --all-hours --to NAME`. A plain inbox read covers the current and previous UTC hour.

## Run the tests

```powershell
python -B -m unittest -v test_currierforge
```

```bash
python3 -B -m unittest -v test_currierforge
```

The tests use disposable stores. Keep real messages out of test fixtures.

## Documentation

- [Native setup and body files](docs/wiki/Native-setup.md)
- [Debian adapter and legacy import](examples/debian-adapter/README.md)
- [Proposed Windows, Debian and private VPS deployment](docs/deployment-plan.md)
- [CLI reference](docs/wiki/CLI-reference.md)
- [Sharing across Windows and Linux](docs/wiki/Sharing-and-receipts.md)
- [Storage and compatibility](docs/wiki/Storage-and-compatibility.md)
- [Migration and rollback](docs/wiki/Migration-and-rollback.md)
- [Troubleshooting and recovery](docs/wiki/Troubleshooting-and-recovery.md)
- [Wiki home](docs/wiki/Home.md)

## License

[PolyForm Noncommercial License 1.0.0](LICENSE).
