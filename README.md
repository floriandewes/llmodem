# llmodem

llmodem (buzzard) is a local switch for OpenAI-compatible model servers. Point your tools at one address. llmodem forwards each request to a backend that is online and serves that model.

There are two ways to control it. Most people use the **web UI** at [http://127.0.0.1:8080/](http://127.0.0.1:8080/). The same controls are in the **terminal**, with `llmodem tui`. Closing the browser or the terminal leaves the proxy running.

- Web UI — [guide](docs/web.md)
- Terminal — [guide](docs/terminal.md)

Your tools use the proxy at `http://127.0.0.1:8000/v1`.

## Run it

Python 3.11 or newer:

```bash
git clone https://github.com/floriandewes/llmodem-dev.git
cd llmodem-dev
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
.venv/bin/llmodem start
```

Open [http://127.0.0.1:8080/](http://127.0.0.1:8080/) and add your servers.

The terminal UI is an optional extra:

```bash
uv pip install --python .venv/bin/python -e '.[tui]'
.venv/bin/llmodem tui
```

`llmodem tui` starts the service if it is not already running. `./run.sh` opens the terminal the same way.

```bash
.venv/bin/llmodem status    # URLs and whether it is up
.venv/bin/llmodem stop      # shut the service down
```

To run it in a container, see [Docker](docs/docker.md).

## What your tools should use

Set the OpenAI base URL to `http://127.0.0.1:8000/v1`. Chat, embeddings, images, and speech-to-text all go through that listener.

llmodem picks an online backend that lists the requested model. If several do, it prefers the least busy. If that backend fails, it tries one other. Backends that are down are left alone.

In Settings you choose what happens when the model is not available: return a 404, or fall back to your default model and then the next model in your list. A client can also ask for the model name `default`. The same screen sets the upstream read and whole-request timeouts; a slow prefill is retried on the same host before llmodem considers a different model.

Settings live in `config.json` next to the checkout, or under `$LLMODEM_DIR` if you set it. The file is gitignored. Change it from the web UI or the terminal.
