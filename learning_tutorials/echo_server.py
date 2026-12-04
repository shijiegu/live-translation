"""Tiny local websocket echo server for learning. Run: python echo_server.py"""
import asyncio
from websockets.asyncio.server import serve


async def handler(ws):
    print("client connected; handshake headers:", dict(ws.request.headers))
    async for msg in ws:
        kind = "binary" if isinstance(msg, bytes) else "text"
        print(f"got {kind} frame: {msg!r}")
        await ws.send(f"echo ({kind}): {msg!r}")
    print("client disconnected")


async def main():
    async with serve(handler, "localhost", 8765):
        print("listening on ws://localhost:8765")
        await asyncio.Future()


asyncio.run(main())
