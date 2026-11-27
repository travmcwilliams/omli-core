/**
 * Floating suggestion box — file a backlog item about the page you're looking at.
 * Zero deps; injects its own CSS once (class prefix sg-). One box per page.
 *
 * It writes nothing itself: it POSTs to /api/intake/stage, the same durable path the
 * dump board uses. That writes the immutable CanonicalInput root first, then routes the
 * item into the project's backlog as `clarifying`/`ready`. Nothing here reaches a
 * plan-of-record roadmap — promotion stays the existing human-approved step.
 *
 * The priority vocabulary is NOT hardcoded here: it is read from the clarify checklist
 * pack (packs/backlog_intake.yaml) via /api/backlog. If the pack has no such question,
 * the control simply doesn't render.
 */

import { makeDraggable } from './drag.js';

const CSS_ID = 'sg-suggest-css';
const POS_KEY = 'omli.suggestBtn.pos';
const POOL = 'proposed-change';   // a backlog pool (packs/intake_pools.yaml); other pools are dropped
const SLOP = 4;                   // px of travel before a press counts as a drag, not a click

const STYLE = `
.sg-fab{position:fixed;right:18px;bottom:96px;z-index:2147482000;display:flex;align-items:center;justify-content:center;
  width:46px;height:46px;padding:0;border-radius:50%;border:1px solid var(--line,#243245);background:#0d1421f2;
  color:var(--ink,#e7edf5);cursor:grab;box-shadow:0 6px 18px #000a;user-select:none;touch-action:none}
.sg-fab svg{display:block;width:22px;height:22px;pointer-events:none}
.sg-fab:hover{border-color:#3d5a80}
.sg-fab.dragging{cursor:grabbing;opacity:.85}
.sg-fab.on{border-color:#4d8fd6;box-shadow:0 0 0 1px #4d8fd655,0 6px 18px #000a}
.sg-panel{position:fixed;right:18px;bottom:150px;z-index:2147482001;width:352px;max-width:calc(100vw - 24px);
  display:none;background:#0a0e16f7;border:1px solid var(--line,#243245);border-radius:12px;
  box-shadow:0 14px 40px #000c;color:var(--ink,#e7edf5);
  font:13px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.sg-panel.sg-open{display:block}
.sg-hd{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;
  border-bottom:1px solid var(--line,#243245)}
.sg-hd b{font-size:13px}
.sg-x{background:none;border:0;color:var(--dim,#8aa0bd);cursor:pointer;font-size:16px;line-height:1;padding:2px 4px}
.sg-x:hover{color:var(--ink,#e7edf5)}
.sg-bd{padding:11px 12px;display:flex;flex-direction:column;gap:9px}
.sg-ctx{font-size:11.5px;color:var(--dim,#8aa0bd);background:#121a28;border:1px solid var(--line,#243245);
  border-radius:7px;padding:6px 8px;word-break:break-word}
.sg-ctx code{color:#9fc6f0;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px}
.sg-l{display:block;font-size:11.5px;color:var(--dim,#8aa0bd);margin-bottom:3px}
.sg-panel textarea,.sg-panel input[type=text],.sg-panel select{width:100%;box-sizing:border-box;
  background:#121a28;color:var(--ink,#e7edf5);border:1px solid var(--line,#243245);border-radius:7px;
  padding:7px 8px;font:inherit;font-size:12.5px}
.sg-panel textarea{resize:vertical;min-height:74px}
.sg-panel textarea:focus,.sg-panel input:focus,.sg-panel select:focus{outline:none;border-color:#4d8fd6}
.sg-chk{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--dim,#8aa0bd);cursor:pointer}
.sg-chk input{accent-color:#4d8fd6}
.sg-ft{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;
  border-top:1px solid var(--line,#243245)}
.sg-send{background:#1d4f86;border:1px solid #4d8fd6;color:#eaf3ff;border-radius:7px;padding:6px 13px;
  font:600 12.5px system-ui,-apple-system,Segoe UI,Roboto,sans-serif;cursor:pointer}
.sg-send:hover:not(:disabled){background:#2660a3}
.sg-send:disabled{opacity:.5;cursor:default}
.sg-msg{font-size:11.5px;color:var(--dim,#8aa0bd);flex:1;min-width:0}
.sg-msg.sg-ok{color:#6cc78a}
.sg-msg.sg-err{color:#e2777a}
.sg-msg a{color:#9fc6f0}
.sg-drop{border:1px dashed var(--line,#243245);border-radius:8px;padding:9px 10px;text-align:center;
  font-size:11.5px;color:var(--dim,#8aa0bd);cursor:pointer;background:#0f1826;transition:border-color .12s,color .12s}
.sg-drop:hover,.sg-drop.sg-over{border-color:#4d8fd6;color:var(--ink,#e7edf5)}
.sg-drop:focus{outline:none;border-color:#4d8fd6}
.sg-drop b{color:#9fc6f0;font-weight:600}
.sg-shots{display:flex;flex-wrap:wrap;gap:7px;margin-bottom:7px}
.sg-shots:empty{display:none;margin:0}
.sg-shot{position:relative;width:52px;height:52px;border-radius:7px;overflow:hidden;
  border:1px solid var(--line,#243245);background:#121a28}
.sg-shot img{width:100%;height:100%;object-fit:cover;display:block}
.sg-shot.sg-pending{opacity:.55}
.sg-shot.sg-bad{border-color:#e2777a}
.sg-shot-x{position:absolute;top:1px;right:1px;width:16px;height:16px;line-height:13px;
  border:0;border-radius:5px;background:#0a0e16cc;color:#e7edf5;font-size:11px;cursor:pointer;padding:0}
.sg-shot-x:hover{background:#c0444a}
.sg-spin{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
  font-size:11px;color:#9fc6f0;pointer-events:none}
`.trim();

let _mounted = null;

function injectCss() {
  if (document.getElementById(CSS_ID)) return;
  const s = document.createElement('style');
  s.id = CSS_ID;
  s.textContent = STYLE;
  document.head.appendChild(s);
}

/** Where the reader is right now. The scroll-spy keeps location.hash on the live
 *  section, so the hash IS the "part of the page" — no DOM guessing needed. */
function capture(project, sectionOf) {
  const section = (sectionOf ? sectionOf() : (location.hash || '').slice(1)) || '';
  return {
    project,
    section,
    where: location.pathname + location.search + (section ? '#' + section : ''),
    title: document.title || '',
  };
}

/** Pull the clarify checklist (pack data) so the enum controls mirror the pack. */
function loadQuestions(api) {
  return fetch(api + '/api/backlog')
    .then(r => (r.ok ? r.json() : null))
    .then(j => (j && j.checklist && j.checklist.questions) || [])
    .catch(() => []);
}

/**
 * Mount the floating suggestion box.
 * @param {object} o
 * @param {string|function} o.project  project id (or a getter) the item is filed against
 * @param {function} [o.sectionOf]     returns the current page section; defaults to location.hash
 * @param {string}   [o.api]           API origin; defaults to location.origin
 * @param {function} [o.onFiled]       called with the server result after a successful file
 * @returns {{open:function,destroy:function}|null} null when no project is resolvable
 */
export function mountSuggestBox(o) {
  const opts = o || {};
  const projectOf = typeof opts.project === 'function' ? opts.project : () => opts.project || '';
  if (!projectOf()) return null;             // nothing to file against — don't render a dead button
  if (_mounted) return _mounted;             // singleton per page
  const api = opts.api || location.origin;
  injectCss();

  const fab = document.createElement('button');
  fab.className = 'sg-fab';
  fab.type = 'button';
  fab.id = 'sg-fab';
  fab.title = 'Suggest an improvement for this page (drag to move)';
  fab.setAttribute('aria-label', 'Suggest an improvement for this page');
  // A suggestion box: a note dropping into the slotted box lid. Strokes use currentColor,
  // so the icon inherits the FAB's --ink and stays legible in either theme.
  fab.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"
    stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <rect x="3.25" y="10" width="17.5" height="10.25" rx="1.8"/>
    <path d="M8.5 10V9.1a1.1 1.1 0 0 1 1.1-1.1h4.8a1.1 1.1 0 0 1 1.1 1.1V10"/>
    <path d="M10 8V4.6a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1V8"/>
    <line x1="11" y1="5.4" x2="13" y2="5.4"/><line x1="11" y1="6.6" x2="13" y2="6.6"/>
  </svg>`;

  const panel = document.createElement('div');
  panel.className = 'sg-panel';
  panel.setAttribute('role', 'dialog');
  panel.setAttribute('aria-label', 'File a suggestion');
  panel.innerHTML = `
    <div class="sg-hd"><b>💡 Suggest an improvement</b>
      <button class="sg-x" type="button" aria-label="Close">✕</button></div>
    <div class="sg-bd">
      <div class="sg-ctx" id="sg-ctx"></div>
      <div>
        <label class="sg-l" for="sg-text">What did you spot?</label>
        <textarea id="sg-text" placeholder="Describe it while it's fresh…"></textarea>
      </div>
      <div>
        <label class="sg-l" for="sg-goal">What does done look like? <span style="opacity:.7">(optional)</span></label>
        <input id="sg-goal" type="text" placeholder="Leave blank to finish later on /backlog">
      </div>
      <div>
        <label class="sg-l">Screenshots <span style="opacity:.7">(optional)</span></label>
        <div class="sg-shots" id="sg-shots"></div>
        <div class="sg-drop" id="sg-drop" tabindex="0" role="button"
             aria-label="Add a screenshot — paste, drop, or click to choose an image">
          <b>Paste</b>, drop, or click to add a picture
          <input type="file" id="sg-file" accept="image/*" multiple hidden>
        </div>
      </div>
      <div id="sg-prio-wrap" style="display:none">
        <label class="sg-l" for="sg-prio">Priority</label>
        <select id="sg-prio"></select>
      </div>
      <label class="sg-chk" id="sg-narrow-wrap" style="display:none">
        <input type="checkbox" id="sg-narrow">
        <span>Scope it to this section only</span>
      </label>
    </div>
    <div class="sg-ft"><span class="sg-msg" id="sg-msg"></span>
      <button class="sg-send" type="button" id="sg-send">File it</button></div>`;

  document.body.appendChild(fab);
  document.body.appendChild(panel);

  const $ = id => panel.querySelector('#' + id);
  const textEl = $('sg-text'), goalEl = $('sg-goal'), prioEl = $('sg-prio');
  const narrowEl = $('sg-narrow'), msgEl = $('sg-msg'), sendEl = $('sg-send');
  const dropEl = $('sg-drop'), fileEl = $('sg-file'), shotsEl = $('sg-shots');
  let questions = [];
  let shots = [];      // {key, ref, name, el} — one per pasted/dropped picture
  let shotSeq = 0;

  const say = (m, cls) => { msgEl.className = 'sg-msg' + (cls ? ' sg-' + cls : ''); msgEl.textContent = m; };

  function refreshCtx() {
    const c = capture(projectOf(), opts.sectionOf);
    $('sg-ctx').innerHTML = `Filing against <code>${esc(c.project)}</code>` +
      (c.section ? ` · section <code>${esc(c.section)}</code>` : '') +
      `<br>from <code>${esc(c.where)}</code>`;
    const w = panel.querySelector('#sg-narrow-wrap');
    w.style.display = c.section ? 'flex' : 'none';
    if (!c.section) narrowEl.checked = false;
    return c;
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, ch =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
  }

  // --- screenshots: paste/drop/pick -> upload to var/suggest/ -> carry the ref up ---------
  const dataUrlOf = file => new Promise((res, rej) => {
    const r = new FileReader();
    r.onload = () => res(String(r.result || ''));
    r.onerror = () => rej(r.error || new Error('read failed'));
    r.readAsDataURL(file);
  });

  function removeShot(key) {
    const i = shots.findIndex(s => s.key === key);
    if (i < 0) return;
    if (shots[i].el) shots[i].el.remove();
    shots.splice(i, 1);
  }

  // Persist one image immediately (persistence-before-emission): the box files only refs.
  async function addImage(file) {
    if (!file || !/^image\//.test(file.type || '')) return;
    const key = ++shotSeq;
    let url;
    try { url = await dataUrlOf(file); } catch { return; }
    const el = document.createElement('div');
    el.className = 'sg-shot sg-pending';
    el.innerHTML = `<img alt="${esc(file.name || 'screenshot')}" src="${url}">` +
      `<span class="sg-spin">…</span>` +
      `<button class="sg-shot-x" type="button" title="Remove" aria-label="Remove screenshot">✕</button>`;
    el.querySelector('.sg-shot-x').addEventListener('click', () => removeShot(key));
    shotsEl.appendChild(el);
    const rec = { key, ref: '', name: file.name || 'screenshot', el };
    shots.push(rec);
    say('Adding screenshot…');
    try {
      const r = await fetch(api + '/api/intake/attach', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename: file.name || '', mime: file.type || '', data: url }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) throw new Error((j && j.error) || 'upload failed');
      rec.ref = j.ref;
      el.classList.remove('sg-pending');
      const spin = el.querySelector('.sg-spin'); if (spin) spin.remove();
      say('');
    } catch (e) {
      el.classList.add('sg-bad');
      const spin = el.querySelector('.sg-spin'); if (spin) spin.textContent = '!';
      say('Screenshot: ' + (e && e.message ? e.message : 'failed'), 'err');
      setTimeout(() => removeShot(key), 1800);   // never let a dead ref get filed
    }
  }

  const addFiles = list => Array.from(list || []).forEach(addImage);

  function open(on) {
    const show = on === undefined ? !panel.classList.contains('sg-open') : on;
    panel.classList.toggle('sg-open', show);
    fab.classList.toggle('on', show);
    fab.setAttribute('aria-expanded', String(show));
    if (show) { refreshCtx(); say(''); textEl.focus(); }
  }

  // Render the priority control from the pack — never from a constant in this file.
  loadQuestions(api).then(qs => {
    questions = qs;
    const prio = qs.find(q => q.field === 'priority' && q.kind === 'enum');
    if (!prio || !prio.options.length) return;
    const lbl = panel.querySelector('label[for="sg-prio"]');
    if (prio.prompt) lbl.firstChild.textContent = prio.prompt + ' ';
    prioEl.innerHTML = prio.options.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
    // Default to the middle of the scale when there is one, else the first option.
    prioEl.selectedIndex = prio.options.length === 3 ? 1 : 0;
    panel.querySelector('#sg-prio-wrap').style.display = '';
  });

  function file() {
    const comment = textEl.value.trim();
    if (!comment) { say('Say what you spotted first.', 'err'); textEl.focus(); return; }
    if (shots.some(s => !s.ref)) { say('A screenshot is still uploading — one moment…'); return; }
    const c = refreshCtx();
    const answers = { scope_level: 'project' };
    if (narrowEl.checked && c.section) { answers.scope_level = 'subproject'; answers.scope_sub = c.section; }
    if (goalEl.value.trim()) answers.goal = goalEl.value.trim();
    if (prioEl.value && questions.some(q => q.field === 'priority')) answers.priority = prioEl.value;

    // The page context rides in `text` as provenance — the item's dedup key is a hash of
    // (pool, text), so the same remark filed from two places stays two distinct items.
    const item = {
      pool: POOL,
      project: c.project,
      label: comment.split('\n')[0].slice(0, 80),
      text: `${comment}\n\nSpotted on: ${c.where}${c.title ? ` (${c.title})` : ''}`,
      tags: ['suggestion', 'ui'],
      // durable refs (var/suggest/…) to the pasted pictures; the blob is already persisted
      attachments: shots.map(s => s.ref).filter(Boolean),
      answers,
    };

    sendEl.disabled = true;
    say('Filing…');
    fetch(api + '/api/intake/stage', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items: [item] }),
    })
      .then(r => r.json().then(j => ({ ok: r.ok, j })))
      .then(({ ok, j }) => {
        if (!ok || !j.ok) throw new Error((j && j.error) || 'stage failed');
        if (!j.staged && j.deduped) { say('Already filed — that exact note is in the backlog.', 'ok'); return; }
        const b = j.backlog || {};
        const ready = (b.ready || 0) > 0;
        msgEl.className = 'sg-msg sg-ok';
        msgEl.innerHTML = (ready ? 'Filed and ready. ' : 'Filed — needs a goal. ') +
          `<a href="/backlog?project=${encodeURIComponent(c.project)}">Open backlog</a>`;
        textEl.value = ''; goalEl.value = '';
        shots.slice().forEach(s => removeShot(s.key));   // filed — start the next one clean
        if (typeof opts.onFiled === 'function') { try { opts.onFiled(j); } catch (e) { /* host's problem */ } }
      })
      .catch(e => say('Could not file it: ' + (e && e.message ? e.message : 'error'), 'err'))
      .finally(() => { sendEl.disabled = false; });
  }

  fab.addEventListener('click', () => open());
  panel.querySelector('.sg-x').addEventListener('click', () => open(false));
  sendEl.addEventListener('click', file);
  // Ctrl/Cmd+Enter files from the textarea; Esc closes.
  panel.addEventListener('keydown', e => {
    if (e.key === 'Escape') { open(false); fab.focus(); }
    else if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) file();
  });

  // Screenshot inputs: click/keyboard to pick, drag-drop onto the zone, paste anywhere in
  // the open panel. Paste only claims image items, so text paste into the textarea is intact.
  dropEl.addEventListener('click', () => fileEl.click());
  dropEl.addEventListener('keydown', e => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileEl.click(); }
  });
  fileEl.addEventListener('change', () => { addFiles(fileEl.files); fileEl.value = ''; });
  ['dragenter', 'dragover'].forEach(ev => dropEl.addEventListener(ev, e => {
    e.preventDefault(); dropEl.classList.add('sg-over');
  }));
  ['dragleave', 'drop'].forEach(ev => dropEl.addEventListener(ev, e => {
    e.preventDefault(); dropEl.classList.remove('sg-over');
  }));
  dropEl.addEventListener('drop', e => { if (e.dataTransfer) addFiles(e.dataTransfer.files); });
  panel.addEventListener('paste', e => {
    const imgs = [];
    for (const it of (e.clipboardData && e.clipboardData.items) || []) {
      if (it.kind === 'file' && /^image\//.test(it.type)) { const f = it.getAsFile(); if (f) imgs.push(f); }
    }
    if (imgs.length) { e.preventDefault(); imgs.forEach(addImage); }
  });
  const onHash = () => { if (panel.classList.contains('sg-open')) refreshCtx(); };
  addEventListener('hashchange', onHash);
  const dragger = makeDraggable(fab, { slop: SLOP, storageKey: POS_KEY });

  _mounted = {
    open,
    destroy() {
      dragger.destroy();
      removeEventListener('hashchange', onHash);
      fab.remove(); panel.remove(); _mounted = null;
    },
  };
  return _mounted;
}

/**
 * Zero-config mount used by every page's uniform bootstrap snippet.
 * Resolves the project it files against, in order:
 *   1. window.SUGGEST_PROJECT — string or getter (a page that knows its project sets this)
 *   2. the ?project= query param (unambiguous; other id params like ?id/?pid are page-specific)
 *   3. 'omli' — the default hub surface, correct for every generic tool page
 * Section defaults to the live location.hash; a page can pin one via window.SUGGEST_SECTION.
 * @param {object} [o] forwarded to mountSuggestBox (api/onFiled overrides, etc.)
 */
export function autoMount(o) {
  const opts = o || {};
  const resolveProject = () => {
    const w = window.SUGGEST_PROJECT;
    const fromWin = typeof w === 'function' ? w() : w;
    if (fromWin) return String(fromWin);
    const q = new URLSearchParams(location.search).get('project');
    return q || 'omli';
  };
  const sec = window.SUGGEST_SECTION;
  const sectionOf = opts.sectionOf ||
    (sec != null ? (typeof sec === 'function' ? sec : () => sec) : undefined);
  return mountSuggestBox({ ...opts, project: resolveProject, sectionOf });
}
