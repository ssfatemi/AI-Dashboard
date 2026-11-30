#!/usr/bin/env python3
"""
AvalAI Panel - local server (Python standard library only, no pip install needed).

    python server.py                # http://127.0.0.1:8787
    python server.py --port 9000
    python server.py --no-browser

Layout
    server.py        this file (HTTP server, adapters, request log)
    models.json      model registry - edit it to add/change models and their parameters
    static/          the web panel (index.html, style.css, app.js)
    data/            config.json (API key), requests.jsonl (raw log), history.jsonl
    outputs/         every generated file, saved by date

The browser never sees your API key: it talks to this server, and this server
talks to AvalAI. The server only listens on 127.0.0.1 by default.

Extending later (agents / personal local APIs / history)
    * Every call goes through POST /api/run -> ADAPTERS[adapter](ctx). To add a new
      kind of call, write one function and register it in ADAPTERS.
    * ctx.call(...) is the only place that talks to AvalAI, so logging, key handling
      and error normalisation are shared by everything you add.
    * history.jsonl already receives one record per run, ready for a History tab.
"""
from __future__ import annotations

import argparse
import base64
import copy
import json
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
OUTPUT_DIR = ROOT / "outputs"
DATA_DIR = ROOT / "data"
MODELS_FILE = ROOT / "models.json"
CONFIG_FILE = DATA_DIR / "config.json"
LOG_FILE = DATA_DIR / "requests.jsonl"
HISTORY_FILE = DATA_DIR / "history.jsonl"

DEFAULT_BASE_URL = "https://api.avalai.ir/v1"  # mirror: https://api.avalapis.ir/v1
MAX_REQUEST_BYTES = 400 * 1024 * 1024
UPSTREAM_TIMEOUT = 900  # seconds; high-quality image generations can be slow

_file_lock = threading.Lock()


# --------------------------------------------------------------------------- config
def read_config() -> dict:
    cfg = {"base_url": DEFAULT_BASE_URL, "api_key": ""}
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text("utf-8")))
    except FileNotFoundError:
        pass
    except Exception as e:  # corrupted file: keep defaults, do not crash
        print(f"[warn] could not read {CONFIG_FILE}: {e}", file=sys.stderr)
    return cfg


def write_config(cfg: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _file_lock:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2), "utf-8")
        try:
            os.chmod(CONFIG_FILE, 0o600)
        except OSError:
            pass


def get_api_key() -> str:
    return os.environ.get("AVALAI_API_KEY") or read_config().get("api_key", "")


def get_base_url() -> str:
    return (os.environ.get("AVALAI_BASE_URL") or read_config().get("base_url") or DEFAULT_BASE_URL).rstrip("/")


def mask_key(key: str) -> str:
    if not key:
        return ""
    return key[:4] + "…" + key[-4:] if len(key) > 10 else "…"


# --------------------------------------------------------------------------- request log
_B64_RE = re.compile(r"^[A-Za-z0-9+/=\s]+$")


def summarize(obj, text_limit=20000):
    """Make a payload readable in the log: collapse base64 blobs, keep everything else verbatim."""
    if isinstance(obj, str):
        if obj.startswith("data:") and ";base64," in obj:
            head, _, b = obj.partition(";base64,")
            return f"{head};base64,<{len(b)} chars>"
        if len(obj) > 1500 and _B64_RE.match(obj[:2000]):
            return f"<base64 {len(obj)} chars>"
        if len(obj) > text_limit:
            return obj[:text_limit] + f"…[{len(obj) - text_limit} more chars]"
        return obj
    if isinstance(obj, dict):
        return {k: summarize(v, text_limit) for k, v in obj.items()}
    if isinstance(obj, list):
        return [summarize(v, text_limit) for v in obj]
    return obj


class RequestLog:
    def __init__(self, maxlen=500):
        self.items: deque = deque(maxlen=maxlen)
        self.lock = threading.Lock()
        self.counter = 0
        self._load_tail()

    def _load_tail(self):
        try:
            lines = LOG_FILE.read_text("utf-8").splitlines()[-200:]
        except FileNotFoundError:
            return
        for line in lines:
            try:
                e = json.loads(line)
                self.items.append(e)
                self.counter = max(self.counter, int(e.get("id", 0)))
            except Exception:
                continue

    def add(self, entry: dict) -> int:
        with self.lock:
            self.counter += 1
            entry["id"] = self.counter
            self.items.append(entry)
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                with open(LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
            return entry["id"]

    def list(self, since=0):
        with self.lock:
            return [e for e in self.items if e["id"] > since]

    def clear(self):
        with self.lock:
            self.items.clear()
            try:
                LOG_FILE.write_text("", "utf-8")
            except OSError:
                pass


LOG = RequestLog()


def curl_for(method, url, json_body, fields, files) -> str:
    parts = [f"curl -X {method} '{url}'", "-H 'Authorization: Bearer $AVALAI_API_KEY'"]
    if json_body is not None:
        parts.append("-H 'Content-Type: application/json'")
        parts.append("-d '" + json.dumps(summarize(json_body), ensure_ascii=False).replace("'", "'\\''") + "'")
    else:
        for k, v in fields or []:
            parts.append(f"-F '{k}={v}'".replace("\n", " "))
        for name, filename, _mime, _data in files or []:
            parts.append(f"-F '{name}=@{filename}'")
    return " \\\n  ".join(parts)


# --------------------------------------------------------------------------- upstream (AvalAI)
class UpstreamError(Exception):
    def __init__(self, message, status=None, body=None, log_id=None):
        super().__init__(message)
        self.message, self.status, self.body, self.log_id = message, status, body, log_id


class ClientError(Exception):
    """Bad request coming from the panel itself (validation)."""


def build_multipart(fields, files):
    boundary = "----avalai" + uuid.uuid4().hex
    out = bytearray()
    for name, value in fields:
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
    for name, filename, mime, data in files:
        safe = filename.replace('"', "'")
        out += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{safe}"\r\n'
            f"Content-Type: {mime or 'application/octet-stream'}\r\n\r\n"
        ).encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def _error_message(body: bytes) -> tuple[str, object]:
    text = body.decode("utf-8", "replace")
    try:
        j = json.loads(text)
    except Exception:
        return text.strip()[:600] or "Empty error response", text[:4000]
    err = j.get("error") if isinstance(j, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or json.dumps(err)
    elif isinstance(err, str):
        msg = err
    elif isinstance(j, dict):
        msg = j.get("message") or j.get("detail") or json.dumps(j)[:600]
    else:
        msg = str(j)[:600]
    return str(msg), j


def upstream(method, path, *, json_body=None, fields=None, files=None, timeout=UPSTREAM_TIMEOUT, note=""):
    """The ONLY function that talks to AvalAI. Logs every request. Returns (headers, body, log_id)."""
    url = get_base_url() + path
    entry = {
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "note": note,
        "method": method,
        "url": url,
        "request": {"headers": {"Authorization": "Bearer ***"}},
        "curl": curl_for(method, url, json_body, fields, files),
    }
    key = get_api_key()
    if not key:
        entry.update(status=None, error="No API key configured", response=None, elapsed_ms=0)
        lid = LOG.add(entry)
        raise UpstreamError("No API key configured. Open Settings and add your AvalAI key.", log_id=lid)

    headers = {"Authorization": f"Bearer {key}", "User-Agent": "avalai-panel/1.0", "Accept": "*/*"}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        entry["request"]["headers"]["Content-Type"] = "application/json"
        entry["request"]["body"] = summarize(json_body)
    elif fields is not None or files:
        data, ctype = build_multipart(fields or [], files or [])
        headers["Content-Type"] = ctype
        entry["request"]["headers"]["Content-Type"] = "multipart/form-data"
        entry["request"]["body"] = {
            "fields": {k: summarize(v) for k, v in (fields or [])},
            "files": [{"field": n, "filename": fn, "type": m, "bytes": len(d)} for n, fn, m, d in (files or [])],
        }

    t0 = time.time()
    status, rheaders, body, net_error = None, {}, b"", None
    try:
        req = urlrequest.Request(url, data=data, method=method, headers=headers)
        with urlrequest.urlopen(req, timeout=timeout) as r:
            status, rheaders, body = r.status, dict(r.headers), r.read()
    except urlerror.HTTPError as e:
        status, rheaders, body = e.code, dict(e.headers), e.read()
    except Exception as e:  # DNS, TLS, timeout, connection reset...
        net_error = f"{type(e).__name__}: {e}"
    elapsed = int((time.time() - t0) * 1000)
    entry["elapsed_ms"] = elapsed

    if net_error:
        entry.update(status=None, error=net_error, response=None)
        lid = LOG.add(entry)
        raise UpstreamError(f"Network error: {net_error}", log_id=lid)

    ctype = rheaders.get("Content-Type", rheaders.get("content-type", ""))
    resp = {"headers": {k: v for k, v in rheaders.items() if k.lower() in ("content-type", "retry-after") or k.lower().startswith(("x-", "openai-"))}}
    if "json" in ctype or body[:1] in (b"{", b"["):
        try:
            resp["body"] = summarize(json.loads(body.decode("utf-8")))
        except Exception:
            resp["body"] = body.decode("utf-8", "replace")[:4000]
    elif ctype.startswith("text/"):
        resp["body"] = body.decode("utf-8", "replace")[:20000]
    else:
        resp["body"] = {"binary": True, "content_type": ctype, "bytes": len(body)}
    entry["status"] = status
    entry["response"] = resp
    ok = 200 <= status < 300
    if not ok:
        msg, parsed = _error_message(body)
        entry["error"] = msg
        lid = LOG.add(entry)
        raise UpstreamError(msg, status=status, body=summarize(parsed), log_id=lid)
    lid = LOG.add(entry)
    return rheaders, body, lid


# --------------------------------------------------------------------------- registry
def load_registry() -> dict:
    data = json.loads(MODELS_FILE.read_text("utf-8"))
    sets = data.get("param_sets", {})
    models = []
    for m in data.get("models", []):
        m = copy.deepcopy(m)
        p = m.get("params")
        if isinstance(p, str):
            m["params"] = copy.deepcopy(sets.get(p, []))
        m.setdefault("params", [])
        m.setdefault("inputs", {})
        m.setdefault("supports", {})
        models.append(m)
    return {"models": models, "param_sets": sets}


def find_model(model_id):
    for m in load_registry()["models"]:
        if m["id"] == model_id:
            return m
    return None


# --------------------------------------------------------------------------- outputs
def sniff_ext(data: bytes, fallback="bin") -> str:
    if data.startswith(b"\x89PNG"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:3] == b"GIF":
        return "gif"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "mp3"
    if data[:4] == b"OggS":
        return "ogg"
    if data[:4] == b"fLaC":
        return "flac"
    return fallback


def save_output(data: bytes, model: str, idx: int, ext_hint="bin") -> dict:
    ext = sniff_ext(data, ext_hint)
    day = datetime.now().strftime("%Y-%m-%d")
    folder = OUTPUT_DIR / day
    folder.mkdir(parents=True, exist_ok=True)
    safe_model = re.sub(r"[^A-Za-z0-9._-]+", "_", model)[:40]
    name = f"{datetime.now().strftime('%H%M%S')}_{safe_model}_{idx}_{uuid.uuid4().hex[:4]}.{ext}"
    (folder / name).write_bytes(data)
    return {"name": name, "url": f"/outputs/{day}/{name}", "path": str((folder / name).relative_to(ROOT)), "bytes": len(data)}


def fetch_remote(url: str, timeout=120) -> bytes:
    req = urlrequest.Request(url, headers={"User-Agent": "avalai-panel/1.0"})
    with urlrequest.urlopen(req, timeout=timeout) as r:
        return r.read()


def image_outputs_from_value(value: str, model: str, start_idx: int, ext_hint="png") -> list[dict]:
    """value is a data: URI, an http(s) URL or raw base64."""
    outs = []
    if value.startswith("data:"):
        data = base64.b64decode(value.split(",", 1)[1])
    elif value.startswith("http"):
        try:
            data = fetch_remote(value)
        except Exception as e:
            return [{"type": "image", "url": value, "remote": True, "note": f"could not download a local copy: {e}"}]
    else:
        data = base64.b64decode(value)
    o = save_output(data, model, start_idx, ext_hint)
    o["type"] = "image"
    return [o]


# --------------------------------------------------------------------------- adapters
class Ctx:
    def __init__(self, model, reg, prompt, params, extra, files):
        self.model, self.reg, self.prompt = model, reg, prompt
        self.params, self.extra, self.files = params, extra, files
        self.log_ids: list[int] = []
        self.usage = None

    def call(self, *a, **kw):
        try:
            headers, body, lid = upstream(*a, **kw)
        except UpstreamError as e:
            if e.log_id:
                self.log_ids.append(e.log_id)
            raise
        self.log_ids.append(lid)
        return headers, body

    def call_json(self, *a, **kw):
        _h, body = self.call(*a, **kw)
        try:
            j = json.loads(body.decode("utf-8"))
        except Exception:
            raise UpstreamError("AvalAI returned a non-JSON response (see log).", log_id=self.log_ids[-1])
        if isinstance(j, dict) and j.get("usage"):
            self.usage = j["usage"]
        return j


def set_path(d: dict, path: str, value):
    parts = path.split(".")
    for p in parts[:-1]:
        d = d.setdefault(p, {})
    d[parts[-1]] = value


def deep_merge(a: dict, b: dict) -> dict:
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            deep_merge(a[k], v)
        else:
            a[k] = v
    return a


def split_params(ctx: Ctx):
    """-> (body_params, meta_params). Honors 'path' (nested) and target '_meta' from models.json."""
    specs = {p["name"]: p for p in (ctx.reg.get("params") or [])} if ctx.reg else {}
    body, meta = {}, {}
    for k, v in ctx.params.items():
        spec = specs.get(k, {})
        if spec.get("target") == "_meta":
            meta[k] = v
        else:
            set_path(body, spec.get("path") or k, v)
    return body, meta


def as_form_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return str(v)


def data_uri(f: dict) -> str:
    return f"data:{f['type'] or 'image/png'};base64," + base64.b64encode(f["bytes"]).decode()


def adapter_images(ctx: Ctx):
    body_params, _ = split_params(ctx)
    images = ctx.files.get("image", [])
    outs, extra_meta = [], {}
    if images:  # edit endpoint (multipart)
        merged = deep_merge(dict(body_params), ctx.extra)
        fields = [("model", ctx.model), ("prompt", ctx.prompt)] + [(k, as_form_value(v)) for k, v in merged.items()]
        field_name = "image" if len(images) == 1 else "image[]"
        files = [(field_name, f["name"], f["type"], f["bytes"]) for f in images]
        for m in ctx.files.get("mask", [])[:1]:
            files.append(("mask", m["name"], m["type"], m["bytes"]))
        j = ctx.call_json("POST", "/images/edits", fields=fields, files=files, note="image edit")
    else:  # generation (JSON)
        body = deep_merge({"model": ctx.model, "prompt": ctx.prompt, **body_params}, ctx.extra)
        j = ctx.call_json("POST", "/images/generations", json_body=body, note="image generation")
    items = j.get("data") if isinstance(j, dict) else None
    if not items:
        raise UpstreamError("Response contained no images (see log).", log_id=ctx.log_ids[-1], body=summarize(j))
    for i, it in enumerate(items):
        if it.get("b64_json"):
            outs += image_outputs_from_value(it["b64_json"], ctx.model, i, ctx.params.get("output_format", "png"))
        elif it.get("url"):
            outs += image_outputs_from_value(it["url"], ctx.model, i)
        if it.get("revised_prompt"):
            outs.append({"type": "text", "label": "Revised prompt", "text": it["revised_prompt"]})
    return outs


def _message_content_blocks(ctx: Ctx):
    images = ctx.files.get("image", [])
    if not images:
        return ctx.prompt
    blocks = [{"type": "text", "text": ctx.prompt}]
    for f in images:
        blocks.append({"type": "image_url", "image_url": {"url": data_uri(f)}})
    return blocks


_DATA_IMG_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+")


def adapter_chat_image(ctx: Ctx):
    body_params, _ = split_params(ctx)
    body = {
        "model": ctx.model,
        "messages": [{"role": "user", "content": _message_content_blocks(ctx)}],
        "modalities": ["image", "text"],
        **body_params,
    }
    deep_merge(body, ctx.extra)
    j = ctx.call_json("POST", "/chat/completions", json_body=body, note="chat image")
    try:
        msg = j["choices"][0]["message"]
    except Exception:
        raise UpstreamError("Unexpected response shape (see log).", log_id=ctx.log_ids[-1], body=summarize(j))
    outs, idx = [], 0
    for im in msg.get("images") or []:
        url = (im.get("image_url") or {}).get("url") if isinstance(im, dict) else None
        if url:
            outs += image_outputs_from_value(url, ctx.model, idx)
            idx += 1
    content = msg.get("content")
    text_parts = []
    if isinstance(content, list):
        for part in content:
            if part.get("type") == "text" and part.get("text"):
                text_parts.append(part["text"])
            elif part.get("type") == "image_url":
                u = (part.get("image_url") or {}).get("url")
                if u:
                    outs += image_outputs_from_value(u, ctx.model, idx)
                    idx += 1
    elif isinstance(content, str) and content.strip():
        found = _DATA_IMG_RE.findall(content)
        for u in found:
            outs += image_outputs_from_value(u, ctx.model, idx)
            idx += 1
        cleaned = re.sub(r"!\[[^\]]*\]\(" + _DATA_IMG_RE.pattern + r"\)", "", content)
        cleaned = _DATA_IMG_RE.sub("", cleaned).strip()
        if cleaned:
            text_parts.append(cleaned)
    if text_parts:
        outs.append({"type": "text", "label": "Model text", "text": "\n\n".join(text_parts)})
    if not any(o["type"] == "image" for o in outs):
        raise UpstreamError("The model returned no image (see log). It may have refused, or this model is not reachable via chat/completions on your account.",
                            log_id=ctx.log_ids[-1], body=summarize(j))
    return outs


def adapter_chat_text(ctx: Ctx):
    body_params, meta = split_params(ctx)
    messages = []
    if meta.get("system"):
        messages.append({"role": "system", "content": meta["system"]})
    messages.append({"role": "user", "content": _message_content_blocks(ctx)})
    body = deep_merge({"model": ctx.model, "messages": messages, **body_params}, ctx.extra)
    j = ctx.call_json("POST", "/chat/completions", json_body=body, note="text")
    try:
        content = j["choices"][0]["message"]["content"]
    except Exception:
        raise UpstreamError("Unexpected response shape (see log).", log_id=ctx.log_ids[-1], body=summarize(j))
    if isinstance(content, list):
        content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return [{"type": "text", "label": "Response", "text": content or ""}]


def adapter_audio_speech(ctx: Ctx):
    body_params, _ = split_params(ctx)
    body = deep_merge({"model": ctx.model, "input": ctx.prompt, **body_params}, ctx.extra)
    _h, data = ctx.call("POST", "/audio/speech", json_body=body, note="text to speech")
    o = save_output(data, ctx.model, 0, body.get("response_format", "mp3") if body.get("response_format") != "pcm" else "pcm")
    o["type"] = "audio"
    return [o]


def adapter_audio_transcribe(ctx: Ctx):
    audio = ctx.files.get("audio", [])
    if not audio:
        raise ClientError("Upload an audio file first.")
    body_params, _ = split_params(ctx)
    merged = deep_merge(dict(body_params), ctx.extra)
    fields = [("model", ctx.model)]
    if ctx.prompt:
        fields.append(("prompt", ctx.prompt))
    fields += [(k, as_form_value(v)) for k, v in merged.items()]
    f = audio[0]
    _h, data = ctx.call("POST", "/audio/transcriptions", fields=fields, files=[("file", f["name"], f["type"], f["bytes"])], note="transcription")
    text = data.decode("utf-8", "replace")
    try:
        j = json.loads(text)
        if isinstance(j, dict) and set(j) <= {"text", "usage"}:
            text = j.get("text", "")
            ctx.usage = j.get("usage")
        else:
            text = json.dumps(j, indent=2, ensure_ascii=False)
    except Exception:
        pass
    return [{"type": "text", "label": "Transcript", "text": text}]


ADAPTERS = {
    "images": adapter_images,
    "chat_image": adapter_chat_image,
    "chat_text": adapter_chat_text,
    "audio_speech": adapter_audio_speech,
    "audio_transcribe": adapter_audio_transcribe,
}


# --------------------------------------------------------------------------- run
def decode_files(raw: dict) -> dict:
    out = {}
    for kind, items in (raw or {}).items():
        out[kind] = []
        for it in items or []:
            b64 = it.get("data", "")
            if b64.startswith("data:"):
                b64 = b64.split(",", 1)[1]
            out[kind].append({"name": it.get("name") or f"{kind}.bin", "type": it.get("type") or "application/octet-stream", "bytes": base64.b64decode(b64)})
    return out


def handle_run(payload: dict) -> tuple[int, dict]:
    model = (payload.get("model") or "").strip()
    if not model:
        raise ClientError("No model selected.")
    reg = find_model(model)
    adapter = reg["adapter"] if reg else payload.get("adapter")
    if adapter not in ADAPTERS:
        raise ClientError(f"Unknown adapter '{adapter}'.")
    prompt = (payload.get("prompt") or "").strip()
    prompt_required = (reg or {}).get("prompt_required", adapter != "audio_transcribe")
    if prompt_required and not prompt:
        raise ClientError("Write a prompt first.")
    params = {k: v for k, v in (payload.get("params") or {}).items() if v not in ("", None)}
    extra = payload.get("extra") or {}
    if not isinstance(extra, dict):
        raise ClientError("Extra JSON must be an object.")
    files = decode_files(payload.get("files"))
    ctx = Ctx(model, reg, prompt, params, extra, files)

    t0 = time.time()
    record = {
        "id": uuid.uuid4().hex[:10],
        "ts": datetime.now().isoformat(timespec="seconds"),
        "model": model,
        "adapter": adapter,
        "prompt": prompt,
        "params": params,
        "extra": extra,
        "inputs": {k: [f["name"] for f in v] for k, v in files.items() if v},
    }
    try:
        outputs = ADAPTERS[adapter](ctx)
    except UpstreamError as e:
        record.update(ok=False, error=e.message, log_ids=ctx.log_ids)
        _append_history(record)
        return 502, {"ok": False, "error": {"message": e.message, "status": e.status, "body": e.body}, "log_ids": ctx.log_ids}
    elapsed = int((time.time() - t0) * 1000)
    record.update(ok=True, outputs=outputs, elapsed_ms=elapsed, log_ids=ctx.log_ids, usage=ctx.usage)
    _append_history(record)
    return 200, {"ok": True, "run_id": record["id"], "model": model, "outputs": outputs, "elapsed_ms": elapsed, "usage": ctx.usage, "log_ids": ctx.log_ids}


RESET_SCOPES = ("settings", "logs", "history", "outputs")


def _wipe_dir_contents(folder: Path) -> int:
    """Delete everything inside folder (never the folder's parent). Returns number of files removed."""
    import shutil
    folder = folder.resolve()
    if ROOT.resolve() not in folder.parents:  # safety: only ever inside the project directory
        raise RuntimeError(f"refusing to wipe {folder}")
    n = 0
    if not folder.exists():
        return 0
    for item in folder.iterdir():
        if item.is_dir():
            n += sum(1 for p in item.rglob("*") if p.is_file())
            shutil.rmtree(item, ignore_errors=True)
        else:
            try:
                item.unlink()
                n += 1
            except OSError:
                pass
    return n


def factory_reset(scopes) -> dict:
    """Delete saved state so the folder can be handed to someone else.
    settings = API key + base URL, logs = raw request log, history = run history,
    outputs = every generated image/audio file."""
    scopes = [s for s in scopes if s in RESET_SCOPES]
    removed = {}
    with _file_lock:
        if "settings" in scopes:
            removed["settings"] = int(CONFIG_FILE.exists())
            CONFIG_FILE.unlink(missing_ok=True)
        if "logs" in scopes:
            removed["logs"] = len(LOG.items)
            LOG.clear()
            LOG_FILE.unlink(missing_ok=True)
        if "history" in scopes:
            try:
                removed["history"] = len(HISTORY_FILE.read_text("utf-8").splitlines())
            except FileNotFoundError:
                removed["history"] = 0
            HISTORY_FILE.unlink(missing_ok=True)
        if "outputs" in scopes:
            removed["outputs"] = _wipe_dir_contents(OUTPUT_DIR)
    return removed


def _append_history(record: dict):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _file_lock, open(HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "AvalAIPanel/1.0"

    def log_message(self, fmt, *args):  # keep the console quiet; the panel has its own log
        pass

    # helpers
    def _send(self, status, body: bytes, ctype="application/json; charset=utf-8", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_REQUEST_BYTES:
            raise ClientError("Request too large.")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            raise ClientError("Body is not valid JSON.")

    def _static(self, base: Path, rel: str):
        target = (base / rel).resolve()
        if base.resolve() not in target.parents and target != base.resolve():
            return self._json({"error": "forbidden"}, 403)
        if not target.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    # routes
    def do_GET(self):
        url = urlparse(self.path)
        path = unquote(url.path)
        try:
            if path in ("/", "/index.html"):
                return self._static(STATIC_DIR, "index.html")
            if path.startswith("/static/"):
                return self._static(STATIC_DIR, path[len("/static/"):])
            if path.startswith("/outputs/"):
                return self._static(OUTPUT_DIR, path[len("/outputs/"):])
            if path == "/api/config":
                key = get_api_key()
                return self._json({"base_url": get_base_url(), "key_set": bool(key), "key_masked": mask_key(key),
                                   "key_from_env": bool(os.environ.get("AVALAI_API_KEY")), "default_base_url": DEFAULT_BASE_URL})
            if path == "/api/models":
                return self._json(load_registry())
            if path == "/api/remote-models":
                try:
                    _h, body, lid = upstream("GET", "/models", note="list models", timeout=60)
                    j = json.loads(body.decode("utf-8"))
                    return self._json({"ok": True, "models": j.get("data", j) if isinstance(j, dict) else j, "log_id": lid})
                except UpstreamError as e:
                    return self._json({"ok": False, "error": {"message": e.message, "status": e.status}, "log_ids": [e.log_id]}, 502)
            if path == "/api/logs":
                since = int((url.query.split("since=")[1].split("&")[0]) if "since=" in url.query else 0)
                return self._json({"logs": LOG.list(since)})
            if path == "/api/history":
                try:
                    lines = HISTORY_FILE.read_text("utf-8").splitlines()[-200:]
                except FileNotFoundError:
                    lines = []
                return self._json({"history": [json.loads(l) for l in lines if l.strip()]})
            return self._json({"error": "not found"}, 404)
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            payload = self._read_json()
            if path == "/api/run":
                status, result = handle_run(payload)
                return self._json(result, status)
            if path == "/api/reset":
                if payload.get("confirm") != "RESET":
                    raise ClientError('Type RESET to confirm.')
                removed = factory_reset(payload.get("scopes") or list(RESET_SCOPES))
                key = get_api_key()
                return self._json({"ok": True, "removed": removed, "key_set": bool(key), "key_from_env": bool(os.environ.get("AVALAI_API_KEY"))})
            if path == "/api/config":
                cfg = read_config()
                if "base_url" in payload and payload["base_url"].strip():
                    url = payload["base_url"].strip().rstrip("/")
                    if not url.startswith(("http://", "https://")):
                        raise ClientError("Base URL must start with http:// or https://")
                    cfg["base_url"] = url
                if payload.get("clear_key"):
                    cfg["api_key"] = ""
                elif payload.get("api_key", "").strip():
                    cfg["api_key"] = payload["api_key"].strip()
                write_config(cfg)
                key = get_api_key()
                return self._json({"ok": True, "base_url": get_base_url(), "key_set": bool(key), "key_masked": mask_key(key)})
            return self._json({"error": "not found"}, 404)
        except ClientError as e:
            return self._json({"ok": False, "error": {"message": str(e), "status": 400}}, 400)
        except Exception as e:
            return self._json({"ok": False, "error": {"message": f"{type(e).__name__}: {e}", "status": 500}}, 500)

    def do_DELETE(self):
        if urlparse(self.path).path == "/api/logs":
            LOG.clear()
            return self._json({"ok": True})
        return self._json({"error": "not found"}, 404)


def main():
    ap = argparse.ArgumentParser(description="AvalAI local panel")
    ap.add_argument("--host", default="127.0.0.1", help="keep 127.0.0.1 unless you know what you are doing (the panel can spend your credit)")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--reset", action="store_true", help="factory reset (delete API key, logs, history and generated files), then exit - run this before sending the folder to someone")
    ap.add_argument("--yes", action="store_true", help="with --reset: do not ask for confirmation")
    args = ap.parse_args()

    if args.reset:
        if not args.yes:
            try:
                answer = input("Delete API key, settings, logs, history and ALL generated files? Type RESET to confirm: ").strip()
            except EOFError:
                answer = ""
            if answer != "RESET":
                print("Cancelled (use --reset --yes to skip the question).")
                return
        removed = factory_reset(RESET_SCOPES)
        import shutil
        shutil.rmtree(ROOT / "__pycache__", ignore_errors=True)
        print("Factory reset done:", ", ".join(f"{k}: {v}" for k, v in removed.items()))
        if os.environ.get("AVALAI_API_KEY"):
            print("Note: AVALAI_API_KEY is set in your environment; that is not stored in this folder.")
        return

    for d in (DATA_DIR, OUTPUT_DIR):
        d.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    url = f"http://{args.host}:{args.port}"
    print(f"AvalAI Panel running at {url}   (Ctrl+C to stop)")
    if not get_api_key():
        print("No API key yet - add it in the panel (Settings) or set AVALAI_API_KEY.")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
