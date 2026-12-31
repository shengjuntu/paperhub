(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const opt = (value, text) => new Option(text, value);
  const labels = { keep: "纳入", skip: "排除", pending: "待评审" };
  let tid = "",
    data = null,
    version = null,
    pid = null,
    source = null,
    selectedSpan = null,
    timer = null,
    readSeq = 0,
    renderSeq = 0;
  const root = () => "/v1/reviews/topics/" + tid;
  const sourceUrl = () => "/v1/reviews/papers/" + pid + "/sources";
  const verUrl = () => root() + "/versions/" + $("rvVersion").value;
  const msg = (t) => {
    $("rvMsg").textContent = t;
  };
  async function api(path, method = "GET", body) {
    const res = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const value = await res.json();
    if (!res.ok)
      throw Error(
        typeof value.detail === "string"
          ? value.detail
          : JSON.stringify(value.detail),
      );
    return value;
  }
  function act(fn) {
    return async (e) => {
      const btn = e.currentTarget;
      if (btn.tagName === "BUTTON") btn.disabled = true;
      try {
        await fn(e);
      } catch (err) {
        msg(err.message);
      } finally {
        if (btn.tagName === "BUTTON") btn.disabled = false;
      }
    };
  }
  function on(id, event, fn) {
    $(id).addEventListener(event, act(fn));
  }
  function button(name, fn) {
    const b = el("button", name);
    b.type = "button";
    b.className = "ghost";
    b.onclick = act(fn);
    return b;
  }
  function link(title, href) {
    const a = el("a", title);
    a.href = href;
    return a;
  }
  function block(title) {
    const b = el("article");
    b.className = "item";
    b.append(el("strong", title));
    return b;
  }
  function status(v) {
    return v.published
      ? "已发布"
      : {
          success: "草稿",
          pending: "排队中",
          running: "生成中",
          failed: "失败",
        }[v.status] || v.status;
  }
  async function options(prefer) {
    const d = await api("/v1/discovery/options");
    const sel = $("rvTopic");
    sel.replaceChildren(...d.topics.map((t) => opt(t.id, t.name)));
    if (d.topics.some((t) => String(t.id) === String(prefer)))
      sel.value = String(prefer);
    await switchTopic();
  }
  function resetReader() {
    ++readSeq;
    pid = null;
    source = null;
    selectedSpan = null;
    $("rvReader").hidden = true;
  }
  async function switchTopic() {
    clearTimeout(timer);
    ++renderSeq;
    tid = $("rvTopic").value;
    data = null;
    version = null;
    resetReader();
    msg("");
    $("rvWork").hidden = $("rvScope").hidden = !tid;
    $("rvQuestion").value = "";
    for (const id of [
      "rvPapers",
      "rvFound",
      "rvChanges",
      "rvDraft",
      "rvVersion",
      "rvBase",
    ])
      $(id).replaceChildren();
    if (tid) await refresh();
    else msg("先新建研究专题，或在论文雷达中选择已有专题。");
  }
  async function refresh(prefer) {
    const target = tid,
      d = await api(root());
    if (target !== tid) return;
    if (!data || $("rvQuestion").value === data.question)
      $("rvQuestion").value = d.question;
    data = d;
    $("rvEngine").querySelector("[value=llm]").disabled = !d.llm_enabled;
    renderPapers();
    const sel = $("rvVersion"),
      v = prefer || Number(sel.value);
    sel.replaceChildren(
      ...d.versions.map((x) =>
        opt(x.version, "v" + x.version + " · " + status(x)),
      ),
    );
    if (d.versions.some((x) => x.version === v)) sel.value = String(v);
    await selectVersion();
  }
  async function decision(p, choice, reason, origin) {
    const t = tid;
    await api(root() + "/papers/" + p.id, "PUT", { choice, reason, origin });
    if (t === tid) {
      if (pid === p.id && choice !== "keep") resetReader();
      await refresh();
      msg("已记录取舍");
    }
  }
  function renderPapers() {
    $("rvPapers").replaceChildren(
      ...data.papers.map((p) => {
        const b = block(p.title),
          row = el("div");
        row.className = "row wrap";
        b.append(
          el(
            "p",
            labels[p.choice] +
              " · " +
              p.origin +
              (p.reason ? " · " + p.reason : ""),
          ),
        );
        const reason = el("input");
        reason.placeholder = "选文理由（可选）";
        reason.value = p.reason;
        row.append(reason);
        for (const [v, n] of Object.entries(labels))
          row.append(button(n, () => decision(p, v, reason.value, "手选")));
        if (p.choice === "keep")
          row.append(button("摘录证据", () => readPaper(p)));
        const history = el("div");
        row.append(
          button("取舍记录", async () => {
            const d = await api(root() + "/papers/" + p.id + "/history");
            history.replaceChildren(
              ...d.items.map((x) =>
                el(
                  "p",
                  [x.created, labels[x.choice], x.origin, x.reason]
                    .filter(Boolean)
                    .join(" · "),
                ),
              ),
            );
          }),
        );
        b.append(row, history);
        return b;
      }),
    );
    $("rvCount").textContent = "（" + data.evidence.length + "）";
    $("rvEvidence").replaceChildren(
      ...data.evidence.map((e) => {
        const b = block(
          "E" + e.id + " · " + e.paper.title + " · " + e.source.label,
        );
        b.append(el("blockquote", e.quote));
        b.append(
          button("撤下摘录", async () => {
            await api(root() + "/evidence/" + e.id, "DELETE");
            await refresh();
          }),
        );
        return b;
      }),
    );
  }
  on("rvNew", "click", () => {
    $("rvCreate").hidden = !$("rvCreate").hidden;
    if (!$("rvCreate").hidden) $("rvName").focus();
  });
  on("rvCreateBtn", "click", async () => {
    const d = await api("/v1/discovery/topics", "POST", {
      name: $("rvName").value.trim(),
    });
    $("rvCreate").hidden = true;
    $("rvName").value = "";
    await options(d.id);
  });
  on("rvTopic", "change", switchTopic);
  on("rvSaveQ", "click", async () => {
    await api(root() + "/scope", "PUT", { question: $("rvQuestion").value });
    data.question = $("rvQuestion").value;
    msg("研究问题已保存");
  });
  on("rvFrom", "change", () => {
    $("rvQuery").placeholder =
      $("rvFrom").value === "library" ? "论文题名或关键词" : "聚类编号";
    $("rvQuery").hidden = $("rvFrom").value === "seed";
    $("rvFound").replaceChildren();
  });
  on("rvFind", "click", async () => {
    const t = tid,
      mode = $("rvFrom").value,
      q = $("rvQuery").value.trim();
    let papers,
      origin = mode === "seed" ? "种子" : "手选";
    if (mode === "library") {
      if (!q) throw Error("请输入论文题名或关键词");
      const d = await api("/v1/tools/search_papers", "POST", {
        query: q,
        limit: 40,
      });
      papers = d.items || d.papers || [];
    } else if (mode === "seed") papers = (await api(root() + "/seeds")).items;
    else {
      if (!/^\d+$/.test(q)) throw Error("请输入聚类编号，可在聚类页查看");
      const d = await api(
        "/v1/discovery" +
          "/clusters/" +
          q +
          "/members?limit=500",
      );
      origin =
        ("索引 v" + d.edition_id + " · 聚类") +
        " #" +
        q;
      papers = d.members
        .filter((p) => p.paper_id > 0)
        .map((p) => ({ id: p.paper_id, title: p.title || p.filename }));
    }
    if (t !== tid) return;
    async function addCandidates(ids) {
      if (t !== tid) return;
      const r = await api(root() + "/candidates", "POST", {
        paper_ids: ids,
        origin,
      });
      if (t === tid) {
        await refresh();
        msg("新增候选 " + r.added + " 篇，已有 " + r.existing + " 篇");
      }
    }
    $("rvFound").replaceChildren(
      ...papers.map((p) => {
        const row = el("div", p.title + " ");
        row.append(button("加入候选", () => addCandidates([p.id])));
        return row;
      }),
    );
    if (["cluster", "old"].includes(mode) && papers.length) {
      $("rvFound").prepend(
        button("将列出的 " + papers.length + " 篇加入候选", () =>
          addCandidates(papers.map((p) => p.id)),
        ),
      );
    }
    if (!papers.length) $("rvFound").textContent = "没有找到已关联的论文";
  });
  async function readPaper(p) {
    resetReader();
    pid = p.id;
    const seq = readSeq;
    $("rvReaderTitle").textContent = p.title;
    $("rvQuote").value = $("rvNote").value = $("rvOriginal").value = "";
    const d = await api(sourceUrl());
    if (seq !== readSeq) return;
    $("rvSource").replaceChildren(...d.items.map((x) => opt(x.key, x.label)));
    $("rvReader").hidden = false;
    if (d.items.length) await readSource();
    else msg("尚无摘要或可摘录文本，请先解析 PDF。");
  }
  async function readSource() {
    source = null;
    selectedSpan = null;
    const seq = ++readSeq;
    $("rvOriginal").value = $("rvQuote").value = $("rvNote").value = "";
    const s = await api(
      sourceUrl() + "?key=" + encodeURIComponent($("rvSource").value),
    );
    if (seq === readSeq) {
      source = s;
      $("rvOriginal").value = s.text;
    }
  }
  on("rvSource", "change", readSource);
  on("rvUse", "click", () => {
    const box = $("rvOriginal");
    const start = box.selectionStart,
      end = box.selectionEnd;
    if (!source || end <= start || end - start > 3000)
      throw Error("请选择 1 至 3000 字符的原文");
    // HTML textareas normalize CRLF; translate display offsets into the stored original.
    const toOriginal = (i) => {
      let raw = 0;
      for (let displayed = 0; displayed < i; displayed++) {
        raw += source.text.slice(raw, raw + 2) === "\r\n" ? 2 : 1;
      }
      return raw;
    };
    const a = toOriginal(start),
      b = toOriginal(end);
    selectedSpan = {
      offset: Array.from(source.text.slice(0, a)).length,
      quote: source.text.slice(a, b),
    };
    $("rvQuote").value = selectedSpan.quote;
  });
  on("rvQuote", "input", () => {
    selectedSpan = null;
  });
  on("rvCapture", "click", async () => {
    if (!source) throw Error("请先选择原文位置");
    const { quote, offset } = selectedSpan || {
      quote: $("rvQuote").value,
      offset: null,
    };
    const e = await api(root() + "/papers/" + pid + "/evidence", "POST", {
      key: source.key,
      token: source.token,
      quote,
      offset,
      note: $("rvNote").value.trim(),
    });
    await refresh();
    msg("已保存证据 E" + e.id);
  });
  on("rvRun", "click", async () => {
    if ($("rvQuestion").value.trim() !== data.question)
      await api(root() + "/scope", "PUT", { question: $("rvQuestion").value });
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, (x) => x.toString(16).padStart(2, "0")).join(
      "",
    );
    const key = [
      hex.slice(0, 8),
      hex.slice(8, 12),
      hex.slice(12, 16),
      hex.slice(16, 20),
      hex.slice(20),
    ].join("-");
    const r = await api(root() + "/versions", "POST", {
      engine: $("rvEngine").value,
      request_key: key,
    });
    await refresh(r.version);
    msg("已提交 v" + r.version);
  });
  function cit(e, num, quotes) {
    const detail = el("details");
    detail.append(
      el(
        "summary",
        "E" + e.id + " · " + e.paper.title + " · " + e.source.label,
      ),
      el("blockquote", quotes.join(" … ")),
      el("p", e.context),
    );
    if (e.pdf_sha256) {
      const a = link(
        "打开此版 PDF 第 " + e.source.page + " 页",
        root() +
          "/versions/" +
          num +
          "/evidence/" +
          e.id +
          "/pdf#page=" +
          e.source.page,
      );
      a.target = "_blank";
      a.rel = "noopener";
      detail.append(a);
    } else if (e.source.kind === "page")
      detail.append(el("p", "保存了当时的解析文本，此引文没有 PDF 副本。"));
    return detail;
  }
  async function selectVersion() {
    clearTimeout(timer);
    const seq = ++renderSeq,
      num = Number($("rvVersion").value);
    version = null;
    $("rvDraft").replaceChildren();
    $("rvChanges").replaceChildren();
    $("rvBase").replaceChildren(
      ...data.versions
        .filter((v) => v.version !== num && v.status === "success")
        .map((v) => opt(v.version, "v" + v.version)),
    );
    const prior = data.versions.find(
      (v) => v.version < num && v.status === "success",
    );
    if (prior) $("rvBase").value = String(prior.version);
    if (!num) return;
    const v = await api(verUrl());
    if (seq !== renderSeq) return;
    version = v;
    render();
    if (["running", "pending"].includes(v.status))
      timer = setTimeout(() => {
        if (seq === renderSeq) refresh(num).catch((err) => msg(err.message));
      }, 900);
  }
  function render() {
    const v = version,
      box = $("rvDraft");
    box.replaceChildren(
      el("h4", "v" + v.version + " · " + status(v)),
      el("p", v.input.question),
    );
    const method =
      v.input.engine === "llm"
        ? "证据 MapReduce · " + v.input.model.model
        : "原文与读者笔记";
    box.append(
      el(
        "p",
        method +
          (v.input.continuation
            ? " · 沿用 v" + v.input.continuation.version + " 的人工修订"
            : ""),
      ),
    );
    if (!v.body) {
      box.append(el("p", v.error || "等待后台生成"));
      return;
    }
    const refs = new Map(v.input.evidence.map((e) => [e.id, e]));
    for (const c of v.body.claims) {
      const item = block(c.text);
      for (const id of new Set(c.supports.map((r) => r.id)))
        item.append(
          cit(
            refs.get(id),
            v.version,
            c.supports.filter((r) => r.id === id).map((r) => r.quote),
          ),
        );
      box.append(item);
    }
    if (v.body.gaps.length) {
      box.append(el("h4", "待核查"));
      for (const gap of v.body.gaps) box.append(el("p", gap));
    }
    const cited = new Set(
      v.body.claims.flatMap((c) => c.supports.map((r) => r.id)),
    );
    const unseen = v.input.evidence.filter((e) => !cited.has(e.id));
    if (unseen.length) {
      const more = el("details");
      more.append(el("summary", "本版尚未引用的证据（" + unseen.length + "）"));
      for (const e of unseen) more.append(cit(e, v.version, [e.quote]));
      box.append(more);
    }
    const actions = el("div");
    actions.className = "row wrap";
    actions.append(
      link("导出 Markdown", verUrl() + "/report.md"),
      link("导出 JSONL", verUrl() + "/report.jsonl"),
    );
    if (!v.published) {
      actions.append(
        button("修订草稿", editDraft),
        button("发布此版", async () => {
          await api(verUrl() + "/publish", "POST", { etag: v.etag });
          await refresh(v.version);
          msg("v" + v.version + " 已发布");
        }),
      );
    }
    box.append(actions);
  }
  function editDraft() {
    const v = version;
    const box = $("rvDraft"),
      rows = el("div"),
      gaps = el("textarea");
    gaps.value = v.body.gaps.join("\n");
    box.replaceChildren(el("h4", "修订 v" + v.version), rows);
    function add(c) {
      const b = el("div");
      b.className = "item";
      const text = el("textarea");
      text.value = c.text;
      const select = el("select");
      select.multiple = true;
      select.setAttribute("aria-label", "引用证据（可多选）");
      select.replaceChildren(
        ...v.input.evidence.map((e) => {
          const o = opt(
            e.id,
            "E" + e.id + " · " + e.source.label + " · " + e.quote.slice(0, 80),
          );
          o.selected = c.supports.some((r) => r.id === e.id);
          return o;
        }),
      );
      b.append(
        text,
        select,
        button("移除此条", () => b.remove()),
      );
      rows.append(b);
      b.read = () => ({
        text: text.value,
        supports: Array.from(
          select.selectedOptions,
          (o) =>
            c.supports.find((r) => r.id === Number(o.value)) || {
              id: Number(o.value),
              quote: v.input.evidence.find((e) => e.id === Number(o.value))
                .quote,
            },
        ),
      });
    }
    v.body.claims.forEach(add);
    box.append(
      button("添加结论", () => add({ text: "", supports: [] })),
      el("h4", "待核查问题（每行一项）"),
      gaps,
      button("保存修订", async () => {
        await api(verUrl(), "PUT", {
          etag: v.etag,
          claims: Array.from(rows.children, (b) => b.read()),
          gaps: gaps.value
            .split("\n")
            .map((s) => s.trim())
            .filter(Boolean),
        });
        await refresh(v.version);
        msg("草稿已保存");
      }),
      button("取消修订", () => {
        render();
      }),
    );
  }
  on("rvVersion", "change", selectVersion);
  on("rvDiff", "click", async () => {
    if (!$("rvBase").value) throw Error("请先生成另一版综述");
    const seq = renderSeq,
      d = await api(verUrl() + "/compare?base=" + $("rvBase").value);
    if (seq !== renderSeq) return;
    const box = $("rvChanges");
    box.replaceChildren(el("h4", "v" + d.from + " → v" + d.to));
    const sections = [
      ["新增论文", d.paper_added.map((p) => p.title)],
      ["移出论文", d.paper_removed.map((p) => p.title)],
      ["新增证据", d.evidence_added.map((n) => "E" + n)],
      ["移出证据", d.evidence_removed.map((n) => "E" + n)],
      ["新增结论", d.claim_added.map((x) => x.text)],
      ["移除结论", d.claim_removed.map((x) => x.text)],
      [
        "修订结论",
        d.claim_changed.map((x) => x.before.text + " → " + x.after.text),
      ],
      ["新增待核查", d.gap_added],
      ["已移出待核查", d.gap_removed],
      ["研究问题变更", d.question_change],
    ];
    let any = false;
    for (const [name, items] of sections)
      if (items.length) {
        any = true;
        box.append(el("strong", name + "（" + items.length + "）"));
        for (const s of items) box.append(el("p", s));
      }
    if (!any) box.append(el("p", "两个版本内容一致"));
  });
  document.querySelector("[data-tab=survey]").addEventListener(
    "click",
    act(() => options(tid)),
  );
  on("openReview", "click", async () => {
    showTab("survey");
    await options($("topicPick").value);
  });
})();
