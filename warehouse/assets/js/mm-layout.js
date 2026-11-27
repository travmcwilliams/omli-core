/* Tree layout for roadmap-mode boards.

   Reads the parent/child structure that roadmap boards persist on
   `meta.roadmap` ({parent, order, detail, collapsed, source}) and falls back
   to `elaboration` edges (source -> target = parent -> child) so any board
   with elaboration structure can be tidied into a horizontal tree.
   Pure functions over {nodes, edges} — no DOM, no fetch. */

export const TREE = { COL_W: 280, ROW_H: 130, ORIGIN_X: 90, ORIGIN_Y: 90 };

/* Build the tree relation. meta.roadmap.parent wins; elaboration edges fill
   the gaps. Returns {byId, parent, children, members, roots} where members is
   every node participating in the tree (stray notes/shapes stay untouched). */
export function buildTree(nodes, edges){
  const byId = new Map(nodes.map(n => [n.id, n]));
  const parent = new Map();
  nodes.forEach(n => {
    const rm = n.meta && n.meta.roadmap;
    if (rm && rm.parent && byId.has(rm.parent) && rm.parent !== n.id)
      parent.set(n.id, rm.parent);
  });
  edges.forEach(e => {
    if (e.relation !== 'elaboration') return;
    if (parent.has(e.target)) return;
    if (!byId.has(e.source) || !byId.has(e.target) || e.source === e.target) return;
    parent.set(e.target, e.source);
  });
  // break accidental cycles: walking up from any node must terminate
  parent.forEach((_, id) => {
    const seen = new Set([id]);
    let cur = id;
    while (parent.has(cur)){
      cur = parent.get(cur);
      if (seen.has(cur)){ parent.delete(id); break; }
      seen.add(cur);
    }
  });
  const children = new Map();
  parent.forEach((p, c) => {
    if (!children.has(p)) children.set(p, []);
    children.get(p).push(c);
  });
  const ord = id => {
    const n = byId.get(id);
    const rm = n && n.meta && n.meta.roadmap;
    return (rm && typeof rm.order === 'number') ? rm.order : ((n && n.y) || 0);
  };
  children.forEach(list => list.sort((a, b) => ord(a) - ord(b)));
  const members = new Set([...parent.keys(), ...children.keys()]);
  const roots = [...members].filter(id => !parent.has(id))
    .sort((a, b) => ((byId.get(a) || {}).y || 0) - ((byId.get(b) || {}).y || 0));
  return { byId, parent, children, members, roots };
}

/* Tidy horizontal layout (leaves stack in rows, parents center on children).
   Branches with meta.roadmap.collapsed keep their subtree in `hidden`.
   Returns {pos: Map(id -> {x,y} relative), hidden: Set(id), tree}. */
export function treePositions(nodes, edges, opts = {}){
  const t = buildTree(nodes, edges);
  const colW = opts.colW || TREE.COL_W, rowH = opts.rowH || TREE.ROW_H;
  const pos = new Map(), hidden = new Set();
  let row = 0;
  const isCollapsed = id => {
    const n = t.byId.get(id);
    const rm = n && n.meta && n.meta.roadmap;
    return !!(rm && rm.collapsed);
  };
  const hideSub = id => (t.children.get(id) || []).forEach(c => { hidden.add(c); hideSub(c); });
  function place(id, depth){
    const kids = isCollapsed(id) ? [] : (t.children.get(id) || []);
    if (isCollapsed(id)) hideSub(id);
    if (!kids.length){ pos.set(id, { x: depth * colW, y: row * rowH }); row++; return; }
    kids.forEach(k => place(k, depth + 1));
    const ys = kids.map(k => pos.get(k).y);
    pos.set(id, { x: depth * colW, y: (Math.min(...ys) + Math.max(...ys)) / 2 });
  }
  t.roots.forEach(r => { place(r, 0); row++; });   // blank row between components
  return { pos, hidden, tree: t };
}

/* Mutate node x/y in place and set/clear the transient `_hidden` flag the
   canvas renderer respects. Nodes outside the tree are left where they are. */
export function applyTreeLayout(nodes, edges, opts = {}){
  const { pos, hidden, tree } = treePositions(nodes, edges, opts);
  const ox = opts.originX ?? TREE.ORIGIN_X, oy = opts.originY ?? TREE.ORIGIN_Y;
  nodes.forEach(n => {
    delete n._hidden;
    const p = pos.get(n.id);
    if (p){ n.x = ox + p.x; n.y = oy + p.y; }
    if (hidden.has(n.id)) n._hidden = true;
  });
  return { count: pos.size, tree };
}
