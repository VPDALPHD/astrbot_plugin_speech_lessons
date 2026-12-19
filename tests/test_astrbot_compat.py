"""AstrBot v4.30.3 及历史版本（>=4.24.2）兼容性回归测试。

同时兼容 `python -m unittest` 与 `pytest`。
"""

from __future__ import annotations

import importlib
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

RECOMMENDED_PLUGIN_CATEGORIES = frozenset(
    {
        "utility",
        "ai_context",
        "entertainment",
        "game",
        "media",
        "productivity",
        "integration",
        "platform_adapter",
        "provider_adapter",
        "other",
    }
)


class TestAstrBot430Compat(unittest.IsolatedAsyncioTestCase):
    def test_metadata_yaml_declares_v430_views_and_category(self):
        metadata = yaml.safe_load(
            (PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["name"], "astrbot_plugin_speech_lessons")
        self.assertEqual(metadata["display_name"], "教我说话")
        self.assertIn(metadata["category"], RECOMMENDED_PLUGIN_CATEGORIES)
        self.assertTrue(metadata["short_desc"])
        self.assertTrue(metadata["astrbot_version"])
        self.assertIsInstance(metadata["views"], list)
        self.assertEqual(len(metadata["views"]), 1)

        view = metadata["views"][0]
        self.assertEqual(view["name"], "panel")
        self.assertEqual(view["target"], "plugin_page")
        self.assertEqual(view["title"], "教我说话")
        self.assertTrue((PLUGIN_ROOT / "views" / view["name"] / "index.html").is_file())
        self.assertFalse((PLUGIN_ROOT / "views" / "说话卡").exists())

        from astrbot.core.message.interactive_ui import ViewSpec
        from astrbot.core.star.updater import _PluginUpdater

        _PluginUpdater.validate_plugin_metadata(metadata, "metadata.yaml")
        specs = [ViewSpec.model_validate(item) for item in metadata["views"]]
        self.assertEqual(
            [(spec.name, spec.target, spec.title) for spec in specs],
            [("panel", "plugin_page", "教我说话")],
        )
        self.assertEqual(specs[0].entry, Path("views") / "panel" / "index.html")

    async def test_plugin_page_service_discovers_and_serves_panel_view(self):
        from astrbot.core.message.interactive_ui import ViewSpec
        from astrbot.core.star.star import StarMetadata
        from astrbot.dashboard.services.plugin_page_service import PluginPageService

        metadata = yaml.safe_load(
            (PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        )
        specs = [ViewSpec.model_validate(item) for item in metadata["views"]]
        star = StarMetadata(
            name=metadata["name"],
            author=metadata["author"],
            desc=metadata["desc"],
            version=metadata["version"],
            display_name=metadata["display_name"],
            root_dir_name=PLUGIN_ROOT.name,
            reserved=False,
            activated=True,
            views=specs,
        )
        plugin_manager = SimpleNamespace(
            plugin_store_path=str(PLUGIN_ROOT.parent),
            reserved_plugin_path=str(PLUGIN_ROOT.parent),
            context=SimpleNamespace(get_all_stars=lambda: [star]),
        )
        service = PluginPageService(
            plugin_manager=plugin_manager,
            config={
                "dashboard": {
                    "jwt_secret": "test-secret-key-for-compat-check-32bytes"
                }
            },
        )

        pages = await service.discover_plugin_pages(star)
        self.assertEqual([p.name for p in pages], ["panel"])

        entry = await service.get_plugin_page_entry_config(
            plugin_name=metadata["name"],
            view_name="panel",
            username="admin",
            locale="zh-CN",
        )
        self.assertEqual(entry["name"], "panel")
        self.assertEqual(entry["title"], "教我说话")
        self.assertEqual(entry["target"], "plugin_page")
        self.assertIn(
            "/api/v1/plugins/astrbot_plugin_speech_lessons/views/panel/_t/",
            entry["content_path"],
        )

        token = service.issue_plugin_page_asset_token(
            plugin_name=metadata["name"],
            view_name="panel",
            username="admin",
            locale="zh-CN",
        )
        self.assertTrue(token)

        html_payload = await service.serve_page_content(
            plugin_name=metadata["name"],
            view_name="panel",
            asset_path="",
            asset_token=token,
            username="admin",
            locale="zh-CN",
            theme="dark",
        )
        self.assertTrue(html_payload.content_type.startswith("text/html"))
        self.assertIn('data-theme="dark"', html_payload.content)
        self.assertIn("/api/plugin/page/bridge-sdk.js", html_payload.content)

        css_payload = await service.serve_page_content(
            plugin_name=metadata["name"],
            view_name="panel",
            asset_path="style.css",
            asset_token=token,
            username="admin",
            locale="zh-CN",
            theme="light",
        )
        self.assertIn("text/css", css_payload.content_type)

        font_payload = await service.serve_page_content(
            plugin_name=metadata["name"],
            view_name="panel",
            asset_path="font/hanyixiawucha.ttf",
            asset_token=token,
            username="admin",
            locale="zh-CN",
            theme="light",
        )
        self.assertIsInstance(font_payload.content, bytes)
        self.assertGreater(len(font_payload.content), 1024)

    def test_frontend_uses_relative_assets_and_never_leaks_session_tokens(self):
        view_dir = PLUGIN_ROOT / "views" / "panel"
        html = (view_dir / "index.html").read_text(encoding="utf-8")
        js = (view_dir / "app.v5402.js").read_text(encoding="utf-8")
        css = (view_dir / "style.css").read_text(encoding="utf-8")

        # 静态资源必须走相对路径，自动继承 AstrBot v4.30+ 的 /_t/<token>/ 受限路径令牌
        for attr_url in re.findall(r'(?:src|href)="([^"]+)"', html):
            self.assertTrue(
                attr_url.startswith("./"),
                f"Unexpected non-relative asset URL: {attr_url}",
            )
        self.assertIn('url("./font/hanyixiawucha.ttf")', css)

        # 禁止调用 auth_token 或在 URL 中手动拼接会话 JWT / asset_token
        for forbidden in (
            "auth_token",
            "asset_token",
            'localStorage.getItem("token")',
            "fetch(",
        ):
            self.assertNotIn(
                forbidden, js, f"Forbidden token/network pattern in panel JS: {forbidden}"
            )
        self.assertIn("window.AstrBotPluginView || window.AstrBotPluginPage", js)

    def test_temp_user_content_part_contract(self):
        from astrbot.core.agent.message import TextPart
        from astrbot.core.provider.entities import ProviderRequest

        req = ProviderRequest(prompt="hello")
        self.assertIsInstance(req.extra_user_content_parts, list)
        part = TextPart(text="temp-context")
        part.mark_as_temp()
        self.assertTrue(getattr(part, "_no_save", False))

    async def test_provider_lookup_supports_public_context_and_legacy_fallback(self):
        if str(PLUGIN_ROOT.parent) not in sys.path:
            sys.path.insert(0, str(PLUGIN_ROOT.parent))
        main_mod = importlib.import_module("astrbot_plugin_speech_lessons.main")
        emb_mod = importlib.import_module("astrbot_plugin_speech_lessons.embedding")

        emb_inst = SimpleNamespace(
            provider_config={"id": "emb1", "embedding_model": "text-embedding-v4"},
            get_dim=lambda: 1024,
        )
        chat_inst = SimpleNamespace(
            provider_config={"id": "chat1", "model": "deepseek-flash"},
            meta=lambda: SimpleNamespace(id="chat1"),
        )

        # AstrBot v4.30+ 公开 Context API 路径（无 provider_manager）
        async def _get_using(_umo=""):
            return chat_inst

        public_ctx = SimpleNamespace(
            get_all_embedding_providers=lambda: [emb_inst],
            get_all_providers=lambda: [chat_inst],
            get_using_provider_async=_get_using,
            get_provider_by_id=lambda pid: emb_inst if pid == "emb1" else None,
        )
        plugin = object.__new__(main_mod.SpeechLessonsPlugin)
        plugin.context = public_ctx
        plugin.config = {"emb_provider_id": "emb1"}

        self.assertEqual(plugin._embedding_provider_options()[0]["id"], "emb1")
        self.assertEqual(plugin._chat_provider_options()[0]["id"], "chat1")
        self.assertEqual(
            await plugin._default_chat_provider_label(), "chat1 · deepseek-flash"
        )

        emb_svc = emb_mod.EmbeddingService(plugin)
        self.assertIs(await emb_svc._find_provider(), emb_inst)

        # 兼容旧版 provider_manager 回退路径
        legacy_ctx = SimpleNamespace(
            provider_manager=SimpleNamespace(
                embedding_provider_insts=[emb_inst],
                provider_insts=[chat_inst],
                curr_provider_inst=chat_inst,
                get_provider_by_id=lambda pid: emb_inst if pid == "emb1" else None,
            )
        )
        plugin.context = legacy_ctx
        self.assertEqual(plugin._embedding_provider_options()[0]["id"], "emb1")
        self.assertEqual(plugin._chat_provider_options()[0]["id"], "chat1")
        self.assertEqual(
            await plugin._default_chat_provider_label(), "chat1 · deepseek-flash"
        )
        self.assertIs(await emb_svc._find_provider(), emb_inst)

    async def test_embed_many_chunks_large_batches(self):
        if str(PLUGIN_ROOT.parent) not in sys.path:
            sys.path.insert(0, str(PLUGIN_ROOT.parent))
        emb_mod = importlib.import_module("astrbot_plugin_speech_lessons.embedding")

        seen_batches: list[list[str]] = []

        async def _get_embeddings(batch: list[str]):
            seen_batches.append(list(batch))
            if len(batch) > 10:
                raise RuntimeError("batch size exceeds provider limit of 10")
            return [[float(idx + 1), 1.0] for idx, _ in enumerate(batch)]

        emb_inst = SimpleNamespace(
            provider_config={"id": "qwen_emb", "embedding_model": "qwen3.7-text-embedding"},
            get_dim=lambda: 2,
            get_embeddings=_get_embeddings,
        )
        plugin = SimpleNamespace(
            context=SimpleNamespace(
                get_all_embedding_providers=lambda: [emb_inst],
                get_provider_by_id=lambda pid: emb_inst if pid == "qwen_emb" else None,
            ),
            config={"emb_enabled": True, "emb_provider_id": "qwen_emb", "emb_dim": 2},
        )
        svc = emb_mod.EmbeddingService(plugin)
        texts = [f"item-{i}" for i in range(21)]
        vectors = await svc.embed_many(texts)

        self.assertEqual([len(b) for b in seen_batches], [10, 10, 1])
        self.assertEqual(len(vectors), 21)
        self.assertTrue(all(isinstance(v, list) and len(v) == 2 for v in vectors))
        self.assertEqual(svc.dim, 2)

        # Second call with same texts should hit in-memory cache with zero extra requests
        before = len(seen_batches)
        cached_vectors = await svc.embed_many(texts)
        self.assertEqual(len(seen_batches), before)
        self.assertEqual(cached_vectors, vectors)


if __name__ == "__main__":
    unittest.main()
