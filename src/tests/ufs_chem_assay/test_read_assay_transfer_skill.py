"""The transfer-reading skill (.agents/skills/read-assay-transfer): its
stdlib-only script on payloads built here in the shape `transfer` writes, and
the two skill files as documents (generic, pointing at files that exist)."""

import csv
import io
import zipfile
from pathlib import Path

import pytest
import summarize_transfer

from benchmarks import TestBenchmarkRow

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILL = _REPO_ROOT / ".agents" / "skills" / "read-assay-transfer"
_POINTER = _REPO_ROOT / ".claude" / "skills" / "read-assay-transfer" / "SKILL.md"

_PREFIX = "2026-12-01 13:07:53,975 INFO ufs-chem-assay.cli [report]: "
_COLUMNS = list(TestBenchmarkRow.model_fields)
_COMMIT_A = "a" * 40
_COMMIT_B = "b" * 40


def _junit(*cases: str) -> str:
    return f'<testsuite name="s">{"".join(cases)}</testsuite>'


def _case(
    name: str,
    *,
    seconds: float = 0.1,
    status: str = "run",
    output: str = "",
    inner: str = "",
    classname: str = "",
) -> str:
    extra = f' classname="{classname}"' if classname else ""
    return (
        f'<testcase name="{name}"{extra} status="{status}" time="{seconds}">'
        f"{inner}<system-out>{output}</system-out></testcase>"
    )


def _row(job: str, **values: str) -> dict[str, str]:
    row = dict.fromkeys(_COLUMNS, "")
    row.update(
        application="protos",
        application_commit=_COMMIT_A,
        harness_commit=_COMMIT_B,
        slurm_job_id=job,
        slurm_state="COMPLETED",
        exit_code="0",
        wall_s="100.0",
        max_rss_kb="5000000",
        cmake_args="-DCMAKE_BUILD_TYPE=Debug",
        tests_total="3",
        tests_passed="3",
    )
    row.update(values)
    return row


def _csv(*rows: dict[str, str]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def _payload(
    tmp_path: Path,
    name: str,
    *,
    job: str = "101",
    run_id: str = "RUN1",
    reported: bool = True,
    rows: list[dict[str, str]] | None = None,
    junit: dict[str, str] | None = None,
    ref: str = "develop",
    ntasks: int = 24,
    source_log: str = "Cloning into '/remote/root/oneapi/protos'...\n08eb315 feat: a thing\n",
    extra: dict[str, str] | None = None,
) -> Path:
    """A payload directory: one tests root, oneapi/tests/protos."""
    root = tmp_path / name
    files = {
        "report.txt": (
            f"{_PREFIX}report: 0 session(s), 1 test run(s), 3 stage(s) under /remote/root\n"
            + (
                f"{_PREFIX}tests protos/oneapi  run {run_id}  evaluated (exit 0)\n"
                if reported
                else ""
            )
            + f"{_PREFIX}report: no issue in 1 test run(s); exit 0\n"
        ),
        "scripts/run-config.yaml": (
            "platform: gaea-c7\n"
            "applications:\n"
            "  protos:\n"
            "    git_url: git@example.org:group/protos.git\n"
            f"    ref: {ref}\n"
            "    tests:\n"
            "      enabled: true\n"
            "harness:\n"
            "  ref: ignored\n"
        ),
        "scripts/02-build-protos-oneapi.sh": (
            "set -euo pipefail\n"
            "srun --time=30 cmake -S /remote/root/oneapi/protos/superbuild "
            "-B /remote/root/oneapi/protos/build -DCMAKE_BUILD_TYPE=Debug "
            "2>&1 | tee /remote/root/oneapi/protos/build/configure.log\n"
        ),
        "scripts/04-test-protos-oneapi.sbatch": (
            "#!/bin/bash\n#SBATCH --job-name=tests\n#SBATCH --time=45\n"
            f"#SBATCH -N 1\n#SBATCH -n {ntasks}\n#SBATCH -c 1\n#SBATCH --clusters=c7\n"
        ),
        "logs/01-source-protos-oneapi-20261201-125255.log": source_log,
        "oneapi/tests/protos/tests.yaml": f"run_id: {run_id}\napplication: protos\n",
        "oneapi/tests/protos/benchmarks.csv": _csv(*(rows or [_row(job)])),
    }
    if junit is None:
        junit = {
            f"tests-{job}.xml": _junit(
                _case("alpha", seconds=30.0),
                _case("beta", output="-- check: largest value 839160"),
                _case("gamma", status="notrun"),
            )
        }
    for junit_name, text in junit.items():
        files[f"oneapi/tests/protos/{junit_name}"] = text
    files.update(extra or {})
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def _zip(payload: Path) -> Path:
    archive = payload.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w") as out:
        for path in sorted(payload.rglob("*")):
            if path.is_file():
                out.write(path, f"{payload.name}/{path.relative_to(payload)}")
    return archive


def _run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *args: object
) -> str:
    monkeypatch.setattr("sys.argv", ["summarize_transfer.py", *map(str, args)])
    assert summarize_transfer.main() == 0
    return capsys.readouterr().out


# --- one payload ------------------------------------------------------------


def test_a_green_payload_reads_the_same_zipped_or_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _payload(tmp_path, "assay-20261201-1307")
    out = _run(monkeypatch, capsys, payload)
    assert out == _run(monkeypatch, capsys, _zip(payload))
    lines = out.splitlines()
    # The report, without the logger's prefix.
    assert lines[0] == "== payload assay-20261201-1307"
    assert "  report: no issue in 1 test run(s); exit 0" in lines
    # What the run was made of: only an application's own ref, the clone, the
    # configure's arguments with the remote paths cut, the job's size.
    assert "  protos: git@example.org:group/protos.git @ develop" in lines
    assert "ignored" not in out
    assert (
        "  01-source-protos-oneapi-20261201-125255.log: fresh clone; "
        "08eb315 feat: a thing"
    ) in lines
    assert (
        "  02-build-protos-oneapi.sh: cmake -S ... -B ... -DCMAKE_BUILD_TYPE=Debug"
    ) in lines
    assert (
        "  04-test-protos-oneapi.sbatch: --time=45 -N 1 -n 24 -c 1 --clusters=c7"
        in lines
    )
    # The tests root: application/toolchain, the row with short commits, the
    # job-wide memory said to be job-wide, the counts, the skip by name.
    assert "== tests protos/oneapi" in lines
    assert (
        "  latest row: application_commit=aaaaaaa  harness_commit=bbbbbbb  "
        "slurm_job_id=101  slurm_state=COMPLETED  exit_code=0  wall_s=100.0"
    ) in lines
    assert "  max_rss_kb=5000000 (the whole job's peak" in out
    assert "  junit: 3 tests: 2 passed, 0 failed, 1 skipped" in lines
    assert "  skipped (1): gamma" in lines
    assert "  slowest: alpha 30.0 s, beta 0.1 s, gamma 0.1 s" in lines
    assert "NOT RUN" not in out
    assert "rows:" not in out
    assert "== changes since" not in out


def test_grep_finds_a_passing_tests_measured_value_or_says_nothing_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _payload(tmp_path, "p")
    out = _run(monkeypatch, capsys, payload, "--grep", "largest value", "--slowest", 0)
    assert "  beta [passed]: -- check: largest value 839160" in out.splitlines()
    assert "slowest:" not in out
    out = _run(monkeypatch, capsys, payload, "--grep", "no such line")
    assert "  --grep 'no such line': no test's captured output matches" in out


def test_a_failed_tests_short_output_is_printed_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # ctest's message is the bare word; the line that says what was measured
    # follows the error line and matches no pattern of its own.
    output = (
        "CMake Error at log_check.cmake:99 (message):\n"
        "  log_check: value 1639284 exceeds 1200000: below 1200000 run:\n"
        "  memory per PET max virt [0-9]+ KB\n"
    )
    failed = _case(
        "log_check", status="fail", output=output, inner='<failure message="Failed"/>'
    )
    payload = _payload(tmp_path, "p", junit={"tests-101.xml": _junit(failed)})
    lines = _run(monkeypatch, capsys, payload).splitlines()
    start = lines.index("  FAILED log_check (0.1 s)")
    assert lines[start + 1 : start + 4] == [
        "      | CMake Error at log_check.cmake:99 (message):",
        "      | log_check: value 1639284 exceeds 1200000: below 1200000 run:",
        "      | memory per PET max virt [0-9]+ KB",
    ]
    assert "      | Failed" not in lines


def test_a_failed_tests_long_output_is_cut_to_the_lines_that_say_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    noise = "".join(f"step {i} ok\n" for i in range(30))
    telling = _case(
        "ring_np24",
        status="fail",
        output=noise + "srun: error: Unable to create step\nthe line after\n" + noise,
        inner="<failure>AssertionError: ranks\nat line 3</failure>",
    )
    silent = _case("quiet", output=noise, inner="<error message='boom'/>")
    payload = _payload(tmp_path, "p", junit={"tests-101.xml": _junit(telling, silent)})
    lines = _run(monkeypatch, capsys, payload).splitlines()
    start = lines.index("  FAILED ring_np24 (0.1 s)")
    # A pytest-style message is kept; then the telling line with its next line.
    assert lines[start + 1 : start + 6] == [
        "      | AssertionError: ranks",
        "      | at line 3",
        "      | srun: error: Unable to create step",
        "      | the line after",
        "      | (62 lines of output in the junit report)",
    ]
    # Nothing looks like a reason: the last lines.
    start = lines.index("  FAILED quiet (0.1 s)")
    assert lines[start + 1 : start + 3] == ["      | boom", "      | step 25 ok"]
    assert lines[start + 6 : start + 8] == [
        "      | step 29 ok",
        "      | (30 lines of output in the junit report)",
    ]


def test_a_run_with_two_reports_is_counted_per_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # pytest repeats names across modules: the class keeps them apart. A
    # report of another job on the same root is not this run's.
    junit = {
        "tests-101.xml": _junit(_case("ctest_one")),
        "tests-101.pytest.xml": _junit(
            _case("test_x", classname="tests.a"), _case("test_x", classname="tests.b")
        ),
        "tests-100.xml": _junit(_case("stale", status="fail")),
    }
    lines = _run(monkeypatch, capsys, _payload(tmp_path, "p", junit=junit)).splitlines()
    assert "  junit: 3 tests: 3 passed, 0 failed, 0 skipped" in lines
    assert "    tests-101.pytest.xml: 2 tests: 2 passed, 0 failed, 0 skipped" in lines
    assert "    tests-101.xml: 1 tests: 1 passed, 0 failed, 0 skipped" in lines
    assert not any("stale" in line for line in lines)


def test_a_reused_root_and_a_root_the_run_did_not_touch_are_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        _row("100", exit_code="8", tests_passed="2"),
        _row("101"),
    ]
    payload = _payload(tmp_path, "p", rows=rows, reported=False)
    out = _run(monkeypatch, capsys, payload)
    assert "  NOT RUN in this payload's report" in out
    assert (
        "  2 rows: this tests root was reused. Earlier runs: job 100 exit 8 (2/3)"
        in out.splitlines()
    )


def test_an_existing_checkout_is_not_called_a_fresh_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _payload(tmp_path, "p", source_log="using existing clone\n")
    out = _run(monkeypatch, capsys, payload)
    assert (
        "  01-source-protos-oneapi-20261201-125255.log: existing checkout; "
        "(no commit line)"
    ) in out.splitlines()


def test_a_root_without_rows_or_reports_says_where_to_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _payload(tmp_path, "p", junit={"tests-101.xml": "<not junit"})
    (payload / "oneapi/tests/protos/benchmarks.csv").unlink()
    lines = _run(monkeypatch, capsys, payload).splitlines()
    assert "  no benchmarks.csv row: no run was evaluated on this root" in lines
    assert any(
        line.startswith("  ! oneapi/tests/protos/tests-101.xml: not readable")
        for line in lines
    )
    assert "  no junit report: read the run's .out (a killed or too-small job)" in lines


def test_a_payload_with_nothing_but_a_file_still_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Not what `transfer` writes (two top entries, no report): every section
    # says it found nothing, and a ledger without a run id is not judged.
    archive = tmp_path / "odd.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("notes.txt", "x")
        out.writestr("tests/app/tests.yaml", "application: app\n")
    lines = _run(monkeypatch, capsys, archive).splitlines()
    assert lines[:2] == ["== payload odd", "  (no report.txt in the payload)"]
    assert lines.count("  (none found)") == 3
    assert "  (no source logs: the source stage did not run)" in lines
    assert "== tests app" in lines
    assert not any("NOT RUN" in line for line in lines)


def test_a_missing_payload_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["summarize_transfer.py", str(tmp_path / "no.zip")])
    with pytest.raises(SystemExit) as raised:
        summarize_transfer.main()
    assert raised.value.code == 2
    assert "no such payload" in capsys.readouterr().err


# --- against an earlier payload ---------------------------------------------


def test_against_lists_what_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _payload(
        tmp_path,
        "old",
        job="100",
        run_id="RUN0",
        ref="feature/x",
        ntasks=4,
        rows=[
            _row(
                "100",
                application_commit="c" * 40,
                exit_code="8",
                slurm_state="FAILED",
                wall_s="200.0",
                max_rss_kb="bad",
            )
        ],
        junit={
            "tests-100.xml": _junit(
                _case("alpha", seconds=90.0),
                _case("beta", status="fail"),
                _case("retired"),
            )
        },
        extra={"oneapi/tests/gone/tests.yaml": "run_id: RUN0\n"},
    )
    new = _payload(
        tmp_path, "new", extra={"oneapi/tests/added/tests.yaml": "run_id: RUN1\n"}
    )
    out = _run(monkeypatch, capsys, new, "--against", old)
    changes = out[out.index("== changes since old") :].splitlines()
    assert changes[1:3] == [
        (
            "  ref protos: git@example.org:group/protos.git @ feature/x -> "
            "git@example.org:group/protos.git @ develop"
        ),
        (
            "  job size 04-test-protos-oneapi.sbatch: --time=45 -N 1 -n 4 -c 1 "
            "--clusters=c7 -> --time=45 -N 1 -n 24 -c 1 --clusters=c7"
        ),
    ]
    assert "  added/oneapi: new tests root (not in the earlier payload)" in changes
    assert "  gone/oneapi: tests root gone (in the earlier payload only)" in changes
    start = changes.index(
        "  protos/oneapi: 3 tests: 2 passed, 1 failed, 0 skipped -> "
        "3 tests: 2 passed, 0 failed, 1 skipped"
    )
    assert changes[start + 1 : start + 10] == [
        "      application_commit ccccccc -> aaaaaaa",
        "      exit_code 8 -> 0",
        "      slurm_state FAILED -> COMPLETED",
        "      wall_s 200 -> 100 s (-50%)",  # max_rss_kb: one side unreadable
        "      1 test(s) added: gamma",
        "      1 test(s) removed: retired",
        "      beta: failed -> passed",
        "      alpha: 90.0 s -> 30.0 s",
        "  gone/oneapi: tests root gone (in the earlier payload only)",
    ]


def test_against_says_when_the_two_payloads_cannot_be_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The earlier payload was a rerun of another application: this root's
    # row there is the same job's, carried over.
    old = _payload(tmp_path, "old", reported=False)
    new = _payload(tmp_path, "new")
    out = _run(monkeypatch, capsys, new, "--against", old)
    changes = out[out.index("== changes since old") :].splitlines()
    assert changes[1] == "  refs and job sizes: unchanged"
    assert changes[3:5] == [
        (
            "      the earlier payload did not run this root: its numbers are job "
            "101's, from a run before it"
        ),
        "      the same job in both payloads: nothing to compare",
    ]


def test_against_an_identical_run_says_nothing_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _payload(tmp_path, "old", job="100", run_id="RUN0")
    new = _payload(tmp_path, "new")
    out = _run(monkeypatch, capsys, new, "--against", old)
    assert (
        "      no change in commits, arguments, states or timings" in out.splitlines()
    )


# --- the skill as a document ------------------------------------------------


def _front_matter(path: Path) -> str:
    text = path.read_text()
    assert text.startswith("---\n")
    return text.split("---\n", 2)[1]


def test_the_pointer_carries_the_skills_name_and_description() -> None:
    # Agents that read .claude/skills trigger on the pointer's description,
    # the others on the skill's own: one text, in two files.
    assert _front_matter(_POINTER) == _front_matter(_SKILL / "SKILL.md")
    assert "name: read-assay-transfer\n" in _front_matter(_POINTER)
    assert ".agents/skills/read-assay-transfer/SKILL.md" in _POINTER.read_text()


def test_the_skill_names_its_script_and_the_harness_commands_it_uses() -> None:
    text = (_SKILL / "SKILL.md").read_text()
    script = ".agents/skills/read-assay-transfer/scripts/summarize_transfer.py"
    assert f"python3 -I {script} <payload.zip> --against" in text
    assert (_REPO_ROOT / script).is_file()
    for flag in ("--grep", "--against"):
        assert flag in text
    assert "record-benchmarks --transfer <payload> --dry-run" in text
    assert "ops/assay run --config-file <their run config>" in text
    ops = (_REPO_ROOT / "ops" / "README.md").read_text()
    assert ".agents/skills/read-assay-transfer/SKILL.md" in ops


@pytest.mark.parametrize(
    "path", [_SKILL / "SKILL.md", _POINTER], ids=["skill", "pointer"]
)
def test_the_skill_is_generic(path: Path) -> None:
    text = path.read_text()
    for needle in ("Benjamin.Koziol", "bkoziol", "/Users/", "benkozi-work", "design/"):
        assert needle not in text, f"{path} contains {needle!r}"
