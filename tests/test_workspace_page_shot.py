"""What the screenshot check reads off a drawn App page (workspace_page_shot.page_shot_findings).

The measurements are shaped as the sandbox runner returns them; the colours are
the ones the bakery App was drawn with on 2026-11-24.
"""
from __future__ import annotations

import copy

from packages.core.services.workspace_page_shot import authored_words, page_shot_findings


def _surface(i, rect, colour, *, parent=0, kind="block", where="Sales"):
    return {"i": i, "rect": rect, "parent": parent, "kind": kind, "where": where, "radius": 18, "color": colour}


def _page(canvas="#f5f5f7", card="#ffffff", *, width=390, **extra):
    return {
        "width": width,
        "surfaces": [
            _surface(0, [0, 0, width, 1200], canvas, parent=None, where="the page"),
            _surface(1, [18, 22, width - 36, 248], "#a3370a", kind="cover", where="the cover"),
            _surface(2, [18, 300, width - 36, 300], card, where="Sales"),
            _surface(3, [40, 340, 120, 40], "#c2410c", parent=2, kind="control", where="Sales"),
        ],
        "texts": [
            {"rect": [40, 60, 200, 30], "color": "rgb(255, 255, 255)", "size": 24, "bold": True, "surface": 1,
             "where": "the cover", "text": "看清每日经营"},
            {"rect": [40, 320, 200, 20], "color": "rgb(29, 29, 31)", "size": 14, "bold": False, "surface": 2,
             "where": "Sales", "text": "三店当天销售"},
        ],
        "truncated": [], "squeezed": [], "wide": [], "errors": [],
        **extra,
    }


def test_a_page_drawn_in_the_platforms_neutrals_has_nothing_to_fix():
    # The shop's colour on the cover and on a button is where it belongs.
    found = page_shot_findings({"widths": [_page(), _page(width=1280)]})
    assert found["looked"] == [390, 1280]
    assert found["errors"] == [] and found["warnings"] == [] and found["platform"] == []


def test_a_tinted_canvas_or_card_is_the_platforms_to_fix_not_the_designers():
    # The pink canvas and the mustard card the bakery App had before every layout shared one palette.
    found = page_shot_findings({"widths": [_page(canvas="#fcf6f3", card="#f8f1e3")]})
    assert any("the page's background is tinted (#fcf6f3) on a phone" in message for message in found["platform"])
    assert any("the card of Sales is tinted (#f8f1e3)" in message for message in found["platform"])
    assert found["errors"] == []


def test_a_block_showing_the_page_through_its_card_reads_as_a_hole():
    page = _page()
    page["surfaces"].append(_surface(4, [40, 400, 300, 120], "#f5f5f7", parent=2, where="Sales"))
    found = page_shot_findings({"widths": [page]})
    assert any("reads as a hole through the card" in message for message in found["platform"]), found


def test_text_that_does_not_read_against_what_is_behind_it():
    page = _page()
    page["texts"][1]["color"] = "rgb(200, 200, 204)"
    found = page_shot_findings({"widths": [page]})
    assert any("“三店当天销售” in Sales is hard to read on a phone" in message for message in found["platform"]), found


def test_words_the_page_wrote_go_back_to_its_designer_and_the_platforms_own_do_not():
    cover = "先查看待确认文案；粘贴各店当天销售与剩余库存，生成经营日报。新品文案经店主确认后才可使用。"
    authored = authored_words({"title": "看清每日经营", "description": cover,
                               "sections": [{"title": "Sales", "label": "Store sales"}]})
    page = _page(
        truncated=[{"where": "Sales", "text": "Store sales", "rect": [40, 320, 60, 20]},
                   {"where": "the cover", "text": cover, "rect": [38, 138, 308, 48]},
                   # A label the platform writes beside a figure (bakery App, 2026-11-24).
                   {"where": "Sales", "text": "Next reading 11/25, 01:00 AM", "rect": [280, 320, 60, 20]},
                   # A record's long title, shown on one line as a list shows it.
                   {"where": "Needs you", "text": "Workspace proposal — I propose preparing a short promotion draft",
                    "rect": [74, 450, 212, 22]}],
        squeezed=[{"where": "Sales", "text": "Store sales", "rect": [300, 320, 20, 80], "lines": 4}],
        wide=[{"where": "Business data", "rect": [42, 908, 470, 49]}],
    )
    found = page_shot_findings({"widths": [page]}, authored)
    # A short label that does not fit is a fault; a long line written to end in "…" is a warning.
    assert any("“Store sales” in Sales does not fit on a phone" in m for m in found["errors"])
    assert any("squeezed into a column a few letters wide (4 lines)" in m for m in found["errors"])
    assert any("the line “先查看待确认文案" in m and "is cut off on a phone" in m for m in found["warnings"])
    assert not any("Next reading" in m for m in found["errors"] + found["warnings"])
    assert any("“Next reading 11/25, 01:00 AM” in Sales does not fit on a phone" in m for m in found["platform"])
    assert any("part of Business data reaches past the page's edge on a phone" in m for m in found["platform"])
    assert not any("Workspace proposal" in m for m in found["errors"] + found["warnings"] + found["platform"])


def test_a_page_that_could_not_be_drawn_is_a_limit_not_a_fault():
    drawn = _page(width=1280, errors=["TypeError: x is undefined"])
    found = page_shot_findings({"widths": [{"width": 390, "error": "the page did not finish drawing"}, drawn]})
    assert found["looked"] == [1280] and found["errors"] == []
    assert any("not looked at on a phone: the page did not finish drawing" in limit for limit in found["limits"])
    assert any("script error while drawing: TypeError" in limit for limit in found["limits"])
    # Nothing measured, nothing judged: an unread surface colour is never taken for a tint.
    unread = copy.deepcopy(_page())
    for surface in unread["surfaces"]:
        surface["color"] = None
    assert page_shot_findings({"widths": [unread]})["errors"] == []
