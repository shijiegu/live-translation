# Websocket echo server (learning toy)

A tiny local websocket server that echoes back every message it receives.
Use it to see handshakes, text/binary frames, and disconnects first-hand.
It is independent of the main app and uses only the `websockets` library
already installed in `.venv`.

## 1. Launch the server

From the project root (`live-translation/`), in **terminal 1**:

```
source .venv/bin/activate
python learning_tutorials/echo_server.py
```

You should see:

```
listening on ws://localhost:8765
```

Leave it running. Stop it with Ctrl-C.

## 2. Connect to the server

In a **second terminal**, from the project root:

```
source .venv/bin/activate
python -m websockets ws://localhost:8765
```

You should see `Connected to ws://localhost:8765.` Type a line and press
Enter: it is sent as one text frame, and the server's reply appears.
Exit with Ctrl-D or Ctrl-C.

## 3. What to observe

- **Terminal 1** prints the handshake headers once per connection
  (look for `Upgrade: websocket` and `Sec-WebSocket-Key`).
- Each line you type appears in terminal 1 as `got text frame: ...`.
- **Disconnect test:** press Ctrl-C in terminal 1 while the client is
  connected. The client reports the connection closed. This is the same
  event the real app's reconnect logic handles in `src/stt.py`.
- **Reconnect test:** restart the server and connect again.

## Troubleshooting

- `Address already in use`: an old server is still running on port 8765.
  Stop it, or change the port in `echo_server.py`.
- `command not found: python`: activate the venv first (`source .venv/bin/activate`).
