"""What the website shows and the game can show too: covers, clan flags, changelog, docs."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import time
from colorsys import hls_to_rgb
from functools import lru_cache
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import httpx
from PIL import Image
from PIL import ImageDraw
from PIL import ImageFont

from app.core.config import get_settings

logger = logging.getLogger(__name__)

CACHE_TTL = 600.0

_client: httpx.AsyncClient | None = None
_banners: dict[int, tuple[float, str | None]] = {}
_changelog: tuple[float, str] = (0.0, "")
# a friend list asks about many players at once
_requests = asyncio.Semaphore(4)


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def _get(url: str) -> bytes | None:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(headers={"User-Agent": "tsg-lazer"}, timeout=6.0)
    async with _requests:
        response = await _client.get(url)
    return response.content if response.status_code == 200 else None


def _site(path: str) -> str:
    return f"{get_settings().site_url.rstrip('/')}/{path}"


def _public(path: str) -> str:
    return f"{get_settings().public_url.rstrip('/')}/api/v2/{path}"


def badge_url(image: str) -> str:
    return _site(f"badge/img/{image}")


# --- covers and flags -----------------------------------------------------


async def cover_url(user_id: int, *, has_banner: bool) -> str:
    """The banner set on the website, or the colours profiles have there."""
    default = _public("covers/default.png")
    if not has_banner:  # the website shows banners of supporters only
        return default
    cached = _banners.get(user_id)
    if cached is None or cached[0] <= time.monotonic():
        found = None
        try:
            content = await _get(_site(f"banner/{user_id}"))
            if content is not None:
                # the client keeps images, a new banner needs a new address
                version = hashlib.md5(content).hexdigest()[:8]
                found = _site(f"banner/{user_id}?v={version}")
        except httpx.HTTPError as e:
            logger.warning("banner of %s: %r", user_id, e)
            found = cached[1] if cached else None
        cached = (time.monotonic() + CACHE_TTL, found)
        _banners[user_id] = cached
    return cached[1] or default


def flag_url(clan_id: int, tag: str) -> str:
    return _public(f"clans/{clan_id}/flag.png?v={hashlib.md5(tag.encode()).hexdigest()[:8]}")


def _gradient(size: tuple[int, int], start: tuple, end: tuple) -> Image.Image:
    """From the top left to the bottom right corner."""
    small = Image.new("RGB", (64, 64))
    small.putdata([
        tuple(round(a + (b - a) * (x + y) / 126) for a, b in zip(start, end, strict=True))
        for y in range(64) for x in range(64)
    ])
    return small.resize(size, Image.Resampling.BICUBIC)


def _png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


@lru_cache(maxsize=1)
def default_cover() -> bytes:
    return _png(_gradient((1200, 300), (0x66, 0x7E, 0xEA), (0x76, 0x4B, 0xA2)))


@lru_cache(maxsize=256)
def clan_flag(clan_id: int, tag: str) -> bytes:
    """Clans have no flags here, so it is the tag on a colour of its own."""
    width, height = 240, 120
    hue = clan_id * 0.61803 % 1
    start, end = (
        tuple(round(c * 255) for c in hls_to_rgb(hue, light, 0.55)) for light in (0.42, 0.28)
    )
    image = _gradient((width, height), start, end)
    draw = ImageDraw.Draw(image)
    size = 88
    while size > 20 and draw.textlength(tag, ImageFont.load_default(size)) > width - 30:
        size -= 4
    draw.text(
        (width / 2, height / 2), tag, font=ImageFont.load_default(size), anchor="mm", fill="white",
    )
    return _png(image)


# --- changelog ------------------------------------------------------------

# what concerns the game; the page also has the rest of the server
_SHOWN_TAGS = {"tag-osu", "tag-shiina", "tag-bot"}
_ENTRY_TYPES = {
    "add": "add", "fix": "fix", "change": "misc", "remove": "misc", "important": "misc",
}
_VOID = {"br", "img", "hr", "input", "meta", "link", "wbr"}
STREAM = {"id": 1, "name": "web", "display_name": "TSG", "is_featured": False, "user_count": 0}


def _plain(html: str) -> str:
    html = re.sub(r"<(?:br|/li|/p|/div)\b[^>]*>", " ", html)
    return " ".join(unescape(re.sub(r"<[^>]*>", "", html)).split())


class _ChangelogPage(HTMLParser):
    """Days of the page with their entries: one .entry a day, topics in h3, changes in li."""

    _COLLECTED = ("date", "version", "tag", "topic", "item")

    def __init__(self, english: bool) -> None:
        super().__init__()
        self.english = english
        self.days: list[dict] = []
        # open elements: name, what it is for, if its text came from the translation
        self._path: list[tuple[str, str, bool]] = []
        self._text: dict[str, str] = {}
        self._tag_class = self._item_type = ""

    def _inside(self, role: str) -> bool:
        return any(open_role == role for _, open_role, _ in self._path)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _VOID:
            self.handle_data(" ")
            return
        found = dict(attrs)
        classes = (found.get("class") or "").split()
        role = ""
        if self._inside("skip") or "archive" in classes:
            role = "skip"
        elif self._inside("item") and tag in ("ul", "details", "table"):
            role = "skip"  # long lists inside of an entry
        elif self._inside("item"):
            pass
        elif "date-left" in classes:
            role = "date"
        elif "version-badge" in classes:
            role = "version"
        elif "tag" in classes and tag == "span":
            role, self._tag_class = "tag", classes[-1]
        elif "topic" in classes:
            role = "topic"
        elif tag == "li" and self._inside("entry") and classes and classes[0] in _ENTRY_TYPES:
            role, self._item_type = "item", classes[0]
        elif "entry" in classes:
            role = "entry"

        if role in self._COLLECTED:
            self._text[role] = ""
        done = any(translated for *_, translated in self._path)
        self._path.append((tag, role, done))
        english = found.get("data-en-html") or found.get("data-en")
        current = self._current()
        if self.english and english and current is not None and not done:
            self._text[current] += _plain(english) + " "
            self._path[-1] = (tag, role, True)  # its Polish text is not needed

    def _current(self) -> str | None:
        """The nearest open element whose text is collected."""
        roles = [role for _, role, _ in self._path if role in ("skip", *self._COLLECTED)]
        return roles[-1] if roles and roles[-1] != "skip" else None

    def handle_data(self, data: str) -> None:
        current = self._current()
        if current is not None and not self._path[-1][2]:
            self._text[current] += data

    def handle_endtag(self, tag: str) -> None:
        if not any(open_tag == tag for open_tag, *_ in self._path):
            return
        while self._path:
            open_tag, role, _ = self._path.pop()
            self._closed(role)
            if open_tag == tag:
                break

    def _closed(self, role: str) -> None:
        text = " ".join(self._text.get(role, "").split())
        if role == "date" and re.fullmatch(r"\d{4}-\d\d-\d\d", text):
            self.days.append({"date": text, "version": None, "entries": []})
            self.days[-1]["version"] = " ".join(self._text.pop("version", "").split()) or None
        elif role == "item" and self.days and self._tag_class in _SHOWN_TAGS and text:
            category = " ".join(self._text.get("tag", "").split())
            topic = " ".join(self._text.get("topic", "").split())
            self.days[-1]["entries"].append({
                "id": None,
                "type": _ENTRY_TYPES[self._item_type],
                "category": f"{category}: {topic}" if topic else category,
                "title": _in_font(re.sub(r"^[+~✓!-]\s+", "", text)),
                "message": None,
                "major": self._item_type == "important",
                "created_at": f"{self.days[-1]['date']}T12:00:00+00:00",
            })


@lru_cache(maxsize=4)
def parse_changelog(page: str, english: bool) -> list[dict]:
    """Builds in the format of the client, the newest first; days without the game are left out."""
    parser = _ChangelogPage(english)
    parser.feed(page)
    return [
        {
            "id": int(day["date"].replace("-", "")),
            "version": day["date"].replace("-", "."),
            "display_version": day["version"] or day["date"],
            "users": 0,
            "created_at": f"{day['date']}T12:00:00+00:00",
            "update_stream": STREAM,
            "changelog_entries": day["entries"],
        }
        for day in parser.days if day["entries"]
    ]


async def changelog(english: bool) -> list[dict]:
    global _changelog
    expires, page = _changelog
    if expires <= time.monotonic():
        try:
            content = await _get(get_settings().changelog_url)
            page = content.decode() if content is not None else page
        except (httpx.HTTPError, UnicodeDecodeError) as e:
            logger.warning("changelog: %r", e)
        _changelog = (time.monotonic() + CACHE_TTL, page)
    return await asyncio.to_thread(parse_changelog, page, english) if page else []


# --- docs of the website as the wiki ---------------------------------------

INDEX = "Main_page"
_DOCS = ("info", "connect", "lazer", "rules", "privacy", "api")
_INDEX_TEXT = {
    True: ("TSG", "Documents of the server, the same as on {site}.",
           "There is no page like this. Everything is on {site}."),
    False: ("TSG", "Dokumenty serwera, takie same jak na {site}.",
            "Nie ma tu takich stron. Wszystko jest na {site}."),
}
_INDEX_GROUPS = (
    ("Start here", "Na początek", ("info", "connect", "lazer")),
    ("Rules and data", "Zasady i dane", ("rules", "privacy")),
    ("For developers", "Dla programistów", ("api",)),
)
_ALERTS = {
    "NOTE": ("Note", "Informacja"), "TIP": ("Tip", "Wskazówka"), "IMPORTANT": ("Important", "Ważne"),
    "WARNING": ("Warning", "Uwaga"), "CAUTION": ("Caution", "Ostrożnie"),
}
_HEADING = re.compile(r"(#{1,6})\s+(.*)")
# code and links as they are, then an address written as plain text
_PLAIN_URL = re.compile(
    r"(`[^`]*`|\[[^\]]*\]\([^)]*\)|<[^>]*>)|(https?://[^\s<>()*`]*[^\s<>()*`.,;:!?])",
)


def _in_font(text: str) -> str:
    """Characters the fonts of the game do not have."""
    return text.replace("\u1d38", "L")


def _for_game(title: str, body: str, english: bool) -> str:
    """Markdown the way the game shows it best.

    The list of contents in the game has headings of level 2, and of level 3 below them. A level 3
    before the first level 2 crashes it, and level 1 is not on the list at all.
    """
    lines = body.split("\n")
    headings: dict[int, tuple[int, str]] = {}
    code = False
    label = ""
    for number, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            code = not code
        elif code:
            continue
        elif found := _HEADING.fullmatch(line.rstrip()):
            headings[number] = (len(found[1]), found[2])
        else:
            if alert := re.fullmatch(r">\s*\[!(\w+)\]\s*", line):
                # the game shows one paragraph of a quote, so the label goes into its text
                label = _ALERTS.get(alert[1].upper(), _ALERTS["NOTE"])[0 if english else 1]
                lines[number] = ""
                continue
            if label and line.startswith(">"):
                line = f"> **{label}:** {line[1:].strip()}"
            label = ""
            lines[number] = _PLAIN_URL.sub(lambda m: m[1] or f"[{m[2]}]({m[2]})", line)

    first = next((number for number, line in enumerate(lines) if line.strip()), None)
    if first in headings and headings[first][0] == 1:
        title = headings.pop(first)[1]
        lines[first] = ""
    levels = sorted({level for level, _ in headings.values()})
    top = next((number for number, (level, _) in headings.items() if level == levels[0]), 0)
    for number, (level, text) in headings.items():
        shown = 2 if number < top else min(levels.index(level) + 2, 6)
        lines[number] = f"{'#' * shown} {text}"
    return f"# {title}\n\n" + "\n".join(lines).strip()


def _doc(name: str, english: bool) -> tuple[str, str] | None:
    """(title, markdown) of a page of the website."""
    path = Path(get_settings().docs_path) / f"{name}{'' if english else '-pl'}.md"
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    head, _, body = content.partition("\n\n")
    if not head.startswith("placeholder"):
        head, body = "", content
    title = re.search(r"^title:(.*)$", head, re.MULTILINE)
    # the link to the other language, the game has its own switch
    body = re.sub(rf"^> \[[^]]*\]\((?:{'|'.join(_DOCS)})[^)]*\)\n+", "", body, flags=re.MULTILINE)
    # the game cannot jump inside of a page
    body = re.sub(r"\[([^]]+)\]\(#[^)]*\)", r"\1", body)
    body = re.sub(r"\]\(/(?!/)", f"]({_site('')}", body)
    # other documents open in the game too
    known = "|".join(_DOCS)
    body = re.sub(rf"\]\({re.escape(_site('docs/'))}({known})(?:#[^)]*)?\)", rf"]({_site('wiki/')}\1)", body)
    name = title.group(1).strip() if title else name
    return name, _for_game(name, _in_font(body), english)


def wiki_page(path: str, english: bool) -> dict | None:
    path = path.strip("/")
    pages = {name: doc for name in _DOCS if (doc := _doc(name, english)) is not None}
    if path.lower() == INDEX.lower():
        path = INDEX
        title, some, none = _INDEX_TEXT[english]
        site = f"[{_site('').removeprefix('https://').rstrip('/')}]({_site('')})"
        body = f"# {title}\n\n{(some if pages else none).format(site=site)}"
        for in_english, in_polish, names in _INDEX_GROUPS:
            links = [f"- [{pages[n][0]}]({_site(f'wiki/{n}')})" for n in names if n in pages]
            if links:
                body += f"\n\n## {in_english if english else in_polish}\n\n" + "\n".join(links)
    elif path.lower() in pages:
        path = path.lower()
        title, body = pages[path]
    else:
        return None
    return {
        "layout": "markdown_page", "locale": "en" if english else "pl", "markdown": body,
        "path": path, "subtitle": None, "tags": [], "title": title,
    }
