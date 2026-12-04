# B03 Version Register

Each version directory is a short, immutable record of one evaluated code state. Source code remains in the Git history. Large simulator data, model weights, full raw logs, and private deployment credentials do not belong here.

## Versions

| Version | Scenario and script | Evaluation | Git reference | Status |
| --- | --- | --- | --- | --- |
| [B03 v2026.12.04 P0 conf01 sce05 script-01](B03-v2026.12.04-p0-conf01-sce05-script01/README.md) | `sce20261031-conf01 / sce05 / script-01` | Local isolated evaluator `11010`, objective reference `76.773744/100` | Tag `b03-v2026.12.04-p0-conf01-sce05-script01`, merge `73a4d26` | Evaluated locally, `publishable=false` |

The detailed VM921 official assessment and same-scenario local retest are documented in [B03_2026-12-04_官方评测与本地离线自测报告](../offline/docs/B03_2026-12-04_%E5%AE%98%E6%96%B9%E8%AF%84%E6%B5%8B%E4%B8%8E%E6%9C%AC%E5%9C%B0%E7%A6%BB%E7%BA%BF%E8%87%AA%E6%B5%8B%E6%8A%A5%E5%91%8A.md).

## Naming

Use `B03-vYYYY.MM.DD-stage-suite-scene-scriptNN`. The matching Git tag uses lowercase ASCII and hyphens. Each version folder contains a human-readable `README.md` and machine-readable `version.json` with the same source, scenario, evaluation, and known-issue references.
