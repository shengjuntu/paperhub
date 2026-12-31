(() => {
  const $ = id => document.getElementById(id);
  const api = '/v1/discovery';
  const invoke = fn => (...args) => Promise.resolve().then(()=>fn(...args)).catch(showError);
  const go = name => document.querySelector('.nav[data-tab="'+name+'"]').click();
  const action = (label, name) => '<button class="ghost small" data-open="'+name+'">'+label+'</button>';
  const states = {pending:'等待中',running:'构建中',failed:'构建失败',success:'已完成'};
  let current='', generation=0, edition=null, timer=null, group=null, groupPage=1, memberSeq=0, chartSeq=0;
  document.addEventListener('click',e=>{
    const b=e.target.closest('[data-open]');
    if(b)go(b.dataset.open);
  });

  function item(row){
    return '<div class="item"><a class="paperLink" data-paper-id="'+Number(row.paper_id)+'" href="/paper/'+Number(row.paper_id)+'">'+
      esc(row.title||row.filename)+'</a><div class="meta">'+[row.date,row.source,row.year,row.basis,row.pages?row.pages+' 页':''].filter(Boolean).map(esc).join(' · ')+'</div></div>';
  }
  function results(box,title,d,page,load,extra=''){
    const pages=Math.max(1,Math.ceil(d.total/25));
    box.innerHTML='<section class="card"><div class="row wrap between"><h3>'+esc(title)+' · '+d.total+' 篇</h3>'+extra+'</div>'+
        d.items.map(item).join('')+'<div class="row pager"></div></section>';
    if(pages===1)return;
    const pager=box.querySelector('.pager');
    pager.innerHTML='<button class="ghost" '+(page<=1?'disabled':'')+'>上一页</button><span>'+page+' / '+pages+'</span><button class="ghost" '+(page>=pages?'disabled':'')+'>下一页</button>';
    pager.firstElementChild.onclick=invoke(()=>load(page-1));
    pager.lastElementChild.onclick=invoke(()=>load(page+1));
  }

  async function timeline(){
    const seq=++chartSeq;
    const basis=$('tlBasis').value, gran=$('tlGran').value;
    const path='/v1/hub/timeline?basis='+basis+'&granularity='+gran;
    const d=await getJSON(path);
    if(seq!==chartSeq)return;
    $('tlPapers').replaceChildren();
    $('tlTotal').textContent=d.total+' 篇 · '+d.periods+' 个时间段';
    $('tlHint').textContent=({added:'首次进入工作区的日期。重新扫描同一篇论文不会重复计数。',modified:'每篇取最近的文件修改日期。文件复制或修改可能改变这一日期。',published:'使用题录记载的发表日期。只有年份时请按年查看。'})[basis]+' 统一按 UTC 统计。'+(d.missing?'缺少对应日期或精度不足 '+d.missing+' 篇。':'');
    const max=d.timeline.reduce((a,r)=>Math.max(a,r.count),1);
    $('tlBars').innerHTML=d.timeline.reverse().map(r=>'<button class="tlrow" data-period="'+esc(r.period)+'"><span class="tlp">'+esc(r.period)+'</span><span class="tlbar" style="width:'+Math.max(.5,r.count*100/max)+'%"></span><span class="tlc">'+r.count+'</span></button>').join('')
      ||(d.missing?'没有符合条件的时间记录，可以切换日期来源。':'还没有论文。'+action('扫描目录','conf'));
    $('tlBars').onclick=invoke(async e=>{
      const button=e.target.closest('[data-period]');
      if(!button)return;
      const period=button.dataset.period;
      $('tlBars').querySelectorAll('button').forEach(b=>b.classList.toggle('picked',b===button));
      async function load(page){
        const res=await getJSON(path+'&period='+encodeURIComponent(period)+'&page='+page);
        if(seq!==chartSeq||!button.classList.contains('picked'))return;
        results($('tlPapers'),period,res,page,load);
      }
      await load(1);
    });
  }
  $('tlBtn').onclick=$('tlGran').onchange=$('tlBasis').onchange=invoke(timeline);

  async function members(id,page=1){
    const seq=++memberSeq;
    group=id;groupPage=page;
    const d=await getJSON(api+'/clusters/'+id+'/members?limit=25&page='+page);
    if(seq!==memberSeq)return;
    if(d.edition_id!==edition){await refresh();return}
    $('clustersCards').querySelectorAll('button').forEach(b=>b.classList.toggle('picked',Number(b.dataset.cid)===id));
    results($('clusterMembers'),'分组 #'+id,{...d,items:d.members},page,p=>members(id,p),'<button class="ghost small" id="inGroup">组内检索</button>');
    $('inGroup').onclick=()=>{$('ftcluster').value=String(id);go('fulltext');$('ftq').focus()};
  }
  $('clustersCards').onclick=invoke(e=>{
    const b=e.target.closest('[data-cid]');
    if(b)return members(Number(b.dataset.cid));
  });

  async function updateClusters(seq){
    const d=await getJSON(api+'/clusters');
    if(seq!==generation)return;
    const select=$('ftcluster'),prior=select.value;
    select.replaceChildren(new Option('全部聚类',''));
    for(const g of d.clusters)select.add(new Option('#'+g.id+' · '+g.keywords.slice(0,2).join(' / ')+' ('+g.size+')',g.id));
    if([...select.options].some(o=>o.value===prior))select.value=prior;
    if(current==='clusters'){
      if(!d.clusters.length){
        $('clustersCards').innerHTML='<div class="card">当前索引没有可显示的分组。请确认已提取有效文本，并在索引管理选择自动分组。 '+action('设置聚类','index')+'</div>';
        $('clusterMembers').replaceChildren();
        return;
      }
      $('clustersCards').innerHTML=d.clusters.map(g=>'<button data-cid="'+g.id+'" class="groupCard"><span class="row between"><b>分组 #'+g.id+'</b><strong>'+g.size+' 篇</strong></span><span class="terms">'+esc(g.keywords.slice(0,6).join(' · ')||'查看成员')+'</span></button>').join('');
      const same=d.clusters.some(g=>g.id===group);
      await members(same?group:d.clusters[0].id,same?groupPage:1);
    }
  }
  function jobLine(job){
    const r=job.result||{};
    const more=r.stage?' · '+r.stage+(r.total?' '+r.completed+' / '+r.total:''):'';
    const summary=job.status==='success'?' · '+r.documents+' 篇 · '+r.clusters+' 组'+
      (r.failed?' · 解析失败 '+r.failed+' 个':'')+(r.empty?' · 未提取到文本 '+r.empty+' 个':''):'';
    return '<div class="jobLine"><b>索引任务 #'+job.id+' · '+esc(states[job.status]||job.status)+'</b>'+esc(more+summary)+
      (job.error_msg?'<p class="error">'+esc(job.error_msg)+'</p>':'')+
      (['running','pending'].includes(job.status)?'<progress max="1" value="'+Number(job.progress||0)+'"></progress>':'')+
      (r.errors||[]).map(e=>'<p>文件 #'+Number(e.file_id)+' · '+esc(e.reason)+'</p>').join('')+'</div>';
  }
  async function refresh(){
    clearTimeout(timer);
    const seq=++generation;
    const d=await getJSON(api+'/index-state');
    if(seq!==generation)return;
    const a=d.active,ready=d.state==='ready';
    const working=['running','pending'].includes(d.latest?.status);
    const text=ready?'索引 #'+a.job+' · '+a.docs+' 篇 · '+(a.fulltext??'—')+' 篇含解析正文 · '+a.clusters+' 个分组':
      ({empty:'还没有论文，请先扫描目录或采集论文。',missing:'当前索引文件无法访问，请重新构建。',unbuilt:'论文已入库，尚未建立索引。'})[d.state];
    const stale=ready&&(a.docs!==d.papers || d.pending);
    const next=!d.papers?'vault':working?'index':!ready||stale?'index':'fulltext';
    $('homeLead').textContent=d.papers?working?'正在更新工作区索引':stale?'有新论文或待解析文件':ready?'工作区已就绪':'建立全文索引和主题聚类':'从本地论文目录开始';
    $('homeHint').textContent=d.papers?text+(d.pending?' · 待解析 '+d.pending+' 个文件':''):'添加 PDF、Markdown 或文本文件，也可以采集会议论文和 arXiv 题录。';
    $('homeAction').dataset.open=next;
    $('homeAction').textContent=({vault:'添加下载目录',conf:'扫描目录',index:working?'查看进度':'管理索引',fulltext:'全文检索'})[next];
    $('idxSummary').textContent=text+' · 当前库 '+d.papers+' 篇 · 待解析 '+d.pending+' 个文件';
    for(const id of ['ftNotice','clusterNotice'])$(id).innerHTML=esc(text)+(stale?' · 建议更新索引':'')+(ready?'':' '+action(d.papers?'索引管理':'去采集',d.papers?'index':'conf'));
    $('buildIdx').disabled=!d.papers||working;
    $('ftBtn').disabled=!ready;
    const changed=edition!==(ready?a.job:null);
    if(changed||!ready){
      edition=ready?a.job:null;
      group=null;memberSeq++;ftRequest++;
      for(const id of ['ftResults','ftmeta','clustersCards','clusterMembers'])$(id).replaceChildren();
      $('ftcluster').replaceChildren(new Option('全部聚类',''));
      $('ftNext').disabled=$('ftPrev').disabled=true;
    }
    if(ready&&['fulltext','clusters'].includes(current)){
      await updateClusters(seq);
      if(current==='fulltext'&&$('ftq').value.trim()&&seq===generation)await fulltextSearch();
    }
    if(current==='index'){
      const items=(await getJSON(api+'/editions')).items;
      if(seq!==generation)return;
      $('editionList').innerHTML=items.map(e=>'<div class="item row wrap between"><span>#'+e.job+' · '+esc(e.created)+' · '+e.docs+' 篇 · '+e.clusters+' 组</span>'+
        (e.active?'<span class="pill">使用中</span>':'<button class="ghost small" data-use="'+e.job+'" '+(working?'disabled':'')+'>切换版本</button>')+'</div>').join('')||'尚无索引版本';
    }
    if(d.latest){
      const job=await getJSON(api+'/jobs/'+d.latest.id);
      if(seq!==generation)return;
      $('idxState').innerHTML=jobLine(job);
      $('jobIndex').innerHTML='<div class="card">'+jobLine(job)+action('查看索引','index')+'</div>';
    }
    if(seq!==generation)return;
    if(working||current==='jobs')timer=setTimeout(invoke(refresh),working?1200:3200);
  }

  $('idxMode').onchange=()=>{$('idxK').hidden=$('idxMode').value!=='manual'};
  $('buildIdx').onclick=invoke(async()=>{
    const mode=$('idxMode').value;
    const k=mode==='auto'?null:mode==='off'?0:Number($('idxK').value);
    if(mode==='manual'&&(!Number.isInteger(k)||k<1||k>200))throw Error('请输入 1 到 200 的整数');
    $('buildIdx').disabled=true;
    try{
      await postJSON(api+'/index',{clusters:k,parse_pending:$('idxParse').checked});
      await refresh();
    }catch(e){$('buildIdx').disabled=false;throw e}
  });
  $('editionList').onclick=invoke(async e=>{
    if(!e.target.dataset.use)return;
    await postJSON(api+'/editions/'+e.target.dataset.use+'/activate',{});
    await refresh();
  });
  document.addEventListener('workspace-tab',invoke(async e=>{
    current=e.detail;clearTimeout(timer);generation++;
    if(current==='dashboard')await loadDashboard();
    if(current==='files')return loadFiles();
    if(current==='env')return loadBasics();
    if(current==='timeline')return timeline();
    if(current==='jobs')await Promise.all([loadJobs(),loadIngestRuns()]);
    if(current==='radar')await Promise.all([loadRadar(),loadScoringOverview(),loadTriageRuns()]);
    if(['dashboard','index','fulltext','clusters','jobs'].includes(current))await refresh();
  }));
  current='dashboard';
  invoke(refresh)();
})();
