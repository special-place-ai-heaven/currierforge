#!/usr/bin/env python3
"""cf_bus.py - Debian bus.sh-compatible adapter over the pinned CurrierForge core.

Keeps the legacy bus.sh command surface and rules (post validation, wake text, ack/done/seen,
wakecheck, read, audit, archive). Storage is the CurrierForge SQLite store in BUS_DIR.

Exit codes: 0 ok; 1 ONLY "wakecheck: nothing new" after a successful check; 2 usage, validation
or any failure (visible, retryable, reader position untouched); 3 unknown MSGID on ack/done/seen.
"""
import argparse, collections, fcntl, hashlib, os, random, re, sqlite3, subprocess, sys, tempfile, time, unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE = Path(os.environ.get("CF_CORE", ROOT / "currierforge.py"))
WAKE = Path(os.environ.get("CF_WAKE_CHECK", ROOT / "tools" / "wake" / "wake_check.py"))
PINS = {"core": "274abc0a9c14b5631fafc120140c47c8c10a5ed8fd70d0dd4a8e3761e0a22094",
        "wake": "83ad6567f2ceade3c2900ff50fd004d044b6276a1efb7d4eecce6af899e8c778"}
BUS_DIR = Path(os.environ["BUS_DIR"]).resolve() if os.environ.get("BUS_DIR") else None
POSDIR = BUS_DIR / ".positions" if BUS_DIR is not None else None
TYPES = "TASK QUESTION ANSWER REVIEW BLOCKER DECISION STATUS FYI".split()
WAKE_TYPES = "TASK QUESTION BLOCKER DECISION".split()
NOWAKE = "NO WAKE: do not SendToAgent for this"
BOT = re.compile(r"[A-Za-z0-9_-]+( [A-Za-z0-9_-]+)*")
MSGID = re.compile(r"MSG-\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}-[A-Za-z0-9_-]+( [A-Za-z0-9_-]+)*-[0-9A-Za-z]+")
ACKONLY = {"ack", "acked", "acknowledged", "ok", "okay", "k", "thanks", "thank you", "thx", "ty",
           "received", "noted", "got it", "roger", "seen", "will do", "on it"}
TIMEOUT = 30
START_OF_HISTORY = "start-of-history"  # Adapter-only position, never passed to the core.


class Fail(Exception):
    def __init__(self, msg, code=2):
        super().__init__(msg)
        self.code = code


def die(msg):
    raise Fail(msg)


def env():
    e = dict(os.environ)
    e["BUS_DIR"] = str(BUS_DIR)
    return e


def pinned_bytes(w):
    """H4: read the pinned file ONCE, verify those bytes, and only ever execute these same bytes."""
    p = CORE if w == "core" else WAKE
    try:
        data = p.read_bytes()
    except OSError as e:
        die(f"cannot read pinned {w} file: {e.strerror}")
    if hashlib.sha256(data).hexdigest() != PINS[w]:
        die(f"pinned {w} file hash mismatch")
    return data


# The core runs from the verified bytes on stdin; argv carries only its CLI (H4, no hash-then-exec window).
CORE_LOADER = ("import sys\nns = {'__name__': 'cf_core'}\n"
               "exec(compile(sys.stdin.buffer.read(), '<pinned CurrierForge>', 'exec'), ns)\n"
               "raise SystemExit(ns['main']())\n")
# The wake helper's read-only child reloads by path. Verify the bytes in the child too.
PILOT_OLD = "pilot = run_path(sys.argv.pop(1))\n"
PILOT_NEW = ("import hashlib\n_pp = sys.argv.pop(1)\nwith open(_pp, 'rb') as _pf:\n    _pb = _pf.read()\n"
             "if hashlib.sha256(_pb).hexdigest() != %r:\n    raise SystemExit('pinned wake_check hash mismatch')\n"
             "pilot = {'__name__': 'cf_wake_check', '__file__': _pp}\nexec(compile(_pb, _pp, 'exec'), pilot)\n") % PINS["wake"]
PILOT_MAIN = 'raise SystemExit(core["main"]())'
SAFE_READ_FLAGS = ("if sys.argv[1] in ('read', 'fetch'):\n"
                   "    sys.argv.remove('--raw')\n")
TRANSIENT = ("changed during the check", "changed before the check", "store busy; retry", "does not match its page count")
RETRIES = 12
LB = set("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
_WAKE = {}


def core(args):
    src = pinned_bytes("core")
    try:
        r = subprocess.run([sys.executable, "-I", "-B", "-c", CORE_LOADER, *args], input=src,
                           capture_output=True, env=env(), timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        die("underlying call timed out; nothing changed that was not reported, retry")
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace").strip()


def wake_ns(raw=False):
    """Load the pinned wake_check in-process from verified bytes (H4)."""
    if raw not in _WAKE:
        data = pinned_bytes("wake")
        real = str(WAKE.resolve())
        ns = {"__name__": "cf_wake_check", "__file__": real}
        exec(compile(data, real, "exec"), ns)
        cli = ns["READ_ONLY_CLI"]
        if cli.count(PILOT_OLD) != 1 or cli.count(PILOT_MAIN) != 1:
            die("pinned wake_check layout unexpected; refusing")
        cli = cli.replace(PILOT_OLD, PILOT_NEW)
        if not raw:
            # Use normal core rendering on the same identity-bound read-only path.
            cli = cli.replace(PILOT_MAIN, SAFE_READ_FLAGS + PILOT_MAIN)
        ns["READ_ONLY_CLI"] = cli
        _WAKE[raw] = ns
    return _WAKE[raw]


def wake_check(to, mode, value=None, *, raw=False):
    """mode: position(file|None) | recover | fetch(id). Returns bytes; raises Fail on any error.
    F4: bounded retry (jittered backoff, ~10 s max) when a concurrent writer invalidated the read-only check."""
    ns = wake_ns(raw)
    try:
        label = ns["recipient_label"](to)
    except Exception:
        die("bad recipient label")
    args = argparse.Namespace(store=BUS_DIR, to=label, source=CORE, source_sha256=PINS["core"],
                              recover_open=(mode == "recover"),
                              position_file=Path(value) if mode == "position" and value else None,
                              fetch=value if mode == "fetch" else None)
    for attempt in range(RETRIES):
        try:
            return ns["read_once"](args)
        except (ns["CheckError"], OSError, ValueError, RecursionError, sqlite3.Error, subprocess.TimeoutExpired) as e:
            msg = str(e)
            if attempt + 1 < RETRIES and any(t in msg for t in TRANSIENT):
                time.sleep(min(0.05 * 2 ** attempt, 1.0) * (0.5 + random.random()))
                continue
            die("wake_check: " + (msg or type(e).__name__))
    die("wake_check: retries exhausted")


def label(v):
    return v if LB.intersection(v) else v.strip()


def esc(v):
    """H5: escape anything that could break a line or drive a terminal before printing store metadata."""
    out = []
    for ch in str(v):
        if ch in LB or unicodedata.category(ch) in ("Cc", "Cf"):
            o = ord(ch)
            out.append(f"\\x{o:02x}" if o <= 0xFF else (f"\\u{o:04x}" if o <= 0xFFFF else f"\\U{o:08x}"))
        else:
            out.append(ch)
    return "".join(out)


def ro_query(sql, params=()):
    """Read-only metadata lookup in the store (no subprocess). Raises Fail on schema mismatch."""
    uri = (BUS_DIR / "currierforge.sqlite3").resolve().as_uri() + "?mode=ro"
    for attempt in range(8):
        try:
            db = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                if (db.execute("PRAGMA application_id").fetchone()[0] != 0x43524647
                        or db.execute("PRAGMA user_version").fetchone()[0] != 3):
                    die("unsupported store schema")
                return db.execute(sql, params).fetchall()
            finally:
                db.close()
        except sqlite3.OperationalError as e:
            if attempt == 7 or "locked" not in str(e) and "busy" not in str(e):
                raise
            time.sleep(0.05 * (attempt + 1))


def chunks(xs, n=500):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def page_meta(ids, open_ids):
    """F2/F5: senders+audiences of ids and DONE/REJECTED receipt senders of open_ids, in one read-only query each."""
    sender, aud, fin = {}, {}, collections.defaultdict(set)
    for ch in chunks(set(ids) | set(open_ids)):
        q = ",".join("?" * len(ch))
        for mid, s, a in ro_query(f"SELECT message_id, sender, audience FROM events WHERE message_id IN ({q})", ch):
            sender[mid], aud[mid] = label(s), {label(n) for n in a.split(",")}
    for ch in chunks(open_ids):
        q = ",".join("?" * len(ch))
        for par, s in ro_query(f"SELECT parent, sender FROM events WHERE status IN ('DONE','REJECTED') AND parent IN ({q})", ch):
            s, a = label(s), aud.get(par, set())
            if "@ALL" in a or s in a:
                fin[par].add(s)
    return sender, aud, fin


def resolve_alias(mid):
    """F3: accept the legacy hyphenated spelling of a core ID whose sender has spaces."""
    if " " in mid or not (BUS_DIR / "currierforge.sqlite3").is_file():
        return mid
    if ro_query("SELECT 1 FROM events WHERE message_id = ?", (mid,)):
        return mid
    rows = ro_query("SELECT message_id FROM events WHERE operation = 'post' AND parent IS NULL "
                    "AND instr(message_id, ' ') > 0 AND replace(message_id, ' ', '-') = ?", (mid,))
    return rows[0][0] if len(rows) == 1 else mid


def trim(s):
    return s.strip(" \t\r\n")


def name_ok(s):
    return BOT.fullmatch(s) is not None


def norm_list(raw, kind):
    out = []
    for p in raw.split(","):
        t = trim(p)
        if not t:
            die(f"bad --{kind} entry: '{p}'")
        if t == "@ALL":
            if kind != "to":
                die(f"--{kind} must name bots, not @ALL")
            out.append("@ALL")
            continue
        if not name_ok(t):
            die(f"bad --{kind} entry: '{t}'")
        out.append(t)
    return ",".join(out)


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def pos_paths(me):
    h = hashlib.sha256(me.encode()).hexdigest()[:32]
    return POSDIR / f"{h}.pos", POSDIR / f"{h}.lock"


def read_pos(path):
    try:
        t = path.read_bytes().strip()
    except FileNotFoundError:
        return None
    try:
        return t.decode("ascii") if t else None
    except UnicodeDecodeError:
        die(f"position file {path} is corrupt (not ASCII); position not advanced, fix or remove it")


def save_pos(path, token):
    POSDIR.mkdir(mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=POSDIR, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def pages(me, start):
    """Yield (events, next_token) pages after start token, read-only; raises Fail on any error."""
    token = None if start == START_OF_HISTORY else start
    for _ in range(100000):
        POSDIR.mkdir(mode=0o700, exist_ok=True)
        tmp = None
        if token:
            fd, tmp = tempfile.mkstemp(dir=POSDIR, prefix=".poll-")
            with os.fdopen(fd, "w") as f:
                f.write(token + "\n")
        try:
            out = wake_check(me, "position", tmp)
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        import json
        rep = json.loads(out)
        if rep["status"] == "idle":
            return
        if rep["status"] != "work":
            die("unexpected wake_check status")
        yield rep["events"], rep["suggested_position"]
        token = rep["suggested_position"]
    die("page loop limit reached")


def actionable(ev, me):
    """A real assignment/message for me: an original post by someone else; receipts and ACK/DONE stubs are silent."""
    return (ev["op"] == "post" and "parent" not in ev and ev["from"] != me
            and not (ev["type"] == "STATUS" and ev["status"] in ("ACK", "DONE")))


def fresh_hours(start):
    """Only a genuinely fresh inbox uses the core's previous/current UTC hour window."""
    if start is None:
        current = datetime.now(timezone.utc)
        return tuple(stamp.strftime("%Y-%m-%d-%H") for stamp in (current - timedelta(hours=1), current))


def windowed_pages(me, start):
    hours = fresh_hours(start)
    for events, token in pages(me, start):
        if hours is not None:
            # Keep the initial lower bound. After fetching, include any UTC
            # rollover while the page was in flight before saving its token.
            current = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H")
            hours = (hours[0], max(hours[1], current))
        yield events, token, hours


def in_window(ev, hours):
    if hours is None:
        return True
    stamp = datetime.fromisoformat(ev["id"][4:29]).astimezone(timezone.utc)
    return hours[0] <= stamp.strftime("%Y-%m-%d-%H") <= hours[1]


def require_store():
    if not (BUS_DIR / "currierforge.sqlite3").is_file():
        die("store missing or unavailable: " + str(BUS_DIR / "currierforge.sqlite3"))


def parse_to(argv, extra=()):
    to, rest, i = None, {}, 0
    while i < len(argv):
        a = argv[i]
        if a == "--to" and i + 1 < len(argv):
            to = trim(argv[i + 1]); i += 2
        elif a in extra:
            rest[a] = True; i += 1
        elif a in ("--thread", "--type", "--since") and i + 1 < len(argv):
            rest[a] = argv[i + 1]; i += 2
        else:
            die(f"unknown arg {a}")
    return to, rest


def cmd_wakecheck(argv):
    to, _ = parse_to(argv)
    if to is None or not name_ok(to):
        die("wakecheck needs --to BOT")
    require_store()
    pos, _l = pos_paths(to)
    start = read_pos(pos)
    n = sum(1 for evs, _t, hours in windowed_pages(to, start) for ev in evs
            if actionable(ev, to) and in_window(ev, hours))
    if n > 0:
        print(n)
        return 0
    print(f"nothing new for {to}")
    return 1


def cmd_read(argv):
    to, rest = parse_to(argv, ("--all", "--open", "--all-hours", "--recover-open", "--raw"))
    if to is not None and not name_ok(to):
        die("bad --to entry")
    if to is None and "--all" not in rest:
        die("read needs --to BOT (or --all)")
    raw = "--raw" in rest
    if raw and "--recover-open" not in rest:
        die("--raw requires read --recover-open")
    if raw and sys.stdout.isatty():
        die("capture raw output as bytes instead of displaying it in a terminal")
    require_store()
    if "--recover-open" in rest:
        if to is None:
            die("--recover-open needs --to BOT")
        sys.stdout.buffer.write(wake_check(to, "recover", raw=raw))
        sys.stdout.buffer.flush()
        return 0
    if "--all" in rest:
        a = ["read"] + ([f"--to={to}"] if to else []) + (["--open"] if "--open" in rest else []) \
            + (["--all-hours"] if "--all-hours" in rest else [])
        for k in ("--thread", "--type", "--since"):
            if k in rest:
                a.append(f"{k}={rest[k]}")
        rc, out, err = core(a)
        if rc != 0:
            die(err.replace("currierforge: ", "") or "read failed")
        sys.stdout.write(out)
        return 0
    if "--since" in rest:
        print("NOTE: --since is ignored by a position read (legacy parity); use --all --since", file=sys.stderr)
    pos, lock = pos_paths(to)
    POSDIR.mkdir(mode=0o700, exist_ok=True)
    with open(lock, "a") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            die("another read for this recipient is running; retry")
        shown = 0
        start = read_pos(pos)
        for evs, token, hours in windowed_pages(to, start):
            out = []
            hits = [ev for ev in evs if actionable(ev, to) and in_window(ev, hours)
                    and rest.get("--thread") in (None, ev["thread"]) and rest.get("--type") in (None, ev["type"])]
            rcpts = [ev for ev in evs if ev["op"] != "post" and ev["from"] != to and "parent" in ev]
            want_open = "--open" in rest
            sender, aud, fin = page_meta({ev["parent"] for ev in rcpts},
                                         [ev["id"] for ev in hits] if want_open else [])
            for ev in evs:
                if ev in hits:
                    if want_open:
                        a, d = aud.get(ev["id"], set()), fin.get(ev["id"], set())
                        # F2: same rule as the core's read --open: DONE/REJECTED by me, or by every named recipient.
                        if ev["status"] != "OPEN" or to in d or ("@ALL" not in a and a and a <= d):
                            continue
                    out.append(wake_check(to, "fetch", ev["id"]).decode("utf-8")); shown += 1
                elif ev in rcpts and sender.get(ev["parent"]) == to:
                    out.append(f"RECEIPT {esc(ev['op'])} {esc(ev['parent'])} BY {esc(ev['from'])}\n")
            sys.stdout.write("".join(out)); sys.stdout.flush()
            save_pos(pos, token)  # only after the whole page was handled and written
        if shown == 0:
            print("(no new messages)")
    return 0


def validate_answer(frm, to, reference):
    if reference == "-":
        die("a named ANSWER requires --re with an original TASK or direct QUESTION ID")
    require_store()
    rows = ro_query(
        "SELECT sender, audience, kind FROM events WHERE message_id = ? AND operation = 'post' "
        "AND parent IS NULL AND kind IN ('TASK', 'QUESTION')", (reference,)
    )
    if not rows:
        die("--re must identify an existing original TASK or direct QUESTION")
    sender, audience, kind = rows[0]
    sender = label(sender)
    recipients = {label(name) for name in audience.split(",")}
    if kind == "QUESTION" and "@ALL" in recipients:
        die("--re must identify a direct QUESTION")
    if frm == sender or ("@ALL" not in recipients and frm not in recipients) or to != sender:
        die("a named ANSWER must go from a recipient to the original sender")


def record_wake(mid, frm, wake, deduplicate):
    log = BUS_DIR / "wakes.log"
    line = f"{mid} | {frm} | {wake}\n".encode("utf-8")
    if deduplicate:
        # Another process can retry the same request after the core returns its existing ID.
        with log.open("a+b") as wl:
            fcntl.flock(wl, fcntl.LOCK_EX)
            wl.seek(0)
            prefix = f"{mid} | ".encode("utf-8")
            if any(row.startswith(prefix) for row in wl):
                return False
            wl.write(line)
    else:
        with log.open("ab") as wl:
            wl.write(line)
    return True


def cmd_post(argv):
    f = dict(frm="", to="", thread="-", type="FYI", prio="normal", status="OPEN", re="-", body=None, bodyfile=None, wake="", rid=None)
    keys = {"--from": "frm", "--to": "to", "--thread": "thread", "--type": "type", "--prio": "prio", "--status": "status",
            "--re": "re", "--body": "body", "--wake": "wake", "--body-file": "bodyfile", "--request-id": "rid"}
    i = 0
    while i < len(argv):
        if argv[i] in keys and i + 1 < len(argv):
            f[keys[argv[i]]] = argv[i + 1]; i += 2
        else:
            raise Fail(f"unknown arg {argv[i]}")
    if not f["frm"] or not f["to"]:
        die("--from and --to are required")
    frm = trim(f["frm"])
    if not name_ok(frm):
        die(f"bad --from entry: '{frm}'")
    to = norm_list(f["to"], "to")
    if f["re"] != "-" and not MSGID.fullmatch(f["re"]):
        die(f"bad --re MSGID: {f['re']}")
    if f["re"] != "-":
        f["re"] = resolve_alias(f["re"])
    body = f["body"] if f["body"] is not None else ""
    if f["bodyfile"]:
        try:
            body = Path(f["bodyfile"]).read_text(encoding="utf-8").rstrip("\n")
        except OSError as e:
            die(f"cannot read body file: {e.strerror}")
    if not body:
        die("empty body")
    typ = f["type"]
    if typ not in TYPES:
        die(f"invalid --type {typ}: use one of {'|'.join(TYPES)}")
    cap = 6000 if typ == "REVIEW" else 3000
    size = len(body.encode("utf-8"))
    if size > cap:
        die(f"body too big: put it in a file and link the path ({size} > {cap} bytes)")
    if f["status"] in ("ACK", "DONE"):
        die(f"--status {f['status']} post refused: ack/done never post. Use 'bus.sh {f['status'].lower()} MSGID --from {frm}'")
    if typ == "STATUS":
        if any(re.fullmatch(r"[^ ]+ (ACK|DONE) on [^ ]+", ln) for ln in body.split("\n")):
            die(f"ack/done stub post refused: use 'bus.sh ack|done MSGID --from {frm}'")
        norm = re.sub(r"^ +", "", re.sub(r"\s+", " ", body.lower()))
        norm = re.sub(r"[\s!-/:-@\[-`{-~]+$", "", norm)
        if norm in ACKONLY:
            die(f"ack-only STATUS post refused: use 'bus.sh ack MSGID --from {frm}' or 'bus.sh done MSGID --from {frm}'")
    if not f["wake"]:
        die("--wake is required: name the TO bots that must act (comma list), or --wake none with --to @ALL")
    to_list = to.split(",")
    to_all = "@ALL" in to_list
    named_answer = not to_all and typ == "ANSWER"
    if named_answer:
        validate_answer(frm, to, f["re"])
    if not to_all and typ in ("STATUS", "FYI"):
        die(f"--type {typ} with a named --to is refused: use DECISION, BLOCKER, QUESTION, or REVIEW with ACCEPT|REJECT|BLOCK|APPROVE, and put every TO bot in --wake")
    wake_list, wake = [], f["wake"]
    if wake == "none":
        if not to_all:
            die("--wake none is only allowed with --to @ALL; name every TO bot in --wake")
    else:
        can = named_answer or typ in WAKE_TYPES or (typ == "REVIEW" and re.search(r"(?<![A-Za-z0-9_])(ACCEPT|REJECT|BLOCK|APPROVE)(?![A-Za-z0-9_])", body, re.I))
        if not can:
            die(f"--type {typ} may not wake: use TASK|QUESTION|BLOCKER|DECISION, "
                "an ANSWER linked to its TASK or direct QUESTION, or REVIEW with a verdict")
        wake = norm_list(wake, "wake")
        wake_list = wake.split(",")
        for w in wake_list:
            if not (to_all or w in to_list):
                die(f"--wake {w} is not in --to {to}")
        if not to_all and sorted(to_list) != sorted(wake_list):
            die(f"--wake must be exactly the TO bots (any order), no extras, no missing: --to {to} --wake {wake}")
    # F3: --opt=value so option-like values (-x, --help, --body) reach the core verbatim.
    a = ["post", f"--from={frm}", f"--to={to}", f"--thread={f['thread']}", f"--type={typ}", f"--prio={f['prio']}",
         f"--status={f['status']}", f"--re={f['re']}", f"--body={body}"]
    if f["rid"]:
        a.append(f"--request-id={f['rid']}")
    for attempt in range(6):
        rc, out, err = core(a)
        # SQLITE_BUSY rolls the whole transaction back (core 'with db:'), so a retry cannot double-post.
        if rc != 0 and "store busy; retry" in err and attempt < 5:
            time.sleep(0.1 * (attempt + 1) * (0.5 + random.random()))
            continue
        break
    if rc != 0:
        die(err.replace("currierforge: ", "") or "post failed")
    mid = out.strip()
    if not MSGID.fullmatch(mid):
        die("core returned an unexpected message id; do not retry blindly: check the store")
    logerr = None
    try:
        if not record_wake(mid, frm, wake, deduplicate=named_answer):
            wake_list = []
    except OSError as e:
        logerr = e.strerror or str(e)
    print(mid)
    for w in wake_list:
        print(f'WAKE {w} (SendToAgent): BUS WAKE: run bus.sh wakecheck --to "{w}"; if it exits 1, end the turn silently. Else bus.sh read --to "{w}". Reply on the bus.')
    if wake_list:
        print("NOTE: on receiving a wake, run 'bus.sh wakecheck --to <YOU>' first; if it exits 1, end the turn with no reply.")
    else:
        print(NOWAKE)
    if logerr is not None:
        sys.stdout.flush()
        print(f"ERROR: message {mid} was COMMITTED but the wakes.log append failed ({logerr}); "
              f"do NOT re-post it: send the WAKE lines above and repair wakes.log", file=sys.stderr)
        return 2
    return 0


def cmd_receipt(cmd, argv):
    if not argv or argv[0].startswith("--"):
        die("need MSGID and --from")
    mid, frm, i = argv[0], "", 1
    while i < len(argv):
        if argv[i] == "--from" and i + 1 < len(argv):
            frm = argv[i + 1]; i += 2
        else:
            i += 1
    if not frm:
        die("need MSGID and --from")
    frm = trim(frm)
    if not name_ok(frm):
        die(f"bad --from entry: '{frm}'")
    if not MSGID.fullmatch(mid):
        die(f"bad MSGID: {mid}")
    require_store()
    mid = resolve_alias(mid)
    mine = {}
    for op, snd, ts in ro_query("SELECT operation, sender, timestamp FROM events WHERE parent = ? "
                                "AND operation IN ('ack', 'done', 'seen')", (mid,)):
        if label(snd) == frm:
            mine.setdefault(op, ts)
    # F3: legacy parity, OPEN->ACK->DONE only; a repeat or downgrade reports "already ...".
    if cmd == "seen" and "seen" in mine:
        print("already seen"); print(NOWAKE); return 0
    if cmd in ("ack", "done") and "done" in mine:
        print(f"already done: STATUS: DONE by {frm} @ {mine['done']}"); print(NOWAKE); return 0
    if cmd == "ack" and "ack" in mine:
        print(f"already acked: STATUS: ACK by {frm} @ {mine['ack']}"); print(NOWAKE); return 0
    rc, out, err = core([cmd, mid, f"--from={frm}"])
    if rc != 0:
        msg = err.replace("currierforge: ", "")
        if "existing original message" in msg:
            raise Fail(f"no message {mid} on the bus; nothing changed", 3)
        if "not a recipient" in msg:
            die(f"{frm} is not a TO recipient of {mid}: only its recipients can {cmd} it (by design, F6); "
                f"reply with 'bus.sh post ... --re {mid}' instead")
        die(msg or f"{cmd} failed")
    lbl = {"ack": "ACK", "done": "DONE", "seen": "SEEN"}[cmd]
    print(f"ok: {mid} STATUS: {lbl} by {frm} @ {now_iso()} (receipt recorded, nothing posted)" if cmd != "seen" else "ok")
    print(NOWAKE)
    return 0


def cmd_audit(argv):
    since = ""
    if argv[:1] == ["--since"] and len(argv) == 2:
        since = argv[1]
    elif argv:
        die(f"unknown arg {argv[0]}")
    require_store()
    woke = set()
    try:
        woke = {ln.split(" | ")[0] for ln in (BUS_DIR / "wakes.log").read_text().splitlines()}
    except FileNotFoundError:
        pass
    db = sqlite3.connect((BUS_DIR / "currierforge.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        if db.execute("PRAGMA application_id").fetchone()[0] != 0x43524647 or db.execute("PRAGMA user_version").fetchone()[0] != 3:
            die("unsupported store schema for audit")
        rows = db.execute("SELECT message_id, sender, kind, timestamp FROM events WHERE operation='post' AND parent IS NULL AND NOT (kind='STATUS' AND status IN ('ACK','DONE') AND thread='-' AND audience='@ALL' AND reference<>'-') ORDER BY sequence").fetchall()
    finally:
        db.close()
    for mid, snd, kind, ts in rows:
        if mid not in woke and (not since or ts >= since):
            print(mid, snd, kind)
    return 0


USAGE = """bus.sh (CurrierForge Debian adapter) - same commands as the legacy bus.sh
  post --from BOT --to A,B (or --to @ALL) --wake A,B (or --wake none) [--thread ID] [--type T] [--prio P] [--status S] [--re MSGID] [--request-id KEY] (--body TXT | --body-file F)
  read --to BOT [--thread ID] [--type T] [--open]        # position read (advances after each fully handled page)
  read [--to BOT] --all [--thread ID] [--type T] [--since ISO] [--open] [--all-hours]   # snapshot, no position
  read --to BOT --recover-open [--raw]                   # older open work, no position; raw only redirected
  wakecheck --to BOT      # exit 0 + count | exit 1 "nothing new" (only after a successful check) | exit 2 failure
  ack|done|seen MSGID --from BOT
  audit [--since ISO] | archive
"""


def main(argv):
    os.umask(0o077)  # H6 (bus.sh sets it too)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE, end="")
        return 0
    cmd, rest = argv[0], argv[1:]
    try:
        if BUS_DIR is None:
            die("set BUS_DIR to the selected CurrierForge store")
        if cmd == "post":
            return cmd_post(rest)
        if cmd == "read":
            return cmd_read(rest)
        if cmd == "wakecheck":
            return cmd_wakecheck(rest)
        if cmd in ("ack", "done", "seen"):
            return cmd_receipt(cmd, rest)
        if cmd == "audit":
            return cmd_audit(rest)
        if cmd == "archive":
            require_store()
            rc, out, err = core(["archive"])
            if rc:
                die(err)
            print("archived")
            return 0
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2
    except Fail as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return e.code
    except Exception as e:  # F1/H1: never fall through to Python's exit 1 ("nothing new")
        print(f"ERROR: {type(e).__name__}: {esc(e)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
