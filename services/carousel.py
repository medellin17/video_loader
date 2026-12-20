"""
Instagram photo-carousel support.

yt-dlp only extracts video/audio streams, so a post made of photos fails with
"No video formats found". gallery-dl understands Instagram posts properly, so
it is used to enumerate the media of a post instead.

Design notes:
- gallery-dl is invoked as a subprocess with `-j` (JSON), so nothing but
  stdout parsing depends on its internals.
- Instagram serves WebP, which Telegram renders poorly, so images are
  converted to JPEG with Pillow.
- Every file lands in a per-request temp dir so cleanup is a single rmtree,
  exactly like services/downloader.py does for video.
"""

import asyncio
import json
import logging
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

import yt_dlp
from PIL import Image

from config import COOKIES_INST_PATH, DOWNLOAD_DIR
from services import proxies as proxy_pool

# Telegram refuses media groups larger than this.
MAX_MEDIA = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# WebP sources can be huge; shrink instead of failing the whole carousel.
MAX_DIMENSION = 2048
# Cap what we download: a malicious/huge post should not eat the disk.
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
# A post that stalls this long is treated as a timeout instead of hanging
# the bot forever.
GALLERY_TIMEOUT = 45


class CarouselError(Exception):
    pass


def _build_args() -> list[str]:
    """
    gallery-dl arguments.

    Deliberately command-line flags rather than a YAML config on stdin: with
    `-j` plus a stdin config, gallery-dl blocks indefinitely on this host.
    """
    args = [
        "-m", "gallery_dl",
        "-j",
        "--no-download",
        # Be gentle: Instagram throttles bursts aggressively.
        "--sleep", "1-2",
        "--sleep-request", "1-2",
        "--no-input",
    ]
    if COOKIES_INST_PATH and Path(COOKIES_INST_PATH).exists():
        args += ["--cookies", str(COOKIES_INST_PATH)]
        # NOTE: cookies are mandatory here — gallery-dl logged out gets
        # redirected to the Instagram login page for most posts. That also
        # means a checkpointed session (see services/health.py) breaks
        # carousels entirely, unlike videos, which fall back to logged out.
    return args


def _media_urls_from_stream(raw: str) -> list[str]:
    """
    Parse gallery-dl's `-j` output.

    Code 2 is the post metadata dict; codes >2 are the individual media URLs.
    We only want the media items, in post order.
    """
    try:
        events = json.loads(raw)
    except json.JSONDecodeError as e:
        raise CarouselError(f"gallery-dl returned invalid JSON: {e}") from e

    urls: list[str] = []
    for event in events:
        if not (isinstance(event, list) and len(event) >= 2):
            continue
        code, payload = event[0], event[1]
        if code > 2 and isinstance(payload, str) and payload.startswith(("http://", "https://")):
            urls.append(payload)
    return urls


def _meta_from_stream(raw: str) -> dict:
    """Pull a few useful fields out of the code-2 metadata record."""
    meta: dict = {}
    try:
        events = json.loads(raw)
    except json.JSONDecodeError:
        return meta

    for event in events:
        if (isinstance(event, list) and len(event) >= 2
                and event[0] == 2 and isinstance(event[1], dict)):
            m = event[1]
            username = m.get("username")
            fullname = m.get("fullname")
            meta = {
                "author": fullname or username or "Unknown",
                "caption": (m.get("description") or "").strip(),
                "count": m.get("count"),
            }
            break
    return meta


def _best_image_url(media: dict) -> str | None:
    """Pick the largest image candidate from a yt-dlp media/entry dict."""
    thumbnails = [
        t for t in (media.get("thumbnails") or [])
        if isinstance(t, dict) and isinstance(t.get("url"), str)
    ]
    if not thumbnails:
        return None
    # yt-dlp orders thumbnails from lowest to highest preference. Instagram
    # candidates often omit dimensions, so the last item wins ties.
    return max(
        enumerate(thumbnails),
        key=lambda pair: (
            (pair[1].get("width") or 0) * (pair[1].get("height") or 0),
            pair[0],
        ),
    )[1]["url"]


def _extract_public_info(url: str, proxy: str | None = None) -> dict | None:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignore_no_formats_error": True,
        "socket_timeout": 30,
        "retries": 2,
    }
    if proxy:
        opts["proxy"] = proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def _photo_urls_from_info(info: dict | None) -> tuple[list[str], dict]:
    if not info:
        return [], {}

    if info.get("_type") == "playlist":
        media_items = list(info.get("entries") or [])
    else:
        media_items = [info]

    urls: list[str] = []
    for item in media_items:
        if isinstance(item, dict):
            image_url = _best_image_url(item)
            if image_url:
                urls.append(image_url)

    meta = {
        "author": info.get("uploader") or info.get("channel") or "Unknown",
        "caption": (info.get("description") or "").strip(),
        "count": len(urls),
    }
    return urls, meta


def _public_photo_urls(url: str) -> tuple[list[str], dict]:
    """
    Extract public Instagram photo/carousel URLs without cookies.

    yt-dlp's logged-out GraphQL query already returns image_versions2
    candidates for photo posts inside `thumbnails` (and carousel_media as a
    playlist); normally it only fails afterwards because there are no video
    formats, so `ignore_no_formats_error` lets the metadata through.
    If the host IP is rate-limited, retry through the optional proxy pool.
    """
    try:
        return _photo_urls_from_info(_extract_public_info(url))
    except Exception as e:
        if not proxy_pool.looks_rate_limited(str(e)):
            raise
        last_error = e
        logging.warning(
            "Instagram public metadata direct failed (%s); trying proxies",
            str(e)[:160],
        )

    for proxy in proxy_pool.proxy_attempts():
        label = proxy_pool.proxy_label(proxy)
        try:
            logging.info("Instagram public metadata via proxy %s", label)
            return _photo_urls_from_info(_extract_public_info(url, proxy=proxy))
        except Exception as e:
            last_error = e
            logging.warning(
                "Instagram proxy %s failed: %s", label, str(e)[:160]
            )
    raise last_error


def _has_session_cookie() -> bool:
    """True only when the cookie file actually contains an Instagram sessionid."""
    if not COOKIES_INST_PATH or not Path(COOKIES_INST_PATH).exists():
        return False
    try:
        lines = Path(COOKIES_INST_PATH).read_text(errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#") or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5] == "sessionid":
            return True
    return False


def _download(url: str, dest: Path) -> int:
    """Fetch one image with a size cap, return bytes written."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/140.0.0.0 Safari/537.36",
                 "Referer": "https://www.instagram.com/"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        declared = resp.headers.get("Content-Length")
        if declared and int(declared) > MAX_DOWNLOAD_BYTES:
            raise CarouselError("image too large")
        data = resp.read(MAX_DOWNLOAD_BYTES + 1)
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise CarouselError("image too large")
    dest.write_bytes(data)
    return len(data)


def _to_jpeg(src: Path, dest: Path) -> int:
    """Normalise to JPEG within Telegram's limits. Returns file size."""
    with Image.open(src) as im:
        im.load()
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")

        if max(im.size) > MAX_DIMENSION:
            im.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.LANCZOS)

        quality = 92
        while True:
            im.save(dest, "JPEG", quality=quality, optimize=True)
            size = dest.stat().st_size
            if size <= MAX_IMAGE_BYTES or quality <= 55:
                break
            quality -= 12

    if dest.stat().st_size > MAX_IMAGE_BYTES:
        raise CarouselError("converted image exceeds Telegram limit")
    return dest.stat().st_size


async def _gallery_dl_media(url: str) -> tuple[list[str], dict]:
    """Use gallery-dl (with cookies) for private/gated posts."""
    # Use this venv's own interpreter: a bare "python3" may point at a
    # different version without gallery-dl/Pillow installed.
    proc = await asyncio.create_subprocess_exec(
        sys.executable, *_build_args(), url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(Path(__file__).parent.parent),
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=GALLERY_TIMEOUT
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise CarouselError("Instagram did not respond in time") from None

    raw = stdout.decode(errors="replace")
    if proc.returncode != 0:
        raise CarouselError(
            f"gallery-dl failed: {stderr.decode(errors='replace').strip()[:200]}"
        )

    media_urls = _media_urls_from_stream(raw)
    if not media_urls:
        raise CarouselError("no media found in post")
    return media_urls, _meta_from_stream(raw)


async def _download_images(media_urls: list[str], meta: dict) -> dict:
    """Download/convert selected image URLs into a per-request temp dir."""
    tmpdir = Path(tempfile.mkdtemp(dir=DOWNLOAD_DIR, prefix="car_"))
    loop = asyncio.get_event_loop()

    def _work() -> list[Path]:
        paths: list[Path] = []
        for idx, media_url in enumerate(media_urls[:MAX_MEDIA]):
            raw_path = tmpdir / f"raw_{idx}"
            jpg_path = tmpdir / f"{idx:02d}.jpg"
            try:
                _download(media_url, raw_path)
                _to_jpeg(raw_path, jpg_path)
            except Exception as e:
                logging.warning("Skipping carousel item %d: %s", idx, e)
                raw_path.unlink(missing_ok=True)
                jpg_path.unlink(missing_ok=True)
                continue
            raw_path.unlink(missing_ok=True)
            paths.append(jpg_path)
        return paths

    try:
        paths = await loop.run_in_executor(None, _work)
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise

    if not paths:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise CarouselError("all media items failed to download")

    return {
        "paths": [str(p) for p in paths],
        "tmpdir": str(tmpdir),
        "author": meta.get("author", "Unknown"),
        "caption": meta.get("caption", ""),
        "skipped": max(0, len(media_urls) - MAX_MEDIA),
    }


async def download_carousel(url: str) -> dict:
    """
    Download an Instagram photo post.

    Public photo posts/carousels are fetched anonymously via yt-dlp's
    logged-out GraphQL metadata; gallery-dl with cookies is the fallback for
    posts that are only visible to a session.

    Returns a dict with 'paths' (list of jpg paths), 'tmpdir', 'author',
    'caption'. Raises CarouselError on any failure.
    """
    loop = asyncio.get_event_loop()
    errors: list[str] = []

    try:
        media_urls, meta = await loop.run_in_executor(None, _public_photo_urls, url)
    except Exception as e:
        media_urls, meta = [], {}
        errors.append(f"public: {e}")

    if not media_urls:
        if _has_session_cookie():
            try:
                media_urls, meta = await _gallery_dl_media(url)
            except Exception as e:
                errors.append(f"gallery-dl: {e}")
        else:
            errors.append("gallery-dl: skipped (no sessionid in cookies)")

    if not media_urls:
        raise CarouselError("; ".join(errors) or "no media found in post")

    logging.info("Carousel: downloading %d image(s) for %s", len(media_urls), url)
    return await _download_images(media_urls, meta)


def cleanup(result: dict | None) -> None:
    if result and result.get("tmpdir"):
        shutil.rmtree(result["tmpdir"], ignore_errors=True)
