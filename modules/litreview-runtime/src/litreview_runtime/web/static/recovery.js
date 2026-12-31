(() => {
  const $ = id => document.getElementById(id);
  const api = '/v1/downloads';
  const run = fn => (...args) => Promise.resolve().then(() => fn(...args)).catch(showError);
  const labels = {confirmed:'已确认', candidate:'待核实', conflict:'有冲突', unknown:'时间未知'};
  const methods = {hash:'SHA-256 一致', paperhub:'PaperHub 下载', mismatch:'SHA-256 冲突，已排除',
    path_size:'原路径和大小相符', name_size:'文件名和大小相符', url_size:'网址和大小相符', arxiv_size:'arXiv 版本和大小相符'};
  const stamp = v => v ? String(v).slice(0,19).replace('T',' ')+' UTC' : '未记录';
  const num = n => Number(n).toLocaleString('zh-CN');
  let sources=[], profiles=[], page=1, seq=0, busy=false, summary=null, query='';
  function note(message, error=false) {
    $('rcNotice').textContent=message;
    $('rcNotice').classList.toggle('error', error);
  }
  function stats(r) {
    return '已完成 '+num(r.completed)+' 条 · 含摘要 '+num(r.with_sha||0)+' · 摘要匹配 '+num(r.confirmed)+' · 候选 '+num(r.candidate)+
      ' · 冲突 '+num(r.conflict)+' · 未匹配 '+num(r.unmatched)+' · 新增记录 '+num(r.new);
  }
  async function loadSources() {
    const d = await getJSON(api+'/sources');
    sources=d.items;
    const sel=$('rcRoot'), value=sel.value;
    sel.replaceChildren(new Option('全部来源目录',''));
    for(const r of d.roots)sel.add(new Option(r.name+' · '+r.root,r.id));
    sel.value=value;
    $('rcSources').innerHTML=sources.map((s,i)=>`<div class="rcSource">
      <div><b>${esc(s.name)}</b> · ${esc(s.browser)}<div class="meta">${esc(s.path)}</div>
      <div class="meta">上次导入 ${stamp(s.imported)} · ${stats(s.summary)}</div></div>
      <button class="small ghost" data-refresh="${i}">重新导入</button></div>`).join('')+
      (sources.length>1?'<button class="ghost small" id="rcAll">重新导入全部来源</button>':'');
  }
  function overview(d) {
    const percent=n=>d.papers?((n*100)/d.papers).toFixed(1)+'%':'—';
    $('rcSummary').textContent='托管论文 '+num(d.papers)+' 篇 · 确认率 '+percent(d.counts.confirmed);
    $('rcCounts').innerHTML=Object.keys(labels).map(k=>`<button data-kind="${k}"
      aria-pressed="${$('rcStatus').value===k}"><span>${labels[k]}</span><strong>${num(d.counts[k])}</strong></button>`).join('');
    $('rcBar').innerHTML=Object.keys(labels).map(k=>`<span data-kind="${k}" style="width:${percent(d.counts[k])}"></span>`).join('');
    $('rcSummaryNote').textContent=d.papers?'只有摘要匹配或由 PaperHub 完成的下载才计入时间线。无摘要时保留候选。点击数字筛选论文。':'这个范围内还没有托管论文，请先到“来源与托管”扫描 PDF。';
    $('rcTools').textContent='已确认下载 '+num(d.events)+' 次'+Object.entries(d.by_browser).map(([b,n])=>'　'+b+' '+num(n)).join('');
    summary={version:'0.10.0',scope:$('rcRoot').value?'single_directory':'all',papers:d.papers,
      counts:d.counts,confirmed_events:d.events,by_browser:d.by_browser,
      imports:sources.map(s=>({browser:s.browser,completed:s.summary.completed,with_sha:s.summary.with_sha,
        confirmed:s.summary.confirmed,candidate:s.summary.candidate,conflict:s.summary.conflict,unmatched:s.summary.unmatched}))};
    $('rcExport').disabled=false;
  }
  function params() {
    const p=new URLSearchParams();
    if($('rcRoot').value)p.set('sid',$('rcRoot').value);
    return p;
  }
  async function list(refresh=false) {
    const token=++seq, p=params();
    if(refresh)$('rcExport').disabled=true;
    const base=refresh && query ? getJSON(api+'/analysis?'+p) : null;
    p.set('status',$('rcStatus').value);p.set('page',page);p.set('q',query);
    const [d,overall]=await Promise.all([getJSON(api+'/analysis?'+p),base]);
    if(token!==seq)return;
    if(refresh||!query)overview(overall||d);
    $('rcCounts').querySelectorAll('[data-kind]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.kind===$('rcStatus').value)));
    $('rcListHeading').textContent='时间证据 · '+num(d.total)+' 篇';
    $('rcList').innerHTML=d.items.map(r=>`<article class="rcRow">
      <div><span class="rcBadge" data-kind="${r.status}">${labels[r.status]}</span>
      <a class="paperLink" href="/paper/${r.paper_id}" data-paper-id="${r.paper_id}">${esc(r.title)}</a>
      <div class="meta">${esc(r.original)}</div>
      ${r.first_download?'<div class="meta">首次确认 '+stamp(r.first_download)+' · '+r.confirmed_events+' 次已确认下载</div>':''}</div>
      <button class="small ghost" data-evidence="${r.paper_id}" aria-expanded="false">查看证据</button>
      <div class="rcEvidence" hidden></div></article>`).join('')||'<p class="hint">没有符合条件的托管论文。</p>';
    const pages=Math.ceil(d.total/25);
    $('rcPager').hidden=pages<2;
    $('rcPager').innerHTML=`<button class="ghost" data-step="-1" ${page<=1?'disabled':''}>上一页</button>
      <span>${page} / ${pages}</span><button class="ghost" data-step="1" ${page>=pages?'disabled':''}>下一页</button>`;
  }
  async function refresh() {
    await loadSources();
    await list(true);
  }
  async function importProfiles(items) {
    if(busy||!items.length)return;
    busy=true;
    const lock=state=>$('tab-recovery').querySelectorAll('.rcImport button').forEach(b=>b.disabled=state);
    lock(true);
    const messages=[];let failed=false;
    try {
      for(const [i,item] of items.entries()){
        note('正在读取 '+(i+1)+' / '+items.length+'　'+(item.name||item.path));
        const {path,name,browser}=item;
        try {
          const result=await postJSON(api+'/import',{path,name,browser});
          messages.push(result.name+'　'+stats(result));
        }catch(e){failed=true;messages.push((name||path)+'　'+e.message)}
      }
      if(!failed){$('rcChoices').hidden=true;$('rcForm').hidden=true;$('rcForm').reset()}
      note(failed?messages.join('\n'):'导入完成，共处理 '+items.length+' 份历史。各来源本次匹配情况如下。',failed);
      page=1;await refresh();
    } finally {busy=false;lock(false)}
  }
  $('rcManual').onclick=()=>{$('rcChoices').hidden=true;$('rcForm').hidden=false;note('');$('rcPath').focus()};
  $('rcCancel').onclick=()=>{$('rcForm').hidden=true};
  $('rcForm').onsubmit=e=>{
    e.preventDefault();
    run(importProfiles)([{path:$('rcPath').value.trim(),name:$('rcName').value.trim(),browser:$('rcBrowser').value}]);
  };
  $('rcDiscover').onclick=run(async()=>{
    note('正在查找本机配置…');
    profiles=(await getJSON(api+'/discover')).items;
    $('rcForm').hidden=true;
    $('rcChoices').hidden=!profiles.length;
    note(profiles.length?'':'未找到标准目录下的浏览器历史。可以手动添加数据库副本。');
    $('rcChoices').innerHTML=profiles.map((r,i)=>`<label><input type="checkbox" value="${i}">
      <span>${esc(r.name)}<br><span class="meta">${esc(r.path)}</span></span></label>`).join('')+
      '<button id="rcSelected">导入所选历史</button> <button class="ghost" id="rcHide">取消</button>';
  });
  $('rcChoices').onclick=run(async e=>{
    if(e.target.id==='rcHide')$('rcChoices').hidden=true;
    if(e.target.id!=='rcSelected')return;
    const items=Array.from($('rcChoices').querySelectorAll('input:checked'),el=>profiles[Number(el.value)]);
    if(!items.length)return note('请先勾选需要导入的浏览器配置。');
    await importProfiles(items);
  });
  $('rcSources').onclick=run(async e=>{
    if(e.target.id==='rcAll')return importProfiles(sources);
    if(e.target.dataset.refresh!==undefined)return importProfiles([sources[Number(e.target.dataset.refresh)]]);
  });
  $('rcList').onclick=run(async e=>{
    const b=e.target.closest('[data-evidence]');if(!b)return;
    const box=b.nextElementSibling;
    if(box.hidden && !box.innerHTML){
      const d=await getJSON(api+'/papers/'+b.dataset.evidence+'?'+params());
      box.innerHTML='<h4>下载记录</h4>'+ (d.events.map(r=>`<div><b>${stamp(r.completed)} · ${esc(r.browser)}</b>
        · ${esc(methods[r.method])}${r.matches>1?' · 对应多份内容':''}
        <div class="meta">${esc(r.target)} · ${r.size?fmtBytes(r.size):'大小未知'} · PDF ${esc(r.sha.slice(0,12))}</div>
        <div class="meta">${[r.profiles,r.url,r.started?'开始 '+stamp(r.started):''].filter(Boolean).map(esc).join(' · ')}</div></div>`).join('')||'没有匹配的已完成下载。')+
        '<h4>托管来源 · 文件时间仅供核对</h4>'+d.locations.map(r=>`<div>
        <a href="/v1/vault/events/${r.id}/pdf" target="_blank" rel="noopener">打开 PDF ↗</a>
        · ${esc(r.original)} · ${esc(r.sha.slice(0,12))}${r.current?'':' · 历史版本'}
        <div class="meta">原创建 ${stamp(r.created)} · 原修改 ${stamp(r.modified)} · 托管 ${stamp(r.captured)}</div></div>`).join('');
    }
    box.hidden=!box.hidden;b.setAttribute('aria-expanded',String(!box.hidden));b.textContent=box.hidden?'查看证据':'收起证据';
  });
  $('rcCounts').onclick=run(async e=>{
    const b=e.target.closest('[data-kind]');if(!b)return;
    $('rcStatus').value=$('rcStatus').value===b.dataset.kind?'all':b.dataset.kind;
    page=1;await list();$('rcListHeading').scrollIntoView({block:'center'});
  });
  $('rcSearch').onsubmit=e=>{e.preventDefault();query=$('rcQuery').value.trim();page=1;run(list)()};
  $('rcQuery').onsearch=()=>{if(!$('rcQuery').value){query='';page=1;run(list)()}};
  $('rcPager').onclick=run(async e=>{
    if(!e.target.dataset.step)return;
    page+=Number(e.target.dataset.step);await list();$('rcListHeading').scrollIntoView({block:'center'});
  });
  $('rcRoot').onchange=run(async()=>{page=1;await list(true)});
  $('rcStatus').onchange=run(async()=>{page=1;await list()});
  $('rcRefresh').onclick=run(refresh);
  $('rcTimeline').onclick=()=>{
    $('tlBasis').value='downloaded';$('tlBrowser').value='';
    $('tlRoot').replaceChildren(...Array.from($('rcRoot').options,o=>new Option(o.text,o.value)));
    $('tlRoot').value=$('rcRoot').value;showTab('timeline');
  };
  $('rcExport').onclick=()=>{
    const a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([JSON.stringify(summary,null,2)],{type:'application/json'}));
    a.download='paperhub-time-recovery.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),3000);
  };
  document.addEventListener('workspace-tab',run(async e=>{if(e.detail==='recovery')await refresh()}));
})();
