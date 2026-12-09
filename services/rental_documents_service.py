"""
Сервіс генерації договорів оренди (№ У-У/2026/XXXX), рахунків IBAN (з ПДВ 20%),
електронних посадкових талонів та фінансового розрахунку оренди електротранспорту.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import smtplib
import tempfile
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional

import qrcode
import docx
from docx.shared import Pt, Cm, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn, nsdecls
from fpdf import FPDF
from fpdf.enums import Align, XPos, YPos
from fpdf.fonts import FontFace
from pydantic import BaseModel, Field

from config.settings import (
    RENTAL_BANK_MFO,
    RENTAL_BANK_MFO_SECONDARY,
    RENTAL_BANK_NAME,
    RENTAL_BANK_NAME_SECONDARY,
    RENTAL_COMPANY_PHONE,
    RENTAL_DIRECTOR_FULL_NAME,
    RENTAL_DIRECTOR_NAME,
    RENTAL_EDRPOU,
    RENTAL_EXTRA_DECORATION_UAH,
    RENTAL_EXTRA_GUIDE_UAH,
    RENTAL_EXTRA_MUSIC_UAH,
    RENTAL_IBAN_ACCOUNT,
    RENTAL_IBAN_ACCOUNT_SECONDARY,
    RENTAL_IBAN_BANK_NAME,
    RENTAL_IBAN_COMPANY_ADDRESS,
    RENTAL_IBAN_COMPANY_NAME,
    RENTAL_IBAN_DIRECTOR_NAME,
    RENTAL_IBAN_DIRECTOR_TITLE,
    RENTAL_IBAN_EDRPOU,
    RENTAL_MIN_ORDER_MINUTES,
    RENTAL_TARIFF_RETRO_HOUR_UAH,
    RENTAL_TARIFF_RETRO_TRAM_KM,
    RENTAL_TARIFF_STANDARD_TRAM_KM,
    RENTAL_TARIFF_TROLLEYBUS_KM,
    RENTAL_TARIFF_WAIT_MINUTE,
    RENTAL_VAT_CERTIFICATE,
    RENTAL_VAT_IPN,
    SMTP_LEGAL_EMAIL,
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_SERVER,
    SMTP_USER,
)
from utils.logger import logger

_ROOT_DIR = Path(__file__).resolve().parent.parent
FONT_PATH = str(
    (_ROOT_DIR / "assets" / "fonts" / "DejaVuSans.ttf")
    if (_ROOT_DIR / "assets" / "fonts" / "DejaVuSans.ttf").exists()
    else (_ROOT_DIR / "DejaVuSans.ttf")
)
BOLD_FONT_PATH = str(
    (_ROOT_DIR / "assets" / "fonts" / "DejaVuSans-Bold.ttf")
    if (_ROOT_DIR / "assets" / "fonts" / "DejaVuSans-Bold.ttf").exists()
    else Path(FONT_PATH)
)
TNR_FONT_PATH = str(
    (_ROOT_DIR / "assets" / "fonts" / "TimesNewRoman.ttf")
    if (_ROOT_DIR / "assets" / "fonts" / "TimesNewRoman.ttf").exists()
    else FONT_PATH
)
TNR_BOLD_FONT_PATH = str(
    (_ROOT_DIR / "assets" / "fonts" / "TimesNewRoman-Bold.ttf")
    if (_ROOT_DIR / "assets" / "fonts" / "TimesNewRoman-Bold.ttf").exists()
    else BOLD_FONT_PATH
)
DEFAULT_DOC_DIR = Path(tempfile.gettempdir()) / "transport_bot_rentals"


def format_money_ua(val: float) -> str:
    """Форматує суму з розділенням тисяч пробілом: 10 627.95."""
    return f"{float(val or 0.0):,.2f}".replace(",", " ")


def compute_vat_breakdown(total_price_uah: float) -> tuple[float, float]:
    """Єдина канонічна формула виділення ПДВ 20%: повертає (without_vat, vat_20)."""
    total = round(float(total_price_uah or 0.0), 2)
    without_vat = round(total / 1.20, 2)
    vat_20 = round(total - without_vat, 2)
    return without_vat, vat_20


def sanitize_safe_filename(raw_name: Optional[str], max_len: int = 80) -> str:
    """Безпечно очищує ім'я файлу від шляхів, лапок і керуючих символів."""
    base = Path(str(raw_name or "document")).name
    base = re.sub(r"[\r\n\t\"'\\/;<>:|?*]+", "_", base)
    base = re.sub(r"[^0-9A-Za-zА-Яа-яІіЇїЄєҐґ._\-]+", "_", base).strip("._ ")
    if not base:
        base = "document"
    if len(base) > max_len:
        stem, dot, ext = base.rpartition(".")
        if dot and len(ext) <= 10:
            base = f"{stem[: max_len - len(ext) - 1]}.{ext}"
        else:
            base = base[:max_len]
    return base


def _strip_leading_emoji(text: str) -> str:
    """Прибирає декоративні емодзі на початку назви послуги для офіційних юридичних документів."""
    cleaned = re.sub(r"^[^\wА-Яа-яІіЇїЄєҐґ]+", "", str(text or "")).strip()
    return cleaned or str(text or "").strip()


def resolve_extra_services_items(order_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Повертає дедуплікований список обраних додаткових послуг з order_data."""
    raw_keys: List[str] = []
    if order_data.get("extra_services"):
        src = order_data.get("extra_services")
        if isinstance(src, (list, tuple)):
            raw_keys = [str(x).strip() for x in src if str(x).strip()]
    elif order_data.get("extra_services_json"):
        raw_json = order_data.get("extra_services_json")
        if isinstance(raw_json, str):
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, list):
                    raw_keys = [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                raw_keys = []
        elif isinstance(raw_json, (list, tuple)):
            raw_keys = [str(x).strip() for x in raw_json if str(x).strip()]

    items: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for raw_k in raw_keys:
        if raw_k in seen:
            continue
        svc = RENTAL_EXTRA_SERVICES.get(raw_k)
        if svc:
            seen.add(raw_k)
            items.append({
                "key": raw_k,
                "title": str(svc["title"]),
                "plain_title": _strip_leading_emoji(str(svc["title"])),
                "price_uah": float(svc["price_uah"]),
            })
        else:
            # Спроба зіставити за назвою
            for k_cat, svc_cat in RENTAL_EXTRA_SERVICES.items():
                if k_cat not in seen and (_strip_leading_emoji(raw_k).lower() == _strip_leading_emoji(svc_cat["title"]).lower()):
                    seen.add(k_cat)
                    items.append({
                        "key": k_cat,
                        "title": str(svc_cat["title"]),
                        "plain_title": _strip_leading_emoji(str(svc_cat["title"])),
                        "price_uah": float(svc_cat["price_uah"]),
                    })
                    break
    return items


def format_wagon_contract_label(wagon_type_raw: Optional[str]) -> str:
    """Формує коректну юридичну назву рухомого складу для Договору та Рахунку."""
    raw = str(wagon_type_raw or "").strip()
    low = raw.lower()
    if "914" in low or "відкритий" in low:
        return "трамвай «Ретро» (відкритий вагон №914)"
    if not raw or "мтв" in low or "ретро" in low or low in ("retro", "retro_mtv"):
        return "трамвай «Ретро» (МТВ-82)"
    clean_raw = _strip_leading_emoji(raw)
    return f"трамвайний вагон ({clean_raw})"


def format_director_genitive(full_name: str) -> str:
    """Повертає родовий відмінок ПІБ директора КП «ОМЕТ» для преамбули договору."""
    cleaned = str(full_name or "").strip()
    if cleaned == "Литовчук Микола Володимирович":
        return "Литовчука Миколи Володимировича"
    return cleaned


# ================= КАТАЛОГ РУХОМОГО СКЛАДУ, ПОПУЛЯРНИХ МАРШРУТІВ ТА ПОСЛУГ =================

# Наразі оренду відкрито виключно для історичних ретро-вагонів КП «ОМЕТ» (депо ВРМ)
RENTAL_WAGON_CATALOG: Dict[str, Dict[str, Any]] = {
    "retro_mtv": {
        "key": "retro_mtv",
        "title": "🚋 Ретро-трамвай МТВ-82 (закритий салон)",
        "short_title": "Ретро-трамвай МТВ-82",
        "transport_type": "TRAM",
        "engine_wagon_type": "retro",
        "default_depot": "ВРМ",
        "capacity_seats": 40,
        "hour_tariff_uah": RENTAL_TARIFF_RETRO_HOUR_UAH,
        "km_tariff": RENTAL_TARIFF_RETRO_TRAM_KM,
        "is_open": False,
        "description": "Історичний екскурсійний закритий трамвай МТВ-82 для свят, фотосесій та прогулянок Одесою.",
    },
    "retro_914": {
        "key": "retro_914",
        "title": "☀️ Відкритий ретро-вагон №914 (літній)",
        "short_title": "Відкритий ретро-вагон №914",
        "transport_type": "TRAM",
        "engine_wagon_type": "retro",
        "default_depot": "ВРМ",
        "capacity_seats": 40,
        "hour_tariff_uah": RENTAL_TARIFF_RETRO_HOUR_UAH,
        "km_tariff": RENTAL_TARIFF_RETRO_TRAM_KM,
        "is_open": True,
        "description": "Автентичний відкритий літній трамвайний вагон №914. Не має бокового засклення та опалення (рекомендується для теплої пори року).",
    },
}

RENTAL_EXTRA_SERVICES: Dict[str, Dict[str, Any]] = {
    "decoration": {
        "key": "decoration",
        "title": "🎈 Святкове прикрашання салону",
        "price_uah": RENTAL_EXTRA_DECORATION_UAH,
    },
    "music": {
        "key": "music",
        "title": "🔊 Музичний супровід (аудіосистема)",
        "price_uah": RENTAL_EXTRA_MUSIC_UAH,
    },
    "guide": {
        "key": "guide",
        "title": "🎙️ Професійний екскурсовод Музею КП ОМЕТ",
        "price_uah": RENTAL_EXTRA_GUIDE_UAH,
    },
}

# Популярні ретро-маршрути за розворотними кільцями
RENTAL_POPULAR_PRESETS: Dict[str, Dict[str, Any]] = {
    "tram_arcadia": {
        "key": "tram_arcadia",
        "transport_type": "TRAM",
        "title": "🌊 Курортна Аркадія (Старосінна -> Аркадія -> Старосінна)",
        "pickup_stop": "пл. Старосінна",
        "via_loops": ["Аркадія"],
        "dropoff_stop": "пл. Старосінна",
        "recommended_wait_min": 10,
    },
    "tram_park_shevchenka": {
        "key": "tram_park_shevchenka",
        "transport_type": "TRAM",
        "title": "🌳 Стара Одеса та Парк Шевченка (Старосінна -> Парк Шевченка -> Тираспольська -> Старосінна)",
        "pickup_stop": "пл. Старосінна",
        "via_loops": ["Парк ім. Тараса Шевченка", "пл. Тираспольська"],
        "dropoff_stop": "пл. Старосінна",
        "recommended_wait_min": 10,
    },
    "tram_fontan": {
        "key": "tram_fontan",
        "transport_type": "TRAM",
        "title": "🌅 Великий Фонтан (Старосінна -> 16-а ст. В. Фонтану -> Старосінна)",
        "pickup_stop": "пл. Старосінна",
        "via_loops": ["16-а ст. Великого Фонтану"],
        "dropoff_stop": "пл. Старосінна",
        "recommended_wait_min": 10,
    },
    "tram_khadzhybei": {
        "key": "tram_khadzhybei",
        "transport_type": "TRAM",
        "title": "🌾 Очеретяний маршрут (Херсонський сквер -> Хаджибейський лиман -> Херсонський сквер)",
        "pickup_stop": "Херсонський сквер",
        "via_loops": ["Хаджибейський лиман"],
        "dropoff_stop": "Херсонський сквер",
        "recommended_wait_min": 10,
    },
}


# ================= PYDANTIC СХЕМИ ФІНАНСОВОГО РОЗРАХУНКУ (RORO) =================

class RentalPriceInput(BaseModel):
    wagon_key: str = Field(default="retro_mtv")
    total_billable_km: float = Field(default=0.0, ge=0.0)
    total_duration_minutes: int = Field(default=0, ge=0)
    wait_minutes: int = Field(ge=0, default=0)
    extra_service_keys: List[str] = Field(default_factory=list)


class RentalPriceBreakdown(BaseModel):
    wagon_key: str
    wagon_title: str
    actual_minutes: int
    billable_minutes: int
    hourly_rate_uah: float
    minute_rate_uah: float
    time_price_uah: float
    extras_price_uah: float
    without_vat_uah: float
    vat_20_uah: float
    total_price_uah: float
    is_minimum_applied: bool
    selected_extras_titles: List[str]
    km_tariff_uah: float = 0.0
    wait_tariff_per_min_uah: float = 0.0
    km_price_uah: float = 0.0
    wait_price_uah: float = 0.0


def calculate_rental_price_breakdown(payload: RentalPriceInput) -> RentalPriceBreakdown:
    """
    Розраховує повну вартість оренди трамвайного вагона РЕТРО згідно з офіційною
    калькуляцією КП «Одесміськелектротранс» (затверджено 01.01.2026 р.):
    - Базовий погодинний тариф з ПДВ 20%: 4 337,94 грн/год (72,30 грн/хв);
    - Фактичний час Wialon: Фаза 1 (подача з ВРМ) + Фаза 2 (маршрут і стоянка) + Фаза 3 (заїзд у ВРМ);
    - Правило мінімального замовлення: не менше 1 години (60 хвилин);
    - Обов'язкове виділення ПДВ 20% у підсумковій вартості.
    """
    wagon_info = RENTAL_WAGON_CATALOG.get(payload.wagon_key) or RENTAL_WAGON_CATALOG["retro_mtv"]
    actual_minutes = int(payload.total_duration_minutes)
    billable_minutes = max(RENTAL_MIN_ORDER_MINUTES, actual_minutes)

    hourly_rate = float(RENTAL_TARIFF_RETRO_HOUR_UAH)
    minute_rate = round(hourly_rate / 60.0, 4)
    time_price = round(billable_minutes * (hourly_rate / 60.0), 2)

    extras_price = 0.0
    extras_titles: List[str] = []
    seen_extra_keys: set[str] = set()
    for key in payload.extra_service_keys:
        if key in seen_extra_keys:
            continue
        svc = RENTAL_EXTRA_SERVICES.get(key)
        if svc:
            seen_extra_keys.add(key)
            extras_price += float(svc["price_uah"])
            extras_titles.append(str(svc["title"]))

    extras_price = round(extras_price, 2)
    total_price = round(time_price + extras_price, 2)
    without_vat, vat_20 = compute_vat_breakdown(total_price)

    return RentalPriceBreakdown(
        wagon_key=wagon_info["key"],
        wagon_title=wagon_info["short_title"],
        actual_minutes=actual_minutes,
        billable_minutes=billable_minutes,
        hourly_rate_uah=hourly_rate,
        minute_rate_uah=round(minute_rate, 2),
        time_price_uah=time_price,
        extras_price_uah=extras_price,
        without_vat_uah=without_vat,
        vat_20_uah=vat_20,
        total_price_uah=total_price,
        is_minimum_applied=(actual_minutes < RENTAL_MIN_ORDER_MINUTES),
        selected_extras_titles=extras_titles,
        km_tariff_uah=float(wagon_info.get("km_tariff", 0.0)),
        wait_tariff_per_min_uah=0.0,
        km_price_uah=time_price,
        wait_price_uah=0.0,
    )


# ================= ГЕНЕРАЦІЯ ПРИЗНАЧЕННЯ ПЛАТЕЖУ ТА РАХУНКУ IBAN (З ПДВ 20%) =================

def build_nbu_iban_payment_purpose(
    contract_number: str,
    contract_date: str,
    wagon_type: Optional[str] = None,
) -> str:
    """Формує суворий формат призначення платежу IBAN за стандартом НБУ з єдиним номером договору та ПДВ 20%."""
    official_num = format_official_contract_number(contract_number)
    w_raw = str(wagon_type or "").strip()
    w_low = w_raw.lower()
    if not w_raw or "ретро" in w_low or "мтв" in w_low or "914" in w_low or w_low in ("retro", "retro_mtv", "retro_914"):
        wagon_part = "трамвайного вагона РЕТРО"
    else:
        wagon_part = f"трамвайного вагона ({_strip_leading_emoji(w_raw)})"
    return (
        f"*;101;Оплата за оренду {wagon_part} згідно з Договором "
        f"№{official_num} від {contract_date};у т.ч. ПДВ 20%*"
    )


def build_nbu_iban_qr_payload(
    contract_number: str,
    contract_date: str,
    amount_uah: float,
) -> str:
    """
    Формує офіційний рядок QR-коду за стандартом НБУ (Постанова Правління № 68,
    правила UCT версії 002) для миттєвої безготівкової оплати за реквізитами IBAN
    через мобільні застосунки українських банків (Приват24, monobank, Ощад 24/7 тощо).
    """
    purpose = build_nbu_iban_payment_purpose(contract_number, contract_date)
    # Згідно з рекомендаціями НБУ та банківськими стандартами лапки мають бути класичними ASCII або відсутніми
    company_name = RENTAL_IBAN_COMPANY_NAME.replace("«", '"').replace("»", '"').strip()
    lines = [
        "BCD",
        "002",
        "1",
        "UCT",
        company_name,
        RENTAL_IBAN_ACCOUNT.strip(),
        f"UAH{amount_uah:.2f}",
        RENTAL_IBAN_EDRPOU.strip(),
        "",
        purpose.strip(),
    ]
    return "\n".join(lines)


def _create_qr_png(payload_text: str, out_png_path: str) -> str:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(payload_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    img.save(out_png_path)
    return out_png_path


def generate_rental_iban_invoice_pdf(
    order_data: Dict[str, Any],
    target_dir: Optional[str] = None,
) -> str:
    """
    Генерує офіційний Рахунок-фактуру на безготівкову оплату за реквізитами IBAN
    (без QR-коду, з автопереносом таблиці fpdf2 та єдиним номером договору).
    """
    if not os.path.exists(FONT_PATH):
        raise FileNotFoundError(f"Шрифт DejaVuSans.ttf не знайдено: {FONT_PATH}")

    out_dir = Path(target_dir) if target_dir else DEFAULT_DOC_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_contract_number = str(order_data.get("contract_number") or "2026-0001-О")
    official_contract_number = format_official_contract_number(raw_contract_number)
    safe_num = sanitize_safe_filename(official_contract_number.replace("/", "_").replace(" ", "_"))
    pdf_path = str(out_dir / f"IBAN_Invoice_{safe_num}.pdf")

    created_date = str(order_data.get("contract_date") or datetime.datetime.now().strftime("%d.%m.%Y"))
    total_price = float(order_data.get("total_price_uah") or 0.0)
    wagon_title_raw = str(order_data.get("wagon_type") or "")
    depot_base = str(order_data.get("depot_base") or "ВРМ").strip() or "ВРМ"
    purpose = build_nbu_iban_payment_purpose(official_contract_number, created_date, wagon_type=wagon_title_raw)

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_left_margin(10)
    pdf.set_right_margin(10)
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()
    pdf.add_font("DejaVu", "", FONT_PATH)
    pdf.add_font("DejaVu", "B", BOLD_FONT_PATH)

    # Заголовок
    pdf.set_font("DejaVu", "B", 13)
    pdf.cell(0, 7, RENTAL_IBAN_COMPANY_NAME, new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.set_font("DejaVu", "B", 11)
    pdf.cell(
        0,
        6,
        f"РАХУНОК-ФАКТУРА № Р-{official_contract_number} від {created_date} р.",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
        align="C",
    )
    pdf.set_font("DejaVu", "", 8.5)
    pdf.cell(
        0,
        5,
        "Офіційна безготівкова оплата на розрахунковий рахунок IBAN (з урахуванням ПДВ 20%)",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
        align="C",
    )
    pdf.ln(3)

    # 1. Блок банківських реквізитів Отримувача (на всю ширину 190 мм, адаптивна висота)
    top_y = pdf.get_y()
    pdf.set_xy(13, top_y + 2)
    pdf.set_font("DejaVu", "B", 9.5)
    pdf.cell(184, 5, "РЕКВІЗИТИ ОТРИМУВАЧА (ВИКОНАВЦЯ):", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(13)
    pdf.set_font("DejaVu", "", 8.5)
    pdf.cell(184, 5, f"Отримувач: {RENTAL_IBAN_COMPANY_NAME} | Код ЄДРПОУ: {RENTAL_IBAN_EDRPOU}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(13)
    pdf.set_font("DejaVu", "B", 9.5)
    pdf.cell(184, 5, f"Розрахунковий рахунок IBAN: {RENTAL_IBAN_ACCOUNT}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(13)
    pdf.set_font("DejaVu", "", 8.5)
    pdf.cell(184, 5, f"Обслуговуючий банк: {RENTAL_IBAN_BANK_NAME} | МФО: {RENTAL_BANK_MFO}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(13)
    pdf.cell(184, 5, f"Юридична адреса: {RENTAL_IBAN_COMPANY_ADDRESS}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    cust_type = str(order_data.get("customer_type") or "individual").lower()
    full_name = str(order_data.get("company_name") or order_data.get("user_full_name") or "Замовник").strip()
    if cust_type in ("fop", "фоп"):
        full_name = re.sub(r"^(?:фоп|фізична\s+особа-підприємець)\s+", "", str(order_data.get("user_full_name") or full_name).strip(), flags=re.IGNORECASE).strip()
    elif cust_type not in ("legal_entity", "legal", "company", "юридична особа", "юрособа"):
        full_name = str(order_data.get("user_full_name") or "Замовник").strip()

    tax_id = str(order_data.get("user_tax_id") or "").strip()
    phone = str(order_data.get("user_phone") or "").strip()
    addr = str(order_data.get("user_address") or "").strip()

    if cust_type in ("legal_entity", "legal", "company", "юридична особа", "юрособа"):
        payer_label = f"Платник (Юридична особа): {full_name} | ЄДРПОУ: {tax_id} | Тел.: {phone}"
    elif cust_type in ("fop", "фоп"):
        payer_label = f"Платник (ФОП): {full_name} | РНОКПП: {tax_id} | Тел.: {phone}"
    else:
        tax_str = f" | РНОКПП: {tax_id}" if tax_id and tax_id != "—" else ""
        payer_label = f"Платник (Фізична особа): {full_name} | Тел.: {phone}{tax_str}"

    pdf.set_x(13)
    pdf.set_font("DejaVu", "B", 8.5)
    pdf.multi_cell(184, 4.5, payer_label, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    if addr and addr != "заповнюється при підписанні":
        pdf.set_x(13)
        pdf.set_font("DejaVu", "", 8)
        clean_addr_line = re.sub(r"\s*\n+\s*", "; ", addr)
        pdf.multi_cell(184, 4.2, f"Адреса / реквізити: {clean_addr_line}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    block_end_y = max(top_y + 48, pdf.get_y() + 2)
    pdf.set_draw_color(80, 80, 80)
    pdf.rect(10, top_y, 190, block_end_y - top_y, "D")

    # 2. Призначення платежу (обов'язковий блок адаптивної висоти)
    box_y = block_end_y + 3
    pdf.set_xy(13, box_y + 2)
    pdf.set_font("DejaVu", "B", 8.5)
    pdf.cell(184, 4.5, "ОБОВ'ЯЗКОВЕ ПРИЗНАЧЕННЯ ПЛАТЕЖУ ПРИ ОПЛАТІ:", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(13)
    pdf.set_font("DejaVu", "B", 7.8)
    pdf.multi_cell(184, 4.2, purpose, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    box_end_y = max(box_y + 18, pdf.get_y() + 2)
    pdf.set_draw_color(80, 80, 80)
    pdf.rect(10, box_y, 190, box_end_y - box_y, "D")
    pdf.set_y(box_end_y + 3)

    # 3. Таблиця послуг через fpdf2 pdf.table() (автоперенос, жодних перекриттів)
    total_minutes = int(order_data.get("total_duration_min") or 0)
    billable_minutes = max(RENTAL_MIN_ORDER_MINUTES, total_minutes)
    extras_items = resolve_extra_services_items(order_data)
    extras_price = float(order_data.get("extras_price_uah") or 0.0)
    if extras_price <= 0 and extras_items:
        extras_price = round(sum(it["price_uah"] for it in extras_items), 2)
    time_price = round(float(order_data.get("time_price_uah") or 0.0) or max(0.0, total_price - extras_price), 2)
    without_vat, vat_20 = compute_vat_breakdown(total_price)

    h_part = billable_minutes // 60
    m_part = billable_minutes % 60
    time_qty_label = f"{billable_minutes} хв ({h_part}г {m_part:02d}хв)" if m_part else f"{h_part} год"

    w_low = wagon_title_raw.lower()
    if "914" in w_low or "відкритий" in w_low:
        service_base = f"Оренда відкритого ретро-вагона №914 (подача з {depot_base} + маршрут + заїзд)"
    elif not wagon_title_raw or "мтв" in w_low or "ретро" in w_low or w_low in ("retro", "retro_mtv"):
        service_base = f"Оренда ретро-вагона МТВ-82 (подача з {depot_base} + маршрут + заїзд)"
    else:
        service_base = f"Оренда вагона {_strip_leading_emoji(wagon_title_raw)} (подача з {depot_base} + маршрут + заїзд)"

    if 0 < total_minutes < RENTAL_MIN_ORDER_MINUTES:
        service_base += f" (мін. замовлення 1 год; факт. розрахунок: {total_minutes} хв)"

    header_face = FontFace(emphasis="BOLD", fill_color=(245, 245, 245), size_pt=8.2)
    normal_face = FontFace(size_pt=8.2)
    total_face = FontFace(emphasis="BOLD", fill_color=(240, 240, 240), size_pt=8.8)

    pdf.set_font("DejaVu", "", 8.2)
    pdf.set_draw_color(120, 120, 120)

    with pdf.table(
        col_widths=(10, 86, 30, 32, 32),
        text_align=(Align.C, Align.L, Align.C, Align.C, Align.R),
        headings_style=header_face,
        line_height=5,
        padding=1.5,
    ) as table:
        hdr = table.row()
        hdr.cell("№")
        hdr.cell(f"Найменування послуги згідно з Договором № {official_contract_number}")
        hdr.cell("Кількість")
        hdr.cell("Тариф (з ПДВ)")
        hdr.cell("Сума (грн)")

        # Рядок 1: Орендний час вагона
        r1 = table.row(style=normal_face)
        r1.cell("1")
        r1.cell(service_base)
        r1.cell(time_qty_label)
        r1.cell(f"{format_money_ua(RENTAL_TARIFF_RETRO_HOUR_UAH)}/год")
        r1.cell(format_money_ua(time_price))

        # Додаткові послуги — точний перелік обраних позицій
        row_no = 2
        if extras_items:
            for item in extras_items:
                r_ex = table.row(style=normal_face)
                r_ex.cell(str(row_no))
                r_ex.cell(f"Додаткова послуга: {item['plain_title']}")
                r_ex.cell("1 послуга")
                r_ex.cell(format_money_ua(item["price_uah"]))
                r_ex.cell(format_money_ua(item["price_uah"]))
                row_no += 1
        elif extras_price > 0:
            r_ex = table.row(style=normal_face)
            r_ex.cell(str(row_no))
            r_ex.cell("Додаткові сервісні послуги згідно із замовленням")
            r_ex.cell("1 компл.")
            r_ex.cell(format_money_ua(extras_price))
            r_ex.cell(format_money_ua(extras_price))
            row_no += 1

        # Підсумок з виділенням ПДВ 20%
        r_novat = table.row(style=normal_face)
        r_novat.cell("Разом без ПДВ:", colspan=4, align=Align.R)
        r_novat.cell(f"{format_money_ua(without_vat)} грн", align=Align.R)

        r_vat = table.row(style=normal_face)
        r_vat.cell("ПДВ, 20%:", colspan=4, align=Align.R)
        r_vat.cell(f"{format_money_ua(vat_20)} грн", align=Align.R)

        r_tot = table.row(style=total_face)
        r_tot.cell("ВСЬОГО ДО СПЛАТИ З ПДВ:", colspan=4, align=Align.R)
        r_tot.cell(f"{format_money_ua(total_price)} грн", align=Align.R)

    pdf.ln(5)

    pdf.set_font("DejaVu", "", 8.5)
    pdf.multi_cell(
        0,
        4.5,
        "Примітка: Після здійснення оплати за реквізитами IBAN надішліть квитанцію (PDF або скріншот) у розділі "
        "«Діючі договори та замовлення» офіційного Telegram-бота КП «Одесміськелектротранс». "
        "Бухгалтерія підприємства перевіряє зарахування коштів.",
    )

    pdf.output(pdf_path)
    return pdf_path


# ================= ДОПОМІЖНІ ФОРМАТЕРИ ДОКУМЕНТІВ (ЧИСЛА ПРОПИСОМ, ДАТИ, РЕКВІЗИТИ) =================

UKR_MONTHS_GENITIVE: Dict[int, str] = {
    1: "січня",
    2: "лютого",
    3: "березня",
    4: "квітня",
    5: "травня",
    6: "червня",
    7: "липня",
    8: "серпня",
    9: "вересня",
    10: "жовтня",
    11: "листопада",
    12: "грудня",
}


def format_uah_amount_in_words(amount: float) -> str:
    """
    Перетворює числову суму в гривнях у словесний запис українською мовою.
    Наприклад: 9254.27 -> 'дев’ять тисяч двісті п’ятдесят чотири гривні 27 копійок'.
    """
    amount = round(float(amount), 2)
    hryvnias = int(amount)
    kopecks = int(round((amount - hryvnias) * 100))

    units_m = ["", "один", "два", "три", "чотири", "п’ять", "шість", "сім", "вісім", "дев’ять"]
    units_f = ["", "одна", "дві", "три", "чотири", "п’ять", "шість", "сім", "вісім", "дев’ять"]
    teens = [
        "десять",
        "одинадцять",
        "дванадцять",
        "тринадцять",
        "чотирнадцять",
        "п’ятнадцять",
        "шістнадцять",
        "сімнадцять",
        "вісімнадцять",
        "дев’ятнадцять",
    ]
    tens = [
        "",
        "",
        "двадцять",
        "тридцять",
        "сорок",
        "п’ятдесят",
        "шістдесят",
        "сімдесят",
        "вісімдесят",
        "дев’яносто",
    ]
    hundreds = [
        "",
        "сто",
        "двісті",
        "триста",
        "чотириста",
        "п’ятсот",
        "шістсот",
        "сімсот",
        "вісімсот",
        "дев’ятсот",
    ]

    def parse_triplet(n: int, is_female: bool) -> str:
        words = []
        h = n // 100
        t = (n % 100) // 10
        u = n % 10
        if h > 0:
            words.append(hundreds[h])
        if t == 1:
            words.append(teens[u])
        else:
            if t > 1:
                words.append(tens[t])
            if u > 0:
                words.append(units_f[u] if is_female else units_m[u])
        return " ".join(words)

    def get_noun_form(n: int, f1: str, f2_4: str, f5_0: str) -> str:
        last10 = n % 100
        last1 = n % 10
        if 11 <= last10 <= 14:
            return f5_0
        if last1 == 1:
            return f1
        if 2 <= last1 <= 4:
            return f2_4
        return f5_0

    parts: List[str] = []
    billions = hryvnias // 1_000_000_000
    millions = (hryvnias % 1_000_000_000) // 1_000_000
    thousands = (hryvnias % 1_000_000) // 1000
    rem_hryvnias = hryvnias % 1000

    if billions > 0:
        b_words = parse_triplet(billions, is_female=False)
        b_noun = get_noun_form(billions, "мільярд", "мільярди", "мільярдів")
        parts.append(f"{b_words} {b_noun}")

    if millions > 0:
        m_words = parse_triplet(millions, is_female=False)
        m_noun = get_noun_form(millions, "мільйон", "мільйони", "мільйонів")
        parts.append(f"{m_words} {m_noun}")

    if thousands > 0:
        th_words = parse_triplet(thousands, is_female=True)
        th_noun = get_noun_form(thousands, "тисяча", "тисячі", "тисяч")
        parts.append(f"{th_words} {th_noun}")

    if rem_hryvnias > 0 or hryvnias == 0:
        hr_words = parse_triplet(rem_hryvnias, is_female=True) if rem_hryvnias > 0 else "нуль"
        parts.append(hr_words)

    hr_noun = get_noun_form(hryvnias, "гривня", "гривні", "гривень")
    kop_noun = get_noun_form(kopecks, "копійка", "копійки", "копійок")
    words_str = " ".join(p for p in parts if p).strip()

    return f"{words_str} {hr_noun} {kopecks:02d} {kop_noun}"


def format_contract_date(date_raw: Any) -> str:
    """Форматує дату договору у вигляд: « 31 » жовтня 2026 р."""
    if not date_raw:
        now_dt = datetime.datetime.now()
        month_name = UKR_MONTHS_GENITIVE.get(now_dt.month, "січня")
        return f"« {now_dt.day:02d} » {month_name} {now_dt.year} р."

    raw_str = str(date_raw).strip()
    try:
        if "." in raw_str:
            d, m, y = [int(x) for x in raw_str.split(".")[:3]]
        elif "-" in raw_str:
            y, m, d = [int(x) for x in raw_str.split("-")[:3]]
        else:
            return f"« {raw_str} »"
        month_name = UKR_MONTHS_GENITIVE.get(m, "січня")
        return f"« {d:02d} » {month_name} {y} р."
    except Exception:
        return f"« {raw_str} »"


def format_departure_datetime(rental_date: Any, time_slot: Optional[str]) -> str:
    """Форматує час та дату подачі вагона під посадку: «31» жовтня 2026 року о 16:00."""
    d_str = str(rental_date or "").strip()
    t_str = str(time_slot or "").strip()
    try:
        if "." in d_str:
            d, m, y = [int(x) for x in d_str.split(".")[:3]]
        elif "-" in d_str:
            y, m, d = [int(x) for x in d_str.split("-")[:3]]
        else:
            now_dt = datetime.datetime.now()
            d, m, y = now_dt.day, now_dt.month, now_dt.year
        month_name = UKR_MONTHS_GENITIVE.get(m, "жовтня")
        date_part = f"«{d}» {month_name} {y} року"
    except Exception:
        date_part = f"«{d_str}»"

    if t_str and t_str not in ("REQUEST", "None", ""):
        return f"{date_part} о {t_str}"
    return f"{date_part} в узгоджений із Депо КП «ОМЕТ» час"


def parse_customer_details(order_data: Dict[str, Any]) -> Dict[str, Any]:
    """Форматує ПІБ, адресу, паспорт та контактні дані замовника залежно від правового статусу."""
    cust_type = str(order_data.get("customer_type") or "individual").lower()
    full_name = str(order_data.get("user_full_name") or "Замовник").strip()
    tax_id = str(order_data.get("user_tax_id") or "заповнюється при підписанні").strip()
    phone = str(order_data.get("user_phone") or "—").strip()

    raw_addr = str(order_data.get("user_address") or "").strip()
    addr = raw_addr if (raw_addr and raw_addr != "заповнюється при підписанні") else "65000, м. Одеса (заповнюється при підписанні)"

    raw_passp = str(order_data.get("user_passport") or "").strip()
    passp = raw_passp if (raw_passp and raw_passp != "заповнюється при підписанні") else "паспорт / ID-картка (заповнюється при підписанні)"

    tokens = full_name.split()

    if cust_type in ("legal_entity", "legal", "company", "юридична особа", "юрособа"):
        company_name = str(order_data.get("company_name") or full_name).strip()
        signer_title = str(order_data.get("signer_title") or "директора").strip()
        raw_signer_name = str(order_data.get("signer_name") or full_name).strip()
        raw_foundation = str(order_data.get("foundation_doc") or "").strip()

        # Очищення введеного рядка підписанта від дублювання "діє на підставі ..." та посади
        foundation_match = re.search(
            r",?\s*(?:який|яка|що)?\s*(?:діє\s+)?на\s+підставі\s+(.+)$",
            raw_signer_name,
            flags=re.IGNORECASE,
        )
        extracted_foundation = ""
        if foundation_match:
            extracted_foundation = foundation_match.group(1).strip().rstrip(".,;")
            raw_signer_name = raw_signer_name[: foundation_match.start()].strip().rstrip(".,;")

        role_patterns = (
            (r"^генеральн(?:ий|ого)\s+директор(?:а)?\s+", "генерального директора"),
            (r"^виконавч(?:ий|ого)\s+директор(?:а)?\s+", "виконавчого директора"),
            (r"^в\.?\s*о\.?\s+директор(?:а)?\s+", "в.о. директора"),
            (r"^директор(?:а|ки)?\s+", "директора"),
            (r"^керівник(?:а)?\s+", "керівника"),
            (r"^голов(?:а|и)\s+правління\s+", "голови правління"),
            (r"^голов(?:а|и)\s+", "голови"),
            (r"^начальник(?:а)?\s+", "начальника"),
            (r"^президент(?:а)?\s+", "президента"),
            (r"^представник(?:а)?\s+", "представника"),
        )
        signer_name = raw_signer_name
        for pat, genitive_role in role_patterns:
            if re.match(pat, signer_name, flags=re.IGNORECASE):
                signer_name = re.sub(pat, "", signer_name, count=1, flags=re.IGNORECASE).strip()
                if not order_data.get("signer_title") or signer_title.lower() == "директора":
                    signer_title = genitive_role
                break

        if raw_foundation and raw_foundation.lower() != "статуту":
            foundation_doc = raw_foundation
        elif extracted_foundation:
            foundation_doc = extracted_foundation
        else:
            foundation_doc = raw_foundation or "Статуту"
        foundation_doc = re.sub(
            r"^(?:діє\s+)?на\s+підставі\s+",
            "",
            foundation_doc,
            flags=re.IGNORECASE,
        ).strip() or "Статуту"

        full_upper = company_name.upper()

        preamble_cust = (
            f"{company_name.upper()}, в особі {signer_title} {signer_name}, "
            f"що діє на підставі {foundation_doc}, далі – Замовник"
        )
        section7_lines = [
            company_name,
            addr,
            f"Код ЄДРПОУ {tax_id}",
            f"Тел.: {phone}",
        ]
        signature_title = signer_title.capitalize()
        signature_line = f"_____________ {signer_name}"
        foundation_line = f"(діє на підставі {foundation_doc})"
        short_name = company_name
        sig_name = signer_name

    elif cust_type in ("fop", "фоп"):
        clean_fop_name = re.sub(
            r"^(?:фоп|фізична\s+особа-підприємець)\s+",
            "",
            full_name,
            flags=re.IGNORECASE,
        ).strip() or full_name
        fop_tokens = clean_fop_name.split()
        full_upper = f"ФІЗИЧНА ОСОБА-ПІДПРИЄМЕЦЬ {' '.join(fop_tokens).upper()}"
        sig_name = f"{fop_tokens[1]} {fop_tokens[0].upper()}" if len(fop_tokens) >= 2 else clean_fop_name
        raw_fop_foundation = str(order_data.get("foundation_doc") or "").strip()
        if raw_fop_foundation and raw_fop_foundation.lower() not in ("заповнюється при підписанні", "—", "-"):
            fop_foundation = re.sub(
                r"^(?:діє\s+)?на\s+підставі\s+",
                "",
                raw_fop_foundation,
                flags=re.IGNORECASE,
            ).strip()
        else:
            fop_foundation = "Виписки з Єдиного державного реєстру"
        preamble_cust = (
            f"{full_upper}, що діє на підставі {fop_foundation}, далі – Замовник"
        )
        section7_lines = [
            f"ФОП {clean_fop_name.upper()}",
            addr,
            f"РНОКПП (ІПН) {tax_id}",
            f"Тел.: {phone}",
        ]
        signature_title = "Фізична особа-підприємець"
        signature_line = f"_____________ {sig_name}"
        foundation_line = ""
        short_name = f"ФОП {clean_fop_name}"

    else:  # individual
        if len(tokens) >= 3:
            full_upper = f"ФІЗИЧНА ОСОБА {' '.join(tokens).upper()}"
            short_name = f"{tokens[0].upper()} {tokens[1][0]}.{tokens[2][0]}."
            sig_name = f"{tokens[1]} {tokens[0].upper()}"
        elif len(tokens) == 2:
            full_upper = f"ФІЗИЧНА ОСОБА {' '.join(tokens).upper()}"
            short_name = f"{tokens[0].upper()} {tokens[1][0]}."
            sig_name = f"{tokens[1]} {tokens[0].upper()}"
        else:
            full_upper = full_name.upper()
            short_name = full_name
            sig_name = full_name

        preamble_cust = f"{full_upper}, далі – Замовник"
        section7_lines = [
            short_name,
            addr,
            passp,
            f"РНОКПП {tax_id}",
            f"Тел.: {phone}",
        ]
        signature_title = "Фізична особа"
        signature_line = f"_____________ {sig_name}"
        foundation_line = ""

    return {
        "customer_type": cust_type,
        "full_uppercase": full_upper,
        "preamble_customer": preamble_cust,
        "section7_lines": section7_lines,
        "signature_title": signature_title,
        "signature_line": signature_line,
        "foundation_line": foundation_line,
        "short_name": short_name,
        "signature_name": sig_name,
        "address": addr,
        "passport": passp,
        "tax_id": tax_id,
        "phone": phone,
    }


def build_contract_route_string(pickup: Optional[str], dropoff: Optional[str], via_loops: Any) -> str:
    """Формує офіційний рядок маршруту перевезення за розворотними кільцями."""
    p = str(pickup or "пл. Старосінна").strip()
    d = str(dropoff or "пл. Старосінна").strip()

    loops: List[str] = []
    if isinstance(via_loops, str):
        try:
            loops = json.loads(via_loops)
        except Exception:
            loops = [via_loops] if via_loops else []
    elif isinstance(via_loops, (list, tuple)):
        loops = [str(x) for x in via_loops if str(x).strip()]

    if loops:
        return f"{p} – {' – '.join(loops)} – {d}"
    if p.lower() == d.lower():
        return f"{p} (кільцевий екскурсійний маршрут)"
    return f"{p} – {d}"


def format_official_contract_number(raw_num: Optional[str]) -> str:
    """Форматує офіційний номер договору за стандартом КП ОМЕТ (№ У-У/2026/XXXX)."""
    if not raw_num:
        return f"У-У/{datetime.datetime.now().year}/0001"
    raw = str(raw_num).strip()
    if raw.startswith("У-У/"):
        return raw
    clean = re.sub(r"-О$", "", raw, flags=re.IGNORECASE)
    parts = clean.split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"У-У/{parts[0]}/{parts[1]}"
    return f"У-У/{clean}"


# ================= ГЕНЕРАЦІЯ ДОГОВОРУ ОРЕНДИ ТА ПЕРЕВЕЗЕННЯ (PDF & DOCX) =================

def generate_rental_contract_pdf(
    order_data: Dict[str, Any],
    calc_output: Optional[Any] = None,
    target_dir: Optional[str] = None,
) -> str:
    """
    Генерує офіційний Договір надання послуг по перевезенню (№ У-У/2026/____) у форматі PDF.
    Текст повністю відповідає типовому договору КП «Одесміськелектротранс» (Перепелиця_31.10.docx).
    Включає заборону перевищення шуму (п. 2.4), штраф за затримку (п. 2.3),
    правило неповернення 50% при скасуванні (п. 4.2–4.3) та двоколонкову таблицю реквізитів.
    Внутрішній лист погодження (ПОГОДЖЕНО) виключено.
    """
    out_dir = Path(target_dir) if target_dir else DEFAULT_DOC_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_contract_number = str(order_data.get("contract_number") or "2026-0001-О")
    official_contract_number = format_official_contract_number(raw_contract_number)
    safe_num = sanitize_safe_filename(official_contract_number.replace("/", "_").replace(" ", "_"))
    pdf_path = str(out_dir / f"Contract_{safe_num}.pdf")

    contract_date_str = format_contract_date(order_data.get("contract_date") or order_data.get("rental_date"))
    departure_str = format_departure_datetime(order_data.get("rental_date"), order_data.get("rental_time_slot"))
    customer = parse_customer_details(order_data)
    route_str = build_contract_route_string(
        order_data.get("pickup_stop"),
        order_data.get("dropoff_stop"),
        order_data.get("via_loops"),
    )

    total_price = float(order_data.get("total_price_uah") or 0.0)
    without_vat, vat_20 = compute_vat_breakdown(total_price)
    total_words = format_uah_amount_in_words(total_price)

    extras_items = resolve_extra_services_items(order_data)
    extras_price = float(order_data.get("extras_price_uah") or 0.0)
    if extras_price <= 0 and extras_items:
        extras_price = round(sum(it["price_uah"] for it in extras_items), 2)
    base_rental_price = round(max(0.0, total_price - extras_price), 2)
    actual_minutes = int(order_data.get("total_duration_min") or 0)

    wagon_contract_label = format_wagon_contract_label(order_data.get("wagon_type"))
    director_genitive = format_director_genitive(RENTAL_DIRECTOR_FULL_NAME)

    clause_1_1 = (
        f"1.1. Замовник оплачує, а Виконавець зобов’язується надати послугу по перевезенню "
        f"електричним транспортом – а саме: транспортний засіб – {wagon_contract_label}, по маршруту: {route_str}"
    )
    if extras_items:
        extras_list_txt = ", ".join(it["plain_title"] for it in extras_items)
        clause_1_1 += f", а також додаткові сервісні послуги: {extras_list_txt}."
    else:
        clause_1_1 += "."

    clause_3_2_note = "розраховується з урахуванням виїзду та заїзду в депо"
    if 0 < actual_minutes < RENTAL_MIN_ORDER_MINUTES:
        clause_3_2_note += f"; застосовано мінімальний розрахунковий тариф 1 год (60 хв) при фактичному розрахунку {actual_minutes} хв"
    if extras_price > 0:
        clause_3_2_note += f"; у т.ч. оренда вагона — {format_money_ua(base_rental_price)} грн., додаткові послуги — {format_money_ua(extras_price)} грн."

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_left_margin(12)
    pdf.set_right_margin(12)
    pdf.set_auto_page_break(auto=True, margin=10)
    pdf.add_page()

    fn = "TimesNewRoman" if os.path.exists(TNR_FONT_PATH) else "DejaVu"
    if fn == "TimesNewRoman":
        pdf.add_font("TimesNewRoman", "", TNR_FONT_PATH)
        pdf.add_font("TimesNewRoman", "B", TNR_BOLD_FONT_PATH)
    else:
        pdf.add_font("DejaVu", "", FONT_PATH)
        pdf.add_font("DejaVu", "B", BOLD_FONT_PATH)

    # 1. Шапка Договору
    pdf.set_font(fn, "B", 12)
    pdf.cell(0, 6, f"ДОГОВІР № {official_contract_number}", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(fn, "", 10)
    pdf.cell(0, 5, "надання послуг по перевезенню", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    # Місто та дата
    pdf.set_font(fn, "", 9)
    pdf.cell(93, 5, "м. Одеса")
    pdf.cell(93, 5, contract_date_str, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    # 2. Преамбула
    preamble = (
        f"КОМУНАЛЬНЕ ПІДПРИЄМСТВО «ОДЕСМІСЬКЕЛЕКТРОТРАНС», в особі директора "
        f"{director_genitive}, який діє на підставі Статуту, далі – Виконавець, з однієї сторони, та "
        f"{customer['preamble_customer']}, з другої сторони, уклали цей "
        f"Договір надання послуг по перевезенню (далі – Договір) про таке:"
    )
    pdf.set_font(fn, "", 8.5)
    pdf.multi_cell(0, 4.3, preamble)
    pdf.ln(2)

    # 3. Розділ 1
    pdf.set_font(fn, "B", 9)
    pdf.cell(0, 4.8, "1. ПРЕДМЕТ ТА ЗАГАЛЬНІ УМОВИ ДОГОВОРУ", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(fn, "", 8.5)
    pdf.multi_cell(
        0,
        4.1,
        f"{clause_1_1}\n"
        f"1.2. Надання послуг підтверджується складанням актів надання послуг.",
        align="J",
    )
    pdf.ln(2)

    # 4. Розділ 2
    pdf.set_font(fn, "B", 9)
    pdf.cell(0, 4.8, "2. ОБОВ'ЯЗКИ ТА ПРАВА СТОРІН", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(fn, "", 8.5)
    pdf.multi_cell(
        0,
        4.1,
        f"2.1. Виконавець зобов’язаний надати транспортний засіб в повністю справному технічному стані {departure_str}.\n"
        f"2.2. Замовник зобов’язаний дотримуватися Правил користування міським пасажирським автомобільним "
        f"та електричним транспортом у м. Одесі.\n"
        f"2.3. У разі затримки руху з вини Замовника, Виконавець має право провести перерахунок вартості "
        f"послуги з урахуванням часу затримки руху транспортного засобу.\n"
        f"2.4. Замовнику забороняється при користуванні трамваєм перевищення рівнів шуму, установлених "
        f"санітарними нормами на захищених об’єктах, для відповідного часу доби.",
        align="J",
    )
    pdf.ln(2)

    # 5. Розділ 3
    pdf.set_font(fn, "B", 9)
    pdf.cell(0, 4.8, "3. ОПЛАТА ПОСЛУГ І ПОРЯДОК ЇХ ПРИЙМАННЯ", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(fn, "", 8.5)
    pdf.multi_cell(
        0,
        4.1,
        f"3.1. Засобом платежу є національна валюта – гривня.\n"
        f"3.2. Розмір плати за надання послуг, що є предметом цього договору складає "
        f"{format_money_ua(total_price)} грн. ({total_words}), з урахуванням ПДВ {format_money_ua(vat_20)} грн. "
        f"({clause_3_2_note}).\n"
        f"3.3. Плата за надання послуг по перевезенню здійснюється Замовником в безготівковій формі у розмірі "
        f"100% передоплати шляхом перерахування коштів відповідно до встановленого рахунку протягом трьох "
        f"банківських днів з моменту підписання Договору на розрахунковий рахунок Виконавця згідно розділу 7 даного Договору.",
        align="J",
    )
    pdf.ln(2)

    # 6. Розділ 4
    pdf.set_font(fn, "B", 9)
    pdf.cell(0, 4.8, "4. ВІДПОВІДАЛЬНІСТЬ СТОРІН", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(fn, "", 8.5)
    pdf.multi_cell(
        0,
        4.1,
        "4.1. Усі спори, пов’язані із цим Договором, його укладанням або такі, що виникають у процесі "
        "виконання умов цього Договору, вирішуються шляхом переговорів між представниками Сторін. Якщо спір "
        "не можливо вирішити шляхом переговорів, він вирішується в судовому порядку за встановленою "
        "підвідомчістю та підсудністю такого спору в порядку, визначеному відповідним чинним в Україні законодавством.\n"
        "4.2. У разі відмови Замовника від надання послуг, з незалежних від Виконавця причин, якщо ним вже здійснено "
        "передоплату, 50% сплачених грошових коштів не повертається та залишаються у Виконавця. У випадку, "
        "коли Виконавець вже провів підготовчі роботи для надання послуг, із 50% суми, що може бути повернута Замовнику, "
        "вираховуються витрати, що були понесені Виконавцем та Замовнику повертається відповідно зменшена сума.\n"
        "4.3. У разі ненадання послуг з незалежних від Виконавця причин, якщо трамвай вже здійснив виїзд з депо, "
        "50% грошових коштів сплачених відповідно до цього Договору не повертається та залишаються у Виконавця.\n"
        "4.4. Сторони погодили, що у разі ненадання послуг Виконавцем з його вини чи надання послуг не у повному "
        "обсязі, розмір відповідальності Виконавця не може перевищувати розміру плати за надання послуг "
        "встановленого цим Договором.",
        align="J",
    )
    pdf.ln(2)

    # 7. Розділ 5
    pdf.set_font(fn, "B", 9)
    pdf.cell(0, 4.8, "5. ОБСТАВИНИ НЕПЕРЕБОРНОЇ СИЛИ (ФОРС-МАЖОР)", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(fn, "", 8.5)
    pdf.multi_cell(
        0,
        4.1,
        "5.1. Сторони звільняються від відповідальності за цим Договором, якщо невиконання або неналежне "
        "виконання зобов'язань було обумовлено настанням форс-мажорних обставин, що мають бути документально підтверджені.",
        align="J",
    )
    pdf.ln(2)

    # 8. Розділ 6
    pdf.set_font(fn, "B", 9)
    pdf.cell(0, 4.8, "6. СТРОК ДІЇ ДОГОВОРУ ТА ІНШІ УМОВИ", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(fn, "", 8.5)
    pdf.multi_cell(
        0,
        4.1,
        "6.1. Цей Договір набирає чинності з моменту його підписання і дійсний до повного виконання зобов’язань Сторонами.\n"
        "6.2. Зміни в цей Договір можуть бути внесені за взаємною згодою Сторін, що оформляється додатковою угодою до цього Договору.\n"
        "6.3. Зміни та доповнення, додаткові угоди та додатки до цього Договору є його невід'ємною частиною "
        "і мають юридичну силу в разі, якщо вони викладені в письмовій формі та підписані уповноваженими на те представниками Сторін.\n"
        "6.4. Усі правовідносини, що виникають у зв'язку з виконанням умов цього Договору і не врегульовані ним, "
        "регламентуються нормами чинного в Україні законодавства.\n"
        "6.5. Цей Договір складений українською мовою, у 2-х примірниках, кожний з яких має однакову юридичну силу.",
        align="J",
    )
    pdf.ln(3)

    # 9. Розділ 7: Двоколонкова таблиця реквізитів
    pdf.set_font(fn, "B", 9)
    pdf.cell(0, 4.8, "7. ЮРИДИЧНІ АДРЕСИ СТОРІН:", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(1)

    y_pos = pdf.get_y()
    if y_pos > 220:
        pdf.add_page()
        y_pos = pdf.get_y()

    w_left = 88
    w_right = 94
    x_left = pdf.get_x()
    x_right = x_left + w_left + 4

    customer_req_lines = customer.get("section7_lines") or [
        customer["short_name"],
        customer["address"],
        customer["passport"],
        f"РНОКПП {customer.get('tax_id', '—')}",
        f"Тел.: {customer.get('phone', '—')}",
    ]
    customer_req_text = "\n".join(customer_req_lines)

    omet_req_lines = [
        "КП «ОМЕТ»",
        f"{RENTAL_IBAN_COMPANY_ADDRESS},",
        f"IBAN {RENTAL_IBAN_ACCOUNT};",
        f"в {RENTAL_BANK_NAME}; МФО {RENTAL_BANK_MFO};",
        f"IBAN {RENTAL_IBAN_ACCOUNT_SECONDARY};",
        f"в {RENTAL_BANK_NAME_SECONDARY}; МФО {RENTAL_BANK_MFO_SECONDARY};",
        f"Код ЄДРПОУ {RENTAL_EDRPOU};",
        f"ІПН {RENTAL_VAT_IPN};",
        f"Свід. № {RENTAL_VAT_CERTIFICATE};",
        f"Тел.: {RENTAL_COMPANY_PHONE}",
    ]
    omet_req_text = "\n".join(omet_req_lines)

    # Ліва колонка: ЗАМОВНИК (реквізити)
    pdf.set_xy(x_left, y_pos)
    pdf.set_font(fn, "B", 8.5)
    pdf.cell(w_left, 4.5, "ЗАМОВНИК", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(x_left)
    pdf.set_font(fn, "", 8)
    pdf.multi_cell(w_left, 3.8, customer_req_text, wrapmode="CHAR")
    y_left_end = pdf.get_y()

    # Права колонка: ВИКОНАВЕЦЬ (реквізити)
    pdf.set_xy(x_right, y_pos)
    pdf.set_font(fn, "B", 8.5)
    pdf.cell(w_right, 4.5, "ВИКОНАВЕЦЬ", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(x_right)
    pdf.set_font(fn, "", 8)
    pdf.multi_cell(w_right, 3.8, omet_req_text, wrapmode="CHAR")
    y_right_end = pdf.get_y()

    # Місце підписання замовника має бути на одному рівні з місцем підписання директора КП ОМЕТ
    y_sig = max(y_left_end, y_right_end) + 4
    if y_sig > 270:
        pdf.add_page()
        y_sig = pdf.get_y() + 4

    # Підпис Замовника (зліва)
    pdf.set_xy(x_left, y_sig)
    pdf.set_font(fn, "B", 8)
    cust_sig_title = str(customer.get("signature_title") or "Фізична особа")
    pdf.cell(w_left, 4, cust_sig_title, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(x_left)
    pdf.set_font(fn, "", 8)
    cust_sig_line = str(customer.get("signature_line") or f"_____________ {customer['signature_name']}")
    pdf.cell(w_left, 4.5, cust_sig_line, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    if customer.get("foundation_line"):
        pdf.set_x(x_left)
        pdf.set_font(fn, "", 7.5)
        pdf.cell(w_left, 3.5, customer["foundation_line"], new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    y_cust_sig_end = pdf.get_y()

    # Підпис Директора КП ОМЕТ (справа на тій же висоті y_sig)
    pdf.set_xy(x_right, y_sig)
    pdf.set_font(fn, "B", 8)
    pdf.cell(w_right, 4, "Директор КП «ОМЕТ»", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(x_right)
    pdf.set_font(fn, "", 8)
    pdf.cell(w_right, 4.5, f"____________________ {RENTAL_IBAN_DIRECTOR_NAME}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    y_omet_sig_end = pdf.get_y()

    pdf.set_y(max(y_cust_sig_end, y_omet_sig_end) + 4)

    pdf.output(pdf_path)
    return pdf_path


def generate_rental_contract_docx(
    order_data: Dict[str, Any],
    calc_output: Optional[Any] = None,
    target_dir: Optional[str] = None,
) -> str:
    """
    Генерує офіційний Договір надання послуг по перевезенню (DOCX)
    у точній відповідності до Перепелиця_31.10.docx:
    - Times New Roman 14 pt, 1.15 інтервал, відступ першого рядка 1.25 см
    - Двоколонкова таблиця реквізитів у розділі 7 без рамок
    - Без аркуша внутрішнього погодження (ПОГОДЖЕНО)
    """
    out_dir = Path(target_dir) if target_dir else DEFAULT_DOC_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_contract_number = str(order_data.get("contract_number") or "2026-0001-О")
    official_contract_number = format_official_contract_number(raw_contract_number)
    safe_num = sanitize_safe_filename(official_contract_number.replace("/", "_").replace(" ", "_"))
    docx_path = str(out_dir / f"Contract_{safe_num}.docx")

    contract_date_str = format_contract_date(order_data.get("contract_date") or order_data.get("rental_date"))
    departure_str = format_departure_datetime(order_data.get("rental_date"), order_data.get("rental_time_slot"))
    customer = parse_customer_details(order_data)
    route_str = build_contract_route_string(
        order_data.get("pickup_stop"),
        order_data.get("dropoff_stop"),
        order_data.get("via_loops"),
    )

    total_price = float(order_data.get("total_price_uah") or 0.0)
    without_vat, vat_20 = compute_vat_breakdown(total_price)
    total_words = format_uah_amount_in_words(total_price)

    extras_items = resolve_extra_services_items(order_data)
    extras_price = float(order_data.get("extras_price_uah") or 0.0)
    if extras_price <= 0 and extras_items:
        extras_price = round(sum(it["price_uah"] for it in extras_items), 2)
    base_rental_price = round(max(0.0, total_price - extras_price), 2)
    actual_minutes = int(order_data.get("total_duration_min") or 0)

    wagon_contract_label = format_wagon_contract_label(order_data.get("wagon_type"))
    director_genitive = format_director_genitive(RENTAL_DIRECTOR_FULL_NAME)

    clause_1_1 = (
        f"1.1. Замовник оплачує, а Виконавець зобов’язується надати послугу по перевезенню "
        f"електричним транспортом – а саме: транспортний засіб – {wagon_contract_label}, по маршруту: {route_str}"
    )
    if extras_items:
        extras_list_txt = ", ".join(it["plain_title"] for it in extras_items)
        clause_1_1 += f", а також додаткові сервісні послуги: {extras_list_txt}."
    else:
        clause_1_1 += "."

    clause_3_2_note = "розраховується з урахуванням виїзду та заїзду в депо"
    if 0 < actual_minutes < RENTAL_MIN_ORDER_MINUTES:
        clause_3_2_note += f"; застосовано мінімальний розрахунковий тариф 1 год (60 хв) при фактичному розрахунку {actual_minutes} хв"
    if extras_price > 0:
        clause_3_2_note += f"; у т.ч. оренда вагона — {format_money_ua(base_rental_price)} грн., додаткові послуги — {format_money_ua(extras_price)} грн."

    doc = docx.Document()

    # Налаштовуємо поля
    for section in doc.sections:
        section.top_margin = Cm(1.5)
        section.bottom_margin = Cm(1.5)
        section.left_margin = Cm(2.0)
        section.right_margin = Cm(1.5)

    style = doc.styles["Normal"]
    style.font.name = "Times New Roman"
    style.font.size = Pt(14)
    style.font.color.rgb = RGBColor(0, 0, 0)

    # 1. Заголовок
    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_after = Pt(2)
    p_title.paragraph_format.line_spacing = 1.15
    r_title = p_title.add_run(f"ДОГОВІР № {official_contract_number}")
    r_title.bold = True

    p_sub = doc.add_paragraph()
    p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_sub.paragraph_format.space_after = Pt(12)
    p_sub.paragraph_format.line_spacing = 1.15
    p_sub.add_run("надання послуг по перевезенню")

    # 2. Місто та дата (двоколонкова таблиця без рамок замість 68 пробілів)
    date_tbl = doc.add_table(rows=1, cols=2)
    date_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    d_left, d_right = date_tbl.rows[0].cells
    d_left.width = Cm(8.5)
    d_right.width = Cm(8.5)
    p_dl = d_left.paragraphs[0]
    p_dl.paragraph_format.space_after = Pt(6)
    p_dl.add_run("м. Одеса")
    p_dr = d_right.paragraphs[0]
    p_dr.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_dr.paragraph_format.space_after = Pt(6)
    p_dr.add_run(contract_date_str)
    for d_cell in (d_left, d_right):
        d_tcPr = d_cell._element.get_or_add_tcPr()
        d_tcPr.append(
            parse_xml(
                f'<w:tcBorders {nsdecls("w")}>'
                f'<w:top w:val="none"/><w:left w:val="none"/>'
                f'<w:bottom w:val="none"/><w:right w:val="none"/>'
                f'</w:tcBorders>'
            )
        )

    # 3. Преамбула
    preamble_text = (
        f"КОМУНАЛЬНЕ ПІДПРИЄМСТВО «ОДЕСМІСЬКЕЛЕКТРОТРАНС», в особі директора "
        f"{director_genitive}, який діє на підставі Статуту, далі – Виконавець, з однієї сторони, та "
        f"{customer['preamble_customer']}, з другої сторони, уклали цей "
        f"Договір надання послуг по перевезенню (далі – Договір) про таке:"
    )
    p_pre = doc.add_paragraph()
    p_pre.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    p_pre.paragraph_format.first_line_indent = Cm(1.25)
    p_pre.paragraph_format.line_spacing = 1.15
    p_pre.paragraph_format.space_after = Pt(6)
    p_pre.add_run(preamble_text)

    def _add_section_header(title_str: str) -> None:
        p_h = doc.add_paragraph()
        p_h.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_h.paragraph_format.space_before = Pt(8)
        p_h.paragraph_format.space_after = Pt(4)
        p_h.paragraph_format.line_spacing = 1.15
        r = p_h.add_run(title_str)
        r.bold = True

    def _add_clause(clause_text: str) -> None:
        p_c = doc.add_paragraph()
        p_c.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        p_c.paragraph_format.first_line_indent = Cm(1.25)
        p_c.paragraph_format.line_spacing = 1.15
        p_c.paragraph_format.space_after = Pt(4)
        p_c.add_run(clause_text)

    # 1. ПРЕДМЕТ ТА ЗАГАЛЬНІ УМОВИ ДОГОВОРУ
    _add_section_header("1. ПРЕДМЕТ ТА ЗАГАЛЬНІ УМОВИ ДОГОВОРУ")
    _add_clause(clause_1_1)
    _add_clause("1.2. Надання послуг підтверджується складанням актів надання послуг.")

    # 2. ОБОВ'ЯЗКИ ТА ПРАВА СТОРІН
    _add_section_header("2. ОБОВ'ЯЗКИ ТА ПРАВА СТОРІН")
    _add_clause(f"2.1. Виконавець зобов’язаний надати транспортний засіб в повністю справному технічному стані {departure_str}.")
    _add_clause("2.2. Замовник зобов’язаний дотримуватися Правил користування міським пасажирським автомобільним та електричним транспортом у м. Одесі.")
    _add_clause("2.3. У разі затримки руху з вини Замовника, Виконавець має право провести перерахунок вартості послуги з урахуванням часу затримки руху транспортного засобу.")
    _add_clause("2.4. Замовнику забороняється при користуванні трамваєм перевищення рівнів шуму, установлених санітарними нормами на захищених об’єктах, для відповідного часу доби.")

    # 3. ОПЛАТА ПОСЛУГ І ПОРЯДОК ЇХ ПРИЙМАННЯ
    _add_section_header("3. ОПЛАТА ПОСЛУГ І ПОРЯДОК ЇХ ПРИЙМАННЯ")
    _add_clause("3.1. Засобом платежу є національна валюта – гривня.")
    _add_clause(
        f"3.2. Розмір плати за надання послуг, що є предметом цього договору складає "
        f"{format_money_ua(total_price)} грн. ({total_words}), з урахуванням ПДВ {format_money_ua(vat_20)} грн. "
        f"({clause_3_2_note})."
    )
    _add_clause(
        "3.3. Плата за надання послуг по перевезенню здійснюється Замовником в безготівковій формі "
        "у розмірі 100% передоплати шляхом перерахування коштів відповідно до встановленого рахунку "
        "протягом трьох банківських днів з моменту підписання Договору на розрахунковий рахунок Виконавця "
        "згідно розділу 7 даного Договору."
    )

    # 4. ВІДПОВІДАЛЬНІСТЬ СТОРІН
    _add_section_header("4. ВІДПОВІДАЛЬНІСТЬ СТОРІН")
    _add_clause(
        "4.1. Усі спори, пов’язані із цим Договором, його укладанням або такі, що виникають у процесі "
        "виконання умов цього Договору, вирішуються шляхом переговорів між представниками Сторін. "
        "Якщо спір не можливо вирішити шляхом переговорів, він вирішується в судовому порядку "
        "за встановленою підвідомчістю та підсудністю такого спору в порядку, визначеному відповідним чинним в Україні законодавством."
    )
    _add_clause(
        "4.2. У разі відмови Замовника від надання послуг, з незалежних від Виконавця причин, "
        "якщо ним вже здійснено передоплату, 50% сплачених грошових коштів не повертається та залишаються у Виконавця. "
        "У випадку, коли Виконавець вже провів підготовчі роботи для надання послуг, із 50% суми, "
        "що може бути повернута Замовнику, вираховуються витрати, що були понесені Виконавцем та Замовнику "
        "повертається відповідно зменшена сума."
    )
    _add_clause(
        "4.3. У разі ненадання послуг з незалежних від Виконавця причин, якщо трамвай вже здійснив виїзд з депо, "
        "50% грошових коштів сплачених відповідно до цього Договору не повертається та залишаються у Виконавця."
    )
    _add_clause(
        "4.4. Сторони погодили, що у разі ненадання послуг Виконавцем з його вини чи надання послуг не у повному обсязі, "
        "розмір відповідальності Виконавця не може перевищувати розміру плати за надання послуг встановленого цим Договором."
    )

    # 5. ОБСТАВИНИ НЕПЕРЕБОРНОЇ СИЛИ (ФОРС-МАЖОР)
    _add_section_header("5. ОБСТАВИНИ НЕПЕРЕБОРНОЇ СИЛИ (ФОРС-МАЖОР)")
    _add_clause(
        "5.1. Сторони звільняються від відповідальності за цим Договором, якщо невиконання або неналежне виконання "
        "зобов'язань було обумовлено настанням форс-мажорних обставин, що мають бути документально підтверджені."
    )

    # 6. СТРОК ДІЇ ДОГОВОРУ ТА ІНШІ УМОВИ
    _add_section_header("6. СТРОК ДІЇ ДОГОВОРУ ТА ІНШІ УМОВИ")
    _add_clause("6.1. Цей Договір набирає чинності з моменту його підписання і дійсний до повного виконання зобов’язань Сторонами.")
    _add_clause("6.2. Зміни в цей Договір можуть бути внесені за взаємною згодою Сторін, що оформляється додатковою угодою до цього Договору.")
    _add_clause(
        "6.3. Зміни та доповнення, додаткові угоди та додатки до цього Договору є його невід'ємною частиною "
        "і мають юридичну силу в разі, якщо вони викладені в письмовій формі та підписані уповноваженими на те представниками Сторін."
    )
    _add_clause(
        "6.4. Усі правовідносини, що виникають у зв'язку з виконанням умов цього Договору і не врегульовані ним, "
        "регламентуються нормами чинного в Україні законодавства."
    )
    _add_clause("6.5. Цей Договір складений українською мовою, у 2-х примірниках, кожний з яких має однакову юридичну силу.")

    # 7. ЮРИДИЧНІ АДРЕСИ СТОРІН
    _add_section_header("7. ЮРИДИЧНІ АДРЕСИ СТОРІН:")

    table = doc.add_table(rows=1, cols=2)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER

    cell_cust, cell_omet = table.rows[0].cells
    cell_cust.width = Cm(8.5)
    cell_omet.width = Cm(8.5)

    p_c = cell_cust.paragraphs[0]
    p_c.paragraph_format.line_spacing = 1.0
    p_c.paragraph_format.space_after = Pt(2)
    r = p_c.add_run("ЗАМОВНИК\n")
    r.bold = True
    cust_lines = customer.get("section7_lines") or []
    for line in cust_lines:
        p_c.add_run(f"{line}\n")
    p_c.add_run("\n")
    p_c.add_run(f"{customer.get('signature_title', 'Фізична особа')}\n\n")
    sig_line = customer.get("signature_line") or f"_____________ {customer.get('signature_name', '')}"
    p_c.add_run(f"{sig_line}\n")
    if customer.get("foundation_line"):
        p_c.add_run(f"{customer['foundation_line']}\n")

    p_o = cell_omet.paragraphs[0]
    p_o.paragraph_format.line_spacing = 1.0
    p_o.paragraph_format.space_after = Pt(2)
    r2 = p_o.add_run("ВИКОНАВЕЦЬ\n")
    r2.bold = True
    omet_text_block = (
        "КП «ОМЕТ»\n"
        f"{RENTAL_IBAN_COMPANY_ADDRESS},\n"
        f"IBAN {RENTAL_IBAN_ACCOUNT};\n"
        f"в {RENTAL_BANK_NAME}; МФО {RENTAL_BANK_MFO};\n"
        f"IBAN {RENTAL_IBAN_ACCOUNT_SECONDARY};\n"
        f"в {RENTAL_BANK_NAME_SECONDARY}; МФО {RENTAL_BANK_MFO_SECONDARY};\n"
        f"Код ЄДРПОУ {RENTAL_EDRPOU};\n"
        f"ІПН {RENTAL_VAT_IPN};\n"
        f"Свід. № {RENTAL_VAT_CERTIFICATE};\n"
        f"Тел.: {RENTAL_COMPANY_PHONE}\n\n"
        "Директор КП «ОМЕТ»\n\n"
        f"____________________ {RENTAL_IBAN_DIRECTOR_NAME}"
    )
    p_o.add_run(omet_text_block)

    # Прибираємо видимі межі таблиці
    for row in table.rows:
        for cell in row.cells:
            tcPr = cell._element.get_or_add_tcPr()
            tcBorders = parse_xml(
                f'<w:tcBorders {nsdecls("w")}>\n'
                f'<w:top w:val="none"/>\n'
                f'<w:left w:val="none"/>\n'
                f'<w:bottom w:val="none"/>\n'
                f'<w:right w:val="none"/>\n'
                f'</w:tcBorders>'
            )
            tcPr.append(tcBorders)

    doc.save(docx_path)
    return docx_path


# ================= ГЕНЕРАЦІЯ ЕЛЕКТРОННОГО ПОСАДКОВОГО ТАЛОНА (BOARDING PASS) =================

def generate_rental_boarding_pass_pdf(
    order_data: Dict[str, Any],
    target_dir: Optional[str] = None,
) -> str:
    """
    Генерує чистий Електронний посадковий талон (наряд-допуск, без QR-коду)
    після призначення депо конкретного бортового номера та водія.
    """
    if not os.path.exists(FONT_PATH):
        raise FileNotFoundError(f"Шрифт DejaVuSans.ttf не знайдено: {FONT_PATH}")

    out_dir = Path(target_dir) if target_dir else DEFAULT_DOC_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_contract_number = str(order_data.get("contract_number") or "2026-0001-О")
    official_contract_number = format_official_contract_number(raw_contract_number)
    safe_num = sanitize_safe_filename(official_contract_number.replace("/", "_").replace(" ", "_"))
    pdf_path = str(out_dir / f"BoardingPass_{safe_num}.pdf")

    wagon_raw = str(order_data.get("wagon_type") or "Ретро-трамвай МТВ-82")
    wagon_clean = _strip_leading_emoji(wagon_raw)
    w_low = wagon_raw.lower()
    is_open_wagon = "914" in w_low or "відкритий" in w_low
    capacity = int(order_data.get("capacity_seats") or 40)
    extras_items = resolve_extra_services_items(order_data)

    customer_label = str(order_data.get("company_name") or order_data.get("user_full_name") or "").strip()

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_left_margin(10)
    pdf.set_right_margin(10)
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()
    pdf.add_font("DejaVu", "", FONT_PATH)
    pdf.add_font("DejaVu", "B", BOLD_FONT_PATH)

    top_y = 12
    pdf.set_xy(15, top_y + 4)
    pdf.set_font("DejaVu", "B", 13)
    pdf.multi_cell(180, 6.5, "ЕЛЕКТРОННИЙ ПОСАДКОВИЙ ТАЛОН (НАРЯД-ДОПУСК)", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(15)
    pdf.set_font("DejaVu", "B", 10.5)
    pdf.multi_cell(180, 5.5, f"Договір № {official_contract_number} | Замовлення {order_data.get('order_uid', '')}", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    pdf.set_x(15)
    pdf.set_font("DejaVu", "", 9)
    pdf.multi_cell(180, 5, f"Замовник: {customer_label} ({order_data.get('user_phone', '')})", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(15)
    pdf.multi_cell(180, 5, f"Дата та час подачі: {order_data.get('rental_date', '')} о {order_data.get('rental_time_slot', '')}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(15)
    pdf.multi_cell(180, 5, f"Пункт посадки: {order_data.get('pickup_stop', '')}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(15)
    pdf.multi_cell(180, 5, f"Пункт висадки: {order_data.get('dropoff_stop', '')}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(15)
    pdf.set_font("DejaVu", "B", 9.5)
    pdf.multi_cell(
        180,
        5,
        f"Рухомий склад: {wagon_clean} (до {capacity} місць) | Бортовий № {order_data.get('assigned_board_number', '—')}",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )
    pdf.set_x(15)
    pdf.multi_cell(
        180,
        5,
        f"Водій: {order_data.get('assigned_driver_name', '—')} (тел.: {order_data.get('assigned_driver_phone', '—')})",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )
    if extras_items:
        extras_txt = ", ".join(it["plain_title"] for it in extras_items)
        pdf.set_x(15)
        pdf.set_font("DejaVu", "", 8.8)
        pdf.multi_cell(180, 4.8, f"Додаткові послуги: {extras_txt}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(15)
    pdf.set_font("DejaVu", "B", 8.5)
    pdf.multi_cell(180, 5, "Статус: ПОВНІСТЮ ПОГОДЖЕНО ТА ОПЛАЧЕНО (IBAN)", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    # Роздільник та блок пожежної та технічної безпеки
    div_y = pdf.get_y() + 2
    pdf.set_draw_color(150, 150, 150)
    pdf.line(15, div_y, 195, div_y)

    pdf.set_xy(15, div_y + 3)
    pdf.set_font("DejaVu", "B", 9.5)
    pdf.multi_cell(180, 5.5, "ПАМ'ЯТКА З ПОЖЕЖНОЇ ТА ЕЛЕКТРОБЕЗПЕКИ (ОБОВ'ЯЗКОВО ПРИ ПОСАДЦІ)", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    safety_ts = str(order_data.get("safety_accepted_at") or "Підтверджено електронно під час оформлення")
    if is_open_wagon:
        rule_2_text = (
            "2. ЗАБОРОНЯЄТЬСЯ висовуватися з вікон або за межі огорожі відкритого вагона №914, "
            "спиратися на поручні/двері під час руху, торкатися електрообладнання та відволікати водія."
        )
    else:
        rule_2_text = (
            "2. ЗАБОРОНЯЄТЬСЯ висовуватися з вікон вагона, спиратися на двері під час руху, "
            "торкатися електрообладнання та відволікати водія."
        )

    pdf.set_x(15)
    pdf.set_font("DejaVu", "", 8.2)
    pdf.multi_cell(
        180,
        4.3,
        "1. У салоні вагона та на посадковому майданчику СУВОРО ЗАБОРОНЕНО: паління (у т.ч. електронних "
        "сигарет, вейпів, IQOS), використання відкритого вогню, свічок, бенгальських вогнів, хлопавок та піротехніки.\n"
        f"{rule_2_text}\n"
        f"3. Посадка та висадка пасажирів (макс. до {capacity} осіб) здійснюється виключно під час повної зупинки вагона з дозволу водія-інструктора.\n"
        "4. Вагон укомплектовано первинними засобами пожежогасіння (вогнегасниками), аптечкою та противідкатними башмаками.\n"
        f"5. Електронний акцепт правил ПБ Замовником у системі: {safety_ts}.",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )
    pdf.ln(3)
    pdf.set_x(15)
    pdf.set_font("DejaVu", "B", 8.2)
    pdf.multi_cell(
        180,
        5,
        "Цільовий інструктаж при посадці провів водій: _______________ / Ознайомлений Замовник: _______________",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )

    frame_end_y = pdf.get_y() + 4
    pdf.set_draw_color(80, 80, 80)
    pdf.rect(10, top_y, 190, frame_end_y - top_y, "D")

    pdf.output(pdf_path)
    return pdf_path


# ================= ВІДПРАВКА ПІДПИСАНОГО ДОГОВОРУ В ЮРИДИЧНИЙ ВІДДІЛ (SMTP) =================

def send_legal_contract_email(
    file_path: Any,
    contract_number: str,
    customer_name: str,
    signing_scenario: str = "kep",
    cleanup_files: bool = False,
) -> bool:
    """
    Надсилає підписаний клієнтом договір (один або кілька файлів: PDF + .p7s КЕП або скан-сторінки)
    на офіційну електронну пошту Юридичного відділу (SMTP_LEGAL_EMAIL).
    """
    paths_list: List[str] = (
        [str(p) for p in file_path if p]
        if isinstance(file_path, (list, tuple))
        else ([str(file_path)] if file_path else [])
    )

    try:
        if not SMTP_USER or not SMTP_PASSWORD:
            logger.warning("⚠️ SMTP_USER / SMTP_PASSWORD не задані, пропускаємо email-відправку в Юрвідділ.")
            return False

        existing_paths = [p for p in paths_list if os.path.exists(p)]
        if not existing_paths:
            logger.error(f"❌ Файли підписаного договору не знайдено: {paths_list}")
            return False

        official_num = format_official_contract_number(contract_number)
        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = SMTP_LEGAL_EMAIL
        scenario_label = "КЕП / Дія.Підпис" if signing_scenario == "kep" else "Паперовий договір (скан)"
        msg["Subject"] = f"[Оренда КП ОМЕТ] Договір №{official_num} ({scenario_label}) — {customer_name}"

        body = (
            f"Доброго дня!\n\n"
            f"Через офіційний Telegram-бот КП «Одесміськелектротранс» отримано підписаний клієнтом договір оренди.\n"
            f"• Номер договору: № {official_num}\n"
            f"• Замовник: {customer_name}\n"
            f"• Формат підписання: {scenario_label}\n"
            f"• Кількість прикріплених файлів: {len(existing_paths)}\n\n"
            f"Файли договору прикріплено до цього листа та продубльовано в оперативному чаті «Оренда Електротранспорту — Штаб КП ОМЕТ».\n"
        )
        msg.attach(MIMEText(body, "plain", "utf-8"))

        for fp in existing_paths:
            safe_attach_name = sanitize_safe_filename(os.path.basename(fp))
            with open(fp, "rb") as f:
                part = MIMEBase("application", "octet-stream")
                part.set_payload(f.read())
                encoders.encode_base64(part)
                part.add_header("Content-Disposition", "attachment", filename=safe_attach_name)
                msg.attach(part)

        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.sendmail(SMTP_USER, [SMTP_LEGAL_EMAIL], msg.as_string())
        else:
            with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.sendmail(SMTP_USER, [SMTP_LEGAL_EMAIL], msg.as_string())

        logger.info(f"📧 Договір №{official_num} ({len(existing_paths)} файл.) успішно надіслано до Юрвідділу ({SMTP_LEGAL_EMAIL})")
        return True
    except Exception as exc:
        logger.error(f"❌ Помилка відправки договору №{contract_number} на email Юрвідділу: {exc}")
        return False
    finally:
        if cleanup_files:
            for fp in paths_list:
                try:
                    if fp and os.path.exists(fp):
                        os.remove(fp)
                except Exception:
                    pass
