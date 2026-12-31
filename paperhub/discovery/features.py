"""Batch, normalize and cache document representations by input and model revision."""

import hashlib
import json
import os
from collections import Counter

import numpy as np
import requests
from sklearn.feature_extraction import DictVectorizer
from sklearn.feature_extraction.text import TfidfTransformer

from paperhub.plugins.tokenizer import tokenize

LEXICAL = "paperhub-bilingual-tfidf-v1"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def backend():
    url = os.environ.get("PAPERHUB_EMBEDDING_BASE_URL", "").strip().rstrip("/")
    model = os.environ.get("PAPERHUB_EMBEDDING_MODEL", "").strip()
    directory = os.environ.get("PAPERHUB_ONNX_DIR", "").strip()
    if directory:
        if url or model:
            raise ValueError("请只选择本地 ONNX 目录或 embeddings 服务中的一个")
        from .onnx_encoder import backend as local

        return local(directory)
    if bool(url) != bool(model):
        raise ValueError("请同时设置 PAPERHUB_EMBEDDING_BASE_URL 和 PAPERHUB_EMBEDDING_MODEL")
    if not url:
        return LEXICAL, None
    revision = os.environ.get("PAPERHUB_EMBEDDING_REVISION", "").strip()
    return f"api:{model}:{revision}:{digest(url)[:12]}:v1", lambda texts: encode_remote(texts, url, model)


def encode_remote(texts, url, model):
    headers = {}
    if token := os.environ.get("PAPERHUB_EMBEDDING_API_KEY"):
        headers["Authorization"] = "Bearer " + token
    r = requests.post(
        url + "/embeddings", json={"model": model, "input": texts}, headers=headers, timeout=(8, 90)
    )
    r.raise_for_status()
    values = sorted(r.json()["data"], key=lambda x: x["index"])
    if [v["index"] for v in values] != list(range(len(texts))):
        raise ValueError("向量服务返回条数或顺序有误")
    return [v["embedding"] for v in values]


def normalized(values):
    matrix = np.asarray(values, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[1] == 0 or not np.isfinite(matrix).all():
        raise ValueError("向量维度或数值无效")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or (norms == 0).any():
        raise ValueError("向量范数无效")
    return [v.astype("<f4").tobytes() for v in matrix / norms]


def matrix(db, texts):
    key, encode = backend()
    inputs = {digest(s): s for s in texts}
    hashes = list(inputs)
    cached = {}
    with db.connect() as c:
        for i in range(0, len(hashes), 400):
            chunk = hashes[i : i + 400]
            marks = ",".join("?" for _ in chunk)
            cached.update(
                c.execute(
                    f"SELECT digest,data FROM radar_features WHERE model=? AND digest IN ({marks})",
                    (key, *chunk),
                )
            )
    missing = [h for h in hashes if h not in cached]
    for i in range(0, len(missing), 32):
        ids = missing[i : i + 32]
        batch = [inputs[h] for h in ids]
        values = (
            normalized(encode(batch))
            if encode
            else [json.dumps(Counter(tokenize(t)), ensure_ascii=False).encode() for t in batch]
        )
        with db.connect() as c:
            c.executemany(
                "INSERT OR IGNORE INTO radar_features VALUES(?,?,?)",
                [(key, h, v) for h, v in zip(ids, values)],
            )
        cached.update(zip(ids, values))
    data = [cached[digest(s)] for s in texts]
    if encode:
        arr = np.stack([np.frombuffer(v, dtype="<f4") for v in data])
    else:
        counts = [json.loads(v) for v in data]
        mat = DictVectorizer(dtype=np.float32).fit_transform(counts)
        arr = TfidfTransformer(sublinear_tf=True).fit_transform(mat) if mat.shape[1] else mat
    return arr, key, len(missing)
