from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from telegram.error import BadRequest

from config.settings import (
    TRAM_MAP_HD_PATH,
    TRAM_MAP_PREVIEW_PATH,
    TRAM_MAP_THUMB_PATH,
    TROLLEY_MAP_HD_PATH,
    TROLLEY_MAP_PREVIEW_PATH,
    TROLLEY_MAP_THUMB_PATH,
)
from database.db import Base
from handlers.command_handlers import get_main_menu_keyboard
from handlers.route_maps_handlers import (
    send_route_map_hd,
    show_route_map_preview,
    show_route_maps_menu,
    show_route_maps_text_list,
)
from services.media_cache_service import (
    clear_runtime_media_cache,
    send_cached_media,
    try_edit_cached_photo,
)


async def _make_temp_session_factory(tmp_path: Path):
    db_path = tmp_path / "test_media_cache.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


def _make_fake_bot(bot_id: int = 1001, fail_cached_photo_once: bool = False):
    upload_counter = {"photo_disk": 0, "photo_cached": 0, "doc_disk": 0, "doc_cached": 0}
    state = {"failed_once": False}

    async def fake_send_photo(chat_id, photo, caption=None, reply_markup=None, parse_mode=None):
        if isinstance(photo, str):
            if fail_cached_photo_once and not state["failed_once"]:
                state["failed_once"] = True
                raise BadRequest("Wrong file identifier/HTTP URL specified")
            upload_counter["photo_cached"] += 1
            return SimpleNamespace(message_id=500 + upload_counter["photo_cached"], photo=[SimpleNamespace(file_id=photo)])

        await asyncio.sleep(0.02)
        upload_counter["photo_disk"] += 1
        new_id = f"tg_photo_{bot_id}_{upload_counter['photo_disk']}"
        return SimpleNamespace(message_id=100 + upload_counter["photo_disk"], photo=[SimpleNamespace(file_id=new_id)])

    async def fake_send_document(
        chat_id,
        document,
        caption=None,
        reply_markup=None,
        parse_mode=None,
        filename=None,
        thumbnail=None,
    ):
        if isinstance(document, str):
            assert filename is None
            assert thumbnail is None
            upload_counter["doc_cached"] += 1
            return SimpleNamespace(message_id=700 + upload_counter["doc_cached"], document=SimpleNamespace(file_id=document))

        await asyncio.sleep(0.02)
        upload_counter["doc_disk"] += 1
        new_id = f"tg_doc_{bot_id}_{upload_counter['doc_disk']}"
        return SimpleNamespace(
            message_id=300 + upload_counter["doc_disk"],
            document=SimpleNamespace(file_id=new_id),
            received_filename=filename,
            had_thumbnail=thumbnail is not None,
        )

    bot = SimpleNamespace(
        id=bot_id,
        send_photo=AsyncMock(side_effect=fake_send_photo),
        send_document=AsyncMock(side_effect=fake_send_document),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=900)),
        delete_message=AsyncMock(),
    )
    return bot, upload_counter


def test_map_assets_exist_and_thumbnails_within_telegram_limits():
    for path in (
        TRAM_MAP_PREVIEW_PATH,
        TRAM_MAP_HD_PATH,
        TRAM_MAP_THUMB_PATH,
        TROLLEY_MAP_PREVIEW_PATH,
        TROLLEY_MAP_HD_PATH,
        TROLLEY_MAP_THUMB_PATH,
    ):
        assert Path(path).is_file(), f"Missing asset file: {path}"
        assert Path(path).stat().st_size > 0

    for thumb_path in (TRAM_MAP_THUMB_PATH, TROLLEY_MAP_THUMB_PATH):
        assert Path(thumb_path).stat().st_size <= 200 * 1024
        with Image.open(thumb_path) as img:
            assert img.width <= 320 and img.height <= 320


def test_media_cache_lifecycle_invalidation_isolation_and_concurrency(tmp_path: Path):
    async def _run():
        clear_runtime_media_cache()
        engine, session_factory = await _make_temp_session_factory(tmp_path)
        try:
            sample_file = tmp_path / "tram_map.jpg"
            sample_thumb = tmp_path / "tram_thumb.jpg"
            sample_file.write_bytes(b"tram-image-v1")
            sample_thumb.write_bytes(b"thumb-bytes")

            bot_prod, prod_counts = _make_fake_bot(bot_id=1111)
            bot_dev, dev_counts = _make_fake_bot(bot_id=2222)

            # 1. Холодний старт: 5 одночасних запитів -> рівно 1 завантаження з диска (asyncio.Lock)
            results = await asyncio.gather(
                *[
                    send_cached_media(
                        bot=bot_prod,
                        chat_id=42,
                        cache_key="map_tram_preview",
                        file_path=sample_file,
                        send_mode="photo",
                        caption="Tram",
                        session_factory=session_factory,
                    )
                    for _ in range(5)
                ]
            )
            assert len(results) == 5
            assert prod_counts["photo_disk"] == 1
            assert prod_counts["photo_cached"] == 4

            # 2. Імітація рестарту бота (очищення RAM-кешу) -> має підтягнутися з SQLite без диска
            clear_runtime_media_cache()
            await send_cached_media(
                bot=bot_prod,
                chat_id=42,
                cache_key="map_tram_preview",
                file_path=sample_file,
                send_mode="photo",
                caption="Tram after restart",
                session_factory=session_factory,
            )
            assert prod_counts["photo_disk"] == 1
            assert prod_counts["photo_cached"] == 5

            # 3. Ізоляція Dev-бота: інший bot_id виконує власне 1-разове завантаження
            await send_cached_media(
                bot=bot_dev,
                chat_id=99,
                cache_key="map_tram_preview",
                file_path=sample_file,
                send_mode="photo",
                caption="Tram dev",
                session_factory=session_factory,
            )
            assert dev_counts["photo_disk"] == 1
            assert dev_counts["photo_cached"] == 0

            # 4. Заміна файлу на диску -> SHA-256 змінюється -> автоматичне перезавантаження
            sample_file.write_bytes(b"tram-image-v2-high-resolution")
            await send_cached_media(
                bot=bot_prod,
                chat_id=42,
                cache_key="map_tram_preview",
                file_path=sample_file,
                send_mode="photo",
                caption="Tram v2",
                session_factory=session_factory,
            )
            assert prod_counts["photo_disk"] == 2

            # 5. Self-healing fallback: якщо Telegram повернув BadRequest на кешований file_id -> перезалив
            bot_flaky, flaky_counts = _make_fake_bot(bot_id=1111, fail_cached_photo_once=True)
            await send_cached_media(
                bot=bot_flaky,
                chat_id=42,
                cache_key="map_tram_preview",
                file_path=sample_file,
                send_mode="photo",
                caption="Tram self heal",
                session_factory=session_factory,
            )
            assert flaky_counts["photo_disk"] == 1

            # 6. Режим document: 1-й раз передає filename і thumbnail, 2-й раз лише file_id
            msg_doc_1 = await send_cached_media(
                bot=bot_prod,
                chat_id=42,
                cache_key="map_tram_hd",
                file_path=sample_file,
                send_mode="document",
                caption="Tram HD",
                filename="Odesa_Tram_Routes_Map.jpg",
                thumbnail_path=sample_thumb,
                session_factory=session_factory,
            )
            assert prod_counts["doc_disk"] == 1
            assert msg_doc_1.received_filename == "Odesa_Tram_Routes_Map.jpg"
            assert msg_doc_1.had_thumbnail is True

            await send_cached_media(
                bot=bot_prod,
                chat_id=42,
                cache_key="map_tram_hd",
                file_path=sample_file,
                send_mode="document",
                caption="Tram HD cached",
                filename="Odesa_Tram_Routes_Map.jpg",
                thumbnail_path=sample_thumb,
                session_factory=session_factory,
            )
            assert prod_counts["doc_disk"] == 1
            assert prod_counts["doc_cached"] == 1
        finally:
            await engine.dispose()
            clear_runtime_media_cache()

    asyncio.run(_run())


def test_main_menu_contains_route_maps_button_third():
    async def _run():
        markup = await get_main_menu_keyboard(user_id=999999999)
        buttons = [row[0] for row in markup.inline_keyboard]
        assert buttons[2].text == "🗺️ Схеми маршрутів"
        assert buttons[2].callback_data == "routes_maps_menu"

    asyncio.run(_run())


def test_route_maps_handlers_flow_and_offline_hd_persistence(tmp_path: Path, monkeypatch):
    async def _run():
        clear_runtime_media_cache()
        engine, session_factory = await _make_temp_session_factory(tmp_path)
        monkeypatch.setattr("services.media_cache_service.AsyncSessionLocal", session_factory)

        try:
            bot, counts = _make_fake_bot(bot_id=7777)
            context = SimpleNamespace(bot=bot, user_data={})

            # 1. Вхід у підменю з текстового головного меню
            query_menu = SimpleNamespace(
                data="routes_maps_menu",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(text="Головне меню", message_id=10, delete=AsyncMock()),
            )
            update_menu = SimpleNamespace(
                callback_query=query_menu,
                effective_chat=SimpleNamespace(id=555),
                effective_user=SimpleNamespace(id=555),
            )
            await show_route_maps_menu(update_menu, context)
            query_menu.edit_message_text.assert_awaited_once()

            # 2. Перегляд прев'ю трамваїв (cold upload -> кеш + запис preview message_id)
            query_tram = SimpleNamespace(
                data="routes_map:preview:tram",
                answer=AsyncMock(),
                edit_message_media=AsyncMock(),
                message=SimpleNamespace(text="Меню схем", photo=None, message_id=10, delete=AsyncMock()),
            )
            update_tram = SimpleNamespace(
                callback_query=query_tram,
                effective_chat=SimpleNamespace(id=555),
                effective_user=SimpleNamespace(id=555),
            )
            await show_route_map_preview(update_tram, context)
            assert counts["photo_disk"] == 1
            assert len(context.user_data.get("media_message_ids", [])) == 1

            # 3. Завантаження обох HD-файлів: обидва надсилаються як document і НЕ потрапляють у media_message_ids
            preview_ids_before = list(context.user_data["media_message_ids"])
            query_hd_both = SimpleNamespace(
                data="routes_map:hd:both",
                answer=AsyncMock(),
                message=SimpleNamespace(message_id=preview_ids_before[0]),
            )
            update_hd = SimpleNamespace(
                callback_query=query_hd_both,
                effective_chat=SimpleNamespace(id=555),
                effective_user=SimpleNamespace(id=555),
            )
            await send_route_map_hd(update_hd, context)
            assert counts["doc_disk"] == 2
            assert context.user_data["media_message_ids"] == preview_ids_before

            # 4. Перемикання Трамвай -> Тролейбус -> Трамвай (другий перехід іде через edit_message_media!)
            query_trolley = SimpleNamespace(
                data="routes_map:preview:trolley",
                answer=AsyncMock(),
                edit_message_media=AsyncMock(),
                message=SimpleNamespace(text=None, photo=[SimpleNamespace(file_id="x")], message_id=101, delete=AsyncMock()),
            )
            await show_route_map_preview(
                SimpleNamespace(
                    callback_query=query_trolley,
                    effective_chat=SimpleNamespace(id=555),
                    effective_user=SimpleNamespace(id=555),
                ),
                context,
            )
            assert counts["photo_disk"] == 2

            # Тепер трамвай вже в кеші -> edit_message_media без нового send_photo
            query_back_tram = SimpleNamespace(
                data="routes_map:preview:tram",
                answer=AsyncMock(),
                edit_message_media=AsyncMock(),
                message=SimpleNamespace(text=None, photo=[SimpleNamespace(file_id="y")], message_id=102, delete=AsyncMock()),
            )
            await show_route_map_preview(
                SimpleNamespace(
                    callback_query=query_back_tram,
                    effective_chat=SimpleNamespace(id=555),
                    effective_user=SimpleNamespace(id=555),
                ),
                context,
            )
            query_back_tram.edit_message_media.assert_awaited_once()
            assert counts["photo_disk"] == 2

            # 5. Текстовий інклюзивний перелік (трамваї та тролейбуси)
            query_text_tram = SimpleNamespace(
                data="routes_map:text_list:tram",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(text="old", message_id=11, delete=AsyncMock()),
            )
            await show_route_maps_text_list(
                SimpleNamespace(
                    callback_query=query_text_tram,
                    effective_chat=SimpleNamespace(id=555),
                    effective_user=SimpleNamespace(id=555),
                ),
                context,
            )
            tram_text = query_text_tram.edit_message_text.call_args.kwargs["text"]
            assert "№ 3" not in tram_text
            assert "№ 6" not in tram_text
            assert "№ 26" not in tram_text
            assert "№ 7" in tram_text

            query_text = SimpleNamespace(
                data="routes_map:text_list:trolley",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
                message=SimpleNamespace(text="old", message_id=12, delete=AsyncMock()),
            )
            await show_route_maps_text_list(
                SimpleNamespace(
                    callback_query=query_text,
                    effective_chat=SimpleNamespace(id=555),
                    effective_user=SimpleNamespace(id=555),
                ),
                context,
            )
            query_text.edit_message_text.assert_awaited_once()
            sent_text = query_text.edit_message_text.call_args.kwargs["text"]
            assert "Тролейбусні маршрути" in sent_text
            assert "№ 12" in sent_text
            assert "блекаут" not in sent_text.lower()

            menu_buttons = [row[0].text for row in query_menu.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard]
            assert "📋 Текстовий список маршрутів" in menu_buttons
            assert all("доступність" not in label.lower() for label in menu_buttons)
        finally:
            await engine.dispose()
            clear_runtime_media_cache()

    asyncio.run(_run())
