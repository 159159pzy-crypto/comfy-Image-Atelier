"""Convert editable box coordinates to and from MOSS-Image layout prompts."""

from __future__ import annotations

import json
import math
from typing import Any


def _invalid(message: str) -> ValueError:
    # Workflow validation also calls this module during settings normalization.
    from .workflow import WorkflowError

    return WorkflowError(message)


def canvas_size(width: int, height: int) -> tuple[int, int]:
    if any(type(n) is not int or not 16 <= n <= 4096 or n % 16 for n in (width, height)):
        raise _invalid("MOSS 画布宽高须为 16 到 4096 之间的 16 的倍数")
    return width, height


def _caption(text: Any, field: str = "布局文字") -> str:
    if not isinstance(text, str) or len(text) > 20000:
        raise _invalid(f"{field}须为最多 20000 个字符的字符串")
    return text


def _items(layout: dict) -> list:
    items = layout.get("items") if isinstance(layout, dict) else None
    if not isinstance(items, list) or len(items) > 128:
        raise _invalid("布局需要 items 数组，最多 128 个框")
    return items


def _layout_item(source: Any, index: int, *, order_endpoints: bool = False) -> dict:
    name = f"第 {index} 个框"
    if not isinstance(source, dict):
        raise _invalid(f"{name}须为 JSON 对象")
    if source.get("label") not in ("text", "object", "character"):
        raise _invalid(f"{name}的类型须为文字、人物或物体")
    box = source.get("bbox")
    if not isinstance(box, list) or len(box) != 4:
        raise _invalid(f"{name}缺少完整的四个坐标")
    if any(type(n) not in (int, float) or (type(n) is float and not math.isfinite(n)) for n in box):
        raise _invalid(f"{name}的坐标须为有限数字")
    if any(not 0 <= n <= 1 for n in box):
        raise _invalid(f"{name}的坐标超出画布范围（0–1）")
    top, left, bottom, right = box
    if order_endpoints:
        top, bottom = sorted((top, bottom))
        left, right = sorted((left, right))
    if top == bottom or left == right:
        raise _invalid(f"{name}的宽或高为零")
    if top > bottom or left > right:
        raise _invalid(f"{name}须按上、左、下、右排列坐标")
    item = {"label": source["label"], "caption": _caption(source.get("caption", ""), f"{name}的外观描述"),
            "bbox": [top, left, bottom, right]}
    if item["label"] == "text":
        item["text"] = _caption(source.get("text", ""), f"{name}的文字原文")
    for key, value in source.items():
        if key not in item and key != "text":
            item[key] = value
    return item


def validate_layout(layout: dict) -> dict:
    items = [_layout_item(source, index) for index, source in enumerate(_items(layout), 1)]
    result = {"items": items}
    if "summary" in layout:
        if not isinstance(layout["summary"], dict):
            raise _invalid("summary 须为对象")
        result["summary"] = dict(layout["summary"])
    return result


def export_layout(layout: dict, caption: str, width: int, height: int) -> dict:
    canvas_size(width, height)
    normalized = validate_layout(layout)
    extents = (height, width, height, width)
    items = []
    for item in normalized["items"]:
        # Enclose the full box using the same pixel-edge convention as ComfyUI.
        edges = [round(value * extent, 9) for value, extent in zip(item["bbox"], extents)]
        coords = [(math.floor(edge) if i < 2 else math.ceil(edge)) - extents[i] // 2
                  for i, edge in enumerate(edges)]
        items.append({**item, "bbox": coords})
    return {"summary": {**normalized.get("summary", {}), "caption": _caption(caption)}, "items": items,
            "bbox_coord_space": "abs_centralized", "bbox_format": "yxyx"}


def import_layout(layout: dict, width: int, height: int) -> dict:
    canvas_size(width, height)
    if (not isinstance(layout, dict) or layout.get("bbox_format") != "yxyx"
            or layout.get("bbox_coord_space") != "abs_centralized" or not isinstance(layout.get("summary"), dict)):
        raise _invalid("请选择使用 abs_centralized、yxyx 坐标和 summary 的 MOSS 布局文件")
    extents = (height, width, height, width)
    items = []
    for item in _items(layout):
        box = item.get("bbox") if isinstance(item, dict) else None
        if not isinstance(box, list) or len(box) != 4 or any(type(n) is not int or abs(n) > 4096 for n in box):
            raise _invalid("MOSS 边界框应包含四个整数像素坐标")
        items.append({**item, "bbox": [(n + extent // 2) / extent for n, extent in zip(box, extents)]})
    summary = dict(layout["summary"])
    caption = _caption(summary.pop("caption", ""))
    draft = {"items": items, **({"summary": summary} if summary else {})}
    return {"caption": caption, "layout": validate_layout(draft)}


def compile_layout(layout: dict, caption: str, width: int, height: int) -> str:
    result = export_layout(layout, caption, width, height)
    return json.dumps(result, ensure_ascii=False, separators=(",", ":")) if result["items"] else caption


def parse_vision_layout(text: str) -> dict:
    from .prompt_assistant import parse_assistant_json

    if len(text) > 100000:
        raise _invalid("AI 布局草案过长")
    try:
        result = parse_assistant_json(text)
    except (ValueError, RecursionError) as exc:
        raise _invalid("视觉 AI 返回的布局 JSON 无效，请重试") from exc
    if not isinstance(result, dict) or not isinstance(result.get("caption"), str):
        raise _invalid("视觉 AI 布局缺少场景描述")
    caption = _caption(result["caption"])
    sources = _items(result)
    items, warnings = [], []
    for index, source in enumerate(sources, 1):
        try:
            item = _layout_item(source, index, order_endpoints=True)
        except ValueError as error:
            warnings.append(f"原始{error}，已跳过。")
            continue
        if item["bbox"] != source["bbox"]:
            warnings.append(f"原始第 {index} 个框的坐标顺序已校正。")
        items.append(item)
    if sources and not items:
        raise _invalid(f"视觉 AI 返回的 {len(sources)} 个框均无效，请重新识别。\n" + "\n".join(warnings))
    return {"caption": caption, "layout": {"items": items}, **({"warnings": warnings} if warnings else {})}


def parse_text_layout(text: str) -> dict:
    """A text proposal replaces a complete composition. Never repair or drop a region."""
    from .prompt_assistant import parse_assistant_json

    if len(text) > 100000:
        raise _invalid("AI 布局草案过长")
    try:
        result = parse_assistant_json(text, unique=True)
    except (ValueError, RecursionError) as exc:
        raise _invalid("文字扩写返回的布局 JSON 无效，请重试") from exc
    if not isinstance(result, dict) or set(result) != {"caption", "items"}:
        raise _invalid("文字布局需要完整的画面描述和区域列表")
    caption = _caption(result["caption"], "画面描述")
    if not caption.strip():
        raise _invalid("文字布局的画面描述不能为空")
    sources = _items(result)
    if not sources:
        raise _invalid("文字布局至少需要一个区域")
    items = []
    for index, source in enumerate(sources, 1):
        item = _layout_item(source, index)
        keys = {"label", "caption", "bbox"}
        if item["label"] == "text":
            keys.add("text")
            if not item["text"].strip():
                raise _invalid(f"第 {index} 个文字框缺少画面原文")
        if not item["caption"].strip():
            raise _invalid(f"第 {index} 个框缺少外观描述")
        if set(source) != keys:
            raise _invalid(f"第 {index} 个框的字段与类型不符")
        items.append(item)
    return {"caption": caption, "layout": {"items": items}}
