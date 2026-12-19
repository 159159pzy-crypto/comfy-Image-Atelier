import json

import pytest

from anima_webui.moss_layout import (
    compile_layout, export_layout, import_layout, parse_text_layout, parse_vision_layout, validate_layout,
)


def test_official_layout_roundtrips_pixel_edges_and_visible_text():
    standard = {"summary": {"caption": "A card", "meta": ["poster"]}, "bbox_format": "yxyx",
                "bbox_coord_space": "abs_centralized", "items": [
                    {"label": "text", "caption": "标题", "text": "你好，\n世界！", "bbox": [-73, -99, 125, 47]},
                    {"label": "object", "caption": "flower", "bbox": [0, 12, 64, 30], "palette": ["#ff0000"]}]}
    draft = import_layout(standard, 512, 768)
    assert export_layout(draft["layout"], draft["caption"], 512, 768) == standard
    assert json.loads(compile_layout(draft["layout"], "A card", 512, 768)) == standard
    assert compile_layout({"items": []}, "原词\n第二行", 512, 768) == "原词\n第二行"


@pytest.mark.parametrize("box", [[0, 0, 0, 1], [0, -1, 1, 1], [True, 0, 1, 1], [0, 0, float("nan"), 1]])
def test_invalid_ai_geometry_rejected_before_applying(box):
    with pytest.raises(ValueError):
        parse_vision_layout(json.dumps({"caption": "test", "items": [{"label": "object", "bbox": box}]}))


def test_vision_service_can_enclose_a_single_layout_in_a_markdown_code_block():
    response = '```json\n{"caption":"苹果","items":[]}\n```'
    assert parse_vision_layout(response) == {"caption": "苹果", "layout": {"items": []}}
    with pytest.raises(ValueError):
        parse_vision_layout("extra commentary\n" + response)


@pytest.mark.parametrize("reversed_box", [[0, .78, .88, .65], [0, .82, .887, .69],
                                         [.88, .65, 0, .78], [.88, .78, 0, .65]])
def test_vision_reorders_only_inverted_axes_and_preserves_other_boxes(reversed_box):
    items = [{"label": "object", "bbox": [0, 0, 1, 1], "caption": "poster"},
             {"label": "character", "bbox": [.2, .3, .6, .9], "caption": "illustration"},
             {"label": "text", "bbox": reversed_box, "caption": "标题", "text": "你好，\n世界！"},
             {"label": "object", "bbox": [.1, .1, .3, .2], "caption": "a leaf"},
             {"label": "object", "bbox": [.4, .3, .5, .4], "caption": "a flower"},
             {"label": "text", "bbox": [.7, .6, .85, .7], "caption": "subtitle", "text": "欢迎！"}]
    top, left, bottom, right = reversed_box
    expected_box = [min(top, bottom), min(left, right), max(top, bottom), max(left, right)]
    draft = parse_vision_layout(json.dumps({"caption": "A poster", "items": items}, ensure_ascii=False))
    assert draft["layout"]["items"] == [*items[:2], {**items[2], "bbox": expected_box}, *items[3:]]
    assert draft["warnings"] == ["原始第 3 个框的坐标顺序已校正。"]
    with pytest.raises(ValueError):
        validate_layout({"items": items})
    external = export_layout(draft["layout"], draft["caption"], 512, 768)
    external["items"][2]["bbox"] = [12, 8, 11, 4]
    with pytest.raises(ValueError):
        import_layout(external, 512, 768)


def test_vision_skips_only_invalid_boxes_and_reports_original_indices():
    good = {"label": "object", "caption": "a leaf", "bbox": [.1, .2, .3, .4]}
    invalid = [[0, 0, 0, 1], [0, -.2, 1, 1], [0, .2, "0.4", .3], [False, 0, .5, 1],
               [0.2, .3, .5], [0, 0, float("inf"), 1]]
    items = [good, *[{**good, "bbox": box} for box in invalid],
             {**good, "label": "private-label"}, {**good, "caption": ["private-caption"]},
             {"label": "text", "bbox": good["bbox"], "text": {"private-text": 1}}, None,
             {**good, "caption": "next", "bbox": [.1, .4, .3, .2]}]
    result = parse_vision_layout(json.dumps({"caption": "A garden", "items": items}))
    assert result["layout"]["items"] == [good, {**good, "caption": "next"}]
    reasons = ["的宽或高为零", "的坐标超出画布范围（0–1）", "的坐标须为有限数字", "的坐标须为有限数字",
               "缺少完整的四个坐标", "的坐标须为有限数字", "的类型须为文字、人物或物体",
               "的外观描述须为最多 20000 个字符的字符串", "的文字原文须为最多 20000 个字符的字符串", "须为 JSON 对象"]
    assert result["warnings"] == [*[f"原始第 {i} 个框{reason}，已跳过。" for i, reason in enumerate(reasons, 2)],
                                  "原始第 12 个框的坐标顺序已校正。"]
    with pytest.raises(ValueError, match="均无效") as error:
        parse_vision_layout(json.dumps({"caption": "A garden", "items": items[1:-1]}))
    assert all(f"原始第 {i} 个框{reason}" in str(error.value) for i, reason in enumerate(reasons, 1))
    assert "private-" not in str(error.value)


_TEXT_BOX = {"label": "text", "text": "  OPEN\n  入口  ", "caption": " blue ink ", "bbox": [.1, 0, .6, 1]}


@pytest.mark.parametrize("invalid", [
    {}, {"caption": "  ", "items": [_TEXT_BOX]}, {"caption": "poster", "items": []},
    {"caption": "poster", "items": [_TEXT_BOX], "settings": {"width": 1024}},
    *[{"caption": "poster", "items": [_TEXT_BOX, item]} for item in [
        None, {"label": "object", "caption": "cake"}, {"label": "text", "bbox": [0, .1, .8, .9]},
        {**_TEXT_BOX, "text": " \n"}, {**_TEXT_BOX, "caption": ""}, {**_TEXT_BOX, "label": "object"},
        {**_TEXT_BOX, "bbox": [0, 1, .8, .9]}, {**_TEXT_BOX, "bbox": [0, .1, .8, 1.1]},
        {**_TEXT_BOX, "bbox": [True, 0, .5, 1]}, {**_TEXT_BOX, "bbox": [0, 0, .6, float("nan")]},
        {**_TEXT_BOX, "bbox": [0, 0, .6]}, {**_TEXT_BOX, "bbox": [0, 0, 0, 1]},
    ]],
])
def test_text_layout_rejects_the_whole_document_when_only_part_is_valid(invalid):
    with pytest.raises(ValueError) as error:
        parse_text_layout(json.dumps(invalid))
    assert "OPEN" not in str(error.value)


def test_text_layout_accepts_fenced_json_and_preserves_appearance_and_lettering_verbatim():
    result = {"caption": "  poster  ", "items": [_TEXT_BOX]}
    text = "```json\n" + json.dumps(result) + "\n```"
    assert parse_text_layout(text) == {"caption": result["caption"], "layout": {"items": [_TEXT_BOX]}}
    with pytest.raises(ValueError):
        parse_text_layout("preamble " + text)
    with pytest.raises(ValueError):
        parse_text_layout(json.dumps(result).replace('"bbox":', '"bbox": [1, 0, 0, 1], "bbox":'))
