# B03 Version Register

Each version directory is a short, immutable record of one evaluated code state. Source code remains in the Git history. Large simulator data, model weights, full raw logs, and private deployment credentials do not belong here.

## Versions

| Version | Scenario and script | Evaluation | Git reference | Status |
| --- | --- | --- | --- | --- |
| [B03 v2026.12.04 P0 conf01 sce05 script-01](B03-v2026.12.04-p0-conf01-sce05-script01/README.md) | `sce20261031-conf01 / sce05 / script-01` | Local isolated evaluator `11010`, objective reference `76.773744/100` | Tag `b03-v2026.12.04-p0-conf01-sce05-script01`, merge `73a4d26` | Evaluated locally, `publishable=false` |

## Naming

Use `B03-vYYYY.MM.DD-stage-suite-scene-scriptNN`. The matching Git tag uses lowercase ASCII and hyphens. Each version folder contains a human-readable `README.md` and machine-readable `version.json` with the same source, scenario, evaluation, and known-issue references.
