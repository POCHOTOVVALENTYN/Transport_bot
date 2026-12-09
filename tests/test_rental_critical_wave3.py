"""
Критичний тестовий набір Хвилі 3 (Wave-3) для модуля оренди електротранспорту КП «ОМЕТ».
Покриває:
- Безпеку та RBAC (SEC-01..SEC-06)
- Атомарність БД, гонки, життєвий цикл і нагадування (BUG-01..BUG-07, MED-01..MED-06)
- Клієнтський UX, скасування, редагування та валідатори (C-01..C-09, M-01..M-05)
- Генерацію PDF/DOCX без QR-кодів з єдиним номером У-У/2026/XXXX та маршрутизацію (CRIT-01..CRIT-06, ROUTE-01..ROUTE-04)
"""

import asyncio
import datetime
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import docx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from telegram.ext import ConversationHandler

from database.db import Base, Database
from services.rental_documents_service import (
    compute_vat_breakdown,
    format_official_contract_number,
    format_uah_amount_in_words,
    generate_rental_boarding_pass_pdf,
    generate_rental_contract_docx,
    generate_rental_contract_pdf,
    generate_rental_iban_invoice_pdf,
    sanitize_safe_filename,
)
from services.tram_rental_service import (
    RentalCalculationInput,
    calculate_tram_rental_trip,
    generate_rental_route_sheet_pdf,
    normalize_stop_name,
)
from utils.rental_validators import (
    validate_edrpou_code,
    validate_legal_company_name,
    validate_person_full_name,
    validate_postal_address,
    validate_signer_or_foundation,
    validate_ua_iban_mod97,
    validate_ua_phone,
    validate_ukr_passport,
)


async def _make_isolated_db(db_path: str | None = None) -> Database:
    url = f"sqlite+aiosqlite:///{db_path}" if db_path else "sqlite+aiosqlite:///:memory:"
    engine = create_async_engine(url, echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    db_obj = Database.__new__(Database)
    db_obj.engine = engine
    db_obj.session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return db_obj


def _make_mock_context() -> SimpleNamespace:
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=lambda *a, **kw: SimpleNamespace(message_id=9001))
    bot.edit_message_text = AsyncMock(return_value=True)
    bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=9002))
    bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=9003))
    bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock()))
    return SimpleNamespace(bot=bot, user_data={}, chat_data={}, bot_data={})


def _make_update(
    user_id: int = 7453894165,
    chat_id: int = 7453894165,
    callback_data: str | None = None,
    message_text: str | None = None,
    document: object | None = None,
    thread_id: int | None = None,
    reply_to_text: str | None = None,
) -> SimpleNamespace:
    user = SimpleNamespace(id=user_id, full_name="Тестовий Користувач", username="test_user")
    chat = SimpleNamespace(id=chat_id, type="private" if chat_id > 0 else "supergroup")
    reply_to_msg = SimpleNamespace(text=reply_to_text, caption=None) if reply_to_text else None
    msg = SimpleNamespace(
        message_id=700,
        text=message_text,
        caption=None,
        document=document,
        photo=[],
        chat=chat,
        message_thread_id=thread_id,
        reply_to_message=reply_to_msg,
        delete=AsyncMock(),
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=701)),
    )
    query = None
    if callback_data is not None:
        query = SimpleNamespace(
            data=callback_data,
            message=msg,
            from_user=user,
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
    return SimpleNamespace(
        effective_user=user,
        effective_chat=chat,
        callback_query=query,
        message=None if callback_data is not None else msg,
    )


# ==================== 1. БЕЗПЕКА ТА RBAC (SEC-01..SEC-06) ====================


@pytest.mark.asyncio
async def test_w3_sec01_beta_client_cannot_act_as_staff() -> None:
    """SEC-01: Бета-клієнт із RENTAL_ALLOWED_USER_IDS НЕ має прав співробітника штабу."""
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig = (sh.db, sh._load_runtime_staff_config, sh.RENTAL_ALLOWED_USER_IDS)
    beta_client_id = 999888777
    sh.db = test_db
    sh.RENTAL_ALLOWED_USER_IDS = {7453894165, beta_client_id}
    sh._load_runtime_staff_config = lambda: {
        "staff_chat_id": -1004341305179,
        "roles": {"legal_dept": [111111], "accounting_dept": [222222], "depot_tram": [333333]},
        "topics": {"vuptap": 16, "depot": 15, "accounting": 14, "legal": 13, "analytics": 20},
    }
    try:
        assert sh.has_staff_role(beta_client_id, "legal_dept", chat_id=-1004341305179, thread_id=13) is False
        assert sh.has_staff_role(beta_client_id, "accounting_dept", chat_id=-1004341305179, thread_id=14) is False
        assert sh.is_rental_staff_member(beta_client_id) is False
        assert sh.is_rental_staff_member(beta_client_id, chat_id=beta_client_id) is False

        order = await test_db.create_rental_order(
            {
                "user_id": beta_client_id,
                "user_full_name": "Клієнт Бета",
                "user_phone": "+380671234567",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "25.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 4337.94,
                "status": "awaiting_signature",
            }
        )
        ctx = _make_mock_context()
        upd = _make_update(
            user_id=beta_client_id,
            chat_id=beta_client_id,
            callback_data=f"rental_staff:confirm_acc_ok:{order.id}",
        )
        await sh.handle_rental_staff_callback(upd, ctx)
        fresh = await test_db.get_rental_order(order.id)
        assert fresh.accounting_approved_by is None
        assert fresh.status == "awaiting_signature"
    finally:
        sh.db, sh._load_runtime_staff_config, sh.RENTAL_ALLOWED_USER_IDS = orig


@pytest.mark.asyncio
async def test_w3_sec02_sec03_chat_and_topic_rbac_isolation() -> None:
    """SEC-02 & SEC-03: Службовий текст поза штабною групою ігнорується; кнопки чужої теми блокуються."""
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig = (sh.db, sh._load_runtime_staff_config)
    sh.db = test_db
    sh._load_runtime_staff_config = lambda: {
        "staff_chat_id": -1004341305179,
        "roles": {"legal_dept": [], "accounting_dept": [], "depot_tram": []},
        "topics": {"vuptap": 16, "depot": 15, "accounting": 14, "legal": 13, "analytics": 20},
    }
    try:
        outsider_uid = 555666777
        # Поза штабним чатом: Reply «Коментар:» має бути повністю проігноровано
        ctx = _make_mock_context()
        handled = await sh.handle_staff_group_text_input(
            _make_update(
                user_id=outsider_uid,
                chat_id=-1009999999999,
                message_text="Коментар: хакерське повідомлення",
                reply_to_text="ДОГОВІР № 2026-0001-О",
            ),
            ctx,
        )
        assert handled is False
        assert ctx.bot.send_message.call_count == 0

        # Усередині штабного чату: роль прив'язана до своєї теми (thread 14 != legal thread 13)
        assert sh.has_staff_role(outsider_uid, "legal_dept", chat_id=-1004341305179, thread_id=14) is False
        assert sh.has_staff_role(outsider_uid, "legal_dept", chat_id=-1004341305179, thread_id=13) is True
        assert sh.has_staff_role(outsider_uid, "accounting_dept", chat_id=-1004341305179, thread_id=13) is False
        assert sh.has_staff_role(outsider_uid, "accounting_dept", chat_id=-1004341305179, thread_id=14) is True
    finally:
        sh.db, sh._load_runtime_staff_config = orig


@pytest.mark.asyncio
async def test_w3_sec04_sec05_html_escaping_and_safe_filenames() -> None:
    """SEC-04 & SEC-05: HTML-ін'єкції екрануються в усіх картках; імена файлів проходять санітизацію."""
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig = sh.db
    sh.db = test_db
    try:
        order = await test_db.create_rental_order(
            {
                "user_id": 123456,
                "user_full_name": 'Іванов <a href="http://evil">Хак</a> & Ко',
                "user_phone": "+380671234567",
                "company_name": "ТОВ <R&D> «Плюс»",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "via_loops": ["Аркадія"],
                "extra_services": ["decoration", "guide"],
                "rental_date": "25.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 5737.94,
                "status": "awaiting_signature",
            }
        )
        for formatter in (
            sh.format_staff_order_card_text,
            sh.format_legal_card_text,
            sh.format_accounting_card_text,
            sh.format_depot_card_text,
        ):
            rendered = await formatter(order)
            assert "<a href=" not in rendered
            assert "<R&D>" not in rendered
            assert "&lt;R&amp;D&gt;" in rendered
            # Додаткові послуги мають відображатися у ВСІХ 4 картках штабу
            assert "прикрашання" in rendered.lower() or "екскурсовод" in rendered.lower()

        safe_fn = sanitize_safe_filename("../../etc/passwd<script>.pdf")
        assert "/" not in safe_fn
        assert "\\" not in safe_fn
        assert ".." not in safe_fn
        assert "<" not in safe_fn
    finally:
        sh.db = orig


@pytest.mark.asyncio
async def test_w3_sec06_stage1_fix_requisite_does_not_leak_pdfs() -> None:
    """SEC-06: Виправлення реквізитів на Етапі 1 (pending_depot_time) НЕ надсилає 3 PDF клієнту."""
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig = (ch.db, sh.db)
    ch.db = test_db
    sh.db = test_db
    try:
        uid = 333444555
        order = await test_db.create_rental_order(
            {
                "user_id": uid,
                "user_full_name": "Сидоренко Петро Іванович",
                "user_phone": "+380671234567",
                "user_address": "м. Одеса, вул. Канатна, 10",
                "customer_type": "individual",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "25.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 4337.94,
                "status": "pending_depot_time",
            }
        )
        ctx = _make_mock_context()
        ctx.user_data["rental_fix_target"] = {"order_id": order.id, "field": "address"}
        await ch.rental_receive_fixed_requisite(
            _make_update(user_id=uid, chat_id=uid, message_text="м. Одеса, вул. Дерибасівська, 15, кв. 4"),
            ctx,
        )
        assert ctx.bot.send_document.call_count == 0
        fresh = await test_db.get_rental_order(order.id)
        assert "Дерибасівська" in (fresh.user_address or "")
    finally:
        ch.db, sh.db = orig


# ==================== 2. АТОМАРНІСТЬ БД ТА ЖИТТЄВИЙ ЦИКЛ (BUG-01..BUG-07) ====================


@pytest.mark.asyncio
async def test_w3_db_atomic_concurrency_slot_claim_and_dual_approval(tmp_path: Path) -> None:
    """Перевірка атомарності: lock_rental_slot, create_rental_order, claim_rental_order_slot_choice, approve_rental_department."""
    test_db = await _make_isolated_db(str(tmp_path / "wave3_concurrency.db"))

    # 1) Паралельне створення 5 заявок -> 5 унікальних номерів договорів без IntegrityError
    base_payload = {
        "user_full_name": "Коваленко Іван Петрович",
        "user_phone": "+380671112233",
        "pickup_stop": "пл. Старосінна",
        "dropoff_stop": "Аркадія",
        "rental_date": "28.12.2026",
        "rental_time_slot": "12:00",
        "total_price_uah": 4337.94,
    }
    created = await asyncio.gather(
        *[test_db.create_rental_order({**base_payload, "user_id": 1000 + i}) for i in range(5)]
    )
    contract_nums = {o.contract_number for o in created}
    assert len(contract_nums) == 5

    # 2) Гонка на бронювання одного слота -> виграє рівно 1
    await test_db.add_rental_slots("29.12.2026", ["14:00"], transport_type="TRAM")
    lock_results = await asyncio.gather(
        test_db.lock_rental_slot("29.12.2026", "14:00", "TRAM", created[0].id),
        test_db.lock_rental_slot("29.12.2026", "14:00", "TRAM", created[1].id),
    )
    assert sorted(lock_results) == [False, True]

    # 3) Гонка на вибір альтернативного слота клієнтом (подвійний тап) -> виграє рівно 1
    order_alt = created[2]
    await test_db.update_rental_order_fields(
        order_alt.id,
        {
            "status": "awaiting_slot_choice",
            "proposed_times_json": json.dumps(["11:00", "15:30"]),
        },
    )
    exp = datetime.datetime.now() + datetime.timedelta(hours=36)
    claim_results = await asyncio.gather(
        test_db.claim_rental_order_slot_choice(order_alt.id, "15:30", exp),
        test_db.claim_rental_order_slot_choice(order_alt.id, "15:30", exp),
    )
    non_none_claims = [r for r in claim_results if r is not None]
    assert len(non_none_claims) == 1
    assert non_none_claims[0].status == "awaiting_signature"
    assert non_none_claims[0].rental_time_slot == "15:30"

    # 4) Паралельне підтвердження Юрвідділом і Бухгалтерією -> обидва записуються, активація рівно 1 раз
    order_dual = created[3]
    await test_db.update_rental_order_fields(order_dual.id, {"status": "awaiting_signature"})
    (o_leg, act_leg), (o_acc, act_acc) = await asyncio.gather(
        test_db.approve_rental_department(order_dual.id, "legal", "Юрист КП ОМЕТ"),
        test_db.approve_rental_department(order_dual.id, "accounting", "Бухгалтер КП ОМЕТ"),
    )
    assert o_leg is not None and o_acc is not None
    assert (int(act_leg) + int(act_acc)) == 1
    final_dual = await test_db.get_rental_order(order_dual.id)
    assert final_dual.status == "paid_confirmed"
    assert final_dual.legal_approved_by == "Юрист КП ОМЕТ"
    assert final_dual.accounting_approved_by == "Бухгалтер КП ОМЕТ"

    # 5) Аналітика враховує payment_confirmed_awaiting_legal і коректно ділить ПДВ
    order_rev = created[4]
    await test_db.update_rental_order_fields(
        order_rev.id,
        {
            "status": "payment_confirmed_awaiting_legal",
            "accounting_approved_by": "Бухгалтер КП ОМЕТ",
            "total_price_uah": 6000.0,
        },
    )
    analytics = await test_db.get_rental_period_analytics(days=7)
    # paid_confirmed (4337.94) + payment_confirmed_awaiting_legal (6000.00) = 10337.94
    assert analytics["total_revenue_uah"] == 10337.94
    wo_vat, vat = compute_vat_breakdown(10337.94)
    assert analytics["without_vat_uah"] == wo_vat
    assert analytics["vat_uah"] == vat


@pytest.mark.asyncio
async def test_w3_staff_pending_isolation_multiline_depot_and_reminders() -> None:
    """BUG-01, BUG-02, MED-06: Ізоляція pending-вводу, мультирядковий Депо з прев'ю, валідація слотів, нагадування 24г/2г."""
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig = (sh.db, sh._load_runtime_staff_config)
    sh.db = test_db
    sh._load_runtime_staff_config = lambda: {
        "staff_chat_id": -1004341305179,
        "roles": {},
        "topics": {"vuptap": 16, "depot": 15, "accounting": 14, "legal": 13, "analytics": 20},
    }
    try:
        ctx = _make_mock_context()
        # 1) depot_add_slot відхиляє 99.99.2020 99:99 і зберігає валідний TRAM слот
        sh._set_pending_staff_input(-1004341305179, 15, 7453894165, {"mode": "depot_add_slot"})
        await sh.handle_staff_group_text_input(
            _make_update(chat_id=-1004341305179, message_text="99.99.2020 99:99", thread_id=15),
            ctx,
        )
        assert len(await test_db.get_available_rental_slots("99.99.2020", transport_type="TRAM")) == 0

        sh._set_pending_staff_input(-1004341305179, 15, 7453894165, {"mode": "depot_add_slot"})
        await sh.handle_staff_group_text_input(
            _make_update(chat_id=-1004341305179, message_text="30.12.2026 10:00, 15:30", thread_id=15),
            ctx,
        )
        added_tram_slots = await test_db.get_available_rental_slots("30.12.2026", transport_type="TRAM")
        assert sorted(added_tram_slots) == ["10:00", "15:30"]

        # 2) Мультирядковий ввід борта/водія + ізоляція між темами (інший thread_id не затирає)
        order = await test_db.create_rental_order(
            {
                "user_id": 777111,
                "user_full_name": "Мельник Олена Петрівна",
                "user_phone": "+380671234567",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "пл. Старосінна",
                "via_loops": ["Аркадія"],
                "wagon_type": "Ретро-трамвай МТВ-82",
                "depot_code": "ВРМ",
                "rental_date": "30.12.2026",
                "rental_time_slot": "10:00",
                "total_price_uah": 4337.94,
                "status": "paid_confirmed",
            }
        )
        await test_db.update_rental_order_fields(
            order.id,
            {
                "legal_approved_by": "Юрист",
                "accounting_approved_by": "Бухгалтер",
                "status": "paid_confirmed",
            },
        )
        sh._set_pending_staff_input(-1004341305179, 13, 7453894165, {"mode": "legal_revision", "order_id": order.id})
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_assign:{order.id}", thread_id=15),
            ctx,
        )
        # Pending у темі 13 зберігся!
        assert sh._get_pending_staff_input(-1004341305179, 13, 7453894165)["mode"] == "legal_revision"

        await sh.handle_staff_group_text_input(
            _make_update(
                chat_id=-1004341305179,
                message_text="914\nПетренко Олег Іванович\n+380501112233",
                thread_id=15,
            ),
            ctx,
        )
        # Поки що лише прев'ю -> статус не змінився
        assert (await test_db.get_rental_order(order.id)).status == "paid_confirmed"
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:confirm_depot_assign:{order.id}", thread_id=15),
            ctx,
        )
        assigned = await test_db.get_rental_order(order.id)
        assert assigned.status == "vehicle_assigned"
        assert assigned.assigned_board_number == "914"

        # 3) Термінальний захист 'completed' блокує штабні дії
        await test_db.update_rental_order_fields(order.id, {"status": "completed"})
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:cancel:{order.id}", thread_id=15),
            ctx,
        )
        assert (await test_db.get_rental_order(order.id)).status == "completed"

        # 4) Автонагадування за 24г та за 2г до рейсу
        now_dt = datetime.datetime.now()
        dt_24 = now_dt + datetime.timedelta(hours=12)
        dt_2 = now_dt + datetime.timedelta(hours=1, minutes=30)
        o_24 = await test_db.create_rental_order(
            {
                "user_id": 777222,
                "user_full_name": "Тест 24г",
                "user_phone": "+380671234567",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": dt_24.strftime("%d.%m.%Y"),
                "rental_time_slot": dt_24.strftime("%H:%M"),
                "total_price_uah": 4337.94,
                "status": "vehicle_assigned",
                "assigned_board_number": "914",
                "assigned_driver_name": "Петренко О.І.",
            }
        )
        o_2 = await test_db.create_rental_order(
            {
                "user_id": 777333,
                "user_full_name": "Тест 2г",
                "user_phone": "+380671234567",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": dt_2.strftime("%d.%m.%Y"),
                "rental_time_slot": dt_2.strftime("%H:%M"),
                "total_price_uah": 4337.94,
                "status": "vehicle_assigned",
                "assigned_board_number": "914",
                "assigned_driver_name": "Петренко О.І.",
            }
        )
        await sh.send_rental_pre_trip_reminders_job(ctx)
        fresh_24 = await test_db.get_rental_order(o_24.id)
        fresh_2 = await test_db.get_rental_order(o_2.id)
        assert fresh_24.reminder_sent is True
        assert fresh_24.reminder_2h_sent is False
        assert fresh_2.reminder_2h_sent is True
    finally:
        sh.db, sh._load_runtime_staff_config = orig


# ==================== 3. КЛІЄНТСЬКИЙ UX ТА ВАЛІДАТОРИ ====================


@pytest.mark.asyncio
async def test_w3_client_ux_exit_upload_cancel_and_type_switch() -> None:
    """C-01..C-09: Вихід із завантаження завершує Conversation, скасування звільняє слот, перемикання типу чистить чернетку."""
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig = (ch.db, sh.db, sh._load_runtime_staff_config)
    ch.db = test_db
    sh.db = test_db
    sh._load_runtime_staff_config = lambda: {
        "staff_chat_id": -1004341305179,
        "roles": {},
        "topics": {"vuptap": 16, "depot": 15, "accounting": 14, "legal": 13, "analytics": 20},
    }
    try:
        uid = 444555666
        await test_db.add_rental_slots("31.12.2026", ["14:00"], transport_type="TRAM")
        order = await test_db.create_rental_order(
            {
                "user_id": uid,
                "user_full_name": "Ковальчук Андрій Олегович",
                "user_phone": "+380671234567",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "31.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 4337.94,
                "status": "awaiting_signature",
            }
        )
        await test_db.lock_rental_slot("31.12.2026", "14:00", "TRAM", order.id)

        # 1) Вихід із RENTAL_UPLOAD_SIGNED_DOC повертає ConversationHandler.END і очищає цілі
        ctx = _make_mock_context()
        ctx.user_data["rental_upload_target"] = {"order_id": order.id, "kind": "signed_contract", "files": []}
        ret_detail = await ch.rental_exit_upload_to_detail(
            _make_update(user_id=uid, chat_id=uid, callback_data=f"rental_contract_view:{order.id}"),
            ctx,
        )
        assert ret_detail == ConversationHandler.END
        assert "rental_upload_target" not in ctx.user_data

        ctx.user_data["rental_upload_target"] = {"order_id": order.id, "kind": "signed_contract", "files": []}
        ret_list = await ch.rental_exit_upload_to_list(
            _make_update(user_id=uid, chat_id=uid, callback_data="rental_my_contracts"),
            ctx,
        )
        assert ret_list == ConversationHandler.END
        assert "rental_upload_target" not in ctx.user_data

        # 2) Скасування клієнтом переводить у cancelled і звільняє слот
        await ch.rental_client_cancel_confirm(
            _make_update(user_id=uid, chat_id=uid, callback_data=f"rental_client_cancel_yes:{order.id}"),
            ctx,
        )
        cancelled = await test_db.get_rental_order(order.id)
        assert cancelled.status == "cancelled"
        free_slots = await test_db.get_available_rental_slots("31.12.2026", transport_type="TRAM")
        assert "14:00" in free_slots

        # 3) Перемикання типу замовника очищує застарілі поля
        draft = ch._reset_draft(ctx)
        draft.update({
            "customer_type": "legal",
            "company_name": "ТОВ Старе Підприємство",
            "signer_name": "Директор Старий",
            "foundation_doc": "Статуту",
        })
        await ch.rental_handle_customer_type_selected(
            _make_update(user_id=uid, chat_id=uid, callback_data="rental_cust_type:individual"),
            ctx,
        )
        assert draft["customer_type"] == "individual"
        assert draft.get("company_name") is None
        assert draft.get("signer_name") is None
        assert draft.get("foundation_doc") is None

        # 4) Post-order редагування signer для ФОП оновлює foundation_doc без затирання signer_name
        fop_order = await test_db.create_rental_order(
            {
                "user_id": uid,
                "user_full_name": "Петренко Олег Іванович",
                "user_phone": "+380671234567",
                "customer_type": "fop",
                "foundation_doc": "Виписки з ЄДР",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "31.12.2026",
                "rental_time_slot": "16:00",
                "total_price_uah": 4337.94,
                "status": "pending_depot_time",
            }
        )
        ctx.user_data["rental_fix_target"] = {"order_id": fop_order.id, "field": "signer"}
        await ch.rental_receive_fixed_requisite(
            _make_update(user_id=uid, chat_id=uid, message_text="Виписки з ЄДР № 998877 від 01.05.2025"),
            ctx,
        )
        fresh_fop = await test_db.get_rental_order(fop_order.id)
        assert "998877" in (fresh_fop.foundation_doc or "")
        assert not fresh_fop.signer_name

        # 5) bot/bot.py wiring check: /start після ConversationHandlers, global error handler та pre-trip reminders
        bot_src = Path("bot/bot.py").read_text(encoding="utf-8")
        conv_pos = bot_src.find("self.app.add_handler(rental_conv)")
        start_pos = bot_src.find('self.app.add_handler(CommandHandler("start", cmd_start))')
        assert conv_pos != -1 and start_pos != -1 and start_pos > conv_pos
        assert "rental_handle_stale_upload_callback" in bot_src
        assert "send_rental_pre_trip_reminders_job" in bot_src
        assert "add_error_handler" in bot_src
    finally:
        ch.db, sh.db, sh._load_runtime_staff_config = orig


def test_w3_validators_false_positives_fixed_and_false_negatives_closed() -> None:
    """Перевірка Wave-3 валідаторів: реальні українські дані проходять, сміття та підробки блокуються."""
    # False positives fixed
    for real_name in (
        "Лохвицький Іван Петрович",
        "Сукач Олег Іванович",
        "Мкртчян Армен Георгійович",
        "Бергштрессер Анна Олегівна",
        "Д`яченко Олена Сергіївна",
    ):
        ok, norm, err = validate_person_full_name(real_name)
        assert ok, f"Реальне ПІБ '{real_name}' помилково відхилено: {err}"
        assert "`" not in norm

    ok_addr, _, err_addr = validate_postal_address("м. Лохвиця, вул. Шевченка, 12")
    assert ok_addr, f"Реальна адреса м. Лохвиця відхилена: {err_addr}"

    ok_edr, _, err_edr = validate_edrpou_code("30000005")
    assert ok_edr, f"Валідний ЄДРПОУ 30000005 відхилено: {err_edr}"

    ok_fnd, _, err_fnd = validate_signer_or_foundation("Статут")
    assert ok_fnd, f"Валідна підстава 'Статут' відхилена: {err_fnd}"

    ok_pass_spaced, norm_pass, err_pass = validate_ukr_passport("004 827 319")
    assert ok_pass_spaced and norm_pass == "004827319", f"ID-картка з пробілами відхилена: {err_pass}"

    ok_landline, norm_phone, err_phone = validate_ua_phone("+380487123456")
    assert ok_landline and norm_phone == "+380487123456", f"Одеський міський номер відхилено: {err_phone}"

    # Валідний контрольний IBAN (UA213223130000026007233566001 має коректний Mod-97)
    assert validate_ua_iban_mod97("UA21 3223 1300 0002 6007 2335 6600 1") is True
    # Змінена цифра -> Mod-97 відхиляє
    assert validate_ua_iban_mod97("UA213223130000026007233566002") is False

    # False negatives closed
    ok_fake_pass, _, _ = validate_ukr_passport("паспорт 123456")
    assert ok_fake_pass is False

    ok_gibberish_co, _, _ = validate_legal_company_name("ТОВ бвгджзклмн")
    assert ok_gibberish_co is False

    ok_bad_hyphen, _, _ = validate_person_full_name("-Іванов Іван Іванович")
    assert ok_bad_hyphen is False


# ==================== 4. PDF/DOCX ТА МАРШРУТИЗАЦІЯ ====================


def test_w3_documents_unified_number_zero_qr_and_all_customer_types() -> None:
    """CRIT-01..CRIT-06, DOC-01..DOC-05: Єдиний номер У-У/2026/XXXX, 0 QR-кодів, дод. послуги, великі суми, None-безпека."""
    assert format_official_contract_number("2026-0042-О") == "У-У/2026/0042"
    assert format_official_contract_number("2026-0001-О") == "У-У/2026/0001"

    big_words = format_uah_amount_in_words(1_234_567.89)
    assert "мільйон" in big_words and "тисяч" in big_words and "89 копійок" in big_words

    calc = calculate_tram_rental_trip(
        RentalCalculationInput(
            transport_type="TRAM",
            depot_code="ВРМ",
            pickup_stop="пл. Старосінна",
            via_loops=["Аркадія"],
            dropoff_stop="пл. Старосінна",
            wait_minutes=15,
            departure_time="21:30",
        )
    )
    assert calc.departure_time == "21:30"
    assert calc.phase_2_rental.data_source in ("OMET_NORMATIVE", "MIXED", "OMET_GRAPH")

    scenarios = [
        {
            "label": "individual_retro",
            "customer_type": "individual",
            "user_full_name": "Коваленко Олександр Іванович",
            "wagon_type": "Ретро-трамвай МТВ-82 №914 (відкритий)",
            "extra_services": [],
        },
        {
            "label": "fop_with_extras",
            "customer_type": "fop",
            "user_full_name": "ФОП Петренко Олег Іванович",
            "company_name": "ФОП Петренко Олег Іванович",
            "foundation_doc": "Виписки з ЄДР № 12345",
            "wagon_type": "Ретро-трамвай МТВ-82",
            "extra_services": ["decoration", "guide", "decoration"],
        },
        {
            "label": "legal_tatra",
            "customer_type": "legal",
            "user_full_name": "Сидоренко Марія Петрівна",
            "company_name": "ТОВ «Одеса-Тур»",
            "signer_name": "Директор Сидоренко Марія Петрівна",
            "foundation_doc": "Статуту",
            "wagon_type": "Tatra T3 (стандартний)",
            "depot_code": "ТД-2",
            "extra_services": ["audio"],
        },
    ]

    with tempfile.TemporaryDirectory() as tmp_dir:
        for sc in scenarios:
            order_data = {
                "contract_number": "2026-0042-О",
                "contract_date": "15.12.2026",
                "order_uid": "RNT-20261215-W301",
                "user_phone": "+380671234567",
                "user_tax_id": "3287212341",
                "user_passport": "КК 123456",
                "user_address": "м. Одеса, вул. Канатна, 10",
                "transport_type": "TRAM",
                "depot_code": sc.get("depot_code", "ВРМ"),
                "pickup_stop": "пл. Старосінна",
                "via_loops": ["Аркадія"],
                "dropoff_stop": "пл. Старосінна",
                "rental_date": "25.12.2026",
                "rental_time_slot": "21:30",
                "total_distance_km": calc.total_billable_km,
                "total_duration_min": calc.total_duration_minutes,
                "wait_minutes": 15,
                "total_price_uah": 8774.50,
                "assigned_board_number": "914" if "914" in sc["wagon_type"] else "3301",
                "assigned_driver_name": "Іваненко Сергій Петрович",
                "assigned_driver_phone": "+380509998877",
                **sc,
            }
            c_pdf = generate_rental_contract_pdf(order_data, calc_output=calc, target_dir=tmp_dir)
            c_docx = generate_rental_contract_docx(order_data, calc_output=calc, target_dir=tmp_dir)
            inv_pdf = generate_rental_iban_invoice_pdf(order_data, target_dir=tmp_dir)
            bp_pdf = generate_rental_boarding_pass_pdf(order_data, target_dir=tmp_dir)
            rs_pdf = generate_rental_route_sheet_pdf(
                calc,
                output_pdf_path=os.path.join(tmp_dir, f"route_{sc['label']}.pdf"),
                wagon_title=sc["wagon_type"],
            )

            for p in (c_pdf, c_docx, inv_pdf, bp_pdf, rs_pdf):
                assert os.path.exists(p) and os.path.getsize(p) > 5000

            # Перевіряємо відсутність QR-зображень у Рахунку та Посадковому талоні (Варіант А)
            assert b"/Subtype /Image" not in Path(inv_pdf).read_bytes()
            assert b"/Subtype /Image" not in Path(bp_pdf).read_bytes()

            # Перевіряємо текст DOCX: єдиний номер У-У/2026/0042, немає 'ФОП ФОП', є гендерно-нейтральне формулювання
            doc = docx.Document(c_docx)
            full_docx_text = "\n".join(p.text for p in doc.paragraphs)
            for tbl in doc.tables:
                for row in tbl.rows:
                    for cell in row.cells:
                        full_docx_text += "\n" + cell.text
            assert "У-У/2026/0042" in full_docx_text
            assert "ФОП ФОП" not in full_docx_text
            if sc["customer_type"] in ("fop", "legal"):
                assert "що діє на підставі" in full_docx_text
            if sc["label"] == "fop_with_extras":
                assert "Оформлення" in full_docx_text or "екскурс" in full_docx_text.lower()

        # None-safety для Рахунку-фактури
        none_invoice = generate_rental_iban_invoice_pdf(
            {
                "contract_number": "2026-0099-О",
                "user_full_name": "Тестовий Клієнт",
                "total_duration_min": None,
                "total_distance_km": None,
                "total_price_uah": None,
                "wait_minutes": None,
            },
            target_dir=tmp_dir,
        )
        assert os.path.exists(none_invoice) and os.path.getsize(none_invoice) > 5000


def test_w3_routing_fixes_td2_slobidskyi_aliases_and_no_pingpong() -> None:
    """ROUTE-01..ROUTE-04: ТД-2->Слобідський ринок (~3 хв), аліаси І. Рабіна / Переправа, без пінг-понгу."""
    assert normalize_stop_name("вул. І. Рабіна") == "вул. Іцхака Рабіна"
    assert normalize_stop_name("Переправа") == "Рибний порт"

    calc_td2 = calculate_tram_rental_trip(
        RentalCalculationInput(
            transport_type="TRAM",
            depot_base="ТД-2",
            pickup_stop="Слобідський ринок",
            dropoff_stop="Херсонський сквер",
            via_loops=[],
            wait_minutes=0,
            departure_time="10:00",
        )
    )
    # Нормативний нульовий пробіг ТД-2 -> Слобідський ринок (0.4 км, 3 хв)
    assert calc_td2.phase_1_dispatch.motion_minutes <= 6
    assert calc_td2.phase_1_dispatch.distance_km <= 1.2

    # Перевірка відсутності A -> B -> A пінг-понгу на маршруті Старосінна -> Аркадія
    calc_arc = calculate_tram_rental_trip(
        RentalCalculationInput(
            transport_type="TRAM",
            depot_base="ВРМ",
            pickup_stop="пл. Старосінна",
            via_loops=["Аркадія"],
            dropoff_stop="пл. Старосінна",
            wait_minutes=10,
            departure_time="14:00",
        )
    )
    stops = list(calc_arc.phase_2_rental.stops_path)
    for i in range(len(stops) - 2):
        # Ідентична зупинка через одну (пінг-понг A -> B -> A) заборонена (крім розвороту на кінцевій)
        if stops[i] == stops[i + 2] and stops[i + 1] != "Аркадія":
            raise AssertionError(f"Виявлено пінг-понг у маршруті: {stops[i]} -> {stops[i + 1]} -> {stops[i + 2]}")
