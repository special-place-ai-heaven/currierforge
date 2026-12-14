"""Guard in front of the unchanged CurrierForge core.

A name must be assigned, then claimed, before a write may use it.
The core file is not modified. State lives in identity.sqlite3 beside it.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import secrets
import sqlite3
import stat
import sys
import uuid
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path


SIDECAR = "identity.sqlite3"
APP_ID = 0x49444E54
READS = {None, "help", "read", "inbox", "fetch", "archive"}
ROOT = Path(__file__).resolve().parents[2]
_CORE = None
_BEFORE_CORE = None


class Refuse(Exception):
    pass


def _sidecar_info(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise Refuse("identity file is not a supported sidecar")
    return info


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    try:
        return _dispatch(list(argv))
    except Refuse as error:
        detail = " ".join(str(error).split())
        print(f"identity: {detail}", file=sys.stderr)
        return 1
    except sqlite3.OperationalError:
        print("identity: store busy; retry", file=sys.stderr)
        return 1
    except sqlite3.DatabaseError:
        print("identity: identity file is not a supported sidecar", file=sys.stderr)
        return 1


def _dispatch(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help", "help"}:
        print(
            "assign NAME --code-file FILE\n"
            "claim NAME --code-file FILE --token-file FILE\n"
            "revoke NAME --by WHO\n"
            "status [NAME]\n"
            "check NAME --token-file FILE\n"
            "run [--token-file FILE] -- COMMAND ...",
        )
        return 0
    command, rest = argv[0], argv[1:]
    if command == "assign":
        return _assign(rest)
    if command == "claim":
        return _claim(rest)
    if command == "revoke":
        return _revoke(rest)
    if command == "status":
        return _status(rest)
    if command == "check":
        return _check(rest)
    if command == "run":
        return _run(rest)
    raise Refuse("unknown command")


def _assign(argv: list[str]) -> int:
    _reject_inline_secret(argv)
    code_file, rest = _flag(argv, "--code-file")
    if code_file is None or len(rest) != 1:
        raise Refuse("usage: assign NAME --code-file FILE")
    name = _name(rest[0])
    store = _bus_dir()
    path = Path(code_file)
    created: list[Path] = []
    with _connect(store, create=True) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            row = _name_row(db, name)
            if row is not None:
                raise Refuse(_taken(row))
            code = secrets.token_bytes(32)
            _write_new(path, code)
            created.append(path)
            db.execute(
                "INSERT INTO names (name, state, code_hash, session_id, since) VALUES (?, 'assigned', ?, NULL, ?)",
                (name, _digest(code), _stamp()),
            )
            db.commit()
            created.clear()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            for item in created:
                item.unlink(missing_ok=True)
            raise
    return 0


def _claim(argv: list[str]) -> int:
    _reject_inline_secret(argv)
    code_file, rest = _flag(argv, "--code-file")
    token_file, rest = _flag(rest, "--token-file")
    if code_file is None or token_file is None or len(rest) != 1:
        raise Refuse("usage: claim NAME --code-file FILE --token-file FILE")
    name = _name(rest[0])
    store = _bus_dir()
    path = Path(token_file)
    created: list[Path] = []
    with _connect(store, create=True) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            row = _name_row(db, name)
            if row is None:
                raise Refuse(f"name {name} is not assigned")
            if row["state"] == "held":
                raise Refuse(_held(row))
            try:
                code = Path(code_file).read_bytes()
            except OSError:
                raise Refuse(f"enrollment code for {name} cannot be read") from None
            stored = row["code_hash"]
            if not isinstance(stored, (bytes, bytearray)) or not secrets.compare_digest(_digest(code), stored):
                raise Refuse(f"enrollment code for {name} does not match")
            session = _new_session()
            token = _new_token()
            started = _stamp()
            _write_new(path, token)
            created.append(path)
            try:
                db.execute(
                    """INSERT INTO sessions (session_id, name, token_hash, started, ended, revoked_by)
                       VALUES (?, ?, ?, ?, NULL, NULL)""",
                    (session, name, _digest(token), started),
                )
            except sqlite3.IntegrityError:
                raise Refuse("session id is already used") from None
            db.execute(
                """UPDATE names SET state = 'held', code_hash = NULL, session_id = ?, since = ? WHERE name = ?""",
                (session, started, name),
            )
            db.commit()
            created.clear()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            for item in created:
                item.unlink(missing_ok=True)
            raise
    try:
        Path(code_file).unlink()
    except OSError:
        pass
    print(session)
    return 0


def _revoke(argv: list[str]) -> int:
    who, rest = _flag(argv, "--by")
    if who is None or len(rest) != 1 or not who.strip() or "\n" in who or "\r" in who:
        raise Refuse("usage: revoke NAME --by WHO")
    name = _name(rest[0])
    store = _bus_dir()
    with _connect(store, create=False) as db:
        if db is None:
            raise Refuse(f"name {name} is not held")
        db.execute("BEGIN IMMEDIATE")
        try:
            row = _name_row(db, name)
            if row is None:
                raise Refuse(f"name {name} is not held")
            when = _stamp()
            if row["state"] == "held" and row["session_id"]:
                db.execute(
                    "UPDATE sessions SET ended = ?, revoked_by = ? WHERE session_id = ? AND ended IS NULL",
                    (when, who, row["session_id"]),
                )
            else:
                db.execute(
                    """INSERT INTO sessions (session_id, name, token_hash, started, ended, revoked_by)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (_new_session(), name, _digest(_new_token()), row["since"], when, who),
                )
            db.execute("DELETE FROM names WHERE name = ?", (name,))
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
    return 0


def _status(argv: list[str]) -> int:
    if len(argv) > 1:
        raise Refuse("usage: status [NAME]")
    name = _name(argv[0]) if argv else None
    store = _bus_dir()
    with _connect(store, create=False) as db:
        if db is None:
            return 0
        if name is None:
            rows = db.execute("SELECT * FROM names ORDER BY name").fetchall()
        else:
            row = _name_row(db, name)
            rows = [] if row is None else [row]
    for row in rows:
        if row["state"] == "held":
            print(f"{row['name']} held {row['session_id']} since {row['since']}")
        else:
            print(f"{row['name']} assigned since {row['since']}")
    return 0


def _check(argv: list[str]) -> int:
    _reject_inline_secret(argv)
    token_file, rest = _flag(argv, "--token-file")
    if token_file is None or len(rest) != 1:
        raise Refuse("usage: check NAME --token-file FILE")
    name = _name(rest[0])
    store = _bus_dir()
    path = store / SIDECAR
    if _sidecar_info(path) is None:
        raise Refuse(f"name {name} is not held")
    try:
        raw = Path(token_file).read_bytes()
    except OSError:
        raise Refuse("token file cannot be read") from None
    digest = _digest(raw)
    uri = path.resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        app = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if app != APP_ID or version != 1:
            raise Refuse("identity file is not a supported sidecar")
        _prove(db, digest, name)
    finally:
        db.close()
    return 0


def _run(argv: list[str]) -> int:
    if "--" not in argv:
        _reject_inline_secret(argv)
        raise Refuse("usage: run [--token-file FILE] -- COMMAND")
    split = argv.index("--")
    guard_argv = argv[:split]
    _reject_inline_secret(guard_argv)
    token_file, unknown = _flag(guard_argv, "--token-file")
    if unknown:
        raise Refuse("unknown run option")
    core_argv = argv[split + 1:]
    store = _bus_dir()
    parsed = _parse_core(core_argv)
    if parsed is None or parsed.command in READS:
        if token_file is not None:
            raise Refuse("a read does not take a token")
        return _call_core(core_argv)
    if token_file is None:
        raise Refuse("a write needs a token file")
    sender = getattr(parsed, "sender", None)
    if not sender:
        raise Refuse("a write needs exactly one --from name")
    try:
        raw = Path(token_file).read_bytes()
    except OSError:
        raise Refuse("token file cannot be read") from None
    digest = _digest(raw)
    with _connect(store, create=False) as db:
        if db is None:
            raise Refuse(f"name {sender} is not held")
        # The sidecar lock is held across the core call so another assign,
        # claim or revoke through this tool cannot land in between. The core
        # commit is a different file, so this is not one transaction.
        db.execute("BEGIN IMMEDIATE")
        try:
            _prove(db, digest, sender)
            if _BEFORE_CORE is not None:
                _BEFORE_CORE()
            return _call_core(core_argv)
        finally:
            if db.in_transaction:
                db.rollback()


def _prove(db: sqlite3.Connection, digest: bytes, sender: str) -> None:
    matched = None
    for row in db.execute("SELECT session_id, name, token_hash, ended FROM sessions"):
        if secrets.compare_digest(digest, row["token_hash"]):
            matched = row
    if matched is None:
        raise Refuse("token is not valid")
    if matched["ended"] is not None:
        raise Refuse("token is refused because that session has ended")
    if not secrets.compare_digest(matched["name"].encode(), sender.encode()):
        raise Refuse(f"token does not hold {sender}")


def _core_module():
    global _CORE
    if _CORE is not None:
        return _CORE
    path = ROOT / "currierforge.py"
    spec = importlib.util.spec_from_file_location("_currierforge_beside_guard", path)
    if spec is None or spec.loader is None:
        raise Refuse("core file cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _CORE = module
    return module


def _parse_core(argv: list[str]):
    parser = _core_module().cli()
    try:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            return parser.parse_args(list(argv))
    except SystemExit as exited:
        if exited.code in (0, None):
            return None
        raise Refuse("core arguments are not valid") from None


def _call_core(argv: list[str]) -> int:
    try:
        return _core_module().main(list(argv))
    except SystemExit as exited:
        code = 0 if exited.code in (0, None) else exited.code
        return code if isinstance(code, int) else 1


@contextmanager
def _connect(store: Path, *, create: bool):
    path = store / SIDECAR
    if _sidecar_info(path) is None and not create:
        yield None
        return
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode = DELETE")
        db.execute("PRAGMA busy_timeout = 5000")
        _ensure(db)
        _owner_only(path)
        yield db
    finally:
        db.close()


def _ensure(db: sqlite3.Connection) -> None:
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if app == APP_ID and version == 1:
        return
    if app or version:
        raise Refuse("identity file is not a supported sidecar")
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("""
            CREATE TABLE names (
                name TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                code_hash BLOB,
                session_id TEXT,
                since TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                token_hash BLOB NOT NULL,
                started TEXT NOT NULL,
                ended TEXT,
                revoked_by TEXT
            )
        """)
        db.execute("CREATE UNIQUE INDEX one_holder ON sessions(name) WHERE ended IS NULL")
        db.execute(f"PRAGMA application_id = {APP_ID}")
        db.execute("PRAGMA user_version = 1")
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise


def _name_row(db: sqlite3.Connection, name: str):
    return db.execute("SELECT * FROM names WHERE name = ?", (name,)).fetchone()


def _taken(row) -> str:
    if row["state"] == "held":
        return _held(row)
    return f"name {row['name']} is already assigned since {row['since']}"


def _held(row) -> str:
    return f"name {row['name']} is held by session {row['session_id']} since {row['since']}"


def _new_session() -> str:
    return uuid.uuid4().hex


def _new_token() -> bytes:
    return secrets.token_bytes(32)


def _write_new(path: Path, data: bytes) -> None:
    if path.exists():
        raise Refuse("refusing to replace an existing file")
    # Windows text mode turns a line feed into two bytes and changes the secret.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise Refuse("refusing to replace an existing file") from None
    except OSError:
        raise Refuse("could not create the secret file") from None
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise Refuse("could not write the secret file")
            view = view[written:]
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)
        raise
    os.close(fd)
    _owner_only(path)


def _owner_only(path: Path) -> None:
    # Mode is applied after create. POSIX checks require 0600.
    # Windows keeps the folder access list. The test skips the mode there.
    if os.name != "posix":
        return
    os.chmod(path, 0o600)


def _flag(argv: list[str], flag: str) -> tuple[str | None, list[str]]:
    if flag not in argv:
        prefixed = [item for item in argv if item.startswith(flag + "=")]
        if not prefixed:
            return None, argv
        if len(prefixed) != 1:
            raise Refuse(f"{flag} was given twice")
        value = prefixed[0].split("=", 1)[1]
        if value == "":
            raise Refuse(f"{flag} needs a value")
        return value, [item for item in argv if item != prefixed[0]]
    indexes = [index for index, item in enumerate(argv) if item == flag]
    if len(indexes) != 1:
        raise Refuse(f"{flag} was given twice")
    index = indexes[0]
    if index + 1 >= len(argv):
        raise Refuse(f"{flag} needs a value")
    value = argv[index + 1]
    if value.startswith("--"):
        raise Refuse(f"{flag} needs a value")
    return value, argv[:index] + argv[index + 2:]


def _reject_inline_secret(argv: list[str]) -> None:
    for item in argv:
        if item in {"--token", "--code"} or item.startswith("--token=") or item.startswith("--code="):
            raise Refuse("a secret is not accepted from command text")


def _name(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or value == "@ALL"
        or any(char in value for char in ",/\\\r\n\t ")
        or any(ord(char) < 32 for char in value)
    ):
        raise Refuse("name is not usable")
    return value


def _bus_dir() -> Path:
    raw = os.environ.get("BUS_DIR", "")
    if not raw.strip():
        raise Refuse("BUS_DIR is empty")
    store = Path(raw).expanduser()
    if not store.is_dir():
        raise Refuse("BUS_DIR is not a directory")
    return store


def _digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    raise SystemExit(main())
