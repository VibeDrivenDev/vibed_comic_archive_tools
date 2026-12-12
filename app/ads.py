"""Remember which pages the user removes, so that unwanted pages that come
back in many files (ads, credits pages...) can be selected automatically.

A page that was removed is stored as a rough fingerprint (see
imaging.fingerprint). Fingerprints that look alike form a "cluster". Any page
that matches a cluster can be selected: a page that was removed once is
probably an unwanted page. The cluster also counts the different files it was
removed from, which only serves to show how sure the match is.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .imaging import Fingerprint

log = logging.getLogger("comic-tools")

def is_mount_point(path: Path, mountinfo: str | None = None) -> bool | None:
    """True if `path` is a mount point (a Docker volume or bind mount).
    None if this cannot be known (no /proc/self/mountinfo, e.g. on macOS)."""
    if mountinfo is None:
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text()
        except OSError:
            return None
    target = os.path.realpath(path)
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) > 4:
            point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
            if os.path.realpath(point) == target:
                return True
    return False


SCHEMA = """
CREATE TABLE IF NOT EXISTS clusters (
    id      INTEGER PRIMARY KEY,
    thumb   BLOB,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sightings (
    id         INTEGER PRIMARY KEY,
    cluster_id INTEGER NOT NULL,
    file       TEXT NOT NULL,
    dhash      TEXT NOT NULL,
    gray       BLOB NOT NULL,
    aspect     REAL NOT NULL,
    UNIQUE (cluster_id, file)
);
CREATE INDEX IF NOT EXISTS sightings_cluster ON sightings (cluster_id);
"""


class AdMemory:
    def __init__(self, path: Path, max_distance: int = 24, max_gray: int = 20):
        self.path = Path(path)
        self.max_distance = max_distance   # of 256 hash bits
        self.max_gray = max_gray           # mean grey difference, 0-255
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        """A connection that commits on success and is always closed."""
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    # -- comparing -------------------------------------------------------

    def similar(self, a: Fingerprint, b: Fingerprint) -> bool:
        if abs(a.aspect - b.aspect) > 0.08 * max(a.aspect, b.aspect):
            return False
        if (a.dhash ^ b.dhash).bit_count() > self.max_distance:
            return False
        diff = sum(abs(x - y) for x, y in zip(a.gray, b.gray)) / len(a.gray)
        return diff <= self.max_gray

    @staticmethod
    def _fp(row: sqlite3.Row) -> Fingerprint:
        return Fingerprint(int(row["dhash"], 16), bytes(row["gray"]), row["aspect"])

    def _sightings(self, db) -> list[tuple[int, Fingerprint]]:
        return [(r["cluster_id"], self._fp(r))
                for r in db.execute("SELECT cluster_id, dhash, gray, aspect FROM sightings")]

    def _nearest(self, sightings, fp: Fingerprint) -> int | None:
        best, best_dist = None, None
        for cluster_id, other in sightings:
            if self.similar(fp, other):
                dist = (fp.dhash ^ other.dhash).bit_count()
                if best is None or dist < best_dist:
                    best, best_dist = cluster_id, dist
        return best

    # -- learning --------------------------------------------------------

    def learn(self, file: str, pages: list[tuple[Fingerprint, bytes | None]]) -> int:
        """Remember pages that were removed from `file`. `pages` holds
        (fingerprint, small JPEG preview). Returns how many pages were stored."""
        stored = 0
        with self._lock, self._db() as db:
            sightings = self._sightings(db)
            for fp, thumb in pages:
                cluster_id = self._nearest(sightings, fp)
                if cluster_id is None:
                    cluster_id = db.execute(
                        "INSERT INTO clusters (thumb, created) VALUES (?, ?)",
                        (thumb, time.time())).lastrowid
                cur = db.execute(
                    "INSERT OR IGNORE INTO sightings (cluster_id, file, dhash, gray, aspect) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cluster_id, file, f"{fp.dhash:064x}", fp.gray, fp.aspect))
                if cur.rowcount:
                    sightings.append((cluster_id, fp))
                    stored += 1
        return stored

    # -- using what was learned -----------------------------------------

    def _file_counts(self, db) -> dict[int, int]:
        return {r["cluster_id"]: r["n"] for r in db.execute(
            "SELECT cluster_id, COUNT(DISTINCT file) AS n FROM sightings GROUP BY cluster_id")}

    def match(self, fps: list[Fingerprint | None]) -> list[dict | None]:
        """For each page fingerprint: None, or {cluster, files} for the best
        matching cluster (files = in how many different files it was removed)."""
        with self._db() as db:
            sightings = self._sightings(db)
            counts = self._file_counts(db)
        out = []
        for fp in fps:
            cluster_id = self._nearest(sightings, fp) if fp is not None else None
            if cluster_id is None:
                out.append(None)
            else:
                out.append({"cluster": cluster_id, "files": counts.get(cluster_id, 0)})
        return out

    def clusters(self) -> list[dict]:
        with self._db() as db:
            counts = self._file_counts(db)
            rows = db.execute("SELECT id, created, thumb IS NOT NULL AS has_thumb "
                              "FROM clusters").fetchall()
        items = [{"id": r["id"], "files": counts.get(r["id"], 0), "created": r["created"],
                  "has_thumb": bool(r["has_thumb"])} for r in rows]
        items.sort(key=lambda c: (-c["files"], c["id"]))
        return items

    def thumb(self, cluster_id: int) -> bytes | None:
        with self._db() as db:
            row = db.execute("SELECT thumb FROM clusters WHERE id = ?", (cluster_id,)).fetchone()
        return bytes(row["thumb"]) if row and row["thumb"] else None

    def forget(self, cluster_id: int) -> bool:
        with self._lock, self._db() as db:
            db.execute("DELETE FROM sightings WHERE cluster_id = ?", (cluster_id,))
            return db.execute("DELETE FROM clusters WHERE id = ?", (cluster_id,)).rowcount > 0
