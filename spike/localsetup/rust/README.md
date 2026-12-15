# Rust prototype

One program with SQLite inside, for the LOCALSETUP comparison. It follows [the shared contract](../CONTRACT.md). It is evidence only. No language is adopted.

## Build

Needs Rust 1.99.1 with Cargo, which `rust-toolchain.toml` selects, and a C compiler, because SQLite is compiled from C. Run in this folder. `BASE` is an empty folder outside the checkout for the build output.

These commands are the default build. They replace every local path, as `-trimpath` does for Go. Cargo's own `trim-paths` setting is not yet stable in 1.99.1.

Windows x64, with the Visual Studio C++ build tools:

```powershell
$env:CARGO_TARGET_DIR = "BASE\target"
$commit = (rustc -vV | Select-String '^commit-hash: (.+)$').Matches[0].Groups[1].Value
$std = "$(rustc --print sysroot)\lib/rustlib/src/rust"
$flags = "'--remap-path-prefix=$PWD=/src','--remap-path-prefix=$HOME\.cargo=/cargo','--remap-path-prefix=BASE\target=/target','--remap-path-prefix=$std=/rustc/$commit'"
cargo build --release --locked --config "target.x86_64-pc-windows-msvc.rustflags=[$flags]"
```

`.cargo/config.toml` adds two flags for Windows. `+crt-static` links the C runtime into the file, so the target computer does not need the Visual C++ package. `/Brepro` makes the linker write a checksum in place of the time. **The `RUSTFLAGS` variable switches both off.** If you use it, add `-C target-feature=+crt-static -C link-arg=/Brepro` yourself.

Linux, with `musl-gcc` and the Rust target `x86_64-unknown-linux-musl` or `aarch64-unknown-linux-musl` on a computer of the same CPU:

```sh
target=x86_64-unknown-linux-musl
std="$(rustc --print sysroot)/lib/rustlib/src/rust"
commit="$(rustc -vV | sed -n 's/^commit-hash: //p')"
flags="'--remap-path-prefix=$PWD=/src','--remap-path-prefix=$HOME/.cargo=/cargo','--remap-path-prefix=BASE/target=/target','--remap-path-prefix=$std=/rustc/$commit'"
CARGO_TARGET_DIR=BASE/target cargo build --release --locked --target $target --config "target.$target.rustflags=[$flags]"
```

| Artifact | Compiler | Build time | Bytes | Linking |
| --- | --- | --- | --- | --- |
| Windows x64 | MSVC | 12.9 s | 2,309,632 | Imports Windows system DLLs only |
| Linux x64 | GCC 15.2 with musl, in WSL Ubuntu 26.04.1 | 4.3 s | 2,903,808 | Static, no interpreter |
| Linux ARM64 | Only built in the cloud, see below | | | |

Measured once each on 15 December 2026, on the same computer, with an empty target folder and the crates already downloaded. Build times of the two systems are not comparable.

**Reproducible on one computer: yes.** Two builds in two different folders gave identical files, on Windows and on Linux x64.

| File | SHA-256 |
| --- | --- |
| Windows x64 | `454087dbbf6ee8cb6478d7b34165ee91bbcccef4eea6cf1fc891db741b80f166` |
| Linux x64 | `5b9ff65cabcfc26bdf12dc2c0ebcc59bace623d81dc7be801114d880883cc3fc` |

**Reproducible across computers: not shown.** The remapped Linux x64 file of cloud run 49552983594 starts with `a6664abe`. The C compiler and musl come from the operating system and differ between the two. That is the likely cause. It was not proven. A release needs one pinned build image.

**Private paths.** The Windows file contained the builder's user folder name 10 times before the last mapping was added, in paths of the Rust standard library. It now contains it 0 times.

### What a release needs

Three files serve the five targets. Each Linux file is static and is used on Debian and Alpine. Times are from cloud run 49552983594, for the first build and for later builds in new folders.

| File | Runner | C compiler | Rust target | Build time |
| --- | --- | --- | --- | --- |
| Windows x64 | `windows-latest` | Visual Studio C++ build tools, already on the runner | `x86_64-pc-windows-msvc` | 68 s, then 29 s |
| Linux x64 | `ubuntu-latest` | `musl-gcc` from the package `musl-tools` | `x86_64-unknown-linux-musl` | 56 s, then 53 to 54 s |
| Linux ARM64 | `ubuntu-24.04-arm` | `musl-gcc` from the package `musl-tools` | `aarch64-unknown-linux-musl` | 60 s, then 51 to 52 s |

So a release needs three runners and two C compilers. Go builds its three files on one computer without a C compiler.

### How fast SQLite updates arrive

| SQLite | Released | First `libsqlite3-sys` with it | Days |
| --- | --- | --- | --- |
| 3.55.0 | 2026-12-07 | 0.41.0, 2026-12-10 | 3 |
| 3.54.1 | 2026-10-16 | 0.39.1, 2026-10-25 | 9 |
| 3.54.0 | 2026-10-09 | 0.39.0, 2026-10-24 | 15 |
| 3.53.4 | 2026-07-24 | None. The next version had 3.54.0. | 92 until that one |
| 3.53.3 | 2026-06-26 | None | |
| 3.53.2 | 2026-06-03 | 0.38.1, 2026-06-06 | 3 |

Sources: [SQLite release dates](https://sqlite.org/chronology.html), the [versions on crates.io](https://crates.io/crates/libsqlite3-sys/versions) and the `sqlite3.h` inside each crate. A project can also build with its own copy of SQLite and not wait. Whether the crate's authors run SQLite's own test suite against their build is unknown.

`src/main.rs` looks at stdout before `main` on Linux, because the Rust runtime replaces a closed stdout with `/dev/null`.

**Linux ARM64** needs the `aarch64-unknown-linux-musl` Rust target and an ARM64 musl C compiler. Neither is installed on this computer.

## Use

```text
currierforge-spike.exe setup
```

It creates the private store for your account and prints the command for a first message. `version` shows the SQLite inside the file.

## Dependencies

SQLite 3.54.1, the same source ID as in the Go prototype. The compile options differ. `version` lists them. `rusqlite` 0.44.0 is newer, but it bundles SQLite 3.55.0.

| Crate | Version | Licence | Use |
| --- | --- | --- | --- |
| `rusqlite` | 0.43.0 | MIT | SQLite access |
| `chrono` | 0.4.46 | MIT or Apache-2.0 | Local time and offsets |
| `base64` | 0.23.1 | MIT or Apache-2.0 | Inbox positions |
| `getrandom` | 0.4.4 | MIT or Apache-2.0 | Random part of message IDs |
| `unicode-properties` | 0.1.5 | (MIT or Apache-2.0) and Unicode-3.0 | Format characters in labels |
| `windows-sys` | 0.101.0 | MIT or Apache-2.0 | Owner-only access, Windows only |
| `libsqlite3-sys` | 0.40.0 | MIT | Needed by `rusqlite`, contains SQLite |
| `bitflags` | 2.13.2 | MIT or Apache-2.0 | Indirect |
| `fallible-iterator` | 0.3.0 | MIT or Apache-2.0 | Indirect |
| `fallible-streaming-iterator` | 0.1.9 | MIT or Apache-2.0 | Indirect |
| `smallvec` | 1.16.6 | MIT or Apache-2.0 | Indirect |
| `num-traits` | 0.2.19 | MIT or Apache-2.0 | Indirect |
| `cfg-if` | 1.0.5 | MIT or Apache-2.0 | Indirect |
| `windows-link` | 0.2.1 and 0.101.0 | MIT or Apache-2.0 | Indirect, Windows only |
| `iana-time-zone` | 0.1.65 | MIT or Apache-2.0 | Indirect, Linux only |
| `libc` | 0.2.191 | MIT or Apache-2.0 | Indirect, Linux only |
| `autocfg` | 1.5.2 | Apache-2.0 or MIT | Build only |
| `cc` | 1.14.0 | MIT or Apache-2.0 | Build only |
| `find-msvc-tools` | 0.1.18 | MIT or Apache-2.0 | Build only |
| `pkg-config` | 0.3.34 | MIT or Apache-2.0 | Build only |
| `shlex` | 2.0.1 | MIT or Apache-2.0 | Build only |
| `vcpkg` | 0.2.15 | MIT or Apache-2.0 | Build only |

`Cargo.lock` pins the content of each crate.

## Open

- No file has run on native Debian 13 or Alpine.
- The plan's clean-profile starts, offline proof and runtime module loads are not done.
