# AI Panel

A small local web panel for using your AI API: pick a model, attach inputs, write a prompt, get the output.
Python standard library only - nothing to install.

## You Need to Purchase AI credits (using AvalAI or Openrouter works fine)

## Run

    python server.py

Opens http://127.0.0.1:8787. On first start, paste your API key in Settings
(or set the `AVALAI_API_KEY` environment variable instead).

Options: `--port 9000`, `--no-browser`. Mirror endpoint: set base URL to `https://api.avalapis.ir/v1` in Settings.
If you need a proxy/VPN, the server honours the usual `HTTPS_PROXY` environment variable.

## What is here

| Path | Purpose |
|---|---|
| `server.py` | Local server. The browser never sees your key; this talks to AvalAI. Listens on 127.0.0.1 only. |
| `models.json` | Model registry: which models appear, what inputs and parameters each has. Edit freely, it is re-read on every page load. |
| `static/` | The panel (HTML/CSS/JS). |
| `data/` | `config.json` (your key), `requests.jsonl` (raw log), `history.jsonl` (one record per run, for the future History tab). |
| `outputs/` | Every generated image/audio, saved by date. |

## Using it

* **Image models**: attach 0..N images. With images the edit endpoint is used (`/v1/images/edits`), without it generates (`/v1/images/generations`). Masks are supported where the model has them. "Use as input" on a result feeds it back in for iterative edits.
* **Extra JSON** box: any provider-specific field (e.g. `{"watermark": false}` for Seedream, `{"negative_prompt": "..."}`) is merged into the request body.
* **Check my models** asks AvalAI which models your key can use: green/red dots on the list, plus any new model on your account that is not in `models.json` (listed at the bottom with guessed defaults).
* **Logs** (top right): every request to AvalAI with the exact JSON/form fields sent, the response, status, timing, and a copyable cURL. Base64 blobs are shortened so the log stays readable. Errors open the log automatically.

## Sharing this folder with someone (factory reset)

Your API key, prompts, logs and generated images live inside this folder, so reset it before sending it:

* In the panel: **Settings → Factory reset…**, tick what to delete, type `RESET`.
* Or from a terminal: `python server.py --reset` (add `--yes` to skip the question).

This deletes `data/` (key, settings, logs, history) and everything in `outputs/`. It does not touch the `AVALAI_API_KEY` environment variable, if you use one. Each person then enters their own key.

## Model descriptions

Each model shows a short description plus capability chips (input/output, image count, mask). Descriptions come from the `"description"` field in `models.json`; edit them freely.

## Adding a model

Add an entry to `models.json`:

    {"id": "model-id-on-avalai", "label": "Nice name", "category": "image", "adapter": "images",
     "supports": {"edit": true}, "inputs": {"image": {"max": 4, "accept": ["image/png","image/jpeg"], "max_mb": 20}},
     "params": "images_generic"}

Adapters: `images`, `chat_image` (image output through chat/completions, e.g. Gemini image models), `chat_text` (text/vision), `audio_speech`, `audio_transcribe`.
`params` is either a shared set name from `param_sets` or an inline list.

## Extending later

All calls go through `POST /api/run` -> `ADAPTERS[name](ctx)` in `server.py`, and every upstream call goes through one function (`upstream`), so new features (your own agents, other local APIs, history view) get logging, key handling and error handling for free.
