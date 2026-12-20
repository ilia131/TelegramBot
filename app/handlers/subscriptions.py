from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, ForceReply, Message

from app.handlers.text import EXPIRED, INACTIVE, NAME_ORDER, NAME_PROMPT
from app.integrations.hiddify import HiddifyError
from app.keyboards.menus import BACK, MANAGE, inline
from app.services.orders import Orders
from app.services.subscriptions import Subscriptions
from app.utils.formatting import number
from app.utils.validation import valid_name

router = Router()


async def ask_name(bot: Bot, user_id: int, order_id: int):
    await bot.send_message(
        user_id, f"{NAME_PROMPT}\n{NAME_ORDER}{order_id}",
        reply_markup=ForceReply(input_field_placeholder="نام کانفیگ"),
    )


async def show_history(message: Message, orders: Orders, before: int = 2**63 - 1):
    rows = await orders.history(message.chat.id, before)
    labels = {
        "pending_review": "در انتظار بررسی پرداخت",
        "approved": "در انتظار انتخاب نام",
        "awaiting_provisioning": "در انتظار فعال‌سازی",
        "provisioned": "اشتراک",
    }
    text = ["سفارش‌ها و اشتراک‌های شما"]
    buttons = []
    for row in rows[:10]:
        order_id = row["id"]
        text.append(
            f"سفارش {number(order_id)} · {number(row['volume_gb'])} گیگابایت · "
            f"{labels[row['status']]}"
        )
        if row["status"] == "approved":
            buttons.append([(f"انتخاب نام سفارش {number(order_id)}", f"name:{order_id}")])
        if row["status"] == "awaiting_provisioning":
            buttons.append([(f"تکمیل فعال‌سازی سفارش {number(order_id)}", f"provision:{order_id}")])
        if row["subscription_id"] is not None:
            buttons.append([(f"اشتراک سفارش {number(order_id)}", f"sub:view:{row['subscription_id']}")])
    if not rows:
        text.append("سفارش در حال بررسی یا اشتراک فعالی پیدا نشد.")
    if len(rows) > 10:
        buttons.append([("سفارش‌های قدیمی‌تر", f"history:{rows[9]['id']}")])
    buttons.append([(BACK, "buy:home")])
    await message.answer("\n".join(text), reply_markup=inline(*buttons))


@router.message(F.text == MANAGE)
async def manage(message: Message, orders: Orders):
    await show_history(message, orders)


@router.callback_query(F.data.regexp(r"^history:[0-9]{1,18}$"))
async def older(query: CallbackQuery, orders: Orders):
    await query.answer()
    await show_history(query.message, orders, int(query.data.split(":")[1]))


@router.callback_query(F.data.regexp(r"^name:[0-9]{1,18}$"))
async def request_name(query: CallbackQuery, bot: Bot, orders: Orders):
    order_id = int(query.data.split(":")[1])
    if not await orders.approved(query.from_user.id, order_id):
        await query.answer(EXPIRED)
        return
    await query.answer()
    await ask_name(bot, query.from_user.id, order_id)


@router.message(F.text, F.reply_to_message.text.startswith(NAME_PROMPT + "\n" + NAME_ORDER))
async def save_name(message: Message, bot: Bot, orders: Orders, subscriptions: Subscriptions):
    prompt = message.reply_to_message
    if not prompt.from_user or prompt.from_user.id != bot.id:
        return
    raw_id = prompt.text.removeprefix(NAME_PROMPT + "\n" + NAME_ORDER)
    if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 18:
        return
    order_id = int(raw_id)
    name = message.text.strip()
    if not valid_name(name):
        await message.answer("نام باید ۱ تا ۴۸ نویسه باشد. از حروف، عدد، فاصله، خط تیره یا زیرخط استفاده کنید.")
        return
    if not await orders.save_name(message.from_user.id, order_id, name):
        await message.answer(EXPIRED)
        return
    try:
        result = await subscriptions.provision_order(message.from_user.id, order_id)
    except HiddifyError:
        await message.answer("نام ثبت شد، اما اتصال به پنل انجام نشد. سفارش برای فعال‌سازی مجدد محفوظ است؛ با پشتیبانی تماس بگیرید.")
        return
    if not result:
        await message.answer("سفارش برای فعال‌سازی پیدا نشد.")
        return
    await message.answer(
        f"اشتراک شما فعال شد.\nنام: {name}\nلینک اتصال:\n{result['url']}"
    )


@router.callback_query(F.data.regexp(r"^sub:(view|link|renew|refresh|disable):[0-9]{1,18}$"))
async def subscription_action(query: CallbackQuery, subscriptions: Subscriptions):
    _, action, subscription_id = query.data.split(":")
    record = await subscriptions.owned(query.from_user.id, int(subscription_id))
    if not record:
        await query.answer(EXPIRED)
        return
    if action == "view":
        await query.answer()
        await query.message.answer(
            f"اشتراک «{record['config_name']}»\nحجم: {number(record['quota_gb'])} گیگابایت\n"
            f"مصرف: {number(record['used_gb'])} گیگابایت\nانقضا: {record['expires_at']}",
            reply_markup=inline(
                [("دریافت لینک سابسکریپشن", f"sub:link:{subscription_id}")],
                [("تمدید اشتراک", f"sub:renew:{subscription_id}")],
                [("بروزرسانی اطلاعات", f"sub:refresh:{subscription_id}")],
                [("غیرفعال کردن", f"sub:disable:{subscription_id}")],
                [(BACK, "buy:home")],
            ),
        )
        return
    try:
        if action == "link":
            await query.answer()
            await query.message.answer(f"لینک اشتراک:\n{record['subscription_url']}")
        elif action == "refresh":
            user, link = await subscriptions.refresh(record)
            await query.answer("اطلاعات بروزرسانی شد.")
            await query.message.answer(
                f"حجم: {number(user.quota_gb)} گیگابایت\n"
                f"مصرف: {number(user.used_gb)} گیگابایت\n"
                f"انقضا: {user.expires_at.isoformat()}\nلینک:\n{link}"
            )
        elif action == "renew":
            user = await subscriptions.renew(record)
            await query.answer("اشتراک تمدید شد.")
            await query.message.answer(f"اشتراک تمدید شد. انقضا: {user.expires_at.isoformat()}")
        elif action == "disable":
            await subscriptions.disable(record)
            await query.answer("اشتراک غیرفعال شد.", show_alert=True)
    except HiddifyError:
        await query.answer("ارتباط با پنل ناموفق بود. بعداً دوباره تلاش کنید.", show_alert=True)


@router.callback_query(F.data.regexp(r"^provision:[0-9]{1,18}$"))
async def retry_provision(query: CallbackQuery, subscriptions: Subscriptions):
    order_id = int(query.data.split(":")[1])
    await query.answer()
    try:
        result = await subscriptions.provision_order(query.from_user.id, order_id)
    except HiddifyError:
        await query.message.answer("اتصال به پنل انجام نشد. تنظیمات پنل را بررسی کنید و دوباره تلاش کنید.")
        return
    if not result:
        await query.message.answer("سفارش در انتظار فعال‌سازی پیدا نشد.")
        return
    await query.message.answer(f"اشتراک فعال شد.\nلینک اتصال:\n{result['url']}")
