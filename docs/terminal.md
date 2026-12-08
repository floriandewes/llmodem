# Terminal

The terminal controls the same service as the [web UI](web.md). Use it when you are already in a shell. A normal install includes it.

## Commands

```bash
.venv/bin/llmodem start          # run in the background and print the URLs
.venv/bin/llmodem status         # is it up, and where
.venv/bin/llmodem tui            # open the text interface; starts the service if needed
.venv/bin/llmodem tui --no-start # attach only when the service is already running
.venv/bin/llmodem stop           # shut it down
```

`./run.sh` opens the terminal the same way. Quitting it with `q` leaves the proxy running. `llmodem stop` shuts the service down, and so does `,` (comma) in the terminal. The `q` confirmation says this explicitly: it closes only the terminal UI, while the service, proxy, checker, and web UI keep running. The help screen (`h`) shows the same note.

## Keys

`Tab` and `Shift+Tab` move between Endpoints, Models, the access pane, and the log. Arrow keys move inside the current pane. `h` lists every key on screen.

| Key | Action |
| --- | --- |
| `n` | add an endpoint |
| `e` or Enter | edit the selected row |
| `x` | delete (asks first) |
| Space | enable or disable |
| `+` / `-` | move the row up or down |
| `m` | set the highlighted model as the default, or clear it if it already is (Models pane only) |
| `d` | enable or disable the highlighted model (Models pane only; it stays in the list) |
| `p` | park the selected model (models window; the model stays listed) |
| `s` | settings |
| `i` | open the selected request |
| `c` | chat through the proxy |
| `r` | probe every endpoint now |
| `l` | show or hide the log |
| `q` | close the terminal UI (the service keeps running; asks first, `y` to confirm) |
| `,` | quit the terminal UI and stop the background service (asks first, `y` to confirm) |

In the add form, `10.10.1.11:8000` becomes `http://10.10.1.11:8000/v1`, and the suggested name is `10.10.1.11:8000`.

Settings (`s`) match the web UI: what to do when a model is missing, the proxy token, the audio limits, and the upstream read/whole-request timeouts. The pages in the [web guide](web.md) describe what those controls do.
