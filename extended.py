"""星布谷地星空码插件的结构化扩展查询：颜色、系列与批量查询。

颜色与系列取自物品目录快照中每条记录的 wiki 模板字段，例如：

    {{家具
    |类别=起居
    |类型=基础家具
    |颜色=白色、蓝色
    |所属套组=花野栖居
    |分组=
    }}

颜色是「、」分隔的多值字段，按包含匹配；系列是单值字段，按精确匹配，
用户只给出唯一前缀时自动补全。本模块只做解析与匹配，网络请求由 main.py 负责。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

COLOR_FIELD = "颜色"
SERIES_FIELDS = ("所属套组", "分组")

COLOR_MARKERS = ("查颜色", "颜色")
SERIES_MARKERS = ("查系列", "系列")
BATCH_NAME_MARKERS = ("批量查", "批量名称", "批量")
# 反查语法会被识别，但两个数据源都没有「星空码 -> 物品」的接口，只给出说明。
BATCH_CODE_MARKERS = ("批量码", "批量星空码", "反查")

COMMAND_NAMES = ("星码", "星空码")

# 裸标记（颜色、系列、批量）后面必须跟分隔符或结束，避免把
# 「系列任务预设」这类物品名当成系列条件；「查颜色」这类动词前缀不受限制。
_MARKER_RE = re.compile(
    r"(批量星空码|批量名称|批量查|批量码|反查|查颜色|查系列"
    r"|颜色(?=[\s:：]|$)|系列(?=[\s:：]|$)|批量(?=[\s:：]|$))"
)

# 去掉开头的客套话和动词，但「查颜色」「查系列」这类动词前缀要保留，
# 否则「查颜色白」会被削成「颜色白」，裸标记就再也匹配不上了。
_LEAD_NOISE_RE = re.compile(
    r"^(?:请|麻烦|帮我|帮忙|给我|替我|我要|我想|想要|需要|能不能|可不可以)?\s*"
    r"(?:查一下|查一查|查查|查找|查询|搜一下|搜索一下|搜索|找一下|找一找|找找|看看"
    r"|查(?!颜色|系列)|找(?!系列)|搜(?!批量))?\s*"
)

# 末尾的「码」不能属于「批量码」，否则「批量码」会被削成「批量」。
_TRAIL_NOISE_RE = re.compile(
    r"(?:的)?(?:星空码|星球码|星穹码|(?<!批量)码)\s*"
    r"(?:是什么|是啥|是多少|发我(?:一下)?|给我(?:一下)?|看一下|查一下|查一查|"
    r"查询|查|找|看看|一下|吧|呢|吗|啊|谢谢)?\s*[?？。.!！~～]*$"
)

_TRAIL_VERB_RE = re.compile(r"(?:查|找|搜|查询|查找|看一下|看看)\s*[?？。.!！~～]*$")

_BATCH_SPLIT_RE = re.compile(r"[,，、;；\n\r\t]+|\s+")


def normalize_text(value: str) -> str:
    """统一大小写与空白，用于比较颜色、系列这类短词。"""
    return unicodedata.normalize("NFKC", value or "").strip().lower()


def normalize_color_token(token: str) -> str:
    """去掉颜色词末尾的「色」，让「白」与「白色」视为同一个颜色。"""
    text = normalize_text(token)
    if len(text) > 1 and text.endswith("色"):
        text = text[:-1]
    return text


def split_values(value: str) -> list[str]:
    """按顿号、逗号、斜杠和空白拆分多值字段。"""
    parts: list[str] = []
    for chunk in re.split(r"[、,，/；;]+", value or ""):
        for piece in chunk.split():
            piece = piece.strip()
            if piece:
                parts.append(piece)
    return parts


def parse_wiki_fields(raw: str) -> dict[str, str]:
    """解析物品目录里的 wiki 模板字段，同名键只保留第一个值。"""
    fields: dict[str, str] = {}
    if not isinstance(raw, str):
        return fields
    body = raw.strip()
    if body.startswith("{{"):
        body = body[2:]
    if body.endswith("}}"):
        body = body[:-2]
    for line in body.split("\n"):
        line = line.strip()
        if not line.startswith("|"):
            continue
        key, sep, value = line[1:].partition("=")
        key = key.strip()
        if sep and key and key not in fields:
            fields[key] = value.strip()
    return fields


def item_facets(
    raw: str, color_field: str, series_fields: tuple[str, ...]
) -> tuple[list[str], list[str]]:
    """取出单个物品的颜色列表和系列列表。"""
    fields = parse_wiki_fields(raw)
    colors = split_values(fields.get(color_field, ""))
    series: list[str] = []
    for name in series_fields:
        series.extend(split_values(fields.get(name, "")))
    return colors, series


def parse_alias_map(raw: str) -> dict[str, str]:
    """解析「别名=正式值」形式的映射表，例如「赤=红色」。"""
    mapping: dict[str, str] = {}
    for chunk in re.split(r"[、,，;；\n]+", raw or ""):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        alias, _, target = chunk.partition("=")
        alias = alias.strip()
        target = target.strip()
        if alias and target:
            mapping[alias] = target
    return mapping


def strip_command_name(message: str) -> str:
    """去掉指令名，只留下后面的查询内容。"""
    text = (message or "").strip()
    for name in COMMAND_NAMES:
        if text == name:
            return ""
        if text.startswith(name) and text[len(name) :][:1].isspace():
            return text[len(name) :].strip()
    return text


def _strip_noise(text: str) -> str:
    """去掉指令前后常见的客套话和「的星空码」之类后缀。"""
    cleaned = unicodedata.normalize("NFKC", text or "").strip()
    cleaned = re.sub(r"\[At:[^\]]*\]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    changed = True
    while changed:
        changed = False
        for pattern in (_TRAIL_NOISE_RE, _TRAIL_VERB_RE, _LEAD_NOISE_RE):
            new = pattern.sub("", cleaned).strip()
            if new != cleaned:
                cleaned = new
                changed = True
    return cleaned.strip(" \t\r\n:：,，、")


def _split_value(segment: str) -> tuple[str, str]:
    """取第一个词作为条件值，其余内容留给物品名。"""
    segment = (segment or "").strip()
    if not segment:
        return "", ""
    parts = segment.split(None, 1)
    value = parts[0].strip(" \t\r\n:：,，、")
    remainder = parts[1].strip() if len(parts) > 1 else ""
    return value, remainder


def parse_extended_query(text: str) -> dict[str, Any] | None:
    """解析结构化扩展查询。

    返回 None 表示这段文本不是结构化查询，应继续走原有的自然语言链路。
    支持的形式有「颜色 白」「颜色:白 贝雷帽」「查系列 摩卡咖啡」
    「颜色 白 系列 摩卡咖啡」「批量查 土豆, 蓝莓」「批量码 ABCD1234」。
    """
    cleaned = _strip_noise(text)
    if not cleaned:
        return None
    markers = list(_MARKER_RE.finditer(cleaned))
    if not markers or cleaned[: markers[0].start()].strip():
        return None

    query: dict[str, Any] = {
        "mode": "filter",
        "color": "",
        "series": "",
        "name": "",
        "payload": "",
    }
    name_parts: list[str] = []
    for index, marker_match in enumerate(markers):
        marker = marker_match.group(1)
        end = markers[index + 1].start() if index + 1 < len(markers) else len(cleaned)
        segment = cleaned[marker_match.end() : end].strip()

        if marker in BATCH_NAME_MARKERS:
            query["mode"] = "batch_names"
            query["payload"] = segment
            return query
        if marker in BATCH_CODE_MARKERS:
            query["mode"] = "batch_codes"
            query["payload"] = segment
            return query

        value, remainder = _split_value(segment)
        if marker in COLOR_MARKERS and value:
            query["color"] = value
            if remainder:
                name_parts.append(remainder)
        elif marker in SERIES_MARKERS and value:
            query["series"] = value
            if remainder:
                name_parts.append(remainder)
        elif remainder:
            name_parts.append(remainder)

    query["name"] = " ".join(part for part in name_parts if part).strip()
    if not query["color"] and not query["series"]:
        # 只有名称没有条件时不算结构化查询，交给原有的自然语言链路。
        return None
    return query


def split_batch_payload(payload: str) -> list[str]:
    """按逗号、顿号、分号、换行和空格拆分批量查询的输入。"""
    return [part.strip() for part in _BATCH_SPLIT_RE.split(payload or "") if part.strip()]


def refine_color_query(
    catalog: dict[str, Any], value: str, aliases: dict[str, str]
) -> tuple[str, str]:
    """把「白色贝雷帽」这类写法拆成颜色「白色」和名称「贝雷帽」。"""
    known = catalog.get("color_tokens") or set()
    target = aliases.get(value, value)
    if normalize_color_token(target) in known:
        return target, ""
    if any(sep in target for sep in "、,，/；;"):
        # 多颜色写法不能拆出名称，整段都当作颜色条件。
        return target, ""
    for size in range(len(target) - 1, 0, -1):
        head = target[:size]
        if normalize_color_token(head) in known:
            return head, target[size:]
    return target, ""


def resolve_series_query(
    catalog: dict[str, Any], value: str, aliases: dict[str, str]
) -> str | None:
    """把系列关键词解析成目录里的正式系列名。

    先按别名表替换，再精确匹配；只给出唯一前缀时补全成完整系列名。
    """
    target = aliases.get(value, value)
    normalized = normalize_text(target)
    if not normalized:
        return None
    for token in catalog.get("series_tokens") or ():
        if normalize_text(token) == normalized:
            return token
    matches = [
        token
        for token in catalog.get("series_tokens") or ()
        if normalize_text(token).startswith(normalized)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def series_prefix_candidates(
    catalog: dict[str, Any], value: str, aliases: dict[str, str]
) -> list[str]:
    """列出与系列关键词前缀匹配的所有系列名。"""
    target = aliases.get(value, value)
    normalized = normalize_text(target)
    if not normalized:
        return []
    return sorted(
        token
        for token in catalog.get("series_tokens") or ()
        if normalize_text(token).startswith(normalized)
    )


def filter_catalog(
    catalog: dict[str, Any],
    colors: list[str],
    series: str,
    color_aliases: dict[str, str],
    series_aliases: dict[str, str],
) -> list[dict[str, Any]]:
    """按颜色和系列筛出候选物品，多个颜色取交集（AND）。"""
    items: list[dict[str, Any]] = []
    for item_id, info in catalog["by_id"].items():
        if colors:
            matched = True
            for color in colors:
                target = color_aliases.get(color, color)
                normalized = normalize_color_token(target)
                if not any(
                    normalize_color_token(token) == normalized
                    for token in info.get("colors") or ()
                ):
                    matched = False
                    break
            if not matched:
                continue
        if series:
            target = series_aliases.get(series, series)
            normalized = normalize_text(target)
            if not any(
                normalize_text(token) == normalized
                for token in info.get("series") or ()
            ):
                continue
        items.append(
            {
                "id": item_id,
                "title": info["title"],
                "colors": list(info.get("colors") or ()),
                "series": list(info.get("series") or ()),
            }
        )
    return items


def build_subset_catalog(
    catalog: dict[str, Any],
    items: list[dict[str, Any]],
    normalize=None,
) -> dict[str, Any]:
    """用筛出的物品拼一份小目录，方便复用原有的名称匹配逻辑。"""
    normalizer = normalize or normalize_text
    by_id = {item["id"]: item for item in items}
    by_norm: dict[str, list[int]] = {}
    terms: dict[str, str] = {}
    for item in items:
        normalized = normalizer(item["title"])
        by_norm.setdefault(normalized, []).append(item["id"])
        if normalized:
            terms.setdefault(normalized, item["title"])
    return {
        "by_id": by_id,
        "by_norm": by_norm,
        "redirects": catalog.get("redirects") or {},
        "match_terms": sorted(terms.items(), key=lambda pair: len(pair[0]), reverse=True),
    }
