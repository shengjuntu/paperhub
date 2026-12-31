"""Optional training interpreter entry point. Web processes never import torch or PEFT."""

import argparse
import hashlib
import json
import os
import random
import threading
from pathlib import Path


def darwin(spec, out):
    from darwin_memo import (
        EntryKind,
        MemoryEntry,
        MemoryStore,
        SurvivalConfig,
        SurvivalLoop,
    )

    from paperhub.training.darwin import SourceGroundingEnv, holdout_split

    rows = spec["rows"]
    if any(r["split"] != "train" for r in rows):
        raise ValueError("Darwin 仅接收训练论文")
    rows = [{**r, "docid": r["group_id"]} for r in rows]
    memory, probes = holdout_split(rows)
    if not probes:
        raise ValueError("缺少训练集内部探针，需要同一论文至少两个高分候选")
    m = MemoryStore()
    ids = {}
    for x in memory:
        e = MemoryEntry(
            question=x["instruction"],
            answer=x["output"],
            kind=EntryKind.INFERRED,
            sources=[x["docid"]],
        )
        m.add(e)
        ids[e.id] = x["chunk"]
    env = SourceGroundingEnv(probes, m, per_cycle=min(50, len(probes)))
    n = spec["cycles"]
    SurvivalLoop(m, env, config=SurvivalConfig(cycles=n, consolidate_every=0)).run()
    m.save(out / "memory.json")
    evidence = [
        {
            "chunk": ids[e.id],
            "routing": dict(env.per_entry[e.id]),
            "uses": e.uses,
            "energy": e.energy,
            "sources": e.sources,
        }
        for e in m.alive()
        if e.id in ids
    ]
    return {
        "survivors": [r["chunk"] for r in evidence],
        "memory": len(memory),
        "probes": len(probes),
        "cycles": n,
        "survival_records": evidence,
        "routing": env.routing,
    }


def model_digest(path):
    folder = Path(path)
    files = sorted(
        p
        for p in folder.iterdir()
        if p.is_file()
        and p.suffix in (".json", ".safetensors", ".bin", ".model", ".txt", ".jinja")
    )
    if not files:
        raise ValueError("模型目录缺少权重或配置")
    h = hashlib.sha256()
    for f in files:
        with f.open("rb") as stream:
            part = hashlib.sha256()
            while block := stream.read(1024 * 1024):
                part.update(block)
        h.update(f.name.encode() + b"\0" + part.digest())
    return h.hexdigest()


def token_ids(encoded):
    return list(encoded["input_ids"] if hasattr(encoded, "keys") else encoded)


def tokens(tok, row, max_len):
    prompt = [{"role": "user", "content": row["instruction"]}]
    pre = token_ids(
        tok.apply_chat_template(prompt, tokenize=True, add_generation_prompt=True)
    )
    full = token_ids(
        tok.apply_chat_template(
            prompt + [{"role": "assistant", "content": row["output"]}],
            tokenize=True,
            add_generation_prompt=False,
        )
    )
    if full[: len(pre)] != pre:
        raise ValueError("模型的对话模板未提供一致的助手起始边界")
    full = full[:max_len]
    if len(full) <= len(pre):
        return None
    return full, [-100] * len(pre) + full[len(pre) :]


def hf_model(path, four_bit=False):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    tok = AutoTokenizer.from_pretrained(path, local_files_only=True)
    if not tok.chat_template:
        raise ValueError("基座 tokenizer 需要具备 chat_template")
    if tok.pad_token_id is None:
        tok.pad_token = tok.eos_token
    cuda = torch.cuda.is_available()
    dtype = (
        (torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16)
        if cuda
        else torch.float32
    )
    opts = {"local_files_only": True, "torch_dtype": dtype}
    if four_bit:
        if not cuda:
            raise ValueError("4-bit QLoRA 需要可用的 CUDA 和 bitsandbytes")
        opts.update(
            quantization_config=BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_compute_dtype=dtype,
                bnb_4bit_use_double_quant=True,
            ),
            device_map={"": torch.cuda.current_device()},
        )
    model = AutoModelForCausalLM.from_pretrained(path, **opts)
    if cuda and not four_bit:
        model = model.to("cuda")
    return tok, model


def train(spec, out):
    import torch
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import set_seed

    set_seed(spec["seed"])
    base_sha = model_digest(spec["base_model"])
    tok, model = hf_model(spec["base_model"], spec["four_bit"])
    if spec["four_bit"]:
        model = prepare_model_for_kbit_training(model)
    model = get_peft_model(
        model,
        LoraConfig(
            r=spec["rank"],
            lora_alpha=2 * spec["rank"],
            target_modules="all-linear",
            task_type="CAUSAL_LM",
        ),
    )
    model.config.use_cache = False
    model.train()
    if torch.cuda.is_available():
        model.enable_input_require_grads()
        model.gradient_checkpointing_enable()
    optim = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad], lr=spec["lr"]
    )
    data = []
    skips = []
    for r in spec["rows"]:
        if r["split"] != "train":
            raise ValueError("训练输入包含留出论文")
        pair = tokens(tok, r, spec["max_length"])
        if pair:
            data.append(pair)
        else:
            skips.append(r["chunk"])
    if not data:
        raise ValueError("截断后所有答案均为空，请增大 max_length")
    device = model.get_input_embeddings().weight.device
    # FP16 backprop needs scaling; BF16 and CPU use an ordinary optimizer step.
    fp16 = device.type == "cuda" and not torch.cuda.is_bf16_supported()
    scaler = torch.amp.GradScaler("cuda", enabled=fp16)
    steps = spec["steps"]
    acc = spec["grad_accum"]
    rng = random.Random(spec["seed"])
    order = []
    losses = []
    for step in range(steps):
        optim.zero_grad(set_to_none=True)
        total = 0
        for _ in range(acc):
            if not order:
                order = list(range(len(data)))
                rng.shuffle(order)
            ids, labels = data[order.pop()]
            with torch.autocast(device.type, enabled=fp16, dtype=torch.float16):
                loss = model(
                    input_ids=torch.tensor([ids], device=device),
                    labels=torch.tensor([labels], device=device),
                ).loss
            if not torch.isfinite(loss):
                raise ValueError("训练损失非有限值")
            scaler.scale(loss / acc).backward()
            total += float(loss.detach().float())
        scaler.unscale_(optim)
        torch.nn.utils.clip_grad_norm_(
            (p for p in model.parameters() if p.requires_grad), 1.0
        )
        scaler.step(optim)
        scaler.update()
        losses.append(total / acc)
        print(f"optimizer_step {step + 1}/{steps} loss={losses[-1]:.5f}", flush=True)
    target = out / "adapter"
    model.save_pretrained(target)
    tok.save_pretrained(target)
    from importlib.metadata import version

    return {
        "base_sha256": base_sha,
        "adapter_sha256": model_digest(target),
        "versions": {k: version(k) for k in ("torch", "peft", "transformers")},
        "adapter": str(target),
        "base_model": spec["base_model"],
        "steps": steps,
        "loss_first": losses[0],
        "loss_last": losses[-1],
        "training_rows": len(data),
        "skipped_chunks": skips,
        "device": str(device),
        "four_bit": spec["four_bit"],
        "trainable_parameters": sum(
            p.numel() for p in model.parameters() if p.requires_grad
        ),
    }


def compare_or_merge(spec, out):
    import torch
    from peft import PeftModel

    for key in ("base", "adapter"):
        if (
            spec.get("expected_" + key)
            and model_digest(spec["base_model" if key == "base" else key])
            != spec["expected_" + key]
        ):
            raise ValueError("模型文件与训练记录不一致 " + key)
    tok, base = hf_model(spec["base_model"])
    model = PeftModel.from_pretrained(base, spec["adapter"]).eval()
    if spec["kind"] == "lora_merge":
        target = out / "merged"
        model.merge_and_unload().save_pretrained(target, safe_serialization=True)
        tok.save_pretrained(target)
        return {
            "merged": str(target),
            "adapter": spec["adapter"],
            "base_model": spec["base_model"],
        }

    def answer(q):
        ids = tok.apply_chat_template(
            [{"role": "user", "content": q}],
            tokenize=True,
            add_generation_prompt=True,
            return_tensors="pt",
        ).to(model.get_input_embeddings().weight.device)
        with torch.inference_mode():
            output = model.generate(
                input_ids=ids,
                attention_mask=torch.ones_like(ids),
                max_new_tokens=spec["max_new_tokens"],
                do_sample=False,
                pad_token_id=tok.pad_token_id,
            )
        return tok.decode(output[0, ids.shape[-1] :], skip_special_tokens=True)

    results = []
    for r in spec["rows"]:
        if r["split"] != "test":
            raise ValueError("对照评测需要冻结的测试集")
        with model.disable_adapter():
            before = answer(r["instruction"])
        after = answer(r["instruction"])
        results.append(
            {
                "chunk": r["chunk"],
                "paper": r["paper"],
                "question": r["instruction"],
                "reference": r["output"],
                "base": before,
                "tuned": after,
            }
        )
    return {
        "items": results,
        "decoding": "greedy",
        "max_new_tokens": spec["max_new_tokens"],
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("spec")
    p.add_argument("--parent-pipe", action="store_true")
    args = p.parse_args()
    if args.parent_pipe:

        def watch():
            os.read(0, 1)
            os._exit(0)

        threading.Thread(target=watch, daemon=True).start()
    f = Path(args.spec)
    spec = json.loads(f.read_text(encoding="utf-8"))
    if spec["kind"] == "darwin_filter":
        r = darwin(spec, f.parent)
    elif spec["kind"] == "lora_train":
        r = train(spec, f.parent)
    else:
        r = compare_or_merge(spec, f.parent)
    tmp = f.parent / "result.tmp"
    tmp.write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f.parent / "result.json")


if __name__ == "__main__":
    main()
