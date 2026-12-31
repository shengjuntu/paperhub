(() => {
  const $ = (id) => document.getElementById(id),
    root = "/v1/training",
    el = (tag, txt) => {
      const e = document.createElement(tag);
      if (txt != null) e.textContent = txt;
      return e;
    };
  const value = (id) => $(id).value,
    num = (id) => Number(value(id));
  const labels = {
    ibt_generate: "指令回译与评分",
    legacy_import: "已登记样本",
    darwin_filter: "Darwin 筛选",
    lora_train: "本地微调",
    model_compare: "同题评测",
    lora_merge: "合并权重",
    bailian_sft: "百炼 SFT",
  };
  let state = null,
    assets = [],
    timer,
    epoch = 0,
    offset = 0;
  const msg = (s) => ($("trStatus").textContent = s);
  async function api(path, body) {
    const r = await fetch(
      root + path,
      body === undefined
        ? {}
        : {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          },
    );
    const d = await r.json();
    if (!r.ok)
      throw Error(
        typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail),
      );
    return d;
  }
  function guard(fn) {
    return async (ev) => {
      const b = ev.currentTarget;
      if (b.tagName === "FORM") ev.preventDefault();
      if (b.tagName === "BUTTON") b.disabled = true;
      try {
        await fn(ev);
      } catch (err) {
        msg(err.message);
      } finally {
        if (b.tagName === "BUTTON") b.disabled = false;
      }
    };
  }
  function on(id, event, fn) {
    $(id).addEventListener(event, guard(fn));
  }
  function btn(title, fn) {
    const b = el("button", title);
    b.type = "button";
    b.className = "ghost";
    b.onclick = guard(fn);
    return b;
  }
  function opts(id, items, preferred) {
    const s = $(id),
      keep = String(preferred ?? s.value);
    s.replaceChildren(...items.map(([v, l]) => new Option(l, v)));
    if ([...s.options].some((o) => o.value === keep)) s.value = keep;
  }
  function key() {
    const b = crypto.getRandomValues(new Uint8Array(16));
    b[6] = (b[6] & 15) | 64;
    b[8] = (b[8] & 63) | 128;
    const s = Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
    return [
      s.slice(0, 8),
      s.slice(8, 12),
      s.slice(12, 16),
      s.slice(16, 20),
      s.slice(20),
    ].join("-");
  }
  async function job(path, params = {}) {
    const r = await api(path, { ...params, request_key: key() });
    await refresh({
      job: r.id,
      generation: path.endsWith("/generate") ? r.id : undefined,
    });
    msg("已登记任务 #" + r.id);
    return r;
  }
  function source() {
    const m = value("trSource");
    $("trTopic").hidden = m !== "topic";
    $("trQuery").hidden = m === "topic";
    $("trQuery").placeholder =
      {
        ids: "论文编号，以逗号分隔",
        cluster: "聚类编号",
        search: "题名或摘要关键词",
        fulltext: "全文检索词",
      }[m] || "";
  }
  async function refresh(prefer = {}) {
    clearTimeout(timer);
    const seq = ++epoch;
    const d = await api("");
    if (seq !== epoch) return;
    state = d;
    opts(
      "trBatch",
      d.batches.map((b) => [b.id, "#" + b.id + " " + b.name]),
      prefer.batch,
    );
    opts(
      "trTopic",
      d.topics.map((t) => [t.id, t.name]),
      prefer.topic,
    );
    const bid = num("trBatch");
    opts(
      "trGeneration",
      d.tasks
        .filter(
          (t) =>
            t.batch === bid &&
            ["ibt_generate", "legacy_import"].includes(t.kind),
        )
        .map((t) => [
          t.id,
          "#" + t.id + " " + labels[t.kind] + " · " + t.status,
        ]),
      prefer.generation,
    );
    opts(
      "trDataset",
      d.datasets
        .filter((x) => x.batch === bid)
        .map((x) => [x.id, "v" + x.id + " · " + x.mode]),
      prefer.dataset,
    );
    opts(
      "trJobs",
      d.tasks.map((t) => [
        t.id,
        "#" + t.id + " " + labels[t.kind] + " · " + t.status,
      ]),
      prefer.job,
    );
    const gen = num("trGeneration");
    opts("trDarwinJob", [
      [0, "无"],
      ...d.tasks
        .filter(
          (t) =>
            t.kind === "darwin_filter" &&
            t.status === "success" &&
            t.generation === gen,
        )
        .map((t) => [t.id, "#" + t.id]),
    ]);
    opts("trAdapter", [
      ...d.tasks
        .filter(
          (t) =>
            t.kind === "lora_train" &&
            t.dataset === num("trDataset") &&
            t.status === "success",
        )
        .map((t) => ["job-" + t.id, "训练 #" + t.id]),
      ...assets
        .filter((a) => a.kind === "adapter" && a.available)
        .map((a) => ["asset-" + a.id, a.label]),
    ]);
    $("trGen").disabled = !bid || !d.llm_enabled;
    $("trGen").title = d.llm_enabled ? "" : "在工作区配置中启用 llm 后可回译";
    const tasks = [batchInfo(seq), datasetInfo(seq), result(seq)];
    await Promise.all(tasks);
    if (
      seq === epoch &&
      d.tasks.some((t) => ["pending", "running"].includes(t.status)) &&
      document.querySelector("#tab-kb.active")
    )
      timer = setTimeout(() => refresh().catch((e) => msg(e.message)), 2500);
  }
  async function batchInfo(seq) {
    const box = $("trBatchInfo"),
      id = num("trBatch");
    if (!id) {
      box.replaceChildren();
      return;
    }
    const d = await api("/batches/" + id);
    if (seq !== epoch) return;
    const p = d.papers,
      sec = el("details");
    sec.append(
      el(
        "summary",
        p.length +
          " 篇 · " +
          p.reduce((n, x) => n + x.chunks, 0) +
          " 个原文片段",
      ),
    );
    p.forEach((x) =>
      sec.append(el("p", x.split + " · " + x.title + " · " + x.chunks + " 段")),
    );
    box.replaceChildren(sec);
  }
  async function datasetInfo(seq) {
    const box = $("trExports"),
      id = num("trDataset");
    if (!id) {
      box.replaceChildren();
      return;
    }
    const d = await api("/datasets/" + id);
    if (seq !== epoch) return;
    box.replaceChildren();
    const m = d.manifest;
    box.append(
      el(
        "p",
        "训练 / 验证 / 测试 · " +
          ["train", "validation", "test"]
            .map((s) => m.counts[s] || 0)
            .join(" / ") +
          " 条 · 去重排除 " +
          m.dedup_excluded.length +
          " 条",
      ),
    );
    const p = m.training_pool;
    box.append(
      el(
        "p",
        "训练候选 · IBT " +
          p.ibt +
          " · Darwin " +
          p.darwin +
          " · 交集 " +
          p.intersection,
      ),
    );
    for (const s of ["train", "validation", "test"])
      for (const f of ["alpaca", "chatml"]) {
        const a = el("a", s + " " + f + " ↓");
        a.href = root + "/datasets/" + id + "/" + s + "." + f + ".jsonl";
        box.append(a, "　");
      }
  }
  async function result(seq) {
    const id = num("trJobs"),
      box = $("trResult");
    if (!id) {
      box.replaceChildren();
      return;
    }
    const d = await api("/tasks/" + id);
    if (seq !== epoch) return;
    box.replaceChildren(
      el(
        "p",
        labels[d.kind] +
          " · " +
          d.status +
          " · " +
          Math.round(100 * d.progress) +
          "%",
      ),
    );
    if (d.error_msg) box.append(el("pre", d.error_msg));
    if (d.remote)
      box.append(
        el(
          "p",
          "远端 " +
            (d.remote.job_id || "等待登记") +
            " · " +
            (d.remote.status || ""),
        ),
      );
    if (d.status === "failed") {
      if (d.remote?.submitting) {
        const i = el("input");
        i.placeholder = "已在百炼核实的 job_id";
        box.append(
          i,
          btn("关联远端作业", async () => {
            await api("/tasks/" + id + "/bind-remote", { job_id: i.value });
            await refresh();
          }),
        );
      } else
        box.append(
          btn("重试此任务", async () => {
            await api("/tasks/" + id + "/retry", {});
            await refresh();
          }),
        );
    }
    if (!d.result) return;
    if (d.kind === "model_compare") {
      for (const x of d.result.items) {
        const b = el("details");
        b.append(el("summary", x.question));
        for (const [k, n] of [
          ["reference", "原文答案"],
          ["base", "基座"],
          ["tuned", "适配器"],
        ])
          b.append(el("strong", n), el("p", x[k]));
        box.append(b);
      }
    } else {
      const r = { ...d.result };
      if (r.survivors) {
        r.survivors = r.survivors.length;
        delete r.survival_records;
      }
      box.append(el("pre", JSON.stringify(r, null, 2)));
    }
  }
  async function samples() {
    const gen = num("trGeneration"),
      box = $("trSampleList");
    if (!gen) throw Error("先选择回译或导入任务");
    const d = await api(
      "/tasks/" +
        gen +
        "/samples?limit=15&offset=" +
        offset +
        (num("trDarwinJob") ? "&darwin_job=" + num("trDarwinJob") : ""),
    );
    if (gen !== num("trGeneration")) return;
    box.replaceChildren(el("p", "候选 " + d.total + " 条"));
    for (const x of d.items) {
      const a = el("details");
      a.append(
        el(
          "summary",
          x.split + " · IBT " + (x.score ?? "未评分") + " · " + x.instruction,
        ),
      );
      if ("darwin" in x) {
        const stat = x.darwin?.routing;
        a.append(
          el(
            "p",
            x.split !== "train"
              ? "留出论文不参与 Darwin"
              : x.darwin
                ? "Darwin 存活 · 来源命中 " +
                  (stat?.match ?? "—") +
                  " 次，错配 " +
                  (stat?.mismatch ?? "—") +
                  " 次"
                : "未进入存活集",
          ),
        );
      }
      a.append(
        el("p", x.reason),
        el("blockquote", x.output),
        btn("核对来源原文", async () => {
          const z = await api("/chunks/" + x.chunk);
          const b = el("div");
          b.append(
            el("strong", z.title + " · " + z.location.label),
            el("pre", z.raw),
            el(
              "p",
              "原文范围 " +
                (z.location.start ?? "—") +
                " 至 " +
                (z.location.end ?? "—") +
                " · 解析批次 " +
                (z.location.run ?? "—"),
            ),
          );
          if (z.location.archived_pdf) {
            const link = el("a", "打开归档 PDF 第 " + z.location.page + " 页");
            link.href =
              root + "/chunks/" + x.chunk + "/pdf#page=" + z.location.page;
            link.target = "_blank";
            link.rel = "noopener";
            b.append(link);
          }
          a.append(b);
        }),
      );
      box.append(a);
    }
    if (offset)
      box.append(
        btn("上一页", async () => {
          offset = Math.max(0, offset - 15);
          await samples();
        }),
      );
    if (offset + 15 < d.total)
      box.append(
        btn("下一页", async () => {
          offset += 15;
          await samples();
        }),
      );
  }
  async function assetList() {
    assets = (await api("/assets")).items;
    const box = $("trAssets");
    box.replaceChildren();
    for (const a of assets) {
      const row = el(
        "p",
        a.label +
          " · " +
          (a.available ? "可用" : "缺失") +
          (a.rows != null ? " · " + a.rows + " 条" : "") +
          "　",
      );
      row.title = a.path;
      if (a.entries != null) row.append("记忆条目 " + a.entries);
      if (a.remote_id)
        row.append(a.remote_id + " · 文件记录状态 " + a.snapshot_status);
      if (a.read_error) row.append(a.read_error);
      if (a.available && ["ibt", "survivors"].includes(a.kind))
        row.append(
          btn("导入已登记样本", async () => {
            const r = await api("/assets/" + a.id + "/import", {
              request_key: key(),
            });
            const t = await api("/tasks/" + r.id);
            $("trMode").value = "legacy";
            await refresh({ batch: t.batch, generation: t.id, job: t.id });
            msg("已导入 " + t.result.imported + " 条");
          }),
        );
      box.append(row);
    }
  }
  async function open(topic) {
    await assetList();
    await refresh({ topic });
    if (topic) {
      $("trForm").hidden = false;
      $("trSource").value = "topic";
      source();
      $("trName").value = $("trTopic").selectedOptions[0]?.text || "";
    }
  }
  document.querySelector("[data-tab=kb]").addEventListener(
    "click",
    guard(() => open()),
  );
  on("trainTopic", "click", async () => {
    showTab("kb");
    await open(value("rvTopic"));
  });
  on("trNew", "click", () => {
    $("trForm").hidden = !$("trForm").hidden;
    source();
  });
  on("trSource", "change", source);
  on("trForm", "submit", async () => {
    const m = value("trSource"),
      q = value("trQuery");
    const r = await api("/batches", {
      name: value("trName"),
      source: m,
      topic: m === "topic" ? num("trTopic") : null,
      cluster: m === "cluster" ? Number(q) : null,
      query: ["search", "fulltext"].includes(m) ? q : "",
      paper_ids:
        m === "ids"
          ? q
              .trim()
              .split(/[,，\s]+/)
              .map(Number)
          : [],
      limit: num("trLimit"),
      chunks_per_paper: num("trCap"),
      validation_percent: num("trValid"),
      test_percent: num("trTest"),
      request_key: key(),
    });
    $("trForm").hidden = true;
    await refresh({ batch: r.id });
    msg("已固定语料批次 #" + r.id);
  });
  for (const id of ["trBatch", "trDataset", "trGeneration", "trJobs"])
    on(id, "change", async () => {
      offset = 0;
      $("trSampleList").replaceChildren();
      await refresh();
    });
  on("trRefresh", "click", () => refresh());
  on("trSamples", "click", async () => {
    offset = 0;
    await samples();
  });
  on("trGen", "click", () => job("/batches/" + num("trBatch") + "/generate"));
  on("trDarwin", "click", () =>
    job("/tasks/" + num("trGeneration") + "/darwin"),
  );
  on("trPublish", "click", async () => {
    const r = await api("/tasks/" + num("trGeneration") + "/datasets", {
      mode: value("trMode"),
      threshold: num("trScore"),
      darwin_job: num("trDarwinJob") || null,
    });
    await refresh({ dataset: r.id });
    msg("数据集版本 v" + r.id + " 已固定");
  });
  on("trTrain", "click", () =>
    job("/datasets/" + num("trDataset") + "/train", {
      base_model: value("trBase"),
      steps: num("trSteps"),
      max_length: num("trLength"),
      grad_accum: num("trAccum"),
      four_bit: value("trQuant") === "4",
    }),
  );
  for (const [button, action] of [
    ["trCompare", "compare"],
    ["trMerge", "merge"],
  ])
    on(button, "click", () => {
      const [source, id] = value("trAdapter").split("-");
      if (!id) throw Error("选择已训练或登记的适配器");
      return job("/datasets/" + num("trDataset") + "/model/" + action, {
        training_job: source === "job" ? Number(id) : null,
        asset: source === "asset" ? Number(id) : null,
        base_model: value("trBase"),
      });
    });
  on("trCloud", "click", () => {
    const did = num("trDataset");
    if (!did) throw Error("先选择数据集");
    if (
      !confirm(
        "将 v" +
          did +
          " 的训练集和独立验证集上传百炼，并创建可能产生费用的微调作业？",
      )
    )
      return;
    return job("/datasets/" + did + "/bailian", {
      model: value("trCloudModel"),
      name: value("trCloudName"),
      confirm_submission: true,
    });
  });
  on("trRegister", "click", async () => {
    await api("/assets", {
      kind: value("trAssetKind"),
      label: value("trAssetName"),
      path: value("trAssetPath"),
    });
    await assetList();
    await refresh();
  });
})();
