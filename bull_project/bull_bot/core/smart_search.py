import time
import asyncio
from datetime import datetime
from typing import Dict, List, Tuple
import re

from bull_project.bull_bot.core.google_sheets.client import (
    get_accessible_tables, get_sheet_names, load_packages_from_sheet
)

SHEETS_CACHE: Dict[str, Tuple[float, List[str]]] = {}
SHEETS_TTL = 60  # короткий TTL: новые листы подхватываются без перезапуска
DATE_CACHE: Dict[str, Tuple[float, List[dict]]] = {}
DATE_TTL = 60  

# Паузы между повторами чтения Google (лимит запросов считается за минуту)
RETRY_DELAYS = (2, 5, 10, 20)


async def _read_with_retry(what: str, read, empty_is_error: bool = False):
    """Повторяет чтение при ошибке Google; если не вышло — бросает исключение."""
    for delay in (*RETRY_DELAYS, None):
        try:
            result = read()
            if result or not empty_is_error:
                return result
            error = RuntimeError("пустой ответ")
        except Exception as e:
            error = e
        if delay is None:
            raise RuntimeError(f"{what}: {error}")
        print(f"⏳ Google не ответил ({what}): {error}. Повтор через {delay} с")
        await asyncio.sleep(delay)


_DATE_RANGE_RX = re.compile(r"^\s*\d{1,2}[./]\d{1,2}\s*[-–—]\s*\d{1,2}[./]\d{1,2}\s*")
_DATE_RX = re.compile(r"^\s*\d{1,2}[./]\d{1,2}\s*")
_BLOCKED_PREFIXES = ("ALA-JED", "BUS", "JED", "ALA", "MAD", "NQZ",
                     "GUIDE", "MANAGER", "ГИД", "МЕНЕДЖЕР")

def _normalize_pkg_title(name: str) -> str:
    base = (name or "").split("[", 1)[0].strip()
    if not base:
        return ""
    base = _DATE_RANGE_RX.sub("", base)
    base = _DATE_RX.sub("", base)
    return base.strip().upper()

def _is_blocked_package(name: str) -> bool:
    title = _normalize_pkg_title(name)
    if not title:
        return True
    return any(title.startswith(prefix) for prefix in _BLOCKED_PREFIXES)

def _norm_ddmm(s: str) -> str:
    s = (s or "").strip().replace("/", ".").replace(",", ".")
    parts = s.split(".")
    if len(parts) < 2:
        return s
    dd = parts[0].zfill(2)[:2]
    mm = parts[1].zfill(2)[:2]
    return f"{dd}.{mm}"

_MONTHS = {
    "JANUARY": 1, "FEBRUARY": 2, "MARCH": 3, "APRIL": 4, "MAY": 5, "JUNE": 6,
    "JULY": 7, "AUGUST": 8, "SEPTEMBER": 9, "OCTOBER": 10, "NOVEMBER": 11, "DECEMBER": 12,
    "ЯНВАРЬ": 1, "ФЕВРАЛЬ": 2, "МАРТ": 3, "АПРЕЛЬ": 4, "МАЙ": 5, "ИЮНЬ": 6,
    "ИЮЛЬ": 7, "АВГУСТ": 8, "СЕНТЯБРЬ": 9, "ОКТЯБРЬ": 10, "НОЯБРЬ": 11, "ДЕКАБРЬ": 12,
}
_YEAR_RX = re.compile(r"(20\d{2})")


def _table_is_past(t_name: str, now: datetime) -> bool:
    """
    True, если таблица целиком в прошлом: 'JANUARY 2026' при текущем ноябре 2026.
    Берём последний месяц из названия ('JUNE-JULY-AUGUST 2026/27' → август)
    и первый 4-значный год. Без месяца в названии (RAMADAN-2026) — не отсекаем.
    """
    upper = (t_name or "").upper()
    year_m = _YEAR_RX.search(upper)
    months = [num for name, num in _MONTHS.items() if re.search(rf"\b{name}\b", upper)]
    if not year_m or not months:
        return False
    return (int(year_m.group(1)), max(months)) < (now.year, now.month)


async def _get_target_tables_current_next_year(force: bool = False) -> Dict[str, str]:
    now = datetime.now()
    years = [str(now.year), str(now.year + 1)]
    all_tables = await _read_with_retry(
        "список таблиц", lambda: get_accessible_tables(use_cache=not force), empty_is_error=True
    )

    target = {}
    for t_name, t_id in all_tables.items():
        if any(y in t_name for y in years) and not _table_is_past(t_name, now):
            target[t_name] = t_id

    return target

async def _get_sheet_names_cached(table_id: str, force: bool = False) -> List[str]:
    ts, cached = SHEETS_CACHE.get(table_id, (0, []))
    if (not force) and cached and (time.time() - ts < SHEETS_TTL):
        return cached

    names = await _read_with_retry(
        "список листов", lambda: get_sheet_names(table_id), empty_is_error=True
    )
    SHEETS_CACHE[table_id] = (time.time(), names or [])
    # маленькая пауза против 429
    await asyncio.sleep(0.3)
    return names or []

def _date_variants(date_part: str) -> List[str]:
    """Варианты написания даты: 07.03, 7.03, 07.3, 7.3 (без дублей)."""
    parts = date_part.split(".")
    if len(parts) != 2:
        return [date_part]

    dd, mm = parts
    try:
        variants = [
            f"{dd}.{mm}",
            f"{int(dd)}.{mm}",
            f"{dd}.{int(mm)}",
            f"{int(dd)}.{int(mm)}",
        ]
    except ValueError:
        return [date_part]

    seen = set()
    return [v for v in variants if not (v in seen or seen.add(v))]


async def _collect_raw_packages(
    target_tables: Dict[str, str],
    date_part: str,
    force_sheets: bool,
) -> Tuple[List[dict], bool]:
    """
    Собирает пакеты со всех листов, начинающихся с нужной даты.
    Второе значение — False, если какой-то лист прочитать не удалось.
    """
    complete = True
    temp_collected: List[dict] = []
    date_variants = _date_variants(date_part)
    print(f"🔎 [DEBUG] Варианты даты для поиска: {date_variants} (force_sheets={force_sheets})")

    for t_name, t_id in target_tables.items():
        try:
            sheet_names = await _get_sheet_names_cached(t_id, force=force_sheets)
            print(f"📋 [DEBUG] Таблица '{t_name}': {len(sheet_names)} листов")
            print(f"   Первые 10 листов: {sheet_names[:10]}")

            matched = []
            for sheet_name in sheet_names:
                clean = (sheet_name or "").strip()
                for variant in date_variants:
                    # '06.1' не должно совпадать с '06.12-…' — после даты не цифра
                    if re.match(rf"{re.escape(variant)}(?!\d)", clean):
                        matched.append(sheet_name)
                        print(f"✅ [DEBUG] Найден лист: '{sheet_name}' (совпадает с '{variant}')")
                        break

            if not matched:
                print(f"⚠️ [DEBUG] Нет совпадений в таблице '{t_name}'")
                continue

            for sheet_name in matched:
                await asyncio.sleep(0.1)  # микро-пауза
                try:
                    packages_map = await _read_with_retry(
                        f"лист {sheet_name}", lambda: load_packages_from_sheet(t_id, sheet_name)
                    )
                except Exception as e:
                    print(f"❌ Лист '{sheet_name}' пропущен: {e}")
                    complete = False
                    continue

                if not packages_map:
                    continue

                for _, pkg_name in packages_map.items():
                    # Пока собираем без суффиксов - добавим их позже только если нужно
                    temp_collected.append({
                        "d": date_part,
                        "n": pkg_name,  # Оригинальное название без суффикса
                        "s": sheet_name,
                        "t": t_id,
                        "table_name": t_name  # Сохраняем название ТАБЛИЦЫ для суффикса
                    })

        except Exception as e:
            # не валим весь поиск из-за одной таблицы
            print(f"Ошибка чтения таблицы {t_name}: {e}")
            complete = False
            continue

    return temp_collected, complete


async def get_packages_by_date(date_part: str, force: bool = False) -> dict:
    date_part = _norm_ddmm(date_part)
    ts, cached = DATE_CACHE.get(date_part, (0, []))
    if (not force) and cached and (time.time() - ts < DATE_TTL):
        return {"found": True, "data": cached}

    try:
        target_tables = await _get_target_tables_current_next_year()
        if not target_tables:
            return {"found": False, "error": "Нет таблиц текущего/следующего года"}

        print(f"🔍 [DEBUG] Поиск пакетов для даты: {date_part}")
        print(f"📚 [DEBUG] Найдено таблиц: {len(target_tables)} - {list(target_tables.keys())}")

        # Сначала собираем все пакеты БЕЗ суффиксов
        temp_collected, complete = await _collect_raw_packages(target_tables, date_part, force_sheets=force)

        # Ничего не нашли — возможно, лист создали только что, а имена листов
        # лежат в кэше (SHEETS_TTL). Повторяем поиск со свежим списком листов.
        if not temp_collected and not force:
            print("🔄 [DEBUG] Совпадений нет — обновляю список таблиц и листов и повторяю поиск")
            target_tables = await _get_target_tables_current_next_year(force=True) or target_tables
            temp_collected, complete = await _collect_raw_packages(target_tables, date_part, force_sheets=True)

        if not temp_collected:
            return {"found": False, "error": "Рейсы не найдены."}

        from collections import defaultdict
        date_occurrences = defaultdict(list)
        for item in temp_collected:
            pkg_name = item["n"]
            # Вытаскиваем дату из начала названия (до первого пробела или тире)
            date_prefix = pkg_name.split()[0] if pkg_name.split() else pkg_name
            key = (item["s"], item["t"])  # (sheet_name, table_id)
            date_occurrences[date_prefix].append((pkg_name, key))

        packages_with_duplicates = set()
        for date_prefix, items in date_occurrences.items():
            # Получаем уникальные комбинации (sheet_name, table_id) для этой даты
            unique_locations = set(key for _, key in items)
            if len(unique_locations) > 1:  # Дата встречается на разных листах
                # Добавляем ВСЕ пакеты с этой датой в список дубликатов
                for pkg_name, _ in items:
                    packages_with_duplicates.add(pkg_name)
                print(f"   📅 Дата '{date_prefix}' на {len(unique_locations)} разных листах")

        print(f"📦 [DEBUG] Найдено пакетов с дубликатами по дате: {len(packages_with_duplicates)}")

        collected: List[dict] = []
        for item in temp_collected:
            pkg_name = item["n"]
            table_name = item["table_name"]
            sheet_name = item["s"]

            if pkg_name in packages_with_duplicates:
                sheet_suffix = (sheet_name or "").replace(date_part, "").strip(" -.|")
                if not sheet_suffix:
                    sheet_suffix = sheet_name

                display_name = f"{pkg_name} [{table_name} / {sheet_suffix}]"
                print(f"   🔄 Дубликат по дате: '{pkg_name}' → '{display_name}'")
            else:
                # Уникальный пакет (дата встречается только на одном листе) - оставляем как есть
                display_name = pkg_name

            collected.append({
                "d": item["d"],
                "n": display_name,
                "s": item["s"],
                "t": item["t"]
            })

        filtered = [item for item in collected if not _is_blocked_package(item.get("n", ""))]
        if not filtered:
            return {"found": False, "error": "Рейсы не найдены."}

        # Неполный список не кэшируем, чтобы следующий поиск прочитал всё заново
        if complete:
            DATE_CACHE[date_part] = (time.time(), filtered)
        return {"found": True, "data": filtered}

    except Exception as e:
        return {"found": False, "error": str(e)}
