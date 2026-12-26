import logging
from datetime import datetime, timedelta, timezone
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from sqlalchemy import select

from database import async_session
from models import Lesson, Student, LessonSlot, LessonConfirmation

TEACHER_ID = 932503024
scheduler = AsyncIOScheduler()

def now_msk() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3)

async def check_lessons(bot):
    """Проверяет занятия, подтверждения, напоминания, автосписание и чистит старые слоты."""
    now = now_msk()
    async with async_session() as session:
        q_expired_slots = select(LessonSlot).where(
            LessonSlot.is_booked == False,
            LessonSlot.datetime_start < now
        )
        r_expired_slots = await session.execute(q_expired_slots)
        expired_slots = r_expired_slots.scalars().all()
        if expired_slots:
            for slot in expired_slots:
                await session.delete(slot)
            await session.commit()
            logging.info(f"Удалено просроченных свободных слотов: {len(expired_slots)}")

        q = select(Lesson).where(
            Lesson.datetime_start >= now - timedelta(hours=3),
            Lesson.datetime_start <= now + timedelta(hours=24)
        )
        r = await session.execute(q)
        lessons = r.scalars().all()

        for lesson in lessons:
            q_st = select(Student).where(Student.id == lesson.student_id)
            r_st = await session.execute(q_st)
            st = r_st.scalar_one_or_none()
            if not st:
                continue

            local_lesson_time = lesson.datetime_start + timedelta(hours=st.timezone_offset or 0)
            local_now = now + timedelta(hours=st.timezone_offset or 0)
            diff_minutes = (local_lesson_time - local_now).total_seconds() / 60

            # Одноразовый запрос подтверждения за два часа до занятия.
            if not lesson.is_done and 119 < diff_minutes <= 120:
                existing = await session.execute(
                    select(LessonConfirmation).where(LessonConfirmation.lesson_id == lesson.id)
                )
                confirmation = existing.scalar_one_or_none()
                if confirmation is None:
                    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Да, буду", callback_data=f"lesson_confirm:yes:{lesson.id}"),
                        InlineKeyboardButton(text="Не смогу присутствовать", callback_data=f"lesson_confirm:no:{lesson.id}")
                    ]])
                    try:
                        await bot.send_message(
                            st.tg_id,
                            f"🔔 Подтверди, пожалуйста, занятие.\n\n"
                            f"📅 {local_lesson_time.strftime('%d.%m.%Y %H:%M')}\n"
                            f"📚 {lesson.title}\n\n"
                            "Ты сможешь присутствовать?",
                            reply_markup=keyboard
                        )
                    except Exception as e:
                        logging.warning("Не удалось отправить запрос подтверждения урока %s: %s", lesson.id, e)
                    else:
                        session.add(LessonConfirmation(
                            lesson_id=lesson.id,
                            student_id=st.id,
                            status="pending",
                            sent_at=now
                        ))
                        await session.commit()

            # Автосписание сохранено: спустя час после начала урок закрывается и списывается 1 занятие.
            if not lesson.is_done and lesson.datetime_start < now - timedelta(hours=1):
                lesson.is_done = True
                balance_before = st.paid_lessons or 0
                if balance_before > 0:
                    st.paid_lessons = balance_before - 1
                await session.commit()
                try:
                    await bot.send_message(
                        TEACHER_ID,
                        f"✅ Урок проведен!\n"
                        f"👤 Ученик: {st.full_name}\n"
                        f"📅 {lesson.datetime_start.strftime('%d.%m %H:%M')}\n"
                        f"💳 Остаток на абонементе: {st.paid_lessons or 0} зан."
                    )
                except Exception:
                    pass
                continue

            # Прежнее напоминание за выбранное число часов.
            remind_hours = st.custom_hours_before if st.custom_hours_before is not None else 2
            local_lesson_time = lesson.datetime_start + timedelta(hours=st.timezone_offset)
            local_now = now + timedelta(hours=st.timezone_offset)
            diff_minutes = (local_lesson_time - local_now).total_seconds() / 60
            target_minutes = remind_hours * 60
            if (target_minutes - 1) < diff_minutes <= target_minutes:
                text_st = (
                    f"🔔 Напоминание: у тебя занятие через {remind_hours} ч.\n\n"
                    f"📅 {local_lesson_time.strftime('%d.%m %H:%M')}\n"
                    f"📚 {lesson.title}"
                )
                try:
                    await bot.send_message(st.tg_id, text_st)
                except Exception:
                    pass

            # Прежняя отправка ссылки за 30 минут.
            if 29 < diff_minutes <= 30:
                link = "https://telemost.yandex.ru/j/55769145881207"
                text_st_link = (
                    f"🔗 Скоро урок! Подключайся:\n\n"
                    f"📅 {local_lesson_time.strftime('%H:%M')}\n"
                    f"Ссылка: {link}"
                )
                try:
                    await bot.send_message(st.tg_id, text_st_link)
                except Exception:
                    pass
                text_tch = (
                    f"🔔 Скоро урок у ученика: {st.full_name}\n"
                    f"📅 Время: {local_lesson_time.strftime('%d.%m %H:%M')}\n"
                    f"Ссылка: {link}"
                )
                try:
                    await bot.send_message(TEACHER_ID, text_tch)
                except Exception:
                    pass

def start_scheduler(bot):
    if not scheduler.running:
        scheduler.add_job(check_lessons, "interval", minutes=1, args=[bot], max_instances=1, coalesce=True)
        scheduler.start()
    logging.info("Планировщик запущен")
