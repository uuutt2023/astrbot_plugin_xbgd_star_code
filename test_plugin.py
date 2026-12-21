"""离线回归测试。所有 QQ 消息和站点请求均为模拟。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from .main import XbgdStarCodePlugin


class PluginTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        p = self.plugin = XbgdStarCodePlugin.__new__(XbgdStarCodePlugin)
        p.data_dir = Path(temp.name)
        p.snapshot_path = p.data_dir / "snapshot.json"
        p.snapshot_path.write_text(
            json.dumps(
                {
                    "pages": [
                        {"id": 1, "t": "丰硕土豆"},
                        {"id": 2, "t": "奇异土豆"},
                        {"id": 3, "t": "土豆"},
                    ]
                }
            )
        )
        p._catalog = None
        p._headers = {}
        p.config = {}
        self.bot = SimpleNamespace(call_action=AsyncMock())
        p.context = SimpleNamespace(
            get_platform_inst=lambda platform: (
                SimpleNamespace(bot=self.bot) if platform == "test" else None
            )
        )

    def test_quality(self):
        p = self.plugin
        catalog = p._watch_catalog()
        self.assertEqual(
            p._find_direct_item(catalog, "我要找紫色品质的土豆"), ("紫色土豆", True)
        )
        self.assertEqual(p._find_direct_item(catalog, "丰硕土豆"), ("丰硕土豆", True))

    def test_consign(self):
        p = self.plugin
        n = 100000
        rows = [
            ["AAAAAA", [[1]], n - 80],
            ["AAAAAA", [[1]], n - 5],
            ["BBBBBB", [[2], [1]], n, None, None, None, [n, n - 7200]],
            ["CCCCCC", [[1]], n - 7201],
            ["DDDDDD", [[1, 2, 0, "", 1]], n - 10],
            ["DDDDDD", [[1]], n],
            ["EEEEEE", [[2, 2, 0, "", 1], [1]], n - 120],
        ]
        with patch("time.time", return_value=n):
            codes = p._parse_consign_codes({"l": rows}, 1)
            self.assertEqual([x["code"] for x in codes], ["AAAAAA", "EEEEEE", "BBBBBB"])
            p.config = {"consign_limit": 2}
            reply = p._format_found(
                {"results": [{"item": {"title": "土豆"}, "consign_codes": codes}]},
                for_tool=False,
            )
            self.assertIn("2分钟前上架", reply)
            self.assertNotIn("BBBBBB", reply)
            self.assertNotIn("http", reply)

    async def test_watch(self):
        p = self.plugin
        await p.initialize()
        await p.terminate()
        with patch("time.time", return_value=100000):
            for group, user in [("11", "33"), ("22", "44"), ("11", "55")]:
                p._watch_command(group, user, "帮我蹲一下紫色土豆", "test")
            p._watch_command("11", "55", "取消蹲守紫色土豆", "test")
            await p.initialize()
            await p.terminate()
            self.assertEqual(len(p._watches), 2)

        async def fetch(session, title):
            return (
                [
                    {"code": "OLD111", "timestamp": 99999},
                    {"code": "NEW111", "timestamp": 100030},
                ]
                if title == "丰硕土豆"
                else []
            )

        p._watch_fetch = AsyncMock(side_effect=fetch)
        for now in range(100000, 103601, 300):
            with patch("time.time", return_value=now):
                await p._watch_tick(now)
        self.assertEqual(p._watch_fetch.await_count, 12)
        self.assertEqual(self.bot.call_action.await_count, 2)
        for call in self.bot.call_action.await_args_list:
            message = call.kwargs["message"]
            self.assertEqual(
                message[0]["data"]["qq"], {11: "33", 22: "44"}[call.kwargs["group_id"]]
            )
            self.assertNotIn("OLD111", str(message))
            self.assertIn("NEW111", str(message))
        self.assertFalse(p._watches)

    async def test_configurable_watch(self):
        p = self.plugin
        p.config = {
            "watch_enabled": False,
            "watch_minutes": 90,
            "poll_minutes": 15,
            "watch_limit": 3,
            "purple_grades": "奇异",
        }
        await p.initialize()
        await p.terminate()

        def start():
            return p._watch_command("1", "2", "帮我蹲一下紫色土豆", "test")

        self.assertIn("关闭", start())
        p.config["watch_enabled"] = True
        self.assertIn("每15分钟", start())
        w = next(iter(p._watches.values()))
        self.assertEqual(w["titles"], ["奇异土豆"])
        self.assertEqual(w["end"] - w["start"], 5400)
        self.assertEqual(p.watch_limit, 3)
        p.config["poll_minutes"] = 1
        self.assertEqual(p.poll_interval, 300)

    async def test_source_and_display(self):
        p = self.plugin
        p.config = {
            "source": "仅星光小站",
            "sold_threshold": 2,
            "show_age": False,
            "show_price": False,
            "show_quantity": False,
            "shop_limit": 1,
        }
        self.assertEqual(await p._fetch_api(None, "", "", {}), {"l": []})
        p.config["source"] = "仅星布终端"
        self.assertEqual(await p._sanha_rows(None, "土豆", 1, "shop"), [])
        with patch("time.time", return_value=100000):
            codes = p._parse_consign_codes(
                {
                    "l": [
                        ["AAAAAA", [[1, 5, 12, "", 1]], 99990],
                        ["BBBBBB", [[1, 2, 12, "", 2]], 99998],
                    ]
                },
                1,
            )
            self.assertEqual([c["code"] for c in codes], ["AAAAAA"])
            result = p._format_found(
                {
                    "results": [
                        {
                            "item": {"title": "土豆"},
                            "shop_codes": [{"code": "CCCCCC"}, {"code": "DDDDDD"}],
                            "consign_codes": codes,
                        }
                    ]
                },
                for_tool=False,
            )
            self.assertIn("AAAAAA", result)
            for value in ["上架", "碎钱", "×", "DDDDDD"]:
                self.assertNotIn(value, result)

    async def test_exact_name_shortcut(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._get_catalog = AsyncMock(return_value=(catalog, {}))
        p._search = AsyncMock(return_value="ok")
        e = SimpleNamespace(
            is_at_or_wake_command=True,
            get_messages=lambda: [],
            message_str="土豆",
            should_call_llm=lambda flag: None,
            plain_result=str,
            stop_event=lambda: None,
        )
        self.assertEqual([r async for r in p.direct_star_code_query(e)], [])
        p.config["bare_item"] = True
        self.assertEqual([r async for r in p.direct_star_code_query(e)], ["ok"])
        e.message_str = "今天吃了土豆"
        self.assertEqual([r async for r in p.direct_star_code_query(e)], [])
