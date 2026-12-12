import os
import json
import html
import base64
import random
import sqlite3
import urllib.request
import urllib.error
import urllib.parse
import uuid

from datetime import datetime, timedelta

import telebot
from telebot import types

# =========================================================
# НАСТРОЙКИ
# =========================================================

TOKEN = os.getenv("BOT_TOKEN")
PENDING_PHOTO = {}
SHOP_URL = "https://qwerbisreg-star.github.io/Kaprizka/?v=2"
DB_NAME = "kapriz.db"

ADMIN_IDS = set()

for value in [
    os.getenv("ADMIN_CHAT_ID", ""),
    os.getenv("ADMIN_IDS", ""),
    os.getenv("ADMIN_MAR_ID", "")
]:
    for part in value.split(","):
        part = part.strip()
        if part:
            try:
                ADMIN_IDS.add(int(part))
            except ValueError:
                pass

if not TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN в Secrets")

if not ADMIN_IDS:
    raise RuntimeError("Не найден ADMIN_CHAT_ID или ADMIN_IDS в Secrets")

bot = telebot.TeleBot(TOKEN)


def is_admin(user_id):
    return user_id in ADMIN_IDS


def h(value):
    return html.escape(str(value or ""))


def db():
    conn = sqlite3.connect(DB_NAME, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def send_admins(text, **kwargs):
    for admin_id in ADMIN_IDS:
        try:
            bot.send_message(admin_id, text, **kwargs)
        except Exception as e:
            print(f"Не удалось отправить сообщение админу {admin_id}: {e}")


# =========================================================
# БАЗА ДАННЫХ И БЕЗОПАСНОЕ ОБНОВЛЕНИЕ СТАРОЙ БАЗЫ
# =========================================================

def column_exists(conn, table, column):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row["name"] == column for row in rows)


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS customers (
                telegram_id INTEGER PRIMARY KEY,
                first_name TEXT,
                username TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER,
                total REAL,
                items_json TEXT,
                status TEXT DEFAULT 'pending',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        if not column_exists(conn, "customers", "invited_by"):
            conn.execute(
                "ALTER TABLE customers ADD COLUMN invited_by INTEGER"
            )

        if not column_exists(conn, "orders", "paid_at"):
            conn.execute(
                "ALTER TABLE orders ADD COLUMN paid_at TEXT"
            )

        conn.execute("""
            UPDATE orders
            SET paid_at = created_at
            WHERE status = 'paid' AND paid_at IS NULL
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_rewards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inviter_id INTEGER NOT NULL,
                referred_id INTEGER NOT NULL UNIQUE,
                paid_order_id INTEGER NOT NULL UNIQUE,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS raffles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                segment TEXT NOT NULL,
                draw_date TEXT DEFAULT CURRENT_TIMESTAMP,
                ticket_count INTEGER,
                participant_count INTEGER,
                winner_id INTEGER,
                winner_name TEXT
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_orders_status
            ON orders(status)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_orders_customer
            ON orders(telegram_id)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_customers_invited
            ON customers(invited_by)
        """)


# =========================================================
# ПОКУПАТЕЛИ И РЕФЕРАЛЬНАЯ СИСТЕМА
# =========================================================

def save_customer(user, referrer_id=None):
    with db() as conn:
        existing = conn.execute(
            "SELECT telegram_id FROM customers WHERE telegram_id = ?",
            (user.id,)
        ).fetchone()

        if existing:
            conn.execute("""
                UPDATE customers
                SET first_name = ?, username = ?
                WHERE telegram_id = ?
            """, (
                user.first_name or "Покупатель",
                user.username or "",
                user.id
            ))
            return False

        if referrer_id == user.id:
            referrer_id = None

        if referrer_id:
            referrer = conn.execute(
                "SELECT telegram_id FROM customers WHERE telegram_id = ?",
                (referrer_id,)
            ).fetchone()

            if not referrer:
                referrer_id = None

        conn.execute("""
            INSERT INTO customers
            (telegram_id, first_name, username, invited_by)
            VALUES (?, ?, ?, ?)
        """, (
            user.id,
            user.first_name or "Покупатель",
            user.username or "",
            referrer_id
        ))

        return True


def get_referral_link(user_id):
    username = bot.get_me().username
    if not username:
        return None
    return f"https://t.me/{username}?start=ref_{user_id}"


def referral_info(user_id):
    with db() as conn:
        invited = conn.execute("""
            SELECT COUNT(*) AS amount
            FROM customers
            WHERE invited_by = ?
        """, (user_id,)).fetchone()["amount"]

        paid = conn.execute("""
            SELECT COUNT(*) AS amount
            FROM referral_rewards
            WHERE inviter_id = ?
        """, (user_id,)).fetchone()["amount"]

    return invited, paid, paid


def award_referral_if_first_paid(conn, buyer_id, order_id):
    customer = conn.execute("""
        SELECT invited_by
        FROM customers
        WHERE telegram_id = ?
    """, (buyer_id,)).fetchone()

    if not customer or not customer["invited_by"]:
        return None

    previous_paid = conn.execute("""
        SELECT COUNT(*) AS amount
        FROM orders
        WHERE telegram_id = ?
          AND status = 'paid'
          AND id != ?
    """, (buyer_id, order_id)).fetchone()["amount"]

    if previous_paid:
        return None

    inviter_id = customer["invited_by"]

    conn.execute("""
        INSERT OR IGNORE INTO referral_rewards
        (inviter_id, referred_id, paid_order_id)
        VALUES (?, ?, ?)
    """, (inviter_id, buyer_id, order_id))

    reward = conn.execute("""
        SELECT id FROM referral_rewards
        WHERE referred_id = ?
    """, (buyer_id,)).fetchone()

    if reward:
        return inviter_id

    return None


# =========================================================
# МЕНЮ МАГАЗИНА
# =========================================================

def welcome_buttons(user_id):
    keyboard = types.InlineKeyboardMarkup()

    shop_url = SHOP_URL + ("&admin=1" if is_admin(user_id) else "")
    keyboard.add(
        types.InlineKeyboardButton(
            "🎈 Перейти в магазин «Капризка»",
            web_app=types.WebAppInfo(url=shop_url)
        )
    )

    keyboard.add(
        types.InlineKeyboardButton(
            "🎁 Пригласить друзей",
            callback_data="referral"
        )
    )

    if is_admin(user_id):
        keyboard.add(
            types.InlineKeyboardButton(
                "⚙️ Админ-панель",
                callback_data="admin_menu"
            )
        )

    keyboard.row(
        types.InlineKeyboardButton(
            "🛍 Как заказать",
            callback_data="how_to_order"
        ),
        types.InlineKeyboardButton(
            "📞 Контакты",
            callback_data="contacts"
        )
    )

    return keyboard


def show_main_menu(chat_id, user_id=None, user_name="друг"):
    photo_url = (
        "https://images.unsplash.com/"
        "photo-1530103862676-de8c9debad1d"
        "?auto=format&fit=crop&w=1200&q=90"
    )

    caption = (
        "🎈 <b>КАПРИЗКА</b>\n\n"
        f"👋 Здравствуйте, <b>{h(user_name)}</b>!\n\n"
        "Воздушные шары и праздничное настроение!\n\n"
        "Выбирайте понравившиеся шары и оформляйте "
        "заказ прямо в нашем магазине."
    )

    try:
        bot.send_photo(
            chat_id,
            photo_url,
            caption=caption,
            parse_mode="HTML",
            reply_markup=welcome_buttons(user_id)
        )
    except Exception as e:
        print("Ошибка загрузки фотографии:", e)
        bot.send_message(
            chat_id,
            caption,
            parse_mode="HTML",
            reply_markup=welcome_buttons(user_id)
        )


# =========================================================
# СТАРТ И ЛИЧНЫЕ КОМАНДЫ
# =========================================================

@bot.message_handler(commands=["start"])
def start(message):
    referrer_id = None
    parts = message.text.split(maxsplit=1)

    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            referrer_id = int(parts[1][4:])
        except ValueError:
            referrer_id = None

    is_new = save_customer(message.from_user, referrer_id)

    if is_new and referrer_id and referrer_id != message.from_user.id:
        try:
            bot.send_message(
                referrer_id,
                "🎈 По вашей ссылке зарегистрировался новый покупатель!\n"
                "Реферальный билет будет начислен после его первой "
                "оплаченной покупки."
            )
        except Exception:
            pass

    bot.send_message(
        message.chat.id,
        "🎈 Открываем «Капризка»…",
        reply_markup=types.ReplyKeyboardRemove()
    )

    show_main_menu(
        message.chat.id,
        message.from_user.id,
        message.from_user.first_name or "друг"
    )


@bot.message_handler(commands=["id"])
def get_id(message):
    bot.send_message(
        message.chat.id,
        f"Ваш Telegram ID: <code>{message.from_user.id}</code>",
        parse_mode="HTML"
    )


@bot.message_handler(commands=["referral", "ref"])
def my_referral(message):
    save_customer(message.from_user)
    send_referral_info(message)


def send_referral_info(message):
    try:
        link = get_referral_link(message.from_user.id)
        if not link:
            bot.send_message(
                message.chat.id,
                "Реферальная ссылка недоступна: у бота нет username."
            )
            return

        invited, paid, tickets = referral_info(message.from_user.id)
        share_url = (
            "https://t.me/share/url?url="
            + urllib.parse.quote(link, safe="")
            + "&text="
            + urllib.parse.quote("Загляни в «Капризка» — шары и подарки 🎈", safe="")
        )

        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(
            types.InlineKeyboardButton("📤 Поделиться ссылкой", url=share_url)
        )

        bot.send_message(
            message.chat.id,
            "🎁 <b>Ваша реферальная программа</b>\n\n"
            f"👥 Приглашено: <b>{invited}</b>\n"
            f"✅ С первой покупкой: <b>{paid}</b>\n"
            f"🎟 Билетов: <b>{tickets}</b>\n\n"
            "<b>Ваша ссылка</b> (нажмите, чтобы скопировать):\n"
            f"<code>{h(link)}</code>",
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {h(e)}")


# =========================================================
# КНОПКИ И ПОДТВЕРЖДЕНИЕ ОПЛАТЫ
# =========================================================

@bot.callback_query_handler(func=lambda call: True)
def callbacks(call):
    data = call.data or ""

    if data == "referral":
        bot.answer_callback_query(call.id)
        send_referral_info(call.message)
        return

    if data == "how_to_order":
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            "🛍 <b>Как оформить заказ</b>\n\n"
            "1. Откройте магазин.\n"
            "2. Выберите шары.\n"
            "3. Добавьте товары в корзину.\n"
            "4. Заполните форму заказа.\n\n"
            "После оформления мы получим ваш заказ.",
            parse_mode="HTML"
        )
        return

    if data == "contacts":
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            "📞 <b>Магазин «Капризка»</b>\n\n"
            "По вопросам заказа напишите нам в этот чат.",
            parse_mode="HTML"
        )
        return

    if data.startswith("paid:") or data.startswith("reject:"):
        if not is_admin(call.from_user.id):
            bot.answer_callback_query(
                call.id,
                "У вас нет доступа.",
                show_alert=True
            )
            return

        try:
            action, order_id_text = data.split(":", 1)
            order_id = int(order_id_text)
        except ValueError:
            bot.answer_callback_query(call.id, "Некорректный номер заказа.")
            return

        referral_admin = None

        with db() as conn:
            order = conn.execute("""
                SELECT telegram_id, status
                FROM orders
                WHERE id = ?
            """, (order_id,)).fetchone()

            if not order:
                bot.answer_callback_query(call.id, "Заказ не найден.")
                return

            buyer_id = order["telegram_id"]
            status = order["status"]

            if status != "pending":
                bot.answer_callback_query(
                    call.id,
                    "Этот заказ уже обработан."
                )
                return

            if action == "paid":
                conn.execute("""
                    UPDATE orders
                    SET status = 'paid', paid_at = ?
                    WHERE id = ?
                """, (now_text(), order_id))

                referral_admin = award_referral_if_first_paid(
                    conn, buyer_id, order_id
                )

            else:
                conn.execute("""
                    UPDATE orders
                    SET status = 'rejected'
                    WHERE id = ?
                """, (order_id,))

        if action == "paid":
            bot.answer_callback_query(call.id, "Оплата подтверждена!")

            try:
                bot.send_message(
                    buyer_id,
                    "✅ <b>Оплата вашего заказа подтверждена!</b>\n\n"
                    "Вы участвуете в розыгрышах магазина «Капризка» "
                    "за этот оплаченный заказ.",
                    parse_mode="HTML"
                )
            except Exception:
                pass

            send_admins(
                f"✅ Заказ №{order_id} подтверждён.\n"
                f"Покупатель: <code>{buyer_id}</code>",
                parse_mode="HTML"
            )

            if referral_admin:
                try:
                    bot.send_message(
                        referral_admin,
                        "🎉 Ваш приглашённый покупатель впервые оплатил заказ!\n"
                        "Вам начислен один реферальный билет."
                    )
                except Exception:
                    pass

                send_admins(
                    "🎁 Начислен реферальный билет.\n"
                    f"Пригласивший: <code>{referral_admin}</code>\n"
                    f"Новый покупатель: <code>{buyer_id}</code>",
                    parse_mode="HTML"
                )

            try:
                bot.edit_message_reply_markup(
                    call.message.chat.id,
                    call.message.message_id,
                    reply_markup=None
                )
            except Exception:
                pass

        else:
            bot.answer_callback_query(call.id, "Заказ отклонён.")

            try:
                bot.send_message(
                    buyer_id,
                    "Ваш заказ пока не подтверждён. "
                    "Если вы уже оплатили его, свяжитесь с нами."
                )
            except Exception:
                pass

            try:
                bot.edit_message_reply_markup(
                    call.message.chat.id,
                    call.message.message_id,
                    reply_markup=None
                )
            except Exception:
                pass

        return


@bot.message_handler(content_types=["photo"])
def admin_product_photo(message):
    pid = PENDING_PHOTO.pop(message.from_user.id, None)
    if pid is None or not is_admin(message.from_user.id):
        return
    try:
        url = catalog_upload_photo(message.photo[-1].file_id, pid)
        catalog, sha = catalog_load()
        for p in catalog.setdefault("products", []):
            if int(p.get("id", 0)) == pid:
                p["img"] = url
                break
        catalog_save(catalog, sha)
        bot.send_message(message.chat.id,
            f"📸 Фото добавлено к товару ID {pid}. Сайт обновится через минуту.")
    except Exception as e:
        PENDING_PHOTO[message.from_user.id] = pid
        bot.send_message(message.chat.id, f"Ошибка: {e}. Пришлите фото ещё раз.")


@bot.message_handler(commands=["дальше", "отмена", "cancel"])
def skip_photo(message):
    if PENDING_PHOTO.pop(message.from_user.id, None):
        bot.send_message(message.chat.id,
            "Хорошо. Фото можно добавить позже: /admin → ✏️ Редактировать товар.")


# =========================================================
# ПРИЁМ ЗАКАЗОВ ИЗ САЙТА
# =========================================================

def item_value(item, keys, default=None):
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return default


@bot.message_handler(content_types=["web_app_data"])
def web_app_order(message):
    try:
        order = json.loads(message.web_app_data.data)
        if order.get("type") == "kapriz_referral_request":
            send_referral_info(message)
            return
        if order.get("type") == "kapriz_product_add":
            if not is_admin(message.from_user.id):
                bot.send_message(message.chat.id, "⛔ Нет доступа.")
                return
            name = str(order.get("name") or "").strip()
            cat = str(order.get("cat") or "").strip()
            desc = str(order.get("desc") or "").strip()
            img = str(order.get("img") or "").strip()
            try:
                price = float(order.get("price") or 0)
            except (TypeError, ValueError):
                price = 0
            if not name or price <= 0:
                bot.send_message(message.chat.id, "Нужны название и цена больше 0.")
                return
            catalog, sha = catalog_load()
            products = catalog.setdefault("products", [])
            pid = max([int(p.get("id", 0)) for p in products] or [0]) + 1
            products.append({"id": pid, "name": name, "cat": cat or "Латексные",
                             "price": price, "desc": desc, "img": img, "visible": True})
            catalog_save(catalog, sha)
            PENDING_PHOTO[message.from_user.id] = pid
            bot.send_message(message.chat.id,
                f"✅ Товар «{name}» добавлен (ID {pid}).\n"
                "📸 Пришлите фото товара одним сообщением — я его прикреплю.\n"
                "Не хотите сейчас — напишите /дальше.")
            return
        if order.get("type") != "kapriz_order":
            return
        items = order.get("items", [])
        if not isinstance(items, list) or not items:
            bot.send_message(message.chat.id, "Не удалось прочитать состав заказа.")
            return
        total = float(order.get("total", 0))
        if total <= 0:
            bot.send_message(message.chat.id, "Некорректная сумма заказа.")
            return
        save_customer(message.from_user)
        with db() as conn:
            cursor = conn.execute("""
                INSERT INTO orders
                (telegram_id, total, items_json, status)
                VALUES (?, ?, ?, 'pending')
            """, (message.from_user.id, total, json.dumps(items, ensure_ascii=False)))
            order_id = cursor.lastrowid
        text = (
            f"🎈 <b>НОВЫЙ ЗАКАЗ — КАПРИЗКА</b>\n\n"
            f"Заказ №{order_id}\n"
            f"Покупатель: {h(message.from_user.first_name)}\n"
            f"Telegram ID: <code>{message.from_user.id}</code>\n\n"
            "<b>Состав заказа:</b>\n"
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            text += f"• {h(item.get('name'))} — {h(item.get('quantity'))} шт. × {h(item.get('price'))} ₽\n"
        text += f"\n<b>Итого: {total:g} ₽</b>\n\n⏳ Ожидает подтверждения оплаты."
        keyboard = types.InlineKeyboardMarkup()
        keyboard.row(
            types.InlineKeyboardButton("✅ Оплата получена", callback_data=f"paid:{order_id}"),
            types.InlineKeyboardButton("❌ Не оплачен", callback_data=f"reject:{order_id}")
        )
        send_admins(text, parse_mode="HTML", reply_markup=keyboard)
        bot.send_message(message.chat.id, "✅ Заказ принят! После проверки оплаты мы подтвердим его.")
    except Exception as e:
        print("Ошибка заказа:", e)
        try:
            bot.send_message(message.chat.id, f"⚠️ Ошибка: {e}")
        except Exception:
            pass


# =========================================================
# СТАТИСТИКА
# =========================================================

@bot.message_handler(commands=["stats"])
def statistics(message):
    if not is_admin(message.from_user.id):
        return
    with db() as conn:
        customers = conn.execute("SELECT COUNT(*) AS n FROM customers").fetchone()["n"]
        paid = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(total), 0) AS total FROM orders WHERE status = 'paid'").fetchone()
        pending = conn.execute("SELECT COUNT(*) AS n FROM orders WHERE status = 'pending'").fetchone()["n"]
        rejected = conn.execute("SELECT COUNT(*) AS n FROM orders WHERE status = 'rejected'").fetchone()["n"]
        referrals = conn.execute("SELECT COUNT(*) AS n FROM referral_rewards").fetchone()["n"]
    bot.send_message(message.chat.id,
        f"📊 <b>Статистика «Капризка»</b>\n\n"
        f"👥 Покупателей: {customers}\n"
        f"✅ Оплаченных заказов: {paid['n']}\n"
        f"💰 Сумма оплаченных заказов: {paid['total']:g} ₽\n"
        f"🎟 Билетов за оплаченные заказы: {paid['n']}\n"
        f"⏳ Ожидают оплаты: {pending}\n"
        f"❌ Отклонено: {rejected}\n"
        f"🎁 Реферальных билетов: {referrals}", parse_mode="HTML")


# =========================================================
# ИСТОРИЯ
# =========================================================

def customer_history_text(telegram_id):
    with db() as conn:
        customer = conn.execute("SELECT * FROM customers WHERE telegram_id = ?", (telegram_id,)).fetchone()
        if not customer:
            return "Покупатель не найден."
        orders = conn.execute("SELECT * FROM orders WHERE telegram_id = ? ORDER BY id DESC", (telegram_id,)).fetchall()
        summary = conn.execute("SELECT COUNT(*) AS all_orders, SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END) AS paid_orders, SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_orders, COALESCE(SUM(CASE WHEN status = 'paid' THEN total ELSE 0 END), 0) AS spent FROM orders WHERE telegram_id = ?", (telegram_id,)).fetchone()
    result = (f"👤 <b>ПОКУПАТЕЛЬ</b>\n\n"
              f"Имя: {h(customer['first_name'])}\n"
              f"Username: @{h(customer['username']) if customer['username'] else 'нет'}\n"
              f"Telegram ID: <code>{telegram_id}</code>\n"
              f"Регистрация: {h(customer['created_at'])}\n\n"
              f"📦 Всего заказов: {summary['all_orders'] or 0}\n"
              f"✅ Оплачено заказов: {summary['paid_orders'] or 0}\n"
              f"⏳ Ожидают оплаты: {summary['pending_orders'] or 0}\n"
              f"💰 Сумма покупок: {summary['spent'] or 0:g} ₽\n\n"
              "<b>ИСТОРИЯ ЗАКАЗОВ</b>\n")
    if not orders:
        return result + "\nЗаказов пока нет."
    for order in orders[:30]:
        status = {"paid": "✅ Оплачен", "pending": "⏳ Ожидает", "rejected": "❌ Не оплачен"}.get(order["status"], order["status"])
        result += f"\n\n<b>Заказ №{order['id']}</b>\nДата: {h(order['created_at'])}\nСтатус: {status}\nСумма: {order['total'] or 0:g} ₽\n"
        try:
            items = json.loads(order["items_json"] or "[]")
        except Exception:
            items = []
        for item in items:
            if isinstance(item, dict):
                result += f"• {h(item.get('name', 'Товар'))} — {h(item.get('quantity', 1))} шт. × {h(item.get('price', 0))} ₽\n"
    if len(orders) > 30:
        result += "\nПоказаны последние 30 заказов."
    return result


@bot.message_handler(commands=["customer", "history"])
def customer_history_command(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        return bot.send_message(message.chat.id, "Укажите Telegram ID или часть имени:\n<code>/customer 504668939</code>\n<code>/customer Иван</code>", parse_mode="HTML")
    query = parts[1].strip()
    if query.isdigit():
        return bot.send_message(message.chat.id, customer_history_text(int(query)), parse_mode="HTML")
    with db() as conn:
        rows = conn.execute("SELECT telegram_id, first_name, username FROM customers WHERE first_name LIKE ? OR username LIKE ? ORDER BY created_at DESC LIMIT 20", (f"%{query}%", f"%{query}%")).fetchall()
    if not rows:
        return bot.send_message(message.chat.id, "Покупатели не найдены.")
    text = "🔎 <b>Найденные покупатели:</b>\n\n"
    for row in rows:
        text += f"👤 {h(row['first_name'])} (@{h(row['username']) if row['username'] else 'нет'})\nID: <code>{row['telegram_id']}</code>\n/customer {row['telegram_id']}\n\n"
    bot.send_message(message.chat.id, text, parse_mode="HTML")


@bot.message_handler(commands=["customers"])
def customers_list(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    page = max(1, int(parts[1])) if len(parts) > 1 and parts[1].isdigit() else 1
    limit, offset = 15, (page - 1) * 15
    with db() as conn:
        rows = conn.execute("SELECT c.telegram_id, c.first_name, c.username, COUNT(o.id) AS orders_count, COALESCE(SUM(CASE WHEN o.status = 'paid' THEN o.total ELSE 0 END), 0) AS spent FROM customers c LEFT JOIN orders o ON o.telegram_id = c.telegram_id GROUP BY c.telegram_id ORDER BY c.created_at DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
        total = conn.execute("SELECT COUNT(*) AS n FROM customers").fetchone()["n"]
    if not rows:
        return bot.send_message(message.chat.id, "На этой странице пусто.")
    text = f"👥 <b>ПОКУПАТЕЛИ — стр. {page}</b>\n\n"
    for row in rows:
        text += f"👤 {h(row['first_name'])}\nID: <code>{row['telegram_id']}</code>\nЗаказов: {row['orders_count']} | Сумма: {row['spent']:g} ₽\n\n"
    pages = max(1, (total + limit - 1) // limit)
    text += f"Всего: {total}\nСтраниц: {pages}\nСледующая: /customers {page + 1}"
    bot.send_message(message.chat.id, text, parse_mode="HTML")


@bot.message_handler(commands=["orders"])
def orders_list(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    status = parts[1].lower() if len(parts) > 1 else "pending"
    if status not in ("pending", "paid", "rejected", "all"):
        return bot.send_message(message.chat.id, "Использование:\n/orders pending\n/orders paid\n/orders rejected\n/orders all")
    with db() as conn:
        q = "SELECT o.*, c.first_name FROM orders o LEFT JOIN customers c ON c.telegram_id = o.telegram_id "
        rows = conn.execute(q + ("ORDER BY o.id DESC LIMIT 30" if status == "all" else "WHERE o.status = ? ORDER BY o.id DESC LIMIT 30"), (status,) if status != "all" else ()).fetchall()
    if not rows:
        return bot.send_message(message.chat.id, "Нет заказов.")
    text = f"📦 <b>ЗАКАЗЫ: {h(status)}</b>\n\n"
    for row in rows:
        text += f"<b>№{row['id']}</b> — {h(row['first_name'] or 'Покупатель')}\nID: <code>{row['telegram_id']}</code>\nДата: {h(row['created_at'])}\nСумма: {row['total'] or 0:g} ₽\nСтатус: {h(row['status'])}\n\n"
    bot.send_message(message.chat.id, text, parse_mode="HTML")


@bot.message_handler(commands=["order"])
def one_order(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        return bot.send_message(message.chat.id, "Формат: /order НОМЕР")
    order_id = int(parts[1])
    with db() as conn:
        row = conn.execute("SELECT o.*, c.first_name, c.username FROM orders o LEFT JOIN customers c ON c.telegram_id = o.telegram_id WHERE o.id = ?", (order_id,)).fetchone()
    if not row:
        return bot.send_message(message.chat.id, "Не найден.")
    text = (f"📦 <b>ЗАКАЗ №{row['id']}</b>\n\n"
            f"Покупатель: {h(row['first_name'])}\n"
            f"Username: @{h(row['username']) if row['username'] else 'нет'}\n"
            f"ID: <code>{row['telegram_id']}</code>\n"
            f"Дата: {h(row['created_at'])}\n"
            f"Оплата: {h(row['paid_at'] or 'не оплачено')}\n"
            f"Статус: {h(row['status'])}\n\n<b>Состав:</b>\n")
    try:
        items = json.loads(row["items_json"] or "[]")
    except Exception:
        items = []
    for item in items:
        if isinstance(item, dict):
            text += f"• {h(item.get('name', 'Товар'))} — {h(item.get('quantity', 1))} шт. × {h(item.get('price', 0))} ₽\n"
    text += f"\n<b>Итого: {row['total'] or 0:g} ₽</b>"
    bot.send_message(message.chat.id, text, parse_mode="HTML")


# =========================================================
# СТАРЫЕ ПОКУПАТЕЛИ И РОЗЫГРЫШИ
# =========================================================

@bot.message_handler(commands=["refstats"])
def referral_statistics(message):
    if not is_admin(message.from_user.id):
        return
    with db() as conn:
        total_invited = conn.execute("SELECT COUNT(*) AS n FROM customers WHERE invited_by IS NOT NULL").fetchone()["n"]
        paid_invited = conn.execute("SELECT COUNT(*) AS n FROM referral_rewards").fetchone()["n"]
        ranking = conn.execute("SELECT c.telegram_id, c.first_name, COUNT(r.id) AS tickets FROM customers c JOIN referral_rewards r ON r.inviter_id = c.telegram_id GROUP BY c.telegram_id ORDER BY tickets DESC LIMIT 20").fetchall()
    text = f"🎁 <b>РЕФЕРАЛЬНАЯ СТАТИСТИКА</b>\n\nПриглашено: {total_invited}\nС первой оплатой: {paid_invited}\nБилетов: {paid_invited}\n\n<b>🏆 Рейтинг:</b>\n"
    if not ranking:
        text += "\nПока нет оплаченных приглашений."
    else:
        for i, row in enumerate(ranking, 1):
            text += f"{i}. {h(row['first_name'])} — {row['tickets']} бил.\nID: <code>{row['telegram_id']}</code>\n"
    bot.send_message(message.chat.id, text, parse_mode="HTML")


@bot.message_handler(commands=["addbuyer"])
def add_old_buyer(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=3)
    if len(parts) != 4:
        return bot.send_message(message.chat.id, "Формат:\n<code>/addbuyer ID КОЛИЧЕСТВО_БИЛЕТОВ ИМЯ</code>\n\nПример:\n<code>/addbuyer 504668939 2 Иван</code>", parse_mode="HTML")
    try:
        telegram_id, tickets, name = int(parts[1]), int(parts[2]), parts[3]
        if tickets < 1 or tickets > 100:
            raise ValueError("От 1 до 100")
        with db() as conn:
            conn.execute("INSERT INTO customers (telegram_id, first_name) VALUES (?, ?) ON CONFLICT(telegram_id) DO UPDATE SET first_name = excluded.first_name", (telegram_id, name))
            for _ in range(tickets):
                conn.execute("INSERT INTO orders (telegram_id, total, items_json, status, paid_at) VALUES (?, 0, '[]', 'paid', ?)", (telegram_id, now_text()))
        bot.send_message(message.chat.id, f"✅ Покупатель {h(name)} добавлен.\nНачислено билетов: {tickets}")
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {h(e)}", parse_mode="HTML")


RAFFLE_NAMES = {"all": "Все покупатели за всё время", "new": "Новые за 30 дней", "regular": "Постоянные покупатели", "month": "За последний месяц", "referrals": "Пригласившие новых"}


def get_raffle_tickets(segment):
    cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        if segment == "referrals":
            return conn.execute("SELECT r.inviter_id AS telegram_id, c.first_name, c.username FROM referral_rewards r JOIN customers c ON c.telegram_id = r.inviter_id").fetchall()
        elif segment == "all":
            return conn.execute("SELECT c.telegram_id, c.first_name, c.username FROM orders o JOIN customers c ON c.telegram_id = o.telegram_id WHERE o.status = 'paid'").fetchall()
        elif segment == "month":
            return conn.execute("SELECT c.telegram_id, c.first_name, c.username FROM orders o JOIN customers c ON c.telegram_id = o.telegram_id WHERE o.status = 'paid' AND COALESCE(o.paid_at, o.created_at) >= ?", (cutoff,)).fetchall()
        elif segment in ("new", "regular"):
            comp = ">=" if segment == "new" else "<"
            return conn.execute(f"SELECT c.telegram_id, c.first_name, c.username FROM orders o JOIN customers c ON c.telegram_id = o.telegram_id WHERE o.status = 'paid' AND c.telegram_id IN (SELECT first_orders.telegram_id FROM (SELECT telegram_id, MIN(COALESCE(paid_at, created_at)) AS first_paid FROM orders WHERE status = 'paid' GROUP BY telegram_id) first_orders WHERE first_orders.first_paid {comp} ?)", (cutoff,)).fetchall()
        else:
            return []


@bot.message_handler(commands=["raffle"])
def raffle(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    segment = parts[1].lower() if len(parts) > 1 else "all"
    aliases = {"все": "all", "новые": "new", "постоянные": "regular", "месяц": "month", "пригласившие": "referrals", "рефералы": "referrals"}
    segment = aliases.get(segment, segment)
    if segment not in RAFFLE_NAMES:
        return bot.send_message(message.chat.id, "🎟 <b>Варианты:</b>\n\n/raffle all\n/raffle new\n/raffle regular\n/raffle month\n/raffle referrals", parse_mode="HTML")
    tickets = get_raffle_tickets(segment)
    if not tickets:
        return bot.send_message(message.chat.id, "Нет участников.")
    winner = random.choice(tickets)
    winner_id, winner_name = winner["telegram_id"], winner["first_name"] or "Покупатель"
    winner_tickets = sum(1 for row in tickets if row["telegram_id"] == winner_id)
    participants = len(set(row["telegram_id"] for row in tickets))
    with db() as conn:
        conn.execute("INSERT INTO raffles (segment, ticket_count, participant_count, winner_id, winner_name) VALUES (?, ?, ?, ?, ?)", (segment, len(tickets), participants, winner_id, winner_name))
    result = f"🎉 <b>РОЗЫГРЫШ</b>\n\nКатегория: {h(RAFFLE_NAMES[segment])}\n\n🏆 Победитель: <b>{h(winner_name)}</b>\n🎟 Билетов: {winner_tickets}\n👥 Участников: {participants}\n🎫 Всего билетов: {len(tickets)}\n\nID: <code>{winner_id}</code>"
    if winner["username"]:
        result += f"\nUsername: @{h(winner['username'])}"
    bot.send_message(message.chat.id, result, parse_mode="HTML")
    try:
        bot.send_message(winner_id, "🎉 Вы победили! Свяжитесь с нами за призом.")
    except Exception:
        pass


@bot.message_handler(commands=["raffles"])
def raffle_history(message):
    if not is_admin(message.from_user.id):
        return
    with db() as conn:
        rows = conn.execute("SELECT * FROM raffles ORDER BY id DESC LIMIT 20").fetchall()
    if not rows:
        return bot.send_message(message.chat.id, "История пуста.")
    text = "🏆 <b>ИСТОРИЯ РОЗЫГРЫШЕЙ</b>\n\n"
    for row in rows:
        text += f"№{row['id']} | {h(RAFFLE_NAMES.get(row['segment'], row['segment']))}\nДата: {h(row['draw_date'])}\nПобедитель: {h(row['winner_name'])}\nID: <code>{row['winner_id']}</code>\nБилетов: {row['ticket_count']}\n\n"
    bot.send_message(message.chat.id, text, parse_mode="HTML")


# =========================================================
# УПРАВЛЕНИЕ КАТАЛОГОМ (АДМИНКА)
# =========================================================

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN") or os.getenv("KAPRIZKA_GITHUB_TOKEN")
GITHUB_OWNER = "qwerbisreg-star"
GITHUB_REPO = "Kaprizka"
GITHUB_BRANCH = "main"
catalog_states = {}
CATEGORIES = ["Латексные", "Фольгированные", "Цифры", "Наборы"]


def github_request(path, method="GET", data=None):
    if not GITHUB_TOKEN:
        raise Exception("Нет KAPRIZKA_GITHUB_TOKEN")
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/contents/{path}"
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json", "User-Agent": "KaprizkaBot"}
    if method == "GET":
        url += f"?ref={GITHUB_BRANCH}"
    req = urllib.request.Request(url, data=json.dumps(data).encode("utf-8") if data else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise Exception(f"API {e.code}")


def catalog_load():
    try:
        res = github_request("catalog.json")
        return json.loads(base64.b64decode(res["content"]).decode("utf-8")), res["sha"]
    except Exception:
        return {"products": []}, None


def catalog_save(catalog, sha=None):
    content = json.dumps(catalog, ensure_ascii=False, indent=2).encode("utf-8")
    data = {"message": "Обновление каталога", "content": base64.b64encode(content).decode("ascii"), "branch": GITHUB_BRANCH}
    if sha:
        data["sha"] = sha
    github_request("catalog.json", "PUT", data)


def catalog_upload_photo(file_id, product_id):
    file_info = bot.get_file(file_id)
    photo = bot.download_file(file_info.file_path)
    extension = file_info.file_path.rsplit(".", 1)[-1].lower()
    if extension not in ("jpg", "jpeg", "png", "webp"):
        extension = "jpg"
    path = f"products/{product_id}.{extension}"
    data = {"message": f"Фото {product_id}", "content": base64.b64encode(photo).decode("ascii"), "branch": GITHUB_BRANCH}
    github_request(path, "PUT", data)
    return f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}/{path}"


def catalog_admin(user_id):
    return user_id in ADMIN_IDS


def admin_catalog_menu(chat_id):
    keyboard = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    keyboard.add(types.KeyboardButton("➕ Добавить товар"), types.KeyboardButton("📦 Все товары"), types.KeyboardButton("✏️ Редактировать товар"), types.KeyboardButton("👁 Скрыть / показать"), types.KeyboardButton("🗑 Удалить товар"), types.KeyboardButton("❌ Закрыть меню"))
    bot.send_message(chat_id, "🛠 Управление магазином «Капризка»", reply_markup=keyboard)


@bot.message_handler(commands=["admin"])
def catalog_admin_start(message):
    if not catalog_admin(message.from_user.id):
        return
    admin_catalog_menu(message.chat.id)


@bot.message_handler(commands=["products"])
def catalog_admin_products(message):
    if not catalog_admin(message.from_user.id):
        return
    try:
        catalog, _ = catalog_load()
        if not catalog.get("products"):
            return bot.send_message(message.chat.id, "Пусто.")
        for p in catalog["products"]:
            status = "✅" if p.get("visible", True) else "🙈"
            bot.send_message(message.chat.id, f"{status} ID: {p['id']} | {p['name']} | {p['price']} ₽")
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


def catalog_add_name(message):
    if not catalog_admin(message.from_user.id) or not message.text:
        return
    catalog_states[message.from_user.id] = {"name": message.text.strip()}
    keyboard = types.ReplyKeyboardMarkup(resize_keyboard=True)
    keyboard.add("Латексные", "Фольгированные")
    keyboard.add("Цифры", "Наборы")
    msg = bot.send_message(message.chat.id, "Выбери категорию:", reply_markup=keyboard)
    bot.register_next_step_handler(msg, catalog_add_category)


def catalog_add_category(message):
    uid = message.from_user.id
    if message.text not in CATEGORIES:
        return bot.send_message(message.chat.id, "Неверно.")
    catalog_states[uid]["cat"] = message.text
    msg = bot.send_message(message.chat.id, "Цена:")
    bot.register_next_step_handler(msg, catalog_add_price)


def catalog_add_price(message):
    uid = message.from_user.id
    try:
        price = float(message.text.replace(",", "."))
    except Exception:
        return bot.send_message(message.chat.id, "Не число.")
    catalog_states[uid]["price"] = price
    msg = bot.send_message(message.chat.id, "Описание:")
    bot.register_next_step_handler(msg, catalog_add_description)


def catalog_add_description(message):
    uid = message.from_user.id
    catalog_states[uid]["desc"] = message.text.strip()
    msg = bot.send_message(message.chat.id, "Фото:")
    bot.register_next_step_handler(msg, catalog_add_photo)


def catalog_add_photo(message):
    uid = message.from_user.id
    if not message.photo:
        return bot.send_message(message.chat.id, "Нужно фото!")
    try:
        catalog, sha = catalog_load()
        products = catalog.setdefault("products", [])
        pid = max([int(p.get("id", 0)) for p in products] or [0]) + 1
        photo_url = catalog_upload_photo(message.photo[-1].file_id, pid)
        item = catalog_states[uid]
        products.append({"id": pid, "name": item["name"], "cat": item["cat"], "price": item["price"], "desc": item["desc"], "img": photo_url, "visible": True})
        catalog_save(catalog, sha)
        del catalog_states[uid]
        bot.send_message(message.chat.id, "✅ Добавлено!")
        admin_catalog_menu(message.chat.id)
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


def catalog_change_visibility(chat_id, product_id, visible):
    try:
        catalog, sha = catalog_load()
        product = next((p for p in catalog["products"] if int(p["id"]) == product_id), None)
        if not product:
            return bot.send_message(chat_id, "Не найден.")
        product["visible"] = visible
        catalog_save(catalog, sha)
        bot.send_message(chat_id, "✅ Показан." if visible else "🙈 Скрыт.")
    except Exception as e:
        bot.send_message(chat_id, f"Ошибка: {e}")


@bot.message_handler(commands=["deleteproduct"])
def catalog_delete_product(message):
    if not catalog_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return bot.send_message(message.chat.id, "Использование: /deleteproduct ID")
    try:
        catalog, sha = catalog_load()
        pid = int(parts[1])
        old_count = len(catalog["products"])
        catalog["products"] = [p for p in catalog["products"] if int(p["id"]) != pid]
        if len(catalog["products"]) == old_count:
            return bot.send_message(message.chat.id, "Не найден.")
        catalog_save(catalog, sha)
        bot.send_message(message.chat.id, "🗑 Удалён.")
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


@bot.message_handler(func=lambda m: m.from_user.id in ADMIN_IDS and m.text == "➕ Добавить товар")
def catalog_add_start_button(message):
    msg = bot.send_message(message.chat.id, "Название:")
    bot.register_next_step_handler(msg, catalog_add_name)


@bot.message_handler(func=lambda m: m.from_user.id in ADMIN_IDS and m.text == "📦 Все товары")
def catalog_list_button(message):
    catalog_admin_products(message)


@bot.message_handler(func=lambda m: m.from_user.id in ADMIN_IDS and m.text == "❌ Закрыть меню")
def catalog_close_menu(message):
    bot.send_message(message.chat.id, "Закрыто.", reply_markup=types.ReplyKeyboardRemove())


# =========================================================
# РЕДАКТИРОВАНИЕ ТОВАРА
# =========================================================

def catalog_edit_open(chat_id, user_id, product_id):
    try:
        catalog, _ = catalog_load()
        product = next((p for p in catalog.get("products", []) if int(p.get("id", 0)) == product_id), None)
        if not product:
            return bot.send_message(chat_id, "Не найден.")
        catalog_states[user_id] = {"step": "edit_field", "product_id": product_id}
        keyboard = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
        keyboard.add("Название", "Цена", "Категория", "Описание", "Фотография", "Отмена")
        bot.send_message(chat_id, f"✏️ {product['name']}\nЦена: {product['price']} ₽\n\nЧто меняем?", reply_markup=keyboard)
    except Exception as e:
        bot.send_message(chat_id, f"Ошибка: {e}")


@bot.message_handler(commands=["editproduct"])
def catalog_edit_command(message):
    if not catalog_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return bot.send_message(message.chat.id, "Использование: /editproduct ID")
    catalog_edit_open(message.chat.id, message.from_user.id, int(parts[1]))


@bot.message_handler(func=lambda m: m.from_user.id in ADMIN_IDS and m.text == "✏️ Редактировать товар")
def catalog_edit_button(message):
    msg = bot.send_message(message.chat.id, "ID товара:")
    bot.register_next_step_handler(msg, catalog_edit_id_step)


def catalog_edit_id_step(message):
    if not catalog_admin(message.from_user.id) or not message.text.isdigit():
        return
    catalog_edit_open(message.chat.id, message.from_user.id, int(message.text))


@bot.message_handler(func=lambda m: m.from_user.id in ADMIN_IDS and m.from_user.id in catalog_states and catalog_states[m.from_user.id].get("step") == "edit_field")
def catalog_edit_field_step(message):
    uid = message.from_user.id
    choice = (message.text or "").strip()
    if choice == "Отмена":
        catalog_states.pop(uid, None)
        bot.send_message(message.chat.id, "Отменено.", reply_markup=types.ReplyKeyboardRemove())
        return
    fields = {"Название": "name", "Цена": "price", "Категория": "cat", "Описание": "desc", "Фотография": "img"}
    if choice not in fields:
        return bot.send_message(message.chat.id, "Кнопкой!")
    field = fields[choice]
    catalog_states[uid]["field"] = field
    catalog_states[uid]["step"] = "edit_value"
    if field == "img":
        msg = bot.send_message(message.chat.id, "Фото:")
        bot.register_next_step_handler(msg, catalog_edit_photo_step)
        return
    if field == "cat":
        keyboard = types.ReplyKeyboardMarkup(resize_keyboard=True)
        keyboard.add("Латексные", "Фольгированные")
        keyboard.add("Цифры", "Наборы")
        msg = bot.send_message(message.chat.id, "Новая категория:", reply_markup=keyboard)
    elif field == "price":
        msg = bot.send_message(message.chat.id, "Новая цена:")
    elif field == "name":
        msg = bot.send_message(message.chat.id, "Новое название:")
    else:
        msg = bot.send_message(message.chat.id, "Новое описание:")
    bot.register_next_step_handler(msg, catalog_edit_value_step)


def catalog_edit_value_step(message):
    uid = message.from_user.id
    if not catalog_admin(uid) or uid not in catalog_states:
        return
    state = catalog_states[uid]
    field = state.get("field")
    value = (message.text or "").strip()
    if not value:
        return bot.send_message(message.chat.id, "Пусто.")
    if field == "price":
        try:
            value = float(value.replace(",", "."))
        except Exception:
            return bot.send_message(message.chat.id, "Не число.")
    if field == "cat" and value not in CATEGORIES:
        return bot.send_message(message.chat.id, "Неверно.")
    try:
        catalog, sha = catalog_load()
        product = next((p for p in catalog.get("products", []) if int(p.get("id", 0)) == int(state["product_id"])), None)
        if not product:
            return bot.send_message(message.chat.id, "Не найден.")
        product[field] = value
        catalog_save(catalog, sha)
        catalog_states.pop(uid, None)
        bot.send_message(message.chat.id, "✅ Обновлено!", reply_markup=types.ReplyKeyboardRemove())
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


def catalog_edit_photo_step(message):
    uid = message.from_user.id
    if not catalog_admin(uid) or uid not in catalog_states:
        return
    if not message.photo:
        return bot.send_message(message.chat.id, "Фото!")
    try:
        state = catalog_states[uid]
        pid = int(state["product_id"])
        catalog, sha = catalog_load()
        product = next((p for p in catalog.get("products", []) if int(p.get("id", 0)) == pid), None)
        if not product:
            return bot.send_message(message.chat.id, "Не найден.")
        product["img"] = catalog_upload_photo(message.photo[-1].file_id, f"{pid}_{uuid.uuid4().hex[:4]}")
        catalog_save(catalog, sha)
        catalog_states.pop(uid, None)
        bot.send_message(message.chat.id, "✅ Фото обновлено!", reply_markup=types.ReplyKeyboardRemove())
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


# =========================================================
# INLINE CALLBACKS
# =========================================================

@bot.message_handler(func=lambda m: m.from_user.id in ADMIN_IDS and m.text == "🗑 Удалить товар")
def catalog_delete_button(message):
    msg = bot.send_message(message.chat.id, "ID товара на удаление:")
    bot.register_next_step_handler(msg, catalog_delete_id_step)


def catalog_delete_id_step(message):
    if not catalog_admin(message.from_user.id) or not (message.text or "").isdigit():
        return bot.send_message(message.chat.id, "Нужно число — ID товара.")
    try:
        catalog, sha = catalog_load()
        pid = int(message.text)
        old_count = len(catalog["products"])
        catalog["products"] = [p for p in catalog["products"] if int(p.get("id", 0)) != pid]
        if len(catalog["products"]) == old_count:
            return bot.send_message(message.chat.id, "Не найден.")
        catalog_save(catalog, sha)
        bot.send_message(message.chat.id, "🗑 Удалён.")
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


@bot.message_handler(func=lambda m: m.from_user.id in ADMIN_IDS and m.text == "👁 Скрыть / показать")
def catalog_visibility_button(message):
    try:
        catalog, _ = catalog_load()
        if not catalog.get("products"):
            return bot.send_message(message.chat.id, "Товаров пока нет.")
        lines = [f"ID {p['id']} — {p['name']} ({'✅ виден' if p.get('visible', True) else '🙈 скрыт'})"
                 for p in catalog["products"]]
        bot.send_message(message.chat.id, "\n".join(lines))
        msg = bot.send_message(message.chat.id, "ID товара, который переключить:")
        bot.register_next_step_handler(msg, catalog_visibility_id_step)
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


def catalog_visibility_id_step(message):
    if not catalog_admin(message.from_user.id) or not (message.text or "").isdigit():
        return bot.send_message(message.chat.id, "Нужно число — ID товара.")
    try:
        catalog, sha = catalog_load()
        product = next((p for p in catalog["products"] if int(p.get("id", 0)) == int(message.text)), None)
        if not product:
            return bot.send_message(message.chat.id, "Не найден.")
        product["visible"] = not product.get("visible", True)
        catalog_save(catalog, sha)
        bot.send_message(message.chat.id,
            f"Товар «{product['name']}» теперь {'виден ✅' if product['visible'] else 'скрыт 🙈'}.")
    except Exception as e:
        bot.send_message(message.chat.id, f"Ошибка: {e}")


@bot.callback_query_handler(func=lambda call: True)
def callbacks_extra(call):
    data = call.data or ""
    if data == "back_to_menu":
        bot.answer_callback_query(call.id)
        show_main_menu(call.message.chat.id, call.from_user.id)
        return
    if data == "admin_menu":
        bot.answer_callback_query(call.id)
        if is_admin(call.from_user.id):
            admin_catalog_menu(call.message.chat.id)
        return
    if data.startswith("visibility:"):
        catalog_visibility_callback(call)
        return


def catalog_visibility_callback(call):
    if not catalog_admin(call.from_user.id):
        return bot.answer_callback_query(call.id, "Нет доступа")
    product_id = call.data.split(":", 1)[1]
    try:
        catalog, sha = catalog_load()
        product = next((p for p in catalog.get("products", []) if str(p.get("id")) == product_id), None)
        if not product:
            return bot.answer_callback_query(call.id, "Не найден")
        product["visible"] = not product.get("visible", True)
        catalog_save(catalog, sha)
        bot.answer_callback_query(call.id, "Изменено!")
        bot.send_message(call.message.chat.id, f"Товар «{product.get('name')}» теперь {'скрыт' if not product['visible'] else 'виден'}.")
    except Exception:
        bot.answer_callback_query(call.id, "Ошибка")


# =========================================================
# ЗАПУСК
# =========================================================

init_db()
print("Бот «Капризка» запущен.")
bot.infinity_polling(skip_pending=True)
