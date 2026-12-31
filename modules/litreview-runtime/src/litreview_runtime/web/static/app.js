async function getJSON(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) {
    const raw=await r.text();let detail=raw;
    try{detail=JSON.parse(raw).detail||raw}catch{}
    throw Error(Array.isArray(detail)?detail.map(e=>e.msg).join('，'):detail);
  }
  return await r.json();
}
function esc(s) { return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function short(s, n=700) { s = String(s ?? ''); return s.length > n ? s.slice(0, n) + '…' : s; }
function fmtBytes(n) {
  n = Number(n || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n/1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n/1024/1024).toFixed(1)} MB`;
  return `${(n/1024/1024/1024).toFixed(1)} GB`;
}
let previousTab='dashboard', previousY=0;
function showTab(name) {
  if(name==='detail'&&!document.getElementById('tab-detail').classList.contains('active')){
    previousTab=document.querySelector('.nav.active')?.dataset.tab||'dashboard';previousY=window.scrollY;
  }
  document.getElementById('feedback').hidden=true;
  document.getElementById('advancedNav').open=false;
  window.scrollTo(0,0);
  document.dispatchEvent(new CustomEvent('workspace-tab',{detail:name}));
  document.querySelectorAll('.nav').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.id === `tab-${name}`));
}
function postJSON(url, body) {
  return getJSON(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
}

async function loadDashboard() {
  const data = await getJSON('/v1/dashboard');
  const c = data.counts || {};
  const cards = [
    ['论文', c.papers], ['本地文件', c.files], ['已解析文件', c.parse_success], ['正文片段', c.chunks],
    ['阅读卡',c.reading_cards], ['会议论文',c.conference_papers], ['解析失败',c.parse_failed], ['进行中任务',c.active_jobs]
  ];
  document.getElementById('cards').innerHTML = cards.map(([k,v]) => `<div class="stat"><div class="num">${esc(v ?? 0)}</div><div>${esc(k)}</div></div>`).join('');
  const papers = await getJSON('/v1/papers?limit=8').catch(() => ({items:[]}));
  document.getElementById('recentPapers').innerHTML = renderPaperList(papers.items || [], true) || '<p>暂无论文</p>';
  await loadJobs('recentJobs', 8);
}

async function loadBasics() {
  const env = await getJSON('/v1/check-env');
  document.getElementById('health').textContent = JSON.stringify(env, null, 2);
  const manifest = await getJSON('/v1/tools/manifest');
  document.getElementById('manifest').textContent = JSON.stringify(manifest, null, 2);
}

function renderScoreMeta(p) {
  const parts = [];
  if (p.score !== undefined && p.score !== null) parts.push(`score=${Number(p.score).toFixed(3)}`);
  if (p.priority) parts.push(`priority=${p.priority}`);
  if (p.tags?.length) parts.push(`tags=${p.tags.join(',')}`);
  if (p.llm_composite_score !== undefined && p.llm_composite_score !== null) parts.push(`triage=${Number(p.llm_composite_score).toFixed(3)}`);
  if (p.suggested_action) parts.push(`action=${p.suggested_action}`);
  if (!parts.length) return '';
  return `<div class="scoreline">${esc(parts.join(' · '))}</div>`;
}

function renderPaperList(items, compact=false) {
  return (items || []).map(p => `
    <div class="item">
      <div class="title"><a href="#" data-paper-id="${esc(p.id)}" class="paperLink">${esc(p.title || 'Untitled')}</a></div>
      <div class="meta">#${esc(p.id)} · ${esc(p.source==='local'?'本地目录':p.source+(compact?'':' · '+p.source_id))}${(p.published_at||p.updated_at)?' · '+esc((p.published_at||p.updated_at).slice(0,10)):''} ${p.marks?.length ? '· marks: ' + esc(p.marks.join(',')) : ''}</div>
      ${renderScoreMeta(p)}
      ${compact ? '' : `<div class="abstract">${esc(short(p.abstract || '', 700))}</div>`}
    </div>`).join('');
}

async function searchPapers() {
  const q = document.getElementById('q').value;
  const data = await postJSON('/v1/tools/search_papers', {query:q, limit:30});
  document.getElementById('paperResults').innerHTML = renderPaperList(data.items) || '<p>无结果</p>';
}

async function searchEvidence() {
  const query = document.getElementById('eq').value;
  const data = await postJSON('/v1/tools/search_evidence', {query, limit:30});
  document.getElementById('evidenceResults').innerHTML = (data.chunks || []).map(c => `
    <div class="item">
      <div class="title"><a href="#" data-paper-id="${esc(c.paper_id)}" class="paperLink">${esc(c.paper_title || 'Untitled')}</a></div>
      <div class="meta">chunk #${esc(c.id)} · paper #${esc(c.paper_id || '')} · file #${esc(c.file_id || '')} · pages ${esc(c.page_start || '')}-${esc(c.page_end || '')}</div>
      <div class="chunk">${esc(short(c.text || '', 1200))}</div>
    </div>`).join('') || '<p>无证据片段</p>';
}

function backendText(backend) {
  return ({simple:'PyMuPDF',liteparse:'LiteParse'})[backend] || backend || '';
}
function parseLabel(f) {
  const state=({success:'已解析',failed:'解析失败',pending:'等待解析'})[f.parse_status] || '等待解析';
  const name=f.file_type==='pdf'?backendText(f.last_backend):f.last_backend;
  return esc(name?state+' · '+name:state);
}
async function loadFiles() {
  const q = document.getElementById('fileQ').value;
  const qs = new URLSearchParams({limit:'100'});
  if (q) qs.set('q', q);
  const data = await getJSON('/v1/files?' + qs.toString());
  document.getElementById('files').innerHTML = (data.items || []).map(f => `
    <div class="item fileItem">
      <div class="title">${esc(f.paper_title || f.path.split(/[\\/]/).pop())}</div>
      <div class="meta">file #${esc(f.id)} · paper #${esc(f.paper_id || '-')} · ${esc(f.file_type || '')} · ${fmtBytes(f.size_bytes)} · ${parseLabel(f)}</div>
      <div class="path">${esc(f.path)}</div>
      <div class="actions">
        ${f.paper_id ? `<button class="small paperBtn" data-paper-id="${esc(f.paper_id)}">详情</button>` : ''}
        <button class="small parseBtn" data-file-id="${esc(f.id)}" data-backend="simple">提取正文</button>
        <button class="small ghost parseBtn" data-file-id="${esc(f.id)}" data-backend="liteparse" ${window.hasLiteParse&&f.file_type==="pdf"?"":"hidden"} data-no-ocr="1">LiteParse 快速</button>
        <button class="small ghost parseBtn" data-file-id="${esc(f.id)}" data-backend="liteparse" ${window.hasLiteParse&&f.file_type==="pdf"?"":"hidden"} data-screenshots="1">LiteParse+截图</button>
      </div>
    </div>`).join('') || '<p>暂无文件。先扫描一个目录。</p>';
}

async function parseFile(fileId, backend='simple', opts={}) {
  const body = {file_id:Number(fileId), backend, ...opts};
  const result = await postJSON('/v1/local/parse-file', body);
  alert(`解析完成，提取了 ${result.chunk_count} 个片段。可在索引管理中更新全文检索和聚类。`);
  await loadFiles();
  await loadJobs();
  if (result.parse_run_id) {
    const run = await getJSON(`/v1/parse-runs/${result.parse_run_id}`);
    if (run.paper_id) await loadPaperDetail(run.paper_id);
  }
}


let visibleCard = null;
function renderReadingCard(card, paperId) {
  visibleCard=card;
  if (!card) {
    return `<section class="card" id="readingCard" data-paper-id="${esc(paperId)}">
      <div class="row between wrap"><h3>阅读卡</h3><button class="small generateCardBtn" data-paper-id="${esc(paperId)}">生成阅读卡</button><button class="small ghost generateCardBtn" data-paper-id="${esc(paperId)}" data-llm="1">LLM 草稿</button></div>
      <p class="hint">还没有阅读卡。先生成一个结构化草稿，再人工补充问题、方法、实验、贡献和局限。</p>
    </section>`;
  }
  const sections = card.sections || [];
  const evidence = card.evidence || [];
  return `<section class="card" id="readingCard" data-paper-id="${esc(paperId)}">
    <div class="row between wrap">
      <h3>阅读卡</h3>
      <div class="actions">
        <button class="small generateCardBtn" data-paper-id="${esc(paperId)}">模板重生成</button>
        <button class="small ghost generateCardBtn" data-paper-id="${esc(paperId)}" data-llm="1">LLM 草稿</button>
        <button class="small saveCardBtn" data-paper-id="${esc(paperId)}">保存阅读卡</button>
        <a class="smallLink" target="_blank" download="paper-${esc(paperId)}-reading-card.md" href="/v1/papers/${esc(paperId)}/reading-card.md">Markdown</a>
      </div>
    </div>
    <div class="meta">card #${esc(card.id)} · ${esc(card.profile_name || 'default')} · ${esc(card.status || 'draft')} · ${esc(card.source || '')} · updated ${esc(card.updated_at || '')}</div>
    <label class="fieldLabel">摘要</label>
    <textarea id="cardSummary" class="cardText" rows="3">${esc(card.summary || '')}</textarea>
    <div class="readingSections">
      ${sections.map((sec, idx) => `<div class="readingSection" data-idx="${idx}">
        <label class="fieldLabel">${esc(sec.title || sec.key || ('section ' + idx))}</label>
        <input class="cardSectionTitle" value="${esc(sec.title || '')}" />
        <input class="cardSectionKey" value="${esc(sec.key || '')}" />
        <textarea class="cardSectionContent cardText" rows="5">${esc(sec.content || '')}</textarea>
      </div>`).join('')}
    </div>
    <label class="fieldLabel">我的笔记</label>
    <textarea id="cardNotes" class="cardText" rows="4">${esc(card.notes || '')}</textarea>
    <details class="evidenceBox"><summary>证据片段 (${evidence.length})</summary>
      ${(evidence || []).map(ev => `<div class="page"><div class="meta">chunk #${esc(ev.chunk_id || '')} · pages ${esc(ev.page_start || '')}-${esc(ev.page_end || '')}</div>${ev.page_start && ev.file_id && (visiblePaperFiles.get(ev.file_id)==='pdf') ? `<a target="_blank" rel="noopener" href="/v1/files/${Number(ev.file_id)}/pdf#page=${Number(ev.page_start)}">原文第 ${esc(ev.page_start)} 页</a>` : ''}<div class="chunk">${esc(short(ev.snippet || '', 700))}</div></div>`).join('') || '<p class="hint">解析 PDF 后重新生成阅读卡，可查看原文片段。</p>'}
    </details>
  </section>`;
}

let visiblePaperFiles = new Map(), detailGeneration=0;
async function loadPaperDetail(paperId) {
  document.getElementById('backToSearch').textContent='← 返回列表';
  document.getElementById('backToSearch').onclick=()=>{showTab(previousTab);window.scrollTo(0,previousY)};
  const generation=++detailGeneration;
  showTab('detail');
  const p = await getJSON(`/v1/papers/${paperId}`);
  if (generation!==detailGeneration) return;
  const files = p.files || [];
  visiblePaperFiles=new Map(files.map(f=>[f.id,f.file_type]));
  const runs = p.parse_runs || [];
  const chunks = p.chunks || [];
  document.getElementById('paperDetail').innerHTML = `
    <section class="card">
      <h3>${esc(p.title || 'Untitled')}</h3>
      <div class="meta">paper #${esc(p.id)} · ${esc(p.source)}:${esc(p.source_id)} · ${esc(p.published_at || '')}</div>
      ${p.html_url ? `<div class="meta"><a href="${esc(p.html_url)}" target="_blank">打开论文来源</a></div>` : ''}
      <p class="abstract big">${esc(p.abstract || '暂无摘要')}</p>
      ${p.score ? `<div class="scorebox"><b>规则评分</b> · score=${esc(Number(p.score.score || 0).toFixed(3))} · priority=${esc(p.score.priority || '')} · tags=${esc((p.score.tags || []).join(','))}<br><span>${esc(p.score.reason || '')}</span></div>` : '<div class="hint">暂无评分。可在论文雷达页面运行规则评分。</div>'}
      ${p.triage ? `<div class="scorebox"><b>Local/LLM Triage</b> · composite=${esc(Number(p.triage.composite_score || 0).toFixed(3))} · action=${esc(p.triage.suggested_action || '')} · provider=${esc(p.triage.provider || '')}<br><span>${esc(p.triage.one_line_summary || p.triage.reason || '')}</span></div>` : ''}
      <div class="actions">
        <button class="small markBtn" data-paper-id="${esc(p.id)}" data-label="read_later">待读</button>
        <button class="small markBtn" data-paper-id="${esc(p.id)}" data-label="deep_read">精读</button>
        <button class="small markBtn" data-paper-id="${esc(p.id)}" data-label="core_candidate">核心候选</button>
        <button class="small ghost markBtn" data-paper-id="${esc(p.id)}" data-label="ignored">忽略</button>
      </div>
    </section>
    ${renderReadingCard(p.reading_card, p.id)}
    <section class="card">
      <h3>本地文件</h3>
      ${files.map(f => `<div class="item"><div class="title">file #${esc(f.id)} · ${esc(f.file_type || '')} · ${fmtBytes(f.size_bytes)}</div><div class="path">${esc(f.path)}</div><div class="meta">parse: ${esc(f.parse_status || '')}</div><div class="actions">${f.file_type === 'pdf' ? `<a href="/v1/files/${esc(f.id)}/pdf" target="_blank" rel="noopener">打开 PDF</a>` : ''}<button class="small parseBtn" data-file-id="${esc(f.id)}" data-backend="simple">提取正文</button><button class="small ghost parseBtn" data-file-id="${esc(f.id)}" data-backend="liteparse" ${window.hasLiteParse&&f.file_type==="pdf"?"":"hidden"} data-no-ocr="1">LiteParse 快速</button><button class="small ghost parseBtn" data-file-id="${esc(f.id)}" data-backend="liteparse" ${window.hasLiteParse&&f.file_type==="pdf"?"":"hidden"} data-screenshots="1">LiteParse+截图</button>${f.file_type==='pdf' && document.getElementById('readOpen')?`<input id="targetPages${f.id}" placeholder="页码，如 2,4-6"><button data-target-parse="${f.id}">按页提取</button>`:''}</div></div>`).join('') || '<p>暂无本地文件</p>'}
    </section>
    <section class="card">
      <h3>解析记录</h3>
      ${runs.map(r => `<div class="item"><div class="title">run #${esc(r.id)} · ${esc(backendText(r.backend))} · ${esc(r.status)}</div><div class="meta">quality=${esc(r.quality_score)} · pages=${esc(r.page_count)} · chars=${esc(r.text_chars)} · ${esc(r.created_at)}</div>${r.error_msg ? `<div class="error">${esc(r.error_msg)}</div>` : ''}<div class="actions"><button class="small pagesBtn" data-run-id="${esc(r.id)}">查看页面</button><button class="small chunksBtn" data-run-id="${esc(r.id)}">查看片段</button><button class="small ghost diagnosticsBtn" data-run-id="${esc(r.id)}">诊断</button><button class="small ghost jsonBtn" data-run-id="${esc(r.id)}">JSON</button>${r.text_path ? `<a class="smallLink" target="_blank" href="/v1/parse-runs/${esc(r.id)}/text">Text</a>` : ''}${r.markdown_path ? `<a class="smallLink" target="_blank" href="/v1/parse-runs/${esc(r.id)}/markdown">Markdown</a>` : ''}</div><div id="run-extra-${esc(r.id)}" class="nested"></div></div>`).join('') || '<p>暂无解析记录</p>'}
    </section>
    <section class="card">
      <h3>最近提取的片段</h3>
      ${chunks.map(c => `<div class="item"><div class="meta">chunk #${esc(c.id)} · pages ${esc(c.page_start || '')}-${esc(c.page_end || '')}</div><div class="chunk">${esc(short(c.text || '', 900))}</div></div>`).join('') || '<p>暂无 chunks。先解析文件。</p>'}
    </section>`;
  history.replaceState(null, '', `/paper/${paperId}`);
}

async function showRunPages(runId) {
  const data = await getJSON(`/v1/parse-runs/${runId}/pages?limit=100`);
  const el = document.getElementById(`run-extra-${runId}`);
  el.innerHTML = (data.items || []).map(pg => `<div class="page"><div class="meta">page ${esc(pg.page_no)} · page id #${esc(pg.id)}${pg.screenshot_path ? ' · 有截图' : ''}</div>${pg.screenshot_path ? `<div class="actions"><a class="smallLink" target="_blank" href="/v1/tools/get_page_screenshot/${esc(pg.id)}">打开截图</a></div>` : ''}<div class="chunk">${esc(short(pg.text || pg.markdown || '', 900))}</div></div>`).join('') || '<p>暂无页面</p>';
}
async function showRunChunks(runId) {
  const data = await getJSON(`/v1/parse-runs/${runId}/chunks?limit=100`);
  const el = document.getElementById(`run-extra-${runId}`);
  el.innerHTML = (data.items || []).map(c => `<div class="page"><div class="meta">chunk #${esc(c.id)} · pages ${esc(c.page_start || '')}-${esc(c.page_end || '')}</div><div class="chunk">${esc(short(c.text || '', 900))}</div></div>`).join('') || '<p>暂无 chunks</p>';
}


async function showRunDiagnostics(runId) {
  const data = await getJSON(`/v1/parse-runs/${runId}/diagnostics`);
  const el = document.getElementById(`run-extra-${runId}`);
  el.innerHTML = `<pre class="smallpre">${esc(JSON.stringify(data, null, 2))}</pre>`;
}
async function showRunJson(runId) {
  const data = await getJSON(`/v1/parse-runs/${runId}/json`);
  const el = document.getElementById(`run-extra-${runId}`);
  el.innerHTML = `<pre class="smallpre">${esc(JSON.stringify(data, null, 2))}</pre>`;
}
async function markPaper(paperId, label) {
  await postJSON('/v1/tools/mark_paper', {paper_id:Number(paperId), label, note:'marked from web ui'});
  await loadPaperDetail(paperId);
}


function collectReadingCardFromDOM(paperId) {
  const root = document.getElementById('readingCard');
  const sections = Array.from(root.querySelectorAll('.readingSection')).map(sec => ({
    key: sec.querySelector('.cardSectionKey')?.value || '',
    title: sec.querySelector('.cardSectionTitle')?.value || '',
    content: sec.querySelector('.cardSectionContent')?.value || '',
    evidence: visibleCard?.sections?.[Number(sec.dataset.idx)]?.evidence || []
  }));
  return {
    profile: visibleCard?.profile_name || 'default',
    status: visibleCard?.status || 'draft',
    summary: document.getElementById('cardSummary')?.value || '',
    sections,
    evidence: visibleCard?.evidence || [],
    notes: document.getElementById('cardNotes')?.value || ''
  };
}

async function generateReadingCard(paperId, useLLM=false) {
  const result = await postJSON(`/v1/papers/${paperId}/reading-card/generate`, {profile:'default', max_chunks:10, overwrite:true, use_llm:!!useLLM, fallback_template:true});
  if (result.llm_error) alert(`LLM 草稿失败，已回退模板：${result.llm_error}`);
  await loadPaperDetail(paperId);
  return result;
}

async function saveReadingCard(paperId) {
  const body = collectReadingCardFromDOM(paperId);
  await getJSON(`/v1/papers/${paperId}/reading-card`, {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  await loadPaperDetail(paperId);
}

async function loadIngestRuns() {
  const data = await getJSON('/v1/ingest/runs?limit=50').catch(() => ({items:[]}));
  const html = (data.items || []).map(r => `<div class="item"><div class="title">${esc(r.source)} run #${esc(r.id)}</div><div class="meta">${esc(r.status)} · inserted=${esc(r.inserted_count)} · updated=${esc(r.updated_count)} · ${esc(r.started_at || '')}</div><div class="path">${esc(r.query || '')}</div>${r.error ? `<div class="error">${esc(r.error)}</div>` : ''}</div>`).join('') || '<p>暂无 ingest 记录</p>';
  const el = document.getElementById('ingestRuns');
  if (el) el.innerHTML = html;
}

async function loadScoringOverview() {
  const profile = document.getElementById('scoreProfile')?.value || 'default';
  const data = await getJSON(`/v1/scoring/overview?profile=${encodeURIComponent(profile)}`).catch(() => ({counts:{}}));
  const c = data.counts || {};
  const html = Object.entries(c).map(([k,v]) => `<span class="pill">${esc(k)}: ${esc(v)}</span>`).join(' ');
  const el = document.getElementById('scoringOverview');
  if (el) el.innerHTML = html || '<span class="hint">暂无评分统计</span>';
}

async function runScore() {
  const profile = document.getElementById('scoreProfile').value || 'default';
  const daysRaw = document.getElementById('radarDays').value.trim();
  const limit = Number(document.getElementById('scoreLimit').value || '200');
  const body = {profile, limit, rescore: document.getElementById('scoreRescore').checked};
  if (daysRaw) body.days = Number(daysRaw);
  document.getElementById('scoreResult').textContent = 'scoring...';
  const result = await postJSON('/v1/scoring/run', body);
  document.getElementById('scoreResult').textContent = JSON.stringify(result, null, 2);
  await Promise.allSettled([loadRadar(), loadScoringOverview(), loadJobs(), loadDashboard()]);
}

async function runLocalTriage() {
  const profile = document.getElementById('scoreProfile').value || 'default';
  const daysRaw = document.getElementById('radarDays').value.trim();
  const limit = Number(document.getElementById('scoreLimit').value || '100');
  const body = {profile, limit, rescore: document.getElementById('triageRescore').checked, auto_mark: document.getElementById('triageAutoMark').checked};
  if (daysRaw) body.days = Number(daysRaw);
  document.getElementById('scoreResult').textContent = 'local triaging...';
  const result = await postJSON('/v1/triage/local-run', body);
  document.getElementById('scoreResult').textContent = JSON.stringify(result, null, 2);
  await Promise.allSettled([loadRadar(), loadScoringOverview(), loadTriageRuns(), loadJobs(), loadDashboard()]);
}

async function loadTriageRuns() {
  const profile = document.getElementById('scoreProfile')?.value || 'default';
  const data = await getJSON(`/v1/triage/runs?profile=${encodeURIComponent(profile)}&limit=20`).catch(() => ({items:[]}));
  const html = (data.items || []).map(r => `<div class="item"><div class="title">triage run #${esc(r.id)} · ${esc(r.provider)}:${esc(r.model)}</div><div class="meta">${esc(r.status)} · total=${esc(r.total_count)} · success=${esc(r.success_count)} · failed=${esc(r.failed_count)} · ${esc(r.started_at || '')}</div>${r.error ? `<div class="error">${esc(r.error)}</div>` : ''}</div>`).join('') || '<p>暂无 triage runs</p>';
  const el = document.getElementById('triageRuns');
  if (el) el.innerHTML = html;
}

async function loadRadar() {
  const days = document.getElementById('radarDays').value || '7';
  const profile = document.getElementById('scoreProfile')?.value || 'default';
  const priority = document.getElementById('radarPriority')?.value || '';
  const qs = new URLSearchParams({days, limit:'100', profile});
  if (priority) qs.set('priority', priority);
  const data = await getJSON(`/v1/radar?${qs.toString()}`);
  document.getElementById('radarResults').innerHTML = renderPaperList(data.items || []) || '<p>暂无评分论文。先运行规则评分或本地 triage。</p>';
  await Promise.allSettled([loadScoringOverview(), loadTriageRuns()]);
}

async function loadJobs(target='jobs', limit=50) {
  const jobs = await getJSON(`/v1/jobs?limit=${limit}`);
  const names={search_build:'更新全文索引',cluster_rebuild:'重新聚类',collect_local:'扫描论文目录',collect_adopt:'补托管已有 PDF',collect_arxiv:'采集 arXiv',collect_zotero:'同步收藏夹',collect_conference:'采集会议论文',radar_rank:'论文雷达排序'};
  const states={paused:'已暂停',success:'已完成',running:'进行中',pending:'等待中',partial:'部分完成',failed:'失败'};
  const html=(jobs.items||[]).map(j=>{
    const r=j.result||{};
    const stamp=(j.created_at||'').slice(0,16).replace('T',' ');
    const msg=[states[j.status]||j.status];
    if(j.status==='running'&&j.kind!=='collect_conference')msg.push(Math.round((j.progress||0)*100)+'%');
    if(r.found!=null)msg.push('发现 '+r.found+' 条');
    if(r.documents!=null)msg.push(r.documents+' 篇',r.clusters+' 个分组');
    if(r.index_job)msg.push('索引任务 #'+r.index_job);
    if(r.reused_index)msg.push('文件未变，复用索引 #'+r.reused_index);
    if(stamp)msg.push(stamp+' UTC');
    const raw=target==='jobs'&&j.result?'<details><summary>任务明细</summary><pre class="smallpre">'+esc(JSON.stringify(j.result,null,2))+'</pre></details>':'';
    return '<div class="item"><div class="title">'+esc(names[j.kind]||j.kind)+' #'+esc(j.id)+'</div><div class="meta">'+esc(msg.join(' · '))+'</div>'+(j.error_msg?'<div class="error">'+esc(j.error_msg)+'</div>':'')+raw+'</div>';
  }).join('')||'<p>暂无任务</p>';
  const el = document.getElementById(target);
  if (el) el.innerHTML = html;
}

function renderSnippet(s) {
  s = String(s || '');
  return esc(s.replace(/<mark>/g, '\u0001').replace(/<\/mark>/g, '\u0002')).replace(/\u0001/g, '<mark>').replace(/\u0002/g, '</mark>');
}

let ftPage=1,ftRequest=0;
async function fulltextSearch(page=1) {
  const request=++ftRequest;
  const q = document.getElementById('ftq').value.trim();
  if (!q) {
    document.getElementById('ftResults').replaceChildren();
    document.getElementById('ftmeta').textContent='请输入检索关键词';
    document.getElementById('ftPrev').disabled=document.getElementById('ftNext').disabled=true;
    return;
  }
  const cluster = document.getElementById('ftcluster').value;
  const limit = Number(document.getElementById('ftlimit').value || 20);
  const qs = new URLSearchParams({q, page, page_size: limit});
  const y0=document.getElementById('ftYearFrom')?.value,y1=document.getElementById('ftYearTo')?.value;
  if(y0&&y1&&Number(y0)>Number(y1))throw Error('起始年份不能晚于结束年份');
  if(y0)qs.set('year_from',y0);if(y1)qs.set('year_to',y1);
  if (cluster) qs.set('cluster', cluster);
  const data = await getJSON('/v1/discovery/search?' + qs.toString());
  if(request!==ftRequest)return;
  if(data.ready===false){document.getElementById('ftmeta').textContent='请先在索引管理中建立全文索引。';document.getElementById('ftResults').replaceChildren();return}
  ftPage=page;
  const prev=document.getElementById('ftPrev'),next=document.getElementById('ftNext');
  if(prev){prev.disabled=page<=1;next.disabled=page*limit>=data.total}
  document.getElementById('ftmeta').textContent = `命中 ${data.total} 篇 · 词项 ${(data.terms || []).join(', ')} · ${data.page} / ${Math.max(1,Math.ceil(data.total/data.page_size))} 页`;
  document.getElementById('ftResults').innerHTML = (data.results || []).map(h => {
    const link = h.paper_id
      ? `<a href="#" data-paper-id="${esc(h.paper_id)}" class="paperLink">${esc(h.title || h.filename)}</a>`
      : esc(h.filename);
    return `<div class="item">
      <div class="title">${link} <span class="pill">#${esc(h.cluster ?? '-')}</span></div>
      <div class="meta">${esc(h.basis || "题录")} · 论文 #${esc(h.id)} · 相关度 ${Number(h.score || 0).toFixed(2)} · ${esc(h.path || '')}</div>
      <div class="chunk">${renderSnippet(h.snippet)}</div>
    </div>`;
  }).join('') || '<p>无结果</p>';
}

function wireEvents() {
  document.querySelectorAll('.nav').forEach(b => b.onclick = () => showTab(b.dataset.tab));
  document.getElementById('refresh').onclick = refreshAll;
  document.getElementById('searchBtn').onclick = () => searchPapers().catch(showError);
  document.getElementById('evidenceBtn').onclick = () => searchEvidence().catch(showError);

  document.getElementById('fileSearchBtn').onclick = () => loadFiles().catch(showError);
  document.getElementById('radarBtn').onclick = () => loadRadar().catch(showError);
  document.getElementById('scoreBtn').onclick = () => runScore().catch(showError);
  document.getElementById('localTriageBtn').onclick = () => runLocalTriage().catch(showError);
  document.getElementById('backToSearch').onclick = () => showTab('search');
  document.getElementById('ftBtn').onclick = () => fulltextSearch().catch(showError);
  document.getElementById('ftq').addEventListener('keydown', e => { if (e.key === 'Enter') fulltextSearch().catch(showError); });
  document.getElementById("ftPrev").onclick=()=>fulltextSearch(Math.max(1,ftPage-1)).catch(showError);
  document.getElementById("ftNext").onclick=()=>fulltextSearch(ftPage+1).catch(showError);
  document.body.addEventListener('click', ev => {
    const t = ev.target;
    if (!(t instanceof HTMLElement)) return;
    const paperLink = t.closest('.paperLink,.paperBtn');
    if (paperLink) { ev.preventDefault(); loadPaperDetail(paperLink.dataset.paperId).catch(showError); return; }
    const parseBtn = t.closest('.parseBtn');
    if (parseBtn) {
      ev.preventDefault();
      const opts = {};
      if (parseBtn.dataset.noOcr === '1') opts.ocr_enabled = false;
      if (parseBtn.dataset.screenshots === '1') opts.save_screenshots = true;
      parseFile(parseBtn.dataset.fileId, parseBtn.dataset.backend || 'simple', opts).catch(showError);
      return;
    }
    const pagesBtn = t.closest('.pagesBtn');
    if (pagesBtn) { ev.preventDefault(); showRunPages(pagesBtn.dataset.runId).catch(showError); return; }
    const chunksBtn = t.closest('.chunksBtn');
    if (chunksBtn) { ev.preventDefault(); showRunChunks(chunksBtn.dataset.runId).catch(showError); return; }
    const diagnosticsBtn = t.closest('.diagnosticsBtn');
    if (diagnosticsBtn) { ev.preventDefault(); showRunDiagnostics(diagnosticsBtn.dataset.runId).catch(showError); return; }
    const jsonBtn = t.closest('.jsonBtn');
    if (jsonBtn) { ev.preventDefault(); showRunJson(jsonBtn.dataset.runId).catch(showError); return; }
    const markBtn = t.closest('.markBtn');
    if (markBtn) { ev.preventDefault(); markPaper(markBtn.dataset.paperId, markBtn.dataset.label).catch(showError); return; }
    const genCardBtn = t.closest('.generateCardBtn');
    if (genCardBtn) { ev.preventDefault(); generateReadingCard(genCardBtn.dataset.paperId, genCardBtn.dataset.llm === '1').catch(showError); return; }
    const saveCardBtn = t.closest('.saveCardBtn');
    if (saveCardBtn) { ev.preventDefault(); saveReadingCard(saveCardBtn.dataset.paperId).catch(showError); return; }
  });
}
function showError(e) {
  const box=document.getElementById('feedback');box.textContent=e.message || String(e);box.hidden=false;
}
async function refreshAll() {
  const current=document.querySelector('.nav.active')?.dataset.tab;
  if(current && current!=='dashboard')document.querySelector('.nav.active').click();
  else if(current==='dashboard'&&document.readyState!=='loading')document.dispatchEvent(new CustomEvent('workspace-tab',{detail:current}));
  else await loadDashboard().catch(showError);
}

wireEvents();
document.addEventListener('DOMContentLoaded', () => {
  if (window.INITIAL_PAPER_ID) loadPaperDetail(window.INITIAL_PAPER_ID).catch(showError);
  else showTab('inbox');
});
