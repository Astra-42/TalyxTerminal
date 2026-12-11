"""The Host's own shutdown: a WebSocket that is already closing must not abort it, and a healthy one is asked once.

The 19:02 quit timeout came from here: uvicorn asks every open WebSocket to send a 1012 close frame, ``websockets``
refuses when the peer had already started closing, and the exception aborted the rest of uvicorn's shutdown, so the
Host never exited and the desktop waited out its 90 s.

The peer's state is modelled the way the real protocol behaves: sending the close frame moves it to CLOSING and the
connection only leaves uvicorn's set on a later tick (``connection_lost``), which is why a healthy connection must be
asked exactly once - asking twice in the same tick raises the same ``InvalidState``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
from websockets.exceptions import InvalidState

from host import server as host_server


class PeerWebSocket(WebSocketsSansIOProtocol):
    """One WebSocket connection, with a peer that did or did not start closing first."""

    def __init__(self, connections, events, state="OPEN"):
        self.connections = connections
        self.events = events
        self.conn = SimpleNamespace(state=SimpleNamespace(name=state))
        self.close_sent = False
        self.transport = SimpleNamespace(close=lambda: events.append("ws.transport.close"))

    def shutdown(self):
        if self.close_sent:                      # uvicorn's own short circuit
            self.events.append("ws.short-circuit")
            self.connections.discard(self)
            return
        if self.conn.state.name != "OPEN":       # websockets refuses a close frame on a closing connection
            raise InvalidState("connection is closing")
        self.events.append("ws.shutdown")
        self.conn.state.name = "CLOSING"
        self.transport.close()
        # connection_lost arrives on a later loop tick; the connection only leaves uvicorn's set then.
        asyncio.get_running_loop().call_later(0.05, self.connections.discard, self)


def build_server(connections, events, lifespan_shutdown):
    """A HostServer instance with only the parts uvicorn's own shutdown touches."""
    server = object.__new__(host_server.HostServer)
    server.requests = SimpleNamespace(stop=lambda: events.append("requests.stop"))
    server.servers = []
    server.force_exit = False
    server.server_state = SimpleNamespace(connections=connections, tasks=set())
    server.config = SimpleNamespace(timeout_graceful_shutdown=getattr(host_server, "GRACEFUL_SHUTDOWN_SECONDS", 5.0))
    server.lifespan = SimpleNamespace(shutdown=lifespan_shutdown)
    return server


def run_shutdown(connections, events):
    async def lifespan_shutdown():
        events.append("lifespan.shutdown")

    async def scenario():
        await build_server(connections, events, lifespan_shutdown).shutdown([])

    asyncio.run(scenario())


def test_a_websocket_that_is_already_closing_does_not_abort_the_host_shutdown():
    events: list[str] = []
    connections: set = set()
    closing = PeerWebSocket(connections, events, state="CLOSING")
    connections.add(closing)

    run_shutdown(connections, events)

    assert events[0] == "requests.stop"
    assert "ws.transport.close" in events, "the already-closing connection was not finished directly"
    assert events[-1] == "lifespan.shutdown", "uvicorn's shutdown did not run to completion"
    assert connections == set()


def test_a_healthy_websocket_is_asked_to_close_exactly_once():
    """Asking it twice in one tick is how the fix would create the very InvalidState it prevents."""
    events: list[str] = []
    connections: set = set()
    connections.add(PeerWebSocket(connections, events))

    run_shutdown(connections, events)

    assert events.count("ws.shutdown") == 1, events
    assert "ws.transport.close" in events
    assert events[-1] == "lifespan.shutdown"
    assert connections == set()


def test_a_closing_and_a_healthy_websocket_together():
    events: list[str] = []
    connections: set = set()
    connections.update({PeerWebSocket(connections, events, state="CLOSING"), PeerWebSocket(connections, events)})

    run_shutdown(connections, events)

    assert events.count("ws.shutdown") == 1
    assert events[-1] == "lifespan.shutdown"
    assert connections == set()


def test_the_host_graceful_shutdown_is_bounded():
    """A connection that will not finish must not keep the Host alive forever after the desktop asked it to stop."""
    options = host_server.server_options(0)
    assert options["timeout_graceful_shutdown"] == host_server.GRACEFUL_SHUTDOWN_SECONDS
    assert 0 < host_server.GRACEFUL_SHUTDOWN_SECONDS < 90, "it has to fit inside the desktop's own Host wait"