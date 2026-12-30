"""Zero-secret Sprites 2 Connector Gateway client for CloseBooks.

Runs ONLY on `cb-bridge` (label `cb-vault`). No API key or OAuth token is ever
stored on disk or in environment variables: all requests route through
`http://sprite.internal/v1/gateway/<provider>/<connection_id>/<path>` without an
Authorization header.

Includes:
- Dynamic runtime discovery from `/v1/gateway/list`
- Box adapter with:
  * 95-second resilient retry for the ~55-80s hourly `:oauth_unreachable` window
  * Multipart upload (`POST upload/files/content`) with `attributes` strictly BEFORE `file`
  * Version update (`POST upload/files/{file_id}/content`) + version history (`GET 2.0/files/{id}/versions`)
  * Non-destructive comment probe (`POST 2.0/comments`) with graceful 403 detection
- Hot-swappable LLM adapter supporting DeepSeek (Custom API `api.deepseek.com`),
  Gemini (`generativelanguage.googleapis.com`), OpenRouter (`openrouter.ai`),
  OpenAI (`api.openai.com`), and Anthropic (`api.anthropic.com`).
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

DEFAULT_GATEWAY_ROOT = "http://sprite.internal/v1/gateway"

LLM_HOST_MAP: dict[str, str] = {
    "api.deepseek.com": "deepseek",
    "generativelanguage.googleapis.com": "gemini",
    "openrouter.ai": "openrouter",
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
}

DEFAULT_MODELS: dict[str, str] = {
    "deepseek": "deepseek-chat",
    "gemini": "gemini-2.5-flash",
    "openrouter": "deepseek/deepseek-chat",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-latest",
}


class GatewayError(RuntimeError):
    """Raised when a Sprites Connector Gateway call fails."""

    def __init__(self, message: str, status_code: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def build_box_multipart(
    filename: str,
    file_bytes: bytes,
    parent_folder_id: str | None = None,
    content_type: str = "application/octet-stream",
    boundary: str | None = None,
) -> tuple[bytes, str]:
    """Build a Box multipart/form-data payload with `attributes` strictly BEFORE `file`.

    For initial file creation (`upload/files/content`), pass `parent_folder_id`.
    For new file version upload (`upload/files/{file_id}/content`), `parent_folder_id`
    may be omitted (Box only requires `name` in attributes, or accepts parent too).
    """
    bnd = boundary or f"closebooks-{uuid.uuid4().hex}"
    attrs: dict[str, Any] = {"name": filename}
    if parent_folder_id is not None:
        attrs["parent"] = {"id": str(parent_folder_id)}
    attrs_json = json.dumps(attrs, separators=(",", ":")).encode("utf-8")

    parts: list[bytes] = [
        f"--{bnd}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="attributes"\r\n',
        b"Content-Type: application/json\r\n\r\n",
        attrs_json,
        b"\r\n",
        f"--{bnd}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8"),
        f"Content-Type: {content_type}\r\n\r\n".encode("ascii"),
        file_bytes,
        b"\r\n",
        f"--{bnd}--\r\n".encode("ascii"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={bnd}"


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract a JSON object cleanly even if a model wraps it in ```json fences."""
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from LLM, got {type(parsed).__name__}")
    return parsed


class SpritesGateway:
    """Client for calling Box and LLM connectors via the Sprites 2 internal gateway."""

    def __init__(
        self,
        gateway_root: str | None = None,
        urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.gateway_root = (
            gateway_root or os.environ.get("CLOSEBOOKS_GATEWAY_URL") or DEFAULT_GATEWAY_ROOT
        ).rstrip("/")
        self._urlopen = urlopen_fn
        self._sleep = sleep_fn
        self._connections_cache: list[dict[str, Any]] | None = None
        self._cache_ts: float = 0.0

    def list_connections(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh and self._connections_cache is not None and (now - self._cache_ts) < 30.0:
            return self._connections_cache
        url = f"{self.gateway_root}/list"
        req = urllib.request.Request(url, method="GET")
        try:
            with self._urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            raise GatewayError(f"gateway/list HTTP {exc.code}: {body[:200]}", exc.code, body) from exc
        except Exception as exc:
            raise GatewayError(f"gateway/list unreachable: {exc}") from exc

        conns = payload.get("connections", [])
        self._connections_cache = conns
        self._cache_ts = now
        return conns

    def find_box_connection(self) -> dict[str, Any]:
        for conn in self.list_connections():
            host = (conn.get("upstream_host") or "").lower()
            provider = (conn.get("provider") or conn.get("service") or "").lower()
            base = (conn.get("gateway_base_url") or "").lower()
            if host == "api.box.com" or provider == "box" or "/gateway/box/" in base:
                return conn
        raise GatewayError("No Box connector granted to this Sprite in /v1/gateway/list")

    def find_llm_connection(self, preferred_provider: str | None = None) -> tuple[str, dict[str, Any]]:
        pref = (preferred_provider or os.environ.get("CLOSEBOOKS_LLM_PROVIDER") or "").strip().lower()
        order = ["deepseek", "gemini", "openrouter", "openai", "anthropic"]
        if pref and pref in order:
            order = [pref] + [p for p in order if p != pref]

        discovered: dict[str, dict[str, Any]] = {}
        for conn in self.list_connections():
            host = (conn.get("upstream_host") or "").lower()
            provider = (conn.get("provider") or conn.get("name") or "").lower()
            for known_host, canonical in LLM_HOST_MAP.items():
                if known_host in host or provider == canonical:
                    discovered.setdefault(canonical, conn)

        for candidate in order:
            if candidate in discovered:
                return candidate, discovered[candidate]
        raise GatewayError(
            f"No supported LLM connector ({', '.join(order)}) granted to this Sprite in /v1/gateway/list"
        )

    # ------------------------------------------------------------------
    # Box Operations (with 95s `:oauth_unreachable` hourly-refresh retry)
    # ------------------------------------------------------------------
    def box_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        timeout: int = 35,
        on_retry: Callable[[int, str], None] | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        """Execute an unauthenticated-in-VM request through the Box gateway."""
        conn = self.find_box_connection()
        base = conn["gateway_base_url"].rstrip("/")
        clean_path = path.lstrip("/")
        url = f"{base}/{clean_path}"

        headers: dict[str, str] = {}
        data: bytes | None = raw_body
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif content_type:
            headers["Content-Type"] = content_type

        deadline = time.monotonic() + 95.0
        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            try:
                with self._urlopen(req, timeout=timeout) as resp:
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return resp.status, resp.read(), resp_headers
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", "replace") if exc.fp else ""
                is_oauth_refresh = exc.code in (500, 502, 503, 504) and (
                    "oauth_unreachable" in err_body or exc.code in (502, 503, 504)
                )
                if is_oauth_refresh and time.monotonic() < deadline:
                    if on_retry:
                        on_retry(attempt, f"Box OAuth refreshing ({exc.code}); retrying...")
                    self._sleep(min(6.0, 2.0 * attempt))
                    continue
                raise GatewayError(
                    f"Box {method} /{clean_path} failed with HTTP {exc.code}: {err_body[:240]}",
                    status_code=exc.code,
                    body=err_body,
                ) from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if time.monotonic() < deadline and attempt <= 4:
                    if on_retry:
                        on_retry(attempt, f"Box gateway transient timeout ({exc}); retrying...")
                    self._sleep(3.0 * attempt)
                    continue
                raise GatewayError(f"Box {method} /{clean_path} transport error: {exc}") from exc

    def box_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        on_retry: Callable[[int, str], None] | None = None,
    ) -> dict[str, Any]:
        _, raw, _ = self.box_request(method, path, json_body=json_body, on_retry=on_retry)
        return json.loads(raw.decode("utf-8")) if raw else {}

    def box_list_folder(
        self, folder_id: str = "0", on_retry: Callable[[int, str], None] | None = None
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        offset = 0
        limit = 100
        q_fid = urllib.parse.quote(str(folder_id), safe="")
        while True:
            page = self.box_json(
                "GET",
                f"2.0/folders/{q_fid}/items?fields=id,name,type,sha1,size,modified_at,sequence_id,etag&limit={limit}&offset={offset}",
                on_retry=on_retry,
            )
            batch = page.get("entries", [])
            entries.extend(batch)
            total = int(page.get("total_count", len(entries)))
            offset += len(batch)
            if not batch or offset >= total:
                return entries

    def box_ensure_folder(
        self, name: str, parent_id: str = "0", on_retry: Callable[[int, str], None] | None = None
    ) -> dict[str, Any]:
        for item in self.box_list_folder(parent_id, on_retry=on_retry):
            if item.get("type") == "folder" and item.get("name") == name:
                return item
        return self.box_json(
            "POST",
            "2.0/folders",
            json_body={"name": name, "parent": {"id": str(parent_id)}},
            on_retry=on_retry,
        )

    def box_download_file(
        self, file_id: str, on_retry: Callable[[int, str], None] | None = None
    ) -> bytes:
        q_fid = urllib.parse.quote(str(file_id), safe="")
        _, raw, _ = self.box_request("GET", f"2.0/files/{q_fid}/content", timeout=60, on_retry=on_retry)
        return raw

    def box_upload_file(
        self,
        parent_folder_id: str,
        filename: str,
        file_bytes: bytes,
        *,
        existing_file_id: str | None = None,
        content_type: str = "application/octet-stream",
        on_retry: Callable[[int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Upload a new file (`upload/files/content`) or new version (`upload/files/{id}/content`)."""
        if existing_file_id is None:
            for item in self.box_list_folder(parent_folder_id, on_retry=on_retry):
                if item.get("type") == "file" and item.get("name") == filename:
                    existing_file_id = str(item["id"])
                    break

        if existing_file_id:
            body, ctype = build_box_multipart(
                filename=filename,
                file_bytes=file_bytes,
                parent_folder_id=None,
                content_type=content_type,
            )
            q_fid = urllib.parse.quote(str(existing_file_id), safe="")
            path = f"upload/files/{q_fid}/content"
        else:
            body, ctype = build_box_multipart(
                filename=filename,
                file_bytes=file_bytes,
                parent_folder_id=parent_folder_id,
                content_type=content_type,
            )
            path = "upload/files/content"

        _, raw, _ = self.box_request(
            "POST", path, raw_body=body, content_type=ctype, timeout=60, on_retry=on_retry
        )
        parsed = json.loads(raw.decode("utf-8"))
        entries = parsed.get("entries") or []
        return entries[0] if entries else parsed

    def box_list_versions(
        self, file_id: str, on_retry: Callable[[int, str], None] | None = None
    ) -> list[dict[str, Any]]:
        """Return previous file versions from `GET 2.0/files/{id}/versions`.

        Note: Free Individual Box accounts retain only the latest version (returning `[]` or `403`
        on `/versions`), while still supporting in-place `POST upload/files/{id}/content` updates.
        """
        q_fid = urllib.parse.quote(str(file_id), safe="")
        try:
            data = self.box_json(
                "GET",
                f"2.0/files/{q_fid}/versions?fields=id,sha1,size,created_at,modified_at,version_number",
                on_retry=on_retry,
            )
            return data.get("entries", [])
        except GatewayError as exc:
            if exc.status_code in (403, 404):
                return []
            raise

    def box_try_comment(self, file_id: str, message: str) -> dict[str, Any]:
        """Attempt `POST 2.0/comments`. Gracefully returns status if gateway denies `/2.0/comments`."""
        try:
            res = self.box_json(
                "POST",
                "2.0/comments",
                json_body={"item": {"type": "file", "id": str(file_id)}, "message": message},
            )
            return {"supported": True, "comment_id": res.get("id"), "detail": "posted"}
        except GatewayError as exc:
            if exc.status_code in (403, 404, 405):
                return {
                    "supported": False,
                    "status_code": exc.status_code,
                    "detail": "gateway_policy_not_forwarded",
                }
            raise

    # ------------------------------------------------------------------
    # Hot-Swappable LLM JSON Completion (DeepSeek / Gemini / OpenRouter / OpenAI / Anthropic)
    # ------------------------------------------------------------------
    def llm_json_chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        preferred_provider: str | None = None,
        model_override: str | None = None,
        max_tokens: int = 900,
    ) -> tuple[dict[str, Any], dict[str, int], dict[str, str]]:
        """Request a structured JSON object from the active LLM connector."""
        provider, conn = self.find_llm_connection(preferred_provider)
        base = conn["gateway_base_url"].rstrip("/")
        model = model_override or os.environ.get("CLOSEBOOKS_LLM_MODEL") or DEFAULT_MODELS[provider]

        if provider == "gemini":
            url = f"{base}/v1beta/models/{urllib.parse.quote(model, safe='')}:generateContent"
            payload: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": max_tokens,
                    "responseMimeType": "application/json",
                },
            }
        elif provider == "anthropic":
            url = f"{base}/v1/messages"
            payload = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": 0.0,
                "system": system_prompt + "\nRespond ONLY with a single valid JSON object.",
                "messages": [{"role": "user", "content": user_prompt}],
            }
        else:
            # DeepSeek (`api.deepseek.com` -> `/chat/completions`), OpenRouter, OpenAI
            suffix = "/chat/completions" if provider == "deepseek" else "/v1/chat/completions"
            if base.endswith("/v1"):
                suffix = "/chat/completions"
            url = f"{base}{suffix}"
            payload = {
                "model": model,
                "temperature": 0.0,
                "max_tokens": max_tokens,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt + "\nReturn valid JSON."},
                    {"role": "user", "content": user_prompt},
                ],
            }

        raw_req = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if provider == "anthropic":
            headers["anthropic-version"] = "2023-06-01"

        last_err: Exception | None = None
        for attempt in range(3):
            req = urllib.request.Request(url, data=raw_req, headers=headers, method="POST")
            try:
                with self._urlopen(req, timeout=60) as resp:
                    reply = json.loads(resp.read().decode("utf-8"))
                return self._parse_llm_reply(provider, model, reply)
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", "replace") if exc.fp else ""
                last_err = GatewayError(
                    f"LLM ({provider}/{model}) HTTP {exc.code}: {err_body[:240]}",
                    status_code=exc.code,
                    body=err_body,
                )
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise last_err from exc
            except Exception as exc:
                last_err = GatewayError(f"LLM ({provider}/{model}) error: {exc}")
                if attempt == 2:
                    raise last_err from exc
            self._sleep(1.5 * (attempt + 1))

        raise last_err or GatewayError("LLM call failed")

    @staticmethod
    def _parse_llm_reply(
        provider: str, model: str, reply: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, int], dict[str, str]]:
        if provider == "gemini":
            candidates = reply.get("candidates") or []
            parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
            text = "".join(p.get("text", "") for p in parts)
            meta = reply.get("usageMetadata") or {}
            usage = {
                "prompt_tokens": int(meta.get("promptTokenCount", 0)),
                "completion_tokens": int(meta.get("candidatesTokenCount", 0)),
            }
        elif provider == "anthropic":
            blocks = reply.get("content") or []
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            u = reply.get("usage") or {}
            usage = {
                "prompt_tokens": int(u.get("input_tokens", 0)),
                "completion_tokens": int(u.get("output_tokens", 0)),
            }
        else:
            choices = reply.get("choices") or []
            text = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
            u = reply.get("usage") or {}
            usage = {
                "prompt_tokens": int(u.get("prompt_tokens", 0)),
                "completion_tokens": int(u.get("completion_tokens", 0)),
            }
        return extract_json_object(text), usage, {"provider": provider, "model": model}
