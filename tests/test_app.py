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
