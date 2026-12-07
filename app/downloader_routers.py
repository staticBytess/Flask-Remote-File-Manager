import os
import re
import subprocess
import threading
from datetime import datetime

from flask import render_template, request, jsonify, current_app

from .routes import main

# Downloader routes: URL queue, destination picker, yt-dlp launcher and its log.
# They register on the same `main` blueprint, so endpoint names are unchanged
# (main.downloader, main.get_yt_queue, main.start_yt_download, ...).

#Downloader
def _get_yt_files_path():
    # Resolves to <project_root>/app/scripts/yt_files.txt
    scripts_dir = os.path.join(current_app.root_path, "scripts")
    os.makedirs(scripts_dir, exist_ok=True)
    return os.path.join(scripts_dir, "yt_files.txt")

def _read_yt_queue():
    file_path = _get_yt_files_path()
    if not os.path.exists(file_path):
        return []
    items = []
    with open(file_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            # Stored as: url | custom_name (or just url if default)
            if " | " in line:
                url, name = line.split(" | ", 1)
                items.append({"url": url, "name": name})
            else:
                items.append({"url": line, "name": ""})
    return items

def _write_yt_queue(items):
    file_path = _get_yt_files_path()
    with open(file_path, "w", encoding="utf-8") as f:
        for item in items:
            url = item.get("url", "").strip()
            name = item.get("name", "").strip()
            if url:
                if name:
                    f.write(f"{url} | {name}\n")
                else:
                    f.write(f"{url}\n")

@main.route("/downloader")
def downloader():
    drives = current_app.config.get("DRIVE_PATHS", [])
    return render_template("downloader.html", drives=drives, categories=YT_CATEGORIES)

@main.route("/api/yt-queue", methods=["GET"])
def get_yt_queue():
    return jsonify({"items": _read_yt_queue()})

@main.route("/api/yt-queue", methods=["POST"])
def update_yt_queue():
    data = request.get_json(silent=True) or {}
    items = data.get("items", [])
    _write_yt_queue(items)
    return jsonify({"status": "ok", "items": _read_yt_queue()})


# DOWNLOAD DESTINATION + LAUNCHER
YT_CATEGORIES = sorted(["Anime", "Cartoons", "Movies", "Shows"])  # alphabetical

_INVALID_FOLDER_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_yt_lock = threading.Lock()
_yt_running = False


def _resolve_yt_dest(drive_index, category, subfolder):
    """Build <drive path>/<category>/<subfolder parts>. Returns (path, error)."""
    drives = current_app.config.get("DRIVE_PATHS", [])
    if (not isinstance(drive_index, int) or isinstance(drive_index, bool)
            or not 0 <= drive_index < len(drives)):
        return None, "Select a drive."
    if category not in YT_CATEGORIES:
        return None, "Select a category."

    drive_path = drives[drive_index]["path"]
    if not os.path.isdir(drive_path):
        return None, f"Drive path not found: {drive_path}"

    # Accept / or \ as separators, ignore empty parts ("a//b", leading/trailing slashes)
    parts = []
    for part in re.split(r"[\\/]+", subfolder or ""):
        part = part.strip()
        if not part:
            continue
        if part.endswith(".") or _INVALID_FOLDER_CHARS.search(part):
            return None, f'Invalid subfolder name "{part}": avoid < > : " | ? * and names ending in a dot.'
        parts.append(part)

    category_path = os.path.abspath(os.path.join(drive_path, category))
    dest = os.path.abspath(os.path.join(category_path, *parts))
    if os.path.commonpath([dest, category_path]) != category_path:
        return None, "Invalid subfolder."
    return dest, None


def _clean_yt_name(name):
    """Make a user-supplied filename safe to use as a yt-dlp output template."""
    name = _INVALID_FILENAME_CHARS.sub("_", name or "").strip().rstrip(".")
    return name.replace("%", "%%")  # keep yt-dlp from reading % as a template field


# Separate log for yt-dlp output (not the app's logs.txt), stored next to yt_files.txt
_YT_LOG_TAIL_BYTES = 64 * 1024
_yt_log_lock = threading.Lock()


def _get_yt_log_path():
    return os.path.join(os.path.dirname(_get_yt_files_path()), "yt_logs.txt")


def _yt_log(log_path, message):
    with _yt_log_lock:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{message}\n")


def _stamp(message):
    return f"[{datetime.now():%H:%M:%S}] {message}"


def _run_yt_downloads(items, dest, work_dir, log_path):
    global _yt_running

    def log(message):
        _yt_log(log_path, message)

    try:
        log("=" * 20)
        log(_stamp(f"Starting {len(items)} item(s) -> {dest}"))
        for i, item in enumerate(items, 1):
            cmd = [
                "yt-dlp", "-i",
                "--cookies", "cookies.txt",
                "--download-archive", "archive.txt",
                "--merge-output-format", "mkv",
                "--write-subs",
                "--write-auto-subs",
                "--sub-langs", "en.*,es.*",
                "--remote-components", "ejs:github",
                "--sleep-requests", "2",
                "--sleep-interval", "5",
                "--max-sleep-interval", "10",
                "--no-progress",
                "-P", dest,
            ]
            name = _clean_yt_name(item["name"])
            if name:
                cmd += ["-o", f"{name}.%(ext)s"]
            cmd.append(item["url"])

            log(_stamp(f"[{i}/{len(items)}] {item['url']}"))
            try:
                proc = subprocess.Popen(
                    cmd, cwd=work_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                )
                for line in proc.stdout:
                    log(line.rstrip())
                proc.wait()
                if proc.returncode != 0:
                    log(f"✗ yt-dlp exited with code {proc.returncode}")
            except FileNotFoundError:
                log("✗ yt-dlp was not found on PATH. Stopping.")
                break
        log(_stamp("Finished"))
    except Exception as e:
        log(f"✗ Unexpected error: {e}")
    finally:
        with _yt_lock:
            _yt_running = False


@main.route("/api/yt-download", methods=["POST"])
def start_yt_download():
    global _yt_running
    data = request.get_json(silent=True) or {}
    dest, error = _resolve_yt_dest(data.get("drive_index"), data.get("category"), data.get("subfolder", ""))
    if error:
        return jsonify({"error": error}), 400

    items = [i for i in _read_yt_queue() if i["url"].lower().startswith(("http://", "https://"))]
    if not items:
        return jsonify({"error": "The queue is empty."}), 400

    with _yt_lock:
        if _yt_running:
            return jsonify({"error": "A download is already running."}), 409
        _yt_running = True

    try:
        os.makedirs(dest, exist_ok=True)
        # cookies.txt / archive.txt are resolved relative to this folder (next to yt_files.txt)
        work_dir = os.path.dirname(_get_yt_files_path())
        threading.Thread(
            target=_run_yt_downloads,
            args=(items, dest, work_dir, _get_yt_log_path()),
            daemon=True,
        ).start()
    except Exception as e:
        with _yt_lock:
            _yt_running = False
        return jsonify({"error": str(e)}), 500

    return jsonify({"status": "started", "path": dest, "count": len(items)})


@main.route("/api/yt-log", methods=["GET"])
def get_yt_log():
    """Return new log text since ?offset=<bytes>. No offset (or a stale one) returns the last 64 KB with reset=true."""
    log_path = _get_yt_log_path()
    offset = request.args.get("offset", type=int)
    reset = False

    with _yt_log_lock:
        size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        if offset is None or offset < 0 or offset > size:
            offset = max(0, size - _YT_LOG_TAIL_BYTES)
            reset = True
        chunk = b""
        if size > offset:
            with open(log_path, "rb") as f:
                f.seek(offset)
                chunk = f.read()

    if reset and offset > 0:
        # Started mid-file: drop the partial first line
        newline = chunk.find(b"\n")
        chunk = chunk[newline + 1:] if newline != -1 else b""

    return jsonify({
        "text": chunk.decode("utf-8", errors="replace"),
        "offset": size,
        "reset": reset,
        "running": _yt_running,
    })


@main.route("/api/yt-log/clear", methods=["POST"])
def clear_yt_log():
    with _yt_log_lock:
        open(_get_yt_log_path(), "w", encoding="utf-8").close()
    return jsonify({"status": "ok"})