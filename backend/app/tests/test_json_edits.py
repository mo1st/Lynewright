"""Small exact edits to a JSON document, and the difference between two documents."""
from __future__ import annotations

import copy
import json

import pytest

from app.services.json_edits import apply_edits, change_page, changes, join_path, split_path
from app.services.platform_services import PlatformValidationError

# Diacritics in a non-standard order, a letter written as two characters, an emoji made of several,
# a no-break space, a right-to-left mark and a line break: all of it must come back as it was.
ARABIC = "كُنْ هادِئًا، ثُمَّ اسأل:\u200f لِماذا؟ 👨‍👩‍👧 \u00a0آ\u0627\u0653\nالنهاية"
RULES = "/stages/draft/args_template/context/rules"


def _document():
    return {"review_by": "telegram", "stages": [
        {"id": "draft", "kind": "operation", "args_template": {"context": {"rules": f"Write fast. {ARABIC} Never write slowly."}}},
        {"id": "check", "kind": "notify", "message_template": ARABIC, "a/b~c": {"x": 1}},
        {"id": "render", "kind": "operation", "args_template": {"tags": ["one", "two"], "files": [{"name": "a", "size": 1}, {"name": "b", "size": 2}]}},
    ]}


def test_one_word_changes_and_everything_else_keeps_its_exact_bytes():
    before = _document()
    untouched = copy.deepcopy(before)
    after = apply_edits(before, [{"path": RULES, "old_text": "fast", "new_text": "calmly"}])
    assert before == untouched
    expected = _document()
    expected["stages"][0]["args_template"]["context"]["rules"] = f"Write calmly. {ARABIC} Never write slowly."
    assert json.dumps(after, ensure_ascii=False).encode() == json.dumps(expected, ensure_ascii=False).encode()


def test_arabic_marks_and_emoji_are_found_and_written_exactly():
    old, new = "ثُمَّ اسأل:\u200f لِماذا؟ 👨‍👩‍👧", "ثُمَّ قُلْ: ﻻ 🚀 "
    after = apply_edits(_document(), [{"path": "/stages/check/message_template", "old_text": old, "new_text": new}])
    assert after["stages"][1]["message_template"].encode() == ARABIC.replace(old, new).encode()
    assert after["stages"][1]["message_template"].endswith("\u00a0آ\u0627\u0653\nالنهاية")


@pytest.mark.parametrize("edit, check", [
    ({"path": "/stages/check/a~1b~0c/x", "value": 2}, lambda d: d["stages"][1]["a/b~c"] == {"x": 2}),
    ({"path": "/stages/render/args_template/files/1/size", "value": 9}, lambda d: d["stages"][2]["args_template"]["files"][1]["size"] == 9),
    ({"path": "/stages/render/args_template/tags/-", "value": "three"}, lambda d: d["stages"][2]["args_template"]["tags"] == ["one", "two", "three"]),
    ({"path": "/stages/check", "insert": "before", "value": {"id": "new"}}, lambda d: [s["id"] for s in d["stages"]] == ["draft", "new", "check", "render"]),
    ({"path": "/stages/check", "insert": "after", "value": {"id": "new"}}, lambda d: [s["id"] for s in d["stages"]] == ["draft", "check", "new", "render"]),
    ({"path": "/stages/check", "remove": True}, lambda d: [s["id"] for s in d["stages"]] == ["draft", "render"]),
    ({"path": "/review_by", "value": None}, lambda d: d["review_by"] is None),
    # Some clients send every declared field.
    ({"path": "/review_by", "old_text": "telegram", "new_text": "", "value": None, "remove": None, "insert": None}, lambda d: d["review_by"] == ""),
])
def test_every_kind_of_edit(edit, check):
    assert check(apply_edits(_document(), [edit]))


@pytest.mark.parametrize("edit, said", [
    ({"path": RULES, "old_text": "Quickly", "new_text": "x"}, "was not found in /stages/draft/args_template/context/rules. The text there starts with: Write fast."),
    ({"path": RULES, "old_text": "كن هادئا", "new_text": "x"}, "Nearly the same text is there; copy it exactly as it is: كُنْ هادِئًا"),
    ({"path": RULES, "old_text": "rite", "new_text": "x"}, "occurs 2 times"),
    ({"path": "/stages/drfat/kind", "value": 1}, "/stages has no item 'drfat'. It has: draft, check, render."),
    ({"path": "/stages/draft/args_templat/x", "value": 1}, "/stages/draft has no 'args_templat'. It has: args_template, id, kind."),
    ({"path": "/stages/render/args_template/files/2/size", "value": 1}, "Its items have no id; use a position from 0 to 1."),
    ({"path": "/stages/draft/kind/x", "value": 1}, "/stages/draft/kind holds text"),
    ({"path": "/stages/draft", "old_text": "a", "new_text": "b"}, "holds an object, not text"),
    ({"path": "/stages/check/a~b", "value": 1}, "write ~0 for ~ and ~1 for /"),
    ({"path": "", "value": {}}, "starts with /"), ({"path": "stages", "value": 1}, "starts with /"),
    ({"path": RULES, "old_text": "", "new_text": "x"}, "not empty"), ({"path": RULES, "new_text": "x"}, "needs old_text"),
    ({"path": RULES, "old_text": "fast", "new_text": "fast"}, "are the same"),
    ({"path": RULES, "value": "x", "remove": True}, "exactly one of"), ({"path": RULES}, "exactly one of"),
    ({"path": RULES, "remove": "yes"}, "remove must be true"), ({"path": RULES, "op": "replace", "value": 1}, "Known fields"),
    ({"path": "/review_by", "value": "telegram"}, "change nothing"),
    ({"path": "/review_by", "value": float("nan")}, "finite JSON"), ({"path": "/review_by", "value": "\ud83d"}, "complete UTF-8"),
])
def test_an_edit_that_does_not_fit_says_what_was_found(edit, said):
    with pytest.raises(PlatformValidationError) as refused:
        apply_edits(_document(), [edit])
    assert said in str(refused.value)


def test_matches_that_overlap_count_as_several():
    with pytest.raises(PlatformValidationError, match="occurs 2 times"):
        apply_edits({"a": "aaa"}, [{"path": "/a", "old_text": "aa", "new_text": "b"}])


def test_one_bad_edit_refuses_all_and_names_itself():
    before = _document()
    with pytest.raises(PlatformValidationError, match="^Edit 2: "):
        apply_edits(before, [{"path": "/review_by", "value": "dashboard"}, {"path": "/stages/none", "remove": True}])
    assert before == _document()


def test_an_id_shared_by_two_items_names_neither():
    with pytest.raises(PlatformValidationError, match="2 items with the id 'a'"):
        apply_edits({"items": [{"id": "a"}, {"id": "a"}]}, [{"path": "/items/a/x", "value": 1}])


# ---- differences


def test_differences_name_the_exact_place_and_words():
    after = apply_edits(_document(), [
        {"path": RULES, "old_text": "slowly", "new_text": "بهدوء"}, {"path": "/stages/check/a~1b~0c/x", "value": True},
        {"path": "/stages/check", "insert": "before", "value": {"id": "new", "kind": "notify"}}, {"path": "/stages/render/args_template/tags/0", "remove": True}])
    found = changes(_document(), after, width=40)
    assert [(entry["path"], entry["change"]) for entry in found] == [
        (RULES, "changed"), ("/stages/new", "added"), ("/stages/check/a~1b~0c/x", "changed"), ("/stages/render/args_template/tags/0", "removed")]
    assert found[0]["before"].endswith("Never write slowly.") and found[0]["after"].endswith("Never write بهدوء.")
    assert found[0]["before"].startswith("…") and len(found[0]["before"]) < 60
    assert (found[2]["before"], found[2]["after"]) == ("1", "true")  # equal in Python, not in JSON
    assert found[3]["before"] == "one" and "after" not in found[3]


def test_two_changes_far_apart_in_one_text_are_both_shown():
    text = " ".join(f"word{index}" for index in range(3000))
    found = changes({"a": text}, {"a": text.replace("word700 ", "HERE ").replace("word2500 ", "")})
    assert len(found) == 2 and "HERE" in found[0]["after"] and "word700" in found[0]["before"]
    assert "word2500" in found[1]["before"] and "word2500" not in found[1]["after"]


def test_a_cut_is_marked_with_its_size():
    [entry] = changes({"a": "b"}, {"a": "x" * 5000}, width=100)
    assert "more characters" in entry["after"] and len(entry["after"]) < 200


def test_moved_items_are_reported_and_paths_can_be_used_in_edits():
    old = _document()
    new = copy.deepcopy(old)
    new["stages"].reverse()
    assert [(entry["path"], entry["change"]) for entry in changes(old, new)] == [("/stages", "reordered")]
    assert split_path(join_path(["a/b~c", "", "~1"])) == ["a/b~c", "", "~1"]


def test_a_page_of_changes_always_says_how_many_there_are():
    found = changes({}, {f"key{index}": index for index in range(100)})
    page = change_page(found, limit=30)
    assert (page["change_count"], len(page["changes"]), page["changes_not_shown"], page["next_offset"]) == (100, 30, 70, 30)
    last = change_page(found, offset=90, limit=30)
    assert len(last["changes"]) == 10 and "changes_not_shown" not in last
    assert len(change_page(changes({}, {str(i): "x" * 300 for i in range(50)}), max_chars=1000)["changes"]) == 3
