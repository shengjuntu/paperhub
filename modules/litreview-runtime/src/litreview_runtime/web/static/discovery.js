(() => {
  const $ = id=>document.getElementById(id), api='/v1/discovery';
  const on=(id,event,fn)=>$(id).addEventListener(event,e=>Promise.resolve(fn(e)).catch(err=>showError(err)));
  const option=(value,label)=>new Option(label,value);
  const put=(url,body)=>getJSON(url,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const link=(pid,title)=>pid>0?`<a class="paperLink" data-paper-id="${Number(pid)}" href="/paper/${Number(pid)}">${esc(title)}</a>`:esc(title);
  const sourceName=s=>s==='paperhub-bilingual-tfidf-v1'?'本地 TF-IDF':s==='keyword-coverage-v1'?'关键词':s;
  let opts={topics:[],collections:[],core_topics:[]}, draft=null, chosen=new Map();
  let jid=null, page=1, currentTopic='', view=0, timer=null, readingPage=1;
  $('rankFirst').value=$('rankLast').value=new Date().toISOString().slice(0,10);
  function stop(){clearTimeout(timer);timer=null}
  async function options(prefer){
    opts=await getJSON(api+'/options');
    const sel=$('topicPick');sel.replaceChildren(option('','所有专题 · 合并推荐'),...opts.topics.map(t=>option(t.id,t.name)));
    sel.value=prefer??currentTopic;
    currentTopic=sel.value;
    $('topicEdit').disabled=!currentTopic;
    $('rankControls').hidden=!currentTopic;
  }
  function showSeeds(){
    $('seedChosen').innerHTML=Array.from(chosen,([id,title])=>`<button type="button" class="ghost" data-remove="${id}">${esc(title)} ×</button>`).join('');
  }
  async function edit(t){
    draft=t?.id||null;chosen=new Map((t?.paper_ids||[]).map(id=>[id,'#'+id]));showSeeds();
    $('seedQuery').value='';$('seedFound').replaceChildren();
    $('topicName').value=t?.name||'';$('topicWords').value=t?.keywords||'';$('topicAuto').checked=!!t?.auto_run;
    $('seedCore').replaceChildren(option('','不使用'),...opts.core_topics.map(n=>option(n,n)));$('seedCore').value=t?.core_topic||'';
    $('seedScopes').innerHTML=opts.collections.map(scope=>`<label><input type="checkbox" name="seedScope" value="${esc(scope)}"> ${esc(scope)}</label>`).join(' ');
    document.querySelectorAll('[name=seedScope]').forEach(e=>e.checked=(t?.scopes||[]).includes(e.value));
    document.querySelectorAll('[name=seedMark]').forEach(e=>e.checked=(t?.marks||[]).includes(e.value));
    $('topicForm').hidden=false;$('topicName').focus();
    const opening=draft;
    await Promise.all(Array.from(chosen.keys(),async id=>{
      const p=await getJSON('/v1/papers/'+id);
      if(opening===draft && chosen.has(id)){chosen.set(id,p.title);showSeeds()}
    }));
  }
  on('topicNew','click',()=>edit(null));
  on('topicEdit','click',()=>edit(opts.topics.find(t=>String(t.id)===currentTopic)));
  on('topicCancel','click',()=>$('topicForm').hidden=true);
  on('seedFind','click',async()=>{
    const q=$('seedQuery').value.trim();if(!q)return;
    const r=await postJSON('/v1/tools/search_papers',{query:q,limit:20});
    $('seedFound').innerHTML=(r.items||r.papers||[]).map(p=>`<div><button type="button" class="ghost" data-add="${p.id}">加入</button> <span>${esc(p.title)}</span></div>`).join('')||'未找到题录';
  });
  on('seedFound','click',e=>{if(e.target.dataset.add){chosen.set(Number(e.target.dataset.add),e.target.nextElementSibling.textContent);showSeeds()}});
  on('seedChosen','click',e=>{if(e.target.dataset.remove){chosen.delete(Number(e.target.dataset.remove));showSeeds()}});
  const checks=name=>Array.from(document.querySelectorAll('[name='+name+']:checked'),e=>e.value);
  on('topicForm','submit',async e=>{
    e.preventDefault();const data={name:$('topicName').value,keywords:$('topicWords').value,paper_ids:[...chosen.keys()],
      marks:checks('seedMark'),scopes:checks('seedScope'),core_topic:$('seedCore').value,auto_run:$('topicAuto').checked};
    const r=draft?await put(api+'/topics/'+draft,data):await postJSON(api+'/topics',data);
    $('topicForm').hidden=true;await options(String(r.id));await history();
  });
  function paging(total,size=20){
    $('rankPage').textContent=total?`${page} / ${Math.ceil(total/size)} · 共 ${total} 篇`:'0 篇';
    $('rankPrev').disabled=page<=1;$('rankNext').disabled=page*size>=total;
  }
  async function history(wanted=null){
    stop();jid=null;page=1;++view;$('rankPapers').replaceChildren();$('rankState').textContent='';
    if(!currentTopic)return render();
    const tid=currentTopic,data=await getJSON(api+'/jobs?topic='+tid);if(tid!==currentTopic)return;
    const sel=$('rankHistory');sel.replaceChildren(...data.items.map(j=>option(j.id,'#'+j.id+' · '+j.created_at+' · '+j.status)));
    if(wanted)sel.value=String(wanted);jid=Number(sel.value)||null;await render();
  }
  async function render(){
    stop();const ticket=++view;$('rankExport').hidden=true;
    if(!currentTopic){
      const d=await getJSON(api+'/feed?page='+page);
      if(ticket!==view)return;
      $('rankState').textContent=d.total?'各专题最近一次完成的排序':'暂无推荐。可以新建专题并生成首批排序。';
      $('rankPapers').innerHTML=d.items.map(p=>`<article class="item"><div class="title">${link(p.paper_id,p.title)}</div>
        <div class="meta">${p.topics.map(t=>esc(t.topic)+' · '+esc(t.first)+' 至 '+esc(t.last)+' · '+t.score.toFixed(3)).join(' / ')}</div></article>`).join('');
      paging(d.total);return;
    }
    if(!jid){$('rankPapers').replaceChildren();$('rankState').textContent='此专题还没有排序结果';paging(0);return}
    const j=await getJSON(api+'/jobs/'+jid);if(ticket!==view)return;
    if(j.status!=='success'){
      $('rankState').textContent='#'+jid+' · '+j.status+' '+(j.error_msg||'');$('rankPapers').replaceChildren();paging(0);
      if(['running','pending'].includes(j.status))timer=setTimeout(()=>render().catch(showError),1100);
      return;
    }
    const d=await getJSON(api+'/jobs/'+jid+'/papers?page='+page+'&order='+$('rankOrder').value);
    if(ticket!==view)return;
    $('rankExport').href=api+'/jobs/'+jid+'/report.md?order='+$('rankOrder').value;$('rankExport').hidden=false;
    const sum=j.result,c=d.evaluation;
    $('rankState').textContent=`#${jid} · ${j.snapshot.topic.name} · ${j.snapshot.job_id?'采集批次 #'+j.snapshot.job_id:j.snapshot.first+' 至 '+j.snapshot.last} · 候选 ${sum.candidates} · 种子 ${sum.seeds} · ${sourceName(sum.model)}。前十篇已采纳 / 已评审：种子排序 ${c.score.kept}/${c.score.judged}，关键词 ${c.baseline.kept}/${c.baseline.judged}。`;
    $('rankPapers').innerHTML=d.items.map(h=>`<article class="item"><div class="title">${link(h.paper_id,h.title)}</div>
      <div class="meta">${esc(h.labels.join(' / '))} · 发表 ${esc(h.published?.slice(0,10)||'未知')} · 依据：${esc(h.basis)} · 专题第 ${h.seed_rank} / 关键词第 ${h.baseline_rank}</div>
      <div>${esc(h.excerpt)}</div><details><summary>推荐理由 · ${h.score.toFixed(3)}</summary>
      <div>关键词命中：${esc(h.matched.join('、')||'无')}（基线 ${h.baseline.toFixed(3)}）</div>
      ${h.neighbors.map(n=>`<div class="item">种子 ${link(n.paper_id,n.title)} · 相似度 ${n.cosine.toFixed(3)} · 时间权重 ${n.weight.toFixed(2)}
        <div class="meta">${esc(n.origins.join(' / '))} · ${esc(n.basis)} · 共同词 ${esc(n.overlap.join('、')||'无')}</div><div>${esc(n.excerpt)}</div></div>`).join('')||'无匹配种子'}</details>
      <button type="button" class="ghost" data-brief="${h.paper_id}">生成中文短摘要</button><div id="brief-${h.paper_id}"></div>
      <div class="row"><span>${({keep:'已采纳',skip:'已略过'})[h.choice]||'待评审'}</span>${[['keep','采纳'],['skip','略过'],['clear','撤回']].map(([v,n])=>`<button class="ghost" data-judge="${v}" data-id="${h.paper_id}">${n}</button>`).join('')}</div></article>`).join('');
    paging(d.total);
  }
  on('rankPapers','click',async e=>{if(e.target.dataset.brief){
    const button=e.target,box=$('brief-'+button.dataset.brief);button.disabled=true;
    try{const d=await postJSON(api+'/jobs/'+jid+'/papers/'+button.dataset.brief+'/brief',{});box.textContent=d.note+' · '+d.basis+' · '+d.model}
    catch(err){box.textContent=err.message}finally{button.disabled=false}return;
  }if(e.target.dataset.judge){await put(api+'/jobs/'+jid+'/papers/'+e.target.dataset.id+'/feedback',{choice:e.target.dataset.judge});await render()}});
  on('rankGo','click',async()=>{const data={first:$('rankFirst').value,last:$('rankLast').value,job_id:Number($('rankJob').value)||null};
    const j=await postJSON(api+'/topics/'+currentTopic+'/rank',data);await history(j.job_id)});
  on('topicPick','change',async()=>{currentTopic=$('topicPick').value;$('topicForm').hidden=true;$('topicEdit').disabled=!currentTopic;$('rankControls').hidden=!currentTopic;await history()});
  on('rankHistory','change',()=>{jid=Number($('rankHistory').value);page=1;return render()});
  on('rankOrder','change',()=>{page=1;return render()});
  on('rankPrev','click',()=>{page--;return render()});on('rankNext','click',()=>{page++;return render()});
  document.querySelector('[data-tab=radar]').addEventListener('click',()=>options().then(()=>history()).catch(showError));

  async function queue(){
    const d=await getJSON(api+'/reading-queue?state='+$('readState').value+'&page='+readingPage);
    $('readRows').innerHTML=d.items.map(r=>`<div class="item">${link(r.paper_id,r.title||r.path)} · ${esc(({pending:'待解析',failed:'解析失败',empty:'解析无文本'})[r.state])}
      <div class="meta">${esc(r.path)} ${esc(r.error_msg||'')}</div><button data-readfile="${r.id}" class="ghost">解析</button></div>`).join('')||'没有待处理文件';
    $('readPrev').disabled=readingPage<=1;$('readNext').disabled=readingPage*30>=d.total;
  }
  on('readOpen','toggle',()=>{if($('readOpen').open)return queue()});
  on('readState','change',()=>{readingPage=1;return queue()});
  on('readPrev','click',()=>{readingPage--;return queue()});on('readNext','click',()=>{readingPage++;return queue()});
  on('readRows','click',async e=>{if(e.target.dataset.readfile){await parseFile(e.target.dataset.readfile,$('readBackend').value,{target_pages:$('readPages').value||null});await queue()}});
  document.body.addEventListener('click',e=>{if(e.target.matches('[data-target-parse]')){
    const id=e.target.dataset.targetParse,range=$('targetPages'+id).value.trim();
    parseFile(id,'simple',{target_pages:range||null}).catch(showError);
  }});
})();
