"""Persist each remote side effect. An unknown submit response requires remote reconciliation."""

import os

import requests

from . import store

BASE = "https://dashscope.aliyuncs.com/api/v1"


def checkpoint(db, jid, data):
    with db.connect() as c:
        c.execute("UPDATE train_tasks SET remote=? WHERE id=?", (store.dump(data), jid))


def execute(db, t, cfg):
    settings = cfg["paperhub"].get("training", {})
    url = settings.get("bailian_base_url", BASE).rstrip("/")
    key = os.environ.get(settings.get("bailian_key_env", "DASHSCOPE_API_KEY"))
    if not key:
        raise ValueError("尚未配置百炼 API 密钥")
    headers = {"Authorization": "Bearer " + key}
    remote = t["remote"] or {}
    if remote.get("endpoint", url) != url:
        raise ValueError("请恢复此作业原有的百炼端点后再查询")
    remote["endpoint"] = url
    if not remote.get("job_id"):
        if remote.get("submitting"):
            raise ValueError("提交回执未确认，请在百炼核对名称并登记已有 job_id")
        for split, field in (
            ("train", "file_id"),
            ("validation", "validation_file_id"),
        ):
            if remote.get(field):
                continue
            with db.connect() as c:
                data = store.export(
                    c, store.dataset(c, t["dataset"]), split, "chatml"
                ).encode()
            if not data:
                raise ValueError("云端微调需要独立的训练和验证集")
            response = requests.post(
                url + "/files",
                headers=headers,
                files={"files": (split + ".jsonl", data, "application/octet-stream")},
                data={
                    "purpose": "fine-tune",
                    "descriptions": t["params"]["name"] + " " + split,
                },
                timeout=120,
            )
            response.raise_for_status()
            remote[field] = response.json()["data"]["uploaded_files"][0]["file_id"]
            checkpoint(db, t["id"], remote)
        remote["submitting"] = True
        checkpoint(db, t["id"], remote)
        p = t["params"]
        response = requests.post(
            url + "/fine-tunes",
            headers=headers,
            json={
                "model": p["model"],
                "training_type": "efficient_sft",
                "training_datasets": [
                    {"data_source_type": "file_id", "file_id": remote["file_id"]}
                ],
                "validation_datasets": [
                    {
                        "data_source_type": "file_id",
                        "file_id": remote["validation_file_id"],
                    }
                ],
                "hyper_parameters": {"n_epochs": p["epochs"]},
                "job_name": p["name"],
            },
            timeout=90,
        )
        # For an ambiguous response (including a gateway error), never repeat this POST automatically.
        if response.status_code in (400, 401, 403, 404, 413, 422):
            remote["submitting"] = False
            checkpoint(db, t["id"], remote)
        response.raise_for_status()
        remote["job_id"] = response.json()["output"]["job_id"]
        remote["submitting"] = False
        checkpoint(db, t["id"], remote)
    from urllib.parse import quote

    r = requests.get(
        url + "/fine-tunes/" + quote(remote["job_id"], safe=""),
        headers=headers,
        timeout=40,
    )
    r.raise_for_status()
    out = r.json()["output"]
    if out.get("job_id") and out["job_id"] != remote["job_id"]:
        raise ValueError("返回的远端作业编号不一致")
    remote["status"] = out.get("status")
    remote["finetuned_output"] = out.get("finetuned_output")
    checkpoint(db, t["id"], remote)
    if remote["status"] in ("SUCCEEDED", "SUCCESS"):
        return remote
    if remote["status"] in ("FAILED", "CANCELED", "CANCELLED"):
        raise ValueError("百炼作业 " + remote["status"])
    return None
