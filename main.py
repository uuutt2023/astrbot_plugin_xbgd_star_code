"""星布谷地格连商店星空码查询插件。"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import aiohttp

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

from .extended import (
    COLOR_FIELD,
    SERIES_FIELDS,
    build_subset_catalog,
    filter_catalog,
    item_facets,
    normalize_color_token,
    parse_alias_map,
    parse_extended_query,
    refine_color_query,
    resolve_series_query,
    series_prefix_candidates,
    split_batch_payload,
    split_values,
    strip_command_name,
)
from .watch import WATCH_PREFIX, WatchMixin

PLUGIN_NAME = "astrbot_plugin_xbgd_star_code"

SITE_BASE = "https://xbgdtool.com"
SHOP_PAGE_URL = f"{SITE_BASE}/online/shop/"
DEFAULT_API_BASE = f"{SITE_BASE}/9QOGpLQP5SxypD4W"
DEFAULT_SNAPSHOT_URL = f"{SITE_BASE}/data/snapshot.ff7939488824.json"
USER_AGENT = "Mozilla/5.0 (compatible; AstrBot-xbgd-star-code/1.4)"

CATALOG_REFRESH_INTERVAL = 24 * 60 * 60
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=25)
DISCOVERY_TIMEOUT = aiohttp.ClientTimeout(total=90)
SNAPSHOT_TIMEOUT = aiohttp.ClientTimeout(total=180)

MAX_CODES_PER_ITEM = 8
MAX_RESULT_ITEMS = 3
MAX_FUZZY_CANDIDATES = 6

STAR_CODE_KEYWORDS = ("星空码", "星球码", "星穹码")
DIRECT_MATCH_DENYLIST = {
    "格连商店",
    "商店",
    "寄售",
    "寄售架",
    "星空码",
    "星球码",
    "星穹码",
    "今天",
    "今日",
    "在售",
    "有卖",
    "哪里",
}


class _ApiBaseChanged(RuntimeError):
    """Raised when the site's API base path no longer responds."""


def _normalize_name(name: str) -> str:
    text = unicodedata.normalize("NFKC", name or "").strip().lower()
    return re.sub(r"[\s·・.\-_()（）\[\]【】「」『』\"'“”‘’]", "", text)


def _clean_item_query(raw: str) -> str:
    """Strip common conversational phrasing around an item name."""
    text = unicodedata.normalize("NFKC", raw or "").strip()
    text = text.strip("\"'“”‘’「」『』 ")
    text = re.sub(
        r"^(?:请|麻烦)?\s*(?:帮我|帮忙|给我)?\s*"
        r"(?:找一下|找找|查一下|查查|查找|搜一下|搜索一下|搜索|查询|看看)\s*",
        "",
        text,
    )
    text = re.sub(r"(?:的)?(?:星空码|星球码|星穹码)\s*[?？。.!！]*$", "", text)
    text = re.sub(r"^(?:在)?格连商店(?:里|中)?(?:有卖|卖|有)?", "", text)
    text = re.sub(r"^(?:哪里|哪儿|哪有|什么地方)(?:有卖|卖|有)?", "", text)
    return text.strip(" \t\r\n的:：,，")


def _extract_item_from_message(message: str) -> str:
    """Extract an item name from a single direct-mode chat message."""
    text = unicodedata.normalize("NFKC", message or "").strip()
    text = text.strip("\"'“”‘’「」『』 ")
    text = re.sub(r"\[At:[^\]]*\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    request_prefixes = (
        r"^(?:请|麻烦|那个|嗯|哎|喂|taffy|塔菲|小菲)[,，:：\s]+",
        r"^(?:你)?(?:帮我|帮忙|给我|替我)?\s*"
        r"(?:找一下|找一找|找找|查一下|查一查|查查|查找|搜一下|"
        r"搜索一下|搜索|查询|看看|看一下|问一下|问下|请问)\s*",
        r"^(?:的)?(?:星空码|星球码|星穹码)[\s:：,，-]*",
        r"^(?:在)?(?:格连商店|格连|商店|寄售架|寄售)(?:里|中|上)?"
        r"(?:有卖|卖|有|有没有|有吗|在售)?[\s:：,，-]*",
        r"^(?:哪里|哪儿|哪有|什么地方|哪个星球)(?:有卖|卖|有|在卖)?[\s:：,，-]*",
    )
    trailing_patterns = (
        r"[\s,，:：-]*(?:的)?(?:星空码|星球码|星穹码)"
        r"(?:是什么|是啥|是多少|发我(?:一下)?|给我(?:一下)?|看看|一下|谢谢|呢|吗)?"
        r"[\s?？。.!！~～]*$",
        r"[\s,，:：-]*(?:的)?(?:寄售架|寄售中|寄售|在售|今日|今天|卖的|有卖|"
        r"有吗|有没有|吗|呢|啊|喵|谢谢|一下|发我(?:一下)?|给我(?:一下)?|是什么|是啥)"
        r"[\s?？。.!！~～]*$",
        r"[\s,，:：-]*的[\s?？。.!！~～]*$",
        r"[\s,，:：-]*(?:吧|呀|哦)[\s?？。.!！~～]*$",
    )

    changed = True
    while changed:
        changed = False
        for pattern in request_prefixes:
            new_text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()
            if new_text != text:
                text = new_text
                changed = True
        text = re.sub(r"[?？。.!！~～]+$", "", text).strip()
        for pattern in trailing_patterns:
            new_text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()
            if new_text != text:
                text = new_text
                changed = True
        text = re.sub(r"[?？。.!！~～]+$", "", text).strip()
    return text.strip(" \t\r\n的:：,，")


QUALITY_WORDS = ("丰硕", "奇异", "瘦小", "枯萎", "果王")
LOOKUP_PREFIX = re.compile(
    r"^(?:请|麻烦)?\s*(?:帮我|帮忙|给我|替我)?\s*(?:找一下|找找|查一下|查查|查询|搜一下|搜索|查找|找|查|搜)\s*"
)


def _is_direct_query_message(message: str, words=QUALITY_WORDS, purple=True) -> bool:
    if message.lstrip().startswith("/"):
        return False
    if purple and "紫色" in _normalize_name(message):
        return True
    if any(word in _normalize_name(message) for word in words) or LOOKUP_PREFIX.match(
        message
    ):
        return True
    if any(keyword in message for keyword in STAR_CODE_KEYWORDS):
        return True
    if any(keyword in message for keyword in ("寄售", "寄售架", "格连商店")):
        return bool(re.search(r"找|查|有|哪|吗|？|\?|买|卖", message))
    return False


@register(
    PLUGIN_NAME,
    "pop",
    "双站查询格连商店和寄售星空码，去重、排序并过滤售罄。支持紫色品质联查、按颜色或系列筛选、批量查询星空码，以及 QQ 群限时蹲守，新码在原群 @ 发起人。可配置数据源、显示、品质和提醒频率，快捷指令无需 AI。",
    "1.5.0",
)
class XbgdStarCodePlugin(WatchMixin, Star):
    """双站查询、寄售筛选和 QQ 群提醒。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.data_dir / "meta.json"
        self.snapshot_path = self.data_dir / "snapshot.json"
        self._lock = asyncio.Lock()
        self._catalog: dict[str, Any] | None = None
        self._catalog_mtime = 0.0
        self._headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/html,text/plain,*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }

    # ------------------------------------------------------------------
    # Cache and site context
    # ------------------------------------------------------------------

    def _read_meta(self) -> dict[str, Any] | None:
        try:
            if self.meta_path.exists():
                data = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if (
                    isinstance(data, dict)
                    and isinstance(data.get("api_base"), str)
                    and isinstance(data.get("snapshot_url"), str)
                ):
                    return data
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 读取站点缓存元数据失败: {exc}")
        return None

    def _write_meta(self, meta: dict[str, Any]) -> None:
        tmp_path = self.meta_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.meta_path)

    @staticmethod
    def _build_catalog(
        data: dict[str, Any],
        color_field: str = COLOR_FIELD,
        series_fields: tuple[str, ...] = SERIES_FIELDS,
    ) -> dict[str, Any]:
        by_id: dict[int, dict[str, Any]] = {}
        by_norm: dict[str, list[int]] = {}
        color_tokens: set[str] = set()
        color_labels: set[str] = set()
        series_tokens: set[str] = set()
        for page in data.get("pages") or []:
            if not isinstance(page, dict):
                continue
            item_id = page.get("id")
            title = page.get("t")
            if not isinstance(item_id, int) or not isinstance(title, str):
                continue
            title = title.strip()
            if not title:
                continue
            colors, series = item_facets(
                page.get("w") or "", color_field, series_fields
            )
            by_id[item_id] = {
                "id": item_id,
                "title": title,
                "categories": page.get("c") if isinstance(page.get("c"), list) else [],
                "colors": colors,
                "series": series,
            }
            by_norm.setdefault(_normalize_name(title), []).append(item_id)
            for token in colors:
                normalized = normalize_color_token(token)
                if normalized:
                    color_tokens.add(normalized)
                if token:
                    color_labels.add(token)
            for token in series:
                if token:
                    series_tokens.add(token)

        redirects: dict[str, str] = {}
        raw_redirects = data.get("redirects")
        if isinstance(raw_redirects, dict):
            for alias, target in raw_redirects.items():
                if not isinstance(alias, str) or not isinstance(target, str):
                    continue
                alias_norm = _normalize_name(alias)
                target_norm = _normalize_name(target)
                if alias_norm and target_norm:
                    redirects[alias_norm] = target_norm

        terms: dict[str, str] = {}
        for info in by_id.values():
            norm = _normalize_name(info["title"])
            if norm and norm not in DIRECT_MATCH_DENYLIST:
                terms.setdefault(norm, info["title"])
        for alias_norm in redirects:
            if not alias_norm or alias_norm in DIRECT_MATCH_DENYLIST:
                continue
            target_norm = redirects[alias_norm]
            target_ids = by_norm.get(target_norm)
            if target_ids:
                terms.setdefault(alias_norm, by_id[target_ids[0]]["title"])
        match_terms = sorted(terms.items(), key=lambda item: len(item[0]), reverse=True)
        return {
            "by_id": by_id,
            "by_norm": by_norm,
            "redirects": redirects,
            "match_terms": match_terms,
            "color_tokens": color_tokens,
            "color_labels": color_labels,
            "series_tokens": series_tokens,
        }

    async def _discover_site(self, session: aiohttp.ClientSession) -> tuple[str, str]:
        """Discover the current API prefix and snapshot path from the website."""
        async with session.get(
            SHOP_PAGE_URL, headers=self._headers, timeout=HTTP_TIMEOUT
        ) as response:
            response.raise_for_status()
            html = await response.text()

        script_match = re.search(
            r"<script[^>]+src=[\"']([^\"']+\.js)[\"']", html, re.IGNORECASE
        )
        if not script_match:
            raise RuntimeError("未能从商店页面找到前端脚本")
        script_url = urljoin(SHOP_PAGE_URL, script_match.group(1))

        async with session.get(
            script_url, headers=self._headers, timeout=DISCOVERY_TIMEOUT
        ) as response:
            response.raise_for_status()
            script = await response.text()

        snapshot_match = re.search(r"data/snapshot\.[0-9a-fA-F]+\.json", script)
        snapshot_url = (
            urljoin(SITE_BASE + "/", snapshot_match.group(0))
            if snapshot_match
            else DEFAULT_SNAPSHOT_URL
        )

        candidates: list[str] = []
        for candidate in re.findall(r"[\"'`](/[A-Za-z0-9_-]{10,40})[\"'`]", script):
            if candidate not in candidates:
                candidates.append(candidate)

        api_base = ""
        for candidate in candidates[:10]:
            try:
                async with session.get(
                    f"{SITE_BASE}{candidate}/v1/config",
                    headers=self._headers,
                    timeout=HTTP_TIMEOUT,
                ) as response:
                    if response.status == 200:
                        data = await response.json(content_type=None)
                        if isinstance(data, dict) and (
                            "day" in data or "market" in data
                        ):
                            api_base = f"{SITE_BASE}{candidate}"
                            break
            except Exception:
                continue

        if not api_base:
            try:
                async with session.get(
                    f"{DEFAULT_API_BASE}/v1/config",
                    headers=self._headers,
                    timeout=HTTP_TIMEOUT,
                ) as response:
                    if response.status == 200:
                        api_base = DEFAULT_API_BASE
            except Exception:
                pass

        if not api_base:
            raise RuntimeError("未能识别星布终端 API 地址")
        return api_base, snapshot_url

    async def _download_snapshot(
        self, session: aiohttp.ClientSession, snapshot_url: str
    ) -> None:
        async with session.get(
            snapshot_url, headers=self._headers, timeout=SNAPSHOT_TIMEOUT
        ) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        if not isinstance(data, dict) or not isinstance(data.get("pages"), list):
            raise RuntimeError("星布终端快照格式异常")

        tmp_path = self.snapshot_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.snapshot_path)

    async def _get_catalog(
        self,
        session: aiohttp.ClientSession,
        *,
        force_discover: bool = False,
        force_snapshot: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        async with self._lock:
            meta = self._read_meta()
            if meta is None:
                try:
                    api_base, snapshot_url = await self._discover_site(session)
                except Exception as exc:
                    logger.warning(
                        f"[{PLUGIN_NAME}] 自动发现站点信息失败，使用默认地址: {exc}"
                    )
                    api_base, snapshot_url = (
                        DEFAULT_API_BASE,
                        DEFAULT_SNAPSHOT_URL,
                    )
                await self._download_snapshot(session, snapshot_url)
                meta = {
                    "api_base": api_base,
                    "snapshot_url": snapshot_url,
                    "updated_at": time.time(),
                }
                self._write_meta(meta)

            elif force_discover or not self.snapshot_path.exists():
                old_snapshot_url = meta.get("snapshot_url", "")
                try:
                    api_base, snapshot_url = await self._discover_site(session)
                except Exception as exc:
                    logger.warning(
                        f"[{PLUGIN_NAME}] 自动发现站点信息失败，继续使用缓存: {exc}"
                    )
                    api_base = meta.get("api_base", DEFAULT_API_BASE)
                    snapshot_url = old_snapshot_url

                if (
                    snapshot_url != old_snapshot_url
                    or not self.snapshot_path.exists()
                    or force_snapshot
                ):
                    try:
                        await self._download_snapshot(session, snapshot_url)
                        meta["snapshot_url"] = snapshot_url
                    except Exception as exc:
                        logger.warning(f"[{PLUGIN_NAME}] 下载物品快照失败: {exc}")
                        if not self.snapshot_path.exists():
                            raise
                meta["api_base"] = api_base
                meta["updated_at"] = time.time()
                self._write_meta(meta)

            elif force_snapshot:
                try:
                    await self._download_snapshot(
                        session, meta.get("snapshot_url", DEFAULT_SNAPSHOT_URL)
                    )
                    meta["updated_at"] = time.time()
                    self._write_meta(meta)
                except Exception as exc:
                    logger.warning(f"[{PLUGIN_NAME}] 下载物品快照失败: {exc}")
                    if not self.snapshot_path.exists():
                        raise

            mtime = self.snapshot_path.stat().st_mtime
            if self._catalog is None or self._catalog_mtime != mtime:
                snapshot = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
                self._catalog = self._build_catalog(
                    snapshot, self.color_field, self.series_fields
                )
                self._catalog_mtime = mtime
            return self._catalog, meta

    # ------------------------------------------------------------------
    # Catalog search
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_candidates(catalog: dict[str, Any], item_name: str) -> dict[str, Any]:
        cleaned = _clean_item_query(item_name)
        by_id = catalog["by_id"]
        by_norm = catalog["by_norm"]
        redirects = catalog["redirects"]

        if not cleaned or not by_id:
            return {
                "cleaned": cleaned,
                "exact": [],
                "variants": [],
                "fuzzy": [],
            }

        def make_item(item_id: int) -> dict[str, Any]:
            info = by_id[item_id]
            return {"id": item_id, "title": info["title"]}

        if cleaned.isdigit():
            item_id = int(cleaned)
            if item_id in by_id:
                return {
                    "cleaned": cleaned,
                    "exact": [make_item(item_id)],
                    "variants": [],
                    "fuzzy": [],
                }

        query_norm = _normalize_name(cleaned)

        def ids_for(norm_key: str) -> list[int]:
            key = redirects.get(norm_key, norm_key)
            return list(by_norm.get(key, []))

        seen: set[int] = set()

        def collect(ids: list[int]) -> list[dict[str, Any]]:
            result = []
            for item_id in ids:
                if item_id in seen or item_id not in by_id:
                    continue
                seen.add(item_id)
                result.append(make_item(item_id))
            return result

        exact = collect(ids_for(query_norm))

        variants: list[dict[str, Any]] = []
        if not query_norm.endswith(("种子", "树苗", "苗", "幼苗")):
            variants.extend(collect(ids_for(_normalize_name(cleaned + "种子"))))
            variants.extend(collect(ids_for(_normalize_name(cleaned + "树苗"))))

        fuzzy_ranked: list[tuple[int, int, int]] = []
        for item_id, info in by_id.items():
            if item_id in seen:
                continue
            title_norm = _normalize_name(info["title"])
            if not title_norm:
                continue
            if query_norm in title_norm or title_norm in query_norm:
                fuzzy_ranked.append(
                    (abs(len(title_norm) - len(query_norm)), len(title_norm), item_id)
                )
        fuzzy_ranked.sort()
        fuzzy = [
            make_item(item_id) for _, _, item_id in fuzzy_ranked[:MAX_FUZZY_CANDIDATES]
        ]
        return {
            "cleaned": cleaned,
            "exact": exact,
            "variants": variants,
            "fuzzy": fuzzy,
        }

    # ------------------------------------------------------------------
    # Site API
    # ------------------------------------------------------------------

    async def _fetch_api(
        self,
        session: aiohttp.ClientSession,
        api_base: str,
        endpoint: str,
        params: dict[str, str],
    ) -> dict[str, Any]:
        if self._option("source") == "仅星光小站":
            return {"l": []}
        url = f"{api_base.rstrip('/')}{endpoint}"
        try:
            async with session.get(
                url,
                params=params,
                headers=self._headers,
                timeout=HTTP_TIMEOUT,
            ) as response:
                if response.status == 404:
                    raise _ApiBaseChanged("星布终端 API 地址已变化")
                if response.status != 200:
                    body = await response.text()
                    raise RuntimeError(
                        f"星布终端返回 HTTP {response.status}: {body[:200]}"
                    )
                data = await response.json(content_type=None)
        except _ApiBaseChanged:
            raise
        except aiohttp.ClientError as exc:
            raise RuntimeError(f"无法连接星布终端: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("星布终端返回格式异常")
        return data

    async def _sanha_rows(
        self, session, title: str, item_id: int, kind: str, *, first_page=False
    ) -> list:
        """将星光小站当前公开列表转成现有解析器的行格式。"""
        if self._option("source") == "仅星布终端":
            return []
        url = f"https://xbgd.sanha2333.cn/api/shop/{kind}/items"
        rows = []
        is_shop = kind == "shop"
        cutoff = time.time() - self.consign_hours * 3600
        try:
            async with asyncio.timeout(4):
                page = 1
                while True:
                    async with session.get(
                        url,
                        params={"search": title, "page": page, "limit": 100},
                        headers={"User-Agent": USER_AGENT},
                    ) as response:
                        response.raise_for_status()
                        payload = (await response.json())["data"]
                    items = payload["items"]
                    if not items:
                        break
                    newest = 0
                    for item in items:
                        try:
                            stamp = int(
                                datetime.fromisoformat(item["created_at"]).timestamp()
                            )
                        except (KeyError, TypeError, ValueError, OverflowError):
                            continue
                        newest = max(newest, stamp)
                        if (
                            item.get("status") != "active"
                            or item.get("closed_at")
                            or _normalize_name(item.get("item_name"))
                            != _normalize_name(title)
                        ):
                            continue
                        code = item.get("star_code")
                        if is_shop:
                            rows.append([code, [], [], stamp, None, None, "sanha"])
                        elif stamp >= cutoff:
                            listing = [
                                item_id,
                                item.get("item_count"),
                                item.get("price"),
                            ]
                            rows.append([code, [listing], stamp, "sanha"])
                    if (
                        first_page
                        or page >= int(payload["pagination"]["totalPages"])
                        or (not is_shop and newest < cutoff)
                    ):
                        break
                    page += 1
        except (
            aiohttp.ClientError,
            TimeoutError,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            logger.warning(
                f"[{PLUGIN_NAME}] 星光小站 {kind} 查询异常: {type(exc).__name__}"
            )
            if not rows:
                raise
        return rows

    async def _fetch_item_codes(
        self,
        session: aiohttp.ClientSession,
        api_base: str,
        item_id: int,
        title: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Fetch both the daily shop and consignment results for one item."""
        shop_task = self._fetch_api(
            session, api_base, "/v1/shops", {"item": str(item_id), "n": "30"}
        )
        consign_task = self._fetch_api(
            session,
            api_base,
            "/v1/consign",
            {"item": str(item_id), "sort": "new"},
        )
        shop, consign, extra_shop, extra_consign = await asyncio.gather(
            shop_task,
            consign_task,
            self._sanha_rows(session, title, item_id, "shop"),
            self._sanha_rows(session, title, item_id, "consignment"),
            return_exceptions=True,
        )
        errors = [
            r
            for r in (shop, consign, extra_shop, extra_consign)
            if isinstance(r, Exception)
        ]

        def combine(primary, extra):
            data = primary.copy() if isinstance(primary, dict) else {}
            rows = data.get("l")
            data["l"] = (rows if isinstance(rows, list) else []) + (
                extra if isinstance(extra, list) else []
            )
            return data

        shop_codes = self._parse_shop_codes(combine(shop, extra_shop))
        consign_codes = self._parse_consign_codes(
            combine(consign, extra_consign), item_id
        )
        if not shop_codes and not consign_codes:
            for error in errors:
                if isinstance(error, _ApiBaseChanged):
                    raise error
        if errors and not shop_codes and not consign_codes:
            raise errors[0]
        for error in errors:
            logger.warning(
                f"[{PLUGIN_NAME}] 查询物品 {item_id} 的部分星空码失败: {error}"
            )
        return shop_codes, consign_codes

    @staticmethod
    def _parse_shop_codes(data: dict[str, Any]) -> list[dict[str, Any]]:
        rows = data.get("l")
        if not isinstance(rows, list):
            return []
        lead = set(data.get("f") or [])
        codes: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, list) or not row:
                continue
            code = str(row[0]).strip().upper()
            if not re.fullmatch(r"[A-Z0-9]{6,12}", code):
                continue
            timestamp = (
                row[3] if len(row) > 3 and isinstance(row[3], (int, float)) else 0
            )
            verified = bool(row[8]) if len(row) > 8 else False
            sources: list[str] = []
            if len(row) > 7 and isinstance(row[7], list):
                sources = [str(value) for value in row[7]]
            elif len(row) > 6 and isinstance(row[6], str) and row[6]:
                sources = [row[6]]
            is_lead = code in lead
            score = (1 if is_lead else 0, 1 if verified else 0, timestamp)
            previous = codes.get(code)
            if previous is None or score > previous["score"]:
                codes[code] = {
                    "code": code,
                    "timestamp": timestamp,
                    "verified": verified,
                    "sources": sources,
                    "lead": is_lead,
                    "score": score,
                }
        return sorted(codes.values(), key=lambda item: item["score"], reverse=True)

    def _option(self, key, default=None):
        return (self.config or {}).get(key, default)

    def _integer(self, key, default, minimum=1):
        value = self._option(key, default)
        return value if type(value) is int and value >= minimum else default

    def _words(self, key, default):
        raw = self._option(key, "、".join(default))
        return tuple(dict.fromkeys(x for x in re.split(r"[、，,\s]+", raw) if x))

    @property
    def purple_grades(self):
        return self._words("purple_grades", ("丰硕", "奇异"))

    @property
    def quality_words(self):
        return self._words("quality_words", QUALITY_WORDS)

    @property
    def color_field(self) -> str:
        return (self._option("color_field", COLOR_FIELD) or COLOR_FIELD).strip()

    @property
    def series_fields(self) -> tuple[str, ...]:
        raw = self._option("series_fields", "、".join(SERIES_FIELDS)) or ""
        fields = [name.strip() for name in re.split(r"[、,，\s]+", raw) if name.strip()]
        return tuple(fields) or SERIES_FIELDS

    @property
    def color_aliases(self) -> dict[str, str]:
        return parse_alias_map(self._option("color_aliases", "") or "")

    @property
    def series_aliases(self) -> dict[str, str]:
        return parse_alias_map(self._option("series_aliases", "") or "")

    @property
    def consign_hours(self) -> float:
        try:
            hours = float((self.config or {}).get("consign_hours", 2))
        except (ValueError, TypeError, OverflowError):
            return 2.0
        return hours if math.isfinite(hours) and hours > 0 else 2.0

    @property
    def consign_limit(self) -> int:
        value = (self.config or {}).get("consign_limit", 6)
        return value if isinstance(value, int) and value > 0 else 6

    def _parse_consign_codes(
        self, data: dict[str, Any], item_id: int
    ) -> list[dict[str, Any]]:
        rows = data.get("l")
        if not isinstance(rows, list):
            return []
        codes: dict[str, dict[str, Any]] = {}
        now = int(time.time())
        threshold = self._integer("sold_threshold", 1, 0)
        blocked = set()
        cutoff = now - self.consign_hours * 3600
        for row in rows:
            if not isinstance(row, list) or len(row) < 2:
                continue
            code = str(row[0]).strip().upper()
            if not re.fullmatch(r"[A-Z0-9]{6,12}", code):
                continue
            listing = None
            timestamp = 0
            # 星布终端的第七列按商品顺序给出上架时间。星光小站每行对应一件商品。
            times = row[6] if len(row) > 6 and isinstance(row[6], list) else []
            fallback = (
                row[2] if len(row) > 2 and isinstance(row[2], (int, float)) else 0
            )
            sold = False
            entries = row[1]
            if isinstance(entries, list):
                for index, candidate in enumerate(entries):
                    if (
                        isinstance(candidate, list)
                        and candidate
                        and candidate[0] == item_id
                    ):
                        # 售罄人数按星空码和物品统计，不影响同码的其他商品。
                        reports = candidate[4] if len(candidate) > 4 else 0
                        if (
                            threshold
                            and isinstance(reports, (int, float))
                            and reports >= threshold
                        ):
                            sold = True
                        stamp = times[index] if index < len(times) else None
                        if not isinstance(stamp, (int, float)) or stamp <= 0:
                            stamp = fallback
                        if cutoff <= stamp <= now and stamp > timestamp:
                            timestamp = stamp
                            listing = candidate
            if listing is None:
                continue
            quantity = (
                listing[1]
                if len(listing) > 1 and isinstance(listing[1], (int, float))
                else None
            )
            price = (
                listing[2]
                if len(listing) > 2 and isinstance(listing[2], (int, float))
                else None
            )
            if sold:
                blocked.add(code)
            # 先选最新记录，避免售罄后又显示同码的旧记录。
            previous = codes.get(code)
            if (
                previous is None
                or timestamp > previous["timestamp"]
                or (timestamp == previous["timestamp"] and sold)
            ):
                codes[code] = {
                    "code": code,
                    "sold": sold,
                    "quantity": quantity,
                    "price": price,
                    "timestamp": timestamp,
                }
        return sorted(
            (item for item in codes.values() if item["code"] not in blocked),
            key=lambda item: item["timestamp"],
            reverse=True,
        )

    # ------------------------------------------------------------------
    # Search orchestration and formatting
    # ------------------------------------------------------------------

    async def _fetch_candidate_codes(
        self,
        session: aiohttp.ClientSession,
        api_base: str,
        items: list[dict[str, Any]],
        *,
        max_items: int = MAX_RESULT_ITEMS,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for item in items:
            shop_codes, consign_codes = await self._fetch_item_codes(
                session, api_base, item["id"], item["title"]
            )
            if shop_codes or consign_codes:
                results.append(
                    {
                        "item": item,
                        "shop_codes": shop_codes,
                        "consign_codes": consign_codes,
                    }
                )
                if len(results) >= max_items:
                    break
        return results

    def _purple_crop(self, catalog, message):
        grades = self.purple_grades
        if not grades:
            return ""
        text = _normalize_name(message)
        if "紫色" not in text:
            return ""
        for term, title in catalog["match_terms"]:
            if not term.startswith(grades[0]):
                continue
            crop = term[len(grades[0]) :]
            if not all(g + crop in catalog["by_norm"] for g in grades):
                continue
            if crop and re.search(
                r"紫色(?:品质)?的?"
                + re.escape(crop)
                + "|"
                + re.escape(crop)
                + r"的?紫色(?:品质)?",
                text,
            ):
                return crop
        return ""

    async def _search_with_catalog(
        self,
        session: aiohttp.ClientSession,
        catalog: dict[str, Any],
        api_base: str,
        item_name: str,
    ) -> dict[str, Any]:
        crop = self._purple_crop(catalog, item_name)
        if crop:
            names = [g + crop for g in self.purple_grades]
            items = [
                {"title": name, "id": catalog["by_norm"][_normalize_name(name)][0]}
                for name in names
            ]
            pairs = await asyncio.gather(
                *(
                    self._fetch_item_codes(session, api_base, item["id"], item["title"])
                    for item in items
                ),
                return_exceptions=True,
            )
            results = []
            for item, pair in zip(items, pairs):
                if isinstance(pair, _ApiBaseChanged):
                    raise pair
                if isinstance(pair, Exception):
                    results.append({"item": item, "failed": True})
                else:
                    results.append(
                        {"item": item, "shop_codes": pair[0], "consign_codes": pair[1]}
                    )
            return {"found": True, "purple": True, "results": results}
        candidates = self._resolve_candidates(catalog, item_name)

        for group in ("exact", "variants"):
            items = candidates[group]
            if not items:
                continue
            results = await self._fetch_candidate_codes(session, api_base, items)
            if results:
                return {
                    "found": True,
                    "cleaned": candidates["cleaned"],
                    "results": results,
                }

        if not candidates["exact"] and candidates["fuzzy"]:
            results = await self._fetch_candidate_codes(
                session, api_base, candidates["fuzzy"]
            )
            if results:
                return {
                    "found": True,
                    "cleaned": candidates["cleaned"],
                    "results": results,
                }

        matched_names = [
            item["title"]
            for item in (
                candidates["exact"]
                + candidates["variants"]
                + ([] if candidates["exact"] else candidates["fuzzy"])
            )
        ][:5]
        return {
            "found": False,
            "cleaned": candidates["cleaned"] or item_name,
            "matched_names": matched_names,
        }

    async def _search(
        self,
        session: aiohttp.ClientSession,
        item_name: str,
        *,
        for_tool: bool = True,
    ) -> str:
        catalog, meta = await self._get_catalog(session)
        try:
            result = await self._search_with_catalog(
                session, catalog, meta["api_base"], item_name
            )
        except _ApiBaseChanged:
            catalog, meta = await self._get_catalog(session, force_discover=True)
            result = await self._search_with_catalog(
                session, catalog, meta["api_base"], item_name
            )

        if result.get("found"):
            return self._format_found(result, for_tool=for_tool)

        updated_at = float(meta.get("updated_at") or 0)
        if time.time() - updated_at > CATALOG_REFRESH_INTERVAL:
            try:
                catalog, meta = await self._get_catalog(
                    session, force_discover=True, force_snapshot=True
                )
                retry = await self._search_with_catalog(
                    session, catalog, meta["api_base"], item_name
                )
                if retry.get("found"):
                    return self._format_found(retry, for_tool=for_tool)
                result = retry
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 刷新物品目录失败: {exc}")

        return self._format_not_found(result, item_name)

    def _format_found(
        self,
        result: dict[str, Any],
        *,
        for_tool: bool = True,
        header: str = "",
    ) -> str:
        if for_tool:
            lines = [
                "查询结果（请按原顺序保留物品名、每个星空码及其上架时间，不要附加网址或链接）："
            ]
        else:
            lines = [
                header
                or ("紫色品质查询结果：" if result.get("purple") else "查到了：")
            ]
        for entry in result["results"]:
            lines.extend(self._format_item_lines(entry))
        return "\n".join(lines)

    def _format_consign_code(self, code: dict[str, Any], now: int) -> str:
        """排版一条寄售记录。"""
        minutes = max(0, (now - int(code["timestamp"])) // 60)
        detail = (
            [f"{minutes}分钟前上架" if minutes else "刚刚上架"]
            if self._option("show_age", True)
            else []
        )
        quantity = code.get("quantity")
        if (
            self._option("show_quantity", True)
            and isinstance(quantity, (int, float))
            and quantity > 0
        ):
            detail.append(f"×{int(quantity)}")
        price = code.get("price")
        if (
            self._option("show_price", True)
            and isinstance(price, (int, float))
            and price > 0
        ):
            detail.append(f"{int(price)}碎钱")
        text = str(code["code"])
        return f"{text}（{'，'.join(detail)}）" if detail else text

    def _format_item_lines(self, entry: dict[str, Any]) -> list[str]:
        """排版单个物品的星空码。"""
        item = entry["item"]
        lines = [f"【{item['title']}】"]

        if entry.get("failed"):
            lines.append("查询失败，请稍后再试。")
            return lines
        shop_codes = entry.get("shop_codes") or []
        if shop_codes:
            shown = shop_codes[: self._integer("shop_limit", MAX_CODES_PER_ITEM)]
            code_text = "、".join(code["code"] for code in shown)
            suffix = (
                f"，仅显示前 {len(shown)} 个" if len(shop_codes) > len(shown) else ""
            )
            lines.append(
                f"- 格连商店今日在售（共 {len(shop_codes)} 个{suffix}）：{code_text}"
            )
        else:
            lines.append("- 格连商店今日在售：暂无")

        consign_codes = entry.get("consign_codes") or []
        if consign_codes:
            shown = consign_codes[: self.consign_limit]
            now = int(time.time())
            code_text = "\n".join(
                self._format_consign_code(code, now) for code in shown
            )
            suffix = (
                f"，仅显示前 {len(shown)} 个"
                if len(consign_codes) > len(shown)
                else ""
            )
            lines.append(
                f"- 寄售（近{self.consign_hours:g}小时，共 {len(consign_codes)} 个{suffix}）：\n{code_text}"
            )
        else:
            lines.append(f"- 寄售（近{self.consign_hours:g}小时）：暂无")
        return lines

    def _format_not_found(self, result: dict[str, Any], original_name: str) -> str:
        name = result.get("cleaned") or original_name
        matched_names = result.get("matched_names") or []
        lines = [
            f"没有查到「{name}」在格连商店今日在售或近{self.consign_hours:g}小时寄售的星空码。"
        ]
        if matched_names:
            lines.append("匹配到的物品名：" + "、".join(matched_names))
            lines.append(
                f"可能是今天没有星球在格连商店出售，近{self.consign_hours:g}小时没有符合条件的寄售，"
                "或该物品不在这些渠道出售。请确认完整物品名后再试。"
            )
        else:
            lines.append("星布终端物品名称库里没有找到匹配名称，请确认物品全名后再试。")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Extended search: color, series and batch queries
    # ------------------------------------------------------------------
    async def _handle_extended_text(self, text: str) -> str | None:
        """处理结构化扩展查询，返回 None 表示这段文本不是结构化查询。"""
        if not self._option("extended_enabled", True):
            return None
        query = parse_extended_query(text)
        if query is None:
            return None
        try:
            async with aiohttp.ClientSession(
                headers=self._headers, trust_env=True
            ) as session:
                catalog, meta = await self._get_catalog(session)
                try:
                    return await self._dispatch_extended(
                        session, catalog, meta["api_base"], query
                    )
                except _ApiBaseChanged:
                    catalog, meta = await self._get_catalog(
                        session, force_discover=True
                    )
                    return await self._dispatch_extended(
                        session, catalog, meta["api_base"], query
                    )
        except TimeoutError:
            logger.warning(f"[{PLUGIN_NAME}] 扩展查询超时")
            return "查询失败：连接星布终端超时，请稍后再试。"
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 扩展查询失败: {type(exc).__name__}")
            return "查询失败：暂时无法访问星布终端，请稍后再试。"

    async def _dispatch_extended(
        self,
        session: aiohttp.ClientSession,
        catalog: dict[str, Any],
        api_base: str,
        query: dict[str, Any],
    ) -> str:
        """按查询类型分发到颜色、系列或批量查询。"""
        if query["mode"] == "batch_codes":
            return (
                "暂时不支持按星空码反查物品名：星布终端和星光小站都没有提供"
                "「星空码 -> 物品」的接口，全站在售列表每次只返回随机抽样的少量码，"
                "查不到不代表这个码无效。批量查询请用「批量查 土豆, 蓝莓」。"
            )
        if query["mode"] == "batch_names":
            return await self._batch_search(
                session, catalog, api_base, query["payload"]
            )
        return await self._filter_search(session, catalog, api_base, query)

    async def _filter_search(
        self,
        session: aiohttp.ClientSession,
        catalog: dict[str, Any],
        api_base: str,
        query: dict[str, Any],
    ) -> str:
        """按颜色和系列筛出候选物品，再查询这些物品的星空码。"""
        color_aliases = self.color_aliases
        series_aliases = self.series_aliases
        color_value = query.get("color") or ""
        series_value = query.get("series") or ""
        name = query.get("name") or ""

        if color_value:
            color_value, extra = refine_color_query(
                catalog, color_value, color_aliases
            )
            name = " ".join(part for part in (extra, name) if part).strip()
        colors = split_values(color_value) if color_value else []

        series_resolved = ""
        if series_value:
            series_resolved = resolve_series_query(
                catalog, series_value, series_aliases
            )
            if not series_resolved:
                return self._format_no_facet_match(
                    catalog,
                    query,
                    series_prefix_candidates(
                        catalog, series_value, series_aliases
                    ),
                )

        items = filter_catalog(
            catalog, colors, series_resolved, color_aliases, series_aliases
        )
        if not items:
            return self._format_no_facet_match(catalog, query)

        if name:
            subset = build_subset_catalog(catalog, items, _normalize_name)
            candidates = self._resolve_candidates(subset, name)
            items = candidates["exact"] or candidates["variants"]
            if not items:
                items = candidates["fuzzy"][:1]
            if not items:
                conditions = self._format_conditions(color_value, series_resolved)
                return f"没有找到同时符合{conditions}和名称「{name}」的物品。"

        limit = self._integer("filter_max_items", 5, 1)
        matched_count = len(items)
        items = items[:limit]
        results = await self._fetch_items_parallel(session, api_base, items)
        found = [
            entry
            for entry in results
            if entry.get("shop_codes") or entry.get("consign_codes")
        ]
        if not found:
            return (
                "符合条件的物品今天没有在格连商店上架，"
                f"近{self.consign_hours:g}小时也没有寄售。"
            )
        header = self._format_filter_header(
            color_value, series_resolved, name, matched_count, len(items)
        )
        return self._format_found(
            {"found": True, "results": found}, for_tool=False, header=header
        )

    @staticmethod
    def _format_conditions(color_value: str, series_value: str) -> str:
        conditions = []
        if color_value:
            conditions.append(f"颜色「{color_value}」")
        if series_value:
            conditions.append(f"系列「{series_value}」")
        return "、".join(conditions) or "当前条件"

    def _format_filter_header(
        self,
        color_value: str,
        series_value: str,
        name: str,
        matched: int,
        shown: int,
    ) -> str:
        conditions = []
        if color_value:
            conditions.append(f"颜色「{color_value}」")
        if series_value:
            conditions.append(f"系列「{series_value}」")
        if name:
            conditions.append(f"名称「{name}」")
        detail = "、".join(conditions) if conditions else "全部物品"
        if matched > shown:
            return f"按{detail}共匹配 {matched} 个物品，仅查询前 {shown} 个："
        return f"按{detail}匹配到 {shown} 个物品："

    def _format_no_facet_match(
        self,
        catalog: dict[str, Any],
        query: dict[str, Any],
        series_candidates: list[str] | None = None,
    ) -> str:
        conditions = self._format_conditions(
            query.get("color") or "", query.get("series") or ""
        )
        lines = [f"没有找到符合{conditions}的物品。"]
        if series_candidates:
            preview = "、".join(series_candidates[:8])
            lines.append(
                f"「{query.get('series')}」能对上多个系列：{preview}，请写完整系列名。"
            )
        labels = sorted(catalog.get("color_labels") or ())
        if labels:
            preview = "、".join(labels[:16])
            lines.append(
                f"目录里可用的颜色（共 {len(labels)} 个）："
                + preview
                + ("…" if len(labels) > 16 else "")
            )
        tokens = sorted(catalog.get("series_tokens") or ())
        if tokens:
            preview = "、".join(tokens[:20])
            lines.append(
                f"目录里可用的系列（共 {len(tokens)} 个）："
                + preview
                + ("…" if len(tokens) > 20 else "")
            )
        lines.append("颜色与系列取自物品图鉴资料，部分物品没有填这两项。")
        return "\n".join(lines)

    async def _fetch_items_parallel(
        self,
        session: aiohttp.ClientSession,
        api_base: str,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """并行拉取多个物品的星空码，单个失败不影响其他物品。"""
        semaphore = asyncio.Semaphore(self._integer("batch_concurrency", 3, 1))

        async def fetch(item: dict[str, Any]):
            async with semaphore:
                try:
                    return await self._fetch_item_codes(
                        session, api_base, item["id"], item["title"]
                    )
                except _ApiBaseChanged:
                    raise
                except Exception as exc:
                    logger.warning(
                        f"[{PLUGIN_NAME}] 查询物品 {item['id']} 失败: {type(exc).__name__}"
                    )
                    return None

        pairs = await asyncio.gather(
            *(fetch(item) for item in items), return_exceptions=True
        )
        results: list[dict[str, Any]] = []
        for item, pair in zip(items, pairs):
            if isinstance(pair, _ApiBaseChanged):
                raise pair
            if isinstance(pair, Exception) or pair is None:
                results.append({"item": item, "failed": True})
                continue
            shop_codes, consign_codes = pair
            results.append(
                {
                    "item": item,
                    "shop_codes": shop_codes,
                    "consign_codes": consign_codes,
                }
            )
        return results

    def _split_batch_names(
        self, catalog: dict[str, Any], payload: str
    ) -> list[str]:
        """拆分批量查询的物品名，并把含空格的目录名重新拼回去。"""
        parts = split_batch_payload(payload)
        if len(parts) < 2:
            return parts
        merged: list[str] = []
        index = 0
        while index < len(parts):
            if index + 1 < len(parts):
                joined = f"{parts[index]} {parts[index + 1]}"
                if self._name_exists(catalog, joined) or self._name_exists(
                    catalog, parts[index] + parts[index + 1]
                ):
                    merged.append(joined)
                    index += 2
                    continue
            merged.append(parts[index])
            index += 1
        return merged

    @staticmethod
    def _name_exists(catalog: dict[str, Any], name: str) -> bool:
        key = _normalize_name(name)
        return bool(catalog["by_norm"].get(catalog["redirects"].get(key, key)))

    async def _batch_search(
        self,
        session: aiohttp.ClientSession,
        catalog: dict[str, Any],
        api_base: str,
        payload: str,
    ) -> str:
        """一次查询多个物品的星空码，单个失败不影响其他结果。"""
        names = self._split_batch_names(catalog, payload)
        if not names:
            return "请提供要批量查询的物品名，例如「批量查 土豆, 蓝莓, 水稻」。"
        limit = self._integer("batch_max", 8, 1)
        dropped = len(names) - limit
        names = names[:limit]

        timeout = self._integer("batch_timeout", 30, 1)
        semaphore = asyncio.Semaphore(self._integer("batch_concurrency", 3, 1))

        async def run(name: str) -> dict[str, Any]:
            async with semaphore:
                try:
                    return await asyncio.wait_for(
                        self._batch_one(session, catalog, api_base, name),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    return {"name": name, "error": "查询超时"}
                except _ApiBaseChanged:
                    raise
                except Exception as exc:
                    logger.warning(
                        f"[{PLUGIN_NAME}] 批量查询 {name} 失败: {type(exc).__name__}"
                    )
                    return {"name": name, "error": "查询失败"}

        outcomes = await asyncio.gather(*(run(name) for name in names))
        return self._format_batch(outcomes, limit, dropped)

    async def _batch_one(
        self,
        session: aiohttp.ClientSession,
        catalog: dict[str, Any],
        api_base: str,
        name: str,
    ) -> dict[str, Any]:
        """批量查询里的单个物品。"""
        candidates = self._resolve_candidates(catalog, name)
        picked = candidates["exact"] or candidates["variants"]
        if not picked:
            picked = candidates["fuzzy"][:1]
        if not picked:
            return {"name": name, "error": "没有找到匹配的物品名"}
        item = picked[0]
        shop_codes, consign_codes = await self._fetch_item_codes(
            session, api_base, item["id"], item["title"]
        )
        return {
            "name": candidates["cleaned"] or name,
            "item": item,
            "shop_codes": shop_codes,
            "consign_codes": consign_codes,
        }

    def _format_batch(
        self, outcomes: list[dict[str, Any]], limit: int, dropped: int
    ) -> str:
        """排版批量查询结果，成功与失败分开列出。"""
        found = [
            outcome
            for outcome in outcomes
            if outcome.get("shop_codes") or outcome.get("consign_codes")
        ]
        lines = [f"批量查询结果（{len(found)}/{len(outcomes)} 个物品查到星空码）："]
        for outcome in found:
            lines.append("")
            lines.extend(
                self._format_item_lines(
                    {
                        "item": outcome["item"],
                        "shop_codes": outcome.get("shop_codes") or [],
                        "consign_codes": outcome.get("consign_codes") or [],
                    }
                )
            )
        empty = [
            f"- {outcome['name']}：今天没有在售或寄售的星空码"
            for outcome in outcomes
            if not outcome.get("error")
            and not outcome.get("shop_codes")
            and not outcome.get("consign_codes")
        ]
        failed = [
            f"- {outcome['name']}：{outcome['error']}"
            for outcome in outcomes
            if outcome.get("error")
        ]
        if empty:
            lines.append("")
            lines.append("未查到结果：")
            lines.extend(empty)
        if failed:
            lines.append("")
            lines.append("查询失败：")
            lines.extend(failed)
        if dropped > 0:
            lines.append("")
            lines.append(f"单次最多查询 {limit} 个物品，本次省略了 {dropped} 个。")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Direct trigger (no LLM / no group history)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_current_message_text(event: AstrMessageEvent) -> str:
        """Return only the plain text of the current message."""
        parts: list[str] = []
        try:
            for component in event.get_messages():
                if isinstance(component, Comp.Plain):
                    text = getattr(component, "text", None)
                    if isinstance(text, str):
                        parts.append(text)
        except Exception:
            parts = []
        text = "".join(parts).strip()
        if not text:
            text = (getattr(event, "message_str", "") or "").strip()
        return text

    def _find_direct_item(
        self, catalog: dict[str, Any], message_text: str
    ) -> tuple[str, bool]:
        normalized_message = _normalize_name(message_text)
        crop = self._purple_crop(catalog, message_text)
        if crop:
            return "紫色" + crop, True
        if (
            self.purple_grades
            and "紫色" in normalized_message
            and not any(
                k in message_text for k in (*STAR_CODE_KEYWORDS, "寄售", "格连商店")
            )
        ):
            return "", False
        quality = next((w for w in self.quality_words if w in normalized_message), None)
        if quality:
            # Never strip the requested quality and fall back to a generic crop.
            for term, title in catalog["match_terms"]:
                if (
                    quality in term
                    and len(term) > len(quality)
                    and term in normalized_message
                ):
                    return title, True
            return "", True
        if LOOKUP_PREFIX.match(message_text) and not any(
            k in message_text for k in (*STAR_CODE_KEYWORDS, "寄售", "格连商店")
        ):
            name = _extract_item_from_message(
                LOOKUP_PREFIX.sub("", message_text, count=1)
            )
            key = _normalize_name(name)
            ids = catalog["by_norm"].get(catalog["redirects"].get(key, key))
            if ids:
                return catalog["by_id"][ids[0]]["title"], True
            return "", False
        for term_norm, title in catalog.get("match_terms", []):
            if len(term_norm) >= 2 and term_norm in normalized_message:
                return title, True

        candidate = _extract_item_from_message(message_text)
        if not candidate:
            return "", False
        resolved = self._resolve_candidates(catalog, candidate)
        if resolved["exact"] or resolved["variants"] or resolved["fuzzy"]:
            return candidate, True
        return "", False

    async def initialize(self):
        await self._start_watch()

    async def terminate(self):
        await self._stop_watch()

    @filter.regex(WATCH_PREFIX, priority=100)
    async def group_watch(self, event: AstrMessageEvent):
        """在发起请求的 QQ 群内限时蹲守。"""
        group, user = str(event.get_group_id()), str(event.get_sender_id())
        if (
            event.get_platform_name() != "aiocqhttp"
            or not group.isdigit()
            or not user.isdigit()
            or user == str(event.get_self_id())
            or event.is_private_chat()
        ):
            return
        text = self._get_current_message_text(event).strip()
        if not re.match(WATCH_PREFIX, text):
            return
        event.should_call_llm(True)
        yield event.plain_result(
            self._watch_command(group, user, text, event.get_platform_id())
        )
        event.stop_event()

    async def _watch_fetch(self, session, title):
        item_id = self._watch_catalog()["by_norm"][_normalize_name(title)][0]
        base = (self._read_meta() or {}).get("api_base", DEFAULT_API_BASE)
        primary, extra = await asyncio.gather(
            self._fetch_api(
                session, base, "/v1/consign", {"item": str(item_id), "sort": "new"}
            ),
            self._sanha_rows(session, title, item_id, "consignment", first_page=True),
            return_exceptions=True,
        )
        rows = list(primary.get("l") or []) if isinstance(primary, dict) else []
        if isinstance(extra, list):
            rows.extend(extra)
        if isinstance(primary, Exception) or isinstance(extra, Exception):
            logger.warning(f"[{PLUGIN_NAME}] 蹲守 {title} 有数据源不可用，本轮不重试")
        return self._parse_consign_codes({"l": rows}, item_id)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def direct_star_code_query(self, event: AstrMessageEvent):
        """Handle explicit star-code requests without sending history to the LLM."""
        if not getattr(event, "is_at_or_wake_command", False):
            return

        message_text = self._get_current_message_text(event)
        if (
            not message_text
            or re.match(WATCH_PREFIX, message_text)
            or message_text.startswith("/")
        ):
            return

        # 指令形式由星码指令处理器接管，这里不再重复回复。
        if re.match(r"^(?:星码|星空码)(?:\s|$)", message_text):
            return

        # 结构化扩展查询优先于原有的自然语言匹配。
        extended = await self._handle_extended_text(message_text)
        if extended is not None:
            event.should_call_llm(True)
            yield event.plain_result(extended)
            event.stop_event()
            return

        direct = _is_direct_query_message(
            message_text, self.quality_words, bool(self.purple_grades)
        )
        if not direct and not self._option("bare_item", False):
            return
        item_name = ""
        try:
            async with aiohttp.ClientSession(
                headers=self._headers, trust_env=True
            ) as session:
                catalog, _meta = await self._get_catalog(session)
                if direct:
                    item_name, handled = self._find_direct_item(catalog, message_text)
                else:
                    key = _normalize_name(message_text)
                    ids = catalog["by_norm"].get(catalog["redirects"].get(key, key))
                    if not ids or key in DIRECT_MATCH_DENYLIST:
                        return
                    item_name, handled = catalog["by_id"][ids[0]]["title"], True
                if not handled:
                    return
                if item_name:
                    reply = await self._search(session, item_name, for_tool=False)
                else:
                    reply = "没有识别到完整品种名，请发「丰硕水稻」或「奇异蓝莓」这样的完整名称。"
        except TimeoutError:
            logger.warning(f"[{PLUGIN_NAME}] 直接查询超时")
            reply = "查询失败：连接星布终端超时，请稍后再试。"
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 直接查询失败: {type(exc).__name__}")
            reply = "查询失败：暂时无法访问星布终端，请稍后再试。"

        # 阻止 AstrBot 默认的 LLM 请求；这条消息只看当前文本，不读取群聊历史。
        event.should_call_llm(True)
        yield event.plain_result(reply)
        event.stop_event()

    # ------------------------------------------------------------------
    # Structured command: /星码
    # ------------------------------------------------------------------
    @filter.command("星码", alias={"星空码"})
    async def star_code_command(self, event: AstrMessageEvent):
        """按颜色、系列或批量方式查询星空码。"""
        if not self._option("extended_enabled", True):
            event.should_call_llm(True)
            yield event.plain_result(
                "「星码」指令已停用，请直接发送物品名查询星空码。"
            )
            event.stop_event()
            return
        text = strip_command_name(event.get_message_str())
        reply: str | None = None
        if text:
            reply = await self._handle_extended_text(text)
        if reply is None:
            reply = await self._search_named(text)
        event.should_call_llm(True)
        yield event.plain_result(reply)
        event.stop_event()

    async def _search_named(self, text: str) -> str:
        """指令没有结构化条件时，按普通物品名查询。"""
        cleaned = _clean_item_query(text)
        if not cleaned:
            return "请提供要查询的物品名、颜色或系列，例如「星码 颜色 白」。"
        try:
            async with aiohttp.ClientSession(
                headers=self._headers, trust_env=True
            ) as session:
                return await self._search(session, cleaned, for_tool=False)
        except TimeoutError:
            logger.warning(f"[{PLUGIN_NAME}] 指令查询超时")
            return "查询失败：连接星布终端超时，请稍后再试。"
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 指令查询失败: {type(exc).__name__}")
            return "查询失败：暂时无法访问星布终端，请稍后再试。"

    # ------------------------------------------------------------------
    # LLM tool
    # ------------------------------------------------------------------

    @filter.llm_tool(name="search_xbgd_shop_codes")
    async def search_xbgd_shop_codes(
        self, event: AstrMessageEvent, item_name: str
    ) -> str:
        """查询星布谷地指定物品在格连商店和寄售中的星空码（星球码）。

        用户问到某物品、种子、家具或服饰的“星空码”“星球码”，或者问“格连商店哪里有卖
        某物品”“哪里能买到某物品”“寄售哪里有某物品”时调用此工具。回复时不要附加网址或链接。
        紫色品质请传入“紫色土豆”这样的完整名称，按插件设置联查各品质。实时查询该物品今日格连商店在售和配置时间范围内寄售的星空码。

        Args:
            item_name(string): 要查询的物品名称，例如“白色贝雷帽”“番茄种子”“香菇”。
        """
        if not isinstance(item_name, str) or not item_name.strip():
            return "请提供要查询的物品名称。"

        cleaned = _clean_item_query(item_name)
        if not cleaned:
            return "物品名称不能为空，请告诉要查询的具体物品名。"

        try:
            async with aiohttp.ClientSession(
                headers=self._headers, trust_env=True
            ) as session:
                return await self._search(session, cleaned)
        except TimeoutError:
            logger.warning(f"[{PLUGIN_NAME}] 查询超时")
            return "查询失败：连接星布终端超时，请稍后再试。"
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 查询失败: {type(exc).__name__}")
            return "查询失败：暂时无法访问星布终端，请稍后再试。"
