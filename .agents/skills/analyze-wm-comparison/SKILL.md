---
name: analyze-wm-comparison
description: Analyze how a ufs-weather-model regression test run differs from its baseline, from the harness's own comparison (baseline-comparison.csv, the wm-plots/ bias maps, wm-summary.yaml) in a run's transfer zip, and write it up as a report with charts and maps or a short issue comment. Use this whenever a weather-model test reports "BASELINE NOT IDENTICAL" or the user asks why a run differs from its baseline, how large or where the differences are, whether a difference is intended or round-off, or asks for a baseline-differences report, plots of the differences, or an update for an issue about them, even if they only give a graph run id. It reads and fetches only; it never changes a baseline, a run config or an application, and never commits, pushes or posts.
---

# Analyze a weather-model baseline comparison

This is a procedure for a person or a coding agent of any kind. It starts where the transfer-reading skill ([read-assay-transfer](../read-assay-transfer/SKILL.md)) leaves off: that one says what a run did and whether it passed; this one says how a weather-model run's output differs from its baseline, where, and why, and writes that up. The file is an Agent Skill under `.agents/skills/`; `.claude/skills/analyze-wm-comparison/SKILL.md` points here.

When `rt.sh` compares a test with its baseline (`-m` against a baseline it created with `-c`, or the official one), it says only `IDENTICAL` or `NOT IDENTICAL`. The harness's evaluation compares every baseline file again, variable by variable, and stages under the test run's `wm-artifacts/<test>/`:

- `baseline-comparison.csv`: one row per member (file) and variable, with difference statistics;
- `metadata-changes.csv`: attributes and dimensions that differ;
- `nccmp/`: `rt.sh`'s own `nccmp` logs;
- the test's `out`, `err`, `job_card`, `ufs.configure` and `fd_ufs.yaml`, and its PET logs;
- `wm-artifacts/wm-summary.yaml`: the evaluation's summary, beside `rt.conf` and the regression log.

With `comparison.plot: differing`, it also draws a bias map of each differing variable into `wm-plots/<test>/`, which only the run's zip in the output store holds.

## Why the care

A difference report gets read by people deciding whether a model change is right. A confident wrong cause sends them after the wrong code, and a real problem called round-off ships. Most of the steps below exist to keep three kinds of difference apart: round-off (bit-level, both signs, no pattern), an expected change (a source added or removed on purpose), and an unintended one. Name the kind only when the evidence shows it, and call everything else a hypothesis with the observation that would settle it.

## Steps

1. **Fetch the store's zip, and know both sides.** The store's zip has the maps; the git payload does not.

   ```bash
   ops/assay fetch-transfer --list --platform <platform> --dest .transfers
   ops/assay fetch-transfer <graph run id> --dest .transfers
   ops/assay report --transfer .transfers/<name>.zip --against <earlier payload.zip>
   ```

   The report's comparison block names the baseline directory and its kind, how many members differ, and each differing member's five largest variables. Then establish both sides, in a table, before reading a number:

   - **The run:** application commit and harness commit (the report's `ran:` line), and its submodules (`git submodule status` at the end of the source stage's log, `unzip -p <zip> '*/runs/*/logs/01-source*'`).
   - **The baseline:** whatever run created it (`rt.sh -c`), with its own commits from that run's payload. Check that run's source log too: a reused checkout can build something other than the branch's tip (a submodule URL, a pin), and the baseline is then not what its branch says.
   - Everything else that differs between the two: build options, the test's input configuration, the emission or physics options. "Same test name" says nothing about the same inputs.

1. **Size the differences from the table** (see [The comparison table](#the-comparison-table)): per variable, the largest absolute difference over every differing member divided by the baseline's largest absolute value, and per member the share of points that differ. Sort the variables into:

   - **identical** (no differing points anywhere);
   - **round-off size** (relative difference about 10⁻⁵ or less, both signs, mean about zero);
   - **substantive**: everything else, which needs a cause.

   Say in the report what each number is relative to. A variable whose baseline peak is set by something else (PM2.5 by dust, say) looks small relative to its peak and can still be large in absolute terms: give the absolute value too, with its units.

1. **Look at the maps of every substantive variable, at the first output and at the end.** Open the PNGs from `wm-plots/<test>/` (extract into a new empty directory outside every repository). Read [Reading the maps](#reading-the-maps) first. If a variable you need has no map, the per-member limit left it out: see [More maps](#more-maps).

1. **Explain each pattern, using the traps below.** For each substantive variable: where it differs, with which sign, at which time, and what in the two sides' inputs or code would produce that. Read the two sides' configurations at their commits, read-only, from checkouts of the applications (`git show <commit>:<path>`): the payload holds no application input configuration beyond `ufs.configure` and `fd_ufs.yaml`. Compare them key by key, including keys present on one side only, which mean the reader's default on the other.

1. **Check what you are about to claim.** Each number in the write-up against the table, each "where" against a map, each cause against a configuration or code line, and each claim about an input file against the file the run actually read.

1. **Write it up** ([The report](#the-report)), and say what it does not show.

## The comparison table

`baseline-comparison.csv` has one row per `member` and `variable` (and one per member with an empty `variable`, for the file itself). Per row:

- `status` is how the member was compared, and `rt_verdict` what `rt.sh` said of it.
- `data_match` is whether the values agree within the comparison's tolerance.
- `max_abs_diff`, `rmse`, `diff_mean`, `diff_min`, `diff_max`, `diff_median` and `diff_std` are statistics of run minus baseline.
- `n_evaluated` and `n_mismatched` count points, over every dimension (levels included).
- `baseline_abs_max` is the baseline's largest absolute value.
- `plotted` says whether the variable got a map.

A short script reads it; run it with `python3 -I` from a directory of your own, never inside the extracted payload:

```python
import csv, sys

rows = [r for r in csv.DictReader(open(sys.argv[1])) if r["variable"]]
for v in sorted({r["variable"] for r in rows if r["data_match"] == "False"}):
    rs = [r for r in rows if r["variable"] == v]
    rel = max(float(r["max_abs_diff"] or 0) for r in rs) / max(
        float(r["baseline_abs_max"] or 0) for r in rs
    )
    share = {
        r["member"]: float(r["n_mismatched"]) / float(r["n_evaluated"])
        for r in rs
        if r["n_evaluated"]
    }
    print(v, f"{rel:.2g}", {m: f"{s:.1%}" for m, s in share.items() if s})
```

`n_mismatched` counts every level. A share at the first output of about 1/levels times the fraction of the domain where the variable is emitted means the difference is in one level, usually the lowest: a surface process. The number of levels is the length of the history files' pfull dimension.

## Reading the maps

- Each map is run minus baseline at the lowest model level (`pfull` index −1), red where the run is higher. The title's "time 0" is the file's only time: an `atmf000` map is the first output, an `atmf024` map is 24 hours.
- The scale is symlog by default and differs from map to map: read values off each map's own color bar, never compare two maps by color.
- The units are the file's, and differ between variables (a mixing ratio in `ppm` or `ug/kg`, PM in `ug/m3`).
- Restart-tile maps are on the tile's index axes, not longitude and latitude.

## More maps

The evaluation draws at most `plot_max_variables` (20 by default) maps per member, the largest **absolute** difference first. Variables with small values (trace gases next to dust) lose to large ones even when they differ more relative to their peaks. A run evaluated with a lower limit can be evaluated again, while `rt.sh`'s run directory for it still exists (the test run's `wm-rundir.txt` names it; the next run on that machine may delete it):

1. In the run's saved configuration, `runs/<graph run id>/scripts/run-config.yaml`, set `plot_max_variables` higher. The evaluation reads that file, not the run config the run started from.

1. Evaluate it again and upload it again, on the machine:

   ```bash
   ops/assay evaluate-tests --root-dir <root> --run-id <graph run id> --application ufs-weather-model --toolchain <toolchain> --test-run-id <test run id> --exit-status <the ledger's exit_status>
   ops/assay transfer --config-file <run config> --run <graph run id>
   ```

`evaluate-tests` exits with the tests' own status after a successful evaluation (1 for a failed comparison), and with 1 when it cannot evaluate. The ledger (`tests.yaml`) keeps its first `evaluated_at` and benchmark row, so tell the two apart by whether `wm-artifacts/wm-summary.yaml` was rewritten. The upload is a second zip beside the first under `runs/<graph run id>/`; `fetch-transfer` fetches the newest.

## Traps

Each of these cost a wrong conclusion once.

- **Identical meteorology means chemistry does not feed back** to radiation or microphysics in this configuration, so differences stay in the tracers and do not grow chaotically. Say so; it is the first question reviewers ask.
- **Round-off has a look:** both signs side by side, a mean of about zero, only where the variable is emitted or transported, and a relative size of 10⁻⁵ or less. A one-signed patch is not round-off.
- **One-signed patches at fixed places are a source** missing or added on one side (point sources, volcanoes, fires). The largest difference then equals the baseline's own peak there.
- **Configuration drift between two paths to the same inputs.** When one side reads inputs itself and the other gets them through another component or a generated configuration, compare every option of every category. A per-category option dropped on one side (a diurnal cycle, a humidity factor) produces large, regional, local-time-shaped differences that look like a science difference.
- **A sharp step along a meridian is often the line between day and night** at the file's valid time, not a grid seam. Near an equinox that line runs almost exactly north–south, at the longitude where local solar time is 06:00 or 18:00. Chemistry that runs only by day (photolysis, OH scaled by the solar zenith angle) or only by night (NO₃) turns one difference into two different ones on either side of it. It moves with the valid time and is gone from maps averaged over a day.
- **The input file you inspect must be the one the run read.** A test or mock input elsewhere can have the same name and a different grid and content. Check the grid in the name (`x360_y181`) against the arrays, and the global attributes (`source`, `title`), before drawing a conclusion from its values.
- **Two components can read the same input with the same nominal settings** (conservative regridding, linear time interpolation) and still differ: in time stamps, in the handling of the grid's edges, in masks. Same settings do not rule a reader out. Only comparing the fields each side actually used does.
- **A map's absence is not the absence of a difference.** Check `plotted` before saying a variable has no pattern.
- **`rt.sh -c` empties the whole baseline directory before it creates.** Before a new baseline replaces one you may want again, copy it aside.

## The report

A report is about the runs it compares, not the history of how they came to be (fixes made on the way belong in the task's own log, unless the user asks for them). It has:

1. **Summary:** what was compared, the one-line answer, then identical, round-off, and substantive with its cause or "not known yet".
1. **What was compared:** a table of the two sides (graph runs, `rt.sh` mode, application and submodule commits, what differs in configuration), the model's own time and memory from each side's `out`, and the counts (members and variables compared and differing).
1. **How large the differences are:** a chart of the relative largest difference per variable (log axis; keep the axis the same across reports of one series so they compare), a chart of the share of points differing at the first and last output, and the table behind both. Follow the `dataviz` skill for the charts where it is available.
1. **Where the differences are:** one section per family (sulfur, carbon, dust, ...), with only the maps it discusses, each read in the text.
1. **What this does not show:** levels not mapped, causes not established, a single start date.
1. **Files:** the charts, the maps (copied from `wm-plots/`), the comparison table, and the zip they came from (its full store key: a re-evaluated run has two).

An issue comment is at most five bullets, as markdown the user can paste, pointing at the report rather than repeating it: setup, the main answer, what remains and its likely cause, what is unchanged, and next.

## Reply

Lead with the answer (how far apart the runs are, and the one difference that matters), then the evidence. Keep numbers with their units, the graph run ids beside anything the user may look up, and every cause labelled as shown or as a hypothesis. Committing the report, posting the comment and changing a baseline are the user's to do.
