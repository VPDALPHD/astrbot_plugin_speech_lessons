import asyncio
import importlib
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
main = importlib.import_module(ROOT.name + ".main")
clock = main.clock
timeline = main.timeline
ZONE = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 8, 23, tzinfo=ZONE)
OLD = "人类吃饭只拍照片，从来不描述味道。"
NEW = "人类吃饭时偶尔也会描述味道。"
QUOTE = "今天这碗面有点咸"
EMPTY = '{"items":[]}'


class TimelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.db = sqlite3.connect(self.path / "data_v4.db")
        self.addCleanup(self.db.close)
        self.db.execute(
            "CREATE TABLE platform_message_history(id INTEGER PRIMARY KEY,created_at TEXT,"
            "user_id TEXT,sender_id TEXT,content TEXT,is_active INTEGER DEFAULT 1)"
        )
        self.p = object.__new__(main.SpeechLessonsPlugin)
        self.p.config = {
            "guide_review_hour": 23,
            "guide_day_cut_hour": 4,
            "guide_record_targets": "specified",
            "guide_record_user_ids": "42",
            "guide_record_group_ids": "55",
            "owner_ids": "42",
        }
        self.p.context = SimpleNamespace(
            get_config=lambda: {"timezone": "Asia/Shanghai"}
        )
        self.p._runtime_enabled = True
        self.p._recent_activity = {}
        self.p._workers = {}
        self.p._buffers = {}
        self.p._learn_tasks = set()
        self.p._maint_task = None
        self.p._wake = asyncio.Event()
        self.p._labels_pending = True
        self.p._next_label_attempt = self.p._next_review_attempt = 0
        self.p.embed = SimpleNamespace(enabled=False)
        self.p._provider_id = AsyncMock(return_value="model")
        self.p._aesthetic_data_dir = lambda: str(self.path)
        self.p._now = lambda: NOW
        self.open_store()
        self.addCleanup(lambda: self.p.store.close())
        self.model = self.enterContext(
            patch.object(main.learner_mod, "_call_via_provider", new_callable=AsyncMock)
        )
        self.model.return_value = EMPTY

    def open_store(self):
        self.p.store = main.CardStore(str(self.path / "lessons.db"))
        self.p.store.migrate_entries(self.p._parse_lines)
        self.p.store.on_guide_change = self.p._request_labels

    def message(self, at, body, origin="qq:FriendMessage:42", sender="42", active=1):
        with self.db:
            self.db.execute(
                "INSERT INTO platform_message_history(created_at,user_id,sender_id,content,is_active) VALUES (?,?,?,?,?)",
                (
                    clock.sql_time(at),
                    origin,
                    sender,
                    json.dumps({"message": [body]}),
                    active,
                ),
            )

    async def test_upgrade_after_midnight_resume_and_late_inserts(self):
        with self.p.store._conn as db:
            db.execute("INSERT INTO guide_state VALUES ('review:2026-12-07',1)")
        self.message(NOW - timedelta(days=1, minutes=1), "已总结")
        self.message(NOW - timedelta(hours=22), "深夜照片")
        self.message(NOW - timedelta(hours=21), "第二次照片")
        self.message(NOW - timedelta(hours=2), "群聊消息", "qq:GroupMessage:55")
        self.message(NOW - timedelta(hours=1), "禁止取材", "qq:FriendMessage:43")
        self.message(NOW - timedelta(minutes=2), "撤回消息", active=0)
        self.message(NOW, "整点同秒")
        await self.p._maybe_daily_guide_review()
        prompts = [c.args[2] for c in self.model.await_args_list]
        self.assertEqual(len(prompts), 2)
        self.assertIn("观察日 2026-12-07", prompts[0])
        self.assertIn("2026-12-08 01:00", prompts[0])
        self.assertIn("60 分钟", prompts[0])
        self.assertIn("私聊1", prompts[0])
        self.assertIn("群聊2", prompts[1])
        self.assertNotIn("FriendMessage", str(prompts))
        for omitted in ("已总结", "禁止取材", "撤回消息", "整点同秒"):
            self.assertNotIn(omitted, str(prompts))
        self.p.store.close()
        self.open_store()
        await self.p._maybe_daily_guide_review()
        self.assertEqual(self.model.await_count, 2)
        self.message(NOW - timedelta(minutes=30), "迟到的记录")
        self.p._now = lambda: NOW + timedelta(days=2, hours=9)
        await self.p._maybe_daily_guide_review()
        self.assertEqual(self.model.await_count, 3)
        self.assertIn("迟到的记录", self.model.await_args.args[2])
        self.assertIn("整点同秒", self.model.await_args.args[2])
        self.assertNotIn("深夜照片", self.model.await_args.args[2])
        self.assertFalse(self.p._review_due(self.p._now()))

    async def test_failed_batch_retries_atomically_manual_rewrite_independent(self):
        self.message(NOW - timedelta(minutes=10), "猫" * 700)
        self.p.config["guide_review_max_input"] = 500
        self.model.side_effect = ['{"items":["人类喜欢猫。"]}', "bad"]
        await self.p._maybe_daily_guide_review()
        self.assertEqual(self.p.store.review_progress(), ("", None, None))
        self.assertEqual(self.p.store.guide_snapshot()[1], [])
        self.model.side_effect = ['{"items":["人类喜欢猫。"]}', EMPTY]
        await self.p._maybe_daily_guide_review()
        cursor = self.p.store.review_progress()
        self.assertEqual(cursor[0], "2026-12-08")
        self.model.side_effect = [EMPTY, '{"items":["人类很在意猫。"]}']
        await self.p._run_today_page("2026-12-08", full_rewrite=True)
        self.assertEqual(self.p.store.review_progress(), cursor)
        self.assertEqual(self.p.store.guide_snapshot()[1][0]["text"], "人类很在意猫。")

    async def test_revisions_are_grounded_linked_and_stay_in_place(self):
        ids = self.p.store.change_entries(
            "2026-12-07",
            [
                {"kind": "item", "text": OLD},
                {"kind": "item", "text": "人类吃饭从不描述面条。"},
                {"kind": "note", "text": "昨晚收笔"},
            ],
            append=True,
        )
        self.message(NOW - timedelta(hours=1), "吃饭时拍照片，也会描述味道。" + QUOTE)
        self.model.return_value = json.dumps(
            {
                "items": ["人类吃面时会聊咸淡。"],
                "reviews": [
                    {"id": ids[1], "action": "strike", "quote": "这是假原话"},
                    {"id": ids[2], "action": "strike", "quote": QUOTE},
                    {
                        "id": ids[0],
                        "action": "update",
                        "text": NEW,
                        "quote": QUOTE,
                        "related": "人类吃面时会聊咸淡。",
                    },
                ],
            }
        )
        await self.p._maybe_daily_guide_review()
        rows = self.p.store.guide_snapshot()[1]
        self.assertEqual([r["id"] for r in rows[:3]], ids)
        self.assertEqual(rows[0]["text"], NEW)
        self.assertEqual(rows[1]["kind"], "item")
        self.assertEqual(rows[2]["kind"], "note")
        info = self.p.store.review_evidence()[ids[0]]
        self.assertEqual(info["contradicted"], 1)
        self.assertEqual(info["related"], str(rows[3]["id"]))
        self.assertEqual(
            self.p.store._conn.execute(
                "SELECT prior_text FROM guide_evidence"
            ).fetchone()[0],
            OLD,
        )
        self.message(NOW + timedelta(hours=15), "吃饭也会描述味道。" + QUOTE)
        self.p._now = lambda: NOW + timedelta(days=1)
        self.model.return_value = json.dumps(
            {
                "items": [],
                "reviews": [
                    {"id": ids[0], "action": "confirm", "quote": QUOTE},
                    {"id": ids[1], "action": "strike", "quote": QUOTE},
                ],
            }
        )
        await self.p._maybe_daily_guide_review()
        self.assertEqual(self.p.store.review_evidence()[ids[0]]["confirmed"], 1)
        self.assertEqual(self.p.store.guide_snapshot()[1][1]["kind"], "struck")

    async def test_during_generation_a_concurrent_edit_wins(self):
        self.message(NOW - timedelta(minutes=1), "有一条新观察")

        def edit(*args):
            self.p.store.change_entries(
                "2026-12-08", [{"kind": "item", "text": OLD}], append=True
            )
            return '{"items":["不能覆盖人工改动"]}'

        self.model.side_effect = edit
        with self.assertRaises(ValueError):
            await self.p._maybe_daily_guide_review()
        self.assertEqual(self.p.store.review_progress(), ("", None, None))
        self.assertEqual(self.p.store.guide_snapshot()[1][0]["text"], OLD)

    async def test_late_items_precede_footer_and_new_day(self):
        self.p.store.change_entries(
            "2026-12-07", [{"kind": "note", "text": "收笔"}], append=True
        )
        self.p.store.change_entries(
            "2026-12-08", [{"kind": "item", "text": "今天"}], append=True
        )
        self.p.store.change_entries(
            "2026-12-07", [{"kind": "item", "text": "昨夜"}], append=True
        )
        self.assertEqual(
            [r["text"] for r in self.p.store.guide_snapshot()[1]],
            ["昨夜", "收笔", "今天"],
        )

    async def test_scheduler_wakes_on_write_and_stops_cleanly(self):
        self.p._now = lambda: NOW - timedelta(hours=3)
        ready = asyncio.Event()
        classified = asyncio.Event()
        pending = self.p.store.journal_unclassified_texts

        def read_pending():
            ready.set()
            return pending()

        async def classify(*args):
            classified.set()
            return '{"interaction":[true]}'

        self.p.store.journal_unclassified_texts = read_pending
        self.model.side_effect = classify
        await self.p.initialize()
        try:
            await asyncio.wait_for(ready.wait(), 2)
            self.model.assert_not_awaited()
            self.p.store.change_entries(
                "2026-12-08", [{"kind": "item", "text": OLD}], append=True
            )
            await asyncio.wait_for(classified.wait(), 2)
            self.assertTrue(self.p.store.guide_snapshot(True)[1])
            self.model.assert_awaited_once()
        finally:
            await self.p.terminate()
        self.assertFalse(self.p._workers)

    async def test_bot_account_and_tool_traces_cannot_supply_evidence(self):
        self.message(NOW - timedelta(minutes=2), QUOTE)
        with self.db:
            self.db.execute(
                "UPDATE platform_message_history SET content=?",
                (
                    json.dumps(
                        {
                            "type": "bot",
                            "message": [
                                {"type": "plain", "text": QUOTE},
                                {"type": "think", "text": "hidden"},
                                {"type": "tool_call", "text": "hidden tool"},
                            ],
                        }
                    ),
                ),
            )
        blocks, _ = self.p._review_material("2026-12-08", NOW, False)
        self.assertIn("[她]", blocks[0].text)
        self.assertNotIn("hidden", blocks[0].text)
        self.assertFalse(blocks[0].evidence)

    async def test_owner_activity_excludes_commands_other_senders_and_repeat_messages(
        self,
    ):
        self.p.config["capture_enabled"] = False
        event = SimpleNamespace(get_sender_id=lambda: "42", message_str="我去看电影")
        await self.p.capture_lesson(event)
        self.p._now = lambda: NOW + timedelta(minutes=1)
        await self.p.capture_lesson(event)
        event.message_str = "/教 列表"
        await self.p.capture_lesson(event)
        event.message_str = "别人的消息"
        event.get_sender_id = lambda: "99"
        await self.p.capture_lesson(event)
        count = self.p.store._conn.execute(
            "SELECT COUNT(*) FROM activity_minutes"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    async def test_early_review_hour_uses_calendar_slot_and_journal_cut(self):
        self.p.config["guide_review_hour"] = 1
        self.p._now = lambda: NOW + timedelta(hours=2)
        self.message(NOW + timedelta(hours=1), "凌晨拍照")
        self.model.return_value = '{"items":["人类凌晨还会拍照片。"]}'
        await self.p._maybe_daily_guide_review()
        self.assertEqual(self.p.store.review_progress()[0], "2026-12-09")
        self.assertEqual(self.p.store.guide_snapshot()[1][0]["day"], "2026-12-08")
        self.assertFalse(self.p._review_due(NOW + timedelta(hours=14)))

    def test_legacy_guide_migrates_using_host_day_cut(self):
        path = str(self.path / "legacy.db")
        old = main.CardStore(path)
        with old._conn as db:
            db.execute(
                "INSERT OR REPLACE INTO guide(id,content,updated_at) VALUES (1,?,?)",
                ("1. " + OLD, (NOW + timedelta(hours=3)).timestamp()),
            )
        old.close()
        store = main.CardStore(path, zone=ZONE, day_cut=4)
        self.addCleanup(store.close)
        store.migrate_entries(self.p._parse_lines)
        self.assertEqual(store.guide_snapshot()[1][0]["day"], "2026-12-08")

    async def test_scheduler_starts_both_jobs_once(self):
        self.p.config["guide_review_hour"] = 21
        self.p._now = lambda: NOW - timedelta(hours=2)
        self.p.embed = SimpleNamespace(enabled=True)
        ran = asyncio.Event()
        attempts = []

        async def vectors():
            attempts.append("vectors")
            ran.set()

        self.p._maybe_daily_vector_backfill = vectors
        self.message(NOW - timedelta(hours=3), "我回来了")
        await self.p.initialize()
        try:
            await asyncio.wait_for(ran.wait(), 2)
            self.assertEqual(self.p.store.review_progress()[0], "2026-12-08")
            self.p._request_labels()
            await asyncio.sleep(0)
            self.model.assert_awaited_once()
            self.assertEqual(attempts, ["vectors"])
        finally:
            await self.p.terminate()

    def test_calendar_dst_and_activity(self):
        start, end = clock.day_bounds("2026-03-08", 0, ZoneInfo("America/New_York"))
        self.assertEqual(end.timestamp() - start.timestamp(), 23 * 3600)
        self.assertEqual(clock.journal_day(NOW + timedelta(hours=4), 4), "2026-12-08")
        self.assertEqual(clock.journal_day(NOW + timedelta(hours=5), 4), "2026-12-09")
        self.assertEqual(clock.host_zone(self.p.context), ZONE)
        start = self.p.store._conn.execute(
            "SELECT value FROM guide_state WHERE key='activity_since'"
        ).fetchone()[0]
        self.assertEqual(self.p.store.experience().elapsed(start - 100, start), 100)
        self.assertAlmostEqual(
            self.p.store.experience().elapsed(start, start + 86400), 0.6 * 86400
        )
        for i in range(160):
            self.p.store.record_activity(start + 60 * (i + 1), "2026-12-08")
        self.assertAlmostEqual(
            self.p.store.experience().elapsed(start, start + 86400), 1.4 * 86400
        )
        self.assertEqual(
            timeline.extract(
                {"type": "image", "data": {"url": "private", "caption": "猫"}}
            ),
            "［图片：猫］",
        )
        self.assertEqual(
            timeline.extract({"type": "video", "data": {"file": "private"}}), "［视频］"
        )
