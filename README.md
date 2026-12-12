# vibed_comic_archive_tools

A small web app, run in Docker, for cleaning up comic book archives:

- Browse a mounted comics folder (`.cbz`, `.cbr`, `.cb7`, `.cbt`; no PDFs).
- Open a comic and see every page as a thumbnail.
- Click pages to mark them for removal (shift-click marks a range; Keep all / Remove all / Invert).
  Double-click or 🔍 opens a full-size viewer (← → to move, Del to toggle, Esc to close).
- Optionally convert the images: format (keep, JPEG, PNG, WebP, and AVIF when Pillow supports it),
  scaling (percent, to width, to height, fit inside a box; no enlarging unless you allow it),
  quality and grayscale. "Preview on a page" shows the result and file size before you commit.
- The result is **always saved as a `.cbz`**, either as a new copy (`Name (edited).cbz`)
  or replacing the original. When you replace a `.cbr`/`.cb7`/`.cbt`, the original is deleted
  once the new `.cbz` has been written and verified.

Archive type is detected from the file's contents, so a "cbr" that is really a zip works.
`ComicInfo.xml` is kept, with `PageCount` updated and the page list removed, because its page indices no longer match.
Junk such as `__MACOSX/`, `Thumbs.db` and `.DS_Store` is dropped.

## Running

Edit the volume path (and `user:`) in `docker-compose.yml`, then:

```sh
docker compose up -d --build
```

Open http://localhost:8080.

Or without compose:

```sh
docker build -t comic-archive-tools .
docker run -d -p 8080:8080 -u 1000:1000 \
  -v /path/to/comics:/comics \
  -v comic-cache:/cache \
  comic-archive-tools
```

Run the container as the user that owns your comics (`-u` / `user:`). Saved files then
get the right owner and the volume stays writable. When it can, a replaced file keeps the
original's permissions and owner.

### Configuration

| Variable            | Default   | Meaning                                         |
|---------------------|-----------|-------------------------------------------------|
| `COMICS_DIR`        | `/comics` | Root folder shown in the browser (mount RW)     |
| `CACHE_DIR`         | `/cache`  | Extracted pages and thumbnails                  |
| `CACHE_MAX_ENTRIES` | `20`      | How many opened comics to keep extracted        |

There is no authentication. Don't expose the port to the internet, or put the app
behind a reverse proxy that handles auth.

## Development

```sh
pip install -r requirements.txt pytest
COMICS_DIR=/some/folder CACHE_DIR=/tmp/cache flask --app app.main run --port 8080
pytest
```

RAR support needs `unar` (or `unrar`) on the PATH; the Docker image installs `unar`.
The RAR test fixtures need the `rar` binary; without it, those tests are skipped.
