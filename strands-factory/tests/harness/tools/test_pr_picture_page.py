from __future__ import annotations

import re

import pytest

from strandly.tools.pr_picture_page import (
    AI_NOTICE,
    MAXIMUM_PAGE_BYTES,
    ChangedFile,
    PageTooLarge,
    build_page,
    keep_local_css,
    sanitize_fragment,
)

FILES = [ChangedFile("src/a.py", "modified", 3, 1), ChangedFile("README.md", "added", 10, 0)]


def _page(body: str) -> str:
    return build_page(
        f"<!doctype html><html><body>{body}</body></html>",
        repository="acme/tool",
        number=7,
        files=FILES,
        total_files=2,
    )


@pytest.mark.parametrize(
    ("attack", "forbidden"),
    [
        ("<script>alert(1)</script>", "alert(1)"),
        ('<img src="x" onerror="alert(1)">', "onerror"),
        ('<a href="javascript:alert(1)">x</a>', "javascript:"),
        (
            '<svg><foreignObject><iframe src="https://evil.example"></iframe></foreignObject></svg>',
            "evil.example",
        ),
        ('<svg><animate attributeName="href" to="javascript:alert(1)"/></svg>', "animate"),
        ('<svg><set attributeName="onmouseover" to="alert(1)"/></svg>', "<set"),
        ('<iframe src="https://evil.example"></iframe>', "iframe"),
        ('<form action="https://evil.example"><input name="q"></form>', "<form"),
        ('<link rel="stylesheet" href="https://evil.example/a.css">', "<link"),
        ('<meta http-equiv="refresh" content="0;url=https://evil.example">', "refresh"),
        ('<base href="https://evil.example/">', "<base"),
        ('<object data="https://evil.example/a.swf"></object>', "<object"),
        ('<div style="background:url(https://evil.example/a.png)">x</div>', "evil.example"),
        ("<style>@import url(https://evil.example/a.css); .a{color:red}</style>", "@import"),
        ("<style>.a{background:url('https://evil.example/b.png')}</style>", "evil.example"),
        (
            '<svg><rect fill="url(https://evil.example/#g)" width="1" height="1"/></svg>',
            "evil.example",
        ),
        ('<svg><use href="https://evil.example/s.svg#a"/></svg>', "evil.example"),
        ('<img src="https://evil.example/track.png">', "evil.example"),
        ("<math><mi>x</mi></math>", "<math"),
        ("<template><script>alert(1)</script></template>", "alert(1)"),
        ("<style></style><script>alert(1)</script>", "<script"),
        ("<p>a</p><!-- a comment with secrets -->", "secrets"),
        ('<div data-x="1">x</div>', "data-x"),
    ],
)
def test_removes_each_attack_when_the_page_is_built(attack: str, forbidden: str) -> None:
    assert forbidden not in _page(attack)


@pytest.mark.parametrize(
    "kept",
    [
        '<svg viewBox="0 0 100 50" preserveAspectRatio="xMidYMid meet">',
        '<linearGradient id="g" gradientUnits="userSpaceOnUse">',
        'fill="url(#g)"',
        'marker-end="url(#m)"',
        '<path d="M0,0 L6,3 L0,6 z">',
        '<a href="#figure-1">',
        'src="data:image/png;base64,iVBORw0KGgo="',
        "<style>.a > .b { fill: red }</style>",
        '<feGaussianBlur stdDeviation="2">',
    ],
)
def test_keeps_the_markup_a_picture_needs_when_the_page_is_built(kept: str) -> None:
    body = (
        "<style>.a > .b { fill: red }</style>"
        '<svg viewBox="0 0 100 50" preserveAspectRatio="xMidYMid meet"><defs>'
        '<linearGradient id="g" gradientUnits="userSpaceOnUse"><stop offset="0" stop-color="#fff"/></linearGradient>'
        '<filter id="f"><feGaussianBlur stdDeviation="2"/></filter>'
        '<marker id="m"><path d="M0,0 L6,3 L0,6 z"/></marker></defs>'
        '<rect fill="url(#g)" width="10" height="10"/><line x1="0" y1="0" x2="5" y2="5" marker-end="url(#m)"/></svg>'
        '<a href="#figure-1">Figure 1</a><img src="data:image/png;base64,iVBORw0KGgo=" alt="dot">'
    )

    assert kept in _page(body)


def test_puts_the_notice_first_and_the_github_file_list_last_when_the_page_is_built() -> None:
    page = _page("<h1>Change</h1>")

    assert page.startswith("<!doctype html><html><head>")
    assert (
        page.index(AI_NOTICE)
        < page.index("<h1>Change</h1>")
        < page.index("Changed files, from GitHub")
    )
    assert "src/a.py" in page and "+13 -1" in page
    assert "https://github.com/acme/tool/pull/7" in page
    assert "default-src &#x27;none&#x27;" in page or "default-src 'none'" in page


def test_escapes_file_names_from_github_when_they_hold_markup() -> None:
    page = build_page(
        "<p>x</p>",
        repository="acme/tool",
        number=7,
        files=[ChangedFile("<img src=x onerror=1>.py", "added", 1, 0)],
        total_files=1,
    )

    assert "<img src=x" not in page
    assert "&lt;img src=x onerror=1&gt;.py" in page


def test_refuses_a_page_when_it_is_larger_than_the_limit() -> None:
    with pytest.raises(PageTooLarge):
        sanitize_fragment("x" * (MAXIMUM_PAGE_BYTES + 1))


def test_closes_no_style_element_early_when_its_css_holds_a_closing_tag() -> None:
    assert "</style" not in keep_local_css(".a{content:'x'}").lower()
    assert "<script" not in _page("<style>.a{} </style ><script>alert(1)</script>")


@pytest.mark.parametrize(
    "css",
    [
        "background:\\75rl(https://evil.example/a.png)",
        "background:url(https://evil.example/a.png",
        "background:URL( 'https://evil.example/a.png' )",
        "background:image-set('https://evil.example/a.png' 1x)",
        "background:-webkit-image-set('https://evil.example/a.png' 1x)",
        'x:url(a"b);background:\\75rl(https://evil.example/a.png);y:"',
        "background:u/**/rl(https://evil.example/a.png)",
        "@i\\mport 'https://evil.example/a.css'; .a{color:red}",
        "@\\69mport 'https://evil.example/a.css';",
    ],
)
def test_leaves_no_remote_load_when_css_hides_a_url(css: str) -> None:
    for kept in (
        keep_local_css(css),
        _page(f"<style>{css}</style>"),
        _page(f'<div style="{css}">x</div>'),
    ):
        assert "\\" not in kept
        assert not re.search(r"url\((?!\s*['\"]?#)", kept, re.IGNORECASE)
        assert not re.search(r"image-set\(|@import", kept, re.IGNORECASE)


def test_keeps_local_fragments_when_css_points_inside_the_page() -> None:
    assert keep_local_css("fill:url(#g);mask:url( '#m' )") == "fill:url(#g);mask:url( '#m' )"
