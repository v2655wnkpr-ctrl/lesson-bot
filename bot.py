import random
import time
import logging
import os
from datetime import datetime, timedelta
from aiohttp import web
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from dotenv import load_dotenv
from sqlalchemy import select, func
from database import init_db, async_session
from models import Student, Lesson, LessonSlot, GameCollection, GameWord, GameResult, Payment, LessonConfirmation
from scheduler import start_scheduler, now_msk
from texts import text_help, hours_text, text_pay_after, text_pay_end, text_payment_received, text_welcome, text_transfer_ask, text_transfer_sent, text_transfer_cancel, text_tariffs, text_pay_after_button, text_pay_end_button
from keyboards import *

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
TEACHER_ID = 932503024 # ID ИТАЛЬЯНСКОГО БОТА
if not BOT_TOKEN: raise ValueError("Не найден BOT_TOKEN")
logging.basicConfig(level=logging.INFO)

URL = os.getenv("WEBHOOK_URL", "http://localhost").rstrip("/")
PATH = "/webhook"
SECRET = "my-secret-token"
HOST = "0.0.0.0"
PORT = int(os.getenv("PORT", 8080))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

class AddLesson(StatesGroup):
    student = State(); dt = State(); title = State()
class SetTimezone(StatesGroup):
    choosing_tz = State()
class FindStudent(StatesGroup):
    query = State()
class RescheduleFlow(StatesGroup):
    dt = State()
class PaymentProof(StatesGroup):
    waiting_photo = State()
class SetCustomName(StatesGroup):
    waiting_name = State()
class GameFlow(StatesGroup):
    playing = State()
class GameAdmin(StatesGroup):
    waiting_collection_name = State()
    waiting_words = State()
class BroadcastFlow(StatesGroup):
    choosing_students = State()
    waiting_text = State()

class FinancePayment(StatesGroup):
    waiting_amount = State()
    waiting_lessons = State()

# Дополнительные кнопки меню добавляются здесь, чтобы не менять существующие клавиатуры.
_main_menu_student_base = main_menu_student
_main_menu_teacher_base = main_menu_teacher

def student_menu_with_subscription():
    kb = _main_menu_student_base()
    kb.inline_keyboard.insert(
        -1,
        [InlineKeyboardButton(text="🎟 Абонемент", callback_data="menu:subscription")]
    )
    return kb

def teacher_menu_with_finance():
    kb = _main_menu_teacher_base()
    kb.inline_keyboard.insert(
        5,
        [InlineKeyboardButton(text="💰 Финансы и оплаты", callback_data="finance:menu")]
    )
    return kb

def is_teacher(uid: int) -> bool: return uid == TEACHER_ID

@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    user, uid = message.from_user, message.from_user.id
    is_new = False
    
    async with async_session() as session:
        student = (await session.execute(select(Student).where(Student.tg_id == uid))).scalar_one_or_none()
        if not student:
            is_new = True
            session.add(Student(tg_id=uid, full_name=user.full_name, username=user.username))
            await session.commit()
            if uid != TEACHER_ID:
                try: await bot.send_message(TEACHER_ID, f"🆕 Новый ученик!\n\n{user.full_name}\n@{user.username or '—'}")
                except Exception: pass

    if is_teacher(uid):
        await message.answer("👋 Привет, преподаватель!", reply_markup=teacher_menu_with_finance())
    elif is_new:
        await message.answer(text_welcome(), reply_markup=student_menu_with_subscription())
        await message.answer("Выбери свой часовой пояс:", reply_markup=timezone_offset_keyboard())
        await state.set_state(SetTimezone.choosing_tz)
    else:
        await message.answer("Главное меню:", reply_markup=student_menu_with_subscription())

@dp.callback_query(lambda c: c.data == "menu:subscription")
async def cb_student_subscription(callback: CallbackQuery):
    await callback.answer()
    if is_teacher(callback.from_user.id):
        return
    async with async_session() as session:
        student = (await session.execute(
            select(Student).where(Student.tg_id == callback.from_user.id)
        )).scalar_one_or_none()
        if not student:
            return await callback.message.edit_text(
                "Не удалось найти твой профиль.",
                reply_markup=back_to_main()
            )
        remaining = student.paid_lessons or 0
    await callback.message.edit_text(
        f"🎟 <b>Твой абонемент</b>\n\nОстаток оплаченных занятий: <b>{remaining}</b>",
        reply_markup=back_to_main(),
        parse_mode="HTML"
    )

@dp.callback_query(lambda c: c.data == "menu:timezone")
async def cb_menu_timezone(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text("Выбери свой часовой пояс:", reply_markup=timezone_offset_keyboard())
    await state.set_state(SetTimezone.choosing_tz)

@dp.callback_query(lambda c: c.data.startswith("tz:"), SetTimezone.choosing_tz)
async def cb_set_tz(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if callback.data.split(":")[1] == "other": 
        return await callback.message.edit_text("Напиши, на сколько часов твое время отличается от Москвы (например: 3 или -2):")
    async with async_session() as session:
        student = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        if student: 
            student.timezone_offset = int(callback.data.split(":")[1])
            await session.commit()
    kb = teacher_menu_with_finance() if is_teacher(callback.from_user.id) else student_menu_with_subscription()
    await callback.message.edit_text("✅ Часовой пояс установлен!")
    if not is_teacher(callback.from_user.id): await callback.message.answer(text_welcome(), reply_markup=kb)
    await state.clear()

@dp.message(SetTimezone.choosing_tz)
async def set_tz_text(message: types.Message, state: FSMContext):
    try: offset = int(message.text.strip())
    except ValueError: return await message.answer("Напиши число (например: 3 или -2):")
    async with async_session() as session:
        student = (await session.execute(select(Student).where(Student.tg_id == message.from_user.id))).scalar_one_or_none()
        if student: 
            student.timezone_offset = offset
            await session.commit()
    kb = teacher_menu_with_finance() if is_teacher(message.from_user.id) else student_menu_with_subscription()
    await message.answer("✅ Часовой пояс установлен!")
    if not is_teacher(message.from_user.id): await message.answer(text_welcome(), reply_markup=kb)
    await state.clear()

@dp.callback_query(lambda c: c.data == "menu:calendar")
async def cb_calendar(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    now = now_msk()
    async with async_session() as session:
        lessons = (await session.execute(select(Lesson).where(Lesson.datetime_start >= datetime(now.year, now.month, 1)))).scalars().all()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
    await callback.message.edit_text("📅 Твой календарь:", reply_markup=calendar_keyboard(now.year, now.month, {l.datetime_start.day for l in lessons if l.datetime_start.month == now.month}, {s.datetime_start.day for s in slots if s.datetime_start.month == now.month}))

@dp.callback_query(lambda c: c.data.startswith("cal:init:"))
async def cb_calendar_init(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    y, m = int(callback.data.split(":")[2]), int(callback.data.split(":")[3])
    async with async_session() as session:
        lessons = (await session.execute(select(Lesson).where(Lesson.datetime_start >= datetime(y, m, 1)))).scalars().all()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
    await callback.message.edit_text("📅 Твой календарь:", reply_markup=calendar_keyboard(y, m, {l.datetime_start.day for l in lessons if l.datetime_start.month == m}, {s.datetime_start.day for s in slots if s.datetime_start.month == m}))

@dp.callback_query(lambda c: c.data == "cal:ignore")
async def cb_cal_ignore(callback: CallbackQuery): await callback.answer()

@dp.callback_query(lambda c: c.data.startswith("cal:day:"))
async def cb_cal_day(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    y, m, d = map(int, callback.data.split(":")[2].split("-"))
    dt_s, dt_e = datetime(y, m, d, 0, 0), datetime(y, m, d, 23, 59)
    async with async_session() as session:
        lessons = (await session.execute(select(Lesson).where(Lesson.datetime_start >= dt_s, Lesson.datetime_start <= dt_e).order_by(Lesson.datetime_start))).scalars().all()
        s_map = {s.id: (s.custom_name or s.full_name) for s in (await session.execute(select(Student))).scalars().all()}
    lines = [f"📅 {d}.{m:02d}.{y}\n"]
    if lessons:
        for l in lessons: lines.append(f"• {l.datetime_start.strftime('%H:%M')} — {s_map.get(l.student_id, '?')} ({l.title})")
    else: lines.append("Занятий нет.")
    await callback.message.edit_text("\n".join(lines), reply_markup=back_to_main("menu:calendar"))

@dp.callback_query(lambda c: c.data == "menu:slots")
async def cb_slots_menu(callback: CallbackQuery):
    await callback.answer()
    if is_teacher(callback.from_user.id): await callback.message.edit_text("📅 Управление слотами:", reply_markup=slots_menu_teacher())

@dp.callback_query(lambda c: c.data == "slot:show_calendar")
async def cb_slot_show_calendar(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    now = now_msk()
    async with async_session() as session: slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
    await callback.message.edit_text("📅 Выбери день:", reply_markup=calendar_keyboard(now.year, now.month, set(), {s.datetime_start.day for s in slots if s.datetime_start.month == now.month}, prefix="slot"))

@dp.callback_query(lambda c: c.data.startswith("slot:day:"))
async def cb_slot_day(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    y, m, d = map(int, callback.data.split(":")[2].split("-"))
    await state.update_data(date_str=datetime(y, m, d).strftime("%Y-%m-%d"), selected_times=[])
    await callback.message.edit_text(f"📅 {d}.{m:02d}.{y}\n\nВыбери время:", reply_markup=time_picker_keyboard())

@dp.callback_query(lambda c: c.data.startswith("slot:init:"))
async def cb_slot_init(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    y, m = int(callback.data.split(":")[2]), int(callback.data.split(":")[3])
    async with async_session() as session: slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
    await callback.message.edit_text("📅 Выбери день:", reply_markup=calendar_keyboard(y, m, set(), {s.datetime_start.day for s in slots if s.datetime_start.month == m}, prefix="slot"))

@dp.callback_query(lambda c: c.data.startswith("time:"))
async def cb_time_pick(callback: CallbackQuery, state: FSMContext):
    t_str = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if not data.get("date_str"): return await callback.answer("❌ Ошибка даты.", show_alert=True)
    if t_str == "save":
        selected = data.get("selected_times", [])
        if not selected: return await callback.answer("Ты не выбрал время!", show_alert=True)
        async with async_session() as session:
            for t in selected: session.add(LessonSlot(teacher_id=TEACHER_ID, datetime_start=datetime.strptime(f"{data['date_str']} {t}", "%Y-%m-%d %H:%M")))
            await session.commit()
        await callback.message.edit_text(f"✅ Открыто слотов: {len(selected)}", reply_markup=slots_menu_teacher())
        await state.clear()
        return await callback.answer()
    sel = data.get("selected_times", [])
    if t_str in sel: sel.remove(t_str)
    else: sel.append(t_str)
    await state.update_data(selected_times=sel)
    await callback.message.edit_reply_markup(reply_markup=time_picker_keyboard(set(sel)))
    await callback.answer()

@dp.callback_query(lambda c: c.data == "slot:list")
async def cb_slot_list(callback: CallbackQuery):
    await callback.answer()
    async with async_session() as session: slots = (await session.execute(select(LessonSlot).where(LessonSlot.teacher_id == TEACHER_ID, LessonSlot.is_booked == False, LessonSlot.datetime_start >= now_msk()).order_by(LessonSlot.datetime_start))).scalars().all()
    if not slots: return await callback.message.edit_text("Нет свободных слотов.", reply_markup=slots_menu_teacher())
    await callback.message.edit_text("📅 <b>Твои слоты:</b>\n\nНажми ❌, чтобы закрыть:", reply_markup=slots_delete_keyboard(slots))

@dp.callback_query(lambda c: c.data.startswith("slot:del:"))
async def cb_slot_del(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session:
        slot = await session.get(LessonSlot, int(callback.data.split(":")[2]))
        if slot and not slot.is_booked: await session.delete(slot); await session.commit(); await callback.message.answer("✅ Слот закрыт.")
    await cb_slot_list(callback)

# ---------- ЗАПИСЬ НА СЛОТЫ (УЧЕНИК) ----------

@dp.callback_query(lambda c: c.data == "stu_book:calendar")
async def cb_stu_book_calendar(callback: CallbackQuery):
    await callback.answer()
    async with async_session() as session:
        st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
    
    offset = getattr(st, 'timezone_offset', 0) or 0
    now = now_msk() + timedelta(hours=offset)
    
    free_days = set()
    for s in slots:
        local_dt = s.datetime_start + timedelta(hours=offset)
        free_days.add(local_dt.day)
        
    await callback.message.edit_text("📅 Выбери день для записи:", reply_markup=calendar_keyboard(now.year, now.month, set(), free_days, prefix="stu_book"))

@dp.callback_query(lambda c: c.data.startswith("stu_book:init:"))
async def cb_stu_book_init(callback: CallbackQuery):
    await callback.answer()
    y, m = int(callback.data.split(":")[2]), int(callback.data.split(":")[3])
    async with async_session() as session:
        st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
        
    offset = getattr(st, 'timezone_offset', 0) or 0
    free_days = set()
    for s in slots:
        local_dt = s.datetime_start + timedelta(hours=offset)
        if local_dt.month == m and local_dt.year == y:
            free_days.add(local_dt.day)
            
    await callback.message.edit_text("📅 Выбери день:", reply_markup=calendar_keyboard(y, m, set(), free_days, prefix="stu_book"))

@dp.callback_query(lambda c: c.data.startswith("stu_book:day:"))
async def cb_stu_book_day(callback: CallbackQuery):
    await callback.answer()
    y, m, d = map(int, callback.data.split(":")[2].split("-"))
    
    async with async_session() as session:
        st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
        
    offset = getattr(st, 'timezone_offset', 0) or 0
    b = []
    for s in slots:
        local_dt = s.datetime_start + timedelta(hours=offset)
        if local_dt.year == y and local_dt.month == m and local_dt.day == d:
            b.append([InlineKeyboardButton(text=local_dt.strftime("%H:%M"), callback_data=f"stu_book:pick:{s.id}")])
            
    if not b: 
        return await callback.message.edit_text("На этот день нет свободных слотов.", reply_markup=back_to_main())
        
    b.append([InlineKeyboardButton(text="Назад", callback_data="stu_book:calendar")])
    await callback.message.edit_text("Выбери время:", reply_markup=InlineKeyboardMarkup(inline_keyboard=b))

@dp.callback_query(lambda c: c.data.startswith("stu_book:pick:"))
async def cb_stu_book_pick(callback: CallbackQuery):
    await callback.answer()
    slot_id = int(callback.data.split(":")[2])
    async with async_session() as session:
        slot = await session.get(LessonSlot, slot_id)
        st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        if not st or not slot: return
        slot.is_booked = True 
        await session.commit()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"stu_book:approve:{slot.id}:{st.tg_id}"), InlineKeyboardButton(text="❌ Отклонить", callback_data=f"stu_book:decline:{slot.id}:{st.tg_id}")]])
    await bot.send_message(TEACHER_ID, f"🆕 <b>Запрос на занятие</b>\n\nУченик: {st.custom_name or st.full_name}\nХочет: {slot.datetime_start.strftime('%d.%m %H:%M')}", reply_markup=kb, parse_mode="HTML")
    await callback.message.edit_text("✅ Запрос отправлен преподавателю! Ожидайте подтверждения.", reply_markup=back_to_main())

@dp.callback_query(lambda c: c.data.startswith("stu_book:approve:"))
async def cb_stu_book_approve(callback: CallbackQuery):
    await callback.answer("Подтверждено")
    if not is_teacher(callback.from_user.id): return
    _, _, slot_id, student_tg_id = callback.data.split(":")
    async with async_session() as session:
        slot = await session.get(LessonSlot, int(slot_id))
        st = (await session.execute(select(Student).where(Student.tg_id == int(student_tg_id)))).scalar_one_or_none()
        if slot and st:
            session.add(Lesson(student_id=st.id, datetime_start=slot.datetime_start, title="Итальянский"))
            await session.delete(slot); await session.commit()
            await callback.message.edit_text("✅ Вы подтвердили запись.")
            await bot.send_message(st.tg_id, f"✅ Преподаватель подтвердил вашу запись на {slot.datetime_start.strftime('%d.%m %H:%M')}!")

@dp.callback_query(lambda c: c.data.startswith("stu_book:decline:"))
async def cb_stu_book_decline(callback: CallbackQuery):
    await callback.answer("Отклонено")
    if not is_teacher(callback.from_user.id): return
    _, _, slot_id, student_tg_id = callback.data.split(":")
    async with async_session() as session:
        slot = await session.get(LessonSlot, int(slot_id))
        if slot: slot.is_booked = False; await session.commit()
    await callback.message.edit_text("❌ Вы отклонили запись. Слот снова свободен.")
    await bot.send_message(int(student_tg_id), "❌ Преподаватель отклонил запись на это время. Пожалуйста, выберите другое.")

# ---------- СПИСОК ЗАНЯТИЙ УЧЕНИКА ----------

@dp.callback_query(lambda c: c.data == "menu:lessons")
async def cb_lessons(callback: CallbackQuery):
    await callback.answer()
    async with async_session() as session:
        student = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        if not student: return
        lessons = (await session.execute(select(Lesson).where(Lesson.student_id == student.id).order_by(Lesson.datetime_start))).scalars().all()
    if not lessons: 
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Записаться на занятие", callback_data="stu_book:calendar")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")]
        ])
        return await callback.message.edit_text("📅 Нет занятий.", reply_markup=kb)
    now = now_msk()
    lines = ["📅 Твои занятия:\n"]
    for les in lessons:
        mark = "✓" if les.datetime_start < now else "•"
        local_dt = les.datetime_start + timedelta(hours=student.timezone_offset)
        lines.append(f"{mark} {local_dt.strftime('%d.%m %H:%M')} — {les.title}")
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Записаться на занятие", callback_data="stu_book:calendar")],
        [InlineKeyboardButton(text="🔄 Перенести занятие", callback_data="transfer:click")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")]
    ])
    await callback.message.edit_text("\n".join(lines), reply_markup=kb)

@dp.callback_query(lambda c: c.data == "menu:settings")
async def cb_settings(callback: CallbackQuery):
    await callback.answer()
    async with async_session() as session:
        student = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
    if not student: return await callback.answer("Сначала /start")
    await callback.message.edit_text(f"⚙️ Напоминания\n\nСейчас {hours_text(student.custom_hours_before or 2)}.", reply_markup=hours_keyboard())

@dp.callback_query(lambda c: c.data.startswith("h:"))
async def cb_hours(callback: CallbackQuery):
    await callback.answer()
    hours = int(callback.data.split(":")[1])
    async with async_session() as session:
        student = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        if student: student.custom_hours_before = hours; await session.commit()
    await callback.message.edit_text(f"✅ Готово! Напомню {hours_text(hours)}.", reply_markup=back_to_main())

# ---------- ДОБАВЛЕНИЕ ЗАНЯТИЯ ----------

@dp.callback_query(lambda c: c.data == "menu:add")
async def cb_add(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session: 
        students = (await session.execute(select(Student).where(Student.tg_id != TEACHER_ID))).scalars().all()
    if not students: return await callback.message.edit_text("Нет учеников.", reply_markup=back_to_main())
    await callback.message.edit_text(
        "👥 <b>Выбери ученика для занятия:</b>",
        reply_markup=select_student_kb(students, "add"),
        parse_mode="HTML"
    )

@dp.callback_query(lambda c: c.data.startswith("sel_stud:add:"))
async def cb_select_student_add(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    sid = int(callback.data.split(":")[2])
    async with async_session() as session:
        student = await session.get(Student, sid)
    if not student: return
    
    await state.update_data(sid=student.id, sname=(student.custom_name or student.full_name))
    await state.set_state(AddLesson.dt)
    
    now = now_msk()
    kb = calendar_keyboard(now.year, now.month, set(), prefix="actcal")
    kb.inline_keyboard.insert(-1, [InlineKeyboardButton(text="✍️ Ввести вручную", callback_data="actcal:manual")])
    
    await callback.message.edit_text(
        f"Ученик: <b>{student.custom_name or student.full_name}</b>\n\n"
        f"Выбери дату в календаре или введи текстом (ДД.ММ.ГГГГ ЧЧ:ММ):", 
        reply_markup=kb,
        parse_mode="HTML"
    )

@dp.message(AddLesson.dt)
async def add_dt_manual(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id): return
    try:
        dt = datetime.strptime(message.text.strip(), "%d.%m.%Y %H:%M")
    except ValueError:
        return await message.answer("Формат: ДД.ММ.ГГГГ ЧЧ:ММ\nНапример: 15.10.2026 18:30")
    data = await state.get_data()
    if not data.get("sid"):
        await state.clear()
        return await message.answer("Ученик не выбран. /start → Добавить занятие", reply_markup=teacher_menu_with_finance())
    async with async_session() as session:
        if (await session.execute(select(Lesson).where(Lesson.datetime_start == dt))).scalars().first():
            return await message.answer("⚠️ На это время уже есть занятие. Введи другое:")
    await state.update_data(dt=dt)
    await state.set_state(AddLesson.title)
    await message.answer("Введи название занятия (или «-» для «Итальянский язык»):")

@dp.callback_query(lambda c: c.data.startswith("actcal:init:"))
async def cb_actcal_init(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    y, m = int(callback.data.split(":")[2]), int(callback.data.split(":")[3])
    kb = calendar_keyboard(y, m, set(), prefix="actcal")
    kb.inline_keyboard.insert(-1, [InlineKeyboardButton(text="✍️ Ввести вручную", callback_data="actcal:manual")])
    await callback.message.edit_text("📅 Выбери дату:", reply_markup=kb)

@dp.callback_query(lambda c: c.data.startswith("actcal:day:"))
async def cb_actcal_day(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    date_str = callback.data.split(":")[2]
    y, m, d = map(int, date_str.split("-"))
    kb = lesson_time_keyboard(date_str)
    await callback.message.edit_text(f"📅 {d}.{m:02d}.{y}\n\nВыбери время:", reply_markup=kb)

@dp.callback_query(lambda c: c.data == "actcal:manual")
async def cb_actcal_manual(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    await callback.message.edit_text("Введи дату и время в формате:\nДД.ММ.ГГГГ ЧЧ:ММ")
    await state.set_state(AddLesson.dt)

@dp.callback_query(lambda c: c.data.startswith("actcal:time:"))
async def cb_actcal_time(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    payload = callback.data[len("actcal:time:"):]
    try:
        date_str, time_str = payload.split(":", 1)
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    except Exception:
        return await callback.answer("Ошибка формата времени. Открой день заново.", show_alert=True)
    async with async_session() as session:
        if (await session.execute(select(Lesson).where(Lesson.datetime_start == dt))).scalars().first():
            return await callback.message.edit_text("⚠️ На это время уже есть занятие!", reply_markup=back_to_main())
    await state.update_data(dt=dt)
    await state.set_state(AddLesson.title)
    await callback.message.edit_text("Введи название занятия (или «-» для «Итальянский язык»):")

# ВОТ ТУТ ДОБАВЛЕНО УДАЛЕНИЕ СЛОТА ПРИ СОЗДАНИИ
@dp.message(AddLesson.title)
async def add_title(message: types.Message, state: FSMContext):
    data = await state.get_data()
    if not data.get("sid") or not data.get("dt"):
        await state.clear()
        return await message.answer("Сессия сброшена. /start", reply_markup=teacher_menu_with_finance())
    title = message.text.strip() if message.text.strip() != "-" else "Итальянский"
    
    async with async_session() as session:
        # 1. Добавляем занятие
        session.add(Lesson(student_id=data["sid"], datetime_start=data["dt"], title=title))
        
        # 2. ИЩЕМ И УДАЛЯЕМ СЛОТ НА ЭТО ЖЕ ВРЕМЯ
        q_slot = select(LessonSlot).where(LessonSlot.datetime_start == data["dt"])
        matching_slots = (await session.execute(q_slot)).scalars().all()
        for slot in matching_slots:
            await session.delete(slot)
            
        await session.commit()
        
    try: 
        await bot.send_message(TEACHER_ID, f"🆕 Добавлено занятие!\nУченик: {data['sname']}\nДата: {data['dt'].strftime('%d.%m.%Y %H:%M')}")
    except Exception: 
        pass
        
    await message.answer(f"✅ Добавлено!\n{data['sname']}\n{data['dt'].strftime('%d.%m.%Y %H:%M')}", reply_markup=teacher_menu_with_finance())
    await state.clear()

# ---------- СПИСКИ / СТАТИСТИКА / ПОИСК ----------

@dp.callback_query(lambda c: c.data == "menu:list")
async def cb_list(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session:
        lessons = (await session.execute(select(Lesson).order_by(Lesson.datetime_start))).scalars().all()
        s_map = {s.id: (s.custom_name or s.full_name) for s in (await session.execute(select(Student))).scalars().all()}
    if not lessons: return await callback.message.edit_text("Нет занятий.", reply_markup=back_to_main())
    lines = []
    for t, grp in [("📅 Предстоящие:", [l for l in lessons if l.datetime_start >= now_msk()]), ("\n✓ Прошедшие:", [l for l in lessons if l.datetime_start < now_msk()][-10:])]:
        if grp:
            lines.append(t)
            for les in grp: lines.append(f"• {les.datetime_start.strftime('%d.%m %H:%M')} — {s_map.get(les.student_id, '?')}")
    await callback.message.edit_text("\n".join(lines), reply_markup=back_to_main())

@dp.callback_query(lambda c: c.data == "menu:stats")
async def cb_stats(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session:
        st_cnt = len((await session.execute(select(Student))).scalars().all())
        ls_cnt = len((await session.execute(select(Lesson))).scalars().all())
    now = now_msk()
    done = len([l for l in (await session.execute(select(Lesson))).scalars().all() if l.datetime_start < now])
    await callback.message.edit_text(f"📊 Статистика:\nУчеников: {st_cnt}\nЗанятий: {ls_cnt}\nПроведено: {done}\nПредстоит: {ls_cnt - done}", reply_markup=back_to_main())

@dp.callback_query(lambda c: c.data == "menu:students")
async def cb_students(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session: students = (await session.execute(select(Student).where(Student.tg_id != TEACHER_ID))).scalars().all()
    if not students: return await callback.message.edit_text("Нет.", reply_markup=back_to_main())
    await callback.message.edit_text("👥 Ученики:\n" + "\n".join([f"{i}. {s.custom_name or s.full_name} @{s.username or '—'}" for i, s in enumerate(students, 1)]), reply_markup=back_to_main())

@dp.callback_query(lambda c: c.data == "menu:find")
async def cb_find(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    await callback.message.edit_text("🔍 Поиск:", reply_markup=back_to_main()); await state.set_state(FindStudent.query)

@dp.message(FindStudent.query)
async def find_query(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id): return
    low = message.text.strip().lower().lstrip("@")
    async with async_session() as session: all_s = (await session.execute(select(Student))).scalars().all()
    found = [s for s in all_s if s.tg_id != TEACHER_ID and (
        low in (s.full_name or "").lower()
        or low in (s.custom_name or "").lower()
        or low == (s.username or "").lower()
        or low == str(s.tg_id)
    )]
    if not found:
        await message.answer("❌ Нет.", reply_markup=back_to_main()); await state.clear(); return
    s = found[0]
    await message.answer(f"👤 {s.custom_name or s.full_name}\n@{s.username or '—'}", reply_markup=card_keyboard(s.id)); await state.clear()

@dp.callback_query(lambda c: c.data.startswith("act:add:"))
async def cb_card_add(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    sid = int(callback.data.split(":")[2])
    async with async_session() as session: student = await session.get(Student, sid)
    await state.update_data(sid=student.id, sname=(student.custom_name or student.full_name))
    await state.set_state(AddLesson.dt)
    await callback.message.edit_text("Введи дату:\nДД.ММ.ГГГГ ЧЧ:ММ")

@dp.callback_query(lambda c: c.data.startswith("act:pay:"))
async def cb_card_pay(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session: student = await session.get(Student, int(callback.data.split(":")[2]))
    if not student: return
    try: await bot.send_message(student.tg_id, text_pay_after_button(), reply_markup=paid_button_keyboard())
    except Exception as e: return await callback.message.answer(f"Ошибка: {e}")
    await callback.message.edit_text("✅ Отправлено.", reply_markup=back_to_main())

# ---------- ИМЯ УЧЕНИКА ----------

@dp.callback_query(lambda c: c.data.startswith("stdel:ask:"))
async def cb_stdel_ask(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    await callback.message.edit_text("Удалить ученика?", reply_markup=confirm_delete_student_keyboard(int(callback.data.split(":")[2])))

@dp.callback_query(lambda c: c.data.startswith("stdel:setname:"))
async def cb_setname_ask(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    sid = int(callback.data.split(":")[2])
    await state.update_data(sid=sid)
    await callback.message.edit_text("Напиши имя, которое я буду показывать тебе вместо телеграм-ника:\n(например: «Мария Рим»)")
    await state.set_state(SetCustomName.waiting_name)

@dp.message(SetCustomName.waiting_name)
async def save_custom_name(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id): return
    data = await state.get_data()
    sid = data.get("sid"); new_name = message.text.strip()
    async with async_session() as session:
        student = await session.get(Student, sid)
        if student:
            student.custom_name = new_name
            await session.commit()
    await message.answer(f"✅ Готово! Теперь ученик: <b>{new_name}</b>", reply_markup=teacher_menu_with_finance(), parse_mode="HTML")
    await state.clear()

@dp.callback_query(lambda c: c.data.startswith("stdel:"))
async def cb_stdel_confirm(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    sid = int(callback.data.split(":")[1])
    async with async_session() as session:
        for l in (await session.execute(select(Lesson).where(Lesson.student_id == sid))).scalars().all(): await session.delete(l)
        student = await session.get(Student, sid)
        if student: await session.delete(student)
        await session.commit()
    await callback.message.edit_text("✅ Удалён.", reply_markup=back_to_main())

# ---------- УДАЛЕНИЕ ЗАНЯТИЙ ----------

@dp.callback_query(lambda c: c.data == "menu:delete")
async def cb_delete(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session: lessons = (await session.execute(select(Lesson).where(Lesson.datetime_start >= now_msk()).order_by(Lesson.datetime_start))).scalars().all()
    if not lessons: return await callback.message.edit_text("Нет предстоящих.", reply_markup=back_to_main())
    await callback.message.edit_text("🗑 Удалить:", reply_markup=lessons_action_keyboard(lessons, "del"))

@dp.callback_query(lambda c: c.data.startswith("del:"))
async def cb_del_choose(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session: lesson = await session.get(Lesson, int(callback.data.split(":")[1]))
    if lesson: await callback.message.edit_text(f"Удалить?\n{lesson.datetime_start.strftime('%d.%m.%Y %H:%M')}\n{lesson.title}", reply_markup=confirm_delete_keyboard(lesson.id))

@dp.callback_query(lambda c: c.data.startswith("confirm_del:"))
async def cb_del_confirm(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session:
        lesson = await session.get(Lesson, int(callback.data.split(":")[1]))
        if lesson: await session.delete(lesson); await session.commit()
    await callback.message.edit_text("✅ Удалено.", reply_markup=back_to_main())

# ---------- ПЕРЕНОСЫ (ПРЕПОД И УЧЕНИК) ----------

@dp.callback_query(lambda c: c.data == "menu:reschedule")
async def cb_reschedule(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session: lessons = (await session.execute(select(Lesson).where(Lesson.datetime_start >= now_msk()).order_by(Lesson.datetime_start))).scalars().all()
    if not lessons: return await callback.message.edit_text("Нет предстоящих.", reply_markup=back_to_main())
    await callback.message.edit_text("🔄 Перенести:", reply_markup=lessons_action_keyboard(lessons, "resch"))

@dp.callback_query(lambda c: c.data.startswith("resch:"))
async def cb_resch_choose(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    await state.update_data(lid=int(callback.data.split(":")[1]))
    await callback.message.edit_text("Введи новую дату:\nДД.ММ.ГГГГ ЧЧ:ММ"); await state.set_state(RescheduleFlow.dt)

# ВОТ ТУТ ДОБАВЛЕНО УДАЛЕНИЕ СЛОТА ПРИ ПЕРЕНОСЕ ПРЕПОДОМ
@dp.message(RescheduleFlow.dt)
async def resch_apply(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id): return
    try: new_dt = datetime.strptime(message.text.strip(), "%d.%m.%Y %H:%M")
    except ValueError: return await message.answer("Формат: 15.10.2026 18:30")
    
    async with async_session() as session:
        lesson = await session.get(Lesson, (await state.get_data()).get("lid"))
        if lesson:
            lesson.datetime_start = new_dt
            lesson.is_done = False
            
            # ИЩЕМ И УДАЛЯЕМ СЛОТ, НА КОТОРЫЙ ПЕРЕНОСИМ
            q_slot = select(LessonSlot).where(LessonSlot.datetime_start == new_dt)
            matching_slots = (await session.execute(q_slot)).scalars().all()
            for slot in matching_slots:
                await session.delete(slot)
                
            await session.commit()
            
            student = await session.get(Student, lesson.student_id)
            if student:
                try: await bot.send_message(student.tg_id, f"🔄 Занятие перенесено!\nНовое время: {new_dt.strftime('%d.%m %H:%M')}")
                except Exception: pass
                
    await message.answer("✅ Перенесено!", reply_markup=teacher_menu_with_finance())
    await state.clear()

@dp.callback_query(lambda c: c.data == "transfer:click")
async def cb_transfer_click(callback: CallbackQuery):
    await callback.answer()
    await cb_transfer_ask_slot(callback)

@dp.callback_query(lambda c: c.data == "transfer:ask_slot")
async def cb_transfer_ask_slot(callback: CallbackQuery):
    async with async_session() as session:
        st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
        
    if not slots: 
        return await callback.message.edit_text("Свободных слотов нет. Напиши преподавателю.", reply_markup=back_to_main())
        
    offset = getattr(st, 'timezone_offset', 0) or 0
    now = now_msk() + timedelta(hours=offset)
    free_days = set()
    for s in slots:
        local_dt = s.datetime_start + timedelta(hours=offset)
        free_days.add(local_dt.day)
        
    await callback.message.edit_text("📅 Выбери день для переноса:", reply_markup=calendar_keyboard(now.year, now.month, set(), free_days, prefix="trans_cal"))

@dp.callback_query(lambda c: c.data.startswith("trans_cal:init:"))
async def cb_trans_cal_init(callback: CallbackQuery):
    await callback.answer()
    y, m = int(callback.data.split(":")[2]), int(callback.data.split(":")[3])
    async with async_session() as session:
        st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
        
    offset = getattr(st, 'timezone_offset', 0) or 0
    free_days = set()
    for s in slots:
        local_dt = s.datetime_start + timedelta(hours=offset)
        if local_dt.month == m and local_dt.year == y:
            free_days.add(local_dt.day)
            
    await callback.message.edit_text("📅 Выбери день:", reply_markup=calendar_keyboard(y, m, set(), free_days, prefix="trans_cal"))

@dp.callback_query(lambda c: c.data.startswith("trans_cal:day:"))
async def cb_trans_cal_day(callback: CallbackQuery):
    await callback.answer()
    y, m, d = map(int, callback.data.split(":")[2].split("-"))
    async with async_session() as session:
        st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        slots = (await session.execute(select(LessonSlot).where(LessonSlot.is_booked == False))).scalars().all()
        
    offset = getattr(st, 'timezone_offset', 0) or 0
    b = []
    for s in slots:
        local_dt = s.datetime_start + timedelta(hours=offset)
        if local_dt.year == y and local_dt.month == m and local_dt.day == d:
            b.append([InlineKeyboardButton(text=local_dt.strftime("%H:%M"), callback_data=f"trans_cal:pick:{s.id}")])
            
    if not b: 
        return await callback.message.edit_text("На этот день нет свободных слотов.", reply_markup=back_to_main())
        
    b.append([InlineKeyboardButton(text="Назад", callback_data="transfer:ask_slot")])
    await callback.message.edit_text("Выбери время:", reply_markup=InlineKeyboardMarkup(inline_keyboard=b))

@dp.callback_query(lambda c: c.data.startswith("trans_cal:pick:"))
async def cb_trans_cal_pick(callback: CallbackQuery):
    await callback.answer()
    slot_id = int(callback.data.split(":")[2])
    async with async_session() as session:
        slot = await session.get(LessonSlot, slot_id)
        student = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
        if not student or not slot: return
        lesson = (await session.execute(select(Lesson).where(Lesson.student_id == student.id, Lesson.datetime_start >= now_msk()).order_by(Lesson.datetime_start))).scalars().first()
        if not lesson: return await callback.message.edit_text("У тебя нет предстоящих занятий для переноса.", reply_markup=back_to_main())
        
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"transfer:approve:{lesson.id}:{slot.id}"), InlineKeyboardButton(text="❌ Отклонить", callback_data=f"transfer:decline:{slot.id}:{student.tg_id}")]])
        
        offset = getattr(student, 'timezone_offset', 0) or 0
        local_slot_time = slot.datetime_start + timedelta(hours=offset)
        
        await bot.send_message(
            TEACHER_ID, 
            f"🔄 Запрос на перенос\n"
            f"Ученик: {student.custom_name or student.full_name}\n"
            f"Текущее (МСК): {lesson.datetime_start.strftime('%d.%m %H:%M')}\n"
            f"Хочет (по МСК): {slot.datetime_start.strftime('%d.%m %H:%M')}\n"
            f"(У ученика это: {local_slot_time.strftime('%d.%m %H:%M')})", 
            reply_markup=kb
        )
        slot.is_booked = True
        await session.commit()
    await callback.message.edit_text("✅ Запрос отправлен преподавателю! Жди подтверждения.", reply_markup=back_to_main())

@dp.callback_query(lambda c: c.data.startswith("transfer:approve:"))
async def cb_transfer_approve(callback: CallbackQuery):
    await callback.answer("Подтверждено")
    if not is_teacher(callback.from_user.id): return
    _, _, lid, sid = callback.data.split(":")
    async with async_session() as session:
        lesson, slot = await session.get(Lesson, int(lid)), await session.get(LessonSlot, int(sid))
        if lesson and slot:
            lesson.datetime_start = slot.datetime_start
            await session.delete(slot)
            await session.commit()
            await callback.message.edit_text("✅ Перенесено.")
            student = (await session.execute(select(Student).where(Student.id == lesson.student_id))).scalar_one_or_none()
            if student: 
                await bot.send_message(student.tg_id, f"✅ Преподаватель подтвердил перенос!\nНовое время: {lesson.datetime_start.strftime('%d.%m %H:%M')}")

@dp.callback_query(lambda c: c.data.startswith("transfer:decline:"))
async def cb_transfer_decline(callback: CallbackQuery):
    await callback.answer("Отклонено")
    if not is_teacher(callback.from_user.id): return
    parts = callback.data.split(":")
    slot_id = int(parts[2]); student_tg_id = int(parts[3]) if len(parts) > 3 else None
    async with async_session() as session:
        slot = await session.get(LessonSlot, slot_id)
        if slot: slot.is_booked = False; await session.commit()
    await callback.message.edit_text("❌ Вы отклонили перенос.")
    if student_tg_id:
        try: await bot.send_message(student_tg_id, "❌ Преподаватель не может согласовать это время. Скоро свяжусь с вами.")
        except Exception: pass

# ---------- ПОДТВЕРЖДЕНИЕ ЗАНЯТИЯ ----------

@dp.callback_query(lambda c: c.data.startswith("lesson_confirm:"))
async def cb_lesson_confirmation(callback: CallbackQuery):
    await callback.answer()
    try:
        _, answer, lesson_id_raw = callback.data.split(":")
        lesson_id = int(lesson_id_raw)
    except (ValueError, TypeError):
        return
    if answer not in ("yes", "no"):
        return
    async with async_session() as session:
        student = (await session.execute(
            select(Student).where(Student.tg_id == callback.from_user.id)
        )).scalar_one_or_none()
        if not student:
            return
        confirmation = (await session.execute(
            select(LessonConfirmation).where(
                LessonConfirmation.lesson_id == lesson_id,
                LessonConfirmation.student_id == student.id
            )
        )).scalar_one_or_none()
        if not confirmation:
            return await callback.message.edit_text("Запрос подтверждения не найден или уже недоступен.")
        if confirmation.status != "pending":
            return await callback.message.edit_text("Ты уже ответил(а) на этот запрос.")
        lesson = await session.get(Lesson, lesson_id)
        if not lesson:
            return await callback.message.edit_text("Занятие не найдено.")
        confirmation.status = answer
        confirmation.answered_at = now_msk()
        student_name = student.custom_name or student.full_name
        lesson_time = lesson.datetime_start.strftime("%d.%m.%Y %H:%M")
        await session.commit()
    if answer == "yes":
        await callback.message.edit_text("✅ Спасибо! Отметил, что ты будешь на занятии.")
        teacher_text = f"✅ Ученик подтвердил занятие\n👤 {student_name}\n📅 {lesson_time}"
    else:
        await callback.message.edit_text("❌ Ответ принят. Преподаватель уведомлён.")
        teacher_text = f"❌ Ученик не сможет присутствовать\n👤 {student_name}\n📅 {lesson_time}\nЗанятие автоматически не отменяется."
    try:
        await bot.send_message(TEACHER_ID, teacher_text)
    except Exception:
        pass

# ---------- ФИНАНСЫ И ОПЛАТЫ ----------

def finance_menu_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить оплату", callback_data="finance:add")],
        [InlineKeyboardButton(text="📋 История оплат", callback_data="finance:history")],
        [InlineKeyboardButton(text="📊 Статистика доходов", callback_data="finance:stats")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")]
    ])

def finance_students_keyboard(students):
    rows = [
        [InlineKeyboardButton(
            text=(st.custom_name or st.full_name)[:32],
            callback_data=f"finance:student:{st.id}"
        )]
        for st in students
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="finance:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def finance_stats_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Сегодня", callback_data="finance:stats:day"),
         InlineKeyboardButton(text="Неделя", callback_data="finance:stats:week")],
        [InlineKeyboardButton(text="Месяц", callback_data="finance:stats:month"),
         InlineKeyboardButton(text="Всё время", callback_data="finance:stats:all")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="finance:menu")]
    ])

@dp.callback_query(lambda c: c.data == "finance:menu")
async def cb_finance_menu(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id):
        return
    await callback.message.edit_text("💰 <b>Финансы и оплаты</b>", reply_markup=finance_menu_keyboard(), parse_mode="HTML")

@dp.callback_query(lambda c: c.data == "finance:add")
async def cb_finance_add(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id):
        return
    async with async_session() as session:
        students = (await session.execute(
            select(Student).where(Student.tg_id != TEACHER_ID).order_by(Student.full_name)
        )).scalars().all()
    if not students:
        return await callback.message.edit_text("Пока нет учеников.", reply_markup=back_to_main("finance:menu"))
    await callback.message.edit_text("👤 Выбери ученика:", reply_markup=finance_students_keyboard(students))

@dp.callback_query(lambda c: c.data.startswith("finance:student:"))
async def cb_finance_student(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id):
        return
    sid = int(callback.data.rsplit(":", 1)[1])
    async with async_session() as session:
        student = await session.get(Student, sid)
        if not student or student.tg_id == TEACHER_ID:
            return await callback.message.edit_text("Ученик не найден.", reply_markup=back_to_main("finance:add"))
        student_name = student.custom_name or student.full_name
    await state.update_data(finance_student_id=sid)
    await state.set_state(FinancePayment.waiting_amount)
    await callback.message.edit_text(
        f"Ученик: <b>{student_name}</b>\nВведи сумму оплаты в рублях, только число:",
        parse_mode="HTML",
        reply_markup=back_from_paid_keyboard()
    )

@dp.message(FinancePayment.waiting_amount)
async def cb_finance_amount(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id):
        return
    raw = (message.text or "").replace(" ", "").replace(",", ".")
    try:
        amount_float = float(raw)
        amount = int(amount_float)
        if amount <= 0 or amount_float != amount:
            raise ValueError
    except ValueError:
        return await message.answer("Введи положительную сумму целым числом, например 4000.")
    await state.update_data(finance_amount=amount)
    await state.set_state(FinancePayment.waiting_lessons)
    await message.answer("Сколько занятий оплачено? Введи количество целым числом:")

@dp.message(FinancePayment.waiting_lessons)
async def cb_finance_lessons(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id):
        return
    try:
        lessons_count = int((message.text or "").strip())
        if lessons_count <= 0:
            raise ValueError
    except ValueError:
        return await message.answer("Введи количество занятий — положительное целое число.")
    data = await state.get_data()
    sid = data.get("finance_student_id")
    amount = data.get("finance_amount")
    async with async_session() as session:
        student = await session.get(Student, sid) if sid else None
        if not student:
            await state.clear()
            return await message.answer("Ученик не найден. Начни добавление оплаты заново.")
        student.paid_lessons = (student.paid_lessons or 0) + lessons_count
        student.last_payment_reminder = None
        session.add(Payment(
            student_id=student.id,
            amount=amount,
            lessons_count=lessons_count,
            created_at=now_msk()
        ))
        student_name = student.custom_name or student.full_name
        new_balance = student.paid_lessons
        await session.commit()
    await state.clear()
    await message.answer(
        f"✅ <b>Оплата добавлена</b>\n\n"
        f"Ученик: {student_name}\n"
        f"Сумма: {amount:,} ₽\n".replace(",", " ") +
        f"Занятий оплачено: {lessons_count}\n"
        f"Остаток на балансе: {new_balance}",
        reply_markup=finance_menu_keyboard(),
        parse_mode="HTML"
    )

@dp.callback_query(lambda c: c.data == "finance:history")
async def cb_finance_history(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id):
        return
    async with async_session() as session:
        rows = (await session.execute(
            select(Payment, Student)
            .join(Student, Payment.student_id == Student.id)
            .order_by(Payment.created_at.desc())
            .limit(25)
        )).all()
    if not rows:
        return await callback.message.edit_text(
            "История оплат пока пуста. Старые оплаты автоматически не добавляются.",
            reply_markup=back_to_main("finance:menu")
        )
    text = "📋 <b>Последние оплаты</b>\n\n"
    for payment, student in rows:
        name = student.custom_name or student.full_name
        text += (
            f"👤 {name}\n"
            f"💰 {payment.amount:,} ₽".replace(",", " ") +
            f" · {payment.lessons_count} зан.\n"
            f"📅 {payment.created_at.strftime('%d.%m.%Y %H:%M')}\n\n"
        )
    await callback.message.edit_text(text, reply_markup=back_to_main("finance:menu"), parse_mode="HTML")

@dp.callback_query(lambda c: c.data == "finance:stats")
async def cb_finance_stats(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id):
        return
    await callback.message.edit_text("📊 За какой период показать статистику?", reply_markup=finance_stats_keyboard())

@dp.callback_query(lambda c: c.data.startswith("finance:stats:"))
async def cb_finance_stats_period(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id):
        return
    period = callback.data.rsplit(":", 1)[1]
    now = now_msk()
    if period == "day":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        label = "сегодня"
    elif period == "week":
        start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        label = "с начала недели"
    elif period == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        label = "с начала месяца"
    else:
        start = None
        label = "за всё время"
    async with async_session() as session:
        query = select(
            func.coalesce(func.sum(Payment.amount), 0),
            func.count(Payment.id),
            func.coalesce(func.sum(Payment.lessons_count), 0)
        )
        if start is not None:
            query = query.where(Payment.created_at >= start)
        total, payments_count, lessons_count = (await session.execute(query)).one()
    await callback.message.edit_text(
        f"📊 <b>Доходы {label}</b>\n\n"
        f"💰 Получено: <b>{int(total):,} ₽</b>\n".replace(",", " ") +
        f"🧾 Количество оплат: <b>{payments_count}</b>\n"
        f"🎟 Продано занятий: <b>{int(lessons_count)}</b>",
        reply_markup=finance_stats_keyboard(),
        parse_mode="HTML"
    )

# ---------- ОПЛАТА ----------

@dp.callback_query(lambda c: c.data == "menu:pay")
async def cb_pay(callback: CallbackQuery):
    await callback.answer()
    if is_teacher(callback.from_user.id): await callback.message.edit_text("💰 Оплата", reply_markup=pay_menu())

@dp.callback_query(lambda c: c.data in ["pay:after", "pay:end"])
async def cb_pay_choose(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    mode = callback.data.split(":")[1]
    async with async_session() as session: 
        students = (await session.execute(select(Student).where(Student.tg_id != TEACHER_ID))).scalars().all()
    
    if not students: 
        return await callback.message.edit_text("Нет учеников.", reply_markup=back_to_main("menu:pay"))
        
    await callback.message.edit_text(
        "👥 <b>Кому отправить реквизиты?</b>",
        reply_markup=select_student_kb(students, f"pay_{mode}"),
        parse_mode="HTML"
    )

@dp.callback_query(lambda c: c.data.startswith("sel_stud:pay_"))
async def cb_select_student_pay(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    parts = callback.data.split(":")
    mode = parts[1].replace("pay_", "") # "after" или "end"
    sid = int(parts[2])
    
    async with async_session() as session:
        student = await session.get(Student, sid)
    if not student: return
    
    if mode == "after":
        text = text_pay_after_button()
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Перейти к оплате", callback_data="pay:single:req")], [InlineKeyboardButton(text="📚 Посмотреть тарифы", callback_data="pay:show_tariffs:single")]])
    else:
        text = text_pay_end_button()
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📚 Выбрать абонемент", callback_data="pay:show_tariffs:sub")]])
        
    try: 
        await bot.send_message(student.tg_id, text, reply_markup=kb)
        await callback.message.edit_text(f"✅ Отправлено: <b>{student.custom_name or student.full_name}</b>", reply_markup=back_to_main("menu:pay"), parse_mode="HTML")
    except Exception as e: 
        await callback.message.edit_text(f"Ошибка отправки: {e}", reply_markup=back_to_main("menu:pay"))

@dp.callback_query(lambda c: c.data.startswith("pay:show_tariffs"))
async def cb_pay_show_tariffs(callback: CallbackQuery):
    await callback.answer()
    context = callback.data.split(":")[2] if len(callback.data.split(":")) > 2 else "single"
    text = text_tariffs()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="30м, 1р — 2000₽", callback_data=f"tar:30_1:{context}")],
        [InlineKeyboardButton(text="30м, 2р — 4000₽", callback_data=f"tar:30_2:{context}")],
        [InlineKeyboardButton(text="60м, 1р — 4500₽", callback_data=f"tar:60_1:{context}")],
        [InlineKeyboardButton(text="60м, 2р — 9000₽", callback_data=f"tar:60_2:{context}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"pay:back:{context}")]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(lambda c: c.data.startswith("pay:back:"))
async def cb_pay_back(callback: CallbackQuery):
    await callback.answer()
    context = callback.data.split(":")[2]
    if context == "single":
        text = text_pay_after_button()
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Перейти к оплате", callback_data="pay:single:req")], [InlineKeyboardButton(text="📚 Посмотреть тарифы", callback_data="pay:show_tariffs:single")]])
    else:
        text = text_pay_end_button()
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📚 Выбрать абонемент", callback_data="pay:show_tariffs:sub")]])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(lambda c: c.data.startswith("tar:"))
async def cb_tariff_chosen(callback: CallbackQuery):
    await callback.answer()
    parts = callback.data.split(":")
    context = parts[2] if len(parts) > 2 else "single"
    price = {"30_1": "2000 ₽", "30_2": "4000 ₽", "60_1": "4000 ₽", "60_2": "9000 ₽"}.get(parts[1], "Уточняйте")
    text = f"Вы выбрали: <b>{price}</b>\n\n<b>Реквизиты:</b>\nOzon Банк: <code>+7 938 550-19-00</code>\n\nВ комментарии укажите: «Оплата услуг»\n\nОтправьте скриншот."
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📸 Отправить скриншот", callback_data="paid:send_screenshot")], [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"pay:show_tariffs:{context}")]])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(lambda c: c.data == "pay:single:req")
async def cb_pay_single_req(callback: CallbackQuery):
    await callback.answer()
    text = text_pay_after()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📸 Отправить скриншот", callback_data="paid:send_screenshot")], [InlineKeyboardButton(text="⬅️ Назад", callback_data="pay:back:single")]])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(lambda c: c.data == "paid:send_screenshot")
async def cb_paid_screenshot(callback: CallbackQuery, state: FSMContext):
    await callback.answer(); await callback.message.edit_text("Отправьте скриншот:", reply_markup=back_from_paid_keyboard()); await state.set_state(PaymentProof.waiting_photo)

@dp.callback_query(lambda c: c.data == "paid:back")
async def cb_paid_back(callback: CallbackQuery, state: FSMContext):
    await callback.answer(); await callback.message.edit_text("Ок, отменено.", reply_markup=back_to_main()); await state.clear()

@dp.message(PaymentProof.waiting_photo)
async def receive_photo(message: types.Message, state: FSMContext):
    if not message.photo: return await message.answer("Нужно фото.")
    try: await bot.send_photo(TEACHER_ID, message.photo[-1].file_id, caption=f"💳 Оплата от {message.from_user.full_name}")
    except Exception: pass
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Я оплатил(а)", callback_data="paid:click")]])
    await message.answer("✅ Скриншот отправлен! Теперь нажмите кнопку ниже.", reply_markup=kb); await state.clear()

@dp.callback_query(lambda c: c.data == "paid:click")
async def cb_paid_click(callback: CallbackQuery):
    await callback.answer("ОК", show_alert=True)
    await bot.send_message(TEACHER_ID, f"💰 {callback.from_user.full_name} нажал 'Оплатил'!")
    await callback.message.edit_text("✅ Преподаватель уведомлен!", reply_markup=back_to_main())

@dp.callback_query(lambda c: c.data == "sp:open")
async def cb_sp_open(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    async with async_session() as session: students = (await session.execute(select(Student).where(Student.tg_id != TEACHER_ID))).scalars().all()
    if not students: return await callback.message.edit_text("Нет учеников.", reply_markup=back_to_main())
    await callback.message.edit_text("💰 Отметить оплату:", reply_markup=set_paid_students_keyboard(students))

@dp.callback_query(lambda c: c.data.startswith("sp:"))
async def cb_set_paid(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    if callback.data == "sp:open": return await cb_sp_open(callback)
    async with async_session() as session: student = await session.get(Student, int(callback.data.split(":")[1]))
    if student: await callback.message.edit_text(f"💰 {student.custom_name or student.full_name}\nОплачено: {student.paid_lessons or 0}", reply_markup=set_paid_amounts_keyboard(student.id, student.paid_lessons or 0))

@dp.callback_query(lambda c: c.data.startswith("spa:"))
async def cb_set_paid_amount(callback: CallbackQuery):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    _, sid, amount = callback.data.split(":")
    async with async_session() as session:
        student = await session.get(Student, int(sid))
        if student:
            student.paid_lessons = max(0, int(amount)); student.last_payment_reminder = None; await session.commit()
            await callback.message.edit_text(f"💰 {student.custom_name or student.full_name}\nОплачено: {student.paid_lessons}", reply_markup=set_paid_amounts_keyboard(student.id, student.paid_lessons))

# ==========================================
# ---------- РАССЫЛКА ----------
# ==========================================

@dp.callback_query(lambda c: c.data == "menu:broadcast")
async def cb_broadcast_menu(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if not is_teacher(callback.from_user.id): return
    
    async with async_session() as session:
        students = (await session.execute(select(Student).where(Student.tg_id != TEACHER_ID))).scalars().all()
        
    if not students:
        return await callback.message.edit_text("Нет учеников для рассылки.", reply_markup=back_to_main())
        
    await state.update_data(selected_ids=[])
    await callback.message.edit_text(
        "👥 <b>Выбери учеников для рассылки:</b>\n"
        "Нажимай на имена, чтобы отметить их галочкой ✅",
        reply_markup=broadcast_students_kb(students, []),
        parse_mode="HTML"
    )
    await state.set_state(BroadcastFlow.choosing_students)

@dp.callback_query(lambda c: c.data.startswith("bc:"), BroadcastFlow.choosing_students)
async def cb_broadcast_toggle(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    action = callback.data.split(":")[1]
    
    async with async_session() as session:
        students = (await session.execute(select(Student).where(Student.tg_id != TEACHER_ID))).scalars().all()
        
    data = await state.get_data()
    selected_ids = data.get("selected_ids", [])
    
    if action == "toggle":
        sid = int(callback.data.split(":")[2])
        if sid in selected_ids: selected_ids.remove(sid)
        else: selected_ids.append(sid)
    elif action == "all":
        selected_ids = [s.id for s in students]
    elif action == "none":
        selected_ids = []
    elif action == "next":
        if not selected_ids:
            return await callback.answer("Ты не выбрал ни одного ученика!", show_alert=True)
        
        await state.update_data(selected_ids=selected_ids)
        await callback.message.edit_text(
            f"✍️ Выбрано учеников: <b>{len(selected_ids)}</b>.\n\n"
            f"Напиши текст сообщения, которое им нужно отправить (можно прикрепить фото):",
            parse_mode="HTML"
        )
        await state.set_state(BroadcastFlow.waiting_text)
        return
        
    await state.update_data(selected_ids=selected_ids)
    await callback.message.edit_reply_markup(reply_markup=broadcast_students_kb(students, selected_ids))

@dp.message(BroadcastFlow.waiting_text)
async def send_broadcast(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id): return
    
    data = await state.get_data()
    selected_ids = data.get("selected_ids", [])
    
    if not selected_ids:
        await state.clear()
        return await message.answer("Ошибка: список выбранных пуст.", reply_markup=teacher_menu_with_finance())
        
    async with async_session() as session:
        students = (await session.execute(select(Student).where(Student.id.in_(selected_ids)))).scalars().all()
        
    success = 0
    fail = 0
    
    for st in students:
        try:
            if message.photo:
                await bot.send_photo(st.tg_id, message.photo[-1].file_id, caption=message.html_text, parse_mode="HTML")
            else:
                await bot.send_message(st.tg_id, message.html_text, parse_mode="HTML")
            success += 1
        except Exception as e:
            logging.error(f"Ошибка отправки рассылки {st.tg_id}: {e}")
            fail += 1
            
    await state.clear()
    await message.answer(
        f"✅ <b>Рассылка завершена!</b>\n\n"
        f"Доставлено: {success}\n"
        f"Заблокировали бота: {fail}",
        reply_markup=teacher_menu_with_finance(),
        parse_mode="HTML"
    )

# ==========================================
# ---------- ИГРА ----------
# ==========================================

async def send_game_admin_menu(message_or_cb, edit=True):
    async with async_session() as session:
        colls = (await session.execute(select(GameCollection))).scalars().all()
    text = "🎮 <b>Блоки слов для игры</b>\n\nВыбери блок для редактирования или создай новый:"
    kb = game_admin_menu(colls)
    if edit:
        await message_or_cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    else:
        await message_or_cb.answer(text, reply_markup=kb, parse_mode="HTML")

@dp.callback_query(lambda c: c.data == "game:admin_menu")
async def cb_game_admin_menu(callback: CallbackQuery):
    if not is_teacher(callback.from_user.id): return
    await callback.answer()
    await send_game_admin_menu(callback, edit=True)

@dp.callback_query(lambda c: c.data == "gcol:create")
async def cb_gcol_create(callback: CallbackQuery, state: FSMContext):
    if not is_teacher(callback.from_user.id): return
    await callback.answer()
    await callback.message.edit_text("Введи название нового блока (например: «Глаголы», «Еда», «Цифры»):")
    await state.set_state(GameAdmin.waiting_collection_name)

@dp.message(GameAdmin.waiting_collection_name)
async def save_gcol_name(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id): return
    name = message.text.strip()
    async with async_session() as session:
        session.add(GameCollection(name=name))
        await session.commit()
    await state.clear()
    await send_game_admin_menu(message, edit=False)

@dp.callback_query(lambda c: c.data.startswith("gcol:view_admin:"))
async def cb_gcol_view_admin(callback: CallbackQuery):
    if not is_teacher(callback.from_user.id): return
    await callback.answer()
    cid = int(callback.data.split(":")[2])
    async with async_session() as session:
        coll = await session.get(GameCollection, cid)
    if not coll: return
    await callback.message.edit_text(
        f"📚 <b>Блок: {coll.name}</b>\n\nЗдесь ты можешь добавлять слова или удалять их.",
        reply_markup=game_col_admin_menu(cid),
        parse_mode="HTML"
    )

@dp.callback_query(lambda c: c.data.startswith("gcol:add_words:"))
async def cb_gcol_add_words(callback: CallbackQuery, state: FSMContext):
    if not is_teacher(callback.from_user.id): return
    await callback.answer()
    cid = int(callback.data.split(":")[2])
    await state.update_data(gcol_id=cid)
    await callback.message.edit_text(
        "Отправь мне слова в формате:\n"
        "<code>Итальянское слово - Русский перевод</code>\n\n"
        "Каждое слово с новой строки!",
        parse_mode="HTML",
        reply_markup=back_to_main(f"gcol:view_admin:{cid}")
    )
    await state.set_state(GameAdmin.waiting_words)

@dp.message(GameAdmin.waiting_words)
async def save_gcol_words(message: types.Message, state: FSMContext):
    if not is_teacher(message.from_user.id): return
    data = await state.get_data()
    cid = data.get("gcol_id")
    if not cid: return
    
    lines = message.text.strip().split("\n")
    added = 0
    async with async_session() as session:
        for line in lines:
            if "-" in line:
                parts = line.split("-", 1)
                it = parts[0].strip()
                ru = parts[1].strip()
                if it and ru:
                    session.add(GameWord(collection_id=cid, italian=it, russian=ru))
                    added += 1
        await session.commit()
    
    await state.clear()
    await message.answer(f"✅ Успешно добавлено слов: {added}", reply_markup=game_col_admin_menu(cid))

@dp.callback_query(lambda c: c.data.startswith("gcol:list_words:"))
async def cb_gcol_list_words(callback: CallbackQuery):
    if not is_teacher(callback.from_user.id): return
    await callback.answer()
    cid = int(callback.data.split(":")[2])
    async with async_session() as session:
        words = (await session.execute(select(GameWord).where(GameWord.collection_id == cid).order_by(GameWord.id.desc()))).scalars().all()
    if not words:
        return await callback.answer("В этом блоке пока нет слов!", show_alert=True)
    await callback.message.edit_text(f"📋 <b>Слова в блоке ({len(words)} шт.)</b>\n\nНажми на ❌, чтобы удалить слово:", reply_markup=game_words_list_kb(words, cid), parse_mode="HTML")

@dp.callback_query(lambda c: c.data.startswith("gcol:del_word:"))
async def cb_gcol_del_word(callback: CallbackQuery):
    if not is_teacher(callback.from_user.id): return
    parts = callback.data.split(":")
    wid = int(parts[2]); cid = int(parts[3])
    async with async_session() as session:
        word = await session.get(GameWord, wid)
        if word: await session.delete(word); await session.commit()
    callback.data = f"gcol:list_words:{cid}"
    await cb_gcol_list_words(callback)

@dp.callback_query(lambda c: c.data.startswith("gcol:del_ask:"))
async def cb_gcol_del_ask(callback: CallbackQuery):
    if not is_teacher(callback.from_user.id): return
    await callback.answer()
    cid = int(callback.data.split(":")[2])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"gcol:del:{cid}")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data=f"gcol:view_admin:{cid}")]
    ])
    await callback.message.edit_text("⚠️ Удалить блок вместе со всеми словами?", reply_markup=kb)

@dp.callback_query(lambda c: c.data.startswith("gcol:del:"))
async def cb_gcol_del(callback: CallbackQuery):
    if not is_teacher(callback.from_user.id): return
    await callback.answer()
    cid = int(callback.data.split(":")[2])
    async with async_session() as session:
        words = (await session.execute(select(GameWord).where(GameWord.collection_id == cid))).scalars().all()
        for w in words: await session.delete(w)
        coll = await session.get(GameCollection, cid)
        if coll: await session.delete(coll)
        await session.commit()
    await send_game_admin_menu(callback, edit=True)

# --- СТУДЕНТ: ИГРА И ЛИДЕРБОРД ---

@dp.callback_query(lambda c: c.data == "game:menu")
async def cb_game_menu(callback: CallbackQuery):
    await callback.answer()
    async with async_session() as session:
        colls = (await session.execute(select(GameCollection))).scalars().all()
    await callback.message.edit_text("🎮 <b>Турнир на скорость</b>\n\nВыбери блок слов, в который хочешь сыграть:", reply_markup=game_student_menu(colls), parse_mode="HTML")

@dp.callback_query(lambda c: c.data.startswith("game:start_tournament:"))
async def cb_game_start(callback: CallbackQuery, state: FSMContext):
    coll_id = callback.data.split(":")[2]
    
    async with async_session() as session:
        if coll_id == "all":
            db_words = (await session.execute(select(GameWord))).scalars().all()
        else:
            db_words = (await session.execute(select(GameWord).where(GameWord.collection_id == int(coll_id)))).scalars().all()
            
    if len(db_words) < 4:
        return await callback.answer(f"❌ В этом блоке только {len(db_words)} слов. Нужно минимум 4 для игры.", show_alert=True)

    await callback.answer()
    
    questions = []
    for _ in range(10):
        w1 = random.choice(db_words)
        wrong_words = [w for w in db_words if w.italian != w1.italian]
        if not wrong_words: continue
        wrong = random.sample(wrong_words, 3) if len(wrong_words) >= 3 else random.choices(wrong_words, k=3)
        
        mode = random.choice(["to_ru", "to_it"])
        if mode == "to_ru":
            q_text = f"Что значит <b>{w1.italian}</b>?"
            correct = w1.russian
            choices = [w.russian for w in wrong] + [correct]
        else:
            q_text = f"Как будет по-итальянски <b>{w1.russian}</b>?"
            correct = w1.italian
            choices = [w.italian for w in wrong] + [correct]
            
        choices = list(set(choices))
        while len(choices) < 4: choices.append("---")
            
        random.shuffle(choices)
        questions.append({"text": q_text, "correct": correct, "choices": choices})
    
    if not questions:
        return await callback.message.edit_text("Ошибка генерации вопросов. Проверь слова.", reply_markup=back_to_main("game:menu"))
    
    await state.update_data(q_index=0, score=0, questions=questions, start_time=time.time())
    
    q = questions[0]
    await callback.message.edit_text(
        f"🚀 <b>Поехали!</b>\n\nВопрос 1/10:\n{q['text']}",
        reply_markup=game_question_kb(q['choices']),
        parse_mode="HTML"
    )
    await state.set_state(GameFlow.playing)

@dp.callback_query(lambda c: c.data.startswith("game:ans:"), GameFlow.playing)
async def cb_game_answer(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    q_index = data.get("q_index", 0)
    questions = data.get("questions", [])
    score = data.get("score", 0)
    
    if q_index >= len(questions): return await callback.answer()
        
    q = questions[q_index]
    chosen = callback.data[len("game:ans:"):]
    
    if chosen == q["correct"]:
        score += 1
        await callback.answer("✅ Верно!")
    else:
        await callback.answer(f"❌ Ошибка! Правильно: {q['correct']}", show_alert=True)
        
    q_index += 1
    
    if q_index >= len(questions):
        time_taken = int(time.time() - data["start_time"])
        await state.clear()
        
        async with async_session() as session:
            st = (await session.execute(select(Student).where(Student.tg_id == callback.from_user.id))).scalar_one_or_none()
            if st:
                session.add(GameResult(student_id=st.id, score=score, time_taken=time_taken))
                await session.commit()
                
        if score == 10: res_text = 'Sei bravissimo!!! Sei un grande genio 😘'
        elif score >= 7: res_text = "👍 Отличный результат!"
        else: res_text = "😢 Стоит повторить слова."
            
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🏆 Таблица лидеров", callback_data="game:leaderboard")],
            [InlineKeyboardButton(text="🎮 Играть еще", callback_data="game:menu")],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu:main")]
        ])
        await callback.message.edit_text(
            f"🏁 <b>Турнир завершен!</b>\n\nПравильных ответов: <b>{score}/10</b>\nВремя: <b>{time_taken} сек.</b>\n\n{res_text}",
            reply_markup=kb, parse_mode="HTML"
        )
        return

    await state.update_data(q_index=q_index, score=score)
    next_q = questions[q_index]
    await callback.message.edit_text(
        f"Вопрос {q_index + 1}/10:\n{next_q['text']}",
        reply_markup=game_question_kb(next_q['choices']),
        parse_mode="HTML"
    )

@dp.callback_query(lambda c: c.data == "game:leaderboard")
async def cb_game_leaderboard(callback: CallbackQuery):
    await callback.answer()
    async with async_session() as session:
        results = (await session.execute(
            select(GameResult, Student).join(Student)
            .order_by(GameResult.score.desc(), GameResult.time_taken.asc())
            .limit(10)
        )).all()
        
    if not results:
        return await callback.message.edit_text("Пока нет результатов. Стань первым!", reply_markup=back_to_main("game:menu"))
        
    text = "🏆 <b>Зал славы (Топ-10)</b>\n\n"
    for i, (res, st) in enumerate(results, 1):
        name = st.custom_name or st.full_name
        short_name = name.split()[0] if name else "Аноним"
        text += f"{i}. {short_name} — {res.score}/10 ({res.time_taken} сек.)\n"
        
    await callback.message.edit_text(text, reply_markup=back_to_main("game:menu"), parse_mode="HTML")

# ==========================================

@dp.callback_query(lambda c: c.data == "menu:main")
async def cb_main(callback: CallbackQuery, state: FSMContext):
    await state.clear(); await callback.answer()
    await callback.message.edit_text("Меню:", reply_markup=teacher_menu_with_finance() if is_teacher(callback.from_user.id) else student_menu_with_subscription())

@dp.callback_query(lambda c: c.data == "menu:help")
async def cb_help(callback: CallbackQuery):
    await callback.answer(); await callback.message.edit_text(text_help(), reply_markup=back_to_main())

async def on_startup(bot: Bot) -> None:
    await bot.delete_webhook(drop_pending_updates=True)
    await init_db()
    start_scheduler(bot)

dp.startup.register(on_startup)

if __name__ == "__main__":
    dp.run_polling(bot, allowed_updates=["message", "callback_query"])
