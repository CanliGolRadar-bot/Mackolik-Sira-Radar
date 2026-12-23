
import os
import logging
from curl_cffi import requests
import sqlite3
import asyncio
import hashlib
from contextlib import contextmanager

from datetime import datetime, timedelta, time as dt_time
import json
from zoneinfo import ZoneInfo

from telegram import Update, BotCommand, ReplyKeyboardRemove, MenuButtonCommands
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
# HTTP client logs include Telegram API URLs; never write bot-token URLs to logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")


# Maçkolik mobil uygulamasının kullandığı canlı veri servisi.
MACKOLIK_URL = "https://vd.mackolik.com/livedata"

ISTANBUL = ZoneInfo("Europe/Istanbul")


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


def mackolik_verisini_cek(tarih):
    # Maçkolik uygulamasının kullandığı livedata akışı.
    tarih_str = tarih.strftime("%d/%m/%Y")
    # Mackolik web canlı sonuçlar sayfası bugünün listesini group=0
    # akışından alır; geçmiş günlerde tarih parametresi kullanılır.
    bugun = datetime.now(ISTANBUL).date()
    params = {"group": 0} if tarih == bugun else {"date": tarih_str}

    response = requests.get(
        MACKOLIK_URL,
        params=params,
        impersonate="chrome120",
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
            "Referer": "https://www.mackolik.com/index.php/canli-sonuclar"
        },
        timeout=30
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Maçkolik mobil veri servisi beklenmeyen veri döndürdü.")

    rows = payload.get("m") or []
    maclar = []
    iddaa_total = 0
    for app_sira, row in enumerate(rows, 1):
        if not isinstance(row, list) or len(row) <= 36:
            continue

        # Servis aynı akışta farklı sporlar da döndürebiliyor.
        # 23. alanı 1 olan kayıtlar futbol maçlarıdır.
        if row[23] != 1:
            continue

        try:
            match_id = str(row[0])
            ev = str(row[2] or "")
            dep = str(row[4] or "")
            saat = str(row[16] or "")
            tarih_feed = str(row[35] or tarih_str)
            dt = datetime.strptime(
                f"{tarih_feed} {saat}", "%d/%m/%Y %H:%M"
            ).replace(tzinfo=ISTANBUL)
        except (ValueError, TypeError, IndexError):
            continue

        grup = row[36] if isinstance(row[36], list) else []
        lig_adi = str(grup[9]) if len(grup) > 9 else "Lig"

        # Maçkolik livedata alanları: HT=7, FT ev=29, FT dep=30.
        def skor_ayir(value):
            if value is None:
                return None, None
            parcalar = str(value).strip().replace(":", "-").split("-", 1)
            if len(parcalar) != 2:
                return None, None
            try:
                return int(parcalar[0]), int(parcalar[1])
            except (TypeError, ValueError):
                return None, None

        ht_ev, ht_dep = skor_ayir(row[7])
        ft_ev = sayi_degeri(row[29])
        ft_dep = sayi_degeri(row[30])

        durum_kodu = row[5] if len(row) > 5 else None
        durum_yazi = str(row[6] or "") if len(row) > 6 else ""
        tamamlandi = durum_kodu in (4, 13, "4", "13") or durum_yazi == "MS"

        iddaa_kodu = row[14] if len(row) > 14 else None
        iddaa_aktif = (
            iddaa_kodu not in (None, 0, "0", "")
        )
        if iddaa_aktif:
            iddaa_total += 1

        # Uygulamadaki sıra, İddaa kodu olsun veya olmasın bütün
        # futbol maçları üzerinden hesaplanır. İddaa durumu yalnızca
        # ayrı istatistik olarak tutulur; sıralamadan maç çıkarılmaz.
        result = None
        if tamamlandi and None not in (
            ht_ev, ht_dep, ft_ev, ft_dep
        ):
            if ht_dep > ht_ev and ft_ev > ft_dep:
                result = "2/1"
            elif ht_ev > ht_dep and ft_dep > ft_ev:
                result = "1/2"

        maclar.append({
            "id": match_id,
            "name": f"{ev} - {dep}",
            "league": lig_adi,
            "time": dt.strftime("%H:%M"),
            "date": dt.strftime("%d.%m"),
            "datetime": dt,
            "iddaa": iddaa_kodu if iddaa_aktif else None,
            "order": app_sira,
            "result": result,
            "state": "finished" if tamamlandi else str(durum_kodu)
        })

    return len(rows), maclar


def snapshot_db_hazirla():
    with sqlite3.connect(BILDIRIM_DB, timeout=30) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mackolik_snapshot (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                anchor_date TEXT NOT NULL,
                total INTEGER NOT NULL,
                payload TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )
        """)


def mackolik_snapshot_oku():
    snapshot_db_hazirla()
    with sqlite3.connect(BILDIRIM_DB, timeout=30) as conn:
        row = conn.execute(
            "SELECT anchor_date, total, payload FROM mackolik_snapshot WHERE id = 1"
        ).fetchone()

    if not row:
        return None

    anchor_date, total, payload = row
    maclar = json.loads(payload)
    for match in maclar:
        value = match.get("datetime")
        match["datetime"] = (
            datetime.fromisoformat(value) if value else None
        )
    return datetime.strptime(anchor_date, "%Y-%m-%d").date(), total, maclar


def mackolik_snapshot_kaydet(tarih, total, maclar):
    snapshot_db_hazirla()
    kayitlar = []
    for match in maclar:
        item = dict(match)
        item["datetime"] = (
            item["datetime"].isoformat()
            if item.get("datetime") else None
        )
        kayitlar.append(item)

    with sqlite3.connect(BILDIRIM_DB, timeout=30) as conn:
        # Tek aktif kayıt tutulur: cuma salıyı, salı cumayı tamamen değiştirir.
        conn.execute("DELETE FROM mackolik_snapshot")
        conn.execute(
            """
            INSERT INTO mackolik_snapshot
            (id, anchor_date, total, payload, fetched_at)
            VALUES (1, ?, ?, ?, ?)
            """,
            (
                tarih.isoformat(),
                total,
                json.dumps(kayitlar, ensure_ascii=False),
                datetime.now(ISTANBUL).isoformat()
            )
        )


def maclari_getir(tarih):
    # İstenen günün sırası her çağrıda Maçkolik'ten güncel çekilir.
    return mackolik_verisini_cek(tarih)


async def sabit_sira_guncelle(context: ContextTypes.DEFAULT_TYPE):
    tarih = datetime.now(ISTANBUL).date()
    mevcut = mackolik_snapshot_oku()
    if mevcut and mevcut[0] == tarih:
        logging.info("Maçkolik sabit sırası bugün zaten alındı: %s", tarih)
        return

    try:
        total, maclar = await asyncio.to_thread(
            mackolik_verisini_cek, tarih
        )
        mackolik_snapshot_kaydet(tarih, total, maclar)
        logging.info(
            "Maçkolik sabit sırası alındı: tarih=%s maç=%s",
            tarih, len(maclar)
        )
    except Exception:
        logging.exception("Salı/Cuma Maçkolik sabit sırası alınamadı.")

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
    # Her komut çağrısında bugünün Maçkolik sırasını yeniden çek.
    toplam, maclar = mackolik_verisini_cek(now.date())
    iddaa_total = sum(1 for match in maclar if match.get("iddaa") is not None)

    lig, saat, saat07 = siralamalari_olustur(maclar)

    lig_sira = {m["id"]: i for i, m in enumerate(lig, 1)}
    saat_sira = {m["id"]: i for i, m in enumerate(saat, 1)}
    saat07_sira = {m["id"]: i for i, m in enumerate(saat07, 1)}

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
        iddaa_total,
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


# İddaa.com maç önü oran servisi
IDDAA_SPORTSBOOK_URL = "https://sportsbookv2.iddaa.com/sportsbook"
IDDAA_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://www.iddaa.com/",
    "Accept": "application/json, text/plain, */*"
}


def iddaa_json_get(url, params=None):
    response = requests.get(
        url, params=params, headers=IDDAA_HEADERS, timeout=25
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("isSuccess"):
        raise ValueError("İddaa.com geçerli veri döndürmedi.")
    return payload


def oran_float(value):
    try:
        return round(float(str(value).replace(",", ".")), 2)
    except (TypeError, ValueError):
        return None


def iddaa_market_adi(market):
    for key in ("n", "name", "mn", "marketName", "title", "description"):
        value = market.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def iddaa_cs_oranlari(markets):
    """İddaa maç detayındaki KG Yok, Çifte Şans 1-X ve X-2 oranlarını okur."""
    import unicodedata

    kg_yok = None
    cs1 = None
    cs2 = None

    def normalize(value):
        value = unicodedata.normalize("NFKD", str(value or "").lower())
        value = "".join(ch for ch in value if not unicodedata.combining(ch))
        return "".join(ch for ch in value if ch.isalnum())

    for market in markets or []:
        if not isinstance(market, dict):
            continue

        market_type = market.get("t")
        sub_type = market.get("st")
        market_name = normalize(iddaa_market_adi(market))
        options = market.get("o") or []

        # İddaa'nın standart KG Yok marketi.
        if str(market_type) == "2" and str(sub_type) == "89":
            for option in options:
                if not isinstance(option, dict):
                    continue
                option_name = normalize(option.get("n"))
                if option_name in ("yok", "hayir"):
                    kg_yok = oran_float(option.get("odd"))

        # İddaa Çifte Şans market kodu (t=1, st=2); ad/kod değişse
        # bile 1X ve X2 seçenekleri birlikteyse marketi tanı.
        option_names = {
            normalize(option.get("n"))
            for option in options if isinstance(option, dict)
        }
        has_double_chance_options = bool(
            option_names.intersection({"1x", "1beraberlik", "beraberlik1"})
            and option_names.intersection({"x2", "beraberlik2", "beraberlikx2"})
        )
        is_double_chance = (
            (str(market_type) == "1" and str(sub_type) == "2")
            or "ciftesans" in market_name
            or "doublechance" in market_name
            or has_double_chance_options
        )
        if not is_double_chance:
            continue

        for option in options:
            if not isinstance(option, dict):
                continue
            option_name = normalize(option.get("n"))
            odd = oran_float(option.get("odd"))
            if odd is None:
                continue

            if option_name in ("1x", "1beraberlik", "beraberlik1"):
                cs1 = odd
            elif option_name in ("x2", "beraberlik2", "beraberlikx2"):
                cs2 = odd

    return kg_yok, cs1, cs2


async def cs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """KG Yok ile ÇŞ1 veya ÇŞ2 oranı arasındaki 0.02 eşleşmesini bulur."""
    try:
        payload = await asyncio.to_thread(
            iddaa_json_get,
            f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now_ts = datetime.now(ISTANBUL).timestamp()

        # Başlamış maçları ve başlangıç zamanı bulunmayan kayıtları ele.
        events = [
            event for event in events
            if isinstance(event, dict)
            and not event.get("il")
            and isinstance(event.get("d"), (int, float))
            and event["d"] > now_ts
        ]

        def event_detail(event):
            try:
                detail = iddaa_json_get(
                    f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}"
                )
                markets = (detail.get("data") or {}).get("m")
                if not markets:
                    markets = event.get("m") or []
                kg, c1, c2 = iddaa_cs_oranlari(markets)
                return event, kg, c1, c2, None
            except Exception as error:
                return event, None, None, None, str(error)

        # İstek sayısını ve eşzamanlı yükü sınırlı tut.
        from concurrent.futures import ThreadPoolExecutor
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = await loop.run_in_executor(
                pool,
                lambda: list(pool.map(event_detail, events))
            )

        bulunanlar = []
        yakin_adaylar = []
        for event, kg, c1, c2, error in results:
            if error or kg is None:
                continue

            event_time = datetime.fromtimestamp(
                event["d"], tz=ZoneInfo("UTC")
            ).astimezone(ISTANBUL)
            temel = {
                "home": event.get("hn") or "Ev sahibi",
                "away": event.get("an") or "Deplasman",
                "league": event.get("cn") or "",
                "time": event_time,
                "kg": kg,
            }
            secenekler = [
                (label, value)
                for label, value in (("ÇŞ1", c1), ("ÇŞ2", c2))
                if value is not None
            ]
            uygun = [
                (label, value)
                for label, value in secenekler
                if kg > 1.90 and value > 1.90
            ]
            if uygun:
                bulunanlar.append({**temel, "eslesmeler": uygun})

            for label, value in secenekler:
                # Eşleşme çıkmazsa KG Yok ve Çifte Şans oranlarının
                # 1.90 eşiğine toplam uzaklığı en az olan adayı seç.
                uzaklik = max(0.0, 1.90 - kg) + max(0.0, 1.90 - value)
                yakin_adaylar.append({
                    **temel,
                    "label": label,
                    "value": value,
                    "uzaklik": uzaklik,
                })

        if not bulunanlar:
            if yakin_adaylar:
                en_yakin = min(
                    yakin_adaylar,
                    key=lambda item: (item["uzaklik"], item["time"])
                )
            elif events:
                # Oran alanları okunamasa bile kullanıcıya en yakın
                # başlamamış karşılaşmayı göster; boş sonuçla dönme.
                event = min(events, key=lambda item: item["d"])
                en_yakin = {
                    "home": event.get("hn") or "Ev sahibi",
                    "away": event.get("an") or "Deplasman",
                    "league": event.get("cn") or "",
                    "time": datetime.fromtimestamp(
                        event["d"], tz=ZoneInfo("UTC")
                    ).astimezone(ISTANBUL),
                    "kg": None,
                    "label": "Çifte Şans",
                    "value": None,
                    "uzaklik": None,
                }
            else:
                await update.message.reply_text(
                    "🔎 ÇİFTE ŞANS RADAR\\n\\n"
                    "İddaa'da şu an başlamamış karşılaşma listelenmiyor."
                )
                return
            lines = [
                "🔎 ÇİFTE ŞANS RADAR",
                "Tam eşleşme bulunamadı — en yakın örnek:",
                "",
                f"🏟 {en_yakin['home']} - {en_yakin['away']}",
                f"🏆 {en_yakin['league']}",
                f"📅 {en_yakin['time'].strftime('%d.%m.%Y')} "
                f"🕒 {en_yakin['time'].strftime('%H:%M')}",
                f"KG Yok: {en_yakin['kg']:.2f}" if en_yakin["kg"] is not None else "KG Yok: oran verisi alınamadı",
                f"{en_yakin['label']}: {en_yakin['value']:.2f}" if en_yakin["value"] is not None else "Çifte Şans: oran verisi alınamadı",
            ]
            if en_yakin["uzaklik"] is not None:
                lines.append(f"1.90 eşiğine toplam uzaklık: {en_yakin['uzaklik']:.2f}")
            ]
            await mesaj_gonder(update, lines)
            return

        bulunanlar.sort(key=lambda item: item["time"])
        lines = [
            "🎯 İDDAA.COM ÇİFTE ŞANS RADAR",
            f"Bulunan maç: {len(bulunanlar)}",
            "Koşul: KG Yok ve ÇŞ1 veya ÇŞ2 oranı ayrı ayrı 1.90 üstü",
            ""
        ]
        for no, item in enumerate(bulunanlar, 1):
            lines.append(
                f"{no}. 🏟 {item['home']} - {item['away']}\n"
                f"🏆 {item['league']}\n"
                f"📅 {item['time'].strftime('%d.%m.%Y')} "
                f"🕒 {item['time'].strftime('%H:%M')}\n"
                f"KG Yok: {item['kg']:.2f}"
            )
            for label, value in item["eslesmeler"]:
                lines.append(f"{label}: {value:.2f}")

        await mesaj_gonder(update, lines)

    except Exception as error:
        logging.exception("İddaa.com /cs oran taraması başarısız")
        await update.message.reply_text("HATA")


def iddaa_metin_normalize(value):
    import unicodedata
    value = str(value or "").lower().translate(str.maketrans({
        "ı": "i", "ş": "s", "ğ": "g", "ü": "u", "ö": "o", "ç": "c"
    }))
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return " ".join(
        "".join(ch if ch.isalnum() else " " for ch in value).split()
    )


def iddaa_evet_evet_oranlari(markets):
    evet_evet = None
    sifir_bir = None

    for market in markets or []:
        if not isinstance(market, dict):
            continue

        market_name = iddaa_metin_normalize(iddaa_market_adi(market))
        options = market.get("o") or []

        # 1. yarı / 2. yarı karşılıklı gol pazarındaki Evet/Evet seçeneği.
        is_half_both_score = (
            ("1 yari" in market_name or "ilk yari" in market_name)
            and ("2 yari" in market_name or "ikinci yari" in market_name)
            and "karsilikli gol" in market_name
        )
        # Toplam gol aralığı pazarındaki 0-1 gol seçeneği.
        is_total_goal_range = (
            "toplam gol araligi" in market_name
            or "gol araligi" in market_name
        )

        for option in options:
            if not isinstance(option, dict):
                continue
            option_name = iddaa_metin_normalize(option.get("n"))
            odd = oran_float(option.get("odd"))
            if odd is None:
                continue

            compact_option = option_name.replace(" ", "")
            if is_half_both_score and compact_option in (
                "evetevet", "yesyes"
            ):
                evet_evet = odd

            if is_total_goal_range and compact_option in (
                "01gol", "0 1 gol", "0 1"
            ):
                sifir_bir = odd

    return evet_evet, sifir_bir


async def evet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Evet/Evet oranı 0-1 gol oranından düşük olan maçları listeler."""
    await update.message.reply_text("🔎 İDDAA.COM Evet/Evet oranları taranıyor...")

    try:
        payload = await asyncio.to_thread(
            iddaa_json_get,
            f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now_ts = datetime.now(ISTANBUL).timestamp()
        events = [
            event for event in events
            if isinstance(event, dict)
            and not event.get("il")
            and isinstance(event.get("d"), (int, float))
            and event["d"] > now_ts
        ]

        def event_detail(event):
            try:
                detail = iddaa_json_get(
                    f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}"
                )
                markets = (detail.get("data") or {}).get("m")
                if markets is None:
                    markets = event.get("m") or []
                ee, zero_one = iddaa_evet_evet_oranlari(markets)
                return event, ee, zero_one, None
            except Exception as error:
                return event, None, None, str(error)

        from concurrent.futures import ThreadPoolExecutor
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = await loop.run_in_executor(
                pool, lambda: list(pool.map(event_detail, events))
            )

        bulunanlar = []
        for event, ee, zero_one, error in results:
            if error or ee is None or zero_one is None or ee >= zero_one:
                continue

            event_time = datetime.fromtimestamp(
                event["d"], tz=ZoneInfo("UTC")
            ).astimezone(ISTANBUL)
            bulunanlar.append({
                "home": event.get("hn") or "Ev sahibi",
                "away": event.get("an") or "Deplasman",
                "league": event.get("cn") or "",
                "time": event_time,
                "ee": ee,
                "zero_one": zero_one
            })

        bulunanlar.sort(key=lambda item: item["time"])
        if not bulunanlar:
            await update.message.reply_text(
                "🔎 /EVET SONUCU\n\n"
                "İddaa.com'da Evet/Evet oranı 0-1 Gol oranından düşük "
                "olan maç bulunamadı."
            )
            return

        lines = [
            "🎯 İDDAA.COM /EVET RADAR",
            f"Bulunan maç: {len(bulunanlar)}",
            "Filtre: Evet/Evet < 0-1 Gol",
            ""
        ]
        for no, item in enumerate(bulunanlar, 1):
            lines.append(
                f"{no}. 🏟 {item['home']} - {item['away']}\n"
                f"🏆 {item['league']}\n"
                f"📅 {item['time'].strftime('%d.%m.%Y')} "
                f"🕒 {item['time'].strftime('%H:%M')}\n"
                f"1. Yarı / 2. Yarı Karşılıklı Gol: {item['ee']:.2f}\n"
                f"0-1 Gol: {item['zero_one']:.2f}"
            )

        await mesaj_gonder(update, lines)

    except Exception as error:
        logging.exception("İddaa.com /evet oran taraması başarısız")
        await update.message.reply_text(
            "❌ İDDAA.COM EVET ORAN HATASI\n\n"
            f"{str(error)[:1200]}"
        )


def iddaa_iy_oranlari(markets):
    """KG Yok ve İlk Yarı 1/X/2 pazarlarından ilgili oranları alır."""
    kg_yok = None
    ilk_yari_1 = None
    ilk_yari_2 = None

    for market in markets or []:
        if not isinstance(market, dict):
            continue

        market_name = iddaa_metin_normalize(iddaa_market_adi(market))
        options = market.get("o") or []
        market_type = market.get("t")
        sub_type = market.get("st")

        # KG Yok pazarı.
        if market_type == 2 and sub_type == 89:
            for option in options:
                if not isinstance(option, dict):
                    continue
                option_name = iddaa_metin_normalize(option.get("n"))
                if option_name in ("yok", "hayir"):
                    kg_yok = oran_float(option.get("odd"))

        # İlk yarı sonucu pazarı; maç sonucu veya ikinci yarı pazarı alınmaz.
        is_first_half_result = (
            ("ilk yari" in market_name or "1 yari" in market_name)
            and any(term in market_name for term in (
                "sonucu", "1x2", "mac sonucu", "match result"
            ))
        )
        if not is_first_half_result:
            continue

        for option in options:
            if not isinstance(option, dict):
                continue
            option_name = iddaa_metin_normalize(option.get("n"))
            odd = oran_float(option.get("odd"))
            if odd is None:
                continue

            if option_name in ("1", "ev sahibi"):
                ilk_yari_1 = odd
            elif option_name in ("2", "deplasman"):
                ilk_yari_2 = odd

    return kg_yok, ilk_yari_1, ilk_yari_2


async def iy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """KG Yok > 2.00 ve İlk Yarı 1 veya 2 > 2.00 maçlarını listeler."""
    await update.message.reply_text("🔎 İDDAA.COM /İY ORANLARI TARANIYOR...")

    try:
        payload = await asyncio.to_thread(
            iddaa_json_get,
            f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now_ts = datetime.now(ISTANBUL).timestamp()
        events = [
            event for event in events
            if isinstance(event, dict)
            and not event.get("il")
            and isinstance(event.get("d"), (int, float))
            and event["d"] > now_ts
        ]

        def event_detail(event):
            try:
                detail = iddaa_json_get(
                    f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}"
                )
                markets = (detail.get("data") or {}).get("m")
                if markets is None:
                    markets = event.get("m") or []
                kg, iy1, iy2 = iddaa_iy_oranlari(markets)
                return event, kg, iy1, iy2, None
            except Exception as error:
                return event, None, None, None, str(error)

        from concurrent.futures import ThreadPoolExecutor
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = await loop.run_in_executor(
                pool, lambda: list(pool.map(event_detail, events))
            )

        bulunanlar = []
        for event, kg, iy1, iy2, error in results:
            if error or kg is None or kg <= 2.00:
                continue

            uygun_iy = [
                ("İlk Yarı 1", iy1),
                ("İlk Yarı 2", iy2)
            ]
            uygun_iy = [
                (label, odd) for label, odd in uygun_iy
                if odd is not None and odd > 2.00
            ]
            if not uygun_iy:
                continue

            event_time = datetime.fromtimestamp(
                event["d"], tz=ZoneInfo("UTC")
            ).astimezone(ISTANBUL)

            bulunanlar.append({
                "home": event.get("hn") or "Ev sahibi",
                "away": event.get("an") or "Deplasman",
                "league": event.get("cn") or "",
                "time": event_time,
                "kg": kg,
                "iy_uygunlar": uygun_iy
            })

        bulunanlar.sort(key=lambda item: item["time"])
        if not bulunanlar:
            await update.message.reply_text(
                "🔎 /İY SONUCU\n\n"
                "Koşullara uyan başlamamış maç bulunamadı."
            )
            return

        lines = [
            "🎯 İDDAA.COM /İY RADAR",
            f"Bulunan eşleşme: {len(bulunanlar)}",
            "Koşul: KG Yok > 2.00 ve İlk Yarı 1 veya 2 > 2.00",
            ""
        ]
        for no, item in enumerate(bulunanlar, 1):
            lines.append(
                f"{no}. 🏟 {item['home']} - {item['away']}\n"
                f"🏆 {item['league']}\n"
                f"📅 {item['time'].strftime('%d.%m.%Y')} "
                f"🕒 {item['time'].strftime('%H:%M')}\n"
                f"KG Yok: {item['kg']:.2f}\n"
                + " | ".join(
                    f"{label}: {odd:.2f}"
                    for label, odd in item["iy_uygunlar"]
                )
            )

        await mesaj_gonder(update, lines)

    except Exception:
        logging.exception("İddaa.com /iy oran taraması başarısız")
        await update.message.reply_text("HATA")


def iddaa_ms_iy_oranlari(markets):
    """Maç Sonucu 1/2 ve İlk Yarı Sonucu 1/2 oranlarını çıkarır."""
    ms1 = None
    ms2 = None
    iy1 = None
    iy2 = None

    for market in markets or []:
        if not isinstance(market, dict):
            continue

        market_name = iddaa_metin_normalize(iddaa_market_adi(market))
        options = market.get("o") or []

        is_first_half = (
            "ilk yari" in market_name
            or "1 yari" in market_name
        )
        is_half_result = is_first_half and (
            "sonucu" in market_name
            or "1x2" in market_name
            or "mac sonucu" in market_name
        )
        is_full_match_result = (
            not is_first_half
            and (
                "mac sonucu" in market_name
                or market_name in ("1x2", "match result")
            )
        )

        if not is_half_result and not is_full_match_result:
            continue

        for option in options:
            if not isinstance(option, dict):
                continue

            option_name = iddaa_metin_normalize(option.get("n"))
            odd = oran_float(option.get("odd"))
            if odd is None:
                continue

            if option_name in ("1", "ev sahibi"):
                if is_half_result:
                    iy1 = odd
                else:
                    ms1 = odd
            elif option_name in ("2", "deplasman"):
                if is_half_result:
                    iy2 = odd
                else:
                    ms2 = odd

    return ms1, ms2, iy1, iy2


async def ms(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """MS1/MS2 ile İY1/İY2 oranları arasında en fazla 0.02 farkı bulur."""
    await update.message.reply_text("🔎 İDDAA.COM /MS ORANLARI TARANIYOR...")

    try:
        payload = await asyncio.to_thread(
            iddaa_json_get,
            f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now_ts = datetime.now(ISTANBUL).timestamp()
        events = [
            event for event in events
            if isinstance(event, dict)
            and not event.get("il")
            and isinstance(event.get("d"), (int, float))
            and event["d"] > now_ts
        ]

        def event_detail(event):
            try:
                detail = iddaa_json_get(
                    f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}"
                )
                markets = (detail.get("data") or {}).get("m")
                if markets is None:
                    markets = event.get("m") or []
                ms1, ms2, iy1, iy2 = iddaa_ms_iy_oranlari(markets)
                return event, ms1, ms2, iy1, iy2, None
            except Exception as error:
                return event, None, None, None, None, str(error)

        from concurrent.futures import ThreadPoolExecutor
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = await loop.run_in_executor(
                pool, lambda: list(pool.map(event_detail, events))
            )

        bulunanlar = []
        for event, ms1, ms2, iy1, iy2, error in results:
            if error:
                continue

            ms_oranlari = [("MS1", ms1), ("MS2", ms2)]
            iy_oranlari = [("İY1", iy1), ("İY2", iy2)]
            eslesmeler = []
            for ms_label, ms_odd in ms_oranlari:
                if ms_odd is None:
                    continue
                for iy_label, iy_odd in iy_oranlari:
                    if iy_odd is None:
                        continue
                    fark = abs(ms_odd - iy_odd)
                    if fark <= 0.0200001:
                        eslesmeler.append(
                            (ms_label, ms_odd, iy_label, iy_odd, fark)
                        )

            if not eslesmeler:
                continue

            event_time = datetime.fromtimestamp(
                event["d"], tz=ZoneInfo("UTC")
            ).astimezone(ISTANBUL)
            bulunanlar.append({
                "home": event.get("hn") or "Ev sahibi",
                "away": event.get("an") or "Deplasman",
                "league": event.get("cn") or "",
                "time": event_time,
                "eslesmeler": eslesmeler
            })

        bulunanlar.sort(key=lambda item: item["time"])
        if not bulunanlar:
            await update.message.reply_text(
                "🔎 /MS SONUCU\n\n"
                "MS1/MS2 ile İY1/İY2 oranları arasında 0.02 veya daha az "
                "fark bulunan başlamamış maç yok."
            )
            return

        lines = [
            "🎯 İDDAA.COM /MS RADAR",
            f"Bulunan maç: {len(bulunanlar)}",
            "Koşul: MS1 veya MS2 ile İY1 veya İY2 farkı ≤ 0.02",
            ""
        ]
        for no, item in enumerate(bulunanlar, 1):
            lines.append(
                f"{no}. 🏟 {item['home']} - {item['away']}\n"
                f"🏆 {item['league']}\n"
                f"📅 {item['time'].strftime('%d.%m.%Y')} "
                f"🕒 {item['time'].strftime('%H:%M')}"
            )
            for ms_label, ms_odd, iy_label, iy_odd, fark in item["eslesmeler"]:
                lines.append(
                    f"{ms_label}: {ms_odd:.2f} ↔ "
                    f"{iy_label}: {iy_odd:.2f} "
                    f"(Fark: {fark:.2f})"
                )

        await mesaj_gonder(update, lines)

    except Exception:
        logging.exception("İddaa.com /ms oran taraması başarısız")
        await update.message.reply_text("HATA")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    bildirim_db_hazirla()
    with sqlite3.connect(BILDIRIM_DB) as conn:
        conn.execute("INSERT OR IGNORE INTO subscribers (chat_id) VALUES (?)", (chat_id,))
    await update.message.reply_text(
        "⚽ MACKOLİK SIRA RADAR MENÜSÜ",
        reply_markup=ReplyKeyboardRemove(),
    )

async def verileri_al(update):
    try:
        return await asyncio.to_thread(mackolik_listeleri)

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

    # Sıralama kaynağındaki tutarsızlıkları teşhis et.
    idler = [str(m.get("id")) for m in lig]
    sira_degerleri = [m.get("order") for m in lig]
    dolu_siralar = [x for x in sira_degerleri if x is not None]
    tekrar_id = len(idler) - len(set(idler))
    tekrar_sira = len(dolu_siralar) - len(set(dolu_siralar))
    eksik_sira = sum(1 for x in sira_degerleri if x is None)
    saatler = [m["datetime"] for m in saat]

    await update.message.reply_text(
        "🔎 MAÇKOLİK VERİ KONTROLÜ\n\n"
        f"Kaynak: Maçkolik maç listesi\n"
        f"Toplam kayıt: {total}\n"
        f"İddaa kodlu kayıt: {iddaa_total}\n"
        f"2/1 - 1/2 biten: {len(adaylar)}\n\n"
        "📋 SIRALAMA KONTROLÜ\n"
        f"SortOrder eksik: {eksik_sira}\n"
        f"Tekrarlanan SortOrder: {tekrar_sira}\n"
        f"Tekrarlanan maç ID: {tekrar_id}\n"
        f"En düşük SortOrder: {min(dolu_siralar) if dolu_siralar else '-'}\n"
        f"En yüksek SortOrder: {max(dolu_siralar) if dolu_siralar else '-'}\n\n"
        "⏰ SAAT KONTROLÜ\n"
        f"İlk maç: {min(saatler).strftime('%d.%m %H:%M') if saatler else '-'}\n"
        f"Son maç: {max(saatler).strftime('%d.%m %H:%M') if saatler else '-'}\n"
        f"Kontrol zamanı: {now.strftime('%d.%m.%Y %H:%M:%S')}"
    )


async def adaylar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, maclar, now = result

    # Gece tüm günün sırasıdır; Saat 07:00'dan başlayan alt listedir.
    ters_gece_sira = {
        m["id"]: i for i, m in enumerate(reversed(saat), 1)
    }
    ters_saat_sira = {
        m["id"]: i for i, m in enumerate(reversed(saat07), 1)
    }
    ters_lig_sira = {
        m["id"]: i for i, m in enumerate(reversed(lig), 1)
    }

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

    for no, match in enumerate(maclar, 1):
        lines.append(
            f"{no}. 🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"🔄 HT/FT: {match['result']}\n"
            f"🌙 Gece sırası: {match['saat_sira']}\n"
            f"⏱ Saat sırası: {match['saat07_sira']}\n"
            f"🔄 Ters Gece sırası: {ters_gece_sira.get(match['id'], '-')}\n"
            f"↩️ Ters Saat sırası: {ters_saat_sira.get(match['id'], '-')}\n"
            f"🏆 Lig sırası: {match['lig_sira']}\n"
            f"🔁 Ters Lig sırası: {ters_lig_sira.get(match['id'], '-')}"
        )

    await mesaj_gonder(update, lines)


async def aralik(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await verileri_al(update)

    if result is None:
        return

    total, iddaa_total, lig, saat, saat07, adaylar, now = result

    bulunanlar = {}

    listeler = [
        ("Gece", saat),
        ("Saat", saat07),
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

    for no, match in enumerate(sirali_maclar, 1):
        lines.append(
            f"{no}. 🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"🌙 Gece sırası: {match['saat_sira']}\n"
            f"⏱ Saat sırası: {match['saat07_sira']}\n"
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
                eslesenler.append("Lig = Gece")

        if sira_lig is not None and sira_saat07 is not None:
            if sira_lig == sira_saat07:
                eslesenler.append("Lig = Saat")

        if sira_saat is not None and sira_saat07 is not None:
            if sira_saat == sira_saat07:
                eslesenler.append("Gece = Saat")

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

    for no, (match, lig_no, saat_no, saat07_no, eslesenler) in enumerate(bulunanlar, 1):
        lines.append(
            f"{no}. 🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}\n"
            f"🏆 Lig sırası: {lig_no}\n"
            f"🌙 Gece sırası: {saat_no}\n"
            f"⏱ Saat sırası: {saat07_no}\n"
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

            pair_key = tuple(sorted((saat07_id, lig_id)))
            if pair_key in kullanilan:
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

                kullanilan.add(pair_key)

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
            f"{no}. 🔗 EŞLEŞME\n\n"
            f"⏱ SAAT MAÇI (07:00–23:59)\n"
            f"🏟 {a['name']}\n"
            f"📅 {a['date']}  🕒 {a['time']}\n"
            f"⏱ Saat sırası: {cift['saat07_sira']}\n"
            f"🏆 Lig sırası: {cift['saat07_mac_lig_sira']}\n\n"
            f"🏆 LİG MAÇI\n"
            f"🏟 {b['name']}\n"
            f"📅 {b['date']}  🕒 {b['time']}\n"
            f"⏱ Saat sırası: {cift['lig_mac_saat07_sira']}\n"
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

    # Gece tüm günlük listeyi, Saat ise 07:00 sonrası listeyi kullanır.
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
            "Gece ve Saat sıralarında tam 2 sıra farkla "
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

    for no, match in enumerate(sirali, 1):
        lines.append(
            f"{no}. 🏟 ADAY MAÇ\n"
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
                f"⏱ Saat {eslesme['saat07_no']}: "
                f"{b['name']} ({b['result']})\n"
                f"✅ Sıra farkı: 2\n"
                f"🎯 Hedef Lig sırası: {match['lig_sira']}"
            )

        lines.append("")

    await mesaj_gonder(update, lines)


async def ters_saat_lig(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ters Saat (07:00 sonrası) ve Lig sırasındaki eşleşmeyi bulur."""
    result = await verileri_al(update)
    if result is None:
        return

    total, iddaa_total, lig_listesi, saat, saat07, adaylar, now = result
    bulunanlar = []

    for ters_mac, lig_mac in zip(reversed(saat07), lig_listesi):
        # Yalnızca henüz başlamamış maçlar aday olabilir.
        # Tamamlanmış/başlamış maçlar ters sıra eşleşmesi olarak gösterilmez.
        if (
            ters_mac["id"] == lig_mac["id"]
            and ters_mac["datetime"] is not None
            and ters_mac["datetime"] > now
        ):
            bulunanlar.append(ters_mac["name"])

    if not bulunanlar:
        await update.message.reply_text(
            "Ters Saat ve Lig sıralarında aynı sıra numarasında eşleşen maç bulunamadı."
        )
        return

    lines = ["🔎 TERS SAAT - LİG EŞLEŞMESİ"]
    lines.extend(f"{no}. {adi}" for no, adi in enumerate(bulunanlar, 1))
    await mesaj_gonder(update, lines)


async def dun(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Dünkü 2/1-1/2 Lig sıralarında 2 fark olan çiftlerin
    arasındaki bugünkü Lig sırasındaki başlamamış maçı bulur."""
    now = datetime.now(ISTANBUL)
    dun = now.date() - timedelta(days=1)
    bugun = now.date()

    try:
        (_, dun_maclar), (_, bugun_maclar) = await asyncio.gather(
            asyncio.to_thread(maclari_getir, dun),
            asyncio.to_thread(maclari_getir, bugun)
        )
    except Exception as error:
        logging.exception("Dünlük radar veri hatası")
        await update.message.reply_text(
            f"❌ DÜNLÜK RADAR VERİ HATASI\n\n{str(error)[:1500]}"
        )
        return

    dun_lig, _, _ = siralamalari_olustur(dun_maclar)
    bugun_lig, _, _ = siralamalari_olustur(bugun_maclar)

    dun_sonuclar = [
        (i, match)
        for i, match in enumerate(dun_lig, 1)
        if match["result"] in ("2/1", "1/2")
    ]

    bulunanlar = {}

    for i, (sira_a, mac_a) in enumerate(dun_sonuclar):
        for sira_b, mac_b in dun_sonuclar[i + 1:]:
            if sira_b - sira_a != 2:
                continue

            hedef_sira = sira_a + 1
            if hedef_sira > len(bugun_lig):
                continue

            hedef = bugun_lig[hedef_sira - 1]
            if hedef["datetime"] is None or hedef["datetime"] <= now:
                continue

            hedef_id = hedef["id"]
            if hedef_id not in bulunanlar:
                bulunanlar[hedef_id] = {
                    **hedef,
                    "lig_sira": hedef_sira,
                    "eslesmeler": []
                }

            bulunanlar[hedef_id]["eslesmeler"].append(
                (sira_a, mac_a, sira_b, mac_b)
            )

    if not bulunanlar:
        await update.message.reply_text(
            "🔎 DÜNLÜK LİG RADAR\n\n"
            "Dünkü 2/1-1/2 Lig sıralarında 2 fark bulunup "
            "arasındaki bugünkü sırada başlamamış maç yok."
        )
        return

    sirali = sorted(
        bulunanlar.values(),
        key=lambda match: match["datetime"]
    )

    lines = [
        "🔎 DÜNLÜK LİG RADAR",
        f"Bulunan başlamamış maç: {len(sirali)}",
        ""
    ]

    for no, hedef in enumerate(sirali, 1):
        lines.append(
            f"{no}. 🎯 BUGÜNKÜ ADAY\n"
            f"🏟 {hedef['name']}\n"
            f"🏆 Lig: {hedef['league']}\n"
            f"📅 {hedef['date']}  🕒 {hedef['time']}\n"
            f"🏆 Bugünkü Lig sırası: {hedef['lig_sira']}"
        )

        for sira_a, mac_a, sira_b, mac_b in hedef["eslesmeler"]:
            lines.append(
                "\n🔗 DÜNKÜ KAYNAK ÇİFTİ\n"
                f"🏟 {sira_a}. sıra: {mac_a['name']} ({mac_a['result']})\n"
                f"🏟 {sira_b}. sıra: {mac_b['name']} ({mac_b['result']})\n"
                f"✅ Sıra farkı: 2 → Aradaki sıra: {hedef['lig_sira']}"
            )

        lines.append("")

    await mesaj_gonder(update, lines)


async def uc_luk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(ISTANBUL)

    iki_gun_once = now.date() - timedelta(days=2)
    dun = now.date() - timedelta(days=1)
    bugun = now.date()

    try:
        (_, iki_gun_maclar), (_, dun_maclar), (_, bugun_maclar) = await asyncio.gather(
            asyncio.to_thread(maclari_getir, iki_gun_once),
            asyncio.to_thread(maclari_getir, dun),
            asyncio.to_thread(maclari_getir, bugun)
        )
    except Exception as error:
        logging.exception("3 günlük veri hatası")
        await update.message.reply_text(
            f"❌ 3 GÜNLÜK VERİ HATASI\n\n{str(error)[:1500]}"
        )
        return

    iki_gun_lig, iki_gun_saat, iki_gun_saat07 = siralamalari_olustur(iki_gun_maclar)
    dun_lig, dun_saat, dun_saat07 = siralamalari_olustur(dun_maclar)
    bugun_lig, bugun_saat, bugun_saat07 = siralamalari_olustur(bugun_maclar)

    gunluk_listeler = {
        "Gece": (iki_gun_saat, dun_saat, bugun_saat),
        "Saat": (iki_gun_saat07, dun_saat07, bugun_saat07),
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

    for no, match in enumerate(sirali, 1):
        lines.append(
            f"{no}. 🏟 {match['name']}\n"
            f"📅 {match['date']}  🕒 {match['time']}"
        )

    await mesaj_gonder(update, lines)

async def zraporu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(ISTANBUL)
    # Z raporu yalnızca bugünün 00:00–23:59 aralığını kapsar.
    # Sıra numaraları, 2/1-1/2 maçları filtrelenmeden önce tüm günlük
    # Maçkolik kayıtları üzerinden hesaplanır.
    tarihler = [now.date()]
    lines = ["📌 Z RAPORU", ""]

    try:
        for tarih in tarihler:
            # Z Raporu sabit Salı/Cuma sırasını kullanmaz; Maçkolik'ten
            # her çalıştırıldığında canlı veriyi çeker ve yalnızca seçilen
            # takvim gününe ait maçları rapora alır.
            _, tum_maclar = await asyncio.to_thread(
                mackolik_verisini_cek, tarih
            )
            maclar = [
                match for match in tum_maclar
                if match.get("datetime") is not None
                and match["datetime"].date() == tarih
            ]
            lig, saat, _ = siralamalari_olustur(maclar)

            # Gece: 00:00–23:59 arasındaki bütün maçlar.
            # Saat: 07:00–23:59 aralığındaki maçlar; kendi içinde 1'den başlar.
            gece = saat
            saat07 = [m for m in gece if m["datetime"].hour >= 7]

            duz_haritalar = {
                "lig": {m["id"]: i for i, m in enumerate(lig, 1)},
                "gece": {m["id"]: i for i, m in enumerate(gece, 1)},
                "saat": {m["id"]: i for i, m in enumerate(saat07, 1)}
            }
            ters_haritalar = {
                "saat": {
                    m["id"]: i for i, m in enumerate(reversed(saat07), 1)
                },
                "gece": {
                    m["id"]: i for i, m in enumerate(reversed(gece), 1)
                },
                "lig": {
                    m["id"]: i for i, m in enumerate(reversed(lig), 1)
                }
            }

            sonuc_maclari = [
                match for match in maclar
                if match["result"] in ("2/1", "1/2")
            ]
            saat_sonuclari = [
                match for match in sonuc_maclari
                if match["datetime"].hour >= 7
            ]

            def siralar_yaz(harita, liste):
                degerler = sorted(
                    harita[match["id"]]
                    for match in liste
                    if match["id"] in harita
                )
                return " | ".join(map(str, degerler)) if degerler else "Yok"

            lines.extend([
                f"📅 {tarih.strftime('%d.%m.%Y')}",
                "🔵 DÜZ",
                f"🔢 2/1 - 1/2 Toplam: {len(sonuc_maclari)}",
                f"🔵 Lig: {siralar_yaz(duz_haritalar['lig'], sonuc_maclari)}",
                f"🌙 Gece: {siralar_yaz(duz_haritalar['gece'], sonuc_maclari)}",
                f"🔵 Saat: {siralar_yaz(duz_haritalar['saat'], saat_sonuclari)}",
                "",
                "🟠 TERS",
                f"🟠 Ters Saat: {siralar_yaz(ters_haritalar['saat'], saat_sonuclari)}",
                f"🟠 Ters Gece: {siralar_yaz(ters_haritalar['gece'], sonuc_maclari)}",
                f"🔴 Ters Lig: {siralar_yaz(ters_haritalar['lig'], sonuc_maclari)}",
                ""
            ])

    except Exception as error:
        logging.exception("Z raporu veri hatası")
        await update.message.reply_text(
            f"❌ Z RAPORU HATASI\n\n{str(error)[:1500]}"
        )
        return

    await mesaj_gonder(update, lines)


# Bildirim kayıtları Railway üzerindeki /data kalıcı diskinde tutulur.
BILDIRIM_DB = os.getenv("NOTIFY_DB_PATH", "/data/notifications.sqlite3")


def bildirim_db_hazirla():
    klasor = os.path.dirname(BILDIRIM_DB)
    if klasor:
        os.makedirs(klasor, exist_ok=True)

    with sqlite3.connect(BILDIRIM_DB, timeout=30) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mackolik_snapshot (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                anchor_date TEXT NOT NULL,
                total INTEGER NOT NULL,
                payload TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id INTEGER PRIMARY KEY
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sent_notifications (
                command TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY (command, fingerprint)
            )
        """)


class BildirimMesaji:
    def __init__(self):
        self.texts = []

    async def reply_text(self, text):
        self.texts.append(str(text))


class BildirimUpdate:
    def __init__(self):
        self.message = BildirimMesaji()


def bildirim_parcalari(command, texts):
    # Handler çıktısı mesaj_gonder tarafından tek metin olarak toplanır.
    # Sonuç varsa raporun tamamını tek bildirim olarak gönder.
    tam_metin = "\n\n".join(
        str(item).strip() for item in texts if str(item).strip()
    ).strip()
    if not tam_metin:
        return []

    ust = tam_metin.upper()
    bos_sonuc_ifadeleri = (
        "BULUNAMADI",
        "MAÇ BULUNAMADI",
        "MAC BULUNAMADI",
        "RADAR: YOK",
        "EŞLEŞMESİ BULUNAMADI",
        "ESLESMESI BULUNAMADI",
        "BAŞLAMAMIŞ MAÇ YOK",
        "BASLAMAMIS MAC YOK",
        "UYGUN MAÇ BULUNAMADI",
        "UYGUN MAC BULUNAMADI",
        "2/1 - 1/2 TOPLAM: 0",
    )
    if any(ifade in ust for ifade in bos_sonuc_ifadeleri):
        return []

    # Raporların biçimi komuta göre değişebilir; emojiye bağlı kalma.
    # Gerçek sonuç içeriği varsa bildirimi gönder.
    if "BULUNAN MAÇ: 0" in ust or "BULUNAN MAC: 0" in ust:
        return []

    return [tam_metin]


def bildirim_eslesme_anahtari(command, parca):
    # Aynı komutun aynı raporu tekrar gönderilmesin.
    # Tam rapor özeti kullanılır; aynı gün içindeki farklı maçlar ayırt edilir.
    kimlik = "\n".join(
        satir.strip() for satir in parca.splitlines() if satir.strip()
    )
    return hashlib.sha256(kimlik.encode("utf-8")).hexdigest()


async def canli_sonuclari_sabit_siraya_isle():
    """
    Salı/Cuma alınan sıra numaralarını değiştirmeden, Maçkolik'in güncel
    canlı akışından biten maçların HT/FT sonuçlarını sabit kayda işler.
    Böylece 5 dakikalık otomatik komut taraması yeni sonuçları görür.
    """
    snapshot = mackolik_snapshot_oku()
    if snapshot is None:
        logging.info("Canlı sonuç güncellemesi atlandı: sabit sıra kaydı yok.")
        return

    anchor_date, total, sabit_maclar = snapshot
    bugun = datetime.now(ISTANBUL).date()

    try:
        _, canli_maclar = await asyncio.to_thread(
            mackolik_verisini_cek, bugun
        )
        canli_haritasi = {
            str(match["id"]): match
            for match in canli_maclar
            if match.get("id") is not None
        }

        degisen = 0
        for match in sabit_maclar:
            canli = canli_haritasi.get(str(match.get("id")))
            if canli is None:
                continue

            yeni_sonuc = canli.get("result")
            yeni_durum = canli.get("state")
            if (
                match.get("result") != yeni_sonuc
                or match.get("state") != yeni_durum
            ):
                match["result"] = yeni_sonuc
                match["state"] = yeni_durum
                degisen += 1

        if degisen:
            # anchor_date, toplam ve maçların order alanları aynen korunur.
            mackolik_snapshot_kaydet(
                anchor_date, total, sabit_maclar
            )

        logging.info(
            "Canlı sonuç eşitlemesi tamamlandı: gün=%s, sabit_sıra_tarihi=%s, "
            "canlı_maç=%s, güncellenen=%s",
            bugun, anchor_date, len(canli_maclar), degisen
        )
    except Exception:
        logging.exception("Otomatik canlı sonuç eşitlemesi başarısız.")


async def bildirimleri_tara(application):
    # Komutların sabit sıraları Salı/Cuma kaydından, sonuçları ise
    # her taramada Maçkolik'in güncel canlı akışından gelir.
    komutlar = [
        ("aralik", aralik),
        ("eslesme", eslesme),
        ("2li", ikili),
        ("3luk", uc_luk),
        ("lig", lig),
        ("4", ters_saat_lig),
        ("dun", dun),
        ("cs", cs),
        ("evet", evet),
        ("iy", iy),
        ("ms", ms),
    ]

    ilk_tarama = True
    while True:
        if ilk_tarama:
            ilk_tarama = False
        else:
            await asyncio.sleep(300)

        try:
            with sqlite3.connect(BILDIRIM_DB, timeout=30) as conn:
                chat_ids = [
                    row[0] for row in conn.execute(
                        "SELECT chat_id FROM subscribers"
                    ).fetchall()
                ]

            logging.info("Bildirim taraması başladı: abone=%s, komut=%s", len(chat_ids), len(komutlar))
            if not chat_ids:
                continue

            # Her sıra komutu çalıştığı anda Maçkolik'ten güncel veriyi çeker.

            for command, handler in komutlar:
                fake_update = BildirimUpdate()

                try:
                    await handler(fake_update, None)
                except Exception:
                    logging.exception(
                        "Otomatik bildirim taraması hata verdi: /%s",
                        command
                    )
                    continue

                parcalar = bildirim_parcalari(
                    command,
                    fake_update.message.texts
                )
                logging.info(
                    "Bildirim raporu tarandı: /%s, mesaj=%s, gönderilecek=%s",
                    command, len(fake_update.message.texts), len(parcalar)
                )

                for parca in parcalar:
                    fingerprint = bildirim_eslesme_anahtari(
                        command, parca
                    )

                    with sqlite3.connect(BILDIRIM_DB, timeout=30) as conn:
                        daha_once = conn.execute(
                            """
                            SELECT 1 FROM sent_notifications
                            WHERE command = ? AND fingerprint = ?
                            """,
                            (command, fingerprint)
                        ).fetchone()

                    if daha_once:
                        continue

                    mesaj = (
                        f"🔔 YENİ EŞLEŞME BİLDİRİMİ\n"
                        f"Komut: /{command}\n\n{parca}"
                    )

                    # Uzun raporları kesmeden, Telegram sınırına göre böl.
                    parca_mesajlari = []
                    kalan = mesaj
                    while kalan:
                        if len(kalan) <= 3900:
                            parca_mesajlari.append(kalan)
                            break
                        kesme = kalan.rfind("\n", 0, 3900)
                        if kesme <= 0:
                            kesme = 3900
                        parca_mesajlari.append(kalan[:kesme])
                        kalan = kalan[kesme:].lstrip()

                    basarili = True
                    for chat_id in chat_ids:
                        for parca_mesaj in parca_mesajlari:
                            try:
                                await application.bot.send_message(
                                    chat_id=chat_id,
                                    text=parca_mesaj
                                )
                            except Exception:
                                basarili = False
                                logging.exception(
                                    "Telegram bildirimi gönderilemedi."
                                )
                                break

                    if basarili:
                        with sqlite3.connect(BILDIRIM_DB, timeout=30) as conn:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO sent_notifications
                                (command, fingerprint, sent_at)
                                VALUES (?, ?, ?)
                                """,
                                (
                                    command,
                                    fingerprint,
                                    datetime.now(ISTANBUL).isoformat()
                                )
                            )

        except Exception:
            logging.exception("Bildirim döngüsünde beklenmeyen hata.")


async def bildirim_baslat(application):
    await application.bot.set_my_commands([
        BotCommand("start", "Botu başlat ve komutları göster"),
        BotCommand("test", "Maçkolik veri bağlantısını test et"),
        BotCommand("aralik", "Tam sıra boşluğu oluşturan maçlar"),
        BotCommand("eslesme", "Üç sıralamadan ikisi eşleşen maçlar"),
        BotCommand("2li", "Çapraz ikili sıra eşleşmeleri"),
        BotCommand("3luk", "Son üç günün sıra boşlukları"),
        BotCommand("lig", "Lig bazlı sıra analizi"),
        BotCommand("dun", "Dünkü sıra analizi"),
        BotCommand("zraporu", "Z raporunu göster"),
        BotCommand("cs", "CS sıra analizi"),
        BotCommand("evet", "Evet örüntü analizi"),
        BotCommand("iy", "İlk yarı sıra analizi"),
        BotCommand("ms", "Maç sonu sıra analizi"),
        BotCommand("1", "Eşleşme analizi"),
        BotCommand("2", "Lig analizi"),
        BotCommand("3", "2/1 ve 1/2 adayları"),
        BotCommand("4", "Ters saat ve lig eşleşmesi"),
        BotCommand("5", "Aralık analizi"),
        BotCommand("6", "İkili çapraz eşleşme"),
        BotCommand("7", "Üçlü eşleşme"),
        BotCommand("8", "Dünkü sıra analizi"),
    ])
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    bildirim_db_hazirla()
    # Sıra sabitlenmez; komutlar çalıştıkları anda Maçkolik'ten çeker.
    application.bot_data["bildirim_task"] = asyncio.create_task(
        bildirimleri_tara(application)
    )


async def bildirim_durdur(application):
    task = application.bot_data.get("bildirim_task")
    if task is not None:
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
        .post_init(bildirim_baslat)
        .post_shutdown(bildirim_durdur)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("test", test))
    application.add_handler(CommandHandler("aralik", aralik))
    application.add_handler(CommandHandler("eslesme", eslesme))
    application.add_handler(CommandHandler("2li", ikili))
    application.add_handler(CommandHandler("3luk", uc_luk))
    application.add_handler(CommandHandler("lig", lig))
    application.add_handler(CommandHandler("dun", dun))
    application.add_handler(CommandHandler("zraporu", zraporu))
    application.add_handler(CommandHandler("cs", cs))
    application.add_handler(CommandHandler("evet", evet))
    application.add_handler(CommandHandler("iy", iy))
    application.add_handler(CommandHandler("ms", ms))

    # Sayısal komut kısayolları; menüde listelenen tüm numaralar kayıtlıdır.
    application.add_handler(CommandHandler("1", eslesme))
    application.add_handler(CommandHandler("2", lig))
    application.add_handler(CommandHandler("3", adaylar))
    application.add_handler(CommandHandler("4", ters_saat_lig))
    application.add_handler(CommandHandler("5", aralik))
    application.add_handler(CommandHandler("6", ikili))
    application.add_handler(CommandHandler("7", uc_luk))
    application.add_handler(CommandHandler("8", dun))

    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
