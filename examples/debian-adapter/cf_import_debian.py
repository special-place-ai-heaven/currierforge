#!/usr/bin/env python3
"""cf_import_debian.py - import a legacy Bash bus (bus.sh) history into a CurrierForge v3 store, then reconcile.

  import    --legacy DIR --store DIR --private-dir DIR [--source FILE] [--source-sha256 HEX]
  reconcile --legacy DIR --store DIR --private-dir DIR [--source FILE] [--source-sha256 HEX] [--wake-check FILE]

The legacy directory is only read. The store is built as STORE.partial-PID and renamed into place only
after integrity and count checks pass. A failed import removes its own unpublished partial;
a later run can prune an interrupted import's abandoned partial.
Output is aggregate counts only; disputed rows go to PRIVATE_DIR/disputes.jsonl (mode 600).
"""
import argparse, collections, fcntl, glob, hashlib, json, os, re, shutil, sqlite3, stat, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

CORE_SHA = "ef39aae99ca033798b8b2263b7a96ab636c64bcfaa96d867f9e2f1f310c42493"
WAKE_SHA = "83ad6567f2ceade3c2900ff50fd004d044b6276a1efb7d4eecce6af899e8c778"
RANK = {"OPEN": 0, "ACK": 1, "DONE": 2, "REJECTED": 2}
STUB = re.compile(r"([^ ]+) (ACK|DONE) on (MSG-\S+)")
READ = re.compile(r"READ (.+?) BY (.+) @ (\S+)")
HOUR_FILE = re.compile(r"BUS-([0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2})\.md")
# H2/H5: legacy ID shape: MSG-<ISO ts>-<FROM, spaces kept or hyphenated>-<hex or legacy [0-9a-z] suffix>
ID_SHAPE = re.compile(r"MSG-\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d-([A-Za-z0-9_-]+(?: [A-Za-z0-9_-]+)*)-([0-9a-z]+)")
BODY_COUNT = re.compile(r"[1-9][0-9]{0,17}")
# The legacy writer counts any new record marker inside a body. Without a count,
# a second complete header could also be a new record after a missing delimiter.
EMBEDDED_HEADER = re.compile(
    rf"### {ID_SHAPE.pattern}\r?\nFROM: (?P<header_sender>[^\r\n]+)\r?\nTO: [^\r\n]+\r?\n"
    r"(?:[A-Z-]+:[^\r\n]*\r?\n)*TYPE: [^\r\n]+\r?\n"
    r"(?:[A-Z-]+:[^\r\n]*\r?\n)*---(?:\r?\n|$)"
)
PILOT_OLD = "pilot = run_path(sys.argv.pop(1))\n"
PILOT_NEW = ("import hashlib\n_pp = sys.argv.pop(1)\nwith open(_pp, 'rb') as _pf:\n    _pb = _pf.read()\n"
             "if hashlib.sha256(_pb).hexdigest() != %r:\n    raise SystemExit('pinned wake_check hash mismatch')\n"
             "pilot = {'__name__': 'cf_wake_check', '__file__': _pp}\nexec(compile(_pb, _pp, 'exec'), pilot)\n") % WAKE_SHA


def verified(path, sha, what):
    """H4: read once, verify, and return the bytes that will be executed (never re-read by path)."""
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != sha:
        sys.exit(f"{what} hash mismatch")
    return data


def load_core(path, source_sha256):
    if source_sha256 != CORE_SHA:
        sys.exit("core SHA-256 must match the pinned repository core")
    ns = {"__name__": "cf_core"}
    exec(compile(verified(path, source_sha256, "core"), "<pinned CurrierForge>", "exec"), ns)
    return ns


def load_wake(path):
    real = str(Path(path).resolve())
    ns = {"__name__": "cf_wake_check", "__file__": real}
    exec(compile(verified(real, WAKE_SHA, "wake_check"), real, "exec"), ns)
    if ns["READ_ONLY_CLI"].count(PILOT_OLD) != 1:
        sys.exit("pinned wake_check layout unexpected; refusing")
    ns["READ_ONLY_CLI"] = ns["READ_ONLY_CLI"].replace(PILOT_OLD, PILOT_NEW)
    return ns


def legacy_snapshot(legacy):
    """Parse under a shared flock on the legacy .lock (legacy writers take it exclusively); never creates it."""
    lp, fd = Path(legacy) / ".lock", None
    if lp.is_file():
        fd = os.open(lp, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(fd)
                    sys.exit("legacy bus lock busy for 15 s; retry")
                time.sleep(0.1)
    try:
        return parse_legacy(legacy)
    finally:
        if fd is not None:
            os.close(fd)


def pos_name(label):
    return hashlib.sha256(label.encode()).hexdigest()[:32] + ".pos"


def parse_ts(s):
    d = datetime.fromisoformat(s)
    if d.utcoffset() is None:
        raise ValueError("naive timestamp")
    return d


def id_ts(mid):
    return parse_ts(mid[4:29])


def legacy_entries(root, folder=None):
    path = root if folder is None else root / folder
    try:
        return sorted(path.iterdir())
    except FileNotFoundError:
        if folder is not None:
            return []
        sys.exit(f"legacy history directory is missing: {str(root)!r}")
    except OSError as error:
        sys.exit(f"cannot list legacy history at {str(path)!r}: {error.strerror}")


def parse_history_file(root, path, tag, base_offset, posts, reads):
    location = path.relative_to(root).as_posix()
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            sys.exit(f"legacy history must be a regular file at {location!r}")
        raw = path.read_bytes()
    except OSError as error:
        sys.exit(f"cannot read legacy history at {location!r}: {error.strerror}")

    return len(raw), parse_history_records(raw, location, tag, base_offset, posts, reads)


def parse_history_records(raw, location, tag, base_offset, posts, reads):
    state = None
    other = 0
    offset = base_offset
    lines = raw.split(b"\n")
    if lines[-1]:
        where = f"{location}:{len(lines)}"
        sys.exit(f"incomplete legacy history line at {where!r}")
    for number, line in enumerate(lines[:-1], 1):
        where = f"{location}:{number}"
        start = offset
        offset += len(line) + 1
        try:
            decoded = line.decode("utf-8")
        except UnicodeDecodeError:
            sys.exit(f"invalid UTF-8 in legacy history at {where!r}")

        ln = decoded.removesuffix("\r")
        if state == "body":
            if remaining:
                body.append(ln if crlf else decoded)
                remaining -= 1
            elif ln == "===":
                content = "\n".join(body)
                if count is None and any(
                    match[1] in (match["header_sender"], match["header_sender"].replace(" ", "-"))
                    for match in EMBEDDED_HEADER.finditer(content)
                ):
                    sys.exit(f"ambiguous uncounted legacy body at {frame_location!r}")
                posts.append(dict(id=mid, hdr=hdr, body=content, tag=tag,
                                  src="hour" if tag else "queue", start=frame_offset,
                                  order=len(posts)))
                state = None
            elif count is not None:
                sys.exit(f"expected frame delimiter after BODY-LINES at {where!r}")
            else:
                body.append(ln if crlf else decoded)
        elif ln.startswith("### MSG-"):
            if state == "header":
                sys.exit(f"unfinished legacy header at {frame_location!r} before {where!r}")
            mid, hdr, body, state = ln[4:], {}, [], "header"
            count = None
            frame_location, frame_offset = where, start
        elif state == "header":
            if ln == "---":
                if not {"FROM", "TO", "TYPE"} <= hdr.keys():
                    sys.exit(f"incomplete legacy header at {frame_location!r}")
                crlf = decoded.endswith("\r")
                remaining, state = count or 0, "body"
            elif ":" in ln:
                key, value = ln.split(":", 1)
                if key.strip().upper() == "BODY-LINES":
                    if count is not None:
                        sys.exit(f"duplicate BODY-LINES at {where!r}")
                    if key != "BODY-LINES" or not value.startswith(" ") or not BODY_COUNT.fullmatch(value[1:]):
                        sys.exit(f"invalid BODY-LINES at {where!r}")
                    count = int(value[1:])
                else:
                    hdr[key] = value.removeprefix(" ").rstrip()
            elif ln.strip():
                sys.exit(f"invalid legacy header line at {where!r}")
        elif ln == "===":
            sys.exit(f"unmatched legacy frame delimiter at {where!r}")
        elif ln.strip():
            match = READ.fullmatch(ln)
            if match:
                reads.append(dict(ref=match[1], by=match[2].strip(), ts=match[3], raw=ln))
            else:
                other += 1
    if state is not None:
        sys.exit(f"unfinished legacy {state} at {frame_location!r}")
    return other


def parse_legacy(legacy):
    legacy = Path(legacy)
    hours = collections.defaultdict(list)
    for entries in (legacy_entries(legacy, "archive"), legacy_entries(legacy)):
        for path in entries:
            match = HOUR_FILE.fullmatch(path.name)
            if match:
                hours[match[1]].append(path)
    queued = [path for path in legacy_entries(legacy, "queue") if path.suffix == ".msg"]

    posts, reads, other = [], [], 0
    for tag, paths in sorted(hours.items()):
        offset = 0
        for path in paths:
            size, unparsed = parse_history_file(legacy, path, tag, offset, posts, reads)
            offset += size
            other += unparsed
    for path in queued:
        _, unparsed = parse_history_file(legacy, path, None, 0, posts, reads)
        other += unparsed
    if not (posts or reads):
        sys.exit(f"no nonempty legacy history with a complete record at {str(legacy)!r}")

    ledger = []
    sl = legacy / "status.log"
    if sl.is_file():
        for ln in sl.read_text(encoding="utf-8", errors="replace").splitlines():
            p = ln.split(" | ")
            if len(p) >= 4:
                ledger.append(dict(ref=p[0], st=p[1], by=p[2], ts=p[3], raw=ln))
    cursors = {}
    cd = legacy / ".cursor"
    if cd.is_dir():
        for f in sorted(cd.iterdir()):
            if f.is_file() and not f.name.endswith(".tmp"):
                parts = f.read_text(encoding="utf-8", errors="replace").split()
                cursors[f.name] = parts
    return dict(posts=posts, reads=reads, ledger=ledger, cursors=cursors, other=other, hours=len(hours), queued=len(queued))


def recipients_of(posts, cursors):
    names = set(cursors)
    for p in posts:
        names.add(p["hdr"].get("FROM", "").strip())
        for n in p["hdr"].get("TO", "").split(","):
            names.add(n.strip())
    names.discard("@ALL"); names.discard("")
    return sorted(names)


def effective_status(posts, ledger):
    """LEGACY semantics (used only as reconcile's 'before'): last ledger word by anyone, ACK included."""
    led = {}
    for e in ledger:
        if e["st"] in RANK and RANK[e["st"]] >= RANK.get(led.get(e["ref"], "OPEN"), 0):
            led[e["ref"]] = e["st"]
    out = {}
    for p in posts:
        st = p["hdr"].get("STATUS", "OPEN").strip()
        if p["id"] in led and RANK.get(led[p["id"]], 0) >= RANK.get(st, 0):
            st = led[p["id"]]
        out[p["id"]] = st
    return out


def import_status(posts, ledger, core):
    """F6: imported status. Only DONE/REJECTED by an addressed recipient closes a row; a ledger ACK (and its
    in-place 'STATUS: ACK' rewrite) keeps it OPEN like a post-cutover ack; an in-place DONE written by a
    disputed non-recipient is undone."""
    aud = {p["id"]: core["audience_names"](p["hdr"].get("TO", "")) for p in posts}
    closed, led_close, led_ack = {}, set(), set()
    for e in ledger:
        if e["st"] == "ACK":
            led_ack.add(e["ref"])
        elif e["st"] in ("DONE", "REJECTED"):
            led_close.add(e["ref"])
            if e["ref"] in aud and core["addressed_receipt_sender"](e["by"], aud[e["ref"]]) is not None:
                closed[e["ref"]] = e["st"]
    out = {}
    for p in posts:
        h, i = p["hdr"].get("STATUS", "OPEN").strip(), p["id"]
        if i in closed:
            st = closed[i]
        elif h in ("DONE", "REJECTED") and i in led_close:
            st = "OPEN"          # rewritten in place by a non-recipient only
        elif h == "ACK" and (i in led_ack or i in led_close):
            st = "OPEN"          # in-place ack rewrite: core ack never closes
        else:
            st = h
        out[i] = st
    return out


def build(P, core):
    """Return (events, disputes, stats) with events in final insertion order."""
    st = collections.Counter()
    disputes = []
    eff = import_status(P["posts"], P["ledger"], core)
    originals, posts_out, seen_ids = {}, [], {}
    sender_value, audience_value, header_value = core["sender_value"], core["audience_value"], core["header_value"]

    def dispute(cat, raw):
        st["disputed:" + cat] += 1
        disputes.append(dict(category=cat, **raw))

    for p in P["posts"]:
        h = p["hdr"]
        mm = ID_SHAPE.fullmatch(p["id"])
        frm = h.get("FROM", "").strip()
        if not mm or mm[1] not in (frm, frm.replace(" ", "-")):
            dispute("bad-id-shape-or-sender", dict(id=p["id"][:200], reason="ID does not match legacy shape or FROM"))
            continue
        try:
            ts = id_ts(p["id"])
            sender = sender_value(h.get("FROM", ""))
            aud = audience_value(h.get("TO", ""))
            thread = header_value(h.get("THREAD", "-") or "-")
            kind = header_value(h.get("TYPE", ""))
            prio = header_value(h.get("PRIORITY", "normal") or "normal")
            ref = header_value(h["RE"]) if h.get("RE") else "-"
            if "RE" not in h:
                st["normalized:missing_RE_header"] += 1
            if not p["body"]:
                raise ValueError("empty body")
        except Exception as e:
            dispute("bad-header-or-id", dict(id=p["id"], reason=str(e)))
            continue
        if p["id"] in seen_ids:
            dispute("duplicate-id", dict(id=p["id"]))
            continue
        seen_ids[p["id"]] = 1
        status = eff[p["id"]]
        row = dict(message_id=p["id"], operation="post", ts=ts, sender=sender, audience=aud, thread=thread, kind=kind,
                   priority=prio, status=status, reference=ref, parent=None, body=p["body"], tag=p["tag"])
        if kind == "STATUS" and aud == "@ALL" and status in ("ACK", "DONE"):
            m = STUB.fullmatch(p["body"])
            if m:
                tgt = originals.get(ref if ref != "-" else m[3]) or originals.get(m[3])
                if tgt is None:
                    dispute("stub-target-missing", dict(id=p["id"], target=m[3]))
                    continue
                if core["addressed_receipt_sender"](sender, core["audience_names"](tgt["audience"])) is None:
                    dispute("stub-sender-not-recipient", dict(id=p["id"], target=tgt["message_id"]))
                    continue
                if thread != "-":
                    st["normalized:stub_thread_set_to_dash"] += 1
                row.update(thread="-", reference=tgt["message_id"], parent=tgt["message_id"], status=m[2], order=p["order"])
                st["stub_posts_as_receipts"] += 1
                posts_out.append(row)
                continue
            if thread == "-" and ref != "-":
                dispute("cf-shape-collision-hidden-by-core", dict(id=p["id"]))
                continue
            st["status_stub_shape_kept_as_original"] += 1
        row["order"] = p["order"]
        originals[p["id"]] = row
        posts_out.append(row)
        st["originals"] += 1
    # receipts from the in-place ledger and READ lines
    receipts, dedupe = [], set()

    def add_receipt(op, ref, by, tsraw, raw):
        tgt = originals.get(ref)
        if tgt is None:
            return dispute("receipt-target-missing", dict(op=op, ref=ref, by=by))
        try:
            sender = core["sender_value"](by)
        except Exception:
            return dispute("receipt-bad-sender", dict(op=op, ref=ref, by=by))
        if core["addressed_receipt_sender"](sender, core["audience_names"](tgt["audience"])) is None:
            return dispute("receipt-sender-not-recipient", dict(op=op, ref=ref, by=sender))
        if (op, ref, sender) in dedupe:
            st["receipt_duplicates_skipped"] += 1
            return
        dedupe.add((op, ref, sender))
        try:
            ts = parse_ts(tsraw)
        except Exception:
            ts = tgt["ts"]
            st["normalized:receipt_bad_ts_use_target_ts"] += 1
        eff_ts = max(ts, tgt["ts"])
        stamp = ts.isoformat(timespec="seconds")
        label = op.upper()
        mid = f"MSG-{stamp}-{sender}-" + hashlib.sha256(f"{op}|{ref}|{sender}|{stamp}".encode()).hexdigest()[:32]
        receipts.append(dict(message_id=mid, operation=op, ts=ts, eff=eff_ts, sender=sender, audience="@ALL", thread="-",
                             kind="STATUS", priority="normal", status=label, reference=ref, parent=ref,
                             body=f"{sender} {label} on {ref}", tag=None))
        st["receipts_" + op] += 1

    for e in P["ledger"]:
        if e["st"] in ("ACK", "DONE"):
            add_receipt(e["st"].lower(), e["ref"], e["by"], e["ts"], e["raw"])
        else:
            dispute("ledger-unknown-status", dict(ref=e["ref"], status=e["st"]))
    for r in P["reads"]:
        add_receipt("seen", r["ref"], r["by"], r["ts"], r["raw"])
    receipts.sort(key=lambda r: r["eff"])
    events, emitted, pending = [], set(), list(receipts)

    def flush(limit):
        nonlocal pending
        keep = []
        for r in pending:
            if (limit is None or r["eff"] < limit) and r["parent"] in emitted:
                events.append(r)
            else:
                keep.append(r)
        pending = keep

    for p in posts_out:
        flush(p["ts"])
        events.append(p)
        emitted.add(p["message_id"])
    flush(None)
    if pending:
        st["receipts_unplaced"] = len(pending)
    return events, disputes, st


def write_store(events, core, store_tmp):
    os.environ["BUS_DIR"] = str(store_tmp)
    n = 0
    abort = int(os.environ.get("CF_IMPORT_ABORT_AFTER", "0") or 0)
    with core["open_store"]() as db:
        db.execute("BEGIN IMMEDIATE")
        for e in events:
            db.execute("""INSERT INTO events (message_id, operation, timestamp, hour, sender, audience, thread, kind, priority,
                          status, reference, parent, body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (e["message_id"], e["operation"], e["ts"].isoformat(timespec="seconds"), core["utc_hour"](e["ts"]),
                        e["sender"], e["audience"], e["thread"], e["kind"], e["priority"], e["status"], e["reference"],
                        e["parent"], e["body"]))
            n += 1
            if abort and n >= abort:
                os._exit(137)  # test hook: simulate a kill mid-transaction
        db.execute("COMMIT")
        ic = db.execute("PRAGMA integrity_check").fetchone()[0]
        total = db.execute("SELECT count(*) FROM events").fetchone()[0]
    if ic != "ok" or total != len(events):
        sys.exit(f"post-import check failed: integrity={ic} rows={total} expected={len(events)}")
    return total


def seed_positions(P, events, core, store_dir, names, now):
    """Replace each legacy byte cursor by an inbox position: the last event visible to the recipient at or before it.
    Legacy rule: unread = blocks starting at or after the saved byte offset of the saved hour (or after the saved ID)."""
    posts = P["posts"]
    order_of = {p["id"]: p["order"] for p in posts}
    keyed = [(p["order"], (p["tag"], p["start"])) for p in posts if p["tag"]]
    seq_by_order = {}
    for i, e in enumerate(events, 1):
        if e.get("order") is not None:
            seq_by_order[e["order"]] = i
    floor = sorted({(now - timedelta(hours=1)).strftime("%Y-%m-%d-%H"), now.strftime("%Y-%m-%d-%H")})[0]

    def cut_for(last_order):
        if last_order is None:
            return 0
        done = [seq_by_order[o] for o in range(last_order + 1) if o in seq_by_order]
        return max(done) if done else 0

    os.environ["BUS_DIR"] = str(store_dir)
    import contextlib
    stats = collections.Counter()
    posdir = Path(store_dir) / ".positions"
    posdir.mkdir(mode=0o700, exist_ok=True)
    uri = (Path(store_dir) / "currierforge.sqlite3").resolve().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(core["INBOX_PAGE"], (0,)).fetchall()
        for name in names:
            vis = [r for r in rows if core["visible_audience"](r, name) is not None]
            cur = P["cursors"].get(name)
            if cur and len(cur) >= 3 and cur[2] in order_of:
                last = order_of[cur[2]]; stats["cursor_mapped_by_id"] += 1
            elif cur and len(cur) >= 2 and cur[1].isdigit():
                key = (cur[0], int(cur[1]))
                before = [o for o, k in keyed if k < key]
                last = before[-1] if before else None; stats["cursor_mapped_by_hour_offset"] += 1
            elif cur:
                last = None; stats["cursor_unparseable_start_of_history"] += 1
            else:
                before = [o for o, k in keyed if k[0] < floor]
                last = before[-1] if before else None; stats["no_cursor_recent_hours_window"] += 1
            cut = cut_for(last)
            earlier = [r for r in vis if r["sequence"] <= cut]
            if earlier:
                (posdir / pos_name(name)).write_text(core["encode_position"](name, earlier[-1]["message_id"]) + "\n")
                stats["positions_written"] += 1
            else:
                stats["positions_none_start_of_history"] += 1
    return stats


def private_dir(path):
    """H3: the sidecar dir must be a real directory, owned by us, with no group/other access."""
    priv = Path(path)
    priv.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(priv)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        sys.exit("private dir must be a real directory owned by this user with mode 700 (no group/other access)")
    return priv


def write_disputes(priv, disputes):
    dfd = os.open(priv, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        try:
            fd = os.open("disputes.jsonl", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         0o600, dir_fd=dfd)
        except OSError as e:
            sys.exit(f"refusing unsafe disputes file: {e.strerror}")
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            sys.exit("refusing unsafe disputes file: not a regular file owned by this user")
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        with os.fdopen(fd, "w", closefd=False) as f:
            for d in disputes:
                f.write(json.dumps(d, default=str) + "\n")
    finally:
        os.close(fd)


def pid_alive(pid):
    """Return None outside the Linux PID range, where liveness is unknown."""
    if not isinstance(pid, int) or not 0 < pid < (1 << 22):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cmd_import(a):
    core = load_core(a.source, a.source_sha256)
    store = Path(a.store)
    # Serialize imports on a persistent lock inode, including retries and cleanup.
    lfd = os.open(str(store) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("another import holds the store lock; retry later")
        if os.path.lexists(store):
            sys.exit("target store exists: refusing to overwrite")
        for old in glob.glob(glob.escape(str(store)) + ".partial-*"):
            suffix = old.rsplit(".partial-", 1)[1]
            if not re.fullmatch(r"[1-9][0-9]{0,6}", suffix) or pid_alive(int(suffix)) is not False:
                continue
            st = os.lstat(old)
            if stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid():
                shutil.rmtree(old)

        P = legacy_snapshot(a.legacy)
        priv = private_dir(a.private_dir)
        events, disputes, st = build(P, core)
        tmp = Path(str(store) + f".partial-{os.getpid()}")
        tmp.mkdir(mode=0o700)
        created = tmp.lstat()
        try:
            total = write_store(events, core, tmp)
            names = recipients_of(P["posts"], P["cursors"])
            pst = seed_positions(P, events, core, tmp, names, datetime.now().astimezone())
            wl = Path(a.legacy) / "wakes.log"
            if wl.is_file():
                shutil.copyfile(wl, tmp / "wakes.log")
            write_disputes(priv, disputes)
            digest = hashlib.sha256()
            for e in events:
                body_sha = hashlib.sha256(e["body"].encode()).hexdigest()
                digest.update(f"{e['message_id']}|{e['operation']}|{e['status']}|{body_sha}\n".encode())
            os.rename(tmp, store)
        except BaseException:
            current = tmp.lstat() if os.path.lexists(tmp) else None
            if current is not None and os.path.samestat(created, current):
                shutil.rmtree(tmp)
            raise
    finally:
        os.close(lfd)
    rep = dict(legacy_hour_files=P["hours"], queued_files=P["queued"], framed_messages=len(P["posts"]), read_lines=len(P["reads"]),
               ledger_lines=len(P["ledger"]), cursors=len(P["cursors"]), unparsed_lines=P["other"], events_imported=total,
               disputed=len(disputes), recipients=len(names), content_digest=digest.hexdigest(),
               stats={**st, **{"pos:" + k: v for k, v in pst.items()}})
    print(json.dumps(rep, indent=1, sort_keys=True))


def cmd_reconcile(a):
    core = load_core(a.source, a.source_sha256)
    wk = load_wake(a.wake_check)
    P = legacy_snapshot(a.legacy)
    store = Path(a.store).resolve()
    database = store / wk["STORE_NAME"]
    try:
        expected = wk["database_identity"](database)
        with wk["bound_store"](store, expected) as db:
            db.execute("SELECT sender, request_id, message_id FROM post_requests LIMIT 0")
            if [row[0] for row in db.execute("PRAGMA quick_check")] != ["ok"]:
                sys.exit("reconciliation target database failed its integrity check")
    except (OSError, sqlite3.Error, wk["CheckError"]) as error:
        sys.exit(f"invalid reconciliation target at {str(database)!r}: {error}")

    eff = effective_status(P["posts"], P["ledger"])
    imp = import_status(P["posts"], P["ledger"], core)
    names = recipients_of(P["posts"], P["cursors"])
    dis = {}
    dp = Path(a.private_dir) / "disputes.jsonl"
    if dp.is_file():
        for ln in dp.read_text().splitlines():
            d = json.loads(ln)
            if "id" in d:
                dis[d["id"]] = d["category"]
    before = {n: set() for n in names}
    for p in P["posts"]:
        h = p["hdr"]
        if eff[p["id"]] != "OPEN":
            continue
        to = [x.strip() for x in h.get("TO", "").split(",")]
        for n in names:
            if "@ALL" in to or n in to:
                before[n].add(p["id"])
    done_by = collections.defaultdict(set)
    for e in P["ledger"]:
        if e["st"] in ("DONE", "REJECTED"):
            done_by[e["ref"]].add(e["by"].strip())
    for p in P["posts"]:
        h = p["hdr"]
        mm = STUB.fullmatch(p["body"])
        if h.get("TYPE", "").strip() == "STATUS" and h.get("TO", "").strip() == "@ALL" and mm and mm[2] == "DONE":
            done_by[mm[3]].add(h.get("FROM", "").strip())
    audience_of = {p["id"]: [x.strip() for x in p["hdr"].get("TO", "").split(",")] for p in P["posts"]}
    exact = tot_before = tot_after = 0
    cats = collections.Counter()
    unexplained = 0
    for n in names:
        try:
            out = wk["read_once"](argparse.Namespace(
                store=store, to=wk["recipient_label"](n), source=a.source,
                source_sha256=a.source_sha256, position_file=None, recover_open=True, fetch=None,
            ))
        except Exception as e:
            sys.exit("recover-open failed for a recipient: " + str(e)[:200])
        # Recover-open emits the pinned core's raw frame stream. Only frame headers
        # identify records here. Counted body lines may contain complete other frames.
        recovered, recovery_reads = [], []
        if out != b"(no messages this hour)\n":
            other = parse_history_records(out, "recovered open-work output", None, 0,
                                          recovered, recovery_reads)
            if other or recovery_reads:
                sys.exit("invalid recovered open-work output outside a message frame")
        after = {post["id"] for post in recovered}
        tot_before += len(before[n]); tot_after += len(after)
        if before[n] == after:
            exact += 1
            continue
        for mid in before[n] - after:
            aud, dn = audience_of[mid], done_by.get(mid, set())
            if n in dn or ("@ALL" not in aud and set(aud) <= dn):
                c = "legacy_status_OPEN_but_DONE_by_receipt_or_pre_v8_stub"
            else:
                c = dis.get(mid)
            cats["missing_after:" + (c or "UNEXPLAINED")] += 1
            unexplained += c is None
        for mid in after - before[n]:
            if eff.get(mid) == "ACK" and imp.get(mid) == "OPEN":
                cats["extra_after:imported_ACK_keeps_open_like_core_ack"] += 1
            elif eff.get(mid) in ("DONE", "REJECTED") and imp.get(mid) == "OPEN":
                cats["extra_after:disputed_nonrecipient_done_not_applied"] += 1
            else:
                cats["extra_after:UNEXPLAINED"] += 1
                unexplained += 1
    try:
        if wk["database_identity"](database) != expected:
            sys.exit("reconciliation target database changed during the check")
    except (OSError, wk["CheckError"]) as error:
        sys.exit(f"invalid reconciliation target at {str(database)!r}: {error}")

    print(json.dumps(dict(recipients_checked=len(names), exact_matches=exact, open_assignments_before=tot_before,
                          open_assignments_after=tot_after, differing_recipients=len(names) - exact,
                          difference_categories=cats, unexplained_differences=unexplained), indent=1, sort_keys=True))
    return 0 if unexplained == 0 else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    root = Path(__file__).resolve().parents[2]
    for name in ("import", "reconcile"):
        s = sub.add_parser(name)
        s.add_argument("--legacy", required=True)
        s.add_argument("--store", required=True)
        s.add_argument("--private-dir", required=True)
        s.add_argument("--source", "--core", type=Path, default=root / "currierforge.py")
        s.add_argument("--source-sha256", default=CORE_SHA)
        s.add_argument("--wake-check", type=Path, default=root / "tools" / "wake" / "wake_check.py")
    a = ap.parse_args()
    os.umask(0o077)  # H6
    sys.exit(cmd_import(a) if a.cmd == "import" else cmd_reconcile(a))


if __name__ == "__main__":
    main()
