import importlib
import io
import shutil
import subprocess
import tarfile
import time
import zipfile

import py7zr
import pytest
from PIL import Image

COMICINFO = b"""<?xml version="1.0"?>
<ComicInfo><Title>Test</Title><PageCount>5</PageCount>
<Pages><Page Image="0" Type="FrontCover"/></Pages></ComicInfo>"""


def png_bytes(color, size=(800, 1200), mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


def jpg_bytes(color, size=(800, 1200)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=95)
    return buf.getvalue()


# Deliberately out of natural order and with names that sort wrongly as text.
MEMBERS = {
    "Issue/page10.jpg": jpg_bytes("blue"),
    "Issue/page2.jpg": jpg_bytes("red"),
    "Issue/page1.jpg": jpg_bytes("white"),
    "Issue/page3.png": png_bytes((0, 255, 0, 128), mode="RGBA"),
    "Issue/page4.jpg": jpg_bytes("black"),
    "ComicInfo.xml": COMICINFO,
    "__MACOSX/._page1.jpg": b"junk",
}
EXPECTED_ORDER = ["Issue/page1.jpg", "Issue/page2.jpg", "Issue/page3.png",
                  "Issue/page4.jpg", "Issue/page10.jpg"]


def make_tree(root):
    for name, data in MEMBERS.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


@pytest.fixture
def env(tmp_path, monkeypatch):
    comics = tmp_path / "comics"
    (comics / "sub").mkdir(parents=True)
    src = tmp_path / "src"
    make_tree(src)

    with zipfile.ZipFile(comics / "zip.cbz", "w") as zf:
        for name, data in MEMBERS.items():
            zf.writestr(name, data)
    # A zip pretending to be a rar (very common in the wild).
    shutil.copy(comics / "zip.cbz", comics / "sub" / "fake.cbr")
    with py7zr.SevenZipFile(comics / "seven.cb7", "w") as zf:
        for name in MEMBERS:
            zf.write(src / name, name)
    with tarfile.open(comics / "tar.cbt", "w") as tf:
        for name in MEMBERS:
            tf.add(src / name, name)
    if shutil.which("rar"):
        subprocess.run(["rar", "a", "-r", "-inul", str(comics / "real.cbr"), "."],
                       cwd=src, check=True)
    (comics / "notes.txt").write_text("ignore me")

    monkeypatch.setenv("COMICS_DIR", str(comics))
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    import app.main
    main = importlib.reload(app.main)
    main.app.testing = True
    return main, main.app.test_client(), comics


def wait_job(client, job):
    for _ in range(200):
        if job["state"] != "running":
            return job
        time.sleep(0.05)
        job = client.get(f"/api/jobs/{job['id']}").get_json()
    raise AssertionError("job did not finish")


def save(client, **body):
    r = client.post("/api/save", json=body)
    assert r.status_code == 202, r.get_json()
    return wait_job(client, r.get_json())


def test_browse(env):
    _, client, _ = env
    data = client.get("/api/browse").get_json()
    names = [f["name"] for f in data["files"]]
    assert "notes.txt" not in names
    assert {"zip.cbz", "seven.cb7", "tar.cbt"} <= set(names)
    assert [d["name"] for d in data["dirs"]] == ["sub"]
    sub = client.get("/api/browse?path=sub").get_json()
    assert sub["parent"] == "" and sub["files"][0]["name"] == "fake.cbr"


@pytest.mark.parametrize("path", ["../", "../../etc", "/etc/passwd", "sub/../../x"])
def test_path_traversal(env, path):
    _, client, _ = env
    r = client.get("/api/browse", query_string={"path": path})
    assert r.status_code in (403, 404)


FILES = ["zip.cbz", "sub/fake.cbr", "seven.cb7", "tar.cbt"]
if shutil.which("rar"):
    FILES.append("real.cbr")


@pytest.mark.parametrize("name", FILES)
def test_open_and_thumbs(env, name):
    _, client, _ = env
    data = client.get("/api/comic", query_string={"file": name}).get_json()
    assert [p["name"] for p in data["pages"]] == EXPECTED_ORDER
    assert data["extras"] == ["ComicInfo.xml"]
    assert data["pages"][0]["width"] == 800
    r = client.get("/api/thumb", query_string={"file": name, "page": 2, "size": 160})
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    assert max(Image.open(io.BytesIO(r.data)).size) == 160
    r = client.get("/api/page", query_string={"file": name, "page": 0})
    assert r.status_code == 200 and r.mimetype == "image/jpeg"


@pytest.mark.parametrize("name", FILES)
def test_remove_pages_copy(env, name):
    _, client, comics = env
    job = save(client, file=name, remove=[1, 4], mode="copy")
    assert job["state"] == "done", job
    out = comics / job["result"]["output"]
    assert out.suffix == ".cbz" and "(edited)" in out.name
    assert (comics / name).exists()
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert names[:3] == ["Issue/page1.jpg", "Issue/page3.png", "Issue/page4.jpg"]
        assert "__MACOSX/._page1.jpg" not in names
        info = zf.read("ComicInfo.xml").decode()
        assert "<PageCount>3</PageCount>" in info and "<Pages" not in info


def test_replace_cbr_becomes_cbz(env):
    _, client, comics = env
    job = save(client, file="sub/fake.cbr", remove=[0], mode="replace")
    assert job["state"] == "done", job
    assert job["result"]["output"] == "sub/fake.cbz"
    assert job["result"]["removed_original"] is True
    assert not (comics / "sub/fake.cbr").exists()
    with zipfile.ZipFile(comics / "sub/fake.cbz") as zf:
        assert len([n for n in zf.namelist() if n.startswith("Issue/")]) == 4


def test_replace_cbz_in_place_and_reopen(env):
    _, client, comics = env
    client.get("/api/comic?file=zip.cbz")
    job = save(client, file="zip.cbz", remove=[0, 1], mode="replace", rename=True)
    assert job["state"] == "done", job
    data = client.get("/api/comic?file=zip.cbz").get_json()
    assert [p["name"] for p in data["pages"]] == ["001.png", "002.jpg", "003.jpg"]


def test_conversion_is_optional(env):
    _, client, comics = env
    job = save(client, file="zip.cbz", remove=[0], mode="copy")
    assert job["state"] == "done", job
    with zipfile.ZipFile(comics / job["result"]["output"]) as zf:
        for name in ("Issue/page2.jpg", "Issue/page4.jpg"):
            assert zf.read(name) == MEMBERS[name]


def test_convert_scale_format(env):
    _, client, comics = env
    job = save(client, file="zip.cbz", remove=[], mode="copy", rename=True,
               convert={"format": "webp", "resize": "width", "width": 400, "quality": 70})
    assert job["state"] == "done", job
    with zipfile.ZipFile(comics / job["result"]["output"]) as zf:
        pages = [n for n in zf.namelist() if n.endswith(".webp")]
        assert pages == ["001.webp", "002.webp", "003.webp", "004.webp", "005.webp"]
        im = Image.open(io.BytesIO(zf.read("003.webp")))
        assert im.format == "WEBP" and im.size == (400, 600) and im.mode == "RGBA"


def test_convert_jpeg_flattens_alpha_and_no_upscale(env):
    _, client, comics = env
    job = save(client, file="zip.cbz", mode="copy",
               convert={"format": "jpeg", "resize": "fit", "width": 2000, "height": 2000})
    with zipfile.ZipFile(comics / job["result"]["output"]) as zf:
        im = Image.open(io.BytesIO(zf.read("Issue/page3.jpg")))
        assert im.format == "JPEG" and im.mode == "RGB" and im.size == (800, 1200)


def test_preview(env):
    _, client, _ = env
    r = client.post("/api/preview", json={"file": "zip.cbz", "page": 0,
                                          "convert": {"format": "png", "resize": "percent", "percent": 25}})
    assert r.status_code == 200
    assert r.headers["X-Output-Dimensions"] == "200x300"
    assert r.headers["X-Output-Format"] == "png"


def test_validation(env):
    _, client, _ = env
    assert client.post("/api/save", json={"file": "zip.cbz", "remove": [0, 1, 2, 3, 4]}).status_code == 400
    assert client.post("/api/save", json={"file": "zip.cbz", "remove": [99]}).status_code == 400
    assert client.post("/api/save", json={"file": "zip.cbz", "mode": "replace"}).status_code == 400
    assert client.post("/api/save", json={"file": "zip.cbz", "convert": {"format": "gif"}}).status_code == 400
    assert client.post("/api/save", json={"file": "notes.txt"}).status_code == 400


def test_zip_slip_is_neutralised(env, tmp_path):
    main, client, comics = env
    with zipfile.ZipFile(comics / "evil.cbz", "w") as zf:
        zf.writestr("../../escape.jpg", jpg_bytes("red"))
        zf.writestr("/abs/page.jpg", jpg_bytes("red"))
    data = client.get("/api/comic?file=evil.cbz").get_json()
    assert sorted(p["name"] for p in data["pages"]) == ["abs/page.jpg", "escape.jpg"]
    assert not (tmp_path / "escape.jpg").exists()


# --------------------------------------------------------------------------
# ComicInfo editing and web lookup
# --------------------------------------------------------------------------

def read_info(comics, rel):
    with zipfile.ZipFile(comics / rel) as zf:
        return zf.read("ComicInfo.xml").decode()


def test_get_comicinfo(env):
    _, client, _ = env
    data = client.get("/api/comicinfo", query_string={"file": "zip.cbz"}).get_json()
    assert data["exists"] and data["values"] == {"Title": "Test"}
    assert data["page_count"] == 5
    assert data["guess"] == {"Series": "zip", "Number": ""}


def test_edit_comicinfo_only_in_place(env):
    _, client, comics = env
    job = save(client, file="zip.cbz", mode="replace", remove=[],
               comicinfo={"Series": "Batman", "Number": "015", "Year": "2025",
                          "AgeRating": "Teen", "Summary": "A & B <ok>"})
    assert job["state"] == "done", job
    assert job["result"]["output"] == "zip.cbz"
    info = read_info(comics, "zip.cbz")
    assert "<Series>Batman</Series>" in info and "<PageCount>5</PageCount>" in info
    assert "<Title>" not in info                # editor replaced the old fields
    assert "A &amp; B &lt;ok&gt;" in info       # escaped
    assert "<Pages>" in info                    # no pages removed: page data kept
    assert info.index("<Series>") < info.index("<Year>") < info.index("<AgeRating>")
    with zipfile.ZipFile(comics / "zip.cbz") as zf:   # images untouched
        assert zf.read("Issue/page2.jpg") == MEMBERS["Issue/page2.jpg"]


def test_comicinfo_created_when_missing_and_page_count_follows_removal(env):
    _, client, comics = env
    with zipfile.ZipFile(comics / "plain.cbz", "w") as zf:
        zf.writestr("a.jpg", MEMBERS["Issue/page1.jpg"])
        zf.writestr("b.jpg", MEMBERS["Issue/page2.jpg"])
    job = save(client, file="plain.cbz", mode="copy", remove=[0], comicinfo={"Series": "X"})
    assert job["state"] == "done", job
    info = read_info(comics, job["result"]["output"])
    assert "<Series>X</Series>" in info and "<PageCount>1</PageCount>" in info


@pytest.mark.parametrize("bad", [{"Year": "abc"}, {"AgeRating": "Nope"},
                                 {"Month": "13"}, {"Bogus": "x"}, {"PageCount": "3"}])
def test_comicinfo_validation(env, bad):
    _, client, _ = env
    r = client.post("/api/save", json={"file": "zip.cbz", "comicinfo": bad})
    assert r.status_code == 400


def test_save_without_comicinfo_keeps_fields(env):
    _, client, comics = env
    job = save(client, file="zip.cbz", mode="copy", remove=[1])
    info = read_info(comics, job["result"]["output"])
    assert "<Title>Test</Title>" in info and "<PageCount>4</PageCount>" in info


@pytest.mark.parametrize("url", [
    "", "not a url", "https://example.com/x", "http://www.dc.com/x", "https://127.0.0.1/",
    "https://dc.com.evil.example/x", "https://other.fandom.com/wiki/X",
    "https://user@www.dc.com/x"])
def test_fetch_rejects_unsupported_urls(env, url):
    _, client, _ = env
    r = client.post("/api/comicinfo/fetch", json={"file": "zip.cbz", "url": url})
    assert r.status_code == 400, url
    error = r.get_json()["error"]
    assert error  # a message for the user
    if url.startswith("https://example.com"):
        assert "dc.com" in error and "not a supported site" in error


DC_HTML = """<div id="__next"><h1>T</h1>
  <div class="list-values"><div aria-label="list-label">Writer:</div>
  <div aria-label="list-values"><p>Jane Doe</p><p>Joe Roe</p></div></div>
  <div class="list-values"><div aria-label="list-label">On Sale Date:</div>
  <div aria-label="list-values"><p>Wednesday, February 4th, 2026</p></div></div></div>"""


def test_fetch_dc_com_sets_publisher(env, monkeypatch):
    _, client, _ = env
    from app import sources
    monkeypatch.setattr(sources, "fetch_html", lambda url: DC_HTML)
    url = "https://www.dc.com/comics/batman-2025/batman-15"
    r = client.post("/api/comicinfo/fetch", json={
        "file": "zip.cbz", "series": "Batman", "number": "15", "publisher": "Marvel", "url": url})
    assert r.status_code == 200, r.get_json()
    v = r.get_json()["values"]
    assert v["Series"] == "Batman" and v["Number"] == "15"
    assert v["Publisher"] == "DC Comics"          # always set for DC sources
    assert v["Writer"] == "Jane Doe, Joe Roe"
    assert (v["Year"], v["Month"], v["Day"]) == ("2026", "2", "4")
    assert "PageCount" not in v and v["Web"] == url


def test_fetch_detects_layout_from_host():
    from app import sources
    assert sources.detect_source("https://www.dc.com/comics/x/y") == "dc"
    assert sources.detect_source("https://www.dcuniverseinfinite.com/comics/book/x/1") == "dcui"
    assert sources.detect_source("https://dc.fandom.com/wiki/Batman_Vol_4_15") == "fandom"


def test_fetch_errors_are_explained(env, monkeypatch):
    _, client, _ = env
    from app import sources
    url = "https://www.dc.com/comics/batman-2025/batman-15"

    def refuse(_):
        raise sources.FetchError("www.dc.com refused the request (HTTP 403).")
    monkeypatch.setattr(sources, "fetch_html", refuse)
    r = client.post("/api/comicinfo/fetch", json={"file": "zip.cbz", "url": url})
    assert r.status_code == 502 and "refused" in r.get_json()["error"]

    monkeypatch.setattr(sources, "fetch_html", lambda _: "<html>nothing here</html>")
    r = client.post("/api/comicinfo/fetch", json={"file": "zip.cbz", "url": url})
    assert r.status_code == 502 and "layout" in r.get_json()["error"]


# --------------------------------------------------------------------------
# Archive size limits (zip bombs)
# --------------------------------------------------------------------------

def open_error(client, name):
    r = client.get("/api/comic", query_string={"file": name})
    return r.status_code, r.get_json().get("error", "")


@pytest.mark.parametrize("name", ["zip.cbz", "seven.cb7", "tar.cbt"])
def test_extract_size_limit(env, monkeypatch, name):
    from app import archive
    _, client, _ = env
    monkeypatch.setattr(archive, "MAX_EXTRACT_BYTES", 10_000)   # the pages are bigger
    code, error = open_error(client, name)
    assert code == 422 and "too large" in error and "MAX_EXTRACT_MB" in error


@pytest.mark.parametrize("name", ["zip.cbz", "seven.cb7", "tar.cbt"])
def test_extract_file_limit(env, monkeypatch, name):
    from app import archive
    _, client, _ = env
    monkeypatch.setattr(archive, "MAX_EXTRACT_FILES", 3)
    code, error = open_error(client, name)
    assert code == 422 and "more than 3 files" in error


def test_extract_limit_leaves_no_files_in_cache(env, monkeypatch):
    from app import archive
    main, client, _ = env
    monkeypatch.setattr(archive, "MAX_EXTRACT_BYTES", 10_000)
    open_error(client, "zip.cbz")
    assert [p.name for p in main.CACHE_DIR.iterdir()] == []


def test_extract_counts_real_bytes_not_declared_size(tmp_path):
    from app import archive
    budget = archive.ExtractBudget(1000, 10)
    budget.declare(5)                      # the archive claims a tiny file...
    with pytest.raises(archive.ArchiveError, match="too large"):
        archive._write_member(tmp_path, "a.bin", io.BytesIO(b"x" * 5000), budget)  # ...it is not


def test_real_7z_bomb_is_stopped(env, tmp_path, monkeypatch):
    from app import archive
    _, client, comics = env
    big = tmp_path / "big.bin"
    big.write_bytes(b"\0" * (30 * 1024 * 1024))      # packs to a few KB
    with py7zr.SevenZipFile(comics / "bomb.cb7", "w") as zf:
        zf.write(big, "page1.jpg")
    assert (comics / "bomb.cb7").stat().st_size < 100_000
    monkeypatch.setattr(archive, "MAX_EXTRACT_BYTES", 5 * 1024 * 1024)
    code, error = open_error(client, "bomb.cb7")
    assert code == 422 and "too large" in error


# --------------------------------------------------------------------------
# Verification of the saved archive
# --------------------------------------------------------------------------

def test_good_save_passes_verification(env):
    _, client, comics = env
    job = save(client, file="zip.cbz", mode="copy", remove=[0], rename=True,
               convert={"format": "png", "resize": "percent", "percent": 50})
    assert job["state"] == "done", job
    job = save(client, file="zip.cbz", mode="copy", remove=[], convert={"grayscale": True})
    assert job["state"] == "done", job


def failed_save_keeps_original(client, comics, **body):
    before = (comics / "zip.cbz").read_bytes()
    job = save(client, file="zip.cbz", mode="replace", **body)
    assert job["state"] == "error" and "Verification" in job["error"], job
    assert (comics / "zip.cbz").read_bytes() == before
    assert not [p for p in comics.iterdir() if p.name.endswith(".tmp")]
    return job["error"]


def test_verification_catches_wrong_size(env, monkeypatch):
    from app import imaging
    _, client, comics = env
    real = imaging.convert

    def bad(src, o):
        data, ext = real(src, o)
        with Image.open(io.BytesIO(data)) as im:
            buf = io.BytesIO()
            im.resize((10, 10)).save(buf, "PNG")
        return buf.getvalue(), ext
    monkeypatch.setattr(imaging, "convert", bad)
    error = failed_save_keeps_original(client, comics, remove=[], convert={"format": "png"})
    assert "size is 10x10" in error


def test_verification_catches_wrong_picture(env, monkeypatch):
    from app import imaging
    _, client, comics = env
    real = imaging.convert

    def blank_black(src, o):
        data, ext = real(src, o)
        with Image.open(io.BytesIO(data)) as im:
            buf = io.BytesIO()
            Image.new("RGB", im.size, "black").save(buf, "PNG")
        return buf.getvalue(), ext
    monkeypatch.setattr(imaging, "convert", blank_black)
    # page1.jpg is white, so a black page is a different picture
    error = failed_save_keeps_original(client, comics, remove=[], convert={"format": "png"})
    assert "differs from the source" in error


def test_verification_catches_undecodable_page(env, monkeypatch):
    from app import imaging
    _, client, comics = env
    monkeypatch.setattr(imaging, "convert", lambda src, o: (b"not an image", ".png"))
    error = failed_save_keeps_original(client, comics, remove=[], convert={"format": "png"})
    assert "cannot be decoded" in error


def test_verification_catches_missing_page(env, monkeypatch):
    import zipfile as zipmod
    _, client, comics = env
    real_writestr = zipmod.ZipFile.writestr

    def drop_page2(self, info, data, *a, **k):
        if getattr(info, "filename", info).endswith("page2.jpg"):
            return
        return real_writestr(self, info, data, *a, **k)
    monkeypatch.setattr(zipmod.ZipFile, "writestr", drop_page2)
    error = failed_save_keeps_original(client, comics, remove=[0])
    assert "entries" in error


def test_verification_catches_changed_page_bytes(env, monkeypatch):
    import zipfile as zipmod
    _, client, comics = env
    real_writestr = zipmod.ZipFile.writestr

    def corrupt(self, info, data, *a, **k):
        if getattr(info, "filename", info).endswith("page2.jpg"):
            data = data[:-1] + b"\0"
        return real_writestr(self, info, data, *a, **k)
    monkeypatch.setattr(zipmod.ZipFile, "writestr", corrupt)
    error = failed_save_keeps_original(client, comics, remove=[0])
    assert "not identical" in error


def test_comicinfo_rejects_xml_control_characters(env):
    _, client, _ = env
    r = client.post("/api/save", json={"file": "zip.cbz", "comicinfo": {"Summary": "a\x0bb"}})
    assert r.status_code == 400


def test_comicinfo_multiline_summary_round_trips(env):
    _, client, comics = env
    job = save(client, file="zip.cbz", mode="copy", remove=[],
               comicinfo={"Summary": "line one\r\nline two\n\nline four"})
    assert job["state"] == "done", job
    assert "line one\nline two\n\nline four" in read_info(comics, job["result"]["output"])


# --------------------------------------------------------------------------
# Several URLs: empty fields are filled, nothing is overwritten
# --------------------------------------------------------------------------

DCUI_HTML = """<html><script type="application/ld+json">{"@type":"ComicIssue",
 "url":"https://www.dcuniverseinfinite.com/comics/book/batman/1",
 "contentRating":"Teen","datePublished":"2030-01-02",
 "character":[{"name":"Batman"},{"name":"Robin"}],
 "hasPart":[{"@type":"ComicStory","author":[{"name":"Other Writer"}],
             "penciler":[{"name":"Pat Penciler"}]}]}</script></html>"""
DC_URL = "https://www.dc.com/comics/batman-2025/batman-15"
DCUI_URL = "https://www.dcuniverseinfinite.com/comics/book/batman-2025-15/abc"


def fake_pages(monkeypatch, pages):
    from app import sources

    def fetch(url):
        page = pages[url]
        if isinstance(page, Exception):
            raise page
        return page
    monkeypatch.setattr(sources, "fetch_html", fetch)


def post_fetch(client, url, **extra):
    return client.post("/api/comicinfo/fetch", json={"file": "zip.cbz", "url": url, **extra})


def test_first_url_wins_and_later_urls_fill_gaps(env, monkeypatch):
    _, client, _ = env
    fake_pages(monkeypatch, {DC_URL: DC_HTML, DCUI_URL: DCUI_HTML})
    v = post_fetch(client, f"{DC_URL} ; {DCUI_URL}").get_json()["values"]
    assert v["Writer"] == "Jane Doe, Joe Roe"          # dc.com first: not replaced
    assert (v["Year"], v["Month"], v["Day"]) == ("2026", "2", "4")   # date not mixed
    assert v["Penciller"] == "Pat Penciler"            # gap filled by the second URL
    assert v["Characters"] == "Batman, Robin" and v["AgeRating"] == "Teen"
    assert v["Web"] == DC_URL and v["Publisher"] == "DC Comics"

    v = post_fetch(client, f"{DCUI_URL};{DC_URL}").get_json()["values"]   # other order
    assert v["Writer"] == "Other Writer"
    assert (v["Year"], v["Month"], v["Day"]) == ("2030", "1", "2")
    assert v["Web"] == "https://www.dcuniverseinfinite.com/comics/book/batman/1"   # page's own URL


def test_typed_series_and_number_are_kept(env, monkeypatch):
    _, client, _ = env
    fake_pages(monkeypatch, {DC_URL: DC_HTML})
    v = post_fetch(client, DC_URL, series="My Series", number="7").get_json()["values"]
    assert v["Series"] == "My Series" and v["Number"] == "7"


def test_blank_and_repeated_urls_are_ignored(env, monkeypatch):
    _, client, _ = env
    fake_pages(monkeypatch, {DC_URL: DC_HTML})
    r = post_fetch(client, f" ; {DC_URL};;{DC_URL} ;")
    assert r.status_code == 200 and r.get_json()["values"]["Writer"] == "Jane Doe, Joe Roe"


def test_one_failing_url_only_warns(env, monkeypatch):
    from app import sources
    _, client, _ = env
    fake_pages(monkeypatch, {DC_URL: sources.FetchError("Page not found (HTTP 404). Check the URL."),
                             DCUI_URL: DCUI_HTML})
    r = post_fetch(client, f"{DC_URL}; {DCUI_URL}")
    assert r.status_code == 200
    body = r.get_json()
    assert body["values"]["Characters"] == "Batman, Robin"
    assert any("skipped" in n and "404" in n for n in body["notes"])


def test_all_urls_failing_is_an_error(env, monkeypatch):
    from app import sources
    _, client, _ = env
    err = sources.FetchError("Page not found (HTTP 404). Check the URL.")
    fake_pages(monkeypatch, {DC_URL: err, DCUI_URL: err})
    r = post_fetch(client, f"{DC_URL}; {DCUI_URL}")
    assert r.status_code == 502 and "No page could be read" in r.get_json()["error"]
    r = post_fetch(client, DC_URL)
    assert r.status_code == 502 and r.get_json()["error"].startswith("Page not found")


def test_unsupported_url_in_list_fetches_nothing(env, monkeypatch):
    _, client, _ = env
    calls = []
    from app import sources
    monkeypatch.setattr(sources, "fetch_html", lambda url: calls.append(url) or DC_HTML)
    r = post_fetch(client, f"{DC_URL}; https://example.com/x")
    assert r.status_code == 400 and "example.com" in r.get_json()["error"]
    assert calls == []
    r = post_fetch(client, ";".join(f"{DC_URL}?{i}" for i in range(6)))
    assert r.status_code == 400 and "at most" in r.get_json()["error"]


# --------------------------------------------------------------------------
# Ad memory: learn removed pages, auto select known ads
# --------------------------------------------------------------------------

def pattern_jpeg(seed, size=(800, 1200), quality=90):
    """A page with a recognisable layout: black blocks on white, placed by seed."""
    import random
    from PIL import ImageDraw
    rnd = random.Random(seed)
    im = Image.new("RGB", (800, 1200), "white")
    draw = ImageDraw.Draw(im)
    for _ in range(14):
        x, y = rnd.randrange(0, 700), rnd.randrange(0, 1100)
        draw.rectangle([x, y, x + rnd.randrange(40, 300), y + rnd.randrange(40, 300)],
                       fill=(rnd.randrange(256),) * 3)
    if size != (800, 1200):
        im = im.resize(size)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def make_issue(comics, name, story_seeds, ad_seed=None, ad_size=(800, 1200), ad_quality=90):
    with zipfile.ZipFile(comics / name, "w") as zf:
        zf.writestr("p01.jpg", pattern_jpeg(story_seeds[0]))
        if ad_seed is not None:
            zf.writestr("p02.jpg", pattern_jpeg(ad_seed, ad_size, ad_quality))
        zf.writestr("p03.jpg", pattern_jpeg(story_seeds[1]))


def remove_ad(client, name):
    job = save(client, file=name, mode="copy", remove=[1])
    assert job["state"] == "done", job


def ads_match(client, name):
    r = client.get("/api/ads/match", query_string={"file": name})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


AD = 999


def test_removed_page_is_selected_in_other_files(env):
    _, client, comics = env
    make_issue(comics, "issue1.cbz", (10, 11), AD)
    make_issue(comics, "new.cbz", (100, 101), AD)
    assert ads_match(client, "new.cbz")["pages"] == []          # nothing learned yet
    remove_ad(client, "issue1.cbz")                              # removed from one file only
    m = ads_match(client, "new.cbz")
    assert m["selected"] == [1] and m["pages"][0]["files"] == 1
    make_issue(comics, "issue2.cbz", (20, 21), AD)
    remove_ad(client, "issue2.cbz")
    assert ads_match(client, "new.cbz")["pages"][0]["files"] == 2   # the count still grows
    clusters = client.get("/api/ads").get_json()["clusters"]
    assert len(clusters) == 1 and clusters[0]["files"] == 2


def test_story_pages_are_not_matched(env):
    _, client, comics = env
    for n in range(1, 4):
        make_issue(comics, f"issue{n}.cbz", (n * 10, n * 10 + 1), AD)
        remove_ad(client, f"issue{n}.cbz")
    make_issue(comics, "other.cbz", (500, 501), ad_seed=777)     # a different second page
    assert ads_match(client, "other.cbz")["pages"] == []


def test_rescanned_ad_still_matches(env):
    _, client, comics = env
    for n in range(1, 4):
        make_issue(comics, f"issue{n}.cbz", (n * 10, n * 10 + 1), AD)
        remove_ad(client, f"issue{n}.cbz")
    make_issue(comics, "scan.cbz", (500, 501), AD, ad_size=(600, 900), ad_quality=40)
    assert ads_match(client, "scan.cbz")["selected"] == [1]


def test_same_file_counts_once(env):
    _, client, comics = env
    make_issue(comics, "issue1.cbz", (10, 11), AD)
    for _ in range(3):
        job = save(client, file="issue1.cbz", mode="copy", remove=[1])   # repeated saves
        assert job["state"] == "done"
    clusters = client.get("/api/ads").get_json()["clusters"]
    assert [c["files"] for c in clusters] == [1]


def test_saves_without_removal_learn_nothing(env):
    _, client, _ = env
    save(client, file="zip.cbz", mode="copy", remove=[], rename=True)
    assert client.get("/api/ads").get_json()["clusters"] == []


def test_forget_and_preview(env):
    _, client, comics = env
    make_issue(comics, "issue1.cbz", (10, 11), AD)
    remove_ad(client, "issue1.cbz")
    cid = client.get("/api/ads").get_json()["clusters"][0]["id"]
    r = client.get(f"/api/ads/{cid}/thumb")
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    assert client.delete(f"/api/ads/{cid}").status_code == 200
    assert client.get("/api/ads").get_json()["clusters"] == []
    assert client.delete(f"/api/ads/{cid}").status_code == 404


def test_memory_failure_does_not_fail_the_save(env, monkeypatch):
    main, client, comics = env
    make_issue(comics, "issue1.cbz", (10, 11), AD)

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(main.ad_memory, "learn", boom)
    job = save(client, file="issue1.cbz", mode="copy", remove=[1])
    assert job["state"] == "done"


def test_memory_survives_restart(env, monkeypatch, tmp_path):
    main, client, comics = env
    make_issue(comics, "issue1.cbz", (10, 11), AD)
    remove_ad(client, "issue1.cbz")
    import importlib
    import app.main
    reloaded = importlib.reload(app.main)
    assert [c["files"] for c in reloaded.ad_memory.clusters()] == [1]


def test_version_changes_after_replace(env):
    """Image URLs carry the version, so the browser cannot show old cached thumbnails."""
    _, client, comics = env
    before = client.get("/api/comic?file=zip.cbz").get_json()
    job = save(client, file="zip.cbz", mode="replace", remove=[0])
    assert job["state"] == "done", job
    after = client.get("/api/comic?file=zip.cbz").get_json()
    assert len(after["pages"]) == len(before["pages"]) - 1
    assert after["version"] != before["version"]


def test_is_mount_point():
    from pathlib import Path
    from app import ads
    info = ("36 35 98:0 /x /data rw,relatime - ext4 /dev/sda1 rw\n"
            "37 35 98:0 / /my\\040files rw,relatime - ext4 /dev/sda1 rw\n")
    assert ads.is_mount_point(Path("/data"), info) is True
    assert ads.is_mount_point(Path("/my files"), info) is True
    assert ads.is_mount_point(Path("/other"), info) is False


def test_healthz_reports_memory_state(env, monkeypatch):
    main, client, _ = env
    # DATA_DIR is set by the fixture but is a plain folder, not a volume
    if main.MEMORY_KEPT is not None:
        assert main.MEMORY_KEPT is False
        assert client.get("/healthz").get_json()["memory_kept"] is False
        assert client.get("/api/config").get_json()["memory_kept"] is False


def test_ad_memory_in_cache_folder_survives_pruning(tmp_path):
    """DATA_DIR may point at the cache volume: pruning only removes cache entries."""
    from app import ads, archive
    cache = archive.ComicCache(tmp_path / "cache", max_entries=1)
    memory = ads.AdMemory(tmp_path / "cache" / "ad-memory.sqlite")
    from app.imaging import Fingerprint
    memory.learn("a.cbz", [(Fingerprint(1, bytes(64), 0.66), None)])
    for name in ("one", "two", "three"):               # more entries than allowed
        (tmp_path / "cache" / name).mkdir()
    cache.prune()
    assert [d.name for d in (tmp_path / "cache").iterdir() if d.is_dir()] != []
    assert len(memory.clusters()) == 1
    assert (tmp_path / "cache" / "ad-memory.sqlite").exists()
