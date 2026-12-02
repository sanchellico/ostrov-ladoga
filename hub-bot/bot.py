#!/usr/bin/env python3
"""Тренировки — хаб: меню ссылок на игровые боты."""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
TG_UA = "TrainingHubBot/1.0"

GAMES = [
    {
        "id": "art",
        "title": "Картина",
        "blurb": "опиши картину",
        "username": "Imagine_find_bot",
    },
    {
        "id": "skazka",
        "title": "Сказочник",
        "blurb": "назови персонажа сказки",
        "username": "SkazochnikGuess_bot",
    },
    {
        "id": "goroskop",
        "title": "Гороскоп",
        "blurb": "назови знак зодиака",
        "username": "Goroskop_try_bot",
    },
    {
        "id": "one2one",
        "title": "Портрет",
        "blurb": "напиши характеристику",
        "username": "One2one_true_bot",
    },
    {
        "id": "poetry",
        "title": "Поэзия",
        "blurb": "продолжи стих",
        "username": "Poetry_skill_bot",
    },
    {
        "id": "wish",
        "title": "Пожелание",
        "blurb": "напиши пожелание",
        "username": "wishes_best_bot",
    },
    {
        "id": "vinyl",
        "title": "Какая пластинка?",
        "blurb": "шуточный бот",
        "username": "vynil_daddy_bot",
    },
]


def load_config() -> dict:
    with CONFIG.open(encoding="utf-8") as f:
        return json.load(f)


def cfg() -> dict:
    c = load_config()
    token = (c.get("token") or os.environ.get("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("BOT token missing in config.json")
    games = c.get("games") or GAMES
    return {
        "token": token,
        "proxy": (c.get("proxy") or "https://tg-proxy.sanchellico.workers.dev/bot").rstrip("/"),
        "bot_username": (c.get("bot_username") or "").strip().lstrip("@") or None,
        "bot_name": (c.get("bot_name") or "Тренировки").strip(),
        "games": games,
        "discussion_group_id": c.get("discussion_group_id"),
    }


def tg_api(c: dict, method: str, payload: dict | None = None, http_get: bool = False) -> dict:
    url = f"{c['proxy']}{c['token']}/{method}"
    headers = {"User-Agent": TG_UA, "Accept": "application/json"}
    if http_get:
        if payload:
            url += "?" + urllib.parse.urlencode(
                {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in payload.items()}
            )
        req = urllib.request.Request(url, headers=headers, method="GET")
    else:
        headers = {**headers, "Content-Type": "application/json"}
        req = urllib.request.Request(
            url, data=json.dumps(payload or {}).encode("utf-8"), headers=headers, method="POST"
        )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.load(resp)


def send_text(
    c: dict,
    chat_id: int,
    text: str,
    reply_markup: dict | None = None,
    parse_mode: str | None = None,
) -> None:
    payload: dict = {
        "chat_id": int(chat_id),
        "text": (text or "")[:4000],
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    tg_api(c, "sendMessage", payload)


def menu_keyboard(c: dict) -> dict:
    rows = []
    for g in c["games"]:
        uname = (g.get("username") or "").lstrip("@")
        if not uname:
            continue
        title = g.get("title") or uname
        rows.append([{"text": title, "url": f"https://t.me/{uname}"}])
    return {"inline_keyboard": rows}


def welcome_text(c: dict) -> str:
    lines = [
        f"«{c['bot_name']}» — меню тренировок.\n",
        "Выберите бота и продолжайте в его личке:",
    ]
    for g in c["games"]:
        title = g.get("title") or "?"
        blurb = g.get("blurb") or ""
        lines.append(f"• {title} — {blurb}" if blurb else f"• {title}")
    lines.append("\nВсе сессии связаны с общей супергруппой.")
    return "\n".join(lines)


def handle_update(c: dict, update: dict) -> None:
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    if chat.get("type") in {"group", "supergroup"}:
        return
    chat_id = chat.get("id")
    if not chat_id:
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    cmd = text.split(maxsplit=1)[0].lower().split("@")[0]
    if cmd in {"/start", "/menu", "/help", "/new"}:
        send_text(c, int(chat_id), welcome_text(c), reply_markup=menu_keyboard(c))
        return
    send_text(
        c,
        int(chat_id),
        "Откройте меню: /start",
        reply_markup=menu_keyboard(c),
    )


def main() -> None:
    c = cfg()
    me = tg_api(c, "getMe", http_get=True)
    uname = ((me.get("result") or {}).get("username") or c.get("bot_username") or "?")
    print(f"hub-bot started, bot=@{uname}, games={len(c['games'])}", flush=True)
    offset = 0
    while True:
        try:
            data = tg_api(
                c,
                "getUpdates",
                {"offset": offset, "timeout": 25, "allowed_updates": ["message"]},
            )
            for upd in data.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                try:
                    handle_update(c, upd)
                except Exception as e:
                    print(f"update failed: {e}", flush=True)
        except Exception as e:
            print(f"poll error: {e}", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    main()
