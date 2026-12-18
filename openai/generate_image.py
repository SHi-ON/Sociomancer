"""Generate an image with no API key, using the local Codex login session.

This script talks to the ChatGPT backend through the same Codex
credentials the sibling scripts use, so there is nothing extra to set up
on a machine where Codex CLI is already logged in:

  - credential file: ``~/.codex/auth.json``, ``tokens.access_token`` plus
    ``tokens.account_id`` (same file as
    transcribe_chatgpt_audio.py:66 ``read_codex_session`` and
    delete_chatgpt_library_files.py:101 ``read_codex_access_token``)
  - headers: ``Authorization: Bearer <token>`` plus
    ``ChatGPT-Account-ID: <account id>`` (same headers as
    transcribe_chatgpt_audio.py:180-189 and
    delete_chatgpt_library_files.py:118-128)
  - errors: 401/403 becomes AuthError, 429 becomes RateLimitError with the
    Retry-After delay (same mapping as
    delete_chatgpt_library_files.py:131-186). The Codex call retries a 429
    up to RATE_LIMIT_MAX_ATTEMPTS tries in total, waiting the server
    Retry-After (capped at 300 s) between tries.
  - reference images: each --input file is sent as a Responses
    input_image data URL before the prompt text, so the result can keep
    the reference face. Codex path only.
  - concurrency: at most MAX_CONCURRENT_RUNS (3) live generations run at
    once across processes. Extra runs wait for a slot. Slot files sit
    next to the lock path (default in DEFAULT_LOCK_PATH, override with
    the IMAGEGEN_LOCK_PATH environment variable).

Backend image call, verified live 2026-11-24 (no browser, stdlib only):

  - POST ``https://chatgpt.com/backend-api/codex/responses`` with
    ``stream: true`` (server-sent events); ``input`` must be a list and
    ``stream`` must be true or the backend answers 400.
  - Driving model ``gpt-6.2-sol`` with
    ``tools: [{"type": "image_generation", "size": ..., "quality": ...}]``.
    The backend ran the generation with ``gpt-image-2-codex`` and
    streamed back an ``image_generation_call`` item whose ``result``
    field holds the PNG as base64. This script decodes it and either
    writes the file or reports its byte size and pixel dimensions.
  - The plain ``POST /backend-api/conversation`` path was tried and does
    NOT work headless: it answers 403 bot protection and its sentinel
    handshake demands Turnstile plus device attestation. The plain
    platform API (``POST /v1/images/generations``) rejects the Codex
    OAuth token with missing-scope 401s. The codex/responses path above
    is the one that works.

Examples:
  python generate_image.py "a red lighthouse at dusk" --out light.png --codex-auth
  python generate_image.py "a tabby cat astronaut" --size 1024x1536 --codex-auth
  python generate_image.py "a calm lake" --quality high --out lake.png --codex-auth
  python generate_image.py "a calm lake" --quality high --out lake.avif --format avif --codex-auth
  python generate_image.py "The same person as in the reference image, laughing in a bright office" --input rig.png --out thumb.png --codex-auth

Saving: --out is written by ffmpeg, the only image converter used here. The
image bytes go to a temporary folder outside the repo, ffmpeg converts that
file, and the result is moved into --out only if ffmpeg succeeds.
--format png (the default) re-encodes the PNG at maximum compression with
every pixel unchanged. --format avif writes one AV1 still frame with
libaom-av1 at the AVIF_* settings below. --out must end in the extension that
matches --format, and ffmpeg must be on PATH. Without --out nothing is saved.

Fallback without Codex credentials: set OPENAI_API_KEY and drop
--codex-auth to use the official Images endpoint
(POST /v1/images/generations), or pass --dry-run to preview either
request without calling anything.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:
    import fcntl
except ImportError:
    fcntl = None

BASE_URL = "https://chatgpt.com"
CODEX_RESPONSES_PATH = "/backend-api/codex/responses"
CODEX_ORIGINATOR = "codex_cli_rs"
CODEX_USER_AGENT = "codex_cli_rs/0.1.0"
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
DEFAULT_SIZE = "1024x1024"
SIZES = ("1024x1024", "1536x1024", "1024x1536", "auto")
QUALITIES = ("low", "medium", "high", "auto")
REQUEST_TIMEOUT = 120
IMAGE_TIMEOUT = 600
RATE_LIMIT_MAX_ATTEMPTS = 5
RATE_LIMIT_MAX_WAIT_SECONDS = 300.0
MAX_CONCURRENT_RUNS = 3
CONCURRENCY_POLL_SECONDS = 1.0
LOCK_PATH_ENV = "IMAGEGEN_LOCK_PATH"
DEFAULT_LOCK_PATH = "~/.cache/sociomancer/generate_image.lock"

API_BASE = "https://api.openai.com/v1"
GENERATIONS_PATH = "/images/generations"
DEFAULT_PLATFORM_MODEL = "gpt-image-1.5"

FORMATS = ("png", "avif")
DEFAULT_FORMAT = "png"
FFMPEG_TIMEOUT = 600

# PNG, written by ffmpeg's png encoder. -compression_level 9 is zlib's maximum
# (the zlib header reads FLEVEL=3; the default reads FLEVEL=2). -pred mixed lets
# each row pick the best of the five PNG filters, which gave the smallest file
# on the test fixture. Neither setting changes a pixel.
PNG_COMPRESSION_LEVEL = 9
PNG_PREDICTOR = "mixed"

# AVIF, written by ffmpeg's libaom-av1 encoder as one still frame. libaom is the
# encoder because it takes 4:4:4 and 10-bit input in this ffmpeg build; libsvtav1
# here lists only yuv420p and yuv420p10le.
AVIF_ENCODER = "libaom-av1"
# Chosen by a sweep over CRF 0 to 24, 8-bit and 10-bit, and 4:2:0 and 4:4:4, on a
# synthetic teal-gradient fixture with light grain. This is the highest-quality
# setting that clears PSNR >= 45 dB and SSIM >= 0.99 against the source (PSNR
# 80.3 dB, SSIM 1.000 there). CRF is libaom's quality dial (0 = best, 63 =
# smallest). 4:2:0 never cleared SSIM 0.99 on that fixture: its grain is
# independent per colour channel, and 4:2:0 keeps only a quarter of the chroma
# samples. 10-bit avoids the 8-bit rounding ceiling, about 47 dB even lossless.
AVIF_CRF = 0
AVIF_PIX_FMT = "yuv444p10le"
# Encoder effort, 0 slowest and most thorough to 8 fastest. 4 balances time and
# compression for a single image.
AVIF_CPU_USED = 4
# Full-range BT.709 YCbCr, tagged with BT.709 primaries and the sRGB transfer.
# The source PNG is sRGB, so the YUV the encoder sees and the tags in the file
# describe the same colours. Full range keeps all 256 levels of the dark gradient.
AVIF_MATRIX = "bt709"
AVIF_RANGE = "pc"
AVIF_SWS_FLAGS = "accurate_rnd+full_chroma_int"


class ImageError(Exception):
    """Base exception for image generation failures."""


class AuthError(ImageError):
    """Raised when the credentials are missing or rejected."""


class RateLimitError(ImageError):
    """Raised when the backend rate-limits requests."""

    def __init__(self, message: str, retry_after: float = 0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class GeneratedImage:
    image_bytes: bytes
    model: str
    width: int
    height: int


def default_lock_path() -> str:
    """Return the lock file base path, honoring the IMAGEGEN_LOCK_PATH override."""
    override = os.environ.get(LOCK_PATH_ENV)
    return os.path.expanduser(override if override else DEFAULT_LOCK_PATH)


class _RunSlot:
    """One held concurrency slot. release() frees it and is safe to call twice."""

    def __init__(self, fd: int, path: str, locked: bool) -> None:
        self._fd = fd
        self._path = path
        self._locked = locked
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            if self._locked and fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            if not self._locked:
                try:
                    os.unlink(self._path)
                except OSError:
                    pass


def _slot_pid_alive(path: str) -> bool:
    """True when the pid recorded in a fallback slot file still runs."""
    try:
        with open(path) as handle:
            pid = int(handle.read().strip() or "0")
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _try_acquire_slot() -> Optional[_RunSlot]:
    """Take one free slot without waiting, or return None when all are held."""
    base = default_lock_path()
    os.makedirs(os.path.dirname(os.path.abspath(base)), exist_ok=True)
    for slot in range(MAX_CONCURRENT_RUNS):
        path = f"{base}.{slot}"
        if fcntl is not None:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                continue
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
            return _RunSlot(fd, path, locked=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            if _slot_pid_alive(path):
                continue
            try:
                os.unlink(path)
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except OSError:
                continue
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        return _RunSlot(fd, path, locked=False)
    return None


@contextmanager
def concurrency_slots() -> Iterator[None]:
    """Hold one of MAX_CONCURRENT_RUNS generation slots, waiting until one frees."""
    slot = _try_acquire_slot()
    if slot is None:
        print(
            f"Waiting for a free image generation slot "
            f"(at most {MAX_CONCURRENT_RUNS} runs at once)...",
            file=sys.stderr,
        )
        while slot is None:
            time.sleep(CONCURRENCY_POLL_SECONDS)
            slot = _try_acquire_slot()
    try:
        yield
    finally:
        slot.release()


def read_codex_session() -> Tuple[str, Optional[str]]:
    """Read access token and account ID from a local Codex login session."""
    candidate = os.path.expanduser("~/.codex/auth.json")
    try:
        with open(candidate) as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as error:
        raise AuthError(
            f"Could not read the Codex session at {candidate}: {error}"
        ) from error
    tokens = payload.get("tokens") if isinstance(payload, dict) else None
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    account = tokens.get("account_id") if isinstance(tokens, dict) else None
    if not token or not isinstance(token, str):
        raise AuthError(f"No access token in the Codex session at {candidate}.")
    return token, str(account) if account else None


def discover_access_token(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Return a pre-fetched ChatGPT access token when present."""
    env = os.environ if env is None else env
    return env.get("CHATGPT_ACCESS_TOKEN")


def discover_api_key(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Return the OpenAI API key from the environment when present."""
    env = os.environ if env is None else env
    return env.get("OPENAI_API_KEY")


def _codex_headers(access_token: str, account_id: Optional[str]) -> Dict[str, str]:
    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": CODEX_USER_AGENT,
        "Authorization": f"Bearer {access_token}",
        "originator": CODEX_ORIGINATOR,
    }
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id
    return headers


def _retry_after_seconds(error: HTTPError) -> float:
    value = error.headers.get("Retry-After") if error.headers else None
    if not value:
        return 0
    try:
        return max(0.0, min(float(value), RATE_LIMIT_MAX_WAIT_SECONDS))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return 0
    return max(
        0.0, min(moment.timestamp() - time.time(), RATE_LIMIT_MAX_WAIT_SECONDS)
    )


def _codex_detail(error: HTTPError) -> str:
    try:
        raw = error.read().decode("utf-8", "replace")
    except Exception:
        return error.reason or "unknown error"
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw[:300] or error.reason or "unknown error"
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail[:300]
        inner = payload.get("error")
        if isinstance(inner, dict) and inner.get("message"):
            return str(inner["message"])[:300]
    return error.reason or "unknown error"


def _extract_image_b64(events: List[dict]) -> Tuple[str, str]:
    """Pull the base64 image and serving model out of SSE event payloads."""
    failure: Optional[str] = None
    serving = "codex-image"
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "response.created":
            response = event.get("response")
            if isinstance(response, dict):
                tools = response.get("tools")
                if isinstance(tools, list):
                    for tool in tools:
                        if (
                            isinstance(tool, dict)
                            and tool.get("type") == "image_generation"
                            and isinstance(tool.get("model"), str)
                            and tool["model"]
                        ):
                            serving = tool["model"]
        if kind == "response.failed":
            response = event.get("response")
            if isinstance(response, dict) and response.get("error"):
                failure = json.dumps(response["error"])[:300]
            else:
                failure = "The backend failed the image request."
        item = event.get("item")
        if isinstance(item, dict):
            event = item
            kind = event.get("type")
        if kind != "image_generation_call":
            continue
        if event.get("status") == "failed":
            failure = "The backend failed the image generation call."
            continue
        result = event.get("result")
        if isinstance(result, str) and result:
            model = event.get("model")
            if not isinstance(model, str) or not model:
                model = serving
            return result, model
    if failure:
        raise ImageError(f"Image generation failed: {failure}")
    raise ImageError("Image generation returned no image data.")


def _decode_image(encoded: object) -> bytes:
    if not isinstance(encoded, str) or not encoded:
        raise ImageError("Image response did not include base64 image data.")
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ImageError("Image response contained invalid image data.") from error


def image_dimensions(image: bytes) -> Tuple[int, int]:
    """Return (width, height) parsed from a PNG or JPEG header, no deps."""
    if image[:8] == b"\x89PNG\r\n\x1a\n" and len(image) >= 24:
        return struct.unpack(">II", image[16:24])
    if image[:2] == b"\xff\xd8":
        pos = 2
        while pos + 9 < len(image):
            if image[pos] != 0xFF:
                break
            marker = image[pos + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                height, width = struct.unpack(">HH", image[pos + 5 : pos + 9])
                return width, height
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                pos += 2
                continue
            length = struct.unpack(">H", image[pos + 2 : pos + 4])[0]
            if length < 2:
                break
            pos += 2 + length
    raise ImageError("Could not read image dimensions (not a PNG or JPEG).")


def _read_sse(response) -> List[dict]:
    """Read a streamed SSE body into a list of JSON event payloads."""
    events: List[dict] = []
    buffer = b""
    deadline = time.time() + IMAGE_TIMEOUT
    data_lines: List[str] = []

    def flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines)
        data_lines.clear()
        if raw.strip() in ("", "[DONE]"):
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            return
        if isinstance(payload, dict):
            events.append(payload)

    while True:
        if time.time() > deadline:
            raise ImageError("Image generation timed out.")
        chunk = response.read(65536)
        if not chunk:
            break
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            text = line.decode("utf-8", "replace").strip()
            if text == "":
                flush()
            elif text.startswith("data:"):
                data_lines.append(text[5:].strip())
    flush()
    return events


def _input_image_mime(data: bytes) -> Optional[str]:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def encode_input_image(path: str) -> str:
    """Read one --input file and return it as a base64 data URL for input_image."""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError as error:
        raise ImageError(
            f"Could not read the --input image {path}: {error}"
        ) from error
    mime = _input_image_mime(data)
    if mime is None:
        raise ImageError(
            f"The --input image {path} is not a PNG, JPEG or WebP file."
        )
    if mime != "image/webp":
        try:
            image_dimensions(data)
        except ImageError as error:
            raise ImageError(
                f"The --input image {path} is not readable: {error}"
            ) from error
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def codex_content(
    prompt: str, input_data_urls: Sequence[str]
) -> List[Dict[str, object]]:
    """Build the Responses user content: reference images first, then the prompt."""
    content: List[Dict[str, object]] = [
        {"type": "input_image", "image_url": url} for url in input_data_urls
    ]
    content.append({"type": "input_text", "text": prompt})
    return content


def generate_image_codex(
    access_token: str,
    account_id: Optional[str],
    prompt: str,
    model: str = DEFAULT_CODEX_MODEL,
    size: str = DEFAULT_SIZE,
    quality: Optional[str] = None,
    input_images: Optional[Sequence[str]] = None,
) -> GeneratedImage:
    """Generate one image through the ChatGPT backend, retrying 429s.

    input_images are reference image paths sent as input_image content
    before the prompt text. A 429 waits the server Retry-After (capped at
    RATE_LIMIT_MAX_WAIT_SECONDS), or a short backoff when the server sends
    none, and retries up to RATE_LIMIT_MAX_ATTEMPTS tries in total. At
    most MAX_CONCURRENT_RUNS live generations run at once across processes.
    """
    input_data_urls = [encode_input_image(path) for path in (input_images or [])]
    with concurrency_slots():
        attempt = 0
        while True:
            try:
                return _generate_image_codex_once(
                    access_token,
                    account_id,
                    prompt,
                    model=model,
                    size=size,
                    quality=quality,
                    input_data_urls=input_data_urls,
                )
            except RateLimitError as error:
                attempt += 1
                if attempt >= RATE_LIMIT_MAX_ATTEMPTS:
                    raise
                wait = min(
                    error.retry_after or 2**attempt,
                    RATE_LIMIT_MAX_WAIT_SECONDS,
                )
                print(
                    f"ChatGPT rate-limited the request. Retrying in {wait:g} s "
                    f"(attempt {attempt + 1} of {RATE_LIMIT_MAX_ATTEMPTS}).",
                    file=sys.stderr,
                )
                time.sleep(wait)


def _generate_image_codex_once(
    access_token: str,
    account_id: Optional[str],
    prompt: str,
    model: str = DEFAULT_CODEX_MODEL,
    size: str = DEFAULT_SIZE,
    quality: Optional[str] = None,
    input_data_urls: Sequence[str] = (),
) -> GeneratedImage:
    """One Codex image attempt. Raises RateLimitError on a 429."""
    if not prompt.strip():
        raise ImageError("Prompt must not be empty.")
    if size not in SIZES:
        raise ImageError(f"Size must be one of {', '.join(SIZES)}.")
    if quality is not None and quality not in QUALITIES:
        raise ImageError(f"Quality must be one of {', '.join(QUALITIES)}.")
    tool: Dict[str, object] = {"type": "image_generation", "size": size}
    if quality:
        tool["quality"] = quality
    body = {
        "model": model,
        "instructions": "You are an image generator. "
        "When asked for an image, call the image_generation tool.",
        "input": [
            {
                "role": "user",
                "content": codex_content(prompt, input_data_urls),
            }
        ],
        "tools": [tool],
        "stream": True,
        "store": False,
    }
    request = Request(
        f"{BASE_URL}{CODEX_RESPONSES_PATH}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers=_codex_headers(access_token, account_id),
    )
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            events = _read_sse(response)
    except HTTPError as error:
        if error.code in (401, 403):
            raise AuthError(
                "ChatGPT rejected the session (401/403). "
                "Log in again so the Codex session refreshes. "
                "On a server or VPN IP this can also be ChatGPT bot "
                "protection; run the script from your own machine instead."
            ) from error
        if error.code == 429:
            raise RateLimitError(
                "ChatGPT rate-limited the request. Wait and try again.",
                _retry_after_seconds(error),
            ) from error
        raise ImageError(
            f"ChatGPT POST {CODEX_RESPONSES_PATH} failed "
            f"({error.code}): {_codex_detail(error)}"
        ) from error
    except URLError as error:
        raise ImageError(f"Request to {CODEX_RESPONSES_PATH} failed: {error}") from error
    except TimeoutError as error:
        raise ImageError(
            f"ChatGPT POST {CODEX_RESPONSES_PATH} timed out."
        ) from error
    encoded, serving_model = _extract_image_b64(events)
    image_bytes = _decode_image(encoded)
    width, height = image_dimensions(image_bytes)
    return GeneratedImage(
        image_bytes=image_bytes, model=serving_model, width=width, height=height
    )


def _platform_request(
    method: str,
    path: str,
    api_key: str,
    body: Optional[Dict[str, object]] = None,
    retries: int = 3,
) -> Dict[str, object]:
    url = f"{API_BASE}{path}"
    data = json.dumps(body or {}).encode("utf-8") if body is not None else None
    request = Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    attempt = 0
    while True:
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                payload = json.load(response)
            if not isinstance(payload, dict):
                raise ImageError(f"Unexpected response from {url}.")
            return payload
        except HTTPError as error:
            if error.code == 401:
                raise AuthError(
                    "OpenAI rejected the API key (401). "
                    "Check OPENAI_API_KEY and try again."
                ) from error
            if error.code == 429 and attempt < retries:
                wait = _retry_after_seconds(error) or 2**attempt
                time.sleep(min(wait, RATE_LIMIT_MAX_WAIT_SECONDS))
                attempt += 1
                continue
            detail = _platform_error_detail(error)
            raise ImageError(
                f"OpenAI API {method} {path} failed ({error.code}): {detail}"
            ) from error
        except URLError as error:
            raise ImageError(f"Request to {url} failed: {error}") from error


def _platform_error_detail(error: HTTPError) -> str:
    try:
        payload = json.load(error)
    except (ValueError, OSError):
        return error.reason or "unknown error"
    if isinstance(payload, dict):
        inner = payload.get("error")
        if isinstance(inner, dict) and inner.get("message"):
            return str(inner["message"])
    return error.reason or "unknown error"


def generate_image_platform(
    api_key: str,
    prompt: str,
    model: str = DEFAULT_PLATFORM_MODEL,
    size: str = DEFAULT_SIZE,
    quality: Optional[str] = None,
) -> GeneratedImage:
    """Generate one image through the official Images endpoint."""
    if not prompt.strip():
        raise ImageError("Prompt must not be empty.")
    body: Dict[str, object] = {"model": model, "prompt": prompt, "size": size}
    if quality:
        body["quality"] = quality
    with concurrency_slots():
        payload = _platform_request("POST", GENERATIONS_PATH, api_key, body)
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        raise ImageError("Image generation returned no images.")
    first = data[0]
    if not isinstance(first, dict):
        raise ImageError("Image generation returned an invalid image.")
    image_bytes = _decode_image(first.get("b64_json"))
    width, height = image_dimensions(image_bytes)
    return GeneratedImage(
        image_bytes=image_bytes, model=model, width=width, height=height
    )


def check_output_path(out: str, fmt: str) -> None:
    """Reject an --out whose extension does not match --format, or whose folder is missing."""
    expected = f".{fmt}"
    if os.path.splitext(out)[1] != expected:
        raise ImageError(f"--out must end in {expected} for --format {fmt} (got {out}).")
    if os.path.isdir(out):
        raise ImageError(f"--out is an existing folder, not a file: {out}")
    folder = os.path.dirname(os.path.abspath(out))
    if not os.path.isdir(folder):
        raise ImageError(f"The folder for --out does not exist: {folder}")


def ffmpeg_binary() -> str:
    found = shutil.which("ffmpeg")
    if found is None:
        raise ImageError(
            "ffmpeg is not on PATH. Install ffmpeg to save --out files, or leave --out off."
        )
    return found


def ffmpeg_has_encoder(ffmpeg: str, name: str) -> bool:
    try:
        listing = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    pattern = rf"^\s*V\S*\s+{re.escape(name)}\s"
    return re.search(pattern, listing, re.MULTILINE) is not None


def check_saving(out: Optional[str], fmt: str) -> None:
    """Run the checks that must pass before any network call when --out is set."""
    if out is None:
        return
    check_output_path(out, fmt)
    ffmpeg = ffmpeg_binary()
    if fmt == "avif" and not ffmpeg_has_encoder(ffmpeg, AVIF_ENCODER):
        raise ImageError(
            f"ffmpeg has no {AVIF_ENCODER} encoder, so --format avif is unavailable."
        )


def _source_suffix(image_bytes: bytes) -> str:
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if image_bytes[:2] == b"\xff\xd8":
        return ".jpg"
    return ".img"


def png_ffmpeg_args(ffmpeg: str, source: str, target: str) -> List[str]:
    """One frame, source pixel format kept, maximum PNG compression."""
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        source,
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-c:v",
        "png",
        "-compression_level",
        str(PNG_COMPRESSION_LEVEL),
        "-pred",
        PNG_PREDICTOR,
        target,
    ]


def avif_ffmpeg_args(
    ffmpeg: str,
    source: str,
    target: str,
    crf: int = AVIF_CRF,
    pix_fmt: str = AVIF_PIX_FMT,
) -> List[str]:
    """One AV1 still frame in an AVIF file, full-range BT.709 with sRGB tags."""
    video_filter = (
        f"scale=out_color_matrix={AVIF_MATRIX}:out_range={AVIF_RANGE}"
        f":flags={AVIF_SWS_FLAGS},"
        f"setparams=colorspace={AVIF_MATRIX}:color_primaries=bt709"
        f":color_trc=iec61966-2-1:range={AVIF_RANGE}"
    )
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        source,
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-vf",
        video_filter,
        "-pix_fmt",
        pix_fmt,
        "-c:v",
        AVIF_ENCODER,
        "-still-picture",
        "1",
        "-b:v",
        "0",
        "-crf",
        str(crf),
        "-cpu-used",
        str(AVIF_CPU_USED),
        target,
    ]


_FFMPEG_TAG = re.compile(r"^(\[[^\]]*\]\s*)+")
_FFMPEG_ERROR_WORD = re.compile(r"error|invalid|could not|unable|unknown|no such", re.IGNORECASE)


def _ffmpeg_reason(stderr: str, returncode: int) -> str:
    """Pick the first error line from ffmpeg's log, without its [tag] prefixes."""
    lines = [_FFMPEG_TAG.sub("", line.strip()) for line in stderr.splitlines() if line.strip()]
    for line in lines:
        if _FFMPEG_ERROR_WORD.search(line):
            return line
    return lines[0] if lines else f"exit status {returncode}"


def _run_ffmpeg(args: List[str]) -> None:
    try:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=FFMPEG_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise ImageError("ffmpeg timed out while converting the image.") from error
    if result.returncode != 0:
        reason = _ffmpeg_reason(result.stderr, result.returncode)
        raise ImageError(f"ffmpeg could not convert the image: {reason}")


def save_image(image_bytes: bytes, out: str, fmt: str) -> None:
    """Write image_bytes to out as fmt, converting them with ffmpeg.

    The bytes go to a new temporary folder outside the repo. ffmpeg writes the
    converted file there, and only a successful result is moved to out, so a
    failed run never leaves a partial file or overwrites an existing one.
    """
    check_saving(out, fmt)
    ffmpeg = ffmpeg_binary()
    workdir = tempfile.mkdtemp(prefix="generate_image-")
    try:
        source = os.path.join(workdir, "source" + _source_suffix(image_bytes))
        with open(source, "wb") as handle:
            handle.write(image_bytes)
        staged = os.path.join(workdir, f"converted.{fmt}")
        if fmt == "png":
            _run_ffmpeg(png_ffmpeg_args(ffmpeg, source, staged))
        else:
            _run_ffmpeg(avif_ffmpeg_args(ffmpeg, source, staged))
        shutil.move(staged, out)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def resolve_codex_credentials(
    args: argparse.Namespace,
) -> Tuple[str, Optional[str]]:
    token = args.access_token or discover_access_token()
    account = args.account_id or os.environ.get("CHATGPT_ACCOUNT_ID")
    if token:
        return token, account
    if args.codex_auth:
        return read_codex_session()
    raise AuthError(
        "No ChatGPT credentials. Pass --codex-auth, or set "
        "CHATGPT_ACCESS_TOKEN (see the module docstring)."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate an image with Codex/ChatGPT credentials."
    )
    parser.add_argument("prompt", help="Text description of the image to generate.")
    parser.add_argument(
        "--model",
        default=None,
        help="Codex chat model driving generation "
        f"(default: {DEFAULT_CODEX_MODEL}); with --platform-key, the image "
        f"model (default: {DEFAULT_PLATFORM_MODEL}).",
    )
    parser.add_argument(
        "--size",
        default=DEFAULT_SIZE,
        help=f"Image size, one of {', '.join(SIZES)} (default: {DEFAULT_SIZE}).",
    )
    parser.add_argument(
        "--quality",
        default=None,
        help=f"Image quality, one of {', '.join(QUALITIES)} (default: API default).",
    )
    parser.add_argument(
        "--out",
        default=None,
        metavar="PATH",
        help="Save the image to this file, converted to --format with ffmpeg. "
        "The name must end in the --format extension.",
    )
    parser.add_argument(
        "--input",
        action="append",
        default=None,
        metavar="PATH",
        help="Reference image to send with the prompt. Repeatable. Sent as a "
        "Responses input_image on the Codex path, so the result can keep the "
        "reference face and identity. PNG, JPEG or WebP.",
    )
    parser.add_argument(
        "--format",
        choices=FORMATS,
        default=DEFAULT_FORMAT,
        help="File type for --out: png (default, re-encoded at maximum compression "
        "with every pixel unchanged) or avif (one AV1 still frame). "
        "Needs ffmpeg on PATH.",
    )
    parser.add_argument(
        "--codex-auth",
        action="store_true",
        help="Reuse the local Codex login session (same as the sibling scripts).",
    )
    parser.add_argument(
        "--access-token",
        default=None,
        help="ChatGPT access token (or set CHATGPT_ACCESS_TOKEN).",
    )
    parser.add_argument(
        "--account-id",
        default=None,
        help="ChatGPT account ID (or set CHATGPT_ACCOUNT_ID).",
    )
    parser.add_argument(
        "--platform-key",
        action="store_true",
        help="Use OPENAI_API_KEY with the official Images endpoint instead.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the request that would be sent without calling the API.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        check_saving(args.out, args.format)
    except ImageError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    use_platform = args.platform_key or (
        not args.codex_auth and not args.access_token and discover_access_token() is None
    )
    model = args.model or (
        DEFAULT_PLATFORM_MODEL if use_platform else DEFAULT_CODEX_MODEL
    )

    if args.input and use_platform:
        print(
            "error: --input needs the Codex path. "
            "Pass --codex-auth (or drop --platform-key).",
            file=sys.stderr,
        )
        return 2

    if args.dry_run:
        if use_platform:
            preview: Dict[str, object] = {
                "model": model,
                "prompt": args.prompt,
                "size": args.size,
            }
            if args.quality:
                preview["quality"] = args.quality
            print(f"POST {API_BASE}{GENERATIONS_PATH}")
            print(json.dumps(preview, indent=2))
        else:
            try:
                preview_urls = [
                    encode_input_image(path) for path in (args.input or [])
                ]
            except ImageError as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
            print(f"POST {BASE_URL}{CODEX_RESPONSES_PATH} (streaming SSE)")
            print(
                json.dumps(
                    {
                        "model": model,
                        "input": [
                            {
                                "role": "user",
                                "content": codex_content(
                                    args.prompt,
                                    ["<data URL omitted>"] * len(preview_urls),
                                ),
                            }
                        ],
                        "tools": [
                            {
                                "type": "image_generation",
                                "size": args.size,
                                **(
                                    {"quality": args.quality} if args.quality else {}
                                ),
                            }
                        ],
                    },
                    indent=2,
                )
            )
        print(f"Format: {args.format}")
        if args.out:
            print(f"Output: {os.path.abspath(args.out)} (converted by ffmpeg)")
        else:
            print("Output: none (pass --out to save the image)")
        print("Dry run. Nothing was generated.")
        return 0

    try:
        if use_platform:
            api_key = discover_api_key()
            if not api_key:
                print("error: OPENAI_API_KEY is not set.", file=sys.stderr)
                return 2
            image = generate_image_platform(
                api_key,
                args.prompt,
                model=model,
                size=args.size,
                quality=args.quality,
            )
        else:
            access_token, account_id = resolve_codex_credentials(args)
            image = generate_image_codex(
                access_token,
                account_id,
                args.prompt,
                model=model,
                size=args.size,
                quality=args.quality,
                input_images=args.input,
            )
    except ImageError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if args.out:
        try:
            save_image(image.image_bytes, args.out, args.format)
        except (ImageError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        print(
            f"Saved {os.path.getsize(args.out)} bytes as {args.format} "
            f"({image.width}x{image.height}) to {args.out} ({image.model})."
        )
    else:
        print(
            f"Generated {len(image.image_bytes)} bytes "
            f"({image.width}x{image.height}, {image.model})."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
