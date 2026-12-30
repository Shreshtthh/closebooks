"""Phase A local unit tests: Decimal rigor, Gateway Box/DeepSeek/Gemini handling, and BoxFS isolation."""
from __future__ import annotations

import io
import json
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from http.server import ThreadingHTTPServer

from bridge.boxfs_server import BatchStore, make_boxfs_handler
from bridge.gateway import GatewayError, SpritesGateway, build_box_multipart, extract_json_object
from worker.decimal_utils import fmt_usd, to_cents


class FakeHTTPResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestPhaseA(unittest.TestCase):
    def test_decimal_utils_forbids_floats_and_parses_exact_cents(self) -> None:
        with self.assertRaises(TypeError):
            to_cents(142.50)  # type: ignore[arg-type]

        self.assertEqual(to_cents("$1,342.60"), Decimal("1342.60"))
        self.assertEqual(to_cents(" (142.50) "), Decimal("-142.50"))
        self.assertEqual(to_cents("-48.60"), Decimal("-48.60"))
        self.assertEqual(fmt_usd(Decimal("-142.5")), "-$142.50")
        # Classic float drift check: 0.1 + 0.2 == 0.30 exact
        self.assertEqual(to_cents("0.10") + to_cents("0.20"), Decimal("0.30"))

    def test_box_multipart_places_attributes_strictly_before_file(self) -> None:
        body, ctype = build_box_multipart(
            filename="Reconciled_2026.xlsx",
            file_bytes=b"PK\x03\x04dummy-xlsx",
            parent_folder_id="98765",
            boundary="fixedboundary",
        )
        self.assertEqual(ctype, "multipart/form-data; boundary=fixedboundary")
        attr_pos = body.find(b'name="attributes"')
        file_pos = body.find(b'name="file"; filename="Reconciled_2026.xlsx"')
        self.assertGreater(attr_pos, 0)
        self.assertGreater(file_pos, attr_pos, "Box gateway requires attributes part BEFORE file part")
        self.assertIn(b'{"name":"Reconciled_2026.xlsx","parent":{"id":"98765"}}', body)

    def test_box_oauth_unreachable_retries_and_recovers(self) -> None:
        calls: list[str] = []
        sleeps: list[float] = []
        retries_logged: list[tuple[int, str]] = []

        def fake_urlopen(req: urllib.request.Request, timeout: float = 20) -> FakeHTTPResponse:
            calls.append(req.full_url)
            if req.full_url.endswith("/v1/gateway/list"):
                return FakeHTTPResponse(
                    200,
                    json.dumps(
                        {
                            "connections": [
                                {
                                    "provider": "box",
                                    "upstream_host": "api.box.com",
                                    "gateway_base_url": "http://sprite.internal/v1/gateway/box/conn_box1",
                                }
                            ]
                        }
                    ).encode(),
                )
            # Fail twice with the real Dec 29 Sprites Box hourly token expiry 500, then succeed
            if len(calls) <= 3:
                fp = io.BytesIO(b'{"error":"gateway error: :oauth_unreachable"}')
                raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, fp)  # type: ignore[arg-type]
            return FakeHTTPResponse(200, b'{"total_count":1,"entries":[{"id":"11","name":"Inbox","type":"folder"}]}')

        gw = SpritesGateway(urlopen_fn=fake_urlopen, sleep_fn=sleeps.append)
        items = gw.box_list_folder("0", on_retry=lambda n, msg: retries_logged.append((n, msg)))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "Inbox")
        self.assertEqual(len(retries_logged), 2)
        self.assertEqual(len(sleeps), 2)

    def test_box_comment_probe_gracefully_handles_gateway_403(self) -> None:
        def fake_urlopen(req: urllib.request.Request, timeout: float = 20) -> FakeHTTPResponse:
            if req.full_url.endswith("/v1/gateway/list"):
                return FakeHTTPResponse(
                    200,
                    json.dumps(
                        {
                            "connections": [
                                {
                                    "provider": "box",
                                    "upstream_host": "api.box.com",
                                    "gateway_base_url": "http://sprite.internal/v1/gateway/box/conn_box1",
                                }
                            ]
                        }
                    ).encode(),
                )
            fp = io.BytesIO(b'{"error":"forbidden - endpoint not allowed"}')
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, fp)  # type: ignore[arg-type]

        gw = SpritesGateway(urlopen_fn=fake_urlopen)
        probe = gw.box_try_comment("555", "Discrepancy note")
        self.assertFalse(probe["supported"])
        self.assertEqual(probe["status_code"], 403)

    def test_llm_adapter_supports_deepseek_and_hotswaps_to_gemini(self) -> None:
        # 1. DeepSeek Custom API (`api.deepseek.com` -> `/chat/completions`)
        seen_urls: list[str] = []

        def deepseek_urlopen(req: urllib.request.Request, timeout: float = 20) -> FakeHTTPResponse:
            seen_urls.append(req.full_url)
            self.assertNotIn("Authorization", req.headers)
            if req.full_url.endswith("/v1/gateway/list"):
                return FakeHTTPResponse(
                    200,
                    json.dumps(
                        {
                            "connections": [
                                {
                                    "provider": "custom_api",
                                    "upstream_host": "api.deepseek.com",
                                    "gateway_base_url": "http://sprite.internal/v1/gateway/custom_api/conn_ds",
                                }
                            ]
                        }
                    ).encode(),
                )
            return FakeHTTPResponse(
                200,
                json.dumps(
                    {
                        "choices": [{"message": {"content": "```json\n{\"matched\": true}\n```"}}],
                        "usage": {"prompt_tokens": 42, "completion_tokens": 9},
                    }
                ).encode(),
            )

        gw_ds = SpritesGateway(urlopen_fn=deepseek_urlopen)
        obj, usage, meta = gw_ds.llm_json_chat("sys", "usr")
        self.assertEqual(obj, {"matched": True})
        self.assertEqual(meta["provider"], "deepseek")
        self.assertTrue(seen_urls[-1].endswith("/conn_ds/chat/completions"))
        self.assertEqual(usage["prompt_tokens"], 42)

        # 2. Gemini hot-swap (`generativelanguage.googleapis.com`)
        def gemini_urlopen(req: urllib.request.Request, timeout: float = 20) -> FakeHTTPResponse:
            seen_urls.append(req.full_url)
            if req.full_url.endswith("/v1/gateway/list"):
                return FakeHTTPResponse(
                    200,
                    json.dumps(
                        {
                            "connections": [
                                {
                                    "provider": "gemini",
                                    "upstream_host": "generativelanguage.googleapis.com",
                                    "gateway_base_url": "http://sprite.internal/v1/gateway/gemini/conn_gem",
                                }
                            ]
                        }
                    ).encode(),
                )
            return FakeHTTPResponse(
                200,
                json.dumps(
                    {
                        "candidates": [{"content": {"parts": [{"text": '{"matched": "gemini_ok"}'}]}}],
                        "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 12},
                    }
                ).encode(),
            )

        gw_gem = SpritesGateway(urlopen_fn=gemini_urlopen)
        obj2, usage2, meta2 = gw_gem.llm_json_chat("sys", "usr")
        self.assertEqual(obj2, {"matched": "gemini_ok"})
        self.assertEqual(meta2["provider"], "gemini")
        self.assertIn(":generateContent", seen_urls[-1])
        self.assertEqual(usage2["completion_tokens"], 12)

    def test_boxfs_server_serves_staged_nonce_and_blocks_traversal(self) -> None:
        store = BatchStore()
        nonce = "run_20261230_abcdef123456"
        store.stage_batch(nonce, {"01_cloudhost_dec.pdf": b"%PDF-1.4 test"})

        with self.assertRaises(ValueError):
            store.stage_batch(nonce, {"../etc/passwd": b"bad"})

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_boxfs_handler(store))
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
                self.assertEqual(json.loads(r.read().decode())["service"], "boxfs")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/batch/{nonce}/manifest.json", timeout=5) as r:
                m = json.loads(r.read().decode())
                self.assertEqual(len(m["files"]), 1)
                self.assertEqual(m["files"][0]["name"], "01_cloudhost_dec.pdf")

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/batch/{nonce}/files/01_cloudhost_dec.pdf", timeout=5
            ) as r:
                self.assertEqual(r.read(), b"%PDF-1.4 test")

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/batch/wrong_nonce_12345678/manifest.json", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_extract_json_object_handles_markdown_fences(self) -> None:
        self.assertEqual(extract_json_object("Sure!\n```json\n{\"a\": 1}\n```\n"), {"a": 1})


if __name__ == "__main__":
    unittest.main()
