---
name: analyze-wm-comparison
description: Analyze how a ufs-weather-model regression test run differs from its baseline, from the harness's own comparison (baseline-comparison.csv, the wm-plots/ bias maps, wm-summary.yaml) in a run's transfer zip, and write it up as a report with charts and maps or a short issue comment. Use this whenever a weather-model test reports "BASELINE NOT IDENTICAL" or the user asks why a run differs from its baseline, how large or where the differences are, whether a difference is intended or round-off, or asks for a baseline-differences report, plots of the differences, or an update for an issue about them, even if they only give a graph run id. It reads and fetches only; it never changes a baseline, a run config or an application, and never commits, pushes or posts.
---

# Analyze a weather-model baseline comparison

The procedure is one file, kept where agents of several kinds look for skills: read `.agents/skills/analyze-wm-comparison/SKILL.md` in this repository and follow it. It starts from a run's transfer zip, which the `read-assay-transfer` skill reads first.

This file only points there: the name and description above are that file's, and a test holds the two equal.
