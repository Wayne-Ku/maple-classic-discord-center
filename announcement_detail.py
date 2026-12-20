"""Retrieve ordered text and image blocks from official announcements."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

from maple_parser import Announcement

DETAIL_API_URL = "https://maplestoryclassic.beanfun.com/api/Bulletin/BulletinDetail"
LEGACY_NEWS_API_URL = "https://gamaapi.beanfun.com/Api/News/GetNewsContent"
EVENT_AD_DETAIL_API_URL = (
    "https://maplestoryclassic-event.beanfun.com/api/EventAd/GetDetail"
)
MAX_PLAIN_TEXT_LENGTH = 500_000
LOGGER = logging.getLogger("maple-classic-discord-center")

_NON_BODY_TEXT = frozenset({"新楓之谷：經典版官方網站", "新楓之谷：經典版", "MapleStory Classic Official Website"})
_HTML_CONTENT_SELECTORS = (
    ".bulletin-detail__content",
    ".bulletin-content",
    ".announcement-content",
    ".content-detail",
    ".news-content",
    ".NewsPageContent",
)
_IMAGE_NOISE_MARKERS = ("spacer", "tracking", "pixel", "transparent", "blank", "logo", "icon", "button", "btn", "top", "download")
_BLOCK_TAGS = frozenset({"p", "div", "li", "ul", "ol", "table", "tr", "section", "article", "h2", "h3", "h4", "td", "th"})
_TEMPLATE_GARBAGE_SIGNATURES = (
    "doctype",
    "xhtml 1.0 transitional",
    "w3c//dtd",
    "start search bar",
    "end search bar",
    "start google ad",
    "end google ad",
    "begin: pagination",
    "end: pagination",
    "comscore",
    "<body",
    "<html",
)
_WRAPPED_MARKDOWN_LINK_RE = re.compile(
    r"(?m)^[ \t]*[【\[][ \t]*(?:\n[ \t]*)?"
    r"(?P<link>\[[^\]\n]+\]\(https?://[^\s)]+\))[ \t]*(?:\n[ \t]*)?"
    r"[】\]][ \t]*$"
)
_TABLE_CONTINUATION_TOKEN = "\uf000"
_TABLE_COLUMN_NAMES = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十")
_SANCTION_TITLE_MARKER = "遊戲異常行為制裁公告"
_SANCTION_BODY_MARKER = "以下帳號因"
_SANCTION_TABLE_HEADERS = frozenset({"角色名稱", "制裁結果"})
_OFFICIAL_EXTERNAL_CONTENT_SELECTORS = {
    (
        "maplestoryclassic-event.beanfun.com",
        "/accountbind/index",
    ): (
        ("📌 活動說明", ".explain-article"),
        ("⚠️ 注意事項", ".notify-article"),
    ),
}
_GAMA_SHORT_LINK_HOST = "gama.cc"
_GAMA_EVENT_HOSTS = frozenset(
    {
        "maplestory-gama-event.beanfun.com",
        "bfgame-gama-event.beanfun.com",
    }
)
_GAMA_EVENT_PATH = "/index"


class AnnouncementDetailError(RuntimeError):
    """Raised when an announcement body cannot be obtained."""


class ExternalAnnouncementWithoutBodyError(AnnouncementDetailError):
    """Raised when an official external landing page has no inline body."""


@dataclass(frozen=True)
class TextBlock:
    text: str


@dataclass(frozen=True)
class ImageBlock:
    url: str


AnnouncementContentBlock = TextBlock | ImageBlock


@dataclass(frozen=True)
class AnnouncementDetail:
    """Ordered official content. Legacy projections are retained for callers."""

    plain_text: str
    links: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    blocks: tuple[AnnouncementContentBlock, ...] = ()

    def __post_init__(self) -> None:
        if not self.blocks:
            blocks: list[AnnouncementContentBlock] = []
            if self.plain_text:
                blocks.append(TextBlock(self.plain_text))
            blocks.extend(ImageBlock(url) for url in self.images)
            object.__setattr__(self, "blocks", tuple(blocks))


def _clean_text(value: str) -> str:
    text = value.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?<=\d)[ \t]+~[ \t]+(?=\d)", " ～ ", text)
    text = re.sub(r"(?<=\d)~(?=\d)", "～", text)
    text = re.sub(r"(?<=[\u3400-\u9fff])~(?=\s*(?:\n|$))", "～", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = _WRAPPED_MARKDOWN_LINK_RE.sub(r"\g<link>", text)
    text = re.sub(r"\n{3,}", "\n\n", text).replace(_TABLE_CONTINUATION_TOKEN, "  ")
    return text.strip()


def _absolute_http_url(value: object, base_url: str) -> str | None:
    raw = str(value or "").strip()
    if not raw or raw.startswith("data:"):
        return None
    resolved = urljoin(base_url, raw)
    parsed = urlsplit(resolved)
    return resolved if parsed.scheme in {"http", "https"} and parsed.netloc else None


def _is_tiny_dimension(value: object) -> bool:
    match = re.search(r"\d+", str(value or ""))
    return bool(match and int(match.group()) <= 1)


def _is_content_image(image: Tag, url: str) -> bool:
    if _is_tiny_dimension(image.get("width")) or _is_tiny_dimension(image.get("height")):
        return False
    metadata = " ".join([url, str(image.get("alt") or ""), str(image.get("title") or ""), " ".join(image.get("class") or ()), str(image.get("id") or "")]).casefold()
    return not any(marker in metadata for marker in _IMAGE_NOISE_MARKERS)


def _direct_table_cells(row: Tag) -> list[Tag]:
    return [cell for cell in row.find_all(("th", "td"), recursive=False)]


def _cell_background(cell: Tag) -> str | None:
    """Return an explicitly configured cell background used by visual headers."""
    bgcolor = str(cell.get("bgcolor") or "").strip().casefold()
    if bgcolor:
        return bgcolor

    style = str(cell.get("style") or "")
    match = re.search(
        r"(?:^|;)\s*background(?:-color)?\s*:\s*([^;]+)",
        style,
        flags=re.IGNORECASE,
    )
    return match.group(1).strip().casefold() if match else None


def _has_visual_header_row(rows: list[tuple[list[Tag], list[str]]]) -> bool:
    """Recognize API tables whose header semantics exist only in cell styling."""
    if len(rows) < 2:
        return False

    first_cells, first_values = rows[0]
    if len(first_cells) < 2 or not all(first_values):
        return False

    header_backgrounds = [_cell_background(cell) for cell in first_cells]
    if not header_backgrounds[0] or len(set(header_backgrounds)) != 1:
        return False

    header_background = header_backgrounds[0]
    return any(
        len(cells) == len(first_cells)
        and any(_cell_background(cell) != header_background for cell in cells)
        for cells, _ in rows[1:]
    )


def _is_sanction_announcement(title: str, html: str) -> bool:
    if _SANCTION_TITLE_MARKER not in title:
        return False
    body_text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    return _SANCTION_BODY_MARKER in re.sub(r"\s+", "", body_text)


def _is_sanction_list_table(table: Tag) -> bool:
    first_row = next(
        (
            row
            for row in table.find_all("tr")
            if row.find_parent("table") is table
        ),
        None,
    )
    if first_row is None:
        return False
    headers = {
        re.sub(r"\s+", "", cell.get_text(" ", strip=True))
        for cell in _direct_table_cells(first_row)
    }
    return (
        _SANCTION_TABLE_HEADERS.issubset(headers)
        or headers == {"角色名稱"}
    )


def _complex_table_shape(table: Tag) -> tuple[int, int] | None:
    """Identify multi-axis merged tables that cannot be read reliably in Discord."""
    rows = [
        row for row in table.find_all("tr") if row.find_parent("table") is table
    ]
    cells = [_direct_table_cells(row) for row in rows]
    has_rowspan = any(
        int(str(cell.get("rowspan") or "1")) > 1
        for row_cells in cells
        for cell in row_cells
        if str(cell.get("rowspan") or "1").isdigit()
    )
    has_colspan = any(
        int(str(cell.get("colspan") or "1")) > 1
        for row_cells in cells
        for cell in row_cells
        if str(cell.get("colspan") or "1").isdigit()
    )
    logical_columns = max(
        (
            sum(
                int(str(cell.get("colspan") or "1"))
                if str(cell.get("colspan") or "1").isdigit()
                else 1
                for cell in row_cells
            )
            for row_cells in cells
        ),
        default=0,
    )
    if has_rowspan and has_colspan and logical_columns >= 5:
        return len(rows), logical_columns
    return None


def _format_table(table: Tag, render_cell: Callable[[Tag], str]) -> str:
    """Render table rows as searchable, mobile-friendly text without losing columns."""
    row_tags = [
        row for row in table.find_all("tr") if row.find_parent("table") is table
    ]
    rows: list[tuple[list[Tag], list[str]]] = []
    for row in row_tags:
        cells = _direct_table_cells(row)
        values = [_clean_text(render_cell(cell)) for cell in cells]
        if cells and any(values):
            rows.append((cells, values))
    if not rows:
        return ""

    first_cells, first_values = rows[0]
    nonempty_first_cells = [
        cell for cell, value in zip(first_cells, first_values, strict=True) if value
    ]
    has_header = (
        any(cell.name == "th" for cell in first_cells)
        or any(cell.find_parent("thead") is not None for cell in first_cells)
        or _has_visual_header_row(rows)
        or (
            len(rows) > 1
            and bool(nonempty_first_cells)
            and all(
                cell.find(("strong", "b")) is not None
                for cell in nonempty_first_cells
            )
        )
    )
    headers = first_values if has_header else [
        f"欄位{_TABLE_COLUMN_NAMES[index]}"
        if index < len(_TABLE_COLUMN_NAMES)
        else f"欄位{index + 1}"
        for index in range(max(len(values) for _, values in rows))
    ]
    data_rows = (
        [values for _, values in rows[1:]]
        if has_header
        else [values for _, values in rows]
    )

    normalized_headers = [re.sub(r"\s+", "", header) for header in headers]
    reward_columns = {
        name: normalized_headers.index(name)
        for name in ("道具名稱", "數量", "期限")
        if name in normalized_headers
    }
    if len(reward_columns) == 3:
        reward_lines: list[str] = []
        for values in data_rows:
            try:
                item_name = values[reward_columns["道具名稱"]]
                quantity = values[reward_columns["數量"]]
                duration = values[reward_columns["期限"]]
            except IndexError:
                continue
            if not any((item_name, quantity, duration)):
                continue
            item_name = re.sub(r"\(([^()\n]+)\)", r"（\1）", item_name)
            quantity = quantity if quantity.startswith("×") else f"×{quantity}"
            reward_lines.append(f"• {item_name} {quantity}｜{duration}")
        if reward_lines:
            return "🎁 道具獎勵\n\n" + "\n".join(reward_lines)

    generic_rows: list[str] = []
    for values in data_rows:
        fields = [
            (headers[index], value)
            for index, value in enumerate(values)
            if index < len(headers) and value
        ]
        if not fields:
            continue
        first_header, first_value = fields[0]
        row_lines = [f"• {first_header}：{first_value}"]
        row_lines.extend(
            f"{_TABLE_CONTINUATION_TOKEN}{header}：{value}"
            for header, value in fields[1:]
        )
        generic_rows.append("\n".join(row_lines))
    return "\n".join(generic_rows)


def _detail_from_html(
    value: str,
    *,
    base_url: str,
    omit_sanction_list: bool = False,
) -> AnnouncementDetail:
    """Walk DOM nodes in order, flushing text whenever a valid image is reached."""
    soup = BeautifulSoup(value, "html.parser")
    text_parts: list[str] = []
    blocks: list[AnnouncementContentBlock] = []
    links: list[str] = []
    seen_links: set[str] = set()
    seen_images: set[str] = set()

    def flush_text() -> None:
        text = _clean_text("".join(text_parts))
        text_parts.clear()
        if text:
            blocks.append(TextBlock(text))

    def render_table_cell(cell: Tag) -> str:
        parts: list[str] = []

        def render(node: object) -> None:
            if isinstance(node, NavigableString):
                parts.append(str(node))
                return
            if not isinstance(node, Tag) or node.name == "img":
                return
            if node.name == "a":
                label = node.get_text(" ", strip=True)
                href = _absolute_http_url(node.get("href"), base_url)
                if href and href not in seen_links:
                    seen_links.add(href)
                    links.append(href)
                    parts.append(f"[{label or href}]({href})")
                else:
                    parts.append(label)
                return
            if node.name == "br":
                parts.append("\n")
                return
            for child in node.children:
                render(child)

        render(cell)
        return "".join(parts)

    def visit(node: object) -> None:
        if isinstance(node, NavigableString):
            text_parts.append(str(node))
            return
        if not isinstance(node, Tag):
            return
        if node.name == "table":
            complex_shape = _complex_table_shape(node)
            if complex_shape is not None:
                row_count, column_count = complex_shape
                LOGGER.info(
                    "Complex merged table omitted: rows=%d columns=%d",
                    row_count,
                    column_count,
                )
                return
            if omit_sanction_list and _is_sanction_list_table(node):
                row_count = max(len(node.find_all("tr")) - 1, 0)
                LOGGER.info("Sanction list table omitted: rows=%d", row_count)
                return
            table_text = _format_table(node, render_table_cell)
            if table_text:
                if text_parts and not text_parts[-1].endswith("\n"):
                    text_parts.append("\n")
                text_parts.extend((table_text, "\n"))
            return
        if node.name == "img":
            image_url = _absolute_http_url(node.get("src"), base_url)
            if image_url and image_url not in seen_images and _is_content_image(node, image_url):
                flush_text()
                seen_images.add(image_url)
                blocks.append(ImageBlock(image_url))
            return
        if node.name == "a":
            if node.find("img") is not None:
                for child in node.children:
                    visit(child)
                return
            label = node.get_text(" ", strip=True)
            href = _absolute_http_url(node.get("href"), base_url)
            if href and href not in seen_links:
                seen_links.add(href)
                links.append(href)
                text_parts.append(f"[{label or href}]({href})")
            else:
                text_parts.append(label)
            text_parts.append("\n")
            return
        if node.name == "br":
            text_parts.append("\n")
            return
        is_block = node.name in _BLOCK_TAGS
        if is_block and text_parts and not text_parts[-1].endswith("\n"):
            text_parts.append("\n")
        for child in node.children:
            visit(child)
        if is_block and text_parts and not text_parts[-1].endswith("\n"):
            text_parts.append("\n")

    for child in soup.contents:
        visit(child)
    flush_text()
    expected_images = {
        image_url
        for image in soup.find_all("img")
        if image.find_parent("table") is None
        and (image_url := _absolute_http_url(image.get("src"), base_url))
        and _is_content_image(image, image_url)
    }
    missing_images = expected_images - seen_images
    if missing_images:
        raise AnnouncementDetailError(
            "Official announcement content images were not preserved"
        )
    plain_text = "\n".join(
        block.text for block in blocks if isinstance(block, TextBlock)
    ).strip()
    if len(plain_text) > MAX_PLAIN_TEXT_LENGTH:
        raise AnnouncementDetailError(
            "Official announcement content exceeds the safe parser limit "
            f"of {MAX_PLAIN_TEXT_LENGTH} characters"
        )
    images = tuple(block.url for block in blocks if isinstance(block, ImageBlock))
    return AnnouncementDetail(plain_text=plain_text, links=tuple(links), images=images, blocks=tuple(blocks))


def _html_to_text(value: str, *, base_url: str = "https://maplestoryclassic.beanfun.com/") -> str:
    return _detail_from_html(value, base_url=base_url).plain_text


def template_garbage_markers(value: str) -> tuple[str, ...]:
    """Return strong full-page template signatures found in announcement text."""
    normalized = value.casefold()
    return tuple(
        signature
        for signature in _TEMPLATE_GARBAGE_SIGNATURES
        if signature in normalized
    )


def is_template_garbage(value: str) -> bool:
    """Require multiple strong signatures so ordinary announcement wording is safe."""
    return len(template_garbage_markers(value)) >= 2


def _usable_detail(detail: AnnouncementDetail) -> AnnouncementDetail | None:
    if (
        not detail.blocks
        or (detail.plain_text in _NON_BODY_TEXT and not detail.images)
        or is_template_garbage(detail.plain_text)
    ):
        return None
    return detail


def _content_kind(value: str) -> str:
    soup = BeautifulSoup(value, "html.parser")
    if soup.find(("html", "body")) is not None or re.search(
        r"<!doctype\s+html", value, flags=re.IGNORECASE
    ):
        return "full HTML page"
    if soup.find() is not None:
        return "HTML fragment"
    return "plain text"


def _parse_content_value(
    value: str,
    *,
    base_url: str,
    announcement_title: str = "",
) -> tuple[AnnouncementDetail | None, str, str]:
    kind = _content_kind(value)
    if kind == "full HTML page":
        detail, selector = _html_detail(
            value,
            base_url=base_url,
            announcement_title=announcement_title,
        )
        return detail, kind, selector
    if is_template_garbage(value):
        return None, kind, "rejected-template"
    detail = _usable_detail(
        _detail_from_html(
            value,
            base_url=base_url,
            omit_sanction_list=_is_sanction_announcement(
                announcement_title, value
            ),
        )
    )
    selector = "fragment-root" if kind == "HTML fragment" else "plain-text-root"
    return detail, kind, selector


def _json_detail_with_source(
    payload: Any,
    *,
    base_url: str,
    announcement_title: str = "",
) -> tuple[AnnouncementDetail, str, int, str, str] | None:
    if not isinstance(payload, dict) or payload.get("code") not in (None, 1, "1"):
        return None
    candidates: list[tuple[str, dict[str, Any]]] = [("root", payload)]
    data = payload.get("data")
    if isinstance(data, dict):
        candidates.append(("data", data))
        dataset = data.get("myDataSet")
        if isinstance(dataset, dict):
            candidates.append(("data.myDataSet", dataset))
            table = dataset.get("table")
            if isinstance(table, dict):
                candidates.append(("data.myDataSet.table", table))
        for key in ("bulletin", "detail", "result"):
            nested = data.get(key)
            if isinstance(nested, dict):
                candidates.append((f"data.{key}", nested))
    for candidate_path, candidate in candidates:
        for key in ("content", "contentHtml", "html", "body", "bulletinContent"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                detail, kind, selector = _parse_content_value(
                    value,
                    base_url=base_url,
                    announcement_title=announcement_title,
                )
                if detail:
                    return (
                        detail,
                        f"{candidate_path}.{key}",
                        len(value),
                        kind,
                        selector,
                    )
    return None


def _json_detail(
    payload: Any,
    *,
    base_url: str,
    announcement_title: str = "",
) -> AnnouncementDetail | None:
    result = _json_detail_with_source(
        payload,
        base_url=base_url,
        announcement_title=announcement_title,
    )
    return result[0] if result else None


def _legacy_news_parameters(url: str) -> tuple[str, str] | None:
    parsed = urlsplit(url)
    if parsed.path.casefold() != "/news/content.aspx":
        return None
    # Gamania's current news site uses the same legacy API parameters.
    if (parsed.hostname or "").casefold() != "tw.beanfun.com" and (
        parsed.scheme, parsed.netloc.casefold()
    ) != ("https", "tw.games.gamania.com"):
        return None
    query = parse_qs(parsed.query)
    news_id = (query.get("news_id") or [""])[0].strip()
    service_id = (query.get("service_id") or ["0"])[0].strip()
    if not news_id.isdigit() or not service_id.isdigit():
        return None
    return news_id, service_id


def _event_ad_parameters(url: str) -> str | None:
    parsed = urlsplit(url)
    if (
        (parsed.hostname or "").casefold()
        != "maplestoryclassic-event.beanfun.com"
        or parsed.path.rstrip("/").casefold() != "/eventad/eventad"
    ):
        return None
    query = {
        key.casefold(): values for key, values in parse_qs(parsed.query).items()
    }
    event_ad_id = (query.get("eventadid") or [""])[0].strip()
    return event_ad_id if event_ad_id.isdecimal() else None


def _event_ad_heading_is_redundant(value: str, announcement_title: str) -> bool:
    heading = re.sub(
        r"\s+",
        "",
        BeautifulSoup(value, "html.parser").get_text(" ", strip=True),
    )
    title = re.sub(r"\s+", "", announcement_title)
    return not heading or heading in title


def _event_ad_json_detail(
    payload: Any,
    *,
    base_url: str,
    announcement_title: str,
) -> tuple[AnnouncementDetail | None, int]:
    """Parse the data used by the official Vue EventAd page in display order."""
    if not isinstance(payload, dict) or payload.get("code") not in (1, "1"):
        return None, 0
    data = payload.get("data")
    if not isinstance(data, dict):
        return None, 0

    fragments: list[str] = []
    raw_length = 0

    links = data.get("links")
    if isinstance(links, list):
        for item in links:
            if not isinstance(item, dict):
                continue
            link_url = _absolute_http_url(item.get("linkUrl"), base_url)
            if not link_url:
                continue
            link_name = str(item.get("linkName") or link_url).strip()
            fragments.append(
                f'<p><a href="{escape(link_url, quote=True)}">'
                f"{escape(link_name)}</a></p>"
            )
            raw_length += len(link_name) + len(link_url)

    events = data.get("event")
    if isinstance(events, list):
        for item in events:
            if not isinstance(item, dict):
                continue
            main_title = str(item.get("mainTitle") or "").strip()
            if main_title and not _event_ad_heading_is_redundant(
                main_title, announcement_title
            ):
                fragments.append(f"<h2>{escape(main_title)}</h2>")
                raw_length += len(main_title)

            start_date = str(item.get("startDate") or "").strip()
            end_date = str(item.get("endDate") or "").strip()
            if start_date.startswith("1900-01-01"):
                start_date = ""
            if end_date.startswith("2100-12-31"):
                end_date = ""
            if start_date or end_date:
                date_text = " ～ ".join(
                    value.replace("T", " ")[:16]
                    for value in (start_date, end_date)
                    if value
                )
                fragments.append(f"<p>活動時間：{escape(date_text)}</p>")
                raw_length += len(date_text)

            main_pic = _absolute_http_url(item.get("mainPic"), base_url)
            if main_pic and not urlsplit(main_pic).path.endswith("/"):
                fragments.append(
                    f'<img src="{escape(main_pic, quote=True)}">'
                )
                raw_length += len(main_pic)

    topics = data.get("topics")
    if isinstance(topics, list):
        for item in topics:
            if not isinstance(item, dict):
                continue
            topic_name = str(item.get("topicName") or "").strip()
            if topic_name and not _event_ad_heading_is_redundant(
                topic_name, announcement_title
            ):
                topic_heading = BeautifulSoup(
                    topic_name, "html.parser"
                ).get_text(" ", strip=True)
                fragments.append(f"<h2>{escape(topic_heading)}</h2>")
                raw_length += len(topic_name)

            topic_content = item.get("topicContent")
            if not isinstance(topic_content, str) or not topic_content.strip():
                continue
            topic_soup = BeautifulSoup(topic_content, "html.parser")
            for tag in topic_soup(
                [
                    "script",
                    "style",
                    "noscript",
                    "nav",
                    "header",
                    "footer",
                    "aside",
                    "form",
                ]
            ):
                tag.decompose()
            fragments.append(str(topic_soup))
            raw_length += len(topic_content)

    if not fragments:
        return None, raw_length
    combined_html = "".join(fragments)
    detail = _usable_detail(
        _detail_from_html(
            combined_html,
            base_url=base_url,
            omit_sanction_list=_is_sanction_announcement(
                announcement_title, combined_html
            ),
        )
    )
    return detail, raw_length


def _is_official_external_landing_page(url: str) -> bool:
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").casefold()
    return (
        parsed.scheme.casefold() == "https"
        and (
            hostname == _GAMA_SHORT_LINK_HOST
            or (
                hostname.endswith(".beanfun.com")
                and hostname
                not in {"maplestoryclassic.beanfun.com", "tw.beanfun.com"}
            )
        )
    )


def _detail_api_confirms_empty_inline_content(payload: Any) -> bool:
    if not isinstance(payload, dict) or payload.get("code") not in (None, 1, "1"):
        return False
    data = payload.get("data")
    dataset = data.get("myDataSet") if isinstance(data, dict) else None
    table = dataset.get("table") if isinstance(dataset, dict) else None
    if not isinstance(table, dict) or "content" not in table:
        return False
    content = table.get("content")
    return content is None or (isinstance(content, str) and not content.strip())


def _official_promo_preview(html: str, *, page_url: str) -> AnnouncementDetail | None:
    """Render only the verified hero on official image-based Classic promo pages."""
    page = urlsplit(page_url)
    if (
        page.scheme != "https"
        or page.netloc.casefold() != "tw.hicdn.beanfun.com"
        or not re.fullmatch(
            r"/beanfun/promo/maplestoryclassic/[0-9]{8}[A-Za-z]*/index\.html",
            page.path,
        )
        or page.query
        or page.fragment
    ):
        return None
    hero = BeautifulSoup(html, "html.parser").select_one(
        "main.page-swiper section#sec1 picture.sec1_slogan > img[src]"
    )
    if not hero:
        return None
    # The confirmed template stores its artwork under this promo's images directory.
    src = str(hero["src"]).strip()
    if not re.fullmatch(
        r"(?:\./)?images/[\w-]+\.(?:png|jpe?g|webp)",
        src,
        re.ASCII | re.IGNORECASE,
    ):
        return None
    image_url = urljoin(page_url, src)
    if not _is_content_image(hero, image_url):
        return None
    return AnnouncementDetail(
        plain_text=f"[查看官方活動頁]({page_url})",
        links=(page_url,),
        images=(image_url,),
    )


def _gama_event_sequence(url: str) -> str | None:
    parsed = urlsplit(url)
    if (
        parsed.scheme.casefold() != "https"
        or (parsed.hostname or "").casefold() not in _GAMA_EVENT_HOSTS
        or (parsed.path.rstrip("/").casefold() or "/") != _GAMA_EVENT_PATH
    ):
        return None

    query = parse_qs(parsed.query)
    token = next(
        (
            values[0].strip()
            for key, values in query.items()
            if key.casefold() == "url" and values and values[0].strip()
        ),
        "",
    )
    match = re.search(r"\.(\d+)$", token)
    return match.group(1) if match else None


def _gama_short_link_destination(html: str, *, base_url: str) -> str | None:
    """Resolve gama.cc only to an allowlisted event-builder destination."""
    parsed_base = urlsplit(base_url)
    if (
        parsed_base.scheme.casefold() != "https"
        or (parsed_base.hostname or "").casefold() != _GAMA_SHORT_LINK_HOST
        or not isinstance(html, str)
        or not html.strip()
    ):
        return None

    soup = BeautifulSoup(html, "html.parser")
    target = soup.select_one("#original-redirect-url-input[value]")
    candidate = str(target.get("value") or "").strip() if target else ""
    if not candidate or _gama_event_sequence(candidate) is None:
        return None
    return candidate


def _gama_event_fragments(
    components: list[Any],
    *,
    base_url: str,
    include_background: bool = True,
) -> list[str]:
    """Keep supported content in source order, including nested GArea content."""
    fragments: list[str] = []
    for component in components:
        if not isinstance(component, dict):
            continue
        content = component.get("content")
        if not isinstance(content, dict):
            continue
        component_name = component.get("component")
        if component_name == "GBg" and include_background:
            image_url = _absolute_http_url(
                content.get("pc") or content.get("mobile"), base_url
            )
            if image_url:
                fragments.append(f'<img src="{escape(image_url, quote=True)}">')
        elif component_name == "GText":
            text = content.get("text")
            if isinstance(text, str) and text.strip():
                fragments.append(text)

        sub_content = content.get("subContent")
        if component_name == "GArea" and isinstance(sub_content, list):
            fragments.extend(
                _gama_event_fragments(
                    sub_content,
                    base_url=base_url,
                    include_background=False,
                )
            )
    return fragments


def _gama_event_landing_page_detail(
    html: str,
    *,
    base_url: str,
) -> tuple[AnnouncementDetail | None, str]:
    """Parse the official event builder's embedded JSON, never its empty SPA body."""
    event_sequence = _gama_event_sequence(base_url)
    if event_sequence is None or not isinstance(html, str) or not html.strip():
        return None, "external-gama-event-invalid"

    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script"):
        source = script.string or script.get_text()
        match = re.fullmatch(
            r"\s*var\s+json\s*=\s*(\{.*\})\s*;\s*",
            source,
            flags=re.DOTALL,
        )
        if not match:
            continue
        try:
            payload = json.loads(match.group(1))
            if not isinstance(payload, dict):
                return None, "external-gama-event-invalid-json"
            data = payload.get("data")
            if (
                payload.get("code") not in (1, "1")
                or not isinstance(data, dict)
                or str(data.get("eventSeq")) != event_sequence
            ):
                return None, "external-gama-event-mismatch"
            raw_components = data.get("detail")
            components = (
                json.loads(raw_components)
                if isinstance(raw_components, str)
                else raw_components
            )
        except (TypeError, ValueError):
            return None, "external-gama-event-invalid-json"
        if not isinstance(components, list):
            return None, "external-gama-event-invalid-components"

        fragments = _gama_event_fragments(components, base_url=base_url)

        if not fragments:
            return None, "external-gama-event-empty"
        detail = _usable_detail(
            _detail_from_html("".join(fragments), base_url=base_url)
        )
        return detail, "external:gama-event-json"

    return None, "external-gama-event-json-not-found"


def _official_external_landing_page_detail(
    html: str,
    *,
    base_url: str,
) -> tuple[AnnouncementDetail | None, str]:
    if _gama_event_sequence(base_url) is not None:
        return _gama_event_landing_page_detail(html, base_url=base_url)

    parsed_url = urlsplit(base_url)
    key = (
        (parsed_url.hostname or "").casefold(),
        parsed_url.path.rstrip("/").casefold() or "/",
    )
    selectors = _OFFICIAL_EXTERNAL_CONTENT_SELECTORS.get(key)
    if not selectors or not isinstance(html, str) or not html.strip():
        return None, "external-not-allowed"

    soup = BeautifulSoup(html, "html.parser")
    fragments: list[str] = []
    used_selectors: list[str] = []
    for heading, selector in selectors:
        container = soup.select_one(selector)
        if container is None:
            return None, f"external-missing:{selector}"
        for tag in container(["script", "style", "noscript", "form"]):
            tag.decompose()
        fragments.append(f"<section><h2>{heading}</h2>{container}</section>")
        used_selectors.append(selector)

    detail = _usable_detail(
        _detail_from_html("".join(fragments), base_url=base_url)
    )
    return detail, "external:" + "+".join(used_selectors)


def _legacy_json_detail(
    payload: Any,
    *,
    base_url: str,
    announcement_title: str = "",
) -> AnnouncementDetail | None:
    if not isinstance(payload, dict) or payload.get("ResultCode") not in (1, "1"):
        return None
    result_data = payload.get("ResultData")
    if not isinstance(result_data, dict):
        return None
    contents = result_data.get("Contents")
    if not isinstance(contents, str) or not contents.strip():
        return None
    detail, _, _ = _parse_content_value(
        contents,
        base_url=base_url,
        announcement_title=announcement_title,
    )
    return detail


def _html_detail(
    html: str,
    *,
    base_url: str,
    announcement_title: str = "",
) -> tuple[AnnouncementDetail | None, str]:
    if not isinstance(html, str) or not html.strip():
        return None, "document"
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["head", "title", "script", "style", "nav", "header", "footer", "noscript", "aside", "form"]):
        tag.decompose()
    for tag in soup.select(".breadcrumb, .page-title, .bulletin-list, .announcement-list, .related-news"):
        tag.decompose()
    for selector in _HTML_CONTENT_SELECTORS:
        container = soup.select_one(selector)
        if container is None:
            continue
        for heading in container.select("h1"):
            heading.decompose()
        container_html = str(container)
        detail = _usable_detail(
            _detail_from_html(
                container_html,
                base_url=base_url,
                omit_sanction_list=_is_sanction_announcement(
                    announcement_title, container_html
                ),
            )
        )
        if detail:
            return detail, selector
    if is_template_garbage(html):
        return None, "rejected-template"
    return None, "not-found"


def fetch_announcement_detail(announcement: Announcement, *, timeout: float, user_agent: str, session: requests.Session | None = None) -> AnnouncementDetail:
    """Fetch Detail API first, then fall back to the public announcement page."""
    client = session or requests.Session()
    owns_session = session is None
    headers = {"User-Agent": user_agent, "Accept": "application/json, text/html;q=0.9"}
    detail_url = f"{DETAIL_API_URL}?pbid={announcement.announcement_id}"
    external_inline_content_absent = False
    try:
        LOGGER.info("Announcement ID=%s", announcement.announcement_id)
        LOGGER.info("Detail API URL=%s", detail_url)
        try:
            response = client.post(DETAIL_API_URL, params={"pbid": announcement.announcement_id}, headers=headers, timeout=timeout)
            LOGGER.info("Detail API HTTP Status Code=%s", getattr(response, "status_code", "unknown"))
            response.raise_for_status()
            payload = response.json()
            result = _json_detail_with_source(
                payload,
                base_url=announcement.url,
                announcement_title=announcement.title,
            )
            if result:
                detail, field_path, raw_length, content_kind, selector = result
                LOGGER.info("Detail API Content Field=%s", field_path)
                LOGGER.info("Detail API Content Type=%s", content_kind)
                LOGGER.info("Detail API Content Length=%d", raw_length)
                LOGGER.info("Detail API Parsed Text Length=%d", len(detail.plain_text))
                LOGGER.info("Detail API success")
                LOGGER.info("HTML Fallback=False")
                LOGGER.info("HTML selector=%s", selector)
                LOGGER.info("HTML extracted length=%d", len(detail.plain_text))
                LOGGER.info("Final sent content length=%d", len(detail.plain_text))
                return detail
            LOGGER.info("Detail API Content Length=0")
            if (
                _detail_api_confirms_empty_inline_content(payload)
                and _is_official_external_landing_page(announcement.url)
            ):
                external_inline_content_absent = True
                LOGGER.info(
                    "Official external-link announcement has no inline content: "
                    "ID=%s host=%s",
                    announcement.announcement_id,
                    urlsplit(announcement.url).hostname,
                )
        except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
            LOGGER.info("Detail API unavailable: %s", type(exc).__name__)

        legacy_parameters = _legacy_news_parameters(announcement.url)
        if legacy_parameters is not None:
            news_id, service_id = legacy_parameters
            try:
                LOGGER.info(
                    "Legacy Detail API URL=%s Announcement ID=%s News ID=%s",
                    LEGACY_NEWS_API_URL,
                    announcement.announcement_id,
                    news_id,
                )
                response = client.post(
                    LEGACY_NEWS_API_URL,
                    data={"NewsID": news_id, "ServiceDataID": service_id},
                    headers=headers,
                    timeout=timeout,
                )
                LOGGER.info(
                    "Legacy Detail API HTTP Status Code=%s",
                    getattr(response, "status_code", "unknown"),
                )
                response.raise_for_status()
                detail = _legacy_json_detail(
                    response.json(),
                    base_url=announcement.url,
                    announcement_title=announcement.title,
                )
                LOGGER.info(
                    "Legacy Detail API Content Length=%d",
                    len(detail.plain_text if detail else ""),
                )
                if detail:
                    LOGGER.info("Legacy Detail API success")
                    LOGGER.info("HTML Fallback=False")
                    LOGGER.info("Final sent content length=%d", len(detail.plain_text))
                    return detail
            except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
                LOGGER.info("Legacy Detail API unavailable: %s", type(exc).__name__)

        event_ad_id = _event_ad_parameters(announcement.url)
        if event_ad_id is not None:
            try:
                LOGGER.info(
                    "EventAd Detail API URL=%s Announcement ID=%s EventAd ID=%s",
                    EVENT_AD_DETAIL_API_URL,
                    announcement.announcement_id,
                    event_ad_id,
                )
                response = client.get(
                    EVENT_AD_DETAIL_API_URL,
                    params={"EventADID": event_ad_id},
                    headers=headers,
                    timeout=timeout,
                )
                LOGGER.info(
                    "EventAd Detail API HTTP Status Code=%s",
                    getattr(response, "status_code", "unknown"),
                )
                response.raise_for_status()
                detail, raw_length = _event_ad_json_detail(
                    response.json(),
                    base_url=announcement.url,
                    announcement_title=announcement.title,
                )
                LOGGER.info("EventAd Detail API Content Length=%d", raw_length)
                if detail:
                    LOGGER.info("EventAd Detail API success")
                    LOGGER.info("HTML Fallback=False")
                    LOGGER.info("HTML selector=event-ad-json")
                    LOGGER.info(
                        "HTML extracted length=%d", len(detail.plain_text)
                    )
                    LOGGER.info(
                        "Final sent content length=%d", len(detail.plain_text)
                    )
                    return detail
            except (
                requests.RequestException,
                ValueError,
                TypeError,
                AttributeError,
            ) as exc:
                LOGGER.info(
                    "EventAd Detail API unavailable: %s", type(exc).__name__
                )

        LOGGER.info("HTML Fallback=True")
        response = client.get(announcement.url, headers=headers, timeout=timeout)
        response.raise_for_status()
        detail = None
        selector = "external-not-allowed"
        external_url = announcement.url
        if (urlsplit(announcement.url).hostname or "").casefold() == _GAMA_SHORT_LINK_HOST:
            destination = _gama_short_link_destination(
                response.text,
                base_url=announcement.url,
            )
            if destination:
                LOGGER.info(
                    "Official gama.cc destination: ID=%s host=%s",
                    announcement.announcement_id,
                    urlsplit(destination).hostname,
                )
                response = client.get(destination, headers=headers, timeout=timeout)
                response.raise_for_status()
                external_url = destination
            else:
                selector = "external-gama-short-link-invalid"
        if _gama_event_sequence(external_url) is not None:
            detail, selector = _official_external_landing_page_detail(
                response.text,
                base_url=external_url,
            )
        elif _is_official_external_landing_page(announcement.url):
            detail, selector = _official_external_landing_page_detail(
                response.text,
                base_url=external_url,
            )
        if not detail and (urlsplit(announcement.url).hostname or "").casefold() != _GAMA_SHORT_LINK_HOST:
            detail, selector = _html_detail(
                response.text,
                base_url=external_url,
                announcement_title=announcement.title,
            )
        if (
            not detail
            and external_inline_content_absent
            and getattr(response, "url", announcement.url) == announcement.url
        ):
            detail = _official_promo_preview(response.text, page_url=announcement.url)
            if detail:
                selector = "external:official-promo-hero"
        LOGGER.info("HTML selector=%s", selector)
        LOGGER.info("HTML extracted length=%d", len(detail.plain_text if detail else ""))
    except requests.RequestException as exc:
        LOGGER.warning(
            "Announcement detail parse failure: ID=%s title=%s reason=%s",
            announcement.announcement_id,
            announcement.title,
            type(exc).__name__,
        )
        raise AnnouncementDetailError("Unable to fetch official announcement content") from exc
    finally:
        if owns_session:
            client.close()
    if not detail:
        if (
            external_inline_content_absent
            and _is_official_external_landing_page(announcement.url)
        ):
            raise ExternalAnnouncementWithoutBodyError(
                "Official external-link announcement has no supported inline content"
            )
        if selector == "rejected-template":
            reason = "HTML fallback rejected suspected full-page website template"
        else:
            reason = (
                "official APIs returned no body and no approved HTML content "
                "container was found"
            )
        LOGGER.warning(
            "Announcement detail parse failure: ID=%s title=%s reason=%s",
            announcement.announcement_id,
            announcement.title,
            reason,
        )
        raise AnnouncementDetailError(reason)
    LOGGER.info("Final sent content length=%d", len(detail.plain_text))
    return detail
