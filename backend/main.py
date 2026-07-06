from datetime import datetime
from collections import Counter
import re

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import requests

app = FastAPI()

# Configure CORS so the frontend can make requests to this API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Wilayah DIY — key harus SAMA PERSIS dengan key objek `weatherData` di index.html
ADM4_CODES = {
    "Kota Yogyakarta": "34.71.01.1001",
    "Sleman": "34.04.01.2001",
    "Bantul": "34.02.01.2001",
    "Gunungkidul": "34.03.01.2001",
    "Kulon Progo": "34.01.01.2001",
}

HOUR_LABELS = ["0 AM", "3 AM", "6 AM", "9 AM", "12 PM", "3 PM", "6 PM", "9 PM"]


def icon_for(weather_desc_en: str) -> str:
    """Petakan teks kondisi cuaca BMKG ke nama Material Symbols icon yang dipakai UI."""
    d = (weather_desc_en or "").lower()
    if "thunder" in d:
        return "thunderstorm"
    if "rain" in d or "shower" in d or "drizzle" in d:
        return "rainy"
    if "fog" in d or "haze" in d or "mist" in d or "smoke" in d:
        return "foggy"
    if "clear" in d:
        return "wb_sunny"
    if "overcast" in d or ("cloud" in d and "partly" not in d and "mostly" not in d):
        return "cloud"
    if "cloud" in d:
        return "partly_cloudy_day"
    return "cloud"


def compass_bucket(deg) -> str:
    """Bagi 360 derajat jadi 4 kuadran: Utara/Timur/Selatan/Barat (dipakai untuk wind rose)."""
    try:
        deg = float(deg) % 360
    except (TypeError, ValueError):
        return "Utara"
    if deg >= 315 or deg < 45:
        return "Utara"
    if deg < 135:
        return "Timur"
    if deg < 225:
        return "Selatan"
    return "Barat"


def parse_vis_km(vs_text: str, vs_meter=None) -> float:
    if vs_meter:
        try:
            return round(float(vs_meter) / 1000, 1)
        except (TypeError, ValueError):
            pass
    match = re.search(r"[\d.]+", vs_text or "")
    return float(match.group()) if match else 10.0


def summarize_location(raw: dict) -> dict:
    """
    Ubah struktur asli BMKG:
      raw["data"][0]["cuaca"] = [ [slot 3-jam hari-1...], [hari-2...], [hari-3...] ]
    menjadi objek ringkas siap-pakai untuk dashboard (mirip bentuk `weatherData[city]`
    yang sebelumnya di-hardcode di index.html).
    """
    entry = raw["data"][0]
    days = entry.get("cuaca", [])

    # Ratakan semua slot 3-jam-an dari 3 hari jadi satu list, urut waktu
    all_slots = [slot for day in days for slot in day]
    if not all_slots:
        raise ValueError("Tidak ada data cuaca dari BMKG untuk lokasi ini")

    def slot_dt(slot):
        return datetime.strptime(slot["local_datetime"], "%Y-%m-%d %H:%M:%S")

    all_slots.sort(key=slot_dt)
    now = datetime.now()

    # Slot "saat ini": yang paling dekat dengan waktu sekarang (atau slot pertama jika semua di masa lalu/depan)
    current = min(all_slots, key=lambda s: abs((slot_dt(s) - now).total_seconds()))

    # Slot-slot untuk "hari ini" (grup pertama, adalah days[0] dari BMKG)
    today_slots = days[0] if days else []
    today_temps = [s["t"] for s in today_slots] or [current["t"]]

    hourly = [s["t"] for s in today_slots[: len(HOUR_LABELS)]]

    # Ringkasan per hari (maks 3 hari, sesuai batas data BMKG)
    day_names_id = ["Hari Ini", "Besok", "Lusa"]
    daily = []
    for i, day in enumerate(days[:3]):
        if not day:
            continue
        temps = [s["t"] for s in day]
        desc_counts = Counter(s["weather_desc"] for s in day)
        dominant_desc = desc_counts.most_common(1)[0][0]
        dominant_desc_en = next(s["weather_desc_en"] for s in day if s["weather_desc"] == dominant_desc)
        daily.append({
            "label": day_names_id[i] if i < len(day_names_id) else day[0]["local_datetime"][:10],
            "date": day[0]["local_datetime"][:10],
            "high": round(max(temps)),
            "low": round(min(temps)),
            "desc": dominant_desc,
            "icon": icon_for(dominant_desc_en),
        })

    # Distribusi arah angin (dihitung dari seluruh slot yang tersedia, real data)
    bucket_counts = Counter(compass_bucket(s.get("wd_deg")) for s in all_slots)
    total = sum(bucket_counts.values()) or 1
    order = ["Utara", "Timur", "Selatan", "Barat"]
    wind_rose = [round(bucket_counts.get(k, 0) / total * 100) for k in order]
    # Perbaiki pembulatan supaya totalnya tetap 100
    diff = 100 - sum(wind_rose)
    if wind_rose:
        wind_rose[wind_rose.index(max(wind_rose))] += diff

    return {
        "temp": round(current["t"]),
        "desc": current["weather_desc"],
        "icon": icon_for(current["weather_desc_en"]),
        "humidity": round(current["hu"]),
        "high": round(max(today_temps)),
        "low": round(min(today_temps)),
        "wind": round(current.get("ws", 0)),
        "dir": current.get("wd", "-"),
        "vis": parse_vis_km(current.get("vs_text"), current.get("vs")),
        "cloud": round(current.get("tcc", 0)),
        "hourly": hourly,
        "hourlyLabels": HOUR_LABELS[: len(hourly)],
        "daily": daily,
        "windRose": wind_rose,
        "updatedAt": current["local_datetime"],
    }


@app.get("/api/weather")
def get_weather():
    result = {}
    for name, code in ADM4_CODES.items():
        try:
            url = f"https://api.bmkg.go.id/publik/prakiraan-cuaca?adm4={code}"
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            raw = response.json()
            result[name] = summarize_location(raw)
        except (requests.exceptions.RequestException, ValueError, KeyError, IndexError) as e:
            # Satu lokasi gagal tidak boleh menjatuhkan seluruh endpoint
            result[name] = {"error": str(e)}

    if all("error" in v for v in result.values()):
        raise HTTPException(status_code=502, detail="Gagal mengambil data dari BMKG untuk semua wilayah")

    return result


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)