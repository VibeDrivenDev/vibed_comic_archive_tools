"""Flask web app: browse a comics folder, view pages as thumbnails, remove
pages, convert images and re-save as cbz."""

from __future__ import annotations

import io
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

from natsort import natsort_keygen
from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from PIL import Image
from werkzeug.exceptions import HTTPException

from . import ads, comicinfo, imaging, sources
from .archive import (COMIC_EXTENSIONS, ArchiveError, ComicCache, comicinfo_member,
                      write_cbz)

log = logging.getLogger("comic-tools")

COMICS_DIR = Path(os.environ.get("COMICS_DIR", "/comics")).resolve()
CACHE_DIR = Path(os.environ.get("CACHE_DIR", "/cache"))
CACHE_MAX_ENTRIES = int(os.environ.get("CACHE_MAX_ENTRIES", "20"))
# The memory of removed pages lives here. Use a volume that is kept (not the cache).
DATA_DIR = Path(os.environ.get("DATA_DIR") or CACHE_DIR)
THUMB_SIZES = (160, 240, 320, 480)

app = Flask(__name__, static_folder=None)
cache = ComicCache(CACHE_DIR, CACHE_MAX_ENTRIES)
ad_memory = ads.AdMemory(DATA_DIR / "ad-memory.sqlite")


def _memory_is_kept() -> bool | None:
    """False when the app was told to keep its data in DATA_DIR (the Docker
    image does this) but that folder is not a volume: the memory would then be
    lost whenever the container is recreated. None when this is not known."""
    if not os.environ.get("DATA_DIR"):
        return None
    return ads.is_mount_point(DATA_DIR)


MEMORY_KEPT = _memory_is_kept()
if MEMORY_KEPT is False:
    log.warning("%s is not a mounted volume. The ad memory is lost when the container is "
                "recreated. Mount a volume at %s (for example -v comic-data:%s).",
                DATA_DIR, DATA_DIR, DATA_DIR)

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
# One save per file at a time.
_file_locks: dict[Path, threading.Lock] = {}
_file_locks_guard = threading.Lock()


def _file_lock(path: Path) -> threading.Lock:
    with _file_locks_guard:
        return _file_locks.setdefault(path, threading.Lock())


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def resolve(rel: str | None, must_exist: bool = True) -> Path:
    """Map a path relative to COMICS_DIR to an absolute path, refusing
    anything that escapes the root (.., absolute paths, symlinks out)."""
    rel = (rel or "").strip().lstrip("/")
    path = (COMICS_DIR / rel).resolve()
    if not path.is_relative_to(COMICS_DIR):
        abort(403, "Path is outside the comics folder")
    if must_exist and not path.exists():
        abort(404, "Not found")
    return path


def relpath(path: Path) -> str:
    return path.relative_to(COMICS_DIR).as_posix() if path != COMICS_DIR else ""


def comic_file(rel: str | None) -> Path:
    path = resolve(rel)
    if not path.is_file() or path.suffix.lower() not in COMIC_EXTENSIONS:
        abort(400, "Not a comic archive")
    return path


def int_arg(name: str, default: int | None = None) -> int:
    value = request.args.get(name, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        abort(400, f"Invalid {name}")


@app.errorhandler(HTTPException)
def http_error(exc: HTTPException):
    return jsonify(error=exc.description), exc.code


@app.errorhandler(ArchiveError)
def archive_error(exc: ArchiveError):
    return jsonify(error=str(exc)), 422


@app.errorhandler(ValueError)
def value_error(exc: ValueError):
    return jsonify(error=str(exc)), 400


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------

STATIC_DIR = Path(__file__).parent / "static"


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/static/<path:name>")
def static_files(name):
    return send_from_directory(STATIC_DIR, name)


@app.get("/api/config")
def config():
    return jsonify(
        formats=list(imaging.FORMATS),
        thumb_sizes=THUMB_SIZES,
        extensions=sorted(COMIC_EXTENSIONS),
        comicinfo_fields=comicinfo.field_specs(),
        memory_kept=MEMORY_KEPT,
    )


@app.get("/api/browse")
def browse():
    path = resolve(request.args.get("path"))
    if not path.is_dir():
        abort(400, "Not a directory")
    dirs, files = [], []
    try:
        children = list(path.iterdir())
    except PermissionError:
        abort(403, "Permission denied")
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            if child.is_dir():
                dirs.append({"name": child.name, "path": relpath(child.resolve())
                             if child.resolve().is_relative_to(COMICS_DIR) else None})
            elif child.suffix.lower() in COMIC_EXTENSIONS and child.is_file():
                st = child.stat()
                files.append({"name": child.name, "path": relpath(child),
                              "size": st.st_size, "mtime": st.st_mtime})
        except OSError:
            continue
    key = natsort_keygen(key=lambda d: d["name"].lower())
    dirs = sorted((d for d in dirs if d["path"] is not None), key=key)
    files.sort(key=key)
    return jsonify(
        path=relpath(path),
        parent=None if path == COMICS_DIR else relpath(path.parent),
        dirs=dirs,
        files=files,
    )


@app.get("/api/comic")
def comic():
    path = comic_file(request.args.get("file"))
    contents = cache.open(path)
    st = path.stat()
    return jsonify(
        file=relpath(path),
        name=path.name,
        size=st.st_size,
        kind=contents.kind,
        version=contents.key,   # changes whenever the file changes; used in image URLs
        pages=[
            {"index": i, "name": p.name, "size": p.size,
             "width": p.width, "height": p.height}
            for i, p in enumerate(contents.pages)
        ],
        extras=contents.extras,
    )


def _guess_series_number(name: str) -> tuple[str, str]:
    """'Batman 015.cbz' -> ('Batman', '15')"""
    stem = Path(name).stem
    m = re.search(r"(\d+)\D*$", stem)
    if not m:
        return stem.strip(), ""
    series = re.sub(r"[\s_\-#]+$", "", stem[:m.start()]).strip()
    return series, str(int(m.group(1)))


@app.get("/api/comicinfo")
def get_comicinfo():
    path = comic_file(request.args.get("file"))
    contents = cache.open(path)
    member = comicinfo_member(contents)
    values, problem = {}, None
    if member:
        parsed = comicinfo.read_values((contents.root / member).read_bytes())
        if parsed is None:
            problem = f"{member} is not valid ComicInfo XML; saving new info replaces it"
        else:
            values = parsed
    series, number = _guess_series_number(path.name)
    return jsonify(exists=bool(member), problem=problem, values=values,
                   page_count=len(contents.pages),
                   guess={"Series": series, "Number": number})


@app.post("/api/comicinfo/fetch")
def fetch_comicinfo():
    """Look up metadata on the web. Nothing is saved; the UI shows the result
    for review."""
    body = request.get_json(silent=True) or {}
    comic_file(body.get("file"))  # the request must be about a real comic

    def text(key):
        return str(body.get(key) or "").strip()

    try:
        values, notes = sources.fetch_comicinfo(
            text("series"), text("number"), text("url"))
    except sources.FetchError as exc:
        return jsonify(error=str(exc)), 502
    return jsonify(values=values, notes=notes)


# --------------------------------------------------------------------------
# Ad memory
# --------------------------------------------------------------------------

@app.get("/api/ads/match")
def ads_match():
    """Which pages of a comic look like pages that were removed before."""
    path = comic_file(request.args.get("file"))
    contents = cache.open(path)
    results = ad_memory.match(cache.fingerprints(contents))
    pages = [{"page": i, **m} for i, m in enumerate(results) if m]
    return jsonify(selected=[p["page"] for p in pages], pages=pages)


@app.get("/api/ads")
def ads_list():
    return jsonify(clusters=ad_memory.clusters(), memory_kept=MEMORY_KEPT,
                   data_dir=str(DATA_DIR))


@app.get("/api/ads/<int:cluster_id>/thumb")
def ads_thumb(cluster_id):
    data = ad_memory.thumb(cluster_id)
    if data is None:
        abort(404, "No preview")
    resp = send_file(io.BytesIO(data), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.delete("/api/ads/<int:cluster_id>")
def ads_forget(cluster_id):
    if not ad_memory.forget(cluster_id):
        abort(404, "Unknown entry")
    return jsonify(ok=True)


def learn_removed(contents, path: Path, remove: set[int]) -> None:
    """Remember the removed pages. A problem here never fails the save."""
    try:
        fps = cache.fingerprints(contents)
        pages = []
        for i in sorted(remove):
            if fps[i] is not None:
                thumb = imaging.make_thumbnail(contents.page_path(i), 96)
                pages.append((fps[i], thumb))
        if pages:
            ad_memory.learn(relpath(path), pages)
    except Exception:
        log.exception("Could not remember removed pages of %s", path)


@app.get("/api/thumb")
def thumb():
    path = comic_file(request.args.get("file"))
    index = int_arg("page")
    size = int_arg("size", 240)
    size = min(THUMB_SIZES, key=lambda s: abs(s - size))
    contents = cache.open(path)
    thumb_path = cache.thumbnail(contents, index, size)
    resp = send_file(thumb_path, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.get("/api/page")
def page():
    path = comic_file(request.args.get("file"))
    contents = cache.open(path)
    src = contents.page_path(int_arg("page"))
    data, mime = imaging.browser_image(src)
    if data is None:
        resp = send_file(src, mimetype=mime)
    else:
        resp = send_file(io.BytesIO(data), mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.post("/api/preview")
def preview():
    """Convert a single page with the given options; used to judge
    quality/size before saving."""
    body = request.get_json(silent=True) or {}
    path = comic_file(body.get("file"))
    options = imaging.ConvertOptions.from_dict(body.get("convert"))
    contents = cache.open(path)
    try:
        index = int(body.get("page", 0))
    except (TypeError, ValueError):
        abort(400, "Invalid page")
    src = contents.page_path(index)
    data, ext = imaging.convert(src, options)
    with Image.open(io.BytesIO(data)) as im:
        w, h = im.size
        fmt = im.format
    shown, mime = data, Image.MIME.get(fmt, "image/png")
    if fmt not in imaging.BROWSER_FORMATS:
        tmp = io.BytesIO()
        with Image.open(io.BytesIO(data)) as im:
            im.convert("RGB").save(tmp, "PNG")
        shown, mime = tmp.getvalue(), "image/png"
    resp = send_file(io.BytesIO(shown), mimetype=mime)
    resp.headers["X-Original-Size"] = str(src.stat().st_size)
    resp.headers["X-Output-Size"] = str(len(data))
    resp.headers["X-Output-Dimensions"] = f"{w}x{h}"
    resp.headers["X-Output-Format"] = ext.lstrip(".")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/save")
def save():
    body = request.get_json(silent=True) or {}
    path = comic_file(body.get("file"))
    options = imaging.ConvertOptions.from_dict(body.get("convert"))
    mode = body.get("mode", "copy")
    if mode not in ("copy", "replace"):
        abort(400, "mode must be 'copy' or 'replace'")
    rename = bool(body.get("rename", False))
    try:
        remove = {int(i) for i in body.get("remove", [])}
    except (TypeError, ValueError):
        abort(400, "remove must be a list of page indices")

    new_info = None
    if body.get("comicinfo") is not None:
        new_info = comicinfo.clean_values(body["comicinfo"])

    contents = cache.open(path)
    if any(i < 0 or i >= len(contents.pages) for i in remove):
        abort(400, "Page index out of range")
    if len(remove) >= len(contents.pages):
        abort(400, "Cannot remove every page")
    if (not remove and options.is_noop() and not rename
            and new_info is None
            and mode == "replace" and path.suffix.lower() == ".cbz"):
        abort(400, "Nothing to do: no pages removed, no conversion and no comic info change")

    job_id = uuid.uuid4().hex
    job = {"id": job_id, "state": "running", "done": 0,
           "total": len(contents.pages) - len(remove), "file": relpath(path),
           "result": None, "error": None, "started": time.time()}
    with _jobs_lock:
        # forget finished jobs older than an hour
        for jid in [j for j, v in _jobs.items()
                    if v["state"] != "running" and time.time() - v["started"] > 3600]:
            del _jobs[jid]
        _jobs[job_id] = job

    def progress(done, total):
        job["done"], job["total"] = done, total

    def run():
        lock = _file_lock(path)
        if not lock.acquire(blocking=False):
            job.update(state="error", error="This file is already being saved")
            return
        try:
            result = write_cbz(contents, path, remove, options, rename, mode, progress, new_info)
            if remove:
                learn_removed(contents, path, remove)
            if result.output == path or result.removed_original:
                cache.forget(contents.key)
            job["result"] = {
                "output": relpath(result.output),
                "pages_before": result.pages_before,
                "pages_after": result.pages_after,
                "bytes_before": result.bytes_before,
                "bytes_after": result.bytes_after,
                "removed_original": result.removed_original,
            }
            job["state"] = "done"
            log.info("Saved %s -> %s", path, result.output)
        except ArchiveError as exc:
            job.update(state="error", error=str(exc))
        except Exception as exc:  # pragma: no cover - surfaced to the UI
            log.exception("Save failed for %s", path)
            job.update(state="error", error=f"Save failed: {exc}")
        finally:
            lock.release()

    threading.Thread(target=run, daemon=True).start()
    return jsonify(job), 202


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    job = _jobs.get(job_id)
    if not job:
        abort(404, "Unknown job")
    return jsonify(job)


@app.get("/healthz")
def healthz():
    return {"ok": True, "comics_dir": str(COMICS_DIR), "memory_kept": MEMORY_KEPT,
            "writable": os.access(COMICS_DIR, os.W_OK)}
