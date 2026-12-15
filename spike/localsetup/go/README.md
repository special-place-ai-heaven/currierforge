# Go prototype

One program with SQLite inside, for the LOCALSETUP comparison. It follows [the shared contract](../CONTRACT.md). It is evidence only. No language is adopted.

## Build

Needs Go 1.26.1. No C compiler. `go.mod` names that version, but Go still uses a newer installed version. `GOTOOLCHAIN` makes it exact. Run in this folder. `OUT` is a folder outside the checkout.

PowerShell:

```powershell
$env:CGO_ENABLED = "0"; $env:GOTOOLCHAIN = "go1.26.1"
$env:GOOS = "windows"; $env:GOARCH = "amd64"
go build -trimpath -buildvcs=false -ldflags "-s -w" -o OUT\cf-go-windows-amd64.exe .
```

Linux, with `GOARCH` `amd64` or `arm64`:

```powershell
$env:GOOS = "linux"; $env:GOARCH = "amd64"
go build -trimpath -buildvcs=false -ldflags "-s -w -E main.entry" -o OUT\cf-go-linux-amd64 .
```

**`-E main.entry` is required on Linux.** Go replaces a closed stdout with `/dev/null` before any Go code runs. `main.entry` is a few lines of assembly that look at stdout first. A Linux file built without the option refuses every command that prints, with `stdout is unavailable`.

On Windows, `modernc.org/libc` stops the program at startup if stdin, stdout or stderr is missing. The `stdio` package runs before it and puts `NUL` in the empty place. This depends on Go's package start order, which sorts by import path.

| Artifact | Build time | Bytes | Linking |
| --- | --- | --- | --- |
| Windows x64 | 12.8 s | 6,819,840 | Imports `kernel32.dll` only |
| Linux x64 | 11.4 s | 6,807,714 | Static, no interpreter |
| Linux ARM64 | 14.1 s | 6,619,298 | Static, no interpreter |

Measured once each on 15 December 2026, on the same Windows x64 computer, with an empty build cache and the modules already downloaded.

**Reproducible: yes.** Builds in two different folders gave identical files for all three targets. A build on another operating system was not compared.

## Use

```text
cf-go-windows-amd64.exe setup
```

It creates the private store for your account and prints the command for a first message. `version` shows the SQLite inside the file.

## Dependencies

SQLite 3.54.1, the same source ID as in the Rust prototype. The compile options differ. `version` lists them.

| Module | Version | Licence | Use |
| --- | --- | --- | --- |
| `modernc.org/sqlite` | 1.64.0 | BSD-3-Clause | SQLite translated to Go |
| `golang.org/x/sys` | 0.49.0 | BSD-3-Clause | Owner-only access on Windows |
| `modernc.org/libc` | 1.80.1 | BSD-3-Clause | Needed by `modernc.org/sqlite` |
| `modernc.org/mathutil` | 1.7.1 | BSD-3-Clause | Same |
| `modernc.org/memory` | 1.12.1 | BSD-3-Clause | Same |
| `github.com/remyoudompheng/bigfft` | 0.0.0-20230129092748-24d4a6f8daec | BSD-3-Clause | Same |
| `github.com/dustin/go-humanize` | 1.1.0 | MIT | Same |
| `github.com/mattn/go-isatty` | 0.0.24 | MIT | Same, Windows only |
| `github.com/ncruces/go-strftime` | 1.1.0 | MIT | Same, Windows only |
| `github.com/google/uuid` | 1.6.0 | BSD-3-Clause | Same, Linux only |

`go.sum` pins the content of each module.

## Open

- No file has run on native Debian 13 or Alpine. The ARM64 file has not run at all.
- The plan's clean-profile starts, offline proof and runtime module loads are not done.
