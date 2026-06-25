import asyncio
import csv
import io
import logging
import math
import random
import re
from collections import deque
from datetime import datetime, timedelta, timezone

import requests
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
    ChatPermissions,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    PollAnswerHandler,
    ContextTypes,
    filters,
)

# ============================================================
#  ОБЩИЕ НАСТРОЙКИ (один бот для всего портфолио)
# ============================================================
BOT_TOKEN = "8840671129:AAFAVPOeCix0WYV3vWfyR2MaMHOkmZsYxLM"
ADMIN_CHAT_ID = 1241501945  # личка владельца — сюда приходят демо-уведомления и лог

logging.basicConfig(level=logging.INFO)


# ============================================================
#  HUB — главное меню портфолио (показывается в личных сообщениях)
# ============================================================
HUB_TEXT = (
    "👋 Привет! Это бот-портфолио с несколькими демо-направлениями внутри:\n\n"
    "🛍 Магазин — каталог товаров, корзина, тестовая оплата\n"
    "💼 Бизнес-бот — запись на услуги с напоминаниями\n"
    "💳 Сервисный-бот — демо-кошелёк с собственным мини-приложением\n"
    "👥 Бот для сообществ — модерация групп (полноценно работает, если "
    "добавить меня в группу как администратора)\n\n"
    "Выберите направление 👇"
)


def hub_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛍 Магазин", callback_data="hub_shop")],
        [InlineKeyboardButton("💼 Бизнес-бот", callback_data="hub_biz")],
        [InlineKeyboardButton("💳 Сервисный-бот", callback_data="hub_service")],
        [InlineKeyboardButton("👥 Бот для сообществ", callback_data="hub_community")],
    ])


def with_hub_button(keyboard: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Добавляет кнопку возврата в главное меню портфолио к любой клавиатуре."""
    rows = list(keyboard.inline_keyboard)
    rows.append([InlineKeyboardButton("🏠 Главное меню портфолио", callback_data="hub_main")])
    return InlineKeyboardMarkup(rows)


async def hub_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "hub_main":
        await query.edit_message_text(HUB_TEXT, reply_markup=hub_menu_keyboard())
    elif data == "hub_shop":
        await shop_show_catalog(query, context)
    elif data == "hub_biz":
        await biz_show_main_menu(query, context)
    elif data == "hub_service":
        await query.edit_message_text(SVC_WALLET_TEXT, reply_markup=svc_wallet_keyboard())
    elif data == "hub_community":
        is_private = update.effective_chat.type == "private"
        await query.edit_message_text(MOD_START_TEXT, reply_markup=mod_start_keyboard(is_private))


# ============================================================
#  МОДУЛЬ 1: МАГАЗИН (shop_*)
# ============================================================
SHOP_SHEET_CSV_URL = "https://docs.google.com/spreadsheets/d/12nNDl5XxloAZEUnRvq0K5MUtba7_hsHINd8hEaPraXo/export?format=csv&gid=0"
SHOP_LOW_STOCK_THRESHOLD = 5

SHOP_PRODUCTS = []
# Корзины пользователей: {user_id: {(product_id, цвет, размер): количество}}
shop_carts = {}


def shop_load_products_from_sheet():
    global SHOP_PRODUCTS
    try:
        response = requests.get(SHOP_SHEET_CSV_URL, timeout=10)
        response.raise_for_status()
        content = response.content.decode("utf-8")
        reader = csv.DictReader(io.StringIO(content))

        products_by_name = {}
        next_id = 1
        last_name, last_price, last_color = "", 0, ""

        for row in reader:
            row_norm = {(k or "").strip().upper(): v for k, v in row.items()}

            name_raw = (row_norm.get("ТОВАР") or "").strip()
            if name_raw:
                last_name = name_raw
            name = last_name
            if not name:
                continue

            price_raw = (row_norm.get("ЦЕНА") or "").strip().replace(" ", "").replace("₽", "")
            if price_raw:
                try:
                    last_price = int(float(price_raw))
                except ValueError:
                    pass
            price = last_price

            color_raw = (row_norm.get("ЦВЕТ") or "").strip()
            if color_raw:
                last_color = color_raw
            color = last_color or "Без указания цвета"

            size = (row_norm.get("РАЗМЕР") or "").strip()

            stock_raw = (row_norm.get("КОЛ-ВО") or "0").strip()
            try:
                stock = int(float(stock_raw))
            except ValueError:
                stock = 0

            if name not in products_by_name:
                products_by_name[name] = {"id": next_id, "name": name, "price": price, "colors": {}}
                next_id += 1

            product = products_by_name[name]
            if color not in product["colors"]:
                product["colors"][color] = {}
            if size:
                product["colors"][color][size] = stock

        if products_by_name:
            SHOP_PRODUCTS = list(products_by_name.values())
            logging.info(f"[shop] Загружено товаров из таблицы: {len(SHOP_PRODUCTS)}")
        else:
            logging.warning("[shop] Таблица прочитана, но товаров не найдено.")
    except Exception as e:
        logging.error(f"[shop] Не удалось загрузить таблицу: {e}")


def shop_get_product(product_id):
    return next((p for p in SHOP_PRODUCTS if p["id"] == product_id), None)


def shop_color_list(p):
    return list(p["colors"].keys())


def shop_total_stock(p):
    return sum(sum(sizes.values()) for sizes in p["colors"].values())


def shop_display_name(p):
    total = shop_total_stock(p)
    if total < SHOP_LOW_STOCK_THRESHOLD:
        return f"{p['name']} (осталось {total} шт.)"
    return p["name"]


def shop_cart_lines_and_total(user_id):
    items = shop_carts.get(user_id, {})
    lines, total = [], 0
    for (pid, color, size), qty in items.items():
        if qty <= 0:
            continue
        p = shop_get_product(pid)
        if not p:
            continue
        line_total = p["price"] * qty
        total += line_total
        lines.append(f"• {p['name']} ({color}, размер {size}) × {qty} — {line_total}₽")
    return lines, total


async def shop_show_catalog(query, context):
    available = [p for p in SHOP_PRODUCTS if shop_total_stock(p) > 0]
    if not available:
        await query.edit_message_text(
            "Каталог пока пуст. Попробуй позже.",
            reply_markup=with_hub_button(InlineKeyboardMarkup([])),
        )
        return
    keyboard = [
        [InlineKeyboardButton(f"{shop_display_name(p)} — {p['price']}₽", callback_data=f"shop_product_{p['id']}")]
        for p in available
    ]
    keyboard.append([InlineKeyboardButton("🛒 Корзина", callback_data="shop_cart")])
    await query.edit_message_text(
        "🛍 Каталог товаров:", reply_markup=with_hub_button(InlineKeyboardMarkup(keyboard))
    )


async def shop_show_product(query, context, product_id):
    p = shop_get_product(product_id)
    if not p:
        await query.edit_message_text("Товар не найден.")
        return

    colors = shop_color_list(p)
    if len(colors) == 1:
        await shop_show_sizes(query, context, product_id, 0, query.from_user.id)
        return

    rows = []
    for idx, color in enumerate(colors):
        stock_for_color = sum(p["colors"][color].values())
        rows.append([InlineKeyboardButton(
            f"{color} — {stock_for_color} шт.", callback_data=f"shop_color|{product_id}|{idx}"
        )])
    rows.append([InlineKeyboardButton("⬅️ Назад в каталог", callback_data="shop_catalog")])

    text = f"*{p['name']}*\n\nЦена: {p['price']}₽\n\nВыберите расцветку:"
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode="Markdown")


async def shop_show_sizes(query, context, product_id, color_idx, user_id):
    p = shop_get_product(product_id)
    if not p:
        await query.edit_message_text("Товар не найден.")
        return

    colors = shop_color_list(p)
    color = colors[color_idx]
    sizes_stock = p["colors"][color]

    if not sizes_stock:
        await query.edit_message_text("У этой расцветки пока не указаны размеры.")
        return

    user_cart = shop_carts.setdefault(user_id, {})
    stock_lines, rows = [], []
    for size, stock in sizes_stock.items():
        qty = user_cart.get((product_id, color, size), 0)
        marker = " ⚠️" if stock < SHOP_LOW_STOCK_THRESHOLD else ""
        stock_lines.append(f"{size} — {stock} шт.{marker}")
        rows.append([
            InlineKeyboardButton("➖", callback_data=f"shop_pdec|{product_id}|{color_idx}|{size}"),
            InlineKeyboardButton(f"Размер {size}: {qty}", callback_data="shop_noop"),
            InlineKeyboardButton("➕", callback_data=f"shop_pinc|{product_id}|{color_idx}|{size}"),
        ])

    rows.append([InlineKeyboardButton("🛒 Корзина", callback_data="shop_cart")])
    if len(colors) > 1:
        rows.append([InlineKeyboardButton("⬅️ Назад к расцветкам", callback_data=f"shop_product_{product_id}")])
    else:
        rows.append([InlineKeyboardButton("⬅️ Назад в каталог", callback_data="shop_catalog")])

    text = (
        f"*{p['name']}*\n\nЦвет: {color}\nЦена: {p['price']}₽\n\n"
        f"Остатки по размерам:\n" + "\n".join(stock_lines) + "\n\nВыберите размер и количество:"
    )
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode="Markdown")


async def shop_show_cart(query, context, user_id):
    items = shop_carts.get(user_id, {})
    lines, total = shop_cart_lines_and_total(user_id)
    if not lines:
        text = "Корзина пуста."
        keyboard = [[InlineKeyboardButton("🛍 Перейти в каталог", callback_data="shop_catalog")]]
    else:
        keyboard = []
        for (pid, color, size), qty in items.items():
            if qty <= 0:
                continue
            p = shop_get_product(pid)
            if not p:
                continue
            keyboard.append([InlineKeyboardButton(
                f"➖ {p['name']} ({color}, разм. {size})", callback_data=f"shop_cartdec|{pid}|{color}|{size}"
            )])
        text = "Ваша корзина:\n\n" + "\n".join(lines) + f"\n\nИтого: {total}₽"
        keyboard += [
            [InlineKeyboardButton("✅ Оформить заказ", callback_data="shop_checkout")],
            [InlineKeyboardButton("🗑 Очистить корзину полностью", callback_data="shop_clear_cart")],
            [InlineKeyboardButton("🛍 Каталог", callback_data="shop_catalog")],
        ]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def shop_ask_for_address(query_or_update, context, edit=True):
    context.user_data["shop_awaiting_address"] = True
    text = "Напишите, пожалуйста, адрес доставки одним сообщением 📍"
    if edit:
        await query_or_update.edit_message_text(text)
    else:
        await query_or_update.message.reply_text(text)


async def shop_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data

    if data == "shop_noop":
        return
    if data == "shop_catalog":
        await shop_show_catalog(query, context)
    elif data == "shop_cart":
        await shop_show_cart(query, context, user_id)
    elif data.startswith("shop_product_"):
        product_id = int(data.split("_")[-1])
        await shop_show_product(query, context, product_id)
    elif data.startswith("shop_color|"):
        _, pid_str, cidx_str = data.split("|")
        await shop_show_sizes(query, context, int(pid_str), int(cidx_str), user_id)
    elif data.startswith("shop_pinc|"):
        _, pid_str, cidx_str, size = data.split("|", 3)
        pid, cidx = int(pid_str), int(cidx_str)
        p = shop_get_product(pid)
        colors = shop_color_list(p)
        color = colors[cidx]
        user_cart = shop_carts.setdefault(user_id, {})
        key = (pid, color, size)
        qty_in_cart = user_cart.get(key, 0)
        stock = p["colors"][color].get(size, 0)
        if qty_in_cart >= stock:
            await query.answer(f"Больше нет в наличии (размер {size}: доступно {stock})", show_alert=True)
        else:
            user_cart[key] = qty_in_cart + 1
            await shop_show_sizes(query, context, pid, cidx, user_id)
    elif data.startswith("shop_pdec|"):
        _, pid_str, cidx_str, size = data.split("|", 3)
        pid, cidx = int(pid_str), int(cidx_str)
        p = shop_get_product(pid)
        colors = shop_color_list(p)
        color = colors[cidx]
        user_cart = shop_carts.setdefault(user_id, {})
        key = (pid, color, size)
        if user_cart.get(key, 0) > 0:
            user_cart[key] -= 1
            if user_cart[key] <= 0:
                del user_cart[key]
        await shop_show_sizes(query, context, pid, cidx, user_id)
    elif data.startswith("shop_cartdec|"):
        _, pid_str, color, size = data.split("|", 3)
        pid = int(pid_str)
        user_cart = shop_carts.setdefault(user_id, {})
        key = (pid, color, size)
        if user_cart.get(key, 0) > 0:
            user_cart[key] -= 1
            if user_cart[key] <= 0:
                del user_cart[key]
        await shop_show_cart(query, context, user_id)
    elif data == "shop_clear_cart":
        shop_carts[user_id] = {}
        await shop_show_cart(query, context, user_id)
    elif data == "shop_checkout":
        lines, total = shop_cart_lines_and_total(user_id)
        if not lines:
            await query.edit_message_text("Корзина пуста.")
            return
        await shop_ask_for_address(query, context, edit=True)
    elif data == "shop_edit_address":
        await shop_ask_for_address(query, context, edit=True)
    elif data == "shop_simulate_pay":
        await query.edit_message_text("⏳ Проверяем оплату...")
        await asyncio.sleep(1.5)
        user = query.from_user
        lines, total = shop_cart_lines_and_total(user_id)
        address = context.user_data.get("shop_pending_address", "не указан")
        order_text = (
            f"🆕 Новый заказ!\nОт: @{user.username or user.first_name} (id: {user.id})\n\n"
            + "\n".join(lines) + f"\n\nАдрес: {address}\nИтого: {total}₽\nОплачено (тестовый режим): ✅"
        )
        await context.bot.send_message(chat_id=ADMIN_CHAT_ID, text=order_text)
        shop_carts[user_id] = {}
        context.user_data["shop_pending_address"] = None
        await query.edit_message_text(
            "✅ Оплата прошла успешно! Спасибо за заказ 🎉\n\n"
            "Если у вас возникнут вопросы по заказу — с вами свяжутся напрямую."
        )


async def shop_address_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("shop_awaiting_address"):
        return

    user_id = update.effective_user.id
    address = update.message.text.strip()
    context.user_data["shop_awaiting_address"] = False
    context.user_data["shop_pending_address"] = address

    lines, total = shop_cart_lines_and_total(user_id)
    if not lines or total <= 0:
        await update.message.reply_text("Корзина пуста, заказ отменён.")
        return

    text = "Ваш заказ:\n\n" + "\n".join(lines) + f"\n\nАдрес: {address}\nИтого к оплате: {total}₽"
    keyboard = [
        [InlineKeyboardButton("💳 Оплатить (тест)", callback_data="shop_simulate_pay")],
        [InlineKeyboardButton("✏️ Изменить адрес", callback_data="shop_edit_address")],
    ]
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


# ============================================================
#  МОДУЛЬ 2: БИЗНЕС-БОТ — ЗАПИСЬ НА УСЛУГИ (biz_*)
# ============================================================
BIZ_SERVICES = [
    {"id": 1, "name": "Маникюр классический", "price": 1500, "duration": 60},
    {"id": 2, "name": "Маникюр с гель-лаком", "price": 2500, "duration": 90},
    {"id": 3, "name": "Педикюр", "price": 2000, "duration": 75},
    {"id": 4, "name": "Коррекция и окрашивание бровей", "price": 1200, "duration": 40},
]
BIZ_WORK_HOURS = list(range(10, 19))
BIZ_DAYS_AHEAD = 7
BIZ_WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
BIZ_REMINDER_DELAY_SECONDS = 30  # ДЕМО: в реальном проекте — например 24 часа до визита

biz_bookings = {}        # {(date, time): {"user_id":.., "service_id":..}}
biz_user_bookings = {}   # {user_id: [(date, time, service_id, display_name), ...]}
biz_reminder_jobs = {}   # {(user_id, date, time): job}

BIZ_HELP_TEXT = (
    "ℹ️ Команды бота:\n\n"
    "/start — главное меню\n"
    "/myschedule — показать все записи (демо: видно только владельцу)\n"
    "/resettest — очистить все тестовые записи\n\n"
    "⏰ После записи бот автоматически присылает напоминание "
    "(в демо — через 30 секунд, в реальном проекте — за день до визита).\n\n"
    "Все эти команды также доступны кнопками в меню."
)


def biz_get_service(service_id):
    return next((s for s in BIZ_SERVICES if s["id"] == service_id), None)


def biz_slots_needed_for(service):
    return math.ceil(service["duration"] / 60)


def biz_slot_available(date_str, start_hour, needed):
    for i in range(needed):
        h = start_hour + i
        if h not in BIZ_WORK_HOURS:
            return False
        if (date_str, f"{h:02d}:00") in biz_bookings:
            return False
    return True


def biz_available_dates():
    today = datetime.now(timezone.utc).date()
    return [today + timedelta(days=i) for i in range(1, BIZ_DAYS_AHEAD + 1)]


def biz_format_date_button(d):
    return f"{d.day:02d}.{d.month:02d} ({BIZ_WEEKDAYS_RU[d.weekday()]})"


def biz_main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Записаться", callback_data="biz_book_start")],
        [InlineKeyboardButton("📋 Мои записи", callback_data="biz_my_bookings")],
        [InlineKeyboardButton("🗂 Все записи (демо: видно владельцу)", callback_data="biz_show_schedule")],
        [InlineKeyboardButton("🧹 Очистить тестовые записи", callback_data="biz_reset_test")],
        [InlineKeyboardButton("ℹ️ Команды бота", callback_data="biz_show_help")],
    ])


def biz_schedule_text():
    all_entries = []
    for uid, items in biz_user_bookings.items():
        for date_str, time_str, service_id, display_name in items:
            all_entries.append((date_str, time_str, service_id, display_name))

    if not all_entries:
        return "📩 Это увидел бы владелец бота (видно только владельцу):\n\nЗаписей пока нет."

    all_entries.sort(key=lambda e: (e[0], e[1]))
    lines = []
    current_date = None
    for date_str, time_str, service_id, display_name in all_entries:
        if date_str != current_date:
            current_date = date_str
            lines.append(f"\n📅 {date_str}")
        service = biz_get_service(service_id)
        service_name = service["name"] if service else "—"
        lines.append(f"  {time_str} — {service_name} (@{display_name})")

    return "📩 Это увидел бы владелец бота (видно только владельцу):\n\nВсе записи:" + "\n".join(lines)


async def biz_show_main_menu(query, context):
    text = (
        "💼 Бот для записи на услуги — часть портфолио.\n\n"
        "Выберите действие:"
    )
    await query.edit_message_text(text, reply_markup=with_hub_button(biz_main_menu_keyboard()))


async def biz_show_services(query, context):
    keyboard = [
        [InlineKeyboardButton(f"{s['name']} — {s['price']}₽ ({s['duration']} мин.)", callback_data=f"biz_service_{s['id']}")]
        for s in BIZ_SERVICES
    ]
    keyboard.append([InlineKeyboardButton("⬅️ Назад", callback_data="biz_back_main")])
    await query.edit_message_text("Выберите услугу:", reply_markup=InlineKeyboardMarkup(keyboard))


async def biz_show_dates(query, context, service_id):
    context.user_data["biz_booking_service_id"] = service_id
    dates = biz_available_dates()
    keyboard, row = [], []
    for d in dates:
        row.append(InlineKeyboardButton(biz_format_date_button(d), callback_data=f"biz_date_{d.isoformat()}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("⬅️ Назад", callback_data="biz_book_start")])
    await query.edit_message_text("Выберите дату:", reply_markup=InlineKeyboardMarkup(keyboard))


async def biz_show_times(query, context, date_str):
    context.user_data["biz_booking_date"] = date_str
    service_id = context.user_data.get("biz_booking_service_id")
    service = biz_get_service(service_id)
    needed = biz_slots_needed_for(service)

    keyboard, row = [], []
    for h in BIZ_WORK_HOURS:
        time_str = f"{h:02d}:00"
        avail = biz_slot_available(date_str, h, needed)
        label = time_str if avail else f"❌ {time_str}"
        cb = f"biz_time_{time_str}" if avail else "shop_noop"
        row.append(InlineKeyboardButton(label, callback_data=cb))
        if len(row) == 3:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"biz_service_{service_id}")])

    note = f"\n(услуга занимает {service['duration']} мин. — некоторые слоты могут быть скрыты)"
    await query.edit_message_text(f"Выберите время на {date_str}:{note}", reply_markup=InlineKeyboardMarkup(keyboard))


async def biz_show_confirm(query, context, time_str):
    context.user_data["biz_booking_time"] = time_str
    service_id = context.user_data.get("biz_booking_service_id")
    date_str = context.user_data.get("biz_booking_date")
    service = biz_get_service(service_id)
    text = (
        f"Подтвердите запись:\n\nУслуга: {service['name']}\nДата: {date_str}\n"
        f"Время: {time_str}\nЦена: {service['price']}₽"
    )
    keyboard = [
        [InlineKeyboardButton("✅ Подтвердить", callback_data="biz_confirm_booking")],
        [InlineKeyboardButton("⬅️ Назад", callback_data=f"biz_date_{date_str}")],
    ]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def biz_confirm_booking(query, context, user_id, user):
    service_id = context.user_data.get("biz_booking_service_id")
    date_str = context.user_data.get("biz_booking_date")
    time_str = context.user_data.get("biz_booking_time")
    service = biz_get_service(service_id)
    needed = biz_slots_needed_for(service)
    start_hour = int(time_str.split(":")[0])

    if not biz_slot_available(date_str, start_hour, needed):
        await query.edit_message_text("Извините, это время уже заняли. Попробуйте выбрать другое.")
        return

    for i in range(needed):
        h = start_hour + i
        biz_bookings[(date_str, f"{h:02d}:00")] = {"user_id": user_id, "service_id": service_id}

    biz_user_bookings.setdefault(user_id, []).append(
        (date_str, time_str, service_id, user.username or user.first_name)
    )

    job_queue = context.application.job_queue
    if job_queue is not None:
        job = job_queue.run_once(
            biz_send_reminder,
            when=BIZ_REMINDER_DELAY_SECONDS,
            data={"chat_id": query.message.chat_id, "service_id": service_id, "date_str": date_str, "time_str": time_str},
        )
        biz_reminder_jobs[(user_id, date_str, time_str)] = job
    else:
        logging.warning("[biz] job_queue недоступен — напоминание не запланировано.")

    admin_text = (
        f"🆕 Новая запись!\nКлиент: @{user.username or user.first_name} (id {user.id})\n"
        f"Услуга: {service['name']}\nДата: {date_str}\nВремя: {time_str} (занимает {service['duration']} мин.)\n"
        f"Цена: {service['price']}₽"
    )

    keyboard = [
        [InlineKeyboardButton("📅 Записаться ещё", callback_data="biz_book_start")],
        [InlineKeyboardButton("📋 Мои записи", callback_data="biz_my_bookings")],
    ]
    await query.edit_message_text(
        "✅ Вы записаны! Если возникнут вопросы — с вами свяжутся напрямую.",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    await context.bot.send_message(
        chat_id=query.message.chat_id,
        text=f"📩 Это сообщение получил бы владелец бота (видно только владельцу):\n\n{admin_text}",
    )


async def biz_send_reminder(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    service = biz_get_service(data["service_id"])
    await context.bot.send_message(
        chat_id=data["chat_id"],
        text=(
            "⏰ (ДЕМО: в реальном проекте это пришло бы за день до визита)\n\n"
            f"Напоминаем! У вас запись:\nУслуга: {service['name']}\n"
            f"Дата: {data['date_str']}\nВремя: {data['time_str']}"
        ),
    )


async def biz_show_my_bookings(query, context, user_id):
    items = biz_user_bookings.get(user_id, [])
    if not items:
        text = "У вас нет активных записей."
        keyboard = [[InlineKeyboardButton("⬅️ Назад", callback_data="biz_back_main")]]
    else:
        lines, keyboard = [], []
        for date_str, time_str, service_id, _display_name in items:
            service = biz_get_service(service_id)
            lines.append(f"• {service['name']} — {date_str} {time_str}")
            keyboard.append([InlineKeyboardButton(
                f"❌ Отменить {date_str} {time_str}", callback_data=f"biz_cancel_{date_str}_{time_str}"
            )])
        text = "Ваши записи:\n\n" + "\n".join(lines)
        keyboard.append([InlineKeyboardButton("⬅️ Назад", callback_data="biz_back_main")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def biz_cancel_booking(query, context, user_id, user, date_str, time_str):
    key = (date_str, time_str)
    if key in biz_bookings and biz_bookings[key]["user_id"] == user_id:
        service_id = biz_bookings[key]["service_id"]
        service = biz_get_service(service_id)
        needed = biz_slots_needed_for(service)
        start_hour = int(time_str.split(":")[0])

        for i in range(needed):
            h = start_hour + i
            biz_bookings.pop((date_str, f"{h:02d}:00"), None)

        biz_user_bookings[user_id] = [
            b for b in biz_user_bookings.get(user_id, []) if not (b[0] == date_str and b[1] == time_str)
        ]

        job_key = (user_id, date_str, time_str)
        if job_key in biz_reminder_jobs:
            biz_reminder_jobs[job_key].schedule_removal()
            del biz_reminder_jobs[job_key]

        admin_text = (
            f"❌ ЗАПИСЬ БЫЛА ОТМЕНЕНА\nКлиент: @{user.username or user.first_name} (id {user.id})\n"
            f"Услуга: {service['name']}\nДата: {date_str}\nВремя: {time_str}"
        )

        keyboard = [
            [InlineKeyboardButton("📅 Записаться ещё", callback_data="biz_book_start")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="biz_back_main")],
        ]
        await query.edit_message_text("Вы отменили запись.", reply_markup=InlineKeyboardMarkup(keyboard))
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=f"📩 Это сообщение увидел бы владелец бота (видно только владельцу):\n\n{admin_text}",
        )
        return
    await biz_show_my_bookings(query, context, user_id)


async def biz_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    user = query.from_user
    data = query.data

    if data == "biz_back_main":
        await biz_show_main_menu(query, context)
    elif data == "biz_book_start":
        await biz_show_services(query, context)
    elif data.startswith("biz_service_"):
        service_id = int(data.split("_")[-1])
        await biz_show_dates(query, context, service_id)
    elif data.startswith("biz_date_"):
        date_str = data.split("_", 2)[-1]
        await biz_show_times(query, context, date_str)
    elif data.startswith("biz_time_"):
        time_str = data.split("_", 2)[-1]
        await biz_show_confirm(query, context, time_str)
    elif data == "biz_confirm_booking":
        await biz_confirm_booking(query, context, user_id, user)
    elif data == "biz_my_bookings":
        await biz_show_my_bookings(query, context, user_id)
    elif data.startswith("biz_cancel_"):
        rest = data[len("biz_cancel_"):]
        date_str, time_str = rest.split("_", 1)
        await biz_cancel_booking(query, context, user_id, user, date_str, time_str)
    elif data == "biz_show_schedule":
        await query.message.reply_text(biz_schedule_text())
    elif data == "biz_reset_test":
        for job in biz_reminder_jobs.values():
            job.schedule_removal()
        biz_reminder_jobs.clear()
        biz_bookings.clear()
        biz_user_bookings.clear()
        await query.message.reply_text("🧹 Все тестовые записи очищены.")
    elif data == "biz_show_help":
        await query.message.reply_text(BIZ_HELP_TEXT)


# ============================================================
#  МОДУЛЬ 3: СЕРВИСНЫЙ-БОТ / КОШЕЛЁК (svc_*) — через Mini App
# ============================================================
SVC_MINI_APP_URL = "https://kirillcasualo.github.io/wallet-app/"

SVC_WALLET_TEXT = (
    "💼 Демо-кошелёк (сервисный бот) — часть портфолио\n\n"
    "Этот раздел сделан как Mini-App — полноценное мини-приложение прямо "
    "внутри Telegram. По желанию такой же функционал можно собрать и через "
    "обычные кнопки бота — это вопрос вкуса и задач конкретного проекта.\n\n"
    "Внутри приложения:\n"
    "💰 баланс и пополнение\n"
    "↔️ переводы другим пользователям\n"
    "💳 виртуальная демо-карта\n"
    "📋 история операций\n\n"
    "Нажмите кнопку ниже, чтобы открыть 👇"
)


def svc_wallet_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📱 Открыть приложение", web_app=WebAppInfo(url=SVC_MINI_APP_URL))],
        [InlineKeyboardButton("🏠 Главное меню портфолио", callback_data="hub_main")],
    ])


# ============================================================
#  МОДУЛЬ 4: БОТ ДЛЯ СООБЩЕСТВ / МОДЕРАЦИЯ (mod_*)
# ============================================================
MOD_DEFAULT_RULES = (
    "📜 Правила сообщества:\n\n"
    "1. Будьте уважительны друг к другу\n"
    "2. Никакого спама и рекламы\n"
    "3. Сообщения старайтесь оставлять по теме чата"
)

MOD_LINK_PATTERN = re.compile(r"(https?://|www\.|t\.me/)", re.IGNORECASE)
MOD_WARNING_AUTODELETE_SECONDS = 6
MOD_WARN_LIMIT = 3
MOD_WARN_AUTOMUTE_MINUTES = 60
MOD_DEFAULT_MUTE_MINUTES = 60
MOD_MAX_PURGE = 200
MOD_LOG_CHAT_ID = ADMIN_CHAT_ID

mod_chat_rules = {}
mod_warns = {}
mod_muted_by_bot = {}
mod_recent_messages = {}
mod_shadowbanned = {}
mod_message_stats = {}
mod_shield_until = {}
mod_chat_slowmode_value = {}
mod_trial_polls = {}
mod_help_menu_owners = {}

MOD_SHIELD_BLOCKLIST = ["спам", "реклама", "крипта", "заработок"]

MOD_ROAST_LINES = [
    "Видел твою скорость чтения правил? Улитки быстрее.",
    "Ты как Wi-Fi в подвале — вроде тут, а толку чуть.",
    "Твой уровень аргументации напомнил мне капчу: и я не робот, и ты не прав.",
    "Твои сообщения как реклама — никто не просил, но все увидели.",
    "Сообщение принято. Жюри было не впечатлено.",
]


async def mod_log_action(context, chat, action, executor, target=None, extra=""):
    chat_title = getattr(chat, "title", None) or "Личный чат"
    lines = [
        f"📝 Лог действия в «{chat_title}»",
        f"Действие: {action}",
        f"Исполнитель: {executor.first_name} (@{executor.username or '—'})",
    ]
    if target:
        lines.append(f"Цель: {target.first_name} (@{target.username or '—'})")
    if extra:
        lines.append(extra)
    lines.append(f"Время: {datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M UTC')}")
    try:
        await context.bot.send_message(MOD_LOG_CHAT_ID, "\n".join(lines))
    except Exception as e:
        logging.warning(f"[mod] Не удалось отправить лог: {e}")


async def mod_is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    member = await context.bot.get_chat_member(update.effective_chat.id, update.effective_user.id)
    return member.status in ("administrator", "creator")


async def mod_resolve_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.reply_to_message:
        return update.message.reply_to_message.from_user
    if context.args:
        first = context.args[0]
        if first.startswith("@"):
            try:
                chat = await context.bot.get_chat(first)
                member = await context.bot.get_chat_member(update.effective_chat.id, chat.id)
                return member.user
            except Exception:
                return None
    return None


def mod_parse_duration(text):
    match = re.fullmatch(r"(\d+)([smhd])", text.strip().lower())
    if not match:
        return None
    value, unit = int(match.group(1)), match.group(2)
    if unit == "s":
        return timedelta(seconds=value)
    if unit == "m":
        return timedelta(minutes=value)
    if unit == "h":
        return timedelta(hours=value)
    if unit == "d":
        return timedelta(days=value)


def mod_remaining_args_after_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.reply_to_message:
        return context.args
    if context.args:
        return context.args[1:]
    return []


MOD_HELP_CATEGORIES = {
    "setup": (
        "⚙️ Как настроить бота\n\n"
        "1. Добавьте бота в группу (через профиль бота → «Добавить в группу»)\n\n"
        "2. Сделайте его администратором: Настройки группы → Administrators → "
        "Add Admin → выберите бота. Без этого он не сможет удалять сообщения, "
        "банить и ограничивать участников\n\n"
        "3. По желанию задайте свои правила: /setrules текст правил "
        "(по умолчанию используются стандартные)\n\n"
        "4. Антиспам по ссылкам и приветствие новых участников включаются "
        "автоматически — ничего дополнительно настраивать не нужно\n\n"
        "5. Чтобы получать лог действий модерации — просто напишите боту в "
        "личные сообщения /start хотя бы раз"
    ),
    "general": (
        "🧩 Общие команды\n\n"
        "/rules — показать правила\n"
        "/setrules текст — задать правила (админ)\n"
        "/poll Вопрос? / Вариант 1 / Вариант 2 — создать опрос"
    ),
    "moderation": (
        "🛠 Модерация\n(отвечать на сообщение пользователя или указывать @username)\n\n"
        "/ban /unban /kick\n/mute [время] /unmute — например /mute 30m\n"
        "/warn [причина] /unwarn /warns\n/purge число — удалить последние N сообщений\n"
        "/slowmode секунды — 0 чтобы выключить"
    ),
    "fun": (
        "🎭 Необычное\n\n"
        "/shadowban /unshadowban — скрытый бан\n/roast — шуточный разнос + короткий мут\n"
        "/amnesty — снять все варны и муты\n/trial — голосование чата за бан\n"
        "/toxic — демо-анализ токсичности (без настоящей нейросети)\n"
        "/shield [минуты] — усиленная фильтрация (по умолчанию 10 мин.)"
    ),
    "utils": (
        "📊 Утилиты\n\n"
        "/report — пожаловаться на сообщение (ответом)\n/stat — топ активных участников\n"
        "/locks — какие ограничения сейчас активны\n\n"
        "📝 Лог действий: каждое модераторское действие (бан, мут, варн, кик и т.д.) "
        "автоматически записывается и присылается владельцу бота в личные сообщения. "
        "Полезно, если модераторов несколько и нужна прозрачность."
    ),
}


def mod_category_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧩 Общие", callback_data="help_general")],
        [InlineKeyboardButton("🛠 Модерация", callback_data="help_moderation")],
        [InlineKeyboardButton("🎭 Необычное", callback_data="help_fun")],
        [InlineKeyboardButton("📊 Утилиты", callback_data="help_utils")],
        [InlineKeyboardButton("⚙️ Как настроить бота", callback_data="help_setup")],
    ])


def mod_start_keyboard(include_hub_button=False):
    rows = list(mod_category_keyboard().inline_keyboard)
    if include_hub_button:
        rows.append([InlineKeyboardButton("🏠 Главное меню портфолио", callback_data="hub_main")])
    return InlineKeyboardMarkup(rows)


def mod_help_menu_keyboard(include_hub_button=False):
    rows = list(mod_category_keyboard().inline_keyboard)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="help_home")])
    return InlineKeyboardMarkup(rows)


MOD_HELP_INTRO = (
    "ℹ️ Выберите категорию, чтобы увидеть команды:\n\n"
    "Всё ограничено только вашей фантазией — какую команду придумаете, такую и сделаем 😉"
)

MOD_START_TEXT = (
    "👋 Привет! Это демо-бот для модерации сообществ — часть портфолио.\n\n"
    "Добавь меня в группу как администратора (с правом удалять сообщения, "
    "банить и ограничивать участников), и я буду:\n\n"
    "• Приветствовать новых участников\n"
    "• Показывать правила по команде /rules\n"
    "• Создавать опросы по команде /poll\n"
    "• Удалять сообщения со ссылками от не-админов\n"
    "• Модерировать чат: /ban /mute /warn и другие\n\n"
    "Напиши /help или нажми ниже, чтобы увидеть полный список команд 👇"
)


async def mod_help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text(MOD_HELP_INTRO, reply_markup=mod_help_menu_keyboard())
    mod_help_menu_owners[msg.message_id] = update.effective_user.id


async def mod_help_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    message_id = query.message.message_id
    owner_id = mod_help_menu_owners.get(message_id)

    if owner_id is not None and query.from_user.id != owner_id:
        await query.answer("⛔ Это меню вызвал другой пользователь.", show_alert=True)
        return

    await query.answer()
    data = query.data
    is_private = update.effective_chat.type == "private"

    if data == "help_home":
        await query.edit_message_text(MOD_START_TEXT, reply_markup=mod_start_keyboard(is_private))
        return
    if data == "help_back":
        await query.edit_message_text(MOD_HELP_INTRO, reply_markup=mod_help_menu_keyboard())
        return

    category = data.replace("help_", "")
    text = MOD_HELP_CATEGORIES.get(category)
    if not text:
        return
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="help_back")]])
    await query.edit_message_text(text, reply_markup=keyboard)


async def mod_show_rules_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = update.effective_chat.id
    text = mod_chat_rules.get(chat_id, MOD_DEFAULT_RULES)
    await context.bot.send_message(chat_id, text)


async def mod_rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = mod_chat_rules.get(chat_id, MOD_DEFAULT_RULES)
    await update.message.reply_text(text)


async def mod_setrules_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        await update.message.reply_text("Эта команда работает только в группах.")
        return
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор группы может менять правила.")
        return
    parts = update.message.text.split(" ", 1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text("Использование: /setrules текст правил")
        return
    mod_chat_rules[update.effective_chat.id] = "📜 Правила сообщества:\n\n" + parts[1].strip()
    await update.message.reply_text("✅ Правила обновлены.")


async def mod_poll_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parts = update.message.text.split(" ", 1)
    if len(parts) < 2:
        await update.message.reply_text("Использование:\n/poll Вопрос? / Вариант 1 / Вариант 2 / Вариант 3")
        return
    options_raw = [p.strip() for p in parts[1].split("/")]
    if len(options_raw) < 3:
        await update.message.reply_text(
            "Нужен вопрос и минимум 2 варианта ответа, разделённые символом /\n\n"
            "Например:\n/poll Какой формат встречи удобнее? / Онлайн / Очно / Без разницы"
        )
        return
    question = options_raw[0]
    options = options_raw[1:]
    await context.bot.send_poll(chat_id=update.effective_chat.id, question=question, options=options, is_anonymous=True)


async def mod_welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("📜 Правила", callback_data="show_rules")]])
    for member in update.message.new_chat_members:
        name = member.first_name or member.username or "друг"
        await update.message.reply_text(
            f"👋 Привет, {name}! Добро пожаловать в чат.\n\nПеред тем как начать — гляньте правила 👇",
            reply_markup=keyboard,
        )


async def mod_antispam_filter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message or not message.text:
        return
    chat_id = update.effective_chat.id
    user = update.effective_user

    if user.id in mod_shadowbanned.get(chat_id, set()):
        try:
            await message.delete()
        except Exception:
            pass
        return

    has_link = bool(MOD_LINK_PATTERN.search(message.text))
    shield_active = chat_id in mod_shield_until and datetime.now(timezone.utc) < mod_shield_until[chat_id]
    has_blocked_word = shield_active and any(word in message.text.lower() for word in MOD_SHIELD_BLOCKLIST)

    if not has_link and not has_blocked_word:
        return

    member = await context.bot.get_chat_member(chat_id, user.id)
    if member.status in ("administrator", "creator"):
        return

    try:
        await message.delete()
    except Exception as e:
        logging.warning(f"[mod] Не удалось удалить сообщение: {e}")
        return

    reason = "ссылки запрещены в этом чате" if has_link else "сообщение заблокировано режимом 🛡 Shield"
    warning = await context.bot.send_message(chat_id, f"🚫 Сообщение от {user.first_name} удалено — {reason}.")
    await asyncio.sleep(MOD_WARNING_AUTODELETE_SECONDS)
    try:
        await warning.delete()
    except Exception:
        pass


async def mod_track_messages_for_purge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat_id = update.effective_chat.id
    mod_recent_messages.setdefault(chat_id, deque(maxlen=500)).append(update.message.message_id)
    if update.message.text and not update.message.text.startswith("/"):
        user = update.effective_user
        chat_stats = mod_message_stats.setdefault(chat_id, {})
        entry = chat_stats.setdefault(user.id, {"name": user.first_name, "count": 0})
        entry["count"] += 1


async def mod_ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, target.id)
        await update.message.reply_text(f"🔨 {target.first_name} забанен навсегда.")
        await mod_log_action(context, update.effective_chat, "🔨 Бан", update.effective_user, target)
    except Exception as e:
        await update.message.reply_text(f"Не удалось забанить: {e}")


async def mod_unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Укажите @username — для unban reply не подойдёт.")
        return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, target.id, only_if_banned=True)
        await update.message.reply_text(f"✅ {target.first_name} разбанен.")
        await mod_log_action(context, update.effective_chat, "✅ Разбан", update.effective_user, target)
    except Exception as e:
        await update.message.reply_text(f"Не удалось разбанить: {e}")


async def mod_kick_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    try:
        chat_id = update.effective_chat.id
        await context.bot.ban_chat_member(chat_id, target.id)
        await context.bot.unban_chat_member(chat_id, target.id)
        await update.message.reply_text(f"👋 {target.first_name} удалён из чата.")
        await mod_log_action(context, update.effective_chat, "👋 Kick", update.effective_user, target)
    except Exception as e:
        await update.message.reply_text(f"Не удалось выполнить kick: {e}")


async def mod_mute_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    extra_args = mod_remaining_args_after_target(update, context)
    duration = mod_parse_duration(extra_args[0]) if extra_args else None
    if duration is None:
        duration = timedelta(minutes=MOD_DEFAULT_MUTE_MINUTES)
    until = datetime.now(timezone.utc) + duration
    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id, target.id, permissions=ChatPermissions(can_send_messages=False), until_date=until
        )
        mod_muted_by_bot.setdefault(update.effective_chat.id, set()).add(target.id)
        duration_label = extra_args[0] if extra_args else f"{MOD_DEFAULT_MUTE_MINUTES}m"
        await update.message.reply_text(f"🔇 {target.first_name} в муте на {duration_label}.")
        await mod_log_action(context, update.effective_chat, "🔇 Мут", update.effective_user, target, extra=f"Длительность: {duration_label}")
    except Exception as e:
        await update.message.reply_text(f"Не удалось замьютить: {e}")


async def mod_unmute_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id, target.id,
            permissions=ChatPermissions(can_send_messages=True, can_send_other_messages=True, can_send_polls=True, can_add_web_page_previews=True),
        )
        mod_muted_by_bot.get(update.effective_chat.id, set()).discard(target.id)
        await update.message.reply_text(f"🔊 {target.first_name} снова может писать.")
        await mod_log_action(context, update.effective_chat, "🔊 Размут", update.effective_user, target)
    except Exception as e:
        await update.message.reply_text(f"Не удалось снять мут: {e}")


async def mod_warn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    extra_args = mod_remaining_args_after_target(update, context)
    reason = " ".join(extra_args) if extra_args else "без указания причины"
    chat_id = update.effective_chat.id
    chat_warns = mod_warns.setdefault(chat_id, {})
    chat_warns[target.id] = chat_warns.get(target.id, 0) + 1
    count = chat_warns[target.id]

    if count >= MOD_WARN_LIMIT:
        chat_warns[target.id] = 0
        until = datetime.now(timezone.utc) + timedelta(minutes=MOD_WARN_AUTOMUTE_MINUTES)
        try:
            await context.bot.restrict_chat_member(chat_id, target.id, permissions=ChatPermissions(can_send_messages=False), until_date=until)
            mod_muted_by_bot.setdefault(chat_id, set()).add(target.id)
            await update.message.reply_text(
                f"⚠️ {target.first_name} получил {MOD_WARN_LIMIT}-е предупреждение ({reason}) "
                f"и автоматически замьючен на {MOD_WARN_AUTOMUTE_MINUTES} минут. Счётчик сброшен."
            )
            await mod_log_action(context, update.effective_chat, "⚠️ Варн (автомут)", update.effective_user, target, extra=f"Причина: {reason}")
        except Exception as e:
            await update.message.reply_text(f"Предупреждение выдано, но не удалось замьютить: {e}")
    else:
        await update.message.reply_text(f"⚠️ {target.first_name} получил предупреждение ({reason}). Всего: {count}/{MOD_WARN_LIMIT}.")
        await mod_log_action(context, update.effective_chat, "⚠️ Варн", update.effective_user, target, extra=f"Причина: {reason} ({count}/{MOD_WARN_LIMIT})")


async def mod_unwarn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    extra_args = mod_remaining_args_after_target(update, context)
    chat_id = update.effective_chat.id
    chat_warns = mod_warns.setdefault(chat_id, {})
    if extra_args and extra_args[0].lower() == "all":
        chat_warns[target.id] = 0
        await update.message.reply_text(f"✅ Все предупреждения {target.first_name} сняты.")
    else:
        chat_warns[target.id] = max(0, chat_warns.get(target.id, 0) - 1)
        await update.message.reply_text(f"✅ Снято одно предупреждение у {target.first_name}. Осталось: {chat_warns[target.id]}/{MOD_WARN_LIMIT}.")


async def mod_warns_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = await mod_resolve_target(update, context)
    if not target:
        target = update.effective_user
    count = mod_warns.get(update.effective_chat.id, {}).get(target.id, 0)
    await update.message.reply_text(f"📋 У {target.first_name} предупреждений: {count}/{MOD_WARN_LIMIT}.")


async def mod_purge_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /purge число (например /purge 20)")
        return
    count = min(int(context.args[0]), MOD_MAX_PURGE)
    chat_id = update.effective_chat.id
    buffer = mod_recent_messages.get(chat_id, deque())
    ids_to_delete = list(buffer)[-(count + 1):-1]
    deleted = 0
    for msg_id in ids_to_delete:
        try:
            await context.bot.delete_message(chat_id, msg_id)
            deleted += 1
        except Exception:
            pass
    try:
        await update.message.delete()
    except Exception:
        pass
    notice = await context.bot.send_message(chat_id, f"🧹 Удалено сообщений: {deleted}.")
    await mod_log_action(context, update.effective_chat, "🧹 Purge", update.effective_user, extra=f"Удалено: {deleted}")
    await asyncio.sleep(4)
    try:
        await notice.delete()
    except Exception:
        pass


async def mod_slowmode_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /slowmode секунды (0 — выключить)")
        return
    seconds = int(context.args[0])
    try:
        await context.bot.set_chat_slow_mode_delay(update.effective_chat.id, seconds)
        mod_chat_slowmode_value[update.effective_chat.id] = seconds if seconds > 0 else None
        if seconds == 0:
            await update.message.reply_text("✅ Слоумод выключен.")
        else:
            await update.message.reply_text(f"🐢 Слоумод включён: 1 сообщение в {seconds} сек.")
        await mod_log_action(context, update.effective_chat, "🐢 Слоумод", update.effective_user, extra=f"{seconds} сек.")
    except Exception as e:
        await update.message.reply_text(f"Не удалось включить слоумод: {e}")


async def mod_shadowban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    mod_shadowbanned.setdefault(update.effective_chat.id, set()).add(target.id)
    await update.message.reply_text(f"👻 {target.first_name} теперь в shadowban.")
    await mod_log_action(context, update.effective_chat, "👻 Shadowban", update.effective_user, target)


async def mod_unshadowban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    mod_shadowbanned.get(update.effective_chat.id, set()).discard(target.id)
    await update.message.reply_text(f"✅ {target.first_name} больше не в shadowban.")


async def mod_roast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    joke = random.choice(MOD_ROAST_LINES)
    await update.message.reply_text(f"🔥 {target.first_name}, {joke}")
    chat_id = update.effective_chat.id
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    try:
        await context.bot.restrict_chat_member(chat_id, target.id, permissions=ChatPermissions(can_send_messages=False), until_date=until)
        mod_muted_by_bot.setdefault(chat_id, set()).add(target.id)
        await update.message.reply_text("🤐 ...и отправляется подумать на 5 минут.")
        await mod_log_action(context, update.effective_chat, "🔥 Roast + мут 5 мин.", update.effective_user, target)
    except Exception:
        pass


async def mod_amnesty_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    chat_id = update.effective_chat.id
    mod_warns[chat_id] = {}
    unmuted = 0
    for user_id in list(mod_muted_by_bot.get(chat_id, set())):
        try:
            await context.bot.restrict_chat_member(
                chat_id, user_id,
                permissions=ChatPermissions(can_send_messages=True, can_send_other_messages=True, can_send_polls=True, can_add_web_page_previews=True),
            )
            unmuted += 1
        except Exception:
            pass
    mod_muted_by_bot[chat_id] = set()
    await update.message.reply_text(f"🎉 Амнистия! Сброшены все предупреждения, снят мут с {unmuted} участников.")
    await mod_log_action(context, update.effective_chat, "🎉 Амнистия", update.effective_user, extra=f"Размьючено: {unmuted}")


async def mod_trial_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    chat_id = update.effective_chat.id
    message = await context.bot.send_poll(
        chat_id=chat_id, question=f"Бан для {target.first_name}: за или против?",
        options=["✅ Забанить", "❌ Не банить"], is_anonymous=False,
    )
    mod_trial_polls[message.poll.id] = {"chat_id": chat_id, "target_id": target.id, "target_name": target.first_name}
    await update.message.reply_text("🗳 Голосование запущено на 30 секунд...")
    await asyncio.sleep(30)
    info = mod_trial_polls.pop(message.poll.id, None)
    try:
        await context.bot.stop_poll(chat_id, message.message_id)
    except Exception:
        pass
    if info is None:
        return
    votes = info.get("votes", {})
    ban_votes = sum(1 for v in votes.values() if v == 0)
    against_votes = sum(1 for v in votes.values() if v == 1)
    if ban_votes > against_votes and ban_votes > 0:
        try:
            await context.bot.ban_chat_member(chat_id, target.id)
            await context.bot.send_message(chat_id, f"⚖️ Суд решил: {target.first_name} забанен ({ban_votes} за, {against_votes} против).")
            await mod_log_action(context, update.effective_chat, "⚖️ Trial → бан", update.effective_user, target, extra=f"За: {ban_votes}, против: {against_votes}")
        except Exception as e:
            await context.bot.send_message(chat_id, f"Суд решил банить, но не получилось: {e}")
    else:
        await context.bot.send_message(chat_id, f"⚖️ {target.first_name} оправдан ({against_votes} против, {ban_votes} за).")
        await mod_log_action(context, update.effective_chat, "⚖️ Trial → оправдан", update.effective_user, target, extra=f"За: {ban_votes}, против: {against_votes}")


async def mod_trial_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    answer = update.poll_answer
    info = mod_trial_polls.get(answer.poll_id)
    if not info:
        return
    if answer.option_ids:
        info.setdefault("votes", {})[answer.user.id] = answer.option_ids[0]


async def mod_toxic_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = await mod_resolve_target(update, context)
    if not target:
        await update.message.reply_text("Ответьте на сообщение пользователя или укажите @username.")
        return
    score = random.randint(0, 100)
    bar = "█" * (score // 10) + "░" * (10 - score // 10)
    await update.message.reply_text(f"🧪 Анализ токсичности {target.first_name} (демо):\n\n[{bar}] {score}%")


async def mod_shield_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await mod_is_admin(update, context):
        await update.message.reply_text("⛔ Только администратор может это делать.")
        return
    minutes = 10
    if context.args and context.args[0].isdigit():
        minutes = int(context.args[0])
    chat_id = update.effective_chat.id
    mod_shield_until[chat_id] = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    await update.message.reply_text(f"🛡 Shield включён на {minutes} минут.")
    await mod_log_action(context, update.effective_chat, "🛡 Shield включён", update.effective_user, extra=f"{minutes} мин.")


async def mod_report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.reply_to_message:
        await update.message.reply_text("Ответьте этой командой на сообщение, которое хотите пожаловаться.")
        return
    reported_message = update.message.reply_to_message
    chat_id = update.effective_chat.id
    reporter = update.effective_user
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
    except Exception:
        await update.message.reply_text("Не удалось получить список администраторов.")
        return
    sent = 0
    for admin in admins:
        if admin.user.is_bot:
            continue
        try:
            await context.bot.send_message(
                admin.user.id,
                f"🚩 Жалоба в чате «{update.effective_chat.title}»\nОт: {reporter.first_name}\n"
                f"На сообщение от: {reported_message.from_user.first_name}\n\n"
                f"Текст: {reported_message.text or '(не текстовое сообщение)'}",
            )
            sent += 1
        except Exception:
            pass
    try:
        await update.message.delete()
    except Exception:
        pass
    if sent:
        await context.bot.send_message(chat_id, "🚩 Жалоба отправлена администраторам.")
    else:
        await context.bot.send_message(chat_id, "🚩 Жалоба зафиксирована, но не доставлена — админы должны сначала написать боту в личку.")


async def mod_stat_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    stats = mod_message_stats.get(chat_id, {})
    if not stats:
        await update.message.reply_text("Пока нет статистики — напишите что-нибудь в чат.")
        return
    top = sorted(stats.values(), key=lambda e: e["count"], reverse=True)[:5]
    lines = [f"{i+1}. {e['name']} — {e['count']} сообщ." for i, e in enumerate(top)]
    await update.message.reply_text("📊 Топ активных участников:\n\n" + "\n".join(lines))


async def mod_locks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    lines = ["🔒 Текущие ограничения чата:", "", "• Ссылки — запрещены всегда (демо-антиспам)"]
    if chat_id in mod_shield_until and datetime.now(timezone.utc) < mod_shield_until[chat_id]:
        remaining = int((mod_shield_until[chat_id] - datetime.now(timezone.utc)).total_seconds() // 60) + 1
        lines.append(f"• 🛡 Shield активен ещё ~{remaining} мин.")
    else:
        lines.append("• 🛡 Shield — выключен")
    slowmode = mod_chat_slowmode_value.get(chat_id)
    lines.append(f"• 🐢 Слоумод: 1 сообщение в {slowmode} сек." if slowmode else "• 🐢 Слоумод — выключен")
    await update.message.reply_text("\n".join(lines))


# ============================================================
#  ЕДИНАЯ ТОЧКА ВХОДА /start
# ============================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        await update.message.reply_text(HUB_TEXT, reply_markup=hub_menu_keyboard())
    else:
        msg = await update.message.reply_text(MOD_START_TEXT, reply_markup=mod_start_keyboard(False))
        mod_help_menu_owners[msg.message_id] = update.effective_user.id


# ============================================================
#  ОБЩИЙ ТЕКСТОВЫЙ ОБРАБОТЧИК (только личные сообщения, не команды)
# ============================================================
async def private_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("shop_awaiting_address"):
        await shop_address_handler(update, context)


def main():
    shop_load_products_from_sheet()
    app = Application.builder().token(BOT_TOKEN).build()

    # --- старт и хаб ---
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(hub_router, pattern="^hub_"))

    # --- магазин ---
    app.add_handler(CommandHandler("reload", lambda u, c: shop_load_products_from_sheet()))
    app.add_handler(CallbackQueryHandler(shop_button_handler, pattern="^shop_"))

    # --- бизнес-бот ---
    app.add_handler(CommandHandler("myschedule", lambda u, c: u.message.reply_text(biz_schedule_text())))
    app.add_handler(CallbackQueryHandler(biz_button_handler, pattern="^biz_"))

    # --- модерация ---
    app.add_handler(CommandHandler("help", mod_help_command))
    app.add_handler(CommandHandler("rules", mod_rules_command))
    app.add_handler(CommandHandler("setrules", mod_setrules_command))
    app.add_handler(CommandHandler("poll", mod_poll_command))
    app.add_handler(CommandHandler("ban", mod_ban_command))
    app.add_handler(CommandHandler("unban", mod_unban_command))
    app.add_handler(CommandHandler("kick", mod_kick_command))
    app.add_handler(CommandHandler("mute", mod_mute_command))
    app.add_handler(CommandHandler("unmute", mod_unmute_command))
    app.add_handler(CommandHandler("warn", mod_warn_command))
    app.add_handler(CommandHandler("unwarn", mod_unwarn_command))
    app.add_handler(CommandHandler("warns", mod_warns_command))
    app.add_handler(CommandHandler("purge", mod_purge_command))
    app.add_handler(CommandHandler("slowmode", mod_slowmode_command))
    app.add_handler(CommandHandler("shadowban", mod_shadowban_command))
    app.add_handler(CommandHandler("unshadowban", mod_unshadowban_command))
    app.add_handler(CommandHandler("roast", mod_roast_command))
    app.add_handler(CommandHandler("amnesty", mod_amnesty_command))
    app.add_handler(CommandHandler("trial", mod_trial_command))
    app.add_handler(CommandHandler("toxic", mod_toxic_command))
    app.add_handler(CommandHandler("shield", mod_shield_command))
    app.add_handler(CommandHandler("report", mod_report_command))
    app.add_handler(CommandHandler("stat", mod_stat_command))
    app.add_handler(CommandHandler("locks", mod_locks_command))
    app.add_handler(PollAnswerHandler(mod_trial_poll_answer))
    app.add_handler(CallbackQueryHandler(mod_help_button_handler, pattern="^help_"))
    app.add_handler(CallbackQueryHandler(mod_show_rules_button, pattern="^show_rules$"))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, mod_welcome_new_members))
    app.add_handler(MessageHandler(filters.TEXT & filters.ChatType.GROUPS & ~filters.COMMAND, mod_antispam_filter))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, mod_track_messages_for_purge), group=1)

    # --- общий текстовый обработчик (только личка) ---
    app.add_handler(MessageHandler(filters.TEXT & filters.ChatType.PRIVATE & ~filters.COMMAND, private_text_router))

    print("Портфолио-бот запущен...")
    app.run_polling()


if __name__ == "__main__":
    main()
