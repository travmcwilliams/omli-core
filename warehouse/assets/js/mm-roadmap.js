/* Roadmap mode for the ideation canvas.

   The old standalone roadmap page (warehouse/roadmap.html) is now a layout
   mode of the mind-map canvas: the same nodes/edges arrays, with tree
   structure riding meta.roadmap and elaboration edges (identical persistence
   to the legacy page, so old roadmap-* boards load unchanged). The canvas
   hands this controller a small ctx of its primitives; everything roadmap-
   specific lives here. */

import { applyTreeLayout, buildTree } from '/assets/js/mm-layout.js';

const slug = s => String(s).toLowerCase().replace(/[^a-z0-9]+/g, '-')
  .replace(/^-+|-+$/g, '').slice(0, 48) || 'untitled';

const freshMeta = (parent, order, source) =>
  ({ parent: parent || '', order: order || 0, detail: '', collapsed: false, source: source || '' });

/* ctx contract (all provided by mindmap.html):
   nodes():[], edges():[], addNode(text,x,y,kind,glyph,icon,meta)->node,
   nodeById(id), uid(prefix), pushUndo(), render(), fit(), toast(msg),
   setMap({id,name}), select(node|null),
   think:{open(node,title), done(node), body(html), close()} */
export function createRoadmap(ctx){
  let active = false;

  const tree = () => buildTree(ctx.nodes(), ctx.edges());
  const meta = n => { n.meta = n.meta || {}; return n.meta.roadmap = n.meta.roadmap || freshMeta(); };

  function isRoadmapNode(n){
    if (!n) return false;
    if (n.meta && n.meta.roadmap) return true;
    return tree().members.has(n.id);
  }
  function hasTree(){ return tree().members.size > 0; }
  function rootOf(n){
    const t = tree();
    let id = n.id, guard = 0;
    while (t.parent.has(id) && guard++ < 500) id = t.parent.get(id);
    return ctx.nodeById(id) || n;
  }
  /* ancestor titles strictly between the goal and this node (what the
     expand API's `path` expects — same shape the legacy page sent) */
  function pathTo(n){
    const t = tree();
    const anc = [];
    let id = n.id, guard = 0;
    while (t.parent.has(id) && guard++ < 500){ id = t.parent.get(id); anc.push(id); }
    anc.pop();   // drop the goal itself
    return anc.reverse().map(i => (ctx.nodeById(i) || {}).text || '').filter(Boolean);
  }
  function layout(){
    const r = applyTreeLayout(ctx.nodes(), ctx.edges());
    ctx.render();
    return r;
  }

  /* titles the model must not duplicate: this node's existing children,
     its siblings, and every other branch already on the tree */
  function avoidList(n){
    const t = tree();
    const title = id => ((ctx.nodeById(id) || {}).text || '').trim();
    const out = new Set();
    (t.children.get(n.id) || []).forEach(id => out.add(title(id)));
    const parent = t.parent.get(n.id);
    if (parent) (t.children.get(parent) || []).forEach(id => { if (id !== n.id) out.add(title(id)); });
    t.members.forEach(id => { if (id !== n.id) out.add(title(id)); });
    out.delete('');
    return [...out].slice(0, 40);
  }

  async function expandBranch(n, { seed = false } = {}){
    if (!n || n._expanding) return;
    n._expanding = true;
    const root = rootOf(n), isRoot = root.id === n.id;
    ctx.think.open(n, seed ? 'Seeding roadmap' : 'Expanding branch');
    let j = null;
    try {
      const r = await fetch('/api/mindmap/roadmap/expand', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ goal: root.text, text: n.text,
          path: isRoot ? [] : pathTo(n), n: isRoot ? 5 : 4,
          avoid: avoidList(n) }),
      });
      j = await r.json();
    } catch (_) {}
    n._expanding = false;
    ctx.think.done(n);
    if (!j || !j.ok){
      ctx.think.body('<div class="tsummary">Branch expansion failed'
        + (j && j.error ? ': ' + j.error : '') + '</div>');
      return;
    }
    ctx.pushUndo();
    const m = meta(n);
    if (j.detail) m.detail = j.detail;
    m.source = j.source || ''; m.collapsed = false;
    const existing = (tree().children.get(n.id) || []).length;
    (j.children || []).forEach((c, i) => {
      const child = ctx.addNode(c.text, n.x + 280, n.y + i * 60, 'generated',
        c.glyph || 'task', c.icon || null,
        { roadmap: freshMeta(n.id, existing + i, j.source) });
      ctx.edges().push({ id: ctx.uid('e'), source: n.id, target: child.id,
        relation: 'elaboration', label: '' });
    });
    layout();
    if (seed) ctx.fit();
    ctx.think.close();
    ctx.toast(j.source === 'model' ? 'Expanded via local model'
      : 'Model offline — deterministic expansion');
  }

  async function seedGoal(text){
    ctx.pushUndo();
    const goal = ctx.addNode(text, 120, 220, 'idea', 'goal', null,
      { roadmap: freshMeta('', 0, '') });
    ctx.setMap({ id: 'roadmap-' + slug(text), name: text.slice(0, 60) });
    await expandBranch(goal, { seed: true });
    return goal;
  }

  function addChild(n){
    ctx.pushUndo();
    const order = (tree().children.get(n.id) || []).length;
    const child = ctx.addNode('new step', n.x + 280, n.y, 'idea', 'task', null,
      { roadmap: freshMeta(n.id, order, '') });
    ctx.edges().push({ id: ctx.uid('e'), source: n.id, target: child.id,
      relation: 'elaboration', label: '' });
    meta(n).collapsed = false;
    layout();
    return child;
  }

  function toggleCollapse(n){
    const m = meta(n);
    m.collapsed = !m.collapsed;
    layout();
    ctx.toast(m.collapsed ? 'Branch collapsed' : 'Branch expanded');
  }

  return {
    get active(){ return active; },
    set active(v){ active = !!v; },
    isRoadmapNode, hasTree, rootOf, pathTo, layout,
    expandBranch, seedGoal, addChild, toggleCollapse, slug,
  };
}
