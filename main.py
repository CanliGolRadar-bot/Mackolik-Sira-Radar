
import os
import logging
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import copy
from curl_cffi import requests, CurlHttpVersion
from bs4 import BeautifulSoup
import sqlite3
import asyncio
import hashlib
import re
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


_MACKOLIK_CACHE_LOCK = threading.RLock()
_MACKOLIK_FEED_CACHE = {}
_MACKOLIK_WEB_BLOCKED_UNTIL = 0.0


def _mackolik_web_verisini_cek(tarih_str):
    web_url = "https://www.mackolik.com/perform/p0/ajax/components/competition/livescores/json"
    response = requests.get(
        web_url,
        params={"sport": "Soccer", "matchDate": tarih_str},
        impersonate="chrome120",
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
            "Referer": "https://www.mackolik.com/index.php/canli-sonuclar",
            "Origin": "https://www.mackolik.com"
        },
        timeout=30
    )
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    rows = data.get("matches") or []
    if isinstance(rows, dict):
        rows = list(rows.values())
    if not isinstance(rows, list):
        raise ValueError("Web maç listesi geçersiz.")

    maclar = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("sportType") or "S").upper() not in ("S", "SOCCER", "FOOTBALL"):
            continue
        match_id = row.get("id")
        sort_order = sayi_degeri(row.get("sortOrder"))
        if match_id is None or sort_order is None:
            continue
        ev = str(row.get("homeTeamName") or "")
        dep = str(row.get("awayTeamName") or "")
        dt = tarih_saat_cevir(row.get("matchStartTime"))
        if not ev or not dep or dt is None:
            continue
        iddaa_kodu = row.get("iddaaCode")
        ht_ev = sayi_degeri(row.get("scoreHtHome"))
        ht_dep = sayi_degeri(row.get("scoreHtAway"))
        ft_ev = sayi_degeri(row.get("scoreHome"))
        ft_dep = sayi_degeri(row.get("scoreAway"))
        tamamlandi = str(row.get("state") or "").lower() == "post"
        result = None
        if tamamlandi and None not in (ht_ev, ht_dep, ft_ev, ft_dep):
            if ht_dep > ht_ev and ft_ev > ft_dep:
                result = "2/1"
            elif ht_ev > ht_dep and ft_dep > ft_ev:
                result = "1/2"
        maclar.append({
            "id": str(match_id),
            "name": f"{ev} - {dep}",
            "league": str(row.get("competitionName") or "Lig"),
            "time": dt.strftime("%H:%M"),
            "date": dt.strftime("%d.%m"),
            "datetime": dt,
            "iddaa": iddaa_kodu if iddaa_kodu not in (None, 0, "0", "") else None,
            "order": sort_order,
            "result": result,
            "state": "finished" if tamamlandi else str(row.get("state") or "")
        })
    if not maclar:
        raise ValueError("Web akışında sortOrder alanlı futbol maçı bulunamadı.")
    return len(rows), maclar


def _mackolik_mobil_verisini_cek(tarih, tarih_str):
    response = requests.get(
        "https://vd.mackolik.com/livedata",
        params={"group": 0} if tarih == datetime.now(ISTANBUL).date() else {"date": tarih_str},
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
    for row in rows:
        if not isinstance(row, list) or len(row) <= 36 or row[23] != 1:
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
        result = None
        if tamamlandi and None not in (ht_ev, ht_dep, ft_ev, ft_dep):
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
            "iddaa": iddaa_kodu if iddaa_kodu not in (None, 0, "0", "") else None,
            # Mobil uygulama akışındaki ham maç sırası; sortOrder alanı değildir.
            "order": len(maclar) + 1,
            "result": result,
            "state": "finished" if tamamlandi else str(durum_kodu)
        })
    return len(rows), maclar


def mackolik_verisini_cek(tarih):
    """Serve a shared hot snapshot; refresh once per date across all commands."""
    key = tarih.isoformat()
    today = datetime.now(ISTANBUL).date()
    ttl = 45 if tarih == today else 6 * 60 * 60
    with _MACKOLIK_CACHE_LOCK:
        cached = _MACKOLIK_FEED_CACHE.get(key)
        if cached and time.time() - cached[0] < ttl:
            return copy.deepcopy(cached[1])
        try:
            value = _mackolik_verisini_cek_uncached(tarih)
            _MACKOLIK_FEED_CACHE[key] = (time.time(), value)
            for old_key in list(_MACKOLIK_FEED_CACHE):
                if old_key != key and old_key < (today - timedelta(days=7)).isoformat():
                    _MACKOLIK_FEED_CACHE.pop(old_key, None)
            return copy.deepcopy(value)
        except Exception:
            if cached:
                logging.warning("Maçkolik yenilemesi başarısız; son veri kullanılıyor: %s", tarih)
                return copy.deepcopy(cached[1])
            raise


def _mackolik_verisini_cek_uncached(tarih):
    """
    Web sıralama akışı ve Maçkolik mobil uygulama akışı aynı anda çekilir.
    Web sortOrder döndürürse resmî sıra alanı kullanılır; web engellenirse
    mobil akışın kendi maç dizilişi korunarak bot çalışmaya devam eder.
    """
    tarih_str = tarih.strftime("%d/%m/%Y")
    web_sonuc = None
    mobil_sonuc = None
    web_hata = None
    mobil_hata = None

    with ThreadPoolExecutor(max_workers=2) as executor:
        web_future = executor.submit(_mackolik_web_verisini_cek, tarih_str)
        mobil_future = executor.submit(
            _mackolik_mobil_verisini_cek, tarih, tarih_str
        )
        try:
            web_sonuc = web_future.result()
        except Exception as error:
            web_hata = error
        try:
            mobil_sonuc = mobil_future.result()
        except Exception as error:
            mobil_hata = error

    if web_sonuc:
        web_total, web_maclar = web_sonuc
        if mobil_sonuc:
            mobil_total, mobil_maclar = mobil_sonuc
            mobil_ids = {m["id"] for m in mobil_maclar}
            web_ids = {m["id"] for m in web_maclar}
            logging.info(
                "Maçkolik paralel kaynak karşılaştırması: web=%s mobil=%s "
                "ortak_id=%s web_only=%s mobil_only=%s",
                len(web_ids), len(mobil_ids), len(web_ids & mobil_ids),
                len(web_ids - mobil_ids), len(mobil_ids - web_ids)
            )
        else:
            logging.warning("Mobil uygulama akışı alınamadı: %s", mobil_hata)
        return web_total, web_maclar

    if mobil_sonuc:
        logging.warning(
            "Web sortOrder akışı kullanılamadı; eşzamanlı mobil uygulama "
            "akışı kullanılıyor: %s", web_hata
        )
        return mobil_sonuc

    raise RuntimeError(
        f"Maçkolik kaynakları alınamadı. Web: {web_hata}; Mobil: {mobil_hata}"
    )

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

    return (        toplam,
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


def aralik_en_yakin_adayi_bul(listeler, now):
    aday_haritasi = {}

    for liste_adi, liste in listeler:
        for i in range(1, len(liste) - 1):
            onceki = liste[i - 1]
            match = liste[i]
            sonraki = liste[i + 1]

            if match.get("datetime") is None or match["datetime"] <= now:
                continue

            onceki_uygun = onceki.get("result") in ("2/1", "1/2")
            sonraki_uygun = sonraki.get("result") in ("2/1", "1/2")
            match_id = match["id"]

            if match_id not in aday_haritasi:
                aday_haritasi[match_id] = {
                    **match,
                    "aralik_yakinlik": 0,
                    "aralik_kontrol": 0,
                    "aralik_detay": []
                }

            aday = aday_haritasi[match_id]
            aday["aralik_kontrol"] += 2
            aday["aralik_yakinlik"] += int(onceki_uygun) + int(sonraki_uygun)
            aday["aralik_detay"].append(
                f"{liste_adi}: önceki {onceki.get('name', '—')} "
                f"({onceki.get('result') or 'sonuç yok'}) "
                f"{'✅' if onceki_uygun else '❌'} | "
                f"sonraki {sonraki.get('name', '—')} "
                f"({sonraki.get('result') or 'sonuç yok'}) "
                f"{'✅' if sonraki_uygun else '❌'}"
            )

    adaylar = list(aday_haritasi.values())
    adaylar.sort(
        key=lambda m: (
            -m["aralik_yakinlik"],
            -(m["aralik_yakinlik"] / m["aralik_kontrol"]),
            m["datetime"]
        )
    )
    return adaylar


def en_yakin_siralama_adayi(lig, saat, saat07, now):
    """Başlamamış maçlar içinde üç sıra arasındaki yakınlığı ölçer."""
    maps = {
        "Lig": {m["id"]: i for i, m in enumerate(lig, 1)},
        "Gece": gunluk_sira_haritasi(saat),
        "Saat": gunluk_sira_haritasi(saat07),
    }
    adaylar = []
    for match in lig:
        dt = match.get("datetime")
        if dt is None or dt <= now:
            continue
        values = [maps[name].get(match["id"]) for name in ("Lig", "Gece", "Saat")]
        values = [v for v in values if isinstance(v, int)]
        if len(values) < 2:
            continue
        farklar = [abs(values[i] - values[j]) for i in range(len(values)) for j in range(i + 1, len(values))]
        adaylar.append((min(farklar), sum(farklar), dt, match,
                        maps["Lig"].get(match["id"], "-"),
                        maps["Gece"].get(match["id"], "-"),
                        maps["Saat"].get(match["id"], "-"), farklar))
    return min(adaylar, key=lambda x: (x[0], x[1], x[2])) if adaylar else None


def yakin_aday_satirlari(baslik, aday):
    if not aday:
        return [baslik, "📌 En yakın başlamamış aday bulunamadı."]
    _, toplam_fark, dt, match, lig_no, gece_no, saat_no, farklar = aday
    return [
        baslik, "📌 KRİTERE EN YAKIN ADAY",
        f"🏟 {match['name']}", f"🏆 {match.get('league') or 'Lig'}",
        f"📅 {dt.strftime('%d.%m.%Y')}  🕒 {dt.strftime('%H:%M')}",
        f"🏆 Lig sırası: {lig_no}", f"🌙 Gece sırası: {gece_no}",
        f"⏱ Saat sırası: {saat_no}",
        f"🎯 Sıra farkları: {', '.join(map(str, farklar))} | toplam fark: {toplam_fark}",
        "⚠️ Bu maç tam eşleşme değildir; en yakın adaydır."
    ]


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


# İddaa maç detaylarını aynı anda sınırlı sayıda iste; sunucu bağlantıyı
# sıfırladığında kısa aralıklarla yeniden dene.
_IDDAA_REQUEST_LIMIT = threading.BoundedSemaphore(3)


def iddaa_json_get(url, params=None):
    for attempt in range(3):
        try:
            with _IDDAA_REQUEST_LIMIT:
                if "/event/" in url:
                    time.sleep(0.3)
                response = requests.get(
                    url,
                    params=params,
                    headers=IDDAA_HEADERS,
                    timeout=25,
                    http_version=CurlHttpVersion.V1_1
                )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not payload.get("isSuccess"):
                raise ValueError("İddaa.com geçerli veri döndürmedi.")
            return payload
        except requests.exceptions.ConnectionError:
            if attempt == 2:
                raise
            time.sleep(0.7 * (attempt + 1))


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
            (str(market_type) == "2" and str(sub_type) == "92")
            or (str(market_type) == "1" and str(sub_type) == "2")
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
    """KG Yok ve Çifte Şans oranlarında 1.90 hedefine en yakın maçı bulur."""
    await update.message.reply_text("⏳ /cs analizi başladı, oranlar taranıyor...")
    try:
        payload = await asyncio.to_thread(
            iddaa_json_get, f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now = datetime.now(ISTANBUL)
        now_ts = now.timestamp()
        today = now.date()
        events = [
            e for e in events if isinstance(e, dict) and not e.get("il")
            and isinstance(e.get("d"), (int, float)) and e["d"] > now_ts
            and datetime.fromtimestamp(e["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL).date() == today
        ]

        def event_detail(event):
            try:
                detail = iddaa_json_get(f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}")
                markets = (detail.get("data") or {}).get("m") or (detail.get("data") or {}).get("markets")
                # Detay cevabı boş liste döndürürse maç listesindeki marketlere de bak.
                if not markets:
                    markets = event.get("m") or []
                kg, c1, c2 = iddaa_cs_oranlari(markets)
                return event, kg, c1, c2
            except Exception:
                return event, None, None, None

        results = await asyncio.gather(*[
            asyncio.to_thread(event_detail, event) for event in events
        ])

        candidates = []
        for event, kg, c1, c2 in results:
            if kg is None:
                continue
            for label, odd in (("ÇŞ1", c1), ("ÇŞ2", c2)):
                if odd is None:
                    continue
                distance = abs(kg - 1.90) + abs(odd - 1.90)
                event_time = datetime.fromtimestamp(
                    event["d"], tz=ZoneInfo("UTC")
                ).astimezone(ISTANBUL)
                candidates.append((distance, event_time, event, kg, label, odd))

        if candidates:
            distance, event_time, event, kg, label, odd = min(
                candidates, key=lambda x: (x[0], x[1])
            )
            lines = [
                "🔎 ÇİFTE ŞANS RADAR — EN YAKIN ORAN",
                f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
                f"🏆 {event.get('cn') or ''}",
                f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
                f"KG Yok: {kg:.2f}",
                f"{label}: {odd:.2f}",
                f"1.90 hedefine toplam fark: {distance:.2f}"
            ]
        elif events:
            # Uygun hedef adayı bulunmasa da en yakın başlamamış maçın
            # mevcut tüm Çifte Şans/KG Yok oranlarını göster.
            event, kg, c1, c2 = min(
                results, key=lambda item: item[0].get("d", float("inf"))
            )
            event_time = datetime.fromtimestamp(
                event["d"], tz=ZoneInfo("UTC")
            ).astimezone(ISTANBUL)

            def odds_text(value):
                return f"{value:.2f}" if value is not None else "Alınamadı"

            available = [value for value in (kg, c1, c2) if value is not None]
            distance_text = (
                f"1.90 hedefine toplam fark: "
                f"{sum(abs(value - 1.90) for value in available):.2f}"
                if available else "1.90 hedefine fark: Hesaplanamadı"
            )
            lines = [
                "🔍 BUGÜN 1.90 HEDEFİNE UYGUN ÇİFTE ŞANS EŞLEŞMESİ YOK.",
                "📌 EN YAKIN ADAY",
                f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
                f"🏆 {event.get('cn') or ''}",
                f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
                f"KG Yok: {odds_text(kg)}",
                f"ÇŞ1 (1-X): {odds_text(c1)}",
                f"ÇŞ2 (X-2): {odds_text(c2)}",
                distance_text
            ]
        else:
            lines = ["🔎 ÇİFTE ŞANS RADAR", "Başlamamış maç bulunamadı."]
        await mesaj_gonder(update, lines)
    except Exception:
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



def mackolik_metin_slug(value):
    value = iddaa_metin_normalize(value)
    return value.replace(" ", "-")


def mackolik_mac_oranlarini_cek(row):
    """Maçkolik'in güncel ve arşiv maç detaylarından gerçek market oranlarını okur."""
    match_id = str(row[0])
    home = str(row[2] or "")
    away = str(row[4] or "")
    league_data = row[36] if len(row) > 36 and isinstance(row[36], list) else []
    league = str(league_data[9]) if len(league_data) > 9 else "Maçkolik"
    date_text = str(row[35] or "")
    time_text = str(row[16] or "")
    try:
        match_dt = datetime.strptime(
            f"{date_text} {time_text}", "%d/%m/%Y %H:%M"
        ).replace(tzinfo=ISTANBUL)
    except (TypeError, ValueError):
        match_dt = datetime.now(ISTANBUL)

    slug = f"{mackolik_metin_slug(home)}-{mackolik_metin_slug(away)}"
    urls = [
        f"https://arsiv.mackolik.com/Futbol-Mac/{match_id}/{slug}",
        f"https://arsiv.mackolik.com/Match/Default.aspx?id={match_id}",
        f"https://www.mackolik.com/mac/{slug}/iddaa/{match_id}",
    ]
    last_status = None
    for url in urls:
        try:
            response = requests.get(
                url, impersonate="chrome120", headers=HEADERS, timeout=20,
                allow_redirects=True
            )
            last_status = response.status_code
            if response.status_code != 200:
                continue
            soup = BeautifulSoup(response.text, "html.parser")
            market_list = soup.find(
                "ul", class_="widget-iddaa-markets__markets-list"
            )
            markets = []
            if market_list is not None:
                headings = [
                    h.get_text(" ", strip=True)
                    for h in market_list.find_all("h2")
                ]
                containers = market_list.find_all(
                    "div",
                    class_="widget-base__content widget-iddaa-markets__market-content"
                )
                for index, container in enumerate(containers):
                    title = headings[index] if index < len(headings) else ""
                    options = []
                    option_list = container.find("ul")
                    if option_list is None:
                        continue
                    for item in option_list.find_all("li"):
                        spans = [
                            span.get_text(" ", strip=True)
                            for span in item.find_all("span")
                        ]
                        for pos in range(0, len(spans) - 1, 2):
                            odd = oran_float(spans[pos + 1])
                            if odd is not None and odd > 1.0:
                                options.append({"n": spans[pos], "odd": odd})
                    if options:
                        markets.append({"n": title, "o": options})

            # Eski arşiv görünümündeki market tablolarını da oku.
            if not markets:
                for table in soup.find_all("table", class_="iddaa-ms-h"):
                    title_cells = table.find_all(["th", "h2"])
                    title = " ".join(
                        cell.get_text(" ", strip=True) for cell in title_cells
                    ).strip()
                    options = []
                    for tr in table.find_all("tr"):
                        if "iddaa-tab-alt" in (tr.get("class") or []):
                            continue
                        cells = tr.find_all("td")
                        values = [cell.get_text(" ", strip=True) for cell in cells]
                        if len(values) >= 2:
                            for pos in range(0, len(values) - 1, 2):
                                odd = oran_float(values[pos + 1])
                                if odd is not None and odd > 1.0:
                                    options.append({"n": values[pos], "odd": odd})
                    if title and options:
                        markets.append({"n": title, "o": options})

            if markets:
                logging.info(
                    "Maçkolik market detayı alındı: %s | %s | market=%s | url=%s",
                    home, away, len(markets), url
                )
                return {
                    "i": match_id, "d": match_dt.timestamp(),
                    "hn": home, "an": away, "cn": league, "m": markets
                }
        except Exception:
            logging.exception("Maçkolik detay URL denemesi başarısız: %s", url)

    logging.warning(
        "Maçkolik detay marketi alınamadı: %s - %s | son_http=%s",
        home, away, last_status
    )
    return None

def mackolik_oran_etkinliklerini_getir():
    """İddaa API oranları eşleşmezse Maçkolik'in kendi maç detayını kullanır."""
    response = requests.get(
        MACKOLIK_URL,
        params={"group": 0},
        impersonate="chrome120",
        headers=HEADERS,
        timeout=30
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("m") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Maçkolik oran yedeği maç listesi döndürmedi.")
    now = datetime.now(ISTANBUL)
    upcoming = []
    for row in rows:
        if not isinstance(row, list) or len(row) <= 36:
            continue
        if row[23] != 1 or row[14] in (None, 0, "0", ""):
            continue
        if str(row[5]) not in ("0", "12"):
            continue
        try:
            dt = datetime.strptime(
                f"{row[35]} {row[16]}", "%d/%m/%Y %H:%M"
            ).replace(tzinfo=ISTANBUL)
        except (TypeError, ValueError, IndexError):
            continue
        if dt <= now:
            continue
        upcoming.append(row)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(mackolik_mac_oranlarini_cek, upcoming))
    usable = [event for event in results if event is not None]
    logging.info(
        "Maçkolik yedek oran kontrolü: feed=%s, başlamamış_iddaa=%s, "
        "oran_sayfası_okunan=%s, market=%s",
        len(rows), len(upcoming), len(usable),
        sum(len(event.get("m") or []) for event in usable)
    )
    if usable:
        return usable
    logging.warning("Maçkolik detay oranları 403/boş; yedek kaynakta kullanılabilir market bulunamadı.")
    return usable


def iddaa_evet_evet_oranlari(markets):
    """Yalnızca doğru İY/2Y KG ve Toplam Gol Aralığı marketlerini okur."""
    evet_evet = None
    sifir_bir = None

    for market in markets or []:
        if not isinstance(market, dict):
            continue

        market_name = iddaa_metin_normalize(iddaa_market_adi(market))
        options = market.get("o") or market.get("options") or []
        if not isinstance(options, list):
            continue

        # Evet/Evet yalnızca "1. Yarı / 2. Yarı Karşılıklı Gol"
        # marketinden alınır. Başka marketlerdeki Evet/Evet seçenekleri
        # kesinlikle bu oranla eşleştirilmez.
        is_half_both_teams_to_score = (
            "1 yari" in market_name
            and "2 yari" in market_name
            and "karsilikli gol" in market_name
        )

        # 0-1 Gol yalnızca "Toplam Gol Aralığı" marketinden alınır.
        is_total_goal_range = "toplam gol araligi" in market_name

        if not is_half_both_teams_to_score and not is_total_goal_range:
            continue

        for option in options:
            if not isinstance(option, dict):
                continue

            option_name = iddaa_metin_normalize(
                option.get("n") or option.get("name") or option.get("label")
            ).replace(" ", "")
            odd_value = option.get("odd")
            if odd_value is None:
                odd_value = option.get("o")
            if odd_value is None:
                odd_value = option.get("odds")
            odd = oran_float(odd_value)

            if odd is None or odd <= 1.0:
                continue

            if is_half_both_teams_to_score and option_name in ("evetevet", "yesyes"):
                evet_evet = odd

            if is_total_goal_range and option_name in ("01gol", "0ile1gol"):
                sifir_bir = odd

    return evet_evet, sifir_bir

async def evet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Doğru İddaa marketlerinde Evet/Evet < 0-1 Gol olan en yakın maçı bulur."""
    await update.message.reply_text("⏳ /evet analizi başladı, oranlar taranıyor...")
    try:
        payload = await asyncio.to_thread(
            iddaa_json_get, f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now = datetime.now(ISTANBUL)
        now_ts = now.timestamp()
        today = now.date()
        events = [
            e for e in events if isinstance(e, dict) and not e.get("il")
            and isinstance(e.get("d"), (int, float)) and e["d"] > now_ts
            and datetime.fromtimestamp(e["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL).date() == today
        ]

        def event_detail(event):
            try:
                detail = iddaa_json_get(f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}")
                detail_data = detail.get("data") or {}
                markets = (
                    detail_data.get("m")
                    or detail_data.get("markets")
                    or event.get("m")
                    or []
                )
                ee, zero_one = iddaa_evet_evet_oranlari(markets)
                return event, ee, zero_one
            except Exception:
                logging.exception("İddaa /evet maç detayı okunamadı.")
                return event, None, None

        results = await asyncio.gather(*[
            asyncio.to_thread(event_detail, event) for event in events
        ])

        candidates = []
        for event, ee, zero_one in results:
            # İki oran da doğru isimli marketlerden gelmeli.
            # Ayrıca Evet/Evet mutlaka 0-1 Gol oranından düşük olmalı.
            if ee is None or zero_one is None or ee >= zero_one:
                continue

            event_time = datetime.fromtimestamp(
                event["d"], tz=ZoneInfo("UTC")
            ).astimezone(ISTANBUL)
            candidates.append((
                zero_one - ee, event_time, event, ee, zero_one
            ))

        if not candidates:
            nearest = []
            for event, ee, zero_one in results:
                if ee is None or zero_one is None:
                    continue
                event_time = datetime.fromtimestamp(event["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL)
                nearest.append((abs(ee - zero_one), event_time, event, ee, zero_one))
            if nearest:
                fark, event_time, event, ee, zero_one = min(nearest, key=lambda x: (x[0], x[1]))
                await mesaj_gonder(update, [
                    "🔍 BUGÜN EVET/EVET < 0-1 GOL EŞLEŞMESİ YOK.",
                    "📌 KRİTERE EN YAKIN ADAY",
                    f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
                    f"🏆 {event.get('cn') or ''}",
                    f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
                    f"Evet/Evet: {ee:.2f}", f"0-1 Gol: {zero_one:.2f}",
                    f"Oran farkı: {fark:.2f}",
                    "⚠️ Koşul sağlanmadı; bu yalnızca en yakın adaydır."
                ])
            elif events:
                event = min(events, key=lambda e: e["d"])
                event_time = datetime.fromtimestamp(event["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL)
                await mesaj_gonder(update, [
                    "🔍 BUGÜN EVET/EVET EŞLEŞMESİ YOK.",
                    "📌 ORANLARI ALINAMAYAN EN YAKIN MAÇ",
                    f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
                    f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
                    "⚠️ Gerekli oranlar alınamadığı için yakınlık hesaplanamadı."
                ])
            else:
                await update.message.reply_text("🔍 BUGÜN EVET/EVET EŞLEŞMESİ YOK.\nEn yakın başlamamış maç bulunamadı.")
            return

        fark, event_time, event, ee, zero_one = min(
            candidates, key=lambda x: (x[0], x[1])
        )
        lines = [
            "🎯 İDDAA.COM /EVET — EN YAKIN ORAN",
            f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
            f"🏆 {event.get('cn') or ''}",
            f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
            f"Evet/Evet: {ee:.2f}",
            f"0-1 Gol: {zero_one:.2f}",
            f"İki oran arasındaki fark: {fark:.2f}"
        ]
        await mesaj_gonder(update, lines)
    except Exception:
        logging.exception("İddaa.com /evet oran taraması başarısız")
        await update.message.reply_text("HATA")


def iddaa_iy_oranlari(markets):
    """KG Yok (t=2, st=89) ve İlk Yarı Sonucu (t=2, st=88) oranları."""
    kg_yok = None
    ilk_yari_1 = None
    ilk_yari_2 = None
    for market in markets or []:
        if not isinstance(market, dict):
            continue
        market_type = str(market.get("t"))
        sub_type = str(market.get("st"))
        market_name = iddaa_metin_normalize(iddaa_market_adi(market))
        options = market.get("o") or market.get("options") or []
        for option in options:
            if not isinstance(option, dict):
                continue
            option_name = iddaa_metin_normalize(option.get("n") or option.get("name"))
            odd = oran_float(option.get("odd") if option.get("odd") is not None else option.get("o"))
            if odd is None or odd <= 1.0:
                continue
            if (market_type == "2" and sub_type == "89") or "karsilikli gol" in market_name:
                if option_name in ("yok", "hayir"):
                    kg_yok = odd
            if (market_type == "2" and sub_type == "88") or (
                ("ilk yari" in market_name or "1 yari" in market_name)
                and "sonuc" in market_name
            ):
                if option_name in ("1", "ev sahibi"):
                    ilk_yari_1 = odd
                elif option_name in ("2", "deplasman"):
                    ilk_yari_2 = odd
    return kg_yok, ilk_yari_1, ilk_yari_2


async def iy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """KG Yok ve İlk Yarı 1/2 oranlarında 2.00 hedefine en yakın maçı bulur."""
    try:
        payload = await asyncio.to_thread(
            iddaa_json_get, f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now = datetime.now(ISTANBUL)
        now_ts = now.timestamp()
        today = now.date()
        events = [
            e for e in events if isinstance(e, dict) and not e.get("il")
            and isinstance(e.get("d"), (int, float)) and e["d"] > now_ts
            and datetime.fromtimestamp(e["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL).date() == today
        ]

        def event_detail(event):
            try:
                detail = iddaa_json_get(f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}")
                markets = (detail.get("data") or {}).get("m") or (detail.get("data") or {}).get("markets")
                if markets is None:
                    markets = event.get("m") or []
                kg, iy1, iy2 = iddaa_iy_oranlari(markets)
                return event, kg, iy1, iy2
            except Exception:
                return event, None, None, None

        results = await asyncio.gather(*[
            asyncio.to_thread(event_detail, event) for event in events
        ])

        candidates = []
        for event, kg, iy1, iy2 in results:
            if kg is None:
                continue
            for label, odd in (("İlk Yarı 1", iy1), ("İlk Yarı 2", iy2)):
                if odd is None:
                    continue
                distance = abs(kg - 2.00) + abs(odd - 2.00)
                event_time = datetime.fromtimestamp(
                    event["d"], tz=ZoneInfo("UTC")
                ).astimezone(ISTANBUL)
                candidates.append((distance, event_time, event, kg, label, odd))

        if not candidates:
            if events:
                event = min(events, key=lambda e: e["d"])
                event_time = datetime.fromtimestamp(event["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL)
                await mesaj_gonder(update, [
                    "🔍 BUGÜN /İY ORAN EŞLEŞMESİ YOK.",
                    "📌 ORANLARI ALINAMAYAN EN YAKIN MAÇ",
                    f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
                    f"🏆 {event.get('cn') or ''}",
                    f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
                    "⚠️ Gerekli oranlar alınamadığı için yakınlık hesaplanamadı."
                ])
            else:
                await update.message.reply_text("🔍 BUGÜN /İY ORAN EŞLEŞMESİ YOK.\\nEn yakın başlamamış maç bulunamadı.")
            return

        distance, event_time, event, kg, label, odd = min(
            candidates, key=lambda x: (x[0], x[1])
        )
        lines = [
            "🎯 İDDAA.COM /İY — EN YAKIN ORAN",
            f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
            f"🏆 {event.get('cn') or ''}",
            f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
            f"KG Yok: {kg:.2f}",
            f"{label}: {odd:.2f}",
            f"2.00 hedefine toplam fark: {distance:.2f}"
        ]
        await mesaj_gonder(update, lines)
    except Exception:
        logging.exception("İddaa.com /iy oran taraması başarısız")
        await update.message.reply_text("HATA")

def iddaa_ms_iy_oranlari(markets):
    """Maç Sonucu (t=1, st=1) ve İlk Yarı Sonucu (t=2, st=88)."""
    ms1 = ms2 = iy1 = iy2 = None
    for market in markets or []:
        if not isinstance(market, dict):
            continue
        market_type = str(market.get("t"))
        sub_type = str(market.get("st"))
        market_name = iddaa_metin_normalize(iddaa_market_adi(market))
        options = market.get("o") or market.get("options") or []
        is_half = (
            (market_type == "2" and sub_type == "88")
            or "ilk yari" in market_name or "1 yari" in market_name
        )
        is_full = (
            (market_type == "1" and sub_type == "1")
            or (not is_half and (
                "mac sonucu" in market_name or market_name in ("1x2", "match result")
            ))
        )
        if not is_half and not is_full:
            continue
        for option in options:
            if not isinstance(option, dict):
                continue
            name = iddaa_metin_normalize(option.get("n") or option.get("name"))
            odd = oran_float(option.get("odd") if option.get("odd") is not None else option.get("o"))
            if odd is None or odd <= 1.0:
                continue
            if name in ("1", "ev sahibi"):
                if is_half:
                    iy1 = odd
                else:
                    ms1 = odd
            elif name in ("2", "deplasman"):
                if is_half:
                    iy2 = odd
                else:
                    ms2 = odd
    return ms1, ms2, iy1, iy2


def mackolik_ms_oran_haritasi():
    """Maçkolik canlı akışındaki doğrulanmış MS 1-X-2 oranlarını eşleştirir."""
    response = requests.get(
        MACKOLIK_URL,
        params={"group": 0},
        impersonate="chrome120",
        headers=HEADERS,
        timeout=30
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("m") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Maçkolik canlı oran akışı geçersiz.")

    sonuc = {}
    for row in rows:
        if not isinstance(row, list) or len(row) <= 20 or row[23] != 1:
            continue
        if row[14] in (None, 0, "0", "") or str(row[5]) not in ("0", "12"):
            continue
        try:
            dt = datetime.strptime(
                f"{row[35]} {row[16]}", "%d/%m/%Y %H:%M"
            ).replace(tzinfo=ISTANBUL)
            oranlar = tuple(oran_float(row[i]) for i in (18, 19, 20))
        except (TypeError, ValueError, IndexError):
            continue
        if dt <= datetime.now(ISTANBUL):
            continue
        ev = iddaa_metin_normalize(row[2])
        dep = iddaa_metin_normalize(row[4])
        if not ev or not dep:
            continue
        sonuc[(ev, dep, dt.date())] = {
            "ms1": oranlar[0] if oranlar[0] and oranlar[0] > 1.0 else None,
            "msx": oranlar[1] if oranlar[1] and oranlar[1] > 1.0 else None,
            "ms2": oranlar[2] if oranlar[2] and oranlar[2] > 1.0 else None
        }
    return sonuc


async def ms(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """MS1/MS2 ile İY1/İY2 oranları arasındaki farkı en düşük olan maçı bulur."""
    await update.message.reply_text("⏳ /ms analizi başladı, oranlar taranıyor...")
    try:
        payload = await asyncio.to_thread(
            iddaa_json_get, f"{IDDAA_SPORTSBOOK_URL}/events",
            {"st": 1, "type": 0, "version": 0}
        )
        events = (payload.get("data") or {}).get("events") or []
        now = datetime.now(ISTANBUL)
        now_ts = now.timestamp()
        today = now.date()
        events = [
            e for e in events if isinstance(e, dict) and not e.get("il")
            and isinstance(e.get("d"), (int, float)) and e["d"] > now_ts
            and datetime.fromtimestamp(e["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL).date() == today
        ]

        try:
            mackolik_ms = await asyncio.to_thread(mackolik_ms_oran_haritasi)
            logging.info("Maçkolik /ms doğrudan oranları: %s maç", len(mackolik_ms))
        except Exception:
            logging.exception("Maçkolik /ms canlı oranları alınamadı; İddaa MS oranı yedeği kullanılacak.")
            mackolik_ms = {}

        def event_detail(event):
            try:
                detail = iddaa_json_get(f"{IDDAA_SPORTSBOOK_URL}/event/{event['i']}")
                markets = (detail.get("data") or {}).get("m") or (detail.get("data") or {}).get("markets")
                if markets is None:
                    markets = event.get("m") or []
                ms1, ms2, iy1, iy2 = iddaa_ms_iy_oranlari(markets)
            except Exception:
                ms1, ms2, iy1, iy2 = None, None, None, None

            event_date = datetime.fromtimestamp(
                event["d"], tz=ZoneInfo("UTC")
            ).astimezone(ISTANBUL).date()
            key = (
                iddaa_metin_normalize(event.get("hn")),
                iddaa_metin_normalize(event.get("an")),
                event_date
            )
            direct = mackolik_ms.get(key)
            ms_source = "İddaa"
            if direct:
                if direct.get("ms1") is not None:
                    ms1 = direct["ms1"]
                    ms_source = "Maçkolik"
                if direct.get("ms2") is not None:
                    ms2 = direct["ms2"]
                    ms_source = "Maçkolik" if ms_source == "İddaa" else ms_source
            return event, ms1, ms2, iy1, iy2, ms_source

        results = await asyncio.gather(*[
            asyncio.to_thread(event_detail, event) for event in events
        ])

        candidates = []
        for event, ms1, ms2, iy1, iy2, ms_source in results:
            for ms_label, ms_odd in (("MS1", ms1), ("MS2", ms2)):
                if ms_odd is None:
                    continue
                for iy_label, iy_odd in (("İY1", iy1), ("İY2", iy2)):
                    if iy_odd is None:
                        continue
                    difference = abs(ms_odd - iy_odd)
                    event_time = datetime.fromtimestamp(
                        event["d"], tz=ZoneInfo("UTC")
                    ).astimezone(ISTANBUL)
                    candidates.append((
                        difference, event_time, event,
                        ms_label, ms_odd, iy_label, iy_odd
                    ))

        if not candidates:
            if events:
                event = min(events, key=lambda e: e["d"])
                event_time = datetime.fromtimestamp(event["d"], tz=ZoneInfo("UTC")).astimezone(ISTANBUL)
                await mesaj_gonder(update, [
                    "🔍 BUGÜN /MS ORAN EŞLEŞMESİ YOK.",
                    "📌 ORANLARI ALINAMAYAN EN YAKIN MAÇ",
                    f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
                    f"🏆 {event.get('cn') or ''}",
                    f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
                    "⚠️ Gerekli oranlar alınamadığı için yakınlık hesaplanamadı."
                ])
            else:
                await update.message.reply_text("🔍 BUGÜN /MS ORAN EŞLEŞMESİ YOK.\\nEn yakın başlamamış maç bulunamadı.")
            return

        difference, event_time, event, ms_label, ms_odd, iy_label, iy_odd = min(
            candidates, key=lambda x: (x[0], x[1])
        )
        lines = [
            "🎯 MAÇKOLİK / İDDAA /MS — EN YAKIN ORAN",
            f"🏟 {event.get('hn') or 'Ev sahibi'} - {event.get('an') or 'Deplasman'}",
            f"🏆 {event.get('cn') or ''}",
            f"📅 {event_time.strftime('%d.%m.%Y')}  🕒 {event_time.strftime('%H:%M')}",
            f"{ms_label} ({ms_source}): {ms_odd:.2f}",
            f"{iy_label} (İddaa): {iy_odd:.2f}",
            f"İki oran arasındaki fark: {difference:.2f}"
        ]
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
        await mesaj_gonder(update, yakin_aday_satirlari(
            "🔍 BUGÜN 2/1 VEYA 1/2 BİTEN MAÇ YOK.",
            en_yakin_siralama_adayi(lig, saat, saat07, now)
        ))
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
        en_yakinlar = aralik_en_yakin_adayi_bul(
            [("Gece", saat), ("Saat", saat07), ("Lig", lig)],
            now
        )

        if not en_yakinlar:
            await update.message.reply_text(
                "Bugün tam aralık eşleşmesi yok; en yakın aday da bulunamadı."
            )
            return

        en_yakin = en_yakinlar[0]
        saat_sira = gunluk_sira_haritasi(saat)
        saat07_sira = gunluk_sira_haritasi(saat07)
        lig_sira = {m["id"]: i for i, m in enumerate(lig, 1)}

        await mesaj_gonder(update, [
            "🔍 BUGÜN TAM ARALIK EŞLEŞMESİ YOK.",
            "📌 KRİTERE EN YAKIN ADAY",
            f"🏟 {en_yakin['name']}",
            f"📅 {en_yakin['date']}  🕒 {en_yakin['time']}",
            f"🌙 Gece sırası: {saat_sira.get(en_yakin['id'], '-')}",
            f"⏱ Saat sırası: {saat07_sira.get(en_yakin['id'], '-')}",
            f"🏆 Lig sırası: {lig_sira.get(en_yakin['id'], '-')}",
            f"🎯 Yakınlık: {en_yakin['aralik_yakinlik']}/{en_yakin['aralik_kontrol']} komşu maç şartı karşılandı.",
            "🔎 Kontrol:",
            *en_yakin["aralik_detay"],
            "⚠️ Bu maç tam eşleşme değildir; yalnızca en yakın adaydır."
        ])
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
            f"📅 {match['date']}  🕒 {match['time']}\n"            f"🌙 Gece sırası: {match['saat_sira']}\n"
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
        await mesaj_gonder(update, yakin_aday_satirlari(
            "🔍 BUGÜN ÜÇ SIRALAMADAN İKİSİ EŞLEŞEN MAÇ YOK.",
            en_yakin_siralama_adayi(lig, saat, saat07, now)
        ))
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
        await mesaj_gonder(update, yakin_aday_satirlari(
            "🔍 BUGÜN ÇAPRAZ SIRA EŞLEŞMESİ YOK.",
            en_yakin_siralama_adayi(lig, saat, saat07, now)
        ))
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
        await mesaj_gonder(update, yakin_aday_satirlari(
            "🔍 BUGÜN LİG RADAR EŞLEŞMESİ YOK.",
            en_yakin_siralama_adayi(lig_listesi, saat, saat07, now)
        ))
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
        await mesaj_gonder(update, yakin_aday_satirlari(
            "🔍 BUGÜN TERS SAAT - LİG EŞLEŞMESİ YOK.",
            en_yakin_siralama_adayi(lig_listesi, saat, saat07, now)
        ))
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
        await mesaj_gonder(update, yakin_aday_satirlari(
            "🔍 BUGÜN DÜNLÜK LİG RADAR EŞLEŞMESİ YOK.",
            en_yakin_siralama_adayi(bugun_lig, bugun_lig, bugun_lig, now)
        ))
        return

    sirali = sorted(
        bulunanlar.values(),
        key=lambda match: match["datetime"]
    )

    lines = [
        "🔎 DÜNLÜK LİG RADAR",        f"Bulunan başlamamış maç: {len(sirali)}",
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
        await mesaj_gonder(update, yakin_aday_satirlari(
            "🔍 BUGÜN 3'LÜK RADAR EŞLEŞMESİ YOK.",
            en_yakin_siralama_adayi(bugun_lig, bugun_saat, bugun_saat07, now)
        ))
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
    tarihler = [
        now.date() - timedelta(days=2),
        now.date() - timedelta(days=1),
        now.date()
    ]

    try:
        gunluk_veriler = await asyncio.gather(*[
            asyncio.to_thread(mackolik_verisini_cek, tarih)
            for tarih in tarihler
        ])

        # Her günün Maçkolik sırasını kendi içinde koru.
        # Üç günlük rapor yalnızca sonuçları bir araya getirir; günler
        # arasında sıra numarası kaydırılmaz veya toplanmaz.
        bulunan = {ad: [] for ad in ("lig", "gece", "saat", "gece_ters")}

        for tarih, (_, gunun_maclari) in zip(tarihler, gunluk_veriler):
            gunun_maclari = [
                match for match in gunun_maclari
                if match.get("datetime") is not None
                and match["datetime"].date() == tarih
            ]

            zaman_sirasi = sorted(
                gunun_maclari, key=lambda match: match["datetime"]
            )
            lig = sorted(
                gunun_maclari,
                key=lambda match: (
                    match.get("order") is None,
                    match.get("order") if match.get("order") is not None else 999999
                )
            )
            # Gece, günün tamamıdır: 00:00–23:59.
            gece = zaman_sirasi
            saat = [
                match for match in zaman_sirasi
                if match["datetime"].hour >= 7
            ]

            gun_siralari = {
                "lig": {m["id"]: m.get("order") for m in lig},
                "gece": {m["id"]: i for i, m in enumerate(gece, 1)},
                "saat": {m["id"]: i for i, m in enumerate(saat, 1)},
                "gece_ters": {
                    m["id"]: i
                    for i, m in enumerate(reversed(gece), 1)
                }
            }

            etiket = (
                "İki gün önce" if tarih == tarihler[0]
                else "Dün" if tarih == tarihler[1]
                else "Bugün"
            )
            for match in gunun_maclari:
                if match.get("result") not in ("2/1", "1/2"):
                    continue

                # Her maç Gece ve Gece Ters kapsamındadır.
                # Saat ise bunun 07:00–23:59 alt kümesidir.
                kategoriler = ["lig", "gece", "gece_ters"]
                if match["datetime"].hour >= 7:
                    kategoriler.append("saat")

                for kategori in kategoriler:
                    sira = gun_siralari[kategori].get(match["id"])
                    if isinstance(sira, int):
                        bulunan[kategori].append((tarih, etiket, sira))

        def siralar_yaz(degerler):
            if not degerler:
                return "Yok"
            # Üç günün sıra numaralarını birleştir; her günün ham sırası
            # korunur, değerler yalnızca küçükten büyüğe sıralanır.
            # Aynı sıra farklı günlerde tekrar ederse tekrar gösterilir.
            return " - ".join(
                str(sira) for sira in sorted(item[2] for item in degerler)
            )

        lines = [
            "📌 Z RAPORU",
            "📆 Son 3 gün — güncel sıra numaraları",
            f"Gece: {siralar_yaz(bulunan['gece'])}",
            f"Saat: {siralar_yaz(bulunan['saat'])}",
            f"Lig: {siralar_yaz(bulunan['lig'])}",
            f"Gece Ters: {siralar_yaz(bulunan['gece_ters'])}"
        ]

    except Exception as error:
        logging.exception("Z raporu veri hatası")
        await update.message.reply_text(
            f"❌ Z RAPORU HATASI\\n\\n{str(error)[:1500]}"
        )
        return

    await mesaj_gonder(update, lines)


async def gunlukz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(ISTANBUL)
    tarih = now.date()

    try:
        _, maclar = await asyncio.to_thread(mackolik_verisini_cek, tarih)
        maclar = [
            match for match in maclar
            if match.get("datetime") is not None
            and match["datetime"].date() == tarih
        ]

        gunun_zaman_sirasi = sorted(maclar, key=lambda match: match["datetime"])
        # Gece, günün tamamıdır: 00:00–23:59.
        gece = gunun_zaman_sirasi
        saat = [
            match for match in gunun_zaman_sirasi
            if match["datetime"].hour >= 7
        ]
        lig = sorted(
            maclar,
            key=lambda match: (
                match.get("order") is None,
                match.get("order") if match.get("order") is not None else 999999
            )
        )

        siralar = {
            "lig": {m["id"]: m["order"] for m in lig},
            "gece": {m["id"]: i for i, m in enumerate(gece, 1)},
            "saat": {m["id"]: i for i, m in enumerate(saat, 1)},
            "gece_ters": {
                m["id"]: i
                for i, m in enumerate(reversed(gunun_zaman_sirasi), 1)
            }
        }
        bulunan = {ad: [] for ad in siralar}

        for match in maclar:
            if match.get("result") not in ("2/1", "1/2"):
                continue

            match_id = match["id"]
            # Her maç Gece ve Gece Ters'e girer.
            for ad in ("gece", "gece_ters"):
                sira = siralar[ad].get(match_id)
                if sira is not None:
                    bulunan[ad].append(sira)

            sira = siralar["lig"].get(match_id)
            if sira is not None:
                bulunan["lig"].append(sira)

            if match["datetime"].hour >= 7:
                sira = siralar["saat"].get(match_id)
                if sira is not None:
                    bulunan["saat"].append(sira)

        def siralari_yaz(degerler):
            return " - ".join(map(str, sorted(degerler))) if degerler else "Yok"

        lines = [
            "📌 GÜNLÜK Z RAPORU",
            f"📆 {tarih.strftime('%d.%m.%Y')}",
            f"Gece: {siralari_yaz(bulunan['gece'])}",
            f"Saat: {siralari_yaz(bulunan['saat'])}",
            f"Lig: {siralari_yaz(bulunan['lig'])}",
            f"Gece Ters: {siralari_yaz(bulunan['gece_ters'])}"
        ]

    except Exception as error:
        logging.exception("Günlük Z raporu veri hatası")
        await update.message.reply_text(
            f"❌ GÜNLÜK Z RAPORU HATASI\\n\\n{str(error)[:1500]}"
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
        "EŞLEŞMESİ YOK",
        "ESLESMESI YOK",
        "MAÇ YOK",
        "MAC YOK",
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

    # Otomatik bildirim yalnızca bugün başlayacak maç için gönderilir.
    # Rapor içindeki ilk tarih, bildirimin ana maç tarihidir.
    tarih_eslesmesi = re.search(r"(?<!\\d)(\\d{1,2})[./-](\\d{1,2})[./-](\\d{2,4})(?!\\d)", tam_metin)
    if not tarih_eslesmesi:
        return []
    gun, ay, yil = (int(x) for x in tarih_eslesmesi.groups())
    if yil < 100:
        yil += 2000
    try:
        rapor_tarihi = datetime(yil, ay, gun).date()
    except ValueError:
        return []
    if rapor_tarihi != datetime.now(ISTANBUL).date():
        return []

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
                        command                    )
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


async def mackolik_cache_worker():
    """Keep today's feed warm so Telegram commands can answer from memory."""
    while True:
        try:
            await asyncio.to_thread(mackolik_verisini_cek, datetime.now(ISTANBUL).date())
        except Exception:
            logging.exception("Maçkolik arka plan önbellek yenilemesi başarısız")
        await asyncio.sleep(20)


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
        BotCommand("gunlukz", "Günlük Z raporunu göster"),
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
    # İlk veriyi komutlar kullanılmadan yükle; sonraki yenilemeler arka planda.
    try:
        await asyncio.to_thread(mackolik_verisini_cek, datetime.now(ISTANBUL).date())
    except Exception:
        logging.exception("Maçkolik ilk önbellek yüklemesi başarısız")
    application.bot_data["mackolik_cache_task"] = asyncio.create_task(mackolik_cache_worker())
    application.bot_data["bildirim_task"] = asyncio.create_task(bildirimleri_tara(application))


async def bildirim_durdur(application):
    for task_name in ("bildirim_task", "mackolik_cache_task"):
        task = application.bot_data.get(task_name)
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
    application.add_handler(CommandHandler("gunlukz", gunlukz))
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