"""Optional local token encoder with mask-weighted mean pooling (MiniLM)."""

import hashlib
from functools import lru_cache
from pathlib import Path

import numpy as np


def backend(directory):
    paths = [Path(directory).expanduser().resolve() / name for name in ("model.onnx", "tokenizer.json")]
    signatures = tuple((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in paths)
    return _load(signatures)


@lru_cache(maxsize=1)
def _load(signatures):
    try:
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError as exc:
        raise ValueError("本地 ONNX 模式需要安装 paperhub[onnx]") from exc
    model, tokenizer = (Path(entry[0]) for entry in signatures)
    fingerprint = hashlib.sha256()
    for path in (model, tokenizer):
        with path.open("rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                fingerprint.update(block)
    tok = Tokenizer.from_file(str(tokenizer))
    tok.enable_truncation(max_length=256)
    tok.enable_padding(pad_id=tok.token_to_id("[PAD]") or 0)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])

    def encode(texts):
        batch = tok.encode_batch(texts)
        tensors = {
            name: np.asarray([getattr(b, attr) for b in batch], dtype=np.int64)
            for name, attr in (
                ("input_ids", "ids"),
                ("attention_mask", "attention_mask"),
                ("token_type_ids", "type_ids"),
            )
        }
        names = [i.name for i in session.get_inputs()]
        if set(names) - tensors.keys():
            raise ValueError("ONNX 模型输入不是受支持的文本编码器")
        hidden = session.run(None, {name: tensors[name] for name in names})[0]
        mask = tensors["attention_mask"].astype(np.float32)[:, :, None]
        if hidden.ndim != 3 or hidden.shape[:2] != mask.shape[:2]:
            raise ValueError("ONNX 编码器需要输出逐 token 隐向量")
        return (hidden * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1)

    return "onnx:mean256:" + fingerprint.hexdigest(), encode
