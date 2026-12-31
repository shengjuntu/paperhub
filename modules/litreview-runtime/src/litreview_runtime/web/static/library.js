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
      esc(row.title||row.filename)+'</a><div class="meta">'+[row.date?.replace?.("T"," ")||row.date,row.browser||row.source,row.target,row.year,row.basis,row.pages?row.pages+' 页':''].filter(Boolean).map(esc).join(' · ')+'</div></div>';
  }
  function results(box,title,d,page,load,extra=''){
    const pages=Math.max(1,Math.ceil(d.total/25));
    box.innerHTML='<section class="card"><div class="row wrap between"><h3>'+esc(title)+' · '+d.total+(d.unit==='event'?' 次':' 篇')+'</h3>'+extra+'</div>'+
        d.items.map(item).join('')+'<div class="row pager"></div></section>';
    if(pages===1)return;
    const pager=box.querySelector('.pager');
    pager.innerHTML='<button class="ghost" '+(page<=1?'disabled':'')+'>上一页</button><span>'+page+' / '+pages+'</span><button class="ghost" '+(page>=pages?'disabled':'')+'>下一页</button>';
    pager.firstElementChild.onclick=invoke(()=>load(page-1));
    pager.lastElementChild.onclick=invoke(()=>load(page+1));
  }

  const zones=$('tlZone');
  const clientZone=Intl.DateTimeFormat().resolvedOptions().timeZone;
  if(clientZone&&!['Asia/Shanghai','UTC'].includes(clientZone))zones.add(new Option('本地 · '+clientZone,clientZone));
  zones.value=clientZone||'Asia/Shanghai';
  async function timeline(){
    const seq=++chartSeq;
    const basis=$('tlBasis').value, gran=$('tlGran').value;
    const isDownload=['downloaded','last_download','downloads'].includes(basis);
    $('tlDownloads').hidden=!isDownload;
    const p=new URLSearchParams({basis,granularity:gran});
    if(isDownload){
      p.set('tz',zones.value);
      const root=$('tlRoot'),prior=root.value;
      if(prior)p.set('sid',prior);
      if($('tlBrowser').value)p.set('browser',$('tlBrowser').value);
      const {roots}=await getJSON('/v1/downloads/sources');
      if(seq!==chartSeq)return;
      root.replaceChildren(new Option('全部来源目录',''));
      for(const r of roots)root.add(new Option(r.name+' · '+r.root,r.id));
      root.value=prior;
    }
    const path='/v1/hub/timeline?'+p;
    const d=await getJSON(path);
    if(seq!==chartSeq)return;
    $('tlPapers').replaceChildren();
    $('tlTotal').textContent=d.total+(d.unit==='event'?' 次':' 篇')+' · '+d.periods+' 个时间段';
    const explanation={
      added:'首次进入工作区的日期。重新扫描同一篇论文不会重复计数。',
      modified:'每篇取最近的文件修改日期。文件复制或修改可能改变这一日期。',
      published:'使用题录记载的发表日期。只有年份时请按年查看。',
      downloaded:'每篇托管论文取最早已确认的下载完成时间。更早的下载记录可能已经丢失。',
      last_download:'每篇托管论文取最近已确认的下载完成时间。',
      downloads:'按已确认的下载次数统计。同一论文多次下载分别计数，重复导入历史不增加次数。'
    };
    $('tlHint').textContent=explanation[basis]+(isDownload?
      ' 按 '+d.tz+' 统计。当前范围内缺少已确认下载的论文 '+d.missing+' 篇。':
      ' 统一按 UTC 统计。'+(d.missing?'缺少对应日期或精度不足 '+d.missing+' 篇。':''));
    const max=d.timeline.reduce((a,r)=>Math.max(a,r.count),1);
    $('tlBars').innerHTML=d.timeline.reverse().map(r=>'<button class="tlrow" data-period="'+esc(r.period)+'"><span class="tlp">'+esc(r.period)+'</span><span class="tlbar" style="width:'+Math.max(.5,r.count*100/max)+'%"></span><span class="tlc">'+r.count+'</span></button>').join('')
      ||(isDownload?'当前范围内没有已确认的下载。 '+action('导入下载历史','recovery')+' '+action('扫描目录','vault'):
        d.missing?'没有符合条件的时间记录，可以切换日期来源。':'还没有论文。'+action('扫描目录','conf'));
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
  $('tlBtn').onclick=invoke(timeline);
  for(const id of ['tlGran','tlBasis','tlZone','tlRoot','tlBrowser'])$(id).onchange=invoke(timeline);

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
let policyEdited=false, modelEdited=false, baseCount=0, viewStamp='';
  function jobLine(job){
    const r=job.result||{},model=job.kind==='cluster_rebuild';
    const more=r.stage?' · '+r.stage+(r.total?' '+r.completed+' / '+r.total:''):'';
    const output=model?' · 训练 '+(r.trained??0)+' 篇 · '+r.clusters+' 组':
      (r.indexed!=null?' · '+(r.index_mode==='full'?'全量':'增量')+'分词 '+r.indexed+' 篇':'')+
      (r.removed?' · 移除 '+r.removed+' 篇':'')+(r.assigned?' · 新归类 '+r.assigned+' 篇':'')+
      (r.trained?' · 初次聚类 '+r.trained+' 篇':'')+
      (r.failed?' · 解析失败 '+r.failed+' 个':'')+(r.empty?' · 未提取到文本 '+r.empty+' 个':'');
    return '<div class="jobLine"><b>'+(model?'聚类':'索引')+'任务 #'+job.id+' · '+esc(states[job.status]||job.status)+'</b>'+esc(more+(job.status==='success'?output:''))+
      (job.error_msg?'<p class="error">'+esc(job.error_msg)+'</p>':'')+
      (r.cluster_error?'<p class="error">全文可搜索。主题更新失败，'+esc(r.cluster_error)+'</p>':'')+
      (['running','pending'].includes(job.status)?'<progress max="1" value="'+Number(job.progress||0)+'"></progress>':'')+
      (r.errors||[]).map(e=>'<p>文件 #'+Number(e.file_id)+' · '+esc(e.reason)+'</p>').join('')+'</div>';
  }
  function hint(){
    const bp=Math.round(Number($('idxPercent').value)*100);
    const count=Math.ceil(baseCount*bp/10000);
    $('policyHint').textContent=!$('idxAuto').checked?'暂停期间只更新全文。恢复自动归类后会补处理待归类论文。':
      '按上次完整聚类的论文总数计算。'+(baseCount&&count?'基数 '+baseCount.toLocaleString()+' 篇，累计新增 '+count.toLocaleString()+' 篇时重聚。':'例如 20,000 篇的 5% 是 1,000 篇。');
  }
  function topicPanel(d,working){
    const t=d.topics;
    baseCount=t?.baseline||0;
    if(!policyEdited){
      $('idxAuto').checked=d.policy.automatic;
      $('idxPercent').value=d.policy.threshold_percent;
    }
    if(!modelEdited){
      $('idxMode').value=t?.requested?'manual':'auto';
      $('idxK').hidden=!t?.requested;
      if(t?.requested)$('idxK').value=t.requested;
    }
    $('topicStatus').textContent=t?.model_job?
      '模型 #'+t.model_job+' · '+d.active.clusters+' 个主题 · 累计新增 '+t.added+' / '+t.trigger+' 篇 · 未归类 '+t.unassigned+' 篇'+
      (d.policy.automatic?'':' · 自动归类已暂停'):
      d.active?.legacy?'请先更新旧版全文索引。':d.policy.automatic?'首次更新全文索引时会建立主题。':'自动归类已暂停。';
    $('growthBar').hidden=!t?.model_job;
    $('growthBar').max=t?.trigger||1;
    $('growthBar').value=t?.added||0;
    $('fitTopics').disabled=!t||working||!d.active?.docs;
    $('idxSave').disabled=working;
    hint();
  }
  async function refresh(){
    clearTimeout(timer);
    const seq=++generation;
    const d=await getJSON(api+'/index-state');
    if(seq!==generation)return;
    const a=d.active,ready=d.state==='ready';
    const working=[d.latest,d.latest_cluster].some(j=>['running','pending'].includes(j?.status));
    topicPanel(d,working);
    const text=ready?'索引 #'+a.job+' · '+a.docs+' 篇 · '+(a.fulltext??'—')+' 篇含解析正文 · '+a.clusters+' 个分组':
      ({empty:'还没有论文，请先扫描目录或采集论文。',missing:'当前索引文件无法访问，请重新构建。',unbuilt:'论文已入库，尚未建立索引。'})[d.state];
    const stale=ready&&(a.docs!==d.papers || d.pending || d.changed || a.legacy);
    const next=!d.papers?'vault':working?'index':!ready||stale?'index':'fulltext';
    $('homeLead').textContent=d.papers?working?'正在更新工作区索引':stale?'有新论文或待解析文件':ready?'工作区已就绪':'建立全文索引和主题聚类':'从本地论文目录开始';
    $('homeHint').textContent=d.papers?text+(d.pending?' · 待解析 '+d.pending+' 个文件':''):'添加 PDF、Markdown 或文本文件，也可以采集会议论文和 arXiv 题录。';
    $('homeAction').dataset.open=next;
    $('homeAction').textContent=({vault:'添加下载目录',conf:'扫描目录',index:working?'查看进度':'管理索引',fulltext:'全文检索'})[next];
    $('idxSummary').textContent=text+' · 当前库 '+d.papers+' 篇 · 待解析 '+d.pending+' 个文件';
    for(const id of ['ftNotice','clusterNotice'])$(id).innerHTML=esc(text)+(stale?' · 建议更新索引':'')+(ready?'':' '+action(d.papers?'索引管理':'去采集',d.papers?'index':'conf'));
    $('buildIdx').disabled=$('rebuildIdx').disabled=(!d.papers&&!ready)||working;
    $('buildIdx').textContent=ready&&!a.legacy?'增量更新':ready?'升级索引':'建立索引';
    if(d.changed)$('idxSummary').textContent+=' · 待核对 '+d.changed+' 篇';
    $('ftBtn').disabled=!ready;
    const stamp=ready?[a.job,a.index_job,d.topics?.model_job,d.topics?.pending].join('/'):'';
    const changed=stamp!==viewStamp;
    viewStamp=stamp;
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
    if(d.latest_cluster){
      const last=await getJSON(api+'/jobs/'+d.latest_cluster.id);
      if(seq!==generation)return;
      $('topicJob').innerHTML=jobLine(last);
    }
    if(d.latest){
      const job=await getJSON(api+'/jobs/'+d.latest.id);
      if(seq!==generation)return;
      $('idxState').innerHTML=jobLine(job);
      $('jobIndex').innerHTML='<div class="card">'+jobLine(job)+$('topicJob').innerHTML+action('查看索引','index')+'</div>';
    }
    if(seq!==generation)return;
    if(working||current==='jobs')timer=setTimeout(invoke(refresh),working?1200:3200);
  }

  $('idxMode').onchange=()=>{modelEdited=true;$('idxK').hidden=$('idxMode').value!=='manual'};
  $('idxK').oninput=()=>{modelEdited=true};
  $('policyForm').oninput=()=>{policyEdited=true;$('policyResult').textContent='';hint()};
  $('policyForm').onsubmit=e=>{
    e.preventDefault();
    invoke(async()=>{
      const threshold_percent=Number($('idxPercent').value), automatic=$('idxAuto').checked;
      $('idxSave').disabled=true;
      try{
        const saved=await postJSON(api+'/cluster-policy',{threshold_percent,automatic});
        policyEdited=false;
        $('policyResult').textContent=saved.job_id?'已保存，任务 #'+saved.job_id+' 已排队':'已保存';
        await refresh();
      }catch(e){$('idxSave').disabled=false;throw e}
    })();
  };
  function scheduleIndex(mode){
    return invoke(async()=>{
      $('buildIdx').disabled=$('rebuildIdx').disabled=true;
      try{
        await postJSON(api+'/index',{mode,parse_pending:$('idxParse').checked});
        await refresh();
      }catch(e){$('buildIdx').disabled=$('rebuildIdx').disabled=false;throw e}
    });
  }
  $('buildIdx').onclick=scheduleIndex('incremental');
  $('rebuildIdx').onclick=scheduleIndex('rebuild');
  $('fitTopics').onclick=invoke(async()=>{
    const manual=$('idxMode').value==='manual',k=manual?Number($('idxK').value):null;
    if(manual&&(!Number.isInteger(k)||k<1||k>200))throw Error('请输入 1 到 200 的整数');
    $('fitTopics').disabled=true;
    try{
      await postJSON(api+'/recluster',{clusters:k});
      modelEdited=false;
      await refresh();
    }catch(e){$('fitTopics').disabled=false;throw e}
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
