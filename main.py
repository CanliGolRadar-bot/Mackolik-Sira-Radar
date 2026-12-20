
import os
import logging
import requests
import sqlite3
import asyncio
from contextlib import contextmanager

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

MACKOLIK_URL = (
    "https://www.mackolik.com/perform/p0/ajax/components/"
    "competition/livescores/json"
)

ISTANBUL = ZoneInfo("Europe/Istanbul")


# Sıra kayıtları Railway kalıcı diskinde tutulur.
RANK_DB_PATH = os.getenv("RANK_DB_PATH", "/data/rank_snapshots.sqlite3")


@contextmanager
def veritabani_baglantisi():
    klasor = os.path.dirname(RANK_DB_PATH)
    if klasor:
        os.makedirs(klasor, exist_ok=True)

    conn = sqlite3.connect(RANK_DB_PATH, timeout=30)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rank_snapshots (
                match_date TEXT NOT NULL,
                list_type TEXT NOT NULL,
                match_id TEXT NOT NULL,
                rank_no INTEGER NOT NULL,
                PRIMARY KEY (match_date, list_type, match_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cycle_captures (
                cycle_start TEXT PRIMARY KEY,
                captured_at TEXT NOT NULL
            )
        """)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def sira_haritasi_olustur(liste):
    return {
        match["id"]: sira
        for sira, match in enumerate(liste, 1)
    }


def dongu_baslangici(tarih):
    # Cuma ve Salı 00:00 başlangıçlı kayıt dönemleri.
    cuma = tarih - timedelta(days=(tarih.weekday() - 4) % 7)
    sali = tarih - timedelta(days=(tarih.weekday() - 1) % 7)
    return max(cuma, sali)


def dongu_tarihleri(baslangic):
    gun_sayisi = 4 if baslangic.weekday() == 4 else 3
    return [
        baslangic + timedelta(days=i)
        for i in range(gun_sayisi)
    ]


def dongu_kayitli_mi(baslangic):
    with veritabani_baglantisi() as conn:
        row = conn.execute(
            "SELECT 1 FROM cycle_captures WHERE cycle_start = ?",
            (baslangic.isoformat(),)
        ).fetchone()
    return row is not None


def gun_siralarini_kaydet(tarih, maclar):
    lig, saat, saat07 = siralamalari_olustur(maclar)
    haritalar = {
        "lig": sira_haritasi_olustur(lig),
        "saat": sira_haritasi_olustur(saat),
        "saat07": sira_haritasi_olustur(saat07),
        "ters_saat": sira_haritasi_olustur(list(reversed(saat)))
    }

    tarih_str = tarih.isoformat()
    with veritabani_baglantisi() as conn:
        conn.execute(
            "DELETE FROM rank_snapshots WHERE match_date = ?",
            (tarih_str,)
        )
        for liste_tipi, harita in haritalar.items():
            conn.executemany(
                """INSERT INTO rank_snapshots
                   (match_date, list_type, match_id, rank_no)
                   VALUES (?, ?, ?, ?)""",
                [
                    (tarih_str, liste_tipi, match_id, rank_no)
                    for match_id, rank_no in harita.items()
                ]
            )


def donguyu_kaydet(baslangic):
    logging.info("Sıra arşivi alınıyor: %s", baslangic.isoformat())
    for tarih in dongu_tarihleri(baslangic):
        _, maclar = maclari_getir(tarih)
        gun_siralarini_kaydet(tarih, maclar)

    with veritabani_baglantisi() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO cycle_captures
               (cycle_start, captured_at) VALUES (?, ?)""",
            (
                baslangic.isoformat(),
                datetime.now(ISTANBUL).isoformat()
            )
        )
    logging.info("Sıra arşivi tamamlandı: %s", baslangic.isoformat())


def aktif_donguyu_gerekirse_kaydet():
    baslangic = dongu_baslangici(datetime.now(ISTANBUL).date())
    if not dongu_kayitli_mi(baslangic):
        try:
            donguyu_kaydet(baslangic)
        except Exception:
            logging.exception(
                "Eksik sıra arşivi oluşturulamadı: %s",
                baslangic.isoformat()
            )


def siralama_haritasi_getir(tarih, liste, liste_tipi):
    tarih_str = tarih.isoformat()

    with veritabani_baglantisi() as conn:
        rows = conn.execute(
            """SELECT match_id, rank_no FROM rank_snapshots
               WHERE match_date = ? AND list_type = ?""",
            (tarih_str, liste_tipi)
        ).fetchall()

        harita = {
            str(match_id): int(rank_no)
            for match_id, rank_no in rows
        }

        # Arşivden sonra eklenen maçlar mevcut sıralamayı kaydırmaz;
        # listenin sonuna yeni sıra numarası alırlar.
        eksikler = [
            match for match in liste
            if match["id"] not in harita
        ]
        sonraki_sira = max(harita.values(), default=0) + 1

        for match in eksikler:
            harita[match["id"]] = sonraki_sira
            conn.execute(
                """INSERT OR IGNORE INTO rank_snapshots
                   (match_date, list_type, match_id, rank_no)
                   VALUES (?, ?, ?, ?)""",
                (tarih_str, liste_tipi, match["id"], sonraki_sira)
            )
            sonraki_sira += 1

    return harita


def sabit_siralamalari_uygula(tarih, lig, saat, saat07):
    haritalar = {
        "lig": siralama_haritasi_getir(tarih, lig, "lig"),
        "saat": siralama_haritasi_getir(tarih, saat, "saat"),
        "saat07": siralama_haritasi_getir(tarih, saat07, "saat07")
    }

    lig.sort(key=lambda m: haritalar["lig"].get(m["id"], 10**9))
    saat.sort(key=lambda m: haritalar["saat"].get(m["id"], 10**9))
    saat07.sort(key=lambda m: haritalar["saat07"].get(m["id"], 10**9))
    return haritalar


def sonraki_kayit_zamani(simdi):
    adaylar = []
    for offset in range(0, 9):
        tarih = simdi.date() + timedelta(days=offset)
        if tarih.weekday() in (1, 4):
            aday = datetime.combine(tarih, datetime.min.time(), tzinfo=ISTANBUL)
            if aday > simdi:
                adaylar.append(aday)
    return min(adaylar)


async def sira_arsiv_zamanlayici(application):
    while True:
        simdi = datetime.now(ISTANBUL)
        hedef = sonraki_kayit_zamani(simdi)
        await asyncio.sleep(max(1, (hedef - simdi).total_seconds()))

        # API geçici olarak cevap vermezse aynı arşivi 15 dakikada
        # bir yeniden dene; haftalık pencereyi kaçırma.
        while not dongu_kayitli_mi(hedef.date()):
            try:
                await asyncio.to_thread(donguyu_kaydet, hedef.date())
            except Exception:
                logging.exception("Zamanlanmış sıra arşivi başarısız; 15 dakika sonra tekrar denenecek.")
                await asyncio.sleep(900)


HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://www.mackolik.com/",
    "Accept": "application/json, text/plain, */*"
}


def sayi_degeri(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def tarih_saat_cevir(value):
    if not value:
        return None

    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(
                value / 1000,
                tz=ZoneInfo("UTC")
            )
        else:
            dt = datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))

        return dt.astimezone(ISTANBUL)

    except (ValueError, TypeError, OverflowError):
        return None


def kayitlari_listeye_cevir(veri):
    """
    Maçkolik bazen liste, bazen sözlük döndürebiliyor.
    Sözlükteki değerleri güvenli şekilde listeye çevirir.
    """
    if isinstance(veri, list):
        return [
            item for item in veri
            if isinstance(item, dict)
        ]

    if isinstance(veri, dict):
        sonuc = []

        for key, value in veri.items():
            if isinstance(value, dict):
                kayit = dict(value)
                kayit.setdefault("id", key)
                sonuc.append(kayit)

        return sonuc

    return []


def mac_sonucu(match):
    if not isinstance(match, dict):
        return None

    score = match.get("score")

    if not isinstance(score, dict):
        return None

    ht = score.get("ht")

    if not isinstance(ht, dict):
        return None

    ht_home = sayi_degeri(ht.get("home"))
    ht_away = sayi_degeri(ht.get("away"))
    ft_home = sayi_degeri(score.get("home"))
    ft_away = sayi_degeri(score.get("away"))

    if None in (ht_home, ht_away, ft_home, ft_away):
        return None

    state = str(match.get("state") or "").lower()

    devam_durumlari = (
        "live", "playing", "inprogress", "in_progress",
        "prematch", "scheduled", "notstarted", "upcoming"
    )

    if any(durum in state for durum in devam_durumlari):
        return None

    # 2/1: Deplasman devreyi önde bitirir,
    # ev sahibi maçı kazanır.
    if ht_away > ht_home and ft_home > ft_away:
        return "2/1"

    # 1/2: Ev sahibi devreyi önde bitirir,
    # deplasman maçı kazanır.
    if ht_home > ht_away and ft_away > ft_home:
        return "1/2"

    return None


def maclari_getir(tarih):
    tarih_str = tarih.strftime("%Y-%m-%d")

    response = requests.get(
        MACKOLIK_URL,
        params={
            "sports[]": "Soccer",
            "matchDate": tarih_str
        },
        headers=HEADERS,
        timeout=30
    )

    response.raise_for_status()
    payload = response.json()

    if not isinstance(payload, dict):
        raise ValueError("Maçkolik beklenmeyen veri döndürdü.")

    data = payload.get("data", payload)

    if not isinstance(data, dict):
        raise ValueError("Maçkolik veri alanı okunamadı.")

    matches_raw = data.get("matches") or []
    competitions_raw = data.get("competitions") or []

    matches = kayitlari_listeye_cevir(matches_raw)
    competitions = kayitlari_listeye_cevir(competitions_raw)

    lig_isimleri = {}

    for competition in competitions:
        comp_id = str(competition.get("id") or "")

        if not comp_id:
            continue

        lig_isimleri[comp_id] = (
            competition.get("name")
            or competition.get("competitionName")
            or "Lig"
        )

    maclar = []

    for match in matches:
        iddaa_code = match.get("iddaaCode")

        if iddaa_code is None:
            continue

        match_id = str(
            match.get("id")
            or match.get("matchId")
            or ""
        )

        if not match_id:
            continue

        match_name = (
            match.get("matchName")
            or match.get("name")
            or "Bilinmeyen maç"
        )

        mst = match.get("mstUtc") or match.get("date")
        dt = tarih_saat_cevir(mst)

        if dt is None:
            continue

        competition_id = str(
            match.get("competitionId") or ""
        )

        league_name = (
            lig_isimleri.get(competition_id)
            or match.get("competitionName")
            or match.get("leagueName")
            or "Lig"
        )

        maclar.append({
            "id": match_id,
            "name": match_name,
            "league": league_name,
            "time": dt.strftime("%H:%M"),
            "date": dt.strftime("%d.%m"),
            "datetime": dt,
            "iddaa": iddaa_code,
            "order": sayi_degeri(match.get("sortOrder")),
            "result": mac_sonucu(match),
            "state": match.get("state")
        })

    return len(matches), maclar


def siralamalari_olustur(maclar):
    lig = sorted(
        maclar,
        key=lambda m: (
            m["order"] is None,
            m["order"] if m["order"] is not None else 999999
        )
    )

    saat = sorted(
        maclar,
        key=lambda m: m["datetime"]
    )

    saat07 = [
        m for m in saat
        if m["datetime"].hour >= 7
    ]

    return lig, saat, saat07


def gunluk_sira_haritasi(liste):
    harita = {}
    gun_siralari = {}

    for match in liste:
        gun = match["datetime"].date()

        if gun not in gun_siralari:
            gun_siralari[gun] = 0

        gun_siralari[gun] += 1
        harita[match["id"]] = gun_siralari[gun]

    return harita


def mackolik_listeleri():
    now = datetime.now(ISTANBUL)

    toplam, maclar = maclari_getir(now.date())

    lig, saat, saat07 = siralamalari_olustur(maclar)
    haritalar = sabit_siralamalari_uygula(
        now.date(), lig, saat, saat07
    )

    lig_sira = haritalar["lig"]
    saat_sira = haritalar["saat"]
    saat07_sira = haritalar["saat07"]

    adaylar = []

    for match in maclar:
        if match["result"] not in ("2/1", "1/2"):
            continue

        adaylar.append({
            **match,
            "lig_sira": lig_sira.get(match["id"], "-"),
            "saat_sira": saat_sira.get(match["id"], "-"),
            "saat07_sira": saat07_sira.get(match["id"], "-")
        })

    return (
        toplam,
        len(maclar),
        lig,
        saat,
        saat07,
        adaylar,
        now
    )


def araliklari_bul(liste, liste_adi, now):
    bulunanlar = {}

    for i in range(1, len(liste) - 1):
        onceki = liste[i - 1]
        match = liste[i]
        sonraki = liste[i + 1]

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
            f"{liste_adi}: "
            f"{i} numaralı maç; "
            f"önceki {onceki['result']}, "
            f"sonraki {sonraki['result']}"
        )

    return bulunanlar


async def mesaj_gonder(update, lines):
    mesaj = "\n".join(lines)

    while mesaj:
        if len(mesaj) <= 3800:
            await update.message.reply_text(mesaj)
            break

        kesme = mesaj.rfind("\n", 0, 3800)

        if kesme == -1:
            kesme = 3800

        await update.message.reply_text(mesaj[:kesme])
        mesaj = mesaj[kesme:].lstrip()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR\n\n"
        "/test - Veri bağlantısı\n"
        "/adaylar - Bitmiş 2/1 ve 1/2 maçları\n"
        "/aralik - Tam bir sıra boşluğunu dolduran maçlar\n"
        "/eslesme - Üç sıralamadan ikisi eşleşen maçlar\n"
        "/3luk - Son üç günün sıralama boşlukları\n"
        "/2li - Çapraz sıra eşleşmeleri\n"
        "/lig - Saat ve Saat 07 çapraz 2 sıra farkı\n"
        "/zraporu - 2/1 ve 1/2 sıra numaraları"
    )


async def verileri_al(update):
    try:
        return mackolik_listeleri()

    except Exception as error:
        logging.exception("Maçkolik veri hatası")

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
            f"✅ Boşluklar:\n"
            f"{chr(10).join(match['araliklar'])}"
        )

    await mesaj_gonder(update, lines)


async def eslesme(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, adaylar, now = result

    lig_sira = {
        m["id"]: i for i, m in enumerate(lig, 1)
    }

    saat_sira = gunluk_sira_haritasi(saat)
    saat07_sira = gunluk_sira_haritasi(saat07)

    bulunanlar = []

    for match in lig:
        if match["datetime"] is None or match["datetime"] <= now:
            continue

        match_id = match["id"]

        sira_lig = lig_sira.get(match_id)
        sira_saat = saat_sira.get(match_id)
        sira_saat07 = saat07_sira.get(match_id)

        eslesenler = []

        if sira_lig is not None and sira_saat is not None:
            if sira_lig == sira_saat:
                eslesenler.append("Lig = Saat")

        if sira_lig is not None and sira_saat07 is not None:
            if sira_lig == sira_saat07:
                eslesenler.append("Lig = Saat 07")

        if sira_saat is not None and sira_saat07 is not None:
            if sira_saat == sira_saat07:
                eslesenler.append("Saat = Saat 07")

        if eslesenler:
            bulunanlar.append((
                match,
                sira_lig,
                sira_saat,
                sira_saat07,
                eslesenler
            ))

    if not bulunanlar:
        await update.message.reply_text(
            "🔍 ÜÇ SIRALAMADAN İKİSİ EŞLEŞEN BAŞLAMAMIŞ MAÇ BULUNAMADI."
        )
        return

    lines = [
        "🔎 ÜÇLÜ SIRA EŞLEŞME RADAR",
        f"Bulunan maç: {len(bulunanlar)}",
        ""
    ]

    for match, lig_no, saat_no, saat07_no, eslesenler in bulunanlar:
        lines.append(
            f"🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"🏆 Lig sırası: {lig_no}\n"
            f"⏱ Saat sırası: {saat_no}\n"
            f"🕖 Saat 07 sırası: {saat07_no}\n"
            f"✅ Eşleşme: {', '.join(eslesenler)}"
        )

    await mesaj_gonder(update, lines)


async def ikili(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, adaylar, now = result

    lig_sira = {
        m["id"]: i for i, m in enumerate(lig, 1)
    }

    saat07_sira = {
        m["id"]: i for i, m in enumerate(saat07, 1)
    }

    lig_maclari = {
        m["id"]: m for m in lig
        if m["datetime"] is not None and m["datetime"] > now
    }

    saat07_maclari = {
        m["id"]: m for m in saat07
        if m["datetime"] is not None and m["datetime"] > now
    }

    bulunan_ciftler = []
    kullanilan = set()

    for saat07_id, a in saat07_maclari.items():
        a_saat07 = saat07_sira.get(saat07_id)
        a_lig = lig_sira.get(saat07_id)

        if a_saat07 is None or a_lig is None:
            continue

        for lig_id, b in lig_maclari.items():
            if saat07_id == lig_id:
                continue

            if (saat07_id, lig_id) in kullanilan:
                continue

            b_lig = lig_sira.get(lig_id)
            b_saat07 = saat07_sira.get(lig_id)

            if b_lig is None or b_saat07 is None:
                continue

            if a_saat07 == b_lig and a_lig == b_saat07:
                bulunan_ciftler.append({
                    "saat07_mac": a,
                    "lig_mac": b,
                    "saat07_sira": a_saat07,
                    "saat07_mac_lig_sira": a_lig,
                    "lig_mac_saat07_sira": b_saat07,
                    "lig_sira": b_lig
                })

                kullanilan.add((saat07_id, lig_id))

    if not bulunan_ciftler:
        await update.message.reply_text(
            "🔍 ÇAPRAZ SIRA EŞLEŞMESİ BULUNAMADI."
        )
        return

    lines = [
        "🔗 2'Lİ ÇAPRAZ EŞLEŞME RADAR",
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


async def lig(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig_listesi, saat, saat07, adaylar, now = result

    # Saat ve Saat 07 listelerindeki sıra numaraları.
    saat_sirali = {
        i: match for i, match in enumerate(saat, 1)
    }

    saat07_sirali = {
        i: match for i, match in enumerate(saat07, 1)
    }

    # Lig sırasındaki başlamamış maçlar.
    bulunanlar = {}

    for saat_no, saat_mac in saat_sirali.items():

        if saat_mac["result"] not in ("2/1", "1/2"):
            continue

        for saat07_no, saat07_mac in saat07_sirali.items():

            # Aynı maç iki kaynak olarak kullanılamaz.
            if saat_mac["id"] == saat07_mac["id"]:
                continue

            if saat07_mac["result"] not in ("2/1", "1/2"):
                continue

            # İki kaynak maç arasında tam 2 sıra farkı olmalı.
            if abs(saat_no - saat07_no) != 2:
                continue

            # Aradaki sıra numarası hedef Lig sırasıdır.
            hedef_lig_sira = min(saat_no, saat07_no) + 1

            if hedef_lig_sira < 1 or hedef_lig_sira > len(lig_listesi):
                continue

            hedef_mac = lig_listesi[hedef_lig_sira - 1]

            # Hedef maç başlamamış olmalı.
            if (
                hedef_mac["datetime"] is None
                or hedef_mac["datetime"] <= now
            ):
                continue

            hedef_id = hedef_mac["id"]

            if hedef_id not in bulunanlar:
                bulunanlar[hedef_id] = {
                    **hedef_mac,
                    "lig_sira": hedef_lig_sira,
                    "eslesmeler": []
                }

            bulunanlar[hedef_id]["eslesmeler"].append({
                "saat_no": saat_no,
                "saat_mac": saat_mac,
                "saat07_no": saat07_no,
                "saat07_mac": saat07_mac
            })

    if not bulunanlar:
        await update.message.reply_text(
            "🔍 LİG RADAR\n\n"
            "Saat ve Saat 07 sıralarında tam 2 sıra farkla "
            "eşleşen iki 2/1 veya 1/2 maç bulunamadı."
        )
        return

    sirali = sorted(
        bulunanlar.values(),
        key=lambda x: x["datetime"]
    )

    lines = [
        "🔎 LİG SIRA RADAR",
        f"Bulunan başlamamış maç: {len(sirali)}",
        "",
    ]

    for match in sirali:
        lines.append(
            f"🏟 ADAY MAÇ\n"
            f"🏟 {match['name']}\n"
            f"🏆 Lig: {match['league']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"🏆 Hedef Lig sırası: {match['lig_sira']}"
        )

        for eslesme in match["eslesmeler"]:
            a = eslesme["saat_mac"]
            b = eslesme["saat07_mac"]

            lines.append(
                "\n🔗 KAYNAK EŞLEŞMESİ\n"
                f"⏱ Saat {eslesme['saat_no']}: "
                f"{a['name']} ({a['result']})\n"
                f"🕖 Saat 07 {eslesme['saat07_no']}: "
                f"{b['name']} ({b['result']})\n"
                f"✅ Sıra farkı: 2\n"
                f"🎯 Hedef Lig sırası: {match['lig_sira']}"
            )

        lines.append("")

    await mesaj_gonder(update, lines)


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
        logging.exception("3 günlük veri hatası")
        await update.message.reply_text(
            f"❌ 3 GÜNLÜK VERİ HATASI\n\n{str(error)[:1500]}"
        )
        return

    iki_gun_lig, iki_gun_saat, iki_gun_saat07 = siralamalari_olustur(iki_gun_maclar)
    dun_lig, dun_saat, dun_saat07 = siralamalari_olustur(dun_maclar)
    bugun_lig, bugun_saat, bugun_saat07 = siralamalari_olustur(bugun_maclar)

    iki_gun_haritalar = sabit_siralamalari_uygula(
        iki_gun_once, iki_gun_lig, iki_gun_saat, iki_gun_saat07
    )
    dun_haritalar = sabit_siralamalari_uygula(
        dun, dun_lig, dun_saat, dun_saat07
    )
    bugun_haritalar = sabit_siralamalari_uygula(
        bugun, bugun_lig, bugun_saat, bugun_saat07
    )

    gunluk_listeler = {
        "Saat": (iki_gun_saat, dun_saat, bugun_saat),
        "Saat 07": (iki_gun_saat07, dun_saat07, bugun_saat07),
        "Lig": (iki_gun_lig, dun_lig, bugun_lig),
    }

    bulunanlar = {}

    for iki_gun_liste, dun_liste, bugun_liste in gunluk_listeler.values():
        iki_gun_ref = {
            sira: match
            for sira, match in enumerate(iki_gun_liste, 1)
            if match["result"] in ("2/1", "1/2")
        }
        dun_ref = {
            sira: match
            for sira, match in enumerate(dun_liste, 1)
            if match["result"] in ("2/1", "1/2")
        }

        for sira, match in enumerate(bugun_liste, 1):
            if match["datetime"] is None or match["datetime"] <= now:
                continue

            iki_gun_alt = iki_gun_ref.get(sira - 1)
            iki_gun_ust = iki_gun_ref.get(sira + 1)
            dun_alt = dun_ref.get(sira - 1)
            dun_ust = dun_ref.get(sira + 1)

            eslesme_var = (
                (iki_gun_alt and dun_ust)
                or (iki_gun_ust and dun_alt)
            )
            if not eslesme_var:
                continue

            bulunanlar[match["id"]] = match

    if not bulunanlar:
        await update.message.reply_text("🔎 3'LÜK RADAR: YOK")
        return

    sirali = sorted(
        bulunanlar.values(),
        key=lambda match: match["datetime"]
    )

    lines = [f"🔎 3'LÜK RADAR: VAR ({len(sirali)})", ""]

    for match in sirali:
        lines.append(
            f"🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}"
        )

    await mesaj_gonder(update, lines)

async def zraporu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(ISTANBUL)

    tarihler = [
        now.date() - timedelta(days=2),
        now.date() - timedelta(days=1),
        now.date()
    ]

    lines = ["📌 Z RAPORU", ""]

    try:
        for tarih in tarihler:
            _, maclar = maclari_getir(tarih)

            lig, saat, saat07 = siralamalari_olustur(maclar)
            haritalar = sabit_siralamalari_uygula(
                tarih, lig, saat, saat07
            )

            ters_saat_sira = siralama_haritasi_getir(
                tarih, list(reversed(saat)), "ters_saat"
            )

            sonuc_maclari = [
                match for match in maclar
                if match["result"] in ("2/1", "1/2")
            ]

            lig_sira = haritalar["lig"]
            saat_sira = haritalar["saat"]
            saat07_sira = haritalar["saat07"]

            def siralar_yaz(harita):
                degerler = sorted(
                    harita[match["id"]]
                    for match in sonuc_maclari
                    if match["id"] in harita
                )
                return " | ".join(map(str, degerler)) if degerler else "Yok"

            lines.extend([
                f"📅 {tarih.strftime('%d.%m.%Y')}",
                f"🔢 2/1 - 1/2 Toplam: {len(sonuc_maclari)}",
                f"📋 Lig: {siralar_yaz(lig_sira)}",
                f"⏰ Saat: {siralar_yaz(saat_sira)}",
                f"🌞 Gündüz: {siralar_yaz(saat07_sira)}",
                f"🔄 Ters Saat: {siralar_yaz(ters_saat_sira)}",
                ""
            ])

    except Exception as error:
        logging.exception("Z raporu veri hatası")
        await update.message.reply_text(
            f"❌ Z RAPORU HATASI\n\n{str(error)[:1500]}"
        )
        return

    await mesaj_gonder(update, lines)


async def bot_baslatildi(application):
    await asyncio.to_thread(aktif_donguyu_gerekirse_kaydet)
    application.bot_data["sira_arsiv_task"] = asyncio.create_task(
        sira_arsiv_zamanlayici(application)
    )


async def bot_durduruluyor(application):
    task = application.bot_data.get("sira_arsiv_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def main():
    if not TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN ortam değişkeni bulunamadı."
        )

    application = (
        Application.builder()
        .token(TOKEN)
        .post_init(bot_baslatildi)
        .post_shutdown(bot_durduruluyor)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("test", test))
    application.add_handler(CommandHandler("adaylar", adaylar))
    application.add_handler(CommandHandler("aralik", aralik))
    application.add_handler(CommandHandler("eslesme", eslesme))
    application.add_handler(CommandHandler("2li", ikili))
    application.add_handler(CommandHandler("3luk", uc_luk))
    application.add_handler(CommandHandler("lig", lig))
    application.add_handler(CommandHandler("zraporu", zraporu))

    logging.info("MACKOLİK SIRA RADAR başlatılıyor.")

    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
