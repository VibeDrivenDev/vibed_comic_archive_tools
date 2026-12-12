"""Read, validate and write ComicInfo.xml (ComicInfo v2.0 schema)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

# Element order mandated by the xs:sequence in ComicInfo.xsd.
ELEMENT_ORDER = [
    "Title", "Series", "Number", "Count", "Volume", "AlternateSeries",
    "AlternateNumber", "AlternateCount", "Summary", "Notes", "Year", "Month", "Day",
    "Writer", "Penciller", "Inker", "Colorist", "Letterer", "CoverArtist", "Editor",
    "Publisher", "Imprint", "Genre", "Web", "PageCount", "LanguageISO", "Format",
    "BlackAndWhite", "Manga", "Characters", "Teams", "Locations", "ScanInformation",
    "StoryArc", "SeriesGroup", "AgeRating", "Pages", "CommunityRating",
    "MainCharacterOrTeam", "Review",
]

INT_FIELDS = {"Count", "Volume", "AlternateCount", "Year", "Month", "Day"}
ENUMS = {
    "BlackAndWhite": ["Unknown", "No", "Yes"],
    "Manga": ["Unknown", "No", "Yes", "YesAndRightToLeft"],
    "AgeRating": [
        "Unknown", "Adults Only 18+", "Early Childhood", "Everyone", "Everyone 10+",
        "G", "Kids to Adults", "M", "MA15+", "Mature 17+", "PG", "R18+",
        "Rating Pending", "Teen", "X18+",
    ],
}
TEXT_FIELDS = {"Summary", "Notes"}
# Characters that XML 1.0 does not allow.
_BAD_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

# PageCount is always set from the real page count, and Pages (per-page
# data) is kept or dropped by the save code, so neither one is editable.
_AUTOMATIC = {"PageCount", "Pages", "CommunityRating", "MainCharacterOrTeam", "Review"}
EDITABLE = [n for n in ELEMENT_ORDER if n not in _AUTOMATIC]

_ORDER_INDEX = {name: i for i, name in enumerate(ELEMENT_ORDER)}


def field_specs() -> list[dict]:
    """Description of the editable fields, for the UI."""
    specs = []
    for name in EDITABLE:
        if name in ENUMS:
            kind = "enum"
        elif name in INT_FIELDS:
            kind = "int"
        elif name in TEXT_FIELDS:
            kind = "text"
        else:
            kind = "string"
        spec = {"name": name, "kind": kind}
        if kind == "enum":
            spec["options"] = ENUMS[name]
        specs.append(spec)
    return specs


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse(data: bytes) -> ET.Element | None:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    return root if _local(root.tag) == "ComicInfo" else None


def read_values(data: bytes) -> dict[str, str] | None:
    """Editable fields found in a ComicInfo.xml. None if it cannot be parsed."""
    root = parse(data)
    if root is None:
        return None
    values = {}
    for child in root:
        name = _local(child.tag)
        if name in EDITABLE and name not in values:
            text = (child.text or "").strip()
            if text:
                values[name] = text
    return values


def clean_values(raw) -> dict[str, str]:
    """Validate the editable fields. Empty values are dropped.
    Raises ValueError with a message for the user."""
    if not isinstance(raw, dict):
        raise ValueError("comicinfo must be an object")
    out = {}
    for name, value in raw.items():
        if name not in EDITABLE:
            raise ValueError(f"Unknown ComicInfo field {name!r}")
        if value is None:
            continue
        text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            continue
        if _BAD_XML_CHARS.search(text):
            raise ValueError(f"{name} contains a character that XML does not allow")
        if name in INT_FIELDS:
            try:
                int(text)
            except ValueError:
                raise ValueError(f"{name} must be a whole number") from None
            text = str(int(text))
        elif name in ENUMS and text not in ENUMS[name]:
            raise ValueError(f"{name} must be one of: {', '.join(ENUMS[name])}")
        out[name] = text
    for name, low, high in (("Month", 1, 12), ("Day", 1, 31)):
        if name in out and not low <= int(out[name]) <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
    return out


def build(existing: bytes | None, values: dict[str, str] | None,
          page_count: int, keep_pages: bool) -> bytes:
    """Make a ComicInfo.xml.

    values=None keeps every existing field and only fixes PageCount. Otherwise
    the editable fields are replaced by `values`. Fields the editor does not
    handle (CommunityRating, unknown elements...) are kept. Pages (per-page
    data) is kept only if keep_pages is true. If `existing` cannot be parsed,
    the original bytes are returned when values is None."""
    root = parse(existing) if existing else None
    if root is None:
        if values is None and existing:
            return existing
        root = ET.Element("ComicInfo", {
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
            "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
        })

    for child in list(root):
        name = _local(child.tag)
        if name == "PageCount" or (name == "Pages" and not keep_pages):
            root.remove(child)
        elif values is not None and name in EDITABLE:
            root.remove(child)
    for name, text in (values or {}).items():
        ET.SubElement(root, name).text = text
    ET.SubElement(root, "PageCount").text = str(page_count)

    children = list(root)
    for child in children:
        root.remove(child)
    # Known elements in schema order; unknown elements go last, in their old order.
    children.sort(key=lambda c: _ORDER_INDEX.get(_local(c.tag), len(_ORDER_INDEX)))
    for child in children:
        root.append(child)
    ET.indent(root, space="  ")
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")
