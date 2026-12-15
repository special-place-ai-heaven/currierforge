"""Record CI facts for source pushes in the automated section of the shared ledger."""

import base64
import binascii
from collections import namedtuple
from datetime import datetime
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
WORKFLOW = ("CI", ".github/workflows/ci.yml")
LEDGER_BRANCH = "wiki-ledger"
LEDGER_PATH = "docs/wiki/Ledger.md"
SKIPPED_ACTORS = {"github-actions[bot]", "dependabot[bot]"}
ATTEMPTS = 8
READ_TRIES = 3
MAX_ROWS = 200
MAX_RESPONSE = 4_194_304

START = b"<!-- ledger-sync:start -->"
END = b"<!-- ledger-sync:end -->"
MARKER_NAME = b"ledger-sync:"
SITE = f"https://github.com/{REPOSITORY}"
CONTENTS = f"https://api.github.com/repos/{REPOSITORY}/contents/{LEDGER_PATH}"
HEADER = (
    "",
    "_Written by `tools/ledger/sync.py`. Do not edit between the markers."
    " These rows repeat what CI reported and verify no milestone._",
    "",
    "| Updated (UTC) | Branch or tag | Commit | CI result |",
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
ROW = re.compile(
    r"\| (?P<updated>\S+) \| <code>(?P<branch>[^<>|]+)</code> \| \[`(?P<sha>[0-9a-f]{40})`\]\(\S+\) \|"
    r" \[(?P<result>[a-z_ ()]+)\]\(\S+/runs/(?P<run_id>[1-9][0-9]*)/attempts/(?P<attempt>[1-9][0-9]*)\) \|"
)

Fact = namedtuple("Fact", "run_id attempt updated branch sha result")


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
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def parse(event):
    """Return the fact in a relevant workflow_run event, or None for any other event."""
    run = _at(event, "workflow_run")
    action = _at(event, "action")
    if (_at(event, "repository", "full_name") != REPOSITORY
            or _at(run, "head_repository", "full_name") != REPOSITORY
            or (_at(run, "name"), _at(run, "path")) != WORKFLOW
            or _at(run, "event") != "push" or _at(run, "head_branch") == LEDGER_BRANCH
            or action not in ("requested", "in_progress", "completed")):
        return None
    actor = _at(run, "actor", "login")
    _require(type(actor) is str and actor, "the event has no actor")
    if actor in SKIPPED_ACTORS:
        return None
    run_id, attempt = _at(run, "id"), _at(run, "run_attempt")
    _require(all(type(number) is int and number > 0 for number in (run_id, attempt)),
             "the event has an invalid run ID or attempt")
    branch, sha, updated = _at(run, "head_branch"), _at(run, "head_sha"), _at(run, "updated_at")
    _require(type(branch) is str and 0 < len(branch) <= 255
             and not any(char.isspace() or not char.isprintable() for char in branch),
             "the event has an invalid branch name")
    _require(type(sha) is str and SHA.fullmatch(sha), "the event has an invalid commit SHA")
    _require(_valid_time(updated), "the event has an invalid time")
    result = PHASES.get(action)
    if result is None:
        conclusion = _at(run, "conclusion")
        result = CONCLUSIONS.get(conclusion) if type(conclusion) is str else None
        _require(result, "the event has an unknown conclusion")
    return Fact(run_id, attempt, updated, branch, sha, result)


def _supersedes(fact, known):
    """Order by attempt, then phase. The time only decides between two different results."""
    state, known_state = (
        (item.attempt, RESULT_PHASE[item.result]) for item in (fact, known))
    if state != known_state or fact.result == known.result:
        return state > known_state
    return (fact.updated, fact.result) > (known.updated, known.result)


def _render_row(fact):
    branch = re.sub(r"[^A-Za-z0-9._/-]", lambda match: f"&#{ord(match[0])};", fact.branch)
    return (f"| {fact.updated} | <code>{branch}</code> | [`{fact.sha}`]({SITE}/commit/{fact.sha}) |"
            f" [{fact.result}]({SITE}/actions/runs/{fact.run_id}/attempts/{fact.attempt}) |")


def _render(facts, newline):
    rows = [_render_row(facts[run_id]) for run_id in sorted(facts, reverse=True)]
    return "".join(line + newline for line in (*HEADER, *rows, "")).encode("ascii")


def _parse_row(line):
    match = ROW.fullmatch(line)
    _require(match and match["result"] in RESULT_PHASE and _valid_time(match["updated"]),
             "the automated section has a row that this tool did not write")
    try:
        branch = re.sub(r"&#([0-9]{1,7});", lambda code: chr(int(code[1])), match["branch"])
    except (OverflowError, ValueError):
        raise LedgerError("the automated section has an invalid branch name") from None
    return Fact(int(match["run_id"]), int(match["attempt"]), match["updated"], branch,
                match["sha"], match["result"])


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
    if not section:
        return {}
    try:
        lines = section.decode("ascii").split(newline)
    except UnicodeDecodeError:
        raise LedgerError("the automated section has text that this tool did not write") from None
    facts = {}
    for line in lines[len(HEADER):-2]:
        fact = _parse_row(line)
        _require(fact.run_id not in facts, "the automated section repeats a run")
        facts[fact.run_id] = fact
    _require(_render(facts, newline) == section,
             "the automated section has text that this tool did not write")
    return facts


def update(ledger, fact):
    """Merge one fact and keep every byte outside the markers."""
    start, end, newline = _section(ledger)
    facts = _read_facts(ledger[start:end], newline)
    known = facts.get(fact.run_id)
    if known is not None:
        _require((known.branch, known.sha) == (fact.branch, fact.sha),
                 "a recorded run has a different branch or commit")
        if not _supersedes(fact, known):
            return ledger
    merged = {**facts, fact.run_id: fact}
    kept = {run_id: merged[run_id] for run_id in sorted(merged, reverse=True)[:MAX_ROWS]}
    if kept == facts:
        return ledger
    return ledger[:start] + _render(kept, newline) + ledger[end:]


def sync(event, client):
    """Record one event. Recompute from a fresh read after each conflicting write."""
    fact = parse(event)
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
    """Read and replace one file on the ledger branch through the GitHub contents API."""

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

    def read(self):
        for attempt in range(READ_TRIES):
            if attempt:
                _pause(attempt)
            status, found = self._request("GET", f"{CONTENTS}?ref={LEDGER_BRANCH}")
            if status and status != 429 and status < 500:
                break
        _require(status == 200, f"reading the ledger failed with status {status}")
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
        _require((os.environ.get("GITHUB_EVENT_NAME"), os.environ.get("GITHUB_REPOSITORY"))
                 == ("workflow_run", REPOSITORY), "this runs only for workflow_run in the upstream repository")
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
