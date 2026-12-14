"""Бот-коуч: рутина блоками дня с кнопками, вечером — журнал дня в календарь Miro."""
import asyncio
import datetime
import logging
import os
import tempfile

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Conflict, NetworkError
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

from config import Block, Routine, Schedule, load_schedule, load_settings
from db import DB
from llm import LLM
from miro import Miro, summary_html

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("coach")

REPORT_ID = "evening_report"  # пункт рутины «вечернее голосовое»
DAY_SHIFT = datetime.timedelta(hours=4)  # голосовое в 01:30 относится ко вчерашнему дню


def report_day(now: datetime.datetime) -> datetime.date:
    return (now - DAY_SHIFT).date()


def week_bounds(day: datetime.date) -> tuple[datetime.date, datetime.date]:
    start = day - datetime.timedelta(days=day.weekday())
    return start, start + datetime.timedelta(days=6)

# ---------------------------------------------------------------------------
# Рутина: блоки дня, кнопка исчезает после нажатия
# ---------------------------------------------------------------------------

def pending(schedule: Schedule, db: DB, block: Block, day: datetime.date) -> list[Routine]:
    """Пункты блока, которые на сегодня ещё не отмечены (ни сделано, ни пропущено)."""
    marks = db.marks_for(day)
    out = []
    for r in block.items:
        if not r.due_on(day) or r.id in marks:
            continue
        if r.per_week:
            start, end = week_bounds(day)
            if db.done_count(r.id, start, end) >= r.per_week:
                continue  # недельная цель уже выполнена
        out.append(r)
    return out


def day_score(schedule: Schedule, marks: dict[str, str], day: datetime.date) -> tuple[int, int]:
    """(сделано, всего) за день. Недельные цели не считаем, «пропустить» убирает пункт из «всего»."""
    daily = [r for r in schedule.routines if not r.per_week and r.due_on(day)]
    total = sum(1 for r in daily if marks.get(r.id) != "skipped")
    done = sum(1 for r in daily if marks.get(r.id) == "done")
    return done, total


def streak(schedule: Schedule, db: DB, today: datetime.date) -> int:
    """Сколько дней подряд всё сделано. Сегодня засчитывается, только когда уже закрыт;
    незакрытое сегодня серию не обрывает — день ещё идёт."""
    first = db.first_day()

    def complete(d):
        if first is None or d < first:
            return False
        done, total = day_score(schedule, db.marks_for(d), d)
        return total > 0 and done == total

    n = 1 if complete(today) else 0
    d = today - datetime.timedelta(days=1)
    while n < 3650 and complete(d):
        n += 1
        d -= datetime.timedelta(days=1)
    return n


def progress_line(schedule: Schedule, db: DB, day: datetime.date) -> str:
    done, total = day_score(schedule, db.marks_for(day), day)
    s = streak(schedule, db, day)
    fire = f" · 🔥 {s} {_days(s)} подряд" if s else ""
    return f"Сегодня {done}/{total}{fire}"


def _days(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    return "дня" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "дней"


def block_view(schedule: Schedule, db: DB, block: Block, day: datetime.date,
               reminder: bool = False) -> tuple[str, InlineKeyboardMarkup | None]:
    items = pending(schedule, db, block, day)
    progress = progress_line(schedule, db, day)
    if not items:
        return f"{block.title} ✅ всё отмечено\n{progress}", None
    if reminder:
        head = f"Не отмечено за блок «{block.title}»:"
    else:
        head = f"{block.title} · до {block.end:%H:%M}"
    lines = [head, progress]
    for r in items:
        if r.per_week:
            start, end = week_bounds(day)
            lines.append(f"{r.title}: {db.done_count(r.id, start, end)}/{r.per_week} на этой неделе")
    rows = [[InlineKeyboardButton(f"✅ {r.label}", callback_data=f"t:{block.id}:{r.id}:{day}"),
             InlineKeyboardButton("пропустить", callback_data=f"s:{block.id}:{r.id}:{day}")] for r in items]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def job_block_start(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Начало блока: напомнить о хвостах прошлого блока, потом прислать новый."""
    app = context.application.bot_data
    schedule, db = app["schedule"], app["db"]
    day = datetime.datetime.now(app["tz"]).date()
    idx = next(i for i, b in enumerate(schedule.blocks) if b.id == context.job.data)
    if idx > 0:
        await send_block(context, schedule.blocks[idx - 1], day, reminder=True, only_if_pending=True)
    await send_block(context, schedule.blocks[idx], day, only_if_pending=True)


async def job_last_block_end(context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    day = datetime.datetime.now(app["tz"]).date()
    await send_block(context, app["schedule"].blocks[-1], day, reminder=True, only_if_pending=True)


async def send_block(context: ContextTypes.DEFAULT_TYPE, block: Block, day: datetime.date,
                     reminder: bool = False, only_if_pending: bool = False, chat_id: int | None = None) -> None:
    app = context.application.bot_data
    text, kb = await asyncio.to_thread(block_view, app["schedule"], app["db"], block, day, reminder)
    if kb is None and only_if_pending:
        return
    await context.bot.send_message(chat_id or app["owner"], text, reply_markup=kb)


async def on_routine_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    kind, bid, rid, day_s = q.data.split(":", 3)
    app = context.application.bot_data
    schedule, db, day = app["schedule"], app["db"], datetime.date.fromisoformat(day_s)
    block = schedule.block(bid)
    if not block or not schedule.by_id(rid):
        await q.answer("Этого пункта уже нет в рутине")
        return
    await asyncio.to_thread(db.mark, day, rid, "done" if kind == "t" else "skipped", "button")
    done, total = day_score(schedule, await asyncio.to_thread(db.marks_for, day), day)
    await q.answer(("Отмечено" if kind == "t" else "Пропущено") + f" · {done}/{total}")
    reminder = bool(q.message.text and q.message.text.startswith("Не отмечено"))
    text, kb = await asyncio.to_thread(block_view, schedule, db, block, day, reminder)
    await q.edit_message_text(text, reply_markup=kb)  # нажатая кнопка исчезает

# ---------------------------------------------------------------------------
# Вечернее голосовое и итог дня
# ---------------------------------------------------------------------------

def format_summary(day: datetime.date, s: dict, schedule: Schedule) -> str:
    lines = [f"Итог за {day:%d.%m}", ""]
    lines += [f"✓ {t}" for t in s["done"]] or ["✓ (ничего не нашёл)"]
    for u in s["unfinished"]:
        lines.append(f"↻ {u['task']}" + (f" — остановился: {u['stopped_at']}" if u["stopped_at"] else ""))
    lines += [f"✎ {t}" for t in s.get("notes", [])]
    if s["routine_done"]:
        titles = [schedule.by_id(r).title for r in s["routine_done"] if schedule.by_id(r)]
        lines += ["", "Отмечу в рутине: " + ", ".join(titles)]
    return "\n".join(lines)


SUMMARY_KB = lambda day: InlineKeyboardMarkup([[  # noqa: E731
    InlineKeyboardButton("✅ В Miro", callback_data=f"ok:{day}"),
    InlineKeyboardButton("✏️ Поправить", callback_data=f"fix:{day}"),
]])


async def build_summary(context: ContextTypes.DEFAULT_TYPE, day: datetime.date, correction: str = "") -> None:
    app = context.application.bot_data
    db, schedule, owner = app["db"], app["schedule"], app["owner"]
    notes = await asyncio.to_thread(db.fragments, day)
    if not notes:
        await context.bot.send_message(owner, f"За {day:%d.%m} голосовых нет — собирать нечего.")
        return
    old = await asyncio.to_thread(db.summary, day)
    routines = {r.id: r.title for r in schedule.routines if r.due_on(day)}
    s = await asyncio.to_thread(app["llm"].summarize, notes, routines,
                                correction, old["data"] if (correction and old) else None)
    await asyncio.to_thread(db.save_summary, day, s, "draft", correction or None)
    await context.bot.send_message(owner, format_summary(day, s, schedule), reply_markup=SUMMARY_KB(day))


async def on_summary_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    kind, day_s = q.data.split(":", 1)
    day = datetime.date.fromisoformat(day_s)
    app = context.application.bot_data
    if kind == "sum":
        await q.answer("Собираю…")
        await build_summary(context, day)
        return
    if kind == "fix":
        context.user_data["fix_day"] = day_s
        await q.answer()
        await q.message.reply_text("Скажи или напиши, что поправить: убрать, добавить, переформулировать.")
        return
    # ok: записываем в Miro
    await q.answer("Пишу в Miro…")
    db, miro = app["db"], app["miro"]
    stored = await asyncio.to_thread(db.summary, day)
    if not stored:
        await q.message.reply_text("Итога нет — нажми «Собрать итог» ещё раз.")
        return
    s = stored["data"]
    for rid in s["routine_done"]:
        await asyncio.to_thread(db.mark, day, rid, "done", "voice")
    content = summary_html(s["done"], s["unfinished"], s.get("notes", []))
    item_id = stored["miro_item_id"]
    if content:
        item_id = await asyncio.to_thread(miro.write_summary, day, content, item_id)
    await asyncio.to_thread(db.set_summary_status, day, "confirmed", item_id)
    await q.edit_message_reply_markup(None)
    await q.message.reply_text(f"📌 Итог за {day:%d.%m} в календаре.")


async def job_evening_prompt(context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    day = report_day(datetime.datetime.now(app["tz"]))
    if not await asyncio.to_thread(app["db"].fragments, day):
        await context.bot.send_message(
            app["owner"], "Как прошёл день? Наговори вечернее голосовое: что сделал, что не доделал и где остановился, какие мысли.")


async def job_auto_summary(context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    day = report_day(datetime.datetime.now(app["tz"]))
    db = app["db"]
    if await asyncio.to_thread(db.fragments, day) and not await asyncio.to_thread(db.summary, day):
        await build_summary(context, day)

# ---------------------------------------------------------------------------
# Сообщения
# ---------------------------------------------------------------------------

async def _transcribe_file(context: ContextTypes.DEFAULT_TYPE, file_id: str) -> tuple[str | None, str]:
    """(текст, причина сбоя). Две попытки: сбои Gemini чаще всего разовые."""
    # Два шага: getFile → скачивание по file_path (делает download_to_drive)
    tg_file = await context.bot.get_file(file_id)
    tmp = tempfile.NamedTemporaryFile(suffix=".ogg", delete=False)
    tmp.close()
    error = ""
    try:
        await tg_file.download_to_drive(tmp.name)
        for attempt in (1, 2):
            try:
                text = await asyncio.to_thread(context.application.bot_data["llm"].transcribe, tmp.name)
                if text:
                    return text, ""
                error = "модель вернула пустой ответ"
            except Exception as e:
                error = f"{type(e).__name__}: {e}"[:300]
                log.warning("transcription failed (attempt %d): %s", attempt, error)
            await asyncio.sleep(2)
        return None, error
    finally:
        os.unlink(tmp.name)


async def on_retry_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    file_id = context.user_data.get("retry_voice")
    if not file_id:
        await q.answer("Голосовое уже не найти — пришли ещё раз")
        return
    await q.answer("Пробую ещё раз…")
    await q.edit_message_reply_markup(None)
    await handle_text(update, context, *(await _voice_or_fail(update, context, file_id)))


async def _voice_or_fail(update: Update, context: ContextTypes.DEFAULT_TYPE, file_id: str) -> tuple[str | None, str]:
    text, error = await _transcribe_file(context, file_id)
    if text:
        context.user_data.pop("retry_voice", None)
        return text, "voice"
    context.user_data["retry_voice"] = file_id  # Telegram хранит файл, можно повторить позже
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Повторить расшифровку", callback_data="retry")]])
    await context.bot.send_message(update.effective_chat.id,
                                   f"⚠️ Не смог расшифровать голосовое: {error}", reply_markup=kb)
    return None, "voice"


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message.voice:
        text, kind = await _voice_or_fail(update, context, update.message.voice.file_id)
    else:
        text, kind = update.message.text.strip(), "text"
    await handle_text(update, context, text, kind)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str | None, kind: str) -> None:
    if not text:
        return
    app = context.application.bot_data
    reply = update.effective_message.reply_text

    fix_day = context.user_data.pop("fix_day", None)
    if fix_day:  # это правка итога, а не новый кусок отчёта
        await reply("Поправляю…")
        await build_summary(context, datetime.date.fromisoformat(fix_day), correction=text)
        return

    day = report_day(datetime.datetime.now(app["tz"]))
    n = await asyncio.to_thread(app["db"].add_fragment, day, kind, text)
    if app["schedule"].by_id(REPORT_ID):  # отчёт пришёл — пункт рутины отмечается сам
        await asyncio.to_thread(app["db"].mark, day, REPORT_ID, "done", "voice")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Собрать итог", callback_data=f"sum:{day}")]])
    preview = f"\n\n🎤 {text}" if kind == "voice" else ""
    await reply(f"Записал ({n}-е за {day:%d.%m}). Можно ещё или собрать итог.{preview}",
                                    reply_markup=kb)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Утром, днём и вечером присылаю пункты рутины кнопками — нажал, и кнопка исчезла. "
        "Что не отмечено к концу блока — напомню один раз.\n"
        "Вечером наговори, что сделал и что не доделал, — можно несколькими голосовыми. "
        "Потом «Собрать итог», проверишь, и я запишу его в календарь Miro.\n\n"
        "/today — что ещё не отмечено сегодня, /stats — неделя и серия, /itog — собрать итог дня")


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Все блоки дня с тем, что ещё не отмечено."""
    app = context.application.bot_data
    day = datetime.datetime.now(app["tz"]).date()
    for block in app["schedule"].blocks:
        await send_block(context, block, day, chat_id=update.effective_chat.id)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Неделя по дням и серия."""
    app = context.application.bot_data
    schedule, db = app["schedule"], app["db"]
    today = datetime.datetime.now(app["tz"]).date()

    def build() -> str:
        lines, sum_done, sum_total = [], 0, 0
        first = db.first_day() or today
        for i in range(6, -1, -1):
            d = today - datetime.timedelta(days=i)
            if d < first:
                continue  # бота ещё не было
            done, total = day_score(schedule, db.marks_for(d), d)
            sum_done, sum_total = sum_done + done, sum_total + total
            bar = "🟩" * done + "⬜" * (total - done)
            lines.append(f"{d:%d.%m} {bar} {done}/{total}")
        pct = round(100 * sum_done / sum_total) if sum_total else 0
        s = streak(schedule, db, today)
        weekly = []
        start, end = week_bounds(today)
        for r in schedule.routines:
            if r.per_week:
                weekly.append(f"{r.title}: {db.done_count(r.id, start, end)}/{r.per_week} на этой неделе")
        head = f"За {len(lines)} {_days(len(lines))}: {sum_done}/{sum_total} ({pct}%) · 🔥 {s} {_days(s)} подряд"
        return "\n".join([head, ""] + lines + ([""] + weekly if weekly else []))

    await update.message.reply_text(await asyncio.to_thread(build))


async def cmd_itog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    await update.message.reply_text("Собираю…")
    await build_summary(context, report_day(datetime.datetime.now(app["tz"])))


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Белый список на входе в приложение: ни один хендлер не увидит чужое сообщение или кнопку."""
    user = update.effective_user
    if not user or user.id not in context.application.bot_data["allowed"]:
        log.warning("blocked update from id=%s username=%s", user and user.id, user and user.username)
        raise ApplicationHandlerStop


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Сетевые сбои и Conflict при деплое (старый и новый экземпляр ненадолго опрашивают Telegram вместе)
    # библиотека переживает сама, повторяя запрос, — в чат их не шлём, только в лог
    if isinstance(context.error, (Conflict, NetworkError)):
        log.warning("telegram polling issue: %s", context.error)
        return
    log.error("handler failed", exc_info=context.error)
    owner = context.application.bot_data.get("owner")
    if owner:
        await context.bot.send_message(owner, f"⚠️ Не получилось: {context.error}")

# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------

def main() -> None:
    cfg = load_settings()
    schedule = load_schedule(cfg["routine_path"])
    db = DB(cfg["db_path"])
    tz = cfg["tz"]

    app = Application.builder().token(cfg["tg_token"]).build()
    app.bot_data.update(
        schedule=schedule, db=db, tz=tz, owner=cfg["owner_chat_id"], allowed=set(cfg["allowed_ids"]),
        llm=LLM(cfg["gemini_key"], cfg["gemini_model"], db), miro=Miro(cfg["miro_token"], cfg["miro_board_id"]),
    )

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("itog", cmd_itog))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(on_routine_button, pattern=r"^[ts]:"))
    app.add_handler(CallbackQueryHandler(on_summary_button, pattern=r"^(sum|ok|fix):"))
    app.add_handler(CallbackQueryHandler(on_retry_voice, pattern=r"^retry$"))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, on_message))
    app.add_error_handler(on_error)

    jq = app.job_queue
    for b in schedule.blocks:
        jq.run_daily(job_block_start, b.start.replace(tzinfo=tz), data=b.id, name=f"block:{b.id}")
    jq.run_daily(job_last_block_end, schedule.blocks[-1].end.replace(tzinfo=tz), name="last_block_end")
    jq.run_daily(job_evening_prompt, schedule.evening_prompt_at.replace(tzinfo=tz), name="evening")
    jq.run_daily(job_auto_summary, schedule.auto_summary_at.replace(tzinfo=tz), name="auto_summary")

    log.info("coach starting: %d blocks, %d items, tz=%s, owner=%s", len(schedule.blocks), len(schedule.routines), tz, cfg["owner_chat_id"])
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
