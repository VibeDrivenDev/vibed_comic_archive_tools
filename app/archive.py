"""Reading comic archives (cbz/cbr/cb7/cbt) into an on-disk cache and
writing edited results back out as cbz."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import py7zr
import rarfile
from natsort import natsort_keygen

from . import comicinfo, imaging

COMIC_EXTENSIONS = {".cbz", ".cbr", ".cb7", ".cbt"}
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".webp", ".bmp",
    ".tif", ".tiff", ".avif", ".jxl",
}
# Files that are never worth carrying over into the new archive.
JUNK_NAMES = {"thumbs.db", ".ds_store", "desktop.ini"}
JUNK_DIRS = {"__macosx"}

_natural_key = natsort_keygen(key=lambda s: s.lower())

# Limits for unpacking one archive into the cache (zip bomb protection).
MAX_EXTRACT_BYTES = int(os.environ.get("MAX_EXTRACT_MB", "4096")) * 1024 * 1024
MAX_EXTRACT_FILES = int(os.environ.get("MAX_EXTRACT_FILES", "10000"))
# Free space that must stay on the cache disk after unpacking.
DISK_RESERVE_BYTES = 256 * 1024 * 1024


class ArchiveError(Exception):
    """A user-facing problem with an archive."""


@dataclass
class Page:
    name: str          # relative path inside the archive (posix)
    size: int
    width: int | None = None
    height: int | None = None


@dataclass
class ComicContents:
    key: str
    root: Path                      # directory holding the extracted files
    kind: str                       # zip / rar / 7z / tar
    pages: list[Page] = field(default_factory=list)
    extras: list[str] = field(default_factory=list)   # non-image members

    def page_path(self, index: int) -> Path:
        if index < 0 or index >= len(self.pages):
            raise ArchiveError(f"Page {index} does not exist")
        return self.root / self.pages[index].name


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def sanitize_member_name(name: str) -> str | None:
    """Turn an archive member name into a safe relative posix path, or None
    if nothing usable is left (absolute paths, '..' etc. are stripped)."""
    name = name.replace("\\", "/")
    parts = []
    for part in name.split("/"):
        if part in ("", ".", ".."):
            continue
        part = re.sub(r"^[A-Za-z]:", "", part)  # windows drive letters
        part = part.replace("\x00", "")
        if part:
            parts.append(part)
    return "/".join(parts) or None


def is_junk(rel: str) -> bool:
    parts = [p.lower() for p in PurePosixPath(rel).parts]
    if any(p in JUNK_DIRS for p in parts):
        return True
    base = parts[-1]
    return base in JUNK_NAMES or base.startswith("._")


def is_image_name(rel: str) -> bool:
    return PurePosixPath(rel).suffix.lower() in IMAGE_EXTENSIONS


def detect_kind(path: Path) -> str:
    """Detect the real archive type from its content (extensions lie)."""
    with open(path, "rb") as fh:
        head = fh.read(8)
    if head.startswith(b"PK"):
        return "zip"
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if zipfile.is_zipfile(path):
        return "zip"
    try:
        if tarfile.is_tarfile(path):
            return "tar"
    except Exception:
        pass
    raise ArchiveError("Unrecognised or unsupported archive format")


class ExtractBudget:
    """Limits the size and the file count of one extraction.

    The sizes that an archive declares can be false, so `declare` only lets us
    refuse early. `write` counts the bytes that are really written."""

    def __init__(self, max_bytes: int, max_files: int, disk_limited: bool = False):
        self.max_bytes = max_bytes
        self.max_files = max_files
        self.disk_limited = disk_limited
        self.files = 0
        self.declared = 0
        self.written = 0

    def _too_big(self) -> ArchiveError:
        if self.disk_limited:
            return ArchiveError("Not enough free disk space in the cache folder to open this archive")
        return ArchiveError(
            f"Archive is too large to open safely: it unpacks to more than "
            f"{self.max_bytes // (1024 * 1024)} MB (limit MAX_EXTRACT_MB)")

    def declare(self, size: int | None) -> None:
        """Call for each member before it is extracted."""
        self.files += 1
        if self.files > self.max_files:
            raise ArchiveError(
                f"Archive has more than {self.max_files} files (limit MAX_EXTRACT_FILES)")
        self.declared += max(size or 0, 0)
        if self.declared > self.max_bytes:
            raise self._too_big()

    def write(self, n: int) -> None:
        self.written += n
        if self.written > self.max_bytes:
            raise self._too_big()


def _write_member(dest_root: Path, rel: str, src, budget: ExtractBudget) -> None:
    target = dest_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as out:
        while chunk := src.read(1024 * 1024):
            budget.write(len(chunk))
            out.write(chunk)


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

def _extract_zip(path: Path, dest: Path, budget: ExtractBudget) -> None:
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = sanitize_member_name(info.filename)
            if not rel:
                continue
            budget.declare(info.file_size)
            with zf.open(info) as src:
                _write_member(dest, rel, src, budget)


def _extract_rar(path: Path, dest: Path, budget: ExtractBudget) -> None:
    try:
        with rarfile.RarFile(path) as rf:
            if rf.needs_password():
                raise ArchiveError("Password protected archives are not supported")
            for info in rf.infolist():
                if info.is_dir():
                    continue
                rel = sanitize_member_name(info.filename)
                if not rel:
                    continue
                budget.declare(info.file_size)
                with rf.open(info) as src:
                    _write_member(dest, rel, src, budget)
    except rarfile.RarCannotExec as exc:
        raise ArchiveError("No RAR extraction tool available (install unar or unrar)") from exc
    except rarfile.Error as exc:
        raise ArchiveError(f"Could not read RAR archive: {exc}") from exc


def _extract_7z(path: Path, dest: Path, budget: ExtractBudget) -> None:
    staging = dest.parent / (dest.name + ".7z-staging")
    staging.mkdir()
    try:
        # max_extract_size makes py7zr stop when the real unpacked size passes
        # the limit; the declared sizes let us refuse before any writing.
        with py7zr.SevenZipFile(path, mode="r", max_extract_size=budget.max_bytes) as zf:
            if zf.needs_password():
                raise ArchiveError("Password protected archives are not supported")
            for member in zf.list():
                if not member.is_directory:
                    budget.declare(member.uncompressed)
            zf.extractall(path=staging)
        base = staging.resolve()
        for file in staging.rglob("*"):
            if not file.is_file() or file.is_symlink():
                continue
            resolved = file.resolve()
            if not resolved.is_relative_to(base):
                continue
            rel = sanitize_member_name(resolved.relative_to(base).as_posix())
            if rel:
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(file), target)
    except py7zr.exceptions.DecompressionBombError as exc:
        raise budget._too_big() from exc
    except py7zr.exceptions.ArchiveError as exc:
        raise ArchiveError(f"Could not read 7z archive: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _extract_tar(path: Path, dest: Path, budget: ExtractBudget) -> None:
    with tarfile.open(path) as tf:
        for member in tf:
            if not member.isfile():
                continue
            rel = sanitize_member_name(member.name)
            if not rel:
                continue
            budget.declare(member.size)
            src = tf.extractfile(member)
            if src is None:
                continue
            with src:
                _write_member(dest, rel, src, budget)


EXTRACTORS = {
    "zip": _extract_zip,
    "rar": _extract_rar,
    "7z": _extract_7z,
    "tar": _extract_tar,
}


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------

class ComicCache:
    def __init__(self, cache_dir: Path, max_entries: int = 20):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_entries = max_entries
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    @staticmethod
    def key_for(path: Path) -> str:
        st = path.stat()
        raw = f"{path.resolve()}|{st.st_mtime_ns}|{st.st_size}"
        return hashlib.sha1(raw.encode()).hexdigest()[:24]

    def open(self, path: Path) -> ComicContents:
        key = self.key_for(path)
        entry = self.cache_dir / key
        meta_file = entry / "meta.json"
        with self._lock_for(key):
            if not meta_file.exists():
                self._build(path, entry)
                self.prune(keep=key)
            try:
                os.utime(entry)
            except OSError:
                pass
            meta = json.loads(meta_file.read_text())
        return ComicContents(
            key=key,
            root=entry / "files",
            kind=meta["kind"],
            pages=[Page(**p) for p in meta["pages"]],
            extras=meta["extras"],
        )

    def _build(self, path: Path, entry: Path) -> None:
        kind = detect_kind(path)
        tmp = self.cache_dir / f".tmp-{uuid.uuid4().hex}"
        files = tmp / "files"
        files.mkdir(parents=True)
        try:
            free = shutil.disk_usage(self.cache_dir).free - DISK_RESERVE_BYTES
            budget = ExtractBudget(min(MAX_EXTRACT_BYTES, max(free, 0)), MAX_EXTRACT_FILES,
                                   disk_limited=free < MAX_EXTRACT_BYTES)
            EXTRACTORS[kind](path, files, budget)
            pages: list[Page] = []
            extras: list[str] = []
            for file in files.rglob("*"):
                if not file.is_file():
                    continue
                rel = file.relative_to(files).as_posix()
                if is_junk(rel):
                    continue
                if is_image_name(rel):
                    page = Page(name=rel, size=file.stat().st_size)
                    page.width, page.height = imaging.probe_size(file)
                    pages.append(page)
                else:
                    extras.append(rel)
            pages.sort(key=lambda p: _natural_key(p.name))
            extras.sort(key=_natural_key)
            meta = {
                "source": str(path),
                "kind": kind,
                "pages": [p.__dict__ for p in pages],
                "extras": extras,
            }
            (tmp / "meta.json").write_text(json.dumps(meta))
            (tmp / "thumbs").mkdir()
            if entry.exists():
                shutil.rmtree(entry, ignore_errors=True)
            os.replace(tmp, entry)
        except ArchiveError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ArchiveError(f"Could not read archive: {exc}") from exc

    def thumbnail(self, contents: ComicContents, index: int, size: int) -> Path:
        src = contents.page_path(index)
        thumb = self.cache_dir / contents.key / "thumbs" / f"{index}_{size}.jpg"
        if not thumb.exists():
            data = imaging.make_thumbnail(src, size)
            tmp = thumb.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, thumb)
        return thumb

    def fingerprints(self, contents: ComicContents) -> list[imaging.Fingerprint | None]:
        """Fingerprint of every page (None for a page that cannot be read).
        Kept in the cache entry, so each page is only analysed once."""
        entry = self.cache_dir / contents.key
        cache_file = entry / "fingerprints.json"
        with self._lock_for(contents.key):
            try:
                stored = json.loads(cache_file.read_text())
            except (OSError, ValueError):
                stored = {}
            todo = [p.name for p in contents.pages if p.name not in stored]
            if todo:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(
                        lambda n: imaging.fingerprint(contents.root / n), todo))
                for name, fp in zip(todo, results):
                    stored[name] = fp.to_json() if fp else None
                if entry.is_dir():
                    tmp = cache_file.with_suffix(f".{uuid.uuid4().hex}.tmp")
                    tmp.write_text(json.dumps(stored))
                    os.replace(tmp, cache_file)
        return [imaging.Fingerprint.from_json(stored[p.name]) if stored.get(p.name) else None
                for p in contents.pages]

    def prune(self, keep: str | None = None) -> None:
        entries = []
        for child in self.cache_dir.iterdir():
            if child.name.startswith(".tmp-"):
                # leftovers from crashed extractions older than an hour
                try:
                    if time.time() - child.stat().st_mtime > 3600:
                        shutil.rmtree(child, ignore_errors=True)
                except OSError:
                    pass
                continue
            if child.is_dir():
                entries.append(child)
        entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in entries[self.max_entries:]:
            if old.name != keep:
                shutil.rmtree(old, ignore_errors=True)

    def forget(self, key: str) -> None:
        shutil.rmtree(self.cache_dir / key, ignore_errors=True)


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def comicinfo_member(contents: ComicContents) -> str | None:
    """The ComicInfo.xml member of an archive (the top-level one first)."""
    found = [e for e in contents.extras if PurePosixPath(e).name.lower() == "comicinfo.xml"]
    found.sort(key=lambda e: (len(PurePosixPath(e).parts), e))
    return found[0] if found else None


def _unique(name: str, used: set[str]) -> str:
    if name.lower() not in used:
        used.add(name.lower())
        return name
    p = PurePosixPath(name)
    n = 2
    while True:
        candidate = str(p.with_name(f"{p.stem}_{n}{p.suffix}"))
        if candidate.lower() not in used:
            used.add(candidate.lower())
            return candidate
        n += 1


def _verify_cbz(path: Path, pages, extras, info_name, options, new_info, page_count) -> None:
    """Read the new archive back and compare it with what was meant to be
    written. Raises ArchiveError at the first problem."""
    def fail(what: str):
        raise ArchiveError(f"Verification of the new archive failed: {what}")

    expected = [n for n, _, _ in pages] + [n for n, _ in extras]
    if info_name:
        expected.append(info_name)
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad:
            fail(f"damaged data in {bad}")
        names = zf.namelist()
        if names != expected:
            fail(f"it holds {len(names)} entries, expected {len(expected)}")
        for name, src, converted in pages:
            data = zf.read(name)
            if converted:
                problem = imaging.check_converted(src, data, options)
                if problem:
                    fail(f"page {name}: {problem}")
            elif data != src.read_bytes():
                fail(f"page {name} is not identical to the source image")
        for name, src in extras:
            if zf.read(name) != src.read_bytes():
                fail(f"{name} is not identical to the source file")
        if info_name:
            raw = zf.read(info_name)
            values = comicinfo.read_values(raw)
            if values is None:
                # An unreadable original is copied unchanged; new values must be readable.
                if new_info is not None:
                    fail("ComicInfo.xml is not valid")
            else:
                count = comicinfo.parse(raw).findtext("PageCount")
                if count != str(page_count):
                    fail(f"ComicInfo.xml PageCount is {count}, expected {page_count}")
                if new_info is not None and values != new_info:
                    fail("ComicInfo.xml does not hold the values that were entered")


@dataclass
class SaveResult:
    output: Path
    pages_before: int
    pages_after: int
    bytes_before: int
    bytes_after: int
    removed_original: bool


def write_cbz(
    contents: ComicContents,
    source: Path,
    remove: set[int],
    options: imaging.ConvertOptions,
    rename: bool,
    mode: str,
    progress=None,
    new_info: dict | None = None,
) -> SaveResult:
    """Write an edited copy of `contents` as a cbz.

    mode = "replace": the result replaces the source (a non-cbz source is
    deleted once the new .cbz is safely written). mode = "copy": the result is
    written next to the source as "<name> (edited).cbz".

    new_info = None leaves ComicInfo.xml as it is (PageCount is still fixed). A
    dict of validated ComicInfo fields replaces the editable fields, and
    creates the file if the archive has none.
    """
    keep = [i for i in range(len(contents.pages)) if i not in remove]
    if not keep:
        raise ArchiveError("Refusing to save an archive with no pages left")

    if mode == "replace":
        dest = source.with_suffix(".cbz")
    elif mode == "copy":
        dest = source.with_name(f"{source.stem} (edited).cbz")
        n = 2
        while dest.exists():
            dest = source.with_name(f"{source.stem} (edited {n}).cbz")
            n += 1
    else:
        raise ArchiveError(f"Unknown save mode {mode!r}")
    if mode == "replace" and dest != source and dest.exists():
        raise ArchiveError(f"{dest.name} already exists; use 'save as copy' instead")

    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
    width = max(3, len(str(len(keep))))
    used: set[str] = set()
    bytes_before = source.stat().st_size
    planned: list[tuple[str, Path, bool]] = []   # (member name, source file, was converted)
    planned_extras: list[tuple[str, Path]] = []
    info_name = None
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for n, index in enumerate(keep, start=1):
                page = contents.pages[index]
                src = contents.root / page.name
                if options.is_noop():
                    data = src.read_bytes()
                    ext = PurePosixPath(page.name).suffix.lower()
                else:
                    data, ext = imaging.convert(src, options)
                if rename:
                    name = f"{n:0{width}d}{ext}"
                else:
                    name = str(PurePosixPath(page.name).with_suffix(ext))
                name = _unique(name, used)
                info = zipfile.ZipInfo(name, date_time=time.localtime()[:6])
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = 0o644 << 16
                zf.writestr(info, data)
                planned.append((name, src, not options.is_noop()))
                if progress:
                    progress(n, len(keep))
            member = comicinfo_member(contents)
            existing = (contents.root / member).read_bytes() if member else None
            for extra in contents.extras:
                if PurePosixPath(extra).name.lower() == "comicinfo.xml":
                    continue  # written below
                data = (contents.root / extra).read_bytes()
                extra_name = _unique(extra, used)
                info_ = zipfile.ZipInfo(extra_name, date_time=time.localtime()[:6])
                info_.compress_type = zipfile.ZIP_DEFLATED
                info_.external_attr = 0o644 << 16
                zf.writestr(info_, data)
                planned_extras.append((extra_name, contents.root / extra))
            if existing is not None or new_info is not None:
                data = comicinfo.build(existing, new_info, len(keep),
                                       keep_pages=len(keep) == len(contents.pages))
                name = _unique(member if member and new_info is None else "ComicInfo.xml", used)
                zi = zipfile.ZipInfo(name, date_time=time.localtime()[:6])
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o644 << 16
                zf.writestr(zi, data)
                info_name = name
        # Check the new archive before it replaces anything.
        _verify_cbz(tmp, planned, planned_extras, info_name, options, new_info, len(keep))
        try:
            shutil.copymode(source, tmp)
            st = source.stat()
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise

    removed_original = False
    if mode == "replace" and dest != source:
        source.unlink()
        removed_original = True

    return SaveResult(
        output=dest,
        pages_before=len(contents.pages),
        pages_after=len(keep),
        bytes_before=bytes_before,
        bytes_after=dest.stat().st_size,
        removed_original=removed_original,
    )
