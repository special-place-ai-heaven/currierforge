# Native setup

Use Python 3.11 or newer with `sqlite3` and run the commands from the CurrierForge source directory. Verify the interpreter with `python --version` in Windows PowerShell or `python3 --version` on Linux. For commands and examples use `python .\currierforge.py --help` or `python3 ./currierforge.py --help`.

Choose an explicit store with `BUS_DIR`. The process creates the product database there. Both examples set a fresh path with spaces. The settings apply to the current shell.

```powershell
& {
  $ErrorActionPreference = 'Stop'
  $demoPath = Join-Path ([System.IO.Path]::GetTempPath()) "CurrierForge body $([guid]::NewGuid().ToString('N'))"
  $env:BUS_DIR = (New-Item -ItemType Directory -Path $demoPath -ErrorAction Stop).FullName
  $note = Join-Path $env:BUS_DIR 'demo note.txt'
  $body = "Prêt pour la revue`r`n===`r`nSecond line`r`n`r`n"
  [System.IO.File]::WriteAllText($note, $body, [System.Text.UTF8Encoding]::new($false))
  python .\currierforge.py post --from ALICE --to BOB --thread body --body-file $note
  python .\currierforge.py read --to BOB --thread body
}
```

```bash
if scratch="$(mktemp -d)" &&
   [[ -n "$scratch" && -d "$scratch" ]] &&
   mkdir -- "$scratch/CurrierForge body" &&
   export BUS_DIR="$scratch/CurrierForge body"; then
  note="$BUS_DIR/demo note.txt"
  printf 'Prêt pour la revue\r\n===\r\nSecond line\r\n\r\n' > "$note" &&
  python3 ./currierforge.py post --from ALICE --to BOB --thread body --body-file "$note" &&
  python3 ./currierforge.py read --to BOB --thread body
else
  echo 'Could not prepare the demo store' >&2
  false
fi
```

The read displays the whole note. The stored payload retains its UTF-8 bytes and line endings. Default output renders terminal control bytes as visible text. Use `read --raw` for exact machine output. A terminal display can hide trailing blank lines.

When `BUS_DIR` is unset, Windows uses the `CurrierForge` folder under `LOCALAPPDATA`. Linux uses `$XDG_STATE_HOME/currierforge` or `~/.local/state/currierforge` if `XDG_STATE_HOME` is unset.
