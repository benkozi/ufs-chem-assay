# CHANGELOG

<!-- version list -->

## v0.1.0-rc.17 (2026-12-16)

### Features

- **ufs-weather-model**: Compare rt.sh output against baselines, with one directory and zip per run
  ([#62](https://github.com/benkozi/ufs-chem-assay/pull/62),
  [`d9b5344`](https://github.com/benkozi/ufs-chem-assay/commit/d9b5344d4189a3048bcd018392122129ce22021a))


## v0.1.0-rc.16 (2026-12-11)

### Chores

- **ci**: Bump astral-sh/setup-uv from 10.4.0 to 10.4.2 in the actions group
  ([#58](https://github.com/benkozi/ufs-chem-assay/pull/58),
  [`0b59541`](https://github.com/benkozi/ufs-chem-assay/commit/0b5954122d0f56f47d4557ba01de562db8896628))

- **deps**: Bump the python group with 4 updates
  ([#59](https://github.com/benkozi/ufs-chem-assay/pull/59),
  [`9f7368c`](https://github.com/benkozi/ufs-chem-assay/commit/9f7368c739525b0b11781647107e89716dafba5a))

### Features

- Add ufs-weather-model application to run catchem_control via rt.sh on Ursa and Gaea C7
  ([#60](https://github.com/benkozi/ufs-chem-assay/pull/60),
  [`d025701`](https://github.com/benkozi/ufs-chem-assay/commit/d025701bbaa171d1c09af87eb47064805ea462f0))


## v0.1.0-rc.15 (2026-12-09)

### Features

- Add non-blocking DAG task graph driven by watch
  ([#57](https://github.com/benkozi/ufs-chem-assay/pull/57),
  [`fe10335`](https://github.com/benkozi/ufs-chem-assay/commit/fe10335d016e5be1996e0157d5552f5832a127d3))


## v0.1.0-rc.14 (2026-12-07)

### Features

- Build and test CECE and CATChem in the UFS weather model's environment on Ursa
  ([#55](https://github.com/benkozi/ufs-chem-assay/pull/55),
  [`14b2987`](https://github.com/benkozi/ufs-chem-assay/commit/14b2987dae80cf0406c77f77e60f8f0a5e7993ef))


## v0.1.0-rc.13 (2026-12-01)

### Chores

- **ci**: Bump astral-sh/setup-uv from 10.3.3 to 10.4.0 in the actions group
  ([#49](https://github.com/benkozi/ufs-chem-assay/pull/49),
  [`e1fc322`](https://github.com/benkozi/ufs-chem-assay/commit/e1fc322e0aaf6d216f2c97eeb606ed02499f60da))

- **deps**: Bump the python group with 5 updates
  ([#50](https://github.com/benkozi/ufs-chem-assay/pull/50),
  [`e36c00e`](https://github.com/benkozi/ufs-chem-assay/commit/e36c00e558d973c3609616d2e710022f5036875d))

### Features

- Build and test ufs-chem-coupling-protos on Gaea C7
  ([#52](https://github.com/benkozi/ufs-chem-assay/pull/52),
  [`9d0d609`](https://github.com/benkozi/ufs-chem-assay/commit/9d0d6093b9c80648362a38aaf67fd7afd7efc981))


## v0.1.0-rc.12 (2026-11-24)

### Chores

- **deps**: Bump the python group with 3 updates
  ([#47](https://github.com/benkozi/ufs-chem-assay/pull/47),
  [`94bfb47`](https://github.com/benkozi/ufs-chem-assay/commit/94bfb474da78c82a5ea2fb2048c4fa4a305bcf6f))

### Features

- Build/test with kokkos on HPC ([#48](https://github.com/benkozi/ufs-chem-assay/pull/48),
  [`695ba00`](https://github.com/benkozi/ufs-chem-assay/commit/695ba00bf51c9cc484a0ad0e5344a5f875105328))


## v0.1.0-rc.11 (2026-11-13)

### Chores

- **deps**: Bump the python group with 4 updates
  ([#44](https://github.com/benkozi/ufs-chem-assay/pull/44),
  [`55d71df`](https://github.com/benkozi/ufs-chem-assay/commit/55d71df976cbe8e751c50443a31dcfbb61a218b9))

### Features

- Add monetio application adapter and aeronet suite
  ([#45](https://github.com/benkozi/ufs-chem-assay/pull/45),
  [`ac79bd7`](https://github.com/benkozi/ufs-chem-assay/commit/ac79bd71476dc66f53813fec1564e914e2200e5f))


## v0.1.0-rc.10 (2026-11-05)

### Chores

- **ci**: Bump astral-sh/setup-uv from 10.3.2 to 10.3.3 in the actions group
  ([#38](https://github.com/benkozi/ufs-chem-assay/pull/38),
  [`58d9e6e`](https://github.com/benkozi/ufs-chem-assay/commit/58d9e6e0d045b2630793bd5208a08e53b29e5111))

- **deps**: Bump the python group with 8 updates
  ([#39](https://github.com/benkozi/ufs-chem-assay/pull/39),
  [`799a2b4`](https://github.com/benkozi/ufs-chem-assay/commit/799a2b4adf097492f8721274d82ebbf7f1b23172))

### Features

- Async HPC runs with multiple suites ([#40](https://github.com/benkozi/ufs-chem-assay/pull/40),
  [`265e783`](https://github.com/benkozi/ufs-chem-assay/commit/265e7830049205b83cb6b6d19c10d231daddb48c))


## v0.1.0-rc.9 (2026-11-04)

### Chores

- **ci**: Bump astral-sh/setup-uv from 10.3.0 to 10.3.2 in the actions group
  ([#37](https://github.com/benkozi/ufs-chem-assay/pull/37),
  [`96982c4`](https://github.com/benkozi/ufs-chem-assay/commit/96982c48d610f9123c73abee185019af4153ac4e))

- **deps**: Bump the python group across 1 directory with 6 updates
  ([#36](https://github.com/benkozi/ufs-chem-assay/pull/36),
  [`8a047ef`](https://github.com/benkozi/ufs-chem-assay/commit/8a047efa00bd2d53ff0067cea14aa9ed19cea08c))

### Features

- Global anthropogenic CECE use case integration
  ([#35](https://github.com/benkozi/ufs-chem-assay/pull/35),
  [`6f50083`](https://github.com/benkozi/ufs-chem-assay/commit/6f50083b6683536152d7e61d27afb43a443820df))


## v0.1.0-rc.8 (2026-10-16)

### Bug Fixes

- Codeql and dependabot alerts ([#31](https://github.com/benkozi/ufs-chem-assay/pull/31),
  [`90e364a`](https://github.com/benkozi/ufs-chem-assay/commit/90e364a996fbb55a1a6918eab878e703a4106c00))


## v0.1.0-rc.7 (2026-10-16)

### Bug Fixes

- **ci**: Add retry for psr pulls ([#29](https://github.com/benkozi/ufs-chem-assay/pull/29),
  [`67c76e3`](https://github.com/benkozi/ufs-chem-assay/commit/67c76e37ec69f7ec6f75fdaede83fb8bb7587d97))


## v0.1.0-rc.6 (2026-10-16)

### Bug Fixes

- **deps**: Bump the python group across 1 directory with 13 updates
  ([#26](https://github.com/benkozi/ufs-chem-assay/pull/26),
  [`18d0a61`](https://github.com/benkozi/ufs-chem-assay/commit/18d0a61ba8471bb83dcf56ed5f3188102b0f535a))

### Chores

- **ci**: Bump the actions group with 2 updates
  ([#25](https://github.com/benkozi/ufs-chem-assay/pull/25),
  [`c796045`](https://github.com/benkozi/ufs-chem-assay/commit/c79604588050ba25337ab4cfc04a43b50a5d68db))

### Continuous Integration

- **fix**: Prevent integration cancellation
  ([#27](https://github.com/benkozi/ufs-chem-assay/pull/27),
  [`8bd414f`](https://github.com/benkozi/ufs-chem-assay/commit/8bd414fe6b6a07cd5a04b7a5a7dd1a9e73e530f1))


## v0.1.0-rc.5 (2026-10-15)

### Documentation

- Add SI disclosure ([#23](https://github.com/benkozi/ufs-chem-assay/pull/23),
  [`1e699cf`](https://github.com/benkozi/ufs-chem-assay/commit/1e699cf5742f941d74e4d71c539f39e76c27a06b))

### Features

- Add baseline syncing utility ([#24](https://github.com/benkozi/ufs-chem-assay/pull/24),
  [`c0917de`](https://github.com/benkozi/ufs-chem-assay/commit/c0917de01106ef5b300171ce16fae2e47b771006))


## v0.1.0-rc.4 (2026-10-08)

### Features

- Remove concept of "examples" ([#21](https://github.com/benkozi/ufs-chem-assay/pull/21),
  [`e55018b`](https://github.com/benkozi/ufs-chem-assay/commit/e55018b9198af63110fb69b910178390a2784bf6))


## v0.1.0-rc.3 (2026-10-07)

### Features

- Add initial s3 integration ([#20](https://github.com/benkozi/ufs-chem-assay/pull/20),
  [`d2fac3e`](https://github.com/benkozi/ufs-chem-assay/commit/d2fac3ed587a4bef2038d7ffbfea1b8fbfea90cb))


## v0.1.0-rc.2 (2026-10-06)

### Documentation

- Remove design mention ([#4](https://github.com/benkozi/ufs-chem-assay/pull/4),
  [`44cf5ea`](https://github.com/benkozi/ufs-chem-assay/commit/44cf5eaf49e2e7ecc73dce43fc24e74e2c322296))

### Features

- Add python-semantic-release support ([#18](https://github.com/benkozi/ufs-chem-assay/pull/18),
  [`e7a4506`](https://github.com/benkozi/ufs-chem-assay/commit/e7a4506ac5945b13ad0e048d838652caa7ddadb4))

- Application agnostic ([#15](https://github.com/benkozi/ufs-chem-assay/pull/15),
  [`aecf711`](https://github.com/benkozi/ufs-chem-assay/commit/aecf711281c088e309b1e30d6074408abb2ce50c))

- Rename repository to ufs-chem-assay ([#3](https://github.com/benkozi/ufs-chem-assay/pull/3),
  [`561f2bb`](https://github.com/benkozi/ufs-chem-assay/commit/561f2bb4f4624afabcf809c0e5b90cbc2b0de63b))

- Run on RDHPC ([#6](https://github.com/benkozi/ufs-chem-assay/pull/6),
  [`28f00a4`](https://github.com/benkozi/ufs-chem-assay/commit/28f00a47e4f85cb68294add8afec12c75b4e2708))

- Run simple CECE example in CI ([#2](https://github.com/benkozi/ufs-chem-assay/pull/2),
  [`cde580f`](https://github.com/benkozi/ufs-chem-assay/commit/cde580fbe1b70f56861070a76b7f3ae1082e1b95))


## v0.1.0-rc.1 (2026-07-27)

- Initial Release
