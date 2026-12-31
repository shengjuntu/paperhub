"""Two distinct teacher calls: inverse instruction generation and pair grading."""

from litreview_runtime.llm_client import ChatMessage, make_llm_client

from paperhub.config import load
from paperhub.reviews.generate import model_identity

from . import store
from .ibt_text import BACK_SYS, CUR_SYS


def ask(client, prompt, data, name, properties):
    schema = {
        "name": name,
        "strict": True,
        "schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }
    return client.chat_json(
        [ChatMessage("system", prompt), ChatMessage("user", store.dump(data))],
        schema_hint=schema,
    )


def run(db, t):
    params = t["params"]
    cfg = load(params["config_path"])
    if model_identity(cfg) != params["teacher"]:
        raise ValueError("工作区回译模型配置已改变，请新建任务")
    client = make_llm_client(cfg["llm"])
    with db.connect() as c:
        chunks = c.execute(
            """SELECT ch.id,ch.answer,s.instruction,s.score FROM train_chunks ch LEFT JOIN train_samples s
          ON s.chunk=ch.id AND s.job=? WHERE ch.batch=? ORDER BY ch.id""",
            (t["id"], t["batch"]),
        ).fetchall()
    for i, ch in enumerate(chunks):
        if ch["score"] is not None:
            continue
        q = ch["instruction"]
        if not q:
            obj = ask(
                client,
                BACK_SYS.replace(
                    "Output only the instruction text, nothing else.",
                    "Return JSON with one nonempty instruction field.",
                ),
                {"passage": ch["answer"]},
                "backtranslate",
                {"instruction": {"type": "string"}},
            )
            q = obj.get("instruction")
            if not isinstance(q, str) or not q.strip():
                raise ValueError(f"片段 {ch['id']} 未返回指令")
            q = q.strip()
            with db.connect() as c:
                c.execute(
                    "INSERT INTO train_samples(job,chunk,instruction) VALUES(?,?,?)",
                    (t["id"], ch["id"], q),
                )
        obj = ask(
            client,
            CUR_SYS.split("First give a brief")[0]
            + " Return JSON with integer score and a short reason.",
            {"instruction": q, "answer": ch["answer"]},
            "grade_pair",
            {
                "score": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
                "reason": {"type": "string"},
            },
        )
        score = obj.get("score")
        reason = obj.get("reason")
        if (
            type(score) is not int
            or not 1 <= score <= 5
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise ValueError(f"片段 {ch['id']} 的质量评分无效")
        with db.connect() as c:
            c.execute(
                "UPDATE train_samples SET score=?,reason=? WHERE job=? AND chunk=?",
                (score, reason.strip(), t["id"], ch["id"]),
            )
            c.execute(
                "UPDATE jobs SET progress=? WHERE id=?",
                ((i + 1) / len(chunks), t["id"]),
            )
    return {"candidates": len(chunks), "teacher": params["teacher"], "prompt": "ibt-v1"}
