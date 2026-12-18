"""Static PWA and local avatar hosting helpers (stdlib-only, zero bundled media)."""

from __future__ import annotations

import argparse
import mimetypes
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

_SAFE_AVATAR_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_AVATAR_EXTENSIONS: tuple[tuple[str, str], ...] = (
    (".webp", "image/webp"),
    (".png", "image/png"),
    (".jpg", "image/jpeg"),
    (".jpeg", "image/jpeg"),
)
_EXTRA_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/manifest+json; charset=utf-8",
}


def default_pwa_root() -> Path:
    """Return the repository ``pwa/`` directory."""

    return Path(__file__).resolve().parents[3] / "pwa"


def default_avatars_dir() -> Path:
    """Return the gitignored local ``data/avatars/`` directory."""

    return Path(__file__).resolve().parents[3] / "data" / "avatars"


def resolve_pwa_asset(pwa_root: Path, request_path: str) -> tuple[Path, str] | None:
    """Resolve a static asset inside ``pwa_root``, rejecting path traversal."""

    root = pwa_root.resolve()
    clean = unquote(request_path).lstrip("/")
    if not clean:
        clean = "index.html"
    candidate = (root / clean).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    suffix = candidate.suffix.lower()
    content_type = _EXTRA_MIME_TYPES.get(suffix)
    if not content_type:
        guessed, _ = mimetypes.guess_type(str(candidate))
        content_type = guessed or "application/octet-stream"
    return candidate, content_type


def resolve_local_avatar(avatars_dir: Path, character_id: str) -> tuple[Path, str] | None:
    """Safely look up an optional local avatar in gitignored ``data/avatars/``."""

    cleaned_id = unquote(character_id).strip()
    if not _SAFE_AVATAR_ID_RE.match(cleaned_id):
        return None
    root = avatars_dir.resolve()
    if not root.is_dir():
        return None
    for extension, content_type in _AVATAR_EXTENSIONS:
        candidate = (root / f"{cleaned_id}{extension}").resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate, content_type
    return None


class PwaStaticServer(ThreadingHTTPServer):
    """Lightweight loopback server for serving ``pwa/`` and local ``data/avatars/``."""

    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        pwa_root: Path | None = None,
        avatars_dir: Path | None = None,
    ) -> None:
        self.pwa_root = (pwa_root or default_pwa_root()).resolve()
        self.avatars_dir = (avatars_dir or default_avatars_dir()).resolve()
        super().__init__(address, PwaStaticHandler)


class PwaStaticHandler(BaseHTTPRequestHandler):
    server: PwaStaticServer

    def do_GET(self) -> None:  # noqa: N802 - stdlib HTTP handler contract
        parsed = urlparse(self.path)
        if parsed.path.startswith("/avatars/"):
            character_id = parsed.path.removeprefix("/avatars/")
            resolved_avatar = resolve_local_avatar(self.server.avatars_dir, character_id)
            if resolved_avatar is None:
                self.send_error(404)
                return
            self._write_file(*resolved_avatar, cache_control="public, max-age=300")
            return

        resolved_asset = resolve_pwa_asset(self.server.pwa_root, parsed.path)
        if resolved_asset is None:
            self.send_error(404)
            return
        cache = (
            "no-cache"
            if resolved_asset[0].name in {"index.html", "sw.js"}
            else "public, max-age=60"
        )
        self._write_file(*resolved_asset, cache_control=cache)

    def _write_file(self, file_path: Path, content_type: str, *, cache_control: str) -> None:
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve Juus Companion PWA static assets.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--pwa-root", type=Path, default=default_pwa_root())
    parser.add_argument("--avatars-dir", type=Path, default=default_avatars_dir())
    args = parser.parse_args()

    server = PwaStaticServer(
        (args.host, args.port),
        pwa_root=args.pwa_root,
        avatars_dir=args.avatars_dir,
    )
    print(f"Juus PWA static host: http://{args.host}:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
