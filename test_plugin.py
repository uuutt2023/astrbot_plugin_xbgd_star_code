"""离线回归测试。所有 QQ 消息和站点请求均为模拟。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from .extended import parse_extended_query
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
                        {
                            "id": 10,
                            "t": "白色贝雷帽",
                            "w": "{{服饰\n|类别=饰品\n|颜色=白色\n|所属套组=摩卡咖啡\n}}",
                        },
                        {
                            "id": 11,
                            "t": "黑色贝雷帽",
                            "w": "{{服饰\n|类别=饰品\n|颜色=黑色\n|所属套组=\n}}",
                        },
                        {
                            "id": 12,
                            "t": "蓝色外套",
                            "w": "{{服饰\n|类别=上装\n|颜色=蓝色、白色\n|所属套组=星空街\n}}",
                        },
                        {
                            "id": 13,
                            "t": "双色花束",
                            "w": "{{家具\n|类别=装饰物\n|颜色=白色、蓝色\n|所属套组=星空街\n}}",
                        },
                        {
                            "id": 14,
                            "t": "摩卡甜点",
                            "w": "{{食物\n|类别=甜点\n|颜色=棕色\n|所属套组=摩卡茶点\n}}",
                        },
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

    # ------------------------------------------------------------------
    # 结构化扩展查询
    # ------------------------------------------------------------------
    def test_extended_query_parsing(self):
        # 原有自然语言不能被当成结构化查询。
        self.assertIsNone(parse_extended_query("白色贝雷帽的星空码"))
        self.assertIsNone(parse_extended_query("紫色土豆"))
        self.assertIsNone(parse_extended_query("帮我找一下丰硕水稻"))

        color = parse_extended_query("查颜色 白")
        self.assertEqual(color["mode"], "filter")
        self.assertEqual(color["color"], "白")

        colon = parse_extended_query("颜色:白 查星空码")
        self.assertEqual(colon["color"], "白")

        series = parse_extended_query("查系列 摩卡咖啡")
        self.assertEqual(series["series"], "摩卡咖啡")

        both = parse_extended_query("颜色 白 系列 摩卡咖啡")
        self.assertEqual(both["color"], "白")
        self.assertEqual(both["series"], "摩卡咖啡")

        batch = parse_extended_query("批量查 土豆, 蓝莓, 水稻")
        self.assertEqual(batch["mode"], "batch_names")
        self.assertEqual(batch["payload"], "土豆, 蓝莓, 水稻")

        codes = parse_extended_query("批量码 ABCD1234, EFGH5678")
        self.assertEqual(codes["mode"], "batch_codes")

        # 裸标记必须独立成词，否则会误伤目录里以「系列」开头的物品名。
        self.assertIsNone(parse_extended_query("系列任务预设"))
        self.assertIsNone(parse_extended_query("颜色多彩的裙子"))
        self.assertEqual(
            parse_extended_query("查颜色白")["color"], "白"
        )

    def test_catalog_facets(self):
        p = self.plugin
        catalog = p._watch_catalog()
        self.assertIn("白", catalog["color_tokens"])
        self.assertIn("摩卡咖啡", catalog["series_tokens"])
        self.assertEqual(catalog["by_id"][12]["colors"], ["蓝色", "白色"])

    async def test_color_filter_hit_and_miss(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._fetch_item_codes = AsyncMock(
            return_value=(
                [{"code": "AAAAAA"}],
                [{"code": "BBBBBB", "timestamp": 100000}],
            )
        )

        hit = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "白",
                "series": "",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("白色贝雷帽", hit)
        self.assertIn("蓝色外套", hit)
        self.assertNotIn("黑色贝雷帽", hit)
        self.assertIn("AAAAAA", hit)

        miss = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "紫",
                "series": "",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("没有找到符合", miss)
        self.assertNotIn("Traceback", miss)

    async def test_series_filter(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._fetch_item_codes = AsyncMock(return_value=([{"code": "CCCCCC"}], []))

        hit = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "",
                "series": "摩卡咖啡",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("白色贝雷帽", hit)
        self.assertNotIn("黑色贝雷帽", hit)

        # 只给唯一前缀时自动补全成完整系列名。
        prefix = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "",
                "series": "摩卡咖",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("白色贝雷帽", prefix)

        miss = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "",
                "series": "不存在的套组",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("没有找到符合", miss)

    async def test_multi_color_and_ambiguous_series(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._fetch_item_codes = AsyncMock(return_value=([{"code": "GGGGGG"}], []))

        # 多个颜色取交集：双色花束同时有白色和蓝色，白色贝雷帽只有白色。
        both = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "白、蓝",
                "series": "",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("双色花束", both)
        self.assertNotIn("白色贝雷帽", both)

        # 前缀能对上多个系列时不乱猜。
        ambiguous = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "",
                "series": "摩卡",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("能对上多个系列", ambiguous)

        # 唯一前缀仍然自动补全。
        unique = await p._filter_search(
            None,
            catalog,
            "",
            {
                "color": "",
                "series": "摩卡茶",
                "name": "",
                "mode": "filter",
                "payload": "",
            },
        )
        self.assertIn("摩卡甜点", unique)

    async def test_batch_partial_failure(self):
        p = self.plugin
        catalog = p._watch_catalog()

        async def batch_one(session, catalog_arg, api_base, name):
            if name == "蓝莓":
                raise TimeoutError
            return {
                "name": name,
                "item": {"id": 3, "title": "土豆"},
                "shop_codes": [{"code": "DDDDDD"}],
                "consign_codes": [],
            }

        p._batch_one = batch_one
        reply = await p._batch_search(None, catalog, "", "土豆, 蓝莓, 水稻")
        self.assertIn("DDDDDD", reply)
        self.assertIn("土豆", reply)
        self.assertIn("查询失败", reply)
        self.assertIn("蓝莓", reply)

    async def test_batch_limit(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p.config = {"batch_max": 2}
        calls = []

        async def batch_one(session, catalog_arg, api_base, name):
            calls.append(name)
            return {
                "name": name,
                "item": {"id": 3, "title": name},
                "shop_codes": [{"code": "EEEEEE"}],
                "consign_codes": [],
            }

        p._batch_one = batch_one
        reply = await p._batch_search(None, catalog, "", "土豆, 蓝莓, 水稻")
        self.assertEqual(calls, ["土豆", "蓝莓"])
        self.assertIn("省略了 1 个", reply)

    async def test_reverse_lookup_not_supported(self):
        """两个数据源都没有「星空码 -> 物品」接口，只给出说明而不是假装能查。"""
        p = self.plugin
        catalog = p._watch_catalog()
        reply = await p._dispatch_extended(
            None,
            catalog,
            "",
            {
                "color": "",
                "series": "",
                "name": "",
                "mode": "batch_codes",
                "payload": "AAAAAA",
            },
        )
        self.assertIn("暂时不支持按星空码反查", reply)
        self.assertIn("批量查", reply)

    async def test_direct_handler_keeps_natural_language(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._get_catalog = AsyncMock(return_value=(catalog, {"api_base": ""}))
        p._search = AsyncMock(return_value="ok")

        e = SimpleNamespace(
            is_at_or_wake_command=True,
            get_messages=lambda: [],
            message_str="白色贝雷帽的星空码",
            should_call_llm=lambda flag: None,
            plain_result=str,
            stop_event=lambda: None,
        )
        self.assertEqual([r async for r in p.direct_star_code_query(e)], ["ok"])
        p._search.assert_called_once()
        self.assertEqual(p._search.await_args.args[1], "白色贝雷帽")

    async def test_direct_handler_uses_structured_query(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._get_catalog = AsyncMock(return_value=(catalog, {"api_base": ""}))
        p._fetch_item_codes = AsyncMock(return_value=([{"code": "FFFFFF"}], []))

        e = SimpleNamespace(
            is_at_or_wake_command=True,
            get_messages=lambda: [],
            message_str="查颜色 白",
            should_call_llm=lambda flag: None,
            plain_result=str,
            stop_event=lambda: None,
        )
        reply = [r async for r in p.direct_star_code_query(e)]
        self.assertEqual(len(reply), 1)
        self.assertIn("FFFFFF", reply[0])

    # ------------------------------------------------------------------
    # 两个新入口的行为
    # ------------------------------------------------------------------
    @staticmethod
    def _make_event(message: str):
        """模拟 AstrBot 事件：message_str 已去掉唤醒前缀。"""
        state = {"stopped": False}
        event = SimpleNamespace(
            is_at_or_wake_command=True,
            message_str=message,
            get_message_str=lambda: message,
            get_messages=lambda: [],
            should_call_llm=lambda flag: None,
            plain_result=str,
            stop_event=lambda: state.__setitem__("stopped", True),
        )
        return event, state

    async def test_star_code_command(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._get_catalog = AsyncMock(return_value=(catalog, {"api_base": ""}))
        p._fetch_item_codes = AsyncMock(return_value=([{"code": "HHHHHH"}], []))

        event, state = self._make_event("星码 颜色 白")
        replies = [r async for r in p.star_code_command(event)]
        self.assertEqual(len(replies), 1)
        self.assertIn("HHHHHH", replies[0])
        self.assertTrue(state["stopped"])

    async def test_command_falls_back_to_name_query(self):
        p = self.plugin
        p._search = AsyncMock(return_value="紫色品质查询结果：")
        event, state = self._make_event("星码 紫色土豆")
        replies = [r async for r in p.star_code_command(event)]
        self.assertEqual(replies, ["紫色品质查询结果："])
        self.assertEqual(p._search.await_args.args[1], "紫色土豆")
        self.assertTrue(state["stopped"])

    async def test_no_double_reply(self):
        p = self.plugin
        catalog = p._watch_catalog()
        p._get_catalog = AsyncMock(return_value=(catalog, {"api_base": ""}))
        p._fetch_item_codes = AsyncMock(return_value=([{"code": "IIIIII"}], []))
        p._search = AsyncMock(return_value="ok")

        for message in ["星码 颜色 白", "星空码 颜色 白", "星码", "星码 批量查 土豆"]:
            event, _ = self._make_event(message)
            replies = []
            replies.extend([r async for r in p.star_code_command(event)])
            replies.extend([r async for r in p.direct_star_code_query(event)])
            self.assertEqual(len(replies), 1, message)

    async def test_extended_can_be_disabled(self):
        p = self.plugin
        p.config = {"extended_enabled": False}
        p._fetch_item_codes = AsyncMock(return_value=([{"code": "JJJJJJ"}], []))
        p._search = AsyncMock(return_value="ok")

        event, _ = self._make_event("星码 颜色 白")
        replies = [r async for r in p.star_code_command(event)]
        self.assertIn("已停用", replies[0])

        event, _ = self._make_event("查颜色 白")
        replies = [r async for r in p.direct_star_code_query(event)]
        self.assertNotIn("JJJJJJ", " ".join(replies))
