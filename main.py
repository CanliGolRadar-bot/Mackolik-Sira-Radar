
import os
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

ISTANBUL = ZoneInfo("Europe/Istanbul")


def mackolik_iddaa_test():
    today = datetime.now(ISTANBUL).strftime("%Y-%m-%d")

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
    main_data = data.get("data", {})

    competitions = main_data.get("competitions", {})
    matches_data = main_data.get("matches", {})

    iddaa_matches = []

    for match in matches_data.values():
        if match.get("iddaaCode") is not None:
            competition = competitions.get(
                match.get("competitionId"), {}
            )

            timestamp = match.get("mstUtc")
            if timestamp:
                match_time = datetime.fromtimestamp(
                    timestamp / 1000,
                    ISTANBUL
                ).strftime("%d.%m %H:%M")
            else:
                match_time = "Saat yok"

            iddaa_matches.append({
                "name": match.get("matchName", "Bilinmeyen maç"),
                "league": competition.get("name", "Lig bilinmiyor"),
                "time": match_time,
                "iddaa": match.get("iddaaCode"),
                "order": match.get("sortOrder"),
                "state": match.get("state")
            })

    iddaa_matches.sort(
        key=lambda x: (
            x["order"] is None,
            x["order"] if x["order"] is not None else 0
        )
    )

    return len(matches_data), iddaa_matches


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - İddaa maçlarını listele"
    )


async def test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🔍 İddaa maçları ayıklanıyor..."
    )

    try:
        total, matches = mackolik_iddaa_test()

        message = (
            "⚽ MACKOLİK İDDAA RADAR\n\n"
            f"Toplam maç kaydı: {total}\n"
            f"İddaa kodlu maç: {len(matches)}\n\n"
        )

        for index, match in enumerate(matches[:25], start=1):
            message += (
                f"{index}. {match['time']} | {match['name']}\n"
                f"Lig: {match['league']}\n"
                f"İddaa kodu: {match['iddaa']}\n"
                f"Sıra: {match['order']}\n\n"
            )

        if not matches:
            message += "İddaa kodu bulunan maç bulunamadı."

        await update.message.reply_text(message[:4000])

    except Exception as error:
        await update.message.reply_text(
            f"❌ HATA\n\n{str(error)[:2000]}"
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
