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
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import py7zr
import rarfile
from natsort import natsort_keygen

from . import imaging

COMIC_EXTENSIONS = {".cbz", ".cbr", ".cb7", ".cbt"}
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".webp", ".bmp",
    ".tif", ".tiff", ".avif", ".jxl",
}
# Files that are never worth carrying over into the new archive.
JUNK_NAMES = {"thumbs.db", ".ds_store", "desktop.ini"}
JUNK_DIRS = {"__macosx"}

_natural_key = natsort_keygen(key=lambda s: s.lower())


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


def _write_member(dest_root: Path, rel: str, src) -> None:
    target = dest_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as out:
        shutil.copyfileobj(src, out, 1024 * 1024)


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

def _extract_zip(path: Path, dest: Path) -> None:
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = sanitize_member_name(info.filename)
            if not rel:
                continue
            with zf.open(info) as src:
                _write_member(dest, rel, src)


def _extract_rar(path: Path, dest: Path) -> None:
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
                with rf.open(info) as src:
                    _write_member(dest, rel, src)
    except rarfile.RarCannotExec as exc:
        raise ArchiveError("No RAR extraction tool available (install unar or unrar)") from exc
    except rarfile.Error as exc:
        raise ArchiveError(f"Could not read RAR archive: {exc}") from exc


def _extract_7z(path: Path, dest: Path) -> None:
    staging = dest.parent / (dest.name + ".7z-staging")
    staging.mkdir()
    try:
        with py7zr.SevenZipFile(path, mode="r") as zf:
            if zf.needs_password():
                raise ArchiveError("Password protected archives are not supported")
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
    except py7zr.exceptions.ArchiveError as exc:
        raise ArchiveError(f"Could not read 7z archive: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _extract_tar(path: Path, dest: Path) -> None:
    with tarfile.open(path) as tf:
        for member in tf:
            if not member.isfile():
                continue
            rel = sanitize_member_name(member.name)
            if not rel:
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            with src:
                _write_member(dest, rel, src)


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
            EXTRACTORS[kind](path, files)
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

def _update_comicinfo(data: bytes, page_count: int) -> bytes:
    """Fix PageCount and drop the per-page <Pages> list (its indices would no
    longer match after removals). Returns the original bytes on any error."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return data
    for pages_el in root.findall("Pages"):
        root.remove(pages_el)
    pc = root.find("PageCount")
    if pc is None:
        pc = ET.SubElement(root, "PageCount")
    pc.text = str(page_count)
    ET.indent(root)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")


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
) -> SaveResult:
    """Write an edited copy of `contents` as a cbz.

    mode = "replace": the result replaces the source (a non-cbz source is
    deleted once the new .cbz is safely written). mode = "copy": the result is
    written next to the source as "<name> (edited).cbz".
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
                if progress:
                    progress(n, len(keep))
            for extra in contents.extras:
                data = (contents.root / extra).read_bytes()
                if PurePosixPath(extra).name.lower() == "comicinfo.xml":
                    data = _update_comicinfo(data, len(keep))
                info = zipfile.ZipInfo(_unique(extra, used), date_time=time.localtime()[:6])
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, data)
        # Sanity check before touching the original.
        with zipfile.ZipFile(tmp) as zf:
            bad = zf.testzip()
            if bad:
                raise ArchiveError(f"Verification of the new archive failed at {bad}")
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
