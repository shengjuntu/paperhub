// The selected edition stays on screen while the worker runs in another process.
const conferencePage = (() => {
  const $ = id => document.getElementById(id), api = "/v1/harvest/conferences";
  const size = 25, n = x => x.toLocaleString(), modal = $("cfModal");
  let selected, current, venues=[], editions=[], session="", mode="all", page=0;
  let generation=0, dialogToken=0, poll, confirmation="";
  const active=()=>$("tab-conf").classList.contains("active") && $("hSource").value==="conference";
  const venue=p=>venues.find(v=>v.slug===p.venue);
  const label=p=>(p.name || venue(p)?.name || p.venue)+" "+p.year;
  const platform=p=>({isca:"ISCA Archive",openreview:"OpenReview",acl:"ACL Anthology",list:"导入清单"})[p.platform||venue(p)?.platform]||"会议论文";
  const states={pending:"排队中",running:"采集中",success:"采集结束",partial:"部分失败",failed:"失败",paused:"已暂停"};
  const state=d=>d.status==="running" && d.pause_requested?"正在暂停":states[d.status];
  const rendered=new Map();
  function render(id,html){
    if(rendered.get(id)===html)return;
    $(id).innerHTML=html;
    rendered.set(id,html);
  }
  function message(text=""){
    clearTimeout(message.timer);
    if(text)message.timer=setTimeout(()=>message(),7000);
    $("cfMsg").hidden=!text;
    $("cfMsg").textContent=text;
  }
  const action=fn=>async e=>{
    try{message();await fn(e);}
    catch(error){message(error.message);}
  };
  function setVenues(slug){
    const sel=$("cgVenue"),id=slug||sel.value;
    sel.replaceChildren(...venues.map(v=>{
      const opt=new Option(v.name,v.slug);opt.dataset.platform=v.platform;return opt;
    }));
    if(venues.some(v=>v.slug===id))sel.value=id;
    harvest.sourceChanged();
  }
  function drawSide(){
    const term=$("cfFind").value.toLowerCase().trim();
    $("cfCount").textContent=n(editions.length);
    render("cfEditions",editions.filter(d=>label(d.params).toLowerCase().includes(term)).map(d=>
      `<button class="ghost" data-job="${d.id}" aria-pressed="${selected===d.id}">
        <strong>${esc(label(d.params))}${d.id!==d.newest?" · 上次":""}</strong>
        <span><i data-state="${d.status}"></i>${state(d)} · ${platform(d.params)}${d.params.accepted_only?" · 录用":""}</span>
        ${d.ready!=null?'<span>PDF '+n(d.ready)+' / '+n(d.found)+'</span>':""}
      </button>`).join("")||"<p>未找到会议记录</p>");
  }
  const meter=(title,value,total,foot,unknown=false)=>`<div>
    <span>${title}</span><strong>${n(value)}${total!=null?`<small> / ${n(total)}</small>`:""}</strong>
    <progress aria-label="${title}" max="${total||value||1}" ${unknown?"":`value="${value}"`}></progress>
    <span>${foot}</span></div>`;
  function live(d){
    const l=d.live;
    if(d.status==="paused")return "已保存进度。点击「继续采集」处理剩余条目。";
    if(d.pause_requested)return "正在等待当前网络请求返回，已完成的论文会保留。";
    if(d.status==="pending")return d.check_scope!=null?"正在排队核对托管文件…":"任务已入队，可离开此页面。";
    if(d.status==="running"){
      if(l.phase==="check")return `正在核对托管文件 · ${n(l.checked)} / ${n(l.total)}`;
      if(l.phase==="download"){
        const eta=l.expected&&l.speed?Math.ceil((l.expected-l.received)/l.speed):0;
        const parts=[fmtBytes(l.received)+(l.expected?" / "+fmtBytes(l.expected):""),l.speed?fmtBytes(l.speed)+"/s":"",
          eta>0?"本篇约剩 "+(eta>90?Math.ceil(eta/60)+" 分钟":eta+" 秒"):""];
        return `<div class="cfFlex"><b>正在下载</b><span>${esc(l.title)}</span><small>${parts.filter(Boolean).join(" · ")}</small></div>
          <progress aria-label="本篇下载进度" max="${l.expected||1}" ${l.expected?`value="${l.received}"`:""}></progress>`;
      }
      return `<div class="cfFlex"><b>${d.enumerated?"正在入库":"正在读取会议目录"}</b><span>${esc(l.title||"等待来源响应…")}</span></div>`;
    }
    if(!d.enumerated)return "未能读完会议目录 · "+esc(d.error_msg||"请核对来源和年份");
    let notes=[];
    if(d.status==="failed"&&!d.failed)notes.push(esc(d.error_msg||"任务失败"));
    if(d.metadata_failed)notes.push(n(d.metadata_failed)+" 条题录失败");
    if(d.download_failed)notes.push(n(d.download_failed)+" 篇下载失败，可用「查漏补缺」重试");
    if(d.no_url)notes.push(`${n(d.no_url)} 篇无 PDF 链接，需更新来源或清单`);
    if(d.missing>d.no_url+d.failed)notes.push("可用「查漏补缺」下载剩余 PDF");
    if(d.ready>d.readable)notes.push(`${n(d.ready-d.readable)} 篇尚无正文${d.parse_failed?"，其中 "+d.parse_failed+" 篇解析失败":""}`);
    return notes.join(" · ")|| (d.found?"本次清单的 PDF 和正文均已就绪。":"当前范围没有论文。");
  }
  function row(r){
    const text=esc(r.title), ready=r.pdf==="ready";
    const downloading=current.live.phase==="download" && current.live.key===r.key;
    const pdf=downloading?"下载中":ready?(r.downloaded?"已下载":"已复用"):r.state==="failed"?
      (r.paper_id?"下载失败":"题录失败"):!r.has_link?"无链接":r.state==="pending"?"待处理":"未下载";
    const parse=!ready?"—":r.parse_status==="success"?(r.readable?"可阅读":"无正文"):r.parse_status==="failed"?"解析失败":"等待解析";
    return `<div class="cfLine">
      <div>${r.paper_id?`<a href="/paper/${r.paper_id}" data-paper-id="${r.paper_id}" class="paperLink">${text}</a>`:text}
        ${r.conf_session?`<small>${esc(r.conf_session)}</small>`:""}
        ${r.error?`<small class="cfBad">${esc(r.error)}</small>`:""}</div>
      <span class="${ready?"cfGood":r.state==="failed"?"cfBad":""}">${pdf}</span>
      <span>${parse}</span></div>`;
  }
  function draw(d){
    current=d;
    const p=d.params, busy=["running","pending"].includes(d.status);
    const scope=session?"本分会场":"全部分会场";
    $("cfTitle").textContent=label(p);
    $("cfStatus").dataset.state=d.status;
    $("cfStatus").textContent=state(d);
    $("cfSource").textContent=[platform(p),p.accepted_only?"仅录用":"",p.download_pdf||d.filled?"题录与 PDF":"仅题录",session,
      new Date(d.created_at).toLocaleString("zh-CN",{dateStyle:"medium",timeStyle:"short"})].filter(Boolean).join(" · ");
    const controls=[];
    if(busy)controls.push(`<button class="ghost" data-do="pause" ${d.pause_requested?"disabled":""}>暂停</button>`);
    else if(d.status==="paused")controls.push('<button data-do="resume">继续采集</button>');
    else if(!d.enumerated)controls.push('<button data-do="retry">重新获取目录</button>');
    else {
      if(p.platform!=="list"&&!session)controls.push('<button class="ghost" data-do="sync" title="重新获取会议目录，复用已有 PDF">同步目录</button>');
      controls.push(`<button class="ghost" data-do="repair" title="核对${scope}的文件，只补缺失或损坏的 PDF">${session?"补缺本分会场":"查漏补缺"}</button>`);
    }
    if(d.metadata)controls.push('<button data-do="inbox">在收件箱阅读</button>');
    render("cfButtons",controls.join(""));
    const total=d.enumerated?d.found:null;
    const detail=d.metadata_failed?"失败 "+n(d.metadata_failed)+" 条":"待入库 "+n(d.found-d.metadata)+" 条";
    render("cfMeters",
      meter("发现论文",d.found,null,d.enumerated?(session?"当前分会场":"目录已读取"):"总数待确认",busy&&!d.enumerated)+
      meter("题录入库",d.metadata,total,detail)+
      meter("PDF 就绪",d.ready,total,`新下载 ${n(d.downloaded)} · 复用 ${n(d.reused)}`)+
      meter("正文可读",d.readable,d.ready||null,d.ready?`解析失败 ${n(d.parse_failed)}`:"等待 PDF"));
    $("cfLive").classList.toggle("cfWarn",!busy&&!!(d.failed||d.no_url||d.error_msg));
    render("cfLive",live(d));
    $("cfSession").hidden=!d.sessions.length;
    const values=JSON.stringify(d.sessions);
    if($("cfSession").dataset.items!==values){
      $("cfSession").dataset.items=values;
      $("cfSession").replaceChildren(new Option("全部分会场",""),...d.sessions.map(x=>new Option(x.name+" · "+x.total,x.name)));
    }
    $("cfSession").value=session;
    render("cfFilters",[["all","全部",d.found],["missing","缺 PDF",d.missing],["failed","失败",d.failed],
      ["no_url","无链接",d.no_url],["ready","已就绪",d.ready]].map(([k,t,v])=>
      `<button class="ghost" data-mode="${k}" aria-pressed="${mode===k}">${t} <small>${n(v)}</small></button>`).join(""));
    render("cfRows",d.items.length?'<div class="cfLine cfCols"><div>论文标题</div><span>PDF</span><span>正文</span></div>'+d.items.map(row).join(""):
      `<p>${!d.enumerated&&busy?"正在获取目录…":"当前筛选下没有论文"}</p>`);
    $("cfPager").hidden=d.total<=size;
    $("cfPrev").disabled=!page;
    $("cfNext").disabled=(page+1)*size>=d.total;
    $("cfPage").textContent=`第 ${page+1} / ${Math.ceil(d.total/size)} 页`;
  }
  async function refresh(slug){
    const token=++generation;
    const data=await getJSON(api);
    if(token!==generation)return;
    if(slug||JSON.stringify(venues)!==JSON.stringify(data.venues)){
      venues=data.venues;setVenues(slug);
    }
    editions=data.editions;
    if(!editions.some(e=>e.id===selected)){
      selected=editions[0]?.id;page=0;mode="all";session="";
    }
    $("cfEmpty").hidden=!!selected;
    $("cfBoard").hidden=!selected;
    if(!selected)return;
    drawSide();
    const qs=new URLSearchParams({session,mode,offset:page*size,limit:size});
    const result=await getJSON(api+"/"+selected+"?"+qs);
    if(token!==generation)return;
    if(page&&page*size>=result.total){page=0;return refresh();}
    draw(result);
  }
  async function select(id){
    selected=Number(id);current=null;mode="all";session="";page=0;$("cfFind").value="";
    await refresh();
    clearTimeout(poll);if(active())poll=setTimeout(watch,1200);
  }
  $("cfFind").oninput=drawSide;
  $("cfEditions").onclick=action(e=>{const btn=e.target.closest("[data-job]");if(btn)return select(btn.dataset.job);});
  $("cfFilters").onclick=action(e=>{const btn=e.target.closest("[data-mode]");if(btn){mode=btn.dataset.mode;page=0;return refresh();}});
  $("cfSession").onchange=action(()=>{session=$("cfSession").value;page=0;return refresh();});
  $("cfPrev").onclick=action(()=>{page--;return refresh();});
  $("cfNext").onclick=action(()=>{page++;return refresh();});
  $("cfButtons").onclick=action(async e=>{
    const cmd=e.target.dataset.do, id=selected;
    if(!cmd||current?.id!==id)return;
    if(cmd==="inbox"){
      document.dispatchEvent(new CustomEvent("conference-read",{detail:{job:id,session,name:label(current.params)}}));
      return;
    }
    if(cmd==="sync"){
      const {source,venue,year,accepted_only,download_pdf}=current.params;
      e.target.disabled=true;
      try{await harvest.submit({source,venue,year,accepted_only,download_pdf:download_pdf||!!current.filled});}
      finally{e.target.disabled=false;}
      return;
    }
    const path=cmd==="retry"?"/v1/harvest/jobs/"+id+"/retry":api+"/"+id+"/"+cmd+"?"+new URLSearchParams({session});
    e.target.disabled=true;
    try{await postJSON(path,{});if(selected===id){if(cmd==="repair"){mode="all";page=0;}await refresh();}}
    finally{e.target.disabled=false;}
  });
  async function watch(){
    clearTimeout(poll);
    if(!active())return;
    if(!document.hidden){
      try{await refresh();}
      catch(err){message("进度更新失败 · "+err.message);}
    }
    clearTimeout(poll);
    if(active())poll=setTimeout(watch,editions.some(d=>["running","pending"].includes(d.status))?1400:5000);
  }
  document.addEventListener("workspace-tab",e=>{
    clearTimeout(poll);
    if(e.detail==="conf")poll=setTimeout(watch,0);
  });
  // Preserve direct scan shortcuts from the existing overview and timeline.
  document.addEventListener("click",e=>{
    const b=e.target.closest('[data-open="conf"]');
    if(b && b.textContent.trim()==="扫描目录"){
      $("hSource").value="local";harvest.sourceChanged();
    }
  },true);
  $("hSource").addEventListener("change",watch);
  $("refresh").addEventListener("click",()=>{if(active())watch();});
  function open(id,title){
    dialogToken++;
    $("cfHeading").textContent=title;$("cfProblem").textContent="";
    for(const x of ["cfVenueForm","cfListForm","cfSamplePane"])$(x).hidden=x!==id;
    if(!modal.open)modal.showModal();
  }
  modal.onclose=()=>{dialogToken++;};
  $("cfClose").onclick=()=>modal.close();
  function previewHtml(sample){
    return '<ol>'+sample.map(r=>`<li>${esc(r.title)}<small>${esc(r.error||(r.pdf_url?"有 PDF 链接":"仅题录"))}</small></li>`).join("")+"</ol>";
  }
  $("cfPreview").onclick=async()=>{
    if(!$("harvestForm").reportValidity())return;
    open("cfSamplePane","会议预览 · "+label(harvest.fields()));
    const token=dialogToken;
    $("cfSamplePane").textContent="正在读取来源，最多预览 10 篇，不写入论文库…";
    try{
      const d=await postJSON(api+"/preview",harvest.fields());
      if(token!==dialogToken)return;
      $("cfSamplePane").innerHTML="<p>以下为来源样例，尚未入库。</p>"+previewHtml(d.sample)+
        '<div class="cfFoot"><button id="cfAccept">开始采集</button></div>';
      $("cfAccept").onclick=()=>{modal.close();$("harvestForm").requestSubmit();};
    }catch(error){if(token===dialogToken){$("cfSamplePane").textContent="";$("cfProblem").textContent=error.message;}}
  };
  function platformChanged(){
    const acl=$("cfPlatform").value==="acl";
    $("cfPrompt").textContent=acl?"ACL Anthology 会议缩写":"OpenReview Venue ID";
    $("cfCode").placeholder=acl?"eacl":"例如 ICLR.cc/{year}/Conference";
    $("cfHelp").textContent=acl?"使用会议在 ACL Anthology 活动地址中的缩写，不含年份。":
      "从 OpenReview 的会议主页复制 Venue ID。路径中的年份会按采集时选择的年份替换。";
  }
  $("cfPlatform").onchange=platformChanged;
  $("cfAdd").onclick=()=>{open("cfVenueForm","添加会议来源");platformChanged();};
  $("cfVenueForm").onsubmit=async e=>{
    e.preventDefault();
    const token=dialogToken;
    const save=$("cfVenueForm").querySelector(".cfFoot button");save.disabled=true;
    try{
      const v=await postJSON(api+"/venues",{name:$("cfName").value.trim(),platform:$("cfPlatform").value,code:$("cfCode").value.trim()});
      if(token!==dialogToken)return;
      await refresh(v.slug);
      $("cfVenueForm").reset();modal.close();
      message("已添加 "+v.name+"，请选择年份并预览来源。");
    }catch(error){if(token===dialogToken)$("cfProblem").textContent=error.message;}
    finally{save.disabled=false;}
  };
  function resetList(){
    confirmation="";
    $("cfInspection").replaceChildren();$("cfProblem").textContent="";
    $("cfSubmitList").textContent="预览清单";
  }
  $("cfSample").href="data:text/csv;charset=utf-8,"+encodeURIComponent("\ufeffpaper_id,title,authors,doi,pdf_url,html_url,session,abstract,year\r\n");
  $("cfImport").onclick=$("cfToList").onclick=e=>{
    $("cfListForm").reset();
    $("cfKnown").replaceChildren(...[...new Set(editions.filter(x=>x.params.platform==="list").map(x=>x.params.name))].map(x=>new Option(x,x)));
    $("cfListYear").value=$("cgYear").value;
    if(e.currentTarget.id==="cfToList")$("cfListName").value=$("cfName").value;
    resetList();open("cfListForm","导入论文清单");
    $("cfListName").focus();
  };
  $("cfListForm").oninput=e=>{if(e.target.id!=="cfDownload"){dialogToken++;resetList();}};
  $("cfListForm").onsubmit=async e=>{
    e.preventDefault();
    const file=$("cfFile").files[0],token=dialogToken;
    const params=new URLSearchParams({name:$("cfListName").value.trim(),year:$("cfListYear").value,
      fmt:file.name.split(".").pop().toLowerCase(),download_pdf:$("cfDownload").checked,confirm:confirmation});
    $("cfProblem").textContent="";
    $("cfSubmitList").disabled=true;
    try{
      const result=await getJSON(api+"/import?"+params,{method:"POST",headers:{"Content-Type":"application/octet-stream"},body:file});
      if(token!==dialogToken)return;
      if(confirmation){
        modal.close();
        await select(result.job_id);
        message("已加入采集队列，合并后的清单共 "+n(result.size)+" 篇。");
        return;
      }
      $("cfInspection").innerHTML=`<strong>有效 ${n(result.valid)} · 有链接 ${n(result.linked)} · 重复 ${n(result.duplicates)} · 错误 ${n(result.invalid)}</strong>`+
        (result.errors.length?"":previewHtml(result.sample));
      if(result.errors.length){
        $("cfProblem").textContent="请修正后重新选择文件。\n"+result.errors.join("\n");return;
      }
      confirmation=result.digest;
      $("cfSubmitList").textContent="确认导入 "+n(result.valid)+" 篇";
      $("cfSubmitList").scrollIntoView({block:"nearest"});
    }catch(err){if(token===dialogToken)$("cfProblem").textContent=err.message;else message(err.message);}
    finally{$("cfSubmitList").disabled=false;}
  };
  return {select};
})();
