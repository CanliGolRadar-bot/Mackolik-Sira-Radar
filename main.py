
import os
import json
import logging
import requests

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from datetime import datetime
from zoneinfo import ZoneInfo

logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

MACKOLIK_URL = (
    "https://www.mackolik.com/perform/p0/ajax/components/"
    "competition/livescores/json"
)


def mackolik_test():
    today = datetime.now(
        ZoneInfo("Europe/Istanbul")
    ).strftime("%Y-%m-%d")

    params = {
        "sports[]": "Soccer",
        "matchDate": today
    }

    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.mackolik.com/",
        "Accept": "application/json, text/plain, */*"
    }

    response = requests.get(
        MACKOLIK_URL,
        params=params,
        headers=headers,
        timeout=25
    )

    response.raise_for_status()

    try:
        data = response.json()
    except Exception:
        return response.status_code, "JSON değil", response.text[:2500]

    if isinstance(data, dict):
        keys = list(data.keys())
    else:
        keys = ["Liste"]

    result = json.dumps(
        data,
        ensure_ascii=False,
        indent=2
    )

    return response.status_code, keys, result[:2800]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - İddaa veri bağlantısını kontrol et"
    )


async def test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🔍 Maçkolik İddaa verisi kontrol ediliyor..."
    )

    try:
        status, keys, result = mackolik_test()

        message = (
            "📡 MACKOLİK VERİ TESTİ\n\n"
            f"HTTP: {status}\n"
            f"Veri alanları: {keys}\n\n"
            f"Gelen veri:\n{result}"
        )

        await update.message.reply_text(message[:4000])

    except Exception as error:
        await update.message.reply_text(
            "❌ BAĞLANTI HATASI\n\n"
            f"{str(error)[:2500]}"
        )


def main():
    if not TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN değişkeni eksik."
        )

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("test", test))

    app.run_polling()


if __name__ == "__main__":
    main()
