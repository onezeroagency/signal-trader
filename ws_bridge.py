"""Local SOCKS5 -> Telegram WebSocket bridge (wss://<dc>.web.telegram.org/apiws).
Telethon (ConnectionTcpObfuscated) connects to this SOCKS5 server; we map the requested Telegram DC IP to its
web.telegram.org WebSocket endpoint and pump the obfuscated MTProto stream through binary WS frames.
Used because raw MTProto from the box only works when the egress proxy routes through the owner's computer;
HTTPS/WebSocket to *.web.telegram.org works from the box's own network."""
import asyncio, ipaddress, logging, socket, struct
import websockets

log = logging.getLogger("listener")
DC_NAMES = {1: "pluto", 2: "venus", 3: "aurora", 4: "vesta", 5: "flora"}

def dc_for_ip(ip):
    try: a = ipaddress.ip_address(ip)
    except ValueError: return None
    if a.version == 4:
        o = a.packed
        if o[0] == 149 and o[1] == 154:
            if o[2] == 175: return 3 if o[3] >= 100 else 1
            if o[2] == 167: return 4 if o[3] >= 90 else 2
            if o[2] == 171: return 5
        if o[0] == 91 and o[1] == 108:
            if o[2] == 56: return 5
            if o[2] == 4: return 4
            if o[2] == 8: return 5
    else:
        s = str(a)
        for dc, pre in ((1, "2001:b28:f23d"), (2, "2001:67c:4e8:f002"), (3, "2001:b28:f23d:f003"), (4, "2001:67c:4e8:f004"), (5, "2001:b28:f23f")):
            if s.startswith(pre): return dc
    return None

async def _handle(reader, writer):
    ws = None
    try:
        ver, n = await reader.readexactly(2)
        await reader.readexactly(n)
        writer.write(b"\x05\x00"); await writer.drain()
        _, cmd, _, atyp = await reader.readexactly(4)
        if atyp == 1: host = socket.inet_ntoa(await reader.readexactly(4))
        elif atyp == 4: host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
        else: host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
        port = struct.unpack(">H", await reader.readexactly(2))[0]
        dc = dc_for_ip(host)
        if cmd != 1 or dc is None:
            log.warning("ws-bridge: refusing %s:%s (dc unknown)", host, port)
            writer.write(b"\x05\x04\x00\x01" + b"\x00" * 6); await writer.drain(); return
        url = "wss://%s.web.telegram.org/apiws" % DC_NAMES[dc]
        ws = await asyncio.wait_for(websockets.connect(url, subprotocols=["binary"], max_size=None, ping_interval=None,
                                                       ping_timeout=None, open_timeout=15, compression=None), 20)
        writer.write(b"\x05\x00\x00\x01" + b"\x00" * 6); await writer.drain()
        async def up():
            while True:
                d = await reader.read(65536)
                if not d: break
                await ws.send(d)
        async def down():
            async for m in ws:
                writer.write(m if isinstance(m, (bytes, bytearray)) else m.encode()); await writer.drain()
        t1, t2 = asyncio.create_task(up()), asyncio.create_task(down())
        done, pend = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for t in pend: t.cancel()
        which = "client" if t1 in done else "telegram"
        log.info("ws-bridge: dc%s session ended by %s side (ws close code=%s reason=%r)", dc, which, ws.close_code, ws.close_reason)
    except (asyncio.IncompleteReadError, ConnectionError): pass
    except Exception as e:
        log.warning("ws-bridge: %s %s", type(e).__name__, str(e)[:120])
    finally:
        if ws is not None:
            try: await asyncio.wait_for(ws.close(), 5)
            except Exception: pass
        try: writer.close()
        except Exception: pass

async def start_bridge(host="127.0.0.1"):
    """Start the bridge on an ephemeral port in the current event loop; returns (server, port)."""
    srv = await asyncio.start_server(_handle, host, 0)
    return srv, srv.sockets[0].getsockname()[1]
