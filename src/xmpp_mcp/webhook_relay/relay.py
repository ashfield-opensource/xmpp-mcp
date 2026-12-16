"""The relay core: one XMPP connection, a delivery queue and an HTTP endpoint.

Source-agnostic. Everything specific to GitHub, GitLab or any other sender
lives in :mod:`xmpp_mcp.webhook_relay.providers`; this module only asks the
selected provider three things — is this request authentic, what is its
delivery ID, and how should it be described.

The HTTP handler validates, formats and **queues**, answering ``200 OK``
immediately, unless the caller asks it to wait for the outcome. A friendly name the caller gave explicitly is checked against
the directory room first, so a name nobody holds is a 404, not a queued
message that fails later. A single worker drains the queue into XMPP once the session is
up (joining target rooms on demand — XEP-0045 §7.4 only lets occupants
post), reconnecting with capped backoff if the server goes away.
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import ssl
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
from slixmpp import JID, ClientXMPP
from slixmpp.exceptions import IqError, IqTimeout, PresenceError
from slixmpp.xmlstream.handler import Callback
from slixmpp.xmlstream.matcher import StanzaPath

from ..agents import PresenceCache, idle_stamp
from ..credentials import load_host_key
from . import providers
from .auth import authorised
from .routes import load_routes
from .settings import RelaySettings, split_csv
from .stanza import format_body, format_verbatim, scrub, xml_cost

logger = logging.getLogger("xmpp_mcp.webhook_relay")

_RECONNECT_MIN = 1.0
_RECONNECT_MAX = 30.0

# Opt-in for a body delivered exactly as posted (text/plain only).
VERBATIM_HEADER = "X-XMPP-Verbatim"
# Opt-in to an answer that says whether the message went out: how many
# seconds the caller is willing to wait for it.
WAIT_HEADER = "X-XMPP-Wait"
_WAIT_MAX = 60.0
# How long after a stanza is on the wire a bounce may still turn a waiting
# caller's answer into a failure.
_BOUNCE_GRACE = 1.0


class NameResolutionError(RuntimeError):
    """A friendly-name target could not be resolved (base class)."""


class NameNotFound(NameResolutionError):
    """No agent in the directory room holds the name."""


class NameAmbiguous(NameResolutionError):
    """More than one agent holds the name; the relay never guesses."""


from .routing import RoutingError, Target, resolve_targets, strip_envelope, target_allowed


@dataclass
class Outgoing:
    """One formatted webhook, waiting for (or in the middle of) delivery."""

    target: Target
    body: str
    msg_id: str
    payload_json: str | None = None
    provider: str = "generic"
    attempts: int = field(default=0)
    # Done with None once the message has gone out and nothing has bounced,
    # or with the reason it failed.
    outcome: asyncio.Future[str | None] | None = None

    def settle(self, error: str | None) -> None:
        if self.outcome is not None and not self.outcome.done():
            self.outcome.set_result(error)


# Each target of one delivery as it was asked for, with its message's outcome.
Outcomes = list[tuple[Target, "asyncio.Future[str | None]"]]


class WebhookRelay:
    """Persistent XMPP client + delivery queue + aiohttp app."""

    def __init__(self, settings: RelaySettings) -> None:
        self.settings = settings
        self.queue: asyncio.Queue[Outgoing] = asyncio.Queue(settings.queue_size)
        self.online = asyncio.Event()
        self.sent = 0
        self.failed = 0
        self._rooms: set[str] = set()
        self._stopping = False
        self._reconnect_wait = _RECONNECT_MIN
        self._worker: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self.allowed_targets = split_csv(settings.allowed_targets)
        # Loaded once, at startup: a malformed table should stop the relay
        # before it accepts traffic, not fail request by request.
        self.routes = load_routes(settings.routes) if settings.routes else []
        # Agents seen in the directory room, for friendly-name targets.
        self.directory = PresenceCache()
        # What the relay itself saw of each occupant (keyed by occupant JID):
        # when it appeared and when it last turned busy. On the relay's clock,
        # so both reset when it restarts; `started` lets callers tell.
        self.started = datetime.now(timezone.utc)
        self._seen: dict[str, dict[str, datetime | None]] = {}
        # Recently seen delivery IDs, oldest first, each with its targets and
        # their outcomes. One whose every target failed is forgotten. A GitHub signature covers
        # the body only — not the target — so without this a captured signed
        # delivery could be replayed at any JID, for ever.
        self._seen_ids: dict[str, Outcomes] = {}
        self.duplicates = 0
        # Messages whose outcome isn't known yet, by id, for bounces.
        self._awaited: dict[str, Outgoing] = {}
        # Rooms with a join in flight (see _route_join_error).
        self._joining: set[str] = set()

        if not settings.xmpp_password and not settings.xmpp_host_key_file:
            raise ValueError("set WEBHOOK_XMPP_PASSWORD or WEBHOOK_XMPP_HOST_KEY_FILE")
        self._host_key = (load_host_key(settings.xmpp_host_key_file)
                          if settings.xmpp_host_key_file else None)
        self.xmpp = ClientXMPP(settings.xmpp_jid, settings.xmpp_password or "")
        if settings.xmpp_ca_file:
            self.xmpp.ssl_context.load_verify_locations(cafile=settings.xmpp_ca_file)
        for xep in ("xep_0030", "xep_0045", "xep_0199", "xep_0335"):
            self.xmpp.register_plugin(xep)
        if settings.xmpp_host:
            # Same STARTTLS-only pin as xmpp_client.XMPPClient (CLAUDE.md gotcha #1).
            self.xmpp.enable_direct_tls = False
        if settings.xmpp_tls_insecure:
            logger.warning("WEBHOOK_XMPP_TLS_INSECURE is set — TLS certificate checks disabled")
            self.xmpp.ssl_context.check_hostname = False
            self.xmpp.ssl_context.verify_mode = ssl.CERT_NONE
            mechs = self.xmpp["feature_mechanisms"]
            mechs.unencrypted_plain = True
            mechs.unencrypted_scram = True
        self.xmpp.add_event_handler("session_start", self._on_session_start)
        self.xmpp.add_event_handler("disconnected", self._on_disconnected)
        self.xmpp.add_event_handler("failed_all_auth", self._on_failed_auth)
        # A kick, ban or room destruction drops our occupancy without touching
        # the c2s stream; the cached membership would then make every later
        # groupchat bounce. Forget the room so the next delivery re-joins.
        self.xmpp.add_event_handler("message_error", self._on_stanza_error)
        self.xmpp.add_event_handler("presence_error", self._on_stanza_error)
        self.xmpp.add_event_handler("groupchat_presence", self._on_room_presence)
        self.xmpp.register_handler(Callback(
            "webhook-relay join errors", StanzaPath("presence@type=error"),
            self._route_join_error,
        ))

    # --- XMPP lifecycle -------------------------------------------------------

    def _connect(self) -> None:
        s = self.settings
        if self._host_key is not None:
            self.xmpp.password = self._host_key.password_for(self.xmpp.boundjid.bare)
        if s.xmpp_host:
            self.xmpp.connect(host=s.xmpp_host, port=s.xmpp_port)
        else:
            self.xmpp.connect()

    async def _on_session_start(self, _event: Any) -> None:
        self._reconnect_wait = _RECONNECT_MIN
        try:
            await self.xmpp.get_roster()
        except (IqError, IqTimeout):
            logger.warning("Roster fetch failed; continuing")
        self.xmpp.send_presence()
        self._rooms.clear()  # occupancy never survives a stream
        self.directory.clear()
        self._seen.clear()
        if self.settings.directory_room:
            try:
                await self._ensure_joined(self.settings.directory_room)
            except RuntimeError as exc:
                logger.warning("Could not join directory room: %s", exc)
        self.online.set()
        logger.info("XMPP session established as %s", self.xmpp.boundjid.full)

    def _on_room_presence(self, pres: Any) -> None:
        """Keep the directory, and the relay's own timings, up to date."""
        room = pres["from"].bare
        if (pres["type"] == "unavailable" and room in self._rooms
                and 110 in pres["muc"]["status_codes"]):
            # Kicked, banned, or removed when the room went members-only
            # (XEP-0045 307/301/321/322): the stream is fine, but a post now
            # would bounce. Forget the room so the next delivery re-joins,
            # and a refused join fails that delivery outright.
            codes = sorted(pres["muc"]["status_codes"] - {110})
            logger.warning("Removed from %s (status %s); will re-join before the next delivery",
                           room, ",".join(map(str, codes)) or "none")
            self._rooms.discard(room)
        self.directory.update(pres)
        key = pres["from"].full
        entry = self.directory.get(key)
        if entry is None:  # left the room
            self._seen.pop(key, None)
            return
        now = datetime.now(timezone.utc)
        seen = self._seen.setdefault(key, {"present_since": now, "busy_since": None})
        if status_of(entry) == "busy":
            seen["busy_since"] = seen["busy_since"] or now
        else:
            seen["busy_since"] = None

    def _on_failed_auth(self, _event: Any) -> None:
        logger.error("XMPP authentication failed — check WEBHOOK_XMPP_JID / WEBHOOK_XMPP_PASSWORD")

    def _route_join_error(self, pres: Any) -> None:
        """Let a refused join fail at once, with its reason (CLAUDE.md #40).

        join_muc_wait only hears errors that carry the MUC ``<x/>`` element;
        Prosody's don't, so a members-only room looked like a 15 s timeout
        with no reason, holding up every message queued behind it.
        """
        room = pres["from"].bare
        if room in self._joining and pres.xml.find("{http://jabber.org/protocol/muc}x") is None:
            self.xmpp.event(f"muc::{room}::presence-error", pres)

    def _on_stanza_error(self, stanza: Any) -> None:
        """Log every bounce, naming the message it refuses.

        A bounce arrives after `_deliver` has logged "Relayed", so without
        this line a refused post (a members-only room, an agent the server
        doesn't know) would read as delivered.
        """
        peer = stanza["from"].bare
        condition = stanza["error"]["condition"]
        if stanza.name == "message":
            bounced = stanza["id"] or "-"
            # Escaped and cut short: the id is whatever the peer sent back, so
            # it could otherwise forge a log line.
            logger.warning("Refused: %s %s (%s)", peer, repr(bounced[:128])[1:-1], condition)
            item = self._awaited.get(bounced)
            # A room's own bounce has no resource; one with a nick comes from
            # an occupant, who has no say in whether the post went out.
            if (item is not None and JID(item.target.jid).bare == peer
                    and not (item.target.kind == "room" and stanza["from"].resource)):
                item.settle(f"refused: {condition}")
        if peer in self._rooms:
            logger.warning("Error from %s (%s); will re-join before the next delivery",
                           peer, condition)
            self._rooms.discard(peer)

    def _on_disconnected(self, reason: Any) -> None:
        self.online.clear()
        self._rooms.clear()
        # Single-flight: slixmpp can fire `disconnected` several times while a
        # server flaps, and one reconnect task per event would race
        # connect() against itself and multiply the backoff.
        if self._stopping or (self._reconnect_task and not self._reconnect_task.done()):
            return
        self._reconnect_task = asyncio.ensure_future(self._reconnect(reason))

    async def _reconnect(self, reason: Any) -> None:
        wait = self._reconnect_wait
        self._reconnect_wait = min(_RECONNECT_MAX, wait * 2)
        logger.warning("XMPP connection lost (%s); reconnecting in %.0fs", reason, wait)
        await asyncio.sleep(wait)
        if not self._stopping:
            self._connect()

    async def start(self) -> None:
        """Start connecting and the delivery worker. Does not wait for XMPP."""
        self._connect()
        self._worker = asyncio.get_running_loop().create_task(
            self._run_worker(), name="webhook-relay-worker"
        )

    async def stop(self) -> None:
        self._stopping = True
        for task in (self._worker, self._reconnect_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._worker = self._reconnect_task = None
        # Kill any connect attempt slixmpp is still retrying on its own: with
        # no transport, disconnect() would not cancel it, and a later success
        # would revive a stopped relay.
        self.xmpp.cancel_connection_attempt()
        try:
            # disconnect() waits for the stream to close, which never happens
            # if we were never connected.
            await asyncio.wait_for(self.xmpp.disconnect(), timeout=5)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            logger.debug("Error during XMPP disconnect", exc_info=True)

    # --- delivery -------------------------------------------------------------

    def enqueue(self, item: Outgoing) -> bool:
        """Queue ``item`` for delivery. ``False`` if the queue is full."""
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            return False
        return True

    async def _run_worker(self) -> None:
        while True:
            item = await self.queue.get()
            await self._deliver_with_retries(item)

    async def _deliver_with_retries(self, item: Outgoing, tries: int = 3) -> bool:
        """Deliver ``item``, re-trying across reconnects. True if it went out.

        slixmpp drops its send queue when a stream dies and ``msg.send()``
        raises nothing, so "no exception" does not mean "delivered": the
        stream has to still be up once the bytes have been written. Retries
        re-use the same message id, so a peer can spot the rare duplicate.
        """
        for attempt in range(1, tries + 1):
            item.attempts = attempt
            await self.online.wait()
            try:
                await self._deliver(item)
            except Exception as exc:  # noqa: BLE001 - one bad webhook must not stop the worker
                self.failed += 1
                logger.error("Delivery of %s to %s failed: %s", item.msg_id, item.target.jid, exc)
                item.settle(str(exc) or type(exc).__name__)
                return False
            if await self._flushed():
                self.sent += 1
                # Without holding up the queue: the bounce, if any, settles it
                # first.
                asyncio.get_running_loop().call_later(_BOUNCE_GRACE, item.settle, None)
                return True
            logger.warning(
                "Stream dropped while sending %s (attempt %d/%d); retrying after reconnect",
                item.msg_id, attempt, tries,
            )
        self.failed += 1
        logger.error("Giving up on %s to %s after %d attempts",
                     item.msg_id, item.target.jid, tries)
        item.settle("the XMPP connection kept dropping")
        return False

    async def _flushed(self, timeout: float = 10.0) -> bool:
        """True once the stanza is on the wire; False if the stream died first.

        slixmpp writes straight to the asyncio transport, so "sent" means the
        transport's write buffer has drained while the session was still up.
        No transport at all means the bytes went nowhere.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self.online.is_set() and loop.time() < deadline:
            transport = self.xmpp.transport
            if transport is None:
                return False
            if not transport.get_write_buffer_size():
                return True
            await asyncio.sleep(0.02)
        return False

    async def _ensure_joined(self, room: str) -> None:
        if room in self._rooms:
            return
        self._joining.add(room)
        try:
            await self.xmpp.plugin["xep_0045"].join_muc_wait(
                room, self.settings.xmpp_nick, maxstanzas=0, timeout=15
            )
        except (PresenceError, IqError, IqTimeout, asyncio.TimeoutError) as exc:
            # str() of a timeout is empty, so it would say nothing.
            reason = (exc.condition if isinstance(exc, (PresenceError, IqError))
                      else "no answer from the room")
            raise RuntimeError(f"could not join {room}: {reason}") from exc
        finally:
            self._joining.discard(room)
        self._rooms.add(room)

    @property
    def directory_ready(self) -> bool:
        """True once the directory room's occupant list is complete.

        XEP-0045 §7.2.3 sends every occupant's presence before our own, and
        the join only completes on our own, so a joined room is a full list.
        """
        room = self.settings.directory_room
        return bool(room) and self.online.is_set() and room in self._rooms

    def resolve_name(self, name: str) -> str:
        """The bare JID of the one agent in the directory room called ``name``.

        Matches the advertised friendly name, the internal agent (session) ID
        or the room nick, case-insensitively — the same rules as the agents'
        own ``resolve_address``. Ambiguity is an error, never a guess.
        """
        room = self.settings.directory_room
        if not room:
            raise NameResolutionError(
                f"cannot resolve name {name!r}: set WEBHOOK_DIRECTORY_ROOM to a room "
                "the agents join"
            )
        key = name.casefold()
        found: dict[str, str] = {}
        for occupant, entry in self.directory.resources(room).items():
            agent = entry.get("agent") or {}
            real = entry.get("real_jid")
            names = {agent.get("name"), agent.get("id"), occupant}
            if real and key in {n.casefold() for n in names if n}:
                found[real] = agent.get("name") or occupant
        if len(found) == 1:
            return next(iter(found))
        if not found:
            raise NameNotFound(f"no agent named {name!r} in {room}")
        raise NameAmbiguous(f"{name!r} is ambiguous in {room}: {sorted(found)}")

    def check_names(self, targets: Any) -> web.Response | None:
        """Resolve the name targets now; an error response if any fails.

        Resolution is repeated at delivery (the name may move meanwhile), so
        this only turns the knowable failures into an answer the caller can
        act on, with a stable ``reason`` to match on rather than the text: 404 nobody holds it, 409 several do, 403 the holder isn't an
        allowed target, 503 the directory isn't loaded yet (so a caller must
        not read "not found" into it).
        """
        names = [t for t in targets if t.is_name]
        if not names:
            return None
        if not self.settings.directory_room:
            return web.json_response(
                {"error": "friendly-name targets need WEBHOOK_DIRECTORY_ROOM",
                 "reason": "no-directory"}, status=400)
        if not self.directory_ready:
            return web.json_response(
                {"error": "directory room not loaded yet, retry",
                 "reason": "directory-not-ready"}, status=503,
                headers={"Retry-After": "5"})
        for target in names:
            try:
                jid = self.resolve_name(target.jid)
            except NameNotFound as exc:
                return web.json_response(
                    {"error": str(exc), "reason": "unknown-name"}, status=404)
            except NameAmbiguous as exc:
                return web.json_response(
                    {"error": str(exc), "reason": "ambiguous-name"}, status=409)
            if not target_allowed(jid, self.allowed_targets):
                return web.json_response(
                    {"error": f"{target.jid} resolved to {jid}, which is not allowed",
                     "reason": "target-not-allowed"}, status=403)
        return None

    async def _deliver(self, item: Outgoing) -> None:
        if item.target.is_name:
            # Late binding: a friendly name means whichever session holds it
            # now. The allow-list is re-checked against the resolved JID.
            jid = self.resolve_name(item.target.jid)
            if not target_allowed(jid, self.allowed_targets):
                raise RuntimeError(f"{item.target.jid} resolved to {jid}, which is not allowed")
            item.target = Target("agent", jid)
        if item.target.kind == "room":
            await self._ensure_joined(item.target.jid)
            mtype = "groupchat"
        else:
            mtype = self.settings.message_type
        msg = self.xmpp.make_message(mto=item.target.jid, mbody=item.body, mtype=mtype)
        msg["id"] = item.msg_id
        if item.payload_json is not None:
            msg["json"]["value"] = item.payload_json
        msg.send()
        logger.info("Relayed %s %s → %s (%s)",
                    item.provider, item.msg_id, item.target.jid, mtype)

    # --- HTTP -----------------------------------------------------------------

    async def handle_webhook(self, request: web.Request) -> web.Response:
        body = await request.read()
        # Which sender this claims to be decides how it is authenticated and
        # how it is summarised. The claim is header-based and therefore
        # untrusted until verify() agrees.
        provider = providers.detect(request.headers)
        if not authorised(self.settings, provider, request.headers, body):
            logger.warning("Rejected unauthenticated %s webhook on %s",
                           provider.name, request.path)
            return web.json_response({"error": "unauthorised"}, status=401)
        text = body.decode("utf-8", errors="replace")
        verbatim = request.headers.get(VERBATIM_HEADER, "").strip().lower() in (
            "1", "true", "yes")
        if verbatim and request.content_type != "text/plain":
            return web.json_response(
                {"error": f"{VERBATIM_HEADER} needs Content-Type: text/plain"}, status=400)
        if verbatim and not text.strip():
            return web.json_response({"error": "empty message"}, status=400)
        wait = 0.0
        if WAIT_HEADER in request.headers:
            try:
                wait = float(request.headers[WAIT_HEADER])
            except ValueError:
                wait = 0.0
            if not 0 < wait <= _WAIT_MAX:  # NaN fails this too
                return web.json_response(
                    {"error": f"{WAIT_HEADER} must be a number of seconds, "
                              f"above 0 and at most {_WAIT_MAX:g}"}, status=400)
        payload: Any = None
        # Verbatim text is never parsed: a body that happens to look like JSON
        # is still just text, and can't carry an envelope.
        if not verbatim and (
                request.content_type == "application/json" or text.lstrip()[:1] in ("{", "[")):
            try:
                payload = json.loads(text) if text.strip() else None
            except json.JSONDecodeError as exc:
                if request.content_type == "application/json":
                    return web.json_response({"error": f"invalid JSON: {exc}"}, status=400)

        s = self.settings
        try:
            routing = resolve_targets(
                path=request.path, query=request.query, headers=request.headers,
                payload=payload, provider=provider.name,
                event=provider.event(request.headers, payload),
                routes=self.routes, envelope=s.envelope,
                default_to=s.default_to, default_room=s.default_room,
            )
        except RoutingError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        refused = [t.jid for t in routing.targets
                   if not t.is_name and not target_allowed(t.jid, self.allowed_targets)]
        if refused:
            return web.json_response(
                {"error": f"target(s) {refused} not in WEBHOOK_ALLOWED_TARGETS"}, status=403,
            )
        # Names the caller chose are checked now. Names from the operator's
        # route table or defaults are not: one stale rule must not block the
        # other targets of the same event, so those fail at delivery.
        if routing.how in ("explicit", "envelope"):
            problem = self.check_names(routing.targets)
            if problem is not None:
                return problem

        delivery_id = scrub(provider.delivery_id(request.headers) or "")[:128]
        dedupe = bool(delivery_id and self.settings.dedupe_size)
        if dedupe and delivery_id in self._seen_ids:
            self.duplicates += 1
            logger.warning("Dropped duplicate delivery %s", delivery_id)
            if wait:
                # "Duplicate" alone would read as success whatever became of
                # the first one, so say what did.
                return await self._answer_outcomes(
                    {"id": delivery_id, "duplicate": True}, self._seen_ids[delivery_id], wait)
            return web.json_response({"status": "duplicate", "id": delivery_id})
        msg_id = delivery_id or uuid.uuid4().hex

        payload_json: str | None = None
        if payload is not None:
            payload = strip_envelope(payload)
            # Compact form: fewer bytes in the stanza, same information.
            text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            payload_json = text

        if verbatim:
            body = format_verbatim(text, s.max_message_bytes)
        else:
            summary = provider.summarise(payload, request.headers, request.path)
            body = format_body(summary, text, s.max_message_bytes)
        # The container repeats the payload, so only attach it when the whole
        # stanza still fits the byte budget.
        container = None
        if s.json_container and payload_json:
            container = scrub(payload_json)
            if xml_cost(body) + xml_cost(container) > s.max_message_bytes:
                container = None
        if self.queue.maxsize - self.queue.qsize() < len(routing.targets):
            return web.json_response(
                {"error": "queue full, retry later", "reason": "queue-full"}, status=503)
        # Only now is the delivery accepted, so only now is its ID "seen":
        # recorded earlier, a refused request's retry would be answered
        # "duplicate" and taken for a success.
        outcomes: Outcomes = []
        for i, target in enumerate(routing.targets):
            # One stanza per target; ids stay unique but share the delivery ID.
            item_id = msg_id if len(routing.targets) == 1 else f"{msg_id}-{i + 1}"
            item = Outgoing(target=target, body=body, msg_id=item_id,
                            payload_json=container, provider=provider.name,
                            outcome=asyncio.get_running_loop().create_future())
            self._track(item)
            self.enqueue(item)
            outcomes.append((target, item.outcome))
        if dedupe:
            self._remember(delivery_id, outcomes)
        answer: dict[str, Any] = {
            "status": "queued",
            "id": msg_id,
            "routed_by": routing.how,
            **({"routes": list(routing.routes)} if routing.routes else {}),
            "targets": [{"to": t.jid, "kind": t.kind} for t in routing.targets],
        }
        if not wait:
            return web.json_response(answer)
        return await self._answer_outcomes(answer, outcomes, wait)

    def _track(self, item: Outgoing) -> None:
        """Let a bounce find ``item`` until its outcome is known."""
        self._awaited[item.msg_id] = item

        def forget(_outcome: Any) -> None:
            if self._awaited.get(item.msg_id) is item:
                del self._awaited[item.msg_id]

        assert item.outcome is not None
        item.outcome.add_done_callback(forget)

    def _remember(self, delivery_id: str, outcomes: Outcomes) -> None:
        """Drop repeats of ``delivery_id``, unless nothing of it goes out."""
        self._seen_ids[delivery_id] = outcomes
        while len(self._seen_ids) > self.settings.dedupe_size:
            del self._seen_ids[next(iter(self._seen_ids))]

        def forget_if_all_failed(_outcome: Any) -> None:
            if (self._seen_ids.get(delivery_id) is outcomes
                    and all(o.done() and o.result() is not None for _, o in outcomes)):
                del self._seen_ids[delivery_id]

        for _, outcome in outcomes:
            outcome.add_done_callback(forget_if_all_failed)

    async def _answer_outcomes(
        self, answer: dict[str, Any], outcomes: Outcomes, wait: float,
    ) -> web.Response:
        """Wait for ``outcomes``, then answer with each target's and the whole's.

        ``failed`` if any failed, else ``pending`` if any is still undecided
        (it stays queued and may yet go out), else ``sent``.
        """
        await asyncio.wait([o for _, o in outcomes], timeout=wait)
        targets = []
        for target, outcome in outcomes:
            entry = {"to": target.jid, "kind": target.kind}
            if not outcome.done():
                entry["status"] = "pending"
            elif (error := outcome.result()) is not None:
                entry.update(status="failed", error=error)
            else:
                entry["status"] = "sent"
            targets.append(entry)
        seen = {entry["status"] for entry in targets}
        status = next(s for s in ("failed", "pending", "sent") if s in seen)
        return web.json_response(
            {**answer, "status": status, "targets": targets},
            status={"sent": 200, "failed": 502, "pending": 504}[status])

    async def handle_directory(self, request: web.Request) -> web.Response:
        """The agents in the directory room: who, and busy or idle since when.

        Behind the same credential as posting, since it lists the fleet. Only
        occupants carrying xmpp-mcp's agent extension are listed (people and
        relays aren't agents), and two holding one name are both listed, so a
        caller sees what a 409 would be about.
        """
        if not authorised(self.settings, providers.GENERIC, request.headers, b""):
            return web.json_response({"error": "unauthorised"}, status=401)
        room = self.settings.directory_room
        if not room:
            return web.json_response(
                {"error": "no WEBHOOK_DIRECTORY_ROOM configured", "reason": "no-directory"},
                status=400)
        if not self.directory_ready:
            # Not loaded is not empty: a 200 with no agents reads as "nobody
            # is alive".
            return web.json_response(
                {"error": "directory room not loaded yet, retry",
                 "reason": "directory-not-ready"}, status=503, headers={"Retry-After": "5"})
        agents = []
        for nick, entry in sorted(self.directory.resources(room).items()):
            info = entry.get("agent")
            if not info:
                continue
            seen = self._seen.get(f"{room}/{nick}", {})
            agents.append({
                "name": info.get("name") or nick,
                "jid": entry.get("real_jid"),
                "agent_id": info.get("id") or None,
                "host": info.get("host") or None,
                "nick": nick,
                "show": entry["show"],
                "status": status_of(entry),
                "idle_since": entry.get("idle_since"),
                "busy_since": _stamp(seen.get("busy_since")),
                "present_since": _stamp(seen.get("present_since")),
            })
        return web.json_response({
            "room": room,
            "as_of": idle_stamp(datetime.now(timezone.utc)),
            "relay_started": idle_stamp(self.started),
            "complete": True,
            "agents": agents,
        })

    async def handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "xmpp": "online" if self.online.is_set() else "offline",
                # Bare JID only: the resource is random per session and of no
                # use to a caller.
                "jid": self.xmpp.boundjid.bare if self.online.is_set() else None,
                "queued": self.queue.qsize(),
                "sent": self.sent,
                "failed": self.failed,
                "duplicates": self.duplicates,
                "providers": providers.provider_names(),
                "authenticated": self.settings.any_credential_configured,
            }
        )

    def make_app(self) -> web.Application:
        app = web.Application(client_max_size=self.settings.max_request_bytes)
        app.router.add_get("/healthz", self.handle_health)
        app.router.add_get("/directory", self.handle_directory)
        app.router.add_post("/", self.handle_webhook)
        app.router.add_post("/{kind:agent|room}/{jid:.+}", self.handle_webhook)
        return app


def status_of(entry: dict[str, Any]) -> str:
    """``busy``, ``idle``, ``shell`` (the turn has ended, a background task
    still runs) or ``other``, from xmpp-mcp's presence status text."""
    text = (entry.get("status") or "").strip().lower()
    return text if text in ("busy", "idle", "shell") else "other"


def _stamp(when: datetime | None) -> str | None:
    return idle_stamp(when) if when else None


class UnsecuredRelay(RuntimeError):
    """The relay was given no credential and wasn't told to run open."""


def check_secured(settings: RelaySettings) -> None:
    """Refuse to run open unless the operator asked for it.

    With no credential every request is accepted, so a relay missing its
    secret by accident (a typo in an env file, a unit that lost its
    EnvironmentFile) would let anyone who can reach the port message the
    agents. That has to be a choice: ``WEBHOOK_ALLOW_OPEN`` / ``--allow-open``.
    """
    if settings.any_credential_configured:
        return
    if not settings.allow_open:
        raise UnsecuredRelay(
            "No caller credential is set (WEBHOOK_TOKEN, WEBHOOK_GITHUB_SECRET "
            "or WEBHOOK_GITLAB_TOKEN), so anyone who can reach the port could "
            "message your agents. Set one, or set WEBHOOK_ALLOW_OPEN=true "
            "(--allow-open) to run open on purpose."
        )
    if settings.http_host in ("127.0.0.1", "::1", "localhost"):
        logger.warning(
            "Running open (WEBHOOK_ALLOW_OPEN): any local process can message your agents"
        )
    else:
        logger.warning(
            "Running open (WEBHOOK_ALLOW_OPEN) on %s: anyone who can reach this "
            "port can message your agents",
            settings.http_host,
        )


async def serve(settings: RelaySettings) -> None:
    """Run the relay until SIGINT/SIGTERM."""
    check_secured(settings)
    relay = WebhookRelay(settings)
    await relay.start()
    runner = web.AppRunner(relay.make_app())
    await runner.setup()
    site = web.TCPSite(runner, settings.http_host, settings.http_port)
    await site.start()
    logger.info("Webhook relay listening on http://%s:%s", settings.http_host, settings.http_port)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows: Ctrl-C still raises KeyboardInterrupt
            pass
    try:
        await stop.wait()
    finally:
        await runner.cleanup()
        await relay.stop()
