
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


def sayi_degeri(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def mac_sonucu(match):
    score = match.get("score") or {}
    ht = score.get("ht") or {}

    ht_home = sayi_degeri(ht.get("home"))
    ht_away = sayi_degeri(ht.get("away"))
    ft_home = sayi_degeri(score.get("home"))
    ft_away = sayi_degeri(score.get("away"))

    if None in (ht_home, ht_away, ft_home, ft_away):
        return None

    state = str(match.get("state", "")).lower()

    # Canlı veya henüz başlamamış maçları ele
    devam_eden = (
        "live", "playing", "inprogress", "in_progress",
        "prematch", "scheduled", "notstarted", "not_started",
        "upcoming"
    )

    if any(x in state.replace(" ", "") for x in devam_eden):
        return None

    # 2/1: Devre arası deplasman önde, maç sonu ev sahibi kazanır
    if ht_away > ht_home and ft_home > ft_away:
        return "2/1"

    # 1/2: Devre arası ev sahibi önde, maç sonu deplasman kazanır
    if ht_home > ht_away and ft_away > ft_home:
        return "1/2"

    return None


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

    for match_id, match in matches_data.items():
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
            "id": str(match_id),
            "name": match.get("matchName", "Bilinmeyen maç"),
            "league": competition.get("name", "Lig bilinmiyor"),
            "time": match_time,
            "date": match_date,
            "datetime": match_datetime,
            "iddaa": match.get("iddaaCode"),
            "order": match.get("sortOrder"),
            "result": mac_sonucu(match)
        })

    # 1. Lig sırası
    lig_listesi = sorted(
        iddaa_matches,
        key=lambda x: (
            x["order"] is None,
            x["order"] if x["order"] is not None else 0
        )
    )

    # 2. 00:00'dan itibaren saat sırası
    saat_listesi = sorted(
        [m for m in iddaa_matches if m["datetime"] is not None],
        key=lambda x: x["datetime"]
    )

    # 3. 07:00 ve sonrası
    saat_07_listesi = [
        m for m in saat_listesi
        if m["datetime"].hour >= 7
    ]

    # Her listedeki sıra numaralarını eşleştir
    lig_sira = {
        m["id"]: i for i, m in enumerate(lig_listesi, 1)
    }

    saat_sira = {
        m["id"]: i for i, m in enumerate(saat_listesi, 1)
    }

    saat07_sira = {
        m["id"]: i for i, m in enumerate(saat_07_listesi, 1)
    }

    adaylar = []

    for match in lig_listesi:
        if match["result"] not in ("2/1", "1/2"):
            continue

        adaylar.append({
            **match,
            "lig_sira": lig_sira.get(match["id"], "-"),
            "saat_sira": saat_sira.get(match["id"], "-"),
            "saat07_sira": saat07_sira.get(match["id"], "-")
        })

    return len(matches_data), len(lig_listesi), adaylar


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - Veri bağlantısını kontrol et\n"
        "/adaylar - 2/1 ve 1/2 biten maçları göster"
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

    total, iddaa_total, adaylar = result

    await update.message.reply_text(
        "✅ MACKOLİK BAĞLANTISI BAŞARILI\n\n"
        f"Toplam maç kaydı: {total}\n"
        f"İddaa kodlu maç: {iddaa_total}\n"
        f"2/1 ve 1/2 aday sayısı: {len(adaylar)}"
    )


async def adaylar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, maclar = result

    if not maclar:
        await update.message.reply_text(
            "🔍 BUGÜN 2/1 VEYA 1/2 BİTEN MAÇ BULUNAMADI."
        )
        return

    lines = [
        "⚽ 2/1 - 1/2 MAÇ RADAR",
        f"Bulunan maç: {len(maclar)}",
        ""
    ]

    for match in maclar:
        lines.append(
            f"🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"🔄 HT/FT: {match['result']}\n"
            f"⏱ Saat sırası: {match['saat_sira']}\n"
            f"🕖 Saat 07 sırası: {match['saat07_sira']}\n"
            f"🏆 Lig sırası: {match['lig_sira']}"
        )

    current = ""

    for line in lines:
        if len(current) + len(line) + 2 > 3800:
            await update.message.reply_text(current)
            current = line
        else:
            current = current + "\n\n" + line if current else line

    if current:
        await update.message.reply_text(current)


def main():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN değişkeni eksik.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("test", test))
    app.add_handler(CommandHandler("adaylar", adaylar))

    app.run_polling()


if __name__ == "__main__":
    main()
