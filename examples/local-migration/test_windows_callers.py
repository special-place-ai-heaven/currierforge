"""Offline native Windows and Git Bash wrapper checks.

Use native Windows Python with WSL and Git for Windows installed. Set
CURRIERFORGE_TEST_WSL_DISTRO to the exact registered name of a disposable
test distro with Bash and Python 3. CURRIERFORGE_TEST_GIT_BASH may point to a
nonstandard Git Bash executable. Messages and stores are generated in fresh
temporary directories. The test never uses installed caller wrappers.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


DRAFT = Path(__file__).resolve().parent
CORE = DRAFT.parents[1] / "currierforge.py"
LAUNCHER = DRAFT / "bus.sh"
WRAPPERS = tuple(Path("callers") / name for name in (
    "local-bin/bus.cmd", "local-bin/bus", "agent-bus/bus.sh",
))
POST_ARGS = ["--from", "FIXTURE_WIN", "--to", "FIXTURE_READER", "--type", "TASK"]
BODY = "Synthetic Windows body: šč, Łódź, 東京.\n".encode("utf-8")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(os.name == "nt", "wrappers require native Windows Python")
class WindowsCallers(unittest.TestCase):
    def test_native_wrappers_preserve_body_and_store_routing(self):
        distro = os.environ.get("CURRIERFORGE_TEST_WSL_DISTRO")
        if not distro:
            self.skipTest("set CURRIERFORGE_TEST_WSL_DISTRO to a disposable registered test distro")
        wsl_exe = shutil.which("wsl.exe")
        if not wsl_exe:
            self.skipTest("wsl.exe is required")
        bundled_bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git" / "bin" / "bash.exe"
        git_bash = Path(os.environ.get("CURRIERFORGE_TEST_GIT_BASH", bundled_bash))
        if not git_bash.is_file():
            self.skipTest("Git for Windows Bash is missing; set CURRIERFORGE_TEST_GIT_BASH if installed elsewhere")
        wsl = [wsl_exe, "-d", distro, "--exec"]
        names = [path.relative_to("callers").as_posix() for path in WRAPPERS]
        pins = {path: sha(path) for path in (CORE, LAUNCHER, *(DRAFT / name for name in WRAPPERS))}
        settings = {}

        def run(argv, *, store=None, required=True):
            env = os.environ.copy()
            for key in ("BUS_DIR", "WSLENV", "CURRIERFORGE_SWITCH_ROOT",
                        "CURRIERFORGE_WSL_DISTRO", "CURRIERFORGE_WSL_LAUNCHER",
                        "CURRIERFORGE_LEGACY_WINDOWS_ALIAS"):
                env.pop(key, None)
            env.update(settings)
            if store:
                env["BUS_DIR"] = store
            result = subprocess.run(
                list(map(str, argv)), env=env, capture_output=True, timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if not required:
                return result
            self.assertEqual(result.returncode, 0, (argv, result.stdout, result.stderr))
            return result.stdout.strip()

        probe = run([*wsl, "sh", "-c", "command -v bash && command -v python3"], required=False)
        if probe.returncode:
            self.fail(f"the selected WSL distro needs Bash and Python 3: {probe.stderr!r}")

        def linux_path(path):
            return run([*wsl, "wslpath", "-a", "-u", str(path)]).decode("utf-8")

        fixture = ""
        with tempfile.TemporaryDirectory(prefix="windows-callers-") as temp:
            scratch = Path(temp)
            try:
                fixture = run([*wsl, "mktemp", "-d", "/var/tmp/currierforge-windows-callers-XXXXXXXX"]).decode("ascii")
                run([*wsl, "cp", linux_path(CORE), f"{fixture}/currierforge.py"])
                run([*wsl, "touch", f"{fixture}/cutover.lock"])
                target = f"{fixture}/bus.sh"
                run([*wsl, "cp", linux_path(LAUNCHER), target])
                run([*wsl, "chmod", "700", target])
                state = (
                    "import json,pathlib,sys;"
                    "p=pathlib.Path(sys.argv[1]); s=p.stat();"
                    "(p/'switch-state.json').write_text(json.dumps(dict("
                    "phase='switched',root=str(p),legacy_root=str(p),"
                    "new_directory=[s.st_dev,s.st_ino],core_sha256=sys.argv[2])))"
                )
                run([*wsl, "python3", "-I", "-B", "-c", state, fixture, sha(CORE)])
                for name, exported in zip(names, WRAPPERS, strict=True):
                    copy = scratch / name
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(DRAFT / exported, copy)

                alias = fixture + "/legacy-alias"
                settings.update({
                    "CURRIERFORGE_WSL_DISTRO": distro,
                    "CURRIERFORGE_WSL_LAUNCHER": target,
                    "CURRIERFORGE_SWITCH_ROOT": fixture,
                    "CURRIERFORGE_LEGACY_WINDOWS_ALIAS": alias,
                })

                local_body = scratch / "body with spaces.txt"
                local_body.write_bytes(BODY)
                ext4_body = f"{fixture}/body.txt"
                run([*wsl, "cp", linux_path(local_body), ext4_body])
                unc_bus = rf"\\wsl$\{distro}" + alias.replace("/", "\\")
                unc_body = rf"\\wsl$\{distro.swapcase()}" + ext4_body.replace("/", "\\")
                cmd = ["cmd.exe", "/d", "/c", scratch / names[0]]
                git = [git_bash, (scratch / names[1]).as_posix()]
                old_shim = [git_bash, (scratch / names[2]).as_posix()]
                first = run([
                    *cmd, "post", *POST_ARGS, "--request-id", "windows-repeat", "--body-file", local_body,
                ], store=unc_bus)
                unc_retry = run([
                    *cmd, "post", *POST_ARGS, "--request-id", "windows-repeat", "--body-file", unc_body,
                ], store=unc_bus, required=False)
                retried = run([
                    *cmd, "post", *POST_ARGS, "--request-id", "windows-repeat", "--body-file", local_body,
                ], store=unc_bus)
                if not first.startswith(b"MSG-") or retried != first:
                    raise AssertionError("Windows drive and WSL UNC arguments did not retry the same post")
                second = run([*git, "post", *POST_ARGS, "--body-file", ext4_body])
                isolated_root = rf"\\wsl$\{distro}" + (fixture + "/isolated").replace("/", "\\")
                isolated_id = run([*old_shim, "post", *POST_ARGS, "--body-file", local_body.as_posix()], store=isolated_root)
                linux_id = run([
                    *cmd, "post", *POST_ARGS, "--body-file", local_body,
                ], store=fixture + "/isolated-linux")
                wrong_paths = [
                    (rf"\\wsl$\{wrong}" + fixture.replace("/", "\\"),
                     rf"\\wsl$\{wrong}" + ext4_body.replace("/", "\\"))
                    for wrong in (distro + "-not-this-distro", "CurrierForgeOtherFixture")
                ]
                default_db = f"{fixture}/store/currierforge.sqlite3"
                default_before = run([*wsl, "sha256sum", default_db])
                refusals = []
                for wrong_store, wrong_body in wrong_paths:
                    refusals.extend([
                        run([*cmd, "post", *POST_ARGS, "--body-file", local_body], store=wrong_store, required=False),
                        run([*cmd, "post", *POST_ARGS, "--body-file", wrong_body], store=unc_bus, required=False),
                    ])
                if run([*wsl, "sha256sum", default_db]) != default_before:
                    raise AssertionError("an invalid distribution changed the default SQLite file")
                ids = []
                for folder in ("store", "isolated", "isolated-linux"):
                    db = f"{fixture}/{folder}/currierforge.sqlite3"
                    check = (
                        "import sqlite3,sys,json;"
                        "c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);"
                        "print(json.dumps([c.execute('pragma integrity_check').fetchone()[0],"
                        "list(c.execute('select message_id,body from events order by sequence'))]))"
                    )
                    health, rows = json.loads(run([*wsl, "python3", "-I", "-B", "-c", check, db]))
                    if health != "ok" or any(body.encode("utf-8") != BODY for _, body in rows):
                        raise AssertionError("unexpected SQLite integrity result or changed body bytes")
                    ids.append([message.encode("ascii") for message, _ in rows])
                if ids != [[first, second], [isolated_id], [linux_id]]:
                    raise AssertionError("Windows caller retry duplicated a row or crossed a store boundary")
                if any(sha(path) != expected for path, expected in pins.items()):
                    raise AssertionError("input pin changed during verification")
                if unc_retry.returncode != 0 or unc_retry.stdout.strip() != first:
                    raise AssertionError("native cmd wrapper did not preserve the WSL UNC body-file argument")
                if any(wrong.returncode == 0 or wrong.stdout or b"distribution" not in wrong.stderr for wrong in refusals):
                    raise AssertionError("wrong-distribution override did not fail before writing")
            finally:
                if fixture:
                    cleanup = (
                        "import pathlib,re,shutil,sys;"
                        "p=pathlib.Path(sys.argv[1]);"
                        "assert p.parent==pathlib.Path('/var/tmp') and p.resolve()==p and "
                        "re.fullmatch(r'currierforge-windows-callers-[A-Za-z0-9]{8}',p.name);"
                        "shutil.rmtree(p)"
                    )
                    run([*wsl, "python3", "-I", "-B", "-c", cleanup, fixture])


if __name__ == "__main__":
    unittest.main()
