from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass

import nh3

MAXIMUM_PAGE_BYTES = 2_000_000
MAXIMUM_LISTED_FILES = 300

AI_NOTICE = (
    "AI-generated picture. An AI model drew this page from the pull request text. It can be wrong or "
    "incomplete, and text in the pull request can mislead it. It does not replace a review of the diff."
)

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)

_HTML_TAGS = frozenset(
    {
        "a",
        "abbr",
        "article",
        "aside",
        "b",
        "blockquote",
        "br",
        "caption",
        "cite",
        "code",
        "col",
        "colgroup",
        "dd",
        "del",
        "details",
        "dfn",
        "div",
        "dl",
        "dt",
        "em",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "i",
        "img",
        "ins",
        "kbd",
        "li",
        "main",
        "mark",
        "ol",
        "p",
        "pre",
        "q",
        "s",
        "samp",
        "section",
        "small",
        "span",
        "strong",
        "style",
        "sub",
        "summary",
        "sup",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "time",
        "tr",
        "u",
        "ul",
        "var",
    }
)

_SVG_TAGS = frozenset(
    {
        "svg",
        "g",
        "defs",
        "symbol",
        "use",
        "title",
        "desc",
        "path",
        "rect",
        "circle",
        "ellipse",
        "line",
        "polyline",
        "polygon",
        "text",
        "tspan",
        "textPath",
        "marker",
        "linearGradient",
        "radialGradient",
        "stop",
        "clipPath",
        "mask",
        "pattern",
        "image",
        "filter",
        "feGaussianBlur",
        "feOffset",
        "feMerge",
        "feMergeNode",
        "feFlood",
        "feComposite",
        "feBlend",
        "feColorMatrix",
        "feDropShadow",
    }
)

_GLOBAL_ATTRIBUTES = frozenset(
    {"class", "id", "style", "title", "role", "dir", "lang", "hidden", "tabindex"}
)

_HTML_ATTRIBUTES: dict[str, frozenset[str]] = {
    "a": frozenset({"href"}),
    "img": frozenset({"src", "alt", "width", "height"}),
    "td": frozenset({"colspan", "rowspan", "align"}),
    "th": frozenset({"colspan", "rowspan", "align", "scope"}),
    "col": frozenset({"span", "width"}),
    "colgroup": frozenset({"span"}),
    "details": frozenset({"open"}),
    "time": frozenset({"datetime"}),
    "ol": frozenset({"start", "reversed"}),
}

_SVG_ATTRIBUTES = frozenset(
    {
        "viewBox",
        "preserveAspectRatio",
        "xmlns",
        "width",
        "height",
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "cx",
        "cy",
        "r",
        "rx",
        "ry",
        "d",
        "points",
        "pathLength",
        "fill",
        "fill-opacity",
        "fill-rule",
        "stroke",
        "stroke-width",
        "stroke-dasharray",
        "stroke-dashoffset",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-miterlimit",
        "stroke-opacity",
        "opacity",
        "transform",
        "font-family",
        "font-size",
        "font-weight",
        "font-style",
        "text-anchor",
        "dominant-baseline",
        "alignment-baseline",
        "letter-spacing",
        "word-spacing",
        "text-decoration",
        "dx",
        "dy",
        "rotate",
        "textLength",
        "lengthAdjust",
        "startOffset",
        "marker-start",
        "marker-mid",
        "marker-end",
        "markerWidth",
        "markerHeight",
        "markerUnits",
        "refX",
        "refY",
        "orient",
        "offset",
        "stop-color",
        "stop-opacity",
        "gradientUnits",
        "gradientTransform",
        "spreadMethod",
        "fx",
        "fy",
        "clip-path",
        "clipPathUnits",
        "clip-rule",
        "mask",
        "maskUnits",
        "maskContentUnits",
        "patternUnits",
        "patternContentUnits",
        "patternTransform",
        "href",
        "filter",
        "filterUnits",
        "primitiveUnits",
        "stdDeviation",
        "in",
        "in2",
        "result",
        "mode",
        "operator",
        "k1",
        "k2",
        "k3",
        "k4",
        "values",
        "type",
        "flood-color",
        "flood-opacity",
        "lighting-color",
        "display",
        "visibility",
        "overflow",
        "vector-effect",
        "paint-order",
        "shape-rendering",
        "text-rendering",
        "color",
        "cursor",
    }
)

_URL_ATTRIBUTES = frozenset({"href", "src"})
_LOCAL_REFERENCE = re.compile(r"^(?:#|data:image/(?:png|gif|jpeg|webp);base64,)", re.IGNORECASE)
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.DOTALL)
_CSS_IMPORT = re.compile(r"@import[^;]*;?", re.IGNORECASE)
_CSS_STRING_URL_FUNCTION = re.compile(
    r"(?:-webkit-)?(?:image-set|image|cross-fade|src)\(", re.IGNORECASE
)
_CSS_URL = re.compile(r"url\(([^)]*)\)?", re.IGNORECASE)
_STYLE_ELEMENT = re.compile(r"(<style\b[^>]*>)(.*?)(</style>)", re.IGNORECASE | re.DOTALL)
_STYLE_BREAKOUT = re.compile(r"</style", re.IGNORECASE)


@dataclass(frozen=True)
class ChangedFile:
    filename: str
    status: str
    additions: int
    deletions: int


class PageTooLarge(ValueError):
    pass


def _is_local_reference(value: str) -> bool:
    return bool(_LOCAL_REFERENCE.match(value.strip().strip("\"'")))


def keep_local_css(css: str) -> str:
    plain = _CSS_COMMENT.sub(" ", css.replace("\\", ""))
    without_imports = _CSS_IMPORT.sub("", plain)
    without_image_functions = _CSS_STRING_URL_FUNCTION.sub("none(", without_imports)
    return _CSS_URL.sub(
        lambda match: match.group(0) if _is_local_reference(match.group(1)) else "none",
        without_image_functions,
    )


def _attribute_filter(tag: str, attribute: str, value: str) -> str | None:
    if attribute in _URL_ATTRIBUTES:
        return value if _is_local_reference(value) else None
    return keep_local_css(value)


def _allowed_attributes() -> dict[str, set[str]]:
    attributes: dict[str, set[str]] = {"*": set(_GLOBAL_ATTRIBUTES)}
    for tag, names in _HTML_ATTRIBUTES.items():
        attributes[tag] = set(names)
    for tag in _SVG_TAGS:
        attributes.setdefault(tag, set()).update(_SVG_ATTRIBUTES)
    return attributes


def _scrub_style_elements(fragment: str) -> str:
    return _STYLE_ELEMENT.sub(
        lambda match: (
            match.group(1)
            + _STYLE_BREAKOUT.sub("", keep_local_css(match.group(2)))
            + match.group(3)
        ),
        fragment,
    )


def _ensure_size(text: str) -> str:
    if len(text.encode("utf-8")) > MAXIMUM_PAGE_BYTES:
        raise PageTooLarge(f"the page is larger than {MAXIMUM_PAGE_BYTES} bytes")
    return text


def sanitize_fragment(page: str) -> str:
    cleaned = nh3.clean(
        _ensure_size(page),
        tags=set(_HTML_TAGS | _SVG_TAGS),
        clean_content_tags={
            "script",
            "noscript",
            "template",
            "iframe",
            "object",
            "embed",
            "textarea",
            "select",
            "foreignObject",
            "math",
        },
        attributes=_allowed_attributes(),
        attribute_filter=_attribute_filter,
        url_schemes={"data"},
        strip_comments=True,
        link_rel=None,
    )
    return _scrub_style_elements(cleaned)


def _important(rules: Sequence[str]) -> str:
    return ";".join(f"{rule} !important" for rule in rules)


_PINNED_BOX = (
    "display:block",
    "visibility:visible",
    "opacity:1",
    "position:relative",
    "z-index:2147483647",
    "transform:none",
    "filter:none",
    "clip-path:none",
    "text-align:left",
)
_NOTICE_STYLE = _important(
    [
        *_PINNED_BOX,
        "margin:0 0 16px",
        "padding:12px 16px",
        "border:2px solid #b45309",
        "border-radius:6px",
        "background:#fffbeb",
        "color:#1f2937",
        "font:600 14px/1.5 system-ui,sans-serif",
    ]
)
_SOURCE_STYLE = _important(
    [
        *_PINNED_BOX,
        "margin:0 0 16px",
        "font:400 13px/1.6 ui-monospace,monospace",
        "color:#007a3d",
        "overflow-wrap:anywhere",
    ]
)
_FILES_STYLE = _important(
    [
        *_PINNED_BOX,
        "margin:24px 0 0",
        "padding:16px",
        "border:1px solid #d1d5db",
        "border-radius:6px",
        "background:#ffffff",
        "color:#1f2937",
        "font:400 13px/1.5 system-ui,sans-serif",
    ]
)
_CELL_STYLE = _important(
    ["padding:4px 8px", "border-bottom:1px solid #e5e7eb", "text-align:left", "color:#1f2937"]
)
_TEXT_STYLE = _important(["margin:0 0 8px", "color:#1f2937"])


def _cell(tag: str, text: str) -> str:
    return f'<{tag} style="{_CELL_STYLE}">{html.escape(text)}</{tag}>'


def _file_list(files: Sequence[ChangedFile], total_files: int) -> str:
    listed = list(files[:MAXIMUM_LISTED_FILES])
    added = sum(file.additions for file in files)
    removed = sum(file.deletions for file in files)
    rows = "".join(
        "<tr>"
        + "".join(
            _cell("td", text)
            for text in (file.filename, file.status, f"+{file.additions}", f"-{file.deletions}")
        )
        + "</tr>"
        for file in listed
    )
    unlisted = total_files - len(listed)
    summary = f"{total_files} files, +{added} -{removed}. The service wrote this list from GitHub data. The AI did not write it."
    return "".join(
        [
            f'<section data-pr-picture="files" style="{_FILES_STYLE}">',
            f'<h2 style="{_important(["margin:0 0 8px", "font:600 16px/1.4 system-ui,sans-serif", "color:#1f2937"])}">Changed files, from GitHub</h2>',
            f'<p style="{_TEXT_STYLE}">{html.escape(summary)}</p>',
            f'<table style="{_important(["display:table", "border-collapse:collapse", "width:100%"])}">',
            "<thead><tr>"
            + "".join(_cell("th", text) for text in ("File", "Status", "Added", "Removed"))
            + "</tr></thead>",
            f"<tbody>{rows}</tbody></table>",
            f'<p style="{_TEXT_STYLE}">{unlisted} more files are not in this list.</p>'
            if unlisted > 0
            else "",
            "</section>",
        ]
    )


def build_page(
    page: str, *, repository: str, number: int, files: Sequence[ChangedFile], total_files: int
) -> str:
    content = sanitize_fragment(page)
    url = f"https://github.com/{repository}/pull/{number}"
    document = "".join(
        [
            "<!doctype html><html><head>",
            '<meta charset="utf-8">',
            f'<meta http-equiv="Content-Security-Policy" content="{CONTENT_SECURITY_POLICY}">',
            '<meta name="robots" content="noindex, nofollow, noarchive">',
            f"<title>{html.escape(f'{repository}#{number}')}</title>",
            "</head><body>",
            f'<div role="note" data-pr-picture="notice" style="{_NOTICE_STYLE}">{html.escape(AI_NOTICE)}</div>',
            f'<p data-pr-picture="source" style="{_SOURCE_STYLE}">{html.escape(url)}</p>',
            content,
            _file_list(files, total_files),
            "</body></html>",
        ]
    )
    return _ensure_size(document)
