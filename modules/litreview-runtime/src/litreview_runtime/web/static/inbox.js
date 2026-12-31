(() => {
  const $ = id => document.getElementById(id);
  const icon = name => '<svg aria-hidden="true"><use href="#i-' + name + '"/></svg>';
  const safe = fn => async (...args) => { try { await fn(...args); } catch(e) { note(e.message); } };
  let timer;
  function note(message) {
    $("ibNotice").textContent = message;
    clearTimeout(timer);
    timer = setTimeout(() => $("ibNotice").textContent = "", 6500);
  }
  const active = () => $("tab-inbox").classList.contains("active");
  const phone = () => matchMedia("(max-width: 820px)").matches;
  const views = { all:"全部论文", unread:"未读", starred:"星标", ready:"有 PDF", missing:"缺 PDF" };
  const selected = new Set(), expanded = new Set();
  const pageState = { view:"all", year:"", session:"", q:"", period:"", basis:"auto",
    tz:Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC", page:1 };
  let conferenceName="";
  function clearConference(){
    delete pageState.conference_job;
    conferenceName="";
  }
  document.addEventListener("conference-read",e=>{
    Object.assign(pageState,{conference_job:e.detail.job,session:e.detail.session,view:"all",year:"",period:"",q:""});
    conferenceName=e.detail.name;
    $("ibQuery").value=$("ibFindSession").value="";
    $("ibPDF").value="all";reset();showTab("inbox");
  });
  const now = new Date();
  const localDay = d => [d.getFullYear(), String(d.getMonth()+1).padStart(2,"0"), String(d.getDate()).padStart(2,"0")].join("-");
  const ago = n => localDay(new Date(now.getFullYear(),now.getMonth(),now.getDate()-n));
  const cutoff = localDay(new Date(now.getFullYear(),now.getMonth()-11,1)).slice(0,7);
  const source = x => x.sessions.length ? "Interspeech " + x.sessions[0].year :
    ({local:"本地论文",arxiv:"arXiv",confgrab:"会议论文",zotero:"Zotero"})[x.source] || x.source;
  const origin = x => x.date_source==="added" ? "入库" : x.date_source==="downloaded" ? "下载" : "下载时间未知";
  let generation=0, readGeneration=0, data, focused=null, watch=0, statusKey="", userReading=false;
  function label(day) {
    if(day==="unknown") return "下载时间未知";
    if(day===ago(0)) return "今天";
    if(day===ago(1)) return "昨天";
    const [y,m,d] = day.split("-");
    return (y!=now.getFullYear() || !m ? y+"年" : "") + (m ? Number(m)+"月" : "") + (d ? Number(d)+"日" : "");
  }
  function dateLabel(x) {
    const d=x.date.slice(0,10);
    if(d==="unknown") return "日期未知";
    return (d===ago(0) ? x.date.slice(11,16) : label(d)) + (pageState.basis==="auto" && x.date_source==="added"?" 入库":"");
  }
  function facet(key, text, count, attr, on, glyph="") {
    return '<button type="button" '+attr+'="'+esc(key)+'" aria-pressed="'+on+'">'+
      (glyph?icon(glyph):"")+'<span>'+esc(text)+'</span><small>'+count+'</small></button>';
  }
  // Each recent day gets a stop. Month and year rows include their children.
  function drawDates() {
    const dates = data.days, totals = {}, months = new Map();
    for (const d of Object.keys(dates).sort().reverse()) {
      if (d==="unknown") continue;
      const y=d.slice(0,4), m=d.slice(0,7);
      totals[y]=(totals[y]||0)+dates[d];
      totals[m]=(totals[m]||0)+dates[d];
      if(!months.has(m)) months.set(m,[]);
      months.get(m).push(d);
    }
    const line = (k, n, kind, title=label(k)) => '<div class="timeLine '+kind+'">'+
      facet(k,title,n,"data-period",pageState.period===k)+'</div>';
    let html="", last="";
    for (const [m, days] of months) {
      const y=m.slice(0,4);
      if (m<cutoff) {
        if (y!==last) {
          const old=Array.from(months.keys()).filter(k=>k.startsWith(y) && k<cutoff);
          const partial=old.reduce((a,k)=>a+totals[k],0)!==totals[y];
          if (!partial) html+='<div class="timeYear">'+line(y,totals[y],"old")+
            '<button class="iconBtn" data-expand="'+y+'" aria-expanded="'+expanded.has(y)+'" aria-label="展开'+y+'年">'+
            icon(expanded.has(y)?"more":"next")+'</button></div>';
          last=y;
          if(partial) expanded.add(y);
        }
        if(!expanded.has(y)) continue;
      }
      const recent=days.filter(d=>d>=ago(6));
      html+=line(m,totals[m],m<cutoff?"minor":"month");
      for(const d of recent) html+=line(d,dates[d],"minor");
    }
    if(dates.unknown) html+=line("unknown",dates.unknown,"month");
    $("ibDates").innerHTML=html||'<p>暂无记录</p>';
    $("ibReset").classList.toggle("active",!pageState.period);
  }
  function actions() {
    $("ibBulk").hidden=!selected.size;
    $("ibSelected").textContent="已选 "+selected.size+" 篇";
    $("ibAdd").disabled=!$("ibTopic").value;
    $("ibAll").checked=!!data?.items.length && data.items.every(x=>selected.has(x.id));
    $("ibAll").indeterminate=selected.size>0&&!$("ibAll").checked;
    for (const input of $("ibList").querySelectorAll("[data-check]")) input.checked=selected.has(+input.dataset.check);
  }
  function drawViews() {
    $("ibViews").innerHTML=["all","unread","starred"].map((k,i)=>
      facet(k,views[k],data.counts[k==="all"?"total":k],"data-view",k===pageState.view,["in","unread","star"][i])).join("");
  }
  function filterSessions() {
    const term=$("ibFindSession").value.trim().toLowerCase();
    for(const el of $("ibSessions").children) el.hidden=!!(term&&!el.dataset.session.toLowerCase().includes(term));
  }
  function draw() {
    drawViews(); drawDates();
    $("ibYear").replaceChildren(new Option("全部会议与来源",""),...data.editions.map(e=>new Option("Interspeech "+e.year+" · "+e.total,e.year)));
    $("ibYear").value=pageState.year;
    $("ibSessionsBox").hidden=!pageState.year;
    $("ibSessions").innerHTML=facet("","全部分会场",data.editions.find(x=>x.year==pageState.year)?.total||0,"data-session",!pageState.session)+
      data.sessions.map(s=>facet(s.session,s.session,s.total,"data-session",s.session===pageState.session)).join("");
    filterSessions();
    $("ibRepair").hidden=!pageState.year;
    $("ibScope").textContent=pageState.view==="all"?"收件箱":views[pageState.view];
    $("ibCount").textContent=data.total.toLocaleString()+" 篇";
    const filters=[conferenceName,pageState.period&&label(pageState.period),pageState.year&&"Interspeech "+pageState.year,pageState.session,pageState.q].filter(Boolean);
    $("ibCriteria").innerHTML=filters.length?'<button title="清除筛选">'+esc(filters.join(" · "))+' ×</button>':"";
    const scroll=$("ibList").scrollTop;
    $("ibList").innerHTML=data.items.map(x=>{
      const sub=x.authors.length ? x.authors.slice(0,2).join(", ")+(x.authors.length>2?" 等":"") : x.sessions[0]?.session;
      return '<article class="ibRow '+(!x.seen?"unread ":"")+(x.id===focused?"selected":"")+'">'+
        '<input type="checkbox" data-check="'+x.id+'" aria-label="选择 '+esc(x.title)+'">'+
        '<button class="letter" data-paper="'+x.id+'"><span class="letterHeader"><span>'+esc(source(x))+'</span><time title="'+esc(x.date+' · '+origin(x))+'">'+esc(dateLabel(x))+'</time></span>'+
        '<strong>'+esc(x.title)+'</strong><small>'+esc(sub||x.snippet||(x.file_id?x.parse_status==="success"?"PDF 原文":x.parse_status==="failed"?"解析待检查":"等待解析":"仅题录"))+'</small></button>'+
        '<button class="iconBtn star" data-star="'+x.id+'" aria-label="星标 '+esc(x.title)+'" aria-pressed="'+!!x.starred+'">'+icon("star")+'</button></article>';
    }).join("") || '<div class="noMail">'+icon("in")+'<h3>'+(filters.length||pageState.view!=="all"?"没有匹配的论文":"收件箱还没有论文")+'</h3>'+
       (filters.length||pageState.view!=="all"?'<button id="ibClear">查看全部</button>':'<button data-open="vault">添加下载目录</button>')+'</div>';
    $("ibList").scrollTop=scroll;
    const max=Math.max(1,Math.ceil(data.total/data.size));
    $("ibRange").textContent="第 "+data.page+" / "+max+" 页";
    $("ibPrev").disabled=data.page<=1;
    $("ibNext").disabled=data.page>=max;
    for(const id of selected) if(!data.items.some(x=>x.id===id)) selected.delete(id);
    actions();
  }
  function clearFocus() {
    ++readGeneration; userReading=false; focused=null;
    $("tab-inbox").classList.remove("reading");
    $("ibReader").replaceChildren();
  }
  async function refresh(quiet=false) {
    const serial=++generation, params=new URLSearchParams(pageState);
    if(!pageState.year) params.delete("year");
    const fresh=await getJSON("/v1/inbox?"+params);
    if(serial!==generation) return;
    const before=current();
    if(quiet && userReading && focused && !fresh.items.some(x=>x.id===focused))return;
    data=fresh; pageState.page=data.page;
    const row=data.items.find(x=>x.id===focused);
    if(!row) clearFocus();
    if(!focused && !phone()) focused=data.items[0]?.id||null;
    draw();
    if(!focused) {
      $("ibReader").innerHTML='<div class="noMail">'+icon("pdf")+'<h3>论文阅读</h3><p>在列表中选择论文，查看摘要和正文。</p></div>';
    } else if(!quiet || !before || before.title!==row.title || before.parse_status!==row.parse_status) {
      await display(focused,1,quiet);
    }
  }
  function reset() {
    pageState.page=1; selected.clear();clearFocus();
    $("ibList").scrollTop=0;
    $("tab-inbox").classList.remove("withDates");
  }
  const act=(ids,action,topic)=>postJSON("/v1/inbox/actions",{paper_ids:ids,action,topic});
  function current(){return data?.items.find(x=>x.id===focused);}
  function markDisplay(row, read){
    if (!!row.seen===read) return;
    row.seen=+read;
    data.counts.unread+=read?-1:1;
    drawViews();
    $("ibList").querySelector('[data-paper="'+row.id+'"]')?.closest(".ibRow").classList.toggle("unread",!read);
    if(focused===row.id&&$("ibRead")) $("ibRead").textContent=read?"标为未读":"标为已读";
  }
  async function star(row) {
    if(!row)return;
    const next=!row.starred;
    await act([row.id],next?"star":"unstar");
    row.starred=+next;data.counts.starred+=next?1:-1;
    if(pageState.view==="starred"&&!next) return refresh();
    drawViews();
    for(const b of document.querySelectorAll('[data-star="'+row.id+'"]')) b.setAttribute("aria-pressed",next);
  }
  async function display(id, page=1, preserve=false) {
    const row=current(), serial=++readGeneration;
    if(!row||row.id!==id) return;
    const pane=$("ibReader");
    const paper=await getJSON("/v1/inbox/"+id+"/reader?page="+page);
    if(serial!==readGeneration||id!==focused) return;
    const index=(data.page-1)*data.size+data.items.findIndex(x=>x.id===id);
    const text=paper.text.replace(/-\n(?=[a-z])/g,"").replace(/([^\n])\n(?=[^\n])/g,"$1 ");
    const description=paper.abstract||"";
    const where=[source(row), row.sessions[0]?.session, row.date_source==="unknown"?origin(row):row.date.slice(0,10)+" "+origin(row)].filter(Boolean).join("  ·  ");
    const pdfId=paper.file_id || row.file_id;
    const pageKey=paper.number?"#page="+paper.number:"";
    const fileLink=pdfId?'<a class="openPdf" target="_blank" rel="noopener" href="/v1/files/'+pdfId+'/pdf'+pageKey+'">'+icon("pdf")+'打开 PDF ↗</a>':"";
    const tip=!row.file_id?"尚未取得 PDF":row.parse_status==="failed"?"PDF 解析失败，可到文件与解析中检查。":
      row.parse_status==="success"?"未提取到可读文字，可能需要 OCR。":"正在排队提取正文，可先打开 PDF。";
    const top=pane.querySelector(".prose")?.scrollTop||0;
    pane.innerHTML='<div class="readerBar"><button id="ibClose" aria-label="返回列表">'+icon("prev")+'列表</button>'+
      '<span>'+(index+1)+' / '+data.total+'</span><button id="ibEarlier" class="iconBtn" title="上一篇 (K)" aria-label="上一篇" '+(!index?"disabled":"")+'>'+icon("prev")+'</button>'+
      '<button id="ibLater" class="iconBtn" title="下一篇 (J)" aria-label="下一篇" '+(index+1>=data.total?"disabled":"")+'>'+icon("next")+'</button>'+
      '<i></i><button id="ibRead">'+(row.seen?"标为未读":"标为已读")+'</button>'+
      '<button class="iconBtn star" id="ibStar" data-star="'+id+'" aria-label="星标当前论文" aria-pressed="'+!!row.starred+'">'+icon("star")+'</button>'+fileLink+'</div>'+
      '<div class="prose"><article><div class="eyebrow">'+esc(where)+'</div><h2>'+esc(row.title)+'</h2>'+
      (row.authors.length?'<div class="authors">'+esc(row.authors.join(", "))+'</div>':"")+
      (paper.doi?'<div class="doi">DOI '+esc(paper.doi)+'</div>':"")+
      (description&&page===1?'<h3>摘要</h3><p>'+esc(description)+'</p>':"")+
      (text?'<div class="pageHead"><h3>正文 · 原文第 '+paper.number+' 页</h3><button class="iconBtn" id="prevLeaf" aria-label="上一页正文" '+(paper.position<=1?"disabled":"")+'>'+icon("prev")+'</button><button class="iconBtn" id="nextLeaf" aria-label="下一页正文" '+(paper.position>=paper.pages?"disabled":"")+'>'+icon("next")+'</button></div><p class="pageText">'+esc(text)+'</p>':'<p class="readerTip">'+esc(tip)+'</p>')+
      '<button id="ibFull">论文详情与阅读卡 ↗</button></article></div>';
    if(preserve) pane.querySelector(".prose").scrollTop=top;
    $("ibStar").onclick=safe(()=>star(row));
    $("ibClose").onclick=()=>{clearFocus();draw();};
    $("ibRead").onclick=safe(async()=>{const read=!row.seen; await act([id],read?"read":"unread"); markDisplay(row,read);});
    $("ibEarlier").onclick=safe(()=>move(-1));
    $("ibLater").onclick=safe(()=>move(1));
    if(text){
      $("prevLeaf").onclick=safe(()=>display(id,paper.position-1));
      $("nextLeaf").onclick=safe(()=>display(id,paper.position+1));
    }
    $("ibFull").onclick=safe(async()=>{
      await loadPaperDetail(id);
      $("backToSearch").textContent="返回收件箱";
      $("backToSearch").onclick=()=>showTab("inbox");
    });
  }
  async function openReader(id) {
    focused=id;userReading=true;
    $("tab-inbox").classList.add("reading");
    const row=current();
    if(!row)return;
    $("ibList").querySelector(".selected")?.classList.remove("selected");
    const node=$("ibList").querySelector('[data-paper="'+id+'"]').closest(".ibRow");
    node.classList.add("selected");
    node.scrollIntoView({block:"nearest"});
    const showing=display(id).catch(err=>note(err.message));
    if(!row.seen) {await act([id],"read"); markDisplay(row,true);}
    await showing;
    if(focused===id && $("ibRead"))$("ibRead").textContent=row.seen?"标为未读":"标为已读";
  }
  async function move(step){
    if(!data?.items.length)return;
    const row=current();
    let idx=row?data.items.indexOf(row)+step:0;
    if(idx<0 || idx>=data.items.length){
      if(idx<0 && data.page<=1 || idx>=data.items.length && data.page*data.size>=data.total) return;
      // In unread view opened rows leave the result set at the next fetch.
      let target=(data.page-1)*data.size+idx;
      if(pageState.view==="unread")target-=data.items.slice(0,Math.max(0,idx)).filter(x=>x.seen).length;
      reset();pageState.page=Math.floor(target/data.size)+1;
      await refresh();idx=target%data.size;
    }
    if(data.items[idx])await openReader(data.items[idx].id);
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
  $("ibList").onclick=safe(async e=>{
    if(e.target.id==="ibClear") return clear();
    const t=e.target.closest("[data-star],[data-paper],[data-check]");
    if(!t)return;
    if(t.dataset.check){
      const id=+t.dataset.check;
      t.checked?selected.add(id):selected.delete(id);
      actions();
    } else if(t.dataset.star) await star(data.items.find(x=>x.id===+t.dataset.star));
    else await openReader(+t.dataset.paper);
  });
  function clear(){
    clearConference();
    Object.assign(pageState,{view:"all",session:"",year:"",period:"",q:""});
    $("ibQuery").value=$("ibFindSession").value="";
    $("ibPDF").value="all";reset();return refresh();
  }
  $("ibCriteria").onclick=safe(clear);
  for(const [id,attr] of [["ibViews","view"],["ibDates","period"],["ibSessions","session"]]){
    $(id).onclick=safe(async e=>{
      const btn=e.target.closest("button");if(!btn)return;
      const y=btn.dataset.expand;
      if(y){expanded.has(y)?expanded.delete(y):expanded.add(y);drawDates();return;}
      pageState[attr]=btn.dataset[attr];
      if(attr==="view") $("ibPDF").value="all";
      reset();await refresh();
    });
  }
  $("ibReset").onclick=safe(()=>{pageState.period="";reset();return refresh();});
  $("ibBasis").onchange=safe(()=>{pageState.basis=$("ibBasis").value;return $("ibReset").onclick();});
  $("ibPDF").onchange=safe(()=>{pageState.view=$("ibPDF").value;reset();return refresh();});
  $("ibYear").onchange=safe(()=>{
    clearConference();
    pageState.year=$("ibYear").value;pageState.session="";$("ibFindSession").value="";
    reset();return refresh();
  });
  $("ibFindSession").oninput=filterSessions;
  $("ibFilters").onclick=()=>{
    $("ibOptions").hidden=!$("ibOptions").hidden;
    $("ibFilters").setAttribute("aria-expanded",!$("ibOptions").hidden);
  };
  $("ibToggle").onclick=()=>$("tab-inbox").classList.toggle("withDates");
  $("ibSearch").onsubmit=safe(e=>{e.preventDefault();pageState.q=$("ibQuery").value.trim(); reset();return refresh();});
  $("ibQuery").oninput=()=>{if(!$("ibQuery").value&&pageState.q)$("ibSearch").requestSubmit();};
  for(const [id,step] of [["ibPrev",-1],["ibNext",1]])$(id).onclick=safe(()=>{
    const next=data.page+step;reset();pageState.page=next;return refresh();
  });
  document.addEventListener("keydown",safe(async e=>{
    if(e.key==="Escape"){
      $("advancedNav").open=false;
      $("tab-inbox").classList.remove("withDates","reading");
    }
    if(!active()||e.ctrlKey||e.metaKey||e.altKey||e.target.closest("input,textarea,select,[contenteditable]"))return;
    if(e.key==="j"||e.key==="k"){e.preventDefault();await move(e.key==="j"?1:-1);}
  }));
  document.addEventListener("click",e=>{
    if(!e.target.closest("#advancedNav")) $("advancedNav").open=false;
    if(!e.target.closest("#ibFacet,#ibToggle"))$("tab-inbox").classList.remove("withDates");
  });
  let pollTimer, serial=0;
  async function poll(token){
    clearTimeout(pollTimer);
    if(token!==serial||!active())return;
    try{
      const info=await getJSON("/v1/inbox/progress");
      if(token!==serial||!active())return;
      const key=info.seq+"-"+info.newest;
      $("ibStatus").hidden=!info.pending&&!info.failed;
      $("ibStatus").textContent=info.pending?"后台解析 · 剩余 "+info.pending+" 份":info.failed+" 份待检查";
      if(statusKey && key!==statusKey && !selected.size && !document.hidden &&
          !(pageState.view==="unread" && userReading)) await refresh(true);
      if(!selected.size&&!document.hidden)statusKey=key;
    }catch(err){note(err.message);}
    finally{if(token===serial&&active())pollTimer=setTimeout(()=>poll(token),4500);}
  }
  document.addEventListener("workspace-tab",safe(async e=>{
    const token=++serial;clearTimeout(pollTimer);
    if(e.detail!=="inbox")return;
    const info=await getJSON("/v1/inbox/progress");
    statusKey=info.seq+"-"+info.newest;
    await Promise.all([refresh(),topics()]);
    if(token===serial)await poll(token);
  }));
})();
