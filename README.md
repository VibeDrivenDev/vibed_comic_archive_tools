# vibed_comic_archive_tools

A small web app, run in Docker, for cleaning up comic book archives:

- Browse a mounted comics folder (`.cbz`, `.cbr`, `.cb7`, `.cbt`; no PDFs).
- Open a comic and see every page as a thumbnail.
- Click pages to mark them for removal (shift-click marks a range; Keep all / Remove all / Invert).
  Double-click or 🔍 opens a full-size viewer (← → to move, Del to toggle, Esc to close).
- Optionally convert the images: format (keep, JPEG, PNG, WebP, and AVIF when Pillow supports it),
  scaling (percent, to width, to height, fit inside a box; no enlarging unless you allow it),
  quality and grayscale. "Preview on a page" shows the result and file size before you commit.
- **Learns unwanted pages.** Every page you remove (when you save) is remembered as a rough fingerprint of how it
  looks. If you removed it once, it is probably an ad. "Auto select ads" selects every page of the open comic
  that looks like a remembered page (it survives resizing and recompression). You still review the selection and
  press Save. "Ad memory…" shows what was learned, with previews and the number of files each page was removed
  from, and lets you forget an entry.
- Optionally convert the images (off by default; tick "Convert images when saving").
- Edit `ComicInfo.xml` by hand ("Edit comic info…"), or fill it from the web: paste one URL, or several separated by `;` (a dc.com issue page,
  a DC Universe Infinite book page or a dc.fandom.com wiki page). The layout is detected from each
  address. Only empty fields are filled; a value already in the form is never replaced, and with several
  URLs the first one wins and the next ones fill the gaps. Publisher is always set to `DC Comics`. The result goes into the form for review; nothing is
  written until you press Save.
  `PageCount` is always set to the real page count. A comic info edit alone (no page or image change)
  is a valid save; it rewrites the archive as a `.cbz`.
- The result is **always saved as a `.cbz`**, either as a new copy (`Name (edited).cbz`)
  or replacing the original. When you replace a `.cbr`/`.cb7`/`.cbt`, the original is deleted
  once the new `.cbz` has been written and verified.

Archives are unpacked with limits (see `MAX_EXTRACT_MB` and `MAX_EXTRACT_FILES`), and never past the free
space of the cache disk, so a zip bomb is refused. Every save is verified before it replaces anything: the new
archive must hold exactly the expected files, unconverted pages must be byte-identical to the source, converted
pages must decode with the expected format and size and look like the source picture, and `ComicInfo.xml` must
hold the entered values and the right `PageCount`. If a check fails, the original is left untouched.

Archive type is detected from the file's contents, so a "cbr" that is really a zip works.
`ComicInfo.xml` is kept, with `PageCount` updated. Its per-page list (`<Pages>`) is kept unless you remove pages, because
then its page indices no longer match.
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
  -v comic-data:/data \
  comic-archive-tools
```

**Keep the `/data` volume.** The ad memory lives in `/data`. If `/data` is not a volume (for example you wrote your
own compose file or Portainer stack from before this feature existed), the memory is deleted every time the container is
recreated. The app logs a warning and shows a ⚠ on "Ad memory" when this is the case.

Run the container as the user that owns your comics (`-u` / `user:`). Saved files then
get the right owner and the volume stays writable. When it can, a replaced file keeps the
original's permissions and owner.

### Configuration

| Variable            | Default   | Meaning                                         |
|---------------------|-----------|-------------------------------------------------|
| `COMICS_DIR`        | `/comics` | Root folder shown in the browser (mount RW)     |
| `CACHE_DIR`         | `/cache`  | Extracted pages and thumbnails                  |
| `CACHE_MAX_ENTRIES` | `20`      | How many opened comics to keep extracted        |
| `DATA_DIR`          | cache folder | Where the ad memory (`ad-memory.sqlite`) is kept; the image sets it to `/data` (a volume) |
| `MAX_EXTRACT_MB`    | `4096`    | Largest total size an archive may unpack to     |
| `MAX_EXTRACT_FILES` | `10000`   | Most files an archive may hold                  |

The web lookup only contacts `dc.com`, `dcuniverseinfinite.com` and `dc.fandom.com` (https, redirects
re-checked), so the server cannot be used to reach other machines on your network.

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
