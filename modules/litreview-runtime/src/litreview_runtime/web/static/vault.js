(() => {
  const $=id=>document.getElementById(id), api='/v1/vault';
  const icon='<svg class="vFolderIcon" viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M3 5a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v11H3z"/><path d="M3 10h18"/></svg>';
  const states={pending:'等待中',running:'扫描中',success:'已完成',partial:'部分失败',failed:'失败'};
  const stamp=s=>s?String(s).slice(0,19).replace('T',' ')+' UTC':'未记录';
  const act=fn=>ev=>Promise.resolve().then(()=>fn(ev)).catch(showError);
  let data,editing=null,sid=null,dir='',page=1,timer=0,active=false,seq=0,view=0;
  const pick=()=>data.items.find(s=>s.id===sid);
  const button=(label,op,id,disabled=false)=>`<button type="button" class="ghost small" data-op="${op}" data-id="${id}" ${disabled?'disabled':''}>${label}</button>`;
  function editor(s){
    editing=s?.id||null;
    $('vHeading').textContent=s?'编辑来源目录':'添加目录';
    $('vPath').value=s?.root||'';$('vDevice').value=s?.device||data?.device||'';
    $('vName').value=s?.name||'';$('vEvery').value=String(s?.minutes||0);
    $('vDeep').checked=s?!!s.recursive:true;$('vIndex').checked=s?!!s.auto_index:true;
    $('vSkip').value=(s?.excluded||[]).join('\n');$('vSkipBox').open=!!s?.excluded?.length;
    $('vAdvanced').open=!!s?.history;$('vHistory').value=s?.history||'';
    $('vFormError').hidden=true;$('vSaveScan').hidden=!!s&&!s.enabled;
    $('vEdit').showModal();$('vPath').focus();
  }
  $('vClose').onclick=()=>$('vEdit').close();
  $('vNew').onclick=()=>editor(null);
  $('vForm').onsubmit=async e=>{
    e.preventDefault();
    const scan=e.submitter?.value==='scan';
    const opts={root:$('vPath').value.trim(),device:$('vDevice').value.trim(),name:$('vName').value.trim(),
      recursive:$('vDeep').checked,auto_index:$('vIndex').checked,minutes:Number($('vEvery').value),
      excluded:$('vSkip').value.split('\n').map(x=>x.trim()).filter(Boolean),history:$('vHistory').value.trim()};
    const buttons=$('vForm').querySelectorAll('button');
    buttons.forEach(b=>b.disabled=true);
    try{
      const {id}=await getJSON(api+'/sources'+(editing?'/'+editing:''),{method:editing?'PUT':'POST',body:JSON.stringify(opts),headers:{'Content-Type':'application/json'}});
      $('vEdit').close();reset(id);
      if(scan)await launch(id);else await refresh();
    }catch(err){
      if($('vEdit').open){$('vFormError').textContent=err.message;$('vFormError').hidden=false}
      else showError(err);
    }finally{buttons.forEach(b=>b.disabled=false)}
  };
  function reset(id,folder=''){
    sid=id;dir=folder;page=1;$('vQuery').value='';
  }
  async function launch(id,full=false){
    const params=new URLSearchParams();
    if(id)params.set('sid',id);
    if(full)params.set('full','true');
    await postJSON(api+'/scan'+(params.size?'?'+params:''),{});
    await refresh();
  }
  $('vSources').onclick=act(async e=>{
    const b=e.target.closest('[data-op]');if(!b)return;
    const s=data.items.find(x=>x.id===Number(b.dataset.id));
    if(!s)return;
    switch(b.dataset.op){
      case 'edit':return editor(s);
      case 'open':reset(s.id);await browse();$('vCrumbs').scrollIntoView({block:'center'});break;
      case 'scan':reset(s.id);await launch(s.id);break;
      case 'verify':reset(s.id);await launch(s.id,true);break;
      case 'pause':await postJSON(api+'/sources/'+s.id+'/enabled?enabled='+(!s.enabled),{});await refresh();break;
    }
  });
  $('vAll').onclick=act(async()=>{reset(null);await launch()});
  $('vPending').onclick=act(async e=>{
    if(!e.target.closest('[data-adopt]'))return;
    await postJSON(api+'/adopt',{});reset(null);await refresh();
  });
  async function refresh(){
    const token=++seq;
    clearTimeout(timer);
    const d=await getJSON(api+'/sources');
    if(!active||token!==seq)return;
    data=d;
    if(sid&&!pick())reset(null);
    const v=d.stats;
    $('vStats').innerHTML=[['来源目录',d.items.length],['托管 PDF',v.documents],['来源记录',v.locations],['已确认时间的 PDF',v.confirmed]].map(([k,x])=>`<div class="stat"><span>${k}</span><strong class="num">${x}</strong></div>`).join('');
    $('vStorage').textContent=fmtBytes(v.bytes)+' · '+d.storage;
    $('vAll').disabled=!d.items.some(s=>s.enabled)||d.running.some(r=>r.kind==='collect_local');
    $('vSources').innerHTML=d.items.map(s=>{
      const busy=['pending','running'].includes(s.status);
      const checked=s.checked_pdf==null||busy?'':`<div class="meta">${s.full_scan?'全量校验':'增量扫描'} · 核对 ${Number(s.checked_pdf)} 份 · 跳过 ${Number(s.skipped_pdf)} 份</div>`;
      return `<div class="vSource">
        <div><button class="vName" data-op="open" data-id="${s.id}">${icon}${esc(s.name)}</button>
          <div class="meta">${esc(s.root)}</div></div>
        <div>${s.locations} 条记录<div class="meta">${s.documents} 份 PDF · ${esc(s.device)}</div>${checked}</div>
        <div>${!s.enabled?'已暂停':s.minutes?'每 '+s.minutes+' 分钟':'手动扫描'} · ${states[s.status]||'未扫描'}
          <div class="meta">${s.finished_at?esc(stamp(s.finished_at)):s.recursive?'含子目录':'仅本层'}</div>
          ${s.error_msg?'<span class="vSoft">'+esc(s.error_msg)+'</span>':''}</div>
        <div class="row wrap">${button('增量扫描','scan',s.id,busy||!s.enabled)}${button('全量校验','verify',s.id,busy||!s.enabled)}${button('编辑','edit',s.id,busy)}${button(s.enabled?'暂停':'启用','pause',s.id)}</div>
      </div>`;
    }).join('')||'<div class="vBlank">先添加一个下载目录，之后可继续添加其他磁盘或文件夹。</div>';
    const running=d.running.some(j=>j.kind==='collect_adopt');
    $('vPending').hidden=!v.pending;
    $('vPending').innerHTML=`还有 ${v.pending} 个已登记 PDF 未托管。请先连接原目录。 <button class="ghost small" data-adopt ${running?'disabled':''}>补托管已有 PDF</button> ${d.adopt?.error_msg?esc(d.adopt.error_msg)+'，详情见任务中心':''}`;
    $('vStatus').hidden=!d.running.length;
    $('vStatus').textContent=d.running.map(j=>(j.kind==='search_build'?'更新索引':j.kind==='cluster_rebuild'?'重新聚类':j.kind==='collect_adopt'?'补托管':'目录扫描')+' #'+j.id+' · '+(j.status==='pending'?'等待中':j.total?j.done+' / '+j.total:'处理中')).join('　');
    if(d.running.length)timer=setTimeout(act(refresh),1600);
    await browse();
  }
  const field=(label,value)=>value?`<dt>${label}</dt><dd>${esc(value)}</dd>`:'';
  function file(r){
    const e=r.evidence;
    const title=r.source?r.rel.split('/').pop():r.title;
    const desc=r.first_confirmed?'该 PDF 首次确认下载 '+stamp(r.first_confirmed):r.downloaded?'下载完成 '+stamp(r.downloaded):r.candidate?'候选时间 '+stamp(r.candidate):'下载时间未知';
    const from=({paperhub:'PaperHub 下载',browser_hash:'浏览器记录 · 摘要匹配',browser_path_size:'浏览器记录 · 路径与大小匹配',ambiguous:'多条候选，待核实'})[e.time_source]||'缺少可靠下载记录';
    return `<article class="vFile"><div class="vFileHead">
      <a class="paperLink" data-paper-id="${r.paper_id}" href="/paper/${r.paper_id}">${esc(title)}</a>
      <div class="row wrap">${r.copies>1?'<span class="vTag">'+r.copies+' 个来源记录</span>':''}${r.current?'':'<span class="vTag">历史版本</span>'}
        <a href="${api}/events/${r.id}/pdf" target="_blank" rel="noopener">打开 PDF ↗</a></div></div>
      <div class="meta">${esc(r.source_name||r.kind)} · ${fmtBytes(r.size)} · ${esc(desc)}${!r.downloaded&&e.original_modified_at?' · 原修改 '+esc(stamp(e.original_modified_at)):''}</div>
      <details><summary>来源与时间证据</summary><dl class="vData">
        ${field('原始位置',r.original)}${field('相对路径',r.rel)}${field('来源设备',r.device)}
        ${field('该 PDF 首次确认下载',r.first_confirmed&&stamp(r.first_confirmed))}
        ${field('扫描时的时间依据',from)}${field('下载开始',e.download_started_at&&stamp(e.download_started_at))}
        ${field('原创建时间',stamp(e.original_created_at))}${field('原修改时间',stamp(e.original_modified_at))}
        ${field('托管时间',stamp(r.captured))}${field('来源链接',e.url)}${field('来源页面',e.referrer)}
        ${field('PDF 标题',r.meta.pdf?.title)}${field('PDF 创建字段',r.meta.pdf?.creationDate)}
        ${(e.browser_downloads||[]).map(b=>field(b.tool,stamp(b.end)+(b.confidence==='hash'?' · 摘要匹配':' · 路径与大小匹配'))).join('')}
        ${field('SHA-256',r.sha)}${field('托管位置',r.storage_path)}
      </dl></details></article>`;
  }
  async function browse(){
    const token=++view,query=$('vQuery').value.trim();
    const qs=new URLSearchParams({page,q:query,versions:$('vVersions').checked});
    if(sid){qs.set('sid',sid);if(!query)qs.set('folder',dir)}
    const d=await getJSON(api+'/browse?'+qs);
    if(token!==view||!active)return;
    const pieces=dir?dir.split('/'):[];
    $('vCrumbs').innerHTML='<button class="vCrumb" data-all>全部托管记录</button>'+
      (pick()?[pick().name,...(query?[]:pieces)].map((name,i)=>' / <button class="vCrumb" data-depth="'+i+'">'+esc(name)+'</button>').join(''):'')+
      (query?' · 搜索结果':'')+' · '+d.total+' 条';
    $('vCrumbs').onclick=act(e=>{
      if(e.target.hasAttribute('data-all'))reset(null);
      else if(e.target.dataset.depth!==undefined)reset(sid,pieces.slice(0,Number(e.target.dataset.depth)).join('/'));
      else return;
      return browse();
    });
    const dirs=!sid&&!query?data.items:d.directories;
    $('vFolders').innerHTML=dirs.map((f,i)=>`<button class="ghost" data-dir="${i}">${icon}<span>${esc(f.name)}</span></button>`).join('');
    $('vFolders').onclick=act(e=>{
      const b=e.target.closest('[data-dir]');if(!b)return;
      const f=dirs[Number(b.dataset.dir)];
      reset(sid||f.id,f.rel||'');return browse();
    });
    $('vFiles').innerHTML=d.items.map(file).join('')||(dirs.length?'':'<div class="vBlank">没有符合条件的托管记录。</div>');
    const pages=Math.ceil(d.total/30);
    $('vPager').innerHTML=pages>1?button('上一页','prev',0,page===1)+page+' / '+pages+button('下一页','next',0,page>=pages):'';
  }
  $('vPager').onclick=act(e=>{if(e.target.dataset.op){page+=e.target.dataset.op==='prev'?-1:1;return browse()}});
  $('vVersions').onchange=$('vSearch').onclick=act(()=>{page=1;return browse()});
  $('vQuery').onkeydown=e=>{if(e.key==='Enter')$('vSearch').click()};
  $('vQuery').onsearch=()=>{if(!$('vQuery').value)$('vSearch').click()};
  document.addEventListener('workspace-tab',act(e=>{
    active=e.detail==='vault';seq++;view++;clearTimeout(timer);
    if(active)return refresh();
  }));
})();
