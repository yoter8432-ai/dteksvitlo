import json
import os
import re
import time
from datetime import datetime
from typing import Optional

from curl_cffi import requests
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class AddressRequest(BaseModel):
    city: str
    street: str
    house: Optional[str] = ""

BASE_CACHE = {"ts": 0, "csrf": "", "updateFact": "", "fact": {}, "cookies": {}}
STREET_CACHE = {}

IMPERSONATE_BROWSER = "chrome124"


@app.get("/")
def health_check():
    return {"status": "ok", "service": "DTEK Dnipropetrovsk API"}


def get_base_data():
    now = time.time()
    if BASE_CACHE["fact"] and (now - BASE_CACHE["ts"] < 900):
        return BASE_CACHE

    session = requests.Session(impersonate=IMPERSONATE_BROWSER)
    resp = session.get(
        "https://dtek.dnem.com.ua/ua/shutdowns",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
        },
        timeout=25,
    )
    html = resp.text

    csrf_match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html, re.I)
    csrf = csrf_match.group(1) if csrf_match else ""

    fact = {}
    update_fact = datetime.now().strftime("%d.%m.%Y %H:%M")
    fact_match = re.search(r"DisconSchedule\.fact\s*=\s*(\{.*?\});", html, re.S)
    if fact_match:
        try:
            fact_json = json.loads(fact_match.group(1))
            fact = fact_json.get("data", {})
            if fact_json.get("update"):
                update_fact = fact_json["update"]
        except Exception:
            pass

    if fact:
        BASE_CACHE["ts"] = now
        BASE_CACHE["csrf"] = csrf
        BASE_CACHE["updateFact"] = update_fact
        BASE_CACHE["fact"] = fact
        BASE_CACHE["cookies"] = session.cookies.get_dict()

    return BASE_CACHE


def map_dtek_day(day_schedule: dict) -> list:
    res = []
    for h in range(1, 25):
        val = day_schedule.get(str(h), "yes")
        if val == "yes":
            res.append("on")
        elif val == "no":
            res.append("off")
        else:
            res.append("maybe")
    return res


@app.post("/schedule")
@app.get("/schedule")
def get_schedule(req: Optional[AddressRequest] = None, city: str = "", street: str = "", house: str = ""):
    if req:
        city = req.city.strip()
        street = req.street.strip()
        house = (req.house or "").strip()
    else:
        city = city.strip()
        street = street.strip()
        house = house.strip()

    if not city or not street:
        return {"ok": False, "error": "Вкажіть місто та вулицю"}

    try:
        base = get_base_data()
    except Exception as e:
        return {"ok": False, "error": f"Помилка з'єднання з ДТЕК: {e}"}

    if not base["fact"]:
        return {"ok": False, "error": "Не вдалося обійти захист ДТЕК (Cloudflare). Спробуйте через хвилину."}

    cache_key = f"{city.lower()}|{street.lower()}"
    now = time.time()
    street_resp = None

    if cache_key in STREET_CACHE and (now - STREET_CACHE[cache_key]["ts"] < 600):
        street_resp = STREET_CACHE[cache_key]["data"]
    else:
        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://dtek.dnem.com.ua",
            "Referer": "https://dtek.dnem.com.ua/ua/shutdowns",
        }
        if base["csrf"]:
            headers["X-CSRF-Token"] = base["csrf"]

        payload = {
            "method": "getHomeNum",
            "data[0][name]": "city",
            "data[0][value]": city,
            "data[1][name]": "street",
            "data[1][value]": street,
            "data[2][name]": "updateFact",
            "data[2][value]": base["updateFact"],
        }

        try:
            r = requests.post(
                "https://dtek.dnem.com.ua/ua/ajax",
                data=payload,
                headers=headers,
                cookies=base["cookies"],
                impersonate=IMPERSONATE_BROWSER,
                timeout=25,
            )
            decoded = r.json()
            if decoded.get("result") and decoded.get("data"):
                street_resp = decoded
                STREET_CACHE[cache_key] = {"ts": now, "data": decoded}
        except Exception as e:
            return {"ok": False, "error": f"Помилка запиту вулиці: {e}"}

    if not street_resp or not street_resp.get("data"):
        return {
            "ok": False,
            "error": "Вулицю не знайдено. Перевірте точну назву (наприклад: м. Дніпро, вул. Бесемерівська).",
        }

    houses_data = street_resp["data"]
    available_houses = list(houses_data.keys())

    if not house:
        return {"ok": True, "houses": available_houses}

    house_info = None
    matched_house = house
    for h_key, h_val in houses_data.items():
        if h_key.strip().lower() == house.lower():
            house_info = h_val
            matched_house = h_key
            break

    if not house_info:
        return {
            "ok": False,
            "error": "Будинок не знайдено на цій вулиці",
            "houses": available_houses,
        }

    reasons = house_info.get("sub_type_reason") or []
    group_code = reasons[0] if reasons else ""
    queue_label = group_code.replace("GPV", "")

    timestamps = sorted(base["fact"].keys())
    today_key = timestamps[0] if len(timestamps) > 0 else None
    tomorrow_key = timestamps[1] if len(timestamps) > 1 else None

    today_hours = (
        map_dtek_day(base["fact"][today_key][group_code])
        if (today_key and group_code in base["fact"].get(today_key, {}))
        else ["on"] * 24
    )
    tomorrow_hours = (
        map_dtek_day(base["fact"][tomorrow_key][group_code])
        if (tomorrow_key and group_code in base["fact"].get(tomorrow_key, {}))
        else ["on"] * 24
    )

    sub_type = house_info.get("sub_type") or ""
    is_emergency = ("екстре" in sub_type.lower()) or ("аварійн" in sub_type.lower())

    return {
        "ok": True,
        "house": matched_house,
        "houses": available_houses,
        "queue": queue_label or "Не вказано",
        "subType": sub_type,
        "startDate": house_info.get("start_date") or "",
        "endDate": house_info.get("end_date") or "",
        "isEmergency": is_emergency,
        "updatedAt": street_resp.get("updateTimestamp") or datetime.now().strftime("%H:%M %d.%m.%Y"),
        "today": today_hours,
        "tomorrow": tomorrow_hours,
    }


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8085))
    uvicorn.run(app, host="0.0.0.0", port=port)
