"""
Клієнтські обробники модуля «🚋 Оренда та екскурсії (Трамвай / Тролейбус)»
для КП «Одесміськелектротранс».
Доступ до розділу суворо контролюється функцією `is_rental_access_allowed`
(наразі відкритий виключно для Валентина — ID 830196453).
"""

from __future__ import annotations

import asyncio
import datetime
import html
import json
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes, ConversationHandler

from bot.states import States
from config.settings import (
    RENTAL_IBAN_ACCOUNT,
    RENTAL_IBAN_COMPANY_ADDRESS,
    RENTAL_IBAN_COMPANY_NAME,
    RENTAL_IBAN_EDRPOU,
    RENTAL_MIN_DAYS_KEP,
    RENTAL_MIN_DAYS_PAPER,
    RENTAL_PAPER_LOCK_HOURS,
    RENTAL_RETRO_HUB_IMAGE,
    RENTAL_TARIFF_RETRO_HOUR_UAH,
    VALENTIN_ADMIN_ID,
)
from utils.rental_validators import (
    validate_edrpou_code,
    validate_legal_company_name,
    validate_person_full_name,
    validate_postal_address,
    validate_rnokpp_tax_id,
    validate_signer_or_foundation,
    validate_ua_phone,
    validate_ukr_passport,
)
from database.db import Database, RentalOrder
from handlers.rental_staff_handlers import (
    STATUS_LABELS_UA,
    get_active_staff_chat_id,
    get_staff_topic_thread_id,
    is_rental_access_allowed,
    post_or_update_staff_order_card,
    send_to_staff_topic,
)
from services.rental_documents_service import (
    RENTAL_EXTRA_SERVICES,
    RENTAL_POPULAR_PRESETS,
    RENTAL_WAGON_CATALOG,
    RentalPriceInput,
    build_nbu_iban_payment_purpose,
    calculate_rental_price_breakdown,
    compute_vat_breakdown,
    format_money_ua,
    format_official_contract_number,
    generate_rental_boarding_pass_pdf,
    generate_rental_contract_docx,
    generate_rental_contract_pdf,
    generate_rental_iban_invoice_pdf,
    resolve_extra_services_items,
    sanitize_safe_filename,
    send_legal_contract_email,
)
from services.tram_rental_service import (
    POPULAR_TRAM_STOPS,
    RentalCalculationInput,
    calculate_rental_route,
    generate_rental_route_sheet_pdf,
    get_all_districts,
    get_all_rental_points,
    get_available_turning_loops,
    get_stop_directional_options,
    get_stops_by_district,
    is_turnaround_loop,
    search_tram_stops,
)
from utils.logger import logger

db = Database()

LOOPS_PAGE_SIZE = 10


def _get_draft(context: ContextTypes.DEFAULT_TYPE) -> Dict[str, Any]:
    return context.user_data.setdefault("rental_draft", {})


def _reset_draft(context: ContextTypes.DEFAULT_TYPE) -> Dict[str, Any]:
    context.user_data["rental_draft"] = {
        "wagon_key": "retro_mtv",
        "transport_type": "TRAM",
        "engine_wagon_type": "retro",
        "depot_code": "ВРМ",
        "route_mode": "preset",
        "preset_name": None,
        "pickup_stop": "пл. Старосінна",
        "via_loops": ["Аркадія"],
        "dropoff_stop": "пл. Старосінна",
        "wait_minutes": 5,
        "extra_services": [],
        "signing_scenario": "kep",
        "rental_date": None,
        "rental_time_slot": None,
        "customer_type": "individual",
        "user_full_name": None,
        "user_phone": None,
        "user_tax_id": None,
    }
    return context.user_data["rental_draft"]


async def _send_or_edit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    """
    Розумне оновлення екрану (Single-screen UI) для збереження чистоти чату:
    1. Видаляє залишки старих медіа / фото, якщо користувач перейшов у текстовий розділ,
    2. При натисканні інлайн-кнопок редагує існуюче повідомлення,
    3. При текстовому вводі (ПІБ, телефон, дата тощо) миттєво видаляє повідомлення користувача
       та редагує попереднє повідомлення бота, уникаючи розростання чату.
    """
    chat_id = update.effective_chat.id if update.effective_chat else None
    query = update.callback_query

    # Очищуємо старі фото з чату (наприклад, титульну картку ретро-трамвая)
    media_ids = context.user_data.pop("media_message_ids", None)
    if media_ids and chat_id:
        for mid in media_ids:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=mid)
            except Exception:
                pass

    if query:
        try:
            await query.edit_message_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
            context.user_data["last_bot_msg_id"] = query.message.message_id
            return
        except Exception:
            pass

        try:
            await query.message.delete()
        except Exception:
            pass

        if chat_id:
            sent = await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
            context.user_data["last_bot_msg_id"] = sent.message_id
        return

    # Якщо користувач надіслав текстове повідомлення або документ
    if update.message and chat_id:
        try:
            await update.message.delete()
        except Exception:
            pass

        prev_id = context.user_data.get("last_bot_msg_id")
        if prev_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=prev_id,
                    text=text,
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                )
                return
            except Exception:
                pass

        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )
        context.user_data["last_bot_msg_id"] = sent.message_id


async def _send_or_edit_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    photo_path: str | Path,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    """Надсилає або оновлює фотографію з підписом та клавіатурою для титульних розділів з контролем чистоти чату."""
    query = update.callback_query
    chat_id = update.effective_chat.id if update.effective_chat else None

    # Очищуємо попередні медіа, якщо збереглися
    media_ids = context.user_data.pop("media_message_ids", None)
    if media_ids and chat_id:
        for mid in media_ids:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=mid)
            except Exception:
                pass

    if os.path.exists(str(photo_path)) and chat_id:
        if query and query.message:
            if query.message.photo:
                try:
                    await query.edit_message_caption(
                        caption=caption,
                        reply_markup=reply_markup,
                        parse_mode=ParseMode.HTML,
                    )
                    context.user_data["media_message_ids"] = [query.message.message_id]
                    context.user_data["last_bot_msg_id"] = query.message.message_id
                    return
                except Exception:
                    pass
            try:
                await query.message.delete()
            except Exception:
                pass

        with open(str(photo_path), "rb") as f_photo:
            sent_msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=f_photo,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
            context.user_data["media_message_ids"] = [sent_msg.message_id]
            context.user_data["last_bot_msg_id"] = sent_msg.message_id
        return

    await _send_or_edit(update, context, caption, reply_markup)


# ================= 1. ГОЛОВНИЙ ХАБ РОЗДІЛУ ОРЕНДИ =================

async def show_rental_hub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Головне меню розділу '🚋 Оренда електротранспорту' (доступне тільки Валентину)."""
    user = update.effective_user
    if not user or not is_rental_access_allowed(user.id):
        if update.callback_query:
            await update.callback_query.answer("🔒 Розділ перебуває в режимі закритого тестування.", show_alert=True)
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.answer()

    active_orders = await db.get_user_active_rental_orders(user.id)
    contracts_badge = f" ({len(active_orders)})" if active_orders else ""

    text = (
        "🚋 <b>ОРЕНДА ЕЛЕКТРОТРАНСПОРТУ КП «ОМЕТ»</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "✅ Точний розрахунок.\n"
        "✅ Безпека руху.\n"
        "✅ Доступні формати договору: електронний (Дія.Підпис / КЕП) або паперовий в Управлінні КП.\n"
        "✅ Офіційна та зручна оплата IBAN."
    )

    keyboard = [
        [InlineKeyboardButton("🚋 Оформити замовлення", callback_data="rental_start_wizard")],
        [
            InlineKeyboardButton(
                f"📂 Діючі договори та замовлення{contracts_badge}",
                callback_data="rental_my_contracts",
            )
        ],
        [InlineKeyboardButton("📋 Правила оренди та тарифи", callback_data="rental_rules_info")],
        [InlineKeyboardButton("⬅️ Назад (Про підприємство)", callback_data="company_menu")],
        [InlineKeyboardButton("🏠 Головне меню", callback_data="main_menu")],
    ]
    await _send_or_edit_photo(update, context, RENTAL_RETRO_HUB_IMAGE, text, InlineKeyboardMarkup(keyboard))
    return ConversationHandler.END


async def show_rental_rules_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Довідка про правила розрахунку Wialon, розворотні кільця та два сценарії договору."""
    query = update.callback_query
    if query:
        await query.answer()
    if not update.effective_user or not is_rental_access_allowed(update.effective_user.id):
        return

    minute_rate_display = f"{RENTAL_TARIFF_RETRO_HOUR_UAH / 60.0:.2f}".replace(".", ",")
    hour_rate_display = format_money_ua(RENTAL_TARIFF_RETRO_HOUR_UAH)
    text = (
        "📋 <b>ПРАВИЛА ОРЕНДИ ТА ТАРИФИ КП «ОМЕТ»</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "1️⃣ <b>Як розраховується орендний час по маршрутній мережі КП «ОМЕТ»:</b>\n"
        "• <b>Фаза 1 (Подача):</b> виїзд вагона з депо ВРМ до початкової зупинки / розворотного кільця посадки.\n"
        "• <b>Фаза 2 (Орендний рейс):</b> рух у загальному потоці трамвайної мережі Одеси + час узгодженої стоянки на кільцях.\n"
        "• <b>Фаза 3 (Заїзд):</b> повернення вагона від кінцевої зупинки у депо ВРМ.\n"
        f"• База нарахування — <b>загальний час зайнятості вагона від виїзду з депо до повернення</b> (збігається з Маршрутним листом): "
        f"<b>{hour_rate_display} грн/год</b> (~{minute_rate_display} грн/хв), мінімальне замовлення — 1 год (60 хв).\n\n"
        "2️⃣ <b>Посадка, висадка та тривалі стоянки:</b>\n"
        "Посадку/висадку можна замовити на погоджених зупинках маршруту, а святкове оформлення, фотозупинки "
        "та тривала стоянка (до 10 хв) проводяться виключно на офіційних розворотних кільцях міста.\n\n"
        "3️⃣ <b>Два варіанти підписання договору:</b>\n"
        f"• 📱 <b>Електронний договір (Дія.Підпис / КЕП .p7s):</b> замовлення щонайменше за <b>{RENTAL_MIN_DAYS_KEP} дні</b> до рейсу.\n"
        f"• 🏢 <b>Паперовий договір в Управлінні КП (вул. Водопровідна, 1, Пн–Пт 08:00–17:00):</b> замовлення щонайменше за <b>{RENTAL_MIN_DAYS_PAPER} дні</b> до рейсу.\n"
        f"• ⏳ Після погодження часу подачі в Депо бронь слоту діє <b>{RENTAL_PAPER_LOCK_HOURS} годин</b> для завантаження підписаного договору (для обох форматів).\n\n"
        "4️⃣ <b>Офіційна безготівкова оплата IBAN:</b>\n"
        "Оплата здійснюється на офіційний рахунок IBAN КП «ОМЕТ» за сформованим Рахунком-фактурою з обов'язковим призначенням платежу «у т.ч. ПДВ 20%»."
    )
    keyboard = [
        [InlineKeyboardButton("🚋 Оформити замовлення", callback_data="rental_start_wizard")],
        [InlineKeyboardButton("⬅️ Назад у меню оренди", callback_data="rental_hub")],
    ]
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))


# ================= 2. КРОК 1: ВИБІР РУХОМОГО СКЛАДУ =================

async def _render_wagon_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    is_single_edit = bool(draft.get("_editing_single_field"))
    text = (
        "🚊 <b>КРОК 1 із 6 — РУХОМИЙ СКЛАД</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "• <b>🚋 Ретро-трамвай МТВ-82 / Відкритий №914</b>\n"
        "  Місць: до 40\n"
        "  Мінімальне замовлення: 1 година (60 хв)\n"
        "  Історичний екскурсійний трамвай для свят, фотосесій та прогулянок Одесою.\n\n"
        "☀️ <i>Зверніть увагу: відкритий ретро-вагон №914 не має бокового засклення та опалення, "
        "тому рекомендований для замовлення у теплий сезон (весна/літо).</i>\n\n"
        "Оберіть бажаний вагон:"
    )
    buttons = [
        [InlineKeyboardButton("🚋 Ретро-трамвай МТВ-82 (закритий салон)", callback_data="rental_wagon:retro_mtv")],
        [InlineKeyboardButton("☀️ Відкритий ретро-вагон №914 (літній)", callback_data="rental_wagon:retro_914")],
    ]
    if is_single_edit:
        buttons.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        buttons.append([InlineKeyboardButton("⬅️ Скасувати / Назад", callback_data="rental_hub")])
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
    return States.RENTAL_SELECT_WAGON


async def rental_start_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query:
        await query.answer()
    if not update.effective_user or not is_rental_access_allowed(update.effective_user.id):
        return ConversationHandler.END

    _reset_draft(context)
    return await _render_wagon_selection(update, context)


async def rental_select_wagon(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    w_key = query.data.split(":", 1)[1]
    w_info = RENTAL_WAGON_CATALOG.get(w_key) or RENTAL_WAGON_CATALOG["retro_mtv"]

    draft = _get_draft(context)
    draft["wagon_key"] = w_key
    draft["wagon_title"] = w_info["short_title"]
    draft["transport_type"] = w_info["transport_type"]
    draft["engine_wagon_type"] = w_info["engine_wagon_type"]
    draft["depot_code"] = w_info["default_depot"]

    if draft.pop("_editing_single_field", False):
        draft.pop("_edit_target_kind", None)
        try:
            _compute_draft_wialon_and_price(draft)
        except Exception as exc:
            logger.warning(f"Не вдалося перерахувати ціну після зміни вагона: {exc}")
        return await _render_final_confirmation(update, context)

    return await _prompt_route_mode(update, context)


def _clear_draft_custom_route_state(draft: Dict[str, Any]) -> None:
    """Очищує тимчасові поля конструктора маршруту при зміні режиму або пресету."""
    for k in ("via_points", "pickup_direction", "pickup_platform_id", "dropoff_platform_id", "_editing_pickup_from_dash"):
        draft.pop(k, None)


async def _prompt_route_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    _clear_draft_custom_route_state(draft)
    text = (
        f"🗺️ <b>КРОК 2 із 6 — ВИБІР МАРШРУТУ (Трамвайна мережа)</b>\n"
        f"Обраний транспорт: <b>{html.escape(str(draft.get('wagon_title') or ''))}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Оберіть спосіб побудови маршруту:\n\n"
        f"🌟 <b>Режим А — Популярні готові ретро-маршрути:</b> перевірені екскурсійні маршрути Одесою "
        f"(Аркадія, Парк Шевченка, Великий Фонтан, Хаджибейський лиман).\n"
        f"🛠️ <b>Режим Б — Конструктор за зупинками та кільцями:</b> самостійно оберіть зупинку посадки, "
        f"будь-яку кількість проміжних розворотних кілець та зупинку висадки пасажирів."
    )
    keyboard = [
        [InlineKeyboardButton("🌟 Режим А: Популярні готові маршрути", callback_data="rental_rmode:preset")],
        [InlineKeyboardButton("🛠️ Режим Б: Власний маршрут по кільцях", callback_data="rental_rmode:custom")],
    ]
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Назад до вибору вагона", callback_data="rental_start_wizard")])
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_SELECT_ROUTE_MODE


# ================= 3. КРОК 2А / 2Б: ПОПУЛЯРНІ МАРШРУТИ АБО КОНСТРУКТОР КІЛЕЦЬ =================

async def rental_select_route_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    mode = query.data.split(":", 1)[1]
    draft = _get_draft(context)
    draft["route_mode"] = mode

    if mode == "preset":
        vt = draft["transport_type"]
        matching_presets = [
            p for p in RENTAL_POPULAR_PRESETS.values() if p["transport_type"] == vt
        ]
        if not matching_presets:
            matching_presets = list(RENTAL_POPULAR_PRESETS.values())

        text = (
            "🌟 <b>ПОПУЛЯРНІ ЕКСКУРСІЙНІ МАРШРУТИ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Оберіть готовий маршрут (посадка, розвороти та висадка відбуваються на офіційних розворотних кільцях):\n"
        )
        buttons: List[List[InlineKeyboardButton]] = []
        for p in matching_presets:
            buttons.append(
                [InlineKeyboardButton(p["title"], callback_data=f"rental_preset:{p['key']}")]
            )
        buttons.append([InlineKeyboardButton("🛠️ Перейти у власний конструктор кілець", callback_data="rental_rmode:custom")])
        buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="rental_back_rmode")])
        await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
        return States.RENTAL_SELECT_PRESET

    # Режим Б: Власний конструктор маршруту (будь-яка зупинка або кільце міста)
    _clear_draft_custom_route_state(draft)
    draft["preset_name"] = None
    draft["via_loops"] = []
    draft["dropoff_stop"] = None
    return await _render_stop_selection_hub(update, context, step="pickup")


async def rental_select_preset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    p_key = query.data.split(":", 1)[1]
    preset = RENTAL_POPULAR_PRESETS.get(p_key)
    if not preset:
        return await _prompt_route_mode(update, context)

    draft = _get_draft(context)
    _clear_draft_custom_route_state(draft)
    draft["preset_name"] = preset["title"]
    draft["pickup_stop"] = preset["pickup_stop"]
    draft["via_loops"] = list(preset["via_loops"])
    draft["dropoff_stop"] = preset["dropoff_stop"]
    draft["wait_minutes"] = int(preset["recommended_wait_min"])

    return await _prompt_wait_time(update, context)


POPULAR_PAGE_SIZE = 10


async def _render_stop_selection_hub(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str = "pickup",
    error_msg: Optional[str] = None,
) -> int:
    """
    Головний екран конструктора маршруту для вибору точки (початкової, проміжних кілець чи кінцевої).
    """
    draft = _get_draft(context)
    context.user_data["rental_stop_step"] = step

    if step == "pickup":
        header = (
            "🟢 <b>КОНСТРУКТОР: ПОЧАТКОВА ЗУПИНКА ОРЕНДНОГО МАРШРУТУ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Ви можете обрати будь-яку трамвайну зупинку Одеси або розворотне кільце:\n"
            "• <i>Ретро-трамвай прибуває завчасно та очікує у межах технологічного інтервалу руху (очікування перед стартом не тарифікується).</i>\n\n"
            "Оберіть зручний спосіб вибору початкової зупинки:"
        )
        target_state = States.RENTAL_SELECT_PICKUP_LOOP
        back_btn = InlineKeyboardButton("⬅️ Назад до вибору режиму", callback_data="rental_back_rmode")
        keyboard = [
            [InlineKeyboardButton("⭐ Популярні зупинки (ТОП-20)", callback_data="rental_stop_pop:pickup:0")],
            [InlineKeyboardButton("🔍 Швидкий пошук за назвою", callback_data="rental_stop_search_prompt:pickup")],
            [InlineKeyboardButton("📍 Обрати за районами міста", callback_data="rental_stop_districts:pickup")],
            [back_btn],
        ]
    elif step == "via":
        chosen_via = draft.get("via_loops", [])
        pickup_title = draft.get("pickup_direction") or draft.get("pickup_stop", "Початкова")
        via_chain = " ➡️ ".join([f"🟢 {pickup_title}"] + [f"🔄 {v}" for v in chosen_via])
        header = (
            "🔄 <b>КОНСТРУКТОР: ПРОМІЖНІ ЗУПИНКИ ТА КІЛЬЦЯ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"Поточна нитка маршруту:\n<b>{via_chain}</b>\n\n"
            "Додайте ще одне кільце або перейдіть до вибору кінцевої зупинки орендного маршруту:"
        )
        target_state = States.RENTAL_SELECT_VIA_LOOPS
        back_btn = InlineKeyboardButton("⬅️ Назад до початкової зупинки", callback_data="rental_back_pickup")
        keyboard = [
            [InlineKeyboardButton("🔄 Обрати розворотне кільце", callback_data="rental_stop_loops:via:0")],
            [InlineKeyboardButton("⭐ Популярні зупинки (ТОП-20)", callback_data="rental_stop_pop:via:0")],
            [InlineKeyboardButton("📍 Обрати за районами міста", callback_data="rental_stop_districts:via")],
            [InlineKeyboardButton("🔍 Швидкий пошук за назвою", callback_data="rental_stop_search_prompt:via")],
            [InlineKeyboardButton("🏁 Обрати кінцеву зупинку маршруту", callback_data="rental_via_done")],
        ]
        if draft.get("via_loops"):
            keyboard.append([InlineKeyboardButton("🗑️ Очистити проміжні зупинки", callback_data="rental_via_clear")])
        keyboard.append([back_btn])
    else:  # dropoff
        chosen_via = draft.get("via_loops", [])
        pickup_title = draft.get("pickup_direction") or draft.get("pickup_stop", "Початкова")
        via_chain = " ➡️ ".join([f"🟢 {pickup_title}"] + [f"🔄 {v}" for v in chosen_via])
        header = (
            "🏁 <b>КОНСТРУКТОР: КІНЦЕВА ЗУПИНКА ОРЕНДНОГО МАРШРУТУ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"Поточна нитка маршруту:\n<b>{via_chain} ➡️ [Кінцева зупинка]</b>\n\n"
            "Оберіть кінцеву зупинку орендного рейсу:"
        )
        target_state = States.RENTAL_SELECT_DROPOFF_LOOP
        back_btn = InlineKeyboardButton("⬅️ Назад до проміжних точок", callback_data="rental_back_via")
        keyboard = [
            [InlineKeyboardButton("🔄 Обрати розворотне кільце", callback_data="rental_stop_loops:dropoff:0")],
            [InlineKeyboardButton("⭐ Популярні зупинки (ТОП-20)", callback_data="rental_stop_pop:dropoff:0")],
            [InlineKeyboardButton("📍 Обрати за районами міста", callback_data="rental_stop_districts:dropoff")],
            [InlineKeyboardButton("🔍 Швидкий пошук за назвою", callback_data="rental_stop_search_prompt:dropoff")],
            [back_btn],
        ]

    if error_msg:
        header = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + header

    await _send_or_edit(update, context, header, InlineKeyboardMarkup(keyboard))
    return target_state


async def _render_popular_stops_picker(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    page: int = 0,
) -> int:
    """Відображає ТОП-20 популярних зупинок Одеси з пагінацією по 10 штук (по 2 в ряд)."""
    draft = _get_draft(context)
    vt = draft.get("transport_type", "TRAM")
    all_pts = get_all_rental_points(vt)
    total_pages = max(1, (len(POPULAR_TRAM_STOPS) + POPULAR_PAGE_SIZE - 1) // POPULAR_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start_idx = page * POPULAR_PAGE_SIZE
    page_items = POPULAR_TRAM_STOPS[start_idx : start_idx + POPULAR_PAGE_SIZE]

    step_labels = {
        "pickup": "посадки",
        "via": "проміжної точки",
        "dropoff": "висадки",
    }
    step_label = step_labels.get(step, "посадки")
    header = (
        f"⭐ <b>ПОПУЛЯРНІ ТА ЕКСКУРСІЙНІ ЗУПИНКИ: ТОЧКА {step_label.upper()}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<i>🔄 — розворотне кільце (можлива стоянка до 10 хв)\n"
        "🚏 — лінійна зупинка (посадка/висадка в межах інтервалу руху)</i>\n\n"
        f"Сторінка {page + 1}/{total_pages}. Оберіть зупинку:"
    )

    buttons: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(page_items), 2):
        row: List[InlineKeyboardButton] = []
        for j in range(2):
            if i + j < len(page_items):
                item = page_items[i + j]
                name = item["name"]
                icon = item["icon"]
                idx = all_pts.index(name) if name in all_pts else 0
                row.append(
                    InlineKeyboardButton(
                        f"{icon} {name}",
                        callback_data=f"rental_spick:{step}:{idx}",
                    )
                )
        buttons.append(row)

    nav_row: List[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Попер.", callback_data=f"rental_stop_pop:{step}:{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Наст. ➡️", callback_data=f"rental_stop_pop:{step}:{page + 1}"))
    if nav_row:
        buttons.append(nav_row)

    buttons.append([InlineKeyboardButton("⬅️ До способів вибору", callback_data=f"rental_stop_hub:{step}")])
    await _send_or_edit(update, context, header, InlineKeyboardMarkup(buttons))

    if step == "pickup":
        return States.RENTAL_SELECT_PICKUP_LOOP
    if step == "via":
        return States.RENTAL_SELECT_VIA_LOOPS
    return States.RENTAL_SELECT_DROPOFF_LOOP


async def _render_districts_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
) -> int:
    """Відображає перелік 6 районів Одеси для вибору зупинки."""
    districts = get_all_districts()
    step_labels = {"pickup": "посадки", "via": "проміжної точки", "dropoff": "висадки"}
    header = (
        f"📍 <b>ОБЕРІТЬ РАЙОН МІСТА ДЛЯ ТОЧКИ {step_labels.get(step, 'посадки').upper()}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Оберіть район, щоб переглянути зупинки трамвайної лінії:"
    )
    buttons: List[List[InlineKeyboardButton]] = []
    for d_idx, d_name in enumerate(districts):
        buttons.append([InlineKeyboardButton(d_name, callback_data=f"rental_stop_dist:{step}:{d_idx}")])
    buttons.append([InlineKeyboardButton("⬅️ До способів вибору", callback_data=f"rental_stop_hub:{step}")])
    await _send_or_edit(update, context, header, InlineKeyboardMarkup(buttons))

    if step == "pickup":
        return States.RENTAL_SELECT_PICKUP_LOOP
    if step == "via":
        return States.RENTAL_SELECT_VIA_LOOPS
    return States.RENTAL_SELECT_DROPOFF_LOOP


async def _render_district_stops(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    district_idx: int,
) -> int:
    """Відображає перелік зупинок для обраного району міста."""
    draft = _get_draft(context)
    vt = draft.get("transport_type", "TRAM")
    all_pts = get_all_rental_points(vt)
    districts = get_all_districts()
    d_name = districts[district_idx] if 0 <= district_idx < len(districts) else districts[0]
    d_stops = get_stops_by_district(d_name)

    header = (
        f"📍 <b>ЗУПИНКИ РАЙОНУ: {d_name}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<i>🔄 — розворотне кільце | 🚏 — лінійна зупинка</i>\n\n"
        "Оберіть зупинку зі списку:"
    )
    buttons: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(d_stops), 2):
        row: List[InlineKeyboardButton] = []
        for j in range(2):
            if i + j < len(d_stops):
                stop_name = d_stops[i + j]
                icon = "🔄" if is_turnaround_loop(stop_name, vt) else "🚏"
                idx = all_pts.index(stop_name) if stop_name in all_pts else 0
                row.append(
                    InlineKeyboardButton(
                        f"{icon} {stop_name}",
                        callback_data=f"rental_spick:{step}:{idx}",
                    )
                )
        buttons.append(row)

    buttons.append([InlineKeyboardButton("⬅️ До вибору районів", callback_data=f"rental_stop_districts:{step}")])
    buttons.append([InlineKeyboardButton("🏠 До способів вибору", callback_data=f"rental_stop_hub:{step}")])
    await _send_or_edit(update, context, header, InlineKeyboardMarkup(buttons))

    if step == "pickup":
        return States.RENTAL_SELECT_PICKUP_LOOP
    if step == "via":
        return States.RENTAL_SELECT_VIA_LOOPS
    return States.RENTAL_SELECT_DROPOFF_LOOP


async def _render_stop_search_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    error_msg: Optional[str] = None,
) -> int:
    """Відображає екран готовності до текстового пошуку зупинки за назвою."""
    context.user_data["rental_stop_step"] = step
    step_labels = {"pickup": "посадки", "via": "проміжної точки", "dropoff": "висадки"}
    header = (
        f"🔍 <b>ШВИДКИЙ ПОШУК ЗУПИНКИ {step_labels.get(step, 'посадки').upper()}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Надішліть сюди у чат повідомлення з назвою або частиною назви зупинки:\n"
        "<i>Наприклад: <b>Канатна</b>, <b>Грецька</b>, <b>Філатова</b>, <b>Дерибасівська</b>, <b>Аркадія</b>, <b>Торгова</b></i>"
    )
    if error_msg:
        header = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + header

    keyboard = [[InlineKeyboardButton("⬅️ До способів вибору", callback_data=f"rental_stop_hub:{step}")]]
    await _send_or_edit(update, context, header, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_SEARCH_STOP_TEXT


async def _render_stop_direction_picker(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    idx: int,
    stop_name: str,
    options: List[Dict[str, Any]],
) -> int:
    """Відображає вибір напрямку руху колії для двосторонньої зупинки."""
    header = (
        f"🚏 <b>НАПРЯМОК РУХУ: {stop_name}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Ця зупинка має кілька посадкових платформ для різних напрямків колії.\n"
        "Оберіть потрібний напрямок руху:"
    )
    buttons: List[List[InlineKeyboardButton]] = []
    for opt in options:
        pid = opt.get("platform_id", "")
        d_name = opt.get("display_name", stop_name)
        buttons.append([
            InlineKeyboardButton(
                f"🚏 {d_name}",
                callback_data=f"rental_spick:{step}:{idx}:{pid}",
            )
        ])
    buttons.append([InlineKeyboardButton("⬅️ Скасувати вибір", callback_data=f"rental_stop_hub:{step}")])
    await _send_or_edit(update, context, header, InlineKeyboardMarkup(buttons))
    if step == "pickup":
        return States.RENTAL_SELECT_PICKUP_LOOP
    if step == "via":
        return States.RENTAL_SELECT_VIA_LOOPS
    return States.RENTAL_SELECT_DROPOFF_LOOP


async def rental_handle_stop_search_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Обробляє текстовий пошук зупинки від замовника з збереженням чистоти чату та врахуванням напрямку."""
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_SEARCH_STOP_TEXT

    query_text = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    step = context.user_data.get("rental_stop_step", "pickup")
    draft = _get_draft(context)
    vt = draft.get("transport_type", "TRAM")
    all_pts = get_all_rental_points(vt)
    matches = search_tram_stops(query_text, transport_type=vt, limit=5)

    if not matches:
        return await _render_stop_search_prompt(
            update,
            context,
            step=step,
            error_msg=f"За запитом «{query_text}» зупинок не знайдено. Спробуйте інше слово або частину назви:",
        )

    header = (
        f"🔍 <b>РЕЗУЛЬТАТИ ПОШУКУ ДЛЯ «{html.escape(query_text)}»:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Оберіть потрібну зупинку та напрямок руху:\n"
        "<i>🔄 — розворотне кільце | 🚏 — лінійна зупинка</i>"
    )
    buttons: List[List[InlineKeyboardButton]] = []
    for match in matches:
        icon = "🔄" if is_turnaround_loop(match, vt) else "🚏"
        idx = all_pts.index(match) if match in all_pts else 0
        dir_options = get_stop_directional_options(match, vt)
        for opt in dir_options:
            pid = opt.get("platform_id", "")
            d_title = opt.get("display_name", match)
            buttons.append([
                InlineKeyboardButton(
                    f"{icon} {d_title}",
                    callback_data=f"rental_spick:{step}:{idx}:{pid}",
                )
            ])
            if len(buttons) >= 8:
                break
        if len(buttons) >= 8:
            break

    buttons.append([InlineKeyboardButton("🔍 Шукати іншу назву", callback_data=f"rental_stop_search_prompt:{step}")])
    buttons.append([InlineKeyboardButton("⬅️ До способів вибору", callback_data=f"rental_stop_hub:{step}")])

    await _send_or_edit(update, context, header, InlineKeyboardMarkup(buttons))
    if step == "pickup":
        return States.RENTAL_SELECT_PICKUP_LOOP
    if step == "via":
        return States.RENTAL_SELECT_VIA_LOOPS
    return States.RENTAL_SELECT_DROPOFF_LOOP


async def rental_handle_stop_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Фіксує обрану зупинку з напрямком руху та спрямовує на наступний крок."""
    query = update.callback_query
    parts = query.data.split(":")
    step = parts[1]
    idx = int(parts[2])
    pid = parts[3] if len(parts) > 3 else ""

    draft = _get_draft(context)
    vt = draft.get("transport_type", "TRAM")
    all_pts = get_all_rental_points(vt)
    chosen_stop = all_pts[idx] if 0 <= idx < len(all_pts) else all_pts[0]

    # Якщо напрямок не був вказаний у callback і зупинка має кілька платформ — пропонуємо обрати напрямок
    if not pid:
        dir_options = get_stop_directional_options(chosen_stop, vt)
        if len(dir_options) > 1:
            await query.answer()
            return await _render_stop_direction_picker(update, context, step, idx, chosen_stop, dir_options)

    # Визначаємо підпис напрямку руху
    chosen_direction_label = ""
    if pid:
        for opt in get_stop_directional_options(chosen_stop, vt):
            if opt.get("platform_id") == pid:
                chosen_direction_label = opt.get("direction", "")
                break

    if step == "pickup":
        await query.answer()
        draft["pickup_stop"] = chosen_stop
        draft["pickup_platform_id"] = pid
        draft["pickup_direction"] = f"{chosen_stop} ({chosen_direction_label})" if chosen_direction_label else chosen_stop
        if draft.pop("_editing_pickup_from_dash", False) and draft.get("dropoff_stop"):
            return await _render_route_dashboard(update, context)
        draft["via_loops"] = []
        draft["via_points"] = []
        return await _render_stop_selection_hub(update, context, step="via")

    elif step == "via":
        await query.answer()
        context.user_data["rental_pending_via"] = {
            "stop_name": chosen_stop,
            "platform_id": pid,
            "direction": chosen_direction_label,
        }
        return await _render_via_alighting_prompt(update, context)

    else:  # dropoff
        if draft.get("pickup_stop") == chosen_stop and not draft.get("via_loops"):
            await query.answer(
                "Для кільцевого маршруту (посадка і кінцева на одній зупинці) оберіть хоча б одне проміжне розворотне кільце!",
                show_alert=True,
            )
            return await _render_stop_selection_hub(update, context, step="via")
        await query.answer()
        draft["dropoff_stop"] = chosen_stop
        draft["dropoff_platform_id"] = pid
        return await _render_route_dashboard(update, context)


async def _render_via_alighting_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Запитує у клієнта, чи планується проміжна висадка пасажирів на обраному кільці."""
    pending = context.user_data.get("rental_pending_via", {})
    stop_name = pending.get("stop_name", "Обране кільце")
    text = (
        f"🔄 <b>ПРОМІЖНЕ КІЛЬЦЕ: {stop_name}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Чи планується на цьому розворотному кільці проміжна висадка пасажирів (фотосесія, прогулянка алеєю)?\n"
    )
    keyboard = [
        [
            InlineKeyboardButton("✅ Так, висадка / прогулянка", callback_data="rental_via_alight:yes"),
            InlineKeyboardButton("❌ Ні, лише технічний розворот", callback_data="rental_via_alight:no"),
        ],
        [InlineKeyboardButton("⬅️ Скасувати вибір точки", callback_data="rental_via_alight:cancel")],
    ]
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_VIA_PROMPT_DROPOFF


async def rental_handle_via_alighting_selected(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Обробляє відповідь щодо висадки пасажирів на проміжному кільці."""
    query = update.callback_query
    await query.answer()
    data = query.data
    if data == "rental_via_alight:cancel":
        context.user_data.pop("rental_pending_via", None)
        return await _render_stop_selection_hub(update, context, step="via")

    choice = data.split(":", 1)[1]
    pending = context.user_data.setdefault("rental_pending_via", {})
    pending["has_dropoff"] = (choice == "yes")
    return await _render_via_wait_prompt(update, context)


async def _render_via_wait_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує час стоянки на кільці (максимум 10 хвилин)."""
    pending = context.user_data.get("rental_pending_via", {})
    stop_name = pending.get("stop_name", "Обране кільце")
    text = (
        f"⏱️ <b>ЧАС СТОЯНКИ: {stop_name}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Оберіть час стоянки вагона (максимум 10 хв, щоб не порушувати регулярний графік лінійних трамваїв):\n"
    )
    if error_msg:
        text = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + text

    keyboard = [
        [
            InlineKeyboardButton("⏱️ 0 хв", callback_data="rental_via_wait:0"),
            InlineKeyboardButton("⏱️ 2 хв", callback_data="rental_via_wait:2"),
            InlineKeyboardButton("⏱️ 5 хв", callback_data="rental_via_wait:5"),
        ],
        [
            InlineKeyboardButton("⏱️ 7 хв", callback_data="rental_via_wait:7"),
            InlineKeyboardButton("⏱️ 10 хв", callback_data="rental_via_wait:10"),
        ],
        [InlineKeyboardButton("⬅️ Назад до висадки", callback_data="rental_via_wait:back")],
    ]
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_VIA_PROMPT_WAIT_MINUTES


async def rental_handle_via_wait_selected(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Обробляє вибір часу стоянки з кнопок."""
    query = update.callback_query
    await query.answer()
    data = query.data
    if data == "rental_via_wait:back":
        return await _render_via_alighting_prompt(update, context)

    mins = int(data.split(":", 1)[1])
    return await _save_via_point_and_continue(update, context, mins)


async def rental_handle_via_wait_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Обробляє введення часу стоянки повідомленням у чат."""
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_VIA_PROMPT_WAIT_MINUTES
    raw = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    if not raw.isdigit():
        return await _render_via_wait_prompt(
            update,
            context,
            error_msg="Будь ласка, введіть число хвилин від 0 до 10.",
        )
    mins = int(raw)
    if mins < 0 or mins > 10:
        return await _render_via_wait_prompt(
            update,
            context,
            error_msg="Максимальний час стоянки — 10 хвилин (введіть від 0 до 10).",
        )
    return await _save_via_point_and_continue(update, context, mins)


async def _save_via_point_and_continue(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    wait_mins: int,
) -> int:
    """Фіксує параметри проміжної точки у draft та повертає до конструктора."""
    draft = _get_draft(context)
    pending = context.user_data.pop("rental_pending_via", {})
    stop_name = pending.get("stop_name", "")
    if stop_name:
        via_points = draft.setdefault("via_points", [])
        via_points.append({
            "stop_name": stop_name,
            "has_dropoff": pending.get("has_dropoff", False),
            "wait_minutes": wait_mins,
            "platform_id": pending.get("platform_id", ""),
            "direction": pending.get("direction", ""),
        })
        via_loops = draft.setdefault("via_loops", [])
        if not via_loops or via_loops[-1] != stop_name:
            via_loops.append(stop_name)

    draft["wait_minutes"] = sum(p.get("wait_minutes", 0) for p in draft.get("via_points", []))
    return await _render_stop_selection_hub(update, context, step="via")


async def _render_route_dashboard(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """
    Екран 4: Дашборд перегляду та точкового редагування створеного маршруту.
    Дозволяє замовнику бачити повний ланцюжок і редагувати точки без повторного введення з нуля.
    """
    draft = _get_draft(context)
    pickup = draft.get("pickup_direction") or draft.get("pickup_stop", "Не обрано")
    dropoff = draft.get("dropoff_stop", "Не обрано")
    via_pts = draft.get("via_points", [])

    via_lines: list[str] = []
    if not via_pts and draft.get("via_loops"):
        for idx, v in enumerate(draft["via_loops"], 1):
            via_lines.append(f" {idx}. 🔄 <b>{v}</b>")
    elif via_pts:
        for idx, vp in enumerate(via_pts, 1):
            alight_str = "висадка: так" if vp.get("has_dropoff") else "висадка: ні"
            w_str = f"стоянка: {vp.get('wait_minutes', 0)} хв"
            via_lines.append(f" {idx}. 🔄 <b>{vp['stop_name']}</b> ({alight_str}, {w_str})")

    via_text = "\n".join(via_lines) if via_lines else " <i>(прямий рейс без проміжних кілець)</i>"
    total_wait = sum(vp.get("wait_minutes", 0) for vp in via_pts) if via_pts else draft.get("wait_minutes", 0)
    draft["wait_minutes"] = total_wait

    text = (
        "🗺️ <b>ВАШ МАРШРУТ (РЕЖИМ ПЕРЕГЛЯДУ ТА РЕДАГУВАННЯ)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🟢 <b>Початкова:</b> {pickup}\n\n"
        f"🔄 <b>Проміжні зупинки та кільця:</b>\n{via_text}\n\n"
        f"🏁 <b>Кінцева:</b> {dropoff}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"⏱️ <b>Загальний час зупинок на кільцях:</b> {total_wait} хв (тарифікується)\n\n"
        "Ви можете затвердити маршрут або відкоригувати окремі точки:"
    )
    if error_msg:
        text = f"⚠️ <b>{html.escape(error_msg)}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + text

    keyboard: list[list[InlineKeyboardButton]] = []
    del_source = via_pts if via_pts else [{"stop_name": v} for v in (draft.get("via_loops") or [])]
    if del_source:
        del_row: list[InlineKeyboardButton] = []
        for i, _vp in enumerate(del_source):
            del_row.append(InlineKeyboardButton(f"❌ Прибрати №{i + 1}", callback_data=f"rental_dash_del:{i}"))
            if len(del_row) == 2:
                keyboard.append(del_row)
                del_row = []
        if del_row:
            keyboard.append(del_row)

    keyboard.append([
        InlineKeyboardButton("➕ Додати ще кільце", callback_data="rental_dash_add_via"),
        InlineKeyboardButton("✏️ Змінити кінцеву", callback_data="rental_dash_edit_dropoff"),
    ])
    keyboard.append([
        InlineKeyboardButton("✏️ Змінити початкову", callback_data="rental_dash_edit_pickup"),
        InlineKeyboardButton("⏱️ Час стоянки", callback_data="rental_dash_edit_wait"),
    ])
    confirm_label = (
        "✅ Зберегти маршрут та повернутися"
        if draft.get("_editing_single_field")
        else "✅ Затвердити маршрут та перейти до дати"
    )
    keyboard.append([InlineKeyboardButton(confirm_label, callback_data="rental_route_confirm")])
    keyboard.append([
        InlineKeyboardButton("⬅️ Змінити режим", callback_data="rental_back_rmode"),
        InlineKeyboardButton("🔄 Скинути", callback_data="rental_dash_reset"),
    ])
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])

    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ROUTE_EDITOR_DASHBOARD


async def rental_handle_dashboard_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Диспетчер дій панелі редагування маршруту."""
    query = update.callback_query
    await query.answer()
    data = query.data
    draft = _get_draft(context)

    if data == "rental_dash_add_via":
        return await _render_stop_selection_hub(update, context, step="via")

    if data == "rental_dash_edit_pickup":
        draft["_editing_pickup_from_dash"] = True
        return await _render_stop_selection_hub(update, context, step="pickup")

    if data == "rental_dash_edit_dropoff":
        return await _render_stop_selection_hub(update, context, step="dropoff")

    if data == "rental_dash_edit_wait":
        return await _prompt_wait_time(update, context)

    if data.startswith("rental_dash_del:"):
        idx = int(data.split(":", 1)[1])
        via_pts = draft.get("via_points", [])
        if via_pts and 0 <= idx < len(via_pts):
            via_pts.pop(idx)
            draft["via_loops"] = [p["stop_name"] for p in via_pts]
            draft["wait_minutes"] = sum(p.get("wait_minutes", 0) for p in via_pts)
        elif draft.get("via_loops") and 0 <= idx < len(draft["via_loops"]):
            draft["via_loops"].pop(idx)
        return await _render_route_dashboard(update, context)

    if data == "rental_dash_reset":
        _clear_draft_custom_route_state(draft)
        draft["via_loops"] = []
        draft["via_points"] = []
        draft["pickup_stop"] = None
        draft["pickup_direction"] = None
        draft["dropoff_stop"] = None
        draft["wait_minutes"] = 0
        return await _render_stop_selection_hub(update, context, step="pickup")

    return await _render_route_dashboard(update, context)


async def rental_handle_stop_hub_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Диспетчер навігації між підрозділами вибору зупинок."""
    query = update.callback_query
    await query.answer()
    data = query.data

    if data.startswith("rental_stop_hub:"):
        step = data.split(":", 1)[1]
        return await _render_stop_selection_hub(update, context, step=step)

    if data.startswith("rental_stop_pop:"):
        _, step, page_str = data.split(":")
        return await _render_popular_stops_picker(update, context, step=step, page=int(page_str))

    if data.startswith("rental_stop_search_prompt:"):
        step = data.split(":", 1)[1]
        return await _render_stop_search_prompt(update, context, step=step)

    if data.startswith("rental_stop_districts:"):
        step = data.split(":", 1)[1]
        return await _render_districts_menu(update, context, step=step)

    if data.startswith("rental_stop_dist:"):
        _, step, d_idx_str = data.split(":")
        return await _render_district_stops(update, context, step=step, district_idx=int(d_idx_str))

    if data.startswith("rental_stop_loops:"):
        _, step, page_str = data.split(":")
        return await _render_loop_picker(update, context, step=step, page=int(page_str))

    if data == "rental_back_pickup":
        return await _render_stop_selection_hub(update, context, step="pickup")

    if data == "rental_back_via":
        return await _render_stop_selection_hub(update, context, step="via")

    return await _render_stop_selection_hub(update, context, step="pickup")


async def _render_loop_picker(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    page: int = 0,
) -> int:
    """
    Відображає пагінований список офіційних розворотних кілець
    для вибору кільця посадки (pickup), проміжних кілець (via) або кільця висадки (dropoff).
    """
    draft = _get_draft(context)
    vt = draft["transport_type"]
    loops = get_available_turning_loops(vt)
    total_pages = max(1, (len(loops) + LOOPS_PAGE_SIZE - 1) // LOOPS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start_idx = page * LOOPS_PAGE_SIZE
    page_loops = loops[start_idx : start_idx + LOOPS_PAGE_SIZE]

    step_labels = {"pickup": "посадки", "via": "проміжного кільця", "dropoff": "висадки"}
    header = (
        f"🔄 <b>РОЗВОРОТНІ КІЛЬЦЯ ОДЕСИ: ТОЧКА {step_labels.get(step, 'посадки').upper()}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<i>На розворотних кільцях дозволена тривала стоянка вагона (до 10 хв) та безпечний розворот.</i>\n\n"
        f"Сторінка {page + 1}/{total_pages}. Оберіть кільце:"
    )
    prefix = f"rental_loop_{step}"
    if step == "pickup":
        target_state = States.RENTAL_SELECT_PICKUP_LOOP
    elif step == "via":
        target_state = States.RENTAL_SELECT_VIA_LOOPS
    else:
        target_state = States.RENTAL_SELECT_DROPOFF_LOOP

    buttons: List[List[InlineKeyboardButton]] = []
    for idx in range(0, len(page_loops), 2):
        row: List[InlineKeyboardButton] = []
        for j in range(2):
            if idx + j < len(page_loops):
                global_i = start_idx + idx + j
                loop_name = page_loops[idx + j]
                row.append(
                    InlineKeyboardButton(
                        f"🔄 {loop_name}",
                        callback_data=f"{prefix}:{global_i}",
                    )
                )
        buttons.append(row)

    # Навігація сторінками
    nav_row: List[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Попер.", callback_data=f"rental_loop_page:{step}:{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Наст. ➡️", callback_data=f"rental_loop_page:{step}:{page + 1}"))
    if nav_row:
        buttons.append(nav_row)

    if step == "via":
        buttons.append(
            [InlineKeyboardButton("✅ Перейти до вибору зупинки висадки", callback_data="rental_via_done")]
        )
        if draft.get("via_loops"):
            buttons.append(
                [InlineKeyboardButton("🗑️ Очистити проміжні зупинки", callback_data="rental_via_clear")]
            )

    buttons.append([InlineKeyboardButton("⬅️ До способів вибору", callback_data=f"rental_stop_hub:{step}")])
    await _send_or_edit(update, context, header, InlineKeyboardMarkup(buttons))
    return target_state


async def rental_handle_loop_pagination(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    _, step, page_str = query.data.split(":")
    return await _render_loop_picker(update, context, step=step, page=int(page_str))


async def rental_handle_pickup_loop_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    idx = int(query.data.split(":")[1])
    draft = _get_draft(context)
    loops = get_available_turning_loops(draft["transport_type"])
    if 0 <= idx < len(loops):
        draft["pickup_stop"] = loops[idx]
        draft["pickup_direction"] = loops[idx]
    if draft.pop("_editing_pickup_from_dash", False) and draft.get("dropoff_stop"):
        return await _render_route_dashboard(update, context)
    draft["via_loops"] = []
    draft["via_points"] = []
    return await _render_stop_selection_hub(update, context, step="via")


async def rental_handle_via_loop_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    idx = int(query.data.split(":")[1])
    draft = _get_draft(context)
    loops = get_available_turning_loops(draft["transport_type"])
    if 0 <= idx < len(loops):
        chosen = loops[idx]
        context.user_data["rental_pending_via"] = {
            "stop_name": chosen,
            "platform_id": "",
            "direction": "",
        }
        return await _render_via_alighting_prompt(update, context)
    return await _render_stop_selection_hub(update, context, step="via")


async def rental_handle_via_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer("Проміжні зупинки очищено")
    draft = _get_draft(context)
    draft["via_loops"] = []
    draft["via_points"] = []
    draft["wait_minutes"] = 0
    return await _render_stop_selection_hub(update, context, step="via")


async def rental_handle_via_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    return await _render_stop_selection_hub(update, context, step="dropoff")


async def rental_handle_dropoff_loop_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    idx = int(query.data.split(":")[1])
    draft = _get_draft(context)
    loops = get_available_turning_loops(draft["transport_type"])
    chosen_loop = loops[idx] if 0 <= idx < len(loops) else draft.get("dropoff_stop")

    if draft.get("pickup_stop") == chosen_loop and not draft.get("via_loops"):
        await query.answer(
            "Для кільцевого маршруту (посадка і кінцева на одній зупинці) оберіть хоча б одне проміжне розворотне кільце!",
            show_alert=True,
        )
        return await _render_stop_selection_hub(update, context, step="via")

    await query.answer()
    draft["dropoff_stop"] = chosen_loop
    return await _render_route_dashboard(update, context)


async def _prompt_wait_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    via_str = " ➡️ ".join(draft.get("via_loops") or []) or "прямий рейс"
    text = (
        "⏱️ <b>ЧАС ТЕХНОЛОГІЧНОЇ / ЕКСКУРСІЙНОЇ СТОЯНКИ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Обраний маршрут:\n<b>{draft['pickup_stop']} ➡️ [{via_str}] ➡️ {draft['dropoff_stop']}</b>\n\n"
        "ℹ️ <i>На зупинці посадки ретро-трамвай прибуває завчасно та очікує замовника в межах технологічного інтервалу лінійних вагонів (до 3–5 хв).</i>\n\n"
        "Оберіть додатковий час стоянки на розворотних кільцях (максимум 10 хвилин, щоб не затримувати лінійний графік):"
    )
    keyboard = [
        [
            InlineKeyboardButton("⏱️ 0 хв", callback_data="rental_wait:0"),
            InlineKeyboardButton("⏱️ 2 хв", callback_data="rental_wait:2"),
            InlineKeyboardButton("⏱️ 5 хв", callback_data="rental_wait:5"),
        ],
        [
            InlineKeyboardButton("⏱️ 7 хв", callback_data="rental_wait:7"),
            InlineKeyboardButton("⏱️ 10 хв", callback_data="rental_wait:10"),
        ],
        [InlineKeyboardButton("⬅️ Змінити маршрут", callback_data="rental_back_rmode")],
    ]
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_SELECT_WAIT_TIME


async def rental_handle_wait_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    wait_min = int(query.data.split(":")[1])
    draft = _get_draft(context)
    draft["wait_minutes"] = wait_min
    return await _render_route_dashboard(update, context)


# ================= 4. КРОК 3: ВИБІР ДАТИ ТА БАЖАНОГО ЧАСУ ПОДАЧІ =================

def _resolve_day_type(rental_date_str: Optional[str]) -> str:
    """Повертає єдиний профіль дня ('WEEKEND' для Сб/Нд, 'WORKDAY' для Пн–Пт) для синхронізації ціни та маршрутного листа."""
    if not rental_date_str:
        return "WORKDAY"
    try:
        parsed = datetime.datetime.strptime(str(rental_date_str).strip(), "%d.%m.%Y").date()
        return "WEEKEND" if parsed.weekday() >= 5 else "WORKDAY"
    except Exception:
        return "WORKDAY"


async def _render_date_selection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    draft = _get_draft(context)
    pickup_stop = draft.get("pickup_stop")
    dropoff_stop = draft.get("dropoff_stop")
    via_loops = list(draft.get("via_loops") or [])
    if pickup_stop and dropoff_stop and pickup_stop == dropoff_stop and not via_loops:
        warn_msg = (
            "Для кільцевого маршруту (посадка і кінцева збігаються) обов'язково "
            "додайте хоча б одне проміжне розворотне кільце або змініть кінцеву зупинку!"
        )
        if update.callback_query:
            try:
                await update.callback_query.answer(warn_msg, show_alert=True)
            except Exception:
                pass
        return await _render_route_dashboard(update, context, error_msg=warn_msg)

    if draft.get("_editing_single_field") and draft.get("_edit_target_kind") == "route" and update.callback_query and update.callback_query.data == "rental_route_confirm":
        draft.pop("_editing_single_field", None)
        draft.pop("_edit_target_kind", None)
        try:
            _compute_draft_wialon_and_price(draft)
        except Exception as exc:
            return await _render_route_dashboard(update, context, error_msg=f"Не вдалося побудувати маршрут: {exc}")
        return await _render_final_confirmation(update, context)

    require_paper = bool(draft.get("_require_paper_min_days")) or draft.get("signing_scenario") == "paper"
    min_days = RENTAL_MIN_DAYS_PAPER if require_paper else RENTAL_MIN_DAYS_KEP
    min_date = datetime.date.today() + datetime.timedelta(days=min_days)

    weekdays_ua = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
    buttons: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for offset in range(12):
        d = min_date + datetime.timedelta(days=offset)
        d_str = d.strftime("%d.%m.%Y")
        wd = weekdays_ua[d.weekday()]
        row.append(
            InlineKeyboardButton(
                f"🗓️ {d.strftime('%d.%m')} ({wd})",
                callback_data=f"rental_date:{d_str}",
            )
        )
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    if draft.get("_editing_single_field"):
        buttons.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        buttons.append([InlineKeyboardButton("⬅️ Змінити час стоянки або маршрут", callback_data="rental_back_rmode")])

    text = (
        "📅 <b>КРОК 3 із 6 — ОБЕРІТЬ ДАТУ ПОЇЗДКИ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Найближча доступна дата замовлення — <b>{min_date.strftime('%d.%m.%Y')} (+{min_days} дні)</b>.\n\n"
        "• Оберіть бажану дату кнопкою нижче;\n"
        "• Або <b>напишіть дату повідомленням</b> у форматі <code>ДД.ММ.РРРР</code> (наприклад: <code>28.05.2026</code>):"
    )
    if error_msg:
        text = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + text

    await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
    return States.RENTAL_SELECT_DATE


async def rental_handle_date_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    date_str = query.data.split(":", 1)[1]
    draft = _get_draft(context)
    require_paper = bool(draft.get("_require_paper_min_days")) or draft.get("signing_scenario") == "paper"
    min_days = RENTAL_MIN_DAYS_PAPER if require_paper else RENTAL_MIN_DAYS_KEP
    min_date = datetime.date.today() + datetime.timedelta(days=min_days)
    max_date = datetime.date.today() + datetime.timedelta(days=180)
    try:
        parsed_date = datetime.datetime.strptime(date_str, "%d.%m.%Y").date()
    except ValueError:
        await query.answer("⚠️ Некоректний формат дати.", show_alert=True)
        return await _render_date_selection(update, context)
    if parsed_date < min_date or parsed_date > max_date:
        await query.answer(
            f"⚠️ Дата поза допустимим діапазоном ({min_date.strftime('%d.%m.%Y')} – {max_date.strftime('%d.%m.%Y')}).",
            show_alert=True,
        )
        return await _render_date_selection(update, context)

    await query.answer()
    draft["rental_date"] = parsed_date.strftime("%d.%m.%Y")
    draft.pop("_require_paper_min_days", None)
    return await _render_slot_selection(update, context)


async def rental_handle_date_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_SELECT_DATE

    raw = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    try:
        parsed_date = datetime.datetime.strptime(raw, "%d.%m.%Y").date()
    except ValueError:
        return await _render_date_selection(
            update,
            context,
            error_msg="Будь ласка, введіть дату у форматі ДД.ММ.РРРР (наприклад, 28.05.2026).",
        )

    draft = _get_draft(context)
    require_paper = bool(draft.get("_require_paper_min_days")) or draft.get("signing_scenario") == "paper"
    min_days = RENTAL_MIN_DAYS_PAPER if require_paper else RENTAL_MIN_DAYS_KEP
    min_date = datetime.date.today() + datetime.timedelta(days=min_days)
    max_date = datetime.date.today() + datetime.timedelta(days=180)
    if parsed_date < min_date:
        return await _render_date_selection(
            update,
            context,
            error_msg=f"Мінімальний термін замовлення — не менше ніж за {min_days} дні (найближча дата: {min_date.strftime('%d.%m.%Y')}).",
        )
    if parsed_date > max_date:
        return await _render_date_selection(
            update,
            context,
            error_msg=f"Бронювання можливе не більше ніж на 180 днів наперед (до {max_date.strftime('%d.%m.%Y')}).",
        )

    draft["rental_date"] = parsed_date.strftime("%d.%m.%Y")
    draft.pop("_require_paper_min_days", None)
    return await _render_slot_selection(update, context)


async def _render_slot_selection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    draft = _get_draft(context)
    date_str = draft["rental_date"]
    pickup = draft.get("pickup_stop", "пл. Старосінна")

    standard_slots = ["10:00", "11:30", "13:00", "14:30", "16:00", "17:30", "19:00"]
    buttons: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for sl in standard_slots:
        row.append(InlineKeyboardButton(f"🕒 {sl}", callback_data=f"rental_slot:{sl}"))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append([InlineKeyboardButton("✍️ Вказати свій час", callback_data="rental_slot:CUSTOM")])
    buttons.append([InlineKeyboardButton("⬅️ Обрати іншу дату", callback_data="rental_back_date")])
    if draft.get("_editing_single_field"):
        buttons.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])

    text = (
        f"🕒 <b>КРОК 3 із 6 — БАЖАНИЙ ЧАС ПОДАЧІ НА {date_str}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Обрана зупинка посадки: <b>{html.escape(str(pickup))}</b>\n\n"
        f"Оберіть бажаний час подачі ретро-вагона зі стандартних вікон або вкажіть власний час:"
    )
    if error_msg:
        text = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + text

    await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
    return States.RENTAL_SELECT_SLOT


async def _render_custom_time_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    text = (
        "🕒 <b>ВКАЖІТЬ БАЖАНИЙ ЧАС ПОДАЧІ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть бажаний час повідомленням у форматі <code>ГГ:ХХ</code> (з <b>06:00</b> до <b>22:00</b>, наприклад: <code>15:30</code>):"
    )
    if error_msg:
        text = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + text
    keyboard = [[InlineKeyboardButton("⬅️ Назад до вибору слотів", callback_data="rental_back_slot")]]
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_CUSTOM_TIME


async def rental_handle_slot_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    chosen = query.data.split(":", 1)[1]
    draft = _get_draft(context)

    if chosen == "CUSTOM":
        await query.answer()
        return await _render_custom_time_prompt(update, context)

    m_slot = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", chosen.strip())
    if not m_slot:
        await query.answer("⚠️ Некоректний час подачі.", show_alert=True)
        return await _render_slot_selection(update, context)
    h, m = int(m_slot.group(1)), int(m_slot.group(2))
    if h < 6 or h > 22 or (h == 22 and m > 0):
        await query.answer("⚠️ Дозволений час подачі: з 06:00 до 22:00.", show_alert=True)
        return await _render_slot_selection(update, context)

    await query.answer()
    draft["rental_time_slot"] = f"{h:02d}:{m:02d}"
    if draft.pop("_editing_single_field", False):
        draft.pop("_edit_target_kind", None)
        try:
            _compute_draft_wialon_and_price(draft)
        except Exception as exc:
            logger.warning(f"Не вдалося перерахувати ціну після зміни дати/часу: {exc}")
        return await _render_final_confirmation(update, context)
    return await _render_wialon_calculation_and_extras(update, context)


async def rental_handle_custom_time_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_CUSTOM_TIME

    raw_t = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    norm_t = re.sub(r"[\.\s]+", ":", raw_t)
    match = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", norm_t)
    if not match:
        return await _render_custom_time_prompt(
            update,
            context,
            error_msg="Будь ласка, введіть коректний час у форматі ГГ:ХХ (наприклад: 15:30).",
        )

    h, m = int(match.group(1)), int(match.group(2))
    if h < 6 or h > 22 or (h == 22 and m > 0):
        return await _render_custom_time_prompt(
            update,
            context,
            error_msg="Оренда та подача трамвая можливі лише у дозволений час руху: з 06:00 до 22:00 (у зв'язку з комендантською годиною та нічним регламентом депо).",
        )

    formatted_t = f"{h:02d}:{m:02d}"
    draft = _get_draft(context)
    draft["rental_time_slot"] = formatted_t
    if draft.pop("_editing_single_field", False):
        draft.pop("_edit_target_kind", None)
        try:
            _compute_draft_wialon_and_price(draft)
        except Exception as exc:
            logger.warning(f"Не вдалося перерахувати ціну після зміни часу: {exc}")
        return await _render_final_confirmation(update, context)
    return await _render_wialon_calculation_and_extras(update, context)


# ================= 5. КРОК 4: КАЛЬКУЛЯЦІЯ МАРШРУТУ ТА ДОДАТКОВІ ПОСЛУГИ =================

def _compute_draft_wialon_and_price(draft: Dict[str, Any]) -> None:
    via_loops = list(draft.get("via_loops") or [])
    calc_input = RentalCalculationInput(
        transport_type=draft["transport_type"],
        wagon_type=draft["engine_wagon_type"],
        depot_base=draft["depot_code"],
        pickup_stop=draft["pickup_stop"],
        dropoff_stop=draft["dropoff_stop"],
        via_loops=via_loops,
        intermediate_loop=via_loops[0] if via_loops else None,
        wait_minutes_at_loop=int(draft.get("wait_minutes", 0)),
        total_wait_minutes=int(draft.get("wait_minutes", 0)),
        day_type=_resolve_day_type(draft.get("rental_date")),
        departure_time=draft.get("rental_time_slot") or "12:00",
    )
    calc_out = calculate_rental_route(calc_input)

    draft["depot_code"] = calc_out.depot_base
    draft["distance_pull_out_km"] = calc_out.phase_1_dispatch.distance_km
    draft["distance_route_km"] = calc_out.phase_2_rental.distance_km
    draft["distance_pull_in_km"] = calc_out.phase_3_return.distance_km
    draft["total_distance_km"] = calc_out.total_billable_km

    draft["duration_pull_out_min"] = calc_out.phase_1_dispatch.motion_minutes
    draft["duration_route_min"] = calc_out.phase_2_rental.motion_minutes
    draft["duration_pull_in_min"] = calc_out.phase_3_return.motion_minutes
    draft["total_duration_min"] = calc_out.total_duration_minutes
    draft["formatted_duration"] = calc_out.formatted_total_duration

    price_bd = calculate_rental_price_breakdown(
        RentalPriceInput(
            wagon_key=draft["wagon_key"],
            total_billable_km=calc_out.total_billable_km,
            total_duration_minutes=calc_out.total_duration_minutes,
            wait_minutes=int(draft.get("wait_minutes", 0)),
            extra_service_keys=list(draft.get("extra_services") or []),
        )
    )
    draft["billable_minutes"] = price_bd.billable_minutes
    draft["time_price_uah"] = price_bd.time_price_uah
    draft["without_vat_uah"] = price_bd.without_vat_uah
    draft["vat_20_uah"] = price_bd.vat_20_uah
    draft["km_price_uah"] = price_bd.time_price_uah
    draft["wait_price_uah"] = 0.0
    draft["extras_price_uah"] = price_bd.extras_price_uah
    draft["total_price_uah"] = price_bd.total_price_uah
    draft["selected_extras_titles"] = price_bd.selected_extras_titles


async def _render_wialon_calculation_and_extras(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    draft = _get_draft(context)
    try:
        _compute_draft_wialon_and_price(draft)
    except Exception as exc:
        logger.error(f"Помилка розрахунку маршруту Wialon: {exc}")
        await _send_or_edit(
            update,
            context,
            f"⚠️ Не вдалося побудувати маршрут між обраними точками: {html.escape(str(exc))}\nСпробуйте обрати іншу комбінацію кілець.",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Обрати інший маршрут", callback_data="rental_back_rmode")]]),
        )
        return States.RENTAL_SELECT_ROUTE_MODE

    via_str = " ➡️ ".join(draft.get("via_loops") or []) or "прямий рейс"
    selected_extras = set(draft.get("extra_services") or [])

    h_part = draft["billable_minutes"] // 60
    m_part = draft["billable_minutes"] % 60
    billable_label = f"{draft['billable_minutes']} хв ({h_part} год {m_part:02d} хв)" if m_part else f"{h_part} год ({draft['billable_minutes']} хв)"
    min_note = " <i>(застосовано мін. замовлення 1 год)</i>" if draft["total_duration_min"] < 60 else ""

    text = (
        "📊 <b>КРОК 4 із 6 — КАЛЬКУЛЯЦІЯ МАРШРУТУ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🚊 <b>Транспорт:</b> {draft['wagon_title']}\n"
        f"📅 <b>Дата та час:</b> <b>{draft['rental_date']}</b> о <b>{draft['rental_time_slot']}</b>\n"
        f"🗺️ <b>Маршрут:</b> {draft['pickup_stop']} ➡️ [{via_str}] ➡️ {draft['dropoff_stop']}\n\n"
        f"📏 <b>Пофазний баланс руху та часу:</b>\n"
        f"1️⃣ <b>Подача з депо:</b> {draft['distance_pull_out_km']:.2f} км ({draft['duration_pull_out_min']} хв)\n"
        f"2️⃣ <b>Орендний маршрут:</b> {draft['distance_route_km']:.2f} км ({draft['duration_route_min']} хв руху + {draft['wait_minutes']} хв стоянки)\n"
        f"3️⃣ <b>Повернення у депо:</b> {draft['distance_pull_in_km']:.2f} км ({draft['duration_pull_in_min']} хв)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⏳ <b>Розрахунковий час оплати:</b> <b>{billable_label}</b>{min_note}\n\n"
        f"💰 <b>Фінансовий розрахунок:</b>\n"
        f"• Оренда вагона РЕТРО: <b>{format_money_ua(draft['time_price_uah'])} грн</b>\n"
        f"• Додаткові послуги: <b>{format_money_ua(draft['extras_price_uah'])} грн</b>\n"
        f"• Сума без ПДВ: <b>{format_money_ua(draft['without_vat_uah'])} грн</b>\n"
        f"• ПДВ, 20%: <b>{format_money_ua(draft['vat_20_uah'])} грн</b>\n"
        f"💳 <b>РАЗОМ ДО СПЛАТИ З ПДВ: {format_money_ua(draft['total_price_uah'])} грн</b>\n\n"
        f"👇 <i>За бажанням додайте сервісні опції та натисніть «Продовжити»:</i>"
    )

    buttons: List[List[InlineKeyboardButton]] = []
    for svc_key, svc_info in RENTAL_EXTRA_SERVICES.items():
        mark = "☑️" if svc_key in selected_extras else "⬜"
        buttons.append(
            [
                InlineKeyboardButton(
                    f"{mark} {svc_info['title']} (+{svc_info['price_uah']:.0f} грн)",
                    callback_data=f"rental_extra:{svc_key}",
                )
            ]
        )

    if draft.get("_editing_single_field"):
        buttons.append([InlineKeyboardButton("✅ Зберегти доппослуги та повернутися", callback_data="rental_back_final_confirm")])
    else:
        buttons.append([InlineKeyboardButton("✅ Продовжити -> Вибір формату договору", callback_data="rental_extras_done")])
        buttons.append([InlineKeyboardButton("⬅️ Змінити час або дату", callback_data="rental_back_slot")])
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
    return States.RENTAL_SELECT_EXTRAS


async def rental_toggle_extra(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    svc_key = query.data.split(":", 1)[1]
    draft = _get_draft(context)
    extras_list: List[str] = list(draft.get("extra_services") or [])
    if svc_key in extras_list:
        extras_list.remove(svc_key)
    else:
        extras_list.append(svc_key)
    draft["extra_services"] = extras_list
    return await _render_wialon_calculation_and_extras(update, context)


# ================= 6. КРОК 5: ВИБІР СЦЕНАРІЮ ПІДПИСАННЯ ДОГОВОРУ =================

async def rental_prompt_signing_scenario(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if query:
        await query.answer()

    draft = _get_draft(context)
    text = (
        "✍️ <b>КРОК 5 із 6 — ОБЕРІТЬ СПОСІБ ПІДПИСАННЯ ДОГОВОРУ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📱 <b>Варіант А — Електронний договір (Дія.Підпис / КЕП .p7s):</b>\n"
        f"• Ви підписуєте PDF-договір у додатку «Дія» або онлайн-сервісі «Вчасно» та завантажуєте підписаний файл (<code>.p7s</code> або PDF з КЕП) прямо в бот (мін. за {RENTAL_MIN_DAYS_KEP} дні до рейсу).\n\n"
        f"🏢 <b>Варіант Б — Паперовий договір в Управлінні КП:</b>\n"
        f"• Особисте підписання за адресою: <b>м. Одеса, вул. Водопровідна, 1</b> (Пн–Пт, 08:00–17:00, мін. за {RENTAL_MIN_DAYS_PAPER} дні до рейсу).\n\n"
        f"⏳ <i>Для обох форматів після погодження часу Депо діє ліміт <b>{RENTAL_PAPER_LOCK_HOURS} годин</b> на завантаження підписаного договору.</i>"
    )
    keyboard = [
        [
            InlineKeyboardButton(
                "📱 Електронний договір (Дія.Підпис / КЕП)",
                callback_data="rental_sign:kep",
            )
        ],
        [
            InlineKeyboardButton(
                "🏢 Паперовий договір в Управлінні КП",
                callback_data="rental_sign:paper",
            )
        ],
    ]
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Назад до калькуляції", callback_data="rental_back_extras")])
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_SELECT_SIGNING_SCENARIO


async def rental_handle_signing_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    scenario = query.data.split(":", 1)[1]
    draft = _get_draft(context)

    if scenario == "paper" and draft.get("rental_date"):
        try:
            chosen_date = datetime.datetime.strptime(draft["rental_date"], "%d.%m.%Y").date()
            min_paper_date = datetime.date.today() + datetime.timedelta(days=RENTAL_MIN_DAYS_PAPER)
            if chosen_date < min_paper_date:
                draft["_require_paper_min_days"] = True
                warn_text = (
                    f"⚠️ <b>ПАПЕРОВИЙ ДОГОВІР ПОТРЕБУЄ ЩОНАЙМЕНШЕ {RENTAL_MIN_DAYS_PAPER} ДНІ ДО РЕЙСУ</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"Ви обрали дату поїздки <b>{draft['rental_date']}</b>, але для особистого підписання паперового договору в Управлінні КП «ОМЕТ» "
                    f"найближча допустима дата — <b>{min_paper_date.strftime('%d.%m.%Y')} (+{RENTAL_MIN_DAYS_PAPER} дні)</b>.\n\n"
                    f"Оберіть електронне підписання (КЕП / Дія.Підпис доступне за {RENTAL_MIN_DAYS_KEP} дні) або змініть дату поїздки:"
                )
                warn_kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("📱 Обрати електронний договір (Дія.Підпис / КЕП)", callback_data="rental_sign:kep")],
                    [InlineKeyboardButton(f"📅 Обрати іншу дату (+{RENTAL_MIN_DAYS_PAPER} дні)", callback_data="rental_back_date")],
                    [InlineKeyboardButton("⬅️ Назад", callback_data="rental_back_final_confirm" if draft.get("_editing_single_field") else "rental_back_extras")],
                ])
                await _send_or_edit(update, context, warn_text, warn_kb)
                return States.RENTAL_SELECT_SIGNING_SCENARIO
        except ValueError:
            pass

    draft.pop("_require_paper_min_days", None)
    draft["signing_scenario"] = scenario
    if draft.pop("_editing_single_field", False):
        draft.pop("_edit_target_kind", None)
        return await _render_final_confirmation(update, context)
    return await _render_safety_briefing(update, context)


# ================= 7. КРОК 6: ПРАВИЛА БЕЗПЕКИ, СТАТУС ТА РЕКВІЗИТИ ЗАМОВНИКА =================

async def _render_safety_briefing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (
        "🛡️ <b>ОБОВ'ЯЗКОВИЙ ІНСТРУКТАЖ ІЗ ПОЖЕЖНОЇ, ЕЛЕКТРО- ТА ТЕХНІЧНОЇ БЕЗПЕКИ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Перед формуванням Договору оренди Замовник зобов'язаний ознайомитися та погодитися з правилами безпеки КП «ОМЕТ»:\n\n"
        "1️⃣ <b>Посадка, висадка та стоянка:</b> посадка та висадка пасажирів здійснюються виключно на погоджених у маршрутному листі зупинках або розворотних кільцях після повної зупинки вагона за командою водія; тривала стоянка та фотозупинки проводяться лише на розворотних кільцях.\n"
        "2️⃣ <b>Пожежна та електробезпека:</b> у салоні категорично заборонено куріння (включно з вейпами/електронними сигаретами/IQOS), використання свічок, бенгальських вогнів, хлопавок, піротехніки та будь-якого відкритого вогню.\n"
        "3️⃣ <b>Безпека під час руху:</b> забороняється відволікати водія, заважати керуванню, висовуватися з вікон або дверей, самостійно відчиняти двері під час руху.\n"
        "4️⃣ <b>Санітарний стан та акустика:</b> у салоні заборонено смітити, розпивати міцні спиртні напої. Використання звукопідсилювальної апаратури має бути комфортним і не заважати керуванню вагоном.\n"
        "5️⃣ <b>Місткість:</b> кількість пасажирів у салоні не повинна перевищувати 40 осіб.\n\n"
        "Підтвердіть ознайомлення з правилами безпеки:"
    )
    keyboard = [
        [
            InlineKeyboardButton(
                "✅ Ознайомлений(а) та погоджуюсь",
                callback_data="rental_safety_accept",
            )
        ],
        [InlineKeyboardButton("⬅️ Назад до формату договору", callback_data="rental_back_signing")],
        [InlineKeyboardButton("❌ Відхилити", callback_data="rental_hub")],
    ]
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_SAFETY_BRIEFING


async def rental_handle_safety_accepted(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    return await _render_customer_type_selection(update, context)


async def _render_customer_type_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (
        "👤 <b>КРОК 6 із 6 — СТАТУС ТА РЕКВІЗИТИ ЗАМОВНИКА</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Оберіть правовий статус платника для формування офіційного Договору перевезення:\n\n"
        "• <b>Фізична особа</b> — звичайний громадянин (паспорт / ID-картка та РНОКПП);\n"
        "• <b>ФОП</b> — підприємець (Виписка з ЄДР та РНОКПП);\n"
        "• <b>Юридична особа</b> — компанія / організація (ТОВ, ПП, код ЄДРПОУ 8 цифр)."
    )
    keyboard = [
        [InlineKeyboardButton("🚶 Фізична особа (громадянин)", callback_data="rental_cust_type:individual")],
        [InlineKeyboardButton("💼 ФОП (Підприємець)", callback_data="rental_cust_type:fop")],
        [InlineKeyboardButton("🏢 Юридична особа (ТОВ тощо)", callback_data="rental_cust_type:legal_entity")],
        [InlineKeyboardButton("⬅️ Назад до інструктажу", callback_data="rental_back_safety")],
    ]
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_SELECT_CUSTOMER_TYPE


# ================= ГІЛКА 1: ФІЗИЧНА ОСОБА =================

async def _render_individual_name_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Відображає запит на введення ПІБ фізичної особи."""
    prompt_text = (
        "🚶 <b>ФІЗИЧНА ОСОБА (ГРОМАДЯНИН)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть <b>Ваше ПІБ повністю</b>\n"
        "(наприклад: <code>Перепелиця Олег Олександрович</code>):"
    )
    if error_msg:
        prompt_text = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt_text

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити статус замовника", callback_data="rental_back_cust_type")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt_text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_CUSTOMER_NAME


async def _render_customer_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE, error_msg: Optional[str] = None) -> int:
    return await _render_individual_name_input(update, context, error_msg=error_msg)


async def rental_handle_customer_type_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    draft = _get_draft(context)
    draft.pop("_editing_single_field", None)
    if query:
        await query.answer()
        chosen_type = query.data.split(":", 1)[1]
        prev_type = draft.get("customer_type")
        if prev_type != chosen_type:
            for stale_key in (
                "company_name",
                "user_passport",
                "signer_name",
                "signer_title",
                "foundation_doc",
                "user_tax_id",
                "user_address",
                "user_full_name",
            ):
                draft.pop(stale_key, None)
        draft["customer_type"] = chosen_type

    chosen = draft.get("customer_type", "individual")
    if chosen == "legal_entity":
        return await _render_legal_edrpou_input(update, context)
    if chosen == "fop":
        return await _render_fop_name_input(update, context)
    return await _render_individual_name_input(update, context)


async def _render_individual_phone_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Відображає запит на введення контактного номера телефону громадянина."""
    phone_prompt = "📞 Введіть Ваш <b>контактний номер телефону</b> (наприклад: <code>+380501234567</code>):"
    if error_msg:
        phone_prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + phone_prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити ПІБ", callback_data="rental_back_name")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, phone_prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_CUSTOMER_PHONE


async def _render_customer_phone_input(update: Update, context: ContextTypes.DEFAULT_TYPE, error_msg: Optional[str] = None) -> int:
    return await _render_individual_phone_input(update, context, error_msg=error_msg)


async def rental_handle_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_CUSTOMER_NAME

    name_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    ok, normalized_name, err_msg = validate_person_full_name(name_val)
    if not ok:
        return await _render_individual_name_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_full_name"] = normalized_name
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_individual_phone_input(update, context)


async def rental_handle_phone_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_CUSTOMER_PHONE

    phone_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    uid = update.effective_user.id if update.effective_user else None
    ok, normalized_phone, err_msg = validate_ua_phone(phone_val, user_id=uid)
    if not ok:
        return await _render_individual_phone_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_phone"] = normalized_phone
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_individual_passport_input(update, context)


async def _render_individual_passport_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує паспорт або ID-картку фізичної особи."""
    prompt = (
        "🪪 <b>ПАСПОРТНІ ДАНІ ЗАМОВНИКА</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть серію та номер паспорта громадянина України або номер ID-картки\n"
        "(наприклад: <code>паспорт КМ 123456, виданий Приморським РВ</code> або <code>ID-картка №001234567</code>):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити номер телефону", callback_data="rental_back_phone")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_INDIVIDUAL_PASSPORT


async def rental_handle_individual_passport_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.callback_query:
        await update.callback_query.answer()
        draft["user_passport"] = "Вказується при підписанні"
    elif update.message and update.message.text:
        try:
            await update.message.delete()
        except Exception:
            pass
        val = update.message.text.strip()
        ok, norm_passp, err_msg = validate_ukr_passport(val)
        if not ok:
            return await _render_individual_passport_input(
                update,
                context,
                error_msg=err_msg,
            )
        draft["user_passport"] = norm_passp

    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_individual_address_input(update, context)


async def _render_individual_address_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує офіційну адресу реєстрації місця проживання фізичної особи (обов'язково)."""
    prompt = (
        "📍 <b>АДРЕСА РЕЄСТРАЦІЇ (ПРОПИСКА)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть офіційну адресу реєстрації місця проживання (згідно паспорта або витягу)\n"
        "(наприклад: <code>65000, м. Одеса, вул. Канатна, 15, кв. 10</code>):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити паспортні дані", callback_data="rental_back_passport")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_INDIVIDUAL_ADDRESS


async def rental_handle_individual_address_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_INDIVIDUAL_ADDRESS

    addr_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    ok, norm_addr, err_msg = validate_postal_address(addr_val)
    if not ok:
        return await _render_individual_address_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_address"] = norm_addr
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_individual_tax_input(update, context)


async def _render_individual_tax_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує РНОКПП (ІПН) фізичної особи — обов'язково 10 цифр."""
    prompt = (
        "🪪 <b>РНОКПП (ІПН) ЗАМОВНИКА</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть Ваш реєстраційний номер облікової картки платника податків (рівно 10 цифр):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити адресу реєстрації", callback_data="rental_back_indiv_addr")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_INDIVIDUAL_TAX_ID


async def _render_customer_tax_input(update: Update, context: ContextTypes.DEFAULT_TYPE, error_msg: Optional[str] = None) -> int:
    return await _render_individual_tax_input(update, context, error_msg=error_msg)


async def rental_handle_individual_tax_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_INDIVIDUAL_TAX_ID

    tax_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    uid = update.effective_user.id if update.effective_user else None
    ok, digits, err_msg = validate_rnokpp_tax_id(tax_val, user_id=uid)
    if not ok:
        return await _render_individual_tax_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_tax_id"] = digits
    draft.pop("_editing_single_field", None)
    return await _render_final_confirmation(update, context)


async def rental_handle_tax_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await rental_handle_individual_tax_input(update, context)


# ================= ГІЛКА 2: ФОП (ПІДПРИЄМЕЦЬ) =================

async def _render_fop_name_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує ПІБ фізичної особи-підприємця."""
    prompt = (
        "💼 <b>ФОП (ПІДПРИЄМЕЦЬ)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть <b>ПІБ підприємця повністю</b>\n"
        "(наприклад: <code>Коваленко Сергій Васильович</code>):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити статус замовника", callback_data="rental_back_cust_type")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_FOP_NAME


async def rental_handle_fop_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_FOP_NAME

    name_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    ok, clean_name, err_msg = validate_person_full_name(name_val)
    if not ok:
        return await _render_fop_name_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_full_name"] = clean_name
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_fop_tax_input(update, context)


async def _render_fop_tax_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує РНОКПП (ІПН ФОП) — рівно 10 цифр."""
    prompt = (
        "🪪 <b>РНОКПП (ІПН ФОП)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть <b>РНОКПП підприємця (10 цифр)</b> для зазначення в Договорі та Рахунку:"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити ПІБ ФОП", callback_data="rental_back_fop_name")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_FOP_TAX_ID


async def rental_handle_fop_tax_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_FOP_TAX_ID

    tax_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    uid = update.effective_user.id if update.effective_user else None
    ok, digits, err_msg = validate_rnokpp_tax_id(tax_val, user_id=uid)
    if not ok:
        return await _render_fop_tax_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_tax_id"] = digits
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_fop_address_input(update, context)


async def _render_fop_address_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує податкову адресу реєстрації ФОП (обов'язково)."""
    prompt = (
        "📍 <b>ПОДАТКОВА АДРЕСА РЕЄСТРАЦІЇ ФОП</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть офіційну податкову адресу реєстрації підприємця\n"
        "(наприклад: <code>65012, м. Одеса, вул. Рішельєвська, 28, кв. 4</code>):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити РНОКПП ФОП", callback_data="rental_back_fop_tax")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_FOP_ADDRESS


async def rental_handle_fop_address_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_FOP_ADDRESS

    addr_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    ok, norm_addr, err_msg = validate_postal_address(addr_val)
    if not ok:
        return await _render_fop_address_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_address"] = norm_addr
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_fop_edr_input(update, context)


async def _render_fop_edr_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує підставу діяльності ФОП (Виписка з ЄДР)."""
    prompt = (
        "📄 <b>ПІДСТАВА ДІЯЛЬНОСТІ ФОП</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Оберіть стандартне формулювання для договору або введіть номер і дату виписки з ЄДР вручну:"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = [
        [InlineKeyboardButton("📄 Згідно Виписки з ЄДР (стандартно)", callback_data="rental_fop_edr_std")],
    ]
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити податкову адресу", callback_data="rental_back_fop_addr")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_FOP_EDR_DOC


async def rental_handle_fop_edr_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.callback_query:
        await update.callback_query.answer()
        draft["foundation_doc"] = "Виписки з Єдиного державного реєстру"
    elif update.message and update.message.text:
        try:
            await update.message.delete()
        except Exception:
            pass
        ok, norm_doc, err_msg = validate_signer_or_foundation(update.message.text.strip())
        if not ok:
            return await _render_fop_edr_input(update, context, error_msg=err_msg)
        draft["foundation_doc"] = norm_doc

    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_fop_phone_input(update, context)


async def _render_fop_phone_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує контактний телефон ФОП."""
    prompt = "📞 Введіть <b>контактний номер телефону підприємця</b> (наприклад: <code>+380671234567</code>):"
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити підставу діяльності", callback_data="rental_back_fop_edr")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_FOP_PHONE


async def rental_handle_fop_phone_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_FOP_PHONE

    phone_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    uid = update.effective_user.id if update.effective_user else None
    ok, norm_phone, err_msg = validate_ua_phone(phone_val, user_id=uid)
    if not ok:
        return await _render_fop_phone_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_phone"] = norm_phone
    draft.pop("_editing_single_field", None)
    return await _render_final_confirmation(update, context)


# ================= ГІЛКА 3: ЮРИДИЧНА ОСОБА =================

async def _render_legal_edrpou_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує код ЄДРПОУ організації (8 цифр)."""
    prompt = (
        "🏢 <b>ЮРИДИЧНА ОСОБА</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть <b>код ЄДРПОУ організації</b> (рівно 8 цифр):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити статус замовника", callback_data="rental_back_cust_type")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_LEGAL_EDRPOU


async def rental_handle_legal_edrpou_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_LEGAL_EDRPOU

    val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    uid = update.effective_user.id if update.effective_user else None
    ok, digits, err_msg = validate_edrpou_code(val, user_id=uid)
    if not ok:
        return await _render_legal_edrpou_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_tax_id"] = digits
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_legal_name_input(update, context)


async def _render_legal_name_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує повне найменування юридичної особи."""
    prompt = (
        "🏢 <b>НАЙМЕНУВАННЯ ПІДПРИЄМСТВА / ОРГАНІЗАЦІЇ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть <b>повне найменування юридичної особи</b>\n"
        "(наприклад: <code>ТОВ «Одеський Туристичний Центр»</code>):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити код ЄДРПОУ", callback_data="rental_back_legal_edrpou")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_LEGAL_NAME


async def rental_handle_legal_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_LEGAL_NAME

    name_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    ok, norm_name, err_msg = validate_legal_company_name(name_val)
    if not ok:
        return await _render_legal_name_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_full_name"] = norm_name
    draft["company_name"] = norm_name
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_legal_address_input(update, context)


async def _render_legal_address_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує офіційну юридичну адресу та банківські реквізити організації."""
    prompt = (
        "📍 <b>ЮРИДИЧНА АДРЕСА ТА РЕКВІЗИТИ ОРГАНІЗАЦІЇ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть юридичну адресу та реквізити підприємства\n"
        "(наприклад: <code>вул. Водопровідна, 1, м. Одеса, 65007, IBAN UA..., в АБ «УКРГАЗБАНК», МФО 320478, ІПН ...</code>):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити назву компанії", callback_data="rental_back_legal_name")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_LEGAL_ADDRESS


async def rental_handle_legal_address_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_LEGAL_ADDRESS

    addr_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    ok, norm_addr, err_msg = validate_postal_address(addr_val, check_optional_iban=True)
    if not ok:
        return await _render_legal_address_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_address"] = norm_addr
    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_legal_signer_input(update, context)


async def _render_legal_signer_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує інформацію про підписанта та документ повноважень юридичної особи."""
    prompt = (
        "✍️ <b>ПІДПИСАНТ ТА ПІДСТАВА ПОВНОВАЖЕНЬ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Введіть посаду та ПІБ підписанта, а також документ-підставу\n"
        "(наприклад: <code>директор Коваленко Іван Іванович, діє на підставі Статуту</code>):"
    )
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = [
        [InlineKeyboardButton("📄 За замовчуванням: директор на підставі Статуту", callback_data="rental_legal_signer_std")],
    ]
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити юридичну адресу", callback_data="rental_back_legal_addr")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_LEGAL_SIGNER


async def rental_handle_legal_signer_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    if update.callback_query:
        await update.callback_query.answer()
        draft["signer_title"] = "директора"
        draft["signer_name"] = draft.get("user_full_name", "Керівник")
        draft["foundation_doc"] = "Статуту"
    elif update.message and update.message.text:
        try:
            await update.message.delete()
        except Exception:
            pass
        ok, norm_signer, err_msg = validate_signer_or_foundation(update.message.text.strip())
        if not ok:
            return await _render_legal_signer_input(update, context, error_msg=err_msg)
        draft["signer_name"] = norm_signer
        draft["signer_title"] = "директора"
        draft["foundation_doc"] = "Статуту"

    if draft.pop("_editing_single_field", False):
        return await _render_final_confirmation(update, context)
    return await _render_legal_phone_input(update, context)


async def _render_legal_phone_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    error_msg: Optional[str] = None,
) -> int:
    """Запитує контактний номер телефону уповноваженої особи / секретаріату юрособи."""
    prompt = "📞 Введіть <b>контактний номер телефону</b> уповноваженої особи (наприклад: <code>+380487175400</code>):"
    if error_msg:
        prompt = f"⚠️ <b>{html.escape(str(error_msg))}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" + prompt

    draft = _get_draft(context)
    keyboard = []
    if draft.get("_editing_single_field"):
        keyboard.append([InlineKeyboardButton("⬅️ Назад до перевірки даних", callback_data="rental_back_final_confirm")])
    else:
        keyboard.append([InlineKeyboardButton("⬅️ Змінити підписанта", callback_data="rental_back_legal_signer")])
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, prompt, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_ENTER_LEGAL_PHONE


async def rental_handle_legal_phone_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg or not msg.text:
        return States.RENTAL_ENTER_LEGAL_PHONE

    phone_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    uid = update.effective_user.id if update.effective_user else None
    ok, norm_phone, err_msg = validate_ua_phone(phone_val, user_id=uid)
    if not ok:
        return await _render_legal_phone_input(
            update,
            context,
            error_msg=err_msg,
        )

    draft = _get_draft(context)
    draft["user_phone"] = norm_phone
    draft.pop("_editing_single_field", None)
    return await _render_final_confirmation(update, context)


async def rental_handle_back_to_final_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    draft = _get_draft(context)
    draft.pop("_editing_single_field", None)
    draft.pop("_edit_target_kind", None)
    draft.pop("_require_paper_min_days", None)
    return await _render_final_confirmation(update, context)


async def rental_handle_draft_edit_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Дозволяє відредагувати будь-який параметр замовлення або реквізит прямо з екрану фінальної перевірки."""
    query = update.callback_query
    if query:
        await query.answer()
    field = query.data.split(":", 1)[1] if query and ":" in query.data else "name"
    draft = _get_draft(context)
    draft["_editing_single_field"] = True
    draft["_edit_target_kind"] = field

    if field == "wagon":
        return await _render_wagon_selection(update, context)
    if field == "route":
        return await _render_route_dashboard(update, context)
    if field == "datetime":
        return await _render_date_selection(update, context)
    if field == "extras":
        return await _render_wialon_calculation_and_extras(update, context)
    if field == "signing":
        return await rental_prompt_signing_scenario(update, context)

    cust_type = draft.get("customer_type", "individual")

    if cust_type == "legal_entity":
        if field == "tax_id":
            return await _render_legal_edrpou_input(update, context)
        if field == "name":
            return await _render_legal_name_input(update, context)
        if field == "address":
            return await _render_legal_address_input(update, context)
        if field == "signer":
            return await _render_legal_signer_input(update, context)
        if field == "phone":
            return await _render_legal_phone_input(update, context)
    elif cust_type == "fop":
        if field == "name":
            return await _render_fop_name_input(update, context)
        if field == "tax_id":
            return await _render_fop_tax_input(update, context)
        if field == "address":
            return await _render_fop_address_input(update, context)
        if field == "signer":
            return await _render_fop_edr_input(update, context)
        if field == "phone":
            return await _render_fop_phone_input(update, context)
    else:
        if field == "name":
            return await _render_individual_name_input(update, context)
        if field == "phone":
            return await _render_individual_phone_input(update, context)
        if field == "passport":
            return await _render_individual_passport_input(update, context)
        if field == "address":
            return await _render_individual_address_input(update, context)
        if field == "tax_id":
            return await _render_individual_tax_input(update, context)

    return await _render_final_confirmation(update, context)


async def _render_final_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _get_draft(context)
    draft.pop("_editing_single_field", None)
    draft.pop("_edit_target_kind", None)
    via_str = " ➡️ ".join(draft.get("via_loops") or []) or "прямий рейс"
    scenario_ua = (
        f"📱 Електронний договір (Дія.Підпис / КЕП — бронь {RENTAL_PAPER_LOCK_HOURS} год)"
        if draft.get("signing_scenario", "kep") == "kep"
        else f"🏢 Паперовий в Управлінні КП (вул. Водопровідна, 1 — бронь {RENTAL_PAPER_LOCK_HOURS} год)"
    )

    billable = int(draft.get("billable_minutes") or 60)
    h_part = billable // 60
    m_part = billable % 60
    billable_label = f"{billable} хв ({h_part} год {m_part:02d} хв)" if m_part else f"{h_part} год ({billable} хв)"
    min_note = " (застосовано мін. замовлення 1 год)" if draft.get("total_duration_min", 0) < 60 else ""

    cust_type = draft.get("customer_type", "individual")
    edit_rows: List[List[InlineKeyboardButton]] = []
    if cust_type == "legal_entity":
        cust_summary = (
            f"🏢 <b>Замовник (Юридична особа):</b> {html.escape(str(draft.get('user_full_name') or 'Замовник'))}\n"
            f"🔢 <b>Код ЄДРПОУ:</b> <code>{html.escape(str(draft.get('user_tax_id') or '—'))}</code> | 📞 <b>Телефон:</b> {html.escape(str(draft.get('user_phone') or '—'))}\n"
            f"📍 <b>Реквізити та адреса:</b> {html.escape(str(draft.get('user_address') or '—'))}\n"
            f"✍️ <b>Підписант:</b> {html.escape(str(draft.get('signer_name') or draft.get('user_full_name') or 'Керівник'))}\n"
        )
        edit_rows = [
            [
                InlineKeyboardButton("✏️ Назва компанії", callback_data="rental_draft_edit:name"),
                InlineKeyboardButton("✏️ Код ЄДРПОУ", callback_data="rental_draft_edit:tax_id"),
            ],
            [
                InlineKeyboardButton("✏️ Реквізити / Адреса", callback_data="rental_draft_edit:address"),
                InlineKeyboardButton("✏️ Підписант", callback_data="rental_draft_edit:signer"),
            ],
            [
                InlineKeyboardButton("✏️ Телефон", callback_data="rental_draft_edit:phone"),
                InlineKeyboardButton("🔄 Тип замовника", callback_data="rental_back_cust_type"),
            ],
        ]
    elif cust_type == "fop":
        cust_summary = (
            f"💼 <b>Замовник (ФОП):</b> {html.escape(str(draft.get('user_full_name') or 'Підприємець'))}\n"
            f"🪪 <b>РНОКПП (ІПН ФОП):</b> <code>{html.escape(str(draft.get('user_tax_id') or '—'))}</code> | 📞 <b>Телефон:</b> {html.escape(str(draft.get('user_phone') or '—'))}\n"
            f"📍 <b>Податкова адреса:</b> {html.escape(str(draft.get('user_address') or '—'))}\n"
            f"📄 <b>Підстава:</b> {html.escape(str(draft.get('foundation_doc') or 'Виписка з ЄДР'))}\n"
        )
        edit_rows = [
            [
                InlineKeyboardButton("✏️ ПІБ ФОП", callback_data="rental_draft_edit:name"),
                InlineKeyboardButton("✏️ РНОКПП", callback_data="rental_draft_edit:tax_id"),
            ],
            [
                InlineKeyboardButton("✏️ Податкова адреса", callback_data="rental_draft_edit:address"),
                InlineKeyboardButton("✏️ Виписка ЄДР", callback_data="rental_draft_edit:signer"),
            ],
            [
                InlineKeyboardButton("✏️ Телефон", callback_data="rental_draft_edit:phone"),
                InlineKeyboardButton("🔄 Тип замовника", callback_data="rental_back_cust_type"),
            ],
        ]
    else:
        passp_label = html.escape(str(draft.get("user_passport") or "—"))
        cust_summary = (
            f"👤 <b>Замовник (Фізична особа):</b> {html.escape(str(draft.get('user_full_name') or 'Громадянин'))}\n"
            f"📞 <b>Телефон:</b> {html.escape(str(draft.get('user_phone') or '—'))} | 🪪 <b>РНОКПП:</b> <code>{html.escape(str(draft.get('user_tax_id') or '—'))}</code>\n"
            f"📍 <b>Адреса реєстрації:</b> {html.escape(str(draft.get('user_address') or '—'))}\n"
            f"🪪 <b>Паспорт/ID:</b> {passp_label}\n"
        )
        edit_rows = [
            [
                InlineKeyboardButton("✏️ ПІБ", callback_data="rental_draft_edit:name"),
                InlineKeyboardButton("✏️ РНОКПП (ІПН)", callback_data="rental_draft_edit:tax_id"),
            ],
            [
                InlineKeyboardButton("✏️ Паспорт / ID", callback_data="rental_draft_edit:passport"),
                InlineKeyboardButton("✏️ Адреса реєстрації", callback_data="rental_draft_edit:address"),
            ],
            [
                InlineKeyboardButton("✏️ Телефон", callback_data="rental_draft_edit:phone"),
                InlineKeyboardButton("🔄 Тип замовника", callback_data="rental_back_cust_type"),
            ],
        ]

    # Додаємо швидке редагування параметрів поїздки
    edit_rows.extend([
        [
            InlineKeyboardButton("🚊 Змінити вагон", callback_data="rental_draft_edit:wagon"),
            InlineKeyboardButton("🗺️ Змінити маршрут", callback_data="rental_draft_edit:route"),
        ],
        [
            InlineKeyboardButton("📅 Змінити дату/час", callback_data="rental_draft_edit:datetime"),
            InlineKeyboardButton("✨ Додаткові послуги", callback_data="rental_draft_edit:extras"),
        ],
        [
            InlineKeyboardButton("✍️ Формат підписання договору", callback_data="rental_draft_edit:signing"),
        ],
    ])

    wagon_label = html.escape(str(draft.get("wagon_title") or "Ретро-трамвай МТВ-82"))
    r_date = html.escape(str(draft.get("rental_date") or "узгоджується"))
    r_slot = html.escape(str(draft.get("rental_time_slot") or "узгоджується"))
    p_stop = html.escape(str(draft.get("pickup_stop") or "пл. Старосінна"))
    d_stop = html.escape(str(draft.get("dropoff_stop") or "пл. Старосінна"))
    t_dist = float(draft.get("total_distance_km") or 0.0)
    t_dur = int(draft.get("total_duration_min") or 60)
    t_price = float(draft.get("total_price_uah") or 0.0)
    _, vat_amt = compute_vat_breakdown(t_price)

    extras_items = resolve_extra_services_items({"extra_services": draft.get("extra_services") or draft.get("selected_extras_titles") or []})
    extras_price = float(draft.get("extras_price_uah") or 0.0)
    if extras_items:
        extras_summary_line = (
            f"✨ <b>Додаткові послуги ({format_money_ua(extras_price)} грн):</b> "
            f"{', '.join(html.escape(it['title']) for it in extras_items)}\n"
        )
    else:
        extras_summary_line = "✨ <b>Додаткові послуги:</b> не обрано\n"

    text = (
        "📑 <b>ПЕРЕВІРКА ВВЕДЕНИХ ДАНИХ ТА ПІДТВЕРДЖЕННЯ ЗАЯВКИ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Будь ласка, уважно перевірте Ваші реквізити для договору:\n"
        f"{cust_summary}"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🚊 <b>Транспорт:</b> {wagon_label}\n"
        f"📅 <b>Бажана дата та час подачі:</b> <b>{r_date}</b> о <b>{r_slot}</b>\n"
        f"🗺️ <b>Маршрут:</b> {p_stop} ➡️ [{html.escape(via_str)}] ➡️ {d_stop}\n"
        f"📏 <b>Пофазний баланс:</b> {t_dist:.2f} км | {t_dur} хв "
        f"(до оплати: {billable_label}{min_note})\n"
        f"{extras_summary_line}"
        f"📝 <b>Формат договору:</b> {scenario_ua}\n"
        f"💳 <b>Загальна сума за договором:</b> <b>{format_money_ua(t_price)} грн</b> "
        f"(у т.ч. ПДВ 20%: {format_money_ua(vat_amt)} грн)\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💡 <i>Якщо потрібно щось змінити (реквізити, вагон, маршрут, дату або послуги) — скористайтеся кнопками нижче.</i>\n\n"
        "Після натискання кнопки підтвердження заявка буде передана в <b>Депо КП «ОМЕТ»</b> для погодження часу подачі вагона. "
        "Одразу після підтвердження часу бот автоматично надішле Вам Договір оренди та Рахунок-фактуру IBAN."
    )
    keyboard: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton("✅ Дані вірні — передати на погодження часу в Депо", callback_data="rental_confirm_create")],
    ]
    keyboard.extend(edit_rows)
    keyboard.append([InlineKeyboardButton("🚫 Скасувати", callback_data="rental_hub")])
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_FINAL_CONFIRM


async def rental_finalize_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Створює замовлення в БД зі статусом 'pending_depot_time' та передає заявку на погодження часу виключно в Депо."""
    query = update.callback_query
    user = update.effective_user
    draft = _get_draft(context)

    if context.user_data.get("_rental_order_creating"):
        if query:
            await query.answer("⏳ Заявка вже формується, зачекайте кілька секунд...", show_alert=False)
        return States.RENTAL_FINAL_CONFIRM

    context.user_data["_rental_order_creating"] = True
    try:
        if int(user.id) != int(VALENTIN_ADMIN_ID):
            active_orders = await db.get_user_active_rental_orders(user.id)
            unpaid_pending = [
                o for o in active_orders
                if o.status in ("pending_depot_time", "pending_slots", "awaiting_slot_choice", "awaiting_signature")
            ]
            if len(unpaid_pending) >= 2:
                if query:
                    await query.answer(
                        "⚠️ У Вас вже є 2 активні заявки на погодженні або підписанні. Завершіть їх оформлення у розділі «Мої діючі договори».",
                        show_alert=True,
                    )
                limit_text = (
                    "⚠️ <b>ПЕРЕВИЩЕНО ЛІМІТ ОДНОЧАСНИХ НЕОПЛАЧЕНИХ ЗАЯВОК (МАКСИМУМ 2)</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "У Вас вже є 2 активні заявки, які очікують погодження часу або підписання договору.\n"
                    "Будь ласка, перейдіть у розділ <b>«📂 Мої діючі договори та замовлення»</b> для продовження роботи з ними."
                )
                limit_kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("📂 Мої діючі договори та замовлення", callback_data="rental_my_contracts")],
                    [InlineKeyboardButton("🏠 Головне меню", callback_data="main_menu")],
                ])
                await _send_or_edit(update, context, limit_text, limit_kb)
                return ConversationHandler.END

        if query:
            await query.answer("Передаємо заявку в Депо для погодження часу...")

        order = await db.create_rental_order(
            {
                "user_id": user.id,
                "user_full_name": draft["user_full_name"],
                "user_phone": draft["user_phone"],
                "user_tax_id": draft.get("user_tax_id"),
                "customer_type": draft.get("customer_type", "individual"),
                "company_name": draft.get("company_name"),
                "user_passport": draft.get("user_passport"),
                "user_address": draft.get("user_address"),
                "signer_name": draft.get("signer_name"),
                "foundation_doc": draft.get("foundation_doc"),
                "transport_type": draft["transport_type"],
                "wagon_type": draft["wagon_title"],
                "depot_code": draft["depot_code"],
                "route_mode": draft["route_mode"],
                "preset_name": draft.get("preset_name"),
                "pickup_stop": draft["pickup_stop"],
                "via_loops": draft.get("via_loops", []),
                "dropoff_stop": draft["dropoff_stop"],
                "wait_minutes": draft.get("wait_minutes", 0),
                "extra_services": list(draft.get("extra_services") or []),
                "distance_pull_out_km": draft["distance_pull_out_km"],
                "distance_route_km": draft["distance_route_km"],
                "distance_pull_in_km": draft["distance_pull_in_km"],
                "total_distance_km": draft["total_distance_km"],
                "duration_pull_out_min": draft["duration_pull_out_min"],
                "duration_route_min": draft["duration_route_min"],
                "duration_pull_in_min": draft["duration_pull_in_min"],
                "total_duration_min": draft["total_duration_min"],
                "km_price_uah": draft["km_price_uah"],
                "wait_price_uah": draft["wait_price_uah"],
                "extras_price_uah": draft["extras_price_uah"],
                "total_price_uah": draft["total_price_uah"],
                "signing_scenario": draft["signing_scenario"],
                "rental_date": draft["rental_date"],
                "rental_time_slot": draft.get("rental_time_slot"),
                "status": "pending_depot_time",
                "safety_accepted": True,
            }
        )

        # Публікуємо картку на Етапі 1 ВИКЛЮЧНО в тему ДЕПО (без ВУПтаП, Юрвідділу та Бухгалтерії)
        await post_or_update_staff_order_card(context, order.id)

        summary_text = (
            f"⏳ <b>ЗАЯВКУ № {order.contract_number} ПЕРЕДАНО НА ПОГОДЖЕННЯ ЧАСУ В ДЕПО КП «ОМЕТ»</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚊 <b>Транспорт:</b> {html.escape(str(order.wagon_type))} (Депо: {html.escape(str(order.depot_code))})\n"
            f"📅 <b>Запитана дата та час подачі:</b> <b>{order.rental_date} о {order.rental_time_slot or 'узгоджується'}</b>\n"
            f"📍 <b>Початкова зупинка:</b> {html.escape(str(order.pickup_stop))}\n"
            f"💰 <b>Розрахована вартість:</b> <b>{format_money_ua(order.total_price_uah)} грн</b> (з ПДВ)\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🕘 <b>Важливе нагадування:</b>\n"
            f"Заявки обробляються диспетчерами та фахівцями КП «ОМЕТ» <b>у робочий час підприємства (Пн–Пт з 08:00 до 17:00)</b>. "
            f"Якщо Ви оформили заявку у неробочий або нічний час чи у вихідний день, відповідь надійде у найближчий робочий час.\n\n"
            f"🔒 <b>Що далі:</b>\n"
            f"1️⃣ Диспетчер Депо перевірить графік випуску вагона на <b>{order.rental_date} о {order.rental_time_slot}</b> та погодить час (або запропонує інший вільний час на цю дату).\n"
            f"2️⃣ Тільки після погодження часу подачі бот автоматично надішле Вам у цей чат сформований <b>Договір оренди (PDF)</b> та <b>Рахунок-фактуру IBAN</b> для підписання та оплати."
        )
        keyboard = [
            [InlineKeyboardButton("📂 Мої діючі договори та замовлення", callback_data="rental_my_contracts")],
            [InlineKeyboardButton("🏠 Головне меню", callback_data="main_menu")],
        ]
        await _send_or_edit(update, context, summary_text, InlineKeyboardMarkup(keyboard))
        return ConversationHandler.END
    finally:
        context.user_data.pop("_rental_order_creating", None)


async def _send_order_pdf_package(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    order: RentalOrder,
    send_to_legal_topic: bool = False,
) -> None:
    """Генерує та надсилає клієнту 4 файли (Договір DOCX та PDF, Рахунок IBAN, Маршрутний лист) та реквізити для швидкого копіювання."""
    via_loops: List[str] = []
    try:
        via_loops = json.loads(order.via_loops_json or "[]")
    except Exception:
        via_loops = []

    order_dict = {
        "contract_number": order.contract_number,
        "contract_date": order.created_at.strftime("%d.%m.%Y") if order.created_at else datetime.datetime.now().strftime("%d.%m.%Y"),
        "order_uid": order.order_uid,
        "user_full_name": order.user_full_name,
        "user_phone": order.user_phone,
        "user_tax_id": order.user_tax_id,
        "user_email": order.user_email,
        "customer_type": getattr(order, "customer_type", "individual"),
        "company_name": getattr(order, "company_name", None),
        "user_passport": getattr(order, "user_passport", None),
        "user_address": getattr(order, "user_address", None),
        "signer_name": getattr(order, "signer_name", None),
        "foundation_doc": getattr(order, "foundation_doc", None),
        "transport_type": order.transport_type,
        "wagon_type": order.wagon_type,
        "depot_code": order.depot_code,
        "depot_base": order.depot_code,
        "pickup_stop": order.pickup_stop,
        "via_loops": via_loops,
        "dropoff_stop": order.dropoff_stop,
        "wait_minutes": order.wait_minutes,
        "extra_services_json": getattr(order, "extra_services_json", "[]"),
        "distance_pull_out_km": order.distance_pull_out_km,
        "distance_route_km": order.distance_route_km,
        "distance_pull_in_km": order.distance_pull_in_km,
        "total_distance_km": order.total_distance_km,
        "duration_pull_out_min": order.duration_pull_out_min,
        "duration_route_min": order.duration_route_min,
        "duration_pull_in_min": order.duration_pull_in_min,
        "total_duration_min": order.total_duration_min,
        "km_price_uah": order.km_price_uah,
        "wait_price_uah": order.wait_price_uah,
        "extras_price_uah": order.extras_price_uah,
        "total_price_uah": order.total_price_uah,
        "signing_scenario": order.signing_scenario,
        "rental_date": order.rental_date,
        "rental_time_slot": order.rental_time_slot,
    }

    generated_paths: List[str] = []
    official_num = format_official_contract_number(order.contract_number)
    try:
        contract_docx = generate_rental_contract_docx(order_dict)
        contract_pdf = generate_rental_contract_pdf(order_dict)
        invoice_pdf = generate_rental_iban_invoice_pdf(order_dict)
        generated_paths.extend([contract_docx, contract_pdf, invoice_pdf])

        engine_w_type = "retro" if ("Ретро" in order.wagon_type or "МТВ" in order.wagon_type or "914" in order.wagon_type) else "standard"
        calc_out = calculate_rental_route(
            RentalCalculationInput(
                order_id=official_num,
                transport_type=order.transport_type,
                wagon_type=engine_w_type,
                depot_base=order.depot_code,
                pickup_stop=order.pickup_stop,
                dropoff_stop=order.dropoff_stop,
                via_loops=via_loops,
                intermediate_loop=via_loops[0] if via_loops else None,
                wait_minutes_at_loop=order.wait_minutes,
                total_wait_minutes=order.wait_minutes,
                day_type=_resolve_day_type(order.rental_date),
                departure_time=order.rental_time_slot or "12:00",
            )
        )
        route_pdf = generate_rental_route_sheet_pdf(calc_out, wagon_title=order.wagon_type)
        generated_paths.append(route_pdf)

        del_file_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🗑️ Видалити цей файл", callback_data="rental_del_file")]]
        )

        for path_str, caption_str in [
            (contract_pdf, f"📄 Договір оренди № {official_num} (Adobe PDF)"),
            (invoice_pdf, f"💳 Офіційний рахунок-фактура IBAN (Договір № {official_num})"),
            (route_pdf, f"🗺️ Маршрутний лист Депо КП «ОМЕТ» (№ {official_num})"),
        ]:
            if os.path.exists(path_str):
                with open(path_str, "rb") as f_doc:
                    await context.bot.send_document(
                        chat_id=chat_id,
                        document=f_doc,
                        filename=os.path.basename(path_str),
                        caption=caption_str,
                        reply_markup=del_file_kb,
                    )

        # Автоматично дублюємо проєкт Договору (PDF + редагований DOCX) у тему Юридичного відділу
        if send_to_legal_topic:
            for legal_doc_path, legal_doc_label in [
                (contract_pdf, f"📄 Проєкт Договору № {official_num} (PDF) — {order.user_full_name}"),
                (contract_docx, f"📝 Редагований шаблон Договору № {official_num} (DOCX) — для правок Юрвідділу"),
            ]:
                if os.path.exists(legal_doc_path):
                    try:
                        with open(legal_doc_path, "rb") as l_doc:
                            await send_to_staff_topic(
                                context,
                                "legal",
                                text="",
                                document=l_doc,
                                filename=os.path.basename(legal_doc_path),
                                caption=legal_doc_label,
                            )
                    except Exception as l_err:
                        logger.warning(f"Не вдалося надіслати проєкт договору у тему legal: {l_err}")

        # Повідомлення для швидкої оплати (копіювання реквізитів в 1 клік)
        contract_d = order.created_at.strftime("%d.%m.%Y") if order.created_at else datetime.datetime.now().strftime("%d.%m.%Y")
        purpose = build_nbu_iban_payment_purpose(order.contract_number, contract_d, wagon_type=order.wagon_type)
        _, vat_val = compute_vat_breakdown(float(order.total_price_uah or 0.0))

        copy_text = (
            "💳 <b>РЕКВІЗИТИ ДЛЯ ОПЛАТИ IBAN (натисніть на поле для копіювання):</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Отримувач:</b>\n<code>{RENTAL_IBAN_COMPANY_NAME}</code>\n\n"
            f"• <b>Код ЄДРПОУ:</b>\n<code>{RENTAL_IBAN_EDRPOU}</code>\n\n"
            f"• <b>Рахунок IBAN:</b>\n<code>{RENTAL_IBAN_ACCOUNT}</code>\n\n"
            f"• <b>Сума до сплати (з ПДВ 20%):</b>\n<code>{order.total_price_uah:.2f}</code> грн "
            f"<i>(у т.ч. ПДВ 20%: {format_money_ua(vat_val)} грн)</i>\n\n"
            f"• <b>Призначення платежу:</b>\n<code>{html.escape(purpose)}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "📱 <i>Порада: скопіюйте IBAN та призначення платежу одним дотиком для швидкої оплати у додатку Вашого банку.</i>"
        )
        await context.bot.send_message(
            chat_id=chat_id,
            text=copy_text,
            parse_mode=ParseMode.HTML,
        )

    except Exception as exc:
        logger.error(f"Помилка генерації/відправки пакета документів для замовлення #{order.id}: {exc}")
    finally:
        for tmp_p in generated_paths:
            try:
                if tmp_p and os.path.exists(tmp_p):
                    os.remove(tmp_p)
            except Exception:
                pass


async def rental_handle_delete_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Видаляє повідомлення або прикріплений документ за запитом користувача."""
    query = update.callback_query
    if not query:
        return
    try:
        await query.answer("Повідомлення видалено з чату.")
        if query.message:
            await query.message.delete()
    except Exception as exc:
        logger.warning(f"Не вдалося видалити повідомлення: {exc}")


async def rental_handle_resend_docs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Повторно надсилає клієнту повний пакет документів та реквізити замовлення (лише після погодження часу в Депо)."""
    query = update.callback_query
    if not query:
        return
    try:
        order_id = int(query.data.split(":")[1])
    except Exception:
        return
    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        await query.answer("Замовлення не знайдено.", show_alert=True)
        return
    if order.status in ("cancelled", "expired_36h"):
        await query.answer(
            "🚫 Цю заявку вже скасовано або прострочено (36 год). Оформіть нове замовлення в розділі оренди.",
            show_alert=True,
        )
        return
    if order.status in ("pending_depot_time", "pending_slots", "awaiting_slot_choice") and not getattr(order, "depot_time_approved_by", None):
        await query.answer(
            "⏳ Спочатку необхідно узгодити час подачі вагона з Депо (заявки обробляються у робочий час підприємства).",
            show_alert=True,
        )
        return
    await query.answer("Надсилаємо документи...")
    await _send_order_pdf_package(context, update.effective_chat.id, order, send_to_legal_topic=False)


# ================= 8. КАБІНЕТ КЛІЄНТА: «📂 ДІЮЧІ ДОГОВОРИ ТА ЗАМОВЛЕННЯ» =================

async def show_my_rental_contracts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Відображає список діючих договорів та замовлень клієнта."""
    query = update.callback_query
    if query:
        await query.answer()
    user = update.effective_user
    if not user or not is_rental_access_allowed(user.id):
        return

    orders = await db.get_user_active_rental_orders(user.id)
    if not orders:
        text = (
            "📂 <b>ДІЮЧІ ДОГОВОРИ ТА ЗАМОВЛЕННЯ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "У Вас наразі немає активних договорів оренди.\n"
            "Натисніть кнопку нижче, щоб розрахувати маршрут та оформити замовлення:"
        )
        keyboard = [
            [InlineKeyboardButton("🚋 Оформити нове замовлення", callback_data="rental_start_wizard")],
            [InlineKeyboardButton("⬅️ Назад у меню оренди", callback_data="rental_hub")],
        ]
        await _send_or_edit(update, context, text, InlineKeyboardMarkup(keyboard))
        return

    text = (
        "📂 <b>ВАШІ ДІЮЧІ ДОГОВОРИ ТА ЗАМОВЛЕННЯ ОРЕНДИ</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Оберіть договір зі списку нижче, щоб переглянути статус погодження часу, завантажити PDF-документи "
        "або прикріпити підписаний договір (.p7s / скан) та квитанцію IBAN:\n\n"
    )
    buttons: List[List[InlineKeyboardButton]] = []
    now_dt = datetime.datetime.now()
    for o in orders:
        timer_str = ""
        if o.status == "awaiting_signature" and o.slot_lock_expires_at:
            rem_sec = (o.slot_lock_expires_at - now_dt).total_seconds()
            if rem_sec > 0:
                rem_h = int(rem_sec // 3600)
                rem_m = int((rem_sec % 3600) // 60)
                timer_str = f" | ⏳ залишилось {rem_h} год {rem_m} хв"
        text += (
            f"• <b>Договір № {o.contract_number}</b> ({html.escape(str(o.wagon_type))})\n"
            f"  📅 {o.rental_date} ({o.rental_time_slot or 'очікує слоту'}) | 💰 {format_money_ua(o.total_price_uah)} грн\n"
            f"  Статус: {STATUS_LABELS_UA.get(o.status, o.status)}{timer_str}\n\n"
        )
        buttons.append(
            [
                InlineKeyboardButton(
                    f"📄 Договір № {o.contract_number} ({o.rental_date})",
                    callback_data=f"rental_contract_view:{o.id}",
                )
            ]
        )

    buttons.append([InlineKeyboardButton("➕ Оформити ще одне замовлення", callback_data="rental_start_wizard")])
    buttons.append([InlineKeyboardButton("⬅️ Назад у меню оренди", callback_data="rental_hub")])
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))


_CLIENT_CANCELLABLE_STATUSES = (
    "pending_depot_time",
    "pending_slots",
    "awaiting_slot_choice",
    "awaiting_signature",
    "revision_requested",
)

_ALLOWED_UPLOAD_EXTENSIONS = {
    ".pdf", ".p7s", ".jpg", ".jpeg", ".png", ".webp", ".doc", ".docx", ".heic", ".tif", ".tiff",
}
_MAX_UPLOAD_FILE_SIZE_BYTES = 19 * 1024 * 1024


async def rental_exit_upload_to_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Коректно виходить із rental_upload_conv при переході до списку договорів (усуває C-01 пастку станів)."""
    context.user_data.pop("rental_upload_target", None)
    context.user_data.pop("rental_fix_target", None)
    await show_my_rental_contracts(update, context)
    return ConversationHandler.END


async def rental_exit_upload_to_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Коректно виходить із rental_upload_conv при скасуванні завантаження/редагування (усуває C-01)."""
    context.user_data.pop("rental_upload_target", None)
    context.user_data.pop("rental_fix_target", None)
    await show_rental_contract_detail(update, context)
    return ConversationHandler.END


async def rental_handle_stale_upload_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Глобальний fallback для застарілих кнопок завершення/очищення завантаження після перезапуску бота."""
    query = update.callback_query
    if query:
        await query.answer(
            "⏳ Сесію завантаження завершено або бот було оновлено. Відкрийте договір і натисніть кнопку завантаження ще раз.",
            show_alert=True,
        )


async def rental_client_cancel_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Екран підтвердження скасування власної неоплаченої заявки клієнтом (усуває C-02)."""
    query = update.callback_query
    if not query:
        return
    try:
        order_id = int(query.data.split(":")[1])
    except Exception:
        await query.answer("Некоректний ідентифікатор.", show_alert=True)
        return
    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        await query.answer("Замовлення не знайдено.", show_alert=True)
        return
    if order.status not in _CLIENT_CANCELLABLE_STATUSES or order.accounting_approved_by or order.legal_approved_by:
        await query.answer(
            "⛔ Самостійне скасування можливе лише до підписання Директором та оплати. Зверніться до Інформаційного центру КП «ОМЕТ».",
            show_alert=True,
        )
        return
    await query.answer()
    text = (
        f"⚠️ <b>ПІДТВЕРДЖЕННЯ СКАСУВАННЯ ЗАЯВКИ № {order.contract_number}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🚊 <b>Транспорт:</b> {html.escape(str(order.wagon_type))}\n"
        f"📅 <b>Дата та час:</b> {order.rental_date} о {order.rental_time_slot or 'узгоджується'}\n"
        f"💰 <b>Сума:</b> {format_money_ua(order.total_price_uah)} грн\n\n"
        f"Ви дійсно бажаєте скасувати цю заявку та звільнити часовий слот?"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Так, скасувати заявку", callback_data=f"rental_client_cancel_confirm:{order.id}")],
        [InlineKeyboardButton("⬅️ Ні, повернутися до договору", callback_data=f"rental_contract_view:{order.id}")],
    ])
    await _send_or_edit(update, context, text, kb)


async def rental_client_cancel_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Виконує скасування власної неоплаченої заявки клієнтом, звільняє слот та оновлює штабні картки."""
    query = update.callback_query
    if not query:
        return
    try:
        order_id = int(query.data.split(":")[1])
    except Exception:
        await query.answer("Некоректний ідентифікатор.", show_alert=True)
        return
    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        await query.answer("Замовлення не знайдено.", show_alert=True)
        return
    if order.status not in _CLIENT_CANCELLABLE_STATUSES or order.accounting_approved_by or order.legal_approved_by:
        await query.answer("⛔ Цю заявку вже неможливо скасувати самостійно.", show_alert=True)
        return

    await db.update_rental_order_fields(order.id, {"status": "cancelled"})
    await db.release_rental_slot_by_order(order.id)
    await db.add_rental_audit_log(
        order_id=order.id,
        actor_id=order.user_id,
        actor_name=order.user_full_name,
        actor_role="Клієнт",
        action="CLIENT_CANCELLED",
        details=f"Клієнт самостійно скасував заявку №{order.contract_number}. Слот звільнено.",
    )
    await post_or_update_staff_order_card(context, order.id)
    try:
        await send_to_staff_topic(
            context,
            "depot",
            (
                f"🚫 <b>Клієнт скасував заявку № {order.contract_number}</b>\n"
                f"Замовник: {html.escape(str(order.company_name or order.user_full_name))}\n"
                f"Дата та час: <b>{order.rental_date} о {order.rental_time_slot or '—'}</b> — слот звільнено."
            ),
        )
    except Exception:
        pass

    await query.answer("✅ Заявку скасовано, слот звільнено.")
    await _send_or_edit(
        update,
        context,
        f"🚫 <b>Заявку № {order.contract_number} успішно скасовано.</b>\n"
        f"Часовий слот ({order.rental_date} {order.rental_time_slot or ''}) звільнено. Ви можете оформити нову заявку у будь-який зручний час.",
        InlineKeyboardMarkup([
            [InlineKeyboardButton("🚋 Оформити нову заявку", callback_data="rental_start_wizard")],
            [InlineKeyboardButton("📂 Мої діючі договори", callback_data="rental_my_contracts")],
            [InlineKeyboardButton("🏠 Головне меню", callback_data="main_menu")],
        ]),
    )


async def show_rental_contract_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Детальна картка конкретного договору в кабінеті клієнта."""
    query = update.callback_query
    try:
        order_id = int(query.data.split(":")[1])
    except Exception:
        if query:
            await query.answer("Некоректний ідентифікатор договору.", show_alert=True)
        return
    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        if query:
            await query.answer("Договір не знайдено.", show_alert=True)
        return
    if query:
        await query.answer()

    via_loops: List[str] = []
    try:
        via_loops = json.loads(order.via_loops_json or "[]")
    except Exception:
        via_loops = []
    via_str = " ➡️ ".join(via_loops) if via_loops else "прямий рейс"

    extras_items = resolve_extra_services_items({"extra_services_json": getattr(order, "extra_services_json", "[]")})
    extras_price = float(getattr(order, "extras_price_uah", 0.0) or 0.0)
    extras_block = ""
    if extras_items:
        extras_block = (
            f"✨ <b>Додаткові послуги ({format_money_ua(extras_price)} грн):</b> "
            f"{', '.join(html.escape(it['title']) for it in extras_items)}\n"
        )
    elif extras_price > 0:
        extras_block = f"✨ <b>Додаткові послуги:</b> {format_money_ua(extras_price)} грн\n"

    is_stage_1 = (
        order.status in ("pending_depot_time", "pending_slots", "awaiting_slot_choice")
        and not getattr(order, "depot_time_approved_by", None)
    )

    if is_stage_1:
        prop_slots: List[str] = []
        try:
            prop_slots = json.loads(getattr(order, "proposed_times_json", "") or "[]")
        except Exception:
            prop_slots = []
        if not prop_slots and order.status == "awaiting_slot_choice":
            prop_slots = await db.get_available_rental_slots(order.rental_date, order.transport_type)

        if order.status == "awaiting_slot_choice" and prop_slots:
            stage_note = (
                f"🕒 <b>Депо КП «ОМЕТ» запропонувало інший вільний час подачі на {order.rental_date}:</b>\n"
                f"Оберіть підходящий час кнопкою нижче. Одразу після вибору часу бот автоматично сформує та надішле Вам Договір оренди і Рахунок-фактуру IBAN."
            )
        else:
            stage_note = (
                f"⏳ <b>Заявка перебуває на погодженні часу подачі вагона у Депо КП «ОМЕТ».</b>\n\n"
                f"🕘 <b>Нагадування:</b> Заявки опрацьовуються фахівцями КП «ОМЕТ» <b>у робочий час підприємства (Пн–Пт з 08:00 до 17:00)</b>.\n"
                f"🔒 Перехід до наступних кроків (отримання Договору, Рахунку-фактури та оплата) стане доступним автоматично після підтвердження часу подачі."
            )

        text = (
            f"📄 <b>ЗАЯВКА ЗА ДОГОВОРОМ № {order.contract_number}</b>\n"
            f"Статус: <b>{STATUS_LABELS_UA.get(order.status, order.status)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚊 <b>Транспорт:</b> {html.escape(str(order.wagon_type))} (Депо: {html.escape(str(order.depot_code))})\n"
            f"📅 <b>Запитана дата та час:</b> {order.rental_date} о <b>{order.rental_time_slot or 'очікує вибору'}</b>\n"
            f"🗺️ <b>Маршрут:</b> {html.escape(str(order.pickup_stop))} ➡️ [{html.escape(via_str)}] ➡️ {html.escape(str(order.dropoff_stop))}\n"
            f"📏 <b>Тривалість та пробіг:</b> {order.total_duration_min} хв | {order.total_distance_km:.2f} км\n"
            f"{extras_block}"
            f"💰 <b>Розрахована сума:</b> <b>{format_money_ua(order.total_price_uah)} грн</b> (з ПДВ 20%)\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{stage_note}"
        )
        buttons: List[List[InlineKeyboardButton]] = []
        if order.status == "awaiting_slot_choice" and prop_slots:
            for sl in prop_slots:
                buttons.append([
                    InlineKeyboardButton(
                        f"🕒 Обрати {sl} ({order.rental_date})",
                        callback_data=f"rental_pick_order_slot:{order.id}:{sl}",
                    )
                ])
        buttons.append([InlineKeyboardButton("🚫 Скасувати заявку", callback_data=f"rental_client_cancel_ask:{order.id}")])
        buttons.append([InlineKeyboardButton("⬅️ До списку договорів", callback_data="rental_my_contracts")])
        await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))
        return

    purpose = build_nbu_iban_payment_purpose(
        order.contract_number,
        order.created_at.strftime("%d.%m.%Y") if order.created_at else datetime.datetime.now().strftime("%d.%m.%Y"),
        wagon_type=order.wagon_type,
    )
    _, vat_val = compute_vat_breakdown(float(order.total_price_uah or 0.0))

    deadline_info = ""
    if order.status == "awaiting_signature" and order.slot_lock_expires_at:
        deadline_info = (
            f"\n⏳ <b>Ліміт часу на завантаження підписаного договору (36 год):</b> "
            f"до <b>{order.slot_lock_expires_at.strftime('%d.%m.%Y %H:%M')}</b>\n"
        )

    vehicle_info = ""
    if order.assigned_board_number:
        vehicle_info = (
            f"\n🚋 <b>Призначений борт:</b> № {html.escape(str(order.assigned_board_number))} | "
            f"Водій: {html.escape(str(order.assigned_driver_name or '—'))} ({html.escape(str(order.assigned_driver_phone or '—'))})\n"
        )

    text = (
        f"📄 <b>ДОГОВІР ОРЕНДИ № {order.contract_number}</b>\n"
        f"Статус: <b>{STATUS_LABELS_UA.get(order.status, order.status)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🚊 <b>Транспорт:</b> {html.escape(str(order.wagon_type))} (Депо: {html.escape(str(order.depot_code))})\n"
        f"📅 <b>Узгоджена дата та час подачі:</b> {order.rental_date} о <b>{order.rental_time_slot or '—'}</b>\n"
        f"🗺️ <b>Маршрут:</b> {html.escape(str(order.pickup_stop))} ➡️ [{html.escape(via_str)}] ➡️ {html.escape(str(order.dropoff_stop))}\n"
        f"📏 <b>Кілометраж та час:</b> {order.total_distance_km:.2f} км ({order.total_duration_min} хв)\n"
        f"{extras_block}"
        f"{deadline_info}{vehicle_info}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💳 <b>РЕКВІЗИТИ ОПЛАТИ IBAN (З ПДВ 20%):</b>\n"
        f"• Отримувач: <code>{RENTAL_IBAN_COMPANY_NAME}</code>\n"
        f"• ЄДРПОУ: <code>{RENTAL_IBAN_EDRPOU}</code>\n"
        f"• Рахунок IBAN: <code>{RENTAL_IBAN_ACCOUNT}</code>\n"
        f"• Сума до сплати: <b>{format_money_ua(order.total_price_uah)} грн</b> (у т.ч. ПДВ 20%: {format_money_ua(vat_val)} грн)\n"
        f"• Призначення платежу:\n<code>{html.escape(purpose)}</code>"
    )

    buttons = []
    if order.status not in ("cancelled", "expired_36h", "completed"):
        if not order.legal_approved_by:
            buttons.append([
                InlineKeyboardButton(
                    "📤 Завантажити підписаний договір (1 або декілька файлів)",
                    callback_data=f"rental_upload_signed:{order.id}",
                )
            ])
        if not order.accounting_approved_by:
            buttons.append([
                InlineKeyboardButton(
                    "💳 Завантажити квитанцію оплати IBAN",
                    callback_data=f"rental_upload_payment:{order.id}",
                )
            ])
    if not order.legal_approved_by and order.status not in ("cancelled", "expired_36h", "completed"):
        buttons.append(
            [
                InlineKeyboardButton(
                    "✏️ Виправити реквізити та перегенерувати договір",
                    callback_data=f"rental_fix_requisites:{order.id}",
                )
            ]
        )
    if order.status not in ("cancelled", "expired_36h"):
        buttons.append(
            [
                InlineKeyboardButton(
                    "📥 Отримати мої документи повторно (PDF)",
                    callback_data=f"rental_resend_docs:{order.id}",
                )
            ]
        )
    if order.status in _CLIENT_CANCELLABLE_STATUSES and not order.accounting_approved_by and not order.legal_approved_by:
        buttons.append([InlineKeyboardButton("🚫 Скасувати заявку", callback_data=f"rental_client_cancel_ask:{order.id}")])
    buttons.append([InlineKeyboardButton("⬅️ До списку договорів", callback_data="rental_my_contracts")])
    await _send_or_edit(update, context, text, InlineKeyboardMarkup(buttons))


async def handle_rental_redownload_pdfs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await rental_handle_resend_docs(update, context)


async def handle_client_pick_order_slot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Коли Депо запропонувало доступні години на дату, клієнт натискає кнопку
    `rental_pick_order_slot:<order_id>:<slot_time>`.
    Обраний слот фіксується, вмикається таймер 36 год, і клієнт отримує Договір та Рахунок IBAN!
    """
    query = update.callback_query
    parts = query.data.split(":", 2)
    order_id = int(parts[1])
    slot_time = parts[2].replace("_", ":")

    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        await query.answer("Замовлення не знайдено.", show_alert=True)
        return

    if order.status != "awaiting_slot_choice":
        await query.answer(
            "⏳ Вибір часу для цієї заявки вже закрито або час уже закріплено.",
            show_alert=True,
        )
        return

    try:
        proposed_list = json.loads(getattr(order, "proposed_times_json", "") or "[]")
    except Exception:
        proposed_list = []
    if proposed_list and slot_time not in proposed_list:
        await query.answer(
            "⚠️ Обраний час не входить до списку слотів, запропонованих Депо для цієї заявки.",
            show_alert=True,
        )
        return

    # Перерахунок тривалості та вартості під новий обраний час подачі для 100% збігу з Маршрутним листом
    now_dt = datetime.datetime.now()
    lock_hours = RENTAL_PAPER_LOCK_HOURS
    expires_at = now_dt + datetime.timedelta(hours=lock_hours)

    extra_calc_updates: Dict[str, Any] = {
        "depot_time_approved_by": f"Узгоджено клієнтом ({slot_time})",
        "depot_time_approved_at": now_dt,
        "traffic_approved_by": f"Узгоджено клієнтом ({slot_time})",
        "traffic_approved_at": now_dt,
    }
    try:
        via_loops = json.loads(order.via_loops_json or "[]")
        engine_w_type = "retro" if ("Ретро" in order.wagon_type or "МТВ" in order.wagon_type or "914" in order.wagon_type) else "standard"
        recalc = calculate_rental_route(
            RentalCalculationInput(
                order_id=format_official_contract_number(order.contract_number),
                transport_type=order.transport_type,
                wagon_type=engine_w_type,
                depot_base=order.depot_code,
                pickup_stop=order.pickup_stop,
                dropoff_stop=order.dropoff_stop,
                via_loops=via_loops,
                intermediate_loop=via_loops[0] if via_loops else None,
                wait_minutes_at_loop=order.wait_minutes,
                total_wait_minutes=order.wait_minutes,
                day_type=_resolve_day_type(order.rental_date),
                departure_time=slot_time,
            )
        )
        w_key = "retro_914" if "914" in (order.wagon_type or "") else "retro_mtv"
        price_bd = calculate_rental_price_breakdown(
            RentalPriceInput(
                wagon_key=w_key,
                total_billable_km=recalc.total_billable_km,
                total_duration_minutes=recalc.total_duration_minutes,
                wait_minutes=order.wait_minutes,
                extra_service_keys=[],
            )
        )
        extras_keep = float(order.extras_price_uah or 0.0)
        new_total = round(price_bd.time_price_uah + extras_keep, 2)
        extra_calc_updates.update({
            "duration_pull_out_min": recalc.phase_1_dispatch.motion_minutes,
            "duration_route_min": recalc.phase_2_rental.motion_minutes,
            "duration_pull_in_min": recalc.phase_3_return.motion_minutes,
            "total_duration_min": recalc.total_duration_minutes,
            "km_price_uah": price_bd.time_price_uah,
            "total_price_uah": new_total,
        })
    except Exception as recalc_err:
        logger.warning(f"Не вдалося перерахувати маршрут при зміні часу слоту {order.id}: {recalc_err}")

    # Атомарно перехоплюємо перехід awaiting_slot_choice -> awaiting_signature (захист від подвійного тапу!)
    updated = await db.claim_rental_order_slot_choice(
        order_id=order.id,
        chosen_slot=slot_time,
        slot_lock_expires_at=expires_at,
        extra_updates=extra_calc_updates,
    )
    if not updated:
        await query.answer(
            "⏳ Час для цієї заявки щойно було зафіксовано. Перевірте документи вище або у кабінеті.",
            show_alert=True,
        )
        return

    # Звільняємо будь-який попередній слот цього замовлення перед бронюванням обраного
    await db.release_rental_slot_by_order(order.id)
    locked = await db.lock_rental_slot(
        rental_date=order.rental_date,
        slot_time=slot_time,
        transport_type=order.transport_type,
        order_id=order.id,
    )
    if not locked:
        # Відкат статусу назад, якщо слот щойно перехопив інший клієнт
        await db.update_rental_order_fields(
            order.id,
            {
                "status": "awaiting_slot_choice",
                "depot_time_approved_by": None,
                "depot_time_approved_at": None,
                "slot_lock_expires_at": None,
            },
        )
        await query.answer(
            "⚠️ На жаль, цей часовий слот уже зайнято. Оберіть інший запропонований час або зверніться до диспетчера.",
            show_alert=True,
        )
        return

    await db.add_rental_audit_log(
        order_id=order.id,
        actor_id=order.user_id,
        actor_name=order.user_full_name,
        actor_role="Клієнт",
        action="SLOT_LOCKED",
        details=f"Клієнт обрав запропонований Депо час {slot_time} на {order.rental_date} (бронь 36 год до {expires_at.strftime('%d.%m %H:%M')})",
    )
    await post_or_update_staff_order_card(context, order.id)
    try:
        await send_to_staff_topic(
            context,
            "depot",
            (
                f"✅ <b>Клієнт погодився на запропонований час подачі!</b>\n"
                f"Договір: <b>№ {order.contract_number}</b> ({html.escape(str(order.company_name or order.user_full_name))})\n"
                f"Обраний час подачі: <b>{order.rental_date} о {slot_time}</b>.\n"
                f"Договір та рахунок автоматично надіслано клієнту."
            ),
        )
    except Exception:
        pass

    await query.answer(f"✅ Час {slot_time} зафіксовано! Формуємо Договір та Рахунок...")

    if updated:
        await _send_order_pdf_package(context, order.user_id, updated, send_to_legal_topic=False)
        await _send_or_edit(
            update,
            context,
            f"✅ <b>Час подачі {slot_time} на {order.rental_date} закріплено за Договором № {order.contract_number}!</b>\n"
            f"Вище Вам надіслано сформований пакет документів (Договір оренди PDF, Рахунок-фактура IBAN та Маршрутний лист).\n\n"
            f"Підпишіть договір та здійсніть оплату протягом 36 годин (до <b>{expires_at.strftime('%d.%m.%Y %H:%M')}</b>):",
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "📤 Завантажити підписаний договір (1 або декілька файлів)",
                            callback_data=f"rental_upload_signed:{order.id}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "💳 Завантажити квитанцію оплати IBAN",
                            callback_data=f"rental_upload_payment:{order.id}",
                        )
                    ],
                    [InlineKeyboardButton("📂 Мої діючі договори", callback_data="rental_my_contracts")],
                ]
            ),
        )


# ================= 9. ПАКЕТНЕ ЗАВАНТАЖЕННЯ ПІДПИСАНОГО ДОГОВОРУ (ДЕКІЛЬКА ФАЙЛІВ) ТА КВИТАНЦІЇ IBAN =================

async def rental_start_upload_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Переводить клієнта в режим пакетного завантаження підписаного договору або квитанції IBAN."""
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    action, order_id_str = query.data.split(":", 1)
    order_id = int(order_id_str)
    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        await query.answer("Договір не знайдено.", show_alert=True)
        return ConversationHandler.END

    if order.status in ("cancelled", "expired_36h", "completed"):
        await query.answer(
            "🚫 Завантаження файлів неможливе: цю заявку вже закрито, скасовано або прострочено.",
            show_alert=True,
        )
        return ConversationHandler.END

    if order.status in ("pending_depot_time", "pending_slots", "awaiting_slot_choice") and not getattr(order, "depot_time_approved_by", None):
        await query.answer(
            "⏳ Спочатку необхідно узгодити час подачі вагона з Депо (заявки обробляються у робочий час підприємства).",
            show_alert=True,
        )
        return ConversationHandler.END

    upload_kind = "signed_contract" if action == "rental_upload_signed" else "payment_receipt"
    if upload_kind == "signed_contract" and order.legal_approved_by:
        await query.answer(
            "✅ Договір уже підписано Директором КП «ОМЕТ» — повторне завантаження заблоковано.",
            show_alert=True,
        )
        return ConversationHandler.END
    if upload_kind == "payment_receipt" and order.accounting_approved_by:
        await query.answer(
            "✅ Оплату IBAN за цим договором уже підтверджено Бухгалтерією.",
            show_alert=True,
        )
        return ConversationHandler.END

    await query.answer()
    context.user_data["rental_upload_target"] = {
        "order_id": order.id,
        "kind": upload_kind,
        "files": [],
    }

    if upload_kind == "signed_contract":
        prompt_text = (
            f"📤 <b>ЗАВАНТАЖЕННЯ ПІДПИСАНОГО ДОГОВОРУ № {order.contract_number}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Ви можете надіслати <b>1 або декілька файлів/фото поспіль</b> (до 19 МБ кожен):\n"
            f"• Для електронного підпису (Дія.Підпис / КЕП): файл(и) <code>.p7s</code> або підписаний <code>.pdf</code>\n"
            f"• Для паперового договору: скан-копію або фото кожної сторінки договору.\n\n"
            f"📎 <i>Після завантаження всіх файлів натисніть кнопку <b>«✅ Завершити завантаження та надіслати»</b>.</i>"
        )
    else:
        prompt_text = (
            f"💳 <b>ЗАВАНТАЖЕННЯ КВИТАНЦІЇ ОПЛАТИ IBAN ЗА ДОГОВОРОМ № {order.contract_number}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Надішліть 1 або декілька файлів (PDF-квитанцію або скріншот оплати на суму <b>{format_money_ua(order.total_price_uah)} грн</b>, до 19 МБ).\n\n"
            f"📎 <i>Після додавання файлу(ів) натисніть кнопку <b>«✅ Завершити завантаження та надіслати»</b>.</i>"
        )

    keyboard = [[InlineKeyboardButton("⬅️ Скасувати завантаження", callback_data=f"rental_contract_view:{order.id}")]]
    await _send_or_edit(update, context, prompt_text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_UPLOAD_SIGNED_DOC


async def rental_clear_upload_batch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Очищує поточний пакет завантажених файлів клієнта, щоб завантажити заново."""
    query = update.callback_query
    if query:
        await query.answer("Список прикріплених файлів очищено.")
    target = context.user_data.get("rental_upload_target")
    if not target:
        return ConversationHandler.END
    target["files"] = []
    order_id = int(target["order_id"])
    order = await db.get_rental_order(order_id)
    if not order:
        return ConversationHandler.END

    kind_title = "ПІДПИСАНОГО ДОГОВОРУ" if target["kind"] == "signed_contract" else "КВИТАНЦІЇ ОПЛАТИ IBAN"
    prompt_text = (
        f"🔄 <b>Список очищено. ЗАВАНТАЖЕННЯ {kind_title} № {order.contract_number}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Надішліть 1 або декілька файлів/фото у відповідь:"
    )
    keyboard = [[InlineKeyboardButton("⬅️ Скасувати завантаження", callback_data=f"rental_contract_view:{order.id}")]]
    await _send_or_edit(update, context, prompt_text, InlineKeyboardMarkup(keyboard))
    return States.RENTAL_UPLOAD_SIGNED_DOC


async def rental_receive_uploaded_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Накопичує 1 або декілька файлів/фото від клієнта у пакеті перед фінальною відправкою в Юрвідділ або Бухгалтерію."""
    msg = update.message
    target = context.user_data.get("rental_upload_target")
    if not msg or not target:
        return ConversationHandler.END

    order_id = int(target["order_id"])
    kind = target["kind"]
    order = await db.get_rental_order(order_id)
    if not order:
        try:
            await msg.delete()
        except Exception:
            pass
        await _send_or_edit(
            update,
            context,
            "❌ Замовлення не знайдено.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🚋 На головну оренди", callback_data="rental_hub")]]),
        )
        return ConversationHandler.END

    files_batch: List[Dict[str, Any]] = target.setdefault("files", [])
    if len(files_batch) >= 10:
        try:
            await msg.delete()
        except Exception:
            pass
        kb_limit = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    f"✅ Завершити завантаження та надіслати ({len(files_batch)} ф.)",
                    callback_data=f"rental_upload_finish:{order.id}",
                )
            ],
            [InlineKeyboardButton("🔄 Очистити список і додати заново", callback_data=f"rental_upload_clear:{order.id}")],
            [InlineKeyboardButton("⬅️ Скасувати завантаження", callback_data=f"rental_contract_view:{order.id}")],
        ])
        await _send_or_edit(
            update,
            context,
            "⚠️ <b>Досягнуто ліміту — максимум 10 файлів в одному пакеті.</b>\n"
            "Натисніть кнопку нижче, щоб надіслати прикріплені файли до КП «ОМЕТ»:",
            kb_limit,
        )
        return States.RENTAL_UPLOAD_SIGNED_DOC

    idx_next = len(files_batch) + 1
    file_id: Optional[str] = None
    file_name: str = f"Contract_{order.contract_number}_{idx_next}.pdf"
    is_photo = False

    if msg.document:
        f_size = int(getattr(msg.document, "file_size", 0) or 0)
        if f_size > _MAX_UPLOAD_FILE_SIZE_BYTES:
            try:
                await msg.delete()
            except Exception:
                pass
            kb_err = []
            if files_batch:
                kb_err.append([InlineKeyboardButton(f"✅ Завершити завантаження ({len(files_batch)} ф.)", callback_data=f"rental_upload_finish:{order.id}")])
            kb_err.append([InlineKeyboardButton("⬅️ Скасувати завантаження", callback_data=f"rental_contract_view:{order.id}")])
            await _send_or_edit(
                update,
                context,
                "⚠️ <b>Файл перевищує ліміт 19 МБ.</b>\nБудь ласка, стисніть файл або надішліть його як фото/PDF меншого розміру.",
                InlineKeyboardMarkup(kb_err),
            )
            return States.RENTAL_UPLOAD_SIGNED_DOC

        raw_doc_name = msg.document.file_name or file_name
        safe_doc_name = sanitize_safe_filename(raw_doc_name)
        ext = Path(safe_doc_name).suffix.lower()
        if ext and ext not in _ALLOWED_UPLOAD_EXTENSIONS:
            try:
                await msg.delete()
            except Exception:
                pass
            kb_ext = []
            if files_batch:
                kb_ext.append([InlineKeyboardButton(f"✅ Завершити завантаження ({len(files_batch)} ф.)", callback_data=f"rental_upload_finish:{order.id}")])
            kb_ext.append([InlineKeyboardButton("⬅️ Скасувати завантаження", callback_data=f"rental_contract_view:{order.id}")])
            await _send_or_edit(
                update,
                context,
                f"⚠️ <b>Недопустимий формат файлу (<code>{html.escape(ext)}</code>).</b>\n"
                "Дозволені формати: <code>.pdf</code>, <code>.p7s</code>, <code>.jpg</code>, <code>.png</code>, <code>.doc</code>, <code>.docx</code>.",
                InlineKeyboardMarkup(kb_ext),
            )
            return States.RENTAL_UPLOAD_SIGNED_DOC

        file_id = msg.document.file_id
        file_name = safe_doc_name
    elif msg.photo:
        file_id = msg.photo[-1].file_id
        file_name = f"Scan_{order.contract_number}_page_{idx_next}.jpg"
        is_photo = True
    else:
        try:
            await msg.delete()
        except Exception:
            pass
        prompt_text = (
            "⚠️ <b>Будь ласка, надішліть документ (файл .p7s / .pdf) або фотографію.</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Надішліть файл для Договору <b>№ {order.contract_number}</b>:"
        )
        kb_rows = []
        if files_batch:
            kb_rows.append([
                InlineKeyboardButton(
                    f"✅ Завершити завантаження та надіслати ({len(files_batch)} ф.)",
                    callback_data=f"rental_upload_finish:{order.id}",
                )
            ])
        kb_rows.append([InlineKeyboardButton("⬅️ Скасувати завантаження", callback_data=f"rental_contract_view:{order.id}")])
        await _send_or_edit(update, context, prompt_text, InlineKeyboardMarkup(kb_rows))
        return States.RENTAL_UPLOAD_SIGNED_DOC

    files_batch.append({
        "file_id": file_id,
        "file_name": file_name,
        "is_photo": is_photo,
    })

    files_list_str = "\n".join(
        f"   {i}. <code>{html.escape(str(item['file_name']))}</code>"
        for i, item in enumerate(files_batch, start=1)
    )
    doc_type_ua = "Підписаний договір" if kind == "signed_contract" else "Квитанція про оплату"

    status_text = (
        f"📎 <b>ДОДАНО ФАЙЛ ДО ПАКЕТА ({doc_type_ua} № {order.contract_number})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Усього прикріплено файлів (<b>{len(files_batch)} шт.</b>):\n"
        f"{files_list_str}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"➕ <b>Ви можете надіслати ще файли/фото</b> (наприклад, наступну сторінку договору або файл <code>.p7s</code>),\n"
        f"або натиснути кнопку нижче для відправки всього пакета в КП «ОМЕТ»:"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"✅ Завершити завантаження та надіслати ({len(files_batch)} ф.)",
                callback_data=f"rental_upload_finish:{order.id}",
            )
        ],
        [
            InlineKeyboardButton(
                "🔄 Очистити список і додати заново",
                callback_data=f"rental_upload_clear:{order.id}",
            )
        ],
        [InlineKeyboardButton("⬅️ Скасувати завантаження", callback_data=f"rental_contract_view:{order.id}")],
    ])
    await _send_or_edit(update, context, status_text, kb)
    return States.RENTAL_UPLOAD_SIGNED_DOC


async def rental_finish_upload_batch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Завершує пакетне завантаження файлів клієнта (з миттєвим lock від подвійного кліку,
    відправкою ВСІХ файлів на email Юрвідділу з очисткою та екрануванням HTML).
    """
    query = update.callback_query
    if context.user_data.get("_rental_upload_submitting"):
        if query:
            await query.answer("⏳ Файли вже надсилаються, зачекайте кілька секунд...", show_alert=False)
        return States.RENTAL_UPLOAD_SIGNED_DOC

    target = context.user_data.get("rental_upload_target")
    if not target or not target.get("files"):
        if query:
            await query.answer("Спочатку надішліть хоча б один файл або фото.", show_alert=True)
        return States.RENTAL_UPLOAD_SIGNED_DOC

    order_id = int(target["order_id"])
    kind = target["kind"]
    files_batch: List[Dict[str, Any]] = list(target["files"])
    order = await db.get_rental_order(order_id)
    if not order or (update.effective_user and order.user_id != update.effective_user.id):
        context.user_data.pop("rental_upload_target", None)
        if query:
            await query.answer("Договір не знайдено.", show_alert=True)
        return ConversationHandler.END
    if order.status in ("cancelled", "expired_36h", "completed"):
        context.user_data.pop("rental_upload_target", None)
        if query:
            await query.answer("🚫 Заявку вже скасовано або закрито. Завантаження скасовано.", show_alert=True)
        return ConversationHandler.END
    if kind == "signed_contract" and order.legal_approved_by:
        context.user_data.pop("rental_upload_target", None)
        if query:
            await query.answer("✅ Договір уже підписано Директором КП «ОМЕТ».", show_alert=True)
        return ConversationHandler.END
    if kind == "payment_receipt" and order.accounting_approved_by:
        context.user_data.pop("rental_upload_target", None)
        if query:
            await query.answer("✅ Оплату вже підтверджено Бухгалтерією.", show_alert=True)
        return ConversationHandler.END

    context.user_data["_rental_upload_submitting"] = True
    context.user_data.pop("rental_upload_target", None)
    if query:
        await query.answer("Відправляємо файли у відповідний підрозділ КП «ОМЕТ»...")

    try:
        first_file = files_batch[0]
        file_id = first_file["file_id"]
        file_name = first_file["file_name"]
        all_names_str = ", ".join(f["file_name"] for f in files_batch)
        staff_chat_id = order.staff_chat_id or get_active_staff_chat_id()
        safe_customer = html.escape(str(order.company_name or order.user_full_name))
        safe_phone = html.escape(str(order.user_phone))

        if kind == "signed_contract":
            new_status = (
                "signed_uploaded"
                if order.status in ("awaiting_signature", "pending_slots", "awaiting_slot_choice", "revision_requested")
                else order.status
            )
            await db.update_rental_order_fields(
                order.id,
                {
                    "signed_file_id": file_id,
                    "signed_file_name": file_name,
                    "signed_files_json": json.dumps(files_batch, ensure_ascii=False),
                    "status": new_status,
                },
            )
            await db.add_rental_audit_log(
                order_id=order.id,
                actor_id=order.user_id,
                actor_name=order.user_full_name,
                actor_role="Клієнт",
                action="SIGNED_DOC_UPLOADED",
                details=f"Завантажено підписаний договір ({len(files_batch)} ф.): {all_names_str}",
            )

            # Спочатку оновлюємо/створюємо картку замовлення в темі Юридичного відділу ('legal')
            await post_or_update_staff_order_card(context, order.id)

            # Завантажуємо ВСІ файли пакета для відправки на email Юридичного відділу (із безпечними іменами та cleanup)
            try:
                tmp_dir = Path(tempfile.gettempdir()) / "transport_bot_rentals"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                downloaded_paths: List[str] = []
                batch_uid = uuid.uuid4().hex[:8]
                for idx_f, f_item in enumerate(files_batch, start=1):
                    try:
                        tg_file = await context.bot.get_file(f_item["file_id"])
                        safe_fname = sanitize_safe_filename(f_item.get("file_name") or f"file_{idx_f}.pdf")
                        local_path = str(tmp_dir / f"signed_{order.id}_{batch_uid}_{idx_f}_{safe_fname}")
                        await tg_file.download_to_drive(custom_path=local_path)
                        downloaded_paths.append(local_path)
                    except Exception as dl_err:
                        logger.warning(f"Не вдалося завантажити файл #{idx_f} для email Юрвідділу: {dl_err}")
                if downloaded_paths:
                    asyncio.get_running_loop().run_in_executor(
                        None,
                        send_legal_contract_email,
                        downloaded_paths,
                        order.contract_number,
                        order.company_name or order.user_full_name,
                        order.signing_scenario,
                        True,
                    )
            except Exception as email_err:
                logger.warning(f"Не вдалося надіслати файли договору на email Юрвідділу: {email_err}")

            # Пересилаємо всі завантажені клієнтом файли у тему Юридичного відділу ('legal')
            legal_thread_id = get_staff_topic_thread_id("legal")
            for idx, f_item in enumerate(files_batch, start=1):
                caption_staff = (
                    f"✍️ <b>ПІДПИСАНИЙ КЛІЄНТОМ ДОГОВІР № {order.contract_number} (файл {idx}/{len(files_batch)})</b>\n"
                    f"👤 Замовник: <b>{safe_customer}</b> ({safe_phone})\n"
                    f"📎 Файл: <code>{html.escape(str(f_item['file_name']))}</code>\n"
                    f"📥 Завантажте цей файл для підписання Директором КП «ОМЕТ», а потім прикріпіть двосторонньо підписаний договір кнопкою на картці вище."
                )
                send_doc_kwargs: Dict[str, Any] = {
                    "chat_id": staff_chat_id,
                    "caption": caption_staff,
                    "parse_mode": ParseMode.HTML,
                }
                if legal_thread_id is not None:
                    send_doc_kwargs["message_thread_id"] = legal_thread_id
                try:
                    if f_item.get("is_photo"):
                        await context.bot.send_photo(photo=f_item["file_id"], **send_doc_kwargs)
                    else:
                        await context.bot.send_document(document=f_item["file_id"], **send_doc_kwargs)
                except Exception as st_err:
                    logger.warning(f"Не вдалося переслати підписаний договір у тему Юрвідділу: {st_err}")

            confirm_text = (
                f"✅ <b>Підписаний договір № {order.contract_number} ({len(files_batch)} файл(ів)) успішно передано до Відділу правового супроводу КП «ОМЕТ»!</b>\n\n"
                f"Після підписання договору з боку Директора КП «ОМЕТ» бот автоматично надішле Вам двосторонньо підписаний примірник у цей чат."
            )
            confirm_kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "💳 Завантажити квитанцію оплати IBAN",
                            callback_data=f"rental_upload_payment:{order.id}",
                        )
                    ],
                    [InlineKeyboardButton("📂 Мої діючі договори", callback_data="rental_my_contracts")],
                ]
            )
            await _send_or_edit(update, context, confirm_text, confirm_kb)
            return ConversationHandler.END

        # kind == "payment_receipt"
        await db.update_rental_order_fields(
            order.id,
            {
                "payment_file_id": file_id,
                "payment_files_json": json.dumps(files_batch, ensure_ascii=False),
            },
        )
        await db.add_rental_audit_log(
            order_id=order.id,
            actor_id=order.user_id,
            actor_name=order.user_full_name,
            actor_role="Клієнт",
            action="PAYMENT_RECEIPT_UPLOADED",
            details=f"Завантажено квитанцію оплати IBAN ({len(files_batch)} ф.: {all_names_str}) на суму {format_money_ua(order.total_price_uah)} грн",
        )

        # Спочатку оновлюємо/створюємо картку замовлення в темі Бухгалтерії ('accounting')
        await post_or_update_staff_order_card(context, order.id)

        acc_thread_id = get_staff_topic_thread_id("accounting")
        for idx, f_item in enumerate(files_batch, start=1):
            caption_acc = (
                f"💳 <b>КВИТАНЦІЯ ОПЛАТИ IBAN ЗА ДОГОВОРОМ № {order.contract_number} (файл {idx}/{len(files_batch)})</b>\n"
                f"👤 Замовник: <b>{safe_customer}</b> ({safe_phone})\n"
                f"💰 Сума за договором: <b>{format_money_ua(order.total_price_uah)} грн</b>\n"
                f"Для підтвердження зарахування коштів натисніть кнопку <b>«💳 Підтвердити оплату IBAN за №{order.contract_number}»</b> на картці вище."
            )
            send_acc_kwargs: Dict[str, Any] = {
                "chat_id": staff_chat_id,
                "caption": caption_acc,
                "parse_mode": ParseMode.HTML,
            }
            if acc_thread_id is not None:
                send_acc_kwargs["message_thread_id"] = acc_thread_id
            try:
                if f_item.get("is_photo"):
                    await context.bot.send_photo(photo=f_item["file_id"], **send_acc_kwargs)
                else:
                    await context.bot.send_document(document=f_item["file_id"], **send_acc_kwargs)
            except Exception as st_err:
                logger.warning(f"Не вдалося переслати квитанцію у тему Бухгалтерії: {st_err}")

        receipt_text = (
            f"✅ <b>Квитанцію оплати IBAN за Договором № {order.contract_number} ({len(files_batch)} файл(ів)) успішно передано до Бухгалтерії КП «ОМЕТ»!</b>\n\n"
            f"Після підтвердження зарахування коштів та призначення вагона і водія в Депо "
            f"Ви автоматично отримаєте електронний посадковий талон та правила безпеки."
        )
        receipt_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("📂 Мої діючі договори", callback_data="rental_my_contracts")]]
        )
        await _send_or_edit(update, context, receipt_text, receipt_kb)
        return ConversationHandler.END
    finally:
        context.user_data.pop("_rental_upload_submitting", None)


# ================= 10. ВИПРАВЛЕННЯ РЕКВІЗИТІВ ТА ПЕРЕГЕНЕРАЦІЯ ДОГОВОРУ ЗА ЗАУВАЖЕННЯМИ ЮРВІДДІЛУ =================

FIX_FIELD_LABELS_UA: Dict[str, str] = {
    "name": "👤 ПІБ замовника / Повне найменування",
    "tax_id": "📑 РНОКПП (ІПН) або Код ЄДРПОУ",
    "passport": "🪪 Паспорт / ID-картка (для фізичної особи)",
    "address": "🏠 Адреса реєстрації / Банківські реквізити",
    "signer": "✍️ Підписант та підстава дії (Статут / Виписка з ЄДР)",
    "phone": "📞 Контактний телефон",
}


def _is_order_locked_for_requisites(order: RentalOrder) -> bool:
    """Повертає True, якщо реквізити договору вже заблоковані для редагування (підписано Директором або закрито)."""
    return bool(
        order.legal_approved_by
        or order.status in (
            "cancelled",
            "expired_36h",
            "completed",
            "vehicle_assigned",
            "paid_confirmed",
            "legal_approved",
        )
    )


async def rental_start_fix_requisites(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Відкриває меню вибору реквізиту для оперативного виправлення та перегенерації PDF-договору."""
    query = update.callback_query
    context.user_data.pop("rental_fix_target", None)
    order_id = int(query.data.split(":")[1])
    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        if query:
            await query.answer("Договір не знайдено.", show_alert=True)
        return ConversationHandler.END

    if _is_order_locked_for_requisites(order):
        if query:
            await query.answer(
                "🔒 Редагування реквізитів заборонено: договір уже підписано Директором КП «ОМЕТ» або закрито.",
                show_alert=True,
            )
        return ConversationHandler.END

    if query:
        await query.answer()

    cust_type = getattr(order, "customer_type", "individual") or "individual"
    text = (
        f"✏️ <b>ВИПРАВЛЕННЯ РЕКВІЗИТІВ ДОГОВОРУ № {order.contract_number}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Поточні реквізити у договорі:\n"
        f"• <b>ПІБ / Назва:</b> {html.escape(str(order.company_name or order.user_full_name))}\n"
        f"• <b>РНОКПП / ЄДРПОУ:</b> <code>{html.escape(str(order.user_tax_id or '—'))}</code>\n"
    )
    if cust_type == "individual":
        text += f"• <b>Паспорт / ID-картка:</b> <code>{html.escape(str(getattr(order, 'user_passport', None) or '—'))}</code>\n"
    text += f"• <b>Адреса / Реквізити:</b> {html.escape(str(getattr(order, 'user_address', None) or '—'))}\n"
    if cust_type == "fop":
        text += f"• <b>Виписка з ЄДР:</b> {html.escape(str(getattr(order, 'foundation_doc', None) or '—'))}\n"
    elif cust_type == "legal_entity":
        text += f"• <b>Підписант / Підстава:</b> {html.escape(str(getattr(order, 'signer_name', None) or '—'))}\n"
    text += (
        f"• <b>Телефон:</b> <code>{html.escape(str(order.user_phone))}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Оберіть поле, яке потрібно відкоригувати:"
    )

    kb_rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton("👤 Змінити ПІБ / Назву організації", callback_data=f"rental_fix_field:{order.id}:name")],
        [InlineKeyboardButton("📑 Змінити РНОКПП / ЄДРПОУ", callback_data=f"rental_fix_field:{order.id}:tax_id")],
    ]
    if cust_type == "individual":
        kb_rows.append([InlineKeyboardButton("🪪 Змінити Паспорт / ID-картку", callback_data=f"rental_fix_field:{order.id}:passport")])
    kb_rows.append([InlineKeyboardButton("🏠 Змінити Адресу / Банківські реквізити", callback_data=f"rental_fix_field:{order.id}:address")])
    if cust_type in ("fop", "legal_entity"):
        kb_rows.append([InlineKeyboardButton("✍️ Змінити Підписанта / Виписку з ЄДР", callback_data=f"rental_fix_field:{order.id}:signer")])
    kb_rows.append([InlineKeyboardButton("📞 Змінити Телефон", callback_data=f"rental_fix_field:{order.id}:phone")])
    kb_rows.append([InlineKeyboardButton("⬅️ Назад до договору", callback_data=f"rental_contract_view:{order.id}")])

    await _send_or_edit(update, context, text, InlineKeyboardMarkup(kb_rows))
    return States.RENTAL_EDIT_REQUISITES


async def rental_select_fix_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Запитує нове значення обраного реквізиту у клієнта."""
    query = update.callback_query
    parts = query.data.split(":")
    order_id = int(parts[1])
    field_key = parts[2]
    order = await db.get_rental_order(order_id)
    if not order or order.user_id != update.effective_user.id:
        if query:
            await query.answer("Договір не знайдено.", show_alert=True)
        return ConversationHandler.END

    if _is_order_locked_for_requisites(order):
        if query:
            await query.answer(
                "🔒 Редагування реквізитів заборонено: договір уже підписано Директором КП «ОМЕТ» або закрито.",
                show_alert=True,
            )
        return ConversationHandler.END

    if query:
        await query.answer()

    context.user_data["rental_fix_target"] = {
        "order_id": order.id,
        "field": field_key,
    }
    label = FIX_FIELD_LABELS_UA.get(field_key, field_key)
    prompt_text = (
        f"✏️ <b>ОНОВЛЕННЯ РЕКВІЗИТУ ({label})</b>\n"
        f"Договір: <b>№ {order.contract_number}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Введіть нове коректне значення у відповідь:"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Скасувати", callback_data=f"rental_fix_requisites:{order.id}")]
    ])
    await _send_or_edit(update, context, prompt_text, kb)
    return States.RENTAL_EDIT_REQUISITES


async def rental_receive_fixed_requisite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Зберігає виправлений реквізит, перегенеровує PDF + DOCX договір і надсилає клієнту та в Юридичний відділ."""
    msg = update.message
    target = context.user_data.get("rental_fix_target")
    if not msg or not msg.text or not target:
        return ConversationHandler.END

    new_val = msg.text.strip()
    try:
        await msg.delete()
    except Exception:
        pass

    order_id = int(target["order_id"])
    field_key = target["field"]
    order = await db.get_rental_order(order_id)
    if not order or (update.effective_user and order.user_id != update.effective_user.id):
        context.user_data.pop("rental_fix_target", None)
        return ConversationHandler.END
    if _is_order_locked_for_requisites(order):
        context.user_data.pop("rental_fix_target", None)
        await _send_or_edit(
            update,
            context,
            "🔒 Редагування реквізитів заборонено: договір уже підписано Директором КП «ОМЕТ» або закрито.",
            InlineKeyboardMarkup([[InlineKeyboardButton("📂 Мої діючі договори", callback_data="rental_my_contracts")]]),
        )
        return ConversationHandler.END
    if len(new_val) < 2:
        label = FIX_FIELD_LABELS_UA.get(field_key, field_key)
        await _send_or_edit(
            update,
            context,
            f"⚠️ <b>Значення занадто коротке (мінімум 2 символи).</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
            f"✏️ <b>ОНОВЛЕННЯ РЕКВІЗИТУ ({label})</b>\nВведіть коректне значення:",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Скасувати", callback_data=f"rental_fix_requisites:{order.id}")]]),
        )
        return States.RENTAL_EDIT_REQUISITES

    updates: Dict[str, Any] = {}
    cust_type = getattr(order, "customer_type", "individual") or "individual"
    uid = update.effective_user.id if update.effective_user else order.user_id
    val_ok = True
    val_err: Optional[str] = None
    norm_val = new_val

    if field_key == "name":
        if cust_type == "legal_entity":
            val_ok, norm_val, val_err = validate_legal_company_name(new_val)
        else:
            val_ok, norm_val, val_err = validate_person_full_name(new_val)
        if val_ok:
            updates["user_full_name"] = norm_val
            if cust_type in ("fop", "legal_entity"):
                updates["company_name"] = norm_val
    elif field_key == "tax_id":
        if cust_type == "legal_entity":
            val_ok, norm_val, val_err = validate_edrpou_code(new_val, user_id=uid)
        else:
            val_ok, norm_val, val_err = validate_rnokpp_tax_id(new_val, user_id=uid)
        if val_ok:
            updates["user_tax_id"] = norm_val
    elif field_key == "passport":
        val_ok, norm_val, val_err = validate_ukr_passport(new_val)
        if val_ok:
            updates["user_passport"] = norm_val
    elif field_key == "address":
        val_ok, norm_val, val_err = validate_postal_address(new_val, check_optional_iban=(cust_type == "legal_entity"))
        if val_ok:
            updates["user_address"] = norm_val
    elif field_key == "signer":
        val_ok, norm_val, val_err = validate_signer_or_foundation(new_val)
        if val_ok:
            if cust_type == "fop":
                updates["foundation_doc"] = norm_val
            else:
                updates["signer_name"] = norm_val
                updates["foundation_doc"] = ""
    elif field_key == "phone":
        val_ok, norm_val, val_err = validate_ua_phone(new_val, user_id=uid)
        if val_ok:
            updates["user_phone"] = norm_val

    if not val_ok:
        label = FIX_FIELD_LABELS_UA.get(field_key, field_key)
        err_prompt = (
            f"⚠️ <b>{html.escape(str(val_err))}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n\n"
            f"✏️ <b>ОНОВЛЕННЯ РЕКВІЗИТУ ({label})</b>\n"
            f"Договір: <b>№ {order.contract_number}</b>\n"
            f"Введіть коректне значення у відповідь:"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Скасувати", callback_data=f"rental_fix_requisites:{order.id}")]
        ])
        await _send_or_edit(update, context, err_prompt, kb)
        return States.RENTAL_EDIT_REQUISITES

    new_val = norm_val

    if order.status == "revision_requested":
        updates["status"] = "awaiting_signature"

    updated_order = await db.update_rental_order_fields(order.id, updates)
    label_ua = FIX_FIELD_LABELS_UA.get(field_key, field_key)
    await db.add_rental_audit_log(
        order_id=order.id,
        actor_id=order.user_id,
        actor_name=order.user_full_name,
        actor_role="Клієнт",
        action="CLIENT_REQUISITES_UPDATED",
        details=f"Оновлено реквізит ({label_ua}): {new_val}",
    )
    context.user_data.pop("rental_fix_target", None)

    is_stage_1_order = bool(
        updated_order
        and updated_order.status in ("pending_depot_time", "pending_slots", "awaiting_slot_choice")
        and not getattr(updated_order, "depot_time_approved_by", None)
    )
    sent_to_legal = False

    if updated_order:
        await post_or_update_staff_order_card(context, updated_order.id)
        if not is_stage_1_order:
            sent_to_legal = bool(updated_order.signed_file_id)
            await _send_order_pdf_package(
                context,
                updated_order.user_id,
                updated_order,
                send_to_legal_topic=sent_to_legal,
            )

    if is_stage_1_order:
        done_text = (
            f"✅ <b>Реквізити заявки № {order.contract_number} успішно оновлено!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Оновлені дані будуть використані при формуванні Договору та Рахунку-фактури "
            f"одразу після погодження часу подачі в Депо КП «ОМЕТ»."
        )
        done_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ Змінити ще одне поле реквізитів", callback_data=f"rental_fix_requisites:{order.id}")],
            [InlineKeyboardButton("📂 Мої діючі договори", callback_data="rental_my_contracts")],
        ])
    else:
        legal_note = (
            ", а оновлений проєкт договору автоматично передано до Відділу правового супроводу КП «ОМЕТ»."
            if sent_to_legal
            else ". Після підписання завантажте оновлений договір кнопкою нижче."
        )
        done_text = (
            f"✅ <b>Реквізити Договору № {order.contract_number} успішно оновлено!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Вище Вам надіслано <b>перегенерований пакет документів (PDF)</b> із виправленими даними{legal_note}"
        )
        done_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📤 Завантажити підписаний договір (.p7s / скан)", callback_data=f"rental_upload_signed:{order.id}")],
            [InlineKeyboardButton("✏️ Змінити ще одне поле реквізитів", callback_data=f"rental_fix_requisites:{order.id}")],
            [InlineKeyboardButton("📂 Мої діючі договори", callback_data="rental_my_contracts")],
        ])
    await _send_or_edit(update, context, done_text, done_kb)
    return ConversationHandler.END
