import importlib
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
main = importlib.import_module(ROOT.name + ".main")
DAY = 86400
NOW = 1800000000
SCENE = "朋友在聚会上被夸奖"
RULE = "接住好意再聊具体表现"
EXAMPLE = "听着就替你高兴"
OBS = "被夸奖时先笑着接住好意"


class RecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = str(Path(temp.name) / "cards.sqlite")
        self.p = object.__new__(main.SpeechLessonsPlugin)
        self.p.config = {"guide_recall_entries": 3}
        self.p._runtime_enabled = True
        self.p.embed = SimpleNamespace(enabled=False)
        self.p._last_reply = {}
        self.p._pending_notes = {}
        self.p._sent_card_replies = {}
        self.p.store = main.CardStore(self.db)
        self.addCleanup(lambda: self.p.store.close())
        self.p.store.migrate_entries(self.p._parse_lines)
        with patch("time.time", return_value=NOW):
            self.card, _ = self.p.store.add(scene=SCENE, good=EXAMPLE, bad="收到", principle=RULE)
            self.entry, = self.p.store.change_entries(
                "2026-12-08", [{"text": OBS, "kind": "item"}], append=True)

    async def test_fresh_faded_lookup_and_external_render(self):
        with patch("time.time", return_value=NOW):
            self.assertIn(EXAMPLE, self.p.render_style_block("朋友刚得到表扬")[0])
            self.assertIn(OBS, (await self.p.render_block_async("表扬"))[0])
            self.assertEqual(self.p.render_style_block("天气预报"), ("", []))
        with patch("time.time", return_value=NOW + 60 * DAY):
            self.assertEqual(await self.p.render_block_async("表扬"), ("", []))
            block, ids = self.p.render_style_block(SCENE)
            self.assertEqual(ids, [self.card])
            self.assertIn(RULE, block)
            self.assertNotIn(EXAMPLE, block)
            self.assertNotIn("收到", block)
            self.assertEqual(self.p.store.by_id(self.card).use_count, 0)
            self.assertIn(EXAMPLE, self.p._lookup_card(f"#{self.card}"))
            self.assertIn(OBS, self.p._journal_block_sync(OBS))
            self.p.config["guide_recall_entries"] = 0
            self.assertEqual(self.p._journal_block_sync(OBS), "")
            _, entries = self.p._visible_entries()
            self.assertEqual(self.p._lookup_entries("接住好意", entries, 20)[0]["id"], self.entry)
            self.p.store.archive(self.card)
            self.assertEqual(self.p.pick_cards_for(SCENE), [])
            self.assertIn("已归档", self.p._lookup_card(EXAMPLE))
            self.assertIn("收到", self.p._lookup_card(f"#{self.card}"))

    async def test_real_chat_rehearsal_spacing_and_revision(self):
        from astrbot.core.provider.entities import ProviderRequest
        extra = {}
        sent = SimpleNamespace(get_plain_text=lambda: "先吃饭")
        event = SimpleNamespace(message_str="表扬", unified_msg_origin="test:private:1",
                                set_extra=extra.__setitem__, get_extra=extra.get,
                                _has_send_oper=True, get_result=lambda: sent)

        def row():
            return self.p._visible_entries(memory=True)[1][0]

        async def turn(at, answer):
            sent.get_plain_text = lambda: answer
            with (
                patch("time.time", return_value=at),
                patch.object(main, "time", SimpleNamespace(time=lambda: at, monotonic=lambda: at)),
            ):
                req = ProviderRequest(prompt=event.message_str)
                await self.p.inject_cards(event, req)
                self.assertTrue(any(OBS in part.text for part in req.extra_user_content_parts))
                await self.p.remember_sent_cards(event)

        await turn(NOW, "先吃饭")
        self.assertEqual(row()["spoken_reps"], 0)
        await turn(NOW + 600, OBS)
        self.assertEqual(row()["spoken_reps"], 1)
        with patch("time.time", return_value=NOW + 660):
            self.p.store.rehearse_spoken_entries([row()])
        self.assertEqual(row()["spoken_reps"], 1)
        await turn(NOW + DAY, OBS)
        self.assertEqual(row()["spoken_reps"], 2)
        stale = row()
        self.p.store.change_entries("2026-12-08", [{**stale, "text": "改过的观察"}],
                                    original=[self.entry])
        self.p.store.rehearse_spoken_entries([stale])
        self.assertEqual(row()["spoken_reps"], 0)

    def test_review_and_correction_refresh_but_idle_settlement_does_not(self):
        with patch("time.time", return_value=NOW + 20 * DAY):
            self.p.store.apply_idle_decay(0, 0)
            self.p.store.update_fields(self.card, {"good": EXAMPLE})
            self.assertEqual(self.p.pick_cards_for("表扬"), [])
            self.p.store.feedback([self.card], positive=True)
            self.assertEqual(self.p.pick_cards_for("表扬")[0]["good"], EXAMPLE)
        with patch("time.time", return_value=NOW + 80 * DAY):
            self.assertEqual(self.p.pick_cards_for("表扬"), [])
            self.p.store.update_fields(self.card, {"good": "这句后来改过"})
            self.assertEqual(self.p.pick_cards_for("表扬")[0]["good"], "这句后来改过")

    async def test_private_lookup_commands_and_owner_boundary(self):
        self.p.config.update({"owner_ids": "42", "guide_autowrite_enabled": False})
        event = SimpleNamespace(message_str="", get_sender_id=lambda: "42", is_admin=lambda: True,
                                is_private_chat=lambda: True, plain_result=str)
        async def command(text):
            event.message_str = text
            return "\n".join([line async for line in self.p.cmd_teach(event)])

        self.p.store.archive(self.card)
        self.assertIn("已归档", await command("/教 查 " + EXAMPLE))
        self.assertIn(EXAMPLE, await command(f"/教 查 #{self.card}"))
        self.assertIn("收到", await self.p.list_speech_styles_tool(event, f"#{self.card}"))
        self.assertIn(OBS, await command(f"/教 查指南 #{self.entry}"))
        self.p.config["guide_record_scope"] = "interaction"
        self.assertNotIn(OBS, await command("/教 查指南 夸奖"))
        event.is_private_chat = lambda: False
        self.assertIn("私聊", await command("/教 查指南 夸奖"))
        event.get_sender_id = lambda: "999"
        event.is_admin = lambda: False
        self.assertIn("只有主人", await command("/教 查 " + EXAMPLE))
        self.assertIsNone(await self.p.list_speech_styles_tool(event, EXAMPLE))

    async def test_vector_only_old_match_and_weak_shared_cue(self):
        from unittest.mock import AsyncMock
        with patch("time.time", return_value=NOW):
            self.p.store.change_entries("2026-12-08", [{"kind": "item", "text": "夸奖别人要讲清来由"}],
                                        append=True)
            self.assertEqual(self.p._journal_block_sync("表扬"), "")
        self.p.embed = SimpleNamespace(enabled=True, model_label=lambda: "test",
                                       embed=AsyncMock(return_value=[1.0, 0.0]),
                                       embed_many=AsyncMock(side_effect=lambda texts: [
                                           [1.0, 0.0] if t == OBS else [0.0, 1.0] for t in texts]))
        with patch("time.time", return_value=NOW + 60 * DAY):
            block = await self.p._journal_block("掌声响起")
            self.assertIn(OBS, block)
            self.assertNotIn("夸奖别人要讲清来由", block)
            self.p.embed.embed.return_value = [0.6, -0.8]
            self.assertEqual(await self.p._journal_block("掌声响起"), "")

    def test_notes_visibility_and_explicit_full_lookup(self):
        rows = [{"text": "地铁停运后的心情", "kind": "note"},
                {"text": "划掉的地铁笑话", "kind": "struck"}]
        with patch("time.time", return_value=NOW):
            note, struck = self.p.store.change_entries("2026-12-08", rows, append=True)
            self.assertNotIn("划掉", self.p._journal_block_sync("地铁笑话"))
            _, entries = self.p._visible_entries()
            self.assertEqual({r["id"] for r in self.p._lookup_entries("地铁", entries, 20)}, {note, struck})
            self.p.config["guide_record_scope"] = "interaction"
            self.assertEqual(self.p._journal_block_sync(OBS), "")
            self.assertEqual(self.p._lookup_entries(f"#{note}", self.p._visible_entries()[1], 20), [])

    async def test_daily_backfill_runs_at_21_once_and_retries_the_next_day(self):
        self.p.config["guide_enabled"] = False
        self.p.embed = main.EmbeddingService(self.p)
        self.p._vector_cache_at = 123
        model = self.p.embed.model_label()
        existing, _ = self.p.store.add(scene="Already indexed", good="reply")
        archived, _ = self.p.store.add(scene="Archived", good="reply")
        self.p.store.update_fields(archived, {"status": "archived"})
        existing_vector = [0.25] * self.p.embed.dim
        self.p.store.save_vector(existing, existing_vector, model)
        vector = [0.5] * self.p.embed.dim
        original = self.p.store.by_id(self.card)
        with (
            patch.object(self.p.embed, "_embed_remote", AsyncMock(side_effect=[None, [vector]])) as remote,
            patch.object(main, "datetime") as clock,
        ):
            clock.now.return_value = datetime(2026, 12, 8, 20, 59)
            await self.p._maybe_daily_vector_backfill()
            remote.assert_not_awaited()

            clock.now.return_value = datetime(2026, 12, 8, 21)
            await self.p._maybe_daily_vector_backfill()
            self.assertEqual(self.p.store.vectors(model), {existing: existing_vector})
            self.p.store.close()
            self.p.store = main.CardStore(self.db)
            self.p.store.migrate_entries(self.p._parse_lines)
            clock.now.return_value = datetime(2026, 12, 8, 21, 30)
            await self.p._maybe_daily_vector_backfill()
            self.assertEqual(remote.await_count, 1)

            clock.now.return_value = datetime(2026, 12, 9, 21)
            await self.p._maybe_daily_vector_backfill()
            await self.p._maybe_daily_vector_backfill()

        self.assertEqual(remote.await_count, 2)
        self.assertEqual(remote.await_args.args, ([f"{SCENE} {EXAMPLE} {RULE}"],))
        self.assertEqual(self.p.store.vectors(model), {self.card: vector, existing: existing_vector})
        self.assertEqual(self.p.store.by_id(self.card), original)
        self.assertEqual(self.p._vector_cache_at, 0)

    async def test_vector_backfill_skips_an_edit_in_flight(self):
        self.p.config["guide_enabled"] = False
        self.p.embed = main.EmbeddingService(self.p)
        self.p._vector_cache_at = 123
        model = self.p.embed.model_label()
        vector = [0.5] * self.p.embed.dim

        async def edit_while_embedding(texts):
            self.p.store.update_fields(self.card, {"principle": "Wait for a reply"})
            return [vector]

        with patch.object(self.p.embed, "_embed_remote", edit_while_embedding):
            await self.p._backfill_vectors()
        self.assertEqual(self.p.store.vectors(model), {})
        remote = AsyncMock(return_value=[vector])
        with patch.object(self.p.embed, "_embed_remote", remote):
            await self.p._backfill_vectors()
        remote.assert_awaited_once_with([f"{SCENE} {EXAMPLE} Wait for a reply"])
        self.assertEqual(self.p.store.vectors(model), {self.card: vector})
        self.p.store.update_fields(self.card, {"weight": 3})
        self.assertEqual(self.p.store.vectors(model), {self.card: vector})
        self.p.store.update_fields(self.card, {"principle": "Ask one question"})
        self.assertEqual(self.p.store.vectors(model), {})

    async def test_vector_backfill_batches_guide_observations_independent_of_display_scope(self):
        self.p.config.update(guide_record_scope="interaction", emb_dim=8)
        self.p.embed = main.EmbeddingService(self.p)
        self.p._vector_cache_at = 123
        model = self.p.embed.model_label()
        vector = [0.5] * self.p.embed.dim
        entries = [f"Observation {i}" for i in range(10)]
        self.p.store.change_entries(
            "2026-12-08",
            [{"kind": "item", "text": text} for text in entries]
            + [{"kind": "note", "text": "Footer"}, {"kind": "struck", "text": "Crossed out"}],
            append=True,
        )
        self.p.store.change_entries(
            "2026-12-09", [{"kind": "item", "text": entries[0]}], append=True,
        )
        self.p.store.save_guide_vectors(model, [(OBS, vector)])
        snapshot = self.p.store.guide_snapshot()
        remote = AsyncMock(side_effect=lambda texts: [vector for _ in texts])
        with (
            patch.object(self.p.embed, "_embed_remote", remote),
            patch.object(main, "datetime") as clock,
        ):
            clock.now.return_value = datetime(2026, 12, 8, 21)
            await self.p._maybe_daily_vector_backfill()
            await self.p._maybe_daily_vector_backfill()
        self.assertEqual(
            [call.args[0] for call in remote.await_args_list],
            [[f"{SCENE} {EXAMPLE} {RULE}", *entries[:8]], entries[8:]],
        )
        self.assertEqual(self.p.store.guide_vectors(model), dict.fromkeys([OBS, *entries], vector))
        self.assertEqual(self.p.store.guide_snapshot(), snapshot)

    async def test_vector_backfill_skips_observation_crossed_out_in_flight(self):
        self.p.config["emb_dim"] = 8
        self.p.embed = main.EmbeddingService(self.p)
        model = self.p.embed.model_label()
        vector = [0.5] * self.p.embed.dim
        self.p.store.save_vector(self.card, vector, model)

        async def strike_while_embedding(texts):
            row, = self.p.store.guide_snapshot()[1]
            self.p.store.change_entries(
                row["day"], [{**row, "kind": "struck"}], original=[self.entry],
            )
            return [vector]

        with patch.object(self.p.embed, "_embed_remote", strike_while_embedding):
            await self.p._backfill_vectors()
        self.assertEqual(self.p.store.guide_vectors(model), {})
        self.assertEqual(self.p.store.guide_snapshot()[1][0]["kind"], "struck")

    def test_upgrade_existing_rows_and_repeat_open(self):
        with self.p.store._conn as db:
            for sql in ("ALTER TABLE guide_entries DROP COLUMN spoken_at",
                        "ALTER TABLE guide_entries DROP COLUMN spoken_reps",
                        "ALTER TABLE cards DROP COLUMN learned_at"):
                db.execute(sql)
        for _ in range(2):
            self.p.store.close()
            self.p.store = main.CardStore(self.db)
            self.p.store.migrate_entries(self.p._parse_lines)
            self.assertEqual(self.p.store.by_id(self.card).learned_at, NOW)
            _, rows = self.p._visible_entries(memory=True)
            self.assertEqual((rows[0]["id"], rows[0]["text"], rows[0]["spoken_reps"]),
                             (self.entry, OBS, 0))
