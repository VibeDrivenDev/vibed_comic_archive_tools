"""Fetch comic metadata from web pages and turn it into ComicInfo fields.

Sources: dc.com issue pages, DC Universe Infinite book pages and dc.fandom.com
wiki pages. Ported from the comic-cleaner skill's make_comicinfo.py.

The server only fetches from an allow-list of hosts (see ALLOWED_HOSTS), so
the API cannot be used to make the server request internal addresses.
"""

from __future__ import annotations

import json
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import unquote, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}

# Host suffixes the server may contact.
ALLOWED_HOSTS = ["dc.com", "dcuniverseinfinite.com", "dc.fandom.com"]
MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 4


class FetchError(Exception):
    """A user-facing problem while fetching a page."""


_local = threading.local()


@contextmanager
def collect_notes():
    """Collect the warnings of the extract functions into a list."""
    notes: list[str] = []
    _local.notes = notes
    try:
        yield notes
    finally:
        _local.notes = None


def _note(message: str) -> None:
    notes = getattr(_local, "notes", None)
    if notes is not None:
        notes.append(message)


def check_url(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise FetchError("Only https:// URLs are supported")
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        raise FetchError("This URL form is not allowed")
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise FetchError(f"{host} is not a supported site. Supported sites: {SUPPORTED_SITES}.")
    return parsed.geturl()


def http_get(url: str) -> str:
    """GET a page. Every redirect target is checked against the allow-list."""
    url = check_url(url)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            with requests.get(url, headers=HEADERS, timeout=20, stream=True,
                              allow_redirects=False) as resp:
                if resp.is_redirect:
                    url = check_url(urljoin(url, resp.headers.get("Location", "")))
                    continue
                if resp.status_code in (401, 403):
                    raise FetchError(f"{urlparse(url).hostname} refused the request "
                                     f"(HTTP {resp.status_code}). The site may block automated "
                                     "access; try another source page.")
                if resp.status_code == 404:
                    raise FetchError("Page not found (HTTP 404). Check the URL.")
                resp.raise_for_status()
                data = resp.raw.read(MAX_BYTES + 1, decode_content=True)
                if len(data) > MAX_BYTES:
                    raise FetchError("The page is too large")
                return data.decode(resp.encoding or "utf-8", errors="replace")
    except requests.RequestException as exc:
        raise FetchError(f"Could not reach {urlparse(url).hostname}. Check your internet "
                         f"connection and the URL ({exc.__class__.__name__}).") from exc
    raise FetchError("Too many redirects")


def fetch_html(url: str) -> str:
    return http_get(url)


# Page label -> ComicInfo element
LABEL_MAP = {
    "Writer": "Writer",
    "Pencils": "Penciller",
    "Cover": "CoverArtist",
    "Colorist": "Colorist",
    "Series": "Series",
    "On Sale Date": "OnSaleDate",  # split into Year/Month/Day
    "Page Count": "PageCount",
    "Rated": "AgeRating",
}

# Alternate label spellings seen on the site (lowercase, no colon) -> label in LABEL_MAP.
# Add more here if you run into other variants.
LABEL_ALIASES = {
    "writer": "Writer",
    "writers": "Writer",
    "written by": "Writer",
    "pencils": "Pencils",
    "pencils by": "Pencils",
    "penciller": "Pencils",
    "pencillers": "Pencils",
    "art by": "Pencils",
    "artist": "Pencils",
    "artists": "Pencils",
    "cover": "Cover",
    "cover by": "Cover",
    "cover artist": "Cover",
    "cover artists": "Cover",
    "colorist": "Colorist",
    "colorists": "Colorist",
    "colors by": "Colorist",
    "series": "Series",
    "on sale date": "On Sale Date",
    "page count": "Page Count",
    "rated": "Rated",
}

# Site rating text -> values allowed by the AgeRating enumeration in the XSD
AGE_RATING_MAP = {
    "everyone": "Everyone",
    "e": "Everyone",
    "all ages": "Everyone",
    "everyone 10+": "Everyone 10+",
    "teen": "Teen",
    "t": "Teen",
    "12+": "Teen",  # DC Universe Infinite content rating
    "teen+": "Teen",
    "teen plus": "Teen",
    "mature": "Mature 17+",
    "mature 17+": "Mature 17+",
    "m": "Mature 17+",
    "adults only 18+": "Adults Only 18+",
    "rating pending": "Rating Pending",
}


def extract_fields(html: str) -> dict:
    """Find the #__next div and pull label/value pairs out of its list-values blocks."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.find("div", id="__next")
    if root is None:
        raise ValueError("Could not find <div id=\"__next\"> in the page.")

    found = {}
    for block in root.find_all("div", class_="list-values"):
        label_div = block.find("div", attrs={"aria-label": "list-label"})
        values_div = block.find("div", attrs={"aria-label": "list-values"})
        if not label_div or not values_div:
            continue
        raw_label = label_div.get_text(strip=True).rstrip(":").strip()
        label = LABEL_ALIASES.get(raw_label.lower())
        if label is None:
            continue
        values = [p.get_text(" ", strip=True) for p in values_div.find_all("p")]
        values = [v for v in values if v]
        if values and label not in found:
            found[label] = values

    description = extract_description(root)
    if description:
        found["Description"] = [description]
    return found


def extract_description(root) -> str:
    """The description is the text block that follows the <h1> title block."""
    h1 = root.find("h1")
    if h1 is None:
        return ""
    title_block = h1.find_parent("div", attrs={"data-testid": "textContainer"})
    if title_block is None:
        return ""
    desc_block = title_block.find_next("div", attrs={"data-testid": "textContainer"})
    if desc_block is None:
        return ""
    paras = [p.get_text(" ", strip=True) for p in desc_block.find_all("p")]
    return "\n\n".join(p for p in paras if p)


def parse_sale_date(text: str):
    """'Wednesday, February 4th, 2026' -> (2026, 2, 4)"""
    cleaned = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", text)
    for fmt in ("%A, %B %d, %Y", "%B %d, %Y"):
        try:
            d = datetime.strptime(cleaned, fmt)
            return d.year, d.month, d.day
        except ValueError:
            pass
    return None


def base_values(series: str, number: str, url: str, publisher: str = "") -> dict:
    """Values that come from the command line."""
    out = {"Series": series, "Number": number}
    if url:
        out["Web"] = url
    if publisher:
        out["Publisher"] = publisher
    return out


def build_values(fields: dict, series: str, number: str, url: str,
                 use_page_series: bool, publisher: str = "") -> dict:
    out = base_values(series, number, url, publisher)

    if use_page_series and "Series" in fields:
        out["Series"] = fields["Series"][0]

    for label in ("Writer", "Pencils", "Colorist", "Cover"):
        if label in fields:
            out[LABEL_MAP[label]] = ", ".join(fields[label])  # ComicInfo convention

    if "Description" in fields:
        out["Summary"] = fields["Description"][0]

    if "On Sale Date" in fields:
        parsed = parse_sale_date(fields["On Sale Date"][0])
        if parsed:
            out["Year"], out["Month"], out["Day"] = (str(x) for x in parsed)
        else:
            _note(f"warning: couldn't parse date {fields['On Sale Date'][0]!r}")

    if "Page Count" in fields:
        m = re.search(r"\d+", fields["Page Count"][0])
        if m:
            out["PageCount"] = m.group(0)

    if "Rated" in fields:
        raw = fields["Rated"][0]
        mapped = AGE_RATING_MAP.get(raw.strip().lower())
        if mapped:
            out["AgeRating"] = mapped
        else:
            _note(f"warning: rating {raw!r} isn't in the schema's AgeRating list; "
                  "omitting it")

    for label in [*LABEL_MAP, "Description"]:
        if label not in fields:
            _note(f"warning: '{label}' not found on page")
    return out


# ---------------------------------------------------------------------------
# Optional source: DC Universe Infinite (schema.org JSON-LD in the page)
# ---------------------------------------------------------------------------

def unique_join(names) -> str:
    """Join names with ', ' and drop duplicates, keeping the order."""
    seen = []
    for n in names:
        n = n.strip()
        if n and n not in seen:
            seen.append(n)
    return ", ".join(seen)


def ld_names(node) -> list:
    """Names from a JSON-LD Person (or list of Persons / strings)."""
    if node is None:
        return []
    if isinstance(node, (str, dict)):
        node = [node]
    names = []
    for item in node:
        if isinstance(item, dict):
            item = item.get("name", "")
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
    return names


def extract_dcui(html: str, page_url: str = "") -> dict:
    """Read the schema.org ComicIssue block of a dcuniverseinfinite.com book page.

    Returns ComicInfo element name -> string value.
    """
    soup = BeautifulSoup(html, "html.parser")
    data = None
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            obj = json.loads(tag.string or tag.get_text())
        except ValueError:
            continue
        for item in (obj if isinstance(obj, list) else [obj]):
            if isinstance(item, dict) and item.get("@type") == "ComicIssue":
                data = item
                break
        if data:
            break
    if data is None:
        raise ValueError("Could not find a ComicIssue JSON-LD block in the DC Universe Infinite page.")

    out = {}
    people = {"author": [], "penciler": [], "inker": [], "colorist": [],
              "letterer": [], "editor": []}
    descriptions = []
    cover_done = False
    parts = data.get("hasPart") or []
    if isinstance(parts, dict):
        parts = [parts]
    for part in parts:
        kind = part.get("@type")
        if kind == "ComicCoverArt" and not cover_done:
            # Only the first cover (the main cover); later ones are variants.
            cover_done = True
            names = unique_join(ld_names(part.get("artist")))
            if names:
                out["CoverArtist"] = names
        elif kind == "ComicStory":
            for key in people:
                people[key].extend(ld_names(part.get(key)))
            if part.get("description"):
                descriptions.append(str(part["description"]).strip())
    for key, element in (("author", "Writer"), ("penciler", "Penciller"),
                         ("inker", "Inker"), ("colorist", "Colorist"),
                         ("letterer", "Letterer"), ("editor", "Editor")):
        joined = unique_join(people[key])
        if joined:
            out[element] = joined
    if descriptions:
        # The site drops line breaks in this text, so words can be glued
        # ("particularlyabided"). Only the missing space after a sentence end can be repaired.
        summary = re.sub(r"([.!?])([A-Z])", r"\1 \2", "\n\n".join(descriptions))
        out["Summary"] = summary

    characters = unique_join(ld_names(data.get("character")))
    if characters:
        out["Characters"] = characters

    publisher = unique_join(ld_names(data.get("publisher")))
    imprint = unique_join(ld_names(data.get("publisherImprint")))
    if publisher:
        out["Publisher"] = publisher
    if imprint and imprint != publisher:
        out["Imprint"] = imprint

    rating = str(data.get("contentRating") or "").strip()
    if rating:
        mapped = AGE_RATING_MAP.get(rating.lower())
        if mapped:
            out["AgeRating"] = mapped
        else:
            _note(f"warning: DC Universe Infinite rating {rating!r} isn't in the schema's "
                  "AgeRating list; omitting it")

    published = str(data.get("datePublished") or "")[:10]
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})$", published)
    if m:
        out["Year"], out["Month"], out["Day"] = (str(int(x)) for x in m.groups())

    m = re.search(r"Pages:\s*(\d+)\s*pages?", soup.get_text(" ", strip=True))
    if m:
        out["PageCount"] = m.group(1)

    out["Web"] = str(data.get("url") or page_url)
    return {k: v for k, v in out.items() if v}


# ---------------------------------------------------------------------------
# Optional source: dc.fandom.com (DC Database wiki, comic template)
# ---------------------------------------------------------------------------

def fetch_fandom_wikitext(url: str) -> str:
    """Get the wikitext of a dc.fandom.com page through the MediaWiki API."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host != "fandom.com" and not host.endswith(".fandom.com"):
        raise ValueError(f"not a fandom.com URL: {url}")
    if "/wiki/" not in parsed.path:
        raise ValueError(f"expected a /wiki/<Page_Title> URL: {url}")
    title = unquote(parsed.path.split("/wiki/", 1)[1])
    resp = http_get(
        f"https://{host}/api.php?" + urlencode(
            {"action": "parse", "page": title, "prop": "wikitext",
             "format": "json", "formatversion": "2", "redirects": "1"}))
    return wikitext_from_text(resp)


def wikitext_from_text(text: str) -> str:
    """Accept raw wikitext, or the JSON answer of the MediaWiki parse API."""
    if text.lstrip().startswith("{"):
        data = json.loads(text)
        if "error" in data:
            raise ValueError(data["error"].get("info", "MediaWiki API error"))
        return data["parse"]["wikitext"]
    return text


def parse_template_params(wikitext: str) -> dict:
    """'| Key = value' lines of the comic template; later lines continue a value."""
    params = {}
    key = None
    for line in wikitext.splitlines():
        m = re.match(r"^\|\s*([A-Za-z0-9_ ]+?)\s*=(.*)$", line)
        if m:
            key = m.group(1)
            if key in params:  # keep the first one
                key = None
                continue
            params[key] = m.group(2)
        elif key is not None:
            params[key] += "\n" + line
    return {k: v.strip() for k, v in params.items()}


def wiki_plain(text: str) -> str:
    """Remove the most common wiki markup."""
    text = re.sub(r"<ref[^>]*>.*?</ref>", "", text, flags=re.S)
    text = re.sub(r"<ref[^>]*/>", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\{\{[^{}]*\}\}", "", text)
    text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
    return text.replace("'''", "").replace("''", "").strip()


def numbered(params: dict, prefix: str, pattern: str = r"\d+(?:_\d+)?") -> list:
    """Values of keys like Writer1_1, Writer1_2, Writer2_1 in numeric order."""
    found = []
    for key, value in params.items():
        if re.fullmatch(re.escape(prefix) + pattern, key) and value.strip():
            order = tuple(int(n) for n in re.findall(r"\d+", key[len(prefix):]))
            found.append((order, value))
    return [v for _, v in sorted(found)]


def wiki_list_item(line: str) -> str:
    """'* {{a|[[Page|Shown name]]}} {{Deceased}}' -> 'Shown name'"""
    text = re.sub(r"^\*+\s*", "", line.strip())
    text = re.sub(r"\{\{[ac]\|([^{}]*)\}\}", r"\1", text)  # {{a|X}} -> X
    return wiki_plain(text)


def parse_appearances(blocks: list) -> dict:
    """Characters and Locations from the 'Appearing' lists."""
    characters, locations = [], []
    for block in blocks:
        section = ""
        for line in block.splitlines():
            head = re.match(r"^'''(.+?):?'''\s*$", line.strip())
            if head:
                section = head.group(1).strip().lower()
                continue
            if not line.strip().startswith("*"):
                continue
            name = wiki_list_item(line)
            if not name:
                continue
            if section == "locations":
                locations.append(name)
            elif any(w in section for w in ("character", "antagonist", "villain")):
                characters.append(name)
    out = {}
    if characters:
        out["Characters"] = unique_join(characters)
    if locations:
        out["Locations"] = unique_join(locations)
    return out


def extract_fandom(wikitext: str, page_url: str = "") -> dict:
    """Read the DC Database comic template. Returns ComicInfo element -> string."""
    params = parse_template_params(wikitext)
    if "Issue" not in params and not any(k.startswith("Writer") for k in params):
        raise ValueError("Could not find the DC Database comic template in the wikitext.")

    out = {}
    credits = (
        ("Writer", "Writer"), ("Penciller", "Penciler"), ("Inker", "Inker"),
        ("Colorist", "Colorist"), ("Letterer", "Letterer"),
    )
    for element, prefix in credits:
        joined = unique_join(wiki_plain(v) for v in numbered(params, prefix, r"\d+_\d+"))
        if joined:
            out[element] = joined

    editors = [wiki_plain(v) for v in numbered(params, "Editor", r"\d+_\d+")]
    editors += [wiki_plain(params[k]) for k in ("Executive Editor",) if params.get(k)]
    if unique_join(editors):
        out["Editor"] = unique_join(editors)

    cover = wiki_plain(params.get("CoverArtist1", ""))  # CoverArtist1 = main cover
    if cover:
        out["CoverArtist"] = cover

    titles = [wiki_plain(v) for v in numbered(params, "StoryTitle", r"\d+")]
    titles = [t for t in titles if t]
    if titles:
        out["Title"] = " / ".join(titles)

    synopses = [wiki_plain(v) for v in numbered(params, "Synopsis", r"\d+")]
    synopses = [s for s in synopses if s]
    if synopses:
        out["Summary"] = "\n\n".join(synopses)

    out.update(parse_appearances(numbered(params, "Appearing", r"\d+")))

    event = wiki_plain(params.get("Event", ""))
    if event:
        out["StoryArc"] = event

    rating = params.get("Rating", "").strip()
    if rating:
        mapped = AGE_RATING_MAP.get(rating.lower())
        if mapped:
            out["AgeRating"] = mapped

    if all(params.get(k, "").strip().isdigit() for k in ("Year", "Month", "Day")):
        out["Year"], out["Month"], out["Day"] = (
            str(int(params[k])) for k in ("Year", "Month", "Day"))

    if page_url:
        out["Web"] = page_url
    return {k: v for k, v in out.items() if v}


def merge_fill(values: dict, extra: dict, source: str) -> None:
    """Add the fields of 'extra' that 'values' does not have yet."""
    date_keys = ("Year", "Month", "Day")
    skip_date = any(k in values for k in date_keys)
    added = []
    for key, value in extra.items():
        if not value or (skip_date and key in date_keys):
            continue
        if values.get(key):
            continue  # an earlier source (or the user) already gave it
        values[key] = value
        added.append(key)
    if added:
        _note(f"note: {source} gave: {', '.join(added)}")
        if source == "DC Universe Infinite" and "Summary" in added:
            _note("note: the DC Universe Infinite summary can have glued words "
                  "(a site problem); check it")
    else:
        _note(f"note: {source} gave no new fields")




SUPPORTED_SITES = "dc.com, dcuniverseinfinite.com and dc.fandom.com"
DC_PUBLISHER = "DC Comics"


def detect_source(url: str) -> str:
    """Pick the page layout from the host of the URL: 'dc', 'dcui' or 'fandom'.
    Raises ValueError (a message for the user) for any other URL."""
    url = url.strip()
    if not url:
        raise ValueError(f"Paste a comic page URL. Supported sites: {SUPPORTED_SITES}.")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme not in ("http", "https"):
        raise ValueError("That does not look like a web address. It must start with https://")
    if parsed.scheme != "https":
        raise ValueError("Use an https:// address.")
    for suffix, kind in (("dc.fandom.com", "fandom"), ("dcuniverseinfinite.com", "dcui"),
                         ("dc.com", "dc")):
        if host == suffix or host.endswith("." + suffix):
            try:
                check_url(url)
            except FetchError as exc:
                raise ValueError(str(exc)) from exc
            return kind
    raise ValueError(f"{host} is not a supported site. Supported sites: {SUPPORTED_SITES}.")


def _explain(exc: Exception, site: str) -> str:
    return (f"Could not read the {site} page. The page may have changed its layout, "
            f"or it is not a comic issue page ({exc}).")


MAX_URLS = 5
_SITE_NAMES = {"dc": "dc.com", "dcui": "DC Universe Infinite", "fandom": "dc.fandom.com"}


def split_urls(text: str) -> list[str]:
    """';' separated list of URLs -> list without blanks or repeats."""
    urls = []
    for part in text.split(";"):
        part = part.strip()
        if part and part not in urls:
            urls.append(part)
    if not urls:
        raise ValueError(f"Paste a comic page URL. Supported sites: {SUPPORTED_SITES}.")
    if len(urls) > MAX_URLS:
        raise ValueError(f"Use at most {MAX_URLS} URLs, separated by ';'.")
    return urls


def _scrape(kind: str, url: str, series: str, number: str) -> dict:
    """Fields found on one page. Raises FetchError."""
    site = _SITE_NAMES[kind]
    if kind == "dc":
        html = fetch_html(url)
        try:
            return build_values(extract_fields(html), series, number, url, False)
        except ValueError as exc:
            raise FetchError(_explain(exc, site)) from exc
    if kind == "dcui":
        html = fetch_html(url)
        try:
            return extract_dcui(html, url)
        except ValueError as exc:
            raise FetchError(_explain(exc, site)) from exc
    wikitext = fetch_fandom_wikitext(url)
    try:
        return extract_fandom(wikitext, url)
    except ValueError as exc:
        raise FetchError(_explain(exc, site)) from exc


def fetch_comicinfo(series: str, number: str, urls: str) -> tuple[dict, list[str]]:
    """Fetch one or more pages and return (ComicInfo fields, notes for the user).

    `urls` is a ';' separated list. The page layout of each URL is chosen from
    its host. The pages are read in the order given, and each one only fills
    the fields that are still empty, so the first URL wins. Series and Number
    given by the user come first. Publisher is always "DC Comics", because
    every supported site is a DC source. PageCount is never returned: the app
    sets it from the real page count.

    Raises ValueError for an unsupported URL (nothing is fetched then) and
    FetchError when no page could be read. A page that fails while others work
    only adds a warning note."""
    url_list = split_urls(urls)
    kinds = []
    for url in url_list:
        try:
            kinds.append(detect_source(url))
        except ValueError as exc:
            if len(url_list) > 1:
                raise ValueError(f"{url}: {exc}") from exc
            raise

    values = {k: v for k, v in
              (("Series", series.strip()), ("Number", number.strip())) if v}
    problems: list[str] = []
    used = 0
    with collect_notes() as notes:
        for kind, url in zip(kinds, url_list):
            try:
                found = _scrape(kind, url, series, number)
            except FetchError as exc:
                problems.append(f"{url}: {exc}")
                notes.append(f"warning: {_SITE_NAMES[kind]} page skipped. {exc}")
                continue
            merge_fill(values, {k: v for k, v in found.items() if v}, _SITE_NAMES[kind])
            used += 1
        notes_out = [n for n in notes if "'Page Count'" not in n]
    if not used:
        raise FetchError(problems[0].split(": ", 1)[1] if len(problems) == 1
                         else "No page could be read. " + " | ".join(problems))
    values["Publisher"] = DC_PUBLISHER
    values.pop("PageCount", None)
    return {k: v for k, v in values.items() if v}, notes_out
