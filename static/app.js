// newsman: shared helpers for all pages.
const $ = s => document.querySelector(s);
const esc = s => (s ?? '').toString().replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = n => (n ?? 0).toLocaleString();
const pct = (a, b) => b ? Math.round(100 * a / b) + '%' : '–';
const safeUrl = u => /^https?:\/\//i.test(u || '') ? u : '';

async function jget(u){ const r = await fetch(u); if (!r.ok) throw new Error(r.status); return r.json(); }
async function jgetCounted(u){
  const r = await fetch(u);
  return {rows: await r.json(), total: parseInt(r.headers.get('X-Total-Count') ?? '-1', 10)};
}

const REGION_NAMES = {'global':'Global','north-america':'North America','latin-america':'Latin America',
  'europe':'Europe','middle-east':'Middle East','africa':'Africa','asia':'Asia','oceania':'Oceania'};
const cap = s => (s || '').charAt(0).toUpperCase() + (s || '').slice(1);
const regionName = r => REGION_NAMES[r] || cap(r);
const browseUrl = params => '/browse?' + new URLSearchParams(params);
// "Technology Misc./ByteByteGo" -> {name: "ByteByteGo", group: "Technology Misc."}
function labelParts(label){
  const i = (label || '').lastIndexOf('/');
  return i < 0 ? {name: label, group: ''} : {name: label.slice(i + 1), group: label.slice(0, i)};
}

// One story card. Tags/regions/topics are plain links into /browse, so every view is a URL.
function storyCard(r){
  const tags = (r.keywords || []);
  const cyber = (r.devices || []).length || (r.attack_methods || []).length;
  const urls = (r.urls || []).map(safeUrl).filter(Boolean);
  // v0.2.0 stories carry topics; show the older category only where it adds something.
  const topicSet = new Set((r.topics || []).map(t => t.toLowerCase()));
  const showCat = r.category && !topicSet.has(r.category.toLowerCase()) && !(topicSet.size && r.category === 'other');
  return `<article class="card" data-id="${r.id}">
    <h3>${esc(r.title)}</h3>
    <div class="meta">
      ${showCat ? `<a class="chip cat" href="${browseUrl({category: r.category})}">${esc(r.category)}</a>` : ''}
      ${(r.topics || []).map(t => `<a class="chip" href="${browseUrl({topic: t})}">${esc(cap(t))}</a>`).join('')}
      ${(r.regions || []).map(g => `<a class="chip region" href="${browseUrl({region: g})}">${esc(regionName(g))}</a>`).join('')}
      <a href="${browseUrl({label: r.newsletter, label_exact: '1'})}">${esc(r.newsletter)}</a>
      <span class="dot">${esc(r.date)}</span>
      ${r.injection_flags ? `<span class="chip flag" title="matched a prompt-injection heuristic at ingest">⚠ flagged</span>` : ''}
    </div>
    <div>${esc(r.summary)}</div>
    ${cyber ? `<div class="facets">
      ${(r.devices || []).length ? `<b>Targets:</b> ${r.devices.map(d => `<a href="${browseUrl({keyword: d})}">${esc(d)}</a>`).join(', ')}` : ''}
      ${(r.devices || []).length && (r.attack_methods || []).length ? ' &nbsp;·&nbsp; ' : ''}
      ${(r.attack_methods || []).length ? `<b>Method:</b> ${r.attack_methods.map(d => `<a href="${browseUrl({keyword: d})}">${esc(d)}</a>`).join(', ')}` : ''}
    </div>` : ''}
    ${tags.length ? `<div class="tags">${tags.map(k => `<a href="${browseUrl({keyword: k})}">#${esc(k)}</a>`).join('')}</div>` : ''}
    <div class="links">
      ${urls.map((u, i) => `<a href="${esc(u)}" target="_blank" rel="noopener">Source link${urls.length > 1 ? ' ' + (i + 1) : ''} ↗</a>`).join('')}
      ${safeUrl(r.source_email_link) ? `<a href="${esc(r.source_email_link)}" target="_blank" rel="noopener">Open in Gmail ↗</a>` : ''}
    </div>
    <details class="source" data-story="${r.id}">
      <summary>Show the source text from the email</summary>
      <div class="src-body"><p class="spin">loading…</p></div>
    </details>
  </article>`;
}

// Lazy-load the source passages the first time a panel is opened.
document.addEventListener('toggle', async ev => {
  const d = ev.target;
  if (!(d instanceof HTMLDetailsElement) || !d.classList.contains('source') || !d.open || d.dataset.loaded) return;
  d.dataset.loaded = '1';
  const box = d.querySelector('.src-body');
  try {
    const s = await jget(`/api/stories/${d.dataset.story}/source`);
    box.innerHTML = renderSource(s);
  } catch (e) {
    box.innerHTML = `<p class="muted">Couldn't load the source (${esc(e.message)}).</p>`;
  }
}, true);

function renderSource(s){
  const head = `<p class="note">From <b>${esc(s.subject || '')}</b> · ${esc(s.newsletter || '')} · ${esc(s.date || '')}
    ${s.injection_flags ? ' · <span class="chip flag">⚠ flagged email</span>' : ''}</p>`;
  const full = s.email_id ? `<button class="ghost" onclick="loadFullEmail(this, ${s.email_id})">Show the whole email</button>` : '';
  if (s.mode === 'missing') return '<p class="muted">The source email is no longer in the archive.</p>';
  if (s.mode === 'unmatched' || !(s.passages || []).length)
    return head + `<p class="muted">Couldn't pinpoint this story's paragraph in the email.</p>` + full;
  const note = s.mode === 'whole' ? 'This email holds a single story, so here is its full text.'
    : `The paragraph${s.passages.length > 1 || (s.blocks || []).length > 1 ? 's' : ''} this story was written from
       (matched automatically; ${s.siblings} stories came from this email).`;
  return head + `<p class="note">${note}</p>`
    + s.passages.map(p => `<div class="passage">${esc(p)}</div>`).join('<div class="gap">…</div>')
    + (s.truncated ? '<p class="note">(cut short)</p>' : '') + `<p>${full}</p>`;
}

async function loadFullEmail(btn, id){
  btn.disabled = true;
  const d = await jget('/api/emails/' + id);
  btn.parentElement.outerHTML = `<div class="passage">${esc(d.body)}</div>`;
}

// Minimal, safe markdown for Ask answers: escape first, then add a few constructs.
function miniMarkdown(src){
  const lines = esc(src).split('\n');
  let html = '', list = null;
  const inline = t => t
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>')
    .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
  const close = () => { if (list) { html += `</${list}>`; list = null; } };
  for (const raw of lines){
    const l = raw.trimEnd();
    let m;
    if ((m = l.match(/^#{1,4}\s+(.*)/))) { close(); html += `<h3>${inline(m[1])}</h3>`; }
    else if ((m = l.match(/^\s*[-*•]\s+(.*)/))) { if (list !== 'ul') { close(); html += '<ul>'; list = 'ul'; } html += `<li>${inline(m[1])}</li>`; }
    else if ((m = l.match(/^\s*\d+[.)]\s+(.*)/))) { if (list !== 'ol') { close(); html += '<ol>'; list = 'ol'; } html += `<li>${inline(m[1])}</li>`; }
    else if (!l.trim()) { close(); }
    else { close(); html += `<p>${inline(l)}</p>`; }
  }
  close();
  return html;
}
