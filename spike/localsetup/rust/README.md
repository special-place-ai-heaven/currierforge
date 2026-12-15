# Rust prototype

One program with SQLite inside, for the LOCALSETUP comparison. It follows [the shared contract](../CONTRACT.md). It is evidence only. No language is adopted.

## Build

Needs Rust 1.99.1 with Cargo, which `rust-toolchain.toml` selects, and a C compiler, because SQLite is compiled from C. Run in this folder. Set `CARGO_TARGET_DIR` to a folder outside the checkout.

Windows x64, with the Visual Studio C++ build tools. `BASE` is the folder that holds this checkout and `OUT`:

```powershell
$env:CARGO_TARGET_DIR = "BASE\OUT"
cargo build --release --locked --config "target.x86_64-pc-windows-msvc.rustflags=['--remap-path-prefix=BASE=/build','--remap-path-prefix=$HOME\.cargo=/cargo']"
```

`.cargo/config.toml` links the C runtime into the file, so the target computer does not need the Visual C++ package.

Linux x64, with the `x86_64-unknown-linux-musl` target and `musl-gcc`:

```sh
CARGO_TARGET_DIR=BASE/OUT cargo build --release --locked --target x86_64-unknown-linux-musl \
  --config "target.x86_64-unknown-linux-musl.rustflags=['--remap-path-prefix=BASE=/build','--remap-path-prefix=$HOME/.cargo=/cargo']"
```

| Artifact | Toolchain | Build time | Bytes | Linking |
| --- | --- | --- | --- | --- |
| Windows x64 | MSVC | 25.0 s | 2,310,144 | Imports Windows system DLLs only |
| Linux x64 | musl, in WSL Ubuntu | 12.7 s | 2,903,808 | Static, no interpreter |
| Linux ARM64 | | | | Not built |

Measured once each on 15 December 2026, on the same computer, with an empty target folder and the crates already downloaded. Build times of the two systems are not comparable.

**Reproducible: Linux yes, Windows no.** Builds in two different folders gave identical Linux files. The Windows files differ in 20 bytes: the linker's timestamp in four places and a debug ID. The linker option `/Brepro` should remove both. It was not tried.

**The Windows file contains the builder's user folder name**, in paths of the Rust standard library under `.rustup`. The remapping above does not cover that folder. Add it before anyone publishes a file.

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
