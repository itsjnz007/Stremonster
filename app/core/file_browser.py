import errno
import hmac
import os
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from datetime import timedelta
from math import ceil, ldexp
from pathlib import Path
from threading import Lock
from typing import TypedDict, cast

from flask import (
    Blueprint,
    Flask,
    abort,
    jsonify,
    redirect as flask_redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask.wrappers import Response
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from werkzeug.wrappers import Response as WerkzeugResponse

from app.config import (
    CACHE_DIR,
    FILE_BROWSER_ADMIN_PASSCODE,
    FILE_BROWSER_ROOT,
    FILE_BROWSER_SESSION_SECRET,
)
from app.core.logger import Logger

logger = Logger("server")
file_browser_blueprint = Blueprint("file_browser", __name__)


def register_file_browser(app: Flask) -> None:
    app.secret_key = FILE_BROWSER_SESSION_SECRET
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
    app.register_blueprint(file_browser_blueprint)


FILE_BROWSER_PASSCODE_HASH_FILENAME = ".file-browser-passcode"
_LEGACY_FILE_BROWSER_DB_PATH = Path(CACHE_DIR).resolve() / "file_browser.sqlite3"


class FileBrowserEntry(TypedDict):
    name: str
    path: str
    is_directory: bool
    size: int


class FileBrowserRoot(TypedDict):
    name: str
    path: str


_file_browser_lockouts: dict[str, tuple[float, int]] = {}
_file_browser_lockouts_lock = Lock()
_legacy_file_browser_migration_lock = Lock()
_legacy_file_browser_migration_complete = False


def _resolve_file_browser_path(relative_path: str) -> tuple[Path, Path]:
    FILE_BROWSER_ROOT.mkdir(parents=True, exist_ok=True)
    root = FILE_BROWSER_ROOT.resolve()
    target = (root / relative_path).resolve()
    if target != root and root not in target.parents:
        abort(404)
    return root, target


def _list_file_browser_roots() -> list[FileBrowserRoot]:
    FILE_BROWSER_ROOT.mkdir(parents=True, exist_ok=True)
    roots: list[FileBrowserRoot] = []
    for directory in FILE_BROWSER_ROOT.iterdir():
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or _get_root_passcode_hash(directory.name) is None
        ):
            continue
        roots.append({"name": directory.name, "path": directory.name})
    roots.sort(key=lambda root: root["name"].casefold())
    return roots


def _get_root_passcode_hash(root_name: str) -> str | None:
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
    passcode_hash = hash_file.read_text(encoding="utf-8").strip()
    return passcode_hash or None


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


def _create_file_browser_root(name: str, passcode: str) -> bool:
    if not _is_valid_folder_name(name) or not passcode:
        return False
    directory = FILE_BROWSER_ROOT / name
    try:
        directory.mkdir()
    except FileExistsError:
        return False
    try:
        _store_root_passcode_hash(directory, generate_password_hash(passcode))
    except OSError:
        try:
            directory.rmdir()
        except OSError as cleanup_error:
            logger.error(f"Could not remove incomplete root folder {name}: {cleanup_error}")
        raise
    return True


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
    return True


def _delete_file_browser_root(name: str) -> bool:
    directory = FILE_BROWSER_ROOT / name
    passcode_hash = _get_root_passcode_hash(name)
    hash_file = directory / FILE_BROWSER_PASSCODE_HASH_FILENAME
    if passcode_hash is None:
        return False
    if any(entry.name != FILE_BROWSER_PASSCODE_HASH_FILENAME for entry in directory.iterdir()):
        return False
    hash_file.unlink()
    try:
        directory.rmdir()
    except OSError as exception:
        if directory.is_dir() and not hash_file.exists():
            _store_root_passcode_hash(directory, passcode_hash)
        if exception.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return False
        raise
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


@file_browser_blueprint.route("/file-browser-download-manifests", methods=["POST"])
def file_browser_download_manifest() -> Response:
    relative_paths = request.form.getlist("paths")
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

    if root_name is None or root_path is None:
        abort(400)
    if _get_root_passcode_hash(root_name) is None:
        abort(404)
    if not _is_root_authorized(root_name):
        abort(403)

    response = jsonify({
        "files": [
            {
                "name": file_path.name,
                "url": url_for(
                    ".browse_files",
                    relative_path=file_path.relative_to(root_path).as_posix(),
                ),
            }
            for file_path in _collect_file_browser_download_files(selected_paths)
        ],
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


@file_browser_blueprint.route("/files/", defaults={"relative_path": ""}, methods=["GET", "POST"])
@file_browser_blueprint.route("/files/<path:relative_path>", methods=["GET", "POST"])
def browse_files(relative_path: str) -> Response | WerkzeugResponse | tuple[str, int]:
    root, target = _resolve_file_browser_path(relative_path)
    if target.is_file():
        if FILE_BROWSER_PASSCODE_HASH_FILENAME in target.relative_to(root).parts:
            abort(404)
        if request.method != "GET":
            abort(405)
        return send_from_directory(
            str(root),
            target.relative_to(root).as_posix(),
            as_attachment=True,
        )
    if not target.is_dir():
        abort(404)

    if target == root:
        _lock_root()
        error = None
        status = 200
        if request.method == "POST":
            action = request.form.get("action")
            if action == "create_root":
                root_name = request.form.get("root_name", "").strip()
                root_passcode = request.form.get("root_passcode", "")
                admin_passcode = request.form.get("admin_passcode", "")
                if not FILE_BROWSER_SESSION_SECRET:
                    error = "Set FILE_BROWSER_SESSION_SECRET before creating protected folders."
                    status = 503
                elif not FILE_BROWSER_ADMIN_PASSCODE:
                    error = "Set FILE_BROWSER_ADMIN_PASSCODE before creating protected folders."
                    status = 503
                elif not _is_valid_folder_name(root_name) or not root_passcode:
                    error = "Enter a valid folder name and a passcode."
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
                    elif not _create_file_browser_root(root_name, root_passcode):
                        error = "A root folder with that name already exists."
                        status = 409
                    else:
                        _authorize_root(root_name)
                        return flask_redirect(url_for(".browse_files", relative_path=root_name))
            elif action in {"rename_root", "delete_root"}:
                root_name = request.form.get("root_name", "").strip()
                root_passcode_hash = _get_root_passcode_hash(root_name)
                if root_passcode_hash is None:
                    abort(404)
                passcode_matches, retry_after = _verify_file_browser_passcode(
                    request.form.get("passcode", ""),
                    root_passcode_hash,
                )
                if not passcode_matches:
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
                elif not _delete_file_browser_root(root_name):
                    error = "Only empty root folders can be deleted."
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
    if not _is_root_authorized(root_name):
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
                    return flask_redirect(url_for(".browse_files", relative_path=current_path))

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
                try:
                    for path in selected_paths:
                        if path.is_dir():
                            path.rmdir()
                        else:
                            path.unlink()
                except OSError as exception:
                    if exception.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        raise
                    error = "One or more selected items could not be deleted."
                    status = 409
                else:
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
                        return flask_redirect(url_for(".browse_files", relative_path=current_path))
        elif action == "create_subdirectory":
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
                    return flask_redirect(url_for(".browse_files", relative_path=current_path))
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
                    uploaded_count += 1

                if upload_errors:
                    if uploaded_count:
                        upload_errors.insert(0, f"Uploaded {uploaded_count} file(s).")
                    error = " ".join(upload_errors)
                    if status != 409:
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
        })
    entries.sort(key=lambda entry: (not entry["is_directory"], entry["name"].casefold()))

    parent_path = str(Path(current_path).parent) if current_path else ""
    if parent_path == ".":
        parent_path = ""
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
    ), status


@file_browser_blueprint.after_request
def prevent_file_browser_page_caching(response: Response) -> Response:
    if (
        (request.path == "/files" or request.path.startswith("/files/"))
        and response.mimetype == "text/html"
    ):
        response.headers["Cache-Control"] = "no-store"
    return response
