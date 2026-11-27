"""Forward a bridge run's EventBus emissions to the live Mind (cross-process).

The bridge runs in its own process, so its in-process EventBus can't reach the browser
directly. Like activity beacons, this bridges the gap over HTTP: each pipeline event
(pre_gate, routed, model_call, post_gate, wrote, shipped, blocked_*) is POSTed to the viz
server, which rebroadcasts it on /api/events/stream so the Mind's core agent nodes animate
on REAL traffic — not a simulated pass.

Fire-and-forget (Primitive 5: projects/tools stay autonomous and only *announce*): if the
server is down the POST is swallowed and the bridge run is completely unaffected.

    from omli.viz.forward import forwarding_bus
    outs = process_pending(bus=forwarding_bus())
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Callable, Optional

from omli.events.bus import Event, EventBus

# Target the Mind on $OMLI_PORT (default 8077) so a non-default server (e.g. a second
# instance) still receives forwarded events. $OMLI_VIZ_EVENT_URL overrides the whole URL.
VIZ_EVENT_URL = os.environ.get(
    "OMLI_VIZ_EVENT_URL",
    f"http://127.0.0.1:{os.environ.get('OMLI_PORT', '8077')}/api/event",
)

Poster = Callable[[dict], None]


def _http_poster(url: str, timeout: float) -> Poster:
    def post(obj: dict) -> None:
        try:
            req = urllib.request.Request(
                url, data=json.dumps(obj).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            urllib.request.urlopen(req, timeout=timeout).read()
        except Exception:
            pass  # server down — the bridge run carries on regardless
    return post


class MindForwarder:
    """Subscribe to a bridge EventBus; stream onEvent-shaped events to the Mind.

    The pre-gate of each request carries its context (to / from / request-id); we latch
    that and stamp every following event of the run with it, so the GUI lights the right
    project nodes. The bridge never emits a `canonical_in`, so we synthesize one on the
    pre-gate to light the *requester* and count the task.
    """

    def __init__(self, poster: Optional[Poster] = None,
                 url: str = VIZ_EVENT_URL, timeout: float = 0.4) -> None:
        self._post = poster or _http_poster(url, timeout)
        self._project: Optional[str] = None      # served target (the request's `to`)
        self._requester: Optional[str] = None    # caller (the request's `from`)
        self._trace: Optional[str] = None         # request id

    def set_context(self, *, project=None, requester=None, trace=None,
                    announce=True) -> None:
        """Stamp the run context manually (used by callers whose events — e.g. the
        backlog Agent chain — don't carry to/from in the pre-gate). `announce` emits a
        canonical_in so the project node lights and the task is counted."""
        self._project = project
        self._requester = requester
        self._trace = trace
        if announce:
            self._send("canonical_in", {"requester": requester}, project=project)

    def __call__(self, e: Event) -> None:
        if e.name == "artifact_written":
            return  # the store's echo of `wrote` — noise the GUI already ignores
        payload = dict(e.payload)
        # A bridge pre-gate carries the request context (to/from); latch it. The backlog
        # Agent's pre-gate has no `to`, so it's left to set_context() instead.
        if e.name == "pre_gate" and payload.get("to"):
            self._project = payload.get("to") or self._project
            self._requester = payload.get("frm") or self._requester
            self._trace = payload.get("artifact") or self._trace
            self._send("canonical_in", {"requester": self._requester},
                       project=self._requester)
        self._send(e.name, payload)

    def _send(self, name: str, payload: dict, project: Optional[str] = None) -> None:
        self._post({
            "name": name,
            "project": project or self._project,
            "requester": self._requester,
            "trace": self._trace,
            "kind": payload.get("kind"),
            "model": payload.get("model") or payload.get("to_model"),
            "payload": payload,
        })


def forwarding_bus(poster: Optional[Poster] = None,
                   url: str = VIZ_EVENT_URL) -> EventBus:
    """An EventBus that streams everything emitted on it to the Mind."""
    bus = EventBus()
    bus.subscribe(MindForwarder(poster=poster, url=url))
    return bus
