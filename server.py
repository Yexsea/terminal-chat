"""Yakishi Terminal Chat — relay server.

The relay only forwards encrypted packets between the members of one room.
It never sees passwords, keys, names or message text.
"""
import asyncio
import json
import logging
import os
import re
import time
from http import HTTPStatus

from websockets.asyncio.server import broadcast, serve
from websockets.exceptions import ConnectionClosed

SERVER_VERSION = "2.2"
PROTOCOL_VERSION = 2
MIN_CLIENT_VERSION = os.environ.get("MIN_CLIENT_VERSION", "2.1")

# Render port atarsa onu kullan, yoksa 10000
PORT = int(os.environ.get("PORT", 10000))
MAX_PACKET = 64 * 1024                    # bir paket en fazla 64 KB
MAX_PER_SECOND = 15                       # bağlantı başına saniyede en fazla 15 mesaj paketi
MAX_CONNECTIONS = int(os.environ.get("MAX_CONNECTIONS", 500))
MAX_ROOMS_PER_CONN = int(os.environ.get("MAX_ROOMS_PER_CONN", 50))
MAX_PEERS_PER_ROOM = int(os.environ.get("MAX_PEERS_PER_ROOM", 8))
ROOM_ID = re.compile(r"^[0-9a-f]{64}\Z")  # oda kimliği: istemcinin türettiği 32 baytlık hex

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("yakishi.relay")


class RelayState:
    """Holds active connections and room memberships for a relay instance."""

    def __init__(self):
        self.active_connections = set()
        self.rooms = {}  # room_id -> set(ws)


_default_state = RelayState()


def parse_version(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lstrip("vV")
    if not text:
        return None
    nums = []
    for part in text.split("."):
        if not part.isdigit():
            return None
        nums.append(int(part))
    return tuple(nums)


def evaluate_client_version(client_ver, protocol=None):
    min_tuple = parse_version(MIN_CLIENT_VERSION) or (2, 1)
    srv_tuple = parse_version(SERVER_VERSION) or (2, 2)

    if protocol is not None and protocol != PROTOCOL_VERSION:
        return False, False, f"Protokol uyumsuz (sunucu v{SERVER_VERSION}). Uygulamayı güncelleyin."

    if client_ver is None:
        if min_tuple <= (2, 1):
            return True, False, f"İstemci sürümü bildirilmedi; sunucu v{SERVER_VERSION} çalışıyor, uygulamayı güncelleyin."
        return False, False, f"Kurulu sürüm doğrulanamadı; en az v{MIN_CLIENT_VERSION} gerekli."

    cli_tuple = parse_version(client_ver)
    if cli_tuple is None or cli_tuple < min_tuple:
        return False, False, f"Kurulu sürüm (v{client_ver}) sunucu (v{SERVER_VERSION}) ile uyumsuz. En az v{MIN_CLIENT_VERSION} gerekli."
    if cli_tuple == srv_tuple:
        return True, True, f"Sürüm doğrulandı (v{SERVER_VERSION})."
    if cli_tuple < srv_tuple:
        return True, False, f"Kurulu sürüm (v{client_ver}) eski; sunucu v{SERVER_VERSION} çalışıyor. Güncellemeniz önerilir."
    return True, False, f"Kurulu sürüm (v{client_ver}), sunucu sürümünden (v{SERVER_VERSION}) daha yeni; sunucuyu güncelleyin."


def health_check(connection, request):
    # Barındırma platformları (Render) servisi düz bir HTTP isteğiyle yoklar.
    # WebSocket olmayan isteklere "ayaktayım" veya sürüm bilgisi cevabı verilir.
    if request.headers.get("Upgrade", "").lower() != "websocket":
        path = getattr(request, "path", "/").split("?", 1)[0]
        if path == "/version":
            return connection.respond(
                HTTPStatus.OK,
                json.dumps({
                    "server_version": SERVER_VERSION,
                    "min_client_version": MIN_CLIENT_VERSION,
                    "protocol": PROTOCOL_VERSION,
                }) + "\n",
            )
        return connection.respond(HTTPStatus.OK, f"Yakishi Relay Alive (v{SERVER_VERSION})\n")
    return None


def _short_room(room):
    return room[:8] if isinstance(room, str) else "?"


def _broadcast_presence(state, room, exclude=None):
    members = state.rooms.get(room)
    if not members:
        return
    peers = [peer for peer in members if peer is not exclude]
    if not peers:
        return
    # Each recipient sees how many *other* members are currently in the room.
    other_count = max(0, len(members) - 1)
    payload = json.dumps({"type": "presence", "room": room, "peers": other_count})
    broadcast(peers, payload)


def _leave_room(state, ws, room, joined_rooms):
    joined_rooms.discard(room)
    members = state.rooms.get(room)
    if not members:
        return
    members.discard(ws)
    if not members:
        del state.rooms[room]
    else:
        _broadcast_presence(state, room)


def _join_room(state, ws, room, joined_rooms):
    if room in joined_rooms:
        return True
    if len(joined_rooms) >= MAX_ROOMS_PER_CONN:
        return False
    members = state.rooms.get(room)
    if members and len(members) >= MAX_PEERS_PER_ROOM:
        return False
    state.rooms.setdefault(room, set()).add(ws)
    joined_rooms.add(room)
    _broadcast_presence(state, room, exclude=ws)
    return True


async def _send_json(ws, data):
    try:
        await ws.send(json.dumps(data))
    except ConnectionClosed:
        pass


async def handler(ws, state=None):
    if state is None:
        state = _default_state

    if len(state.active_connections) >= MAX_CONNECTIONS:
        logger.warning("Max connections (%d) reached; rejecting client.", MAX_CONNECTIONS)
        await ws.close(code=1013, reason="Server busy")
        return

    state.active_connections.add(ws)
    joined_rooms = set()
    active_room = None
    window, msg_count = time.monotonic(), 0
    logger.info("Client connected (active=%d)", len(state.active_connections))

    async def _verify_or_reject(packet, always_reply=False):
        client_ver = packet.get("client_version")
        protocol = packet.get("protocol")
        compatible, exact_match, msg = evaluate_client_version(client_ver, protocol)
        if always_reply or not compatible:
            await _send_json(ws, {
                "type": "version_check",
                "compatible": compatible,
                "exact_match": exact_match,
                "server_version": SERVER_VERSION,
                "min_client_version": MIN_CLIENT_VERSION,
                "protocol": PROTOCOL_VERSION,
                "client_version": client_ver,
                "message": msg,
            })
        if not compatible:
            logger.warning("Incompatible client rejected (client=%s, protocol=%s)", client_ver, protocol)
            await ws.close(code=4000, reason="Incompatible client version")
            return False
        return True

    try:
        async for raw in ws:
            if not isinstance(raw, str):
                continue

            try:
                packet = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(packet, dict):
                continue

            kind = packet.get("type")

            if kind == "verify_version":
                if not await _verify_or_reject(packet, always_reply=True):
                    return

            elif kind == "ping":
                if "client_version" in packet or "protocol" in packet:
                    if not await _verify_or_reject(packet, always_reply=False):
                        return
                await _send_json(ws, {
                    "type": "pong",
                    "version": SERVER_VERSION,
                    "min_client_version": MIN_CLIENT_VERSION,
                    "protocol": PROTOCOL_VERSION,
                })

            elif kind == "join":
                if not await _verify_or_reject(packet, always_reply=False):
                    return
                new_room = packet.get("room")
                if not (isinstance(new_room, str) and ROOM_ID.match(new_room)):
                    continue
                keep_others = bool(packet.get("keep_others", False))
                if not keep_others:
                    for old_room in list(joined_rooms):
                        if old_room != new_room:
                            _leave_room(state, ws, old_room, joined_rooms)
                if not _join_room(state, ws, new_room, joined_rooms):
                    await _send_json(ws, {
                        "type": "error",
                        "code": "room_full",
                        "room": new_room,
                        "message": "Oda dolu veya oda sınırı aşıldı.",
                    })
                    continue
                active_room = new_room
                peers_count = max(0, len(state.rooms.get(new_room, ())) - 1)
                await _send_json(ws, {
                    "type": "joined",
                    "room": new_room,
                    "peers": peers_count,
                    "version": SERVER_VERSION,
                    "min_client_version": MIN_CLIENT_VERSION,
                    "protocol": PROTOCOL_VERSION,
                })
                logger.debug("Client joined room %s (peers=%d)", _short_room(new_room), peers_count)

            elif kind == "subscribe":
                if not await _verify_or_reject(packet, always_reply=False):
                    return
                raw_rooms = packet.get("rooms")
                if not isinstance(raw_rooms, list):
                    continue
                valid_rooms = []
                seen = set()
                for item in raw_rooms:
                    if isinstance(item, str) and ROOM_ID.match(item) and item not in seen:
                        seen.add(item)
                        valid_rooms.append(item)
                        if len(valid_rooms) >= MAX_ROOMS_PER_CONN:
                            break
                target_set = set(valid_rooms)
                for old_room in list(joined_rooms):
                    if old_room not in target_set:
                        _leave_room(state, ws, old_room, joined_rooms)
                room_counts = {}
                for target_room in valid_rooms:
                    if _join_room(state, ws, target_room, joined_rooms):
                        room_counts[target_room] = max(0, len(state.rooms.get(target_room, ())) - 1)
                if active_room not in joined_rooms:
                    active_room = valid_rooms[0] if valid_rooms and valid_rooms[0] in joined_rooms else None
                await _send_json(ws, {
                    "type": "subscribed",
                    "rooms": room_counts,
                    "version": SERVER_VERSION,
                    "min_client_version": MIN_CLIENT_VERSION,
                    "protocol": PROTOCOL_VERSION,
                })

            elif kind == "msg":
                now = time.monotonic()
                if now - window >= 1:
                    window, msg_count = now, 0
                msg_count += 1
                if msg_count > MAX_PER_SECOND:
                    continue

                target_room = packet.get("room") if isinstance(packet.get("room"), str) else active_room
                if not target_room or target_room not in joined_rooms:
                    continue
                payload = packet.get("payload")
                if isinstance(payload, str) and 0 < len(payload) <= MAX_PACKET - 1024:
                    peers = [peer for peer in state.rooms.get(target_room, ()) if peer is not ws]
                    if peers:
                        broadcast(peers, json.dumps({
                            "type": "msg",
                            "room": target_room,
                            "payload": payload,
                        }))
            # Diğer her şey (bozuk paketler dahil) yok sayılır, kimseye iletilmez.
    except ConnectionClosed:
        pass
    finally:
        for room in list(joined_rooms):
            _leave_room(state, ws, room, joined_rooms)
        state.active_connections.discard(ws)
        logger.info("Client disconnected (active=%d)", len(state.active_connections))


async def create_server(host="0.0.0.0", port=PORT, state=None):
    relay_state = state if state is not None else _default_state
    return await serve(
        lambda ws: handler(ws, state=relay_state),
        host,
        port,
        process_request=health_check,
        max_size=MAX_PACKET,
        ping_interval=25,
        ping_timeout=20,
    )


async def main():
    async with await create_server("0.0.0.0", PORT, state=_default_state) as server:
        logger.info("Yakishi Relay Server v%s listening on port %d", SERVER_VERSION, PORT)
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
