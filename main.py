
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

    state = str(match.get("state", "")).lower().replace(" ", "")

    devam_eden = (
        "live", "playing", "inprogress", "in_progress",
        "prematch", "scheduled", "notstarted",
        "not_started", "upcoming"
    )

    if any(x in state for x in devam_eden):
        return None

    if ht_away > ht_home and ft_home > ft_away:
        return "2/1"

    if ht_home > ht_away and ft_away > ft_home:
        return "1/2"

    return None


def mackolik_listeleri():
    now = datetime.now(ISTANBUL)
    today = now.strftime("%Y-%m-%d")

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

    # 1. Lig sıralaması
    lig_listesi = sorted(
        iddaa_matches,
        key=lambda x: (
            x["order"] is None,
            x["order"] if x["order"] is not None else 0
        )
    )

    # 2. 00:00 saat sıralaması
    saat_listesi = sorted(
        [m for m in iddaa_matches if m["datetime"] is not None],
        key=lambda x: x["datetime"]
    )

    # 3. 07:00 ve sonrası
    saat_07_listesi = [
        m for m in saat_listesi
        if m["datetime"].hour >= 7
    ]

    # Üç listedeki sıra numaralarını eşleştir
    lig_sira = {
        m["id"]: i for i, m in enumerate(lig_listesi, 1)
    }

    saat_sira = {
        m["id"]: i for i, m in enumerate(saat_listesi, 1)
    }

    saat07_sira = {
        m["id"]: i for i, m in enumerate(saat_07_listesi, 1)
    }

    # Geçmiş 2/1 ve 1/2 maçları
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

    return (
        len(matches_data),
        len(lig_listesi),
        lig_listesi,
        saat_listesi,
        saat_07_listesi,
        adaylar,
        now
    )


def araliklari_bul(liste, liste_adi, now):
    # Bu listedeki bitmiş 2/1 ve 1/2 maçlarının sıraları
    referanslar = []

    for index, match in enumerate(liste, 1):
        if match["result"] in ("2/1", "1/2"):
            referanslar.append(index)

    bulunanlar = {}

    # Referans maçların arasındaki boşlukları bul
    for i in range(len(referanslar) - 1):
        onceki = referanslar[i]
        sonraki = referanslar[i + 1]

        for sira in range(onceki + 1, sonraki):
            match = liste[sira - 1]

            # Sadece başlamamış maçlar
            if match["datetime"] is None:
                continue

            if match["datetime"] <= now:
                continue

            match_id = match["id"]

            if match_id not in bulunanlar:
                bulunanlar[match_id] = {
                    **match,
                    "araliklar": []
                }

            bulunanlar[match_id]["araliklar"].append(
                f"{liste_adi}: {onceki} - {sonraki} "
                f"(Aradaki sıra: {sira})"
            )

    return bulunanlar


async def mesaj_gonder(update, lines):
    current = ""

    for line in lines:
        if len(current) + len(line) + 2 > 3800:
            await update.message.reply_text(current)
            current = line
        else:
            current = current + "\n\n" + line if current else line

    if current:
        await update.message.reply_text(current)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - Veri bağlantısı\n"
        "/adaylar - Bitmiş 2/1 ve 1/2 maçları\n"
        "/aralik - Aradaki boşlukları dolduran başlamamış maçlar"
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

    total, iddaa_total, lig, saat, saat07, adaylar, now = result

    await update.message.reply_text(
        "✅ MACKOLİK BAĞLANTISI BAŞARILI\n\n"
        f"Toplam maç kaydı: {total}\n"
        f"İddaa kodlu maç: {iddaa_total}\n"
        f"2/1 ve 1/2 maç sayısı: {len(adaylar)}"
    )


async def adaylar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, maclar, now = result

    if not maclar:
        await update.message.reply_text(
            "Bugün 2/1 veya 1/2 biten maç bulunamadı."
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

    await mesaj_gonder(update, lines)


async def aralik(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, adaylar, now = result

    # Her sıralamada boşlukları ayrı ayrı ara
    bulunanlar = {}

    listeler = [
        ("Saat", saat),
        ("Saat 07", saat07),
        ("Lig", lig)
    ]

    for liste_adi, liste in listeler:
        sonuc = araliklari_bul(liste, liste_adi, now)

        for match_id, match in sonuc.items():
            if match_id not in bulunanlar:
                bulunanlar[match_id] = match
            else:
                bulunanlar[match_id]["araliklar"].extend(
                    match["araliklar"]
                )

    if not bulunanlar:
        await update.message.reply_text(
            "🔍 ARADAKİ BOŞLUKLARDA BAŞLAMAMIŞ MAÇ BULUNAMADI."
        )
        return

    # Maçın üç listedeki gerçek sıra numaraları
    for match in bulunanlar.values():
        match["saat_sira"] = next(
            (i for i, m in enumerate(saat, 1)
             if m["id"] == match["id"]), "-"
        )

        match["saat07_sira"] = next(
            (i for i, m in enumerate(saat07, 1)
             if m["id"] == match["id"]), "-"
        )

        match["lig_sira"] = next(
            (i for i, m in enumerate(lig, 1)
             if m["id"] == match["id"]), "-"
        )

    sirali_maclar = sorted(
        bulunanlar.values(),
        key=lambda x: x["datetime"]
    )

    lines = [
        "🔎 ARALIK RADAR",
        f"Aralığı dolduran başlamamış maç: {len(sirali_maclar)}",
        ""
    ]

    for match in sirali_maclar:
        aralik_metni = "\n".join(match["araliklar"])

        lines.append(
            f"🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"⏱ Saat sırası: {match['saat_sira']}\n"
            f"🕖 Saat 07 sırası: {match['saat07_sira']}\n"
            f"🏆 Lig sırası: {match['lig_sira']}\n"
            f"📌 Bulunduğu boşluk:\n{aralik_metni}"
        )

    await mesaj_gonder(update, lines)


def main():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN değişkeni eksik.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("test", test))
    app.add_handler(CommandHandler("adaylar", adaylar))
    app.add_handler(CommandHandler("aralik", aralik))

    app.run_polling()


if __name__ == "__main__":
    main()
