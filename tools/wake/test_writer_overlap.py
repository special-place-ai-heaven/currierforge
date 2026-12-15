"""Regression checks for an ordinary CurrierForge writer overlapping a wake."""
import argparse
from contextlib import closing, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic_ns
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
CORE = ROOT.parents[1] / "currierforge.py"
HELPER = ROOT / "wake_check.py"
DB = "currierforge.sqlite3"
RECIPIENT = "QA_SYNTHETIC"
FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
PY = [sys.executable, "-I", "-B"]
RUN = subprocess.run
# The only reasons a writer may give a reader. A crash of the pinned child must not look like one of them.
RETRYABLE = (
    rb"\Awake_check: (store database changed (before|during) the check"
    rb"|store database size does not match its page count"
    rb"|database is locked"
    rb"|CurrierForge check failed \(exit 1\): (currierforge|wake_check): "
    rb"(store busy; retry|store database changed (before|during) the check"
    rb"|store database size does not match its page count))\r?\n\Z"
)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): [sha(p), p.stat().st_ino, p.stat().st_size,
                                        p.stat().st_mtime_ns]
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def describe(argv, store, code, stdout, stderr):
    return {
        "argv": [str(arg) for arg in argv], "store": str(store), "exit": code,
        "stdout": stdout.decode("utf-8", errors="backslashreplace"),
        "stderr": stderr.decode("utf-8", errors="backslashreplace"),
        "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
        "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
    }


class WriterOverlap(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="currierforge-overlap-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.store = self.work / "bus"
        self.db = self.store / DB
        self.checkpoint = self.work / "checkpoint.pos"
        self.evidence = {"commands": []}
        self.post("seed")
        anchor = json.loads(self.success(self.run_child(
            self.core("inbox", "--to", RECIPIENT))))["position"]
        self.checkpoint.write_text(anchor + "\n", encoding="ascii")
        self.evidence["before"] = snapshot(self.work)

    def core(self, *args):
        return [*PY, str(CORE), *args]

    def wake(self, *args, store=None):
        store = self.store if store is None else store
        return [*PY, str(HELPER), "--source", str(CORE), "--source-sha256", sha(CORE), "--store", str(store),
                "--to", RECIPIENT, *args]

    def write_args(self, key):
        return self.core("post", "--from", "QA_AUTHOR", "--to", RECIPIENT,
                         "--thread", key, "--type", "TASK", "--request-id", key,
                         "--body", "disposable inert content")

    def run_child(self, argv, *, store=None):
        store = self.store if store is None else store
        result = RUN(argv, env=os.environ | {"BUS_DIR": str(store)},
                     capture_output=True, timeout=15, creationflags=FLAGS)
        self.evidence["commands"].append(describe(
            argv, store, result.returncode, result.stdout, result.stderr))
        return result

    def success(self, result):
        self.assertEqual((result.returncode, result.stderr), (0, b""), result)
        return result.stdout

    def post(self, key, *, store=None):
        message = self.success(self.run_child(self.write_args(key), store=store)).splitlines()
        self.assertEqual(len(message), 1)
        self.assertRegex(message[0], rb"^MSG-[^\s]+$")
        return message[0].decode("ascii")

    def read_options(self):
        return argparse.Namespace(source=CORE, source_sha256=sha(CORE), store=self.store, to=RECIPIENT,
                                  position_file=self.checkpoint, fetch=None, recover_open=False)

    def assert_committed_once(self, key, message):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute(
                "SELECT message_id FROM events WHERE thread = ? AND operation = 'post'", (key,)
            ).fetchall(), [(message,)])
            self.assertEqual(db.execute(
                "SELECT message_id FROM post_requests WHERE request_id = ?", (key,)
            ).fetchall(), [(message,)])
        check = json.loads(self.success(self.run_child(
            self.wake("--position-file", str(self.checkpoint)))))
        self.assertEqual(check["status"], "work")
        self.assertIn(message, [event["id"] for event in check["events"]])
        self.assertEqual(snapshot(self.work)["checkpoint.pos"],
                         self.evidence["before"]["checkpoint.pos"])

    def test_writer_first_post_commits_during_coordinated_wake(self):
        module = runpy.run_path(str(HELPER))
        arrivals = []

        def wait_for_real_writer(argv, **kwargs):
            # The wake has reached its child dispatch. Finish an ordinary POST
            # while the wake invocation is still in flight, then run its real read.
            writer = self.run_child(self.write_args("coordinated"))
            child = RUN(argv, **kwargs)
            self.evidence["commands"].append(describe(
                argv, self.store, child.returncode, child.stdout, child.stderr))
            arrivals.append(writer)
            return child

        with patch.object(subprocess, "run", side_effect=wait_for_real_writer):
            try:
                output = module["read_once"](self.read_options())
                self.evidence["overlapped_wake"] = {"stdout": output.decode("utf-8")}
            except (module["CheckError"], OSError, sqlite3.Error) as error:
                self.evidence["overlapped_wake"] = {"error": str(error)}
        self.assertEqual(len(arrivals), 1, "wake never reached its real reader dispatch")
        self.assertEqual(snapshot(self.work)["checkpoint.pos"],
                         self.evidence["before"]["checkpoint.pos"])
        writer = arrivals[0]
        if writer.returncode:
            self.assertEqual((writer.returncode, writer.stdout), (1, b""), writer)
            self.assertIn(b"store busy; retry", writer.stderr)
            self.assertEqual(snapshot(self.work), self.evidence["before"])
            self.fail(f"first pinned POST failed while wake was in flight: {writer.stderr.decode().strip()}")
        output = self.success(writer).splitlines()
        self.assertEqual(len(output), 1)
        self.assertRegex(output[0], rb"^MSG-[^\s]+$")
        self.assert_committed_once("coordinated", output[0].decode("ascii"))

    def test_real_wake_and_post_cli_overlap(self):
        for index in range(3):
            with self.subTest(round=index):
                key = f"actual-{index}"
                check = self.wake("--position-file", str(self.checkpoint))
                post = self.write_args(key)
                env = os.environ | {"BUS_DIR": str(self.store)}
                options = dict(env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=FLAGS)
                started = monotonic_ns()
                with subprocess.Popen(check, **options) as reader:
                    with subprocess.Popen(post, **options) as writer:
                        self.assertIsNone(reader.poll(), "wake exited before POST started")
                        self.assertIsNone(writer.poll(), "POST exited before overlap observation")
                        overlap = monotonic_ns()
                        write_out, write_err = writer.communicate(timeout=10)
                        read_out, read_err = reader.communicate(timeout=10)
                self.evidence.setdefault("overlaps", []).append(
                    {"round": index, "both_alive_ns_after_start": overlap - started})
                self.evidence["commands"].extend([
                    describe(check, self.store, reader.returncode, read_out, read_err),
                    describe(post, self.store, writer.returncode, write_out, write_err),
                ])
                self.assertEqual((writer.returncode, write_err), (0, b""), write_err)
                if reader.returncode:
                    self.assertEqual(reader.returncode, 1)
                    self.assertEqual(read_out, b"")
                    self.assertRegex(read_err, RETRYABLE)
                else:
                    self.assertEqual(read_err, b"")
                    self.assertIn(json.loads(read_out)["status"], ("idle", "work"))
                output = write_out.splitlines()
                self.assertEqual(len(output), 1)
                self.assertRegex(output[0], rb"^MSG-[^\s]+$")
                self.assert_committed_once(key, output[0].decode("ascii"))

    def test_replaced_store_is_rejected_at_dispatch(self):
        module = runpy.run_path(str(HELPER))
        decoy = self.work / "replacement"
        self.post("replacement", store=decoy)
        original = self.work / "original.sqlite3"
        self.evidence["before_swap"] = snapshot(self.work)

        def substitute(argv, **kwargs):
            self.db.rename(original)
            shutil.copyfile(decoy / DB, self.db)
            return RUN(argv, **kwargs)

        with patch.object(subprocess, "run", side_effect=substitute):
            with self.assertRaises((module["CheckError"], PermissionError)) as rejection:
                module["read_once"](self.read_options())
        self.evidence["swap_error"] = str(rejection.exception)
        self.assertEqual(snapshot(self.work)["checkpoint.pos"],
                         self.evidence["before"]["checkpoint.pos"])
        if original.exists():
            self.assertEqual(sha(original), self.evidence["before"]["bus/" + DB][0])
            self.assertEqual(sha(self.db), sha(decoy / DB))
            self.assertIn("chang", str(rejection.exception).lower())
        else:
            self.skipTest("this runtime blocked the synthetic in-flight rename")

    def test_locked_store_is_not_reported_idle(self):
        with closing(sqlite3.connect(self.db)) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            blocked = self.run_child(self.wake("--position-file", str(self.checkpoint)))
            self.assertEqual((blocked.returncode, blocked.stdout), (1, b""))
            self.assertIn(b"store busy; retry", blocked.stderr.lower())
            blocker.rollback()
        result = self.run_child(self.wake("--position-file", str(self.checkpoint)))
        self.assertEqual(json.loads(self.success(result)), {"status": "idle"})
        self.assertEqual(snapshot(self.work), self.evidence["before"])

    def test_store_path_permission_error_has_no_output_or_progress(self):
        module = runpy.run_path(str(HELPER))
        real_stat = Path.lstat

        def denied(path, *args, **kwargs):
            if path == self.db:
                raise PermissionError("fixture permission denied at path stat")
            return real_stat(path, *args, **kwargs)

        stdout = io.BytesIO()
        stderr = io.StringIO()
        with patch.object(Path, "lstat", denied), patch.object(sys, "stdout") as stream:
            stream.buffer = stdout
            with redirect_stderr(stderr):
                code = module["main"](self.wake("--position-file", str(self.checkpoint))[4:])
        self.evidence["permission_error"] = {
            "exit": code, "stdout": stdout.getvalue().decode(), "stderr": stderr.getvalue()
        }
        self.assertEqual((code, stdout.getvalue()), (1, b""))
        self.assertIn("permission denied", stderr.getvalue().lower())
        self.assertEqual(snapshot(self.work), self.evidence["before"])



if __name__ == "__main__":
    unittest.main()
