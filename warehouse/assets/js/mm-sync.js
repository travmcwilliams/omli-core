/* Live board sync: upgrades the SSE flash events into real op-sync.

   How it works: after every render (and on drag-end / text blur) the host
   calls poke(); this module diffs the board against the last-published
   snapshot and POSTs the changed nodes/edges + deletions as one batched op
   to /api/mindmap/op, which fans it out over the existing SSE stream. Peers
   apply incoming ops through host-provided primitives. Conflict policy is
   last-writer-wins per node, write order = arrival order at the single
   server; a node the local user is actively dragging or editing is never
   overwritten mid-gesture.

   Durable truth is unchanged: Save still runs the diff -> attribution ->
   snapshot pipeline. This is only the low-latency path between saves. */

const DEBOUNCE_MS = 250;

const rand = () => Math.random().toString(36).slice(2, 10);

export function createSync(ctx){
  // ctx: {mapId:()=>string, nodes:()=>[], edges:()=>[],
  //       upsertNode(n), removeNodes(ids), upsertEdge(e), removeEdges(ids),
  //       isBusy(id)=>bool, render(), flash(id)}
  const clientId = 'c-' + rand();
  let lastSent = new Map();      // 'n:'+id / 'e:'+id -> serialized state
  let lastMapId = null;
  let timer = null;
  let enabled = true;

  const clean = o => {
    const c = { ...o };
    Object.keys(c).forEach(k => { if (k[0] === '_') delete c[k]; });
    return c;
  };

  /* record current board state WITHOUT publishing — used when a board loads
     or the map id changes, so a load never broadcasts the whole board (or
     phantom deletes of the previous board's ids) */
  function prime(){
    lastMapId = ctx.mapId();
    lastSent = new Map();
    for (const n of ctx.nodes()) lastSent.set('n:' + n.id, JSON.stringify(clean(n)));
    for (const e of ctx.edges()) lastSent.set('e:' + e.id, JSON.stringify(clean(e)));
  }

  function diff(){
    const batch = [];
    const seen = new Set();
    for (const n of ctx.nodes()){
      const k = 'n:' + n.id, j = JSON.stringify(clean(n));
      seen.add(k);
      if (lastSent.get(k) !== j){ batch.push({ kind: 'node', node: clean(n) }); lastSent.set(k, j); }
    }
    for (const e of ctx.edges()){
      const k = 'e:' + e.id, j = JSON.stringify(clean(e));
      seen.add(k);
      if (lastSent.get(k) !== j){ batch.push({ kind: 'edge', edge: clean(e) }); lastSent.set(k, j); }
    }
    const goneN = [], goneE = [];
    for (const k of [...lastSent.keys()]){
      if (seen.has(k)) continue;
      (k[0] === 'n' ? goneN : goneE).push(k.slice(2));
      lastSent.delete(k);
    }
    if (goneN.length) batch.push({ kind: 'delete-nodes', ids: goneN });
    if (goneE.length) batch.push({ kind: 'delete-edges', ids: goneE });
    return batch;
  }

  async function publish(){
    if (!enabled) return;
    if (ctx.mapId() !== lastMapId){ prime(); return; }   // board switched — resync silently
    const batch = diff();
    if (!batch.length) return;
    try {
      await fetch('/api/mindmap/op', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ map_id: ctx.mapId(), client: clientId, op: { batch } }),
      });
    } catch (_) {}   // offline is fine — Save remains the durable path
  }

  /* debounced entry point the host calls after any potential mutation */
  function poke(){
    clearTimeout(timer);
    timer = setTimeout(publish, DEBOUNCE_MS);
  }

  /* apply a peer's op; returns the ids that changed (for flashing) */
  function applyRemote(rec){
    if (!rec || !rec.live_op || rec.client === clientId) return [];
    if (rec.map_id && rec.map_id !== ctx.mapId()) return [];
    const changed = [];
    for (const op of (rec.live_op.batch || [])){
      if (op.kind === 'node' && op.node && op.node.id){
        if (ctx.isBusy && ctx.isBusy(op.node.id)) continue;   // mid-gesture: local wins
        ctx.upsertNode(op.node);
        lastSent.set('n:' + op.node.id, JSON.stringify(clean(op.node)));  // don't echo
        changed.push(op.node.id);
      } else if (op.kind === 'edge' && op.edge && op.edge.id){
        ctx.upsertEdge(op.edge);
        lastSent.set('e:' + op.edge.id, JSON.stringify(clean(op.edge)));
        changed.push(op.edge.id);
      } else if (op.kind === 'delete-nodes' && Array.isArray(op.ids)){
        ctx.removeNodes(op.ids);
        op.ids.forEach(id => lastSent.delete('n:' + id));
        changed.push(...op.ids);
      } else if (op.kind === 'delete-edges' && Array.isArray(op.ids)){
        ctx.removeEdges(op.ids);
        op.ids.forEach(id => lastSent.delete('e:' + id));
      }
    }
    if (changed.length){
      ctx.render();
      if (ctx.flash) changed.forEach(id => ctx.flash(id));
    }
    return changed;
  }

  return {
    clientId, poke, prime, applyRemote,
    setEnabled(v){ enabled = !!v; },
  };
}
