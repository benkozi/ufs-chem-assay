# ufs-chem-assay

The UFS-Chem testing, verification, and benchmarking harness.

The harness tests **specific configurations of an application**: a suite
file names a base driver configuration, the inputs it reads, and how it is
swept, asserted, and analysed. Combinations of enum-valued driver options
(declared in a suite file, e.g.
`src/tests/config/cece/maccity/simple-maccity-suite.yaml`) are rendered to
YAML configs and each runs in its own Docker container, followed by
per-combo assertions on the output (exit code, file counts/names,
attributes) and a statistics/plotting analysis step. Everything that knows
the application under test — its driver config, sweep schema, image,
checkout, data directory — lives in an application adapter; CECE (`application: cece`,
the default `SuiteConfig` application) and MONETIO (`application: monetio`)
are the shipped adapters, and a session runs one application. Configurations the
harness carries live under `src/tests/config/<application>/<configuration>/`, each
beside the suites that sweep it: `cece/maccity/` (a 4x5 CO configuration
over one public input; the default suite and the CI integration run),
`cece/gcafs-anthro/` (the global anthropogenic use case — 0.25°, 25 hourly
steps, 32 streams over seven placed inputs; Ursa only, see
[docs/gcafs-anthro-runbook.md](docs/gcafs-anthro-runbook.md)), and
`monetio/aeronet/` (a native Python CLI configuration reading AERONET
direct-sun AOD and inversion datasets into CF-1.8 / UGRID-1.0 `(time, node)`
NetCDF files).

## Prerequisites

- A local checkout of the application under test (this harness lives in
  its own repository; the application checkout is external). For CECE,
  the shipped adapter:
  - Docker and the `cece/cece-dev` image available locally (build it via
    `./setup.sh` in the checkout) — or, on a machine without docker such
    as Ursa, the target driver built natively against the checkout's
    modulefiles (see [Running on RDHPC](#running-on-rdhpc-ursa));
  - the target driver built at `./build/cece_standalone_driver` (relative
    to the checkout root);
  - the inputs of the suites you run, staged into the checkout's `data/`
    with `uv run ufs-chem-assay fetch` (below) — a session with a declared
    input missing fails at collection and names that command.
- [uv](https://docs.astral.sh/uv/) installed.
- The [AWS CLI v2](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
  on `PATH` for anything that touches S3: `ufs-chem-assay fetch` (public
  buckets are read anonymously with `--no-sign-request` — no AWS account
  needed; credentials only for an input declared `public: false`) and the
  `data_integration` tests (see [S3 data sync](#s3-data-sync)). A laptop
  installs it with its package manager, the Ursa runbook installs it
  user-locally, and the toolchain image (`Dockerfile`) carries it.

## Setup

```sh
uv sync                       # includes dev tools (mypy, pre-commit, stubs) and
                              #   installs the `ufs-chem-assay` command (editable);
                              #   Python 3.14, the .python-version pin
uv run pre-commit install     # ruff check/format, mypy, vulture, codespell, the lock check
                              #   on every commit, plus
                              #   the conventional-commit message gate (the
                              #   commit-msg hook type installs automatically)

# per-machine configuration lives in a .env file at the repo root
# (gitignored; read when running pytest from the repo root):
cat > .env <<'EOF'
cece_root_dir=/path/to/CECE                    # the CECE adapter's checkout
assay_baseline_root_dir=/path/to/cece-baselines  # a harness-wide setting
EOF
```

Real environment variables override `.env` values. Harness-wide settings
use the `ASSAY_` prefix; an application's own settings keep its prefix (`CECE_ROOT_DIR`,
`CECE_MODULEFILE`, `MONETIO_ROOT_DIR`, ...). There is no command-line flag for the checkout
root: the variable, `.env`, or the run config (below) supplies it.

## Running

```sh
uv run pytest                      # everything: integration + runner harness tests
uv run pytest --application=cece   # only this application's suites (the default suite when
                                   #   no --suite-config is given); a session runs one application
ASSAY_RUNTIME=native uv run pytest --application=monetio  # runs monetio's default aeronet-suite.yaml natively
uv run pytest -vs                  # show each driver's output as it runs
uv run pytest -x                   # fail fast: stop at the first failure
uv run pytest -k map-bilinear      # run a subset by combo name
uv run pytest --combo-clean-root   # delete an existing output root first

uv run pytest src/tests/ufs_chem_assay                  # harness only: fast, no docker
uv run pytest src/tests/ufs_chem_assay --cov            # ... with coverage: CI fails under 100%
uv run pytest src/tests/ufs_chem_assay/applications/cece  # the CECE adapter's tests only
uv run pytest src/tests/test_driver_combos.py --application=cece  # integration only (real docker)

uv run mypy                        # type checking (all of src/; zero errors expected)
uv run pre-commit run --all-files  # everything the commit hook runs: ruff check/format,
                                   #   mypy (strict), vulture (dead code), codespell,
                                   #   uv lock --check, yamlfix/yamllint, whitespace,
                                   #   merge markers, private keys, large files

# everything except driver execution (no docker needed); all combo tests skip.
# --application picks the adapter and runs its default suite (several adapters are
# registered, so a command naming neither an application nor a suite is a usage error)
uv run pytest src/tests/test_driver_combos.py --dry-run --application=cece

# stage the inputs the selected suites declare (inputs:) into <CECE_ROOT_DIR>/data —
# a present file with the declared sha256 is skipped without touching the network —
# and the baselines they pin into ASSAY_BASELINE_ROOT_DIR (unless comparisons are off);
# --dry-run lists what is present and what would be fetched, and moves nothing
uv run ufs-chem-assay fetch --suite-config=simple-maccity-suite.yaml --dry-run
uv run ufs-chem-assay fetch --suite-config=simple-maccity-suite.yaml

# the exhaustive run-only suite: every enum value on every driver-meaningful
# dimension, the inert category label pinned to "undefined" (240 combinations,
# on demand only — dry-run it first; the real run takes ~25-30 min).
# Suites are selected by name (see --suite-config below):
uv run pytest src/tests/test_driver_combos.py --dry-run \
  --suite-config=exhaustive-maccity-run-only-suite.yaml
```

To rebuild the driver and run the CECE C++ tests in the container (this
suite is separate — run it with `uv run pytest` as above), from any
directory:

```sh
$CECE_ROOT_DIR/scripts/build-and-test-container.py            # build + C++ tests
$CECE_ROOT_DIR/scripts/build-and-test-container.py --clean    # wipe build dirs first
$CECE_ROOT_DIR/scripts/build-and-test-container.py --test-filter Configured  # gtest subset
# --no-build / --no-test skip a phase; --mount and --image override defaults
```

Driver output is printed after every driver call: with `-vs` (or `-s`) it
appears in the terminal as the suite runs; without `-s`, passing tests stay
quiet and failing tests include the output in their report under
"Captured stdout call".

Each combination produces one test per assertion/analysis step —
`test_driver_execution` (driver exits 0), `test_nc_file_count` (expected
NetCDF output count; `validate_file_count: false` skips it),
`test_nc_filenames` (filenames match
`filename_pattern` at the expected write times), `test_nc_variable_dimensions`
(every configured output variable carries the standard
`(time, lev, lat, lon)` dimensions in every NetCDF — a synthetic dimension
like `nox_dim2` where `lat` belongs means the writer failed to associate
the coordinate; `validate_dimensions: false` skips it), `test_species_attributes`
(the species variable's full attribute dictionary, one test per combo ×
configured species; `exact: true` — the default — requires the dictionaries
to match exactly, `exact: false` checks the expectation as a subset; per
value, `null` asserts absence and `"__ignore__"` allows any value),
`test_descriptive_stats` (per-NetCDF statistics via distributed dask for
every spatial field — a data variable carrying both `lat` and `lon`; CF
cell bounds and other auxiliary tables are skipped — written to
`<combo_id>-stats.csv`; all combos concatenated into
`descriptive_stats.csv` at the output root when the session ends), and
`test_baseline_comparison` (nccmp-style comparison against a per-combination
baseline: each `baseline_comparisons` entry carries a `sweep_selector` —
mirroring the sweep structure with regexes at the leaves — that must select
exactly one combination, a baseline `ulid` under `ASSAY_BASELINE_ROOT_DIR`,
optional per-entry tolerances `atol` and `rtol`, and a `plot` switch for
bias plots; the combination's generated driver configuration must equal the one the
baseline directory carries (run paths aside) — a changed configuration
needs a new baseline even when the output did not change, and a baseline
published without its configuration cannot pass; structure and attributes
exact — except the values of the global attributes the application stamps
per run (for CECE `date_created`, `date_modified`,
`date_metadata_modified`, `history`), which must be present but are not
compared — data bit-for-bit, or within `atol + rtol × |baseline|` (numpy
style; `rtol: 1.0e-15` admits a few float64 ULPs at any magnitude, which is
what the checked-in `simple-maccity` entries pin: its baselines come from
Ursa's Intel build and other builds differ from it by one ULP); RMSE and
difference statistics recorded per file x variable in
`<combo_id>-stats-comparison.csv`, concatenated to `stats-comparison.csv`
at the root; bias maps + GIF render at session end into `plots-baselines/`
on a suite-wide symmetric color scale; unselected combinations skip) — with the
driver running once per combination. If the driver run fails, its
`test_driver_execution` fails and that combination's assertion tests are
skipped with a `driver run failed: ...` reason.

The same module also compares a directory against a directory by `rt.sh`'s
rules, for the weather model, whose baselines `rt.sh` owns
(`comparison.compare_directories`, wired into evaluation in a later
change): each member of the test's `LIST_FILES` is NetCDF when its
extension starts with `nc` (`rt.sh`'s rule) and is otherwise byte-compared
(`cmp`). The verdict follows `rt.sh`'s nccmp call (`NccmpRules`: data
only, global attributes unless `CMP_DATAONLY`, the `--exclude=` / `-x` and
`--globalex=` options of `nccmp_exclude` / `nccmp_exclude_attr`, NaN never
equal to NaN; any other option is recorded, and parity is then not
claimed: `rt.sh`'s verdicts are not attached and a warning names the
options). Values match when equal (integers exactly, never wrapping;
matching infinities match), or, with a tolerance, within
`atol + rtol * |baseline|` computed in float64 as nccmp does; the
difference statistics are float64 too, and an empty variable compares
as identical with no statistics. Format, dimensions, dtype and variable attributes do not decide
it: they are reported as metadata changes (a `checksum` attribute only
when the data is identical). Optional `atol` / `rtol` add a
`within_tolerance` answer beside the zero-tolerance verdict, never instead
of it. `write_directory_comparison_csv` writes one row per member and
variable with the combination CSV's statistic columns, plus
`baseline_abs_max`, `rt_verdict` and `parity`;
`write_metadata_changes_csv` lists the metadata changes.

Options:

- `--application=NAME` — run only suites of this application (registry
  name: `cece`, `monetio` — the applications with a driver the harness
  sweeps), overriding `ASSAY_APPLICATION`. Without it the
  application is inferred from the selected suites, which must all agree
  (a mixed selection is a usage error naming the flag); with it, suites
  of other applications are dropped from the selection with a log line.
  A bare `--application=cece` with no `--suite-config` runs that
  adapter's default suite (`simple-maccity-suite.yaml`).
- `--suite-config=SELECTOR` — selects the suites to run. The selector
  is a regex fullmatched against each discovered suite's file name or its
  search-root-relative path; candidates are every `*-suite.yaml` found
  recursively under the `ASSAY_SUITE_CONFIG_SEARCH_PATH` directories plus
  the built-in `src/tests/config/` tree (always searched last). Only files
  ending in `-suite.yaml` are suites — a configuration's own YAML files sit
  beside the suites that sweep them (`src/tests/config/cece/maccity/` holds
  `maccity.yaml` and its three suites) and are never candidates. A literal
  filename is its own selector (`--suite-config=exhaustive-maccity-run-only-suite.yaml`);
  an existing file path is used verbatim. **Every match runs**: one match
  is the classic single-suite session; several matches run as one
  multi-suite session (e.g. `--suite-config='exhaustive-maccity-.*-suite.yaml'`
  runs both exhaustive suites, `--suite-config='cece/maccity/.*'` every
  suite of the maccity configuration) over a single flat output root, each
  combo under its own suite's timeout, assertions, and plotting switches,
  with test ids suite-qualified (`exhaustive-maccity-run-only/…`) so `-k`
  selects per suite. There is no
  guard on broad selectors — a regex matching everything runs everything.
  Zero matches fail immediately with a listing; duplicate suite *names*
  among the matches fail at session start. Default: the application's
  default suite (`simple-maccity-suite.yaml` for cece) — a bare `uv run
  pytest` always runs exactly that one suite, however many suites exist.
  Use the `--suite-config=...` form (with `=`), not a space.

  The suite YAML defines the suite's unique `name` (lowercase slug; suite
  `X` lives in `X-suite.yaml` — the rule discovery relies on), its
  `application` (optional, default `cece`; selects the sweep schema and
  the driver config model), the base driver configuration (`config_path`:
  a file, or a directory for an application whose configuration spans
  several files; relative to the suite file, so a suite beside its
  configuration names it with a bare file name), the inputs it reads
  (`inputs:` — a list of `{url, public, dst, sha256}` entries: an
  `s3://bucket/key` object, whether the bucket allows anonymous reads,
  the destination relative to the checkout's `data/`, and the expected
  digest; `ufs-chem-assay fetch` stages them, verifying the digest before
  a download replaces anything. `url: null` declares an input with no
  remote source yet, verified by its required `sha256` and never
  downloaded: absent, `fetch` links it into place from the entry's
  `sources:` path for the session's platform (`{ursa: /abs/path}` —
  where the file is known to live; a missing declared file is a named
  failure) or, without one, from the one file of that name found under
  `ASSAY_INPUT_SEARCH_PATH` (the run config's `data.input_search_path`:
  this machine's directories; none or several matches fail, naming the
  path to place it at), and
  `fetch --record-digests` writes the on-disk `sha256` of every such input
  whose digest differs into the suite file — review the diff and commit,
  as with baseline ULIDs), the per-combination timeout
  (`timeout_s`), and the sweep — which, for CECE,
  mirrors the driver-config structure, attaching swept
  values to named streams (or positional species entries). A sweep value
  may be a regex string instead of a list — `mapalgo: ".*"` expands
  (fullmatch, against the enum's values) to every value at load time,
  including values added after the suite was written; `run.yaml` records
  the expanded list. The checked-in `exhaustive-maccity-run-only-suite.yaml`
  sweeps `".*"` on every dimension.

  `sweep:` is optional: absent (or attaching no dimensions) the suite runs
  its base config as the single combination named `base`. A `config_path`
  starting with the literal `${CECE_ROOT_DIR}` token — the application's
  own root variable — anchors on the CECE checkout, the portable way for a
  suite to reference a configuration that lives in the checkout rather
  than here; using such a suite without a configured root fails
  immediately with the standard root-dir message.
- `--dry-run` — everything except driver execution: the suite loads, combos
  enumerate, `run.yaml`/`combos.csv`/every generated driver config/
  `test-report.csv` are all written, and every combo test skips. No docker
  required — use it to validate a suite (notably the exhaustive one) before
  paying for containers. With the default output root it also needs no
  `CECE_ROOT_DIR`.
- `--combo-output-root=PATH` — root artifact directory, always a host
  path; relative paths resolve against the application checkout
  (`CECE_ROOT_DIR`, mounted at `/work` under docker), so results persist
  there. Any absolute host path works on every runtime. Under docker a
  root inside the checkout is seen under `/work`; any other is
  bind-mounted read-write at `/combo_runs`, and the driver YAMLs name
  `/combo_runs/…` (one extra `-v <root>:/combo_runs` on `docker run`).
  Docker Desktop mounts only shared directories (by default `/Users`,
  `/Volumes`, `/private`, `/tmp`, `/var/folders`); a root elsewhere fails
  at `docker run` with one ERROR naming it and Settings > Resources >
  File sharing. The container writes as root; Docker Desktop for macOS
  shows the files as the user's. Default: a pytest-managed temporary directory (nothing
  is written to the checkout). The checkout root is required to execute
  the driver and to resolve an explicit output root; a missing or
  nonexistent path fails immediately, before any test runs.
- `--combo-clean-root` — with an explicit `--combo-output-root`, remove an
  existing output root before running. Without it, an existing root is an
  error — prior results are never mixed with a new run. Only a previous
  harness root (one with `run.yaml` at its top) is ever removed; any other
  existing directory is refused, since an absolute root under the native
  or slurm runtime can point anywhere.
- `--publish-baselines` — at session end, publish every compared
  combination (one per `baseline_comparisons` entry) whose driver run
  passed, and no test but the old comparison failed, as a new baseline
  under `ASSAY_BASELINE_STORE`, and repoint the suite files at the new
  ULIDs (see [Publishing baselines](#publishing-baselines)). Needs the AWS
  CLI and credentials it can find. `--no-suite-update` publishes without
  touching the suite files; it is an error without `--publish-baselines`.
- `--baseline-atol=<float>` / `--baseline-rtol=<float>` — data tolerances
  applied to every baseline comparison of the session in place of the
  entries' own `atol` / `rtol` (0 = bit-for-bit for that part), over
  `ASSAY_BASELINE_ATOL` / `ASSAY_BASELINE_RTOL`; the override is logged
  once at session start and never edits a suite file.
- Inputs are never downloaded by the session. When driver execution is
  coming (no `--dry-run`) and a selected suite's declared input is absent
  from the checkout's `data/`, collection fails with a usage error naming
  the missing files and the `ufs-chem-assay fetch --suite-config=…`
  command that stages them. `run.yaml` records every declared input as
  found at session start (path, source, declared `sha256`, size or null).
- Baselines, unlike inputs, **are** synced by the session: at session
  start every ULID the selected suites pin that is absent from
  `ASSAY_BASELINE_ROOT_DIR` is fetched from `ASSAY_BASELINE_STORE` into
  `<root>/<ulid>/` (one reentrant `aws s3 sync` per baseline, or a copy
  from a directory store); present ones are used as is with no network.
  A missing baseline that cannot be synced (no network, not in the
  store, no baseline root configured) fails that comparison test with
  the reason — the session itself runs. `ufs-chem-assay fetch` stages the
  same baselines too, the pre-warm for a session that will run without
  network. `--dry-run` classifies without syncing. `run.yaml` records
  every pinned baseline's state (`local`, `synced`, `would-sync`,
  `failed`).

## S3 data sync

`src/s3_sync.py` is a stand-alone wrapper around `aws s3 sync`: one
`S3SyncConfig` in (source, destination, `dry_run`, `delete`, filters,
`no_sign_request`, `profile`, `timeout_s`), exactly one `aws s3 sync`
subprocess call, one `S3SyncResult` out. Sync is the primitive because it
is reentrant — an interrupted transfer resumes by re-running the same
config, unchanged files are skipped. `dry_run=True` passes `--dryrun`
straight through: the CLI's `(dryrun) upload:`/`download:`/`delete:` lines
*are* the plan, returned in the result and logged at INFO.
`no_sign_request=True` passes `--no-sign-request`: anonymous reads of a
publicly readable bucket, no credentials involved (refused together with
`profile`). `ufs-chem-assay fetch` is its first caller: one object is
fetched by syncing its parent prefix with `exclude=['*']` and
`include=[<file>]` into a staging directory, verified, then moved into
place.

Credentials are the **AWS CLI's business, not the harness's**: the
wrapper passes nothing and knows nothing, and the CLI resolves its own
chain — `~/.aws/credentials` and `~/.aws/config` profiles (`aws configure`,
`aws sso login`), environment variables, instance roles. Configure a region
there too. `profile=` on the config is a pass-through of `--profile`;
otherwise `AWS_PROFILE` or the default profile applies. Nothing AWS-related
is read from `.env`, and no `AWS_*` setting exists in the harness. Missing
credentials surface as the CLI's own `Unable to locate credentials`, raised
as a `CalledProcessError` with the output attached.

The mock tests (`src/tests/ufs_chem_assay/test_s3_sync.py`) run with the
harness suite and need no network and no `aws`. Two live tests are marked
`data_integration`: `test_public_bucket_single_object` fetches the maccity
file anonymously from the public `geos-chem` bucket and checks its digest
(network, no credentials); `test_private_bucket_round_trip` authenticates
to the private test bucket **`arn:aws:s3:::ufs-chem`** (fixed in the test),
uploads a small tree under `ufs-chem-assay-tests/<ULID>/`, downloads it
back, checks the bytes, proves the second upload is a no-op, and empties
exactly that prefix — previewing each transfer with a dry run first. It is
deselected by default and fails (never skips) when the CLI finds no
credentials or `aws` is not on `PATH`:

```sh
# with the CLI configured (aws configure / aws sso login) for the account that owns the bucket;
# a named profile is the CLI's own AWS_PROFILE (the test sets none)
AWS_PROFILE=<profile> uv run pytest -m data_integration src/tests/ufs_chem_assay/test_s3_sync.py -v

# the same inside the toolchain image: mount the CLI's configuration read-only,
# and mask the repo .env (its CECE_ROOT_DIR is a host path the container cannot see)
docker buildx build --load -t ufs-chem-assay:dev .
: > /tmp/empty.env
docker run --rm -v "$PWD":/repo -v /tmp/empty.env:/repo/.env:ro -w /repo \
  -v "$HOME/.aws":/root/.aws:ro -e AWS_PROFILE=<profile> ufs-chem-assay:dev \
  sh -c 'git config --global --add safe.directory /repo && uv sync --frozen \
         && uv run pytest -m data_integration src/tests/ufs_chem_assay/test_s3_sync.py -v'
```

The credentials need `s3:ListBucket` on the bucket and `s3:GetObject`,
`s3:PutObject`, `s3:DeleteObject` under `ufs-chem-assay-tests/`. On Ursa run
it from a login node (compute nodes have no network) after the runbook's
AWS CLI step.

## Publishing baselines

A baseline is one combination's whole output directory — the NetCDF, the
generated config, the captured `.out`, the driver log, the stats CSVs, the
plots and GIFs — published as `s3://ufs-chem/baselines/<ulid>/` with a
`baseline.yaml` manifest beside the files. The generated config in it is
what later comparisons check the configuration against, so the published
directory is the whole claim: this configuration produced this output (application, the application
commit the run was built from, the run and combination, the effective
parameters, every file with its digest, when and by whom it was published,
and the ULID it supersedes). The ULID is the combination's runtime ULID,
minted fresh every run, so the store is append-only: a prefix that already
holds objects is refused, never overwritten, and nothing is ever deleted.

The suite's `baseline_comparisons` entries say what gets published: each
entry selects one combination and pins the ULID the next session compares
against. After a run, publish it and repoint the suite in one command —
dry-run first:

```sh
# the plan: which combinations, why any are skipped, the files each upload would
# carry (the AWS CLI's own "(dryrun) upload:" lines), the manifest; nothing written
AWS_PROFILE=<profile> uv run ufs-chem-assay publish-baselines \
  --output-root="$CECE_ROOT_DIR/ufs-chem-assay-output" --dry-run
AWS_PROFILE=<profile> uv run ufs-chem-assay publish-baselines \
  --output-root="$CECE_ROOT_DIR/ufs-chem-assay-output"
git diff src/tests/config   # the ulid: lines now name the new baselines; commit them
```

Only sound output becomes a baseline: a combination is published when its
`test_driver_execution` passed and no other test of it failed — the
comparison against the *old* baseline excepted, since republishing is
exactly what follows an intentional driver change. Skipped tests (stats
off, a `--dry-run` session) are allowed. Combinations the gate holds back
are reported and left pinned to their previous ULID. `--no-suite-update`
publishes without editing the suite files; `--suite-config` and
`--application` select the suites as for pytest (default: the suites
`run.yaml` records); `--store` overrides `ASSAY_BASELINE_STORE` for one
call. **The store may be a local directory instead of an S3 prefix**
(`--store=/path/to/baselines`, or the same in `ASSAY_BASELINE_STORE` /
`baselines.store`): a Dropbox folder or a scratch area as the store of
record, no AWS involved — the probe is an existence check and the upload a
directory copy; everything else (the manifest, the gate, append-only, the
suite repoint, the resume) is the same. With `ASSAY_BASELINE_ROOT_DIR` set,
each published directory is also copied to `<root>/<ulid>/`, so the very
next local run compares against it; when the store *is* that directory,
one copy serves both. A ULID published to a local store is only
reachable where that directory is, so the checked-in suites keep
pointing at the bucket.
A re-run of the same output root resumes: a directory whose `baseline.yaml`
names the ULID already in the store is not uploaded again, only the suite
is repointed. `pytest --publish-baselines` (the run config's
`harness.publish_baselines: true`) does the same at session end; dry-run
the output root with the subcommand afterwards if you want to see the plan.
Credentials are the AWS CLI's (publishing needs `s3:ListBucket` on the
bucket and `s3:PutObject` under `baselines/`); nothing is read from `.env`.
**Network is checked up front** whenever S3 is involved: one short TCP
connect to the bucket's endpoint (`AWS_ENDPOINT_URL` when set) before any
work — `pytest --publish-baselines` refuses to start on a node without
network (an HPC compute node) rather than run the whole suite and fail at
the end, `publish-baselines` and `fetch` fail in seconds instead of
waiting out the AWS CLI's retries. The run itself is never lost: publish
its output root afterwards from a login or data-transfer node.

## Configuring a run: `ufs-chem-assay run`

A whole run — the application's source and build, its input data, and
the pytest session — is described by **one YAML run config**, and every
setting a run reads has a key in it: the `harness:` section mirrors every
harness-wide setting (`ASSAY_*`) plus the pytest options, and each
application's section under `applications:` mirrors its own settings
(`CECE_*`) plus how to obtain and build it. The shipped templates
(`config/local.yaml` for a laptop, `config/ursa.yaml` for Ursa — whose
`sessions:` map carries `simple-maccity` and the gcafs-anthro use case)
list every key and run as-is from a checkout laid out like the runbook.
A third, `config/ursa-kokkos.yaml`, builds and tests CECE, CATChem and
the Kokkos smoke project against a spack-stack environment with two
toolchains (below; its runbook is
[docs/kokkos-runbook.md](docs/kokkos-runbook.md)). A fourth,
`config/gaea-c7.yaml`, builds and tests CECE on Gaea C7 the same way,
with one toolchain (also below). A fifth, `config/ursa-wm.yaml`, builds
and tests CECE and CATChem on Ursa in the UFS weather model's own module
environment, which has no Kokkos, and then builds both in one CMake tree
(also below; its runbook is [docs/wm-runbook.md](docs/wm-runbook.md)):

```yaml
platform: ursa
applications:            # one section per application in the run
  cece:
    git_url: git@github.com:ufs-community/CECE.git
    ref: develop
    clone_dir:           # null: <root_dir>/CECE (CECE_ROOT_DIR)
    modulefile: cece_ursa.intelllvm
    modulepath: []       # dirs to `module use` first; empty: <clone>/modulefiles
    module_env: {}       # exported before the load (what the modulefile reads)
    toolchain_tools: []  # `which` these after the load; empty: the adapter's probe
    configure_gates: []  # extra grep -E patterns the configure log must match
    build_node: login    # or compute: configure and build as one sbatch compute job
    tests: {enabled: false}  # build the application's own test stack
    ...
harness:
  suite_config: simple-maccity-suite.yaml
  submit_only: true    # slurm: submit every job, write jobs.yaml, stop; `watch` evaluates
  ...
slurm: ...
concurrency:           # task-graph concurrency caps for `run` and `watch`
  local: 1             # max concurrent local/login-node workers (default 1)
  qos: {}              # optional per-QOS cap on concurrent Slurm jobs, e.g. {debug: 4}
sessions:              # one pytest session per entry, under runs/<run id>/sessions/<session>
  simple-maccity: {}   # the sections above as written
  gcafs-anthro:        # an overlay, one level deep: its suite, timeout cap, job geometry
    harness: {suite_config: gcafs-anthro-suite.yaml, run_timeout_s: 28800, env: {...}}
    slurm: {cpus: 1, srun_args: --cpu-bind=cores, extra_args: --mem=0}
```

**The module environment is four keys of an application section.**
`modulefile` names the module to load and switches the whole block on
(null: no modules at all). `modulepath` lists the directories to
`module use` first, in order: an absolute entry is used as written (a
spack-stack environment's `modules/Core`), a relative one is under the
harness checkout, and an empty list means the application's own
`<clone>/modulefiles`. `module_env` is exported before the load — what
the modulefile reads, such as a `<name>_ver` version pin. The build
stage and every driver job render the same block from them
(`CECE_MODULEFILE`, `CECE_MODULEPATH`, `CECE_MODULE_ENV` carry it to the
pytest session), so a job loads exactly what the build loaded. How the
block starts is a fact of the platform, not a key: `module purge` on
Ursa, `module reset` on Gaea (`gaea-c6`, `gaea-c7`; detected from the
login-node hostnames `gaea6N` / `gaea7N`), where a purge
strips the Cray programming environment. Two more keys shape the build
stage only: `toolchain_tools` (the commands `which` locates after the
load, so the log names the compilers the configure will see) and
`configure_gates` (extended regular expressions the configure log must
match before anything is built, after the adapter's own gates — the
claims of the environment, such as `Using system Kokkos`).

The build and test stages, and the test job, start by leaving the
harness's own Python environment: they take its `bin/` off `PATH` and
unset `VIRTUAL_ENV` and `CONDA_PREFIX`, which `uv run` and a conda shell
would otherwise pass on. A CMake project can read those variables (HELM's
AXIS library, inside CECE, puts either one first on `CMAKE_PREFIX_PATH`),
so without this the harness venv would be searched before the module
environment for every package. The source, data and harness stages keep
the venv: they run the harness itself.

The harness ships UFS platform modulefiles of its own under
`modulefiles/` (`modulefiles/ufs_ursa.oneapi.lua`, `ufs_ursa.gnu.lua`,
`ufs_gaeac6.oneapi.lua`, `ufs_gaeac7.oneapi.lua`, and the `ufs_common.lua`
they load): copies of
the ufs-weather-model files plus the Kokkos packages, for building an
application against a spack-stack environment the way the UFS does.
They carry no environment of their own — name it in the run config:

```yaml
    modulefile: ufs_ursa.oneapi
    modulepath:
      - modulefiles                              # this checkout's modulefiles/
      - /path/to/spack-stack/envs/<env>/modules/Core
    module_env: {kokkos_ver: 4.5.01}             # optional pins
```

(`ASSAY_SPACK_ENV_ROOT: /path/to/spack-stack/envs/<env>` in `module_env`
is the one-variable alternative to the second path: the modulefiles turn
it into the same `modules/Core` entry. An empty pin, `kokkos_ver: ''`, is
no pin — the way a file that `extends:` another clears one its base sets.)

**Where the build runs is a key too.** `build_node: login` (the default)
configures and builds where the CLI runs, with network access.
`build_node: compute` — slurm runtime only, and it needs the `slurm:`
section — renders the configure and the build into one Slurm batch job
(`02-build-<application>[-<toolchain>][-<build>].sbatch`, using the
section's account, QOS, partition and `extra_args`, one node with
`build_jobs` cores and `build_minutes` minutes) that loads the module
environment on the compute node itself: an offline compile probe, the
way a workflow that compiles on compute nodes must build. The adapter
turns off what would reach the network at configure time and says so in
the log; CECE configures with `-DCECE_BUILD_TESTING=OFF`, because its
test stack fetches GTest and RapidCheck. `tests.enabled: true` asks the
build stage for the application's own test stack: on the login node that
is the one configure as `cmake_args` and `targets` say; after a
compute-node probe it is a separate login-node finish node,
`02-build-finish-<application>[-<toolchain>][-<build>].sh`, that
re-configures the same build directory with the test stack back on,
re-checks the gates, and builds reusing the compute-built objects once
the compute build job succeeds. For CECE, `tests.enabled` requires
`-DCMAKE_BUILD_TYPE=Debug` and `-DENABLE_ESMF=ON` in `cmake_args` (a
validation error names the missing flag) — its unit tests are built
against a Debug build with ESMF; any other build keeps the tests off.
And whenever `-DENABLE_ESMF=ON` is among the `cmake_args`, the configure
log must show `CECE dependency ESMF: system`: the environment's ESMF,
never a fetched one. The build script's first line names the node
(`build node: login` or `build node: compute`).

**Command-line arguments are overrides on the file.** `--override`
(`-o`) takes `key:path=value` entries, repeatable and several per flag;
values are YAML scalars (`8`, `true`, `null`, `[-x, -k, base]`, or a
plain string), and pydantic validates the merged result exactly as it
validates the file, so a typo in a key path is the usual unknown-key
error. Precedence, highest first: `--override` entries in command-line
order, the named flags `--platform` and `--root-dir`, the file, then the
derived defaults (hostname detection; the harness checkout's parent as
the root).

```sh
uv run ufs-chem-assay run --config-file=config/ursa.yaml --application cece --dry-run   # render only
uv run ufs-chem-assay run --config-file=config/ursa.yaml --application cece             # clone, build,
                                                                                        #   data, harness
uv run ufs-chem-assay run --config-file=config/ursa.yaml --application cece --stage harness \
  --override harness:suite_config=exhaustive-maccity-run-only-suite.yaml harness:pytest_args='[-x]' \
             applications:cece:ref=develop slurm:qos=batch
uv run ufs-chem-assay run --config-file=config/ursa.yaml --application cece --session gcafs-anthro  # one session
uv run ufs-chem-assay run --config-file=config/local.yaml --application all --dry-run   # all configured apps
uv run ufs-chem-assay run --config-file=config/local.yaml --application "monetio cece" --dry-run
uv run ufs-chem-assay watch                                           # evaluate as jobs finish
```

Every invocation, dry runs included, is one graph run with its own id
(a ULID) and its own directory, `<root_dir>/runs/<run id>/`: everything
the run produces as evidence goes there and nowhere else, so runs on one
root never overwrite or mix with each other. The driver sessions it
starts write there too, each a new output root under
`<root_dir>/runs/<run id>/sessions/` (nothing is cleaned: each is new),
which its harness and resume nodes record in the graph; a `--stage
resume` rerun resumes the sessions the carried-over harness nodes
started, under their own runs, and is refused when no harness node ran
before it. It writes the effective
configuration — the file with every override merged in, as validated,
plus the `run_id` — to `<root_dir>/runs/<run id>/scripts/run-config.yaml`
beside the rendered scripts, and writes the persisted DAG task graph to
`<root_dir>/graph.json`, the pointer to the current run that `watch`,
`cancel`, `report` and `transfer` read, and to the run's own copy,
`<root_dir>/runs/<run id>/graph.json`; the
effective config re-runs the same configuration with no override list,
and it is the way to check that an override landed. Without `--dry-run`,
`run` starts the first ready wave of nodes within `concurrency.local`
(default `1`) and `concurrency.qos` and returns; `run --watch` (or a
separate `ufs-chem-assay watch`) drives the graph to completion.

**A run config may extend another, and select the run.** `extends:
config/gaea-c7.yaml` reads that file first (a relative path is the
harness checkout's) and merges this one over it — mappings key by key,
scalars and lists replacing; a base may extend another. A run config is
read as YAML 1.2, like an `--override` value: only `true` and `false` are
booleans, so an unquoted `on` or `no` is that word. A file that is
missing, is not YAML or is not a mapping is an error naming it. The `selected_*`
keys (`selected_applications`, `selected_stages`, `selected_toolchains`,
`selected_builds`) are the run's selection, each flag replacing only its
own key, so `--application` is optional when the file selects (none
anywhere: every application). `transfer:` names where `ufs-chem-assay
transfer` delivers the run's payload (`transfer.git.dir`: a directory in a
git checkout; `transfer.s3.enabled`: the output store). A personal file holds just those over the
shared template, gitignored as `config/*.local.yaml`:

```yaml
extends: config/gaea-c7.yaml
root_dir: /gpfs/f7/epic/proj-shared/<you>/sandbox/work-ufs-chem-assay
transfer:
  git:
    dir: ~/l/c7-epic-proj-shared/git/<your work repo>/transfer
selected_stages: [source, build, test]
```

The effective config is the merged result without `extends`, so passing
it back as `--config-file` reruns that root's run. `run --watch` drives
and watches the task graph to completion after starting the first wave,
and exits with watch's status; every `run` writes its transcript to
`<root_dir>/runs/<run id>/logs/assay-run.log`. The newest run is the last
directory under `runs/` (ULIDs sort by time), or the `run_id` in
`<root_dir>/graph.json`. Harness commands that a stage script calls
(`submit-tests`, `begin-tests`, `evaluate-tests`, `prepare-wm-rt`) carry `--run-id <run
id>`, so they read their own run's effective config even after a later
`run` has moved the pointer; typed by hand without it, they read the
current run's. A toolchain cannot be named `runs`.
`ufs-chem-assay transfer --config-file=<file> [--run GRAPH_RUN_ID] [--to KIND ...] [--name NAME] [--dry-run]`
zips one graph run — the current one, or the one `--run` names (a run
with `runs/<id>/graph.json` under the root) — into one payload,
`<name>.zip`, which unzips to `<name>/`, its paths those under the root:

- the run's directory, `runs/<graph run id>/` (its logs and transcript,
  rendered scripts, effective config, task-graph copy and test runs), but
  not its `sessions/` (session output goes to the output store with
  `upload-output`);
- what the run carried over from earlier runs: the log file of each
  node its graph carried over, at its own `runs/<earlier id>/logs/` path,
  and the test run directory of each carried-over test node (a
  `--stage build` rerun's test results are an earlier run's);
- each tested lane's tests root history (`benchmarks.csv`), each build's
  `CMakeCache.txt` under `cmake/`, and `report.txt`, the run's report
  (`report --run`) as the root gives it;
- `manifest.json`, the run's manifest, built from the same report: the
  graph run and root ids, platform, start (the ULID) and end (the last
  node to finish), whether the report found anything wrong, each node's
  stage, state and exit status (carried-over ones marked, with their run),
  each lane's test counts (passed, failed, skipped; a junit error counts
  as failed, as everywhere in the harness) and issue kinds, each driver
  session's counts and comparisons, and each weather-model test's
  comparison (identical or not, members compared and differing, and every
  distinct variable whose data differ in any member, counted from the
  test's `baseline-comparison.csv`, not the report's top few). It records
  nothing about when it was written and nothing from outside the run's
  files, so an unchanged run gets the same manifest.

Nothing else of another run goes in. The default name is
`assay-<platform>-<graph run id>`, e.g.
`assay-gaea-c7-01M9JBGXB0V7Q2H3R5T6W8Y9ZA` (the ULID carries the run's
start, so names sort by time and git and the store name a run alike);
`--name` takes any plain file name of letters, digits, `.`, `_` and `-`.
The payload goes to each destination the run config's `transfer:` section
configures (`--to` picks some of them), each with its own `max_mb` limit:

```yaml
transfer:
  git:
    dir: ~/transfers   # inside a git checkout; null (the default): not a destination
    max_mb: 25         # compressed MiB; null: no limit
  s3:
    enabled: false     # true: the output store (outputs.store, ASSAY_OUTPUT_STORE) is a destination
    max_mb: 1024       # compressed MiB; null: no limit
    profile: null      # AWS CLI named profile; null: AWS_PROFILE, else default
```

**Git** gets the slim zip, without weather-model bias plots (`wm-plots/`
anywhere). It runs `git pull --ff-only` in the transfer repo first, so a
repository that cannot be brought up to date gets no payload left in it,
refuses a name already there, then writes the zip and runs `add -f`,
`commit --only` (the zip alone, never anything else staged) and `push`;
a transfer directory that is not there, or no `git`, is that
destination's failure, and the others still get the payload.

**The output store** (`transfer.s3`; an `s3://bucket/prefix` or a local
directory, the same store `upload-output` uses) gets the run's complete
record: the same zip plus `wm-plots/`, at
`<store>/runs/<graph run id>/<name>.<digest>.zip`. Already compressed
members (PNG, GIF, JPEG, zip, gzip) are stored as they are and the rest
(logs above all) deflated, in both zips. The digest is 12 hex characters
of a SHA-256 over the paths, sizes and modification times of the zipped
files under `runs/` (the tests roots' histories and the CMake caches are
the root's, rewritten by later runs and rebuilds, so they do not count),
so the store itself says whether it holds a run's current files: one
`aws s3 ls --recursive` of `runs/<graph run id>/` before uploading, and a
key there with the digest means nothing is uploaded. A run whose files
changed (a later stage, a rerun's logs) gets a second zip beside the
first, which stays. What the runs on a root share goes as it is to
`<store>/roots/<root id>/`: `root.yaml` and each tests root's
`benchmarks.csv`, replaced there whole (a directory store's copies are
renamed into place), never deleted. Beside each run zip goes
its manifest, `runs/<graph run id>/<name>.<digest>.manifest.json`,
uncompressed: the zip's `manifest.json` plus what is known only once the
zip exists (the digest, the zip's key and size, and every member's path,
size and compressed size). It is uploaded just before its zip and only
with it, so an unchanged run uploads nothing and a stored zip always has
its manifest (zips stored before manifests existed have none).
`<root>/root.yaml` holds
the root's id (a ULID), platform, path and creation time, readable by
its owner only; the first `run` (or `transfer`) on a root writes it,
whole and linked into place, so commands starting at once agree on one
id, and each run's `graph.json` names the
root by its `root_id`. An S3 store is reached with one TCP connection
first (so a node without a route fails at once) and written with
`aws s3 sync` (AWS CLI v2 on `PATH`, credentials from the CLI's own chain
or `profile`); a dry run makes the same connection first and lists too,
so it needs a route and credentials. The harness
never deletes anything in the store, and nothing under the old
`s3://ufs-chem/assay-logs/`.

A destination that cannot be prepared is skipped and the others still get
the payload; a name already in git stops everything before the zip is
written. A payload over a destination's limit is not delivered there,
with its largest entries logged. `--dry-run` writes both zips in scratch,
lists what each would hold (a file only the store's gets is marked
`(output store only)`), and logs each destination's plan: for the store,
the digest, whether the store holds it, and the zip's size. The command
says what happened at each destination and exits nonzero unless every
selected one got the payload (one that already held it counts). The code
is the `src/transfer/` package (`config`, `payload`, `destinations`,
`git`, `s3`, `store`, `manifest`, `registry`, `fetch`, and `read` for
`report --transfer`).

`ufs-chem-assay fetch-transfer [RUN ... | --latest | --list] [--platform P] [--store STORE | --config-file FILE] [--dest DIR] [--unzip] [--force] [--dry-run]`
brings run zips back from the output store to read them
(`report --transfer`, the `read-assay-transfer` skill). It reads only
`<store>/runs/*/<name>.<digest>.zip` (not the session or comparison zips
deeper under a run), and of each run its newest zip: by graph run id or
payload name (with or without `.zip`), the newest run (`--latest`, of
`--platform` when given), or a listing of the runs, newest first by the
graph run id, that fetches no zip (`--list`): each line is the run's
newest zip and its manifest's one-line summary, e.g.
`report ok; nodes 4 passed; tests 40 passed, 2 skipped; wm 5 of 6 compared identical`,
or `no manifest` / `manifest unreadable: <why>` (not an error). Every
run's manifest comes in one download (one `aws s3 sync` of
`runs/*.manifest.json`), never a zip. The store is `--store`,
else `--config-file`'s `outputs.store` (and its `transfer.s3.profile`),
else `ASSAY_OUTPUT_STORE`. Each zip lands as `<dest>/<name>.zip`, the
digest dropped (default `--dest` the current directory; `.transfers/` in
the checkout is gitignored for this), downloaded into scratch beside it
and renamed, so an interrupted fetch leaves nothing that looks complete;
`--unzip` also extracts `<dest>/<name>/`, refusing any member outside it.
An existing zip or directory (a link, even a broken one, included) is
refused unless `--force`, which replaces it (a link is replaced, never
followed); a run the store
does not hold is an error that lists the newest runs there. `--dry-run`
finds each run's zip and writes nothing. Credentials are the AWS CLI's own
(`AWS_PROFILE=<profile>` for an SSO profile).
The tests roots and caches are found from the config: under each
toolchain's directory, or directly under the root without toolchains.
The daily loop on a
machine is in [ops/](ops/README.md).

Stages (`--stage`, repeatable): `source` (clone or fast-forward the
checkout), `build` (modules + cmake, or the application's container build
script locally), `test` (the application's own test suite against that
build, for applications with `tests.enabled`; below), `data`
(`ufs-chem-assay fetch` for the inputs each session's `suite_config`
selects, under that session's exports, plus the plots' map data, downloaded
into `data.cartopy_dir` — `<root_dir>/cartopy` unless named), `harness`
(the pytest session), and `resume` (the second half of a submit-only
session, below; rendered by default, executed only when named). Each renders to `<root_dir>/runs/<run id>/scripts/<NN>-<stage>-<application>.sh` —
`<NN>-<stage>-<application>-<session>.sh` for the harness and resume
stages of a named session, plus `00-modulefiles-<toolchain>.sh` once per
toolchain with `modulefiles_repo` and `02-build-finish-*` for a
compute-node build's login-node finish — and is tracked as a node in
`<root_dir>/graph.json`; logs land in `<root_dir>/runs/<run id>/logs/`,
a local stage's as `<node id>-<stamp>.log` (created exclusively: a node
started twice in one second gets `<node id>-<stamp>-2.log`, and so on; the
node's `log` names the one it wrote, and readers go by that, never by the
name), with its exit status in the sidecar `.<node id>.exit`. Each log's
first line says what wrote it — `# ufs-chem-assay run:
04-test-cece-oneapi.sh (run <ULID>, harness <version> <commit>, started
<time>)`, or `watch` for a node started during watch — and every harness
log line names its command in brackets (`INFO ufs-chem-assay.cli
[watch]: ...`, `ufs-chem-assay.apptests [submit-tests]: ...` inside a
test stage, `[pytest]` for the pytest session), so a captured `run ...
&& watch ...` reads apart. A run config naming several applications is a
comprehensive run: the DAG connects each application's own stages
independently, and the harness stage runs one pytest session per
application, each under `runs/<run id>/sessions/<application>`; `--application
NAME` (repeatable) narrows such a run.

**The application's own tests.** `tests.enabled: true` on an application
section gives it a `test` stage: its own test suite — `ctest` for CECE,
all 577 of its tests — run against the build the build stage left. The
stage only runs tests: a guard fails it when the test stack is not there,
and nothing in it compiles. Where they run follows the runtime. Under
**slurm** they are one job, rendered beside the stage script as
`04-test-<application>.sbatch` so a dry run shows all of it: the
`slurm:` section's account, QOS, partition and `extra_args`, one node
with `tests.ntasks` tasks of `tests.cpus` cores for `tests.minutes`, the
application's module block, the `tests.env` exports, then `ctest`
**directly on the node, not behind `srun`** — ctest is the launcher, and
each MPI test starts its own ranks — writing a junit report, bracketed
by `tic`/`toc` and followed by `report-mem` like a driver job. The stage
script submits it with `ufs-chem-assay submit-tests` and returns at once:
nothing waits on the queue, and the data and harness stages go on while
the tests run.

**Each test run has its own directory**, under the graph run that
started it:
`<root_dir>/runs/<graph run id>/tests/[<toolchain>/]<application>[/<build>]/<test run id>/`.
It holds the test ledger `tests.yaml` (the job, who submitted it, what
build it ran against, the graph run, and later the verdict), the
output and junit report (`tests-<job id>.out` and `.xml` for a Slurm
job, `tests.out` and `tests.xml` for a run in place) and the run's own
benchmark row (`benchmark.csv`). A new run never overwrites an earlier
one. The tests root `<root_dir>[/<toolchain>]/tests/<application>[/<build>]`
keeps the history of every run's rows, `benchmarks.csv`. The graph's
test node names the run its latest start made (`test_run_id` in
`graph.json`); `watch`, `report`, `evaluate-tests` and `transfer` find
the run from it, a test node carried over from an earlier graph run
included.

`submit-tests` mints the test run id, submits the job with its output
in the run's directory and the id exported to it (`ASSAY_TEST_RUN_ID`,
with `ASSAY_GRAPH_RUN_ID`), writes the ledger, refuses a second
submission while the lane's latest run is queued (`--resubmit` cancels
and submits again), and evaluates a finished run nobody evaluated before
starting the next. Under **native** and **docker** the stage first calls
`ufs-chem-assay begin-tests`, which starts the test run (the scheduler
has minted its id and exported it; by hand a new one is minted and
named on the graph's test node) and prints its directory. The stage
then runs the command in place — behind `harness.launcher` natively, in
the application's image under docker (the lane's directory mounted at
`/assay-tests`) — tees it to the run's `tests.out`, then calls
`ufs-chem-assay evaluate-tests --test-run-id <id>` and exits with the
tests' status. By hand, `evaluate-tests` without `--test-run-id`
evaluates the run the lane's test node names. `tests.labels`, `tests.filter` and
`tests.parallel` are `ctest -L` (a regex over the tests' labels, e.g.
`'^(ci|c96)$'`), `ctest -R` and `ctest -j`. For CECE the tests need a Debug build with
ESMF and `all` among the targets (above); `config/ursa.yaml` ships with
them off.

`ufs-chem-assay watch` covers the test job with the sessions' jobs in
one `squeue` per tick, and evaluates it in-process when it has left the
queue (there is no resume script): Slurm's accounting, the junit counts,
one line — `tests cece: evaluated (exit 0), 577 passed / 0 failed / 0
skipped` — and its verdict in `watch`'s exit status. `watch --only tests`
(or `--only sessions`) watches one kind; after a run of the source,
build and test stages alone it is the form to use, since no session was
submitted. `evaluate-tests` is the same evaluation by hand. `report`
adds one line per test run, under it the skipped tests by name
(`skipped (2): <name>, <name>`, on a green run too: a new skip is
otherwise only a count that moved), and, for a run that failed, one
issue: `tests-failed` with the failed tests' names (up to `--tail`), why
each one failed, and the tail of the output, or `tests-job-failed` when
the job died without a failed test to name (a time limit, no junit
report). The why is the test's own junit record: its failure message
(ctest writes only the word `Failed`, which is left out) and its
captured output, whole when it is `--tail` lines or fewer and otherwise
cut to the lines that look like a reason (`error`, `fatal`, `exceeds`,
`srun:`, ...), each with the line after it, or to its last lines:

```
  [tests-failed] 1 of 371 tests failed  job 269256925 FAILED exit 8
    failed (1): log_cece_met_catchem
      log_cece_met_catchem:
        | CMake Error at .../tests/log_check.cmake:99 (message):
        | log_check: value 1639284 exceeds 1200000: below 1200000 cece_met_catchem:
        | memory per PET max virt [0-9]+ KB phys ([0-9]+) KB \(at end\)
    .out tail (15):
```

`tests.capture` is a list of regular expressions for what a test prints
about what it measured: at the evaluation every line of any test's
output that one of them is found in is kept in the test ledger
(`tests.yaml`, `captured:`, at most 200 lines), and `report` shows them
under the run. A passing test's output is otherwise only in its junit
record (ctest keeps about a kilobyte of it), so without the key a number
a passing check printed has to be dug out of the report by hand:

```
tests ufs-chem-coupling-protos/oneapi  run 01M8...  evaluated (exit 0)  375 passed / 0 failed / 0 skipped  424 s
  captured (2):
    log_cece_met_catchem: -- log_check: below 2000000: largest value 839160 in 6 match(es)
    log_cece_met_catchem_realistic: -- log_check: below 2000000: largest value 961832 in 6 match(es)
  earlier runs on this root: 3, the last one job 269257267 exit 8, 370 of 371 passed (failed: log_cece_met_catchem), evaluated 2026-12-01 19:40 UTC
```

The last line is there whenever the tests root's `benchmarks.csv` holds
an evaluated run other than this one: the root was not fresh, so
whatever an earlier run left in the checkout and the build tree (run
directories, logs a program appends to) was there for this one too.

`cancel --test-run
<root_dir>/runs/<graph run id>/tests/<application>/<test run id>` scancels
a queued test job.

An application whose test command runs more than one test runner writes
one junit report per runner, the further ones beside the first as
`tests-<job id>.<part>.xml` (the adapter's test plan names the parts;
`tests.yaml` records them as `junit_parts`). The counts, `ctest_s` and
the failed tests' names are then those of all the reports together. A
report that is declared and missing leaves the run without counts,
exactly as a missing or unreadable single report does: the reports
that are there do not speak for a runner that never finished.

**Task graph and stage outcomes (`graph.json`).** `run` writes the full
DAG of rendered scripts and dependencies to `<root_dir>/graph.json`:
every node's script (and `.sbatch` attachment when it is a Slurm build
or test job), its stage, application, toolchain, build variant, session,
dependencies (`needs`), execution kind (`local` or `slurm`), state
(`pending` / `running` / `passed` / `failed` / `blocked`), exit status,
Slurm job id, timestamps, log under `<root_dir>/runs/<run id>/logs/`, and the
upstream failure that blocked it (`blocked_by`). A dry run writes
`graph.json` with `dry_run: true` and every node `pending`, starting
nothing. `run` and `watch` update `graph.json` atomically on every tick,
together with the run's own copy, and `report` reads it:

- a line per selected modulefiles, source, build, build-finish and data
  node (`build catchem/oneapi/musica  failed (exit 2)  2026-11-20 16:43
  UTC  02-build-catchem-oneapi-musica.sh`), with a `stage-failed` issue
  (the log's last `--tail` lines and its path) or a `stage-blocked` one
  (naming the upstream failure that blocked it). `--only` does not hide
  these lines: sessions and test runs both stand on the builds;
- a test run with no record names the node that kept it from running
  (`no test run: 02-build-catchem-oneapi-musica.sh failed (exit 2)`);
- a test run older than its variant's latest build, or not the one a
  later failed test stage names (`test_run_id` on its graph node; by time
  only when that node started no test run), gets a `tests-stale` issue:
  the result shown is not the current build's. The test node's own run is
  never stale, whatever the clocks say;
- a weather-model run's per-test comparison against `rt.sh`'s baseline
  directory (see `ufs-weather-model` below), with a `tests-parity` issue
  when the harness's comparison and `rt.sh` disagree on a member.

A failed, blocked or still-unfinished stage, a stale result and a parity
disagreement make the report's exit 1. `ufs-chem-assay cancel --root-dir <root_dir>` cancels
every live Slurm job and same-host local worker tracked in
`<root_dir>/graph.json` (`--dry-run` lists them without cancelling).

**Applications that are built and tested, never swept.** Four registered
applications have no driver, so no suite and no pytest session: a run
gives them the stages they take part in and skips the rest, saying so
(`catchem takes no part in the data, harness, resume stage(s)`), and
anything driver-shaped that names one — a suite file, `pytest
--application`, `fetch` — is refused (`catchem has no driver suite: it
takes part in the source, build and test stages only`). None of them
builds under the docker runtime.

- `catchem` (source, build, test): CATChem cloned with its submodules
  (a guard requires MUSICA's), configured with `cmake_args` — by default
  `-DCMAKE_BUILD_TYPE=Debug -DCATCHEM_ENABLE_KOKKOS=ON
  -DCATCHEM_BUILD_MUSICA=ON -DCATCHEM_BUILD_NUOPC=ON` — and built
  (`targets`, default `all`). Kokkos is always on (a build without
  `-DCATCHEM_ENABLE_KOKKOS=ON` is refused), and the configure log must
  show `Using system Kokkos`: the module environment's, never a fetched
  one. MUSICA fetches its dependencies at configure time, so a build
  with `-DCATCHEM_BUILD_MUSICA=ON` and `build_node: compute` is refused;
  with MUSICA off nothing is fetched, and a compute-node build is the
  whole build, its tests included. A compute-node build and a MUSICA
  build are two build variants (below). With
  `-DCATCHEM_USE_SYSTEM_YAML_CPP=ON` the build also checks, after each
  configure, that CATChem took an installed yaml-cpp: its fallback line
  (`yaml-cpp not found on system, using internal version`) must be
  absent and `yaml-cpp_DIR` in `CMakeCache.txt` found, and the log
  prints it. Its tests are `ctest`, one single-rank job; `tests.enabled`
  requires the Debug build and `all` among the targets.
- `kokkos-smoke` (build, test): a small CMake project shipped with the
  harness that requires the module environment's Kokkos and
  kokkos-kernels with no fallback, builds one executable (a
  `parallel_for` and a BLAS `axpby`), and runs it — the direct check that
  an environment provides the two packages. Its section needs no
  `git_url` or `ref`; `modulepath` defaults to the harness's own
  `modulefiles/`; the build is under `<root_dir>/kokkos-smoke/build`. The
  configure log must show both packages found. The test is the
  executable itself: it writes no junit report, so the run counts as one
  test, passed when its output holds `SMOKE TEST PASSED`.
- `ufs-chem-coupling-protos` (source, build, test): the coupling
  prototypes ([ufs-chem-coupling-protos](https://github.com/benkozi/ufs-chem-coupling-protos):
  CECE, an analytic MET and CATChem under one NUOPC driver), with the
  CECE and CATChem its submodules pin. The prototypes link both models
  from build trees, and their repository builds those itself: the build
  stage is one configure and one build of its superbuild
  (`superbuild/CMakeLists.txt` there; `cmake_args` are the superbuild's
  and are forwarded to all three projects, `targets` default `all`).
  The two models are therefore always built inside the prototypes' own
  checkout (`<checkout>/build/cece`, `<checkout>/build/catchem`),
  never taken from the `cece` or `catchem` applications: a `-DCECE_ROOT`
  or `-DCATCHEM_ROOT` in `cmake_args` is refused, the script unsets
  both in the environment, and the prototypes' configure log must name
  the two trees. Before anything is built, each submodule checkout must
  be at the commit the prototypes record for it (the stage stops with
  both commits otherwise). The gates follow the build, because the
  three sub-configures run inside it: `CECE dependency ESMF: system`,
  `Using system Kokkos`, CATChem's installed-yaml-cpp check, and the
  section's `configure_gates`, matched over the three logs
  (`<checkout>/build/logs/<project>-configure.log`). Nothing is fetched
  at configure or build time, so `build_node: compute` builds
  everything in one `sbatch` compute job. The source stage does more than
  clone: it also runs `uv sync --frozen` in the checkout, fetches the
  FV3 fix files of the prototypes' four mock-data fixtures
  (`make_mock_data ... --fetch-only`) and copies the three files the
  Python suite's fixture wants, because the test job has no network.
  Its tests are both of the repository's suites in one job: `pytest
  tools/tests` (with its coverage gate), then `ctest` over
  `build/protos` with `tests.labels`, `tests.filter` and
  `tests.parallel`; both run whatever the first says. The two junit
  reports are counted together (`tests-<job id>.xml` and
  `tests-<job id>.pytest.xml`). `tests.ntasks` is the largest rank
  count of an MPI test (24 for the `c96` label), `tests.cpus` 1. An
  argument for the prototypes' own configure travels through the
  superbuild as `-DPROTOS_CMAKE_ARGS=<argument>` in `cmake_args`;
  `config/gaea-c7.yaml` raises the prototypes' memory-per-PET ceilings
  that way (`-DPROTOS_MEMORY_CEILING_HEADROOM_KB=800000`: 2.0 GB where
  the prototypes' image holds 1.2 GB), because rank 0 holds 0.8 GB more
  than the other ranks on some C7 runs.
- `ufs-weather-model` (source, test): builds and runs configured UFS Weather
  Model regression test targets (default `targets: [catchem_control]`) via the
  checkout's own `tests/rt.sh`. The `source` stage clones recursively, verifies
  each submodule in `required_submodules` (checkout-relative paths, each with
  a `CMakeLists.txt`; default `[CECE, CATChem]`, `[]` for none, a path
  outside the checkout refused), and runs `CECE/scripts/fetch_deps.sh` and
  `CATChem/util/fetch_deps.sh` when `fetch_deps: true`, each only for a
  listed submodule. A baseline from upstream develop with CATChem develop
  and no CECE sets `required_submodules: [CATChem]`
  (`--override 'applications:ufs-weather-model:required_submodules=["CATChem"]'`). The `test` stage runs
  `tests/rt.sh -k` as a self-scheduled `local` node in `graph.json` (using
  `ufs-chem-assay prepare-wm-rt` to generate the test run's `rt.conf` and
  `wm-run-env.yaml` in its directory
  and temporary untracked `tests/tests/__assay_*` wrappers for `test_vars`
  overrides such as `THRD`), evaluates `RegressionTests_<platform>.log` and
  `sacct` (routing Gaea C7 compile/test jobs to `-M es` and `-M c7`) into
  standard `tests.xml`, `tests.yaml` and `benchmark.csv` in the test run's
  directory (and a row in the tests root's `benchmarks.csv`), and stages curated
  text artifacts under the test run's `wm-artifacts/` for `ufs-chem-assay
  transfer`. Every file of a weather-model test run (`rt.conf`,
  `wm-run-env.yaml`, `wm-rundir.txt`, `tests.out`, `wm-artifacts/`,
  `wm-plots/`) is in its own directory under its graph run, so a later
  run never replaces an earlier one's. Supports sweepable variants via `builds:` (`compile_args`,
  `test_vars`, `test_env`, `keep_rundir` / `-k`, `create_baseline` / `-c`,
  `compare_new_baseline` / `-m`, `skip_baseline` / `-w`, `compile_only` / `-o`,
  `rt_args`),
  chained sequentially in `graph.json`. Shipped configs:
  `config/ursa-wm-rt.yaml` and `config/gaea-c7-wm-rt.yaml` (see
  `docs/wm-runbook.md`). The `comparison:` block (`enabled`, `atol` /
  `rtol`, `baseline_dir`, `against_staged_when_creating`,
  `report_top_variables`, `plot`, `plot_atol` / `plot_rtol`,
  `plot_scale` / `plot_decades`, `plot_max_variables`) configures the harness's own
  comparison of kept run directories against the baseline directory
  `rt.sh` used, beside `rt.sh`'s verdict and never changing it. That directory
  comes from `rt.sh`'s `baseline dir = ` log line
  (`applications/ufs_weather_model/baseline.py`: kinds `rtpwd`,
  `new_baseline`, and `override` for `baseline_dir`, a root laid out like
  `RTPWD`), and the members and nccmp rules from the test's own file read
  statically (`LIST_FILES`, `CNTL_DIR`, `CMP_DATAONLY`, `nccmp_exclude`,
  `nccmp_exclude_attr`; a `source tests/<name>` is followed, `test_vars`
  apply last, and a value that needs the shell is refused, as is one of
  those set inside an `if`, `case`, loop or function, whose value
  depends on the shell; a backslash-newline joins with nothing, as in
  bash).
  `evaluate-tests` compares each test with a kept run directory
  (`keep_rundir`, not `skip_baseline`, `compile_only` or `create_baseline`
  without `against_staged_when_creating`) and writes
  `wm-artifacts/<test>/baseline-comparison.csv` (one row per member and
  variable, `rt.sh`'s own per-member verdict from its `rt_` log beside the
  harness's, a `parity` column), `metadata-changes.csv` (format,
  dimensions, dtype and attribute changes, which `rt.sh` does not judge)
  and `nccmp/<member>_nccmp.log` (`rt.sh`'s own, `RESTART/` kept), and a
  `tests_comparison` entry per test in `wm-summary.yaml`. A skipped or
  failed comparison is recorded with its reason and never changes the
  exit status. `report` prints per test the baseline directory and its
  kind, the differing members with their largest differences, the
  metadata changes, and a skip or error with its reason; a member where
  the harness and `rt.sh` disagree is a `tests-parity` issue. With
  `comparison.plot: differing`, each differing variable over
  `plot_atol + plot_rtol * baseline_abs_max` (at most `plot_max_variables`,
  20 by default, per member, largest difference first) gets a bias map in
  `<test run dir>/wm-plots/<test>/<member, / as __>__<variable>.png`: the
  first time and lowest model level, on `lon`/`lat` for write-component
  files and on the index axes for restart tiles; anything else is logged
  and skipped. The color scale is symmetric at the exact max |difference|,
  never clipped: `plot_scale: symlog` (the default) with a linear core
  `plot_decades` (4) below it, so a few hotspot cells do not wash out the
  rest of the map, or `linear`. The CSV's `plotted` column marks them. `wm-plots/` is never
  part of the git `transfer` payload; the output store's run zip has it,
  with every compared test's CSVs and `nccmp` logs
  (`fetch-transfer <graph run id>`). There is no separate comparison
  upload: `comparison.upload_evaluation` and its `comparison.zip` were
  removed once the run zip held all of it, and a config that still sets
  the key is refused. Zips it put in the store stay there.
  `transfer.git.max_mb` (default `25.0` MiB,
  `null` disables) guards `ufs-chem-assay transfer` against oversized payloads
  before anything is committed or pushed to the transfer git repository.
- `wm-tree` (build): CECE and CATChem as subdirectories of one CMake
  project, the way the weather model adds its components: one Kokkos,
  one set of target names, one FetchContent cache. The project ships
  with the harness (`src/applications/wm_tree/cmake/CMakeLists.txt`):
  it does what the weather model's top level does before its component
  blocks (MPI, NetCDF, a static ESMF found through `$ESMF_ROOT/cmake`
  or `$esmf_ROOT/cmake`), sets what the weather model's CATChem block
  sets and what a CECE block will have to (the NUOPC caps on, both test
  stacks off), and adds the two checkouts. It clones and fetches
  nothing: the checkouts are the `cece` and `catchem` applications'
  own (`clone_dir` and the toolchain's directory included), so a config
  with a `wm-tree` section must have those two sections, and their
  source stages must have run. Its section needs no `git_url` or `ref`.
  `order` is the order of the two `add_subdirectory` calls (default
  `[cece, catchem]`; the first model added decides which Kokkos and
  which yaml-cpp target both use). `cmake_args` (default
  `-DCMAKE_BUILD_TYPE=Release`) follow the adapter's own
  `-DCECE_DIR`, `-DCATCHEM_DIR` and `-DWM_TREE_ORDER`, and are where
  `-DCATCHEM_ENABLE_KOKKOS=ON -DCATCHEM_BUILD_MUSICA=ON` go. Before the
  configure the stage requires both checkouts and, when both models
  have a `deps/manifest.txt` (`fetch_deps`), that their `kokkos` rows
  name one commit, since one tree builds one Kokkos. Every configure
  states `-DFETCHCONTENT_FULLY_DISCONNECTED`, `=ON` under `build_node:
  compute`, where the build is the whole build. It has no gates of its
  own (`configure_gates` are the run config's) and no tests
  (`tests.enabled` is refused): its result is the build stage's. What
  it does not do: apply the weather model's compiler flags
  (`cmake/<suite>.cmake` there, `-real-size 64` among them), link an
  executable that holds both models, or run anything.

```yaml
applications:
  cece: {...}
  catchem:
    git_url: git@github.com:ufs-community/CATChem.git
    ref: develop
    modulefile: ufs_ursa.oneapi
    modulepath: [modulefiles, /path/to/spack-stack/envs/<env>/modules/Core]
    tests: {enabled: true}
  kokkos-smoke:
    modulefile: ufs_ursa.oneapi
    modulepath: [modulefiles, /path/to/spack-stack/envs/<env>/modules/Core]
    tests: {enabled: true}
```

`--application all` on such a config clones, builds and tests all three
and runs the data and harness stages for `cece` alone.

**Building against fetched sources (`fetch_deps`).** For a module
environment that lacks the packages a model would otherwise find
(Kokkos, kokkos-kernels and ArborX for CECE; Kokkos for CATChem, whose
MUSICA build downloads four more sources in any case), `cece` and
`catchem` take one more key:

```yaml
applications:
  cece:
    fetch_deps: true     # CECE's scripts/fetch_deps.sh
    build_node: compute
  catchem:
    fetch_deps: true     # CATChem's util/fetch_deps.sh
    build_node: compute  # with -DCATCHEM_BUILD_MUSICA=ON too
```

The source stage then runs the model's own fetch script after the clone
and prints `<checkout>/deps/manifest.txt` (each source's repository,
ref and commit) into the stage log; a checkout from before the script
fails there and names the file. The build passes nothing that points at
the sources: each model's `CMakeLists.txt` reads its own `deps/`, which
is how a host model that adds it as a subdirectory will build it. What
the key adds to a build:

- a configure gate on the line that says the configure read `deps/`
  (`CECE dependency fetched sources:`; for CATChem `Using fetched
  dependency sources`, and `fetching and building Kokkos` in place of
  `Using system Kokkos`). A `fetch_deps` build on a machine whose
  environment does have Kokkos fails CATChem's second gate: the key is
  out of date there.
- `-DFETCHCONTENT_FULLY_DISCONNECTED=ON` on a compute-node configure, so
  a source the script did not bring stops the configure at once; `=OFF`
  on a login-node configure and on CECE's login-node finish, which
  still fetches GTest and RapidCheck.
- for CATChem, a MUSICA build on a compute node, refused without the
  key: with the five sources on disk it is the whole build, tests
  included.

Which package came from where is the run config's to state, in
`configure_gates` (`CECE dependency Kokkos: FetchContent`). The key is
for native builds; `cece` refuses it under the docker runtime. No other
application has it.

**Toolchains.** `toolchains:` is a map of toolchain name → a compiler
suite: everything that must change together when the compiler does, so
no application can pair one suite's modulefile with another's flags.

```yaml
toolchains:
  oneapi:
    modulefile: ufs_ursa.oneapi
    modulepath: [modulefiles, /path/to/envs/<oneapi env>/modules/Core]
    module_env: {}                    # exported before the load: version pins
    toolchain_tools: [mpiicx, mpiicpx, mpiifx, cmake, ctest]
    cmake_args: [-DCMAKE_CXX_FLAGS=-fp-model=precise]
    mpi_launcher: mpiexec             # mpiexec (FindMPI's default) | srun
    tests_env: {I_MPI_HYDRA_BOOTSTRAP: fork}
    configure_gates: []               # added to every application's: see below
  gnu:
    modulefile: ufs_ursa.gnu
    modulepath: [modulefiles, /path/to/envs/<gcc env>/modules/Core]
    toolchain_tools: [mpicc, mpic++, mpifort, cmake, ctest]
    mpi_launcher: srun
    tests_env: {OMPI_MCA_plm: isolated}
```

A toolchain is overlaid on every application section: its module
environment (`modulefile`, `modulepath`, `module_env`,
`toolchain_tools`) replaces the section's whole — and under a
`toolchains:` map a section may not set those keys itself, nor
`clone_dir`; its `cmake_args` are appended to the application's own; its
`configure_gates` are added to them, so a toolchain gate must be a line
every application's configure prints (a gate only one application can
pass, such as CECE's ArborX line, goes on that application's section);
its `tests_env` is merged over `tests.env`. `mpi_launcher: srun` adds `-DMPIEXEC_EXECUTABLE` (the path
of `srun`), `-DMPIEXEC_NUMPROC_FLAG=-n` and, when `mpiexec_preflags` is
set, `-DMPIEXEC_PREFLAGS` to every CMake configure, so each MPI test is
its own Slurm step; `mpiexec` leaves CMake's default. A section's rules
are checked as each toolchain builds it (a flag CECE's tests require
may be the toolchain's).

A toolchain can take its modulefile from a repository instead of from a
directory that is already on disk:

```yaml
toolchains:
  oneapi:
    modulefile: ufs_ursa.oneapi
    modulefiles_repo:
      git_url: https://github.com/ufs-community/ufs-weather-model.git
      ref: develop         # a branch, a tag or a full commit id
      subdir: modulefiles  # the default
    modulepath: []         # this file names its own stack root
```

For a toolchain with `modulefiles_repo`, `run` renders a single
per-toolchain `00-modulefiles-<toolchain>.sh` node that brings a sparse,
shallow checkout of that one directory to `ref`, under
`<root_dir>/<toolchain>/<the repository's name>` (here
`.../oneapi/ufs-weather-model`), and prints the commit
(`modulefiles: <commit> <date> <subject>`), so each run records which
commit its environment came from; that node runs once per toolchain as
an upstream dependency of the toolchain's source/build/test nodes. A
branch is followed: the checkout is fetched on every run that selects
`source`, whatever `update_source` says. A changed `git_url` is followed
as well: a fork has the repository's name and so the same checkout, and
its remote is set to `git_url` before each fetch. The node fails when
`<subdir>/<modulefile>.lua` is not there. The build stage and the test
job `module use` the fetched directory after the toolchain's
`modulepath` entries. `module use` prepends, so the fetched directory is
the first Lmod searches: its file wins over one of the same name
elsewhere (the harness's own `modulefiles/` has a `ufs_ursa.oneapi.lua`
and a `ufs_common.lua`), and so do the files it loads by name. A build
or test stage run without the source stage uses the checkout as it is;
without one, `module load` fails with Lmod's own message. A repository
whose name is an application's checkout directory is refused.

`--toolchain NAME` (several, or `all`) selects what a `run` builds; it
is required when the config names more than one. Each toolchain is its
own build: its checkouts, build directories and tests roots are under
`<root_dir>/<toolchain>/`, its scripts are
`<NN>-<stage>-<application>-<toolchain>[-<session>].sh`, and its session
output roots gain a `/<toolchain>` segment, so two toolchains never
share anything but the harness checkout, the run directory and the uv
cache. With several selected, every script of every toolchain is
rendered into `<root_dir>/graph.json` up front; toolchains share zero
edges, so their independent branches advance concurrently up to
`concurrency.local` (default `1`) and `concurrency.qos`. A failed node
blocks only what depends on it within its toolchain: a failed
`00-modulefiles-*` node blocks that toolchain; a failed source node
blocks the rest of its application; a failed compute build blocks its
`02-build-finish-*` node, its variant's tests, and (without variants)
its data stage and sessions; a failed data stage blocks every session;
a session's failed harness stage blocks that session's resume. A failed
test or resume stage blocks nothing: no session depends on the
application's own tests, or on another session. Every other application,
variant and toolchain runs on, and blocked nodes are marked `blocked`
with the failure that blocked them:

```sh
uv run ufs-chem-assay run --config-file=<config> --application all --toolchain all \
    --stage source --stage build --stage test
uv run ufs-chem-assay watch --only tests      # every toolchain the run selected
uv run ufs-chem-assay report --only tests --toolchain gnu
```

The effective config stays one file — the config as loaded, plus
`selected_toolchains` (and `selected_applications`, `selected_stages`, `selected_builds`) — and `watch` and `report` cover the toolchains
the last `run` selected (`--toolchain` narrows them), labelling each
session and test run with its toolchain (`gnu/simple-maccity`, `tests
cece/gnu`). Without a `toolchains:` map nothing changes: one unnamed
build, the module keys on the application section, today's paths.
`config/ursa-kokkos.yaml` is the shipped use of all of this: the
`oneapi` and `gnu` toolchains on Ursa, the three applications built as
the offline compile probe and tested, the driver sessions left to be
asked for.

`config/ursa-wm.yaml` is the same two toolchains on Ursa against
another environment: the one the UFS weather model builds in. Each
toolchain's modulefile is the weather model's own (`ufs_ursa.oneapi`,
`ufs_ursa.gnu`), fetched from `ufs-community/ufs-weather-model` at
`develop` (`modulefiles_repo`, with an empty `modulepath`), so nothing
of this checkout's `modulefiles/` is used. That environment (spack-stack
2.1.1) has no Kokkos, kokkos-kernels, ArborX or yaml-cpp, so the `cece`
and `catchem` sections each name one commit, in full, that has the
model's fetch script, and set `fetch_deps: true`; CECE's
`configure_gates` require that Kokkos was built in tree
(`CECE dependency Kokkos: FetchContent`) and that yaml-cpp is CECE's own
submodule, which is the premise of the file and the sign that it is no
longer needed once a gate fails. CATChem is one build there, not two
variants: with `fetch_deps` its MUSICA build runs on a compute node. A
third section, `wm-tree`, builds both models in one CMake tree in a
Release build, and is run by name after the other two:

```sh
uv run ufs-chem-assay run --config-file=config/ursa-wm.yaml --application "cece catchem" \
  --toolchain all --stage source --stage build --stage test
uv run ufs-chem-assay watch --only tests
uv run ufs-chem-assay report --only tests
uv run ufs-chem-assay run --config-file=config/ursa-wm.yaml --application wm-tree --toolchain all --stage build
```

[docs/wm-runbook.md](docs/wm-runbook.md) has the checks to make on Ursa
before the first run, what each gate says, and how to read a `wm-tree`
failure.

`config/gaea-c7.yaml` is the same idea on Gaea C7, for what has been
built and tested there: one toolchain (`oneapi`: Intel's `icx` / `icpx` /
`ifx` with cray-mpich, `mpi_launcher: srun`), CECE, CATChem and the
coupling prototypes, against the
spack-stack 2.2.0 environment through `modulefiles/ufs_gaeac7.oneapi.lua`.
Three things in it are particular to the machine. `module_env` pins
`esmf_ver` and `mapl_ver`, because the environment's default ESMF is a
later beta than the one its MAPL is built against. `slurm.extra_args` is
`--clusters=c7`, which reaches the compute build jobs as well as the
test job. And CECE takes everything from the environment: Kokkos,
kokkos-kernels and ArborX, and yaml-cpp (the modulefile loads `yaml-cpp`,
a local addition), each held by a gate (`CECE dependency Kokkos: system`,
`CECE dependency yaml-cpp: system`, the ArborX line). So the build is the
offline compile probe, as on Ursa: `build_node: compute`, with
`--override applications:cece:build_node=login` to build on the login
node alone. CATChem is two build variants of one checkout (`compute`,
MUSICA off, built whole on a compute node; `musica`, on the login node),
both with `-DCATCHEM_USE_SYSTEM_YAML_CPP=ON`, so they take the
environment's yaml-cpp and the build checks that they did. The Kokkos
smoke project is not in the template. CECE's test job exports
`PIP_NO_INDEX=1`, which stops the pip fixtures of CECE's Python tests
from retrying an index a compute node cannot reach; CATChem's tests reach
no network. `ufs-chem-coupling-protos` comes last in the file, after the
two models: the prototypes' superbuild on a compute node
(`build_minutes: 30`, one `sbatch` compute job for all three builds), gated on the same environment packages as CECE,
and a 24-task test job that runs the Python suite and the CTest tests
labelled `ci` and `c96` (`tests.labels: '^(ci|c96)$'`; null would add the
`wm`, `probe`, `profile` and `local` labels). Its `tests.capture` keeps
what the prototypes' memory-per-PET checks measured (`log_check: below`).

```bash
ufs-chem-assay run --config-file=config/gaea-c7.yaml --application cece \
  --stage source --stage build --stage test
ufs-chem-assay watch --only tests
```

**Build variants.** `applications.<name>.builds:` is a map of variant
name → an overlay on that application's section: several builds of one
checkout with different options, each with its own build directory,
tests root and scripts. A variant may set `cmake_args`, `build_jobs`,
`targets` and `tests` (each replacing the section's whole),
`configure_gates` (added to the section's), `build_node` and
`build_minutes`; the checkout keys and, under `toolchains:`, the module
keys stay the section's and the toolchain's. The variant is overlaid on
the section as written, then the toolchain on top, so a toolchain's
configure arguments still come last.

```yaml
applications:
  catchem:
    builds:
      compute:   # MUSICA off: nothing to fetch, so the whole build runs on a compute node
        cmake_args: [-DCMAKE_BUILD_TYPE=Debug, -DCATCHEM_ENABLE_KOKKOS=ON, -DCATCHEM_BUILD_MUSICA=OFF]
        build_node: compute
      musica:    # MUSICA fetches at configure time: the login node
        cmake_args: [-DCMAKE_BUILD_TYPE=Debug, -DCATCHEM_ENABLE_KOKKOS=ON, -DCATCHEM_BUILD_MUSICA=ON]
        build_node: login
```

| | No `builds:` | Variant `<v>` |
|---|---|---|
| Build directory | `<checkout>/build` | `<checkout>/build-<v>` |
| Tests root (`benchmarks.csv`) | `<root>[/<toolchain>]/tests/<app>` | `<root>[/<toolchain>]/tests/<app>/<v>` |
| Test runs | `<root>/runs/<id>/tests/[<toolchain>/]<app>/<test run>` | `<root>/runs/<id>/tests/[<toolchain>/]<app>/<v>/<test run>` |
| Build and test scripts | `02-build-<app>[-<toolchain>].sh` | `02-build-<app>[-<toolchain>]-<v>.sh`, the same for `04-test-…` |
| Labels | `tests <app>[/<toolchain>]` | `tests <app>[/<toolchain>]/<v>` |

The source stage runs once per application (one checkout serves every
variant); the build and test stages run once per variant, in the map's
order. `--build NAME [NAME ...]` (or `all`) on `run`, `watch` and
`report` selects variants, every one by default; an application
without `builds:` keeps its one build either way, and a name no selected
application has is an error on all three. `run` records the selection
(`selected_builds`, empty for every variant) for `watch` and `report`;
`submit-tests`, `begin-tests` and `evaluate-tests` take `--build` the way they take
`--toolchain`. An application with variants takes no data or harness
stage yet: a driver session runs against one build, and a run config
cannot name which. Without `builds:` nothing about a run changes.

**Sessions.** `sessions:` is a map of session name → an overlay on the
file's `harness:`, `slurm:` and `baselines:` sections, one level deep: an
overlaid key replaces the base value whole (a session that restates `env`
restates all of it), and `runtime` is config-wide. Each entry is one
pytest session with its own output root under the graph run that
started it, `<root_dir>/runs/<run id>/sessions/[<toolchain>/][<application>/]<session>`
(the application segment only in a comprehensive run), its own
`run.yaml` (whose `graph_run_id` names that run), run ULID,
`benchmarks.csv` and upload, so every per-root
command works per session unchanged; `--session NAME` (repeatable)
narrows a run to some of them, and `--override
sessions:<name>:<section>:<key>=<value>` reaches one entry. Without
`sessions:` the config is one nameless session with the bare paths and
script names (`config/local.yaml`). `config/ursa.yaml` ships
`simple-maccity` (the base sections as written) and `gcafs-anthro` (its
suite, timeout cap and job geometry) enabled, and `exhaustive-maccity` as
a commented entry; a different set of sessions for a different
purpose is another run config over the same base.

**Submit, then watch.** With `harness.submit_only: true` (the Ursa
template; slurm runtime only) the harness stage's pytest session submits
every combination's job at once, writes `<output root>/jobs.yaml` (the
job ledger: each job's id, cluster, script, `.out` and deadline, who
submitted, and later when a session evaluated them with what status) and returns
within minutes; `run` renders a sixth script per session,
`06-resume-<application>-<session>.sh` — `pytest --resume` over the same
root — and executes it only under `--stage resume`. `ufs-chem-assay
watch` is the scheduler loop that drives `<root_dir>/graph.json` to
completion: it reads the effective config and task graph the last `run`
wrote (`--root-dir` as for `run`; no config file, no overrides, so
nothing can drift), reconciles detached local workers and polls `squeue`
once per cluster per tick across all active Slurm build, test, and
driver jobs (every `slurm.poll_s` seconds, or `--interval`), propagates
failures to downstream `blocked` nodes, starts newly ready nodes within
`concurrency.local` and `concurrency.qos`, evaluates finished test jobs
in-process, runs each session's `06-resume-*` script once its driver
jobs have all left the queue (one session at a time so committed files
are written serially), and exits when every selected node reaches a
terminal state (`passed`, `failed`, or `blocked`), ending with the run
report (`--once` runs one reconcile/dispatch tick and exits; `--session`,
`--application`, `--toolchain`, `--build`, and `--only` narrow the
watched subgraph). It is safe to kill and restart: finished nodes and
already-evaluated sessions are never re-run, and a detached worker or
Slurm job still running when `watch` restarts is adopted cleanly. `tmux`
is a convenience for watching, not a requirement. `ufs-chem-assay cancel
--root-dir=<root>` cancels every live Slurm job and same-host local
worker tracked in `graph.json`; `ufs-chem-assay cancel
--output-root=<session root>` scancels a session's jobs still in the
queue, `cancel --test-run=<test run directory>` cancels a queued test job, and
pytest's `--combo-clean-root` refuses to remove a root whose ledger
lists queued jobs, naming that command.

**Multi-cluster Slurm.** On a machine whose jobs go to a named cluster
(Gaea: `slurm.extra_args: --clusters=c7`), `sbatch --parsable` answers
`<job id>;<cluster>`. The harness records that cluster beside the job id
— in `jobs.yaml` for the driver jobs, in `tests.yaml` for a test job —
and names it (`-M <cluster>`) on every later `squeue`, `sacct` and
`scancel` about that job: the wait inside pytest, `watch`, `cancel`,
`evaluate-tests`, the `--combo-clean-root` guard. `extra_args` is the only
setting; no `SLURM_CLUSTERS` is needed in the shell, and a ledger whose
jobs are on two clusters is asked once per cluster. A job submitted
without a cluster name is asked about without one, as before.

**Then report.** `watch` ends with the run report, and
`ufs-chem-assay report` prints the same thing any time later, from the
files alone (no `squeue`, no `sacct`): one line per session of the last `run`'s effective
config — its state (`evaluated (exit N)`, `not evaluated`, `submission
incomplete`, `not submitted`), run ULID, test counts, combinations clean,
how the comparisons went (`passed` / `failed` / `unpublished` / `off`),
where it was uploaded — then one block per issue: `driver-failed`,
`driver-timeout`, `accounting-missing`, `test-failed`,
`comparison-failed` for a combination (job id, Slurm state, exit code,
the failed tests, the last `--tail` lines of its `.out`, and the paths to
open: `.out`, `cece.log`, the combination directory, the resume log), and
`not-submitted`, `submission-incomplete`, `not-evaluated`,
`pipeline-error` (benchmarks, publish, upload) for a session. Pytest's
`FAILED … - message` lines and the pipeline's `ERROR` lines are read from
the session's stage log as its graph node names it: the `06-resume-*` log
of its resume node, else the `05-harness-*` log of its harness node
to decorate what the files already say; a skipped comparison is never an
issue, but it is counted. `--session`/`--application` narrow it,
`--run GRAPH_RUN_ID` reports an earlier graph run of the root, from its
own `runs/<id>/graph.json` and effective config, instead of the current
one (a test run's earlier runs are then those evaluated before it),
`--output-root PATH` reports one root instead (a downloaded one works;
no logs), `--write PATH` saves the report as YAML (the `RunReport`
model), `--quiet` keeps the session lines only. Exit 0 only when every
selected session is evaluated with exit 0 and nothing is wrong, so a
script can end with `report` and mean it; the report writes nothing into
a root.

**A transfer, on another machine.** `report --transfer <payload>` is the
report of a transfer payload where it is: the `.zip` `transfer` wrote
(read in place) or the directory it unzips to. It is made now, from the
payload's own task graph (the one `runs/<graph run id>/graph.json` it
holds), the test runs its test nodes name (its own, and those it carried
over, at their own runs' paths) and the tests roots, so a payload
written by an older harness is read with today's report, and it says
what `report --run <that run>` says on the root; every path those records
hold is the remote root's, and each file is read by its name where the
payload keeps it (a log path that does not map inside the payload is not
read at all). A zip with a member outside its one top directory (an
absolute path or a `..`) is refused before anything is unpacked. Under each test run it adds what the run ran against
(`ran: commit <7>, harness <7> (<version>), <build type>, <configure
arguments>`: the checkouts are not at hand to look at). It has
no sessions: a transfer carries no output roots, and the payload's own
`report.txt` has them. `--against <earlier payload>` then says what
changed since that one:

```
changes since .../assay-20261201-1307.zip:
  ufs-chem-coupling-protos ref: develop -> feature/assay-integration-follow-up
  tests cece/oneapi: 808 passed / 0 failed / 2 skipped -> 808 passed / 0 failed / 2 skipped
    harness: a59e98b -> 323b3b4
    job peak memory: 330312 KB -> 408180 KB (+24%)
  tests ufs-chem-coupling-protos/oneapi: 370 passed / 1 failed / 0 skipped -> 375 passed / 0 failed / 0 skipped
    commit: 08eb315 -> 93af18e
    cmake_args: -DCMAKE_BUILD_TYPE=RelWithDebInfo ... -> -DCMAKE_BUILD_TYPE=RelWithDebInfo -DPROTOS_CMAKE_ARGS=... ...
    exit: 8 -> 0
    Slurm state: FAILED -> COMPLETED
    4 test(s) added: memory_ceiling_default, memory_ceiling_headroom, memory_ceiling_not_a_number, log_check_below_reports
    log_cece_met_catchem: failed -> passed
```

First the run configs (each application's `git_url` and `ref`, its test
job's `ntasks`, `cpus` and `minutes`), then each test run against the
same tests root of the earlier payload: application and harness commit,
configure arguments, exit status and Slurm state where they differ;
wall time and the job's peak memory when they moved by more than a
tenth; tests added and removed; tests with another result; tests whose
duration changed by more than five seconds and half again; and the
captured lines that differ. Both runs are read with the same patterns,
the newer run's `tests.capture` and then `--capture`: an earlier payload
from before the run config had a pattern kept nothing, and its junit
reports still have the lines. A note says when the two payloads hold the
same run of a root, or when the earlier payload's own run did not run
it. The exit status is the reported payload's, as for a root.
`--capture <regex>` (repeatable; with `--root-dir` too) is `tests.capture`
after the fact: the lines of any test's output that match are read from
the junit reports now and shown with the ones the run kept. The
procedure for reading a transfer with these is
[.agents/skills/read-assay-transfer/](.agents/skills/read-assay-transfer/SKILL.md).

The
CLI never deletes anything, and never mutates an existing checkout without
`update_source`. An application's `ref` is a branch, a tag, or a commit
written as its full forty-character id. A commit is a pin: the source
stage checks it out detached (`git checkout --detach`, then the
submodule update) and never pulls, and `update_source: true` moves an
existing checkout to it with `git fetch` and the same checkout. An
update is always from `git_url`: the checkout's remote is set to it
before the fetch, so a `git_url` moved to a fork is followed in a
checkout that was cloned from somewhere else, and `git submodule sync
--recursive` runs before the submodule update, so a submodule whose URL
in `.gitmodules` moved to a fork is fetched from the fork. With
`update_source: false` an existing checkout is still left alone, but
the stage fails when its `HEAD` is another commit and names both, so a
run config that pins a commit never builds a different one. An
abbreviated id is not a pin; git reads it as a branch name.
`baselines.store` (`ASSAY_BASELINE_STORE`),
`harness.publish_baselines`, and `harness.no_suite_update` carry the
[publishing](#publishing-baselines) options into the harness stage;
`baselines.atol` / `baselines.rtol` (`ASSAY_BASELINE_ATOL` /
`ASSAY_BASELINE_RTOL`, null = the entries' own) the tolerance overrides.

## Running on RDHPC (Ursa)

RDHPCS machines have no docker, so the target driver is built natively
against the application's own modulefiles (`<checkout>/modulefiles/cece_ursa.*.lua`
for CECE), and the harness runs on a **login node** submitting **one
Slurm job per driver call — all of a session's at once**, then waiting
for each by polling `squeue` and judging it by `sacct` (a job passes
only when its state is `COMPLETED` and its exit code 0: a job Slurm ended
itself, out of memory or on a lost node, can carry exit code 0) — the **slurm
runtime**, which needs the run config's `slurm:` section (`slurm: {}`
takes every default), selected by `ASSAY_RUNTIME=slurm` (the default once
`ASSAY_PLATFORM` is anything but `local`; the platform is detected from
the hostname and overridable). The jobs are recorded in `<output
root>/jobs.yaml` as they are submitted; `pytest --submit-only` ends the
session there and `pytest --resume --combo-output-root=<root>` reopens
the root later (adopting its run and combination ids, waiting for what is
still queued) and runs every test and the session-end pipeline — the two
halves `harness.submit_only` and `ufs-chem-assay watch` drive (above).
Each job is
a rendered script, `<combo_id>.sbatch`, kept beside the combo's `.yaml`
and `.out` so a failed job is reproducible by hand: `#SBATCH` directives
from `ASSAY_SBATCH_ARGS` (account, QOS, partition, `-N 1 -n <ntasks> -c
<cpus>`, then `slurm.extra_args` verbatim) and the suite's
`timeout_s` rounded up to whole minutes, the module block (the
platform's `module purge` or `module reset`, the `CECE_MODULE_ENV`
exports, a `module use` per `CECE_MODULEPATH` entry — the checkout's
own `modulefiles` by default — and the `CECE_MODULEFILE` load),
the `ASSAY_JOB_ENV` exports, and the driver behind `srun` with
`ASSAY_SRUN_ARGS` (`--ntasks=<ntasks>` plus `slurm.srun_args`, e.g.
`--cpu-bind=cores`; MPI inside a batch job needs Slurm's PMI endpoint),
bracketed by `tic`/`toc` timestamps and followed by RDHPCS's `report-mem`
when present, so the job's `.out` records its own wall time and memory.
The task count is a run-config choice, not a configuration one: the driver
splits latitude bands across the ranks it is given, and `run.yaml` (and a
published `baseline.yaml`) records the launch — `sbatch_args`,
`srun_args`, `job_env` — under `launch`. Two environments stay apart on
purpose: the harness venv never sees the modulefile (spack-stack's
`PYTHONPATH` would shadow its numpy), the driver always does. Analysis
runs in the pytest process, so cap `ASSAY_DASK_NWORKERS` on a login node.
`ASSAY_RUNTIME=native` runs the driver as a direct host process with
`ASSAY_LAUNCHER` as an optional prefix — for a docker-less machine whose
shell already suits both the harness and the driver; not Ursa, where the
two environments conflict.

The run config above assembles all of that; the same steps by hand are
in [docs/ursa-runbook.md](docs/ursa-runbook.md). For the everyday loop on
an RDHPC machine, one personal run config says everything about a run:
it `extends:` the shared template and adds your `root_dir`,
`transfer.git.dir` and `selected_*` keys (gitignored as `config/*.local.yaml`).
`ops/assay-run.sh <run config>` is the bootstrap (`module reset`, `git
pull`, then `run --watch`), and `ops/assay-transfer.sh <run config>`
(`transfer --config-file` on the same file) sends the current graph run's
logs, records and report to the transfer repo.
`ops/assay` runs any harness command with uv's cache and Pythons in the
checkout's `.uv/`, for the assay alone; see [ops/](ops/README.md). Reading a
transfer on another machine (what the run did, why something failed, what
changed since the last one) is written down as an Agent Skill, for people
and coding agents alike:
[.agents/skills/read-assay-transfer/](.agents/skills/read-assay-transfer/SKILL.md). How a
weather-model run differs from its baseline (sizing, maps, causes, and a
write-up) is a second one:
[.agents/skills/analyze-wm-comparison/](.agents/skills/analyze-wm-comparison/SKILL.md). The gcafs-anthro
configuration is the `gcafs-anthro` session of `config/ursa.yaml` (an
overlay with the suite, a raised timeout cap, and one task on one bound
core with the single-thread exports and `--mem=0`; its inputs' Ursa
locations are in the suite's `sources:`) — `--session gcafs-anthro` runs
it alone — and has its own runbook:
[docs/gcafs-anthro-runbook.md](docs/gcafs-anthro-runbook.md).

## CI and releases

Commit messages (and PR titles) must follow
[Conventional Commits](https://www.conventionalcommits.org/) — `feat: …`,
`fix: …`, etc. Locally the `commit-msg` pre-commit hook rejects a
non-conforming message at commit time; in CI the PR title is checked with
the same hook (squash-merge subjects come from PR titles, and
semantic-release parses them to compute versions).

Every pull request also runs `.github/workflows/dependency-review.yaml`,
which fails the PR when a dependency change (the lock, an action) brings
in a known vulnerability of moderate severity or above — it needs the
repository's **Dependency graph** enabled (Settings → Code security), and
reports that plainly until it is; Dependabot
(`.github/dependabot.yml`) opens weekly grouped PRs for the actions and
the uv lock (third-party actions are pinned by commit hash with a
`# vX.Y.Z` comment that Dependabot bumps along with the hash; GitHub-owned
actions stay on major tags). The `tests` job measures the harness
suite's coverage of `src/` (tests excluded) and **fails under 100%**
(`[tool.coverage]` in `pyproject.toml`; every line is exercised or is one
of the listed unreachable patterns), reports it in the job summary, and
uploads the HTML report as an artifact; an `actionlint` job lints the
workflows.

Every pull request (and every push to `develop`/`main`) also runs
`.github/workflows/codeql.yaml`: CodeQL code scanning of the Python and
the workflow files, with findings under the repository's Security tab and
PR annotations; it runs weekly as well so new queries reach an unchanged
branch.

Every pull request (and every push to `develop`/`main`, as post-merge
validation) runs `.github/workflows/ci.yaml`: the toolchain container is
built from `Dockerfile` (cached via the GitHub Actions buildx cache;
never pushed off-runner), then pre-commit and the harness tests run
inside it with no `ASSAY_*`/`CECE_*` environment at all. Reproduce
exactly what CI runs locally:

```sh
docker buildx build --load -t ufs-chem-assay:dev .
docker run --rm -v "$PWD":/repo -w /repo ufs-chem-assay:dev \
  sh -c 'git config --global --add safe.directory /repo \
         && uv sync --frozen && uv run pre-commit run --all-files'
docker run --rm -v "$PWD":/repo -w /repo ufs-chem-assay:dev \
  sh -c 'git config --global --add safe.directory /repo \
         && uv sync --frozen && uv run pytest src/tests/ufs_chem_assay'
```

Pull requests targeting `develop` (and pushes to `develop`, which exist
to warm the shared caches) additionally run
`.github/workflows/integration.yaml`: the CECE repository and ref named
in the workflow's `env` block are cloned (nested submodules), the
container image built through the buildx cache and loaded as
`cece/cece-dev`, the driver compiled in the container only when no
`build/` tree is cached for that CECE commit (an exact cache hit skips the
build step outright — the driver is in the restored tree), the suite's
inputs staged with `ufs-chem-assay fetch`, and `simple-maccity-suite.yaml`
runs for real.
Baseline-comparison tests skip in CI
(`ASSAY_ENABLE_BASELINE_COMPARISONS=false`: the store is the private
`s3://ufs-chem/baselines` prefix and the job has no AWS credentials —
re-enabling is a standing TODO). The CECE ref is upstream `develop`. The full
output root uploads as a workflow artifact on success and failure
alike; `run.yaml` records the exact CECE commit (`application_commit`).
Mirror it locally:

```sh
ASSAY_ENABLE_BASELINE_COMPARISONS=false uv run pytest \
  src/tests/test_driver_combos.py --suite-config=simple-maccity-suite.yaml
```

Releases are **automatic**. Every push to `develop` or `main` (that is,
every merged PR) runs the `release-psr` job of `ci.yaml` after `pre-commit`
and `tests` are green: it calls the reusable
`.github/workflows/semantic-release.yml`, where python-semantic-release v10
(configured in `[tool.semantic_release]` in `pyproject.toml`) computes the
next version from the conventional-commit subjects since the last tag —
`develop` produces `X.Y.Z-rc.N` release candidates, `main` full releases —
and pushes a version-bump commit (`pyproject.toml` and `uv.lock`), a git
tag, and the `CHANGELOG.md` update back to the branch. Nothing is
published: no GitHub Release object, no PyPI, no container registry. A red
branch does not release.

Every pull request (and a manual dispatch of `ci.yaml` against any branch)
runs `release-preview` first: a dry run that evaluates both a merge commit
and a squash merge of the PR and writes a "Semantic Release Plan" — current
version, next version, tag, will-release, is-prerelease, and the projected
diff of `pyproject.toml`/`uv.lock`/`CHANGELOG.md` — to the job summary.
Nothing is committed, tagged, or pushed by a preview; fork PRs run it with
the read-only token.

The bump commit's message is `<version>` plus the marker line
`Automatically generated by python-semantic-release` — deliberately **not**
`[ci skip]`. The push does start CI (it comes from an App token, see
below); the `release-psr` job, the `integration` job, and the pushed-commit
grammar check skip themselves on that marker, while `pre-commit` and
`tests` still validate the bump commit.

**Credentials.** The `develop` ruleset requires pull requests, so the
workflow's own token cannot push the bump commit. Releases push with a
GitHub App: repository secrets `SEMVER_APP_ID` (the App's client id) and
`SEMVER_APP_PRIVATE_KEY` (PEM contents, unquoted); the App needs
`Contents: Read and write` on this repository and must be an
always-bypass actor on every ruleset that requires pull requests. The
`release-verify` job gates each real release on exactly that, and
`.github/workflows/verify-secrets.yml` re-checks it daily at 06:00 UTC
(dispatch it by hand after changing the App, secrets, or rulesets): secrets
present and well-formed, the App token can create and delete a ref here,
and the ruleset bypass is in place (a warning otherwise — the one thing
that makes a release fail at its final push). Previews fall back to the
plain token when the secrets are absent. Forks never release and never
run the daily check: the three workflows guard on
`github.repository == 'benkozi/ufs-chem-assay'` (three strings to edit on
a repository move, next to `CECE_REPOSITORY` in `integration.yaml`).

semantic-release is not a project dependency (the action runs it); preview
the next version locally with an ephemeral run:

```sh
uv tool run --from 'python-semantic-release>=10,<11' semantic-release --noop version
```

## Results

By default results land in a pytest temp directory (printed paths in test
failures point there; pytest keeps the last few runs under e.g.
`/tmp/pytest-of-<user>/`). With `--combo-output-root=combo_runs` they land in
`combo_runs/` at the application checkout root (`CECE_ROOT_DIR`). Either way, one
directory per combination:

```
<output-root>/
  upload.yaml                  # present once the root was uploaded (upload-output)
  jobs.yaml                    # slurm: the job ledger — every combination's job as
                               #   submitted (id, script, .out, deadline), who submitted,
                               #   and when a session evaluated them with what status
  run.yaml                       # run manifest: session ULID; graph_run_id (the
                                 #   graph run that started it, null when pytest
                                 #   ran it directly); the application and
                                 #   its checkout's HEAD SHA (application_commit; null
                                 #   only when no checkout is configured — a configured
                                 #   root that is not a git checkout fails the session
                                 #   at start); the harness's own harness_version and
                                 #   harness_commit (HEAD, `-dirty` when edited; null
                                 #   when not run from a git checkout); platform,
                                 #   runtime, modulefile; every resolved suite in
                                 #   selection order (one-element list when single);
                                 #   every declared input as found at session start
                                 #   (suite, url, path, sha256, bytes or null); and
                                 #   every pinned baseline as found or synced (suite,
                                 #   ulid, source, path, state, detail)
  combos.csv                     # effective-parameter table: one row per sweepable
                                 #   dimension per combo (columns: run_id, combo_id,
                                 #   application, suite, name, target, field, value, swept)
  test-report.csv                # per combo-test outcome: pytest_name, application,
                                 #   suite, combo_id, combo, result (passed/failed/skipped)
  descriptive_stats.csv          # all combos' statistics, concatenated (suite-stamped)
  stats-comparison.csv           # all combos' comparison rows, concatenated
  01K0Z8FJX2.../                 # one directory per combination (runtime ULID);
    <combo_id>.yaml              #   generated driver config
    <combo_id>.out               #   captured driver stdout+stderr
    cece.log                     #   the driver's own tee'd run log (log_file always
                                 #     points here, whatever the base config says)
    <combo_id>-stats.csv         #   per-NetCDF descriptive statistics
    <combo_id>-stats-comparison.csv  # comparison rows (when configured)
    plots-overview/              #   spatial plot per NetCDF + per-variable GIF
    plots-baselines/             #   bias maps + GIF (compared combos only)
    baseline.yaml                #   present once the combination was published as a
                                 #     baseline (ufs-chem-assay publish-baselines)
    *.nc                         #   driver NetCDF output
```

Test ids stay human-readable (`MACCITY.map-bilinear`, target-qualified;
`<suite>/<combo>` in multi-suite sessions); directories are runtime ULIDs —
minted per combo per run, time-ordered (directories list in creation order),
never derived from content. The output root stays flat however many suites
run. Every table carries the `application` column immediately before
`suite`, so rows stay self-describing when CSVs from several output roots
(a comprehensive run's per-application sessions) are concatenated. Cross-run
joins use the recorded parameters, not ids: `combos.csv` is
the **effective-parameter table** — for every combo, one row per sweepable
dimension (for CECE: per-stream `taxmode`/`tintalgo`/`mapalgo`,
per-species-entry `operation`/`category`/`vdist_method`) with the value from
the combo's generated config, `swept` marking actual sweep dimensions — so
pinned parameters and sweep-less `base` combos join exactly like swept ones
(join stats to parameters on `run_id` + `combo_id`, or across runs on
`application` + `suite` + `combo` name).

Every run gets a runtime-generated ULID (`run_id`) — logged at session
start, written to `run.yaml`, and stamped into every stats row so CSVs from
different runs stay distinguishable. It is never set via configuration;
unknown keys in suite or driver config files are rejected at load time.

Spatial plots render at session end (suite `plotting.enabled`, default on;
`gif_enabled` controls the per-variable GIF), one per spatial field — the
same lat/lon rule as the statistics. All plots of a variable share one
**suite-wide color scale** derived from the descriptive statistics — so
plotting requires `compute_descriptive_stats` — whose maximum is always the
exact suite-wide maximum (an outlier that saturates a map is a finding).
The scale is **logarithmic by default** (`plotting.scale: log`): emission
and concentration fields are non-negative and span many decades, and a
linear map shows a blank globe with a few bright cells. Under `log` the
floor is `max / 10**plotting.decades` (default 5), never below the
suite-wide smallest positive value (the `min_positive` statistic), or
`plotting.floor` in data units when set; zeros (and negatives) have no
logarithm and are drawn light grey with `(grey: 0)` in the colorbar label,
so "no emission" and "small emission" read differently. `plotting.scale:
symlog` keeps zeros on the colorbar inside a linear core of that floor;
`linear` is the plain exact min/max. The title carries `[log]`/`[symlog]`.
Bias maps are symmetric at the exact max |difference|, linear by default;
`plotting.bias_scale: symlog` (with `bias_decades`) shows ULP-level
structure beside gross differences. Boundary rendering needs Natural
Earth coastline/border data. Under `ufs-chem-assay run` it lives in
`data.cartopy_dir` (`<root_dir>/cartopy` by default, exported to the
session as `ASSAY_CARTOPY_DATA_DIR`), and the data stage downloads it
there (`data.warm_cartopy`); a bare `pytest` run leaves cartopy its own
directory (`$XDG_DATA_HOME/cartopy`, else `~/.local/share/cartopy`) and
downloads on first use. Offline, or when the directory cannot be written,
plots degrade to data-only maps with a warning.

Stats CSV columns: `run_id`, `application`, `suite` (the suite's unique
`name` from its yaml, e.g. `simple-maccity`), identity (`combo_id`, `combo`, `file`,
`variable`), the file's
timestamp from its NetCDF time coordinate as `time` (ISO-8601) plus part
columns `year`/`month`/`day`/`hour`/`minute`/`second` for easy time
summaries (null if the file has no time coordinate), and the nan-aware
statistics (`count`, `sum`, `mean`, `std`, `min`, `min_positive` — the
smallest value above zero, empty when none —, `max`, `median`).

## Output upload

A finished session's **whole output root** — `run.yaml`, the CSVs, every
combination directory with its NetCDF, `.out`, logs, plots, job script and
`baseline.yaml` — can be copied to an output store as one zip, and back by
its session ULID (`run_id` in `run.yaml`):

```sh
AWS_PROFILE=<profile> uv run ufs-chem-assay upload-output --output-root=<root> [--dry-run]
AWS_PROFILE=<profile> uv run ufs-chem-assay download-output --ulid=<run_id> [--run=<graph run id>] --dest=<dir> [--dry-run]
```

The store is `ASSAY_OUTPUT_STORE` (the run config's `outputs.store`), by
default **`s3://ufs-chem/assay-output`**, beside the `baselines/` prefix in
the same bucket; `--store` overrides it per call, and a local directory
works as a store too (no AWS needed). A session `run` started (its
`run.yaml` names a `graph_run_id`) goes to
`<store>/runs/<graph run id>/sessions/[<toolchain>/][<application>/][<session>/]<run_id>.zip`,
its root's own path under the run directory; one pytest ran directly goes
to `<store>/sessions/<run_id>.zip`. Logs and NetCDF are deflated, plots
stored as they are. Re-running the upload replaces the zip (a
`baseline.yaml` written by a later publish goes in), and nothing is
refused — a session is the same session every time. `upload.yaml`, written
into the root first and zipped with it, records the session and graph run
ULIDs, store, key, destination, when, by whom, and the file count and
bytes. The download finds the zip — under `runs/<graph run id>/sessions/`
with `--run`, else `sessions/`, else any `runs/*/sessions/`, refusing an id
found twice — and unpacks it into `<dest>/<run_id>/` (`--dest` is
required), refreshing files in place and never deleting local ones; a zip
without `run.yaml`, or with a member outside the root, is refused.
`--dry-run` on either names the zip and writes nothing; an S3 store is
probed first so a node without network fails in seconds.

`pytest --upload-output` (the run config's `harness.upload_output`, **false
in every template**) does the upload as the last step of the session, after
the plots, so the copy is complete; with an S3 store the session refuses the
flag at start when the bucket is unreachable, and a dry-run session uploads
nothing. On Ursa that means the slurm runtime from a login node; a session
inside an allocation uploads afterwards with the command above.

## Cleaning a root: `ufs-chem-assay clean`

Every `run` adds a directory, `runs/<graph run id>/`, and nothing else
removes one (a weather-model run's is about 800 MB). `clean` removes old
graph runs' directories, their test runs and driver sessions included,
once the output store holds them:

```bash
# after each run's transfer (which sends the run zip to the store):
ufs-chem-assay clean --config-file <run config> --keep 3 --apply
```

`--keep N` selects every graph run but the newest `N` (by graph run id),
`--older-than AGE` (`14d`, `36h`) the runs started longer ago; with both,
a run is selected only when both select it. Without `--apply` it only
plans, and the plan logs the same lines the removal does (`would remove`
for `removed`), one per path with its size, then the count and the space.

A selected run stays, with one line saying why, when it is:

- the current run (the one `<root_dir>/graph.json` names), or an earlier
  run whose nodes a run that stays carries over;
- live: a test run's ledger (`tests.yaml`) or a session's job ledger
  (`jobs.yaml`) not evaluated yet, or one of their Slurm jobs still in
  `squeue` (one call per cluster);
- not in the store: no zip under `<store>/runs/<graph run id>/` carries
  the digest of the run's current files, computed as `transfer` computes
  it (never transferred, or changed since), or a session's zip
  (`upload-output`) is not listed under the run there; or the store is
  unreachable, or the listing fails, or the run's records do not read.

The last kind is logged as a WARNING and makes the command exit 1, so a
script notices evidence it was about to lose; a run kept because it is
current or live does not, nor does one carried over by a run that stays
for good (not selected, current or live): the store need not hold it,
and is not asked. The store is `outputs.store` (`ASSAY_OUTPUT_STORE`),
asked only when `transfer.s3.enabled` is true; otherwise, or to remove runs
the store does not hold, pass `--unmirrored`.

`clean` never removes `root.yaml`, the root `graph.json`, any tests
root's `benchmarks.csv`, checkouts, build trees or anything outside the
root, and never deletes anything in the store. One option removes more,
only when given: `--working-state checkout|build` (repeatable) removes the
checkouts (with their `deps/`) or build trees of the selected
applications, toolchains and builds, narrowed by `--application`,
`--toolchain` and `--build`; it is refused while the current graph has a
running or unstarted node, any run is live, or a run's ledger cannot be
read (its liveness unknown), and for a checkout that is or holds the
root's own state (`root.yaml`, `graph.json`, `runs/` or a tests root),
whatever path to the root names it. The next `run` clones and builds
again.

## Benchmarks

Every session writes **`<output root>/benchmarks.csv`**: one row per
executed combination (dry runs write the header alone), and the same row
again as `<combo_id>/benchmarks.csv` inside the combination directory, so
a published baseline carries its own benchmark. A row is a `BenchmarkRow`
(`src/benchmarks.py`; the model's fields are the columns): identity
(`run_id`, `combo_id`, `suite`, `combo`, `config_sha256` — equal across
runs of the same generated configuration), provenance
(`application_commit`, `build_type` — the `CMAKE_BUILD_TYPE` of the
checkout's build directory, read from its CMake cache at session start
and recorded in `run.yaml`, so a Debug-build row is never read beside a
Release one by mistake; empty without a cache and in rows older than the
column — `harness_version`, `harness_commit`, `platform`,
`runtime`, `modulefile`, the launch: `sbatch_args`, `srun_args`,
`job_env`), timings (`duration_s`: docker/native, the harness's clock
around the driver call; slurm, submission to end as `sacct` reports it,
queue included; `wall_s`: the job's own `tic`→`toc`
lines, empty when the job was killed; `queue_s`, `elapsed_s`,
`max_rss_kb`, `slurm_job_id`, `slurm_state`: Slurm accounting via `sacct`,
on platforms that have it — Ursa and Gaea C7 today — and empty elsewhere), outcome
(`driver_result`: passed/failed/timeout, `exit_code`, `nc_files`,
`output_bytes`), and the baseline links (`baseline_ulid`,
`baseline_state`, `comparison_result`). Whether a combination later became
a baseline is the suite's `ulid:` line and the store's manifest, not a
column: a row never changes once written.

The committed copy lives beside each configuration's suites,
`src/tests/config/<application>/<configuration>/benchmarks.csv`, and grows
by rows: `pytest --record-benchmarks` (the run config's
`harness.record_benchmarks`, **true in `config/ursa.yaml`**, false in
the other templates) appends the run's rows at session end, and
`ufs-chem-assay record-benchmarks --output-root=<root>` does the same for a
finished run (`--dry-run` lists what it would append). A row already
present — same `run_id` and `combo_id` — is skipped; existing lines are
never touched, re-sorted, or rewritten, and a header that is not the
model's columns is refused. The append holds an exclusive `flock` on the
file for its read-modify-write (the suite-file rewrites do the same), so
two sessions ending at once cannot interleave — `watch` evaluates them
one after another anyway (on Lustre, locking across nodes needs the
mount's `flock` option). Review the diff and commit it, as with baseline
ULIDs and input digests.

An application's own test runs are benchmarked as whole runs: every
evaluated run appends one row to `<root_dir>/tests/<application>/benchmarks.csv`,
and the same row to its own directory's `benchmark.csv`
(a `TestBenchmarkRow`: the run's id, `graph_run_id` (the graph run that
started it), `application`, `toolchain`,
`build` (the build variant; empty for an application without `builds:`),
`platform`, `runtime`, `modulefile`, `build_type`, `cmake_args`,
`application_commit`, the harness's identity, the Slurm job and its
accounting, `exit_code`, `wall_s`, the junit counts — `tests_total`,
`tests_passed`, `tests_failed`, `tests_skipped` — `ctest_s`, the
tests' own durations summed, and `failed_tests`, the failed tests' names
joined by `;` (at most 50, then `(+N more)`; empty when none failed);
over every report of a run that has several). With the names in the
rows, how often one test fails is a count over the committed file, with
no junit report at hand:
`grep -c 'log_cece_met_catchem' src/tests/config/ufs-chem-coupling-protos/tests-benchmarks.csv`.
`ufs-chem-assay record-benchmarks --tests-root=<root_dir>/tests/<application>`
appends those rows to the committed per-application file,
`src/tests/config/<application>/tests-benchmarks.csv`, skipping runs
already there; `record-benchmarks --transfer <payload>` appends the row
of every evaluated test run one transfer holds (each test run's own
`benchmark.csv`, never a tests root's whole history, so a payload offers
no other run's rows), from the `.zip` `transfer` wrote, read in place, or
the directory it unzips to ([ops/](ops/README.md)). A tests root's file from before a column was added (`build`, then `failed_tests`, then `graph_run_id`) still
reads (the cells empty); the next evaluation there rewrites it with the
current header, its rows kept, and says so. A row recorded from such a
file has no names: they are not read back out of the junit reports. A regression shows in the whole-run numbers; the run's
junit report in its directory has the individual tests.

## Environment variables

Every variable can also be set (lowercase works) in a gitignored `.env`
file at the repo root, read when pytest runs from there; real environment
variables override `.env`. AWS credentials are not harness settings at
all — the AWS CLI reads its own configuration (see
[S3 data sync](#s3-data-sync)). Two namespaces: **harness-wide** settings under
`ASSAY_*`, and each **application's** settings under its
own prefix — `CECE_*` for the CECE adapter and `MONETIO_*` for the MONETIO adapter
(`CATCHEM_*` and `KOKKOS_SMOKE_*` exist for the two build-and-test
applications — `CATCHEM_ROOT_DIR`, `CATCHEM_MODULEFILE`, ... — but
nothing reads them outside `ufs-chem-assay run`, which takes those
values from the run config).

Harness-wide:

| Env var                         | Meaning                                        | Default                          |
|---------------------------------|------------------------------------------------|----------------------------------|
| `ASSAY_APPLICATION`             | the application the session runs (`--application` overrides) | unset → inferred from the selected suites |
| `ASSAY_PLATFORM`                | machine the harness runs on (`local`, `ursa`, `gaea-c6`, `gaea-c7`) | detected from the hostname, else `local` |
| `ASSAY_RUNTIME`                 | how the driver is spawned (`docker`, `native`, `slurm`) | `docker` on `local`, `slurm` elsewhere |
| `ASSAY_LAUNCHER`                | command prefix for native driver runs (e.g. `srun --ntasks=1`) | empty (run directly) |
| `ASSAY_SBATCH_ARGS`             | slurm runtime: sbatch options per driver job (`-A … -q … -p … -N 1 -n 1 -c …`) | empty |
| `ASSAY_SRUN_ARGS`               | slurm runtime: options of the `srun` that launches the driver inside each job (the run config renders `--ntasks=<slurm.ntasks> <slurm.srun_args>`) | `--ntasks=1` |
| `ASSAY_SLURM_QUEUE_WAIT_S`      | slurm runtime: seconds a driver job may wait in the queue before the harness cancels it (the run config's `slurm.queue_wait_s`) | `3600` |
| `ASSAY_SLURM_POLL_S`            | slurm runtime: seconds between `squeue` polls while a driver job is queued or running (the run config's `slurm.poll_s`) | `15` |
| `ASSAY_JOB_ENV`                 | slurm runtime: `NAME=VALUE` pairs exported inside each driver job; each name a shell variable name; values are written as given, so `$VAR` expands in the job | empty |
| `ASSAY_RUN_TIMEOUT_S`           | caps the suite `timeout_s` when smaller        | `300`                            |
| `ASSAY_LOG_LEVEL`               | runner log level (`DEBUG`, `INFO`, ...)        | `INFO`                           |
| `ASSAY_DASK_NWORKERS`           | dask workers for the stats cluster (int > 0)   | unset → all available cores      |
| `ASSAY_BASELINE_ROOT_DIR`       | baselines live at `<root>/<ulid>/`; absent ones are synced there from the store at session start (and by `fetch`); unset means read-only from the cwd, nothing is synced. An entry pinning the all-zero placeholder ULID is "not published yet": never synced, the comparison test skips, `publish-baselines` fills it in | unset → current working directory |
| `ASSAY_ENABLE_BASELINE_COMPARISONS` | global switch; `false` skips comparison tests | `true`                          |
| `ASSAY_BASELINE_STORE`          | where `publish-baselines` writes `<store>/<ulid>/` (append-only): an `s3://bucket/prefix` (never a bucket root) or a local directory | `s3://ufs-chem/baselines` |
| `ASSAY_OUTPUT_STORE`            | where `upload-output` / `--upload-output` put a session's whole output root as one zip, `runs/<graph run id>/sessions/…/<run_id>.zip` or `sessions/<run_id>.zip`, where `transfer` (with `transfer.s3.enabled`) puts the run zip, `runs/<graph run id>/<name>.<digest>.zip`, and where `fetch-transfer` finds it: an `s3://bucket/prefix` or a local directory | `s3://ufs-chem/assay-output` |
| `ASSAY_BASELINE_ATOL`           | absolute data tolerance over every comparison's own `atol` (`--baseline-atol` wins) | unset → the entries' values |
| `ASSAY_BASELINE_RTOL`           | relative data tolerance (× \|baseline\|) over every comparison's own `rtol` (`--baseline-rtol` wins) | unset → the entries' values |
| `ASSAY_INPUT_SEARCH_PATH`       | colon-separated dirs `fetch` searches recursively, by basename, to link source-less (`url: null`) inputs into the data directory | unset → absent ones fail |
| `ASSAY_CARTOPY_DATA_DIR`        | where cartopy downloads the plots' Natural Earth coastlines and borders (the run config's `data.cartopy_dir`, `<root_dir>/cartopy` by default) | unset → cartopy's own (`$XDG_DATA_HOME/cartopy`, else `~/.local/share/cartopy`) |
| `ASSAY_CONFIG_SEARCH_PATH`      | prepended to relative `config_path` values     | unset                            |
| `ASSAY_SUITE_CONFIG_SEARCH_PATH` | colon-separated dirs searched recursively for `--suite-config` selection | unset → built-in suite dir only |

The CECE adapter:

| Env var                         | Meaning                                        | Default                          |
|---------------------------------|------------------------------------------------|----------------------------------|
| `CECE_ROOT_DIR`                 | host CECE checkout root, mounted at `/work` under docker | unset — required to run the driver |
| `CECE_DOCKER_IMAGE`             | container image (docker runtime)               | `cece/cece-dev`                  |
| `CECE_DRIVER_PATH`              | driver path, relative to the checkout          | `./build/cece_standalone_driver` |
| `CECE_MODULEFILE`               | modulefile each driver job loads before the driver (slurm runtime; recorded in `run.yaml`) | unset |
| `CECE_MODULEPATH`               | colon-separated dirs each driver job `module use`s before the load | unset → `<checkout>/modulefiles` |
| `CECE_MODULE_ENV`               | `NAME=VALUE` pairs exported in each driver job before the load (what the modulefile reads) | empty |

The MONETIO adapter:

| Env var                         | Meaning                                        | Default                          |
|---------------------------------|------------------------------------------------|----------------------------------|
| `MONETIO_ROOT_DIR`              | host `monetio` checkout root                   | unset — required to run the CLI  |
| `MONETIO_DOCKER_IMAGE`          | container image (docker runtime)               | `monetio/monetio-dev`            |
| `MONETIO_DRIVER_PATH`           | CLI executable path, relative to the checkout  | `.venv/bin/monetio`              |
| `MONETIO_MODULEFILE`            | modulefile each driver job loads before the CLI (slurm runtime; recorded in `run.yaml`) | unset |
| `MONETIO_MODULEPATH`            | colon-separated dirs each driver job `module use`s before the load | unset → `<checkout>/modulefiles` |
| `MONETIO_MODULE_ENV`            | `NAME=VALUE` pairs exported in each driver job before the load | empty |

There is no AWS table: the AWS CLI's own `~/.aws/credentials`,
`~/.aws/config`, and `AWS_*` variables apply unchanged to
[S3 data sync](#s3-data-sync), and the live test's bucket is fixed at
`arn:aws:s3:::ufs-chem`, not a variable.

## Super Intelligence (SI) Disclosure

Portions of this code were generated/augmented using agentic SI models and has been reviewed and validated consistent with NOAA's [SI Statement](https://www.noaa.gov/nao-216-128-artificial-intelligence-in-noaa).
