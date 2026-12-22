a CLI client for [ttyd-cli](https://tsl0922.github.io/ttyd/). connects like the browser page would, but streams to your terminal. might be useful as an SSH alternative if you can only expose HTTP (for example with [ngrok](https://ngrok.com/)). to quit, press Ctrl-]

# usage

## positional arguments
- `address` - server address, for example https://xxxx.ngrok-free.app or ws://host:7681

## options
- `-c` / `--credential` (followed by `username:password`) - HTTP Basic Auth credentials, if ttyd was started with --credential
- `-C` / `--ask-credential` - like -c, but prompt for the username and password
- `--auth-token` - explicit AuthToken value for the WS handshake (`base64(user:password)`)
