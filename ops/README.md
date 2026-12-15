# ops: the daily run, transfer and benchmarks

One run config file says everything about a run: its root, which
applications and stages it runs, and where its transfer goes. A personal
file `extends:` the shared template, so it holds only what is yours, and
`config/*.local.yaml` is gitignored for it.

| What | Where |
|---|---|
| `ops/assay <arguments>` | The harness (`ufs-chem-assay <arguments>`), with uv's cache and managed Pythons in this checkout's `.uv/` (gitignored) and nowhere else: set for that process only, never in your shell, so other uv projects keep their own. Use it for every harness command on a machine, from the checkout (relative paths and `.env` are read from the current directory). |
| `ops/assay-run.sh <run config>` | The bootstrap: `module reset` and `git pull --ff-only`, which only a shell can do before the harness starts, then `ops/assay run --watch --config-file <run config>`. One argument, nothing else. |
| `ops/assay-transfer.sh <run config>` | The daily loop's second step, read like the first: `ops/assay transfer --config-file <run config>` (no module reset or git pull). One argument; for `--name` or `--dry-run` call `ops/assay transfer` itself. |
| `ops/assay transfer --config-file <run config>` | Zips one graph run (the current one, or `--run <graph run id>`) into one payload: its `runs/<graph run id>/` directory (logs, rendered scripts and records, test runs; not its session output), the logs and test runs it carried over from earlier runs, the tests roots' histories, CMake caches and its report, as `<name>.zip` (unzipping to `<name>/`, default `assay-<platform>-<graph run id>`), and delivers it to each destination in the run config's `transfer:` section. Git (`transfer.git.dir`): `git pull --ff-only` in the transfer repo first (a pull that fails leaves nothing behind), then the zip, then `add`, `commit` and `push`; only the zip is committed (never `wm-plots/`), and a payload over `transfer.git.max_mb` is not. The output store (`transfer.s3.enabled: true`; the store is `outputs.store` / `ASSAY_OUTPUT_STORE`, default `s3://ufs-chem/assay-output`): the same zip plus `wm-plots/` as `runs/<graph run id>/<name>.<digest>.zip`, uploaded only when no zip of that run there carries the digest (a changed run adds a second zip), within `transfer.s3.max_mb` (default 1024), and the root's `root.yaml` and tests-root histories raw to `roots/<root id>/`. Exit nonzero unless every destination got it (or already held it). `--to KIND` picks destinations; `--name` is a plain file name. |
| `ops/assay fetch-transfer <graph run id or name> \| --latest \| --list [--platform P] --dest .transfers` | On the laptop: a run's newest zip, `wm-plots/` included, back from the output store (`--store`, a run config's `outputs.store`, or `ASSAY_OUTPUT_STORE`) into the gitignored `.transfers/` as `<name>.zip`; `--list` shows the runs there, newest first, each with its manifest's one-line summary (no zip downloaded); `--unzip` extracts too. |
| `ops/assay clean --config-file <run config> --keep N [--apply]` | On the machine, after `transfer`: removes old graph runs' directories (`runs/<graph run id>/`, test runs and sessions included) once the output store holds each one's current zip; keeps the current run, runs it carries over, live runs and unmirrored ones (a WARNING, exit 1). Plans unless `--apply`. `--working-state checkout\|build` removes checkouts or build trees. Never `root.yaml`, `graph.json`, `benchmarks.csv` or the store. |
| `ops/assay record-benchmarks --transfer <payload>` | On the laptop: appends the row of every evaluated test run a transfer holds (its `.zip`, read in place, or the directory it unzips to) to this checkout's committed `src/tests/config/<application>/tests-benchmarks.csv`; a tests root's history in the payload is not read, so no other run's rows come with it. |
| `ops/assay report --transfer <payload> [--against <earlier payload>]` | On the laptop: the report of a transfer (its `.zip`, read in place, or the directory it unzips to), made now from the payload's own records: its stages, its test runs with what each ran against, why each failed test failed, the skipped tests, the lines `tests.capture` kept; with `--against`, what changed since the earlier payload. `--capture <regex>` pulls more lines out of the junit reports, the earlier payload's too. |
| `.agents/skills/read-assay-transfer/SKILL.md` | The procedure around that command, for a person or a coding agent: [SKILL.md](../.agents/skills/read-assay-transfer/SKILL.md) (which payload to compare with, where each kind of failure keeps its evidence, what to ask the machine for, how to report it). |

## Setting up (a new machine, or a new person)

1. Your own checkout of the harness (`git pull`, `.venv` and your run config
   live in it; a shared checkout changes under someone else's run).
2. Your run config, e.g. `config/c7.local.yaml`:

   ```yaml
   # config/c7.local.yaml (gitignored): the daily C7 run
   extends: config/gaea-c7.yaml   # relative to the checkout; chains are allowed
   root_dir: /gpfs/f7/epic/proj-shared/<you>/sandbox/work-ufs-chem-assay
   transfer:
     git:
       dir: ~/l/c7-epic-proj-shared/git/<your work repo>/transfer
   selected_stages: [source, build, test]  # selected_applications omitted: every application
   ```

3. Nothing for uv: `ops/assay` puts its cache and Pythons in the
   checkout's `.uv/` (on C7 the checkout is on GPFS, so `$HOME`'s small
   quota is untouched), and they serve the assay alone. Do not export
   `UV_CACHE_DIR` or `UV_PYTHON_INSTALL_DIR` in your profile for it: that
   would point every uv project at them (`ops/assay` sets its own over
   them anyway). The stage scripts call `uv run --no-sync` on the venv
   `ops/assay` built, so they download nothing; their `UV_CACHE_DIR` is
   the run config's `uv.cache_dir` (default `<root>/uv-cache`).

Step by step on Gaea C7, with the exact files: [c7-runbook.md](c7-runbook.md).

Roots must be distinct, and one root runs one `run` at a time: two runs in a
root overwrite each other's scripts and records.

## The daily loop

```bash
cd /gpfs/f7/epic/proj-shared/<you>/git/ufs-chem-assay
ops/assay-run.sh config/c7.local.yaml
ops/assay-transfer.sh config/c7.local.yaml
```

Then, on the laptop, once the transfer is synced:

```bash
cd <your laptop's harness checkout>
ops/assay record-benchmarks --transfer <the synced transfer directory>/assay-<platform>-<graph run id>.zip --dry-run
ops/assay record-benchmarks --transfer <the synced transfer directory>/assay-<platform>-<graph run id>.zip
```

Runs already recorded are skipped; review `git diff -- 'src/tests/config/*/tests-benchmarks.csv'` and commit.

To read what a transfer holds before recording anything (did it pass, what
failed and why, what changed since the last one):

```bash
ops/assay report --transfer <the synced transfer directory>/assay-<platform>-<graph run id>.zip --against <the synced transfer directory>/<the payload before it>.zip
```

The procedure around that command is
[.agents/skills/read-assay-transfer/SKILL.md](../.agents/skills/read-assay-transfer/SKILL.md),
an Agent Skill: coding agents that look in `.agents/skills/` find it there,
and `.claude/skills/read-assay-transfer/SKILL.md` points to it.

## Changing what runs

The file is the run. A variation is another small file that extends yours:

```yaml
# config/c7-musica.local.yaml: rebuild and retest CATChem's musica build only
extends: config/c7.local.yaml
selected_applications: [catchem]
selected_builds: [musica]
selected_stages: [build, test]
```

A fresh root is one line: edit `root_dir`. For a one-off without the
bootstrap (no `module reset` or `git pull`), the harness's flags are
overrides on the file, each replacing only its own key:
`ops/assay run --config-file config/c7.local.yaml --build musica --watch`.

`<root>/runs/<run id>/scripts/run-config.yaml`, which `run` writes, is the run merged,
selected and complete: `ops/assay-run.sh <root>/runs/<run id>/scripts/run-config.yaml`
reruns exactly what that run ran (as a new run, with its own id), and every
transfer carries it. The newest run is the last directory under `<root>/runs/`.

## What `run --watch` does

- `watch` runs whatever the stages returned: after a failed build the other
  builds' test jobs are still submitted, and `watch` evaluates and reports
  them.
- `watch` is skipped under `--dry-run` and when no selected stage leaves
  anything to wait for (no `test`, `harness` or `resume`).
- The last line says both: `run: stages exit N, watch exit M`. The exit
  status is the stages' when they failed, else watch's.

Every `run` writes its transcript, `<root>/runs/<run id>/logs/assay-run.log`:
the harness's lines (`[run]`, then `[watch]`), opening with the host, the
harness's version and commit, the config file and each one it extends, and
`LD_LIBRARY_PATH`/`PYTHONPATH`. The stage scripts' output is in their own
stage logs, each starting with a header naming the command and the run.
