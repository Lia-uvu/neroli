"""Unit tests for embedding API error reporting and retry behavior."""
from __future__ import annotations

import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import embedding  # noqa: E402


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _http_error(code: int, body: str, reason: str = "Bad Request") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://example.invalid/v1/embeddings",
        code=code,
        msg=reason,
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class EmbedApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env_patch = patch.dict(
            os.environ,
            {
                "CLAUDE_MEMORY_API_BASE_URL": "https://example.invalid/v1",
                "CLAUDE_MEMORY_API_KEY": "test-key",
            },
            clear=False,
        )
        self.cache_patch = patch.object(embedding, "CACHE_DIR", Path(self.tmp.name))
        self.env_patch.start()
        self.cache_patch.start()

    def tearDown(self) -> None:
        self.cache_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_transient_http_400_recovers_on_retry(self) -> None:
        calls: list[str] = []

        def fake_urlopen(req, timeout=120.0):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise _http_error(400, '{"message":"transient error"}')
            return _FakeResponse({"data": [{"embedding": [0.25, 0.75]}]})

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ) as mock_sleep:
            vec = embedding._embed_api("hello world", model="BAAI/bge-m3")

        self.assertEqual(vec, [0.25, 0.75])
        self.assertEqual(len(calls), 2)
        mock_sleep.assert_called_once_with(1.0)

    def test_exhausted_http_400_raises_runtime_error_with_truncated_body(self) -> None:
        long_body = "X" * 700
        calls = 0

        def fake_urlopen(_req, timeout=120.0):
            nonlocal calls
            calls += 1
            raise _http_error(400, long_body)

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ) as mock_sleep:
            with self.assertRaises(RuntimeError) as ctx:
                embedding._embed_api("sample text", model="BAAI/bge-m3")

        msg = str(ctx.exception)
        self.assertEqual(calls, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0])
        self.assertIn("HTTP 400", msg)
        self.assertIn("model=BAAI/bge-m3", msg)
        self.assertIn("chars=11", msg)
        self.assertIn("X" * 500, msg)
        self.assertNotIn("X" * 501, msg)

    def test_non_retryable_http_401_fails_immediately_with_body(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=120.0):
            nonlocal calls
            calls += 1
            raise _http_error(401, '{"error":"invalid api key"}', reason="Unauthorized")

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ) as mock_sleep:
            with self.assertRaises(RuntimeError) as ctx:
                embedding._embed_api("abc", model="BAAI/bge-m3")

        self.assertEqual(calls, 1)
        mock_sleep.assert_not_called()
        msg = str(ctx.exception)
        self.assertIn("HTTP 401", msg)
        self.assertIn("invalid api key", msg)

    def test_urlerror_retries_then_raises_runtime_error(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=120.0):
            nonlocal calls
            calls += 1
            raise urllib.error.URLError("connection reset")

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ) as mock_sleep:
            with self.assertRaises(RuntimeError) as ctx:
                embedding._embed_api("abc", model="BAAI/bge-m3")

        self.assertEqual(calls, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [1.0, 2.0])
        msg = str(ctx.exception)
        self.assertIn("model=BAAI/bge-m3", msg)
        self.assertIn("chars=3", msg)
        self.assertIn("connection reset", msg)

    def test_get_embedding_skips_retries_on_short_timeout(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=120.0):
            nonlocal calls
            calls += 1
            raise _http_error(400, "bad input")

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ) as mock_sleep:
            with self.assertRaises(RuntimeError):
                embedding.get_embedding("query text", backend="api", model="BAAI/bge-m3", timeout=8.0)

        self.assertEqual(calls, 1)
        mock_sleep.assert_not_called()

    def test_get_embedding_retries_on_default_timeout(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=120.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _http_error(400, "transient")
            return _FakeResponse({"data": [{"embedding": [1.0, 0.0]}]})

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ) as mock_sleep:
            vec = embedding.get_embedding("card text", backend="api", model="BAAI/bge-m3")

        self.assertEqual(vec, [1.0, 0.0])
        self.assertEqual(calls, 2)
        mock_sleep.assert_called_once_with(1.0)

    def test_remote_disconnected_retries_single_and_batch(self) -> None:
        calls = 0

        def fake_urlopen_single(_req, timeout=120.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise http.client.RemoteDisconnected(
                    "Remote end closed connection without response"
                )
            return _FakeResponse({"data": [{"embedding": [0.5, 0.5]}]})

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen_single):
            vec = embedding._embed_api("hello", model="BAAI/bge-m3", backoff_base=0.0)
        self.assertEqual(vec, [0.5, 0.5])
        self.assertEqual(calls, 2)

        calls = 0

        def fake_urlopen_batch(_req, timeout=120.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise http.client.RemoteDisconnected(
                    "Remote end closed connection without response"
                )
            return _FakeResponse(
                {"data": [{"index": 0, "embedding": [1.0, 0.0]}, {"index": 1, "embedding": [0.0, 1.0]}]}
            )

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen_batch):
            vecs = embedding._embed_api_batch(["a", "b"], model="BAAI/bge-m3", backoff_base=0.0)
        self.assertEqual(vecs, [[1.0, 0.0], [0.0, 1.0]])
        self.assertEqual(calls, 2)

    def test_get_embeddings_batch_does_not_fallback_on_timeout(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=30.0):
            nonlocal calls
            calls += 1
            raise TimeoutError("timed out")

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ):
            with self.assertRaises(embedding.EmbeddingTransportError):
                embedding.get_embeddings_batch(["a", "b"], backend="api", model="BAAI/bge-m3")

        self.assertEqual(calls, 3)

    def test_get_embeddings_batch_falls_back_on_http_400(self) -> None:
        def fake_urlopen(req, timeout=30.0):
            payload = json.loads(req.data.decode("utf-8"))
            if isinstance(payload["input"], list):
                raise _http_error(400, "bad batch")
            vec = [1.0, 0.0] if payload["input"] == "a" else [0.0, 1.0]
            return _FakeResponse({"data": [{"embedding": vec}]})

        with patch.object(embedding.urllib.request, "urlopen", side_effect=fake_urlopen), patch.object(
            embedding.time, "sleep"
        ):
            vecs = embedding.get_embeddings_batch(["a", "b"], backend="api", model="BAAI/bge-m3")

        self.assertEqual(vecs, {"a": [1.0, 0.0], "b": [0.0, 1.0]})


if __name__ == "__main__":
    unittest.main()
