# Gaea C7 runbook: the daily run

The harness checkout on C7 is `/gpfs/f7/epic/proj-shared/<you>/git/ufs-chem-assay`. You create one file, your run config. Nothing else is new: no `.env` changes, no `ops/env.sh`, nothing in `~/.bashrc`.

Every harness command goes through `ops/assay` (the bootstrap does too). It keeps uv's cache and Pythons in the checkout's `.uv/` (gitignored), for the assay only: other uv projects keep their own, and nothing is exported into your shell.

## Once: get the new harness

The bootstrap pulls the harness itself, but the copy you run first is the old one (it still looks for `ops/env.sh`). So pull by hand once, after the change is pushed:

```bash
cd /gpfs/f7/epic/proj-shared/<you>/git/ufs-chem-assay
git pull
```

## Once: move the venv onto the assay's own Python

The existing `.venv` was built with the Python in `sandbox/uv-python`. Remove it once, so the first `ops/assay` call rebuilds it against `.uv/python` (it downloads that Python and fills `.uv/cache` the one time):

```bash
rm -rf /gpfs/f7/epic/proj-shared/<you>/git/ufs-chem-assay/.venv
```

`sandbox/uv-cache` and `sandbox/uv-python` are no longer used by the assay; remove them when nothing else needs them.

## Once: your run config

`config/c7.local.yaml` in the checkout (gitignored: it is yours). It extends the shared `config/gaea-c7.yaml` and holds only your values:

```bash
cat > /gpfs/f7/epic/proj-shared/<you>/git/ufs-chem-assay/config/c7.local.yaml <<'EOF'
# My daily C7 run: everything else is config/gaea-c7.yaml's.
extends: config/gaea-c7.yaml
root_dir: /gpfs/f7/epic/proj-shared/<you>/sandbox/work-ufs-chem-assay
transfer:
  git:
    dir: ~/l/c7-epic-proj-shared/git/<your work repo>/transfer
selected_stages: [source, build, test]  # selected_applications omitted: every application (cece, catchem, ufs-chem-coupling-protos)
EOF
```

## Once: check the config before running it

Render everything and execute nothing (this first call also rebuilds the venv):

```bash
cd /gpfs/f7/epic/proj-shared/<you>/git/ufs-chem-assay
ops/assay run --config-file config/c7.local.yaml --dry-run
```

It should say `applications: cece, catchem, ufs-chem-coupling-protos; ... stages: source, build, test; toolchains: oneapi` and write the scripts under `<root>/runs/<run id>/scripts/`. Then `ls .uv` shows `cache` and `python`.

## Daily

Start from a fresh root if you want one (the path stays the same):

```bash
rm -rf /gpfs/f7/epic/proj-shared/<you>/sandbox/work-ufs-chem-assay
```

Run (module reset, git pull, the stages, then watch until the tests are evaluated):

```bash
cd /gpfs/f7/epic/proj-shared/<you>/git/ufs-chem-assay
ops/assay-run.sh config/c7.local.yaml
```

The last line is `run: stages exit N, watch exit M`. The transcript is `<root>/runs/<run id>/logs/assay-run.log` (the newest run is the last directory under `<root>/runs/`); each stage's own output is in its stage log beside it.

Send it to the transfer repo (zips the run's directory under `runs/`, what it carried over, the tests roots' histories, CMake caches and `report.txt` into one payload, `transfer/assay-<platform>-<graph run id>.zip`, then pull, add, commit, push; only the zip is committed):

```bash
ops/assay-transfer.sh config/c7.local.yaml
```

It takes the one file, like `ops/assay-run.sh`. To see what it would zip first, or to name the payload, call the harness command itself: `ops/assay transfer --config-file config/c7.local.yaml --dry-run` (or `--name assay-<something>`). An existing name is refused.

Old runs pile up under `<root>/runs/`. Once the output store holds them (`transfer.s3.enabled: true` in your file, so `transfer` sends each run's zip there), keep the newest few and remove the rest; without `--apply` it only says what it would remove:

```bash
ops/assay clean --config-file config/c7.local.yaml --keep 3 --apply
```

It keeps the current run, runs still being tested, and any run the store does not hold as it is now (a WARNING, exit 1); it never touches checkouts, builds, `benchmarks.csv` or the store. Without the store, `--unmirrored` removes them anyway.

## On the laptop: benchmarks

Once the transfer has synced:

```bash
cd <your laptop's harness checkout>
ops/assay record-benchmarks --transfer <the synced transfer directory>/assay-<platform>-<graph run id>.zip --dry-run
```

It reads the zip in place (no need to unzip it; the unzipped `assay-<...>/` directory works too). To look at the run, `unzip assay-<platform>-<graph run id>.zip` gives `assay-<platform>-<graph run id>/`, with `report.txt` at its top. Drop `--dry-run` to append, then review `git diff -- 'src/tests/config/*/tests-benchmarks.csv'` and commit. (Plain `uv run ufs-chem-assay ...` works on the laptop too; `ops/assay` keeps its uv apart there as well.)

## Other runs

- **Another selection:** a second small file that extends yours, e.g. `config/c7-musica.local.yaml`:

  ```yaml
  extends: config/c7.local.yaml
  selected_applications: [catchem]
  selected_builds: [musica]
  selected_stages: [build, test]
  ```

  then `ops/assay-run.sh config/c7-musica.local.yaml`.

- **The coupling prototypes alone** (they build their own CECE and CATChem, so this needs nothing from the other two): `ops/assay run --config-file config/c7.local.yaml --application ufs-chem-coupling-protos --watch`. Their source stage needs the network (the clone, `uv sync`, the fix files) and `uv` in `~/.local/bin`; the build and the test job run on compute nodes. The prototypes' branch is `ref:` in the shared config; to test another, override it in your file: `applications: {ufs-chem-coupling-protos: {ref: <branch>}}`.

- **Rerun exactly what a root ran:** `ops/assay-run.sh <root>/runs/<run id>/scripts/run-config.yaml`.

- **A one-off flag** (no module reset or git pull): `ops/assay run --config-file config/c7.local.yaml --watch --stage test`.

## If something is off

| You see                                                                                                              | It means                                                                                                                                                                                                                                                      |
| -------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `usage: ops/assay-run.sh <run config yaml>`                                                                          | The bootstrap takes exactly one argument, the file.                                                                                                                                                                                                           |
| `no such file ... ops/env.sh`                                                                                        | You ran the old bootstrap: `git pull` once by hand (above).                                                                                                                                                                                                   |
| `...: extends ..., which does not exist`                                                                             | `extends:` is relative to the harness checkout: `config/gaea-c7.yaml`.                                                                                                                                                                                        |
| `transfer: no destination configured: set transfer.git.dir or transfer.s3.enabled`                                   | Add `transfer: {git: {dir: ...}}` (or `s3: {enabled: true}` for the output store) to your file.                                                                                                                                                               |
| `transfer: s3: cannot reach <bucket>.s3.amazonaws.com:443`                                                           | No route to S3 from this node; git still got the payload. Transfer from a node with one, or `--to git`.                                                                                                                                                       |
| `transfer: s3: cannot list s3://.../runs/<id>: aws s3 ls exited 255: Unable to locate credentials`                   | Configure AWS credentials (or `transfer.s3.profile`); `--to git` meanwhile.                                                                                                                                                                                   |
| `transfer: s3: s3://.../runs/<id>/<name>.<digest>.zip already holds this run's files (digest ...); nothing uploaded` | Not an error: nothing changed since the last transfer of that run.                                                                                                                                                                                            |
| `... transfer.s3.uri ... Extra inputs are not permitted`                                                             | The key went away: the run zip goes to the output store (`outputs.store`); set `transfer: {s3: {enabled: true}}`.                                                                                                                                             |
| `... transfer_dir ... Extra inputs are not permitted`                                                                | The key moved: `transfer_dir: X` is now `transfer:` / `git:` / `dir: X`.                                                                                                                                                                                      |
| `transfer: git: ... already exists: pass another --name`                                                             | Two transfers in one minute, or a reused name.                                                                                                                                                                                                                |
| uv downloads into `$HOME`                                                                                            | It was called as plain `uv run`, not `ops/assay`: on C7, always `ops/assay`.                                                                                                                                                                                  |
| the prototypes' `log_cece_met_catchem` fails on `value <KB> exceeds 2000000`                                         | A PET held more than C7's known extra: on some runs rank 0 holds 0.8 GB over the other ranks, which the template's `-DPROTOS_MEMORY_CEILING_HEADROOM_KB=800000` allows for. Keep the run's PET logs; the prototypes' runbook, section 20, has what to sample. |
