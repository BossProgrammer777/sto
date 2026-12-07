"""Построители ReplyKeyboardMarkup для шагов бота."""

from __future__ import annotations

from telegram import ReplyKeyboardMarkup, ReplyKeyboardRemove

import config
import calendar_utils as cal

BTN_CANCEL = "❌ Отмена"
BTN_BACK = "⬅️ Назад"
BTN_SKIP = "⏭ Пропустить"
BTN_NEW = "➕ Новая запись"
BTN_PICKUP = "📦 Забрать хранение (без шиномонтажа)"
BTN_NO_TIME = "⏭ Без времени"
BTN_FIND = "🔍 Найти / изменить запись"
BTN_DELETE = "🗑 Удалить запись"
BTN_MOVE = "🔁 Перенести"
BTN_MENU = "⬅️ В меню"
BTN_YES_DELETE = "✅ Да, удалить"
BTN_NO_STORAGE = "⏭ Без хранения"
BTN_SETS_DONE = "✔️ Готово"
BTN_OTHER_DIAM = "⭕ Другой диаметр"
BTN_MANUAL_TIRES = "✍️ Ввести шины вручную (из 1С)"       # клиента нет в таблице хранения
BTN_TIRES_NOT_LISTED = "✍️ Шин нет в списке — ввести вручную"  # клиент есть, шины не те


def _chunk(items: list[str], per_row: int) -> list[list[str]]:
    return [items[i:i + per_row] for i in range(0, len(items), per_row)]


def city_note(c: config.City) -> str:
    """Действующая пометка города (config.CITY_NOTES), напр. «до НГ не работает»."""
    note = config.CITY_NOTES.get(c.key)
    return note[0] if note and cal.today() <= note[1] else ""


def city_button(c: config.City) -> str:
    return f"⛔ {c.title} — {city_note(c)}" if city_note(c) else c.title


def city_from_button(text: str) -> config.City | None:
    """Город по нажатой кнопке (в т.ч. с пометкой «⛔ … — до НГ не работает»)."""
    return config.city_by_title(text) or next(
        (c for c in config.button_cities() if text == city_button(c)), None)


def cities_kb() -> ReplyKeyboardMarkup:
    # По 2 города в ряд, чтобы все (включая Львов) помещались на один экран.
    # Город с пометкой — отдельной строкой во всю ширину (чтобы надпись влезла).
    cities = config.button_cities()
    rows = _chunk([c.title for c in cities if not city_note(c)], 2)
    rows += [[city_button(c)] for c in cities if city_note(c)]
    rows.append([BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def busy_button(d) -> str:
    """Кнопка дня, где всё занято (при новой записи её нельзя выбрать)."""
    return f"❌ {cal.date_button(d)} занято"


def date_btn(d, busy=frozenset(), upto=None) -> str:
    """Кнопка дня: «❌ … занято», «СБ 14.11 (до R18)» (большим шинам места нет) или обычная."""
    if d in busy:
        return busy_button(d)
    if upto and d in upto:
        return f"{cal.date_button(d)} (до R{upto[d]})"
    return cal.date_button(d)


def dates_kb(dates, busy=frozenset(), upto=None) -> ReplyKeyboardMarkup:
    rows = _chunk([date_btn(d, busy, upto) for d in dates], 3)
    rows.append([BTN_BACK, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def redate_kb(dates) -> ReplyKeyboardMarkup:
    """На выбранную дату мест нет: другая дата — или сменить диаметр."""
    rows = _chunk([cal.date_button(d) for d in dates], 3)
    rows.append([BTN_OTHER_DIAM, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def times_kb(times: list[str]) -> ReplyKeyboardMarkup:
    rows = _chunk(times, 4)
    rows.append([BTN_BACK, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def choice_kb(values: list[str], per_row: int = 3, allow_skip: bool = False) -> ReplyKeyboardMarkup:
    rows = _chunk(values, per_row)
    if allow_skip:
        rows.append([BTN_SKIP])
    rows.append([BTN_BACK, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def text_kb(allow_skip: bool = False) -> ReplyKeyboardMarkup:
    rows = []
    if allow_skip:
        rows.append([BTN_SKIP])
    rows.append([BTN_BACK, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def confirm_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["✅ Подтвердить"], [BTN_BACK, BTN_CANCEL]],
        resize_keyboard=True, one_time_keyboard=True,
    )


def remove_kb() -> ReplyKeyboardRemove:
    return ReplyKeyboardRemove()


# ── Меню и поиск/изменение записи ──

def menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[BTN_NEW], [BTN_PICKUP], [BTN_FIND]],
                               resize_keyboard=True, one_time_keyboard=True)


def search_prompt_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[BTN_MENU], [BTN_CANCEL]], resize_keyboard=True)


def matches_kb(labels: list[str]) -> ReplyKeyboardMarkup:
    rows = [[lbl] for lbl in labels]
    rows.append([BTN_MENU, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def actions_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[BTN_DELETE], [BTN_MOVE], [BTN_MENU]],
                               resize_keyboard=True, one_time_keyboard=True)


def confirm_delete_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[BTN_YES_DELETE], [BTN_BACK]],
                               resize_keyboard=True, one_time_keyboard=True)


# ── Хранение шин ──

# skip=False — «Забрать хранение»: там клиент с хранения всегда, «Без хранения» не нужна.
def storage_ask_kb(manual: bool = False, skip: bool = True) -> ReplyKeyboardMarkup:
    rows = [[BTN_MANUAL_TIRES]] if manual else []  # manual — клиента в таблице не нашли
    rows += ([[BTN_NO_STORAGE]] if skip else []) + [[BTN_BACK, BTN_CANCEL]]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def storage_pick_kb(labels: list[str], manual: bool = False, skip: bool = True) -> ReplyKeyboardMarkup:
    rows = [[lbl] for lbl in labels]
    if manual:  # найден один клиент — его шин может не быть в таблице
        rows.append([BTN_TIRES_NOT_LISTED])
    if skip:
        rows.append([BTN_NO_STORAGE])
    rows.append([BTN_BACK, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)


def storage_sets_kb(labels: list[str], skip: bool = True) -> ReplyKeyboardMarkup:
    rows = [[lbl] for lbl in labels]
    rows.append([BTN_SETS_DONE])
    rows.append([BTN_TIRES_NOT_LISTED])
    if skip:
        rows.append([BTN_NO_STORAGE])
    rows.append([BTN_BACK, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def pickup_time_kb(times: list[str]) -> ReplyKeyboardMarkup:
    """Время выдачи хранения — по желанию клиента."""
    rows = _chunk(times, 4)
    rows.append([BTN_NO_TIME])
    rows.append([BTN_BACK, BTN_CANCEL])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)
