"""Forward LXD TLS over an authenticated binary WebSocket."""

import argparse
import asyncio
from http import HTTPStatus
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

import jwt
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import WebSocketException

from direct_lxd import PROJECT, parse_session, session_key

CHUNK = 65536


async def relay(ws, reader, writer):
    async def to_ws():
        while data := await reader.read(CHUNK):
            await ws.send(data)

    async def to_tcp():
        async for data in ws:
            if not isinstance(data, bytes):
                await ws.close(1003, "Binary frames required")
                return
            writer.write(data)
            await writer.drain()

    tasks = [asyncio.create_task(to_ws()), asyncio.create_task(to_tcp())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        await writer.wait_closed()


async def gateway(address, key, port, upstream_port=8443):
    active = {}

    def authorize(ws, request):
        if request.path != "/v1/lxd":
            return ws.respond(HTTPStatus.NOT_FOUND, "Unknown endpoint\n")
        values = request.headers.get_all("Authorization")
        if len(values) != 1 or not values[0].startswith("Bearer ") or len(values[0]) > 4096:
            return ws.respond(HTTPStatus.UNAUTHORIZED, "LXD session required\n")
        try:
            claims = parse_session(values[0][7:], key)
            if not PROJECT.fullmatch(claims["sub"]):
                raise jwt.InvalidTokenError()
        except jwt.PyJWTError:
            return ws.respond(HTTPStatus.UNAUTHORIZED, "Invalid LXD session\n")
        ws.session = claims

    async def handle(ws):
        project = ws.session["sub"]
        if active.get(project, 0) >= 24 or sum(active.values()) >= 128:
            await ws.close(1013, "Connection limit")
            return
        active[project] = active.get(project, 0) + 1
        try:
            async with asyncio.timeout(max(0, ws.session["exp"] - time.time())):
                async with asyncio.timeout(8):
                    reader, writer = await asyncio.open_connection(address, upstream_port)
                await relay(ws, reader, writer)
        except (OSError, TimeoutError, WebSocketException):
            await ws.close(1011, "LXD connection closed")
        finally:
            active[project] -= 1
            if not active[project]:
                del active[project]

    async with serve(handle, "127.0.0.1", port, process_request=authorize, origins=[None],
                     max_size=CHUNK, compression=None):
        await asyncio.Future()


async def proxy(url, session, port):
    async def handle(reader, writer):
        try:
            async with connect(url, additional_headers={"Authorization": f"Bearer {session}"},
                               user_agent_header="MicroCloud-Bootstrap/1.0", max_size=CHUNK,
                               compression=None) as ws:
                await relay(ws, reader, writer)
        except (OSError, TimeoutError, WebSocketException):
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", port)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    server = commands.add_parser("serve")
    server.add_argument("--port", type=int, default=8081)
    client = commands.add_parser("proxy")
    client.add_argument("--enrollment", type=Path, required=True)
    client.add_argument("--port", type=int, default=18443)
    args = parser.parse_args()
    if args.mode == "serve":
        credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
        config = json.loads((credentials / "config.json").read_text())
        asyncio.run(gateway(config["direct_lxd"]["address"], session_key(credentials / "lxd-session.key"), args.port))
    else:
        enrollment = json.loads(args.enrollment.read_text())
        url = urlsplit(enrollment["gateway"])
        if url.scheme != "wss" or not url.hostname or url.path != "/v1/lxd" or (
                url.username or url.password or url.query or url.fragment):
            parser.error("Expected a secure LXD gateway endpoint")
        asyncio.run(proxy(enrollment["gateway"], enrollment["session"], args.port))


if __name__ == "__main__":
    main()
