"""Stdlib unittest cases for generate_image.py. No network is used."""

import base64
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from unittest import mock
from urllib.error import HTTPError

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "generate_image", os.path.join(HERE, "generate_image.py")
)
gi = importlib.util.module_from_spec(SPEC)
sys.modules["generate_image"] = gi
SPEC.loader.exec_module(gi)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def http_429(retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTTPError(
        "https://chatgpt.com/backend-api/codex/responses",
        429,
        "Too Many Requests",
        headers,
        io.BytesIO(b"{}"),
    )


class FakeResponse:
    """Minimal urlopen response serving one SSE body."""

    def __init__(self, body):
        self._body = body
        self._pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        if size is None or size < 0:
            size = len(self._body) - self._pos
        chunk = self._body[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


def sse_body():
    created = {
        "type": "response.created",
        "response": {"tools": [{"type": "image_generation", "model": "gpt-image-2-codex"}]},
    }
    done = {
        "type": "response.completed",
        "item": {
            "type": "image_generation_call",
            "status": "completed",
            "model": "gpt-image-2-codex",
            "result": base64.b64encode(PNG_1X1).decode("ascii"),
        },
    }
    lines = []
    for event in (created, done):
        lines.append("data: " + json.dumps(event))
        lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


class GenerateImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.png_path = os.path.join(self.tmp.name, "ref.png")
        with open(self.png_path, "wb") as handle:
            handle.write(PNG_1X1)
        env = mock.patch.dict(
            os.environ,
            {gi.LOCK_PATH_ENV: os.path.join(self.tmp.name, ".imagegen.lock")},
        )
        env.start()
        self.addCleanup(env.stop)

    def test_encode_input_image_and_content_order(self):
        url = gi.encode_input_image(self.png_path)
        self.assertTrue(url.startswith("data:image/png;base64,"))
        content = gi.codex_content("hello", [url, url])
        self.assertEqual(
            [part["type"] for part in content],
            ["input_image", "input_image", "input_text"],
        )
        self.assertEqual(content[-1]["text"], "hello")

    def test_encode_input_image_rejects_missing_and_non_image(self):
        with self.assertRaises(gi.ImageError):
            gi.encode_input_image(os.path.join(self.tmp.name, "missing.png"))
        bad = os.path.join(self.tmp.name, "bad.png")
        with open(bad, "w") as handle:
            handle.write("not an image")
        with self.assertRaises(gi.ImageError):
            gi.encode_input_image(bad)

    def test_retry_after_seconds_capped_at_300(self):
        self.assertEqual(gi._retry_after_seconds(http_429(9999)), 300.0)
        self.assertEqual(gi._retry_after_seconds(http_429(120)), 120.0)
        self.assertEqual(gi._retry_after_seconds(http_429()), 0)

    def test_codex_retries_429_with_retry_after_then_succeeds(self):
        attempts = [http_429(7), http_429(9), FakeResponse(sse_body())]
        stderr = io.StringIO()
        with mock.patch.object(gi, "urlopen", side_effect=attempts) as urlopen, \
            mock.patch.object(gi.time, "sleep") as sleep, \
            redirect_stderr(stderr):
            image = gi.generate_image_codex(
                "token", "account", "draw a lighthouse",
                input_images=[self.png_path],
            )
        self.assertEqual((image.width, image.height), (1, 1))
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [7, 9])
        self.assertIn("Retrying in 7 s (attempt 2 of 5)", stderr.getvalue())
        body = json.loads(urlopen.call_args_list[-1].args[0].data)
        content = body["input"][0]["content"]
        self.assertEqual(
            [part["type"] for part in content], ["input_image", "input_text"]
        )
        self.assertTrue(
            content[0]["image_url"].startswith("data:image/png;base64,")
        )

    def test_codex_gives_up_after_five_tries(self):
        with mock.patch.object(
            gi, "urlopen", side_effect=[http_429() for _ in range(9)]
        ) as urlopen, mock.patch.object(gi.time, "sleep") as sleep, \
            redirect_stderr(io.StringIO()):
            with self.assertRaises(gi.RateLimitError):
                gi.generate_image_codex("token", None, "draw a lighthouse")
        self.assertEqual(urlopen.call_count, gi.RATE_LIMIT_MAX_ATTEMPTS)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list], [2, 4, 8, 16]
        )

    def test_concurrency_slots_cap_at_three(self):
        active = 0
        peak = 0
        lock = threading.Lock()
        barrier = threading.Barrier(5)

        def worker():
            nonlocal active, peak
            barrier.wait()
            with gi.concurrency_slots():
                with lock:
                    active += 1
                    peak = max(peak, active)
                threading.Event().wait(0.3)
                with lock:
                    active -= 1

        with mock.patch.object(gi, "CONCURRENCY_POLL_SECONDS", 0.02):
            threads = [threading.Thread(target=worker) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(peak, 3)

    def test_main_rejects_input_on_platform_path(self):
        with mock.patch.object(gi, "urlopen") as urlopen, \
            redirect_stderr(io.StringIO()):
            code = gi.main(
                ["a lighthouse", "--platform-key", "--input", self.png_path]
            )
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_main_dry_run_shows_input_image_without_data_url(self):
        stdout = io.StringIO()
        with mock.patch.object(gi, "urlopen") as urlopen, \
            redirect_stdout(stdout):
            code = gi.main(
                [
                    "same person, new pose",
                    "--codex-auth",
                    "--input",
                    self.png_path,
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 0)
        urlopen.assert_not_called()
        out = stdout.getvalue()
        self.assertIn('"type": "input_image"', out)
        self.assertNotIn(base64.b64encode(PNG_1X1).decode("ascii"), out)

    def test_main_dry_run_rejects_missing_input(self):
        with redirect_stderr(io.StringIO()):
            code = gi.main(
                [
                    "same person, new pose",
                    "--codex-auth",
                    "--input",
                    os.path.join(self.tmp.name, "missing.png"),
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 2)

    def test_parser_input_is_repeatable(self):
        args = gi.build_parser().parse_args(
            ["prompt", "--input", "a.png", "--input", "b.png"]
        )
        self.assertEqual(args.input, ["a.png", "b.png"])


if __name__ == "__main__":
    unittest.main()
