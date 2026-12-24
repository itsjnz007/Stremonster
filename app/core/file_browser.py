import errno
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from math import ceil, ldexp
from pathlib import Path
from stat import S_IFREG
from threading import Lock
from typing import Literal, TypeGuard, TypedDict, cast

from flask import (
    Blueprint,
    Flask,
    abort,
    jsonify,
    redirect as flask_redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask.sessions import SecureCookieSessionInterface, SessionMixin
from flask.wrappers import Response
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from werkzeug.wrappers import Response as WerkzeugResponse
from stream_zip import Method, ZIP_AUTO, stream_zip

from app.config import (
    CACHE_DIR,
    FILE_BROWSER_ADMIN_PASSCODE,
    FILE_BROWSER_ROOT,
    FILE_BROWSER_SESSION_SECRET,
)
from app.core.logger import Logger

logger = Logger("server")
file_browser_blueprint = Blueprint("file_browser", __name__)


class _FileBrowserSessionInterface(SecureCookieSessionInterface):
    def should_set_cookie(self, app: Flask, session: SessionMixin) -> bool:
        if request.endpoint == "file_browser.file_browser_root_session_status":
            return session.modified
        return super().should_set_cookie(app, session)


def register_file_browser(app: Flask) -> None:
    app.session_interface = _FileBrowserSessionInterface()
    app.secret_key = FILE_BROWSER_SESSION_SECRET
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=30)
    app.register_blueprint(file_browser_blueprint)


FILE_BROWSER_PASSCODE_HASH_FILENAME = ".file-browser-passcode"
FILE_BROWSER_UPLOAD_STAGING_DIRECTORY = ".file-browser-upload-staging"
_BROWSER_PREVIEW_MIME_TYPES = {
    "application/pdf",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "image/avif",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/csv",
    "text/markdown",
    "text/plain",
    "video/mp4",
    "video/mpeg",
    "video/ogg",
    "video/quicktime",
    "video/webm",
    "video/x-m4v",
    "video/x-matroska",
    "video/x-msvideo",
}
_LEGACY_FILE_BROWSER_DB_PATH = Path(CACHE_DIR).resolve() / "file_browser.sqlite3"
_FILE_BROWSER_THUMBNAIL_CACHE_ROOT = (
    Path(CACHE_DIR).resolve() / "file_browser_thumbnails"
)
_FILE_BROWSER_UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024
_FILE_BROWSER_UPLOAD_SESSION_TTL = 24 * 60 * 60
_FILE_BROWSER_UPLOAD_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
_FILE_BROWSER_SHARE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{22}")
_FILE_BROWSER_THUMBNAIL_WIDTH = 360
_FILE_BROWSER_THUMBNAIL_HEIGHT = 225
_FILE_BROWSER_VIDEO_THUMBNAIL_TIMEOUT_SECONDS = 20


class FileBrowserEntry(TypedDict):
    name: str
    path: str
    is_directory: bool
    size: int
    is_shared: bool
    preview_type: Literal["image", "pdf", "video", "audio", "text"] | None


class FileBrowserRoot(TypedDict):
    name: str
    path: str
    has_contents: bool
    is_protected: bool
    used_bytes: int
    storage_limit_bytes: int | None


def _get_file_browser_preview_type(
    filename: str,
) -> Literal["image", "pdf", "video", "audio", "text"] | None:
    preview_mimetype = mimetypes.guess_type(filename)[0]
    if preview_mimetype not in _BROWSER_PREVIEW_MIME_TYPES:
        return None
    if preview_mimetype.startswith("image/"):
        return "image"
    if preview_mimetype == "application/pdf":
        return "pdf"
    if preview_mimetype.startswith("video/"):
        return "video"
    if preview_mimetype.startswith("audio/"):
        return "audio"
    if preview_mimetype.startswith("text/"):
        return "text"
    return None


def _file_browser_thumbnail_cache_directory(file_path: Path) -> Path:
    root = FILE_BROWSER_ROOT.resolve()
    resolved_path = file_path.resolve(strict=False)
    try:
        relative_path = resolved_path.relative_to(root)
    except ValueError as error:
        raise ValueError("A thumbnail path must be inside the file-browser root.") from error
    if not relative_path.parts:
        raise ValueError("A file-browser root cannot have a thumbnail.")
    cache_directory = _FILE_BROWSER_THUMBNAIL_CACHE_ROOT / relative_path
    cache_root = _FILE_BROWSER_THUMBNAIL_CACHE_ROOT
    if cache_root.is_symlink():
        raise RuntimeError("The file-browser thumbnail cache path is a symlink.")
    current_directory = cache_root
    for path_part in cache_directory.relative_to(cache_root).parts:
        current_directory = current_directory / path_part
        if current_directory.is_symlink():
            raise RuntimeError("A file-browser thumbnail cache path is a symlink.")
    return cache_directory


def _create_file_browser_thumbnail_cache_directory(file_path: Path) -> Path:
    cache_directory = _file_browser_thumbnail_cache_directory(file_path)
    cache_root = _FILE_BROWSER_THUMBNAIL_CACHE_ROOT
    cache_root.mkdir(parents=True, exist_ok=True)
    if cache_root.is_symlink() or not cache_root.is_dir():
        raise RuntimeError("The file-browser thumbnail cache path is invalid.")

    current_directory = cache_root
    for path_part in cache_directory.relative_to(cache_root).parts:
        current_directory = current_directory / path_part
        if current_directory.is_symlink():
            raise RuntimeError("A file-browser thumbnail cache path is a symlink.")
        current_directory.mkdir(exist_ok=True)
    return cache_directory


def _render_file_browser_image_thumbnail(source_path: Path, output_path: Path) -> None:
    from PIL import Image, ImageOps

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(source_path) as source_image:
            source_image.seek(0)
            if source_image.width * source_image.height > 80_000_000:
                raise ValueError("The image is too large to create a file-browser preview.")
            image = ImageOps.exif_transpose(source_image)
            image.thumbnail(
                (_FILE_BROWSER_THUMBNAIL_WIDTH, _FILE_BROWSER_THUMBNAIL_HEIGHT),
                Image.Resampling.LANCZOS,
            )
            if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
                rgba_image = image.convert("RGBA")
                thumbnail = Image.new("RGB", rgba_image.size, (241, 243, 244))
                thumbnail.paste(rgba_image, mask=rgba_image.getchannel("A"))
            else:
                thumbnail = image.convert("RGB")
            thumbnail.save(output_path, format="JPEG", quality=80, optimize=True)


def _render_file_browser_pdf_thumbnail(source_path: Path, output_path: Path) -> None:
    import pypdfium2 as pdfium
    from PIL import Image

    pdf = pdfium.PdfDocument(str(source_path))
    try:
        if not len(pdf):
            raise ValueError("The PDF has no pages to preview.")
        page = pdf.get_page(0)
        try:
            page_width, page_height = page.get_size()
            if page_width <= 0 or page_height <= 0:
                raise ValueError("The first PDF page has invalid dimensions.")
            scale = min(
                _FILE_BROWSER_THUMBNAIL_WIDTH / page_width,
                _FILE_BROWSER_THUMBNAIL_HEIGHT / page_height,
                1.0,
            )
            bitmap = page.render(scale=scale)
            try:
                image = bitmap.to_pil().convert("RGB")
                image.thumbnail(
                    (_FILE_BROWSER_THUMBNAIL_WIDTH, _FILE_BROWSER_THUMBNAIL_HEIGHT),
                    Image.Resampling.LANCZOS,
                )
                image.save(output_path, format="JPEG", quality=80, optimize=True)
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        pdf.close()


def _render_file_browser_video_thumbnail(source_path: Path, output_path: Path) -> None:
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path is None:
        raise RuntimeError("FFmpeg is required to create video thumbnails.")

    width = _FILE_BROWSER_THUMBNAIL_WIDTH
    height = _FILE_BROWSER_THUMBNAIL_HEIGHT
    try:
        subprocess.run(
            [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(source_path),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-vf",
                (
                    f"scale={width}:{height}:force_original_aspect_ratio=decrease:"
                    "force_divisible_by=2,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x202226"
                ),
                "-threads",
                "1",
                "-q:v",
                "5",
                str(output_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=_FILE_BROWSER_VIDEO_THUMBNAIL_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(
            f"FFmpeg could not create a thumbnail for {source_path.name}: "
            f"{(error.stderr or '').strip()[-1000:]}"
        ) from error


def _get_or_create_file_browser_thumbnail(file_path: Path) -> Path | None:
    preview_type = _get_file_browser_preview_type(file_path.name)
    if preview_type not in {"image", "pdf", "video"}:
        return None

    try:
        file_stat = file_path.stat()
        cache_directory = _create_file_browser_thumbnail_cache_directory(file_path)
        thumbnail_path = cache_directory / (
            f"thumbnail-{file_stat.st_mtime_ns}-{file_stat.st_size}.jpg"
        )
        if thumbnail_path.is_symlink():
            raise RuntimeError("A file-browser thumbnail is a symlink.")
        if thumbnail_path.is_file():
            return thumbnail_path

        temporary_descriptor, temporary_name = tempfile.mkstemp(
            prefix=".thumbnail-",
            suffix=".jpg",
            dir=cache_directory,
        )
        os.close(temporary_descriptor)
        temporary_path = Path(temporary_name)
        try:
            if preview_type == "image":
                _render_file_browser_image_thumbnail(file_path, temporary_path)
            elif preview_type == "pdf":
                _render_file_browser_pdf_thumbnail(file_path, temporary_path)
            else:
                _render_file_browser_video_thumbnail(file_path, temporary_path)
            if not temporary_path.is_file() or temporary_path.stat().st_size == 0:
                raise RuntimeError("The file-browser thumbnail generator returned no image.")
            os.replace(temporary_path, thumbnail_path)
        finally:
            temporary_path.unlink(missing_ok=True)

        for stale_thumbnail in cache_directory.glob("thumbnail-*.jpg"):
            if stale_thumbnail != thumbnail_path:
                try:
                    stale_thumbnail.unlink()
                except OSError as error:
                    logger.warning(
                        f"Could not remove a stale file-browser thumbnail: {error}"
                    )
        return thumbnail_path
    except (
        ImportError,
        OSError,
        RuntimeError,
        ValueError,
        Warning,
        subprocess.SubprocessError,
    ) as error:
        logger.error(
            f"Could not create a file-browser thumbnail for {file_path.name}: {error}"
        )
        return None


def _move_file_browser_thumbnail_cache(source_path: Path, destination_path: Path) -> None:
    try:
        source_cache = _file_browser_thumbnail_cache_directory(source_path)
        destination_cache = _file_browser_thumbnail_cache_directory(destination_path)
        if source_cache.is_symlink():
            raise RuntimeError("A file-browser thumbnail cache path is a symlink.")
        if not source_cache.exists():
            return
        destination_cache.parent.mkdir(parents=True, exist_ok=True)
        if destination_cache.is_symlink():
            destination_cache.unlink()
        elif destination_cache.is_dir():
            shutil.rmtree(destination_cache)
        elif destination_cache.exists():
            destination_cache.unlink()
        source_cache.rename(destination_cache)
    except (OSError, RuntimeError, ValueError) as error:
        logger.error(f"Could not move a file-browser thumbnail cache: {error}")


def _delete_file_browser_thumbnail_cache(file_path: Path) -> None:
    try:
        cache_directory = _file_browser_thumbnail_cache_directory(file_path)
        if cache_directory.is_symlink():
            cache_directory.unlink()
        elif cache_directory.is_dir():
            shutil.rmtree(cache_directory)
        elif cache_directory.exists():
            cache_directory.unlink()
    except (OSError, RuntimeError, ValueError) as error:
        logger.error(f"Could not delete a file-browser thumbnail cache: {error}")


class FileBrowserUploadSession(TypedDict):
    root_name: str
    relative_directory: str
    filename: str
    size: int


class FileBrowserShare(TypedDict):
    share_id: str
    token_hash: str
    absolute_path: str
    expires_at: int | None


class FileBrowserPasscodeData(TypedDict):
    passcode_hash: str
    shares: list[FileBrowserShare]
    storage_limit_bytes: int | None


_file_browser_lockouts: dict[str, tuple[float, int]] = {}
_file_browser_lockouts_lock = Lock()
_file_browser_share_lock = Lock()
_file_browser_quota_lock = Lock()
_legacy_file_browser_migration_lock = Lock()
_legacy_file_browser_migration_complete = False


def _resolve_file_browser_path(relative_path: str) -> tuple[Path, Path]:
    FILE_BROWSER_ROOT.mkdir(parents=True, exist_ok=True)
    root = FILE_BROWSER_ROOT.resolve()
    target = (root / relative_path).resolve()
    if target != root and root not in target.parents:
        abort(404)
    if (
        target != root
        and FILE_BROWSER_UPLOAD_STAGING_DIRECTORY in target.relative_to(root).parts
    ):
        abort(404)
    return root, target


def _get_root_storage_stats(root_name: str) -> tuple[int, int | None]:
    passcode_data = _get_root_passcode_data(root_name)
    if passcode_data is None:
        raise ValueError(f"Invalid file-browser root {root_name}.")

    root_path = FILE_BROWSER_ROOT / root_name
    used_bytes = 0
    for current_directory, directory_names, file_names in os.walk(
        root_path,
        followlinks=False,
    ):
        current_path = Path(current_directory)
        directory_names[:] = [
            name for name in directory_names if not (current_path / name).is_symlink()
        ]
        for filename in file_names:
            file_path = current_path / filename
            if (
                filename == FILE_BROWSER_PASSCODE_HASH_FILENAME
                or file_path.is_symlink()
            ):
                continue
            used_bytes += file_path.stat().st_size
    return used_bytes, passcode_data["storage_limit_bytes"]


def _list_file_browser_roots() -> list[FileBrowserRoot]:
    FILE_BROWSER_ROOT.mkdir(parents=True, exist_ok=True)
    roots: list[FileBrowserRoot] = []
    for directory in FILE_BROWSER_ROOT.iterdir():
        root_passcode_hash = _get_root_passcode_hash(directory.name)
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or directory.name == FILE_BROWSER_UPLOAD_STAGING_DIRECTORY
            or root_passcode_hash is None
        ):
            continue
        used_bytes, storage_limit_bytes = _get_root_storage_stats(directory.name)
        roots.append({
            "name": directory.name,
            "path": directory.name,
            "has_contents": any(
                entry.name != FILE_BROWSER_PASSCODE_HASH_FILENAME
                for entry in directory.iterdir()
            ),
            "is_protected": not _is_root_unprotected(root_passcode_hash),
            "used_bytes": used_bytes,
            "storage_limit_bytes": storage_limit_bytes,
        })
    roots.sort(key=lambda root: root["name"].casefold())
    return roots


def _get_root_passcode_hash(root_name: str) -> str | None:
    passcode_data = _get_root_passcode_data(root_name)
    if passcode_data is None:
        return None
    return passcode_data["passcode_hash"]


def _is_string_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    if not isinstance(value, dict):
        return False
    return all(isinstance(key, str) for key in cast(dict[object, object], value))


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _parse_file_browser_share(value: object) -> FileBrowserShare | None:
    if not _is_string_object_dict(value):
        return None

    share_id = value.get("share_id", "")
    token_hash = value.get("token_hash")
    absolute_path = value.get("absolute_path")
    expires_at = value.get("expires_at")
    if (
        not isinstance(share_id, str)
        or not isinstance(token_hash, str)
        or not isinstance(absolute_path, str)
        or (expires_at is not None and type(expires_at) is not int)
    ):
        return None
    return {
        "share_id": share_id,
        "token_hash": token_hash,
        "absolute_path": absolute_path,
        "expires_at": expires_at,
    }


def _get_root_passcode_data(root_name: str) -> FileBrowserPasscodeData | None:
    if not _is_valid_folder_name(root_name):
        return None
    directory = FILE_BROWSER_ROOT / root_name
    hash_file = directory / FILE_BROWSER_PASSCODE_HASH_FILENAME
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or hash_file.is_symlink()
        or not hash_file.is_file()
    ):
        return None
    stored_data = hash_file.read_text(encoding="utf-8").strip()
    if not stored_data:
        return None
    if not stored_data.startswith("{"):
        return {
            "passcode_hash": stored_data,
            "shares": [],
            "storage_limit_bytes": None,
        }

    parsed_data: object = json.loads(stored_data)
    if not _is_string_object_dict(parsed_data):
        raise ValueError(f"Invalid file-browser passcode data for {root_name}.")
    passcode_hash = parsed_data.get("passcode_hash")
    stored_shares = parsed_data.get("shares")
    storage_limit_bytes = parsed_data.get("storage_limit_bytes")
    if (
        not isinstance(passcode_hash, str)
        or not passcode_hash
        or not _is_object_list(stored_shares)
        or (
            storage_limit_bytes is not None
            and (
                not isinstance(storage_limit_bytes, int)
                or isinstance(storage_limit_bytes, bool)
                or storage_limit_bytes < 1
            )
        )
    ):
        raise ValueError(f"Invalid file-browser passcode data for {root_name}.")
    shares = [
        share
        for stored_share in stored_shares
        if (share := _parse_file_browser_share(stored_share)) is not None
    ]
    return {
        "passcode_hash": passcode_hash,
        "shares": shares,
        "storage_limit_bytes": storage_limit_bytes,
    }


@lru_cache(maxsize=256)
def _is_root_unprotected(root_passcode_hash: str | None) -> bool:
    return root_passcode_hash is not None and check_password_hash(root_passcode_hash, "")


def _store_root_passcode_hash(directory: Path, passcode_hash: str) -> None:
    hash_file = directory / FILE_BROWSER_PASSCODE_HASH_FILENAME
    descriptor = os.open(
        hash_file,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(passcode_hash)
    except OSError:
        hash_file.unlink(missing_ok=True)
        raise


def _store_root_passcode_data(
    directory: Path,
    passcode_data: FileBrowserPasscodeData,
) -> None:
    hash_file = directory / FILE_BROWSER_PASSCODE_HASH_FILENAME
    if hash_file.is_symlink():
        raise RuntimeError(f"Refusing to overwrite symlinked passcode file in {directory}.")

    descriptor, temporary_path = tempfile.mkstemp(
        prefix=f".{FILE_BROWSER_PASSCODE_HASH_FILENAME}.",
        dir=directory,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(passcode_data, output, separators=(",", ":"))
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, hash_file)
    except OSError:
        Path(temporary_path).unlink(missing_ok=True)
        raise


def _share_expiry_timestamp() -> int | None:
    if request.form.get("never_expires") == "true":
        return None

    duration_text = request.form.get("duration", "")
    unit = request.form.get("unit", "")
    if not duration_text.isdecimal() or unit not in {"minutes", "hours", "days"}:
        abort(400)

    try:
        duration = int(duration_text)
    except ValueError:
        abort(400)
    if duration < 1:
        abort(400)
    unit_seconds = {"minutes": 60, "hours": 3600, "days": 86400}[unit]
    return int(time.time()) + duration * unit_seconds


def _file_browser_share_record(root_name: str, token: str) -> FileBrowserShare | None:
    passcode_data = _get_root_passcode_data(root_name)
    if passcode_data is None:
        return None

    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = int(time.time())
    for share in passcode_data["shares"]:
        expires_at = share["expires_at"]
        if expires_at is not None and expires_at <= now:
            continue
        if hmac.compare_digest(share["token_hash"], token_hash):
            return share
    return None


def _remove_file_browser_shares_for_deleted_paths(
    root_name: str,
    deleted_paths: list[Path],
) -> None:
    if not deleted_paths:
        return

    with _file_browser_share_lock:
        passcode_data = _get_root_passcode_data(root_name)
        if passcode_data is None:
            return

        remaining_shares = [
            share
            for share in passcode_data["shares"]
            if not any(
                Path(share["absolute_path"]) == deleted_path
                or deleted_path in Path(share["absolute_path"]).parents
                for deleted_path in deleted_paths
            )
        ]
        if len(remaining_shares) == len(passcode_data["shares"]):
            return

        passcode_data["shares"] = remaining_shares
        _store_root_passcode_data(FILE_BROWSER_ROOT / root_name, passcode_data)


def _update_file_browser_shares_for_moved_paths(
    root_name: str,
    moved_paths: list[tuple[Path, Path]],
) -> None:
    with _file_browser_share_lock:
        passcode_data = _get_root_passcode_data(root_name)
        if passcode_data is None:
            return

        changed = False
        for share in passcode_data["shares"]:
            shared_path = Path(share["absolute_path"])
            for old_path, new_path in moved_paths:
                try:
                    relative_shared_path = shared_path.relative_to(old_path)
                except ValueError:
                    continue
                share["absolute_path"] = str(new_path / relative_shared_path)
                changed = True
                break

        if changed:
            _store_root_passcode_data(FILE_BROWSER_ROOT / root_name, passcode_data)


def _verify_file_browser_passcode(
    passcode: str,
    root_passcode_hash: str | None = None,
    *,
    admin_only: bool = False,
) -> tuple[bool, int]:
    client_ip = request.remote_addr or "unknown"
    now = time.time()
    with _file_browser_lockouts_lock:
        lockout = _file_browser_lockouts.get(client_ip)
        if lockout and lockout[0] > now:
            return False, max(1, ceil(lockout[0] - now))

        admin_matches = bool(FILE_BROWSER_ADMIN_PASSCODE) and hmac.compare_digest(
            passcode,
            FILE_BROWSER_ADMIN_PASSCODE or "",
        )
        root_matches = (
            not admin_only
            and root_passcode_hash is not None
            and check_password_hash(root_passcode_hash, passcode)
        )
        if admin_matches or root_matches:
            _file_browser_lockouts.pop(client_ip, None)
            return True, 0

        failure_count = lockout[1] + 1 if lockout else 1
        try:
            retry_delay = ldexp(10.0, failure_count - 1)
        except OverflowError:
            retry_delay = sys.float_info.max
        blocked_until = min(now + retry_delay, sys.float_info.max)
        _file_browser_lockouts[client_ip] = (blocked_until, failure_count)
    return False, int(retry_delay)


def _is_valid_folder_name(name: str) -> bool:
    return bool(
        name
        and len(name) <= 100
        and _is_valid_entry_name(name)
    )


def _is_valid_entry_name(name: str) -> bool:
    return bool(
        name
        and name not in {".", ".."}
        and name != FILE_BROWSER_PASSCODE_HASH_FILENAME
        and name != FILE_BROWSER_UPLOAD_STAGING_DIRECTORY
        and "/" not in name
        and "\\" not in name
        and not any(ord(character) < 32 or ord(character) == 127 for character in name)
    )


def _migrate_legacy_file_browser_passcodes() -> None:
    if not _LEGACY_FILE_BROWSER_DB_PATH.is_file():
        return

    FILE_BROWSER_ROOT.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(_LEGACY_FILE_BROWSER_DB_PATH, timeout=10)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT name, passcode_hash FROM file_browser_roots"
        ).fetchall()

    migrated_count = 0
    for row in rows:
        name = str(row["name"])
        passcode_hash = str(row["passcode_hash"])
        if not _is_valid_folder_name(name) or not passcode_hash:
            continue
        directory = FILE_BROWSER_ROOT / name
        if directory.is_symlink() or not directory.is_dir():
            continue

        hash_file = directory / FILE_BROWSER_PASSCODE_HASH_FILENAME
        if hash_file.is_symlink():
            raise RuntimeError(f"Refusing to overwrite symlinked passcode file for {name}.")
        if hash_file.exists():
            if not hash_file.is_file():
                raise RuntimeError(f"Invalid passcode file for {name}.")
            continue
        try:
            _store_root_passcode_hash(directory, passcode_hash)
        except FileExistsError:
            if hash_file.is_symlink() or not hash_file.is_file():
                raise
        migrated_count += 1

    _LEGACY_FILE_BROWSER_DB_PATH.unlink(missing_ok=True)
    Path(f"{_LEGACY_FILE_BROWSER_DB_PATH}-wal").unlink(missing_ok=True)
    Path(f"{_LEGACY_FILE_BROWSER_DB_PATH}-shm").unlink(missing_ok=True)
    logger.info(
        f"Migrated {migrated_count} root passcode hash(es) from the legacy database."
    )


def _ensure_legacy_file_browser_migration() -> None:
    global _legacy_file_browser_migration_complete
    if _legacy_file_browser_migration_complete:
        return
    with _legacy_file_browser_migration_lock:
        if _legacy_file_browser_migration_complete:
            return
        _migrate_legacy_file_browser_passcodes()
        _legacy_file_browser_migration_complete = True


@file_browser_blueprint.before_request
def ensure_legacy_file_browser_migration() -> None:
    _ensure_legacy_file_browser_migration()


def _create_file_browser_root(
    name: str,
    passcode: str,
    storage_limit_bytes: int | None,
) -> bool:
    if not _is_valid_folder_name(name):
        return False
    directory = FILE_BROWSER_ROOT / name
    try:
        directory.mkdir()
    except FileExistsError:
        return False
    try:
        _store_root_passcode_data(directory, {
            "passcode_hash": generate_password_hash(passcode),
            "shares": [],
            "storage_limit_bytes": storage_limit_bytes,
        })
    except OSError:
        try:
            directory.rmdir()
        except OSError as cleanup_error:
            logger.error(f"Could not remove incomplete root folder {name}: {cleanup_error}")
        raise
    return True


def _parse_storage_limit_gb(value: str) -> int:
    try:
        storage_limit_gb = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("Enter a valid storage cap in GB.") from error
    if not storage_limit_gb.is_finite() or storage_limit_gb <= 0:
        raise ValueError("The storage cap must be greater than zero.")
    if storage_limit_gb > Decimal(sys.maxsize) / Decimal(1_000_000_000):
        raise ValueError("The storage cap exceeds the supported size.")
    storage_limit_bytes = int(storage_limit_gb * Decimal(1_000_000_000))
    if storage_limit_bytes < 1:
        raise ValueError("The storage cap must be at least one byte.")
    return storage_limit_bytes


def _rename_file_browser_root(old_name: str, new_name: str) -> bool:
    if not _is_valid_folder_name(old_name) or not _is_valid_folder_name(new_name):
        return False
    old_directory = FILE_BROWSER_ROOT / old_name
    new_directory = FILE_BROWSER_ROOT / new_name
    if (
        _get_root_passcode_hash(old_name) is None
        or new_directory.exists()
        or new_directory.is_symlink()
    ):
        return False
    try:
        old_directory.rename(new_directory)
    except FileExistsError:
        return False
    _move_file_browser_thumbnail_cache(old_directory, new_directory)
    return True


def _delete_file_browser_root(name: str) -> bool:
    directory = FILE_BROWSER_ROOT / name
    if _get_root_passcode_hash(name) is None:
        return False
    shutil.rmtree(directory)
    _delete_file_browser_thumbnail_cache(directory)
    return True


def _is_root_authorized(root_name: str) -> bool:
    authorized_roots: object = session.get("file_browser_authorized_roots", [])
    return isinstance(authorized_roots, list) and root_name in cast(list[object], authorized_roots)


def _authorize_root(root_name: str) -> None:
    stored_roots: object = session.get("file_browser_authorized_roots", [])
    authorized_roots = (
        [
            authorized_root
            for authorized_root in cast(list[object], stored_roots)
            if isinstance(authorized_root, str)
        ]
        if isinstance(stored_roots, list)
        else []
    )
    if root_name not in authorized_roots:
        authorized_roots.append(root_name)
    session["file_browser_authorized_roots"] = authorized_roots
    session.permanent = True


def _lock_root(root_name: str | None = None) -> None:
    if root_name is None:
        session.pop("file_browser_authorized_roots", None)
        return

    stored_roots: object = session.get("file_browser_authorized_roots", [])
    authorized_roots = (
        [
            authorized_root
            for authorized_root in cast(list[object], stored_roots)
            if isinstance(authorized_root, str) and authorized_root != root_name
        ]
        if isinstance(stored_roots, list)
        else []
    )
    if authorized_roots:
        session["file_browser_authorized_roots"] = authorized_roots
    else:
        session.pop("file_browser_authorized_roots", None)


@file_browser_blueprint.route(
    "/file-browser-root-session/<root_name>",
    methods=["GET"],
)
def file_browser_root_session_status(root_name: str) -> Response:
    root_passcode_hash = _get_root_passcode_hash(root_name)
    if root_passcode_hash is None:
        abort(404)

    authorized = (
        _is_root_unprotected(root_passcode_hash)
        or _is_root_authorized(root_name)
    )
    response = Response(status=204 if authorized else 401)
    response.headers["Cache-Control"] = "no-store"
    return response


def _collect_file_browser_download_files(selected_paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for selected_path in selected_paths:
        if selected_path.is_dir():
            for current_directory, directory_names, file_names in os.walk(
                selected_path,
                followlinks=False,
            ):
                current_path = Path(current_directory)
                directory_names[:] = sorted(
                    name
                    for name in directory_names
                    if name != FILE_BROWSER_PASSCODE_HASH_FILENAME
                    and not (current_path / name).is_symlink()
                )
                for name in sorted(file_names):
                    entry_path = current_path / name
                    if (
                        name == FILE_BROWSER_PASSCODE_HASH_FILENAME
                        or entry_path.is_symlink()
                        or not entry_path.is_file()
                    ):
                        continue
                    files.append(entry_path)
        elif (
            selected_path.name != FILE_BROWSER_PASSCODE_HASH_FILENAME
            and selected_path.is_file()
            and not selected_path.is_symlink()
        ):
            files.append(selected_path)
    return files


def _list_file_browser_destination_directories(
    root_path: Path,
    root_name: str,
) -> list[dict[str, str]]:
    directories = [{"path": root_name, "label": root_name}]
    for current_directory, directory_names, _ in os.walk(
        root_path,
        followlinks=False,
    ):
        current_path = Path(current_directory)
        directory_names[:] = sorted(
            name
            for name in directory_names
            if name not in {
                FILE_BROWSER_PASSCODE_HASH_FILENAME,
                FILE_BROWSER_UPLOAD_STAGING_DIRECTORY,
            }
            and not (current_path / name).is_symlink()
        )
        for name in directory_names:
            relative_path = (current_path / name).relative_to(root_path).as_posix()
            destination_path = f"{root_name}/{relative_path}"
            directories.append({
                "path": destination_path,
                "label": destination_path.replace("/", " / "),
            })

    directories[1:] = sorted(
        directories[1:],
        key=lambda directory: directory["label"].casefold(),
    )
    return directories


def _file_browser_upload_staging_root() -> Path:
    return FILE_BROWSER_ROOT / FILE_BROWSER_UPLOAD_STAGING_DIRECTORY


def _get_reserved_file_browser_upload_bytes(
    root_name: str,
    exclude_upload_id: str | None = None,
) -> int:
    staging_root = _file_browser_upload_staging_root()
    if not staging_root.exists():
        return 0
    if staging_root.is_symlink() or not staging_root.is_dir():
        raise RuntimeError("The file-browser upload staging path is invalid.")

    reserved_bytes = 0
    expired_before = time.time() - _FILE_BROWSER_UPLOAD_SESSION_TTL
    for session_directory in staging_root.iterdir():
        if (
            session_directory.name == exclude_upload_id
            or session_directory.is_symlink()
            or not session_directory.is_dir()
            or session_directory.stat().st_mtime < expired_before
        ):
            continue
        metadata_file = session_directory / "metadata.json"
        if metadata_file.is_symlink() or not metadata_file.is_file():
            raise RuntimeError("A file-browser upload reservation is invalid.")
        try:
            metadata: object = json.loads(metadata_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError("A file-browser upload reservation is invalid.") from error
        if not _is_string_object_dict(metadata):
            raise RuntimeError("A file-browser upload reservation is invalid.")

        session_root = metadata.get("root_name")
        session_size = metadata.get("size")
        if (
            not isinstance(session_root, str)
            or not isinstance(session_size, int)
            or isinstance(session_size, bool)
            or session_size < 0
        ):
            raise RuntimeError("A file-browser upload reservation is invalid.")
        if session_root == root_name:
            reserved_bytes += session_size
    return reserved_bytes


def _get_file_browser_storage_remaining_bytes(
    root_name: str,
    exclude_upload_id: str | None = None,
) -> int | None:
    used_bytes, storage_limit_bytes = _get_root_storage_stats(root_name)
    if storage_limit_bytes is None:
        return None
    reserved_bytes = _get_reserved_file_browser_upload_bytes(
        root_name,
        exclude_upload_id,
    )
    return storage_limit_bytes - used_bytes - reserved_bytes


def _format_file_browser_gb(size_bytes: int) -> str:
    return f"{max(0, size_bytes) / 1_000_000_000:.2f} GB"


def _file_browser_storage_limit_error(
    root_name: str,
    requested_bytes: int,
    exclude_upload_id: str | None = None,
) -> str | None:
    remaining_bytes = _get_file_browser_storage_remaining_bytes(
        root_name,
        exclude_upload_id,
    )
    if remaining_bytes is None or requested_bytes <= remaining_bytes:
        return None
    return (
        "This upload exceeds the root storage cap. "
        f"{_format_file_browser_gb(remaining_bytes)} remaining."
    )


def _remove_file_browser_upload_session(upload_id: str) -> None:
    if _FILE_BROWSER_UPLOAD_ID_PATTERN.fullmatch(upload_id) is None:
        return
    session_directory = _file_browser_upload_staging_root() / upload_id
    if session_directory.is_symlink():
        session_directory.unlink()
    elif session_directory.is_dir():
        shutil.rmtree(session_directory)


def _cleanup_expired_file_browser_upload_sessions() -> None:
    staging_root = _file_browser_upload_staging_root()
    if not staging_root.exists():
        return
    if staging_root.is_symlink() or not staging_root.is_dir():
        raise RuntimeError("The file-browser upload staging path is invalid.")

    expired_before = time.time() - _FILE_BROWSER_UPLOAD_SESSION_TTL
    for session_directory in staging_root.iterdir():
        if (
            session_directory.is_symlink()
            or not session_directory.is_dir()
            or session_directory.stat().st_mtime >= expired_before
        ):
            continue
        _remove_file_browser_upload_session(session_directory.name)


def _load_file_browser_upload_session(
    upload_id: str,
) -> tuple[Path, FileBrowserUploadSession]:
    if _FILE_BROWSER_UPLOAD_ID_PATTERN.fullmatch(upload_id) is None:
        abort(404)

    session_directory = _file_browser_upload_staging_root() / upload_id
    metadata_file = session_directory / "metadata.json"
    payload_file = session_directory / "payload.part"
    if (
        session_directory.is_symlink()
        or not session_directory.is_dir()
        or metadata_file.is_symlink()
        or not metadata_file.is_file()
        or payload_file.is_symlink()
        or not payload_file.is_file()
    ):
        abort(404)

    try:
        metadata: object = json.loads(metadata_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        abort(404)
    if not isinstance(metadata, dict):
        abort(404)
    metadata_values = cast(dict[str, object], metadata)

    root_name = metadata_values.get("root_name")
    relative_directory = metadata_values.get("relative_directory")
    filename = metadata_values.get("filename")
    size = metadata_values.get("size")
    if (
        not isinstance(root_name, str)
        or not _is_valid_folder_name(root_name)
        or not isinstance(relative_directory, str)
        or not isinstance(filename, str)
        or not _is_valid_entry_name(filename)
        or not isinstance(size, int)
        or isinstance(size, bool)
        or size < 0
    ):
        abort(404)
    if time.time() - session_directory.stat().st_mtime > _FILE_BROWSER_UPLOAD_SESSION_TTL:
        _remove_file_browser_upload_session(upload_id)
        abort(404)

    upload_session: FileBrowserUploadSession = {
        "root_name": root_name,
        "relative_directory": relative_directory,
        "filename": filename,
        "size": size,
    }
    return session_directory, upload_session


def _authorize_file_browser_upload_session(
    upload_session: FileBrowserUploadSession,
) -> Path:
    root, target = _resolve_file_browser_path(upload_session["relative_directory"])
    relative_target = target.relative_to(root)
    root_passcode_hash = _get_root_passcode_hash(upload_session["root_name"])
    if (
        target == root
        or not target.is_dir()
        or not relative_target.parts
        or relative_target.parts[0] != upload_session["root_name"]
        or (root / upload_session["relative_directory"]).is_symlink()
        or root_passcode_hash is None
    ):
        abort(404)
    if (
        not _is_root_unprotected(root_passcode_hash)
        and not _is_root_authorized(upload_session["root_name"])
    ):
        abort(403)
    return target


def _upload_error_response(message: str, status: int) -> Response:
    response = jsonify({"error": message})
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


@file_browser_blueprint.route("/file-browser-upload-sessions", methods=["POST"])
def create_file_browser_upload_session() -> tuple[Response, int] | Response:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _upload_error_response("Invalid upload request.", 400)
    upload_details = cast(dict[str, object], data)

    relative_directory = upload_details.get("path")
    requested_filename = upload_details.get("filename")
    size = upload_details.get("size")
    if (
        not isinstance(relative_directory, str)
        or not isinstance(requested_filename, str)
        or not isinstance(size, int)
        or isinstance(size, bool)
        or size < 0
    ):
        return _upload_error_response("Invalid upload details.", 400)

    filename = secure_filename(requested_filename)
    if not filename or not _is_valid_entry_name(filename):
        return _upload_error_response("The selected file has no valid filename.", 400)

    root, target = _resolve_file_browser_path(relative_directory)
    relative_target = target.relative_to(root)
    if (
        target == root
        or not target.is_dir()
        or not relative_target.parts
        or (root / relative_directory).is_symlink()
    ):
        abort(404)

    root_name = relative_target.parts[0]
    root_passcode_hash = _get_root_passcode_hash(root_name)
    if root_passcode_hash is None:
        abort(404)
    if (
        not _is_root_unprotected(root_passcode_hash)
        and not _is_root_authorized(root_name)
    ):
        abort(403)

    destination = target / filename
    if destination.exists() or destination.is_symlink():
        return _upload_error_response(f"{filename} already exists.", 409)

    with _file_browser_quota_lock:
        _cleanup_expired_file_browser_upload_sessions()
        limit_error = _file_browser_storage_limit_error(root_name, size)
        if limit_error is not None:
            return _upload_error_response(limit_error, 413)

        staging_root = _file_browser_upload_staging_root()
        staging_root.mkdir(parents=True, exist_ok=True)
        if staging_root.is_symlink() or not staging_root.is_dir():
            raise RuntimeError("The file-browser upload staging path is invalid.")

        upload_id = secrets.token_urlsafe(32)
        session_directory = staging_root / upload_id
        session_directory.mkdir(mode=0o700)
        upload_session: FileBrowserUploadSession = {
            "root_name": root_name,
            "relative_directory": relative_target.as_posix(),
            "filename": filename,
            "size": size,
        }
        try:
            metadata_descriptor = os.open(
                session_directory / "metadata.json",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(metadata_descriptor, "w", encoding="utf-8") as metadata_file:
                json.dump(upload_session, metadata_file)
            payload_descriptor = os.open(
                session_directory / "payload.part",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o644,
            )
            os.close(payload_descriptor)
        except OSError:
            _remove_file_browser_upload_session(upload_id)
            raise

    response = jsonify({
        "upload_id": upload_id,
        "chunk_size": _FILE_BROWSER_UPLOAD_CHUNK_SIZE,
        "chunk_url": url_for(".file_browser_upload_chunk", upload_id=upload_id),
        "cancel_url": url_for(".cancel_file_browser_upload", upload_id=upload_id),
    })
    response.headers["Cache-Control"] = "no-store"
    return response, 201


@file_browser_blueprint.route(
    "/file-browser-upload-sessions/<upload_id>/chunk",
    methods=["PUT"],
)
def file_browser_upload_chunk(upload_id: str) -> Response:
    session_directory, upload_session = _load_file_browser_upload_session(upload_id)
    target = _authorize_file_browser_upload_session(upload_session)
    destination = target / upload_session["filename"]
    if destination.exists() or destination.is_symlink():
        _remove_file_browser_upload_session(upload_id)
        return _upload_error_response(
            f"{upload_session['filename']} already exists.",
            409,
        )

    try:
        offset = int(request.headers.get("Upload-Offset", ""))
    except ValueError:
        return _upload_error_response("Invalid upload offset.", 400)

    payload_file = session_directory / "payload.part"
    current_size = payload_file.stat().st_size
    if offset != current_size:
        response = _upload_error_response("Upload chunk is out of order.", 409)
        response.headers["Upload-Offset"] = str(current_size)
        return response

    content_length = request.content_length
    if content_length is None and upload_session["size"] == 0 and offset == 0:
        content_length = 0
    if content_length is None or content_length < 0:
        return _upload_error_response("Upload chunk size is missing.", 411)
    if content_length > _FILE_BROWSER_UPLOAD_CHUNK_SIZE:
        return _upload_error_response("Upload chunk is too large.", 413)
    if offset + content_length > upload_session["size"]:
        return _upload_error_response("Upload chunk exceeds the declared file size.", 400)
    if content_length == 0 and upload_session["size"] != 0:
        return _upload_error_response("Upload chunk is empty.", 400)

    payload = request.get_data(cache=False)
    if len(payload) != content_length:
        return _upload_error_response("Upload chunk size did not match its request.", 400)
    with payload_file.open("ab") as output:
        output.write(payload)
    os.utime(session_directory, None)

    uploaded_size = offset + len(payload)
    if uploaded_size < upload_session["size"]:
        response = jsonify({"uploaded_bytes": uploaded_size, "complete": False})
        response.headers["Cache-Control"] = "no-store"
        return response

    with _file_browser_quota_lock:
        limit_error = _file_browser_storage_limit_error(
            upload_session["root_name"],
            upload_session["size"],
            upload_id,
        )
        if limit_error is not None:
            _remove_file_browser_upload_session(upload_id)
            return _upload_error_response(limit_error, 413)

        try:
            os.link(payload_file, destination)
        except FileExistsError:
            _remove_file_browser_upload_session(upload_id)
            return _upload_error_response(
                f"{upload_session['filename']} already exists.",
                409,
            )
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            try:
                output = destination.open("xb")
            except FileExistsError:
                _remove_file_browser_upload_session(upload_id)
                return _upload_error_response(
                    f"{upload_session['filename']} already exists.",
                    409,
                )
            try:
                with output, payload_file.open("rb") as source:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
            except OSError:
                destination.unlink(missing_ok=True)
                raise

        _remove_file_browser_upload_session(upload_id)
    _get_or_create_file_browser_thumbnail(destination)
    response = jsonify({
        "uploaded_bytes": uploaded_size,
        "complete": True,
        "uploaded_count": 1,
    })
    response.status_code = 201
    response.headers["Cache-Control"] = "no-store"
    return response


@file_browser_blueprint.route(
    "/file-browser-upload-sessions/<upload_id>",
    methods=["DELETE"],
)
def cancel_file_browser_upload(upload_id: str) -> Response:
    _, upload_session = _load_file_browser_upload_session(upload_id)
    _authorize_file_browser_upload_session(upload_session)
    _remove_file_browser_upload_session(upload_id)
    response = jsonify({"cancelled": True})
    response.headers["Cache-Control"] = "no-store"
    return response


@file_browser_blueprint.route("/file-browser.webmanifest")
@file_browser_blueprint.route(
    "/file-browser-v6.webmanifest",
    endpoint="file_browser_manifest_v6",
)
@file_browser_blueprint.route(
    "/file-browser-v7.webmanifest",
    endpoint="file_browser_manifest_v7",
)
@file_browser_blueprint.route(
    "/file-browser-v8-light.webmanifest",
    defaults={"theme": "light"},
    endpoint="file_browser_manifest_v8_light",
)
@file_browser_blueprint.route(
    "/file-browser-v8-dark.webmanifest",
    defaults={"theme": "dark"},
    endpoint="file_browser_manifest_v8_dark",
)
@file_browser_blueprint.route(
    "/file-browser-v9-light.webmanifest",
    defaults={"theme": "light"},
    endpoint="file_browser_manifest_v9_light",
)
@file_browser_blueprint.route(
    "/file-browser-v9-dark.webmanifest",
    defaults={"theme": "dark"},
    endpoint="file_browser_manifest_v9_dark",
)
@file_browser_blueprint.route(
    "/file-browser-v10.webmanifest",
    defaults={"theme": "dark"},
    endpoint="file_browser_manifest_v10",
)
def file_browser_manifest(theme: str = "light") -> Response:
    theme_color = "#17191c" if theme == "dark" else "#f8fafd"
    start_url = url_for(".browse_files", relative_path="")
    response = jsonify({
        "id": start_url,
        "name": "Stremonster Files",
        "short_name": "Files",
        "description": "Browse and manage protected Stremonster files.",
        "start_url": start_url,
        "scope": start_url,
        "display": "standalone",
        "orientation": "portrait",
        "background_color": theme_color,
        "theme_color": theme_color,
        "icons": [
            {
                "src": url_for(".file_browser_icon_v7", size=192),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": url_for(".file_browser_icon_v7", size=512),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": url_for(".file_browser_maskable_icon_v7"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    })
    response.mimetype = "application/manifest+json"
    response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
    return response


@file_browser_blueprint.route("/file-browser-icon/<int:size>.png")
@file_browser_blueprint.route(
    "/file-browser-icon/v6/<int:size>.png",
    endpoint="file_browser_icon_v6",
)
@file_browser_blueprint.route(
    "/file-browser-icon/v7/<int:size>.png",
    endpoint="file_browser_icon_v7",
)
def file_browser_icon(size: int) -> WerkzeugResponse:
    icon_filename = {
        180: "file_browser_icon_180.png",
        192: "file_browser_icon_192.png",
        512: "file_browser_icon_512.png",
    }.get(size)
    if icon_filename is None:
        abort(404)
    response = send_from_directory(
        Path(__file__).resolve().parent / "res",
        icon_filename,
        mimetype="image/png",
    )
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


@file_browser_blueprint.route("/file-browser-icon/512-maskable.png")
@file_browser_blueprint.route(
    "/file-browser-icon/v6/512-maskable.png",
    endpoint="file_browser_maskable_icon_v6",
)
@file_browser_blueprint.route(
    "/file-browser-icon/v7/512-maskable.png",
    endpoint="file_browser_maskable_icon_v7",
)
def file_browser_maskable_icon() -> WerkzeugResponse:
    response = send_from_directory(
        Path(__file__).resolve().parent / "res",
        "file_browser_icon_512_maskable.png",
        mimetype="image/png",
    )
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


def _resolve_file_browser_download_selection(
    relative_paths: list[str],
) -> tuple[Path, list[tuple[Path, str]]]:
    if not relative_paths:
        abort(400)

    selected_paths: list[Path] = []
    root_name: str | None = None
    root_path: Path | None = None
    selection_parent: Path | None = None
    for relative_path in relative_paths:
        root, target = _resolve_file_browser_path(relative_path)
        if (
            target == root
            or not (target.is_file() or target.is_dir())
            or (root / relative_path).is_symlink()
            or FILE_BROWSER_PASSCODE_HASH_FILENAME in target.relative_to(root).parts
        ):
            abort(404)
        relative_target = target.relative_to(root)
        selected_root_name = relative_target.parts[0]
        if root_name is None:
            root_name = selected_root_name
            root_path = root
            selection_parent = target.parent
        elif selected_root_name != root_name or target.parent != selection_parent:
            abort(400)
        selected_paths.append(target)

    if root_name is None or root_path is None or selection_parent is None:
        abort(400)
    if _get_root_passcode_hash(root_name) is None:
        abort(404)
    if not _is_root_authorized(root_name):
        abort(403)

    download_files = _collect_file_browser_download_files(selected_paths)
    archive_paths: set[str] = set()
    files: list[tuple[Path, str]] = []
    for file_path in download_files:
        archive_path = (
            file_path.relative_to(selection_parent)
            .as_posix()
            .replace("\\", "_")
        )
        archive_parts = archive_path.split("/")
        if (
            not archive_path
            or archive_path.startswith("/")
            or re.match(r"[A-Za-z]:", archive_parts[0]) is not None
            or any(part in {"", ".", ".."} for part in archive_parts)
            or archive_path in archive_paths
        ):
            abort(400)
        archive_paths.add(archive_path)
        files.append((file_path, archive_path))

    return root_path, files


@file_browser_blueprint.route("/file-browser-download-manifests", methods=["POST"])
def file_browser_download_manifest() -> Response:
    root_path, files = _resolve_file_browser_download_selection(
        request.form.getlist("paths")
    )
    response = jsonify({
        "files": [
            {
                "name": file_path.name,
                "archive_path": archive_path,
                "url": url_for(
                    ".browse_files",
                    relative_path=file_path.relative_to(root_path).as_posix(),
                ),
            }
            for file_path, archive_path in files
        ],
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _iter_file_browser_zip_chunks(file_path: Path) -> Iterator[bytes]:
    with file_path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            yield chunk


@file_browser_blueprint.route("/file-browser-download-zip", methods=["POST"])
def file_browser_download_zip() -> Response:
    _, files = _resolve_file_browser_download_selection(request.form.getlist("paths"))
    if not files:
        abort(400)

    zip_entries: list[tuple[Path, str, os.stat_result]] = []
    for file_path, archive_path in files:
        if file_path.is_symlink() or not file_path.is_file():
            abort(404)
        zip_entries.append((file_path, archive_path, file_path.stat()))

    def zip_members() -> Iterator[tuple[str, datetime, int, Method, Iterator[bytes]]]:
        for file_path, archive_path, file_stat in zip_entries:
            yield (
                archive_path,
                datetime.fromtimestamp(file_stat.st_mtime),
                S_IFREG | 0o644,
                ZIP_AUTO(file_stat.st_size, level=0),
                _iter_file_browser_zip_chunks(file_path),
            )

    response = Response(
        stream_zip(zip_members()),
        mimetype="application/zip",
    )
    response.headers["Content-Disposition"] = 'attachment; filename="selected-files.zip"'
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["X-Accel-Buffering"] = "no"
    return response


@file_browser_blueprint.route(
    "/file-browser-shares/<root_name>",
    methods=["POST"],
)
def create_file_browser_share(root_name: str) -> Response:
    root_passcode_hash = _require_file_browser_share_access(root_name)
    relative_path = request.form.get("relative_path", "")
    root, target = _resolve_file_browser_share_target(root_name, relative_path)
    expires_at = _share_expiry_timestamp()
    token = secrets.token_urlsafe(32)
    share_record: FileBrowserShare = {
        "share_id": secrets.token_urlsafe(16),
        "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
        "absolute_path": str(target),
        "expires_at": expires_at,
    }

    with _file_browser_share_lock:
        passcode_data = _get_root_passcode_data(root_name)
        if passcode_data is None or passcode_data["passcode_hash"] != root_passcode_hash:
            abort(404)
        now = int(time.time())
        existing_shares: list[FileBrowserShare] = []
        for share in passcode_data["shares"]:
            expires_at = share["expires_at"]
            if expires_at is None or expires_at > now:
                existing_shares.append(share)
        existing_shares.append(share_record)
        passcode_data["shares"] = existing_shares
        _store_root_passcode_data(root / root_name, passcode_data)

    response = jsonify({
        "url": url_for(
            ".file_browser_shared_file",
            root_name=root_name,
            token=token,
        ),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


def _require_file_browser_share_access(root_name: str) -> str:
    root_passcode_hash = _get_root_passcode_hash(root_name)
    if root_passcode_hash is None:
        abort(404)
    if _is_root_unprotected(root_passcode_hash) or not _is_root_authorized(root_name):
        abort(403)
    return root_passcode_hash


def _resolve_file_browser_share_target(
    root_name: str,
    relative_path: str,
) -> tuple[Path, Path]:
    requested_path = Path(relative_path)
    if (
        requested_path.is_absolute()
        or ".." in requested_path.parts
        or not requested_path.parts
        or requested_path.parts[0] != root_name
    ):
        abort(400)

    root, target = _resolve_file_browser_path(relative_path)
    relative_target = target.relative_to(root)
    if (
        not (target.is_file() or target.is_dir())
        or not relative_target.parts
        or relative_target.parts[0] != root_name
        or FILE_BROWSER_PASSCODE_HASH_FILENAME in relative_target.parts
        or FILE_BROWSER_UPLOAD_STAGING_DIRECTORY in relative_target.parts
    ):
        abort(404)

    requested_target = root
    for path_part in requested_path.parts:
        requested_target = requested_target / path_part
        if requested_target.is_symlink():
            abort(404)
    return root, target


@file_browser_blueprint.route(
    "/file-browser-shares/<root_name>",
    methods=["GET"],
)
def list_file_browser_shares(root_name: str) -> Response:
    _require_file_browser_share_access(root_name)
    relative_path = request.args.get("relative_path", "")
    _, target = _resolve_file_browser_share_target(root_name, relative_path)
    target_path = str(target)

    with _file_browser_share_lock:
        passcode_data = _get_root_passcode_data(root_name)
        if passcode_data is None:
            abort(404)
        now = int(time.time())
        active_shares: list[FileBrowserShare] = []
        share_ids: set[str] = set()
        links: list[dict[str, int | str | None]] = []
        changed = False
        for share in passcode_data["shares"]:
            expires_at = share["expires_at"]
            if expires_at is not None and expires_at <= now:
                changed = True
                continue
            if (
                not _FILE_BROWSER_SHARE_ID_PATTERN.fullmatch(share["share_id"])
                or share["share_id"] in share_ids
            ):
                share["share_id"] = secrets.token_urlsafe(16)
                while share["share_id"] in share_ids:
                    share["share_id"] = secrets.token_urlsafe(16)
                changed = True
            share_ids.add(share["share_id"])
            active_shares.append(share)
            if share["absolute_path"] == target_path:
                links.append({
                    "id": share["share_id"],
                    "expires_at": share["expires_at"],
                })

        if changed:
            passcode_data["shares"] = active_shares
            _store_root_passcode_data(FILE_BROWSER_ROOT / root_name, passcode_data)

    response = jsonify({"shares": links})
    response.headers["Cache-Control"] = "no-store"
    return response


@file_browser_blueprint.route(
    "/file-browser-shares/<root_name>/<share_id>",
    methods=["DELETE"],
)
def delete_file_browser_share(root_name: str, share_id: str) -> Response:
    _require_file_browser_share_access(root_name)
    if not _FILE_BROWSER_SHARE_ID_PATTERN.fullmatch(share_id):
        abort(404)
    relative_path = request.args.get("relative_path", "")
    _, target = _resolve_file_browser_share_target(root_name, relative_path)
    target_path = str(target)

    with _file_browser_share_lock:
        passcode_data = _get_root_passcode_data(root_name)
        if passcode_data is None:
            abort(404)
        remaining_shares = [
            share
            for share in passcode_data["shares"]
            if not (
                share["share_id"] == share_id
                and share["absolute_path"] == target_path
            )
        ]
        if len(remaining_shares) == len(passcode_data["shares"]):
            abort(404)
        passcode_data["shares"] = remaining_shares
        _store_root_passcode_data(FILE_BROWSER_ROOT / root_name, passcode_data)

    response = Response(status=204)
    response.headers["Cache-Control"] = "no-store"
    return response


@file_browser_blueprint.route(
    "/file-browser-share/<root_name>/<token>",
    defaults={"relative_path": ""},
    methods=["GET"],
)
@file_browser_blueprint.route(
    "/file-browser-share/<root_name>/<token>/<path:relative_path>",
    methods=["GET"],
)
def file_browser_shared_file(
    root_name: str,
    token: str,
    relative_path: str,
) -> Response | WerkzeugResponse:
    share = _file_browser_share_record(root_name, token)
    if share is None:
        abort(404)

    root = FILE_BROWSER_ROOT.resolve()
    shared_target = Path(share["absolute_path"])
    if not shared_target.is_absolute():
        abort(404)
    try:
        resolved_shared_target = shared_target.resolve(strict=True)
        relative_shared_target = resolved_shared_target.relative_to(root)
    except (OSError, ValueError):
        abort(404)
    if (
        resolved_shared_target != shared_target
        or not (resolved_shared_target.is_file() or resolved_shared_target.is_dir())
        or not relative_shared_target.parts
        or relative_shared_target.parts[0] != root_name
        or FILE_BROWSER_PASSCODE_HASH_FILENAME in relative_shared_target.parts
        or FILE_BROWSER_UPLOAD_STAGING_DIRECTORY in relative_shared_target.parts
    ):
        abort(404)

    requested_path = Path(relative_path)
    if requested_path.is_absolute() or ".." in requested_path.parts:
        abort(404)
    if resolved_shared_target.is_file() and requested_path.parts:
        abort(404)

    target = resolved_shared_target
    for path_part in requested_path.parts:
        target = target / path_part
        if target.is_symlink():
            abort(404)
    try:
        resolved_target = target.resolve(strict=True)
        relative_target = resolved_target.relative_to(root)
        resolved_target.relative_to(resolved_shared_target)
    except (OSError, ValueError):
        abort(404)
    if (
        resolved_target != target
        or not (resolved_target.is_file() or resolved_target.is_dir())
        or FILE_BROWSER_PASSCODE_HASH_FILENAME in relative_target.parts
        or FILE_BROWSER_UPLOAD_STAGING_DIRECTORY in relative_target.parts
    ):
        abort(404)

    if resolved_target.is_dir():
        entries: list[FileBrowserEntry] = []
        for entry in resolved_target.iterdir():
            if (
                entry.name in {
                    FILE_BROWSER_PASSCODE_HASH_FILENAME,
                    FILE_BROWSER_UPLOAD_STAGING_DIRECTORY,
                }
                or entry.is_symlink()
                or not (entry.is_dir() or entry.is_file())
            ):
                continue
            is_directory = entry.is_dir()
            entries.append({
                "name": entry.name,
                "path": (requested_path / entry.name).as_posix(),
                "is_directory": is_directory,
                "size": 0 if is_directory else entry.stat().st_size,
                "is_shared": False,
                "preview_type": None,
            })
        entries.sort(
            key=lambda entry: (not entry["is_directory"], entry["name"].casefold())
        )
        response = render_template(
            "file_browser_shared.html",
            root_name=root_name,
            token=token,
            shared_folder=resolved_shared_target.name,
            current_path=requested_path.as_posix() if requested_path.parts else "",
            parent_path=(
                requested_path.parent.as_posix()
                if requested_path.parent.parts
                else ""
            ),
            entries=entries,
        )
        response = Response(response, mimetype="text/html")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    response = send_from_directory(
        str(root),
        relative_target.as_posix(),
        as_attachment=True,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@file_browser_blueprint.route("/files/", defaults={"relative_path": ""}, methods=["GET", "POST"])
@file_browser_blueprint.route("/files/<path:relative_path>", methods=["GET", "POST"])
def browse_files(relative_path: str) -> Response | WerkzeugResponse | tuple[str, int]:
    root, target = _resolve_file_browser_path(relative_path)
    if target.is_file():
        relative_target = target.relative_to(root)
        if FILE_BROWSER_PASSCODE_HASH_FILENAME in relative_target.parts:
            abort(404)
        if request.method != "GET":
            abort(405)
        root_name = relative_target.parts[0]
        root_passcode_hash = _get_root_passcode_hash(root_name)
        if root_passcode_hash is None:
            abort(404)
        if (
            not _is_root_unprotected(root_passcode_hash)
            and not _is_root_authorized(root_name)
        ):
            abort(403)

        preview_mimetype = mimetypes.guess_type(target.name)[0]
        inline_preview = preview_mimetype in _BROWSER_PREVIEW_MIME_TYPES
        if request.args.get("thumbnail") == "1":
            thumbnail_path = _get_or_create_file_browser_thumbnail(target)
            if thumbnail_path is None:
                abort(404)
            response = send_file(thumbnail_path, mimetype="image/jpeg")
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response

        if request.args.get("preview") == "1" and inline_preview:
            return Response(
                render_template(
                    "file_browser_preview.html",
                    file_name=target.name,
                    preview_type=_get_file_browser_preview_type(target.name),
                    media_url=url_for(
                        ".browse_files",
                        relative_path=relative_target.as_posix(),
                        media="1",
                    ),
                ),
                mimetype="text/html",
            )

        inline_media = request.args.get("media") == "1" and inline_preview
        response = send_from_directory(
            str(root),
            relative_target.as_posix(),
            mimetype=preview_mimetype if inline_media else None,
            as_attachment=not inline_media,
        )
        if inline_media:
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    if not target.is_dir():
        abort(404)

    if target == root:
        error = None
        status = 200
        if request.method == "POST":
            action = request.form.get("action")
            if action == "create_root":
                root_name = request.form.get("root_name", "").strip()
                root_passcode = request.form.get("root_passcode", "")
                admin_passcode = request.form.get("admin_passcode", "")
                storage_limit_bytes: int | None = None
                try:
                    storage_limit_bytes = (
                        None
                        if request.form.get("no_storage_limit") == "true"
                        else _parse_storage_limit_gb(
                            request.form.get("storage_limit_gb", "")
                        )
                    )
                except ValueError as exception:
                    error = str(exception)
                    status = 400
                if error is None:
                    if root_passcode and not FILE_BROWSER_SESSION_SECRET:
                        error = "Set FILE_BROWSER_SESSION_SECRET before creating protected folders."
                        status = 503
                    elif not FILE_BROWSER_ADMIN_PASSCODE:
                        error = "Set FILE_BROWSER_ADMIN_PASSCODE before creating folders."
                        status = 503
                    elif not _is_valid_folder_name(root_name):
                        error = "Enter a valid folder name."
                        status = 400
                    else:
                        admin_matches, retry_after = _verify_file_browser_passcode(
                            admin_passcode,
                            admin_only=True,
                        )
                        if not admin_matches:
                            error = (
                                "Incorrect admin passcode. Check FILE_BROWSER_ADMIN_PASSCODE "
                                f"and enter its value without .env quotes. Try again in {retry_after} seconds."
                            )
                            status = 429
                        elif not _create_file_browser_root(
                            root_name,
                            root_passcode,
                            storage_limit_bytes,
                        ):
                            error = "A root folder with that name already exists."
                            status = 409
                        else:
                            if root_passcode:
                                _authorize_root(root_name)
                            return flask_redirect(url_for(".browse_files", relative_path=root_name))
            elif action in {
                "rename_root",
                "delete_root",
                "update_root_storage_limit",
                "change_root_passcode",
            }:
                root_name = request.form.get("root_name", "").strip()
                root_passcode_hash = _get_root_passcode_hash(root_name)
                if root_passcode_hash is None:
                    abort(404)
                admin_only = action in {"rename_root", "update_root_storage_limit"}
                if admin_only and not FILE_BROWSER_ADMIN_PASSCODE:
                    error = "Set FILE_BROWSER_ADMIN_PASSCODE before editing root folders."
                    status = 503
                else:
                    passcode_matches, retry_after = _verify_file_browser_passcode(
                        request.form.get("passcode", ""),
                        root_passcode_hash,
                        admin_only=admin_only,
                    )
                    if not passcode_matches:
                        if admin_only:
                            error = (
                                "Incorrect admin passcode. Check FILE_BROWSER_ADMIN_PASSCODE "
                                f"and enter its value without .env quotes. Try again in {retry_after} seconds."
                            )
                        elif action == "change_root_passcode":
                            error = (
                                "Incorrect folder or admin passcode. "
                                f"Try again in {retry_after} seconds."
                            )
                        else:
                            error = f"Incorrect passcode. Try again in {retry_after} seconds."
                        status = 429
                    elif action == "rename_root":
                        new_name = request.form.get("new_name", "").strip()
                        if not _is_valid_folder_name(new_name):
                            error = "Enter a valid new folder name."
                            status = 400
                        elif new_name == root_name:
                            return flask_redirect(url_for(".browse_files", relative_path=""))
                        elif not _rename_file_browser_root(root_name, new_name):
                            error = "A folder with that name already exists or could not be renamed."
                            status = 409
                        else:
                            return flask_redirect(url_for(".browse_files", relative_path=""))
                    elif action == "update_root_storage_limit":
                        try:
                            storage_limit_bytes = (
                                None
                                if request.form.get("no_storage_limit") == "true"
                                else _parse_storage_limit_gb(
                                    request.form.get("storage_limit_gb", "")
                                )
                            )
                        except ValueError as exception:
                            error = str(exception)
                            status = 400
                        else:
                            passcode_data = _get_root_passcode_data(root_name)
                            if passcode_data is None:
                                abort(404)
                            passcode_data["storage_limit_bytes"] = storage_limit_bytes
                            _store_root_passcode_data(
                                FILE_BROWSER_ROOT / root_name,
                                passcode_data,
                            )
                            return flask_redirect(url_for(".browse_files", relative_path=""))
                    elif action == "change_root_passcode":
                        new_passcode = request.form.get("new_passcode", "")
                        if not new_passcode and not _is_root_unprotected(root_passcode_hash):
                            error = "A protected folder must have a passcode."
                            status = 400
                        elif new_passcode != request.form.get("confirm_new_passcode", ""):
                            error = "The new passcodes do not match."
                            status = 400
                        elif new_passcode and not FILE_BROWSER_SESSION_SECRET:
                            error = (
                                "Set FILE_BROWSER_SESSION_SECRET before protecting folders "
                                "with a passcode."
                            )
                            status = 503
                        else:
                            passcode_data = _get_root_passcode_data(root_name)
                            if passcode_data is None:
                                abort(404)
                            passcode_data["passcode_hash"] = generate_password_hash(new_passcode)
                            _store_root_passcode_data(
                                FILE_BROWSER_ROOT / root_name,
                                passcode_data,
                            )
                            _lock_root(root_name)
                            return flask_redirect(url_for(".browse_files", relative_path=""))
                    elif not _delete_file_browser_root(root_name):
                        error = "The root folder could not be deleted."
                        status = 409
                    else:
                        return flask_redirect(url_for(".browse_files", relative_path=""))
            else:
                abort(400)

        return render_template(
            "file_browser.html",
            view_mode="landing",
            current_path="",
            current_root="",
            root_directories=_list_file_browser_roots(),
            entries=[],
            error=error,
            admin_configured=bool(FILE_BROWSER_ADMIN_PASSCODE),
            session_configured=bool(FILE_BROWSER_SESSION_SECRET),
        ), status

    relative_target = target.relative_to(root)
    root_name = relative_target.parts[0]
    root_path = root / root_name
    root_passcode_hash = _get_root_passcode_hash(root_name)
    if root_passcode_hash is None or not root_path.is_dir():
        abort(404)

    current_path = "" if target == root else target.relative_to(root).as_posix()
    if (
        not _is_root_unprotected(root_passcode_hash)
        and not _is_root_authorized(root_name)
    ):
        error = None
        status = 200
        if request.method == "POST":
            if request.form.get("action") != "unlock_root":
                abort(403)
            if not FILE_BROWSER_SESSION_SECRET:
                error = "Set FILE_BROWSER_SESSION_SECRET before unlocking protected folders."
                status = 503
            else:
                passcode_matches, retry_after = _verify_file_browser_passcode(
                    request.form.get("passcode", ""),
                    root_passcode_hash,
                )
                if not passcode_matches:
                    error = f"Incorrect passcode. Try again in {retry_after} seconds."
                    status = 429
                else:
                    _authorize_root(root_name)
                    return flask_redirect(
                        url_for(
                            ".browse_files",
                            relative_path=current_path,
                            after_unlock="1",
                        )
                    )

        return render_template(
            "file_browser.html",
            view_mode="unlock",
            current_path=current_path,
            current_root=root_name,
            root_directories=_list_file_browser_roots(),
            entries=[],
            error=error,
            admin_configured=bool(FILE_BROWSER_ADMIN_PASSCODE),
            session_configured=bool(FILE_BROWSER_SESSION_SECRET),
        ), status

    error = None
    status = 200
    if request.method == "POST":
        action = request.form.get("action")
        if action == "lock_root":
            _lock_root(root_name)
            return flask_redirect(url_for(".browse_files", relative_path=root_name))
        elif action == "move_entries":
            selected_names = list(dict.fromkeys(request.form.getlist("entry_names")))
            if not selected_names or any(
                not _is_valid_entry_name(name) for name in selected_names
            ):
                abort(400)

            selected_paths = [target / name for name in selected_names]
            if any(
                path.is_symlink() or not (path.is_file() or path.is_dir())
                for path in selected_paths
            ):
                abort(404)

            destination_relative = Path(request.form.get("destination_path", ""))
            if (
                destination_relative.is_absolute()
                or not destination_relative.parts
                or ".." in destination_relative.parts
                or destination_relative.parts[0] != root_name
            ):
                abort(400)

            destination_root, destination = _resolve_file_browser_path(
                destination_relative.as_posix()
            )
            relative_destination = destination.relative_to(destination_root)
            if (
                not destination.is_dir()
                or not relative_destination.parts
                or relative_destination.parts[0] != root_name
                or FILE_BROWSER_PASSCODE_HASH_FILENAME in relative_destination.parts
                or FILE_BROWSER_UPLOAD_STAGING_DIRECTORY in relative_destination.parts
            ):
                abort(404)

            requested_destination = destination_root
            for path_part in destination_relative.parts:
                requested_destination = requested_destination / path_part
                if requested_destination.is_symlink():
                    abort(404)

            create_new_folder = request.form.get("create_new_folder") == "true"
            move_destination = destination
            if create_new_folder:
                new_folder_name = request.form.get("new_folder_name", "").strip()
                if not _is_valid_folder_name(new_folder_name):
                    error = "Enter a valid new folder name."
                    status = 400
                else:
                    move_destination = destination / new_folder_name
                    if move_destination.exists() or move_destination.is_symlink():
                        error = "A folder or file with that name already exists."
                        status = 409
            elif destination == target:
                error = "Choose a destination other than the current folder."
                status = 400

            if error is None and any(
                move_destination == selected_path
                or selected_path in move_destination.parents
                for selected_path in selected_paths
                if selected_path.is_dir()
            ):
                error = "A folder cannot be moved into itself or one of its subfolders."
                status = 400

            destination_paths = [
                move_destination / selected_path.name
                for selected_path in selected_paths
            ]
            if error is None and any(
                destination_path.exists() or destination_path.is_symlink()
                for destination_path in destination_paths
            ):
                error = "An item with that name already exists in the destination."
                status = 409

            if error is None:
                created_destination = False
                moved_paths: list[tuple[Path, Path]] = []
                try:
                    if create_new_folder:
                        move_destination.mkdir()
                        created_destination = True
                    for source_path, destination_path in zip(
                        selected_paths,
                        destination_paths,
                    ):
                        source_path.rename(destination_path)
                        moved_paths.append((source_path, destination_path))
                        _move_file_browser_thumbnail_cache(
                            source_path,
                            destination_path,
                        )
                    _update_file_browser_shares_for_moved_paths(
                        root_name,
                        moved_paths,
                    )
                except (OSError, RuntimeError) as exception:
                    logger.error(f"Could not move file-browser items: {exception}")
                    rollback_failed = False
                    for source_path, destination_path in reversed(moved_paths):
                        try:
                            destination_path.rename(source_path)
                            _move_file_browser_thumbnail_cache(
                                destination_path,
                                source_path,
                            )
                        except OSError as rollback_error:
                            rollback_failed = True
                            logger.error(
                                "Could not roll back a file-browser move from "
                                f"{destination_path} to {source_path}: {rollback_error}"
                            )
                    if created_destination:
                        try:
                            move_destination.rmdir()
                        except OSError as cleanup_error:
                            rollback_failed = True
                            logger.error(
                                f"Could not remove the empty move destination "
                                f"{move_destination}: {cleanup_error}"
                            )
                    error = (
                        "The move failed and could not be fully rolled back. "
                        "Refresh the folder and verify item locations."
                        if rollback_failed
                        else "The selected items could not be moved."
                    )
                    status = 409
                else:
                    return flask_redirect(
                        url_for(".browse_files", relative_path=current_path)
                    )
        elif action == "delete_entries":
            selected_names = list(dict.fromkeys(request.form.getlist("entry_names")))
            if not selected_names or any(
                not _is_valid_entry_name(name) for name in selected_names
            ):
                abort(400)

            selected_paths = [target / name for name in selected_names]
            if any(path.is_symlink() or not path.exists() for path in selected_paths):
                abort(404)
            if any(path.is_dir() and any(path.iterdir()) for path in selected_paths):
                error = "Selected folders must be empty before they can be deleted."
                status = 409
            else:
                deleted_paths: list[Path] = []
                try:
                    for path in selected_paths:
                        deleted_path = path.resolve()
                        if path.is_dir():
                            path.rmdir()
                        else:
                            path.unlink()
                        deleted_paths.append(deleted_path)
                        _delete_file_browser_thumbnail_cache(deleted_path)
                except OSError as exception:
                    _remove_file_browser_shares_for_deleted_paths(
                        root_name,
                        deleted_paths,
                    )
                    if exception.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        raise
                    error = "One or more selected items could not be deleted."
                    status = 409
                else:
                    _remove_file_browser_shares_for_deleted_paths(
                        root_name,
                        deleted_paths,
                    )
                    return flask_redirect(
                        url_for(".browse_files", relative_path=current_path)
                    )
        elif action == "delete_entry":
            entry_name = request.form.get("entry_name", "")
            if not _is_valid_entry_name(entry_name):
                abort(400)
            entry_path = target / entry_name
            if entry_path.is_symlink() or not entry_path.exists():
                abort(404)
            deleted_path = entry_path.resolve()
            try:
                if entry_path.is_dir():
                    entry_path.rmdir()
                else:
                    entry_path.unlink()
            except OSError as exception:
                if exception.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
                error = "Folders must be empty before they can be deleted."
                status = 409
            else:
                _delete_file_browser_thumbnail_cache(deleted_path)
                _remove_file_browser_shares_for_deleted_paths(
                    root_name,
                    [deleted_path],
                )
                return flask_redirect(url_for(".browse_files", relative_path=current_path))
        elif action == "rename_entry":
            entry_name = request.form.get("entry_name", "")
            new_name = request.form.get("new_name", "").strip()
            if not _is_valid_entry_name(entry_name):
                abort(400)
            if not _is_valid_folder_name(new_name):
                error = "Enter a valid new name."
                status = 400
            else:
                entry_path = target / entry_name
                if entry_path.is_symlink() or not entry_path.exists():
                    abort(404)
                if new_name == entry_name:
                    return flask_redirect(url_for(".browse_files", relative_path=current_path))
                new_path = target / new_name
                if new_path.exists() or new_path.is_symlink():
                    error = "A file or folder with that name already exists."
                    status = 409
                else:
                    try:
                        entry_path.rename(new_path)
                    except FileExistsError:
                        error = "A file or folder with that name already exists."
                        status = 409
                    else:
                        _move_file_browser_thumbnail_cache(entry_path, new_path)
                        return flask_redirect(url_for(".browse_files", relative_path=current_path))
        elif action == "create_subdirectory":
            is_ajax_action = request.headers.get("X-Requested-With") == "XMLHttpRequest"
            folder_name = request.form.get("folder_name", "").strip()
            if not _is_valid_folder_name(folder_name):
                error = "Enter a valid folder name."
                status = 400
            else:
                try:
                    (target / folder_name).mkdir()
                except FileExistsError:
                    error = "A folder or file with that name already exists."
                    status = 409
                else:
                    if is_ajax_action:
                        response = jsonify({"created": True})
                        response.status_code = 201
                        response.headers["Cache-Control"] = "no-store"
                        return response
                    return flask_redirect(url_for(".browse_files", relative_path=current_path))
            if is_ajax_action:
                return _upload_error_response(error, status)
        elif action == "upload":
            is_ajax_upload = request.headers.get("X-Requested-With") == "XMLHttpRequest"
            uploaded_files = request.files.getlist("file")
            if not uploaded_files:
                error = "Choose at least one file to upload."
                status = 400
                if is_ajax_upload:
                    response = jsonify({"error": error, "uploaded_count": 0})
                    response.status_code = status
                    response.headers["Cache-Control"] = "no-store"
                    return response
            else:
                upload_errors: list[str] = []
                uploaded_count = 0
                for uploaded_file in uploaded_files:
                    filename = secure_filename(uploaded_file.filename or "")
                    if not filename or not _is_valid_entry_name(filename):
                        upload_errors.append("A selected file has no valid filename.")
                        continue

                    destination = target / filename
                    try:
                        uploaded_file.stream.seek(0, os.SEEK_END)
                        file_size = uploaded_file.stream.tell()
                        uploaded_file.stream.seek(0)
                    except (OSError, AttributeError):
                        upload_errors.append(f"Could not determine the size of {filename}.")
                        continue

                    with _file_browser_quota_lock:
                        limit_error = _file_browser_storage_limit_error(
                            root_name,
                            file_size,
                        )
                        if limit_error is not None:
                            upload_errors.append(f"{filename}: {limit_error}")
                            status = 413
                            continue
                        try:
                            output = destination.open("xb")
                        except FileExistsError:
                            upload_errors.append(f"{filename} already exists.")
                            status = 409
                            continue

                        try:
                            with output:
                                shutil.copyfileobj(uploaded_file.stream, output)
                        except OSError:
                            destination.unlink(missing_ok=True)
                            raise
                    _get_or_create_file_browser_thumbnail(destination)
                    uploaded_count += 1

                if upload_errors:
                    if uploaded_count:
                        upload_errors.insert(0, f"Uploaded {uploaded_count} file(s).")
                    error = " ".join(upload_errors)
                    if status not in (409, 413):
                        status = 400
                    if is_ajax_upload:
                        response = jsonify({
                            "error": error,
                            "uploaded_count": uploaded_count,
                        })
                        response.status_code = status
                        response.headers["Cache-Control"] = "no-store"
                        return response
                elif uploaded_count:
                    if is_ajax_upload:
                        response = jsonify({"uploaded_count": uploaded_count})
                        response.status_code = 201
                        response.headers["Cache-Control"] = "no-store"
                        return response
                    return flask_redirect(url_for(".browse_files", relative_path=current_path))
        else:
            abort(400)

    shared_paths: set[str] = set()
    with _file_browser_share_lock:
        passcode_data = _get_root_passcode_data(root_name)
        if passcode_data is not None:
            now = int(time.time())
            shared_paths = {
                str(Path(share["absolute_path"]).resolve())
                for share in passcode_data["shares"]
                if share["expires_at"] is None or share["expires_at"] > now
            }

    entries: list[FileBrowserEntry] = []
    for entry in target.iterdir():
        if entry.name == FILE_BROWSER_PASSCODE_HASH_FILENAME or entry.is_symlink():
            continue
        is_directory = entry.is_dir()
        entry_path = f"{current_path}/{entry.name}".lstrip("/")
        entries.append({
            "name": entry.name,
            "path": entry_path,
            "is_directory": is_directory,
            "size": 0 if is_directory else entry.stat().st_size,
            "is_shared": str(entry.resolve()) in shared_paths,
            "preview_type": (
                None
                if is_directory
                else _get_file_browser_preview_type(entry.name)
            ),
        })
    entries.sort(key=lambda entry: (not entry["is_directory"], entry["name"].casefold()))

    parent_path = str(Path(current_path).parent) if current_path else ""
    if parent_path == ".":
        parent_path = ""
    storage_used_bytes, storage_limit_bytes = _get_root_storage_stats(root_name)
    return render_template(
        "file_browser.html",
        view_mode="browser",
        current_path=current_path,
        current_root=root_name,
        parent_path=parent_path,
        root_directories=_list_file_browser_roots(),
        entries=entries,
        error=error,
        admin_configured=bool(FILE_BROWSER_ADMIN_PASSCODE),
        session_configured=bool(FILE_BROWSER_SESSION_SECRET),
        root_is_protected=not _is_root_unprotected(root_passcode_hash),
        storage_used_bytes=storage_used_bytes,
        storage_limit_bytes=storage_limit_bytes,
        move_destinations=_list_file_browser_destination_directories(
            root_path,
            root_name,
        ),
    ), status


@file_browser_blueprint.after_request
def prevent_file_browser_page_caching(response: Response) -> Response:
    if (
        (request.path == "/files" or request.path.startswith("/files/"))
        and response.mimetype == "text/html"
    ):
        response.headers["Cache-Control"] = "no-store"
    return response
