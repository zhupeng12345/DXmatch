# 模型候选记录

这些名字来自仓库的离线 Pareto 和微调报告。除 SFT-v2 Q4_K_M 主模型外，其余候选的当前本机文件、SHA-256 和比赛打包状态需要另外核对。表中题集分数是离线工具调用盲测，不是官方评分。

| 模型 | 量化 | 报告大小 | 固定 8 + 留出 24 |
| --- | --- | ---: | ---: |
| Qwen2.5 0.5B Base | Q4_K_M | 469 MB | `8/32` |
| Qwen2.5 0.5B B03 SFT-v2 | Q4_K_M | 约 380 MB | `32/32` |
| Qwen2.5 0.5B B03 SFT-v2 | Q8_0 | 507 MB | `32/32` |
| Qwen2.5 1.5B B03 SFT | Q3_K_M | 786 MB | `32/32` |
| Qwen2.5 1.5B B03 SFT | Q4_K_M | 941 MB | `32/32` |
| Qwen2.5 1.5B Base | Q4 | 1.04 GiB | `27/32` |
| Qwen2.5 3B Base | Q4 | 2.00 GiB | `32/32` |

完整模型文件不放 Git。可查报告 [`m5_3_pareto_frontier.json`](../../offline/reports/m5_3_pareto_frontier.json)、各模型 serving JSON 和训练报告。当前比赛主模型的精确权重哈希见 [SFT-v2 Q4_K_M 模型卡](qwen2.5-0.5b-b03-sft-v2-q4_k_m/README.md)。
