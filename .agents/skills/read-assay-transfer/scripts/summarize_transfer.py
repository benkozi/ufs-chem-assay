"""Summarize a ufs-chem-assay transfer payload, read in place.

  python3 -I summarize_transfer.py <payload.zip | unzipped dir>
      [--against <earlier payload>] [--grep <regex>] [--slowest N]

A payload is what `ufs-chem-assay transfer` writes: <name>.zip holding
<name>/{report.txt, logs/, scripts/, [<toolchain>/]tests/<application>[/<build>]/,
cmake/}. Nothing is extracted and nothing is written: the payload is data
from another machine, so it is only parsed. Standard library only, so `-I`
(isolated mode) works.

What it prints, in the order a reader needs it:
  1. the report (the harness's own verdict, stages and issues);
  2. what the run was made of: refs, whether each checkout was cloned in this
     run and at which commit, the configure lines, the test jobs' sizes;
  3. per tests root: whether this payload's report ran it, the latest
     benchmark row, the junit counts per report, the failed tests with their
     output, the skipped tests, and (--grep) the lines of any test's output
     that match, which is where a passing test's measured values are;
  4. with --against: what changed since the earlier payload.
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

_LOG_PREFIX = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ \w+ \S+ \[\w+\]: ?")
_ROW_FIELDS = (
    "application_commit",
    "harness_commit",
    "slurm_job_id",
    "slurm_state",
    "exit_code",
    "wall_s",
)
# A failed test's output is printed whole up to this many lines; beyond it,
# the lines that look like a reason, each with the line after it.
_WHOLE_OUTPUT_LINES = 15
_TELLING = re.compile(
    r"(?i)error|fatal|exceed|abort|srun:|assert|not found|timeout|killed"
)
_SBATCH_SIZE = re.compile(r"^#SBATCH (-[Nnc] \S+|--time=\S+|--clusters=\S+)")


class Payload:
    """A payload's files by their path under <name>/, from a zip or a directory."""

    def __init__(self, source: Path) -> None:
        self.source = source
        self._zip: zipfile.ZipFile | None = None
        if source.is_dir():
            self._names = sorted(
                p.relative_to(source).as_posix()
                for p in source.rglob("*")
                if p.is_file()
            )
            self.name = source.name
            self._prefix = ""
        else:
            self._zip = zipfile.ZipFile(source)
            members = [n for n in self._zip.namelist() if not n.endswith("/")]
            tops = {PurePosixPath(n).parts[0] for n in members}
            # `transfer` writes one top directory, the payload's name.
            self._prefix = f"{tops.pop()}/" if len(tops) == 1 else ""
            self.name = self._prefix.rstrip("/") or source.stem
            self._names = sorted(n[len(self._prefix) :] for n in members)

    def names(self, pattern: str) -> list[str]:
        regex = re.compile(pattern)
        return [n for n in self._names if regex.search(n)]

    def has(self, name: str) -> bool:
        return name in self._names

    def text(self, name: str) -> str:
        if self._zip is None:
            return (self.source / name).read_text(errors="replace")
        return self._zip.read(self._prefix + name).decode(errors="replace")


def _short(value: str, n: int = 7) -> str:
    return value[:n] if re.fullmatch(r"[0-9a-f]{40}", value) else value


def _report(payload: Payload) -> list[str]:
    if not payload.has("report.txt"):
        return ["(no report.txt in the payload)"]
    return [
        _LOG_PREFIX.sub("", line) for line in payload.text("report.txt").splitlines()
    ]


def _refs(payload: Payload) -> dict[str, str]:
    """<application> -> `<git_url> @ <ref>` from scripts/run-config.yaml, read
    by indentation (no YAML library in isolated mode)."""
    if not payload.has("scripts/run-config.yaml"):
        return {}
    out: dict[str, str] = {}
    app, url = None, None
    in_apps = False
    for line in payload.text("scripts/run-config.yaml").splitlines():
        if re.match(r"^\S", line):
            in_apps = line.startswith("applications:")
            continue
        if not in_apps:
            continue
        if m := re.match(r"^  ([\w.-]+):\s*$", line):
            app, url = m.group(1), None
        elif m := re.match(r"^    git_url:\s*(\S+)", line):
            url = m.group(1)
        elif (m := re.match(r"^    ref:\s*(\S+)", line)) and app:
            out[app] = f"{url or '(no git_url)'} @ {m.group(1)}"
    return out


def _checkouts(payload: Payload) -> list[str]:
    """Per source log: whether the checkout was cloned in that run (a fresh
    clone has no leftovers of an earlier run: no old run directories, no
    appended logs) and the commit line `git log -1 --oneline` printed."""
    out: list[str] = []
    for name in payload.names(r"^logs/01-source-.*\.log$"):
        text = payload.text(name)
        cloned = "fresh clone" if "Cloning into" in text else "existing checkout"
        commits = [
            line.strip()
            for line in text.splitlines()
            if re.match(r"^[0-9a-f]{7,12} \S", line.strip())
        ]
        commit = commits[-1][:100] if commits else "(no commit line)"
        out.append(f"{PurePosixPath(name).name}: {cloned}; {commit}")
    return out


def _configures(payload: Payload) -> list[str]:
    """Each build script's cmake configure command, the root's path shortened."""
    out: list[str] = []
    for name in payload.names(r"^scripts/02-build-.*\.sh$"):
        for line in payload.text(name).splitlines():
            if m := re.search(r"cmake -S \S+ -B \S+(.*?)(?: 2>&1| \||$)", line):
                out.append(
                    f"{PurePosixPath(name).name}: cmake -S ... -B ...{m.group(1)}"
                )
                break
    return out


def _job_sizes(payload: Payload) -> dict[str, str]:
    """<sbatch script> -> its size flags (-N, -n, -c, --time, --clusters)."""
    out: dict[str, str] = {}
    for name in payload.names(r"^scripts/.*\.sbatch$"):
        flags = [
            m.group(1)
            for line in payload.text(name).splitlines()
            if (m := _SBATCH_SIZE.match(line))
        ]
        out[PurePosixPath(name).name] = " ".join(flags)
    return out


class Case:
    def __init__(self, element: ElementTree.Element) -> None:
        self.name = element.get("name") or "?"
        classname = element.get("classname") or ""
        # pytest repeats test names across modules; ctest's are unique.
        self.key = (
            f"{classname}::{self.name}"
            if classname and classname != self.name
            else self.name
        )
        self.seconds = float(element.get("time") or 0.0)
        status = (element.get("status") or "").lower()
        problem = element.find("failure")
        if problem is None:
            problem = element.find("error")
        skipped = element.find("skipped")
        if problem is not None or status in {"fail", "failed"}:
            self.state = "failed"
        elif skipped is not None or status in {"notrun", "disabled", "skipped"}:
            self.state = "skipped"
        else:
            self.state = "passed"
        detail = problem if problem is not None else skipped
        self.message = ""
        if detail is not None:
            self.message = (detail.get("message") or detail.text or "").strip()
        self.output = element.findtext("system-out") or ""


def _rows(payload: Payload, tests_root: str) -> list[dict[str, str]]:
    name = f"{tests_root}/benchmarks.csv"
    if not payload.has(name):
        return []
    return list(csv.DictReader(io.StringIO(payload.text(name))))


def _latest_row(payload: Payload, tests_root: str) -> dict[str, str] | None:
    rows = _rows(payload, tests_root)
    return rows[-1] if rows else None


def _junit_files(payload: Payload, tests_root: str) -> list[str]:
    """The junit files of the root's latest run (those the latest benchmark
    row's job wrote; every junit file when that cannot be told)."""
    files = payload.names(rf"^{re.escape(tests_root)}/[^/]+\.xml$")
    job = (_latest_row(payload, tests_root) or {}).get("slurm_job_id") or ""
    if job and (own := [f for f in files if f"-{job}." in f]):
        return own
    return files


def _cases(payload: Payload, tests_root: str) -> tuple[dict[str, Case], list[str]]:
    """Every test of the root's latest run, and one line per junit file."""
    cases: dict[str, Case] = {}
    notes: list[str] = []
    for name in _junit_files(payload, tests_root):
        try:
            root = ElementTree.fromstring(payload.text(name))
        except ElementTree.ParseError as exc:
            notes.append(f"! {name}: not readable as junit ({exc})")
            continue
        own = {c.key: c for c in map(Case, root.iter("testcase"))}
        notes.append(f"{PurePosixPath(name).name}: {_counts(own)}")
        cases.update(own)
    return cases, notes


def _tests_roots(payload: Payload) -> list[str]:
    """Directories holding a tests ledger: [<toolchain>/]tests/<application>[/<build>]."""
    return sorted(
        str(PurePosixPath(n).parent)
        for n in payload.names(r"(^|/)tests/.*/tests\.yaml$")
    )


def _label(tests_root: str) -> str:
    parts = PurePosixPath(tests_root).parts
    i = parts.index("tests")
    return "/".join((*parts[i + 1 :], *parts[:i]))  # application[/build]/toolchain


def _ran_here(payload: Payload, tests_root: str) -> bool | None:
    """Whether this payload's report lists the root's latest run. A root the
    run did not touch still travels in the payload, with the row and reports
    of whichever earlier run was there last. None when it cannot be told."""
    ledger = f"{tests_root}/tests.yaml"
    if not payload.has(ledger) or not payload.has("report.txt"):
        return None
    m = re.search(r"^run_id:\s*(\S+)", payload.text(ledger), re.MULTILINE)
    return None if m is None else m.group(1) in payload.text("report.txt")


def _counts(cases: dict[str, Case]) -> str:
    states = [c.state for c in cases.values()]
    return (
        f"{len(states)} tests: {states.count('passed')} passed, "
        f"{states.count('failed')} failed, {states.count('skipped')} skipped"
    )


def _why(case: Case, width: int = 240) -> list[str]:
    """Why a test failed: the failure's message unless it is ctest's bare
    "Failed", then its output. A short output is printed whole, because the
    line that says what was measured is often the one after the error; a long
    one is cut to the lines that look like a reason, each with its next line
    (the last lines when none does)."""
    out = [] if case.message in ("", "Failed") else case.message.splitlines()[:3]
    lines = [line.strip() for line in case.output.splitlines() if line.strip()]
    if len(lines) <= _WHOLE_OUTPUT_LINES:
        out += lines
    else:
        keep: list[int] = []
        for i, line in enumerate(lines):
            if _TELLING.search(line):
                keep += [j for j in (i, i + 1) if j < len(lines) and j not in keep]
        chosen = [lines[i] for i in keep[:10]] or lines[-5:]
        out += [*chosen, f"({len(lines)} lines of output in the junit report)"]
    return [line[:width] for line in out]


def _print_root(
    payload: Payload, tests_root: str, grep: str | None, slowest: int
) -> None:
    print(f"\n== tests {_label(tests_root)}")
    if _ran_here(payload, tests_root) is False:
        print(
            "  NOT RUN in this payload's report: what follows is an earlier "
            "run's, still on the root"
        )
    rows = _rows(payload, tests_root)
    if not rows:
        print("  no benchmarks.csv row: no run was evaluated on this root")
    else:
        row = rows[-1]
        fields = "  ".join(f"{k}={_short(row.get(k, ''))}" for k in _ROW_FIELDS)
        print(f"  latest row: {fields}")
        print(
            f"  max_rss_kb={row.get('max_rss_kb', '')} (the whole job's peak, "
            "its largest step: not one test's)"
        )
        print(f"  cmake_args: {row.get('cmake_args', '')}")
        if len(rows) > 1:
            earlier = ", ".join(
                f"job {r.get('slurm_job_id')} exit {r.get('exit_code')} "
                f"({r.get('tests_passed')}/{r.get('tests_total')})"
                for r in rows[:-1]
            )
            print(
                f"  {len(rows)} rows: this tests root was reused. Earlier runs: "
                f"{earlier}"
            )
    cases, notes = _cases(payload, tests_root)
    if not cases:
        for note in notes:
            print(f"  {note}")
        print("  no junit report: read the run's .out (a killed or too-small job)")
        return
    print(f"  junit: {_counts(cases)}")
    if len(notes) > 1:
        for note in notes:
            print(f"    {note}")
    for case in cases.values():
        if case.state == "failed":
            print(f"  FAILED {case.key} ({case.seconds:.1f} s)")
            for line in _why(case):
                print(f"      | {line}")
    skipped = [c.key for c in cases.values() if c.state == "skipped"]
    if skipped:
        print(f"  skipped ({len(skipped)}): {', '.join(skipped[:20])}")
    if slowest:
        ranked = sorted(cases.values(), key=lambda c: c.seconds, reverse=True)[:slowest]
        print("  slowest: " + ", ".join(f"{c.key} {c.seconds:.1f} s" for c in ranked))
    if grep:
        regex = re.compile(grep)
        hits = 0
        for case in cases.values():
            for line in case.output.splitlines():
                if regex.search(line):
                    hits += 1
                    print(f"  {case.key} [{case.state}]: {line.strip()[:240]}")
        if not hits:
            print(f"  --grep {grep!r}: no test's captured output matches")


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _dict_changes(what: str, new: dict[str, str], old: dict[str, str]) -> list[str]:
    out = []
    for key in sorted(set(new) | set(old)):
        a, b = old.get(key), new.get(key)
        if a != b:
            out.append(f"{what} {key}: {a or '(absent)'} -> {b or '(absent)'}")
    return out


def _print_changes(new: Payload, old: Payload) -> None:
    print(f"\n== changes since {old.name}")
    run_level = _dict_changes("ref", _refs(new), _refs(old)) + _dict_changes(
        "job size", _job_sizes(new), _job_sizes(old)
    )
    for line in run_level or ["refs and job sizes: unchanged"]:
        print(f"  {line}")
    new_roots, old_roots = _tests_roots(new), _tests_roots(old)
    by_label_old = {_label(r): r for r in old_roots}
    for root in new_roots:
        label = _label(root)
        if label not in by_label_old:
            print(f"  {label}: new tests root (not in the earlier payload)")
            continue
        old_root = by_label_old[label]
        row, was = _latest_row(new, root), _latest_row(old, old_root)
        notes: list[str] = []
        if _ran_here(old, old_root) is False:
            notes.append(
                f"the earlier payload did not run this root: its numbers are job "
                f"{(was or {}).get('slurm_job_id')}'s, from a run before it"
            )
        if row and was and row.get("slurm_job_id") == was.get("slurm_job_id"):
            notes.append("the same job in both payloads: nothing to compare")
        if row and was:
            for key in (
                "application_commit",
                "harness_commit",
                "cmake_args",
                "exit_code",
                "slurm_state",
            ):
                if row.get(key) != was.get(key):
                    notes.append(
                        f"{key} {_short(was.get(key, ''))} -> {_short(row.get(key, ''))}"
                    )
            for key, unit in (("wall_s", "s"), ("max_rss_kb", "KB")):
                a, b = _float(was.get(key)), _float(row.get(key))
                if a and b and abs(b - a) / a > 0.10:
                    notes.append(
                        f"{key} {a:.0f} -> {b:.0f} {unit} ({(b - a) / a:+.0%})"
                    )
        cases, _ = _cases(new, root)
        before, _ = _cases(old, old_root)
        added = sorted(set(cases) - set(before))
        removed = sorted(set(before) - set(cases))
        if added:
            notes.append(f"{len(added)} test(s) added: {', '.join(added[:12])}")
        if removed:
            notes.append(f"{len(removed)} test(s) removed: {', '.join(removed[:12])}")
        for key in sorted(set(cases) & set(before)):
            if cases[key].state != before[key].state:
                notes.append(f"{key}: {before[key].state} -> {cases[key].state}")
        for key in sorted(set(cases) & set(before)):
            a, b = before[key].seconds, cases[key].seconds
            if abs(b - a) > 5.0 and (b > 1.5 * a or a > 1.5 * b):
                notes.append(f"{key}: {a:.1f} s -> {b:.1f} s")
        print(f"  {label}: {_counts(before)} -> {_counts(cases)}")
        for note in notes or ["no change in commits, arguments, states or timings"]:
            print(f"      {note}")
    for label in sorted(set(by_label_old) - {_label(r) for r in new_roots}):
        print(f"  {label}: tests root gone (in the earlier payload only)")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("payload", type=Path)
    parser.add_argument(
        "--against", type=Path, help="an earlier payload to compare with"
    )
    parser.add_argument(
        "--grep", help="print matching lines of any test's captured output"
    )
    parser.add_argument(
        "--slowest", type=int, default=3, help="slowest tests per root (0: none)"
    )
    args = parser.parse_args()
    for path in (args.payload, args.against):
        if path is not None and not path.exists():
            parser.error(f"no such payload: {path}")

    payload = Payload(args.payload)
    print(f"== payload {payload.name}")
    for line in _report(payload):
        print(f"  {line}")
    print("\n== refs (scripts/run-config.yaml)")
    for app, ref in _refs(payload).items() or [("(none found)", "")]:
        print(f"  {app}: {ref}".rstrip(": "))
    print("\n== checkouts (logs/01-source-*.log)")
    for line in _checkouts(payload) or [
        "(no source logs: the source stage did not run)"
    ]:
        print(f"  {line}")
    print("\n== configure lines (scripts/02-build-*.sh)")
    for line in _configures(payload) or ["(none found)"]:
        print(f"  {line}")
    print("\n== test job sizes (scripts/*.sbatch)")
    for name, flags in _job_sizes(payload).items() or [("(none found)", "")]:
        print(f"  {name}: {flags}".rstrip(": "))
    for root in _tests_roots(payload):
        _print_root(payload, root, args.grep, args.slowest)
    if args.against is not None:
        _print_changes(payload, Payload(args.against))
    return 0


if __name__ == "__main__":
    sys.exit(main())
