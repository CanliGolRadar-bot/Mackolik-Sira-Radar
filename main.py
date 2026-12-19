
import os
import logging
import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
MACKOLIK_URL = "https://vd.mackolik.com/livedata?group=0"


def mackolik_test():
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.mackolik.com/"
    }

    response = requests.get(
        MACKOLIK_URL,
        headers=headers,
        timeout=25
    )
    response.raise_for_status()

    data = response.json()

    if isinstance(data, dict):
        keys = list(data.keys())
        matches = data.get("m", data.get("matches", []))
    elif isinstance(data, list):
        keys = ["Liste"]
        matches = data
    else:
        keys = ["Bilinmeyen veri biçimi"]
        matches = []

    return response.status_code, keys, matches


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - Maçkolik bağlantısını kontrol et"
    )


async def test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Maçkolik bağlantısı kontrol ediliyor...")

    try:
        status, keys, matches = mackolik_test()

        message = (
            "✅ MAÇKOLİK BAĞLANTISI BAŞARILI\n\n"
            f"HTTP: {status}\n"
            f"Veri alanları: {', '.join(map(str, keys))}\n"
            f"Bulunan kayıt: {len(matches)}\n"
        )

        if matches:
            message += f"\nİlk kayıt:\n{str(matches[0])[:1200]}"

        await update.message.reply_text(message)

    except Exception as error:
        await update.message.reply_text(
            f"❌ BAĞLANTI HATASI\n\n{str(error)[:1500]}"
        )


def main():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN değişkeni eksik.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("test", test))

    app.run_polling()


if __name__ == "__main__":
    main()

