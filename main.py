
import os
import json
import logging
import requests

from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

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
    data = response.json()

    if not isinstance(data, dict):
        return response.status_code, ["Bilinmeyen veri"], str(data)[:3000]

    main_data = data.get("data", {})

    summary = {
        "status": data.get("status"),
        "data_alanlari": list(main_data.keys())
    }

    for key, value in main_data.items():
        if isinstance(value, dict):
            summary[key] = {
                "kayit_sayisi": len(value),
                "ilk_kayit": next(iter(value.items()), None)
            }

        elif isinstance(value, list):
            summary[key] = {
                "kayit_sayisi": len(value),
                "ilk_kayit": value[0] if value else None
            }

        else:
            summary[key] = str(value)[:300]

    result = json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
        default=str
    )

    return response.status_code, list(summary.keys()), result[:3500]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - Maçkolik veri bağlantısını kontrol et"
    )


async def test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🔍 MAÇKOLİK VERİLERİ İNCELENİYOR..."
    )

    try:
        status, keys, result = mackolik_test()

        message = (
            "📡 MACKOLİK VERİ TESTİ\n\n"
            f"HTTP: {status}\n"
            f"Veri alanları: {keys}\n\n"
            f"Veri özeti:\n{result}"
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
