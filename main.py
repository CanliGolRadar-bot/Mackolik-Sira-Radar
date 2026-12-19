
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


def mackolik_listeleri():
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
        if match.get("iddaaCode") is None:
            continue

        timestamp = match.get("mstUtc")

        if timestamp:
            match_datetime = datetime.fromtimestamp(
                timestamp / 1000,
                ISTANBUL
            )
            match_time = match_datetime.strftime("%H:%M")
            match_date = match_datetime.strftime("%d.%m")
        else:
            match_datetime = None
            match_time = "--:--"
            match_date = ""

        competition = competitions.get(
            match.get("competitionId"), {}
        )

        iddaa_matches.append({
            "name": match.get("matchName", "Bilinmeyen maç"),
            "league": competition.get("name", "Lig bilinmiyor"),
            "time": match_time,
            "date": match_date,
            "datetime": match_datetime,
            "iddaa": match.get("iddaaCode"),
            "order": match.get("sortOrder")
        })

    # 1. Maçkolik'in gönderdiği mevcut sıralama
    lig_listesi = sorted(
        iddaa_matches,
        key=lambda x: (
            x["order"] is None,
            x["order"] if x["order"] is not None else 0
        )
    )

    # 2. 00:00'dan itibaren saat sıralaması
    saat_listesi = sorted(
        [m for m in iddaa_matches if m["datetime"] is not None],
        key=lambda x: x["datetime"]
    )

    # 3. 07:00 ve sonrasındaki maçlar
    saat_07_listesi = [
        m for m in saat_listesi
        if m["datetime"].hour >= 7
    ]

    return len(matches_data), lig_listesi, saat_listesi, saat_07_listesi


def liste_mesaji(baslik, maclar):
    lines = [
        f"⚽ {baslik}",
        f"Toplam maç: {len(maclar)}",
        ""
    ]

    for index, match in enumerate(maclar, start=1):
        lines.append(
            f"{index}. {match['date']} {match['time']} | "
            f"{match['name']}\n"
            f"Lig: {match['league']} | "
            f"İddaa: {match['iddaa']}"
        )

    return "\n\n".join(lines)


async def mesaj_gonder(update, baslik, maclar):
    message = liste_mesaji(baslik, maclar)

    # Telegram mesaj sınırına göre parçalara ayır
    parcalar = []
    current = ""

    for line in message.split("\n\n"):
        if len(current) + len(line) + 2 > 3800:
            parcalar.append(current)
            current = line
        else:
            current = current + "\n\n" + line if current else line

    if current:
        parcalar.append(current)

    for parca in parcalar:
        await update.message.reply_text(parca)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - Veri bağlantısını kontrol et\n"
        "/lig - Lig sıralaması\n"
        "/saat - 00:00 saat sıralaması\n"
        "/saat07 - 07:00 ve sonrası\n"
        "/listeler - Üç listeyi birlikte gönder"
    )


async def verileri_al(update):
    try:
        return mackolik_listeleri()
    except Exception as error:
        await update.message.reply_text(
            f"❌ MAÇKOLİK HATASI\n\n{str(error)[:1500]}"
        )
        return None


async def test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)
    if result is None:
        return

    total, lig, saat, saat07 = result

    await update.message.reply_text(
        "✅ MACKOLİK BAĞLANTISI BAŞARILI\n\n"
        f"Toplam maç kaydı: {total}\n"
        f"İddaa kodlu maç: {len(lig)}\n"
        f"Lig listesi: {len(lig)}\n"
        f"00:00 listesi: {len(saat)}\n"
        f"07:00 sonrası: {len(saat07)}"
    )


async def lig(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)
    if result is None:
        return

    await mesaj_gonder(update, "İDDAA - LİG SIRALAMASI", result[1])


async def saat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)
    if result is None:
        return

    await mesaj_gonder(update, "İDDAA - 00:00 SAAT SIRALAMASI", result[2])


async def saat07(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)
    if result is None:
        return

    await mesaj_gonder(update, "İDDAA - 07:00 VE SONRASI", result[3])


async def listeler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)
    if result is None:
        return

    await update.message.reply_text(
        "📊 ÜÇ LİSTE HAZIR\n\n"
        f"1. Lig sıralaması: {len(result[1])} maç\n"
        f"2. 00:00 sıralaması: {len(result[2])} maç\n"
        f"3. 07:00 sonrası: {len(result[3])} maç"
    )

    await mesaj_gonder(update, "1 - LİG SIRALAMASI", result[1])
    await mesaj_gonder(update, "2 - 00:00 SIRALAMASI", result[2])
    await mesaj_gonder(update, "3 - 07:00 SONRASI", result[3])


def main():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN değişkeni eksik.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("test", test))
    app.add_handler(CommandHandler("lig", lig))
    app.add_handler(CommandHandler("saat", saat))
    app.add_handler(CommandHandler("saat07", saat07))
    app.add_handler(CommandHandler("listeler", listeler))

    app.run_polling()


if __name__ == "__main__":
    main()
