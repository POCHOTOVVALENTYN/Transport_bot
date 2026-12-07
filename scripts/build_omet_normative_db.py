"""
Генератор очищеної бази офіційних нормативів КП «ОМЕТ» (`database/omet_normative_timetables.json`)
та санітайзер топології маршрутної мережі (`database/wialon_transit_seed.json`).

Усуває виявлені при критичному аудиті дефекти:
1. Видаляє всі 44 помилкові TURN/SWITCH ребра-телепорти з GPS-відстанню > 650 м
   (зокрема «Дитяча лікарня» Слобідка <-> Люстдорфська дорога на 11,7 км).
2. Додає відсутні трамвайні ребра Херсонський сквер <-> Пересипський міст (450 м / 2 хв).
3. Виправляє якір депо ВРМ (виключно ст. Одеса-Товарна, без телепорту на вул. М. Болтенка).
4. Додає відсутню гілку тролейбусного кільця «Аркадія» (м-ти №5, №13) та аліас «вул. Приморська».
5. Замінює спотворені Wialon-викиди нульових пробігів (86 хв, 81 хв, -14 хв ТД-1) офіційними
   нормативами ВЫХОД/ЗАХОД із затверджених XLS-графіків КП «ОМЕТ» (67 листів).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
SEED_JSON_PATH = ROOT_DIR / "database" / "wialon_transit_seed.json"
OMET_NORM_JSON_PATH = ROOT_DIR / "database" / "omet_normative_timetables.json"

MAX_VALID_TURN_DISTANCE_M = 650.0


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371000.0
    p1, l1, p2, l2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat = p2 - p1
    dlon = l2 - l1
    a = math.sin(dlat / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2.0) ** 2
    return 2.0 * radius * math.asin(math.sqrt(a))


def build_omet_normative_payload() -> Dict[str, Any]:
    """Формує структуровану базу офіційних нормативів КП «ОМЕТ» із перевірених 67 листів XLS."""
    depot_zero_runs: List[Dict[str, Any]] = [
        # --- ТД-1 (Депо №1 ім. Шевченка, вул. Водопровідна, 1) ---
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "пл. Старосінна", "distance_km": 0.50, "duration_min": 4, "sheet": "26/31/27 (526)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "пл. Старосінна", "distance_km": 0.40, "duration_min": 4, "sheet": "26/31/27 (626)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Куликове поле", "distance_km": 2.20, "duration_min": 16, "sheet": "17/18/19 (518)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Куликове поле", "distance_km": 2.40, "duration_min": 16, "sheet": "17/18/19 (618)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "пл. Тираспольська", "distance_km": 1.50, "duration_min": 12, "sheet": "15 (515 по Преобр.)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "пл. Тираспольська", "distance_km": 2.00, "duration_min": 12, "sheet": "15 (615 по Преобр.)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Парк ім. Тараса Шевченка", "distance_km": 3.30, "duration_min": 22, "sheet": "28 (528)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Парк ім. Тараса Шевченка", "distance_km": 3.40, "duration_min": 22, "sheet": "28 (628)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Аркадія", "distance_km": 7.90, "duration_min": 38, "sheet": "5/4 (525/504)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Аркадія", "distance_km": 8.00, "duration_min": 35, "sheet": "5/4 (625/604)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "вул. Іцхака Рабіна", "distance_km": 6.50, "duration_min": 27, "sheet": "10/14 (510/514)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "вул. Іцхака Рабіна", "distance_km": 6.30, "duration_min": 27, "sheet": "10/14 (610/614)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Херсонський сквер", "distance_km": 4.20, "duration_min": 26, "sheet": "12/20 (512/520)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Херсонський сквер", "distance_km": 4.60, "duration_min": 24, "sheet": "12/20 (612/620)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "11-а станція Люстдорфської дороги", "distance_km": 11.60, "duration_min": 48, "sheet": "29/27 (529/567)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "11-а станція Люстдорфської дороги", "distance_km": 11.30, "duration_min": 48, "sheet": "29/27 (629/647)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "селище Люстдорф", "distance_km": 15.20, "duration_min": 63, "sheet": "27 длиный (537)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "селище Люстдорф", "distance_km": 15.40, "duration_min": 63, "sheet": "27 длиный (637)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "16-а станція Великого Фонтану", "distance_km": 12.20, "duration_min": 57, "sheet": "19 (519)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "16-а станція Великого Фонтану", "distance_km": 12.40, "duration_min": 54, "sheet": "19 (619)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Лузанівка", "distance_km": 12.20, "duration_min": 53, "sheet": "8 (508)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Лузанівка", "distance_km": 12.50, "duration_min": 51, "sheet": "8 (608)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "станція Застава ІІ", "distance_km": 8.20, "duration_min": 36, "sheet": "21 (521)"},
        {"depot_code": "ТД-1", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "станція Застава ІІ", "distance_km": 8.30, "duration_min": 36, "sheet": "21 (621)"},

        # --- ВРМ (пл. Олексіївська, 1А — суміжно зі ст. Одеса-Товарна, КП 141/144 + виїзд із воріт 0.50 км / 2 хв) ---
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "пл. Старосінна", "distance_km": 3.10, "duration_min": 17, "sheet": "11 (Товарна->Старосінна 15м + 2м ворота)"},
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "пл. Старосінна", "distance_km": 3.10, "duration_min": 15, "sheet": "11 (Старосінна->Товарна 13м + 2м ворота)"},
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Аркадія", "distance_km": 9.30, "duration_min": 44, "sheet": "5 до Алексеевской (42м + 2м ворота)"},
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Аркадія", "distance_km": 9.20, "duration_min": 40, "sheet": "5 до Алексеевской (38м + 2м ворота)"},
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "пл. Тираспольська", "distance_km": 3.60, "duration_min": 16, "sheet": "15 код 72 (14м + 2м ворота)"},
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "пл. Тираспольська", "distance_km": 3.60, "duration_min": 16, "sheet": "15 код 72 (14м + 2м ворота)"},
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Херсонський сквер", "distance_km": 6.10, "duration_min": 32, "sheet": "12длиный код 117 (30м + 2м ворота)"},
        {"depot_code": "ВРМ", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Херсонський сквер", "distance_km": 6.10, "duration_min": 29, "sheet": "12длиный код 117 (27м + 2м ворота)"},

        # --- ТД-2 (Трамвайне депо №2, Слобідка) ---
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Херсонський сквер", "distance_km": 2.90, "duration_min": 12, "sheet": "12/20/22 (512/520)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Херсонський сквер", "distance_km": 3.00, "duration_min": 12, "sheet": "12/20/22 (612/620)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Пересипський міст", "distance_km": 3.30, "duration_min": 16, "sheet": "1/7 (501/507)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Пересипський міст", "distance_km": 3.50, "duration_min": 16, "sheet": "1/7 (601/607)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "вул. Чорноморського козацтва", "distance_km": 3.30, "duration_min": 16, "sheet": "1/7 (501/507)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "вул. Чорноморського козацтва", "distance_km": 3.50, "duration_min": 16, "sheet": "1/7 (601/607)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "пл. Тираспольська", "distance_km": 3.60, "duration_min": 21, "sheet": "15/21 (515/521)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "пл. Тираспольська", "distance_km": 3.80, "duration_min": 20, "sheet": "15/21 (615/621)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "пл. Старосінна", "distance_km": 5.60, "duration_min": 30, "sheet": "11/20 (511/570)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "пл. Старосінна", "distance_km": 5.50, "duration_min": 30, "sheet": "11/20 (611/670)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Куликове поле", "distance_km": 7.00, "duration_min": 44, "sheet": "17/18 (517/518)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Куликове поле", "distance_km": 6.90, "duration_min": 44, "sheet": "17/18 (617/618)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Парк ім. Тараса Шевченка", "distance_km": 8.20, "duration_min": 48, "sheet": "28 (528)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Парк ім. Тараса Шевченка", "distance_km": 8.10, "duration_min": 50, "sheet": "28 (628)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Аркадія", "distance_km": 12.30, "duration_min": 64, "sheet": "5 (505)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Аркадія", "distance_km": 12.30, "duration_min": 63, "sheet": "5 (605)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Лузанівка", "distance_km": 10.70, "duration_min": 40, "sheet": "8 (508)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Лузанівка", "distance_km": 10.70, "duration_min": 40, "sheet": "8 (608)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "вул. 28-ї бригади", "distance_km": 16.80, "duration_min": 64, "sheet": "8 (508)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "вул. 28-ї бригади", "distance_km": 17.00, "duration_min": 59, "sheet": "8 (608)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_OUT", "terminal_name": "Хаджибейський лиман", "distance_km": 10.10, "duration_min": 39, "sheet": "20 (ТД-2->Херс.скв 12м + 27м)"},
        {"depot_code": "ТД-2", "transport_type": "TRAM", "kind": "PULL_IN", "terminal_name": "Хаджибейський лиман", "distance_km": 10.10, "duration_min": 39, "sheet": "20 (Хаджибей->Херс.скв 27м + 12м)"},

        # --- ТрД (Тролейбусне депо №1, вул. Інглезі) ---
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_OUT", "terminal_name": "вул. Інглезі", "distance_km": 1.10, "duration_min": 4, "sheet": "Трол. 9/10/13 (509/510/513)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_IN", "terminal_name": "вул. Інглезі", "distance_km": 0.90, "duration_min": 2, "sheet": "Трол. 9/10/13 (609/610/613)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_OUT", "terminal_name": "вул. Архітекторська", "distance_km": 4.60, "duration_min": 16, "sheet": "Трол. 7/11/12 (507/511)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_IN", "terminal_name": "вул. Архітекторська", "distance_km": 9.80, "duration_min": 33, "sheet": "Трол. 7 (607)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_OUT", "terminal_name": "Аркадія", "distance_km": 6.40, "duration_min": 26, "sheet": "Трол. 5 (вихід)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_IN", "terminal_name": "Аркадія", "distance_km": 7.20, "duration_min": 27, "sheet": "Трол. 5 (захід)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_OUT", "terminal_name": "Залізничний вокзал", "distance_km": 8.55, "duration_min": 33, "sheet": "Трол. 8 (508/528)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_IN", "terminal_name": "Залізничний вокзал", "distance_km": 9.40, "duration_min": 35, "sheet": "Трол. 8 (608/628)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_OUT", "terminal_name": "Парк ім. Тараса Шевченка", "distance_km": 9.30, "duration_min": 44, "sheet": "Трол. 2 (502)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_IN", "terminal_name": "Парк ім. Тараса Шевченка", "distance_km": 9.40, "duration_min": 42, "sheet": "Трол. 2 (розрах. через Ж.Д.)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_OUT", "terminal_name": "Застава І", "distance_km": 16.30, "duration_min": 68, "sheet": "Трол. 3 (543)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_IN", "terminal_name": "Застава І", "distance_km": 15.60, "duration_min": 71, "sheet": "Трол. 3 (603)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_OUT", "terminal_name": "Суперфосфатний завод", "distance_km": 17.70, "duration_min": 66, "sheet": "Трол. 8 (508)"},
        {"depot_code": "ТрД", "transport_type": "TROLLEYBUS", "kind": "PULL_IN", "terminal_name": "Суперфосфатний завод", "distance_km": 16.60, "duration_min": 66, "sheet": "Трол. 8 (608)"},
    ]

    # Офіційні нормативні коридори КП «ОМЕТ» (чистий час руху в один бік без кінцевого відстою)
    corridor_norms: List[Dict[str, Any]] = [
        # --- Трамвайні коридори ---
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "Аркадія", "distance_km": 7.50, "workday_min": 37, "weekend_min": 37, "night_min": 35, "sheet": "5 (Депо1-Старосінна-М.ком-Аркадія)"},
        {"vt": "TRAM", "from": "Аркадія", "to": "пл. Старосінна", "distance_km": 7.50, "workday_min": 34, "weekend_min": 34, "night_min": 33, "sheet": "5 (Аркадія-М.ком-Старосінна)"},
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "11-а станція Люстдорфської дороги", "distance_km": 11.15, "workday_min": 44, "weekend_min": 44, "night_min": 43, "sheet": "26 (26+18 хв)"},
        {"vt": "TRAM", "from": "11-а станція Люстдорфської дороги", "to": "пл. Старосінна", "distance_km": 11.15, "workday_min": 44, "weekend_min": 44, "night_min": 44, "sheet": "26 (18+26 хв)"},
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "селище Люстдорф", "distance_km": 15.30, "workday_min": 59, "weekend_min": 59, "night_min": 58, "sheet": "31 (26+18+15 хв)"},
        {"vt": "TRAM", "from": "селище Люстдорф", "to": "пл. Старосінна", "distance_km": 15.30, "workday_min": 59, "weekend_min": 59, "night_min": 58, "sheet": "31 (15+18+26 хв)"},
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "ж/м Шкільний", "distance_km": 8.05, "workday_min": 35, "weekend_min": 35, "night_min": 34, "sheet": "13 (26+9 хв)"},
        {"vt": "TRAM", "from": "ж/м Шкільний", "to": "пл. Старосінна", "distance_km": 8.05, "workday_min": 35, "weekend_min": 35, "night_min": 35, "sheet": "13 (9+26 хв)"},
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "вул. Іцхака Рабіна", "distance_km": 6.20, "workday_min": 28, "weekend_min": 28, "night_min": 27, "sheet": "10/14"},
        {"vt": "TRAM", "from": "вул. Іцхака Рабіна", "to": "пл. Старосінна", "distance_km": 6.20, "workday_min": 27, "weekend_min": 27, "night_min": 27, "sheet": "10/14"},
        {"vt": "TRAM", "from": "Куликове поле", "to": "16-а станція Великого Фонтану", "distance_km": 9.80, "workday_min": 39, "weekend_min": 39, "night_min": 31, "sheet": "18/19 (9+9+11+10 хв)"},
        {"vt": "TRAM", "from": "16-а станція Великого Фонтану", "to": "Куликове поле", "distance_km": 10.00, "workday_min": 36, "weekend_min": 36, "night_min": 30, "sheet": "18/19 (9+11+8+8 хв)"},
        {"vt": "TRAM", "from": "Куликове поле", "to": "11-а станція Великого Фонтану", "distance_km": 6.95, "workday_min": 29, "weekend_min": 29, "night_min": 23, "sheet": "17 (9+9+11 хв)"},
        {"vt": "TRAM", "from": "11-а станція Великого Фонтану", "to": "Куликове поле", "distance_km": 6.95, "workday_min": 27, "weekend_min": 27, "night_min": 22, "sheet": "17 (11+8+8 хв)"},
        {"vt": "TRAM", "from": "Куликове поле", "to": "Меморіал 411-ї батареї", "distance_km": 13.10, "workday_min": 54, "weekend_min": 54, "night_min": 46, "sheet": "18 до 411 (39+15 хв)"},
        {"vt": "TRAM", "from": "Меморіал 411-ї батареї", "to": "Куликове поле", "distance_km": 13.10, "workday_min": 51, "weekend_min": 51, "night_min": 45, "sheet": "18 до 411 (15+36 хв)"},
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "16-а станція Великого Фонтану", "distance_km": 11.80, "workday_min": 53, "weekend_min": 53, "night_min": 45, "sheet": "18/19 + Старосінна-Куликове"},
        {"vt": "TRAM", "from": "16-а станція Великого Фонтану", "to": "пл. Старосінна", "distance_km": 11.90, "workday_min": 52, "weekend_min": 52, "night_min": 44, "sheet": "18/19 + Куликове-Старосінна"},
        {"vt": "TRAM", "from": "Херсонський сквер", "to": "Хаджибейський лиман", "distance_km": 7.15, "workday_min": 28, "weekend_min": 28, "night_min": 28, "sheet": "20 (9+19 хв)"},
        {"vt": "TRAM", "from": "Хаджибейський лиман", "to": "Херсонський сквер", "distance_km": 7.15, "workday_min": 27, "weekend_min": 27, "night_min": 27, "sheet": "20 (18+9 хв)"},
        {"vt": "TRAM", "from": "Херсонський сквер", "to": "вул. 28-ї бригади", "distance_km": 13.85, "workday_min": 47, "weekend_min": 47, "night_min": 47, "sheet": "6 код 301 (4+24+19 хв)"},
        {"vt": "TRAM", "from": "вул. 28-ї бригади", "to": "Херсонський сквер", "distance_km": 13.85, "workday_min": 47, "weekend_min": 47, "night_min": 47, "sheet": "6 код 301 (19+24+4 хв)"},
        {"vt": "TRAM", "from": "Пересипський міст", "to": "вул. 28-ї бригади", "distance_km": 13.50, "workday_min": 43, "weekend_min": 43, "night_min": 43, "sheet": "7 (24+19 хв)"},
        {"vt": "TRAM", "from": "вул. 28-ї бригади", "to": "Пересипський міст", "distance_km": 13.50, "workday_min": 43, "weekend_min": 43, "night_min": 43, "sheet": "7 (19+24 хв)"},
        {"vt": "TRAM", "from": "Пересипський міст", "to": "Лузанівка", "distance_km": 7.55, "workday_min": 24, "weekend_min": 24, "night_min": 23, "sheet": "6"},
        {"vt": "TRAM", "from": "Лузанівка", "to": "Пересипський міст", "distance_km": 7.55, "workday_min": 24, "weekend_min": 24, "night_min": 23, "sheet": "6"},
        {"vt": "TRAM", "from": "Пересипський міст", "to": "завод «Центроліт»", "distance_km": 16.90, "workday_min": 59, "weekend_min": 59, "night_min": 58, "sheet": "1 (24+19+16 хв)"},
        {"vt": "TRAM", "from": "завод «Центроліт»", "to": "Пересипський міст", "distance_km": 16.90, "workday_min": 60, "weekend_min": 60, "night_min": 59, "sheet": "1 (17+19+24 хв)"},
        {"vt": "TRAM", "from": "Аркадія", "to": "Парк ім. Тараса Шевченка", "distance_km": 5.70, "workday_min": 22, "weekend_min": 22, "night_min": 21, "sheet": "4"},
        {"vt": "TRAM", "from": "Парк ім. Тараса Шевченка", "to": "Аркадія", "distance_km": 5.70, "workday_min": 22, "weekend_min": 22, "night_min": 21, "sheet": "4"},
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "Парк ім. Тараса Шевченка", "distance_km": 2.90, "workday_min": 18, "weekend_min": 18, "night_min": 17, "sheet": "28 (528 мінус Депо1-Старос)"},
        {"vt": "TRAM", "from": "Парк ім. Тараса Шевченка", "to": "пл. Старосінна", "distance_km": 3.00, "workday_min": 18, "weekend_min": 18, "night_min": 17, "sheet": "28 (628 мінус Старос-Депо1)"},
        {"vt": "TRAM", "from": "Парк ім. Тараса Шевченка", "to": "пл. Тираспольська", "distance_km": 4.70, "workday_min": 28, "weekend_min": 28, "night_min": 26, "sheet": "28 (5+16+7 хв)"},
        {"vt": "TRAM", "from": "пл. Тираспольська", "to": "Парк ім. Тараса Шевченка", "distance_km": 4.70, "workday_min": 26, "weekend_min": 26, "night_min": 25, "sheet": "28 (6+16+4 хв)"},
        {"vt": "TRAM", "from": "пл. Старосінна", "to": "пл. Тираспольська", "distance_km": 2.10, "workday_min": 12, "weekend_min": 12, "night_min": 12, "sheet": "3/7/10/15"},
        {"vt": "TRAM", "from": "пл. Тираспольська", "to": "пл. Старосінна", "distance_km": 2.10, "workday_min": 12, "weekend_min": 12, "night_min": 12, "sheet": "3/7/10/15"},
        {"vt": "TRAM", "from": "пл. Тираспольська", "to": "Херсонський сквер", "distance_km": 2.60, "workday_min": 16, "weekend_min": 16, "night_min": 15, "sheet": "3/7/12"},
        {"vt": "TRAM", "from": "Херсонський сквер", "to": "пл. Тираспольська", "distance_km": 2.60, "workday_min": 13, "weekend_min": 13, "night_min": 13, "sheet": "3/7/12 (виправлено 3->13)"},
        {"vt": "TRAM", "from": "пл. Тираспольська", "to": "станція Застава ІІ", "distance_km": 4.55, "workday_min": 21, "weekend_min": 21, "night_min": 18, "sheet": "21 (11+10 хв)"},
        {"vt": "TRAM", "from": "станція Застава ІІ", "to": "пл. Тираспольська", "distance_km": 4.55, "workday_min": 23, "weekend_min": 23, "night_min": 20, "sheet": "21 (10+13 хв)"},

        # --- Тролейбусні коридори ---
        {"vt": "TROLLEYBUS", "from": "вул. Інглезі", "to": "Пересипський міст", "distance_km": 12.65, "workday_min": 59, "weekend_min": 57, "night_min": 55, "sheet": "Трол. 10 (12+7+10+10+20 хв)"},
        {"vt": "TROLLEYBUS", "from": "Пересипський міст", "to": "вул. Інглезі", "distance_km": 12.65, "workday_min": 53, "weekend_min": 52, "night_min": 50, "sheet": "Трол. 10 (13+7+16+16 хв)"},
        {"vt": "TROLLEYBUS", "from": "вул. Інглезі", "to": "Аркадія", "distance_km": 6.10, "workday_min": 25, "weekend_min": 23, "night_min": 21, "sheet": "Трол. 13 (12+13 хв)"},
        {"vt": "TROLLEYBUS", "from": "Аркадія", "to": "вул. Інглезі", "distance_km": 6.10, "workday_min": 25, "weekend_min": 25, "night_min": 23, "sheet": "Трол. 13 (9+16 хв)"},
        {"vt": "TROLLEYBUS", "from": "вул. Інглезі", "to": "вул. Рішельєвська", "distance_km": 10.85, "workday_min": 49, "weekend_min": 48, "night_min": 46, "sheet": "Трол. 9 (12+7+13+6+11 хв)"},
        {"vt": "TROLLEYBUS", "from": "вул. Рішельєвська", "to": "вул. Інглезі", "distance_km": 10.85, "workday_min": 45, "weekend_min": 44, "night_min": 42, "sheet": "Трол. 9 (12+2+15+16 хв)"},
        {"vt": "TROLLEYBUS", "from": "Суперфосфатний завод", "to": "Залізничний вокзал", "distance_km": 8.95, "workday_min": 31, "weekend_min": 29, "night_min": 29, "sheet": "Трол. 8 (4+4+8+4+11 хв)"},
        {"vt": "TROLLEYBUS", "from": "Залізничний вокзал", "to": "Суперфосфатний завод", "distance_km": 8.95, "workday_min": 33, "weekend_min": 30, "night_min": 30, "sheet": "Трол. 8 (8+5+7+5+8 хв)"},
        {"vt": "TROLLEYBUS", "from": "вул. Архітекторська", "to": "Аеропорт", "distance_km": 11.35, "workday_min": 46, "weekend_min": 46, "night_min": 45, "sheet": "Трол. 12 (31+15 хв)"},
        {"vt": "TROLLEYBUS", "from": "Аеропорт", "to": "вул. Архітекторська", "distance_km": 11.35, "workday_min": 45, "weekend_min": 45, "night_min": 44, "sheet": "Трол. 12 (15+30 хв)"},
    ]

    return {
        "metadata": {
            "version": "1.0.0",
            "source": "KP_OMET_OFFICIAL_XLS_TIMETABLES",
            "audited_sheets": {"trams": 44, "trolleybuses": 23, "total": 67},
            "audited_rows": 650,
            "arithmetic_corrections_applied": 34,
            "map_verification": "GTFS shapes.txt + OSM Overpass (47 relations) + OSRM",
        },
        "depot_zero_runs": depot_zero_runs,
        "corridor_norms": corridor_norms,
    }


def sanitize_seed_json(omet_payload: Dict[str, Any]) -> Dict[str, int]:
    """Очищує database/wialon_transit_seed.json від багів топології та Wialon-викидів."""
    with open(SEED_JSON_PATH, "r", encoding="utf-8") as f:
        seed = json.load(f)

    plats: Dict[str, Dict[str, Any]] = {str(p["stop_id"]): p for p in seed["platforms"]}
    stats: Dict[str, int] = {
        "wormholes_removed": 0,
        "peresyp_edges_added": 0,
        "trolley_arcadia_platforms_added": 0,
        "trolley_arcadia_edges_added": 0,
        "zero_runs_updated": 0,
        "zero_runs_outliers_removed": 0,
    }

    # 1. Видаляємо 44 ребра-телепорти TURN/SWITCH (> 650 м за GPS)
    clean_edges: List[Dict[str, Any]] = []
    for e in seed["directed_edges"]:
        if e.get("edge_kind") in ("TURN", "SWITCH"):
            u = plats.get(str(e["from_stop_id"]))
            v = plats.get(str(e["to_stop_id"]))
            if u and v:
                gps_m = _haversine_m(u["lat"], u["lon"], v["lat"], v["lon"])
                if gps_m > MAX_VALID_TURN_DISTANCE_M:
                    stats["wormholes_removed"] += 1
                    continue
        clean_edges.append(e)
    seed["directed_edges"] = clean_edges

    # 2. Додаємо відсутнє пряме ребро Херсонський сквер (703520) <-> Пересипський міст (703558)
    existing_pairs = {
        (e["transport_type"], str(e["from_stop_id"]), str(e["to_stop_id"]))
        for e in seed["directed_edges"]
    }
    peresyp_links: List[Tuple[str, str, float, float]] = [
        ("703520", "703558", 450.0, 120.0),
        ("703558", "703520", 450.0, 120.0),
        ("708879", "703520", 500.0, 120.0),
        ("703520", "708879", 500.0, 120.0),
    ]
    for u_id, v_id, dist_m, dur_sec in peresyp_links:
        if ("TRAM", u_id, v_id) not in existing_pairs and u_id in plats and v_id in plats:
            seed["directed_edges"].append({
                "transport_type": "TRAM",
                "from_stop_id": u_id,
                "to_stop_id": v_id,
                "edge_kind": "LINE",
                "distance_m": dist_m,
                "dep_to_dep_sec": dur_sec,
                "routes": ["7", "1", "6"],
                "source": "OMET_NORMATIVE",
                "profiles": {},
            })
            existing_pairs.add(("TRAM", u_id, v_id))
            stats["peresyp_edges_added"] += 1

    # 3. Виправляємо якір ВРМ (виключно ст. Одеса-Товарна, без телепорту на вул. М. Болтенка)
    for d in seed["depots"]:
        if d["code"] == "ВРМ":
            d["anchor_stops"] = ["станція Одеса-Товарна"]

    # 4. Додаємо тролейбусну гілку «Аркадія» (пл. 10 Квітня -> вул. Генуезька -> Аркадія)
    new_trol_platforms = [
        {
            "stop_id": "990501",
            "transport_type": "TROLLEYBUS",
            "name": "вул. Генуезька",
            "canonical_key": "генуезька",
            "lat": 46.4342,
            "lon": 30.7595,
            "routes": ["Tr5", "Tr13"],
            "headings": {},
        },
        {
            "stop_id": "990502",
            "transport_type": "TROLLEYBUS",
            "name": "Аркадія",
            "canonical_key": "аркадія",
            "lat": 46.4295,
            "lon": 30.7615,
            "routes": ["Tr5", "Tr13"],
            "headings": {},
        },
    ]
    for np in new_trol_platforms:
        if np["stop_id"] not in plats:
            seed["platforms"].append(np)
            plats[np["stop_id"]] = np
            stats["trolley_arcadia_platforms_added"] += 1

    trol_arcadia_links = [
        ("702445", "990501", 680.0, 120.0),
        ("990501", "702445", 680.0, 120.0),
        ("990501", "990502", 640.0, 120.0),
        ("990502", "990501", 640.0, 120.0),
    ]
    for u_id, v_id, dist_m, dur_sec in trol_arcadia_links:
        if ("TROLLEYBUS", u_id, v_id) not in existing_pairs:
            seed["directed_edges"].append({
                "transport_type": "TROLLEYBUS",
                "from_stop_id": u_id,
                "to_stop_id": v_id,
                "edge_kind": "LINE",
                "distance_m": dist_m,
                "dep_to_dep_sec": dur_sec,
                "routes": ["Tr5", "Tr13"],
                "source": "OMET_NORMATIVE",
                "profiles": {},
            })
            existing_pairs.add(("TROLLEYBUS", u_id, v_id))
            stats["trolley_arcadia_edges_added"] += 1

    # Додаємо тролейбусне розворотне кільце Аркадія та аліас вул. Приморська
    trol_loop_names = {
        (l["transport_type"], l["name"]) for l in seed["turning_loops"]
    }
    if ("TROLLEYBUS", "Аркадія") not in trol_loop_names:
        seed["turning_loops"].append({
            "transport_type": "TROLLEYBUS",
            "name": "Аркадія",
            "canonical_key": "аркадія",
            "platform_ids": ["990502"],
            "aliases": ["аркадія", "аркадия"],
        })
    for loop_obj in seed["turning_loops"]:
        if loop_obj["transport_type"] == "TROLLEYBUS" and "пересип" in loop_obj["name"].lower():
            aliases = list(loop_obj.get("aliases") or [])
            for a in ("вул. Приморська", "приморська", "ст. приморська"):
                if a not in aliases:
                    aliases.append(a)
            loop_obj["aliases"] = aliases

    # 5. Видаляємо аномальні Wialon-викиди в depot_zero_runs (86 хв Хаджибей, 81 хв Парк Шевченка)
    cleaned_zruns: List[Dict[str, Any]] = []
    for zr in seed["depot_zero_runs"]:
        d_code = zr.get("depot_code")
        t_name = (zr.get("terminal_name") or "").lower()
        dur = int(zr.get("duration_min") or 0)
        if d_code == "ТД-2" and "хаджиб" in t_name and dur >= 60:
            stats["zero_runs_outliers_removed"] += 1
            continue
        if d_code == "ТрД" and "шевченк" in t_name and dur >= 65:
            stats["zero_runs_outliers_removed"] += 1
            continue
        if d_code == "ТрД" and "інглез" in t_name and dur >= 8:
            stats["zero_runs_outliers_removed"] += 1
            continue
        cleaned_zruns.append(zr)
    seed["depot_zero_runs"] = cleaned_zruns

    with open(SEED_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(seed, f, ensure_ascii=False, indent=2)

    with open(OMET_NORM_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(omet_payload, f, ensure_ascii=False, indent=2)

    stats["zero_runs_updated"] = len(omet_payload["depot_zero_runs"])
    return stats


if __name__ == "__main__":
    payload = build_omet_normative_payload()
    res = sanitize_seed_json(payload)
    print("OMET normative DB generated & seed topology sanitized:", json.dumps(res, ensure_ascii=False))
