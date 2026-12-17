"""Merge LOCALSETUP results into one markdown table: five targets by the same criteria, for Go and Rust.

    python -I -B table.py build --row windows-x64 --language go --first A --second B [--remapped C D] --out FILE
    python -I -B table.py merge RESULTS_DIR > table.md

`build` records whether two builds of one prototype are the same file. `merge` reads every JSON file in
RESULTS_DIR and exits 1 when a result that the plan needs is missing. A missing result is never shown as a pass.
"""

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROWS = ("windows-x64", "debian13-x64", "alpine-x64", "debian13-arm64", "alpine-arm64")
LANGUAGES = ("go", "rust")
SECTIONS = ("A1", "A2", "B")
MISSING = "NO RESULT"


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build(arguments):
    pairs = {"plain": (arguments.first, arguments.second)}
    if arguments.remapped:
        pairs["remapped"] = tuple(arguments.remapped)
    record = {"kind": "build", "row": arguments.row, "language": arguments.language, "toolchain": arguments.toolchain,
              "bytes": Path(arguments.first).stat().st_size}
    for name, pair in pairs.items():
        hashes = [digest(path) for path in pair]
        record[name] = {"sha256": hashes, "reproducible": hashes[0] == hashes[1]}
    tested = record["remapped" if arguments.remapped else "plain"]
    record["tested"] = {"build": "remapped" if arguments.remapped else "plain", "sha256": tested["sha256"][0]}
    if arguments.home:
        data = Path(arguments.remapped[0] if arguments.remapped else arguments.first).read_bytes()
        record["tested"]["home path present"] = any(
            form in data for form in (arguments.home.encode(), arguments.home.encode("utf-16-le")))
    Path(arguments.out).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


def load(directory):
    results, builds = {}, {}
    for path in sorted(Path(directory).rglob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("kind") == "build":
            builds[data["row"], data["language"]] = data
        elif "criteria" in data and data.get("target", "").count("-") >= 2:
            language, row = data["target"].split("-", 1)
            results[row, language, data.get("label", "B")] = data
    return results, builds


def cell(results, row, language, criterion, sections):
    """One table cell. Every section that should hold this criterion is named, also when its result is missing."""
    parts = []
    for section in sections:
        result = results.get((row, language, section))
        status = MISSING if result is None else next(
            (item["status"] for item in result["criteria"] if item["criterion"] == criterion), "not measured")
        parts.append(status if len(sections) == 1 else f"{section} {status}")
    return ", ".join(parts)


def artifact(results, row, language, key):
    for section in SECTIONS:
        found = results.get((row, language, section), {}).get("host", {}).get("artifact", {})
        if found.get(key) is not None:
            return str(found[key])
    return MISSING


def same_file(results, row, language):
    if row.startswith("windows"):
        return "one artifact only"
    other = row.replace("debian13", "alpine") if row.startswith("debian13") else row.replace("alpine", "debian13")
    pair = {artifact(results, name, language, "sha256") for name in (row, other)}
    return MISSING if MISSING in pair else "same file" if len(pair) == 1 else "DIFFERENT FILES"


def merge(arguments):
    results, builds = load(arguments.directory)
    columns = [(row, language) for row in ROWS for language in LANGUAGES]
    order = {}
    for (_, _, section), result in sorted(results.items()):
        for item in result["criteria"]:
            order.setdefault(item["criterion"], set()).add("A" if section != "B" else "B")
    lines = ["# LOCALSETUP comparison", "",
             "Measured values only. `NO RESULT` means that the run did not produce a result. `not measured` means "
             "that no check exists for that cell. Neither is a pass. No language is adopted by this table.", "",
             "| Criterion | " + " | ".join(f"{row} {language}" for row, language in columns) + " |",
             "| --- |" + " --- |" * len(columns)]

    def add(name, values):
        lines.append(f"| {name} | " + " | ".join(values) + " |")

    for criterion, sections in order.items():
        wanted = [name for name in SECTIONS if ("A" if name != "B" else "B") in sections]
        add(criterion, [cell(results, row, language, criterion, wanted) for row, language in columns])
    add("artifact SHA-256 (first 16)", [artifact(results, row, language, "sha256")[:16] for row, language in columns])
    add("artifact format, CPU, loader", [
        " ".join(artifact(results, row, language, key) for key in ("format", "machine", "loader")
                 if artifact(results, row, language, key) != MISSING) or MISSING for row, language in columns])
    add("glibc and musl rows of one CPU use the same file", [same_file(results, *column) for column in columns])
    for name in ("plain", "remapped"):
        add(f"two builds in two folders give the same file ({name})", [
            MISSING if column not in builds else "not measured" if name not in builds[column]
            else "reproducible" if builds[column][name]["reproducible"] else "not reproducible"
            for column in columns])
    local = json.loads(Path(arguments.local).read_text(encoding="utf-8")) if arguments.local else {}

    def tested(column, key):
        return builds[column].get("tested", {}).get(key) if column in builds else None

    add("tested file equals the build on another computer", [
        MISSING if column not in builds else "not measured" if " ".join(column) not in local
        else "same file" if local[" ".join(column)] == tested(column, "sha256") else "DIFFERENT FILES"
        for column in columns])
    add("builder home path in the tested file", [
        MISSING if column not in builds else "not measured" if tested(column, "home path present") is None
        else "yes" if tested(column, "home path present") else "no" for column in columns])
    add("artifact bytes", [str(builds[column]["bytes"]) if column in builds else MISSING for column in columns])
    add("toolchain", [builds[column]["toolchain"] or "not recorded" if column in builds else MISSING
                      for column in columns])

    absent = [f"{row} {language} {section}" for row, language in columns for section in SECTIONS
              if (row, language, section) not in results]
    absent += [f"{row} {language} build record" for row, language in columns if (row, language) not in builds]
    notes = sorted({result["deviation"] for result in results.values() if result.get("deviation")})
    lines += ["", "## Deviation", "", *(notes or ["No section A result states the harness deviation."]),
              "", "## Notes", "",
              "- The Debian 13 and Alpine rows of one CPU run in two containers on one runner: one kernel, one file "
              "system and, where the same-file row says so, one static file. They are close to one test, not two "
              "independent platforms.",
              "- The kill rows end the process from outside: TerminateProcess on Windows, SIGKILL on Linux. Neither "
              "simulates a power loss, because the operating system still writes what the process handed over.",
              "- Every comparison row tests the remapped Rust file and the -trimpath Go file.",
              "- `not applicable` means the criterion has no meaning on that platform. It is not a pass.",
              "", "## Missing result files", "",
              *([f"- {name}" for name in absent] or [
                  "None: every expected result file exists. That does not mean everything was measured; every "
                  "`not measured` row above is a plan item without a measurement."]), ""]
    sys.stdout.write("\n".join(lines))
    return int(bool(absent))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    made = commands.add_parser("build")
    made.add_argument("--row", required=True, choices=ROWS)
    made.add_argument("--language", required=True, choices=LANGUAGES)
    made.add_argument("--first", required=True)
    made.add_argument("--second", required=True)
    made.add_argument("--remapped", nargs=2)
    made.add_argument("--toolchain", default="")
    made.add_argument("--home", help="the build user's home folder, searched for in the tested file")
    made.add_argument("--out", required=True)
    merged = commands.add_parser("merge")
    merged.add_argument("directory")
    merged.add_argument("--local", help='JSON {"<row> <language>": "<sha256 of the tested file>"} built elsewhere')
    arguments = parser.parse_args()
    return (build if arguments.command == "build" else merge)(arguments)


if __name__ == "__main__":
    sys.exit(main())
