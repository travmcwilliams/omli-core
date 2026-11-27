/**
 * Inline RAG for forms — attach a live "relevant context" list to any field(s).
 * Zero deps; injects its own CSS once (class prefix rag-). Drop-in for every OMLi form.
 *
 *   import { attachRagList } from '/assets/js/rag-inline.js';
 *   const ctl = attachRagList({
 *     fields: ['#title', '#detail'],   // one OR many fields → composed into one query
 *     target: '#related',              // where the list renders (optional; else floats)
 *     k: 5,
 *     minChars: 3,
 *     debounceMs: 220,                 // fast path: retrieval list
 *     summarize: true,                 // opt-in: one gated grounded summary
 *     summarizeIdleMs: 800,            // heavier idle debounce for the model call
 *     onPick: (r) => { ... },          // clicked a result
 *   });
 *   // ctl.detach() to remove.
 *
 * Two backends (omli/viz/rag_routes.py):
 *   GET  /api/rag/suggest    — deterministic, cheap, drives the live list.
 *   POST /api/rag/summarize  — gated model call, fired sparingly, superseded calls aborted.
 * The summary path is off by default so every form gets the cheap list for free.
 */

const CSS_ID = 'rag-inline-css';
const STYLE = `
.rag-list{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;font-size:12.5px;
  color:var(--ink,#e7edf5);display:flex;flex-direction:column;gap:4px}
.rag-list[hidden]{display:none}
.rag-sum{background:#12203aee;border:1px solid var(--line,#243245);border-left:3px solid #4c8dff;
  border-radius:8px;padding:7px 10px;line-height:1.45}
.rag-sum .rag-sum-lbl{color:#4c8dff;font-weight:700;font-size:10.5px;text-transform:uppercase;
  letter-spacing:.04em;margin-bottom:2px}
.rag-sum.rag-off .rag-sum-lbl{color:var(--dim,#8aa0bd)}
.rag-item{background:#0a0e16f2;border:1px solid var(--line,#243245);border-radius:8px;
  padding:6px 10px;line-height:1.4;cursor:pointer;text-align:left}
.rag-item:hover,.rag-item:focus{border-color:#4c8dff;outline:none}
.rag-item .rag-title{font-weight:700;word-break:break-word;display:flex;justify-content:space-between;gap:8px}
.rag-item .rag-score{color:var(--dim,#8aa0bd);font-weight:600;font-variant-numeric:tabular-nums;flex-shrink:0}
.rag-item .rag-snip{color:var(--dim,#8aa0bd);margin-top:2px;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.rag-empty{color:var(--dim,#8aa0bd);font-style:italic;padding:2px 2px}
`.trim();

function injectCss() {
  if (document.getElementById(CSS_ID)) return;
  const s = document.createElement('style');
  s.id = CSS_ID;
  s.textContent = STYLE;
  document.head.appendChild(s);
}

const el = (ref) => (typeof ref === 'string' ? document.querySelector(ref) : ref) || null;

export function attachRagList(config = {}) {
  injectCss();
  const cfg = {
    fields: [],
    target: null,
    k: 5,
    minChars: 3,
    debounceMs: 220,
    summarize: false,
    summarizeIdleMs: 800,
    endpoint: '/api/rag',
    fillOnPick: false,      // write the picked title back into the first field
    onPick: null,
    ...config,
  };

  const fields = (Array.isArray(cfg.fields) ? cfg.fields : [cfg.fields])
    .map(el).filter(Boolean);
  if (!fields.length) return { detach() {} };

  // A rendered list container: the caller's target, or a floating one after the last field.
  let host = el(cfg.target);
  let owned = false;
  if (!host) {
    host = document.createElement('div');
    owned = true;
    const anchor = fields[fields.length - 1];
    anchor.insertAdjacentElement('afterend', host);
  }
  host.classList.add('rag-list');
  host.hidden = true;

  let listTimer = 0, sumTimer = 0;
  let listAbort = null, sumAbort = null;
  let lastQuery = '';

  // A field is usually an <input>/<textarea>, but read-only surfaces (a dialog's
  // title element) can feed the query too — fall back to textContent for those.
  const read = (f) => (f.value !== undefined ? f.value : f.textContent) || '';
  const query = () => fields.map((f) => String(read(f)).trim())
    .filter(Boolean).join(' ').trim();

  function clear() {
    host.hidden = true;
    host.innerHTML = '';
  }

  function pick(result) {
    if (cfg.fillOnPick && fields[0] && result && result.title) {
      fields[0].value = result.title;
    }
    if (typeof cfg.onPick === 'function') cfg.onPick(result);
  }

  function renderList(results, q) {
    if (q !== lastQuery) return;              // a newer keystroke already superseded us
    host.querySelectorAll('.rag-item,.rag-empty').forEach((n) => n.remove());
    if (!results.length) {
      const e = document.createElement('div');
      e.className = 'rag-empty';
      e.textContent = 'No related context found.';
      host.appendChild(e);
      host.hidden = false;
      return;
    }
    for (const r of results) {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'rag-item';
      const score = typeof r.score === 'number' ? r.score.toFixed(2) : '';
      const title = document.createElement('div');
      title.className = 'rag-title';
      title.innerHTML = `<span></span><span class="rag-score"></span>`;
      title.firstChild.textContent = r.title || r.source || '(untitled)';
      title.lastChild.textContent = score;
      const snip = document.createElement('div');
      snip.className = 'rag-snip';
      snip.textContent = r.snippet || '';
      item.append(title, snip);
      item.addEventListener('click', () => pick(r));
      host.appendChild(item);
    }
    host.hidden = false;
  }

  function renderSummary(text, source, q) {
    if (q !== lastQuery) return;
    let box = host.querySelector('.rag-sum');
    if (!text) { if (box) box.remove(); return; }
    if (!box) {
      box = document.createElement('div');
      box.className = 'rag-sum';
      box.innerHTML = `<div class="rag-sum-lbl"></div><div class="rag-sum-body"></div>`;
      host.prepend(box);
    }
    box.classList.toggle('rag-off', source !== 'model');
    box.querySelector('.rag-sum-lbl').textContent =
      source === 'model' ? 'Relevant' : 'Closest match';
    box.querySelector('.rag-sum-body').textContent = text;
    host.hidden = false;
  }

  async function runSuggest(q) {
    if (listAbort) listAbort.abort();
    listAbort = new AbortController();
    try {
      const url = `${cfg.endpoint}/suggest?q=${encodeURIComponent(q)}&k=${cfg.k}`;
      const r = await fetch(url, { signal: listAbort.signal });
      const d = await r.json();
      renderList(Array.isArray(d.results) ? d.results : [], q);
    } catch (e) {
      if (e && e.name === 'AbortError') return;      // superseded; ignore
    }
  }

  async function runSummarize(q) {
    if (sumAbort) sumAbort.abort();
    sumAbort = new AbortController();
    try {
      const r = await fetch(`${cfg.endpoint}/summarize`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ q, k: cfg.k }),
        signal: sumAbort.signal,
      });
      const d = await r.json();
      if (d && d.ok) renderSummary(d.summary || '', d.source, q);
    } catch (e) {
      if (e && e.name === 'AbortError') return;
    }
  }

  function onInput() {
    const q = query();
    lastQuery = q;
    clearTimeout(listTimer);
    clearTimeout(sumTimer);
    if (sumAbort) { sumAbort.abort(); sumAbort = null; }
    if (q.length < cfg.minChars) { if (listAbort) listAbort.abort(); clear(); return; }
    listTimer = setTimeout(() => runSuggest(q), cfg.debounceMs);
    if (cfg.summarize) sumTimer = setTimeout(() => runSummarize(q), cfg.summarizeIdleMs);
  }

  fields.forEach((f) => f.addEventListener('input', onInput));

  return {
    refresh: onInput,
    detach() {
      clearTimeout(listTimer);
      clearTimeout(sumTimer);
      if (listAbort) listAbort.abort();
      if (sumAbort) sumAbort.abort();
      fields.forEach((f) => f.removeEventListener('input', onInput));
      if (owned && host.parentNode) host.parentNode.removeChild(host);
      else clear();
    },
  };
}

/**
 * The one-liner for the form rollout (blg-96e7fa9cec76): give it the form's field
 * selectors (and optionally a target container) and it wires the cheap always-on
 * retrieval list with the gated summarize OFF — the default posture for every form.
 *
 *   attachRagToForm(['#xr-name', '#xr-goal', '#xr-tasks']);
 *   attachRagToForm(['#tmTitle'], { target: '#tmRag' });
 *
 * Anything `attachRagList` accepts can be overridden via `opts` (a form that has
 * earned the model summary passes `{ summarize: true }`). Returns the same control
 * object (`refresh` / `detach`); missing fields degrade to a no-op, so calling it
 * on a form that is not in the DOM yet is safe.
 */
export function attachRagToForm(fields, opts = {}) {
  return attachRagList({
    fields: Array.isArray(fields) ? fields : [fields],
    summarize: false,
    ...opts,
  });
}
