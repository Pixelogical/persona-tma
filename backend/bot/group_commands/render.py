"""Static localized messages for the general database assistant trigger."""
from __future__ import annotations

_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _localize_digits(value: str, lang: str) -> str:
    return value.translate(_DIGITS) if lang == "fa" else value


def render_help(lang: str) -> str:
    if lang == "fa":
        return (
            "🎧 <b>دستورهای گروهی پرسونا</b>\n\n"
            "پیامت را با <b>پرسونا</b> شروع کن و به فارسی یا انگلیسی بپرس. "
            "می‌توانم دربارهٔ آهنگ‌ها و آرا، تاریخچهٔ پیام‌های گروه، "
            "پین‌ها، اعضا، خلاصهٔ گفتگو، یادآورها، جست‌وجوی وب و "
            "اجرای کد در محیط ایزوله پاسخ بدهم.\n\n"
            "مثال:\n"
            "• <code>پرسونا؟</code> یا <code>پرسونا، نظرت چیه؟</code>\n"
            "• <code>پرسونا یه موضوع در مورد mbti بده</code> یا <code>موضوعو عوض کن</code>\n"
            "• <code>پرسونا آهنگ‌های داریوش</code>\n"
            "• <code>پرسونا دنبال پیام‌های پیکسل دربارهٔ بنزین بگرد</code>\n"
            "• <code>پرسونا این گفتگو را خلاصه کن</code>\n"
            "• <code>پرسونا فردا ساعت ۱۰ به من یادآوری کن</code>\n\n"
            "فقط پیام‌هایی دستور حساب می‌شوند که <b>اولین کلمه‌شان</b> "
            "<code>persona</code> یا <code>پرسونا</code> باشد. "
            "عملیات حساس مثل پین فقط با درخواست صریح انجام می‌شود."
        )
    return (
        "🎧 <b>Persona group commands</b>\n\n"
        "Start your message with <b>persona</b> and ask in English or Persian. "
        "I can answer questions about songs/ratings, archived group history, "
        "pins, members, conversation summaries, reminders, web research "
        "and isolated Python execution.\n\n"
        "Examples:\n"
        "• <code>Persona?</code> or <code>Persona, what is your opinion?</code>\n"
        "• <code>Persona, give us a topic about psychology</code> or <code>change the topic</code>\n"
        "• <code>persona songs by Dariush</code>\n"
        "• <code>persona find Pixel's messages about fuel</code>\n"
        "• <code>persona summarize this discussion</code>\n"
        "• <code>persona remind me tomorrow at 10:00</code>\n\n"
        "Only messages whose <b>first word</b> is <code>persona</code> or "
        "<code>پرسونا</code> are commands. Consequential actions (such as pinning) "
        "only happen when explicitly requested."
    )

def render_error(lang: str) -> str:
    if lang == "fa":
        return "😔 الان نمی‌تونم درخواست رو پردازش کنم. چند لحظه بعد دوباره امتحان کن."
    return "😔 I can’t process that request right now. Please try again in a moment."


def render_too_long(lang: str, max_chars: int) -> str:
    if lang == "fa":
        return (
            f"✂️ دستور خیلی طولانیه. حداکثر {_localize_digits(str(max_chars), lang)} کاراکتر مجازه."
        )
    return f"✂️ That command is too long. Keep it under {max_chars} characters."


def render_topic_generation_error(lang: str) -> str:
    if lang == "fa":
        return "😔 الان نتونستم موضوع جدید بسازم. چند لحظه بعد دوباره امتحان کن."
    return "😔 I couldn’t generate a new topic right now. Please try again in a moment."
