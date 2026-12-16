# Weather-model runbook: building and testing in the UFS weather model's environment

`config/ursa-wm.yaml` builds and tests CECE and CATChem on Ursa in the module environment the UFS weather model builds in, with two compilers, and then configures and builds both as subdirectories of one CMake tree, the way the weather model adds its components. It answers one question: can the weather model, as it is on `develop`, compile these two models?

Three things make it different from `config/ursa-kokkos.yaml` ([kokkos-runbook.md](kokkos-runbook.md)):

- **The modulefiles are the weather model's own**, fetched from its repository and used unchanged (`toolchains.<name>.modulefiles_repo`): `ufs_ursa.oneapi` and `ufs_ursa.gnu` from `ufs-community/ufs-weather-model` at `develop`. Nothing of this checkout's `modulefiles/` is on the module path.
- **That environment has no Kokkos, kokkos-kernels, ArborX or yaml-cpp.** Each model has a script that fetches the sources of what it would otherwise download at configure time into `deps/` in its own checkout (`fetch_deps: true`): CECE's `scripts/fetch_deps.sh` and CATChem's `util/fetch_deps.sh`. Each model's CMake reads its own `deps/` and builds those sources in tree, so a compute node, which has no network, can configure and build everything.
- **Each model is at one commit**, written in full as its `ref`: the commits that have the two scripts.

Each compiler suite is a **toolchain** of the run config (`oneapi`, `gnu`) with its own fetched modulefiles, checkouts, builds and results under `$ROOT/<toolchain>/`.

This runbook builds on [ursa-runbook.md](ursa-runbook.md): do its sections 1 and 2 first (uv, the harness checkout, `$ROOT`). Everything below runs on a **login node**, from `$ROOT/ufs-chem-assay`.

## 1. Render and read the scripts

```bash
cd $ROOT/ufs-chem-assay
uv run ufs-chem-assay run --config-file=config/ursa-wm.yaml \
  --application "cece catchem" --toolchain all \
  --stage source --stage build --stage test --dry-run
uv run ufs-chem-assay run --config-file=config/ursa-wm.yaml \
  --application wm-tree --toolchain all --stage build --dry-run
ls $ROOT/runs/*/scripts
```

A dry run writes the scripts under its own run directory, `$ROOT/runs/<run id>/scripts/` (one per `run`), and `$ROOT/graph.json`, and executes nothing. Per toolchain: `00-modulefiles-oneapi.sh` (the weather model's modulefiles), `01-source-cece-oneapi.sh` and `01-source-catchem-oneapi.sh` (the clone and fetch script), `02-build-cece-oneapi.sh` (and its compute job `02-build-cece-oneapi.sbatch`), `02-build-finish-cece-oneapi.sh`, `02-build-catchem-oneapi.sh`, `04-test-cece-oneapi.sh` with the job it submits (`04-test-cece-oneapi.sbatch`), the same for CATChem, and `02-build-wm-tree-oneapi.sh`; then all of them again with `gnu` in the name (`02-build-catchem-gnu.sh`, `02-build-wm-tree-gnu.sh`, …).

Check `slurm.account`, `slurm.qos` and `slurm.partition` in the config: they are used by the compile steps and the test jobs. The two `git_url`s are SSH URLs, so the login node needs a key GitHub accepts.

## 2. The source stage, then three checks

The source stage needs the network and no compiler, so it can go first and by itself:

```bash
uv run ufs-chem-assay run --config-file=config/ursa-wm.yaml \
  --application "cece catchem" --toolchain all --stage source
```

For each toolchain it

1. brings a sparse checkout of the weather model's `modulefiles/` to `develop` under `$ROOT/<toolchain>/ufs-weather-model` and prints the commit (`modulefiles: <commit> <date> <subject>`), so the log of every run names the commit its environment came from;
1. clones each model and checks its commit out. An existing clone is used as it is, and the stage stops when it is not at the commit the config names;
1. runs each model's fetch script and prints the `deps/manifest.txt` it wrote: one row per dependency with its repository, its ref and the commit that was fetched. A second run fetches nothing that is already there at the right commit.

With the modulefiles on disk, three checks, each a minute. They are the premises of the config, and none of them could be checked from anywhere but Ursa:

```bash
# 1. the weather model's environment loads, and lacks what the config says it lacks
module purge
module use $ROOT/oneapi/ufs-weather-model/modulefiles
module load ufs_ursa.oneapi && module list
module avail kokkos kokkos-kernels arborx yaml-cpp googletest 2>&1 | tail -20
echo "esmf_ROOT=${esmf_ROOT:-} ESMF_ROOT=${ESMF_ROOT:-}"
# 2. the compilers and the CMake that Kokkos will see
mpiicpx --version; mpiifx --version; cmake --version
# 3. a compute node has no network
srun -A epic -q debug -p u1-compute -n 1 -t 2 git ls-remote https://github.com/kokkos/kokkos.git HEAD
```

Then the same with `gnu` in place of `oneapi` (`module load ufs_ursa.gnu`, `mpic++ --version; mpifort --version`).

What each result means:

- **`module load` fails.** It is the weather model's file and its environment, so this is a finding about `develop` on Ursa. The file reads `<name>_ver` variables before its own defaults (`cmake_ver`, `esmf_ver`, …): a toolchain's `module_env` sets one without editing the file, as in `--override toolchains:oneapi:module_env:cmake_ver=<version>`.
- **`module avail` lists one of the four packages.** The environment has it after all, the model's `find_package` will take it, and the gate that says it was fetched will fail (section 5). Remove that gate from `applications.cece.configure_gates`.
- **Both ESMF variables are empty.** The one-tree build finds ESMF the way the weather model does, through `FindESMF.cmake` in `$ESMF_ROOT/cmake` or `$esmf_ROOT/cmake`, and will stop there (section 4). The two models' own builds are not affected.
- **`git ls-remote` answers from the compute node.** The node has a network after all. Nothing changes in the run: the compute-node configures still pass `-DFETCHCONTENT_FULLY_DISCONNECTED=ON`, which forbids any download, so the builds prove the same thing.

## 3. The standard run

```bash
uv run ufs-chem-assay run --config-file=config/ursa-wm.yaml \
  --application "cece catchem" --toolchain all \
  --stage source --stage build --stage test
uv run ufs-chem-assay watch --only tests
uv run ufs-chem-assay report --only tests
```

`run` renders `$ROOT/graph.json` and starts the first ready wave; `watch --only tests` drives the task graph to completion and evaluates each test job when it leaves the queue. Toolchains share zero edges, and a failed node blocks only what depends on it. `--toolchain gnu` runs one of them; `--application cece` one model; `--stage build --stage test` skips a source stage that already ran.

**The build stage** loads `ufs_ursa.<toolchain>` from the fetched directory and nothing else, then:

- **CECE** configures and compiles on a compute node in one `sbatch` job (`02-build-cece-<toolchain>.sbatch`), with `-DCECE_BUILD_TESTING=OFF` (GTest and RapidCheck are fetched at configure time) and `-DFETCHCONTENT_FULLY_DISCONNECTED=ON`. Kokkos, kokkos-kernels and ArborX are built there from `$ROOT/<toolchain>/CECE/deps`. Once that job succeeds, `02-build-finish-cece-<toolchain>.sh` finishes the same build directory on the login node with the test stack on and `-DFETCHCONTENT_FULLY_DISCONNECTED=OFF`, which is what the tests need.
- **CATChem** is one build, whole, on a compute node: Kokkos, MUSICA (MechanismConfiguration, micm, miam, TUV-x) and its tests, from `$ROOT/<toolchain>/CATChem/deps`. MUSICA on a compute node is allowed only because `fetch_deps` is on.

Each configure log is checked before anything is compiled:

| Line required in `configure.log`                      | What it says                                           |
| ----------------------------------------------------- | ------------------------------------------------------ |
| `CECE dependency ESMF: system`                        | ESMF is the environment's                              |
| `CECE dependency fetched sources:`                    | CECE read its `deps/`                                  |
| `CECE dependency Kokkos: FetchContent`                | Kokkos is built in tree: the environment has none      |
| `CECE dependency mdspan: bundled with fetched Kokkos` | and so is mdspan                                       |
| `CECE dependency yaml-cpp: submodule`                 | CECE's own `extern/yaml-cpp`: the environment has none |
| `Using fetched dependency sources`                    | CATChem read its `deps/`                               |
| `fetching and building Kokkos`                        | CATChem builds Kokkos in tree                          |

The first two and the last two are the adapters' own under `fetch_deps`; the three in between are `applications.cece.configure_gates`.

**The test stage** submits one job per model and toolchain and returns; `watch --only tests` evaluates each job when it leaves the queue, and `report --only tests` prints the same from the files later. Cancelling and resubmitting a test job, and its files, are as in [kokkos-runbook.md](kokkos-runbook.md), section 3.

## 4. The one-tree build

```bash
uv run ufs-chem-assay run --config-file=config/ursa-wm.yaml \
  --application wm-tree --toolchain all --stage build
```

`wm-tree` is a CMake project shipped with the harness. Its top does what the weather model's top level does before it adds a component (MPI, NetCDF, a static ESMF), sets what the weather model's CATChem block sets, and adds the two checkouts with `add_subdirectory`, CECE first (`applications.wm-tree.order`). It clones and fetches nothing: it builds from the checkouts and the `deps/` directories the source stage left, in a Release build, on a compute node, fully disconnected. It needs the two source stages and nothing else, so run it whatever the tests say.

Before the configure the stage requires both checkouts and that the two `deps/manifest.txt` files name one Kokkos commit: one tree builds one Kokkos, the first model's. The configure log, `$ROOT/<toolchain>/wm-tree/build/configure.log`, must hold both models' fetched-sources lines and `CECE libraries: STATIC`: as a component of a host, CECE builds `cece_core` and `cece_driver` as static libraries and leaves its standalone C++ driver out. It must also hold `CECE yaml-cpp namespace: cece_yaml`: the tree has one yaml-cpp, the one CECE builds from its submodule, CATChem and MUSICA link it too, and it is compiled into a namespace of its own so that it can be linked beside the yaml-cpp inside the static ESMF.

Reading a failure, from the top of the log down:

- **Before either model is added** (MPI, NetCDF or ESMF not found). The project's lookups stand in for the weather model's. ESMF needs `$ESMF_ROOT/cmake` or `$esmf_ROOT/cmake` (check 1 of section 2).
- **Inside the second model.** Two models in one tree share target names, options and one Kokkos, and the second one added meets what the first one defined. The message names the target or the package. The other order is one override: `--override 'applications:wm-tree:order=[catchem, cece]'`.
- **In the compile.** A source that built by itself and does not in the tree was compiled with the other model's options or against its Kokkos: compare the Kokkos lines of this log with those of the model's own `configure.log`.
- **`TIMEOUT`.** `build_minutes` is at the `debug` QOS's cap: `--override slurm:qos=batch applications:wm-tree:build_minutes=90` gives the real time, which is also what the weather model's own compile job will need for these two components.

A pass means the two models configure and build in one tree in the weather model's environment. It does not apply the weather model's compiler flags (its `cmake/<suite>.cmake` adds, among others, `-real-size 64` for the Intel compilers to every component), link an executable or run anything. The flags can be tried through `applications.wm-tree.cmake_args`, as in `-DCMAKE_Fortran_FLAGS=-real-size 64` under the `oneapi` toolchain.

## 5. When something fails

- **`configure gate failed: CECE dependency Kokkos: FetchContent`** (or the mdspan or yaml-cpp gate). The configure found the package in the environment. That is good news about the environment: remove the gate, and see section 7.
- **`configure gate failed: … fetched sources`.** The model did not read its `deps/`: the checkout is at a commit without the lines in its `CMakeLists.txt`, or the source stage did not run for this toolchain.
- **`configure gate failed: CECE libraries: STATIC`.** CECE is at a commit from before it built static libraries inside a host, or something set `BUILD_SHARED_LIBS` or `CECE_LIBRARY_TYPE`. With shared libraries the oneapi build stops at `Linking CXX shared library libcece_core.so` with `icpx: error: unknown argument: '-cxxlib'`: the weather model finds ESMF as a static library with ESMF's own `FindESMF.cmake`, which puts the Fortran driver's link options on the `ESMF::ESMF` target, and a shared library is linked by the C++ driver. The gnu build does not show it.
- **`configure gate failed: CECE yaml-cpp namespace: cece_yaml`.** CECE is at a commit from before it named its yaml-cpp, or something set `CECE_YAML_CPP_NAMESPACE`. The static `libesmf.a` holds a yaml-cpp of its own in the namespace `YAML`; with CECE's in the same namespace the oneapi build stops at `Linking Fortran executable bin/cece_nuopc_app` with `multiple definition of` `YAML::Tag::Tag(YAML::Token const&)`, naming `libyaml-cpp.a(tag.cpp.o)` and `libesmf.a(tag.o)`. The gnu build passes, by which archive members its linker takes.
- **The source stage stops in a fetch script.** The script names the directory and both refs when a `deps/<name>` is at another commit than its table says (a `deps/` kept from before a pin moved): delete that directory and run the stage again. The script deletes nothing it did not create.
- **`… is at … and the run config pins …`.** An existing clone is not at the config's commit: `--override applications:cece:update_source=true` (or `applications:catchem:…`) checks it out.
- **A compute-node configure stops at a dependency whose source directory is not populated.** The model wanted a source its script does not fetch. The name in the message is the missing row of the script's table; `applications.<name>.build_node: login` builds on the login node while that is sorted out.
- **A compute build job ends in `TIMEOUT`.** Kokkos, micm and TUV-x are now part of the build. Raise `build_minutes`; past 30 it needs `--override slurm:qos=batch` as well.
- **TUV-x cannot find NetCDF.** Its configure says which way it looked (`reusing NetCDF targets from parent project` or `locating via pkg-config`); the second needs `netcdf.pc` and `netcdf-fortran.pc` on `PKG_CONFIG_PATH` after the module load.
- **A test job fails.** As in [kokkos-runbook.md](kokkos-runbook.md), section 5. CECE's job asks for 24 tasks at 2 cores each on one node: `sinfo -p u1-compute -o '%c'` shows a node's cores, and `--override applications:cece:tests:cpus=1` halves the request.

## 6. Sending the results

`ops/assay-transfer.sh <run config>` zips the current graph run's logs, rendered scripts, records, test runs, CMake caches and report into one payload, for a run config that names a `transfer.git.dir`. A personal file does that without a copy of the template:

```yaml
# config/ursa-wm.local.yaml (gitignored)
extends: config/ursa-wm.yaml
root_dir: <your root>
transfer:
  git:
    dir: <a directory in a git checkout that is pushed off the machine>
```

The transfer holds each `configure.log`, which is where the findings of a first run are.

## 7. When this config is no longer needed

The gates double as the retirement signal. When the weather model's `develop` moves its Ursa files to a stack that has Kokkos, each model's `find_package` wins over its `deps/`, the `FetchContent` gates fail, and the failure says the fetched sources are no longer needed there. A branch `ref` follows that change by itself; a full commit id under `modulefiles_repo.ref` holds the environment still while something else is being compared.

## What to record after the first run

- The `modulefiles:` commit line of each toolchain's source stage.
- What the three checks of section 2 showed, per toolchain.
- The `Found ESMF` and Kokkos lines of each `configure.log`, and the compiler Kokkos reported.
- The wall time of each compute build job against `build_minutes`, and of the `wm-tree` build.
- The pass counts per model and toolchain, and any test that fails under one compiler only.
- For `wm-tree`: how far it got, and the first error if it stopped.

______________________________________________________________________

## 8. Full UFS Weather Model regression test (`ufs-weather-model` via `rt.sh`)

`config/ursa-wm-rt.yaml` (Ursa) and `config/gaea-c7-wm-rt.yaml` (Gaea C7) build and run UFS Weather Model regression test targets (starting with `catchem_control`) using the checkout's own `tests/rt.sh` and `modulefiles/ufs_<platform>.<compiler>.lua`.

- **Source stage (login node)**: clones/updates `ufs-weather-model` recursively at `ref`, verifies `tests/rt.sh`, `tests/rt.conf` and each submodule in `required_submodules` (default `[CECE, CATChem]`; each must hold a `CMakeLists.txt`), and — with `fetch_deps: true` — runs `CECE/scripts/fetch_deps.sh` and `CATChem/util/fetch_deps.sh`, for the listed ones only, so `rt.sh`'s compute-node compile succeeds offline against spack-stack 2.1.1. A checkout without CECE (upstream develop with CATChem develop, for a baseline) sets `required_submodules: [CATChem]`; `[]` requires none.
- **Test stage (self-scheduled `local` node)**: generates the test run's `rt.conf` and `wm-run-env.yaml` in its directory via `ufs-chem-assay prepare-wm-rt --test-run-id <id>` (never editing tracked checkout files), runs `tests/rt.sh -a <account> -k -l <rt.conf>`, and evaluates `RegressionTests_<platform>.log` + `sacct` (routing Gaea C7 compile jobs to `-M es` and compute test jobs to `-M c7`) into standard `tests.xml`, `tests.yaml` and `benchmark.csv` in the test run's own directory, `<root>/runs/<run id>/tests/<toolchain>/ufs-weather-model/<test run id>/` (`begin-tests` starts it before `rt.sh`), and a row in `<tests_root>/benchmarks.csv`.
- **Curated transfer artifacts**: post-run evaluation stages `wm-summary.yaml`, `rt.conf`, `RegressionTests_<platform>.log`, `compile_*/{out,err}`, and per-target `{out,err,job_card,ufs.configure,fd_ufs.yaml,PET*.ESMF_LogFile,ESMF_Profile.summary}` into the test run's `wm-artifacts/` (excluding multi-GB NetCDF/restart files). Each test run keeps its own: a later run never replaces them. `ufs-chem-assay transfer` enforces `transfer.git.max_mb` (default `25.0` MiB; `null` disables) before committing or pushing.

### Running on Ursa or Gaea C7

```bash
# Ursa (substitute config/gaea-c7-wm-rt.yaml on Gaea C7)
uv run ufs-chem-assay run --config-file=config/ursa-wm-rt.yaml \
  --stage source --stage test --dry-run

uv run ufs-chem-assay run --config-file=config/ursa-wm-rt.yaml \
  --stage source --stage test --watch

uv run ufs-chem-assay report --only tests
```

To skip baseline comparison during bring-up, pass `--override applications:ufs-weather-model:skip_baseline=true` (`-w`). To create new baselines (`-c`) or compare against newly created baselines (`-m`), pass `--override applications:ufs-weather-model:create_baseline=true` or `--override applications:ufs-weather-model:compare_new_baseline=true` (`keep_rundir: true` passes `-k` by default so `RUNDIR_ROOT` is preserved for artifact staging). To sweep variants (such as threading on/off via `test_vars: {THRD: '2'}` or `compile_args: [-DOPENMP=OFF]`), uncomment the `builds:` block in the run config (or a personal `.local.yaml` extending it) and select `--build all`; variants are automatically chained sequentially in `graph.json` so `rt.sh`'s `tests/lock` never collides.

### When `rt.sh` says `BASELINE NOT IDENTICAL`: the harness's comparison

`evaluate-tests` compares each test's kept run directory against the baseline directory `rt.sh` itself used, with the test's own `LIST_FILES` and nccmp settings, and says which variables differ and by how much. It reports beside `rt.sh`'s verdict and never changes it: `tests.xml`, the ledger and the exit status stay `rt.sh`'s. The harness never stores, copies or publishes weather-model baselines.

- **Which baseline directory.** `rt.sh`'s own `baseline dir = ` line, from `logs/log_<machine>/rt_<test>.log` (then `run_<test>.log`). The kinds follow `rt.sh`: `rtpwd` (its staged default, with `BL_DATE`, or an `RTPWD` from `test_env`), `new_baseline` (`-m`), and `override` when you set `comparison.baseline_dir`, a root laid out like `RTPWD` (`<baseline_dir>/<CNTL_DIR>_<compiler>/`).

- **How it compares.** NetCDF members by `rt.sh`'s nccmp rules (data of every variable, the variable names, global attributes unless `CMP_DATAONLY`, minus `nccmp_exclude`/`nccmp_exclude_attr`, NaN never equal to NaN), at zero tolerance; GRIB members and `coupler.res` byte for byte, as `rt.sh`'s `cmp`. `atol`/`rtol` add a within-tolerance answer beside the exact one. Format, dimensions, dtype and variable attributes do not decide the verdict (`rt.sh` passes no `-m`); they are reported as metadata changes.

- **What it writes**, under the test run's `wm-artifacts/<test>/`:

  - `baseline-comparison.csv`: one row per member and variable, with `rt.sh`'s own per-member verdict (`rt_verdict`, from its ` Comparing ...` lines), the harness's (`passed`), and `parity`;
  - `metadata-changes.csv`: every format, dimension, dtype or attribute change, with both values (a `checksum` attribute only when the data is identical);
  - `nccmp/<member>_nccmp.log`: `rt.sh`'s own nccmp output, `RESTART/` kept;
  - and a `tests_comparison` entry in `wm-artifacts/wm-summary.yaml`.

  All of it rides in a `transfer` payload, so `report --transfer` shows it off-cluster too.

- **When it is skipped**, with the reason in `report`: `compile_only`, `skip_baseline`, `keep_rundir: false`, `comparison.enabled: false`, `create_baseline` without `against_staged_when_creating` (`rt.sh` compared nothing), a missing run directory or `wm-run-env.yaml`. A test definition the harness cannot read statically (a value that needs the shell) is an `error` with the file and key. Neither ever fails the stage.

`report --only tests` then prints, per test:

```text
  comparison catchem_control_oneapi: baseline <DISKNM>/NEMSfv3gfs/develop-20261124/catchem_control_oneapi (rtpwd default, BL_DATE 20261124); 1 of 40 member(s) differ
    atmf000.nc (rt.sh NOT IDENTICAL): so2 1.2e-05, o3 3.4e-08
    metadata changed: 1 (atmf000.nc: so2 units 'kg/kg' -> 'ug/kg')
```

A `tests-parity` issue means the harness and `rt.sh` disagree on a member's verdict. That is a harness bug to report, not a model result; the run's verdict is still `rt.sh`'s.

Useful overrides:

```bash
# Bias maps of the differing variables, in the test run's wm-plots/<test>/
--override applications:ufs-weather-model:comparison:plot=differing
# Only variables differing by more than 1e-6 + 1e-3 * |baseline max| are plotted
--override applications:ufs-weather-model:comparison:plot_atol=1e-6 \
           applications:ufs-weather-model:comparison:plot_rtol=1e-3
# A within-tolerance answer beside the exact one
--override applications:ufs-weather-model:comparison:rtol=1e-12
# With -c, compare the new run against the staged baseline anyway
--override applications:ufs-weather-model:create_baseline=true \
           applications:ufs-weather-model:comparison:against_staged_when_creating=true
# Against another baseline root laid out like RTPWD
--override applications:ufs-weather-model:comparison:baseline_dir=/path/to/baselines
```

**Plots.** One map per differing variable over the threshold, at most `plot_max_variables` per member, largest difference first: the first time and lowest model level, on `lon`/`lat` with coastlines for write-component files (`atmf*`, `sfcf*`), on the index axes for restart tiles. On a node without network and without the Natural Earth cache, a map is drawn without coastlines rather than skipped. The color scale is symlog by default: symmetric at the exact largest difference, with a linear core `plot_decades` (4) decades below it, so a difference of a few units still shows beside a hotspot of thousands; `plot_scale=linear` draws the plain scale. `wm-plots/` is never part of the git `transfer` payload; the run zip `transfer` puts in the output store has it (`fetch-transfer <graph run id> --dest .transfers` on the laptop). Follow-up: restart tiles are not drawn geographically; that needs each tile's grid file from the run's `INPUT/`.

**Getting the comparison output.** The compared tests' CSVs, nccmp logs and plots are in the run zip `transfer` puts in the output store (`fetch-transfer <graph run id> --dest .transfers`), and its manifest counts what differs per test without a download (`fetch-transfer --list`). The separate `comparison.zip` upload (`comparison.upload_evaluation`) was removed: a run config that still sets the key is refused. The `comparison.zip` objects already in the store are left there.

**Where it runs.** Inside `evaluate-tests` on the login node, where the self-scheduled test stage already runs, with dask's threaded scheduler over `chunks="auto"`. The time and peak memory for `catchem_control` at C96 on Ursa are still to be measured; if they are too much for login-node policy, the comparison moves to its own Slurm job.

### Transferring and inspecting off-cluster

```bash
uv run ufs-chem-assay transfer --config-file=config/ursa-wm-rt.local.yaml --name wm-run-1
# Off-cluster:
uv run ufs-chem-assay report --transfer path/to/wm-run-1.zip
```
