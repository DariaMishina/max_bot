"""
Обработчик оплаты — адаптировано для Max (aiomax).

Используем ЮKassa API для создания платежей.
В Max нет встроенных платежей как в Telegram, поэтому
используем исключительно внешние ссылки на оплату через ЮKassa.

Ключевые отличия:
- FSM через строковые состояния (aiomax.fsm)
- CallbackButton вместо ReplyKeyboardMarkup
- LinkButton для ссылки на оплату
"""
import logging
import re
import json
import uuid
import base64
import aiohttp
import time

import aiomax
from aiomax import fsm, buttons

from keyboards.pay import make_payment_kb, make_email_confirmation_kb, make_unlimited_offer_kb
from keyboards.main_menu import make_main_menu, make_back_to_menu_kb
from main.botdef import bot
from main.config_reader import config
from main.database import (
    create_payment, process_successful_payment as db_process_successful_payment,
    update_payment_status, update_user_email, get_user_email, get_latest_pending_payment,
    capture_payment_reply_context, count_recent_spread_purchases, SPREAD_PACKAGE_IDS,
)
from main.conversions import save_conversion, save_paywall_conversion
from main.metrika_mp import send_conversion_event

router = aiomax.Router()

# FSM состояния
STATE_WAITING_EMAIL = 'waiting_for_email'
STATE_CONFIRMING_EMAIL = 'confirming_email'
STATE_WAITING_PAYMENT = 'waiting_for_payment'

# Пакеты оплаты
# type='consultation' — личная консультация с тарологом (не начисляет баланс,
# после оплаты показываем кнопку «Написать тарологу»)
# type по умолчанию (не указан) — пакет автогаданий/безлимит
PACKAGES = {
    'pay_consult_detailed': {'id': 'consult_detailed', 'name': 'Подробный разбор', 'amount': 150000, 'amount_rub': 1500.0, 'type': 'consultation'},
    'pay_consult_basic':    {'id': 'consult_basic',    'name': 'Базовый разбор',   'amount': 50000,  'amount_rub': 500.0,  'type': 'consultation'},
    'pay_3_spreads': {'id': '3_spreads', 'name': '3 расклада', 'amount': 9900, 'amount_rub': 99.0, 'divinations': 3},
    'pay_10_spreads': {'id': '10_spreads', 'name': '10 раскладов', 'amount': 17900, 'amount_rub': 179.0, 'divinations': 10},
    'pay_20_spreads': {'id': '20_spreads', 'name': '20 раскладов', 'amount': 28900, 'amount_rub': 289.0, 'divinations': 20},
    'pay_30_spreads': {'id': '30_spreads', 'name': '30 раскладов', 'amount': 39900, 'amount_rub': 399.0, 'divinations': 30},
    'pay_unlimited': {'id': 'unlimited', 'name': 'Безлимит на месяц', 'amount': 59900, 'amount_rub': 599.0, 'divinations': -1},
}
PAYMENT_PACKAGES = PACKAGES
# Для webhook: поиск пакета по id из metadata (там приходит '3_spreads', а не 'pay_3_spreads')
PACKAGES_BY_ID = {p['id']: p for p in PACKAGES.values()}

# ID пакетов личной консультации (используется в ветках
# «ничего не начисляем» в БД и «показываем ссылку на таролога» в success-сообщениях)
CONSULTATION_PACKAGE_IDS = {'consult_basic', 'consult_detailed'}


def is_consultation_package(package: dict) -> bool:
    """True, если пакет — личная консультация с тарологом."""
    if not package:
        return False
    return package.get('type') == 'consultation' or package.get('id') in CONSULTATION_PACKAGE_IDS


UNLIMITED_AFTER_SECOND_PACK = (
    "\n\n👑 <b>Безлимит на месяц — 599₽</b>\n"
    "За 30 дней это уже не первая покупка пакета. "
    "С безлимитом можно гадать сколько угодно."
)

TWO_READINGS_LEFT_TEXT = (
    "В пакете осталось <b>2 расклада</b>.\n\n"
    "Если хочешь гадать без счёта — безлимит на месяц, 599₽."
)


async def spread_pack_success(user_id: int, text: str):
    """К подтверждению пакета раскладов добавляет предложение безлимита со второй покупки за 30 дней."""
    try:
        repeat_buyer = await count_recent_spread_purchases(user_id) >= 2
    except Exception as e:
        logging.error(f"Error counting recent spread purchases: {e}", exc_info=True)
        repeat_buyer = False
    if repeat_buyer:
        return text + UNLIMITED_AFTER_SECOND_PACK, make_unlimited_offer_kb()
    return text, make_back_to_menu_kb()


async def notify_two_readings_left(user_id: int) -> None:
    """Отдельное сообщение, когда в оплаченном пакете осталось два расклада."""
    try:
        await bot.send_message(
            TWO_READINGS_LEFT_TEXT,
            user_id=user_id,
            keyboard=make_unlimited_offer_kb(),
            format='html',
        )
    except Exception as e:
        logging.error(f"Error sending two-readings-left offer: {e}", exc_info=True)


def make_tarologist_contact_kb() -> "buttons.KeyboardBuilder":
    """Клавиатура с кнопкой «Написать Диане» + возврат в меню.
    Показывается только после успешной оплаты консультации."""
    kb = buttons.KeyboardBuilder()
    if config.tarologist_profile_url:
        kb.row(buttons.LinkButton("💬 Написать Диане", config.tarologist_profile_url))
    kb.row(buttons.CallbackButton("◀ В меню", "back_to_menu"))
    return kb


def build_consultation_success_text(package_name: str) -> str:
    """Текст-инструкция для пользователя после оплаты консультации."""
    work_hours = config.tarologist_work_hours or "10:00–22:00"
    return (
        f"✅ <b>Оплата прошла!</b>\n\n"
        f"Ты оплатил(а) «{package_name}».\n\n"
        f"Напиши Диане в личные сообщения — она ответит "
        f"в течение часа в рабочие часы ({work_hours} МСК).\n\n"
        f"👉 <b>Важно:</b> укажи в первом сообщении, что это оплаченный "
        f"«{package_name}», и задай свой вопрос."
    )


_PAY_TEXT_TAROLOGIST = (
    "🔮 <b>Личная консультация с тарологом Дианой</b>\n\n"
    "Получи разбор от живого таролога — не от алгоритма.\n"
    "Диана ответит лично в течение часа (в рабочие часы 10:00–22:00 МСК).\n\n"
    "✨ <b>Базовый разбор — 500₽</b>\n"
    "Расклад на один вопрос. Картина ситуации и конкретный совет.\n\n"
    "🔮 <b>Подробный разбор — 1500₽</b> (оптимально)\n"
    "— что происходит сейчас\n"
    "— скрытые моменты\n"
    "— к чему всё идёт\n"
    "— совет от карт"
)

_PAY_TEXT_PACKAGES = (
    "💎 <b>Автоматические гадания от бота</b>\n"
    "Мгновенно, анонимно, 24/7.\n\n"
    "<b>🔥 Самый популярный вариант</b>\n"
    "👑 Безлимит на месяц — 599₽\n"
    "Гадай когда угодно и сколько угодно.\n\n"
    "Или выбери пакет:\n"
    "🔥 30 раскладов — 399₽\n"
    "🌟 20 раскладов — 289₽\n"
    "💫 10 раскладов — 179₽\n"
    "🌙 3 расклада — 99₽"
)


async def cmd_pay_internal(msg):
    """Общая логика показа меню оплаты (вызывается из /pay и кнопки меню)"""
    user_id = msg.sender.user_id if hasattr(msg, 'sender') else msg.user.user_id
    logging.info(f"cmd_pay: user_id={user_id}")

    try:
        await save_paywall_conversion(user_id=user_id, paywall_source="command_pay")
        import asyncio
        asyncio.create_task(send_conversion_event(user_id, 'paywall'))
    except Exception as e:
        logging.error(f"Error saving paywall conversion: {e}", exc_info=True)

    from keyboards.pay import make_consultation_kb, make_packages_kb
    if hasattr(msg, 'reply'):
        await msg.reply(_PAY_TEXT_TAROLOGIST, keyboard=make_consultation_kb(), format='html')
    else:
        await msg.send(_PAY_TEXT_TAROLOGIST, keyboard=make_consultation_kb(), format='html')
    await bot.send_message(_PAY_TEXT_PACKAGES, user_id=user_id, keyboard=make_packages_kb(), format='html')


@router.on_command('pay')
async def cmd_pay(ctx: aiomax.CommandContext, cursor: fsm.FSMCursor):
    """Команда /pay — показывает меню оплаты"""
    cursor.clear()
    await cmd_pay_internal(ctx)


@router.on_button_callback(lambda data: data.payload == 'remind_pay')
async def handle_remind_pay(cb: aiomax.Callback, cursor: fsm.FSMCursor):
    """Кнопка «Оплатить» из напоминания (send_message.py --payment-reminder)"""
    cursor.clear()
    user_id = cb.user.user_id
    logging.info(f"remind_pay callback from user {user_id}")

    try:
        await save_paywall_conversion(user_id=user_id, paywall_source="remind_pay")
        import asyncio
        asyncio.create_task(send_conversion_event(user_id, 'paywall'))
    except Exception as e:
        logging.error(f"Error saving paywall conversion: {e}", exc_info=True)

    from keyboards.pay import make_consultation_kb, make_packages_kb
    await cb.send(_PAY_TEXT_TAROLOGIST, keyboard=make_consultation_kb(), format='html')
    await bot.send_message(_PAY_TEXT_PACKAGES, user_id=user_id, keyboard=make_packages_kb(), format='html')


@router.on_button_callback(lambda data: data.payload.startswith('pay_'))
async def handle_payment_selection(cb: aiomax.Callback, cursor: fsm.FSMCursor):
    """Обработка выбора пакета оплаты"""
    payload = cb.payload
    package = PACKAGES.get(payload)
    
    if not package:
        await cb.answer("Неизвестный пакет оплаты")
        return
    
    user_id = cb.user.user_id
    logging.info(f"Payment package selected: {package['id']} by user {user_id}")

    payment_reply_message_id = cb.message.id if cb.message else None
    cursor.change_data({
        'package': package,
        'payment_reply_message_id': payment_reply_message_id,
    })
    
    # Проверяем, есть ли сохраненный email
    saved_email = await get_user_email(user_id)
    
    if saved_email:
        cursor.change_data({
            'package': package,
            'email': saved_email,
            'payment_reply_message_id': payment_reply_message_id,
        })
        cursor.change_state(STATE_CONFIRMING_EMAIL)
        await bot.send_message(
            f"📧 Для чека используем этот email?\n\n<b>{saved_email}</b>",
            user_id=user_id,
            keyboard=make_email_confirmation_kb(),
            format='html'
        )
    else:
        cursor.change_state(STATE_WAITING_EMAIL)
        await bot.send_message(
            "📧 <b>Нужен email для чека</b>\n\n"
            "Напишите ваш email <b>сюда в чат</b> (в поле сообщения внизу) и нажмите отправить — на него придёт чек после оплаты.",
            user_id=user_id,
            keyboard=make_back_to_menu_kb(),
            format='html'
        )


async def handle_email_input(message: aiomax.Message, cursor: fsm.FSMCursor):
    """Обработка ввода email"""
    text = (message.content or "").strip()
    
    if text.startswith("/"):
        if text == "/cancel":
            cursor.clear()
            await message.reply("❌ Оплата отменена.", keyboard=make_back_to_menu_kb())
        return
    
    email = text.lower().strip()
    
    # Валидация email
    email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    if not re.match(email_pattern, email):
        await message.reply(
            "❌ Некорректный email. Пожалуйста, введите правильный email.\n\n"
            "Пример: user@example.com"
        )
        return
    
    data = cursor.get_data() or {}
    data['email'] = email
    cursor.change_data(data)
    cursor.change_state(STATE_CONFIRMING_EMAIL)
    
    await message.reply(
        f"📧 Ваш email: <b>{email}</b>\n\nВсё верно?",
        keyboard=make_email_confirmation_kb(),
        format='html'
    )


@router.on_button_callback(lambda data: data.payload == 'email_confirm')
async def handle_email_confirm(cb: aiomax.Callback, cursor: fsm.FSMCursor):
    """Подтверждение email — создаём платёж в ЮKassa"""
    if not config.yookassa_shop_id or not config.yookassa_secret_key:
        await bot.send_message(
            "Оплата временно недоступна (не настроены ключи ЮKassa).",
            user_id=cb.user.user_id,
            keyboard=make_back_to_menu_kb()
        )
        cursor.clear()
        return

    data = cursor.get_data() or {}
    email = data.get('email')
    package = data.get('package')
    user_id = cb.user.user_id

    if not email or not package:
        await bot.send_message(
            "Ошибка. Нажмите ◀ В меню и попробуйте снова.",
            user_id=cb.user.user_id,
            keyboard=make_back_to_menu_kb()
        )
        cursor.clear()
        return

    # Сохраняем email
    await update_user_email(user_id, email)
    
    await bot.send_message("⏳ Создаю ссылку на оплату...", user_id=user_id)
    
    try:
        if is_consultation_package(package):
            pay_description = f"Личная консультация с тарологом: {package['name']}"
        else:
            pay_description = f"Оплата: {package['name']}"
        payment_info = await create_yookassa_payment(
            amount=package['amount_rub'],
            description=pay_description,
            email=email,
            user_id=user_id,
            package_id=package['id']
        )
        
        payment_id = payment_info['id']
        payment_url = payment_info['confirmation']['confirmation_url']
        
        # Сохраняем в БД
        await create_payment(
            payment_id=payment_id,
            user_id=user_id,
            package_id=package['id'],
            amount=package['amount'],
            amount_rub=package['amount_rub'],
            email=email
        )
        try:
            await capture_payment_reply_context(
                payment_id,
                user_id,
                reply_message_id=(
                    data.get('payment_reply_message_id')
                    or (cb.message.id if cb.message else None)
                ),
                reply_source="callback_message",
            )
        except Exception as reply_context_error:
            logging.error(
                "Payment %s created, but reply context was not captured: %s",
                payment_id, reply_context_error, exc_info=True,
            )
        
        data['payment_id'] = payment_id
        cursor.change_data(data)
        cursor.change_state(STATE_WAITING_PAYMENT)
        
        kb = buttons.KeyboardBuilder()
        kb.row(buttons.LinkButton("💳 Перейти к оплате", payment_url))
        kb.row(buttons.CallbackButton("✅ Я оплатил(а)", "check_payment"))
        kb.row(buttons.CallbackButton("❌ Отмена", "cancel_payment"))
        
        await bot.send_message(
            f"💳 <b>Оплата: {package['name']}</b>\n\n"
            f"Сумма: <b>{package['amount_rub']:.0f}₽</b>\n"
            f"Email для чека: {email}\n\n"
            "👇 Нажмите <b>«Перейти к оплате»</b> — откроется страница оплаты.\n\n"
            "Если вы уже оплатили — нажмите <b>«Я оплатил(а)»</b>: бот проверит платёж и активирует пакет (иногда уведомление от банка приходит с задержкой).\n\n"
            "🔗 <a href='https://teletype.in/@gadanie_aibot_max/CaTVNlNBYZR'>Условия сервиса</a>",
            user_id=user_id,
            keyboard=kb,
            format='html'
        )
        
    except Exception as e:
        logging.error(f"Error creating payment: {e}", exc_info=True)
        await bot.send_message(
            "❌ Ошибка при создании платежа. Попробуйте позже.",
            user_id=user_id,
            keyboard=make_back_to_menu_kb()
        )
        cursor.clear()


@router.on_button_callback(lambda data: data.payload == 'email_edit')
async def handle_email_edit(cb: aiomax.Callback, cursor: fsm.FSMCursor):
    """Исправление email"""
    cursor.change_state(STATE_WAITING_EMAIL)
    await bot.send_message(
        "📧 Напишите новый email сюда в чат и нажмите отправить:",
        user_id=cb.user.user_id,
        keyboard=make_back_to_menu_kb()
    )


@router.on_button_callback(lambda data: data.payload == 'check_payment')
async def handle_check_payment(cb: aiomax.Callback, cursor: fsm.FSMCursor):
    """
    Ручная проверка статуса платежа.
    Запрашиваем у API ЮKassa реальный статус по payment_id.
    Если FSM потерял payment_id (рестарт бота) — ищем последний pending-платёж в БД.
    """
    data = cursor.get_data() or {}
    payment_id = data.get('payment_id')
    user_id = cb.user.user_id

    # Fallback: если FSM пустой после рестарта — берём из БД
    if not payment_id:
        logging.info(f"No payment_id in FSM for user {user_id}, checking DB")
        pending = await get_latest_pending_payment(user_id)
        if pending:
            payment_id = pending['payment_id']
            logging.info(f"Found pending payment {payment_id} in DB for user {user_id}")
        else:
            await bot.send_message(
                "Платёж не найден. Нажмите ◀ В меню и попробуйте снова.",
                user_id=user_id,
                keyboard=make_back_to_menu_kb()
            )
            cursor.clear()
            return

    try:
        payment_info = await check_payment_status(payment_id)
        status = payment_info.get('status')

        if status == 'succeeded':
            await db_process_successful_payment(payment_id)

            package = data.get('package', {})

            # Если FSM потерял package (рестарт бота) — восстанавливаем из metadata платежа
            if not package:
                pkg_id = payment_info.get('metadata', {}).get('package_id', '')
                package = PACKAGES_BY_ID.get(pkg_id) or {}

            try:
                await save_conversion(
                    user_id=user_id,
                    conversion_type='purchase',
                    conversion_value=package.get('amount_rub', 0),
                    package_id=package.get('id', ''),
                    metadata={'payment_id': payment_id, 'package_name': package.get('name', '')}
                )
                import asyncio
                asyncio.create_task(send_conversion_event(user_id, 'purchase'))
            except Exception as e:
                logging.error(f"Error saving purchase conversion: {e}", exc_info=True)

            package_name = package.get('name', '')

            if is_consultation_package(package):
                await bot.send_message(
                    build_consultation_success_text(package_name),
                    user_id=user_id,
                    keyboard=make_tarologist_contact_kb(),
                    format='html'
                )
            else:
                success_text = (
                    f"✅ <b>Оплата прошла успешно!</b>\n\n"
                    f"Пакет «{package_name}» активирован.\n\n"
                    "Можешь продолжать гадать! Напиши свой вопрос в чат."
                )
                if package.get('id') in SPREAD_PACKAGE_IDS:
                    success_text, keyboard = await spread_pack_success(user_id, success_text)
                else:
                    keyboard = make_back_to_menu_kb()
                await bot.send_message(
                    success_text,
                    user_id=user_id,
                    keyboard=keyboard,
                    format='html'
                )
            cursor.clear()

        elif status == 'pending' or status == 'waiting_for_capture':
            await bot.send_message(
                "⏳ Платёж ещё обрабатывается. Подождите немного и нажмите «Я оплатил(а)» снова.",
                user_id=user_id,
                keyboard=make_back_to_menu_kb()
            )

        elif status == 'canceled':
            await bot.send_message(
                "❌ Платёж отменён.",
                user_id=user_id,
                keyboard=make_back_to_menu_kb()
            )
            cursor.clear()

        else:
            await bot.send_message(
                f"Статус платежа: {status}. Подождите и нажмите «Я оплатил(а)» снова.",
                user_id=user_id,
                keyboard=make_back_to_menu_kb()
            )

    except Exception as e:
        logging.error(f"Error checking payment: {e}", exc_info=True)
        await bot.send_message(
            "❌ Ошибка при проверке платежа. Попробуйте позже.",
            user_id=user_id,
            keyboard=make_back_to_menu_kb()
        )


@router.on_button_callback(lambda data: data.payload == 'cancel_payment')
async def handle_cancel_payment(cb: aiomax.Callback, cursor: fsm.FSMCursor):
    """Отмена платежа"""
    cursor.clear()
    await bot.send_message(
        "❌ Оплата отменена.",
        user_id=cb.user.user_id,
        keyboard=make_back_to_menu_kb()
    )


# ==================== ЮKassa API ====================

async def create_yookassa_payment(
    amount: float,
    description: str,
    email: str,
    user_id: int,
    package_id: str,
    idempotence_key: str | None = None,
) -> dict:
    """Создать платёж в ЮKassa"""
    shop_id = config.yookassa_shop_id.get_secret_value()
    secret_key = config.yookassa_secret_key.get_secret_value()
    
    auth = base64.b64encode(f"{shop_id}:{secret_key}".encode()).decode()
    
    idempotence_key = idempotence_key or str(uuid.uuid4())
    
    payment_data = {
        "amount": {
            "value": f"{amount:.2f}",
            "currency": "RUB"
        },
        "confirmation": {
            "type": "redirect",
            "return_url": config.service_url or "https://max-bot-awtw.onrender.com"
        },
        "capture": True,
        "description": description,
        "receipt": {
            "customer": {"email": email},
            "items": [
                {
                    "description": description,
                    "quantity": "1",
                    "amount": {
                        "value": f"{amount:.2f}",
                        "currency": "RUB"
                    },
                    "vat_code": 1,
                    "payment_subject": "service",
                    "payment_mode": "full_payment"
                }
            ]
        },
        "metadata": {
            "user_id": str(user_id),
            "package_id": package_id,
            "email": email
        }
    }
    
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/json",
        "Idempotence-Key": idempotence_key
    }
    
    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://api.yookassa.ru/v3/payments",
            headers=headers,
            json=payment_data
        ) as response:
            if response.status in (200, 201):
                return await response.json()
            else:
                error_text = await response.text()
                logging.error(f"YooKassa error: {response.status} - {error_text}")
                raise Exception(f"YooKassa error: {response.status}")


async def check_payment_status(payment_id: str) -> dict:
    """Проверить статус платежа в ЮKassa"""
    shop_id = config.yookassa_shop_id.get_secret_value()
    secret_key = config.yookassa_secret_key.get_secret_value()
    
    auth = base64.b64encode(f"{shop_id}:{secret_key}".encode()).decode()
    
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/json"
    }
    
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"https://api.yookassa.ru/v3/payments/{payment_id}",
            headers=headers
        ) as response:
            if response.status == 200:
                return await response.json()
            else:
                error_text = await response.text()
                logging.error(f"YooKassa check error: {response.status} - {error_text}")
                raise Exception(f"YooKassa error: {response.status}")
