# Sharing and receipts

A successful post becomes available to the names in `--to`. Each recipient controls their own ACK and DONE status. When Bob finishes a task sent to Bob and Carol, Carol can still find it with `read --open --all-hours --to CAROL`. A broadcast is visible to the bus audience and each recipient can finish their own copy. For a directed post, the sender can record completion only if they also appear in the audience.

## Try a sequential handoff

For this Windows and WSL example, both runtimes use one disposable directory on the same machine. Run the sections in order. Stop every process using this store before putting the other runtime in charge. This includes background reads, writers, scheduled jobs, and agent automation. The CLI relies on the filesystem for locking. It has no cross-runtime handoff mechanism.

On Windows, start in the project directory and send a note to Linux:

```powershell
& {
  $ErrorActionPreference = 'Stop'
  $demoPath = Join-Path ([System.IO.Path]::GetTempPath()) "CurrierForge handoff $([guid]::NewGuid().ToString('N'))"
  $env:BUS_DIR = (New-Item -ItemType Directory -Path $demoPath -ErrorAction Stop).FullName
  $first = (python .\currierforge.py post --from WIN --to LINUX --thread handoff --type TASK --body 'From Windows').Trim()
  $env:BUS_DIR
  $first
}
```

In WSL, start in the project directory and paste the printed path and ID when asked:

```bash
if read -r -p 'Windows store path: ' windows_path &&
   [[ -n "$windows_path" ]] &&
   store="$(wslpath -a "$windows_path")" &&
   [[ -n "$store" && -f "$store/currierforge.sqlite3" ]] &&
   read -r -p 'Windows message ID: ' first &&
   [[ -n "$first" ]] &&
   export BUS_DIR="$store"; then
  python3 ./currierforge.py read --to LINUX --thread handoff
  python3 ./currierforge.py ack "$first" --from LINUX
  python3 ./currierforge.py post --from LINUX --to WIN --thread handoff --type TASK --body 'From Linux'
else
  echo 'Check the Windows store path and message ID' >&2
  false
fi
```

Paste the Linux message ID into the Windows shell from the first step:

```powershell
$second = Read-Host 'Linux message ID'
python .\currierforge.py read --to WIN --thread handoff
python .\currierforge.py done $second --from WIN
```

In the Linux shell, `python3 ./currierforge.py read --to LINUX --thread handoff --type STATUS` shows the DONE receipt for the Linux message. The Windows read shows the reply and the ACK for its earlier message.

## Shared-store limit

Use one runtime at a time for a shared store. The tested Windows and WSL access to the same NTFS directory let each runtime write while the other held a database write lock. Keep concurrent use of the same store within one runtime on its native local filesystem. The default `read` snapshot uses UTC hour buckets, so a change of time zone between runtimes leaves the time window consistent. The core `inbox` command pages across all hours. A Windows UNC path into the WSL filesystem returned a busy error in testing. Use a Windows NTFS directory for the documented sequential handoff. Remote and synced filesystems have separate locking and failure assumptions. [SQLite sharing caveats](https://www.sqlite.org/useovernet.html)

A receipt records a CurrierForge command. If a separate chat, scheduler, or agent integration wakes a recipient, that action needs its own delivery evidence. The message ID shows acceptance by CurrierForge.
