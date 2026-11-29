"""纯 PyTorch + transformers + PEFT 的 Qwen2.5-1.5B-Instruct BF16 LoRA 微调与合并脚本。

特性：
- 仅对 assistant 回复轮次（含 <tool_call> 与最终总结）计算交叉熵 loss，屏蔽 system/user/tool token；
- RTX 4090 24 GB 上 BF16 LoRA 显存仅约 7~9 GB，500 条多轮轨迹约 3~5 分钟训完；
- 训练结束自动保存 LoRA Adapter、验证集最佳 loss 记录，并 merge_and_unload() 导出完整合并权重。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from pathlib import Path
from typing import Any

import torch
from peft import LoraConfig, TaskType, get_peft_model
from torch.utils.data import DataLoader, Dataset
from transformers import AutoModelForCausalLM, AutoTokenizer, get_cosine_schedule_with_warmup

from b03_offline.agents import TOOL_SCHEMAS


def _tokenize_assistant_only_labels(
    tokenizer: Any,
    messages: list[dict[str, Any]],
    max_length: int,
) -> dict[str, list[int]]:
    """逐轮构造 input_ids 与 labels：只有 assistant 输出段计算 loss，其余段全设为 -100。"""
    # 先用 prefix 递增方式精确找到每一条 assistant 消息的 token 边界，避免字符串匹配偏差
    full_text = tokenizer.apply_chat_template(
        messages,
        tools=TOOL_SCHEMAS,
        tokenize=False,
        add_generation_prompt=False,
    )
    full_ids: list[int] = tokenizer.encode(full_text, add_special_tokens=False)
    labels = [-100] * len(full_ids)

    # 定位每一个 assistant 轮次：比较 messages[:i]（带 add_generation_prompt=True）与 messages[:i+1] 的 token 长度
    for idx, msg in enumerate(messages):
        if msg.get("role") != "assistant":
            continue
        prefix_text = tokenizer.apply_chat_template(
            messages[:idx],
            tools=TOOL_SCHEMAS,
            tokenize=False,
            add_generation_prompt=True,
        )
        upto_text = tokenizer.apply_chat_template(
            messages[: idx + 1],
            tools=TOOL_SCHEMAS,
            tokenize=False,
            add_generation_prompt=False,
        )
        start_pos = len(tokenizer.encode(prefix_text, add_special_tokens=False))
        end_pos = len(tokenizer.encode(upto_text, add_special_tokens=False))
        for pos in range(start_pos, min(end_pos, len(full_ids))):
            labels[pos] = full_ids[pos]

    if len(full_ids) > max_length:
        full_ids = full_ids[:max_length]
        labels = labels[:max_length]

    return {
        "input_ids": full_ids,
        "attention_mask": [1] * len(full_ids),
        "labels": labels,
    }


class ToolSFTDataset(Dataset):
    def __init__(self, jsonl_path: Path, tokenizer: Any, max_length: int = 2304) -> None:
        self.samples: list[dict[str, list[int]]] = []
        with jsonl_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                rec = json.loads(line)
                item = _tokenize_assistant_only_labels(tokenizer, rec["messages"], max_length=max_length)
                if any(lbl != -100 for lbl in item["labels"]):
                    self.samples.append(item)

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, idx: int) -> dict[str, list[int]]:
        return self.samples[idx]


def make_collate_fn(pad_token_id: int):
    def _collate(batch: list[dict[str, list[int]]]) -> dict[str, torch.Tensor]:
        max_len = max(len(x["input_ids"]) for x in batch)
        input_ids, attn_mask, labels = [], [], []
        for x in batch:
            pad_n = max_len - len(x["input_ids"])
            input_ids.append(x["input_ids"] + [pad_token_id] * pad_n)
            attn_mask.append(x["attention_mask"] + [0] * pad_n)
            labels.append(x["labels"] + [-100] * pad_n)
        return {
            "input_ids": torch.tensor(input_ids, dtype=torch.long),
            "attention_mask": torch.tensor(attn_mask, dtype=torch.long),
            "labels": torch.tensor(labels, dtype=torch.long),
        }

    return _collate


@torch.no_grad()
def evaluate_loss(model: Any, loader: DataLoader, device: torch.device) -> float:
    model.eval()
    total_loss = 0.0
    steps = 0
    for batch in loader:
        batch = {k: v.to(device) for k, v in batch.items()}
        out = model(**batch)
        total_loss += float(out.loss.item())
        steps += 1
    model.train()
    return total_loss / max(1, steps)


def main() -> None:
    parser = argparse.ArgumentParser(description="Qwen2.5-1.5B-Instruct BF16 LoRA SFT for B03")
    parser.add_argument("--base-model", default="/ExtHDD/Data/Data/models_shared/Qwen2.5-1.5B-Instruct")
    parser.add_argument("--train-file", default="runs/sft_1_5b/train.jsonl")
    parser.add_argument("--val-file", default="runs/sft_1_5b/val.jsonl")
    parser.add_argument("--adapter-out", default="runs/sft_1_5b/lora_adapter")
    parser.add_argument("--merged-out", default="/ExtHDD/Data/Data/models_shared/Qwen2.5-1.5B-B03-SFT")
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--max-length", type=int, default=2304)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    random.seed(args.seed)
    torch.manual_seed(args.seed)
    device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")

    t_start = time.perf_counter()
    print(f"[1/4] 加载基座模型与分词器: {args.base_model}", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(args.base_model)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        args.base_model,
        torch_dtype=torch.bfloat16,
        device_map="cuda:0" if torch.cuda.is_available() else "cpu",
    )
    model.config.use_cache = False
    model.gradient_checkpointing_enable()

    lora_cfg = LoraConfig(
        task_type=TaskType.CAUSAL_LM,
        r=16,
        lora_alpha=32,
        lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    )
    model = get_peft_model(model, lora_cfg)
    model.print_trainable_parameters()

    print(f"[2/4] 构建 Tokenized 数据集 (assistant-only loss)...", flush=True)
    train_ds = ToolSFTDataset(Path(args.train_file), tokenizer, max_length=args.max_length)
    val_ds = ToolSFTDataset(Path(args.val_file), tokenizer, max_length=args.max_length)
    print(f"      train={len(train_ds)} 条, val={len(val_ds)} 条", flush=True)

    collate = make_collate_fn(tokenizer.pad_token_id)
    train_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, collate_fn=collate)
    val_loader = DataLoader(val_ds, batch_size=args.batch_size, shuffle=False, collate_fn=collate)

    total_opt_steps = math.ceil(len(train_loader) / args.grad_accum) * args.epochs
    warmup_steps = max(1, int(total_opt_steps * 0.06))
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.01)
    scheduler = get_cosine_schedule_with_warmup(optimizer, warmup_steps, total_opt_steps)

    init_val_loss = evaluate_loss(model, val_loader, device)
    print(f"[3/4] 开始训练 (epochs={args.epochs}, opt_steps={total_opt_steps}, init_val_loss={init_val_loss:.4f})", flush=True)

    history: list[dict[str, Any]] = [{"epoch": 0, "val_loss": round(init_val_loss, 5)}]
    model.train()
    opt_step = 0

    for epoch in range(1, args.epochs + 1):
        ep_loss = 0.0
        ep_batches = 0
        optimizer.zero_grad(set_to_none=True)

        for step_idx, batch in enumerate(train_loader, start=1):
            batch = {k: v.to(device) for k, v in batch.items()}
            out = model(**batch)
            loss = out.loss / args.grad_accum
            loss.backward()
            ep_loss += float(out.loss.item())
            ep_batches += 1

            if step_idx % args.grad_accum == 0 or step_idx == len(train_loader):
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                opt_step += 1

        train_avg = ep_loss / max(1, ep_batches)
        val_avg = evaluate_loss(model, val_loader, device)
        history.append(
            {
                "epoch": epoch,
                "train_loss": round(train_avg, 5),
                "val_loss": round(val_avg, 5),
                "lr": round(scheduler.get_last_lr()[0], 8),
            }
        )
        print(
            f"      Epoch {epoch}/{args.epochs} | train_loss={train_avg:.4f} | val_loss={val_avg:.4f} | elapsed={time.perf_counter() - t_start:.1f}s",
            flush=True,
        )

    adapter_dir = Path(args.adapter_out)
    adapter_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(adapter_dir))
    tokenizer.save_pretrained(str(adapter_dir))

    print(f"[4/4] 合并 LoRA 权重并导出到: {args.merged_out}", flush=True)
    merged_dir = Path(args.merged_out)
    merged_dir.mkdir(parents=True, exist_ok=True)
    merged = model.merge_and_unload()
    merged.save_pretrained(str(merged_dir), safe_serialization=True)
    tokenizer.save_pretrained(str(merged_dir))

    report = {
        "baseModel": args.base_model,
        "adapterOut": str(adapter_dir),
        "mergedOut": str(merged_dir),
        "trainSamples": len(train_ds),
        "valSamples": len(val_ds),
        "epochs": args.epochs,
        "totalSeconds": round(time.perf_counter() - t_start, 2),
        "history": history,
    }
    (adapter_dir.parent / "train_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
