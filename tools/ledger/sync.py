"""Record source pushes and their CI results in the automated section of the shared ledger."""

import base64
import binascii
from collections import namedtuple
from datetime import datetime, timedelta
import hashlib
from http.client import HTTPException
import json
import os
import random
import re
import sys
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


REPOSITORY = "special-place-ai-heaven/currierforge"
WORKFLOWS = {
    ("CI", ".github/workflows/ci.yml"): "ci",
    ("Ledger push", ".github/workflows/ledger-push.yml"): "signal",
}
KINDS = ("signal", "event", "ci")
SAME_PUSH = timedelta(seconds=10)
LEDGER_BRANCH = "wiki-ledger"
LEDGER_PATH = "docs/wiki/Ledger.md"
SKIPPED_ACTORS = {"github-actions[bot]", "dependabot[bot]"}
ATTEMPTS = 8
READ_TRIES = 3
MAX_ROWS = 200
EVENT_PAGES = 3
MAX_RESPONSE = 16_777_216

START = b"<!-- ledger-sync:start -->"
END = b"<!-- ledger-sync:end -->"
MARKER_NAME = b"ledger-sync:"
SITE = f"https://github.com/{REPOSITORY}"
API = f"https://api.github.com/repos/{REPOSITORY}"
CONTENTS = f"{API}/contents/{LEDGER_PATH}"
HEADER = (
    "",
    "_Written by `tools/ledger/sync.py`. Do not edit between the markers."
    " These rows repeat what GitHub reported and verify no milestone._",
    "",
    "| Push observed (UTC) | Branch or tag | Commit | CI result |",
    "| --- | --- | --- | --- |",
)

PHASES = {"requested": "pending (queued)", "in_progress": "pending (running)"}
CONCLUSIONS = {
    "success": "success", "cancelled": "cancelled", "failure": "failure",
    "timed_out": "failure (timed_out)", "startup_failure": "failure (startup_failure)",
    "action_required": "failure (action_required)",
    "neutral": "neutral", "skipped": "skipped", "stale": "stale",
}
RESULT_PHASE = {"pending (queued)": 0, "pending (running)": 1, **dict.fromkeys(CONCLUSIONS.values(), 2)}
SHA = re.compile(r"[0-9a-f]{40}")
TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
NUMBER = r"([1-9][0-9]*)"
SOURCE_CELLS = re.compile(r"\| <code>([^<>|]+)</code> \| \[`([0-9a-f]{40})`\]")
SIGNAL_CELL = re.compile(rf"({TIME.pattern}) \[signal\]\(\S+/runs/{NUMBER}\)")
EVENT_CELL = re.compile(rf"({TIME.pattern}) push {NUMBER}(?![0-9])")
CI_CELL = re.compile(rf"\[([a-z_ ()]+)\]\(\S+/runs/{NUMBER}/attempts/{NUMBER}\)"
                     rf" ({TIME.pattern}), created ({TIME.pattern}) \|")
DIGEST = re.compile(rb"<!-- ledger-digest sha256:([0-9a-f]{64}) -->\r?\n\Z")

Fact = namedtuple("Fact", "kind number created branch sha ci", defaults=(None,))
Result = namedtuple("Result", "attempt updated text")


class LedgerError(ValueError):
    """A refusal that is safe to print. It never contains event or ledger text."""


def _at(value, *keys):
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _require(valid, message):
    if not valid:
        raise LedgerError(message)


def _valid_time(value):
    if type(value) is not str or TIME.fullmatch(value) is None:
        return False
    try:
        _time(value)
    except ValueError:
        return False
    return True


def _time(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")


def _positive(value):
    return type(value) is int and value > 0


def _source(branch, sha, created):
    """Check the fields that identify one push."""
    _require(type(branch) is str and 0 < len(branch) <= 255
             and not any(char.isspace() or not char.isprintable() for char in branch),
             "the event has an invalid branch name")
    _require(type(sha) is str and SHA.fullmatch(sha) and sha.strip("0"), "the event has an invalid commit SHA")
    _require(_valid_time(created), "the event has an invalid time")
    return created, branch, sha


def parse(event):
    """Return the fact in a relevant workflow_run event, or None for any other event."""
    run = _at(event, "workflow_run")
    action = _at(event, "action")
    name, path = _at(run, "name"), _at(run, "path")
    kind = WORKFLOWS.get((name, path)) if type(name) is type(path) is str else None
    if (kind is None or _at(event, "repository", "full_name") != REPOSITORY
            or _at(run, "head_repository", "full_name") != REPOSITORY
            or _at(run, "event") != "push" or _at(run, "head_branch") == LEDGER_BRANCH
            or action not in ("requested", "in_progress", "completed")):
        return None
    actor = _at(run, "actor", "login")
    _require(type(actor) is str and actor, "the event has no actor")
    if actor in SKIPPED_ACTORS:
        return None
    run_id = _at(run, "id")
    _require(_positive(run_id), "the event has an invalid run ID")
    source = _source(_at(run, "head_branch"), _at(run, "head_sha"), _at(run, "created_at"))
    if kind == "signal":
        return Fact(kind, run_id, *source)
    attempt, updated = _at(run, "run_attempt"), _at(run, "updated_at")
    _require(_positive(attempt), "the event has an invalid attempt")
    _require(_valid_time(updated), "the event has an invalid time")
    text = PHASES.get(action)
    if text is None:
        conclusion = _at(run, "conclusion")
        text = CONCLUSIONS.get(conclusion) if type(conclusion) is str else None
        _require(text, "the event has an unknown conclusion")
    return Fact(kind, run_id, *source, Result(attempt, updated, text))


def _catch_up(event, client):
    """Return the one repository push event that a manual run on main asked for."""
    if (_at(event, "repository", "full_name") != REPOSITORY or _at(event, "ref") != "refs/heads/main"
            or _at(event, "inputs") is None):
        return None
    push_id = _at(event, "inputs", "push_id")
    _require(type(push_id) is str and re.fullmatch(r"[1-9][0-9]{0,18}", push_id),
             "push_id must be a positive whole number")
    found = [item for item in client.events() if _at(item, "type") == "PushEvent"
             and _positive(_at(item, "payload", "push_id")) and _at(item, "payload", "push_id") == int(push_id)]
    _require(len(found) == 1, "GitHub does not list exactly one push with this push_id")
    push = found[0]
    ref, actor = _at(push, "payload", "ref"), _at(push, "actor", "login")
    match = re.fullmatch(r"refs/(?:heads|tags)/(.+)", ref) if type(ref) is str else None
    _require(_at(push, "repo", "name") == REPOSITORY and match, "the push is not to a branch or tag of this repository")
    _require(type(actor) is str and actor and actor not in SKIPPED_ACTORS and match[1] != LEDGER_BRANCH,
             "this push is outside the ledger's scope")
    return Fact("event", int(push_id), *_source(match[1], _at(push, "payload", "head"), _at(push, "created_at")))


def _supersedes(new, known):
    """Order by attempt, then phase. The time only decides between two different results."""
    state, known_state = ((item.attempt, RESULT_PHASE[item.text]) for item in (new, known))
    if state != known_state or new.text == known.text:
        return state > known_state
    return (new.updated, new.text) > (known.updated, known.text)


def _rows(facts):
    """Group all observations into one row per push. The result does not depend on arrival order."""
    rows = []
    for fact in sorted(facts.values(), key=lambda item: (item.created, KINDS.index(item.kind), item.number)):
        for row in rows:
            first = next(iter(row.values()))
            if (fact.kind not in row and (fact.branch, fact.sha) == (first.branch, first.sha)
                    and _time(fact.created) - _time(first.created) <= SAME_PUSH):
                row[fact.kind] = fact
                break
        else:
            rows.append({fact.kind: fact})
    return rows[-MAX_ROWS:][::-1]


def _render_row(row):
    first = next(iter(row.values()))
    branch = re.sub(r"[^A-Za-z0-9._/-]", lambda match: f"&#{ord(match[0])};", first.branch)
    seen = []
    if "signal" in row:
        seen.append(f"{row['signal'].created} [signal]({SITE}/actions/runs/{row['signal'].number})")
    if "event" in row:
        seen.append(f"{row['event'].created} push {row['event'].number}")
    result = "no CI observed"
    if "ci" in row:
        run = row["ci"]
        result = (f"[{run.ci.text}]({SITE}/actions/runs/{run.number}/attempts/{run.ci.attempt})"
                  f" {run.ci.updated}, created {run.created}")
    return (f"| {'<br>'.join(seen) or 'not observed'} | <code>{branch}</code> |"
            f" [`{first.sha}`]({SITE}/commit/{first.sha}) | {result} |")


def _render(facts, newline):
    lines = (*HEADER, *(_render_row(row) for row in _rows(facts)), "")
    body = "".join(line + newline for line in lines).encode("ascii")
    digest = hashlib.sha256(body).hexdigest()
    return body + f"<!-- ledger-digest sha256:{digest} -->{newline}".encode("ascii")


def _parse_row(line):
    source = SOURCE_CELLS.search(line)
    _require(source, "the automated section has a row that this tool did not write")
    branch = re.sub(r"&#([0-9]{1,6});", lambda code: chr(int(code[1])), source[1])
    facts = [Fact(kind, int(cell[2]), cell[1], branch, source[2])
             for kind, pattern in (("signal", SIGNAL_CELL), ("event", EVENT_CELL))
             if (cell := pattern.search(line))]
    cell = CI_CELL.search(line)
    if cell:
        _require(cell[1] in RESULT_PHASE, "the automated section has an unknown CI result")
        facts.append(Fact("ci", int(cell[2]), cell[5], branch, source[2], Result(int(cell[3]), cell[4], cell[1])))
    _require(facts and all(_valid_time(fact.created) for fact in facts),
             "the automated section has a row that this tool did not write")
    return facts


def _section(ledger):
    """Return the section's bounds and newline. Refuse any ambiguous marker."""
    _require(ledger.count(START) == ledger.count(END) == 1 and ledger.count(MARKER_NAME) == 2,
             "the ledger needs each ledger-sync marker exactly once")
    start, end = ledger.index(START), ledger.index(END)
    _require(start < end, "the ledger-sync markers are in the wrong order")
    body = start + len(START)
    newline = next((item for item in (b"\r\n", b"\n") if ledger.startswith(item, body)), None)
    after = ledger[end + len(END):]
    _require(newline and (start == 0 or ledger[start - 1:start] == b"\n") and ledger[end - 1:end] == b"\n"
             and (not after or after.startswith((b"\n", b"\r\n"))),
             "each ledger-sync marker needs its own line")
    return body + len(newline), end, newline.decode("ascii")


def _read_facts(section, newline):
    """Check the digest first, then read every row back."""
    if not section:
        return {}
    digest = DIGEST.search(section)
    _require(digest and hashlib.sha256(section[:digest.start()]).hexdigest().encode("ascii") == digest[1],
             "the automated section was edited or its digest is missing")
    try:
        lines = section[:digest.start()].decode("ascii").split(newline)
    except UnicodeDecodeError:
        raise LedgerError("the automated section has text that this tool did not write") from None
    facts = {}
    for line in lines[len(HEADER):-2]:
        for fact in _parse_row(line):
            _require((fact.kind, fact.number) not in facts, "the automated section repeats an observation")
            facts[fact.kind, fact.number] = fact
    _require(_render(facts, newline) == section,
             "the automated section has text that this tool did not write")
    return facts


def update(ledger, fact):
    """Merge one fact and keep every byte outside the markers."""
    start, end, newline = _section(ledger)
    facts = _read_facts(ledger[start:end], newline)
    key = fact.kind, fact.number
    known = facts.get(key)
    if known is not None:
        _require(known[:5] == fact[:5], "a recorded run or push has a different branch, commit or creation time")
        if fact.ci is None or not _supersedes(fact.ci, known.ci):
            return ledger
    return ledger[:start] + _render({**facts, key: fact}, newline) + ledger[end:]


def sync(event, client):
    """Record one event. Recompute from a fresh read after each conflicting write."""
    fact = parse(event) if _at(event, "workflow_run") is not None else _catch_up(event, client)
    if fact is None:
        return "ignored"
    for attempt in range(ATTEMPTS):
        if attempt:
            _pause(attempt)
        ledger, revision = client.read()
        changed = update(ledger, fact)
        if changed == ledger:
            return "unchanged"
        if client.write(changed, revision):
            return "updated"
    raise LedgerError("the ledger could not be saved after several attempts")


def _pause(attempt):
    time.sleep(min(2 ** (attempt - 1), 15) * random.uniform(0.5, 1))


class _NoRedirect(HTTPRedirectHandler):
    """Never forward the token to another address."""

    def redirect_request(self, *_):
        return None


class Client:
    """Read push events, and read and replace one file on the ledger branch, through the GitHub API."""

    def __init__(self, token):
        self._token = token
        self._opener = build_opener(_NoRedirect)

    def _request(self, method, url, body=None):
        """Return the status and parsed body. Status 0 means that no usable response arrived."""
        request = Request(url, method=method, data=None if body is None else json.dumps(body).encode("ascii"))
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("Authorization", f"Bearer {self._token}")
        request.add_header("Content-Type", "application/json")
        request.add_header("User-Agent", "ledger-sync")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        try:
            with self._opener.open(request, timeout=20) as response:
                raw = response.read(MAX_RESPONSE + 1)
                status = response.status
        except HTTPError as error:
            error.close()
            return error.code, None
        except (OSError, HTTPException):
            return 0, None
        _require(len(raw) <= MAX_RESPONSE, "GitHub returned an oversized response")
        try:
            return status, json.loads(raw)
        except ValueError:
            return 0, None

    def _get(self, url):
        for attempt in range(READ_TRIES):
            if attempt:
                _pause(attempt)
            status, found = self._request("GET", url)
            if status and status != 429 and status < 500:
                break
        _require(status == 200, f"reading from GitHub failed with status {status}")
        return found

    def events(self):
        """Return the recent repository events that GitHub still lists, each once."""
        found = {}
        for page in range(1, EVENT_PAGES + 1):
            items = self._get(f"{API}/events?per_page=100&page={page}")
            _require(type(items) is list and all(type(_at(item, "id")) is str for item in items),
                     "GitHub returned an unreadable event list")
            if not items:
                break
            for item in items:
                _require(found.setdefault(item["id"], item) == item, "GitHub returned two versions of one event")
        return list(found.values())

    def read(self):
        found = self._get(f"{CONTENTS}?ref={LEDGER_BRANCH}")
        _require(_at(found, "type") == "file" and _at(found, "path") == LEDGER_PATH
                 and _at(found, "encoding") == "base64" and type(_at(found, "content")) is str,
                 "GitHub did not return the ledger file")
        try:
            ledger = base64.b64decode(found["content"])
        except (binascii.Error, ValueError):
            raise LedgerError("GitHub returned an unreadable ledger file") from None
        blob = hashlib.sha1(b"blob %d\0" % len(ledger) + ledger, usedforsecurity=False).hexdigest()
        _require(found.get("sha") == blob, "the ledger content does not match its revision")
        return ledger, blob

    def write(self, ledger, revision):
        """Return False when the caller must read again, including after a lost response."""
        status, _ = self._request("PUT", CONTENTS, {
            "message": "Update automated CI activity [skip ci]",
            "content": base64.b64encode(ledger).decode("ascii"),
            "sha": revision,
            "branch": LEDGER_BRANCH,
        })
        if status in (0, 409, 429) or status >= 500:
            return False
        _require(status == 200, f"writing the ledger failed with status {status}")
        return True


def main():
    try:
        token = os.environ.get("LEDGER_TOKEN")
        _require(token, "LEDGER_TOKEN is not set")
        _require(os.environ.get("GITHUB_EVENT_NAME") in ("workflow_run", "workflow_dispatch")
                 and os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
                 and os.environ.get("GITHUB_REF") == "refs/heads/main",
                 "this runs only for its two triggers on main in the upstream repository")
        try:
            with open(os.environ.get("GITHUB_EVENT_PATH", ""), encoding="utf-8") as stream:
                event = json.load(stream)
        except (OSError, ValueError):
            raise LedgerError("the event file could not be read") from None
        print(f"ledger: {sync(event, Client(token))}")
    except LedgerError as error:
        print(f"::error title=Ledger sync::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
