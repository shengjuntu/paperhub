(() => {
  const $ = (id) => document.getElementById(id);
  const pageState = { year: "", session: "", q: "", view: "all", page: 1 };
  const selected = new Set();
  let data,
    generation = 0,
    readGeneration = 0,
    focused = null,
    watch = 0;
  const note = (msg) => {
    $("ibNotice").textContent = msg;
  };
  const safe = (fn) => async (e) => {
    try {
      await fn(e);
    } catch (err) {
      note(err.message);
    }
  };
  const views = {
    all: "全部",
    unread: "未读",
    starred: "星标",
    ready: "有 PDF",
    missing: "缺 PDF",
  };
  function facet(key, text, count, attr, active) {
    return (
      '<button type="button" ' +
      attr +
      '="' +
      esc(key) +
      '" aria-pressed="' +
      active +
      '"><span>' +
      esc(text) +
      "</span><small>" +
      count +
      "</small></button>"
    );
  }
  function actions() {
    $("ibBulk").hidden = !selected.size;
    $("ibSelected").textContent = "已选 " + selected.size + " 篇";
    $("ibAdd").disabled = !$("ibTopic").value;
    $("ibAll").checked =
      !!data?.items.length && data.items.every((x) => selected.has(x.id));
    $("ibAll").indeterminate = selected.size > 0 && !$("ibAll").checked;
    $("ibList")
      .querySelectorAll("[data-check]")
      .forEach((x) => {
        x.checked = selected.has(Number(x.dataset.check));
      });
  }
  async function topics() {
    const d = await getJSON("/v1/discovery/options"),
      last = $("ibTopic").value;
    $("ibTopic").innerHTML = d.topics.length
      ? d.topics
          .map(
            (t) => '<option value="' + t.id + '">' + esc(t.name) + "</option>",
          )
          .join("")
      : '<option value="">请先在论文雷达创建专题</option>';
    if (d.topics.some((t) => String(t.id) === last)) $("ibTopic").value = last;
    actions();
  }
  function reset() {
    pageState.page = 1;
    selected.clear();
    closeReader(false);
    $("ibList").scrollTop = 0;
  }
  async function refresh() {
    const serial = ++generation;
    const params = new URLSearchParams({
      view: pageState.view,
      q: pageState.q,
      page: pageState.page,
    });
    if (pageState.year) {
      params.set("year", pageState.year);
      params.set("session", pageState.session);
    }
    const fresh = await getJSON("/v1/inbox?" + params);
    if (serial !== generation) return;
    data = fresh;
    pageState.page = data.page;
    $("ibYear").innerHTML =
      '<option value="">全部论文</option>' +
      data.editions
        .map(
          (e) =>
            '<option value="' +
            e.year +
            '">Interspeech ' +
            e.year +
            " · " +
            e.total +
            "</option>",
        )
        .join("");
    $("ibYear").value = pageState.year;
    $("ibViews").innerHTML = Object.entries(views)
      .map(([k, v]) =>
        facet(
          k,
          v,
          data.counts[k === "all" ? "total" : k],
          "data-view",
          k === pageState.view,
        ),
      )
      .join("");
    $("ibSessionsBox").hidden = !pageState.year;
    $("ibSessions").innerHTML =
      facet(
        "",
        "全部分会场",
        data.editions.find((e) => String(e.year) === pageState.year)?.total ||
          0,
        "data-session",
        !pageState.session,
      ) +
      data.sessions
        .map((s) =>
          facet(
            s.session,
            s.session,
            s.total,
            "data-session",
            s.session === pageState.session,
          ),
        )
        .join("");
    filterSessions();
    $("ibScope").textContent =
      pageState.session ||
      (pageState.year ? "Interspeech " + pageState.year : "全部论文");
    const prevTop = $("ibList").scrollTop;
    $("ibList").innerHTML =
      data.items
        .map((x) => {
          const subtitle = [
            x.authors.slice(0, 3).join(", "),
            x.sessions.length
              ? x.sessions.map((s) => s.year + " · " + s.session).join(" / ")
              : x.source,
            x.snippet,
          ]
            .filter(Boolean)
            .join(" · ");
          return (
            '<div class="ibRow ' +
            (!x.seen ? "unread " : "") +
            (focused === x.id ? "selected" : "") +
            '">' +
            '<input type="checkbox" data-check="' +
            x.id +
            '" aria-label="选择 ' +
            esc(x.title) +
            '">' +
            '<button data-star="' +
            x.id +
            '" aria-label="星标 ' +
            esc(x.title) +
            '" aria-pressed="' +
            !!x.starred +
            '">' +
            (x.starred ? "★" : "☆") +
            "</button>" +
            '<button data-open="' +
            x.id +
            '"><strong>' +
            esc(x.title) +
            "</strong><small>" +
            esc(subtitle) +
            "</small></button>" +
            "<time>" +
            esc((x.created_at || "").slice(0, 10)) +
            "<small>" +
            (x.file_id ? "有 PDF" : "缺 PDF") +
            "</small></time></div>"
          );
        })
        .join("") || '<p class="ibEmpty">当前条件没有论文</p>';
    $("ibList").scrollTop = prevTop;
    const max = Math.max(1, Math.ceil(data.total / data.size));
    $("ibRange").textContent =
      data.total + " 篇 · 第 " + data.page + " / " + max + " 页";
    $("ibPrev").disabled = data.page <= 1;
    $("ibNext").disabled = data.page >= max;
    $("ibRepair").hidden = !pageState.year;
    $("ibRepair").textContent =
      "补采" + (pageState.session ? "此分会场" : "本届会议") + "缺失 PDF";
    for (const id of selected)
      if (!data.items.some((x) => x.id === id)) selected.delete(id);
    actions();
  }
  const act = (ids, action, topic) =>
    postJSON("/v1/inbox/actions", { paper_ids: ids, action, topic });
  function closeReader(restore = true) {
    const id = focused;
    focused = null;
    ++readGeneration;
    $("ibReader").hidden = true;
    if (restore)
      $("ibList")
        .querySelector('[data-open="' + id + '"]')
        ?.focus({ preventScroll: true });
  }
  async function openReader(id) {
    const token = ++readGeneration,
      row = data.items.find((x) => x.id === id);
    if (!row) return;
    const p = await getJSON("/v1/papers/" + id);
    if (token !== readGeneration) return;
    if (!row.seen) await act([id], "read");
    if (token !== readGeneration) return;
    row.seen = 1;
    focused = id;
    $("ibList")
      .querySelectorAll(".ibRow.selected")
      .forEach((n) => n.classList.remove("selected"));
    const node = $("ibList")
      .querySelector('[data-open="' + id + '"]')
      ?.closest(".ibRow");
    node?.classList.add("selected");
    node?.classList.remove("unread");
    $("ibReader").innerHTML =
      '<div class="row wrap between"><h3>' +
      esc(p.title) +
      '</h3><button class="ghost" id="ibClose">返回列表</button></div><div class="meta">' +
      esc(row.authors.join(", ")) +
      "</div><p>" +
      esc(p.abstract || "暂无摘要") +
      '</p><div class="actions">' +
      (row.file_id
        ? '<a class="smallLink" target="_blank" rel="noopener" href="/v1/files/' +
          row.file_id +
          '/pdf">打开 PDF</a>'
        : "<span>缺本地 PDF</span>") +
      '<button class="ghost" id="ibFull">论文详情与阅读卡</button></div>';
    $("ibReader").hidden = false;
    $("ibReader").focus();
    $("ibClose").onclick = safe(async () => {
      closeReader();
      await refresh();
      $("ibList").scrollIntoView({ block: "nearest" });
    });
    $("ibFull").onclick = safe(async () => {
      await loadPaperDetail(id);
      $("backToSearch").textContent = "返回论文收件箱";
      $("backToSearch").onclick = safe(async () => {
        showTab("inbox");
        closeReader();
        await refresh();
      });
    });
  }
  $("ibList").onclick = safe(async (e) => {
    const t = e.target.closest("[data-star],[data-open],[data-check]");
    if (!t) return;
    if (t.dataset.check) {
      const id = Number(t.dataset.check);
      t.checked ? selected.add(id) : selected.delete(id);
      actions();
      return;
    }
    if (t.dataset.open) {
      await openReader(Number(t.dataset.open));
      return;
    }
    const id = Number(t.dataset.star);
    await act(
      [id],
      t.getAttribute("aria-pressed") === "true" ? "unstar" : "star",
    );
    await refresh();
  });
  function bindFacet(container, attr, field) {
    $(container).onclick = safe(async (e) => {
      const t = e.target.closest("[" + attr + "]");
      if (!t) return;
      reset();
      pageState[field] = t.getAttribute(attr);
      await refresh();
    });
  }
  function filterSessions() {
    const term = $("ibFindSession").value.toLowerCase().trim();
    for (const button of $("ibSessions").children) {
      button.hidden = Boolean(
        term &&
          button.dataset.session &&
          !button.dataset.session.toLowerCase().includes(term),
      );
    }
  }
  $("ibFindSession").oninput = filterSessions;
  $("refresh").addEventListener(
    "click",
    safe(async () => {
      if ($("tab-inbox").classList.contains("active")) await refresh();
    }),
  );
  bindFacet("ibViews", "data-view", "view");
  bindFacet("ibSessions", "data-session", "session");
  $("ibYear").onchange = safe(async () => {
    reset();
    $("ibFindSession").value = "";
    pageState.year = $("ibYear").value;
    pageState.session = "";
    await refresh();
  });
  $("ibSearch").onsubmit = safe(async (e) => {
    e.preventDefault();
    reset();
    pageState.q = $("ibQuery").value.trim();
    await refresh();
  });
  for (const [k, step] of [
    ["ibPrev", -1],
    ["ibNext", 1],
  ])
    $(k).onclick = safe(async () => {
      selected.clear();
      closeReader(false);
      pageState.page += step;
      $("ibList").scrollTop = 0;
      await refresh();
    });
  $("ibAll").onchange = () => {
    selected.clear();
    if ($("ibAll").checked) for (const x of data.items) selected.add(x.id);
    actions();
  };
  $("ibBulk").onclick = safe(async (e) => {
    const op = e.target.id === "ibAdd" ? "topic" : e.target.dataset.ibBulk;
    if (!op || !selected.size) return;
    const job = await act(
      [...selected],
      op,
      op === "topic" ? Number($("ibTopic").value) : null,
    );
    note((op === "topic" ? "已纳入专题 " : "已更新 ") + job.count + " 篇");
    selected.clear();
    await refresh();
  });
  $("ibTopic").onchange = actions;
  async function progress(id) {
    const seq = ++watch;
    note("任务 #" + id + " 已提交");
    while (seq === watch) {
      const j = await getJSON("/v1/harvest/jobs/" + id + "?limit=1");
      if (seq !== watch) return;
      const done = !["pending", "running"].includes(j.status);
      note(
        "任务 #" +
          id +
          " · " +
          ({
            success: "完成",
            partial: "部分成功",
            failed: "失败",
            running: "处理中",
            pending: "等待中",
          }[j.status] || j.status) +
          " · " +
          j.done +
          "/" +
          j.found +
          " · 失败 " +
          j.failed +
          (j.error_msg ? " · " + j.error_msg : ""),
      );
      if (done) {
        await refresh();
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 900));
    }
  }
  $("ibRepair").onclick = safe(async () => {
    const r = await postJSON("/v1/inbox/repair", {
      year: Number(pageState.year),
      session: pageState.session,
    });
    if (r.job_id) await progress(r.job_id);
    else {
      note("此范围没有需要补采的 PDF");
      await refresh();
    }
  });
  document.querySelector("[data-tab=inbox]").addEventListener(
    "click",
    safe(() => Promise.all([refresh(), topics()])),
  );
})();
