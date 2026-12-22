#!/usr/bin/env python3
import argparse
import asyncio
import base64
import getpass
import json
import os
import shutil
import signal
import ssl
import sys
import traceback
from urllib.parse import urlsplit, urlunsplit

try:
    import websockets
except ImportError:
    print("missing websockets library. install it with:")
    print("pip install websockets")
    exit(1)

try:
    import termios
    import tty
    HAVE_TERMIOS = True
except ImportError:
    HAVE_TERMIOS = False  # not on unix, so raw-mode input/exit handling won't work

# ttyd protocol command bytes
C_INPUT = "0"            # client -> server
C_RESIZE_TERMINAL = "1"  # client -> server

C_OUTPUT = "0"           # server -> client
C_SET_WINDOW_TITLE = "1" # server -> client
C_SET_PREFERENCES = "2"  # server -> client

ESCAPE_BYTE = 0x1D # Ctrl+], press it to force-quit if stuck


# turns a http(s)/ws(s)/bare host[:port] address into the ttyd ws(s)://*/ws URL
def to_ws_url(address):
    if "://" not in address:
        address = "http://" + address

    parts = urlsplit(address)
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(parts.scheme, "ws")
    path = parts.path.rstrip("/")

    if not path.endswith("/ws"):
        path = path + "/ws"

    return urlunsplit((scheme, parts.netloc, path, parts.query, ""))


# returns the origin header a browser would send
def to_origin(address):
    if "://" not in address:
        address = "http://" + address

    parts = urlsplit(address)
    http_scheme = "https" if parts.scheme in ("https", "wss") else "http"
    return f"{http_scheme}://{parts.netloc}"


BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


# resets the modes a TUI app may have left on if the session died under it
TERMINAL_RESET = (
    "\x1b7\x1b[<u\x1b8" # kitty keyboard protocol (else Ctrl-C may not work)
    "\x1b7\x1b[?1049l" # leave the alternate screen
    "\x1b7\x1b[<u\x1b[r\x1b[?6l\x1b8" # keyboard again, scroll region, origin mode
    "\x1b[0m\x1b(B\x0f" # colors, character set
    "\x1b[?25h\x1b[?7h\x1b[?5l" # cursor visible, line wrap, no reverse video
    "\x1b[?1l\x1b>\x1b[>4m" # normal arrow keys, keypad, modifier keys
    "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1015l" # mouse
    "\x1b[?1004l\x1b[?2004l" # focus events, bracketed paste
)


def get_term_size():
    size = shutil.get_terminal_size(fallback=(80, 24))
    return size.columns, size.lines


# forces http/1.1, not the default http/2 because otherwise we won't be able to send the "Upgrade" header
# browsers do this as well
async def connect_once(url, headers):
    common = dict(subprotocols=["tty"], max_size=None, ping_interval=20, ping_timeout=20)

    if url.startswith("wss://"):
        ctx = ssl.create_default_context()
        ctx.set_alpn_protocols(["http/1.1"])
        common["ssl"] = ctx

    try:
        # newer versions renamed it to "additional_headers"
        return await websockets.connect(url, additional_headers=headers, **common)
    except TypeError:
        return await websockets.connect(url, extra_headers=headers, **common)


def describe_invalid_status(exc):
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) or getattr(exc, "status_code", None)
    reason = getattr(resp, "reason_phrase", "") if resp else ""
    body = b""

    if resp is not None and getattr(resp, "body", None):
        body = resp.body

    return status, reason, body


async def connect(url, headers, credential):
    hdrs = dict(headers)
    if credential:
        hdrs["Authorization"] = "Basic " + base64.b64encode(credential.encode()).decode()

    try:
        return await connect_once(url, hdrs)
    except (websockets.exceptions.InvalidStatus, websockets.exceptions.InvalidStatusCode) as e:
        status, reason, body = describe_invalid_status(e)
        print(f"Server rejected the connection: HTTP {status} {reason}".rstrip(), file=sys.stderr)
        if body:
            print(body.decode(errors="replace")[:500], file=sys.stderr)

        raise


async def send_resize(ws):
    cols, rows = get_term_size()
    msg = C_RESIZE_TERMINAL + json.dumps({"columns": cols, "rows": rows})
    await ws.send(msg.encode())


# read raw bytes typed locally and forward them as INPUT frames
# returns `True` if the session was ended from this side (Ctrl+] or EOF)
async def pump_stdin(ws, loop, stop_event):
    fd = sys.stdin.fileno()
    queue = asyncio.Queue()

    def on_readable():
        data = os.read(fd, 4096)
        queue.put_nowait(data)
        if not data:
            loop.remove_reader(fd)

    loop.add_reader(fd, on_readable)
    try:
        while True:
            data = await queue.get()
            if not data or ESCAPE_BYTE in data:
                stop_event.set()
                return True
            await ws.send(C_INPUT.encode() + data)
    finally:
        loop.remove_reader(fd)


# reads frames from the server and write output to the real terminal
async def pump_output(ws, stop_event):
    try:
        async for message in ws:
            if isinstance(message, str):
                message = message.encode()
            if not message:
                continue
            cmd, payload = chr(message[0]), message[1:]
            if cmd == C_OUTPUT:
                sys.stdout.buffer.write(payload)
                sys.stdout.buffer.flush()
            elif cmd == C_SET_WINDOW_TITLE:
                title = payload.decode(errors="ignore")
                sys.stdout.write(f"\x1b]0;{title}\x07")
                sys.stdout.flush()
            elif cmd == C_SET_PREFERENCES:
                pass  # xterm.js display preferences pushed by the server, we can't apply them
    finally:
        stop_event.set()


async def watch_resize(ws, loop, stop_event):
    if not hasattr(signal, "SIGWINCH"):
        return
    resized = asyncio.Event()
    loop.add_signal_handler(signal.SIGWINCH, resized.set)
    while not stop_event.is_set():
        done, _ = await asyncio.wait(
            [asyncio.create_task(resized.wait()), asyncio.create_task(stop_event.wait())],
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_event.is_set():
            return
        resized.clear()
        await send_resize(ws)


# run one session. Returns True if it ended normally, False if it dropped.
async def run(args):
    url = to_ws_url(args.address)
    headers = {
        "ngrok-skip-browser-warning": "true",
        "Origin": to_origin(args.address),
        "User-Agent": BROWSER_USER_AGENT,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "websocket",
        "Sec-Fetch-Site": "same-origin",
    }

    print(f"Connecting to {url} ...", file=sys.stderr)
    ws = await connect(url, headers, args.credential)
    print(f"Connected (subprotocol={ws.subprotocol!r}).", file=sys.stderr)
    try:
        auth_token = args.auth_token
        if not auth_token and args.credential:
            # ttyd's WS-level auth check (separate from the HTTP Basic Auth that already succeeded)
            # it expects this AuthToken to be the same base64(user:pass) string used for the Authorization header
            auth_token = base64.b64encode(args.credential.encode()).decode()
        await ws.send(json.dumps({"AuthToken": auth_token or ""}).encode())
        await send_resize(ws)

        loop = asyncio.get_event_loop()
        stop_event = asyncio.Event()

        old_settings = None
        if HAVE_TERMIOS and sys.stdin.isatty():
            fd = sys.stdin.fileno()
            old_settings = termios.tcgetattr(fd)
            tty.setraw(fd)

        try:
            tasks = [
                asyncio.create_task(pump_stdin(ws, loop, stop_event), name="stdin"),
                asyncio.create_task(pump_output(ws, stop_event), name="output"),
                asyncio.create_task(watch_resize(ws, loop, stop_event), name="resize"),
            ]
            await stop_event.wait()
            for t in tasks:
                t.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if sys.stdout.isatty():
                sys.stdout.write(TERMINAL_RESET)
                sys.stdout.flush()
            if old_settings is not None:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
                sys.stdout.write("\r\n")

        # results[1] is None only when the server closed the connection normally.
        if results[1] is None:
            print(
                f"[connection closed by server: code={ws.close_code} reason={ws.close_reason!r}]",
                file=sys.stderr,
            )

        for t, r in zip(tasks, results):
            if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                print(f"[{t.get_name()} crashed]", file=sys.stderr)
                traceback.print_exception(type(r), r, r.__traceback__)

        quit_locally = results[0] is True
        closed_cleanly = ws.close_code == 1000 and not ws.close_reason
        return quit_locally or closed_cleanly
    finally:
        await ws.close()

# for a description
class LineWrapFormatter(argparse.HelpFormatter):
    def _fill_text(self, text, width, indent):
        fill = super()._fill_text
        return "\n".join(fill(line, width, indent) for line in text.splitlines())

def main():
    parser = argparse.ArgumentParser(
        formatter_class=LineWrapFormatter,
        description="a CLI client for ttyd (https://tsl0922.github.io/ttyd/). connects like the browser page would, but streams to your terminal. "
        "might be useful as an SSH alternative if you can only expose HTTP (for example with ngrok (https://ngrok.com/)). "
        "to quit press Ctrl-]\n\n"
        "developed by kasi kule Ana (https://kka.li.pona.la/en/)\n"
        "source code available at https://github.com/quanttum1/ttyd-cli"
    )
    parser.add_argument("address", help="ttyd server address, for example https://xxxx.ngrok-free.dev/ or ws://host:7681")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("-c", "--credential", metavar="user:password",
                         help="HTTP Basic Auth credentials, if ttyd was started with --credential")
    auth.add_argument("-C", "--ask-credential", action="store_true",
                      help="like -c, but prompt for the username and password")
    parser.add_argument("--auth-token", help="explicit AuthToken value for the WS handshake (base64(user:password))")
    args = parser.parse_args()

    if not HAVE_TERMIOS:
        print("WARNING: termios not available on this platform; raw keyboard mode "
              "and the Ctrl+] escape won't work.", file=sys.stderr)

    # the loop is outside of asyncio.run() so that Ctrl-C interrupts input().
    try:
        if args.ask_credential:
            # asked once, then reused for every reconnect.
            user = input("Username: ")
            args.credential = f"{user}:{getpass.getpass('Password: ')}"

        while True:
            try:
                if asyncio.run(run(args)):
                    return
            except (websockets.exceptions.InvalidStatus, websockets.exceptions.InvalidStatusCode):
                pass  # details already printed by connect()
            except OSError as e:
                print(f"connection failed: {e}", file=sys.stderr)
            except Exception:
                traceback.print_exc()

            input("\n[Press Enter to reconnect, or Ctrl-C to exit]")
    except (KeyboardInterrupt, EOFError):
        print(file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
