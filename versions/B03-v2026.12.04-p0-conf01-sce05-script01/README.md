# B03 v2026.12.04 P0 conf01 sce05 script-01

## Version identity

- Version: `B03-v2026.12.04-p0-conf01-sce05-script01`
- Git tag: `b03-v2026.12.04-p0-conf01-sce05-script01`
- Main merge commit: `73a4d26`
- P0 implementation commit: `c7383c9`
- Tested branch head before merge: `471db40`
- Scope: P0-1 through P0-5 online adapter, routing, prompt, and search changes

This is the latest version evaluated against the same `conf01/sce05/script-01` task selected for the local official-package run. The score below came from the team's isolated local evaluator on port `11010`. It is a reference result and is not a publishable official team score.

## Evaluation

- Suite / scene / script: `sce20261031-conf01 / sce05 / script-01`
- Instance: `20261204-114928`
- Evaluator task: `789b77b2-aa4f-4c53-a35c-18deb95120a2`
- Configuration version: `20261103`
- Local run duration: `1800.606` seconds
- Model: `qwen2.5-0.5b-b03-sft-v2`
- Objective reference score: `76.773744 / 100`
- Result class: `reference`
- Publishable: `false`

## Validation summary

- Unit tests: `81/81` passed
- Scored events observed: `10/10`, sense `5/5`
- Tracked high-priority services: all eight had at least one confirmed reroute
- Prompt tokens per work order: mean `1546.52`, maximum `2320`
- Rule fallback: `0`
- Illegal mutations: `0`

## Known issues

- Only `1/10` scored events formed a formally associated path submission.
- Connectivity scoring reported `173` seconds without topology snapshots.
- Issue details included one rejection and three submit-time mismatch warnings.
- First confirmed reroutes for the eight tracked services occurred about `201` to `365` seconds after T0, later than the 120-second target.
- The controller logged `272` API retries and `45` rate-limit hits. Their relationship to the topology snapshot gap still needs a controlled comparison.
- No new online container image or submission archive was built from this version.

## Evidence and next step

The shareable evidence bundle is in [`offline/reports/p0_sce05_20261204/`](../../offline/reports/p0_sce05_20261204/README.md). Full simulator logs remain on the external experiment disk and are not part of the repository.

Use this version as the P0 baseline for teammate Ops and ResCtl analysis. Record any follow-up candidate as a new version directory and tag after its same-scenario validation. Do not overwrite this record when scores or code change.
