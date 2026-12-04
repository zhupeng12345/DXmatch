# 代码版本

这里记录“代码变成了什么样”。源代码仍在 Git 仓库的正常目录和 commit 历史里，本目录不复制一套源码。

## 已登记

| 代码版本 | Git 位置 | 说明 |
| --- | --- | --- |
| `B03-code-2026.12.01-package` | `30e1492`，路径下发修复 `e25b467` | 12 月 1 日参赛代码包源码基线，方向带宽、测试业务优先、3% 余量 |
| `B03-code-2026.12.02-ops-integration` | PR #1 合并 `eae1df4`，队友源码 commit `c8e08d0` | Ops A2A 诊断接入，带 teammate QoS route 结果 |
| `B03-code-2026.12.04-online-hardening` | 12 月 2–4 日提交 `b246791`、`5791b98`、`f7a84ed` | Podman 启动、拥塞减压、空中中继和 BGV 缓存等修复；这些提交分别进入后续 P0 基线 |
| [B03 P0 `conf01/sce05` 基线](B03-v2026.12.04-p0-conf01-sce05-script01/README.md) | `c7383c9`，合入 `main` 的 `73a4d26`，tag `b03-v2026.12.04-p0-conf01-sce05-script01` | 当前用于同场景自测的 P0 代码，81 项单测通过 |

每个命名版本的说明：

- [12 月 1 日参赛包代码](B03-code-2026.12.01-package/README.md)
- [12 月 2 日 Ops 接入代码](B03-code-2026.12.02-ops-integration/README.md)
- [12 月 4 日线上加固中间版本](B03-code-2026.12.04-online-hardening/README.md)
- [12 月 4 日 P0 实测基线](B03-v2026.12.04-p0-conf01-sce05-script01/README.md)

## 读法

先看每个版本页里的 commit 和 Git tag。要拿代码就 checkout 对应 tag 或 commit。评测分数请去 `../03-evaluations/` 查，不要只根据代码版本页上的一个结果推断其他运行。

`c512a2d` 及之后的 README、版本卡更新属于文档变更，不会改变 P0 算法代码。队友 PR #3 的搜索预算改动还未整合进 `main`，不属于上面的已验证版本。
