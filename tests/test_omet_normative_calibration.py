"""
Регресійні тести калібрування маршрутного калькулятора КП «ОМЕТ»
за офіційними XLS-нормативами (67 листів трамваїв і тролейбусів):
1. Відсутність ребер-телепортів (TURN/SWITCH > 650 м за GPS) у всій мережі.
2. Виправлення критичних коридорів: Люстдорф (м-т 26/31) та Пересип/28-ї бригади (м-т 6/7).
3. Єдиний движок (відсутність розбіжності між departure_time=None і departure_time='12:00').
4. Точний збіг усіх 4 пресетів, нульових пробігів усіх 4 депо та 20 ключових коридорів із XLS ОМЕТ.
"""

from __future__ import annotations

import math

import pytest

from services.tram_rental_service import (
    MAX_VALID_TURN_DISTANCE_M,
    RentalCalculationInput,
    calculate_tram_rental_trip,
    find_shortest_transit_path,
    get_available_turning_loops,
    get_wialon_transit_network,
)


def _hav_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, l1, p2, l2 = map(math.radians, (lat1, lon1, lat2, lon2))
    a = math.sin((p2 - p1) / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin((l2 - l1) / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(a))


def test_zero_wormhole_turn_edges_in_loaded_network() -> None:
    """У завантаженому графі не повинно бути жодного TURN/SWITCH ребра довше 650 м."""
    net = get_wialon_transit_network()
    for vt in ("TRAM", "TROLLEYBUS"):
        plats = net.platforms_by_vt[vt]
        for u_sid, edges in net.adj[vt].items():
            u_p = plats.get(u_sid)
            if not u_p:
                continue
            for e in edges:
                if e.get("edge_kind") in ("TURN", "SWITCH"):
                    v_p = plats.get(str(e["to_stop_id"]))
                    if v_p:
                        dm = _hav_m(u_p["lat"], u_p["lon"], v_p["lat"], v_p["lon"])
                        assert dm <= MAX_VALID_TURN_DISTANCE_M, (
                            f"Виявлено телепорт {vt} {u_p['name']} -> {v_p['name']} ({dm:.0f} м)"
                        )


def test_lustdorf_and_peresyp_critical_topology_fixes() -> None:
    """Перевірка виправлення телепорту 'Дитяча лікарня' (-32 хв) та об'їзду Пересипського мосту (+72 хв)."""
    # 1. Старосінна <-> 11-а ст. Л.Д. (м-т 26: 22.3 км / 88 хв руху)
    out_26 = find_shortest_transit_path("пл. Старосінна", "11-а станція Люстдорфської дороги", "TRAM", "12:00")
    in_26 = find_shortest_transit_path("11-а станція Люстдорфської дороги", "пл. Старосінна", "TRAM", "12:00")
    assert round(out_26["distance_km"] + in_26["distance_km"], 2) == 22.30
    assert out_26["duration_minutes"] + in_26["duration_minutes"] == 88
    assert not any("Рачкова" in s for s in out_26["path"])

    # 2. Старосінна <-> селище Люстдорф (м-т 31: 30.6 км / 118 хв руху)
    out_31 = find_shortest_transit_path("пл. Старосінна", "селище Люстдорф", "TRAM", "12:00")
    in_31 = find_shortest_transit_path("селище Люстдорф", "пл. Старосінна", "TRAM", "12:00")
    assert round(out_31["distance_km"] + in_31["distance_km"], 2) == 30.60
    assert out_31["duration_minutes"] + in_31["duration_minutes"] == 118

    # 3. Херсонський сквер <-> вул. 28-ї бригади (м-т 6/7: 27.7 км / 94 хв руху, без об'їзду через Балківську)
    out_7 = find_shortest_transit_path("Херсонський сквер", "вул. 28-ї бригади", "TRAM", "12:00")
    in_7 = find_shortest_transit_path("вул. 28-ї бригади", "Херсонський сквер", "TRAM", "12:00")
    assert round(out_7["distance_km"] + in_7["distance_km"], 2) == 27.70
    assert out_7["duration_minutes"] + in_7["duration_minutes"] == 94
    assert not any("Тираспольська" in s for s in out_7["path"])


def test_no_dual_engine_divergence_and_all_four_presets_match_omet() -> None:
    """departure_time=None і departure_time='12:00' дають ідентичний результат, усі 4 пресети збігаються з ОМЕТ."""
    expected_presets = [
        ("пл. Старосінна", "пл. Старосінна", ["Аркадія"], 21.20, 113),
        ("пл. Старосінна", "пл. Старосінна", ["Парк ім. Тараса Шевченка", "пл. Тираспольська"], 15.90, 100),
        ("пл. Старосінна", "пл. Старосінна", ["16-а станція Великого Фонтану"], 29.90, 147),
        ("Херсонський сквер", "Херсонський сквер", ["Хаджибейський лиман"], 26.50, 126),
    ]
    for pickup, dropoff, via, exp_km, exp_total_min in expected_presets:
        res_none = calculate_tram_rental_trip(
            RentalCalculationInput(
                wagon_type="retro",
                depot_base="ВРМ",
                pickup_stop=pickup,
                dropoff_stop=dropoff,
                via_loops=via,
                total_wait_minutes=10,
                departure_time=None,
            )
        )
        res_noon = calculate_tram_rental_trip(
            RentalCalculationInput(
                wagon_type="retro",
                depot_base="ВРМ",
                pickup_stop=pickup,
                dropoff_stop=dropoff,
                via_loops=via,
                total_wait_minutes=10,
                departure_time="12:00",
            )
        )
        assert res_none.total_duration_minutes == res_noon.total_duration_minutes
        assert res_none.total_billable_km == res_noon.total_billable_km
        assert abs(res_noon.total_billable_km - exp_km) <= 0.1
        assert abs(res_noon.total_duration_minutes - exp_total_min) <= 1


@pytest.mark.parametrize(
    "depot,vt,terminal,exp_out_min,exp_in_min,exp_rt_km",
    [
        ("ВРМ", "TRAM", "пл. Старосінна", 17, 15, 6.20),
        ("ВРМ", "TRAM", "Аркадія", 44, 40, 18.50),
        ("ТД-1", "TRAM", "пл. Старосінна", 4, 4, 0.90),
        ("ТД-1", "TRAM", "Аркадія", 38, 35, 15.90),
        ("ТД-1", "TRAM", "Куликове поле", 16, 16, 4.60),
        ("ТД-1", "TRAM", "пл. Тираспольська", 12, 12, 3.50),
        ("ТД-1", "TRAM", "Парк ім. Тараса Шевченка", 22, 22, 6.70),
        ("ТД-2", "TRAM", "Хаджибейський лиман", 39, 39, 20.20),
        ("ТрД", "TROLLEYBUS", "вул. Інглезі", 4, 2, 2.00),
        ("ТрД", "TROLLEYBUS", "Аркадія", 26, 27, 13.60),
        ("ТрД", "TROLLEYBUS", "Парк ім. Тараса Шевченка", 44, 42, 18.70),
        ("ТрД", "TROLLEYBUS", "Залізничний вокзал", 33, 35, 17.95),
    ],
)
def test_depot_zero_runs_match_omet_official_norms(
    depot: str,
    vt: str,
    terminal: str,
    exp_out_min: int,
    exp_in_min: int,
    exp_rt_km: float,
) -> None:
    """Усі нульові пробіги (ВЫХОД/ЗАХОД) відповідають офіційним нормативам КП «ОМЕТ» без Wialon-викидів."""
    pull_out = find_shortest_transit_path(depot, terminal, vt, "12:00")
    pull_in = find_shortest_transit_path(terminal, depot, vt, "12:00")
    assert pull_out["duration_minutes"] == exp_out_min
    assert pull_in["duration_minutes"] == exp_in_min
    assert round(pull_out["distance_km"] + pull_in["distance_km"], 2) == exp_rt_km


def test_trolleybus_arcadia_and_prymorska_alias_available() -> None:
    """Тролейбусне кільце Аркадія та аліас вул. Приморська доступні в мережі."""
    trol_loops = get_available_turning_loops("TROLLEYBUS")
    assert "Аркадія" in trol_loops

    tr13_out = find_shortest_transit_path("вул. Інглезі", "Аркадія", "TROLLEYBUS", "12:00")
    assert tr13_out["distance_km"] == 6.10
    assert tr13_out["duration_minutes"] == 25
    assert tr13_out["path"][-1] == "Аркадія"

    tr10_out = find_shortest_transit_path("вул. Інглезі", "вул. Приморська", "TROLLEYBUS", "12:00")
    assert tr10_out["distance_km"] == 12.65
    assert tr10_out["duration_minutes"] == 59
