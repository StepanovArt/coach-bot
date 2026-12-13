"""Бот-коуч: днём напоминает о рутине, вечером собирает итог дня в календарь Miro."""
import asyncio
import datetime
import logging
import os
import tempfile

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

from config import Schedule, load_schedule, load_settings
from db import DB
from llm import LLM
from miro import Miro, summary_html

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("coach")

DAY_SHIFT = datetime.timedelta(hours=4)  # голосовое в 01:30 относится ко вчерашнему дню


def report_day(now: datetime.datetime) -> datetime.date:
    return (now - DAY_SHIFT).date()


def week_bounds(day: datetime.date) -> tuple[datetime.date, datetime.date]:
    start = day - datetime.timedelta(days=day.weekday())
    return start, start + datetime.timedelta(days=6)

# ---------------------------------------------------------------------------
# Рутина: утренний список с кнопками
# ---------------------------------------------------------------------------

def routine_view(schedule: Schedule, db: DB, day: datetime.date) -> tuple[str, InlineKeyboardMarkup | None]:
    marks = db.marks_for(day)
    rows, lines = [], [f"Рутина на {day:%d.%m}"]
    for r in schedule.routines:
        if r.per_week:
            start, end = week_bounds(day)
            n = db.done_count(r.id, start, end)
            mark = "✅" if marks.get(r.id) == "done" else "➕"
            lines.append(f"{r.label}: {n}/{r.per_week} на этой неделе")
            rows.append([InlineKeyboardButton(f"{mark} {r.title} сегодня", callback_data=f"t:{r.id}:{day}")])
        elif r.due_on(day):
            status = marks.get(r.id)
            icon = {"done": "✅", "skipped": "⏭"}.get(status, "⬜")
            rows.append([InlineKeyboardButton(f"{icon} {r.label}", callback_data=f"t:{r.id}:{day}"),
                         InlineKeyboardButton("пропустить", callback_data=f"s:{r.id}:{day}")])
    if len(lines) == 1 and not rows:
        return f"На {day:%d.%m} рутины нет.", None
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def send_routine(context: ContextTypes.DEFAULT_TYPE, chat_id: int, day: datetime.date) -> None:
    app = context.application.bot_data
    text, kb = await asyncio.to_thread(routine_view, app["schedule"], app["db"], day)
    await context.bot.send_message(chat_id, text, reply_markup=kb)


async def job_morning(context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    await send_routine(context, app["owner"], datetime.datetime.now(app["tz"]).date())


async def job_remind(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Одно напоминание на пункт: только если сегодня он нужен и ещё не отмечен."""
    app = context.application.bot_data
    r = app["schedule"].by_id(context.job.data)
    day = datetime.datetime.now(app["tz"]).date()
    if not r or not r.due_on(day) or r.id in await asyncio.to_thread(app["db"].marks_for, day):
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ сделано", callback_data=f"t:{r.id}:{day}"),
                                InlineKeyboardButton("пропустить", callback_data=f"s:{r.id}:{day}")]])
    await context.bot.send_message(app["owner"], f"Напоминаю: {r.label}", reply_markup=kb)


async def on_routine_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    kind, rid, day_s = q.data.split(":", 2)
    app = context.application.bot_data
    db, day = app["db"], datetime.date.fromisoformat(day_s)
    r = app["schedule"].by_id(rid)
    if not r:
        await q.answer("Этого пункта уже нет в рутине")
        return
    current = (await asyncio.to_thread(db.marks_for, day)).get(rid)
    want = "done" if kind == "t" else "skipped"
    if current == want:  # повторное нажатие снимает отметку
        await asyncio.to_thread(db.unmark, day, rid)
        await q.answer("Отметка снята")
    else:
        await asyncio.to_thread(db.mark, day, rid, want, "button")
        await q.answer("Отмечено" if want == "done" else "Пропущено")
    if q.message.text and q.message.text.startswith("Рутина на"):
        text, kb = await asyncio.to_thread(routine_view, app["schedule"], db, day)
        await q.edit_message_text(text, reply_markup=kb)
    else:
        state = {"done": "✅", "skipped": "⏭"}.get((await asyncio.to_thread(db.marks_for, day)).get(rid), "⬜")
        await q.edit_message_text(f"{state} {r.label}")

# ---------------------------------------------------------------------------
# Вечернее голосовое и итог дня
# ---------------------------------------------------------------------------

def format_summary(day: datetime.date, s: dict, schedule: Schedule) -> str:
    lines = [f"Итог за {day:%d.%m}", ""]
    lines += [f"✓ {t}" for t in s["done"]] or ["✓ (ничего не нашёл)"]
    for u in s["unfinished"]:
        lines.append(f"↻ {u['task']}" + (f" — остановился: {u['stopped_at']}" if u["stopped_at"] else ""))
    if s["routine_done"]:
        titles = [schedule.by_id(r).title for r in s["routine_done"] if schedule.by_id(r)]
        lines += ["", "Рутина: " + ", ".join(titles)]
    plan = s.get("plan", [])
    if s["plan_done"]:
        lines += ["", "Зачеркну в плане: " + "; ".join(plan[i]["text"] for i in s["plan_done"] if i < len(plan))]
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
    try:
        plan = await asyncio.to_thread(app["miro"].plan, day)
    except Exception as e:
        log.warning("miro plan failed: %s", e)
        plan = []
    old = await asyncio.to_thread(db.summary, day)
    if correction and old:
        plan = old["data"].get("plan", plan)  # те же индексы, что видел пользователь
    routines = {r.id: r.title for r in schedule.routines if r.per_week or r.due_on(day)}
    s = await asyncio.to_thread(app["llm"].summarize, notes, [p["text"] for p in plan], routines,
                                correction, old["data"] if (correction and old) else None)
    s["plan"] = plan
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
    plan = s.get("plan", [])
    for i in s["plan_done"]:
        if i < len(plan):
            await asyncio.to_thread(miro.strike, plan[i]["id"], plan[i]["text"])
    content = summary_html(s["done"], s["unfinished"])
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
            app["owner"], "Как прошёл день? Наговори вечернее голосовое: что сделал, что не доделал и где остановился.")


async def job_auto_summary(context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    day = report_day(datetime.datetime.now(app["tz"]))
    db = app["db"]
    if await asyncio.to_thread(db.fragments, day) and not await asyncio.to_thread(db.summary, day):
        await build_summary(context, day)

# ---------------------------------------------------------------------------
# Сообщения
# ---------------------------------------------------------------------------

async def _voice_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str | None:
    # Два шага: getFile → скачивание по file_path (делает download_to_drive)
    tg_file = await context.bot.get_file(update.message.voice.file_id)
    tmp = tempfile.NamedTemporaryFile(suffix=".ogg", delete=False)
    tmp.close()
    try:
        await tg_file.download_to_drive(tmp.name)
        return await asyncio.to_thread(context.application.bot_data["llm"].transcribe, tmp.name)
    except Exception as e:
        log.warning("transcription failed: %s", e)
        return None
    finally:
        os.unlink(tmp.name)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    if update.message.voice:
        text = await _voice_text(update, context)
        if not text:
            await update.message.reply_text("⚠️ Не смог расшифровать голосовое. Попробуй ещё раз или напиши текстом.")
            return
        kind = "voice"
    else:
        text, kind = update.message.text.strip(), "text"

    fix_day = context.user_data.pop("fix_day", None)
    if fix_day:  # это правка итога, а не новый кусок отчёта
        await update.message.reply_text("Поправляю…")
        await build_summary(context, datetime.date.fromisoformat(fix_day), correction=text)
        return

    day = report_day(datetime.datetime.now(app["tz"]))
    n = await asyncio.to_thread(app["db"].add_fragment, day, kind, text)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Собрать итог", callback_data=f"sum:{day}")]])
    preview = f"\n\n🎤 {text}" if kind == "voice" else ""
    await update.message.reply_text(f"Записал ({n}-е за {day:%d.%m}). Можно ещё или собрать итог.{preview}",
                                    reply_markup=kb)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Днём присылаю рутину и напоминаю один раз о том, что не отмечено.\n"
        "Вечером наговори, что сделал и что не доделал, — можно несколькими голосовыми. "
        "Потом «Собрать итог», проверишь, и я запишу его в календарь Miro.\n\n"
        "/today — рутина на сегодня, /itog — собрать итог дня")


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application.bot_data
    await send_routine(context, update.effective_chat.id, datetime.datetime.now(app["tz"]).date())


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
    app.add_handler(CallbackQueryHandler(on_routine_button, pattern=r"^[ts]:"))
    app.add_handler(CallbackQueryHandler(on_summary_button, pattern=r"^(sum|ok|fix):"))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, on_message))
    app.add_error_handler(on_error)

    jq = app.job_queue
    jq.run_daily(job_morning, schedule.morning_at.replace(tzinfo=tz), name="morning")
    jq.run_daily(job_evening_prompt, schedule.evening_prompt_at.replace(tzinfo=tz), name="evening")
    jq.run_daily(job_auto_summary, schedule.auto_summary_at.replace(tzinfo=tz), name="auto_summary")
    for r in schedule.routines:
        if r.remind_at:
            jq.run_daily(job_remind, r.remind_at.replace(tzinfo=tz), data=r.id, name=f"remind:{r.id}")

    log.info("coach starting: %d routines, tz=%s, owner=%s", len(schedule.routines), tz, cfg["owner_chat_id"])
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
