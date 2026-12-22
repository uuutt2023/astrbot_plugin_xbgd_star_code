"""QQ群限时蹲守。按物品合并轮询，按机器人、群和发起人隔离提醒。"""

import asyncio
import json
import math
import os
import re
import time

import aiohttp

from astrbot.api import logger

WATCH_PREFIX = r"^(?:我的蹲守|查看蹲守|蹲守列表|(?:取消|停止)蹲守?|(?:请|麻烦)?(?:帮我|帮忙|给我)?蹲(?:守|一下|一蹲|下)?)"


class WatchMixin:
    @property
    def poll_interval(self):
        return max(5, self._integer("poll_minutes", 10)) * 60

    @property
    def watch_duration(self):
        return max(self.poll_interval, self._integer("watch_minutes", 60) * 60)

    @property
    def watch_limit(self):
        return self._integer("watch_limit", 0, 0) or self.consign_limit

    async def _start_watch(self):
        self._watch_path = self.data_dir / "group_watches.json"
        self._watches = {}
        self._next_check = {}
        if self._watch_path.exists():
            state = json.loads(self._watch_path.read_text(encoding="utf-8"))
            self._watches = {
                k: v
                for k, v in state["watches"].items()
                if v.get("platform") and v["end"] > time.time()
            }
            self._next_check = state["next"]
        self._watch_wake = asyncio.Event()
        self._watch_task = asyncio.create_task(self._watch_loop())

    async def _stop_watch(self):
        task = getattr(self, "_watch_task", None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _save_watches(self):
        tmp = self._watch_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {"watches": self._watches, "next": self._next_check}, ensure_ascii=False
            ),
            encoding="utf-8",
        )
        os.replace(tmp, self._watch_path)

    def _watch_catalog(self):
        # 只使用本地目录，创建订阅不触发网站请求。
        stamp = self.snapshot_path.stat().st_mtime
        if self._catalog is None or self._catalog_mtime != stamp:
            self._catalog = self._build_catalog(
                json.loads(self.snapshot_path.read_text(encoding="utf-8")),
                self.color_field,
                self.series_fields,
            )
            self._catalog_mtime = stamp
        return self._catalog

    def _watch_command(self, group, user, text, platform):
        now = int(time.time())
        prefix = f"{platform}:{group}:{user}:"
        own = [
            k
            for k, w in self._watches.items()
            if k.startswith(prefix) and w["end"] > now
        ]
        if text in ("蹲守列表", "我的蹲守", "查看蹲守"):
            return (
                "本群正在蹲守：\n"
                + "\n".join(
                    f"{self._watches[k]['name']}（剩余{math.ceil((self._watches[k]['end'] - now) / 60)}分钟）"
                    for k in own
                )
                if own
                else "你在本群暂无蹲守。"
            )
        cancel = text.startswith(("取消蹲", "停止蹲"))
        name = re.sub(WATCH_PREFIX, "", text, count=1).strip(" ：:，,。！!？?~～")
        name = re.sub(r"(?:的)?(?:寄售码|星空码|星球码|寄售)$", "", name).strip()
        name = re.sub(r"^紫色(?:品质)?的?", "紫色", name)
        if cancel:
            keys = [
                k
                for k in own
                if not name or name == "全部" or self._watches[k]["name"] == name
            ]
            for k in keys:
                self._watches.pop(k)
            self._save_watches()
            self._watch_wake.set()
            return (
                f"已取消本群的 {len(keys)} 项蹲守。" if keys else "没有找到对应的蹲守。"
            )
        if not self._option("watch_enabled", True):
            return "群聊蹲守已关闭。"
        if not name:
            return "请发「帮我蹲一下紫色土豆」，每次指定一种物品。"
        if not self.snapshot_path.exists():
            return "本地物品目录还未准备好，请先正常查询一次。"
        catalog = self._watch_catalog()
        crop = self._purple_crop(catalog, name)
        if crop and name == "紫色" + crop:
            titles = [g + crop for g in self.purple_grades]
        else:
            ids = self._resolve_candidates(catalog, name)["exact"]
            if not ids:
                return "没找到这个物品，请发完整名称，例如「帮我蹲一下紫色土豆」。"
            name = ids[0]["title"]
            titles = [name]
        key = prefix + name
        if key in own:
            return f"已经在蹲守{name}，不会重复订阅。"
        self._watches[key] = {
            "platform": platform,
            "group": group,
            "user": user,
            "name": name,
            "titles": titles,
            "start": now,
            "end": now + self.watch_duration,
            "seen": [],
        }
        for title in titles:
            self._next_check[title] = (
                max(now + self.poll_interval, self._next_check.get(title, 0))
                if not any(
                    title in w["titles"] and w["end"] > now
                    for k, w in self._watches.items()
                    if k != key
                )
                else self._next_check.get(title, now + self.poll_interval)
            )
        self._save_watches()
        self._watch_wake.set()
        return f"已蹲守{'、'.join(titles)}，持续{self.watch_duration // 60}分钟。约每{self.poll_interval // 60}分钟查一次，有新寄售码就在本群 @ 你。"

    async def _watch_tick(self, now):
        if not self._option("watch_enabled", True):
            return
        # 同一品种跨群只查一次。最后一轮允许调度延迟，但仅收录订阅期内上架的码。
        due = {
            t
            for w in self._watches.values()
            if w["end"] + 60 >= now
            for t in w["titles"]
            if self._next_check.get(t, 0) <= now + (5 if w["end"] <= now else 0)
        }
        for t in due:
            self._next_check[t] = now + self.poll_interval
        self._save_watches()
        found = {}
        async with aiohttp.ClientSession(
            headers=self._headers, trust_env=True
        ) as session:
            for title in sorted(due):
                try:
                    found[title] = await self._watch_fetch(session, title)
                except Exception as exc:
                    logger.warning(f"[星空码] 蹲守查询失败: {type(exc).__name__}")
        batches = {}
        for key, w in list(self._watches.items()):
            if w["end"] + 60 < now:
                continue
            for title in w["titles"]:
                for row in found.get(title, []):
                    token = title + ":" + row["code"]
                    if (
                        w["start"] < row["timestamp"] <= w["end"]
                        and token not in w["seen"]
                    ):
                        batch = batches.setdefault(
                            (w["platform"], w["group"], w["user"]), {}
                        )
                        batch.setdefault(token, (row, title, []))[2].append(key)
        for (platform, group, user), batch in batches.items():
            active = [
                (token, row, title, keys)
                for token, (row, title, keys) in batch.items()
                if any(k in self._watches for k in keys)
            ]
            if not active:
                continue
            active.sort(key=lambda x: x[1]["timestamp"], reverse=True)
            lines = [" 蹲到了新寄售码！"]
            for _, row, title, _ in active[: self.watch_limit]:
                minutes = max(0, (int(time.time()) - row["timestamp"]) // 60)
                age = f"{minutes}分钟前上架" if minutes else "刚刚上架"
                qty = (
                    f" ×{row['quantity']}"
                    if self._option("show_quantity", True) and row.get("quantity")
                    else ""
                )
                suffix = f"（{age}）" if self._option("show_age", True) else ""
                lines.append(f"{title} {row['code']}{qty}{suffix}")
            if len(active) > self.watch_limit:
                lines.append(f"共{len(active)}个，仅显示最新{self.watch_limit}个。")
            try:
                bot = self.context.get_platform_inst(platform).bot
                await asyncio.wait_for(
                    bot.call_action(
                        "send_group_msg",
                        group_id=int(group),
                        message=[
                            {"type": "at", "data": {"qq": user}},
                            {"type": "text", "data": {"text": "\n".join(lines)}},
                        ],
                    ),
                    timeout=12,
                )
            except Exception as exc:
                logger.warning(f"[星空码] 蹲守提醒发送失败: {type(exc).__name__}")
                continue
            for token, _, _, keys in active:
                for k in keys:
                    if k in self._watches:
                        self._watches[k]["seen"].append(token)
            self._save_watches()
        self._watches = {k: w for k, w in self._watches.items() if w["end"] > now}
        self._next_check = {t: v for t, v in self._next_check.items() if v > now}
        self._save_watches()

    async def _watch_loop(self):
        while True:
            self._watch_wake.clear()
            if not self._watches or not self._option("watch_enabled", True):
                await self._watch_wake.wait()
                continue
            now = int(time.time())
            next_time = min(
                min(w["end"], *(self._next_check.get(t, now) for t in w["titles"]))
                for w in self._watches.values()
            )
            if next_time > now:
                try:
                    await asyncio.wait_for(self._watch_wake.wait(), next_time - now)
                except TimeoutError:
                    pass
                continue
            try:
                await self._watch_tick(now)
            except Exception as exc:
                logger.warning(f"[星空码] 蹲守调度失败: {type(exc).__name__}")
                await asyncio.sleep(self.poll_interval)
