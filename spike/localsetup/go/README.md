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

## SQLite as Go code

`modernc.org/sqlite` is SQLite's C code translated to Go by a program. The questions below decide how much that matters.

**Which SQLite tests run against the translated code?** The translation is made in a separate project, `modernc.org/libsqlite3`. Its test file runs SQLite's public Tcl test suite, by default the part named `full`, and `mptest`, SQLite's test with several processes. 18 memory statistics cases and one file listing case are expected to fail on Windows. A comment there mentions about 1,011,500 cases in one run. The maintainer lists Windows x64, Linux x64 and Linux ARM64 among the systems that are tested. Sources: [`all_test.go` at v1.15.2](https://gitlab.com/cznic/libsqlite3/-/blob/v1.15.2/all_test.go), [its changelog](https://gitlab.com/cznic/libsqlite3/-/blob/v1.15.2/CHANGELOG.md) and `builder.json` in `modernc.org/sqlite` 1.64.0.

- **Unknown:** the result of that suite for exactly this version. No public log was found or checked.
- **Unknown:** whether TH3, SQLite's private test suite, was ever run on it. Nothing found mentions it.
- **Unknown:** whether the suite's crash tests run on every system.

**How fast do SQLite updates arrive?**

| SQLite | Released | First `modernc.org/sqlite` with it | Days |
| --- | --- | --- | --- |
| 3.55.0 | 2026-12-07 | None yet on 15 December | 8 so far |
| 3.54.1 | 2026-10-16 | 1.61.0, 2026-10-21 | 5 |
| 3.54.0 | 2026-10-09 | None. 3.54.1 followed after 7 days. | |
| 3.53.4 | 2026-07-24 | 1.58.0, 2026-09-01 | 39 |
| 3.53.3 | 2026-06-26 | 1.54.0, 2026-07-15 | 19 |
| 3.53.2 | 2026-06-03 | 1.52.0, 2026-06-06 | 3 |

SQLite 3.53.3 had a fault that could damage data when a transaction is rolled back from its journal. 3.53.4 fixed it. This package shipped its own patch earlier, in 1.56.0 on 2026-08-03. Sources: [SQLite release dates](https://sqlite.org/chronology.html) and `CHANGELOG.md` in version 1.64.0.

**Can the stop at startup on a missing standard stream come back?** From reading `modernc.org/libc` 1.80.1, two places on Windows stop with `no console`:

1. At startup, for stdin, stdout and stderr. These are the three cases that the `stdio` package covers. They would come back if Windows cannot open `NUL`, or if the start order of the packages changes, for example after `stdio` is renamed to something that sorts after `modernc.org`.
2. When translated C code calls the Windows function `GetStdHandle` itself. SQLite's code in version 1.64.0 does not contain such a call. A later version could.

Linux does not have this code. Whether a stream that is closed after the start causes trouble is unknown.

## Open

- No file has run on native Debian 13 or Alpine. The ARM64 file has not run at all.
- The plan's clean-profile starts, offline proof and runtime module loads are not done.
