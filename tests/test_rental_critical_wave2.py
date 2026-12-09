"""
Повторне критичне тестування (Хвиля 2) кожного етапу оренди електротранспорту КП «ОМЕТ»:
- Аудит усіх callback_data у rental_client_handlers.py та rental_staff_handlers.py проти bot/bot.py (жодної «мертвої» кнопки)
- Монотонність наростаючого км та часу в Маршрутному листі PDF для трамваїв і тролейбусів після калібрування ОМЕТ
- Спроба обходу блокування редагування реквізитів напряму через rental_select_fix_field та rental_receive_fixed_requisite
- Екранування символу '&' (HTML-сутність) у назві компанії в клієнтських та службових картках
- Захист завантаження файлів та повторної видачі PDF для скасованих (cancelled) і прострочених (expired_36h) заявок
- Захист від підміни слота клієнтом (спроба обрати час, який Депо не пропонувало) + повний цикл Варіанту Б (прев'ю Депо -> вибір клієнтом)
- Повний наскрізний цикл у зворотному порядку (спочатку Бухгалтерія -> payment_confirmed_awaiting_legal -> потім Юрвідділ -> активація Депо -> Посадковий талон + Правила ПБ)
- Захист усіх штабних кнопок від натискання на скасованій/простроченій заявці
"""

from __future__ import annotations

import datetime
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from bot.states import States
from config.settings import VALENTIN_ADMIN_ID
from database.db import Base, Database
from services.tram_rental_service import RentalCalculationInput, calculate_tram_rental_trip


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
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=701))
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=702))
    ctx.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=703))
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
        full_name="Валентин Тестер",
        username="tester",
    )
    up.effective_chat = SimpleNamespace(
        id=chat_id,
        type="private" if chat_id > 0 else "supergroup",
    )
    if callback_data is not None:
        up.callback_query = MagicMock()
        up.callback_query.data = callback_data
        up.callback_query.answer = AsyncMock()
        up.callback_query.edit_message_text = AsyncMock()
        up.callback_query.message = SimpleNamespace(
            message_id=701,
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


def test_w2_01_all_rental_callbacks_wired_in_bot_py() -> None:
    """Аудит усіх callback_data модуля оренди проти реальних AST-патернів CallbackQueryHandler у bot/bot.py."""
    import ast

    bot_src = Path("bot/bot.py").read_text(encoding="utf-8")
    tree = ast.parse(bot_src)
    compiled = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn_name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if fn_name == "CallbackQueryHandler":
                for kw in node.keywords:
                    if kw.arg == "pattern" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        compiled.append(re.compile(kw.value.value))

    unmatched_all = []
    for fname in ("handlers/rental_client_handlers.py", "handlers/rental_staff_handlers.py"):
        src = Path(fname).read_text(encoding="utf-8")
        cbs = re.findall(r'callback_data\s*=\s*f?["\']([^"\']+)["\']', src)
        for cb in sorted(set(cbs)):
            if cb in ("noop", "{prefix}:{global_i}"):
                continue
            candidates = [
                re.sub(r"\{[^}]+\}", "123", cb),
                re.sub(r"\{[^}]+\}", "retro_mtv", cb),
                re.sub(r"\{[^}]+\}", "15:30", cb),
                re.sub(r"\{[^}]+\}", "25.12.2026", cb),
                re.sub(r"\{[^}]+\}", "name", cb),
            ]
            mixed = cb
            mixed = re.sub(r"\{[^}]*(?:id|idx|page|i|min)[^}]*\}", "12", mixed)
            mixed = re.sub(r"\{[^}]*(?:sl|slot|time)[^}]*\}", "15:30", mixed)
            mixed = re.sub(r"\{[^}]*(?:date|d_str)[^}]*\}", "25.12.2026", mixed)
            mixed = re.sub(r"\{[^}]+\}", "pickup", mixed)
            candidates.append(mixed)

            if not any(any(p.search(c) for p in compiled) for c in candidates):
                unmatched_all.append((fname, cb))

    assert not unmatched_all, f"ВИЯВЛЕНО МЕРТВІ КНОПКИ БЕЗ ОБРОБНИКА В bot/bot.py: {unmatched_all}"


def test_w2_02_route_sheet_cumulative_km_and_min_strictly_monotonic() -> None:
    """У Маршрутному листі PDF наростаючий кілометраж і час НІКОЛИ не повинні стрибати назад."""
    cases = [
        ("TRAM", "retro", "ВРМ", "пл. Старосінна", "пл. Старосінна", ["Аркадія"]),
        ("TRAM", "retro", "ВРМ", "пл. Старосінна", "пл. Старосінна", ["Парк ім. Тараса Шевченка", "пл. Тираспольська"]),
        ("TRAM", "retro", "ВРМ", "пл. Старосінна", "пл. Старосінна", ["16-а станція Великого Фонтану"]),
        ("TRAM", "retro", "ВРМ", "Херсонський сквер", "Херсонський сквер", ["Хаджибейський лиман"]),
        ("TRAM", "standard", "ТД-1", "пл. Старосінна", "11-а станція Люстдорфської дороги", []),
        ("TRAM", "standard", "ТД-1", "пл. Старосінна", "селище Люстдорф", []),
        ("TRAM", "standard", "ТД-2", "Херсонський сквер", "вул. 28-ї бригади", []),
        ("TROLLEYBUS", "trolleybus", "ТрД", "вул. Інглезі", "Аркадія", []),
        ("TROLLEYBUS", "trolleybus", "ТрД", "вул. Інглезі", "вул. Приморська", []),
        ("TROLLEYBUS", "trolleybus", "ТрД", "Суперфосфатний завод", "Залізничний вокзал", []),
    ]
    violations = []
    for vt, wt, dep, p, d, via in cases:
        out = calculate_tram_rental_trip(
            RentalCalculationInput(
                transport_type=vt,
                wagon_type=wt,
                depot_base=dep,
                pickup_stop=p,
                dropoff_stop=d,
                via_loops=via,
                departure_time="12:00",
            )
        )
        for ph in (out.phase_1_dispatch, out.phase_2_rental, out.phase_3_return):
            prev_km, prev_min = -1.0, -1
            for st in ph.detailed_stops:
                if st.cumulative_km < prev_km or st.cumulative_minutes < prev_min:
                    violations.append(
                        f"{vt} {p}->{d} P{ph.phase_number} stop#{st.seq} {st.stop_name}: "
                        f"km {prev_km}->{st.cumulative_km}, min {prev_min}->{st.cumulative_minutes}"
                    )
                prev_km, prev_min = st.cumulative_km, st.cumulative_minutes
            if ph.detailed_stops:
                assert ph.detailed_stops[-1].cumulative_km == ph.distance_km
                assert ph.detailed_stops[-1].cumulative_minutes == ph.motion_minutes
    assert not violations, f"БАГ СТРИБКА ЧАСУ/КМ НАЗАД У МАРШРУТНОМУ ЛИСТІ PDF: {violations}"


@pytest.mark.asyncio
async def test_w2_03_fix_field_entry_point_and_receive_block_signed_or_cancelled_orders() -> None:
    """Прямий клік по rental_fix_field:<id>:name або ввід тексту не повинен обходити блокування підписаного договору."""
    import handlers.rental_client_handlers as ch

    test_db = await _make_isolated_db()
    orig_db = ch.db
    ch.db = test_db
    try:
        uid = 555666
        order = await test_db.create_rental_order(
            {
                "user_id": uid,
                "user_full_name": "Коваленко Іван Петрович",
                "user_phone": "+380671234589",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "25.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 5422.43,
                "legal_approved_by": "Юрист КП ОМЕТ",
                "status": "legal_approved",
            }
        )
        ctx = _make_mock_context()
        state_select = await ch.rental_select_fix_field(
            _make_update(user_id=uid, chat_id=uid, callback_data=f"rental_fix_field:{order.id}:name"),
            ctx,
        )
        assert state_select != States.RENTAL_EDIT_REQUISITES, (
            "БАГ ОБХОДУ: rental_select_fix_field (entry point у bot.py) пустив редагувати підписаний Директором договір!"
        )

        # Імітуємо гонку: користувач відкрив поле до підписання, а надіслав текст ПІСЛЯ підписання Директором
        ctx.user_data["rental_fix_target"] = {"order_id": order.id, "field": "name"}
        await ch.rental_receive_fixed_requisite(
            _make_update(user_id=uid, chat_id=uid, message_text="Петренко Сергій Іванович"),
            ctx,
        )
        fresh = await test_db.get_rental_order(order.id)
        assert fresh.user_full_name == "Коваленко Іван Петрович", (
            "БАГ ГОНКИ: rental_receive_fixed_requisite перезаписав ПІБ у вже підписаному Директором договорі!"
        )
    finally:
        ch.db = orig_db


@pytest.mark.asyncio
async def test_w2_04_ampersand_in_company_name_escaped_in_all_html_cards() -> None:
    """Символ '&' у назві компанії ('ТОВ «Одеса & Море»') має бути екранований як '&amp;' у всіх HTML-картках."""
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig_ch_db, orig_sh_db = ch.db, sh.db
    ch.db = test_db
    sh.db = test_db
    try:
        order = await test_db.create_rental_order(
            {
                "user_id": VALENTIN_ADMIN_ID,
                "user_full_name": "ТОВ «Одеса & Море»",
                "company_name": "ТОВ «Одеса & Море»",
                "customer_type": "legal_entity",
                "user_tax_id": "03328497",
                "user_phone": "+380671112233",
                "user_address": "м. Одеса, вул. Дерибасівська, 10 & офіс 2",
                "signer_name": "Директор Петров О.О.",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "25.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 5422.43,
                "status": "awaiting_signature",
            }
        )
        cards = {
            "vuptap": await sh.format_vuptap_summary_card_text(order),
            "legal": await sh.format_legal_card_text(order),
            "accounting": await sh.format_accounting_card_text(order),
            "depot": await sh.format_depot_card_text(order),
        }
        unescaped = [k for k, txt in cards.items() if "Одеса & Море" in txt]
        assert not unescaped, f"БАГ HTML-ЕКРАНУВАННЯ '&' у службових картках: {unescaped}"
    finally:
        ch.db = orig_ch_db
        sh.db = orig_sh_db


@pytest.mark.asyncio
async def test_w2_05_upload_and_resend_blocked_on_cancelled_or_expired_orders() -> None:
    """Клієнт не може завантажувати файли або отримувати PDF по скасованій або простроченій заявці."""
    import handlers.rental_client_handlers as ch
    import handlers.rental_staff_handlers as sh

    test_db = await _make_isolated_db()
    orig_ch_db, orig_sh_db = ch.db, sh.db
    ch.db = test_db
    sh.db = test_db
    try:
        uid = 777888
        for dead_status in ("cancelled", "expired_36h"):
            order = await test_db.create_rental_order(
                {
                    "user_id": uid,
                    "user_full_name": "Іваненко Олена Сергіївна",
                    "user_phone": "+380671112233",
                    "pickup_stop": "пл. Старосінна",
                    "dropoff_stop": "Аркадія",
                    "rental_date": "25.12.2026",
                    "rental_time_slot": "14:00",
                    "total_price_uah": 5422.43,
                    "status": dead_status,
                }
            )
            ctx = _make_mock_context()
            st_upload = await ch.rental_start_upload_document(
                _make_update(user_id=uid, chat_id=uid, callback_data=f"rental_upload_signed:{order.id}"),
                ctx,
            )
            assert st_upload != States.RENTAL_UPLOAD_SIGNED_DOC, (
                f"БАГ: Дозволено завантажувати договір по {dead_status} заявці!"
            )

            await ch.rental_handle_resend_docs(
                _make_update(user_id=uid, chat_id=uid, callback_data=f"rental_resend_docs:{order.id}"),
                ctx,
            )
            assert ctx.bot.send_document.call_count == 0, (
                f"БАГ: Повторно надіслано PDF-документи по {dead_status} заявці!"
            )
    finally:
        ch.db = orig_ch_db
        sh.db = orig_sh_db


@pytest.mark.asyncio
async def test_w2_06_client_cannot_forge_unproposed_slot_and_variant_b_full_flow() -> None:
    """Варіант Б Депо (прев'ю -> підтвердження -> клієнт обирає слот): захист від підміни слота 03:00."""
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
    try:
        ctx = _make_mock_context()
        order = await test_db.create_rental_order(
            {
                "user_id": 999111,
                "user_full_name": "Іваненко Олена Сергіївна",
                "user_phone": "+380671112233",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "пл. Старосінна",
                "via_loops": ["Аркадія"],
                "wagon_type": "Ретро-трамвай МТВ-82",
                "depot_code": "ВРМ",
                "rental_date": "25.12.2026",
                "rental_time_slot": "10:00",
                "total_duration_min": 113,
                "total_price_uah": 8169.79,
                "status": "pending_depot_time",
            }
        )
        # 1. Депо натискає 'Запропонувати інший час' і вводить '11:00, 15:30'
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_alt:{order.id}", thread_id=15),
            ctx,
        )
        await sh.handle_staff_group_text_input(
            _make_update(chat_id=-1004341305179, message_text="11:00, 15:30", thread_id=15),
            ctx,
        )
        # Поки прев'ю не підтверджено, статус ще pending_depot_time!
        assert (await test_db.get_rental_order(order.id)).status == "pending_depot_time"

        # 2. Депо підтверджує відправку слотів клієнту
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:confirm_propose_times:{order.id}", thread_id=15),
            ctx,
        )
        assert (await test_db.get_rental_order(order.id)).status == "awaiting_slot_choice"

        # 3. Клієнт намагається підмінити callback і обрати '03:00', якого Депо НЕ пропонувало
        await ch.handle_client_pick_order_slot(
            _make_update(user_id=999111, chat_id=999111, callback_data=f"rental_pick_order_slot:{order.id}:03:00"),
            ctx,
        )
        assert (await test_db.get_rental_order(order.id)).status == "awaiting_slot_choice", (
            "БАГ: Клієнт зміг підмінити callback і зафіксувати час 03:00, якого Депо не пропонувало!"
        )

        # 4. Клієнт обирає легітимний слот 15:30
        await ch.handle_client_pick_order_slot(
            _make_update(user_id=999111, chat_id=999111, callback_data=f"rental_pick_order_slot:{order.id}:15:30"),
            ctx,
        )
        after_pick = await test_db.get_rental_order(order.id)
        assert after_pick.status == "awaiting_signature"
        assert after_pick.rental_time_slot == "15:30"
    finally:
        sh.db, ch.db, sh._load_runtime_staff_config = orig


@pytest.mark.asyncio
async def test_w2_07_reverse_order_lifecycle_and_cancelled_staff_guards() -> None:
    """
    Повний E2E цикл у зворотному порядку:
    1) Оплата Бухгалтерією ДО підпису Директора -> payment_confirmed_awaiting_legal (Депо ще заблоковане)
    2) Підпис Директора Юрвідділом -> paid_confirmed + активація Депо -> призначення борта 914 -> Посадковий талон + Правила ПБ
    3) Натискання штабних кнопок на скасованій заявці (cancelled) має блокуватися.
    """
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
    try:
        ctx = _make_mock_context()
        order = await test_db.create_rental_order(
            {
                "user_id": 888222,
                "user_full_name": "Коваленко Сергій Васильович",
                "user_phone": "+380671234567",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "пл. Старосінна",
                "via_loops": ["Аркадія"],
                "wagon_type": "Ретро-трамвай МТВ-82",
                "depot_code": "ВРМ",
                "rental_date": "26.12.2026",
                "rental_time_slot": "14:00",
                "total_duration_min": 113,
                "total_distance_km": 21.2,
                "total_price_uah": 8169.79,
                "status": "pending_depot_time",
            }
        )

        # Етап 1 -> Депо погоджує час (двокрокове підтвердження Wave-3)
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_ok:{order.id}", thread_id=15),
            ctx,
        )
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_time_ok:{order.id}", thread_id=15),
            ctx,
        )
        assert (await test_db.get_rental_order(order.id)).status == "awaiting_signature"

        # Етап 3Б (спочатку оплата): Бухгалтерія підтверджує оплату ДО підпису Директора
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:confirm_acc_ok:{order.id}", thread_id=14),
            ctx,
        )
        o_paid_first = await test_db.get_rental_order(order.id)
        assert o_paid_first.status == "payment_confirmed_awaiting_legal"
        # Депо все ще заблоковане!
        kb_depot_locked = sh.build_depot_order_keyboard(o_paid_first)
        cbs_locked = [b.callback_data for row in kb_depot_locked.inline_keyboard for b in row]
        assert f"rental_staff:depot_assign:{order.id}" not in cbs_locked

        # Етап 3А (тепер підпис Директора): Юрвідділ завантажує PDF і підтверджує відправку
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:legal_upload_dir:{order.id}", thread_id=13),
            ctx,
        )
        doc_mock = SimpleNamespace(file_id="dir_pdf_file_1", file_name="Contract_Signed_Director.pdf")
        await sh.handle_staff_group_text_input(
            _make_update(chat_id=-1004341305179, document=doc_mock, thread_id=13),
            ctx,
        )
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:confirm_dir_doc:{order.id}", thread_id=13),
            ctx,
        )
        o_activated = await test_db.get_rental_order(order.id)
        assert o_activated.status == "paid_confirmed"
        kb_depot_open = sh.build_depot_order_keyboard(o_activated)
        cbs_open = [b.callback_data for row in kb_depot_open.inline_keyboard for b in row]
        assert f"rental_staff:depot_assign:{order.id}" in cbs_open

        # Етап 4: Депо призначає борт 914 та водія (з прев'ю підтвердженням Wave-3)
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:depot_assign:{order.id}", thread_id=15),
            ctx,
        )
        await sh.handle_staff_group_text_input(
            _make_update(chat_id=-1004341305179, message_text="914, Петренко Олег Іванович, +380501112233", thread_id=15),
            ctx,
        )
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:confirm_depot_assign:{order.id}", thread_id=15),
            ctx,
        )
        o_assigned = await test_db.get_rental_order(order.id)
        assert o_assigned.status == "vehicle_assigned"
        assert o_assigned.assigned_board_number == "914"

        # Перевірка блокування штабних кнопок на скасованій заявці
        dead_order = await test_db.create_rental_order(
            {
                "user_id": 888333,
                "user_full_name": "Скасований Клієнт",
                "user_phone": "+380671234567",
                "pickup_stop": "пл. Старосінна",
                "dropoff_stop": "Аркадія",
                "rental_date": "27.12.2026",
                "rental_time_slot": "14:00",
                "total_price_uah": 4337.94,
                "status": "cancelled",
            }
        )
        await sh.handle_rental_staff_callback(
            _make_update(chat_id=-1004341305179, callback_data=f"rental_staff:confirm_acc_ok:{dead_order.id}", thread_id=14),
            ctx,
        )
        dead_after = await test_db.get_rental_order(dead_order.id)
        assert dead_after.status == "cancelled", (
            f"БАГ: Бухгалтерія підтвердила оплату на СКАСОВАНІЙ заявці -> {dead_after.status}!"
        )
    finally:
        sh.db, ch.db, sh._load_runtime_staff_config = orig
