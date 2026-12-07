"""
Telegram-бот записи на шиномонтаж (помощник оператора/МОП).

Поток: /start → город → дата → свободное время → данные клиента → подтверждение.
Поле «МОП Запись» бот заполняет сам по Telegram ID оператора.

Стек: python-telegram-bot (async, ConversationHandler), gspread.
"""

from __future__ import annotations

import asyncio
import warnings
from datetime import date, timedelta
import html
import logging
import re

from telegram import (CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update,
                      ReplyKeyboardMarkup)
from telegram.constants import ChatType
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, MessageHandler, ConversationHandler,
    ContextTypes, filters,
)

import config
import calendar_utils as cal
import keyboards as kb
from telegram.warnings import PTBUserWarning

# Кнопки «⚡ ближайшее время» обрабатываются по чату оператора, а не по конкретному
# сообщению — так и задумано; предупреждение PTB об этом в логах не нужно.
warnings.filterwarnings("ignore", message="If 'per_message=False'", category=PTBUserWarning)
from prices import price_lines, price_table
from sheets import SheetsClient, SheetError
from storage import (StorageClient, StoredClient, TireSet, client_details, client_label,
                     group_message, pickup_message, place_label, set_lines, split_tires)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("shino-bot")

# Стейты диалога
(SELECT_CITY, SELECT_DATE, SELECT_TIME, COLLECT, CONFIRM,
 MENU, SEARCH_QUERY, SEARCH_PICK, ACTION, CONFIRM_DELETE,
 RS_CITY, RS_DATE, RS_TIME, SELECT_DIAMETER, STORAGE_ASK, STORAGE_PICK,
 STORAGE_SETS, STORAGE_TIRES, PU_CITY, PU_DATE, PU_TIME, PU_MOP, PU_CONFIRM) = range(23)

sheets: SheetsClient  # инициализируется в main()
storage: StorageClient | None = None  # таблицы хранения (если настроены)


# ───────────────────────────── Вспомогательное ─────────────────────────────

def _deny_text(user_id: int) -> str:
    return ("⛔ У вас нет доступа к боту записи.\n"
            f"Ваш Telegram ID: {user_id} — перешлите его администратору, чтобы вас добавили.")


async def _run(fn, *args):
    """Выполнить блокирующий вызов gspread в отдельном потоке."""
    return await asyncio.to_thread(fn, *args)


async def _warm_cache(dates) -> None:
    """Фоново прогреть кеш таблицы (слоты + список МОП), чтобы шаги были мгновенны."""
    try:
        await asyncio.to_thread(sheets.prefetch, dates)
    except Exception as e:  # noqa: BLE001
        log.info("Прогрев кеша не удался: %s", e)


def _summary_text(ud: dict) -> str:
    post: config.City = ud.get("post") or ud["city"]  # пост, куда пишем
    lines = [
        "📋 <b>Проверьте запись:</b>",
        f"🏙 Город: <b>{post.full_title}</b>",
        f"📅 Дата: <b>{cal.date_label(ud['date'])}</b>",
        f"⏰ Время: <b>{ud['time']}</b>",
    ]
    d = ud["data"]
    # Показываем только заполненные поля (пропущенные не выводим).
    labels = [
        ("phone", "📞 Телефон"),
        ("order_number", "🧾 Заказ"),
        ("diameter", "⭕ Диаметр"),
        ("car_type", "🚗 Тип авто"),
        ("mop", "✍️ МОП Запись"),
    ]
    for key, label in labels:
        if d.get(key):
            lines.append(f"{label}: <b>{html.escape(str(d[key]))}</b>")
    st = ud.get("storage")
    if st:
        lines.append(f"📦 Хранение: <b>{html.escape(st.name)}</b>")
        lines.extend(f"<i>{html.escape(ln)}</i>" for ln in set_lines(st))
    price = price_lines(post, d.get("diameter", ""), d.get("car_type", ""))
    if price:
        lines.append("")
        lines.extend(html.escape(ln) for ln in price)
    return "\n".join(lines)


# ───────────────────────────── Хэндлеры ─────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    if not config.is_allowed(user.id):
        log.info("Отказ в доступе: id=%s username=%s", user.id, user.username)
        await update.message.reply_text(_deny_text(user.id))
        return ConversationHandler.END

    context.user_data.clear()
    # Сразу фоном прогреваем таблицу: пока оператор в меню/выбирает город,
    # месячный лист уже подгрузится и слоты покажутся мгновенно.
    asyncio.create_task(_warm_cache(cal.dates_through_month_end(config.MONTHS_AHEAD)))
    await update.message.reply_text(
        f"👋 Привет, <b>{user.first_name}</b>!\nЧто делаем?",
        parse_mode="HTML", reply_markup=kb.menu_kb(),
    )
    return MENU


async def menu_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Кнопка меню вне диалога (напр. после перезапуска бота) — сразу в дело."""
    if not config.is_allowed(update.effective_user.id):
        await update.message.reply_text(_deny_text(update.effective_user.id))
        return ConversationHandler.END
    return await menu(update, context)


async def lost(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сообщение вне диалога. Бот хранит шаг записи в памяти и после перезапуска
    его забывает — раньше он в этом случае молчал. Теперь говорит и даёт меню."""
    if not config.is_allowed(update.effective_user.id):
        await update.message.reply_text(_deny_text(update.effective_user.id))
        return
    context.user_data.clear()
    await update.message.reply_text(
        "⚠️ Бот перезапускался или запись уже завершена — незаконченный шаг сброшен.\n"
        "Что делаем?", reply_markup=kb.menu_kb())


NEAREST_DAYS = 3  # «Ближайшее свободное время» — сегодня, завтра, послезавтра


def _nearest() -> list[tuple[config.City, date | None, str]]:
    """Ближайшее свободное время каждого города за 3 дня: [(город, дата|None, время)]."""
    today = cal.today()
    avail = set(sheets.available_dates())
    days = [d for d in (today + timedelta(days=i) for i in range(NEAREST_DAYS)) if d in avail]
    if not days:
        return []
    out = []
    for city in config.button_cities():
        hit = sheets.nearest_free(city, days)
        out.append((city, *hit) if hit else (city, None, ""))
    return out


def _when(d: date, t: str) -> str:
    today = cal.today()
    day = ("сегодня" if d == today else "завтра" if d == today + timedelta(days=1)
           else f"{cal.date_button(d)},")
    return f"{day} {t}"


async def _ask_city(update: Update) -> int:
    """Выбор города для новой записи. Сверху — ближайшее свободное время по городам
    кнопками: нажал — город, дата и время уже выбраны (дальше диаметр и данные)."""
    try:
        near = await _run(_nearest)
    except Exception:  # noqa: BLE001 — подсказка не должна мешать записи
        log.exception("Не удалось посчитать ближайшее свободное время")
        near = []
    closed = [c for c, _, _ in near if kb.city_note(c)]  # напр. «до НГ не работает»
    near = [x for x in near if not kb.city_note(x[0])]
    buttons = [[InlineKeyboardButton(f"⚡ {c.short or c.title} · {_when(d, t)}",
                                     callback_data=f"q|{c.key}|{d.isoformat()}|{t}")]
               for c, d, t in near if d]
    full = [c.title for c, d, _ in near if not d]
    if buttons or full or closed:
        text = "🕐 Ближайшее свободное время — нажмите, чтобы сразу записать:"
        if full:
            text += f"\nНет мест на {NEAREST_DAYS} дня: " + ", ".join(full)
        for c in closed:
            text += f"\n⛔ {c.title} — {kb.city_note(c)}"
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)
        await update.message.reply_text("🏙 Или выберите город:", reply_markup=kb.cities_kb())
    else:
        await update.message.reply_text("🏙 Выберите город:", reply_markup=kb.cities_kb())
    return SELECT_CITY


class _FromButton:
    """Нажатие inline-кнопки → «как сообщение»: дальше обычные шаги отвечают в тот же чат."""
    def __init__(self, update: Update):
        self.message = update.callback_query.message
        self.effective_user = update.effective_user
        self.effective_chat = update.effective_chat


async def quick_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Кнопка «⚡ Город · сегодня 15:00»: город, дата и время выбраны — спрашиваем диаметр."""
    q = update.callback_query
    await q.answer()
    upd = _FromButton(update)
    if not config.is_allowed(update.effective_user.id):
        await upd.message.reply_text(_deny_text(update.effective_user.id))
        return ConversationHandler.END
    ud = context.user_data
    ud.clear()
    try:
        _, key, ds, t = q.data.split("|")
        city, d = config.CITIES[key], date.fromisoformat(ds)
    except (ValueError, KeyError):
        return await _ask_city(upd)
    dates = await _run(sheets.available_dates)
    if d not in dates:  # подсказка устарела (день прошёл)
        await upd.message.reply_text("⏳ Эта подсказка устарела — вот свежая:")
        return await _ask_city(upd)
    ud.update(city=city, dates=dates, date=d, quick_time=t, redate=False)
    await upd.message.reply_text(f"⚡ {city.title} · {cal.date_label(d)} · {t}")
    return await _ask_diameter(upd, context)


async def _show_menu(update: Update) -> int:
    await update.message.reply_text("🏠 Меню. Что делаем?", reply_markup=kb.menu_kb())
    return MENU


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == kb.BTN_NEW:
        context.user_data.clear()
        return await _ask_city(update)
    if text == kb.BTN_PICKUP:
        context.user_data.clear()
        context.user_data["mode"] = "pickup"
        await update.message.reply_text("📦 Забрать хранение (без шиномонтажа).\n🏙 Выберите город:",
                                        reply_markup=kb.cities_kb())
        return PU_CITY
    if text == kb.BTN_FIND:
        await update.message.reply_text(
            "🔍 Введите <b>номер заказа</b> или <b>номер телефона</b> клиента:",
            parse_mode="HTML", reply_markup=kb.search_prompt_kb())
        return SEARCH_QUERY
    await update.message.reply_text("Выберите действие кнопкой.", reply_markup=kb.menu_kb())
    return MENU


async def select_city(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    city = kb.city_from_button(update.message.text.strip())
    if city is None:
        await update.message.reply_text("🤔 Выберите город кнопкой.", reply_markup=kb.cities_kb())
        return SELECT_CITY

    context.user_data["city"] = city
    context.user_data["redate"] = False
    dates = await _run(sheets.available_dates)
    context.user_data["dates"] = dates
    busy = context.user_data["busy_dates"] = await _busy_dates(city, dates)
    upto = context.user_data["upto_dates"] = await _small_only_dates(city, dates, busy)
    legend = "\n❌ — всё занято, выбрать нельзя." if busy else ""
    if upto:
        legend += (f"\n«(до R{config.two_slots_from(city) - 1})» — места только для меньших шин, "
                   f"для R{config.two_slots_from(city)}+ нет.")
    prices = "\n".join(html.escape(ln) for ln in price_table(city))
    await update.message.reply_text(
        f"🏙 <b>{city.title}</b>\n" + (f"{prices}\n\n" if prices else "") + f"📅 Выберите дату:{legend}",
        parse_mode="HTML", reply_markup=kb.dates_kb(dates, busy, upto),
    )
    return SELECT_DATE


async def _busy_dates(city: config.City, dates) -> set:
    """Дни без единого свободного слота — при новой записи их помечаем «занято».
    Не получилось проверить (сбой Google) — ничего не помечаем."""
    try:
        free = set(await _run(sheets.dates_with_free, city, dates, ""))
    except Exception:  # noqa: BLE001
        log.exception("Не удалось проверить занятость дней")
        return set()
    return {d for d in dates if d not in free}


async def _small_only_dates(city: config.City, dates, busy) -> dict:
    """Посты, где большие шины занимают 2 слота (Деревообробна, Подол): дни, где
    место есть только для меньших диаметров → {дата: макс. диаметр}, напр. {14.11: 18}."""
    start = config.two_slots_from(city)
    if not start:
        return {}
    open_days = [d for d in dates if d not in busy]
    try:
        big_ok = set(await _run(sheets.dates_with_free, city, open_days, f"R{start}"))
    except Exception:  # noqa: BLE001
        log.exception("Не удалось проверить места для больших шин")
        return {}
    return {d: start - 1 for d in open_days if d not in big_ok}


async def select_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    ud = context.user_data
    if ud.get("redate"):  # на прошлую дату мест не было — диаметр уже выбран
        if text in (kb.BTN_OTHER_DIAM, kb.BTN_BACK):
            return await _ask_diameter(update, context)
        d = cal.parse_date_button(text, ud["dates"])
        if d is None:
            await update.message.reply_text("🤔 Выберите дату кнопкой.",
                                            reply_markup=kb.redate_kb(ud["redate_dates"]))
            return SELECT_DATE
        ud["date"] = d
        return await _show_free_times(update, context)  # сразу время, без диаметра

    if text == kb.BTN_BACK:
        return await _ask_city(update)

    busy, upto = ud.get("busy_dates", set()), ud.get("upto_dates", {})
    d = next((x for x in ud["dates"]
              if text in (cal.date_button(x), kb.date_btn(x, busy, upto))), None)
    if d is None:
        await update.message.reply_text("🤔 Выберите дату кнопкой.",
                                        reply_markup=kb.dates_kb(ud["dates"], busy, upto))
        return SELECT_DATE
    if d in busy:
        await update.message.reply_text(
            f"😔 На <b>{cal.date_label(d)}</b> всё занято — выберите другой день.",
            parse_mode="HTML", reply_markup=kb.dates_kb(ud["dates"], busy, upto))
        return SELECT_DATE

    ud["date"] = d
    return await _ask_diameter(update, context)


async def _ask_diameter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Спросить диаметр ДО времени (от него зависит число занимаемых слотов)."""
    context.user_data["redate"] = False
    city: config.City = context.user_data["city"]
    values = await _run(sheets.read_validation_values, city, "Диаметр", "diameter")
    context.user_data["_diam_choices"] = values
    upto = context.user_data.get("upto_dates", {}).get(context.user_data.get("date"))
    note = f"\n⚠️ На эту дату для R{upto + 1}+ мест нет — только до R{upto}." if upto else ""
    await update.message.reply_text(
        f"⭕ Выберите диаметр:{note}",
        reply_markup=kb.choice_kb(values, per_row=4, allow_skip=True))
    return SELECT_DIAMETER


async def _show_free_times(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Прочитать и показать свободные слоты (с учётом диаметра). Вернуть стейт."""
    ud = context.user_data
    city, d = ud["city"], ud["date"]
    diameter = ud["data"].get("diameter", "")
    await update.message.reply_text("⏳ Читаю свободные слоты…")
    try:
        free_posts = await _run(sheets.free_slots_by_post, city, d, False, diameter)
    except SheetError as e:
        log.warning("Ошибка чтения слотов: %s", e)
        await update.message.reply_text(f"⚠️ Не удалось прочитать расписание: {e}")
        return await _ask_diameter(update, context)
    quick = ud.pop("quick_time", None)
    if not free_posts:
        if quick:
            await update.message.reply_text(f"😔 {quick} уже не подходит.")
        return await _ask_other_date(update, context)
    ud["redate"] = False
    ud["free"], ud["free_posts"] = list(free_posts), free_posts
    if quick in free_posts:  # время с кнопки «⚡» свободно для этого диаметра — сразу к данным
        return await _choose_time(update, context, quick)
    if quick:
        why = f" (для R{config.two_slots_from(city)}+ нужны 2 слота подряд)" if config.needs_two_slots(city, diameter) else ""
        await update.message.reply_text(f"😔 {quick} уже не подходит{why}. Выберите другое время:")
    big = " (займёт 2 слота)" if config.needs_two_slots(city, diameter) else ""
    posts = config.posts_of(city)
    hint = (f"\nПост бот выберет сам: R13–R{config.SECOND_POST_MAX_DIAMETER} — сначала "
            f"{posts[1].post}, остальное — {posts[0].post}." if len(posts) > 1 else "")
    await update.message.reply_text(
        f"⏰ Свободное время на <b>{cal.date_label(d)}</b>{big}:{hint}",
        parse_mode="HTML", reply_markup=kb.times_kb(ud["free"]))
    return SELECT_TIME


async def _ask_other_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """На выбранную дату мест нет — сразу предложить другую дату. Показываем
    только даты, где есть время для этого диаметра; диаметр запоминаем."""
    ud = context.user_data
    city, diameter = ud["city"], ud["data"].get("diameter", "")
    try:
        dates = await _run(sheets.dates_with_free, city, ud["dates"], diameter)
    except Exception:  # noqa: BLE001 — не смогли проверить: даём все даты
        log.exception("Не удалось подобрать даты со свободным временем")
        dates = list(ud["dates"])
    dates = [x for x in dates if x != ud["date"]]
    ud["redate"], ud["redate_dates"] = True, dates
    what = f" для {diameter}" if diameter else ""
    note = f"\n(для R{config.two_slots_from(city)}+ нужны 2 свободных слота подряд)" \
        if config.needs_two_slots(city, diameter) else ""
    if dates:
        text = (f"😔 На <b>{cal.date_label(ud['date'])}</b> свободного времени{what} нет.{note}\n"
                f"📅 Выберите другую дату — показаны только дни, где есть время:")
    else:
        text = (f"😔 Свободного времени{what} нет ни на один доступный день.{note}\n"
                f"Попробуйте «{kb.BTN_OTHER_DIAM}».")
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb.redate_kb(dates))
    return SELECT_DATE


async def select_diameter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK and ud.pop("quick_time", None):  # пришли с кнопки «⚡» — к городам
        return await _ask_city(update)
    if text == kb.BTN_BACK:
        await update.message.reply_text("📅 Выберите дату:",
                                        reply_markup=kb.dates_kb(ud["dates"], ud.get("busy_dates", set()),
                                                                 ud.get("upto_dates", {})))
        return SELECT_DATE
    if text == kb.BTN_SKIP:
        diameter = ""
    elif text in ud.get("_diam_choices", []):
        diameter = text
    else:
        await update.message.reply_text(
            "🤔 Выберите диаметр кнопкой.",
            reply_markup=kb.choice_kb(ud["_diam_choices"], per_row=4, allow_skip=True))
        return SELECT_DIAMETER

    ud["data"] = {"diameter": diameter}
    return await _show_free_times(update, context)


async def select_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        return await _ask_diameter(update, context)

    if text not in context.user_data.get("free", []):
        await update.message.reply_text("🤔 Выберите время кнопкой.",
                                        reply_markup=kb.times_kb(context.user_data["free"]))
        return SELECT_TIME
    return await _choose_time(update, context, text)


async def _choose_time(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> int:
    """Время выбрано (кнопкой или с «⚡») — дальше поля записи."""
    context.user_data["time"] = text
    context.user_data["post"] = context.user_data["free_posts"][text]
    city: config.City = context.user_data["city"]
    context.user_data["fields"] = list(config.LAYOUTS[city.layout]["ask_fields"])
    context.user_data["field_idx"] = 0
    context.user_data["storage_asked"] = False
    context.user_data.pop("storage", None)
    # data уже содержит diameter (выбран на шаге диаметра) — не сбрасываем
    return await _ask_current_field(update, context)


async def _ask_current_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    idx = ud["field_idx"]
    fields = ud["fields"]

    if idx >= len(fields):
        if _storage_on(ud["city"]) and not ud.get("storage_asked"):
            return await _ask_storage(update, context)
        await update.message.reply_text(_summary_text(ud), parse_mode="HTML",
                                        reply_markup=kb.confirm_kb())
        return CONFIRM

    field = fields[idx]
    meta = config.FIELDS[field]
    optional = not meta.get("required", False)
    if meta["kind"] == "choice":
        if meta.get("in_memory"):
            values = config.FALLBACK_VALIDATION[meta["validation"]]  # МОП — из памяти
        else:
            city: config.City = ud["city"]
            values = await _run(sheets.read_validation_values, city,
                                meta["sheet_column"], meta["validation"])
        ud["_choices"] = values
        ud["_per_row"] = meta.get("per_row", 3)
        await update.message.reply_text(
            meta["prompt"],
            reply_markup=kb.choice_kb(values, per_row=ud["_per_row"], allow_skip=optional))
    else:
        await update.message.reply_text(
            meta["prompt"], reply_markup=kb.text_kb(allow_skip=optional))
    return COLLECT


async def collect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()

    if text == kb.BTN_BACK:
        if ud["field_idx"] == 0:
            # с первого поля — назад к выбору времени
            await update.message.reply_text("⏰ Выберите время:",
                                            reply_markup=kb.times_kb(ud["free"]))
            return SELECT_TIME
        ud["field_idx"] -= 1
        ud["data"].pop(ud["fields"][ud["field_idx"]], None)
        return await _ask_current_field(update, context)

    idx = ud["field_idx"]
    field = ud["fields"][idx]
    meta = config.FIELDS[field]
    optional = not meta.get("required", False)

    # Пропуск необязательного поля.
    if text == kb.BTN_SKIP:
        if not optional:
            await update.message.reply_text("Это поле обязательно, пропустить нельзя.")
            return COLLECT
        ud["data"].pop(field, None)
        ud["field_idx"] += 1
        return await _ask_current_field(update, context)

    if meta["kind"] == "choice":
        if text not in ud.get("_choices", []):
            await update.message.reply_text(
                "🤔 Выберите значение кнопкой.",
                reply_markup=kb.choice_kb(ud["_choices"], per_row=ud.get("_per_row", 3),
                                          allow_skip=optional))
            return COLLECT
        ud["data"][field] = text
    else:
        if not text:
            await update.message.reply_text("🤔 Введите значение.")
            return COLLECT
        ud["data"][field] = text

    ud["field_idx"] += 1
    return await _ask_current_field(update, context)


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    ud = context.user_data
    if text == kb.BTN_BACK:
        if _storage_on(ud["city"]):
            ud["storage_asked"] = False
            return await _ask_storage(update, context)
        ud["field_idx"] = len(ud["fields"]) - 1
        ud["data"].pop(ud["fields"][-1], None)
        return await _ask_current_field(update, context)

    if text != "✅ Подтвердить":
        await update.message.reply_text("Нажмите «✅ Подтвердить» или «⬅️ Назад».",
                                        reply_markup=kb.confirm_kb())
        return CONFIRM

    city: config.City = ud["city"]

    await update.message.reply_text("💾 Сохраняю запись…", reply_markup=kb.remove_kb())
    try:
        # На всякий случай ещё раз проверим, что слот не заняли параллельно.
        free_posts = await _run(sheets.free_slots_by_post, city, ud["date"], True,
                                ud["data"].get("diameter", ""))  # свежее чтение
        if ud["time"] not in free_posts:
            ud["free"], ud["free_posts"] = list(free_posts), free_posts
            if not free_posts:  # на эту дату мест больше нет — сразу другая дата
                await update.message.reply_text("😳 Пока вы заполняли, слот заняли.")
                return await _ask_other_date(update, context)
            await update.message.reply_text(
                "😳 Пока вы заполняли, слот заняли. Выберите другое время:",
                reply_markup=kb.times_kb(ud["free"]),
            )
            return SELECT_TIME

        ud["post"] = free_posts[ud["time"]]  # пост по свежему чтению
        await _run(sheets.write_booking, ud["post"], ud["date"], ud["time"], ud["data"])
    except SheetError as e:
        log.error("Ошибка записи: %s", e)
        await update.message.reply_text(f"⚠️ Не удалось сохранить запись: {e}\n"
                                        "Попробуйте ещё раз позже.")
        return ConversationHandler.END
    except Exception as e:  # noqa: BLE001
        log.exception("Непредвиденная ошибка записи")
        await update.message.reply_text(f"⚠️ Ошибка при сохранении: {e}")
        return ConversationHandler.END

    note = await _notify_group(context, city, ud)
    comment, copy_kb = _comment_1c(ud["date"], ud["time"])
    await update.message.reply_text(
        "✅ <b>Записано!</b>\n\n" + _summary_text(ud) + note + comment,
        parse_mode="HTML", reply_markup=copy_kb,
    )
    copy_text = ud.pop("_copy_text", None)
    if copy_text:
        await _send_copy(update, copy_text)
    await update.message.reply_text("Для новой записи нажмите /start")
    return ConversationHandler.END


# ───────────────── Хранение шин → группа филиала ─────────────────

def _storage_on(city: config.City) -> bool:
    """Спрашивать «Клиент с хранения?»: у поста есть таблица хранения или тема в группе."""
    cfg = config.STORAGE.get(city.key)
    return bool(cfg) and (not cfg.sheet_id or storage is not None)


def _storage_table(city: config.City) -> bool:
    """Есть таблица хранения — клиента ищем в ней; иначе ФИО и шины вставляют из 1С."""
    cfg = config.STORAGE.get(city.key)
    return bool(cfg and cfg.sheet_id) and storage is not None




def _pickup(ud: dict) -> bool:
    """Режим «Забрать хранение» (без шиномонтажа)."""
    return ud.get("mode") == "pickup"


async def _ask_storage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    ud.pop("storage", None)
    ud.pop("_st_query", None)
    head = "📦 Кто забирает хранение?" if _pickup(ud) else "📦 Клиент с хранения?"
    if _storage_table(ud["city"]):
        text = f"{head}\nВведите фамилию (можно часть) — найду его шины в таблице хранения."
    else:
        text = f"{head}\nВставьте ФИО клиента из 1С."
    await update.message.reply_text(text, reply_markup=kb.storage_ask_kb(skip=not _pickup(ud)))
    return STORAGE_ASK


async def _storage_done(update: Update, context: ContextTypes.DEFAULT_TYPE, client) -> int:
    ud = context.user_data
    ud["storage"] = client
    ud["storage_asked"] = True
    if _pickup(ud):  # «Забрать хранение»: дальше дата выдачи
        if client is None:
            await update.message.reply_text("Выдача хранения отменена.", reply_markup=kb.remove_kb())
            return await _show_menu(update)
        return await _pu_ask_date(update, context)
    return await _ask_current_field(update, context)  # → сводка и подтверждение


async def storage_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK and _pickup(ud):  # «Забрать хранение»: назад к выбору города
        await update.message.reply_text("🏙 Выберите город:", reply_markup=kb.cities_kb())
        return PU_CITY
    if text == kb.BTN_BACK:  # назад к последнему полю (МОП)
        ud["field_idx"] = len(ud["fields"]) - 1
        ud["data"].pop(ud["fields"][-1], None)
        return await _ask_current_field(update, context)
    if text == kb.BTN_NO_STORAGE:
        return await _storage_done(update, context, None)
    if text == kb.BTN_MANUAL_TIRES and ud.get("_st_query"):  # в таблице не нашли — ФИО из поиска
        return await _ask_tires(update, context, ud["_st_query"])
    if len(text) < 2 or text in (kb.BTN_MANUAL_TIRES, kb.BTN_TIRES_NOT_LISTED):
        await update.message.reply_text("Введите хотя бы 2 буквы фамилии.",
                                        reply_markup=kb.storage_ask_kb(skip=not _pickup(ud)))
        return STORAGE_ASK
    if not _storage_table(ud["city"]):  # таблицы нет — после ФИО просим шины из 1С
        return await _ask_tires(update, context, text)
    try:
        hits, total = await _run(storage.search, ud["city"].key, text)
    except Exception as e:  # noqa: BLE001
        log.exception("Таблица хранения недоступна")
        await update.message.reply_text(
            f"⚠️ Не удалось прочитать таблицу хранения: {e}\nМожно продолжить «{kb.BTN_NO_STORAGE}».",
            reply_markup=kb.storage_ask_kb(skip=not _pickup(ud)))
        return STORAGE_ASK
    if not hits:
        ud["_st_query"] = text
        alt = "" if _pickup(ud) else f" или «{kb.BTN_NO_STORAGE}»"
        await update.message.reply_text(
            f"😔 «{text}» в таблице хранения не нашёл.\n"
            f"Можно «{kb.BTN_MANUAL_TIRES}» (ФИО — как ввели), поискать другую фамилию{alt}.",
            reply_markup=kb.storage_ask_kb(manual=True, skip=not _pickup(ud)))
        return STORAGE_ASK
    ud["_st_hits"] = hits
    ud["_st_labels"] = [client_label(c) for c in hits]
    more = f" (показаны первые {len(hits)} из {total} — уточните фамилию или имя)" if total > len(hits) else ""
    lines = [f"Найдено: {total}{more}."]
    for c in hits:  # сразу показываем, какие шины лежат у каждого
        lines += ["", f"👤 <b>{html.escape(c.name)}</b>", *(html.escape(ln) for ln in client_details(c))]
    lines += ["", "Выберите клиента:"]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML",
                                    reply_markup=kb.storage_pick_kb(ud["_st_labels"], manual=len(hits) == 1,
                                                                    skip=not _pickup(ud)))
    return STORAGE_PICK


async def storage_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        return await _ask_storage(update, context)
    if text == kb.BTN_NO_STORAGE:
        return await _storage_done(update, context, None)
    if text == kb.BTN_TIRES_NOT_LISTED and len(ud.get("_st_hits", [])) == 1:
        return await _ask_tires(update, context, ud["_st_hits"][0].name)  # клиент тот, шины не те
    labels = ud.get("_st_labels", [])
    if text in labels:
        client = ud["_st_hits"][labels.index(text)]
        if len(client.sets) == 1:
            return await _storage_done(update, context, client)
        ud["_st_client"], ud["_st_sel"] = client, set()
        return await _ask_sets(update, context)
    return await storage_ask(update, context)  # ввели другую фамилию — ищем заново


async def _ask_tires(update: Update, context: ContextTypes.DEFAULT_TYPE, name: str) -> int:
    """Ручной ввод шин из 1С: для постов без таблицы и когда в таблице нет нужного."""
    context.user_data["_st_name"] = name
    await update.message.reply_text(
        f"🛞 {name}\nВставьте шины клиента из 1С (можно несколько строк одним сообщением):",
        reply_markup=kb.storage_ask_kb(skip=not _pickup(context.user_data)))
    return STORAGE_TIRES


async def storage_tires(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Шины клиента с хранения, вставленные из 1С (для постов без таблицы)."""
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        return await _ask_storage(update, context)
    if text == kb.BTN_NO_STORAGE:
        return await _storage_done(update, context, None)
    tires = split_tires(text)
    if not tires:
        await update.message.reply_text("🤔 Вставьте шины текстом.",
                                        reply_markup=kb.storage_ask_kb(skip=not _pickup(ud)))
        return STORAGE_TIRES
    client = StoredClient(ud["_st_name"], tuple(TireSet(t, "", "", "") for t in tires))
    return await _storage_done(update, context, client)


def _set_labels(client, sel: set[int]) -> list[str]:
    out = []
    for i, s in enumerate(client.sets):
        where = f" · {place_label(s)}" if place_label(s) else ""
        out.append(f"{'✅' if i in sel else '⬜'} {i + 1}. {s.tires or 'без описания'}{where}")
    return out


async def _ask_sets(update: Update, context: ContextTypes.DEFAULT_TYPE, note: str = "") -> int:
    ud = context.user_data
    c = ud["_st_client"]
    what = "выдать" if _pickup(ud) else "привезти"
    text = note or (f"У клиента <b>{html.escape(c.name)}</b> на хранении комплектов: {len(c.sets)}.\n"
                    f"Отметьте, какие шины {what}, и нажмите «✔️ Готово».")
    await update.message.reply_text(text, parse_mode="HTML",
                                    reply_markup=kb.storage_sets_kb(_set_labels(c, ud["_st_sel"]),
                                                                    skip=not _pickup(ud)))
    return STORAGE_SETS


async def storage_sets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    c, sel = ud["_st_client"], ud["_st_sel"]
    if text == kb.BTN_BACK:
        await update.message.reply_text("Выберите клиента:",
                                        reply_markup=kb.storage_pick_kb(ud["_st_labels"], skip=not _pickup(ud)))
        return STORAGE_PICK
    if text == kb.BTN_NO_STORAGE:
        return await _storage_done(update, context, None)
    if text == kb.BTN_TIRES_NOT_LISTED:  # клиент тот, но нужных шин в таблице нет
        return await _ask_tires(update, context, c.name)
    if text == kb.BTN_SETS_DONE:
        if not sel:
            return await _ask_sets(update, context, "Отметьте хотя бы один комплект.")
        return await _storage_done(update, context, StoredClient(c.name, tuple(c.sets[i] for i in sorted(sel))))
    m = re.match(r"^(?:✅|⬜)\s*(\d+)\.", text)
    if m and 0 < int(m.group(1)) <= len(c.sets):
        sel ^= {int(m.group(1)) - 1}  # отметить / снять отметку
        marked = ", ".join(str(i + 1) for i in sorted(sel)) or "ничего"
        return await _ask_sets(update, context, f"Отмечено: {marked}. Можно отметить ещё или нажать «✔️ Готово».")
    return await _ask_sets(update, context, "Выберите комплект кнопкой.")


async def _notify_group(context: ContextTypes.DEFAULT_TYPE, city: config.City, ud: dict) -> str:
    """Отправить запись с хранением в группу филиала. Возвращает пометку для оператора."""
    st = ud.get("storage")
    cfg = config.STORAGE.get(city.key)
    if not st or not cfg:
        return ""
    text = group_message(st, city=ud.get("post") or city, d=ud["date"], time_str=ud["time"],
                         data=ud["data"])
    return await _send_to_group(context, cfg, ud, text)


async def _send_to_group(context: ContextTypes.DEFAULT_TYPE, cfg, ud: dict, text: str) -> str:
    """Отправить текст в тему филиала; не вышло — положить его для ручного копирования."""
    if not cfg.chat_id:
        ud["_copy_text"] = text  # группа не настроена — дадим текст скопировать вручную
        return "\n\n⚠️ Группа филиала не настроена — текст для неё ниже."
    try:
        await context.bot.send_message(cfg.chat_id, text, message_thread_id=cfg.topic)
        return "\n\n📨 Отправлено в группу филиала."
    except Exception as e:  # noqa: BLE001
        log.exception("Не удалось отправить в группу %s", cfg.chat_id)
        ud["_copy_text"] = text
        return (f"\n\n⚠️ Запись сделана, но в группу не отправилось: {html.escape(str(e))}\n"
                "Текст для группы — ниже, скопируйте вручную.")


def _comment_1c(d, time_str: str) -> tuple[str, InlineKeyboardMarkup]:
    """Строка для комментария заказа в 1С (как пишут МОП) + кнопка «Скопировать»:
    «Шиномонтаж. Дата: НД 15.11.2026  Час: 11:30» (по-украински)."""
    line = f"Шиномонтаж. Дата: {config.DOW_UA[d.weekday()]} {d:%d.%m.%Y}  Час: {time_str}"
    text = f"\n\n📋 Для комментария в заказе 1С:\n<code>{html.escape(line)}</code>"
    return text, InlineKeyboardMarkup(
        [[InlineKeyboardButton("📋 Скопировать для 1С", copy_text=CopyTextButton(line))]])


async def _send_copy(update: Update, text: str) -> None:
    """Текст для группы хранения, если бот не смог отправить сам: кнопка «Скопировать»
    (Telegram копирует до 256 символов), длиннее — блоком, который копируется нажатием."""
    head = "📋 Текст для группы хранения — вставьте в тему своего филиала:"
    if len(text) <= 256:
        await update.message.reply_text(f"{head}\n\n{text}", reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📋 Скопировать", copy_text=CopyTextButton(text))]]))
    else:
        await update.message.reply_text(f"{head} (нажмите на текст — он скопируется)\n\n"
                                        f"<pre>{html.escape(text)}</pre>", parse_mode="HTML")


async def chat_id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/chatid — показать ID текущего чата (чтобы подключить группу филиала).
    В теме группы-форума — ещё ID темы и готовое значение для настройки."""
    chat, msg = update.effective_chat, update.message
    title = f"\n«{chat.title}»" if chat.title else ""
    text = f"ID этого чата: {chat.id}{title}"
    if msg.is_topic_message and msg.message_thread_id:
        text += (f"\nID темы: {msg.message_thread_id}"
                 f"\nДля настройки (писать в эту тему): {chat.id}_{msg.message_thread_id}")
    await msg.reply_text(text)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("❌ Отменено. Для новой записи — /start",
                                    reply_markup=kb.remove_kb())
    return ConversationHandler.END


# ───────────────── Забрать хранение (без шиномонтажа) ─────────────────
# Город → клиент и шины (как при записи с хранением) → дата → время (по желанию)
# → МОП → подтверждение → сообщение в тему филиала. В таблицу ШМ ничего не пишем.

async def pu_city(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    city = kb.city_from_button(update.message.text.strip())
    if city is None:
        await update.message.reply_text("🤔 Выберите город кнопкой.", reply_markup=kb.cities_kb())
        return PU_CITY
    if not _storage_on(city):
        await update.message.reply_text("⚠️ Для этого города группа хранения не настроена.",
                                        reply_markup=kb.cities_kb())
        return PU_CITY
    context.user_data["city"] = city
    return await _ask_storage(update, context)


async def _pu_ask_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    ud["pu_dates"] = cal.dates_through_month_end(config.MONTHS_AHEAD)
    await update.message.reply_text("📅 Когда клиент заберёт шины?", reply_markup=kb.dates_kb(ud["pu_dates"]))
    return PU_DATE


async def pu_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        return await _ask_storage(update, context)
    d = cal.parse_date_button(text, ud["pu_dates"])
    if d is None:
        await update.message.reply_text("🤔 Выберите дату кнопкой.", reply_markup=kb.dates_kb(ud["pu_dates"]))
        return PU_DATE
    ud["pu_date"] = d
    return await _pu_ask_time(update, context)


async def _pu_ask_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    times = cal.slot_times()
    if ud["pu_date"] == cal.today():  # на сегодня — только оставшееся время
        now = cal.now()
        times = [t for t in times if tuple(map(int, t.split(":"))) >= (now.hour, now.minute)]
    ud["pu_times"] = times
    await update.message.reply_text(f"⏰ Во сколько? Если клиент не назвал время — «{kb.BTN_NO_TIME}».",
                                    reply_markup=kb.pickup_time_kb(times))
    return PU_TIME


async def pu_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        return await _pu_ask_date(update, context)
    if text == kb.BTN_NO_TIME:
        ud["pu_time"] = ""
    elif text in ud["pu_times"]:
        ud["pu_time"] = text
    else:
        await update.message.reply_text("🤔 Выберите время кнопкой.", reply_markup=kb.pickup_time_kb(ud["pu_times"]))
        return PU_TIME
    return await _pu_ask_mop(update, context)


async def _pu_ask_mop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("✍️ Кто оформляет (МОП)?", reply_markup=kb.choice_kb(
        config.FALLBACK_VALIDATION["mop"], per_row=config.FIELDS["mop"]["per_row"]))
    return PU_MOP


async def pu_mop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        return await _pu_ask_time(update, context)
    if text not in config.FALLBACK_VALIDATION["mop"]:
        return await _pu_ask_mop(update, context)
    ud["pu_mop"] = text
    await update.message.reply_text(_pu_summary(ud), parse_mode="HTML", reply_markup=kb.confirm_kb())
    return PU_CONFIRM


def _pu_summary(ud: dict) -> str:
    st = ud["storage"]
    lines = ["📦 <b>Забрать хранение — проверьте:</b>",
             f"🏙 Город: <b>{ud['city'].title}</b>",
             f"👤 Клиент: <b>{html.escape(st.name)}</b>",
             *(f"<i>{html.escape(ln)}</i>" for ln in set_lines(st)),
             f"📅 Дата: <b>{cal.date_label(ud['pu_date'])}</b>",
             f"⏰ Время: <b>{ud['pu_time'] or 'не указано'}</b>",
             f"✍️ МОП: <b>{html.escape(ud['pu_mop'])}</b>"]
    return "\n".join(lines)


async def pu_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    ud = context.user_data
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        return await _pu_ask_mop(update, context)
    if text != "✅ Подтвердить":
        await update.message.reply_text("Нажмите «✅ Подтвердить» или «⬅️ Назад».", reply_markup=kb.confirm_kb())
        return PU_CONFIRM
    city = ud["city"]
    msg = pickup_message(ud["storage"], city=city, d=ud["pu_date"], time_str=ud["pu_time"], mop=ud["pu_mop"])
    note = await _send_to_group(context, config.STORAGE[city.key], ud, msg)
    await update.message.reply_text("✅ <b>Готово!</b>\n\n" + _pu_summary(ud).split("\n", 1)[1] + note,
                                    parse_mode="HTML", reply_markup=kb.remove_kb())
    copy_text = ud.pop("_copy_text", None)
    if copy_text:
        await _send_copy(update, copy_text)
    await update.message.reply_text("Для новой записи нажмите /start")
    return ConversationHandler.END


# ───────────────── Поиск / удаление / перенос записи ─────────────────

def _booking_label(b) -> str:
    return f"{cal.date_button(b.date)} {b.time} — {b.city.full_title}"


def _booking_text(b) -> str:
    lines = [
        "📋 <b>Найдена запись:</b>",
        f"🏙 Город: <b>{b.city.full_title}</b>",
        f"📅 Дата: <b>{cal.date_label(b.date)}</b>",
        f"⏰ Время: <b>{b.time}</b>",
    ]
    d = b.data
    for key, label in [("phone", "📞 Телефон"), ("order_number", "🧾 Заказ"),
                       ("diameter", "⭕ Диаметр"), ("car_type", "🚗 Тип авто"),
                       ("mop", "✍️ МОП Запись")]:
        if d.get(key):
            lines.append(f"{label}: <b>{d[key]}</b>")
    return "\n".join(lines)


async def _show_actions(update: Update, b) -> int:
    await update.message.reply_text(
        _booking_text(b) + "\n\nЧто сделать с записью?",
        parse_mode="HTML", reply_markup=kb.actions_kb())
    return ACTION


async def search_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == kb.BTN_MENU:
        return await _show_menu(update)

    await update.message.reply_text("🔍 Ищу запись…")
    try:
        matches = await _run(sheets.search_bookings, text)
    except Exception as e:  # noqa: BLE001
        log.exception("Ошибка поиска")
        await update.message.reply_text(f"⚠️ Ошибка поиска: {e}",
                                        reply_markup=kb.search_prompt_kb())
        return SEARCH_QUERY

    if not matches:
        await update.message.reply_text(
            f"😔 По «{text}» ничего не найдено (ищу в текущем и следующем месяце).\n"
            "Проверьте номер и попробуйте снова:", reply_markup=kb.search_prompt_kb())
        return SEARCH_QUERY

    context.user_data["matches"] = matches
    if len(matches) == 1:
        context.user_data["selected"] = matches[0]
        return await _show_actions(update, matches[0])

    labels = [_booking_label(b) for b in matches]
    context.user_data["match_labels"] = labels
    await update.message.reply_text(
        f"Найдено записей: <b>{len(matches)}</b>. Выберите нужную:",
        parse_mode="HTML", reply_markup=kb.matches_kb(labels))
    return SEARCH_PICK


async def search_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == kb.BTN_MENU:
        return await _show_menu(update)
    labels = context.user_data.get("match_labels", [])
    if text not in labels:
        await update.message.reply_text("Выберите запись кнопкой.",
                                        reply_markup=kb.matches_kb(labels))
        return SEARCH_PICK
    b = context.user_data["matches"][labels.index(text)]
    context.user_data["selected"] = b
    return await _show_actions(update, b)


async def action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == kb.BTN_MENU:
        return await _show_menu(update)
    b = context.user_data.get("selected")
    if b is None:
        return await _show_menu(update)

    if text == kb.BTN_DELETE:
        await update.message.reply_text(
            "🗑 Удалить эту запись и освободить слот?",
            reply_markup=kb.confirm_delete_kb())
        return CONFIRM_DELETE
    if text == kb.BTN_MOVE:
        await update.message.reply_text(
            "🔁 Перенос. Выберите город нового слота:", reply_markup=kb.cities_kb())
        return RS_CITY
    await update.message.reply_text("Выберите действие кнопкой.", reply_markup=kb.actions_kb())
    return ACTION


async def confirm_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    b = context.user_data.get("selected")
    if text == kb.BTN_BACK or b is None:
        if b is None:
            return await _show_menu(update)
        return await _show_actions(update, b)
    if text != kb.BTN_YES_DELETE:
        await update.message.reply_text("Нажмите «✅ Да, удалить» или «⬅️ Назад».",
                                        reply_markup=kb.confirm_delete_kb())
        return CONFIRM_DELETE

    await update.message.reply_text("🗑 Удаляю…", reply_markup=kb.remove_kb())
    try:
        await _run(sheets.cancel_booking, b.city, b.date, b.time)
    except Exception as e:  # noqa: BLE001
        log.exception("Ошибка удаления")
        await update.message.reply_text(f"⚠️ Не удалось удалить: {e}")
        return await _show_menu(update)
    await update.message.reply_text(
        f"✅ Запись удалена, слот освобождён:\n{_booking_label(b)}")
    return await _show_menu(update)


# ── Перенос: выбор нового города → даты → времени ──

async def rs_city(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == kb.BTN_MENU:
        return await _show_menu(update)
    city = kb.city_from_button(text)
    if city is None:
        await update.message.reply_text("🤔 Выберите город кнопкой.", reply_markup=kb.cities_kb())
        return RS_CITY
    context.user_data["rs_city"] = city
    dates = await _run(sheets.available_dates)
    context.user_data["rs_dates"] = dates
    await update.message.reply_text(
        f"🏙 <b>{city.title}</b>\n📅 Новая дата:", parse_mode="HTML",
        reply_markup=kb.dates_kb(dates))
    return RS_DATE


async def rs_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == kb.BTN_BACK:
        await update.message.reply_text("🏙 Выберите город:", reply_markup=kb.cities_kb())
        return RS_CITY
    d = cal.parse_date_button(text, context.user_data["rs_dates"])
    if d is None:
        await update.message.reply_text("🤔 Выберите дату кнопкой.",
                                        reply_markup=kb.dates_kb(context.user_data["rs_dates"]))
        return RS_DATE
    context.user_data["rs_date"] = d
    city = context.user_data["rs_city"]
    diameter = context.user_data["selected"].data.get("diameter", "")
    await update.message.reply_text("⏳ Читаю свободные слоты…")
    try:
        free_posts = await _run(sheets.free_slots_by_post, city, d, False, diameter)
    except SheetError as e:
        await update.message.reply_text(f"⚠️ {e}\nВыберите другую дату:",
                                        reply_markup=kb.dates_kb(context.user_data["rs_dates"]))
        return RS_DATE
    if not free_posts:
        await update.message.reply_text("😔 Свободных слотов нет. Другую дату:",
                                        reply_markup=kb.dates_kb(context.user_data["rs_dates"]))
        return RS_DATE
    context.user_data["rs_free"] = list(free_posts)
    context.user_data["rs_free_posts"] = free_posts
    await update.message.reply_text(
        f"⏰ Свободное время на <b>{cal.date_label(d)}</b>:",
        parse_mode="HTML", reply_markup=kb.times_kb(context.user_data["rs_free"]))
    return RS_TIME


async def rs_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    ud = context.user_data
    if text == kb.BTN_BACK:
        await update.message.reply_text("📅 Новая дата:",
                                        reply_markup=kb.dates_kb(ud["rs_dates"]))
        return RS_DATE
    if text not in ud.get("rs_free", []):
        await update.message.reply_text("🤔 Выберите время кнопкой.",
                                        reply_markup=kb.times_kb(ud["rs_free"]))
        return RS_TIME

    b = ud["selected"]
    new_city, new_d, new_time = ud["rs_city"], ud["rs_date"], text
    new_post = ud["rs_free_posts"][new_time]
    if (new_post.key, new_d, new_time) == (b.city.key, b.date, b.time):
        await update.message.reply_text("Это тот же слот — перенос не нужен.")
        return await _show_actions(update, b)

    await update.message.reply_text("🔁 Переношу…", reply_markup=kb.remove_kb())
    try:
        free_posts = await _run(sheets.free_slots_by_post, new_city, new_d, True,
                                b.data.get("diameter", ""))  # свежее
        if new_time not in free_posts:
            ud["rs_free"], ud["rs_free_posts"] = list(free_posts), free_posts
            await update.message.reply_text("😳 Слот уже заняли. Выберите другое время:",
                                            reply_markup=kb.times_kb(ud["rs_free"]))
            return RS_TIME
        new_post = free_posts[new_time]
        await _run(sheets.move_booking, b.city, b.date, b.time,
                   new_post, new_d, new_time, b.data)
    except Exception as e:  # noqa: BLE001
        log.exception("Ошибка переноса")
        await update.message.reply_text(f"⚠️ Не удалось перенести: {e}")
        return await _show_menu(update)

    comment, copy_kb = _comment_1c(new_d, new_time)  # новую дату — тоже в комментарий заказа
    await update.message.reply_text(
        "✅ <b>Перенесено!</b>\n"
        f"Было: {_booking_label(b)}\n"
        f"Стало: {cal.date_button(new_d)} {new_time} — {new_post.full_title}" + comment,
        parse_mode="HTML", reply_markup=copy_kb)
    return await _show_menu(update)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Ошибка в обработчике", exc_info=context.error)
    # Не молчим: в личке говорим оператору, что делать дальше.
    if (isinstance(update, Update) and update.effective_message and update.effective_chat
            and update.effective_chat.type == ChatType.PRIVATE):
        try:
            await update.effective_message.reply_text(
                "⚠️ Что-то пошло не так (возможно, Google-таблица не ответила).\n"
                "Попробуйте ещё раз или начните заново: /start")
        except Exception:  # noqa: BLE001
            log.exception("Не удалось сообщить оператору об ошибке")


REFRESH_EVERY = 30         # сек — как часто фоном обновлять копию таблицы
REFRESH_HOURS = (7, 21)    # только в рабочее время (по Киеву)


async def _keep_fresh() -> None:
    """Фоном держать свежую копию таблицы, чтобы шаги записи не ждали Google."""
    while True:
        if REFRESH_HOURS[0] <= cal.now().hour < REFRESH_HOURS[1]:
            try:
                await asyncio.to_thread(sheets.refresh)
            except Exception:  # noqa: BLE001
                log.exception("Фоновое обновление таблицы не удалось")
        await asyncio.sleep(REFRESH_EVERY)


async def _post_init(app: Application) -> None:
    """Фоновое обновление таблицы и API расписания для сайта — в том же event loop, что и бот."""
    app.bot_data["refresher"] = asyncio.create_task(_keep_fresh())
    if not config.WEB_API_ENABLED:
        return
    try:
        from web_api import start_web_api
        app.bot_data["web_runner"] = await start_web_api(sheets)
    except Exception:  # noqa: BLE001
        log.exception("Web API не запустился — бот продолжает работать без него")


async def _post_shutdown(app: Application) -> None:
    task = app.bot_data.get("refresher")
    if task is not None:
        task.cancel()
    runner = app.bot_data.get("web_runner")
    if runner is not None:
        await runner.cleanup()


def build_app() -> Application:
    app = (Application.builder().token(config.TELEGRAM_BOT_TOKEN)
           .post_init(_post_init).post_shutdown(_post_shutdown).build())
    # Отмена должна срабатывать на любом шаге, поэтому ставим её первым
    # обработчиком в каждом стейте (иначе общий текстовый её перехватит).
    cancel_h = MessageHandler(filters.Regex(rf"^{re.escape(kb.BTN_CANCEL)}$"), cancel)
    conv = ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            # кнопки «⚡ ближайшее время» — с любого шага и после перезапуска
            CallbackQueryHandler(quick_pick, pattern=r"^q\|"),
            # кнопки меню работают и вне диалога (после перезапуска бота)
            MessageHandler(filters.ChatType.PRIVATE & filters.Regex(
                rf"^({re.escape(kb.BTN_NEW)}|{re.escape(kb.BTN_PICKUP)}|{re.escape(kb.BTN_FIND)})$"), menu_entry),
        ],
        states={
            MENU: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, menu)],
            SELECT_CITY: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, select_city)],
            SELECT_DATE: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, select_date)],
            SELECT_DIAMETER: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, select_diameter)],
            SELECT_TIME: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, select_time)],
            COLLECT: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, collect)],
            CONFIRM: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, confirm)],
            STORAGE_ASK: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, storage_ask)],
            STORAGE_PICK: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, storage_pick)],
            STORAGE_SETS: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, storage_sets)],
            STORAGE_TIRES: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, storage_tires)],
            PU_CITY: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, pu_city)],
            PU_DATE: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, pu_date)],
            PU_TIME: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, pu_time)],
            PU_MOP: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, pu_mop)],
            PU_CONFIRM: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, pu_confirm)],
            SEARCH_QUERY: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, search_query)],
            SEARCH_PICK: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, search_pick)],
            ACTION: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, action)],
            CONFIRM_DELETE: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, confirm_delete)],
            RS_CITY: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, rs_city)],
            RS_DATE: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, rs_date)],
            RS_TIME: [cancel_h, MessageHandler(filters.TEXT & ~filters.COMMAND, rs_time)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(filters.Regex(rf"^{re.escape(kb.BTN_CANCEL)}$"), cancel),
        ],
        allow_reentry=True,
    )
    app.add_handler(conv)
    app.add_handler(CommandHandler("chatid", chat_id_cmd))
    # Текст в личке вне диалога (бот перезапускался и забыл шаг) — не молчим.
    # Стоит после conv: во время диалога сообщения забирает он. В группах молчим.
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, lost))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    global sheets
    log.info("Инициализация Google Sheets…")
    sheets = SheetsClient()
    if any(c.sheet_id for c in config.STORAGE.values()):
        global storage
        storage = StorageClient(sheets.gc)  # нужен только постам с таблицей хранения
    if config.STORAGE:
        log.info("Хранение шин: %s", ", ".join(
            f"{k} ({'таблица' if c.sheet_id else '1С'} → {c.chat_id}_{c.topic})"
            for k, c in config.STORAGE.items()))
    log.info("Запуск бота (polling)…")
    app = build_app()
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
