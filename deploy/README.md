# Local installer

This step installs CurrierForge on one computer. It does not pair, sync or use the network.

Copy `profiles/windows.example.toml` or `profiles/debian.example.toml` and replace the placeholders. Keep the copy outside the clone. `profiles/vps.example.toml` is for a later step. `plan` refuses it here because its relay mode is not `none`.

```text
python deploy/setup.py plan --profile PROFILE
python deploy/setup.py apply --profile PROFILE
python deploy/setup.py doctor --profile PROFILE --local
python deploy/setup.py undo --profile PROFILE
```

`plan` only reads. `apply` writes inside `state_dir`: a private copy at `core/currierforge.py`, `manifest.json` and an empty `projects/PROJECT/store` directory. The manifest records `sync_database_created` as false. No sync database is created. A second `apply` changes nothing. A managed file you edited is left as it is. When the reviewed core is newer and the installed file still matches the manifest, the previous bytes are kept under `previous/` before the new copy is written.

On Linux, `state_dir` is mode `0700`. On Windows it gets an owner-only access list with inheritance protected. POSIX mode `0700` is not applied. Administrators and the system account can still take ownership. Parent directories are left as they are. When apply runs elevated, a directory owned by the Administrators group counts as its own, so another administrator's directory is not told apart by owner, while a nonempty directory without an installer manifest is still refused. If Windows cannot set the owner while it writes the access list, the owner is left as it was.

The installer refuses a UNC path, a Windows drive that is remote, unknown or missing, and a Linux path on a network or host-shared mount. A remote disk that presents itself as a local fixed disk, such as iSCSI or a network block device, is not detected.

If apply is killed after it creates the directories and before it writes `manifest.json`, the installer then refuses that directory. When it holds nothing you need, remove the directory yourself and run apply again.

`doctor --local` checks Python 3.11 or newer, reports that interpreter's SQLite version, and checks free space, managed hashes and directory privacy. It posts one synthetic task through the managed copy, using a disposable store under `state_dir`, and deletes that store. It does not open the project store. An optional `--body-file` supplies that task's bytes. `--paired` is refused.

If doctor is killed, a directory whose name starts with `doctor-` can remain under `state_dir`. `undo` keeps that directory and reports it.

The installer does not use `BUS_DIR` to choose where to write. It sets `BUS_DIR` only for the doctor check's own child, and points `HOME`, `USERPROFILE`, `LOCALAPPDATA` and `XDG_STATE_HOME` at that child's scratch directory.

A profile in this step has `runtime` `windows` or `linux`, `relay.mode` `none` and `memory.mode` `disabled`. `trust_anchor_ref` and every `[secrets]` value must be `env:NAME` or `file:PATH`. Those references are not opened and are not printed.

`undo` deletes a managed file only when its bytes still match the manifest. A project store that holds data, a file you edited and anything else the installer did not create are kept. When nothing remains, `state_dir` is removed. Running `undo` again is safe.
