# Agent guide

> How to work in **ufs-chem-assay**, the test harness for the UFS chemistry applications. Every coding agent reads this file. `CLAUDE.md` imports it, so Claude Code reads it too.
>
> [`README.md`](README.md) is the user manual: setup, the CLI, run configs. This file is about how the code is written.

______________________________________________________________________

## ✅ Before you finish

Every change passes all three checks:

```sh
uv run pytest src/tests/ufs_chem_assay --cov -q   # 100% coverage, no exceptions
uv run pre-commit run --all-files                 # ruff, mypy, vulture, codespell, ...
uv run pre-commit run --files <new files>         # untracked files are not in --all-files
```

When a change touches the driver path (runner, stages, suites, combos), also run:

```sh
uv run pytest src/tests/test_driver_combos.py --dry-run --suite-config=<suite>-suite.yaml
```

Every suite should pass `--dry-run`. The integration check is `simple-maccity-suite.yaml` run for real, without `--dry-run`.

______________________________________________________________________

## 🧱 Code conventions

### 1. No orphaned globals

A module's constants never sit loose at the top of the module. That covers names, paths, column lists, limits, separators and regexes. They live on **one frozen pydantic model of the module's own**:

```python
class TransferStoreConventions(StrictModel):
    """How run zips are laid out in the output store."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    digest_chars: int = Field(
        12, description="How many hex characters of a run zip's digest its name carries"
    )
    roots_dirname: str = Field("roots", description="The output store's directory of run zips")

    @property
    def run_zip(self) -> re.Pattern[str]:
        """A run zip's name: <name>.<digest>.zip (derived, so it follows digest_chars)."""
        return re.compile(
            rf"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\.(?P<digest>[0-9a-f]{{{self.digest_chars}}})\.zip"
        )


TRANSFER_STORE_CONVENTIONS = TransferStoreConventions()
```

| Rule               | Detail                                                                                                                             |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------- |
| **Naming**         | Class `<Name>Conventions`, one instance `<NAME>_CONVENTIONS`                                                                       |
| **Config**         | `ConfigDict(extra="forbid", frozen=True)`                                                                                          |
| **Fields**         | Every one has `Field(..., description=...)`; regexes are `re.Pattern[str]`                                                         |
| **Derived values** | A `@property` on the model, so the link between values stays                                                                       |
| **Shared names**   | Names used across the harness go on `models.conventions.CONVENTIONS` (spell environment variables with `CONVENTIONS.env_var(...)`) |
| **In tests**       | Patch the instance with `model_copy(update={...})`, never one attribute                                                            |

**Enforced by** `src/tests/ufs_chem_assay/test_module_globals.py`. Its allowlist is the only exception, and each entry says why:

- type aliases;
- loggers;
- process state (`logs._command`);
- the tables of live objects the harness dispatches through (`cli.main.COMMANDS` / `HANDLERS`, `applications.registry.REGISTRY`).

Don't grow the allowlist to make the test pass.

### 2. Pydantic models, not dataclasses

- Structured data is a pydantic model, usually `models.base.StrictModel`, which rejects unknown keys. **No `dataclasses`, anywhere in `src/`**, tests included.
- Every field has a description: `x: int = Field(description="...")`.
- Frozen where nothing should change it. Change a copy with `model.model_copy(update={...})`, the pydantic counterpart of `dataclasses.replace`.

**Enforced twice:** by the `no-dataclasses` pre-commit hook on every commit, and by `src/tests/ufs_chem_assay/test_combos.py::test_no_dataclasses_anywhere_in_src` in the test suite.

### 3. Types

- Fully typed, and `mypy` passes.
- Avoid `Any` wherever a real type can be written.
- Dispatch on a `@unique` `StrEnum`, never on string comparisons. See `cli.main.Command`.

### 4. Logging, never `print`

Use the harness logger, `logs.get_logger(__name__)`. `print` is a lint error (ruff `T20`) everywhere except the CI helper scripts.

### 5. Test-driven

- Red, green, refactor: write the failing test first, then the fix.
- Harness tests live in `src/tests/ufs_chem_assay/`.
- Coverage stays at **100%** (`fail_under = 100`).

### 6. Docs follow the code

- A change to behaviour, the CLI, a run-config key, a setting or the API updates [`README.md`](README.md) in the same change.
- The docs' YAML snippets are tested against the real models, so keep them valid.

### 7. Markdown prose: unwrapped

- Don't hard-wrap Markdown prose: write one paragraph or list item per line and let editors and GitHub wrap it.
- Don't rewrap a paragraph that is already wrapped when editing it; pre-commit unwraps it automatically.
- **Enforced by** `mdformat --wrap no` in pre-commit (with `mdformat-gfm` and `mdformat-frontmatter`), covering all Markdown except `CHANGELOG.md`. Python code blocks inside Markdown are formatted to 100 columns by `ruff format`.

______________________________________________________________________

## 🚧 Boundaries

|                                                  |                                                                                                                                  |
| ------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| 🔌 **No dependency on ufs-chem-coupling-protos** | The harness has an adapter *for* it (`applications/ufs_chem_coupling_protos/`), but must never need it to import, build or test. |
| 🙅 **Agents don't commit, push or post**         | The maintainer commits and pushes. Leave changes in the working tree and propose a message.                                      |
| 📝 **Conventional commits**                      | `feat: …`, `fix: …`, `refactor: …`, `docs: …`. A commit-msg hook enforces them, and semantic-release versions from them.         |
| 🐞 **Known bugs**                                | Don't add driver bugs to the README's known bugs unless the maintainer asks.                                                     |

______________________________________________________________________

## 🗺️ Where things are

| Path                              | What                                                                         |
| --------------------------------- | ---------------------------------------------------------------------------- |
| `src/cli/`                        | The `ufs-chem-assay` command: run configs, stages, the task graph, scheduler |
| `src/applications/`               | One adapter per application (CECE, CATChem, monetio, ufs-weather-model, ...) |
| `src/models/`                     | Shared models: `StrictModel`, `CONVENTIONS`, suite configs                   |
| `src/transfer/`                   | Transfer payloads, the output store, fetch                                   |
| `src/tests/ufs_chem_assay/`       | The harness's own tests                                                      |
| `src/tests/test_driver_combos.py` | The driver combination tests the harness runs                                |
| `.agents/skills/`                 | Agent skills: `read-assay-transfer`, `analyze-wm-comparison`                 |
