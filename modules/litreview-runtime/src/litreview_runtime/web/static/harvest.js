const harvest = (() => {
  const el = id => document.getElementById(id);
  const listSize = 20, pageSize = 40;
  let selected = null, page = 0, runPage = 0, seedPage = 0, polling = false;
  const status = {paused:'已暂停',pending:'待处理',running:'运行中',done:'已处理',success:'完成',partial:'部分成功',failed:'失败',
    missing:'缺 PDF',not_requested:'未请求',ready:'已下载',local:'本地文件',no_url:'来源无链接',inserted:'新增',updated:'更新',
    superseded:'已由更新批次接管',unchanged:'无变化',cached:'复用托管文件',out_of_scope:'范围外'};
  const name = x => status[x] || x || '';
  function scope(p) {
    if (p.source==='adopt') return '补托管已有 PDF';
    if (p.source==='arxiv') return 'arXiv · '+p.category+' · '+p.first+' 至 '+p.last;
    if (p.source==='conference') return (p.name||p.venue.toUpperCase())+' '+p.year;
    if (p.source==='inbox_pdf') return '补缺 PDF · Interspeech '+p.year+' '+(p.session||'');
    if (p.source==='zotero') return 'Zotero · '+p.library_type+'/'+p.library_id+'/'+p.collection;
    return '本地 · '+p.root;
  }
  function fields() {
    const source=el('hSource').value;
    if (source==='arxiv') return {source,category:el('hCategory').value.trim(),first:el('hFirst').value,
      last:el('hLast').value,download_pdf:el('hPDF').checked};
    if (source==='conference') return {source,venue:el('cgVenue').value,year:Number(el('cgYear').value),
      accepted_only:!el('acceptedOption').hidden && el('confAccepted').checked,download_pdf:el('hPDF').checked};
    if (source==='local') return {source,root:el('hRoot').value.trim(),recursive:el('hRecursive').checked,prepare_index:el('hIndex').checked};
    return {source,library_type:el('hZType').value,library_id:el('hZLib').value.trim(),collection:el('hZKey').value.trim().toUpperCase()};
  }
  function sourceChanged() {
    document.querySelectorAll('[data-source]').forEach(e=>e.style.display=e.dataset.source.split(' ').includes(el('hSource').value)?'':'none');
    el('acceptedOption').hidden=el('cgVenue').selectedOptions[0]?.dataset.platform!=='openreview';
    el('cgYear').required=el('hSource').value==='conference';
    el('cgYear').disabled=el('hSource').value!=='conference';
    el('harvestForm').classList.toggle('conference',el('hSource').value==='conference');
  }
  async function detail(){
    if (selected===null) return;
    const id=selected, offset=page*pageSize, filter=el('hFilter').value;
    const d=await getJSON('/v1/harvest/jobs/'+id+'?limit='+pageSize+'&offset='+offset+(filter?'&state='+filter:''));
    if (id!==selected || offset!==page*pageSize || filter!==el('hFilter').value) return;
    el('hDetail').hidden=false;
    el('hTitle').textContent='#'+id+' '+scope(d.params);
    const last=d.finished_at||d.started_at||d.created_at;
    el('hProgress').textContent=[name(d.status),'第 '+d.attempt+' 次','已发现 '+d.found,
      '来源总数 '+(d.upstream_total??'未知'),'已处理 '+d.done,'失败 '+d.failed,
      d.skipped_pdf?'跳过未变 PDF '+d.skipped_pdf+' 份':'',d.checked_pdf!=null?'核对 PDF '+d.checked_pdf+' 份':'',
      d.unchanged?'收藏夹版本未变':'', d.remote_version!=null?'收藏夹版本 '+d.remote_version:'',
      d.last_key?'最近处理 '+d.last_key:'',last,d.error_msg||''].filter(Boolean).join(' · ');
    el('hRetry').hidden=!['partial','failed'].includes(d.status);
    el('hRetry').textContent=d.enumerated?'仅重试失败条目':'重新获取来源清单';
    el('hRows').innerHTML=d.items.map(i=>`<div class="item"><div class="title">${i.paper_id?'<a class="paperLink" href="#" data-paper-id="'+Number(i.paper_id)+'">'+esc(i.title)+'</a>':esc(i.title)}</div>
      <div class="meta">${esc(i.key)} · ${esc(name(i.state))} · ${esc(name(i.action))} · PDF ${esc(name(i.pdf))}</div>
      ${i.error?'<div class="error">'+esc(i.error)+'</div>':''}</div>`).join('');
    el('hPage').textContent=d.total?(page+1)+' / '+Math.ceil(d.total/pageSize):'0 条';
    el('hPrev').disabled=!page;el('hNext').disabled=offset+pageSize>=d.total;
  }
  async function select(id){
    selected=Number(id);page=0;el('hFilter').value='';showTab('jobs');await detail();
  }
  async function runs(){
    const n=runPage;
    const data=await getJSON('/v1/harvest/jobs?limit='+(listSize+1)+'&offset='+(n*listSize));
    if(n!==runPage)return;
    el('hRuns').innerHTML=data.items.slice(0,listSize).map(j=>`<div class="item"><button class="ghost" data-run="${j.id}">#${j.id} ${esc(scope(j.params))}</button>
      <span class="meta">${esc(name(j.status))} · 已处理 ${j.done}/${j.found} · 失败 ${j.failed} · ${esc(j.created_at)}</span></div>`).join('')||'尚无采集任务';
    el('hRunPrev').disabled=!n;el('hRunNext').disabled=data.items.length<=listSize;
  }
  async function submit(p){
    const j=await postJSON('/v1/harvest/jobs',p);
    if(p.source==='conference'){await conferencePage.select(j.job_id);return j.job_id;}
    runPage=0;await select(j.job_id);await runs();return j.job_id;
  }
  async function schedules(){
    const d=await getJSON('/v1/harvest/schedules');
    el('hSchedules').innerHTML=d.items.map(s=>`<div class="item">${esc(scope(s.params))} · 每 ${s.hours} 小时 · 下次 ${esc(new Date(s.next_due*1000).toLocaleString())} <button class="ghost" data-stop="${s.id}">移除计划</button></div>`).join('')||'尚未配置';
  }
  async function seeds(){
    const d=await getJSON('/v1/harvest/seeds?limit=30&offset='+seedPage*30);
    el('hSeeds').innerHTML='共 '+d.total+' 条'+d.items.map(i=>`<div class="item"><a class="paperLink" data-paper-id="${Number(i.paper_id)}" href="#">${esc(i.title)}</a> · ${esc(i.scope)} · ${esc(i.date_added)}</div>`).join('');
    el('seedPrev').disabled=!seedPage;el('seedNext').disabled=(seedPage+1)*30>=d.total;
  }
  const action=fn=>ev=>{Promise.resolve().then(()=>fn(ev)).catch(showError)};
  el('cgYear').value=new Date().getFullYear();
  el('hFirst').value=el('hLast').value=new Date(Date.now()-86400000).toISOString().slice(0,10);
  el('hSource').onchange=el('cgVenue').onchange=sourceChanged;sourceChanged();
  el('harvestForm').onsubmit=e=>{e.preventDefault();submit(fields()).catch(showError)};
  el('hSchedules').onclick=action(async e=>{if(e.target.dataset.stop){await getJSON('/v1/harvest/schedules/'+e.target.dataset.stop,{method:'DELETE'});await schedules()}});
  el('hCoverage').onclick=action(async()=>{
    const p=fields();
    const q=new URLSearchParams({category:p.category,first:p.first,last:p.last});
    const d=await getJSON('/v1/harvest/coverage/arxiv?'+q);
    const dates=xs=>xs.map(x=>x.first===x.last?x.first:x.first+' 至 '+x.last).join('，')||'无';
    el('hCoverageResult').textContent=p.category+' · 已核实日期 '+dates(d.covered)+' · 待核实日期 '+dates(d.missing);
  });
  el('hSchedule').onclick=action(async()=>{await postJSON('/v1/harvest/schedules',{request:fields(),hours:Number(el('hHours').value)});await schedules();});
  el('hRuns').onclick=action(e=>{if(e.target.dataset.run)return select(e.target.dataset.run)});
  el('hFilter').onchange=action(()=>{page=0;return detail()});
  el('hRetry').onclick=action(async()=>{await postJSON('/v1/harvest/jobs/'+selected+'/retry',{});await detail();await runs()});
  el('hPrev').onclick=action(()=>{page--;return detail()});el('hNext').onclick=action(()=>{page++;return detail()});
  el('hRunPrev').onclick=action(()=>{runPage--;return runs()});el('hRunNext').onclick=action(()=>{runPage++;return runs()});
  el('hLoadSeeds').onclick=action(()=>{seedPage=0;return seeds()});el('seedPrev').disabled=el('seedNext').disabled=true;
  el('seedPrev').onclick=action(()=>{seedPage--;return seeds()});el('seedNext').onclick=action(()=>{seedPage++;return seeds()});
  document.querySelector('[data-tab="conf"]').addEventListener('click',action(schedules));
  document.querySelector('[data-tab="jobs"]').addEventListener('click',action(runs));
  setInterval(async()=>{if(!polling && !document.hidden && el('tab-jobs').classList.contains('active')){
    polling=true;try{await Promise.all([runs(),detail()])}catch(e){el('hProgress').textContent=e.message}finally{polling=false}
  }},2500);
  return {submit,fields,sourceChanged};
})();
