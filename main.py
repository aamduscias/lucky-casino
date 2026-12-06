import asyncio
import os
import random
import sqlite3
import time

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "casino.sqlite3")
START_BALANCE = 10_000
DAILY_BONUS = 1_000
BET_OPTIONS = (100, 500, 1_000)
RED_NUMBERS = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN. Добавь токен в переменные окружения хостинга.")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    balance INTEGER NOT NULL,
    daily_claimed_at INTEGER NOT NULL DEFAULT 0,
    games INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    net INTEGER NOT NULL DEFAULT 0
)
""")
db.commit()

# Выбор ставки перед игрой хранится в памяти до следующего нажатия.
pending_bets: dict[int, tuple[str, int]] = {}
# Активные раунды Crash живут в памяти процесса; баланс и статистика сохраняются в SQLite.
crash_games: dict[int, dict] = {}
crash_locks: dict[int, asyncio.Lock] = {}


def get_user(user_id: int):
    row = db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        db.execute("INSERT INTO users (user_id, balance) VALUES (?, ?)", (user_id, START_BALANCE))
        db.commit()
        row = db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row


def balance_of(user_id: int) -> int:
    return int(get_user(user_id)["balance"])


def change_balance(user_id: int, delta: int, *, game: bool = False, won: bool = False, net_delta: int = 0):
    get_user(user_id)
    if game:
        db.execute(
            "UPDATE users SET balance = balance + ?, games = games + 1, wins = wins + ?, net = net + ? WHERE user_id = ?",
            (delta, 1 if won else 0, net_delta, user_id),
        )
    else:
        db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (delta, user_id))
    db.commit()


def record_game(user_id: int, stake: int, payout: int):
    # При старте игры ставка уже списана. Здесь добавляется выплата и записывается чистый результат.
    change_balance(user_id, payout, game=True, won=payout > stake, net_delta=payout - stake)


def money(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎯 Рулетка", callback_data="game:roulette"),
         InlineKeyboardButton(text="🎰 Слоты", callback_data="game:slots")],
        [InlineKeyboardButton(text="🚀 Crash", callback_data="game:crash"),
         InlineKeyboardButton(text="💰 Мой баланс", callback_data="account:balance")],
        [InlineKeyboardButton(text="🎁 Ежедневный бонус", callback_data="account:bonus")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="account:stats")],
    ])


def bet_keyboard(game: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{money(bet)} 🪙", callback_data=f"bet:{game}:{bet}") for bet in BET_OPTIONS],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")],
    ])


def roulette_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Красное ×2", callback_data="roulette:red"),
         InlineKeyboardButton(text="⚫ Чёрное ×2", callback_data="roulette:black")],
        [InlineKeyboardButton(text="🟢 Чётное ×2", callback_data="roulette:even"),
         InlineKeyboardButton(text="🟣 Нечётное ×2", callback_data="roulette:odd")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")],
    ])


async def safe_edit(call: CallbackQuery, text: str, reply_markup=None):
    try:
        await call.message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@dp.message(CommandStart())
async def start(message: Message):
    user = get_user(message.from_user.id)
    name = message.from_user.first_name or "игрок"
    await message.answer(
        f"🎰 <b>Добро пожаловать в Lucky Casino, {name}!</b>\n\n"
        f"🪙 Твой баланс: <b>{money(user['balance'])}</b> фишек\n\n"
        "Выбирай игру в меню ниже. Это развлекательное демо: только виртуальные фишки, "
        "без депозитов и вывода денег.",
        reply_markup=main_keyboard(),
        parse_mode="HTML",
    )


@dp.message(Command("menu"))
async def menu_command(message: Message):
    get_user(message.from_user.id)
    await message.answer("🎰 <b>Главное меню</b>", reply_markup=main_keyboard(), parse_mode="HTML")


@dp.callback_query(F.data == "menu")
async def menu_callback(call: CallbackQuery):
    get_user(call.from_user.id)
    await safe_edit(call, f"🎰 <b>Lucky Casino</b>\n\n🪙 Баланс: <b>{money(balance_of(call.from_user.id))}</b> фишек", main_keyboard())
    await call.answer()


@dp.callback_query(F.data == "account:balance")
async def show_balance(call: CallbackQuery):
    await safe_edit(call, f"💰 <b>Твой баланс</b>\n\n🪙 {money(balance_of(call.from_user.id))} фишек", main_keyboard())
    await call.answer()


@dp.callback_query(F.data == "account:bonus")
async def daily_bonus(call: CallbackQuery):
    user_id = call.from_user.id
    row = get_user(user_id)
    now = int(time.time())
    wait = 24 * 60 * 60 - (now - int(row["daily_claimed_at"]))
    if wait > 0:
        hours, rem = divmod(wait, 3600)
        minutes = rem // 60
        await call.answer(f"Бонус уже получен. Следующий через {hours} ч. {minutes} мин.", show_alert=True)
        return
    db.execute("UPDATE users SET balance = balance + ?, daily_claimed_at = ? WHERE user_id = ?", (DAILY_BONUS, now, user_id))
    db.commit()
    await safe_edit(call, f"🎁 <b>Бонус получен!</b>\n\n+{money(DAILY_BONUS)} фишек\n🪙 Баланс: <b>{money(balance_of(user_id))}</b>", main_keyboard())
    await call.answer("Фишки начислены!")


@dp.callback_query(F.data == "account:stats")
async def stats(call: CallbackQuery):
    row = get_user(call.from_user.id)
    games, wins, net = row["games"], row["wins"], row["net"]
    rate = round(wins * 100 / games) if games else 0
    await safe_edit(
        call,
        "📊 <b>Твоя статистика</b>\n\n"
        f"🎮 Игр: {games}\n🏆 Выигрышей: {wins}\n📈 Доля побед: {rate}%\n"
        f"💹 Чистый результат: {net:+,} фишек".replace(",", " "),
        main_keyboard(),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("game:"))
async def choose_game(call: CallbackQuery):
    game = call.data.split(":")[1]
    names = {"roulette": "🎯 Рулетка", "slots": "🎰 Слоты", "crash": "🚀 Crash"}
    if game not in names:
        await call.answer("Неизвестная игра", show_alert=True)
        return
    if game == "roulette":
        await safe_edit(call, "🎯 <b>Рулетка</b>\n\nСначала выбери размер ставки:", bet_keyboard(game))
    elif game == "slots":
        await safe_edit(call, "🎰 <b>Слоты</b>\n\nТри одинаковых символа — ×8, пара — ×2.\nВыбери ставку:", bet_keyboard(game))
    else:
        await safe_edit(call, "🚀 <b>Crash</b>\n\nЗабери выплату до обвала множителя. Выбери ставку:", bet_keyboard(game))
    await call.answer()


@dp.callback_query(F.data.startswith("bet:"))
async def choose_bet(call: CallbackQuery):
    _, game, raw_bet = call.data.split(":")
    stake = int(raw_bet)
    user_id = call.from_user.id
    if stake not in BET_OPTIONS:
        await call.answer("Некорректная ставка", show_alert=True)
        return
    if balance_of(user_id) < stake:
        await call.answer("Недостаточно фишек. Забери ежедневный бонус или выбери меньшую ставку.", show_alert=True)
        return
    if game == "roulette":
        pending_bets[user_id] = (game, stake)
        await safe_edit(call, f"🎯 <b>Рулетка</b>\n\nСтавка: {money(stake)} фишек.\nНа что ставим?", roulette_keyboard())
    elif game == "slots":
        balance_before = balance_of(user_id)
        change_balance(user_id, -stake)
        icons = ["🍒", "🍋", "🔔", "⭐", "💎", "7️⃣"]
        reels = [random.choice(icons) for _ in range(3)]
        counts = {icon: reels.count(icon) for icon in set(reels)}
        highest = max(counts.values())
        multiplier = 8 if highest == 3 else 2 if highest == 2 else 0
        payout = stake * multiplier
        record_game(user_id, stake, payout)
        outcome = "🎉 <b>Выигрыш!</b>" if payout else "🙃 В этот раз мимо."
        await safe_edit(
            call,
            f"🎰 <b>Слоты</b>\n\n<code>{'  '.join(reels)}</code>\n\n{outcome}\n"
            f"Ставка: {money(stake)}\nВыплата: {money(payout)}\n"
            f"🪙 Баланс: <b>{money(balance_of(user_id))}</b>",
            main_keyboard(),
        )
    elif game == "crash":
        await start_crash(call, stake)
    else:
        await call.answer("Неизвестная игра", show_alert=True)
        return
    await call.answer()


@dp.callback_query(F.data.startswith("roulette:"))
async def roulette_result(call: CallbackQuery):
    user_id = call.from_user.id
    pending = pending_bets.pop(user_id, None)
    if not pending:
        await call.answer("Сначала выбери ставку в меню рулетки.", show_alert=True)
        return
    _, stake = pending
    choice = call.data.split(":")[1]
    if balance_of(user_id) < stake:
        await call.answer("Недостаточно фишек.", show_alert=True)
        return
    number = random.randint(0, 36)
    color = "зелёное" if number == 0 else "красное" if number in RED_NUMBERS else "чёрное"
    if choice in ("red", "black"):
        won = (choice == "red" and color == "красное") or (choice == "black" and color == "чёрное")
    elif choice == "even":
        won = number != 0 and number % 2 == 0
    else:
        won = number % 2 == 1
    payout = stake * 2 if won else 0
    change_balance(user_id, -stake)
    record_game(user_id, stake, payout)
    result = "🎉 <b>Ты выиграл!</b>" if won else "🙃 Не повезло. Попробуй ещё раз!"
    await safe_edit(
        call,
        f"🎯 <b>Рулетка</b>\n\nВыпало: <b>{number}</b> ({color})\n{result}\n"
        f"Ставка: {money(stake)}\nВыплата: {money(payout)}\n"
        f"🪙 Баланс: <b>{money(balance_of(user_id))}</b>",
        main_keyboard(),
    )
    await call.answer()


async def start_crash(call: CallbackQuery, stake: int):
    user_id = call.from_user.id
    if user_id in crash_games:
        await call.answer("У тебя уже идёт раунд Crash.", show_alert=True)
        return
    change_balance(user_id, -stake)
    crash_at = round(random.uniform(1.15, 4.5), 2)
    state = {"stake": stake, "multiplier": 1.0, "crash_at": crash_at, "ended": False, "task": None,
             "chat_id": call.message.chat.id, "message_id": call.message.message_id}
    crash_games[user_id] = state
    crash_locks[user_id] = asyncio.Lock()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Забрать выплату", callback_data="crash:cashout")]
    ])
    await call.message.edit_text(
        f"🚀 <b>Crash запущен!</b>\n\nМножитель: <b>1.00×</b>\n"
        f"Ставка: {money(stake)} фишек\n\nНажми кнопку, чтобы забрать выплату.",
        reply_markup=keyboard,
    )
    state["task"] = asyncio.create_task(crash_loop(user_id))


async def crash_loop(user_id: int):
    state = crash_games.get(user_id)
    if not state:
        return
    try:
        while True:
            await asyncio.sleep(1.2)
            lock = crash_locks[user_id]
            async with lock:
                current = crash_games.get(user_id)
                if not current or current["ended"]:
                    return
                current["multiplier"] += 0.06 + current["multiplier"] * 0.035
                if current["multiplier"] >= current["crash_at"]:
                    current["ended"] = True
                    record_game(user_id, current["stake"], 0)
                    text = (
                        f"💥 <b>Краш!</b>\n\nМножитель обрушился на <b>{current['crash_at']:.2f}×</b>.\n"
                        f"Ставка {money(current['stake'])} фишек проиграна.\n"
                        f"🪙 Баланс: <b>{money(balance_of(user_id))}</b>"
                    )
                    await bot.edit_message_text(text, current["chat_id"], current["message_id"], reply_markup=main_keyboard())
                    crash_games.pop(user_id, None)
                    crash_locks.pop(user_id, None)
                    return
                text = (
                    f"🚀 <b>Crash идёт!</b>\n\nМножитель: <b>{current['multiplier']:.2f}×</b>\n"
                    f"Ставка: {money(current['stake'])} фишек\n"
                    f"Потенциальная выплата: {money(int(current['stake'] * current['multiplier']))} фишек"
                )
                try:
                    await bot.edit_message_text(
                        text, current["chat_id"], current["message_id"],
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text="💸 Забрать выплату", callback_data="crash:cashout")]
                        ]),
                    )
                except TelegramBadRequest as exc:
                    if "message is not modified" not in str(exc).lower():
                        raise
    except asyncio.CancelledError:
        return


@dp.callback_query(F.data == "crash:cashout")
async def crash_cashout(call: CallbackQuery):
    user_id = call.from_user.id
    state = crash_games.get(user_id)
    if not state:
        await call.answer("Раунд уже завершён.", show_alert=True)
        return
    lock = crash_locks[user_id]
    async with lock:
        state = crash_games.get(user_id)
        if not state or state["ended"]:
            await call.answer("Раунд уже завершён.", show_alert=True)
            return
        state["ended"] = True
        payout = int(state["stake"] * state["multiplier"])
        record_game(user_id, state["stake"], payout)
        task = state["task"]
        if task and task is not asyncio.current_task():
            task.cancel()
        await safe_edit(
            call,
            f"💸 <b>Выплата забрана!</b>\n\nМножитель: <b>{state['multiplier']:.2f}×</b>\n"
            f"Ставка: {money(state['stake'])}\nВыплата: <b>{money(payout)}</b>\n"
            f"🪙 Баланс: <b>{money(balance_of(user_id))}</b>",
            main_keyboard(),
        )
        crash_games.pop(user_id, None)
        crash_locks.pop(user_id, None)
    await call.answer("Выплата начислена!")


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
