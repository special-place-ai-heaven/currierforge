#!/usr/bin/env python3
"""cf_import_debian.py - import a legacy Bash bus (bus.sh) history into a CurrierForge v3 store, then reconcile.

  import    --legacy DIR --store DIR --private-dir DIR [--source FILE] [--source-sha256 HEX]
  reconcile --legacy DIR --store DIR --private-dir DIR [--source FILE] [--source-sha256 HEX] [--wake-check FILE]

The legacy directory is only read. The store is built in a unique sibling directory and renamed into
place after integrity and count checks pass. An import cleans up only its own unpublished stage.
Reconcile the offline store before ordinary reads advance the initial inbox positions.
Output is aggregate counts only; disputed rows go to PRIVATE_DIR/disputes.jsonl (mode 600).
"""
import argparse, collections, fcntl, hashlib, json, os, re, shutil, sqlite3, stat, sys, tempfile, time
from datetime import datetime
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
REQUIRED_HEADERS = {"FROM", "TO", "TYPE"}
START_OF_HISTORY = "start-of-history"  # Adapter-only position, never passed to the core.
PROVENANCE = ".import-provenance.json"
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


def parse_history_file(root, path, tag, base_offset, posts, reads, frame_ends, boundaries=None):
    location = path.relative_to(root).as_posix()
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            sys.exit(f"legacy history must be a regular file at {location!r}")
        raw = path.read_bytes()
    except OSError as error:
        sys.exit(f"cannot read legacy history at {location!r}: {error.strerror}")

    return len(raw), parse_history_records(raw, location, tag, base_offset, posts, reads,
                                           frame_ends, boundaries)


def add_header(hdr, line):
    if ":" not in line:
        if line.strip():
            raise ValueError("invalid legacy header line")
        return
    key, value = line.split(":", 1)
    if key.strip().upper() == "BODY-LINES":
        if "BODY-LINES" in hdr:
            raise ValueError("duplicate BODY-LINES")
        if key != "BODY-LINES" or not value.startswith(" ") or not BODY_COUNT.fullmatch(value[1:]):
            raise ValueError("invalid BODY-LINES")
        hdr[key] = int(value[1:])
    else:
        hdr[key] = value.removeprefix(" ").rstrip()


def has_embedded_header(body):
    """Detect any complete header in an uncounted body using the top-level grammar."""
    hdr = None
    # Scan backward from each header delimiter so adjacent quotes cannot share fields.
    for line in reversed(body):
        line = line.removesuffix("\r")
        if line == "---":
            hdr = {}
        elif hdr is not None:
            # A writer can append the next marker to a final torn physical line.
            _, marker, mid = line.rpartition("### ")
            if marker and ID_SHAPE.fullmatch(mid) and REQUIRED_HEADERS <= hdr.keys():
                return True
            if line.startswith("### MSG-"):
                hdr = None
            else:
                try:
                    add_header(hdr, line)
                except ValueError:
                    hdr = None
    return False


def parse_history_records(raw, location, tag, base_offset, posts, reads, frame_ends=None, boundaries=None):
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
                if count is None and has_embedded_header(body):
                    sys.exit(f"ambiguous uncounted legacy body at {frame_location!r}")
                posts.append(dict(id=mid, hdr=hdr, body="\n".join(body), tag=tag,
                                  src="hour" if tag else "queue", start=frame_offset,
                                  order=len(posts)))
                if frame_ends is not None:
                    frame_ends.append(offset)
                state = None
            elif count is not None:
                sys.exit(f"expected frame delimiter after BODY-LINES at {where!r}")
            else:
                body.append(ln if crlf else decoded)
        elif ln.startswith("### MSG-"):
            if state == "header":
                sys.exit(f"unfinished legacy header at {frame_location!r} before {where!r}")
            mid, hdr, body, state = ln[4:], {}, [], "header"
            frame_location, frame_offset = where, start
        elif state == "header":
            if ln == "---":
                if not REQUIRED_HEADERS <= hdr.keys():
                    sys.exit(f"incomplete legacy header at {frame_location!r}")
                count = hdr.pop("BODY-LINES", None)
                crlf = decoded.endswith("\r")
                remaining, state = count or 0, "body"
            else:
                try:
                    add_header(hdr, ln)
                except ValueError as error:
                    sys.exit(f"{error} at {where!r}")
        elif ln == "===":
            sys.exit(f"unmatched legacy frame delimiter at {where!r}")
        elif ln.strip():
            match = READ.fullmatch(ln)
            if match:
                reads.append(dict(ref=match[1], by=match[2].strip(), ts=match[3], raw=ln))
            else:
                other += 1
        if boundaries is not None and state is None:
            boundaries.add(offset)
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

    posts, reads, frame_ends, other = [], [], [], 0
    boundaries = {tag: {0} for tag in hours}
    for tag, paths in sorted(hours.items()):
        offset = 0
        for path in paths:
            size, unparsed = parse_history_file(legacy, path, tag, offset, posts, reads,
                                                frame_ends, boundaries[tag])
            offset += size
            other += unparsed
    for path in queued:
        _, unparsed = parse_history_file(legacy, path, None, 0, posts, reads, frame_ends)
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
    parsed = dict(posts=posts, reads=reads, ledger=ledger, cursors=cursors, other=other,
                  hours=len(hours), queued=len(queued))
    # Keep positioning metadata outside the source digest so v6 provenance still matches.
    return parsed, (boundaries, frame_ends)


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
        out[p["order"]] = st
    return out


def imported_status(header, audience, ledger, core):
    """Apply the legacy ledger to the selected frame using its validated audience."""
    closed = None
    has_close = has_ack = False
    for entry in ledger:
        if entry["st"] == "ACK":
            has_ack = True
        elif entry["st"] in ("DONE", "REJECTED"):
            has_close = True
            if core["addressed_receipt_sender"](entry["by"], audience) is not None:
                closed = entry["st"]
    if closed is not None:
        return closed
    if header in ("DONE", "REJECTED") and has_close:
        return "OPEN"  # Rewritten in place only by a non-recipient.
    if header == "ACK" and (has_ack or has_close):
        return "OPEN"  # An in-place ACK does not close work in the core.
    return header


def build(P, core):
    """Return events in insertion order, disputes, omitted originals and stats."""
    st = collections.Counter()
    disputes = []
    ledger_by_id = collections.defaultdict(list)
    for entry in P["ledger"]:
        ledger_by_id[entry["ref"]].append(entry)
    originals, posts_out, seen_ids, omitted = {}, [], set(), {}
    sender_value, audience_value, header_value = core["sender_value"], core["audience_value"], core["header_value"]

    def dispute(cat, raw):
        st["disputed:" + cat] += 1
        disputes.append(dict(category=cat, **raw))

    def omit(post, category, detail):
        omitted[post["id"]] = category
        dispute(category, dict(id=post["id"][:200], **detail))

    for p in P["posts"]:
        h = p["hdr"]
        mm = ID_SHAPE.fullmatch(p["id"])
        frm = h.get("FROM", "").strip()
        if not mm or mm[1] not in (frm, frm.replace(" ", "-")):
            omit(p, "bad-id-shape-or-sender", dict(reason="ID does not match legacy shape or FROM"))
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
            omit(p, "bad-header-or-id", dict(reason=str(e)))
            continue
        if p["id"] in seen_ids:
            dispute("duplicate-id", dict(id=p["id"]))
            continue
        status = imported_status(h.get("STATUS", "OPEN").strip(), core["audience_names"](aud),
                                 ledger_by_id.get(p["id"], ()), core)
        row = dict(message_id=p["id"], operation="post", ts=ts, sender=sender, audience=aud, thread=thread, kind=kind,
                   priority=prio, status=status, reference=ref, parent=None, body=p["body"], tag=p["tag"])
        stub_status = kind == "STATUS" and aud == "@ALL" and status in ("ACK", "DONE")
        if stub_status:
            m = STUB.fullmatch(p["body"])
            if m:
                tgt = originals.get(ref if ref != "-" else m[3]) or originals.get(m[3])
                if tgt is None:
                    omit(p, "stub-target-missing", dict(target=m[3]))
                    continue
                if core["addressed_receipt_sender"](sender, core["audience_names"](tgt["audience"])) is None:
                    omit(p, "stub-sender-not-recipient", dict(target=tgt["message_id"]))
                    continue
                if thread != "-":
                    st["normalized:stub_thread_set_to_dash"] += 1
                row.update(thread="-", reference=tgt["message_id"], parent=tgt["message_id"], status=m[2], order=p["order"])
                st["stub_posts_as_receipts"] += 1
                seen_ids.add(p["id"])
                posts_out.append(row)
                continue
        if ref != "-" and core["is_manual_receipt"](kind, thread, aud, status):
            omit(p, "cf-shape-collision-hidden-by-core", {})
            continue
        if stub_status:
            st["status_stub_shape_kept_as_original"] += 1
        row["order"] = p["order"]
        seen_ids.add(p["id"])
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
    return events, disputes, {mid: reason for mid, reason in omitted.items() if mid not in seen_ids}, st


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


def initial_positions(P, history_bounds, events, core, names, db):
    """Map unique IDs by identity and require a physical cutoff for repeated IDs."""
    stats = collections.Counter()
    tokens = {}
    boundaries, frame_ends = history_bounds
    keyed = [(p["order"], (p["tag"], p["start"])) for p in P["posts"] if p["tag"]]
    saved_ids = {cur[2] for cur in P["cursors"].values() if len(cur) >= 3}
    occurrences = collections.defaultdict(list)
    for post in P["posts"]:
        if post["id"] in saved_ids:
            occurrences[post["id"]].append(post)
    accepted = {e["message_id"]: e["order"] for e in events if "order" in e}
    sequences = {e["message_id"]: i for i, e in enumerate(events, 1)}
    rows = db.execute(core["INBOX_PAGE"], (0,)).fetchall() if P["cursors"] else ()
    for name in names:
        cur = P["cursors"].get(name)
        if cur is None:
            stats["no_cursor_recent_hours_window"] += 1
            continue
        mid = cur[2] if len(cur) >= 3 else None
        copies = occurrences.get(mid, ())
        key = None
        if (len(cur) >= 2 and HOUR_FILE.fullmatch(f"BUS-{cur[0]}.md")
                and re.fullmatch(r"[0-9]{1,20}", cur[1])):
            key = (cur[0], int(cur[1]))
        if len(copies) > 1:
            # At a known hour's zero offset or a matching frame boundary, strict
            # comparison with frame starts selects only completed earlier frames.
            if key is None or not (
                key[1] == 0 and key[0] in boundaries
                or any(p["tag"] == key[0] and key[1] in (p["start"], frame_ends[p["order"]])
                       for p in copies)
            ):
                sys.exit(f"ambiguous repeated legacy cursor ID for {name!r}; "
                         "expected hour start or a matching frame boundary")
        if len(copies) <= 1 and mid in accepted:
            last = accepted[mid]
            stats["cursor_mapped_by_id"] += 1
        elif key is not None and key[1] in boundaries.get(key[0], ()):
            last = max((order for order, start in keyed if start < key), default=-1)
            stats["cursor_mapped_by_hour_offset"] += 1
        else:
            last = -1
            if key is None:
                stats["cursor_unparseable_start_of_history"] += 1
            else:
                stats["cursor_invalid_offset_start_of_history"] += 1
        cut = max((sequences[mid] for mid, order in accepted.items() if order <= last), default=0)
        earlier = next((r for r in reversed(rows) if sequences.get(r["message_id"], len(events) + 1) <= cut
                        and core["visible_audience"](r, name) is not None), None)
        token = core["encode_position"](name, earlier["message_id"]) if earlier else START_OF_HISTORY
        tokens[pos_name(name)] = (token + "\n").encode("ascii")
        stats["positions_written"] += 1
        if earlier is None:
            stats["positions_explicit_start_of_history"] += 1
    return tokens, stats


def seed_positions(P, history_bounds, events, core, store_dir, names):
    import contextlib
    posdir = Path(store_dir) / ".positions"
    posdir.mkdir(mode=0o700, exist_ok=True)
    uri = (Path(store_dir) / "currierforge.sqlite3").resolve().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        tokens, stats = initial_positions(P, history_bounds, events, core, names, db)
    for name, payload in tokens.items():
        (posdir / name).write_bytes(payload)
    return stats


def private_dir(path):
    """H3: the sidecar dir must be a real directory, owned by us, with no group/other access."""
    priv = Path(path)
    priv.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(priv)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        sys.exit("private dir must be a real directory owned by this user with mode 700 (no group/other access)")
    return priv


def disputes_bytes(disputes):
    return "".join(json.dumps(d, default=str) + "\n" for d in disputes).encode("ascii")


def write_disputes(priv, report):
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
        with os.fdopen(fd, "wb", closefd=False) as f:
            f.write(report)
    finally:
        os.close(fd)


def file_digest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError("expected a regular file")
        return hashlib.file_digest(f, "sha256").hexdigest()


def initial_position_mismatches(store, expected):
    """Only import-time positions can be reconciled, without writing any position file."""
    directory = store / ".positions"
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return max(1, len(expected))
        actual = {p.name: p for p in directory.iterdir() if p.suffix == ".pos"}
    except FileNotFoundError:
        return len(expected)
    except OSError:
        return max(1, len(expected))
    count = len(expected.keys() ^ actual.keys())
    for name in expected.keys() & actual.keys():
        try:
            count += file_digest(actual[name]) != hashlib.sha256(expected[name]).hexdigest()
        except OSError:
            count += 1
    return count


def import_provenance(P, database, report):
    """Bind the reconciliation inputs to this offline import without exposing their contents."""
    source = json.dumps(P, sort_keys=True, separators=(",", ":")).encode("ascii")
    return json.dumps(dict(version=1, legacy=hashlib.sha256(source).hexdigest(),
                           database=file_digest(database), disputes=hashlib.sha256(report).hexdigest()),
                      sort_keys=True).encode("ascii") + b"\n"


def matches_import(P, database, private, report):
    try:
        expected = import_provenance(P, database, report)
        return (file_digest(database.parent / PROVENANCE) == hashlib.sha256(expected).hexdigest()
                and file_digest(private / "disputes.jsonl") == hashlib.sha256(report).hexdigest())
    except OSError:
        return False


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
        P, history_bounds = legacy_snapshot(a.legacy)
        priv = private_dir(a.private_dir)
        events, disputes, _, st = build(P, core)
        tmp = Path(tempfile.mkdtemp(prefix=store.name + ".partial-", dir=store.parent))
        created = tmp.lstat()
        try:
            total = write_store(events, core, tmp)
            names = recipients_of(P["posts"], P["cursors"])
            pst = seed_positions(P, history_bounds, events, core, tmp, names)
            wl = Path(a.legacy) / "wakes.log"
            if wl.is_file():
                shutil.copyfile(wl, tmp / "wakes.log")
            report = disputes_bytes(disputes)
            (tmp / PROVENANCE).write_bytes(import_provenance(P, tmp / "currierforge.sqlite3", report))
            write_disputes(priv, report)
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
    P, history_bounds = legacy_snapshot(a.legacy)
    events, disputes, omitted, _ = build(P, core)
    source_names = recipients_of(P["posts"], P["cursors"])
    originals = {event["message_id"]: event for event in events
                 if event["operation"] == "post" and event["parent"] is None}
    store = Path(a.store).resolve()
    database = store / wk["STORE_NAME"]
    try:
        expected = wk["database_identity"](database)
        with wk["bound_store"](store, expected) as db:
            db.execute("SELECT sender, request_id, message_id FROM post_requests LIMIT 0")
            if [row[0] for row in db.execute("PRAGMA quick_check")] != ["ok"]:
                sys.exit("reconciliation target database failed its integrity check")
            linked = matches_import(P, database, Path(a.private_dir), disputes_bytes(disputes))
            stored = {row["message_id"]: (row["status"], row["audience"]) for row in db.execute(
                "SELECT message_id, status, audience FROM events WHERE operation = 'post' AND parent IS NULL"
            )}
            retained_mismatches = sum(stored.get(mid) != (event["status"], event["audience"])
                                      for mid, event in originals.items())
            positions, position_stats = initial_positions(P, history_bounds, events, core, source_names, db)
    except (OSError, sqlite3.Error, wk["CheckError"]) as error:
        sys.exit(f"invalid reconciliation target at {str(database)!r}: {error}")

    # Compare against the retained source frame's own header and the legacy ledger rules.
    # Keep omitted IDs on the legacy side so their absence still needs an explanation.
    before_posts = [post for post in P["posts"] if post["id"] not in originals
                    or post["order"] == originals[post["id"]]["order"]]
    eff = effective_status(before_posts, P["ledger"])
    names, rejected_labels = [], 0
    for name in source_names:
        try:
            names.append(wk["recipient_label"](name))
        except argparse.ArgumentTypeError:
            rejected_labels += 1
    before = {n: set() for n in names}
    for p in before_posts:
        h = p["hdr"]
        if eff[p["order"]] != "OPEN":
            continue
        to = [x.strip() for x in h.get("TO", "").split(",")]
        for n in names:
            if "@ALL" in to or n in to:
                before[n].add(p["id"])
    done_by = collections.defaultdict(set)
    for event in events:
        if event["parent"] and event["status"] in ("DONE", "REJECTED"):
            done_by[event["parent"]].add(event["sender"])
    exact = tot_before = tot_after = 0
    cats = collections.Counter()
    unexplained = 0
    for n in names:
        try:
            out = wk["read_once"](argparse.Namespace(
                store=store, to=n, source=a.source,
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
            c = omitted.get(mid) if linked else None
            if linked and mid in originals:
                aud = core["audience_names"](originals[mid]["audience"])
                dn = done_by[mid]
                if n in dn or ("@ALL" not in aud and aud <= dn):
                    c = "legacy_status_OPEN_but_DONE_by_receipt_or_pre_v8_stub"
            cats["missing_after:" + (c or "UNEXPLAINED")] += 1
            unexplained += c is None
        for mid in after - before[n]:
            reopened = linked and mid in originals and originals[mid]["status"] == "OPEN"
            legacy_status = eff[originals[mid]["order"]] if reopened else None
            if legacy_status == "ACK":
                cats["extra_after:imported_ACK_keeps_open_like_core_ack"] += 1
            elif legacy_status in ("DONE", "REJECTED"):
                cats["extra_after:disputed_nonrecipient_done_not_applied"] += 1
            else:
                cats["extra_after:UNEXPLAINED"] += 1
                unexplained += 1
    try:
        if wk["database_identity"](database) != expected:
            sys.exit("reconciliation target database changed during the check")
    except (OSError, wk["CheckError"]) as error:
        sys.exit(f"invalid reconciliation target at {str(database)!r}: {error}")

    position_mismatches = initial_position_mismatches(store, positions)
    invalid_offsets = (position_stats["cursor_invalid_offset_start_of_history"]
                       + position_stats["cursor_unparseable_start_of_history"])
    print(json.dumps(dict(recipients_checked=len(names), exact_matches=exact, open_assignments_before=tot_before,
                          open_assignments_after=tot_after, differing_recipients=len(names) - exact,
                          rejected_recipient_labels=rejected_labels, provenance_matches=linked,
                          retained_state_mismatches=retained_mismatches,
                          initial_position_mismatches=position_mismatches,
                          invalid_legacy_cursor_offsets=invalid_offsets,
                          difference_categories=cats, unexplained_differences=unexplained), indent=1, sort_keys=True))
    return 0 if linked and unexplained == 0 and retained_mismatches == 0 and position_mismatches == 0 else 1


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
