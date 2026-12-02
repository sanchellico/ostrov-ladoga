#!/usr/bin/env python3
"""Telegram bot to manage Villa Ladoga availability.json"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
ADMINS = BASE / "admins.json"
AVAIL = Path(os.environ.get("AVAIL_PATH", "/var/www/villa-ladoga/availability.json"))
PROXY = os.environ.get("TG_PROXY", "https://tg-proxy.sanchellico.workers.dev/bot")

DATE_RE = re.compile(r"(\d{1,2}[./]\d{1,2}[./]\d{2,4}|\d{4}-\d{2}-\d{2})")


def load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)


def token() -> str:
    cfg = load_json(CONFIG, {})
    t = cfg.get("token") or os.environ.get("BOT_TOKEN")
    if not t:
        raise SystemExit("BOT token missing in config.json")
    return t


def api(method: str, payload: dict | None = None, http_get: bool = False):
    url = f"{PROXY}{token()}/{method}"
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; VillaLadogaBot/1.0)",
        "Accept": "application/json",
    }
    if http_get:
        if payload:
            url += "?" + urllib.parse.urlencode(
                {
                    k: (json.dumps(v) if isinstance(v, (list, dict)) else v)
                    for k, v in payload.items()
                }
            )
        req = urllib.request.Request(url, headers=headers, method="GET")
    else:
        headers = {**headers, "Content-Type": "application/json"}
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method="POST",
        )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.load(resp)


def send(chat_id: int, text: str) -> None:
    api("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})


def parse_date(raw: str):
    raw = raw.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d.%m.%y", "%d/%m/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Не понял дату: {raw}")


def dstr(d) -> str:
    return d.strftime("%Y-%m-%d")


def dru(d) -> str:
    return d.strftime("%d.%m.%Y")


def load_avail():
    data = load_json(AVAIL, {"updated": dstr(datetime.now().date()), "busy": []})
    data.setdefault("busy", [])
    return data


def save_avail(data) -> None:
    data["updated"] = dstr(datetime.now().date())
    data["note"] = (
        "Укажите занятые периоды в формате YYYY-MM-DD. "
        "Даты вне списка считаются свободными."
    )
    save_json(AVAIL, data)


def admins() -> set[int]:
    data = load_json(ADMINS, {"ids": []})
    return set(int(x) for x in data.get("ids", []))


def add_admin(uid: int) -> None:
    data = load_json(ADMINS, {"ids": []})
    ids = set(int(x) for x in data.get("ids", []))
    ids.add(uid)
    save_json(ADMINS, {"ids": sorted(ids)})


def is_allowed(uid: int) -> bool:
    ids = admins()
    if not ids:
        return True
    return uid in ids


def help_text() -> str:
    return (
        "Villa Ladoga — занятость на сайте\n\n"
        "/dates — список занятых дат\n"
        "/busy 10.09.2026 14.09.2026 — занять период\n"
        "/free 10.09.2026 14.09.2026 — освободить период\n"
        "/clear — очистить все занятые даты\n"
        "/help — эта справка\n\n"
        "Даты: ДД.ММ.ГГГГ или ГГГГ-ММ-ДД"
    )


def cmd_dates(chat_id: int) -> None:
    busy = load_avail().get("busy", [])
    if not busy:
        send(chat_id, "Свободно: занятых периодов нет.")
        return
    lines = ["Занято на сайте:"]
    for item in sorted(busy, key=lambda x: x.get("from", "")):
        try:
            a = parse_date(item["from"])
            b = parse_date(item["to"])
            lines.append(f"• {dru(a)} — {dru(b)}")
        except Exception:
            lines.append(f"• {item}")
    send(chat_id, "\n".join(lines))


def overlaps(a_from, a_to, b_from, b_to) -> bool:
    return not (a_to < b_from or b_to < a_from)


def cmd_busy(chat_id: int, args: str) -> None:
    dates = DATE_RE.findall(args)
    if len(dates) < 2:
        send(chat_id, "Формат: /busy 10.09.2026 14.09.2026")
        return
    start, end = parse_date(dates[0]), parse_date(dates[1])
    if end < start:
        start, end = end, start
    data = load_avail()
    data["busy"].append({"from": dstr(start), "to": dstr(end)})
    ranges = []
    for item in data["busy"]:
        try:
            ranges.append([parse_date(item["from"]), parse_date(item["to"])])
        except Exception:
            continue
    ranges.sort()
    merged = []
    for cur in ranges:
        if not merged or cur[0] > merged[-1][1] + timedelta(days=1):
            merged.append(cur)
        else:
            merged[-1][1] = max(merged[-1][1], cur[1])
    data["busy"] = [{"from": dstr(a), "to": dstr(b)} for a, b in merged]
    save_avail(data)
    send(chat_id, f"Занято: {dru(start)} — {dru(end)}\nКалендарь на сайте обновлён.")


def cmd_free(chat_id: int, args: str) -> None:
    dates = DATE_RE.findall(args)
    if len(dates) < 2:
        send(chat_id, "Формат: /free 10.09.2026 14.09.2026")
        return
    start, end = parse_date(dates[0]), parse_date(dates[1])
    if end < start:
        start, end = end, start
    data = load_avail()
    kept = []
    for item in data.get("busy", []):
        try:
            a = parse_date(item["from"])
            b = parse_date(item["to"])
        except Exception:
            kept.append(item)
            continue
        if not overlaps(a, b, start, end):
            kept.append(item)
            continue
        if start <= a and end >= b:
            continue
        if start > a:
            kept.append({"from": dstr(a), "to": dstr(min(b, start - timedelta(days=1)))})
        if end < b:
            kept.append({"from": dstr(max(a, end + timedelta(days=1))), "to": dstr(b)})
    data["busy"] = kept
    save_avail(data)
    send(chat_id, f"Освобождено: {dru(start)} — {dru(end)}")


def cmd_clear(chat_id: int) -> None:
    data = load_avail()
    data["busy"] = []
    save_avail(data)
    send(chat_id, "Все занятые даты очищены.")


def handle_message(msg: dict) -> None:
    chat = msg.get("chat") or {}
    fr = msg.get("from") or {}
    chat_id = chat.get("id")
    uid = fr.get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return

    if text.startswith("/start"):
        ids = admins()
        if not ids:
            add_admin(uid)
            send(chat_id, f"Вы админ (id {uid}).\n\n" + help_text())
        elif uid in ids:
            send(chat_id, "Снова на связи.\n\n" + help_text())
        else:
            send(chat_id, "Нет доступа. Попросите добавить ваш Telegram id в admins.")
        return

    if not is_allowed(uid):
        send(chat_id, "Нет доступа.")
        return

    if text.startswith("/help"):
        send(chat_id, help_text())
    elif text.startswith("/dates"):
        cmd_dates(chat_id)
    elif text.startswith("/busy"):
        cmd_busy(chat_id, text)
    elif text.startswith("/free"):
        cmd_free(chat_id, text)
    elif text.startswith("/clear"):
        cmd_clear(chat_id)
    else:
        send(chat_id, "Не понял. /help")


def main() -> None:
    offset = 0
    print("villa-ladoga-bot started", flush=True)
    try:
        print("deleteWebhook:", api("deleteWebhook", {"drop_pending_updates": False}), flush=True)
    except Exception as exc:
        print("deleteWebhook error:", exc, flush=True)

    while True:
        try:
            data = api(
                "getUpdates",
                {
                    "timeout": 30,
                    "offset": offset,
                    "allowed_updates": json.dumps(["message"]),
                },
                http_get=True,
            )
            for upd in data.get("result", []):
                offset = max(offset, int(upd["update_id"]) + 1)
                msg = upd.get("message")
                if msg:
                    handle_message(msg)
        except Exception as exc:
            print("error:", exc, flush=True)
            time.sleep(3)


if __name__ == "__main__":
    main()
