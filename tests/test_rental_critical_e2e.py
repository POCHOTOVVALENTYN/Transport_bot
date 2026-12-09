"""
Критичне наскрізне тестування кожного етапу оформлення оренди трамвая КП «ОМЕТ»:
- Етап 0: Доступ (RBAC), Хаб оренди, Ліміт активних заявок
- Етап 1: Вибір вагона, Конструктор маршруту, Видалення кілець, Кільцеві та лінійні маршрути
- Етап 2: Дата (+3/+4 дні, верхня межа), Час подачі (нічний час, формат)
- Етап 3: Калькуляція ціни, Синхронізація часу Договору vs Маршрутного листа
- Етап 4: Валідація реквізитів (Фізособа, ФОП, Юрособа), Анти-хейт, HTML-ін'єкція, Редагування полів
- Етап 5: Створення заявки -> Етап 1 у Депо (сувора маршрутизація тем, без ВУПтаП/Юр/Бух), генерація номера договору
- Етап 6: Погодження часу в Депо (Варіант А та Варіант Б з альтернативними слотами, ідемпотентність, гонка слотів)
- Етап 7: Генерація PDF/DOCX (Договір, Рахунок IBAN, Маршрутний лист, Посадковий талон) — перевірка верстки та даних
- Етап 8: Пакетне завантаження файлів клієнтом -> Юрвідділ (підпис Директора + звірка) -> Бухгалтерія (оплата + звірка)
- Етап 9: Активація заявки в Депо -> Призначення борта та водія -> Посадковий талон + Правила ПБ
- Етап 10: Тайм-аут 36 годин, Скасування, Зміна статусів, Захист від повторних кліків
"""

from __future__ import annotations

import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from bot.states import States
from config.settings import VALENTIN_ADMIN_ID
from database.db import Base, Database, RentalOrder
from services.rental_documents_service import parse_customer_details
from services.tram_rental_service import RentalCalculationInput, calculate_rental_route
from utils.rental_validators import (
    validate_legal_company_name,
    validate_postal_address,
)


async def _make_isolated_db() -> Database:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    test_db = Database()
    test_db.session_factory = sf
    return test_db


def _make_mock_context() -> MagicMock:
    ctx = MagicMock()
    ctx.user_data = {}
    ctx.bot = MagicMock()
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=501))
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=502))
    ctx.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=503))
    ctx.bot.delete_message = AsyncMock()
    ctx.bot.get_file = AsyncMock(
        return_value=SimpleNamespace(download_to_drive=AsyncMock())
    )
    return ctx


def _make_update(
    user_id: int = VALENTIN_ADMIN_ID,
    chat_id: int = VALENTIN_ADMIN_ID,
    callback_data: str | None = None,
    message_text: str | None = None,
    document: object | None = None,
    photo: list | None = None,
    thread_id: int | None = None,
) -> MagicMock:
    up = MagicMock()
    up.effective_user = SimpleNamespace(
        id=user_id,
        full_name="Тестовий Користувач",
        username="tester",
    )
    up.effective_chat = SimpleNamespace(
        id=chat_id, type="private" if chat_id > 0 else "supergroup"
    )
    if callback_data is not None:
        up.callback_query = MagicMock()
        up.callback_query.data = callback_data
        up.callback_query.answer = AsyncMock()
        up.callback_query.edit_message_text = AsyncMock()
        up.callback_query.message = SimpleNamespace(
            message_id=501,
            message_thread_id=thread_id,
            photo=None,
            delete=AsyncMock(),
        )
        up.message = None
    else:
        up.callback_query = None
        up.message = MagicMock()
        up.message.text = message_text
        up.message.caption = None
        up.message.document = document
        up.message.photo = photo
        up.message.message_thread_id = thread_id
        up.message.reply_to_message = None
        up.message.delete = AsyncMock()
        up.message.reply_text = AsyncMock()
    return up


@pytest.mark.asyncio
async def test_crit_01_route_duration_sync_between_price_and_route_sheet():
    """ЕТАП 3/7: Час Договору (_compute_draft_wialon_and_price) має збігатися з Маршрутним листом."""
    import handlers.rental_client_handlers as ch

    draft = {
        "wagon_key": "retro_mtv",
        "wagon_title": "Ретро-трамвай МТВ-82",
        "transport_type": "TRAM",
        "engine_wagon_type": "retro",
        "depot_code": "ВРМ",
        "pickup_stop": "пл. Старосінна",
        "via_loops": ["Аркадія"],
        "dropoff_stop": "пл. Старосінна",
        "wait_minutes": 10,
        "extra_services": [],
        "rental_time_slot": "10:00",
    }
    ch._compute_draft_wialon_and_price(draft)
    billed_total_min = draft["total_duration_min"]

    calc_sheet = calculate_rental_route(
        RentalCalculationInput(
            order_id="2026-9999-О",
            transport_type="TRAM",
            wagon_type="retro",
            depot_base=draft["depot_code"],
            pickup_stop=draft["pickup_stop"],
            dropoff_stop=draft["dropoff_stop"],
            via_loops=draft["via_loops"],
            intermediate_loop=draft["via_loops"][0],
            wait_minutes_at_loop=draft["wait_minutes"],
            total_wait_minutes=draft["wait_minutes"],
            departure_time=draft["rental_time_slot"],
        )
    )
    assert billed_total_min == calc_sheet.total_duration_minutes, (
        f"РОЗБІЖНІСТЬ ЧАСУ: у договорі {billed_total_min} хв (WEEKEND), "
        f"а в маршрутному листі {calc_sheet.total_duration_minutes} хв (WORKDAY)"
    )


@pytest.mark.asyncio
async def test_crit_02_dashboard_delete_last_via_loop_on_circular_route():
    """ЕТАП 1: Видалення останнього кільця на кільцевому маршруті не має пускати на вибір дати."""
    import handlers.rental_client_handlers as ch

    ctx = _make_mock_context()
    draft = ch._reset_draft(ctx)
    draft["pickup_stop"] = "пл. Старосінна"
    draft["dropoff_stop"] = "пл. Старосінна"
    draft["via_loops"] = ["Аркадія"]
    draft["via_points"] = [{"stop_name": "Аркадія", "has_dropoff": True, "wait_minutes": 5}]

    await ch.rental_handle_dashboard_callback(_make_update(callback_data="rental_dash_del:0"), ctx)
    assert draft["via_loops"] == []

    next_state = await ch._render_date_selection(_make_update(callback_data="rental_route_confirm"), ctx)
    assert next_state != States.RENTAL_SELECT_DATE, (
        "Кільцевий маршрут без проміжного кільця пропустило на вибір дати!"
    )


@pytest.mark.asyncio
async def test_crit_03a_far_future_date_rejected():
    """ЕТАП 2А: Дата у далекому майбутньому (31.12.2099) має відхилятися."""
    import handlers.rental_client_handlers as ch

    ctx = _make_mock_context()
    ch._reset_draft(ctx)
    s_far = await ch.rental_handle_date_text(_make_update(message_text="31.12.2099"), ctx)
    assert s_far == States.RENTAL_SELECT_DATE, "Прийнято дату 31.12.2099 без верхньої межі!"


@pytest.mark.asyncio
async def test_crit_03b_night_curfew_time_rejected():
    """ЕТАП 2Б: Нічний час 03:00 (комендантська година) має відхилятися."""
    import handlers.rental_client_handlers as ch

    ctx = _make_mock_context()
    draft = ch._reset_draft(ctx)
    draft["rental_date"] = (datetime.date.today() + datetime.timedelta(days=5)).strftime("%d.%m.%Y")
    s_night = await ch.rental_handle_custom_time_input(_make_update(message_text="03:00"), ctx)
    assert s_night != States.RENTAL_SELECT_EXTRAS, "Прийнято нічний час 03:00!"


@pytest.mark.asyncio
async def test_crit_03c_paper_contract_enforces_4_day_rule():
    """ЕТАП 2В/5: Паперовий договір на дату +3 дні має блокуватися (потрібно мінімум 4 дні)."""
    import handlers.rental_client_handlers as ch

    ctx = _make_mock_context()
    draft = ch._reset_draft(ctx)
    draft["rental_date"] = (datetime.date.today() + datetime.timedelta(days=3)).strftime("%d.%m.%Y")
    s_paper = await ch.rental_handle_signing_selected(_make_update(callback_data="rental_sign:paper"), ctx)
    assert s_paper != States.RENTAL_SAFETY_BRIEFING, "Паперовий договір дозволено за 3 дні замість 4!"


@pytest.mark.asyncio
async def test_crit_04_html_tags_rejected_in_company_and_address():
    """ЕТАП 4: Символи '<' / '>' у назві компанії та адресі не повинні ламати Telegram HTML."""
    ok_name, cleaned_name, _ = validate_legal_company_name("ТОВ <Одеса-Тур> & Партнери")
    ok_addr, cleaned_addr, _ = validate_postal_address("м. Одеса, вул. Канатна <10>, буд. 5")
    assert ok_name is False or "<" not in cleaned_name, f"Назва компанії пропустила '<': {cleaned_name}"
    assert ok_addr is False or "<" not in cleaned_addr, f"Адреса пропустила '<': {cleaned_addr}"


@pytest.mark.asyncio
async def test_crit_05a_legal_entity_preamble_no_duplication():
    """ЕТАП 7А: Преамбула Договору для Юрособи не повинна дублювати посаду та 'Статуту'."""
    legal_order = {
        "contract_number": "2026-0055-О",
        "customer_type": "legal_entity",
        "user_full_name": "ТОВ «Одеський Туристичний Центр»",
        "company_name": "ТОВ «Одеський Туристичний Центр»",
        "user_tax_id": "03328497",
        "user_phone": "+380487175400",
        "user_address": "вул. Водопровідна, 1, м. Одеса, 65007",
        "signer_title": "директора",
        "signer_name": "директор Коваленко Іван Іванович, діє на підставі Статуту",
        "foundation_doc": "Статуту",
    }
    preamble = parse_customer_details(legal_order)["preamble_customer"]
    assert "директора директор" not in preamble.lower(), f"Дублювання посади: {preamble}"
    assert preamble.lower().count("статуту") == 1, f"Дублювання 'Статуту': {preamble}"


@pytest.mark.asyncio
async def test_crit_05b_fop_preamble_uses_custom_foundation_doc():
    """ЕТАП 7Б: Преамбула Договору для ФОП повинна містити введений foundation_doc."""
    fop_order = {
        "contract_number": "2026-0056-О",
        "customer_type": "fop",
        "user_full_name": "Коваленко Сергій Васильович",
        "user_tax_id": "3287212341",
        "user_phone": "+380671234567",
        "user_address": "65012, м. Одеса, вул. Рішельєвська, 28, кв. 4",
        "foundation_doc": "Виписки з ЄДР №25560000000123456 від 10.02.2022",
    }
    preamble = parse_customer_details(fop_order)["preamble_customer"]
    assert "25560000000123456" in preamble, f"Ігнорується виписка ФОП: {preamble}"


async def _setup_staff_order():
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig = (sh.db, ch.db, sh._load_runtime_staff_config)
    sh.db = test_db
    ch.db = test_db
    sh._load_runtime_staff_config = lambda: {
        "staff_chat_id": -1004341305179,
        "roles": {},
        "topics": {"vuptap": 16, "depot": 15, "accounting": 14, "legal": 13, "analytics": 20},
    }
    order = await test_db.create_rental_order(
        {
            "user_id": 7453894165,
            "user_full_name": "Іваненко Олена Сергіївна",
            "user_phone": "+380671112233",
            "user_tax_id": "3287212341",
            "user_passport": "КК 123456",
            "user_address": "м. Одеса, вул. Канатна, 10",
            "customer_type": "individual",
            "wagon_type": "Ретро-трамвай МТВ-82",
            "rental_date": "25.12.2026",
            "rental_time_slot": "14:00",
            "pickup_stop": "пл. Старосінна",
            "dropoff_stop": "пл. Старосінна",
            "via_loops": ["Аркадія"],
            "total_duration_min": 75,
            "total_distance_km": 12.4,
            "total_price_uah": 5422.43,
            "depot_code": "ВРМ",
            "status": "pending_depot_time",
        }
    )
    return test_db, order, orig


def _teardown_staff(orig):
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    sh.db, ch.db, sh._load_runtime_staff_config = orig


@pytest.mark.asyncio
async def test_crit_06a_stage1_routes_only_to_depot_topic():
    """ЕТАП 5: На Етапі 1 заявка має потрапляти ТІЛЬКИ у тему Депо (thread 15)."""
    import handlers.rental_staff_handlers as sh

    test_db, order, orig = await _setup_staff_order()
    try:
        ctx = _make_mock_context()
        await sh.post_or_update_staff_order_card(ctx, order.id)
        sent_threads = [c.kwargs.get("message_thread_id") for c in ctx.bot.send_message.call_args_list]
        assert sent_threads == [15]
    finally:
        _teardown_staff(orig)


@pytest.mark.asyncio
async def test_crit_06b_depot_propose_times_rejects_invalid_clock():
    """ЕТАП 6Б: Депо не може відправити клієнту невалідний час '25:99'."""
    import handlers.rental_staff_handlers as sh

    test_db, order, orig = await _setup_staff_order()
    try:
        ctx = _make_mock_context()
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_alt:{order.id}", thread_id=15),
            ctx,
        )
        await sh.handle_staff_group_text_input(
            _make_update(chat_id=-1004341305179, message_text="25:99, 99:00", thread_id=15),
            ctx,
        )
        fresh = await test_db.get_rental_order(order.id)
        assert fresh.status == "pending_depot_time", f"Прийнято невалідний час '25:99', статус -> {fresh.status}"
    finally:
        _teardown_staff(orig)


@pytest.mark.asyncio
async def test_crit_06c_depot_time_ok_is_idempotent():
    """ЕТАП 6А: Двокрокове підтвердження depot_time_ok (2 кліки) і захист від дублювання 3 PDF клієнту."""
    import handlers.rental_staff_handlers as sh

    test_db, order, orig = await _setup_staff_order()
    try:
        ctx = _make_mock_context()
        # Крок 1: 1-й клік запитує двокрокове підтвердження (PDF ще не надсилаються)
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_ok:{order.id}", thread_id=15),
            ctx,
        )
        assert ctx.bot.send_document.call_count == 0
        # Крок 2: 2-й клік протягом 10с підтверджує час -> надсилається рівно 3 PDF
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_ok:{order.id}", thread_id=15),
            ctx,
        )
        docs_first = ctx.bot.send_document.call_count
        assert docs_first == 3

        # Крок 3: повторні кліки не повинні дублювати PDF
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_ok:{order.id}", thread_id=15),
            ctx,
        )
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_ok:{order.id}", thread_id=15),
            ctx,
        )
        assert ctx.bot.send_document.call_count == docs_first, (
            f"Повторний клік надіслав дублікати PDF: {ctx.bot.send_document.call_count} замість {docs_first}"
        )
    finally:
        _teardown_staff(orig)


@pytest.mark.asyncio
async def test_crit_06d_depot_assign_blocked_until_legal_and_accounting_ok():
    """ЕТАП 9: Кнопка призначення борта/водія НЕ має бути активною до підпису Директора і оплати."""
    import handlers.rental_staff_handlers as sh

    test_db, order, orig = await _setup_staff_order()
    try:
        order_waiting = await test_db.update_rental_order_fields(order.id, {"status": "awaiting_signature"})
        d_kb = sh.build_depot_order_keyboard(order_waiting)
        d_cbs = [b.callback_data for row in d_kb.inline_keyboard for b in row]
        assert f"rental_staff:depot_assign:{order.id}" not in d_cbs, (
            "Кнопка 'Призначити бортовий № вагона та ПІБ водія' активна ДО підписання та оплати!"
        )
    finally:
        _teardown_staff(orig)


@pytest.mark.asyncio
async def test_crit_06e_accounting_ok_before_legal_does_not_activate_dispatch():
    """ЕТАП 8Б: Оплата без підпису Директора не повинна переводити статус у 'paid_confirmed'."""
    import handlers.rental_staff_handlers as sh

    test_db, order, orig = await _setup_staff_order()
    try:
        ctx = _make_mock_context()
        await test_db.update_rental_order_fields(order.id, {"status": "awaiting_signature"})
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:confirm_acc_ok:{order.id}", thread_id=14),
            ctx,
        )
        fresh = await test_db.get_rental_order(order.id)
        assert fresh.legal_approved_by is None
        assert fresh.status != "paid_confirmed", (
            "Бухгалтерія активувала заявку (paid_confirmed) без підпису Директора!"
        )
    finally:
        _teardown_staff(orig)


@pytest.mark.asyncio
async def test_crit_07_timeout_does_not_cancel_order_with_uploaded_payment_receipt():
    """ЕТАП 10: 36-годинний тайм-аут НЕ повинен скасовувати заявку з уже завантаженою квитанцією."""
    test_db = await _make_isolated_db()
    past_dt = datetime.datetime.now() - datetime.timedelta(hours=2)
    order = await test_db.create_rental_order(
        {
            "user_id": 7453894165,
            "user_full_name": "Тестовий Клієнт",
            "user_phone": "+380671112233",
            "pickup_stop": "пл. Старосінна",
            "dropoff_stop": "Аркадія",
            "rental_date": "25.12.2026",
            "rental_time_slot": "14:00",
            "total_price_uah": 4337.94,
            "slot_lock_expires_at": past_dt,
            "status": "awaiting_signature",
        }
    )
    await test_db.update_rental_order_fields(order.id, {"payment_file_id": "receipt_file_xyz"})

    expired = await test_db.expire_overdue_rental_orders()
    assert all(o.id != order.id for o in expired), (
        "Тайм-аут 36 год скасував замовлення з уже завантаженою квитанцією про оплату!"
    )


@pytest.mark.asyncio
async def test_crit_08a_non_admin_order_limit_works():
    """ЕТАП 0: Звичайний користувач не може створити 3-тю неоплачену заявку."""
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig_ch_db, orig_sh_db = ch.db, sh.db
    ch.db = test_db
    sh.db = test_db
    try:
        regular_uid = 111222333
        for idx in range(2):
            await test_db.create_rental_order(
                {
                    "user_id": regular_uid,
                    "user_full_name": "Петренко Іван",
                    "user_phone": "+380671234589",
                    "pickup_stop": "пл. Старосінна",
                    "dropoff_stop": "Аркадія",
                    "rental_date": f"{20 + idx}.12.2026",
                    "rental_time_slot": "14:00",
                    "total_price_uah": 4337.94,
                    "status": "pending_depot_time",
                }
            )
        ctx = _make_mock_context()
        draft = ch._reset_draft(ctx)
        draft.update({
            "user_full_name": "Петренко Іван",
            "user_phone": "+380671234589",
            "wagon_title": "Ретро-трамвай МТВ-82",
            "total_price_uah": 4337.94,
            "rental_date": "25.12.2026",
            "rental_time_slot": "14:00",
        })
        await ch.rental_finalize_order(
            _make_update(user_id=regular_uid, chat_id=regular_uid, callback_data="rental_confirm_create"),
            ctx,
        )
        all_orders = await test_db.get_user_active_rental_orders(regular_uid)
        assert len(all_orders) == 2
    finally:
        ch.db = orig_ch_db
        sh.db = orig_sh_db


@pytest.mark.asyncio
async def test_crit_08b_fix_requisites_blocked_after_director_signature():
    """ЕТАП 8: Заборонено редагувати реквізити після підпису Директора або скасування."""
    import handlers.rental_client_handlers as ch

    test_db = await _make_isolated_db()
    orig_ch_db = ch.db
    ch.db = test_db
    try:
        uid = 111222333
        order = await test_db.create_rental_order(
            {
                "user_id": uid,
                "user_full_name": "Петренко Іван",
                "user_phone": "+380671234589",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "25.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 4337.94,
                "legal_approved_by": "Юрист КП ОМЕТ",
                "status": "legal_approved",
            }
        )
        ctx = _make_mock_context()
        res_state = await ch.rental_start_fix_requisites(
            _make_update(user_id=uid, chat_id=uid, callback_data=f"rental_fix_requisites:{order.id}"),
            ctx,
        )
        assert res_state != States.RENTAL_EDIT_REQUISITES, (
            "Дозволено редагувати реквізити ПІСЛЯ підпису Директора!"
        )
    finally:
        ch.db = orig_ch_db


@pytest.mark.asyncio
async def test_crit_09a_client_pick_slot_rejects_stale_or_booked_slot():
    """ЕТАП 6В: Повторний клік по кнопці вибору слота на скасованій заявці не має воскрешати її."""
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    test_db, order, orig = await _setup_staff_order()
    try:
        await test_db.update_rental_order_fields(order.id, {"status": "cancelled"})
        ctx = _make_mock_context()
        await ch.handle_client_pick_order_slot(
            _make_update(
                user_id=order.user_id,
                chat_id=order.user_id,
                callback_data=f"rental_pick_order_slot:{order.id}:15_30",
            ),
            ctx,
        )
        fresh = await test_db.get_rental_order(order.id)
        assert fresh.status == "cancelled", (
            f"Клік по старій кнопці вибору слота воскресив скасоване замовлення -> {fresh.status}!"
        )
    finally:
        _teardown_staff(orig)


@pytest.mark.asyncio
async def test_crit_09b_contract_number_survives_row_deletion():
    """ЕТАП 5Б: Нумерація договорів не повинна давати UNIQUE collision після видалення запису."""
    test_db = await _make_isolated_db()
    base = {
        "user_full_name": "Тест",
        "user_phone": "+380671112233",
        "pickup_stop": "пл. Старосінна",
        "dropoff_stop": "Аркадія",
        "rental_time_slot": "10:00",
    }
    o1 = await test_db.create_rental_order({**base, "user_id": 1, "rental_date": "20.12.2026"})
    o2 = await test_db.create_rental_order({**base, "user_id": 2, "rental_date": "21.12.2026"})
    assert o1.contract_number != o2.contract_number
    # Видаляємо перший запис — тепер COUNT(id)=1, але o2 вже має номер ...-0002-О
    async with test_db.session_factory() as session:
        await session.execute(delete(RentalOrder).where(RentalOrder.id == o1.id))
        await session.commit()
    o3 = await test_db.create_rental_order({**base, "user_id": 3, "rental_date": "22.12.2026"})
    assert o3.contract_number != o2.contract_number


@pytest.mark.asyncio
async def test_crit_10_upload_state_accepts_text_feedback_in_bot_wiring():
    """ЕТАП 8В: У bot/bot.py стан RENTAL_UPLOAD_SIGNED_DOC має обробляти текстові повідомлення."""
    bot_src = Path("bot/bot.py").read_text(encoding="utf-8")
    idx = bot_src.find("States.RENTAL_UPLOAD_SIGNED_DOC:")
    assert idx != -1
    block = bot_src[idx : idx + 650]
    assert ("filters.ALL" in block or "filters.TEXT" in block), (
        "У States.RENTAL_UPLOAD_SIGNED_DOC відсутній MessageHandler для тексту/інших медіа — текст користувача не отримає підказку!"
    )
