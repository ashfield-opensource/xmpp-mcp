"""FastMCP server wiring for xmpp-mcp.

Builds the FastMCP app, manages the XMPP connection lifecycle in the server
lifespan, and registers every tool/resource module.

With channel mode on (``--channel`` / ``XMPP_CHANNEL=true``) the app also
declares the ``claude/channel`` capability and pushes inbound messages to
Claude Code — see :mod:`xmpp_mcp.channel`.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from fastmcp import FastMCP
from mcp.server.runner import serve_loop

from .channel import (
    CHANNEL_CAPABILITY, ChannelBridge, ChannelSessionMiddleware, SenderGate,
    channel_instructions,
)
from .config import Settings, adopt_env_prefix, load_settings
from .openfire_admin import OpenfireAdmin
from .tools import (
    CTX_CHANNEL, CTX_OPENFIRE, CTX_SETTINGS, CTX_XMPP,
    admin, agents, disco, mam, messaging, muc, presence, pubsub,
)
from .xmpp_client import XMPPClient

logger = logging.getLogger("xmpp_mcp")

_BASE_INSTRUCTIONS = (
    "Operate over XMPP: send/receive direct and MUC messages, manage "
    "presence and rosters, discover server features, and apply XEP-0258 "
    "security labels (Isode M-Link). When OPENFIRE_* is configured, the "
    "of_* tools administer an Openfire server over its REST API."
)


def _make_lifespan(
    settings: Settings,
) -> Callable[[FastMCP], AbstractAsyncContextManager[dict[str, Any]]]:
    @asynccontextmanager
    async def _lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        """Open the XMPP connection (and optional Openfire client) for the server's life."""
        xmpp = XMPPClient(settings)
        bridge: ChannelBridge | None = None
        if settings.xmpp_channel:
            # Register the listener before connecting so nothing that arrives
            # during login (e.g. offline messages) is missed; it waits in the
            # bridge queue until the MCP client has initialised.
            bridge = ChannelBridge(
                SenderGate(settings.channel_allow_patterns),
                max_pending=settings.xmpp_inbox_size,
                labelled=settings.xmpp_channel_label_sender,
            )
            xmpp.add_message_listener(bridge.submit)
            logger.info(
                "Channel mode on — pushing messages from %s",
                ", ".join(bridge.gate.patterns),
            )
        await xmpp.start()

        openfire = OpenfireAdmin(settings) if settings.openfire_enabled else None
        if openfire is None:
            logger.info("Openfire admin tools disabled (OPENFIRE_* not configured)")

        try:
            yield {
                CTX_XMPP: xmpp,
                CTX_SETTINGS: settings,
                CTX_OPENFIRE: openfire,
                CTX_CHANNEL: bridge,
            }
        finally:
            if bridge is not None:
                await bridge.aclose()
            await xmpp.stop()
            if openfire is not None:
                await openfire.aclose()

    return _lifespan


def create_server(**overrides: Any) -> FastMCP:
    """Construct the FastMCP app with all tools and resources registered.

    Settings are loaded here (environment / ``.env``, with ``overrides`` —
    e.g. from command-line flags — taking precedence) because channel mode
    changes what the server declares at ``initialize``: the
    ``claude/channel`` capability and channel-specific instructions.
    """
    if _in_background_session() and not _background_allowed(overrides):
        return _dormant_server()
    settings = load_settings(**overrides)
    instructions = _BASE_INSTRUCTIONS
    experimental: dict[str, dict[str, Any]] = {}
    if settings.xmpp_channel:
        experimental[CHANNEL_CAPABILITY] = {}
        instructions = (
            channel_instructions(settings.xmpp_jid, settings.display_name,
                                 settings.xmpp_channel_label_sender,
                                 settings.xmpp_account_label)
            + "\n\n" + _BASE_INSTRUCTIONS
        )

    mcp: FastMCP = FastMCP(
        "xmpp-mcp",
        instructions=instructions,
        lifespan=_make_lifespan(settings),
        experimental_capabilities=experimental or None,
    )
    if settings.xmpp_channel:
        mcp.add_middleware(ChannelSessionMiddleware(CTX_CHANNEL))
        keep_the_handshake(mcp)

    messaging.register(mcp)
    agents.register(mcp)
    presence.register(mcp)
    muc.register(mcp)
    disco.register(mcp)
    pubsub.register(mcp)
    mam.register(mcp)
    admin.register(mcp)

    return mcp


def _in_background_session() -> bool:
    return os.environ.get("CLAUDE_CODE_SESSION_KIND", "").lower() == "bg"


def _background_allowed(overrides: dict[str, Any]) -> bool:
    if overrides.get("xmpp_background_sessions") is not None:
        return bool(overrides["xmpp_background_sessions"])
    return os.environ.get("XMPP_BACKGROUND_SESSIONS", "").lower() in ("1", "true", "yes")


def _dormant_server() -> FastMCP:
    """The server a Claude Code background session gets: no XMPP at all.

    Claude Code continues a session in the background by forking it (a new
    session ID, the parent's name, its whole command line and environment),
    so the fork would log in with its own derived JID and join every room as
    a second agent with the parent's name. Wakes addressed to that name then
    get a 409 and reach neither. The fork is the parent's job runner, not a
    new agent, so it gets a server with no connection, no channel and no
    tools. XMPP_BACKGROUND_SESSIONS=true opts back in.
    """
    logger.info("Claude Code background session: XMPP left off "
                "(XMPP_BACKGROUND_SESSIONS=true to connect anyway)")
    return FastMCP(
        "xmpp-mcp",
        instructions=("XMPP is off in this Claude Code background session: it "
                      "is a fork of an agent, and only the agent itself is on "
                      "the network."),
    )


def keep_the_handshake(mcp: FastMCP) -> None:
    """Serve only the ``initialize`` handshake era, never the 2026-07-28 wire.

    ``Server.run`` serves both eras, and the client's first request decides
    which: a modern client opens with an enveloped ``server/discover``, which
    commits the connection to 2026-07-28. That wire has no unsolicited
    notification path, so Claude Code (2.1.282 on) connects happily and then
    drops every channel message ("Channel notifications skipped: connection
    negotiated a modern protocol revision with no unsolicited notification
    path"). ``serve_loop`` is the SDK's handshake-only driver: an enveloped
    probe gets an RPC error, and the client falls back to ``initialize``,
    where channel pushes work.
    """
    low = mcp._mcp_server  # noqa: SLF001 - fastmcp exposes no hook for this

    async def run(read_stream: Any, write_stream: Any, initialization_options: Any,
                  raise_exceptions: bool = False) -> None:
        async with low.lifespan(low) as lifespan_state:
            await serve_loop(low, read_stream, write_stream, lifespan_state=lifespan_state,
                             init_options=initialization_options,
                             raise_exceptions=raise_exceptions)

    low.run = run  # type: ignore[method-assign]


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="xmpp-mcp",
        description=(
            "MCP server for XMPP. Every option can also be set through the "
            "environment variable shown; flags win over the environment."
        ),
    )
    parser.add_argument(
        "--channel", action="store_true", default=None,
        help="push inbound messages to Claude Code via the claude/channel "
             "capability (XMPP_CHANNEL)",
    )
    parser.add_argument(
        "--agent-name", metavar="NAME",
        help="this agent's name; fills {agent} in the JID template (XMPP_AGENT_NAME)",
    )
    parser.add_argument(
        "--jid", metavar="JID",
        help="account JID or template, e.g. '{agent}.{host}@example.com' (XMPP_JID)",
    )
    parser.add_argument(
        "--join", metavar="ROOM", action="append",
        help="MUC room to join at startup; repeatable (XMPP_AUTO_JOIN)",
    )
    parser.add_argument(
        "--allow", metavar="PATTERN", action="append",
        help="sender pattern allowed through the channel; repeatable (XMPP_CHANNEL_ALLOW)",
    )
    parser.add_argument(
        "--register", action="store_true", default=None,
        help="create the account via XEP-0077 in-band registration if missing (XMPP_REGISTER)",
    )
    parser.add_argument(
        "--env-prefix", metavar="PREFIX",
        help="read this account's settings from PREFIX* instead of XMPP_*, e.g. "
             "XMPP2_JID for --env-prefix XMPP2_: for a second account in one "
             "session. Nothing of XMPP_* or .env is used",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """Console-script entry point.

    Default transport is **stdio** (the MCP norm — Claude Desktop / Claude Code
    spawn the binary as a subprocess and talk JSON-RPC to it). Set
    ``XMPP_MCP_TRANSPORT=http`` to run a long-lived HTTP server instead, useful
    for poking at the tool surface from a browser, curl, or a remote client.

    HTTP knobs:
      * ``XMPP_MCP_HTTP_HOST`` (default 127.0.0.1)
      * ``XMPP_MCP_HTTP_PORT`` (default 8765)
    """
    args = _parse_args(argv)
    transport = os.environ.get("XMPP_MCP_TRANSPORT", "stdio").lower()
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,  # stdout is reserved for the MCP stdio transport
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.env_prefix is not None:
        try:
            adopt_env_prefix(args.env_prefix)
        except ValueError as exc:
            sys.exit(f"xmpp-mcp: {exc}")

    server = create_server(  # noqa: F841 - assigned below for clarity
        xmpp_channel=args.channel,
        xmpp_agent_name=args.agent_name,
        xmpp_jid=args.jid,
        xmpp_auto_join=",".join(args.join) if args.join else None,
        xmpp_channel_allow=",".join(args.allow) if args.allow else None,
        xmpp_register=args.register,
        # .env holds the first account's settings.
        **({"_env_file": False} if args.env_prefix is not None else {}),
    )
    try:
        if transport == "http":
            if os.environ.get("XMPP_CHANNEL", "").lower() in ("1", "true", "yes") or args.channel:
                # Channel pushes ride the connection's standalone notification
                # channel, which only exists once a client has completed the
                # initialize handshake. FastMCP's HTTP transport answers a
                # modern client without one, so nothing would ever be
                # delivered. Claude Code spawns MCP servers over stdio.
                logger.warning(
                    "Channel mode is only delivered over the stdio transport; "
                    "inbound messages will queue and be dropped under HTTP"
                )
            host = os.environ.get("XMPP_MCP_HTTP_HOST", "127.0.0.1")
            port = int(os.environ.get("XMPP_MCP_HTTP_PORT", "8765"))
            logger.info("Running MCP server on http://%s:%s/mcp", host, port)
            server.run(transport="http", host=host, port=port, show_banner=False)
        else:
            # show_banner=False: the stdio transport reserves stdout for the MCP
            # protocol — a banner printed there would corrupt the stream.
            server.run(show_banner=False)
    except KeyboardInterrupt:
        # Ctrl-C when run by hand: the lifespan already tore the XMPP session
        # down cleanly, so exit quietly instead of dumping an anyio/asyncio
        # cancellation traceback.
        logger.info("Interrupted — shutting down")


if __name__ == "__main__":
    main()
