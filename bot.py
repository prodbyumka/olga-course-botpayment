import asyncio
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
from dotenv import load_dotenv
from aiohttp import web
import logging
from payments import PaymentStore, PaymentError, parse_price, signature, parse_bracket_form, create_payment_link
from channel_access import ChannelAccess
from welcome import WELCOME_TEXT, CHECKLIST_FOLLOWUP_TEXT
from aiogram.types import ChatJoinRequest
from aiogram.exceptions import TelegramAPIError
import hmac

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
if not TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN в файле .env")
try:
    ADMIN_ID = int(ADMIN_ID_RAW)
except (TypeError, ValueError):
    ADMIN_ID = 0

DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "courses.db")))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())
store = PaymentStore(DB_PATH)
channels = ChannelAccess(store, bot)
logger = logging.getLogger(__name__)
FORM_URL = os.getenv("PRODAMUS_FORM_URL", "").strip()
SECRET = os.getenv("PRODAMUS_SECRET_KEY", "").strip()
PRODAMUS_SYS = os.getenv("PRODAMUS_SYS", "").strip()
NOTIFICATION_URL = os.getenv("PRODAMUS_NOTIFICATION_URL", "").strip()
SUPPORT_TEXT = os.getenv("SUPPORT_TEXT", "Напишите Ольге: @OlgaAvdeeva_beauty")
ABOUT_TEXT = os.getenv("ABOUT_TEXT", "Авдеева Ольга — практикующий косметолог. Помогаю разобраться в особенностях кожи и подобрать базовый уход.")


def payment_ready():
    return bool(FORM_URL and SECRET and PRODAMUS_SYS and NOTIFICATION_URL.startswith("https://"))


class AddCourse(StatesGroup):
    title = State()
    description = State()
    price = State()
    photo = State()


class EditCourse(StatesGroup):
    title = State()
    description = State()
    price = State()


class EditCover(StatesGroup):
    photo = State()


class BindChannel(StatesGroup):
    channel = State()


class ChecklistUpload(StatesGroup):
    document = State()


def get_setting(key):
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None


def set_setting(key, value):
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (key, value))


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS courses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                price TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(courses)").fetchall()]
        if "photo_file_id" not in columns:
            conn.execute("ALTER TABLE courses ADD COLUMN photo_file_id TEXT")
        count = conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0]
        if count == 0:
            # A new/test deployment starts with unpublished drafts, never demo prices.
            drafts = [
                ("Базовый уход за кожей", "Полный курс: очищение; увлажнение и поддержка защитного барьера; защита от ультрафиолета.", "", 0),
                ("Очищение без скрипа и стянутости", "Раздел курса «Базовый уход за кожей»: очищение без ощущения сухости и стянутости.", "", 0),
                ("Увлажнение и поддержка защитного барьера", "Раздел курса «Базовый уход за кожей»: увлажнение и поддержка защитного барьера кожи.", "", 0),
                ("Защита от ультрафиолета", "Раздел курса «Базовый уход за кожей»: грамотная защита от ультрафиолета.", "", 0),
            ]
            conn.executemany(
                "INSERT INTO courses(title, description, price, active) VALUES (?, ?, ?, ?)", drafts
            )


def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎁 Бесплатный чек-лист", callback_data="checklist")],
        [InlineKeyboardButton(text="📚 Практические блоки ухода", callback_data="catalog")],
        [InlineKeyboardButton(text="🎓 Моё обучение", callback_data="my_courses")],
        [InlineKeyboardButton(text="👩‍💼 Об Ольге", callback_data="about")],
        [InlineKeyboardButton(text="💬 Поддержка", callback_data="support")],
    ])


def home_button():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")]
    ])


def get_courses(active_only=True):
    with db() as conn:
        where = "WHERE active=1" if active_only else ""
        return conn.execute(
            f"SELECT id, title, description, price, active, photo_file_id FROM courses {where} ORDER BY id DESC"
        ).fetchall()


def catalog_keyboard():
    rows = []
    for course_id, title, description, price, active, photo in get_courses():
        label = f"{title} · {price}"
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"course:{course_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def course_keyboard(course_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Перейти к покупке", callback_data=f"buy:{course_id}")],
        [InlineKeyboardButton(text="⬅️ К каталогу", callback_data="catalog")],
    ])


def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить курс", callback_data="admin:add")],
        [InlineKeyboardButton(text="📋 Список курсов", callback_data="admin:list")],
        [InlineKeyboardButton(text="✏️ Изменить курс", callback_data="admin:edit")],
        [InlineKeyboardButton(text="🖼 Изменить обложку", callback_data="admin:cover")],
        [InlineKeyboardButton(text="🔐 Канал курса", callback_data="admin:channel")],
        [InlineKeyboardButton(text="💳 Настройки оплаты", callback_data="admin:payments")],
        [InlineKeyboardButton(text="🎁 Загрузить чек-лист", callback_data="admin:checklist")],
        [InlineKeyboardButton(text="👁 Показать / скрыть курс", callback_data="admin:publish")],
        [InlineKeyboardButton(text="🗑 Удалить курс", callback_data="admin:delete")],
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
    ])


def admin_course_keyboard(action):
    rows = []
    for course_id, title, description, price, active, photo in get_courses(active_only=False):
        status = "активен" if active else "скрыт"
        label = f"#{course_id} {title} ({status})"
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"admin:{action}:{course_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="admin:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def replace_screen(callback: CallbackQuery, text: str, keyboard, photo_id=None):
    """Единая навигация: удалить предыдущий экран и отправить следующий."""
    await callback.answer()
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        # Например, сообщение уже удалено или Telegram не разрешил его удалить.
        pass

    if photo_id:
        if len(text) <= 1024:
            await callback.message.answer_photo(
                photo=photo_id, caption=text, reply_markup=keyboard, parse_mode="HTML"
            )
        else:
            await callback.message.answer_photo(photo=photo_id)
            await callback.message.answer(text=text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await callback.message.answer(
            text=text, reply_markup=keyboard, parse_mode="HTML"
        )


@dp.message(CommandStart())
async def start_handler(message: Message, state: FSMContext):
    await state.clear()
    welcome_text = WELCOME_TEXT
    cover_path = Path(__file__).resolve().with_name("welcome_cover.webp")
    if cover_path.is_file():
        # Полный авторский текст длиннее лимита подписи фото (1024 символа).
        await message.answer_photo(photo=FSInputFile(cover_path))
        await message.answer(welcome_text, reply_markup=main_menu(), parse_mode="HTML")
    else:
        # Резервный вариант: бот продолжит работать, даже если обложку забыли скопировать.
        await message.answer(
            welcome_text, reply_markup=main_menu(), parse_mode="HTML"
        )


@dp.message(Command("admin"))
async def admin_command(message: Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id):
        await message.answer("У вас нет доступа к административной панели.")
        return
    await message.answer(
        "👩‍💼 <b>Панель администратора</b>\nВыберите действие:",
        reply_markup=admin_keyboard(), parse_mode="HTML"
    )


@dp.message(Command("cancel"))
async def cancel_handler(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=admin_keyboard() if is_admin(message.from_user.id) else main_menu())


# -------------------- Основная навигация --------------------

@dp.callback_query(F.data == "home")
async def home_handler(callback: CallbackQuery):
    await replace_screen(
        callback,
        "<b>КУРСЫ ОЛЬГИ</b>\n\nВыберите интересующий раздел:",
        main_menu()
    )


@dp.callback_query(F.data.in_({"catalog", "popular"}))
async def catalog_handler(callback: CallbackQuery):
    courses = get_courses()
    # Старые сообщения с удалённой кнопкой тоже ведут в обычный каталог.
    heading = "📚 Каталог курсов"
    if courses:
        text = f"<b>{heading}</b>\n\nВыберите программу, чтобы посмотреть подробности:"
    else:
        text = f"<b>{heading}</b>\n\nПока курсов нет. Загляните позже."
    await replace_screen(callback, text, catalog_keyboard())


@dp.callback_query(F.data.startswith("course:"))
async def course_detail_handler(callback: CallbackQuery):
    try:
        course_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректный номер курса.", show_alert=True)
        return

    with db() as conn:
        course = conn.execute(
            "SELECT title, description, price, photo_file_id FROM courses WHERE id=? AND active=1",
            (course_id,)
        ).fetchone()

    if not course:
        await callback.answer("Курс не найден или временно недоступен.", show_alert=True)
        return

    title, description, price, photo_id = course
    text = (
        f"<b>{escape(title)}</b>\n\n"
        f"{escape(description)}\n\n"
        f"<b>Стоимость:</b> {escape(price) if price else 'Цена уточняется'}\n\n"
        "Полный курс включает очищение, увлажнение и поддержку защитного барьера, а также защиту от ультрафиолета. "
        "После оплаты вы получите приглашение в закрытый канал курса."
    )
    await replace_screen(callback, text, course_keyboard(course_id), photo_id)


@dp.callback_query(F.data.startswith("buy:"))
async def buy_handler(callback: CallbackQuery):
    try:
        course_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Курс не найден.", show_alert=True)
        return
    if store.owns(callback.from_user.id, course_id):
        await show_access(callback, course_id)
        return
    with db() as conn:
        course = conn.execute("SELECT title,price,channel_id FROM courses WHERE id=? AND active=1", (course_id,)).fetchone()
    if not course or not course[1] or not str(course[1]).strip():
        await callback.answer("Курс пока готовится. Цена и доступ появятся позже.", show_alert=True)
        return
    if not course or not course[2]:
        await callback.answer("Курс пока не готов к продаже. Обратитесь в поддержку.", show_alert=True)
        return
    if not payment_ready():
        await callback.answer("Приём оплаты пока настраивается. Попробуйте позже.", show_alert=True)
        return
    await callback.answer()
    try:
        await channels.validate_channel(course[2])
        order = store.create_order(callback.from_user.id, course_id, course[0], parse_price(course[1]))
        link = await create_payment_link(FORM_URL, SECRET, PRODAMUS_SYS, NOTIFICATION_URL, order)
        store.save_link(order["id"], link)
    except (ValueError, TelegramAPIError):
        logger.warning("Не удалось создать оплату курса %s", course_id)
        await callback.message.answer("Не удалось подготовить оплату. Обратитесь в поддержку.")
        return
    await callback.message.answer(
        f"<b>{escape(course[0])}</b>\nСтоимость: {escape(course[1])}\n\n"
        "Оплатите заказ по кнопке. После подтверждения оплаты бот пришлёт приглашение в канал.",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Оплатить через Продамус", url=link)],
            [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"payment:{order['id']}")],
            [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
        ]),
    )


async def show_access(callback, course_id):
    try:
        link = await channels.invitation(callback.from_user.id, course_id)
    except (ValueError, TelegramAPIError):
        await callback.answer("Не удалось создать приглашение. Обратитесь в поддержку.", show_alert=True)
        return
    await replace_screen(callback,
        "✅ Курс оплачен. Нажмите кнопку и подайте заявку в канал с этого Telegram-аккаунта. "
        "Бот одобрит её автоматически. Приглашение действует 24 часа; новое доступно в «Моё обучение».",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎓 Войти в канал курса", url=link)],
            [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
        ]))


@dp.callback_query(F.data.startswith("access:"))
async def access_handler(callback: CallbackQuery):
    try:
        course_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Курс не найден.")
        return
    await show_access(callback, course_id)


@dp.callback_query(F.data.startswith("payment:"))
async def payment_status(callback: CallbackQuery):
    order = store.get_order(callback.data.split(":", 1)[1], callback.from_user.id)
    if not order:
        await callback.answer("Заказ не найден.", show_alert=True)
    elif order["status"] == "paid":
        await show_access(callback, order["course_id"])
    else:
        await callback.answer("Подтверждение оплаты ещё не поступило. Повторите проверку чуть позже.", show_alert=True)


@dp.callback_query(F.data == "my_courses")
async def my_courses_handler(callback: CallbackQuery):
    courses = store.paid_courses(callback.from_user.id)
    rows = [[InlineKeyboardButton(text=c['title'][:64], callback_data=f"access:{c['course_id']}")] for c in courses]
    rows.append([InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")])
    await replace_screen(callback,
        "🎓 <b>Моё обучение</b>\n\n" + ("Выберите оплаченный курс:" if courses else "У вас пока нет оплаченных курсов."),
        InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data == "about")
async def about_handler(callback: CallbackQuery):
    await replace_screen(
        callback,
        "👩‍⚕️ <b>Об Ольге</b>\n\n" + escape(ABOUT_TEXT),
        home_button()
    )


@dp.callback_query(F.data == "support")
async def support_handler(callback: CallbackQuery):
    await replace_screen(
        callback,
        "💬 <b>Поддержка</b>\n\n" + escape(SUPPORT_TEXT),
        home_button()
    )


# -------------------- Административная панель --------------------

@dp.callback_query(F.data == "admin:home")
async def admin_home(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await replace_screen(callback, "👩‍💼 <b>Панель администратора</b>\nВыберите действие:", admin_keyboard())


@dp.callback_query(F.data == "admin:list")
async def admin_list(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    courses = get_courses(active_only=False)
    if not courses:
        text = "<b>📋 Список курсов</b>\n\nВ базе пока нет курсов."
    else:
        lines = ["<b>📋 Все курсы</b>\n"]
        for cid, title, desc, price, active, photo in courses:
            lines.append(
                f"#{cid} · {escape(title)} · {escape(price)} · "
                f"{'активен' if active else 'скрыт'} · {'обложка есть' if photo else 'без обложки'}"
            )
        text = "\n".join(lines)
    await replace_screen(callback, text, admin_keyboard())


@dp.callback_query(F.data == "admin:add")
async def add_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await state.set_state(AddCourse.title)
    await callback.message.answer("Введите название нового курса. Для отмены отправьте /cancel.")


@dp.message(AddCourse.title)
async def add_title(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Отправьте название текстом.")
        return
    await state.update_data(title=message.text.strip())
    await state.set_state(AddCourse.description)
    await message.answer("Введите описание курса:")


@dp.message(AddCourse.description)
async def add_description(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Отправьте описание текстом.")
        return
    await state.update_data(description=message.text.strip())
    await state.set_state(AddCourse.price)
    await message.answer("Введите стоимость, например: 4 990 ₽")


@dp.message(AddCourse.price)
async def add_price(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Отправьте стоимость текстом.")
        return
    try:
        parse_price(message.text.strip())
    except PaymentError:
        await message.answer("Введите положительную сумму в рублях, например 4 990 ₽ или 4990,50.")
        return
    await state.update_data(price=message.text.strip())
    await state.set_state(AddCourse.photo)
    await message.answer("Отправьте обложку курса фотографией. Если обложки нет, отправьте /skip.")


async def save_new_course(message: Message, state: FSMContext, photo_id=None):
    data = await state.get_data()
    if not all(data.get(key) for key in ("title", "description", "price")):
        await state.clear()
        await message.answer("Не удалось получить все данные курса. Начните добавление заново через /admin.")
        return
    with db() as conn:
        conn.execute(
            "INSERT INTO courses(title, description, price, active, photo_file_id) VALUES (?, ?, ?, 1, ?)",
            (data["title"], data["description"], data["price"], photo_id)
        )
    await state.clear()
    suffix = "с обложкой" if photo_id else "без обложки"
    await message.answer(
        f"✅ Курс <b>{escape(data['title'])}</b> добавлен {suffix}.",
        reply_markup=admin_keyboard(), parse_mode="HTML"
    )


@dp.message(AddCourse.photo, Command("skip"))
async def add_skip_photo(message: Message, state: FSMContext):
    await save_new_course(message, state, None)


@dp.message(AddCourse.photo, F.photo)
async def add_photo(message: Message, state: FSMContext):
    await save_new_course(message, state, message.photo[-1].file_id)


@dp.message(AddCourse.photo)
async def add_photo_invalid(message: Message):
    await message.answer("Отправьте фотографию или /skip, чтобы добавить курс без обложки.")


@dp.callback_query(F.data == "admin:edit")
async def edit_choose(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await replace_screen(callback, "Выберите курс для изменения:", admin_course_keyboard("editpick"))


@dp.callback_query(F.data.startswith("admin:editpick:"))
async def edit_pick(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    try:
        course_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер курса.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await state.update_data(course_id=course_id)
    await state.set_state(EditCourse.title)
    await callback.message.answer("Введите новое название курса. Для отмены отправьте /cancel.")


@dp.message(EditCourse.title)
async def edit_title(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Отправьте название текстом.")
        return
    await state.update_data(title=message.text.strip())
    await state.set_state(EditCourse.description)
    await message.answer("Введите новое описание курса:")


@dp.message(EditCourse.description)
async def edit_description(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Отправьте описание текстом.")
        return
    await state.update_data(description=message.text.strip())
    await state.set_state(EditCourse.price)
    await message.answer("Введите новую стоимость курса:")


@dp.message(EditCourse.price)
async def edit_price(message: Message, state: FSMContext):
    if not message.text or not message.text.strip():
        await message.answer("Отправьте стоимость текстом.")
        return
    try:
        parse_price(message.text.strip())
    except PaymentError:
        await message.answer("Введите положительную сумму в рублях, например 4 990 ₽ или 4990,50.")
        return
    data = await state.get_data()
    with db() as conn:
        conn.execute(
            "UPDATE courses SET title=?, description=?, price=? WHERE id=?",
            (data["title"], data["description"], message.text.strip(), data["course_id"])
        )
    await state.clear()
    await message.answer("✅ Данные курса обновлены.", reply_markup=admin_keyboard())


@dp.callback_query(F.data == "admin:cover")
async def cover_choose(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await replace_screen(callback, "Выберите курс, для которого хотите изменить обложку:", admin_course_keyboard("coverpick"))


@dp.callback_query(F.data.startswith("admin:coverpick:"))
async def cover_pick(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    try:
        course_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер курса.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await state.update_data(cover_course_id=course_id)
    await state.set_state(EditCover.photo)
    await callback.message.answer("Отправьте новую обложку фотографией. Чтобы удалить обложку, отправьте /skip.")


@dp.message(EditCover.photo, Command("skip"))
async def cover_skip_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    course_id = data.get("cover_course_id")
    if not course_id:
        await state.clear()
        await message.answer("Не удалось определить курс. Начните заново через /admin.")
        return
    with db() as conn:
        conn.execute("UPDATE courses SET photo_file_id=NULL WHERE id=?", (course_id,))
    await state.clear()
    await message.answer("✅ Обложка удалена.", reply_markup=admin_keyboard())


@dp.message(EditCover.photo, F.photo)
async def cover_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    course_id = data.get("cover_course_id")
    if not course_id:
        await state.clear()
        await message.answer("Не удалось определить курс. Начните заново через /admin.")
        return
    with db() as conn:
        conn.execute(
            "UPDATE courses SET photo_file_id=? WHERE id=?",
            (message.photo[-1].file_id, course_id)
        )
    await state.clear()
    await message.answer("✅ Обложка курса обновлена.", reply_markup=admin_keyboard())


@dp.message(EditCover.photo)
async def cover_photo_invalid(message: Message):
    await message.answer("Отправьте фотографию или /skip, чтобы удалить текущую обложку.")


@dp.callback_query(F.data == "admin:publish")
async def publish_choose(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await replace_screen(callback, "Выберите курс, чтобы изменить его видимость:", admin_course_keyboard("publishpick"))


@dp.callback_query(F.data.startswith("admin:publishpick:"))
async def publish_toggle(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    try:
        course_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер курса.", show_alert=True)
        return
    with db() as conn:
        row = conn.execute("SELECT active,price,channel_id FROM courses WHERE id=?", (course_id,)).fetchone()
        if not row:
            await callback.answer("Курс не найден.", show_alert=True)
            return
        if not row[0] and (not row[1] or not str(row[1]).strip()):
            await callback.answer("Сначала задайте цену в разделе «Изменить курс».", show_alert=True)
            return
        if not row[0] and not row[2]:
            await callback.answer("Сначала привяжите канал курса.", show_alert=True)
            return
        active = 0 if row[0] else 1
        conn.execute("UPDATE courses SET active=? WHERE id=?", (active, course_id))
    await replace_screen(callback, "✅ Курс скрыт." if not active else "✅ Курс опубликован и доступен в каталоге.", admin_keyboard())


@dp.callback_query(F.data == "admin:delete")
async def delete_choose(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await replace_screen(callback, "Выберите курс, который нужно удалить:", admin_course_keyboard("delpick"))


@dp.callback_query(F.data.startswith("admin:delpick:"))
async def delete_course(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    try:
        course_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный номер курса.", show_alert=True)
        return
    with db() as conn:
        # Скрываем курс: покупки и привязка канала сохраняются.
        conn.execute("UPDATE courses SET active=0 WHERE id=?", (course_id,))
    await replace_screen(callback, "🗑 Курс удалён.", admin_keyboard())


@dp.callback_query(F.data == "checklist")
async def checklist_handler(callback: CallbackQuery):
    file_id = get_setting("checklist_file_id")
    await callback.answer()
    if file_id:
        await callback.message.answer_document(file_id, caption="🎁 16 типов кожи по Лесли Бауманн")
        await callback.message.answer(
            CHECKLIST_FOLLOWUP_TEXT,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📚 Выбрать курс или модуль", callback_data="catalog")],
                [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")],
            ]),
            parse_mode=None,
        )
    else:
        await callback.message.answer("🎁 Чек-лист готовится к публикации. Загляните сюда позже!", reply_markup=home_button())


@dp.callback_query(F.data == "admin:checklist")
async def checklist_upload_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await state.set_state(ChecklistUpload.document)
    await callback.message.answer("Отправьте чек-лист файлом (например, PDF). /cancel — отмена.")


@dp.message(ChecklistUpload.document)
async def checklist_upload(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    if not message.document:
        await message.answer("Отправьте файл документом.")
        return
    set_setting("checklist_file_id", message.document.file_id)
    await state.clear()
    await message.answer("✅ Чек-лист опубликован и доступен по кнопке в меню.", reply_markup=admin_keyboard())


@dp.callback_query(F.data == "admin:payments")
async def admin_payments(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    fields = [("URL формы", FORM_URL), ("Секретный ключ", SECRET),
              ("Код интеграции SYS", PRODAMUS_SYS), ("HTTPS URL уведомлений", NOTIFICATION_URL)]
    text = "💳 <b>Настройки оплаты</b>\n\n" + "\n".join(
        ("✅ " if value else "❌ ") + name for name, value in fields)
    text += "\n\nНастройки задаются в .env на сервере. После изменения перезапустите бота. Секретные значения здесь не отображаются."
    await replace_screen(callback, text, admin_keyboard())


@dp.callback_query(F.data == "admin:channel")
async def channel_choose(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await replace_screen(callback, "Выберите курс для привязки закрытого канала:", admin_course_keyboard("channelpick"))


@dp.callback_query(F.data.startswith("admin:channelpick:"))
async def channel_pick(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    try:
        course_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Курс не найден.")
        return
    await callback.answer()
    await state.clear()
    await state.update_data(course_id=course_id)
    await state.set_state(BindChannel.channel)
    await callback.message.answer(
        "Добавьте бота администратором закрытого канала с правом приглашать пользователей. "
        "Затем перешлите сюда сообщение из канала или отправьте его числовой ID (начинается с -100). /cancel — отмена.")


@dp.message(BindChannel.channel)
async def channel_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    origin = message.forward_origin
    try:
        channel_id = origin.chat.id if origin and hasattr(origin, "chat") else int((message.text or "").strip())
        chat = await channels.validate_channel(channel_id)
        if chat.username:
            raise ValueError("Для курса нужен закрытый канал. Отключите публичное имя канала.")
        data = await state.get_data()
        with db() as conn:
            # Один канал соответствует одному курсу, иначе оплата разных курсов смешивается.
            duplicate = conn.execute("SELECT 1 FROM courses WHERE channel_id=? AND id!=?", (chat.id, data['course_id'])).fetchone()
            if duplicate:
                raise ValueError("Этот канал уже привязан к другому курсу.")
            conn.execute("UPDATE courses SET channel_id=? WHERE id=?", (chat.id, data['course_id']))
    except ValueError as exc:
        await message.answer(str(exc) if str(exc) and not str(exc).startswith("invalid literal") else "Отправьте ID канала или перешлите его сообщение.")
        return
    except TelegramAPIError:
        await message.answer("Не удалось проверить канал. Убедитесь, что бот добавлен администратором с правом приглашать пользователей.")
        return
    await state.clear()
    await message.answer(f"✅ Канал «{chat.title}» привязан к курсу.", reply_markup=admin_keyboard())


@dp.chat_join_request()
async def join_request_handler(request: ChatJoinRequest):
    link = request.invite_link.invite_link if request.invite_link else ""
    if not channels.managed_link(link):
        return
    if channels.eligible(link, request.from_user.id, request.chat.id):
        await bot.approve_chat_join_request(request.chat.id, request.from_user.id)
    else:
        await bot.decline_chat_join_request(request.chat.id, request.from_user.id)


async def payment_webhook(request):
    if not SECRET:
        return web.Response(status=503, text="Payments not configured")
    try:
        if request.content_type == "application/json":
            payload = await request.json()
        elif request.content_type == "application/x-www-form-urlencoded":
            payload = parse_bracket_form(await request.read())
        else:
            return web.Response(status=415, text="Unsupported content type")
        provided = request.headers.get("Sign", "")
        if not isinstance(payload, dict) or not provided or not hmac.compare_digest(signature(payload, SECRET), provided):
            return web.Response(status=403, text="Invalid signature")
        store.process_notification(payload)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return web.Response(status=400, text="Invalid notification")
    # Запись оплаты в базе завершена. Доставку приглашения выполняет отдельная задача.
    return web.Response(text="success")


async def notify_payments():
    while True:
        for order in store.pending_notifications():
            try:
                link = await channels.invitation(order['user_id'], order['course_id'])
                await bot.send_message(order['user_id'],
                    f"✅ Оплата курса «{order['title']}» подтверждена!\n\n"
                    "Подайте заявку в канал с этого аккаунта — бот одобрит её автоматически. "
                    "Приглашение действует 24 часа. Новое можно получить в «Моё обучение».",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="🎓 Войти в канал курса", url=link)],
                        [InlineKeyboardButton(text="🎓 Моё обучение", callback_data="my_courses")],
                    ]))
                store.mark_notified(order['id'])
            except (TelegramAPIError, ValueError):
                logger.warning("Не удалось доставить доступ по заказу %s; повтор через минуту", order['id'])
        await asyncio.sleep(60)


async def main():
    logging.basicConfig(level=logging.INFO)
    init_db()
    store.init_schema()
    channels.init_schema()
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    app = web.Application(client_max_size=256 * 1024)
    app.router.add_get("/health", lambda request: web.Response(text="ok"))
    app.router.add_post("/payments/prodamus", payment_webhook)
    runner = web.AppRunner(app)
    task = None
    try:
        await runner.setup()
        bind_host = os.getenv("WEBHOOK_HOST", "0.0.0.0")
        bind_port = int(os.getenv("PORT") or os.getenv("WEBHOOK_PORT", "8080"))
        await web.TCPSite(runner, bind_host, bind_port).start()
        logger.info("HTTP health/webhook server listening on %s:%s", bind_host, bind_port)
        task = asyncio.create_task(notify_payments())
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
