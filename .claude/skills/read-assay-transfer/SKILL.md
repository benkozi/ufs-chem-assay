---
name: read-assay-transfer
description: 'Read a ufs-chem-assay transfer payload (the `assay-<platform>-<graph run id>.zip` that `ops/assay-transfer.sh` sends from Gaea C7 or Ursa to git and the output store) and say what the run did, what changed since the previous payload, why anything failed, and what to do next. Use this whenever the user gives a path to a transfer zip or says anything like "new logs", "log files: <path>", "looks like some failures", "i''m seeing one failure", "did it pass?", "so the tests ran successfully??", "what changed since the last run", or pastes Slurm, sacct or PET-log output from a harness run, even if they never say "transfer". It reads a run''s manifest first (beside its zip in the output store, and inside the zip) and may fetch run zips from the output store (S3) into the gitignored `.transfers/`; it never appends benchmark rows, commits, pushes or posts.'
---

# Read an assay transfer

The procedure is one file, kept where agents of several kinds look for skills: read `.agents/skills/read-assay-transfer/SKILL.md` in this repository and follow it. Its command is the harness's own, `ops/assay report --transfer <payload> --against <earlier payload>`.

This file only points there: the name and description above are that file's, and a test holds the two equal.
