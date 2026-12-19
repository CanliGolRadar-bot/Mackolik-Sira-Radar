
import os
import logging
import requests

from datetime import datetime, timedelta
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


def maclari_getir(tarih):
    params = {
        "sports[]": "Soccer",
        "matchDate": tarih.strftime("%Y-%m-%d")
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

    maclar = []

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

        maclar.append({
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

    return len(matches_data), maclar


def siralamalari_olustur(maclar):
    lig = sorted(
        maclar,
        key=lambda x: (
            x["order"] is None,
            x["order"] if x["order"] is not None else 0
        )
    )

    saat = sorted(
        [m for m in maclar if m["datetime"] is not None],
        key=lambda x: x["datetime"]
    )

    saat07 = [
        m for m in saat
        if m["datetime"].hour >= 7
    ]

    return lig, saat, saat07


def gunluk_sira_haritasi(liste):
    siralar = {}
    onceki_tarih = None
    sira = 0

    for match in liste:
        tarih = match["datetime"].date()

        if tarih != onceki_tarih:
            sira = 0
            onceki_tarih = tarih

        sira += 1
        siralar[match["id"]] = sira

    return siralar


def mackolik_listeleri():
    now = datetime.now(ISTANBUL)
    total, maclar = maclari_getir(now.date())

    lig, saat, saat07 = siralamalari_olustur(maclar)

    lig_sira = {
        m["id"]: i for i, m in enumerate(lig, 1)
    }

    saat_sira = gunluk_sira_haritasi(saat)
    saat07_sira = gunluk_sira_haritasi(saat07)

    adaylar = []

    for match in lig:
        if match["result"] not in ("2/1", "1/2"):
            continue

        adaylar.append({
            **match,
            "lig_sira": lig_sira.get(match["id"], "-"),
            "saat_sira": saat_sira.get(match["id"], "-"),
            "saat07_sira": saat07_sira.get(match["id"], "-")
        })

    return (
        total,
        len(lig),
        lig,
        saat,
        saat07,
        adaylar,
        now
    )


def araliklari_bul(liste, liste_adi, now):
    bulunanlar = {}

    for sira in range(2, len(liste)):
        onceki = liste[sira - 2]
        match = liste[sira - 1]
        sonraki = liste[sira]

        if onceki["result"] not in ("2/1", "1/2"):
            continue

        if sonraki["result"] not in ("2/1", "1/2"):
            continue

        if match["datetime"] is None or match["datetime"] <= now:
            continue

        match_id = match["id"]

        if match_id not in bulunanlar:
            bulunanlar[match_id] = {
                **match,
                "araliklar": []
            }

        bulunanlar[match_id]["araliklar"].append(
            f"{liste_adi}: {sira - 1} - {sira + 1} "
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
        "/aralik - Tam bir sıra boşluğunu dolduran maçlar\n"
        "/eslesme - Üç sıralamadan ikisi eşleşen maçlar\n"
        "/3luk - Son üç günün sıralama boşlukları\n"
        "/2li - Çapraz sıra eşleşmeleri"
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
            "🔍 TAM ARALIĞI DOLDURAN BAŞLAMAMIŞ MAÇ BULUNAMADI."
        )
        return

    saat_sira = gunluk_sira_haritasi(saat)
    saat07_sira = gunluk_sira_haritasi(saat07)

    lig_sira = {
        m["id"]: i for i, m in enumerate(lig, 1)
    }

    for match in bulunanlar.values():
        match["saat_sira"] = saat_sira.get(match["id"], "-")
        match["saat07_sira"] = saat07_sira.get(match["id"], "-")
        match["lig_sira"] = lig_sira.get(match["id"], "-")

    sirali_maclar = sorted(
        bulunanlar.values(),
        key=lambda x: x["datetime"]
    )

    lines = [
        "🔎 TAM ARALIK RADAR",
        f"Tam boşluğu dolduran başlamamış maç: {len(sirali_maclar)}",
        ""
    ]

    for match in sirali_maclar:
        lines.append(
            f"🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"⏱ Saat sırası: {match['saat_sira']}\n"
            f"🕖 Saat 07 sırası: {match['saat07_sira']}\n"
            f"🏆 Lig sırası: {match['lig_sira']}\n"
            f"📌 Tam doldurulan boşluk:\n"
            f"{chr(10).join(match['araliklar'])}"
        )

    await mesaj_gonder(update, lines)


async def eslesme(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, adaylar, now = result

    saat_sira = gunluk_sira_haritasi(saat)
    saat07_sira = gunluk_sira_haritasi(saat07)

    lig_sira = {
        m["id"]: i for i, m in enumerate(lig, 1)
    }

    bulunanlar = []

    for match in lig:
        if match["datetime"] is None or match["datetime"] <= now:
            continue

        match_id = match["id"]

        siralar = [
            ("Saat", saat_sira.get(match_id)),
            ("Saat 07", saat07_sira.get(match_id)),
            ("Lig", lig_sira.get(match_id))
        ]

        eslesenler = []

        for i in range(len(siralar)):
            for j in range(i + 1, len(siralar)):
                ad1, sira1 = siralar[i]
                ad2, sira2 = siralar[j]

                if sira1 is not None and sira2 is not None:
                    if sira1 == sira2:
                        eslesenler.append(
                            f"{ad1} = {ad2}: {sira1}"
                        )

        if eslesenler:
            bulunanlar.append({
                **match,
                "saat_sira": saat_sira.get(match_id, "-"),
                "saat07_sira": saat07_sira.get(match_id, "-"),
                "lig_sira": lig_sira.get(match_id, "-"),
                "eslesenler": eslesenler
            })

    if not bulunanlar:
        await update.message.reply_text(
            "🔍 ÜÇ SIRADAN İKİSİ EŞLEŞEN BAŞLAMAMIŞ MAÇ BULUNAMADI."
        )
        return

    bulunanlar.sort(key=lambda x: x["datetime"])

    lines = [
        "🎯 SIRA EŞLEŞME RADAR",
        f"Eşleşen başlamamış maç: {len(bulunanlar)}",
        ""
    ]

    for match in bulunanlar:
        lines.append(
            f"🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"⏱ Saat sırası: {match['saat_sira']}\n"
            f"🕖 Saat 07 sırası: {match['saat07_sira']}\n"
            f"🏆 Lig sırası: {match['lig_sira']}\n"
            f"✅ Eşleşme:\n"
            f"{chr(10).join(match['eslesenler'])}"
        )

    await mesaj_gonder(update, lines)


# 2LI: SAAT 07 VE LIG CAPRAZ SIRA ESLESMESI
async def ikili(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, adaylar, now = result

    lig_sira = {
        m["id"]: i for i, m in enumerate(lig, 1)
    }

    saat07_sira = gunluk_sira_haritasi(saat07)

    # Sadece başlamamış maçları al.
    baslamamis_lig = {
        m["id"]: m
        for m in lig
        if m["datetime"] is not None and m["datetime"] > now
    }

    baslamamis_saat07 = {
        m["id"]: m
        for m in saat07
        if m["datetime"] is not None and m["datetime"] > now
    }

    # Lig sırasına göre başlamamış maçları bul.
    lig_sira_eslesmesi = {}

    for match_id, match in baslamamis_lig.items():
        sira = lig_sira.get(match_id)

        if sira is not None:
            lig_sira_eslesmesi[sira] = match

    bulunan_ciftler = []
    kontrol_edilenler = set()

    # Saat 07 listesindeki maçları başlangıç noktası yap.
    for a_id, a_mac in baslamamis_saat07.items():

        a_saat07 = saat07_sira.get(a_id)
        a_lig = lig_sira.get(a_id)

        if a_saat07 is None or a_lig is None:
            continue

        # A maçının Saat 07 sırası, B maçının Lig sırasına eşit olmalı.
        b_mac = lig_sira_eslesmesi.get(a_saat07)

        if b_mac is None:
            continue

        b_id = b_mac["id"]

        # Aynı maç kendisiyle eşleşemez.
        if a_id == b_id:
            continue

        # B maçının Saat 07 sırası, A maçının Lig sırasına eşit olmalı.
        b_saat07 = saat07_sira.get(b_id)

        if b_saat07 != a_lig:
            continue

        # Aynı çifti iki kez göstermemek için.
        cift_anahtari = tuple(sorted((a_id, b_id)))

        if cift_anahtari in kontrol_edilenler:
            continue

        kontrol_edilenler.add(cift_anahtari)

        bulunan_ciftler.append({
            "saat07_mac": a_mac,
            "lig_mac": b_mac,
            "saat07_sira": a_saat07,
            "saat07_mac_lig_sira": a_lig,
            "lig_mac_saat07_sira": b_saat07,
            "lig_sira": lig_sira.get(b_id)
        })

    if not bulunan_ciftler:
        await update.message.reply_text(
            "🔍 ÇAPRAZ SIRA EŞLEŞMESİ BULUNAMADI."
        )
        return

    bulunan_ciftler.sort(
        key=lambda x: x["saat07_mac"]["datetime"]
    )

    lines = [
        "🔁 2Lİ ÇAPRAZ SIRA RADAR",
        f"Bulunan eşleşme çifti: {len(bulunan_ciftler)}",
        ""
    ]

    for no, cift in enumerate(bulunan_ciftler, 1):
        a = cift["saat07_mac"]
        b = cift["lig_mac"]

        lines.append(
            f"🔗 EŞLEŞME {no}\n\n"
            f"🕖 SAAT 07 MAÇI\n"
            f"🏟 {a['name']}\n"
            f"📅 {a['date']}  🕒 {a['time']}\n"
            f"🕖 Saat 07 sırası: {cift['saat07_sira']}\n"
            f"🏆 Lig sırası: {cift['saat07_mac_lig_sira']}\n\n"
            f"🏆 LİG MAÇI\n"
            f"🏟 {b['name']}\n"
            f"📅 {b['date']}  🕒 {b['time']}\n"
            f"🕖 Saat 07 sırası: {cift['lig_mac_saat07_sira']}\n"
            f"🏆 Lig sırası: {cift['lig_sira']}\n\n"
            f"✅ Çapraz eşleşme: "
            f"{cift['saat07_sira']} = {cift['lig_sira']} | "
            f"{cift['saat07_mac_lig_sira']} = "
            f"{cift['lig_mac_saat07_sira']}"
        )

    await mesaj_gonder(update, lines)


# 3LUK: 2 GUN ONCE + DUN + BUGUN
async def uc_luk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(ISTANBUL)

    iki_gun_once = now.date() - timedelta(days=2)
    dun = now.date() - timedelta(days=1)
    bugun = now.date()

    try:
        _, iki_gun_maclar = maclari_getir(iki_gun_once)
        _, dun_maclar = maclari_getir(dun)
        _, bugun_maclar = maclari_getir(bugun)

    except Exception as error:
        await update.message.reply_text(
            f"❌ 3 GÜNLÜK VERİ HATASI\n\n{str(error)[:1500]}"
        )
        return

    iki_gun_lig, iki_gun_saat, iki_gun_saat07 = (
        siralamalari_olustur(iki_gun_maclar)
    )

    dun_lig, dun_saat, dun_saat07 = (
        siralamalari_olustur(dun_maclar)
    )

    bugun_lig, bugun_saat, bugun_saat07 = (
        siralamalari_olustur(bugun_maclar)
    )

    gunluk_listeler = {
        "Saat": (iki_gun_saat, dun_saat, bugun_saat),
        "Saat 07": (iki_gun_saat07, dun_saat07, bugun_saat07),
        "Lig": (iki_gun_lig, dun_lig, bugun_lig)
    }

    bulunanlar = {}

    diagnostics = {}

    for liste_adi, (iki_gun_liste, dun_liste, bugun_liste) in gunluk_listeler.items():

        iki_gun_ref = {}
        dun_ref = {}

        for sira, match in enumerate(iki_gun_liste, 1):
            if match["result"] in ("2/1", "1/2"):
                iki_gun_ref[sira] = match

        for sira, match in enumerate(dun_liste, 1):
            if match["result"] in ("2/1", "1/2"):
                dun_ref[sira] = match

        aday_sayisi = 0
        tek_taraf_eslesme = 0
        tam_eslesme = 0

        for sira, match in enumerate(bugun_liste, 1):

            if match["datetime"] is None or match["datetime"] <= now:
                continue

            aday_sayisi += 1

            iki_gun_alt = iki_gun_ref.get(sira - 1)
            iki_gun_ust = iki_gun_ref.get(sira + 1)

            dun_alt = dun_ref.get(sira - 1)
            dun_ust = dun_ref.get(sira + 1)

            iki_gun_var = bool(iki_gun_alt or iki_gun_ust)
            dun_var = bool(dun_alt or dun_ust)

            if iki_gun_var or dun_var:
                tek_taraf_eslesme += 1

            eslesme = None

            if iki_gun_alt and dun_ust:
                eslesme = (
                    sira - 1,
                    iki_gun_alt,
                    sira + 1,
                    dun_ust
                )

            elif iki_gun_ust and dun_alt:
                eslesme = (
                    sira + 1,
                    iki_gun_ust,
                    sira - 1,
                    dun_alt
                )

            if not eslesme:
                continue

            tam_eslesme += 1

            iki_gun_sira, iki_gun_mac, dun_sira, dun_mac = eslesme

            match_id = match["id"]

            if match_id not in bulunanlar:
                bulunanlar[match_id] = {
                    **match,
                    "eslesmeler": []
                }

            bulunanlar[match_id]["eslesmeler"].append(
                f"{liste_adi}: "
                f"2 gün önce {iki_gun_sira} ({iki_gun_mac['result']}) + "
                f"Dün {dun_sira} ({dun_mac['result']}) "
                f"→ Bugün {sira}"
            )

        diagnostics[liste_adi] = {
            "iki_gun_sira": len(iki_gun_ref),
            "dun_sira": len(dun_ref),
            "bugun_aday": aday_sayisi,
            "tek_taraf": tek_taraf_eslesme,
            "tam": tam_eslesme,
            "iki_gun_konumlar": iki_gun_ref,
            "dun_konumlar": dun_ref
        }

    if not bulunanlar:
        lines = [
            "🔍 3 GÜNLÜK TARAMA TEŞHİSİ",
            "Bugün tam boşluğu dolduran maç bulunamadı.",
            "",
            f"2 gün önce ({iki_gun_once.strftime('%d.%m')}): {len(iki_gun_maclar)} iddaa maçı",
            f"Dün ({dun.strftime('%d.%m')}): {len(dun_maclar)} iddaa maçı",
            f"Bugün ({bugun.strftime('%d.%m')}): {len(bugun_maclar)} iddaa maçı",
            ""
        ]

        for liste_adi, bilgi in diagnostics.items():
            iki_gun_konum = bilgi["iki_gun_konumlar"]
            dun_konum = bilgi["dun_konumlar"]

            iki_gun_detay = [
                f"{sira}:{mac['result']}"
                for sira, mac in iki_gun_konum.items()
            ]

            dun_detay = [
                f"{sira}:{mac['result']}"
                for sira, mac in dun_konum.items()
            ]

            lines.append(
                f"📊 {liste_adi}\n"
                f"2 gün önce 2/1-1/2: {bilgi['iki_gun_sira']}\n"
                f"Sıralar: {', '.join(iki_gun_detay[:30]) or 'Yok'}\n"
                f"Dün 2/1-1/2: {bilgi['dun_sira']}\n"
                f"Sıralar: {', '.join(dun_detay[:30]) or 'Yok'}\n"
                f"Bugün başlamamış aday: {bilgi['bugun_aday']}\n"
                f"En az bir tarafı eşleşen aday: {bilgi['tek_taraf']}\n"
                f"Tam eşleşme: {bilgi['tam']}"
            )

        await mesaj_gonder(update, lines)
        return

    bugun_lig_sira = {
        m["id"]: i for i, m in enumerate(bugun_lig, 1)
    }

    bugun_saat_sira = {
        m["id"]: i for i, m in enumerate(bugun_saat, 1)
    }

    bugun_saat07_sira = {
        m["id"]: i for i, m in enumerate(bugun_saat07, 1)
    }

    sirali = sorted(
        bulunanlar.values(),
        key=lambda x: x["datetime"]
    )

    lines = [
        "🔎 3LÜK RADAR",
        f"Bugün bulunan maç: {len(sirali)}",
        f"Tarama: {iki_gun_once.strftime('%d.%m')} - "
        f"{dun.strftime('%d.%m')} - "
        f"{bugun.strftime('%d.%m')}",
        ""
    ]

    for match in sirali:
        match_id = match["id"]

        lines.append(
            f"🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"⏱ Bugün saat sırası: "
            f"{bugun_saat_sira.get(match_id, '-')}\n"
            f"🕖 Bugün saat 07 sırası: "
            f"{bugun_saat07_sira.get(match_id, '-')}\n"
            f"🏆 Bugün lig sırası: "
            f"{bugun_lig_sira.get(match_id, '-')}\n"
            f"✅ Eşleşmeler:\n"
            f"{chr(10).join(match['eslesmeler'])}"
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
    app.add_handler(CommandHandler("eslesme", eslesme))
    app.add_handler(CommandHandler("3luk", uc_luk))
    app.add_handler(CommandHandler("2li", ikili))

    app.run_polling()


if __name__ == "__main__":
    main()
