from __future__ import annotations

from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config.messages import MESSAGES
from config.settings import (
    TRAM_MAP_HD_PATH,
    TRAM_MAP_PREVIEW_PATH,
    TRAM_MAP_THUMB_PATH,
    TROLLEY_MAP_HD_PATH,
    TROLLEY_MAP_PREVIEW_PATH,
    TROLLEY_MAP_THUMB_PATH,
)
from services.media_cache_service import send_cached_media, try_edit_cached_photo
from utils.logger import logger


def _get_map_configs() -> dict[str, dict[str, Any]]:
    """Повертає конфігурацію схем маршрутів (динамічно читає актуальні шляхи з settings)."""
    return {
        "tram": {
            "label": "🚋 Схема трамваїв",
            "preview_path": Path(TRAM_MAP_PREVIEW_PATH),
            "hd_path": Path(TRAM_MAP_HD_PATH),
            "thumb_path": Path(TRAM_MAP_THUMB_PATH),
            "hd_filename": f"Odesa_Tram_Routes_Map{Path(TRAM_MAP_HD_PATH).suffix or '.jpg'}",
            "photo_cache_key": "route_map_tram_preview",
            "doc_cache_key": "route_map_tram_hd",
            "switch_to": "trolley",
            "switch_label": "🚎 Перемкнути на тролейбуси",
            "preview_caption": MESSAGES["route_map_tram_caption"],
            "hd_caption": MESSAGES["route_map_hd_tram_caption"],
        },
        "trolley": {
            "label": "🚎 Схема тролейбусів",
            "preview_path": Path(TROLLEY_MAP_PREVIEW_PATH),
            "hd_path": Path(TROLLEY_MAP_HD_PATH),
            "thumb_path": Path(TROLLEY_MAP_THUMB_PATH),
            "hd_filename": f"Odesa_Trolleybus_Routes_Map{Path(TROLLEY_MAP_HD_PATH).suffix or '.jpg'}",
            "photo_cache_key": "route_map_trolley_preview",
            "doc_cache_key": "route_map_trolley_hd",
            "switch_to": "tram",
            "switch_label": "🚋 Перемкнути на трамваї",
            "preview_caption": MESSAGES["route_map_trolley_caption"],
            "hd_caption": MESSAGES["route_map_hd_trolley_caption"],
        },
    }


def build_route_maps_menu_keyboard() -> InlineKeyboardMarkup:
    """Клавіатура підменю 'Схеми маршрутів'."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚋 Схема трамвайних маршрутів", callback_data="routes_map:preview:tram")],
        [InlineKeyboardButton("🚎 Схема тролейбусних маршрутів", callback_data="routes_map:preview:trolley")],
        [InlineKeyboardButton("📥 Завантажити обидві у високій якості", callback_data="routes_map:hd:both")],
        [InlineKeyboardButton("📋 Текстовий список маршрутів (доступність)", callback_data="routes_map:text_list:tram")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="main_menu")],
        [InlineKeyboardButton("🏠 Головне меню", callback_data="main_menu")],
    ])


def build_route_map_preview_keyboard(map_type: str, switch_to: str, switch_label: str) -> InlineKeyboardMarkup:
    """Клавіатура під прев'ю-фото схеми маршрутів."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📥 Завантажити у високій якості (офлайн)", callback_data=f"routes_map:hd:{map_type}")],
        [InlineKeyboardButton(switch_label, callback_data=f"routes_map:preview:{switch_to}")],
        [InlineKeyboardButton("📢 Оперативні зміни маршрутів", callback_data="news_client_list:0")],
        [InlineKeyboardButton("⬅️ До вибору схем", callback_data="routes_maps_menu")],
        [InlineKeyboardButton("🏠 Головне меню", callback_data="main_menu")],
    ])


def build_hd_document_keyboard() -> InlineKeyboardMarkup:
    """Клавіатура під файлом схеми у високій якості (залишається в чаті до ручного приховування)."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑️ Приховати файл", callback_data="delete_message")],
    ])


def build_text_list_keyboard(transport_type: str) -> InlineKeyboardMarkup:
    """Клавіатура для доступного текстового списку маршрутів."""
    if transport_type == "tram":
        switch_btn = InlineKeyboardButton("🚎 Тролейбусні маршрути", callback_data="routes_map:text_list:trolley")
    else:
        switch_btn = InlineKeyboardButton("🚋 Трамвайні маршрути", callback_data="routes_map:text_list:tram")

    return InlineKeyboardMarkup([
        [switch_btn],
        [InlineKeyboardButton("📢 Оперативні зміни маршрутів", callback_data="news_client_list:0")],
        [InlineKeyboardButton("⬅️ До вибору схем", callback_data="routes_maps_menu")],
        [InlineKeyboardButton("🏠 Головне меню", callback_data="main_menu")],
    ])


async def _cleanup_preview_media_ids(chat_id: int, context: ContextTypes.DEFAULT_TYPE, keep_message_id: int | None = None) -> None:
    """Прибирає тимчасові прев'ю-повідомлення, не чіпаючи збережені користувачем HD-документи."""
    stored_ids = context.user_data.get("media_message_ids")
    if not stored_ids:
        return

    remaining: list[int] = []
    for msg_id in stored_ids:
        if keep_message_id is not None and msg_id == keep_message_id:
            remaining.append(msg_id)
            continue
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass

    if remaining:
        context.user_data["media_message_ids"] = remaining
    else:
        context.user_data.pop("media_message_ids", None)


async def show_route_maps_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показує підменю '🗺️ Схеми маршрутів'."""
    query = update.callback_query
    if not query:
        return
    await query.answer()

    chat_id = update.effective_chat.id
    reply_markup = build_route_maps_menu_keyboard()
    text = MESSAGES["route_maps_menu"]

    # Якщо прийшли з текстового повідомлення (Головне меню або Текстовий список) — редагуємо без миготіння
    if query.message and query.message.text:
        await _cleanup_preview_media_ids(chat_id=chat_id, context=context)
        try:
            await query.edit_message_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as err:
            logger.debug(f"Could not edit text in show_route_maps_menu: {err}")

    # Якщо прийшли з прев'ю-фото — спочатку надсилаємо нове меню, потім акуратно прибираємо прев'ю
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=reply_markup,
        parse_mode=ParseMode.HTML,
    )
    if query.message:
        try:
            await query.message.delete()
        except Exception:
            pass
    await _cleanup_preview_media_ids(chat_id=chat_id, context=context)


async def show_route_map_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Відображає швидке прев'ю схеми маршрутів (трамвай або тролейбус).
    При перемиканні Трамвай <-> Тролейбус оновлює фото в тому ж повідомленні через edit_message_media.
    """
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    parts = query.data.split(":")
    if len(parts) < 3:
        return
    map_type = parts[2]

    configs = _get_map_configs()
    cfg = configs.get(map_type)
    if not cfg:
        logger.warning(f"⚠️ Unknown route map type requested: {map_type}")
        return

    chat_id = update.effective_chat.id
    reply_markup = build_route_map_preview_keyboard(
        map_type=map_type,
        switch_to=cfg["switch_to"],
        switch_label=cfg["switch_label"],
    )

    try:
        # 1. Якщо вже відкрите прев'ю-фото і новий file_id у кеші — оновлюємо безшовно в тому ж повідомленні
        edited_in_place = await try_edit_cached_photo(
            query=query,
            bot=context.bot,
            cache_key=cfg["photo_cache_key"],
            file_path=cfg["preview_path"],
            caption=cfg["preview_caption"],
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )
        if edited_in_place:
            if query.message:
                context.user_data["media_message_ids"] = [query.message.message_id]
            return

        # 2. Інакше надсилаємо через MediaCacheService (кешований file_id або 1-разове завантаження)
        sent_msg = await send_cached_media(
            bot=context.bot,
            chat_id=chat_id,
            cache_key=cfg["photo_cache_key"],
            file_path=cfg["preview_path"],
            send_mode="photo",
            caption=cfg["preview_caption"],
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )

        # Видаляємо попереднє меню/фото після успішної відправки нового, щоб не було «порожнього» екрану
        if query.message and query.message.message_id != sent_msg.message_id:
            try:
                await query.message.delete()
            except Exception:
                pass

        await _cleanup_preview_media_ids(chat_id=chat_id, context=context, keep_message_id=sent_msg.message_id)
        context.user_data["media_message_ids"] = [sent_msg.message_id]
        logger.info(f"✅ Route map preview sent: type={map_type}, user={update.effective_user.id}")

    except FileNotFoundError:
        logger.error(f"❌ Route map preview file not found: {cfg['preview_path']}")
        await context.bot.send_message(
            chat_id=chat_id,
            text="❌ Файл схеми маршрутів тимчасово недоступний. Спробуйте пізніше.",
            reply_markup=build_route_maps_menu_keyboard(),
        )
    except Exception as err:
        logger.error(f"❌ Error sending route map preview ({map_type}): {err}")
        await context.bot.send_message(
            chat_id=chat_id,
            text="❌ Не вдалося завантажити схему маршрутів. Спробуйте пізніше.",
            reply_markup=build_route_maps_menu_keyboard(),
        )


async def send_route_map_hd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Надсилає оригінал схеми як документ (без стиснення Telegram) із кешуванням file_id.
    НЕ додається в media_message_ids, щоб файл залишався в історії чату для офлайн-доступу.
    """
    query = update.callback_query
    if not query or not query.data:
        return

    parts = query.data.split(":")
    if len(parts) < 3:
        await query.answer()
        return
    target = parts[2]

    configs = _get_map_configs()
    if target == "both":
        types_to_send = ["tram", "trolley"]
        await query.answer("⏳ Надсилаю обидві схеми у високій якості...")
    elif target in configs:
        types_to_send = [target]
        await query.answer("⏳ Надсилаю схему у високій якості...")
    else:
        await query.answer()
        return

    chat_id = update.effective_chat.id
    doc_markup = build_hd_document_keyboard()

    for map_type in types_to_send:
        cfg = configs[map_type]
        try:
            await send_cached_media(
                bot=context.bot,
                chat_id=chat_id,
                cache_key=cfg["doc_cache_key"],
                file_path=cfg["hd_path"],
                send_mode="document",
                caption=cfg["hd_caption"],
                reply_markup=doc_markup,
                filename=cfg["hd_filename"],
                thumbnail_path=cfg["thumb_path"],
                parse_mode=ParseMode.HTML,
            )
            logger.info(f"✅ Route map HD document sent: type={map_type}, user={update.effective_user.id}")
        except FileNotFoundError:
            logger.error(f"❌ Route map HD file not found: {cfg['hd_path']}")
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Файл високої якості ({cfg['label']}) тимчасово недоступний.",
                reply_markup=doc_markup,
            )
        except Exception as err:
            logger.error(f"❌ Error sending route map HD ({map_type}): {err}")
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ Помилка при завантаженні файлу ({cfg['label']}). Спробуйте пізніше.",
                reply_markup=doc_markup,
            )


async def show_route_maps_text_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Показує інклюзивний текстовий перелік маршрутів (для програм екранного доступу VoiceOver/TalkBack
    та пасажирів із повільним інтернетом).
    """
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    parts = query.data.split(":")
    transport_type = parts[2] if len(parts) >= 3 and parts[2] in ("tram", "trolley") else "tram"
    text_key = "route_maps_text_list_tram" if transport_type == "tram" else "route_maps_text_list_trolley"
    text = MESSAGES[text_key]
    reply_markup = build_text_list_keyboard(transport_type)

    if query.message and query.message.text:
        try:
            await query.edit_message_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as err:
            if "message is not modified" in str(err).lower():
                return

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=text,
        reply_markup=reply_markup,
        parse_mode=ParseMode.HTML,
    )
    if query.message:
        try:
            await query.message.delete()
        except Exception:
            pass
