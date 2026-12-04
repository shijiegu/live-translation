"""Toy websocket client with independent sender and receiver tasks (same shape as src/stt.py).

Run the echo server first (see README.md), then: python learning_tutorials/echo_client.py
To run it: start the server in terminal 1 (python learning_tutorials/echo_server.py), then in terminal 2 run python learning_tutorials/echo_client.py.
"""
import asyncio

from websockets.asyncio.client import connect

URL = "ws://localhost:8765"
N_MESSAGES = 6
SEND_INTERVAL_S = 0.5


async def sender(ws) -> None:
    """Push a message every 0.5 s, whether or not any reply has arrived (like streaming audio chunks)."""
    for i in range(N_MESSAGES):
        # Alternate text and binary frames: str -> text frame, bytes -> binary frame.
        msg = f"message {i}" if i % 2 == 0 else f"audio-chunk {i}".encode()
        await ws.send(msg)
        print(f"[sender]   sent {msg!r}")
        await asyncio.sleep(SEND_INTERVAL_S)
    print("[sender]   done; closing connection")
    await ws.close()  # clean close (code 1000); this ends the receiver's `async for`


async def receiver(ws) -> None:
    """Print replies as they arrive, independent of what the sender is doing."""
    async for reply in ws:  # loop ends when the connection closes
        print(f"[receiver] got  {reply!r}")
    print("[receiver] connection closed")


async def main() -> None:
    async with connect(URL) as ws:
        print(f"connected to {URL}")
        send_t = asyncio.create_task(sender(ws))
        recv_t = asyncio.create_task(receiver(ws))
        await asyncio.gather(send_t, recv_t)


asyncio.run(main())
