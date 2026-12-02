#!/usr/bin/env python3
"""Met + Russian painters art-guess Telegram bot.

Flow:
  /new       -> start a shared session (join code), download painting
                (The Met Open Access or Wikimedia Commons Russian painters)
  /sessions  -> list active sessions of other players
  /join CODE -> join the same painting session
  describe   -> each participant submits own text
  ~delay     -> reveal to all participants, score %, update leaderboard
                + export dataset (image + descriptions) for scoring improvements
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import shutil
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
DATA = BASE / "data"
IMAGES = DATA / "images"
DATASET = DATA / "dataset"
DATASET_ROUNDS = DATASET / "rounds"
DATASET_INDEX = DATASET / "index.jsonl"
DB = DATA / "rounds.db"
IDS_CACHE = DATA / "object_ids.json"
RUSSIAN_IDS_CACHE = DATA / "russian_pageids.json"

MET_SEARCH = "https://collectionapi.metmuseum.org/public/collection/v1/search"
MET_OBJECT = "https://collectionapi.metmuseum.org/public/collection/v1/objects/{}"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
# Offset so Commons pageids never collide with Met objectIDs in SQLite.
COMMONS_ID_OFFSET = 900_000_000
MET_UA = "MetArtGuessBot/1.0 (+local; Open Access)"
COMMONS_UA = "ImagineFindBot/1.0 (Telegram art-guess; Wikimedia Commons Russian painters)"
TG_UA = "Mozilla/5.0 (compatible; MetArtGuessBot/1.0)"

# Curated Commons categories: paintings by Russian artists only (not a museum site,
# but the cleanest open pool of Russian paintings with free licenses).
DEFAULT_RUSSIAN_CATEGORIES = [
    "Category:Paintings by Ivan Aivazovsky",
    "Category:Paintings by Vasily Surikov",
    "Category:Paintings by Ilya Yefimovich Repin",
    "Category:Paintings by Ivan Shishkin",
    "Category:Paintings by Isaac Levitan",
    "Category:Paintings by Viktor Vasnetsov",
    "Category:Paintings by Mikhail Vrubel",
    "Category:Paintings by Valentin Serov",
    "Category:Paintings by Arkhip Kuindzhi",
    "Category:Paintings by Boris Kustodiev",
    "Category:Paintings by Konstantin Korovin",
    "Category:Paintings by Nikolai Ge",
    "Category:Paintings by Vasily Polenov",
    "Category:Paintings by Ivan Kramskoi",
    "Category:Paintings by Mikhail Nesterov",
    "Category:Paintings by Kuzma Petrov-Vodkin",
]

_PD_LICENSE_RE = re.compile(
    r"(public\s*domain|\bpd[- _]|\bcc0\b|cc[- ]?zero|"
    r"cc[- ]?by(?:[- ]sa)?[- ]?\d|"
    r"creative commons attribution)",
    re.I,
)

JOIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I/O/0/1

# Cyrillic lookalikes users often type on RU keyboard instead of Latin codes
_CYR_TO_LAT = str.maketrans({
    "А": "A", "а": "A",
    "В": "B", "в": "B",
    "С": "C", "с": "C",
    "Е": "E", "е": "E",
    "Н": "H", "н": "H",
    "К": "K", "к": "K",
    "М": "M", "м": "M",
    "О": "O", "о": "O",
    "Р": "P", "р": "P",
    "Т": "T", "т": "T",
    "Х": "X", "х": "X",
    "У": "Y", "у": "Y",
})


def normalize_join_code(raw: str) -> str:
    """Accept Latin/Cyrillic lookalikes, spaces, and /join_XXXX forms."""
    s = (raw or "").strip()
    s = s.translate(_CYR_TO_LAT)
    # /join_AB12 or join_AB12
    m = re.search(r"(?i)(?:^|[^\w])join[_/\s-]*([A-Z0-9]{3,8})\b", s)
    if m:
        return m.group(1).upper()
    s = re.sub(r"[^A-Za-z0-9]", "", s).upper()
    return s

# English Met terms / concepts -> Russian (and EN) stems to look for in descriptions.
CONCEPT_SYNONYMS: dict[str, list[str]] = {
    "horse": ["лошад", "конь", "конев", "скакун", "horse", "equestrian", "mare", "stallion"],
    "horses": ["лошад", "конь", "конев", "horse"],
    "cow": ["коров", "бык", "телк", "cattle", "cow", "ox"],
    "dog": ["собак", "пёс", "пес", "dog", "hound"],
    "cat": ["кошк", "кот", "cat"],
    "bird": ["птиц", "bird", "eagle", "dove", "орёл", "голуб"],
    "portrait": ["портрет", "лицо", "человек", "женщин", "мужчин", "девоч", "мальчик", "portrait", "bust"],
    "men": ["мужчин", "мужчина", "мужик", "gentleman", "man in", "men in"],
    "women": ["женщин", "женщина", "девушк", "дам", "леди", "lady", "woman", "women"],
    "child": ["ребён", "ребен", "дет", "мальчик", "девоч", "child", "infant", "baby"],
    "landscape": ["пейзаж", "природ", "поле", "лес", "гор", "река", "небо", "landscape", "scenery"],
    "sea": ["море", "океан", "волн", "берег", "порт", "корабл", "sea", "ocean", "marine", "ship"],
    "river": ["река", "речк", "ручей", "river", "stream"],
    "mountain": ["гор", "скал", "mountain", "cliff"],
    "forest": ["лес", "дерев", "рощ", "forest", "wood", "trees", "tree"],
    "flower": ["цвет", "букет", "роз", "flower", "floral", "rose", "blossom"],
    "still life": ["натюрморт", "ваза", "фрукт", "стол", "still life", "fruit", "vase"],
    "interior": ["комнат", "интерьер", "окно", "мебел", "interior", "room"],
    "city": ["город", "улиц", "здани", "городск", "city", "street", "building", "urban"],
    "church": ["церк", "храм", "собор", "church", "cathedral", "chapel"],
    "nude": ["обнаж", "нагот", "nude"],
    "mythological": ["миф", "бог", "богин", "античн", "myth", "venus", "apollo", "cupid"],
    "religious": ["религ", "свят", "мадонн", "христос", "ангел", "библ", "madonna", "christ", "angel", "saint"],
    "madonna": ["мадонн", "богоматер", "мария", "madonna", "mary"],
    "war": ["войн", "битв", "солдат", "сражен", "battle", "soldier", "war"],
    "boat": ["лодк", "корабл", "парус", "boat", "ship", "sail"],
    "bridge": ["мост", "bridge"],
    "night": ["ноч", "лун", "тёмн", "темн", "night", "moonlight", "nocturne"],
    "snow": ["снег", "зим", "мороз", "snow", "winter"],
    "rain": ["дожд", "ливн", "rain", "storm"],
    "sun": ["солнц", "свет", "луч", "sun", "sunlight", "sunrise", "sunset"],
    "music": ["музык", "инструмент", "гитар", "скрипк", "music", "violin", "guitar"],
    "dance": ["танц", "пляс", "dance", "ball"],
    "food": ["ед", "еда", "хлеб", "вино", "трапез", "food", "meal", "wine", "bread"],
    "animal": ["животн", "звер", "animal", "beast"],
    "farm": ["ферм", "деревн", "крестьян", "farm", "peasant", "village"],
    "market": ["рынок", "ярмарк", "базар", "market", "fair"],
    "self-portrait": ["автопортрет", "self-portrait", "self portrait"],
}


def load_config() -> dict:
    with CONFIG.open(encoding="utf-8") as f:
        return json.load(f)


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def resolve_llm_settings(raw: dict | None) -> dict:
    """OpenAI-compatible LLM settings from config / env / hermes .env."""
    raw = raw or {}
    hermes = _read_env_file(Path("/root/.hermes/.env"))
    api_key = (
        (raw.get("api_key") or "").strip()
        or os.environ.get("LLM_API_KEY", "").strip()
        or os.environ.get("OPENROUTER_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
        or hermes.get("OPENROUTER_API_KEY", "").strip()
        or hermes.get("OPENAI_API_KEY", "").strip()
        or hermes.get("LLM_API_KEY", "").strip()
    )
    base_url = (
        (raw.get("base_url") or "").strip()
        or os.environ.get("LLM_BASE_URL", "").strip()
        or hermes.get("LLM_BASE_URL", "").strip()
        or "https://openrouter.ai/api/v1"
    ).rstrip("/")
    model = (
        (raw.get("model") or "").strip()
        or os.environ.get("LLM_MODEL", "").strip()
        or "openai/gpt-4o-mini"
    )
    enabled = raw.get("enabled")
    if enabled is None:
        enabled = bool(api_key)
    use_vision = raw.get("use_vision")
    if use_vision is None:
        use_vision = True
    return {
        "enabled": bool(enabled) and bool(api_key),
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "use_vision": bool(use_vision),
        "timeout": int(raw.get("timeout") or 90),
    }


def _normalize_sources(raw: dict | None) -> dict:
    """met + russian (Wikimedia Commons) with weights. Both on by default."""
    raw = raw if isinstance(raw, dict) else {}
    met = raw.get("met") if isinstance(raw.get("met"), dict) else {}
    rus = raw.get("russian") if isinstance(raw.get("russian"), dict) else {}
    cats = rus.get("categories")
    if not isinstance(cats, list) or not cats:
        cats = list(DEFAULT_RUSSIAN_CATEGORIES)
    return {
        "met": {
            "enabled": bool(met.get("enabled", True)),
            "weight": max(0, int(met.get("weight") if met.get("weight") is not None else 1)),
        },
        "russian": {
            "enabled": bool(rus.get("enabled", True)),
            "weight": max(0, int(rus.get("weight") if rus.get("weight") is not None else 1)),
            "categories": [str(x).strip() for x in cats if str(x).strip()],
        },
    }


def cfg() -> dict:
    c = load_config()
    token = (c.get("token") or os.environ.get("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("BOT token missing in config.json (or BOT_TOKEN env)")
    return {
        "token": token,
        "proxy": (c.get("proxy") or "https://tg-proxy.sanchellico.workers.dev/bot").rstrip("/"),
        "reveal_delay_sec": int(c.get("reveal_delay_sec") or 1200),
        "met_department_id": c.get("met_department_id") or None,
        "met_search_q": (c.get("met_search_q") or "painting").strip() or "painting",
        "sources": _normalize_sources(c.get("sources") if isinstance(c.get("sources"), dict) else {}),
        "llm": resolve_llm_settings(c.get("llm") if isinstance(c.get("llm"), dict) else {}),
        "discussion_group_id": c.get("discussion_group_id") or None,
        "discussion_group_link": (c.get("discussion_group_link") or "").strip() or None,
        "bot_username": (c.get("bot_username") or "").strip().lstrip("@") or None,
    }


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def http_json(url: str, timeout: int = 60, ua: str | None = None) -> dict:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": ua or MET_UA, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def http_json_retry(
    url: str,
    timeout: int = 60,
    ua: str | None = None,
    retries: int = 4,
) -> dict:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            return http_json(url, timeout=timeout, ua=ua)
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 503) and attempt + 1 < retries:
                time.sleep(1.2 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last = e
            if attempt + 1 < retries:
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"http_json_retry failed: {last}")


def http_download(url: str, dest: Path, timeout: int = 120, ua: str | None = None) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": ua or MET_UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)


def strip_html(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    # Wikidata / Commons bilingual junk: label QS:Len,"Title" label QS:Lru,"..."
    s = re.sub(r"\blabel QS:[^\s,]+,?", " ", s)
    s = re.sub(r'"\s*(?=")', " ", s)
    s = s.replace('"', " ")
    return re.sub(r"\s+", " ", s).strip()


def commons_api(params: dict, retries: int = 1) -> dict:
    q = dict(params)
    q.setdefault("format", "json")
    url = COMMONS_API + "?" + urllib.parse.urlencode(q)
    return http_json_retry(url, timeout=20, ua=COMMONS_UA, retries=retries)


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def make_join_code(conn: sqlite3.Connection) -> str:
    for _ in range(40):
        code = "".join(random.choice(JOIN_ALPHABET) for _ in range(4))
        exists = conn.execute(
            "SELECT 1 FROM rounds WHERE join_code=? AND revealed=0", (code,)
        ).fetchone()
        if not exists:
            return code
    return "".join(random.choice(JOIN_ALPHABET) for _ in range(6))


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    IMAGES.mkdir(parents=True, exist_ok=True)
    DATASET.mkdir(parents=True, exist_ok=True)
    DATASET_ROUNDS.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rounds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            user_id INTEGER,
            object_id INTEGER NOT NULL,
            title TEXT,
            artist TEXT,
            object_url TEXT,
            image_path TEXT NOT NULL,
            downloaded_at TEXT NOT NULL,
            reveal_at TEXT NOT NULL,
            description TEXT,
            revealed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    _ensure_column(conn, "rounds", "meta_json", "TEXT")
    _ensure_column(conn, "rounds", "join_code", "TEXT")
    _ensure_column(conn, "rounds", "host_username", "TEXT")
    _ensure_column(conn, "rounds", "host_display_name", "TEXT")
    _ensure_column(conn, "rounds", "topic_id", "INTEGER")
    _ensure_column(conn, "rounds", "discussion_chat_id", "INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rounds_reveal ON rounds(revealed, reveal_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            display_name TEXT,
            description TEXT NOT NULL,
            score INTEGER,
            score_comment TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(round_id, user_id)
        )
        """
    )
    _ensure_column(conn, "submissions", "human_score", "INTEGER")
    _ensure_column(conn, "submissions", "human_score_by", "INTEGER")
    _ensure_column(conn, "submissions", "forum_message_id", "INTEGER")
    _ensure_column(conn, "submissions", "forum_chat_id", "INTEGER")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            display_name TEXT,
            joined_at TEXT NOT NULL,
            UNIQUE(round_id, user_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS room_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            user_id INTEGER,
            username TEXT,
            display_name TEXT,
            kind TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS human_ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            round_id INTEGER NOT NULL,
            submission_id INTEGER NOT NULL,
            rater_user_id INTEGER NOT NULL,
            rater_username TEXT,
            score INTEGER NOT NULL,
            source TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(submission_id, rater_user_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS forum_messages (
            message_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            round_id INTEGER,
            submission_id INTEGER,
            kind TEXT NOT NULL,
            PRIMARY KEY (chat_id, message_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS players (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            display_name TEXT,
            games INTEGER NOT NULL DEFAULT 0,
            total_score INTEGER NOT NULL DEFAULT 0,
            best_score INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    # Backfill join codes for any active rounds without one
    for row in conn.execute(
        "SELECT id FROM rounds WHERE revealed=0 AND (join_code IS NULL OR join_code='')"
    ).fetchall():
        conn.execute(
            "UPDATE rounds SET join_code=? WHERE id=?",
            (make_join_code(conn), row["id"]),
        )
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_rounds_join_active "
            "ON rounds(join_code) WHERE revealed=0 AND join_code IS NOT NULL AND join_code != ''"
        )
    except sqlite3.OperationalError as e:
        print(f"join_code index note: {e}", flush=True)
    conn.commit()
    return conn


def tg_api(c: dict, method: str, payload: dict | None = None, http_get: bool = False) -> dict:
    base = c["proxy"].rstrip("/")
    url = f"{base}{c['token']}/{method}"
    headers = {"User-Agent": TG_UA, "Accept": "application/json"}
    if http_get:
        if payload:
            q = {
                k: (json.dumps(v) if isinstance(v, (list, dict)) else v)
                for k, v in payload.items()
            }
            url += "?" + urllib.parse.urlencode(q)
        req = urllib.request.Request(url, headers=headers, method="GET")
    else:
        headers = {**headers, "Content-Type": "application/json"}
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.load(resp)


def send_text(c: dict, chat_id: int, text: str, parse_mode: str | None = None) -> None:
    text = text[:4000]
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    tg_api(c, "sendMessage", payload)


_BOT_USERNAME: str | None = None


def bot_username(c: dict) -> str:
    """Telegram @username without @ — from config or getMe."""
    global _BOT_USERNAME
    configured = (c.get("bot_username") or "").strip().lstrip("@")
    if configured:
        return configured
    if _BOT_USERNAME:
        return _BOT_USERNAME
    try:
        data = tg_api(c, "getMe", http_get=True)
        _BOT_USERNAME = ((data.get("result") or {}).get("username") or "").strip()
    except Exception as e:
        print(f"getMe username failed: {e}", flush=True)
        _BOT_USERNAME = ""
    return _BOT_USERNAME or ""


def session_join_url(c: dict, join_code: str) -> str | None:
    uname = bot_username(c)
    code = (join_code or "").strip().upper()
    if not uname or not code:
        return None
    return f"https://t.me/{uname}?start=join_{code}"


def send_photo_file(c: dict, chat_id: int, path: Path, caption: str) -> None:
    boundary = f"----MetArt{int(time.time() * 1000)}{random.randint(1000, 9999)}"
    file_bytes = path.read_bytes()
    filename = path.name

    def part(name: str, value: bytes, filename: str | None = None, ctype: str | None = None) -> bytes:
        lines = [f"--{boundary}".encode(), f'Content-Disposition: form-data; name="{name}"'.encode()]
        if filename:
            lines[1] += f'; filename="{filename}"'.encode()
        if ctype:
            lines.append(f"Content-Type: {ctype}".encode())
        lines.append(b"")
        lines.append(value)
        return b"\r\n".join(lines) + b"\r\n"

    body = b"".join(
        [
            part("chat_id", str(chat_id).encode()),
            part("caption", caption.encode("utf-8")[:1024]),
            part("photo", file_bytes, filename=filename, ctype="image/jpeg"),
            f"--{boundary}--\r\n".encode(),
        ]
    )
    base = c["proxy"].rstrip("/")
    url = f"{base}{c['token']}/sendPhoto"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": TG_UA,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.load(resp)


def extract_meta(obj: dict) -> dict:
    tags: list[str] = []
    for t in obj.get("tags") or []:
        if isinstance(t, dict) and t.get("term"):
            tags.append(str(t["term"]))
        elif isinstance(t, str):
            tags.append(t)
    source = (obj.get("_source") or "met").strip() or "met"
    if source == "russian":
        source_label = "Wikimedia Commons (русские художники)"
    else:
        source_label = "The Metropolitan Museum of Art (Open Access / CC0)"
    return {
        "title": (obj.get("title") or "").strip(),
        "artist": (obj.get("artistDisplayName") or "").strip(),
        "objectName": (obj.get("objectName") or "").strip(),
        "medium": (obj.get("medium") or "").strip(),
        "culture": (obj.get("culture") or "").strip(),
        "period": (obj.get("period") or "").strip(),
        "department": (obj.get("department") or "").strip(),
        "classification": (obj.get("classification") or "").strip(),
        "country": (obj.get("country") or "").strip(),
        "objectDate": (obj.get("objectDate") or "").strip(),
        "tags": tags,
        "primaryImage": (obj.get("primaryImage") or "").strip(),
        "primaryImageSmall": (obj.get("primaryImageSmall") or "").strip(),
        "artistGender": (obj.get("artistGender") or "").strip(),
        "creditLine": (obj.get("creditLine") or "").strip(),
        "source": source,
        "source_label": source_label,
        "commons_title": (obj.get("_commons_title") or "").strip(),
    }


def _cache_fresh(path: Path, min_count: int, max_age_sec: int) -> list | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ids = data.get("objectIDs") or data.get("pageids") or []
        fetched = data.get("fetched_at") or ""
        if not fetched or len(ids) < min_count:
            return None
        age_ok = (utcnow() - parse_iso(fetched)).total_seconds() < max_age_sec
        if not age_ok:
            return None
        return [int(x) for x in ids]
    except Exception:
        return None


def ensure_object_ids(c: dict) -> list[int]:
    cached = _cache_fresh(IDS_CACHE, min_count=80, max_age_sec=7 * 86400)
    if cached is not None:
        return cached

    queries = [
        c["met_search_q"],
        "portrait",
        "landscape",
        "still life",
        "madonna",
        "rembrandt",
        "monet",
        "van gogh",
        "vermeer",
        "renaissance",
    ]
    seen: set[int] = set()
    for q in queries:
        params = {
            "q": q,
            "isPublicDomain": "true",
            "hasImages": "true",
        }
        dept = c.get("met_department_id")
        if dept:
            params["departmentId"] = str(dept)
        try:
            data = http_json(MET_SEARCH + "?" + urllib.parse.urlencode(params))
        except Exception as e:
            print(f"met search failed q={q!r}: {e}", flush=True)
            continue
        for oid in data.get("objectIDs") or []:
            seen.add(int(oid))
        if dept and len(seen) < 100:
            params.pop("departmentId", None)
            try:
                data = http_json(MET_SEARCH + "?" + urllib.parse.urlencode(params))
                for oid in data.get("objectIDs") or []:
                    seen.add(int(oid))
            except Exception:
                pass

    ids = sorted(seen)
    if not ids:
        raise RuntimeError("Met API returned no object IDs")
    IDS_CACHE.write_text(
        json.dumps(
            {"fetched_at": iso(utcnow()), "total": len(ids), "objectIDs": ids},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return ids


def _commons_category_file_pageids(category: str, max_pages: int = 1) -> list[int]:
    """List File: pageids in a Commons category. One API page (~500) — fast path."""
    out: list[int] = []
    cont: str | None = None
    for _ in range(max(1, max_pages)):
        params: dict = {
            "action": "query",
            "list": "categorymembers",
            "cmtitle": category,
            "cmtype": "file",
            "cmlimit": "500",
        }
        if cont:
            params["cmcontinue"] = cont
        try:
            data = commons_api(params, retries=2)
        except Exception as e:
            print(f"commons category failed {category!r}: {e}", flush=True)
            break
        for m in data.get("query", {}).get("categorymembers") or []:
            if m.get("pageid"):
                out.append(int(m["pageid"]))
        cont = (data.get("continue") or {}).get("cmcontinue")
        if not cont:
            break
    return out


def _load_russian_cache() -> list[int]:
    try:
        if not RUSSIAN_IDS_CACHE.exists():
            return []
        data = json.loads(RUSSIAN_IDS_CACHE.read_text(encoding="utf-8"))
        return [int(x) for x in (data.get("pageids") or [])]
    except Exception:
        return []


def _save_russian_cache(pageids: list[int]) -> None:
    uniq = sorted({int(x) for x in pageids})
    RUSSIAN_IDS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    RUSSIAN_IDS_CACHE.write_text(
        json.dumps(
            {"fetched_at": iso(utcnow()), "total": len(uniq), "pageids": uniq},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _russian_categories(c: dict) -> list[str]:
    cats = list(
        (c.get("sources") or {}).get("russian", {}).get("categories")
        or DEFAULT_RUSSIAN_CATEGORIES
    )
    seen: set[str] = set()
    out: list[str] = []
    for cat in cats:
        if cat and cat not in seen:
            seen.add(cat)
            out.append(cat)
    return out


def _license_ok(license_short: str, license_raw: str = "") -> bool:
    blob = f"{license_short} {license_raw}"
    if not blob.strip():
        # Many old painting scans omit license fields but are PD photos of PD art.
        return True
    if _PD_LICENSE_RE.search(blob):
        return True
    # Explicit rejects
    if re.search(r"fair\s*use|noncommercial|\bnc\b|all rights reserved", blob, re.I):
        return False
    return False


def _title_from_commons_file(file_title: str) -> str:
    name = file_title
    if name.startswith("File:"):
        name = name[5:]
    name = re.sub(r"\.(jpe?g|png|gif|webp|tif{1,2}|svg)$", "", name, flags=re.I)
    name = name.replace("_", " ").strip()
    return name or "Без названия"


def fetch_commons_object(pageid: int) -> dict | None:
    data = commons_api(
        {
            "action": "query",
            "pageids": str(pageid),
            "prop": "imageinfo|categories",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": "1600",
            "cllimit": "50",
        }
    )
    pages = (data.get("query") or {}).get("pages") or {}
    page = pages.get(str(pageid)) or next(iter(pages.values()), None)
    if not page or page.get("missing") is not None:
        return None
    infos = page.get("imageinfo") or []
    if not infos:
        return None
    ii = infos[0]
    mime = (ii.get("mime") or "").lower()
    if not mime.startswith("image/") or "svg" in mime:
        return None
    em = ii.get("extmetadata") or {}

    def em_val(key: str) -> str:
        return strip_html(((em.get(key) or {}).get("value")) or "")

    license_short = em_val("LicenseShortName") or em_val("License")
    if not _license_ok(license_short, em_val("UsageTerms") + " " + em_val("Restrictions")):
        return None

    img = (ii.get("thumburl") or ii.get("url") or "").strip()
    if not img:
        return None
    full = (ii.get("url") or img).strip()
    file_title = page.get("title") or f"File:{pageid}"

    cat_titles = [
        (c.get("title") or "")
        for c in (page.get("categories") or [])
        if c.get("title")
    ]
    painter_from_cat = None
    for ct in cat_titles:
        m = re.match(r"Category:Paintings by (.+)$", ct)
        if m:
            painter_from_cat = m.group(1).strip()
            break
    # Must be filed under a painter category — skip random museum photos / scans miscategorized.
    if not painter_from_cat:
        return None

    title = em_val("ObjectName")
    # Skip camera roll / inventory codes as titles
    if not title or re.match(r"^(DSC|IMG|P\d{5}|Scan|Image)\b", title, re.I) or re.match(
        r"^[\w.-]{1,20}$", title
    ):
        desc = em_val("ImageDescription")
        if desc and len(desc) <= 160 and not re.match(r"^(DSC|IMG)\b", desc, re.I):
            title = desc
        else:
            title = _title_from_commons_file(file_title)
    if len(title) > 160:
        title = _title_from_commons_file(file_title)

    artist_meta = em_val("Artist") or em_val("Attribution")
    # Prefer category painter: Artist field often names the photographer of the scan.
    if artist_meta and painter_from_cat:
        # If metadata artist looks like a wiki username / photographer (no space, or short),
        # or doesn't mention the painter — use category.
        low_meta = artist_meta.lower()
        low_painter = painter_from_cat.lower()
        painter_token = low_painter.split()[-1] if low_painter.split() else low_painter
        if (
            " " not in artist_meta.strip()
            or len(artist_meta) < 6
            or (painter_token and painter_token not in low_meta and low_painter not in low_meta)
        ):
            artist = painter_from_cat
        else:
            artist = artist_meta
    else:
        artist = artist_meta or painter_from_cat or "Русский художник"

    date = em_val("DateTimeOriginal") or em_val("DateTime") or em_val("Date")
    credit = license_short or em_val("Credit") or "Wikimedia Commons"
    object_url = "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(
        file_title.replace(" ", "_")
    )

    return {
        "objectID": COMMONS_ID_OFFSET + int(pageid),
        "title": title,
        "artistDisplayName": artist,
        "isPublicDomain": True,
        "primaryImage": full if len(full) < 2000 else img,
        "primaryImageSmall": img,
        "objectURL": object_url,
        "objectDate": date[:80] if date else "",
        "objectName": "Painting",
        "medium": "",
        "culture": "Russian",
        "country": "Russia",
        "period": "",
        "department": "Wikimedia Commons",
        "classification": "Paintings",
        "creditLine": credit,
        "artistGender": "",
        "tags": [{"term": "Russia"}, {"term": "painting"}, {"term": painter_from_cat}],
        "_source": "russian",
        "_commons_title": file_title,
        "_commons_pageid": int(pageid),
    }


def fetch_valid_met_object(c: dict, used: set[int] | None = None) -> dict:
    ids = ensure_object_ids(c)
    used = used or set()
    for _ in range(25):
        oid = random.choice(ids)
        if oid in used:
            continue
        try:
            obj = http_json(MET_OBJECT.format(oid))
        except Exception:
            continue
        if not obj.get("isPublicDomain"):
            continue
        img = (obj.get("primaryImage") or obj.get("primaryImageSmall") or "").strip()
        if not img:
            continue
        obj["_source"] = "met"
        return obj
    raise RuntimeError("Could not find a public-domain Met painting with an image")


def fetch_valid_russian_object(c: dict, used: set[int] | None = None) -> dict:
    """Lazy pick: cached pageids or one category listing. Fail fast on 429 → Met fallback."""
    used = used or set()
    cats = _russian_categories(c)
    cached = _load_russian_cache()
    candidates: list[int] = []
    if len(cached) >= 10:
        candidates = list(cached)
    else:
        random.shuffle(cats)
        for cat in cats[:3]:
            try:
                pageids = _commons_category_file_pageids(cat, max_pages=1)
            except Exception as e:
                print(f"russian category list failed: {e}", flush=True)
                continue
            if pageids:
                candidates.extend(pageids)
                cached.extend(pageids)
                break
        if cached:
            try:
                _save_russian_cache(cached)
            except Exception:
                pass
    if not candidates:
        raise RuntimeError("Commons Russian categories returned no files")

    random.shuffle(candidates)
    rate_hits = 0
    for pid in candidates[:8]:
        oid = COMMONS_ID_OFFSET + pid
        if oid in used or pid in used:
            continue
        try:
            obj = fetch_commons_object(pid)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                rate_hits += 1
                print(f"commons 429 pageid={pid}", flush=True)
                if rate_hits >= 2:
                    raise RuntimeError("Wikimedia Commons rate-limited") from e
                time.sleep(1.5)
                continue
            print(f"commons fetch pageid={pid}: {e}", flush=True)
            continue
        except Exception as e:
            print(f"commons fetch pageid={pid}: {e}", flush=True)
            continue
        if not obj:
            continue
        if pid not in cached:
            cached.append(pid)
            try:
                _save_russian_cache(cached)
            except Exception:
                pass
        return obj
    raise RuntimeError("Could not find a free Russian painting on Wikimedia Commons")


def pick_art_source(c: dict) -> str:
    src = c.get("sources") or _normalize_sources(None)
    choices: list[str] = []
    weights: list[int] = []
    for name in ("met", "russian"):
        cfg_s = src.get(name) or {}
        if cfg_s.get("enabled") and int(cfg_s.get("weight") or 0) > 0:
            choices.append(name)
            weights.append(int(cfg_s["weight"]))
    if not choices:
        return "met"
    return random.choices(choices, weights=weights, k=1)[0]


def fetch_valid_object(c: dict, used: set[int] | None = None) -> dict:
    """Pick Met or Russian Commons painting according to config weights."""
    preferred = pick_art_source(c)
    order = [preferred]
    other = "russian" if preferred == "met" else "met"
    src = c.get("sources") or _normalize_sources(None)
    if (src.get(other) or {}).get("enabled"):
        order.append(other)

    errors: list[str] = []
    for name in order:
        try:
            if name == "russian":
                return fetch_valid_russian_object(c, used)
            return fetch_valid_met_object(c, used)
        except Exception as e:
            errors.append(f"{name}: {e}")
            print(f"art source {name} failed: {e}", flush=True)
    raise RuntimeError("No artwork available (" + "; ".join(errors) + ")")


def _norm(s: str) -> str:
    s = s.lower().replace("ё", "е")
    s = re.sub(r"[^\w\s\-]+", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()



def _contains_any(hay: str, needles: list[str]) -> bool:
    for n in needles:
        n = n.lower()
        if len(n) >= 3 and n in hay:
            return True
    return False


def score_description(description: str, meta: dict) -> tuple[int, str]:
    desc = _norm(description or "")
    if len(desc) < 3:
        return 0, "Описание слишком короткое для оценки."

    title = _norm(meta.get("title") or "")
    artist = _norm(meta.get("artist") or "")
    tags = [_norm(t) for t in (meta.get("tags") or []) if t]
    object_name = _norm(meta.get("objectName") or "")
    classification = _norm(meta.get("classification") or "")
    culture = _norm(meta.get("culture") or "")
    period = _norm(meta.get("period") or "")
    medium = _norm(meta.get("medium") or "")

    hits: list[str] = []
    miss_hints: list[str] = []

    tag_score = 0.0
    tag_hits = 0
    tag_total = 0
    for tag in tags[:12]:
        tag_total += 1
        matched = False
        # Gender tags: require explicit masculine/feminine cues (not generic "человек")
        if tag in {"men", "man", "women", "woman"} or tag.rstrip("s") in {"men", "man", "women", "woman"}:
            key = "women" if "wom" in tag else "men"
            syns = CONCEPT_SYNONYMS.get(key) or []
            if _contains_any(desc, syns):
                matched = True
        elif len(tag) >= 4 and (tag in desc or any(w in tag for w in desc.split() if len(w) >= 4)):
            matched = True
        else:
            for concept, syns in CONCEPT_SYNONYMS.items():
                if concept in {"men", "women"}:
                    continue
                if concept in tag or tag in concept or any(s in tag for s in syns if len(s) >= 4):
                    if _contains_any(desc, syns + [concept]):
                        matched = True
                        break
            if not matched:
                syns = CONCEPT_SYNONYMS.get(tag) or CONCEPT_SYNONYMS.get(tag.rstrip("s"))
                if syns and _contains_any(desc, syns):
                    matched = True
        if matched:
            tag_hits += 1
            hits.append(tag)
        else:
            miss_hints.append(tag)
    if tag_total:
        tag_score = 55.0 * (tag_hits / tag_total)
    else:
        words = [w for w in title.split() if len(w) >= 4 and w not in {"with", "from", "the", "and"}]
        tw_hits = sum(1 for w in words if w in desc)
        if words:
            tag_score = 35.0 * (tw_hits / len(words))
            if tw_hits:
                hits.extend(words[:tw_hits])

    genre_score = 0.0
    genre_blob = f"{object_name} {classification}"
    genre_matched = False
    for concept, syns in CONCEPT_SYNONYMS.items():
        if concept in genre_blob or any(s in genre_blob for s in syns if len(s) >= 4):
            if _contains_any(desc, syns + [concept]):
                genre_matched = True
                hits.append(concept)
                break
    if not genre_matched and object_name and len(object_name) >= 4 and object_name in desc:
        genre_matched = True
        hits.append(object_name)
    if genre_matched:
        genre_score = 15.0
    elif _contains_any(desc, ["картин", "полотн", "живопис", "painting", "canvas", "oil"]):
        genre_score = 4.0

    artist_score = 0.0
    artist_parts = [p for p in re.split(r"[\s,]+", artist) if len(p) >= 4]
    artist_parts = [p for p in artist_parts if p not in {"unknown", "artist", "attributed", "workshop", "school"}]
    if artist_parts and any(p in desc for p in artist_parts):
        artist_score = 15.0
        hits.append(artist_parts[0])

    title_score = 0.0
    title_words = [w for w in title.split() if len(w) >= 4 and w not in {"with", "from", "the", "and", "untitled"}]
    if title_words:
        th = sum(1 for w in title_words if w in desc)
        title_score = 10.0 * (th / len(title_words))
        if th:
            hits.append("название")

    bonus = 0.0
    for blob, label in ((culture, "культура"), (period, "период"), (medium, "техника")):
        parts = [p for p in blob.replace(",", " ").split() if len(p) >= 4]
        if parts and any(p in desc for p in parts):
            bonus += 2.5
            hits.append(label)
    bonus = min(5.0, bonus)

    effort = 0.0
    base_hits = tag_score + genre_score + artist_score + title_score
    if base_hits > 0:
        if len(desc) >= 40:
            effort = 5.0
        elif len(desc) >= 20:
            effort = 3.0
        elif len(desc) >= 10:
            effort = 1.5

    generic = {"красивая", "картина", "не знаю", "хз", "красиво", "nice", "art", "painting"}
    if set(desc.split()) <= generic and base_hits < 5:
        total = max(0, int(round(base_hits * 0.3)))
        return total, "Слишком общее описание — мало конкретных деталей."

    total = int(round(min(100.0, tag_score + genre_score + artist_score + title_score + bonus + effort)))

    if total < 12 and len(desc) >= 25 and _contains_any(
        desc,
        ["цвет", "син", "красн", "зелен", "жёлт", "желт", "бел", "чёрн", "черн", "тёмн", "светл", "атмосфер", "настроен"],
    ):
        total = 12
        hits.append("цвета/настроение")

    if hits:
        uniq = []
        for h in hits:
            if h not in uniq:
                uniq.append(h)
        comment = "Совпало: " + ", ".join(uniq[:6])
        if miss_hints and total < 85:
            comment += ". Не хватило: " + ", ".join(miss_hints[:3])
    else:
        comment = "Мало пересечений с сюжетом и тегами работы Met."
        if miss_hints:
            comment += " Ожидались детали вроде: " + ", ".join(miss_hints[:4])

    return total, comment


def _image_data_url(path: Path, max_bytes: int = 3_500_000) -> str | None:
    try:
        data = path.read_bytes()
    except Exception:
        return None
    if not data or len(data) > max_bytes:
        return None
    import base64

    mime = "image/jpeg"
    suf = path.suffix.lower()
    if suf == ".png":
        mime = "image/png"
    elif suf == ".webp":
        mime = "image/webp"
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def llm_chat(c: dict, messages: list[dict], max_tokens: int = 400) -> str | None:
    llm = c.get("llm") or {}
    if not llm.get("enabled") or not llm.get("api_key"):
        return None
    url = f"{llm['base_url']}/chat/completions"
    payload = {
        "model": llm["model"],
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    headers = {
        "Authorization": f"Bearer {llm['api_key']}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "HTTP-Referer": "https://t.me/Imagine_find_bot",
        "X-Title": "MetArtGuessBot",
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=int(llm.get("timeout") or 90)) as resp:
            data = json.load(resp)
        return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or None
    except Exception as e:
        print(f"llm_chat failed: {e}", flush=True)
        return None


def _parse_llm_score_json(text: str) -> tuple[int, str] | None:
    if not text:
        return None
    text = text.strip()
    # strip markdown fences
    if "```" in text:
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I | re.M)
    try:
        obj = json.loads(text)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except Exception:
            return None
    try:
        score = int(round(float(obj.get("score"))))
    except Exception:
        return None
    score = max(0, min(100, score))
    comment = str(obj.get("comment") or obj.get("reason") or "").strip()
    seen = str(obj.get("seen") or obj.get("ground_truth") or "").strip()
    if seen:
        comment = (f"На картине: {seen}. " + comment).strip()
    if not comment:
        comment = "Оценка нейросети."
    return score, comment[:500]


def score_description_llm(
    c: dict,
    description: str,
    meta: dict,
    image_path: Path | None = None,
) -> tuple[int, str] | None:
    """Vision/text LLM judge: compare player description to the actual painting."""
    llm = c.get("llm") or {}
    if not llm.get("enabled"):
        return None

    meta_brief = {
        "title": meta.get("title"),
        "artist": meta.get("artist"),
        "date": meta.get("objectDate"),
        "medium": meta.get("medium"),
        "tags": meta.get("tags"),
        "department": meta.get("department"),
        "classification": meta.get("classification"),
        "culture": meta.get("culture"),
    }
    system = (
        "Ты судья игры «опиши загаданную картину». "
        "Сначала сам внимательно посмотри на изображение (если оно есть) и пойми: "
        "кто на картине (пол, возраст, число людей), что происходит, предметы, фон, цвета. "
        "Метаданные музея — подсказка, но если они конфликтуют с изображением, верь глазам. "
        "Затем оцени описание игрока по шкале 0–100: насколько оно соответствует картине. "
        "Жёстко штрафуй ошибки пола персонажа, числа людей, ключевых объектов. "
        "Не завышай общие фразы вроде «красивая картина». "
        "Ответь ТОЛЬКО JSON без markdown: "
        '{"score":0-100,"seen":"1-2 предложения что реально на картине","comment":"кратко по-русски почему такой балл"}'
    )
    user_text = (
        "Метаданные картины (могут быть неполными):\n"
        f"{json.dumps(meta_brief, ensure_ascii=False)}\n\n"
        f"Описание игрока:\n{(description or '').strip()}\n"
    )

    content: list | str
    data_url = None
    if llm.get("use_vision") and image_path and image_path.exists():
        data_url = _image_data_url(image_path)
    if data_url:
        content = [
            {"type": "text", "text": user_text},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    else:
        # text-only fallback still better than keywords if model is smart
        content = user_text + "\n(Изображение недоступно — опирайся на метаданные и здравый смысл.)"

    raw = llm_chat(
        c,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        max_tokens=350,
    )
    parsed = _parse_llm_score_json(raw or "")
    if not parsed:
        return None
    score, comment = parsed
    return score, f"LLM: {comment}"


def score_submission(
    c: dict,
    description: str,
    meta: dict,
    image_path: Path | None = None,
) -> tuple[int, str]:
    llm_result = score_description_llm(c, description, meta, image_path)
    if llm_result:
        return llm_result
    score, comment = score_description(description, meta)
    return score, f"эвристика: {comment}"


def upsert_player(
    conn: sqlite3.Connection,
    user_id: int,
    username: str | None,
    display_name: str | None,
    score: int,
) -> None:
    now = iso(utcnow())
    row = conn.execute("SELECT * FROM players WHERE user_id=?", (user_id,)).fetchone()
    if row:
        games = int(row["games"]) + 1
        total = int(row["total_score"]) + score
        best = max(int(row["best_score"]), score)
        conn.execute(
            """
            UPDATE players SET username=?, display_name=?, games=?, total_score=?, best_score=?, updated_at=?
            WHERE user_id=?
            """,
            (username or row["username"], display_name or row["display_name"], games, total, best, now, user_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO players (user_id, username, display_name, games, total_score, best_score, updated_at)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            """,
            (user_id, username, display_name, score, score, now),
        )


def player_label(username: str | None, display_name: str | None, user_id: int) -> str:
    if username:
        return f"@{username}"
    if display_name:
        return display_name
    return f"id{user_id}"


def add_participant(
    conn: sqlite3.Connection,
    round_id: int,
    chat_id: int,
    user_id: int,
    username: str | None,
    display_name: str | None,
) -> bool:
    """Returns True if newly inserted."""
    now = iso(utcnow())
    try:
        conn.execute(
            """
            INSERT INTO participants (
                round_id, chat_id, user_id, username, display_name, joined_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (round_id, chat_id, user_id, username, display_name, now),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.execute(
            """
            UPDATE participants SET chat_id=?, username=COALESCE(?, username),
                display_name=COALESCE(?, display_name)
            WHERE round_id=? AND user_id=?
            """,
            (chat_id, username, display_name, round_id, user_id),
        )
        conn.commit()
        return False


def user_active_round(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT r.*
        FROM participants p
        JOIN rounds r ON r.id = p.round_id
        WHERE p.user_id=? AND r.revealed=0
        ORDER BY r.id DESC
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()


def user_session_round(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    """Active session, or last revealed one within 24h (for post-reveal chat/ratings)."""
    active = user_active_round(conn, user_id)
    if active:
        return active
    row = conn.execute(
        """
        SELECT r.*
        FROM participants p
        JOIN rounds r ON r.id = p.round_id
        WHERE p.user_id=? AND r.revealed=1
        ORDER BY r.id DESC
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if not row:
        return None
    try:
        age = (utcnow() - parse_iso(row["reveal_at"])).total_seconds()
        if age <= 24 * 3600:
            return row
    except Exception:
        return row
    return None


def mins_left(reveal_at: str) -> int:
    try:
        left = (parse_iso(reveal_at) - utcnow()).total_seconds()
        return max(0, int((left + 59) // 60))
    except Exception:
        return 0


def html_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def discussion_group_url(c: dict) -> str | None:
    """Public/private Telegram link to the discussion supergroup."""
    link = (c.get("discussion_group_link") or "").strip()
    if link:
        return link
    gid = c.get("discussion_group_id")
    if not gid:
        return None
    try:
        n = abs(int(gid))
    except Exception:
        return None
    s = str(n)
    # -100xxxxxxxxxx → t.me/c/xxxxxxxxxx/
    if s.startswith("100") and len(s) > 3:
        s = s[3:]
    return f"https://t.me/c/{s}/"


def supergruppe_html(c: dict, word: str = "супергруппе") -> str:
    url = discussion_group_url(c)
    if not url:
        return word
    return f'<a href="{html_escape(url)}">{word}</a>'


def reveal_results_body(c: dict, join_code: str, score_lines: list[str]) -> tuple[str, str]:
    """Return (plain_text, html_text) for end-of-session DM."""
    if score_lines:
        head = f"Результаты сессии {join_code}:\n\n" + "\n\n".join(score_lines)
        plain = (
            head
            + "\n\nФото и описания — в супергруппе.\n"
            "Оценить: ответьте на описание числом 0–100\n"
            "или /rate @username 0-100\n"
            "/top · /stats · /sessions · /new"
        )
        html = (
            html_escape(head)
            + f"\n\nФото и описания — в {supergruppe_html(c)}.\n"
            + html_escape(
                "Оценить: ответьте на описание числом 0–100\n"
                "или /rate @username 0-100\n"
                "/top · /stats · /sessions · /new"
            )
        )
    else:
        plain = (
            f"Сессия {join_code}: никто не прислал описание.\n"
            "/sessions · /new"
        )
        html = html_escape(plain)
    return plain, html


def notify_chats(
    c: dict, chat_ids: set[int], text: str, parse_mode: str | None = None
) -> None:
    for cid in chat_ids:
        try:
            send_text(c, int(cid), text, parse_mode=parse_mode)
        except Exception as e:
            print(f"notify {cid} failed: {e}", flush=True)


def session_participant_chats(conn: sqlite3.Connection, round_id: int) -> set[int]:
    chats: set[int] = set()
    for r in conn.execute(
        "SELECT DISTINCT chat_id FROM participants WHERE round_id=?", (round_id,)
    ).fetchall():
        chats.add(int(r["chat_id"]))
    row = conn.execute("SELECT chat_id, discussion_chat_id FROM rounds WHERE id=?", (round_id,)).fetchone()
    if row:
        chats.add(int(row["chat_id"]))
    return chats


def user_has_description(conn: sqlite3.Connection, round_id: int, user_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM submissions WHERE round_id=? AND user_id=?",
        (round_id, user_id),
    ).fetchone()
    return bool(row)


def log_room_message(
    conn: sqlite3.Connection,
    round_id: int,
    user_id: int | None,
    username: str | None,
    display_name: str | None,
    kind: str,
    text: str,
) -> None:
    conn.execute(
        """
        INSERT INTO room_messages (round_id, user_id, username, display_name, kind, text, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (round_id, user_id, username, display_name, kind, text, iso(utcnow())),
    )
    conn.commit()
    # append to live dataset file early (training corpus)
    out_dir = DATASET_ROUNDS / f"round_{round_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "discussion.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "round_id": round_id,
                    "user_id": user_id,
                    "username": username,
                    "display_name": display_name,
                    "kind": kind,
                    "text": text,
                    "created_at": iso(utcnow()),
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def send_to_forum(c: dict, row: sqlite3.Row, text: str) -> int | None:
    group_id = row["discussion_chat_id"]
    topic_id = row["topic_id"]
    if not group_id or not topic_id:
        return None
    try:
        res = tg_api(
            c,
            "sendMessage",
            {
                "chat_id": int(group_id),
                "message_thread_id": int(topic_id),
                "text": text[:4000],
                "disable_web_page_preview": True,
            },
        )
        return int((res.get("result") or {}).get("message_id") or 0) or None
    except Exception as e:
        print(f"forum send failed: {e}", flush=True)
        return None


def send_photo_to_forum(c: dict, row: sqlite3.Row, path: Path, caption: str) -> int | None:
    group_id = row["discussion_chat_id"]
    topic_id = row["topic_id"]
    if not group_id or not topic_id or not path.exists():
        return None
    boundary = f"----MetArt{int(time.time() * 1000)}{random.randint(1000, 9999)}"
    file_bytes = path.read_bytes()

    def part(name: str, value: bytes, filename: str | None = None, ctype: str | None = None) -> bytes:
        lines = [f"--{boundary}".encode(), f'Content-Disposition: form-data; name="{name}"'.encode()]
        if filename:
            lines[1] += f'; filename="{filename}"'.encode()
        if ctype:
            lines.append(f"Content-Type: {ctype}".encode())
        lines.append(b"")
        lines.append(value)
        return b"\r\n".join(lines) + b"\r\n"

    body = b"".join(
        [
            part("chat_id", str(int(group_id)).encode()),
            part("message_thread_id", str(int(topic_id)).encode()),
            part("caption", caption.encode("utf-8")[:1024]),
            part("photo", file_bytes, filename=path.name, ctype="image/jpeg"),
            f"--{boundary}--\r\n".encode(),
        ]
    )
    base = c["proxy"].rstrip("/")
    url = f"{base}{c['token']}/sendPhoto"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": TG_UA,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.load(resp)
        return int((data.get("result") or {}).get("message_id") or 0) or None
    except Exception as e:
        print(f"forum photo failed: {e}", flush=True)
        return None


def map_forum_message(
    conn: sqlite3.Connection,
    chat_id: int,
    message_id: int | None,
    *,
    round_id: int | None,
    submission_id: int | None,
    kind: str,
) -> None:
    if not message_id:
        return
    conn.execute(
        """
        INSERT OR REPLACE INTO forum_messages (message_id, chat_id, round_id, submission_id, kind)
        VALUES (?, ?, ?, ?, ?)
        """,
        (int(message_id), int(chat_id), round_id, submission_id, kind),
    )
    conn.commit()


def refresh_submission_human_avg(conn: sqlite3.Connection, submission_id: int) -> int | None:
    row = conn.execute(
        "SELECT AVG(score) AS avg_score, COUNT(*) AS n FROM human_ratings WHERE submission_id=?",
        (submission_id,),
    ).fetchone()
    if not row or not row["n"]:
        return None
    avg = int(round(float(row["avg_score"])))
    conn.execute("UPDATE submissions SET human_score=? WHERE id=?", (avg, submission_id))
    conn.commit()
    return avg


def save_human_rating(
    conn: sqlite3.Connection,
    *,
    round_id: int,
    submission_id: int,
    rater_user_id: int,
    rater_username: str | None,
    score: int,
    source: str,
) -> int:
    conn.execute(
        """
        INSERT INTO human_ratings (
            round_id, submission_id, rater_user_id, rater_username, score, source, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(submission_id, rater_user_id) DO UPDATE SET
            score=excluded.score,
            rater_username=excluded.rater_username,
            source=excluded.source,
            created_at=excluded.created_at
        """,
        (round_id, submission_id, rater_user_id, rater_username, score, source, iso(utcnow())),
    )
    conn.commit()
    avg = refresh_submission_human_avg(conn, submission_id)
    out_dir = DATASET_ROUNDS / f"round_{round_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "human_ratings.jsonl").open("a", encoding="utf-8") as f:
        sub = conn.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
        f.write(
            json.dumps(
                {
                    "round_id": round_id,
                    "submission_id": submission_id,
                    "target_user_id": sub["user_id"] if sub else None,
                    "rater_user_id": rater_user_id,
                    "rater_username": rater_username,
                    "human_score": score,
                    "human_score_avg": avg,
                    "bot_score": sub["score"] if sub else None,
                    "description": sub["description"] if sub else None,
                    "source": source,
                    "created_at": iso(utcnow()),
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    return avg if avg is not None else score


def parse_rating_number(text: str) -> int | None:
    text = (text or "").strip()
    m = re.fullmatch(r"(?:оценка\s*)?(\d{1,3})\s*%?", text, flags=re.I)
    if not m:
        m = re.search(r"(?:^|\s)(\d{1,3})\s*%?\s*$", text)
    if not m:
        return None
    n = int(m.group(1))
    return n if 0 <= n <= 100 else None


def handle_forum_reply_rating(c: dict, conn: sqlite3.Connection, msg: dict) -> bool:
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return False
    group_cfg = c.get("discussion_group_id")
    if not group_cfg or int(chat_id) != int(group_cfg):
        return False

    reply = msg.get("reply_to_message") or {}
    reply_id = reply.get("message_id")
    text = (msg.get("text") or "").strip()
    user = msg.get("from") or {}
    user_id = user.get("id")
    if not reply_id or not user_id or user.get("is_bot"):
        return False

    score = parse_rating_number(text)
    if score is None:
        return False

    mapped = conn.execute(
        "SELECT * FROM forum_messages WHERE chat_id=? AND message_id=?",
        (int(chat_id), int(reply_id)),
    ).fetchone()
    submission_id = None
    round_id = None
    if mapped and mapped["kind"] == "description" and mapped["submission_id"]:
        submission_id = int(mapped["submission_id"])
        round_id = int(mapped["round_id"]) if mapped["round_id"] else None
    else:
        sub = conn.execute(
            "SELECT * FROM submissions WHERE forum_chat_id=? AND forum_message_id=?",
            (int(chat_id), int(reply_id)),
        ).fetchone()
        if sub:
            submission_id = int(sub["id"])
            round_id = int(sub["round_id"])

    if not submission_id:
        return False

    sub = conn.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
    if not sub:
        return False

    topic = msg.get("message_thread_id")

    def ack(text_out: str) -> None:
        try:
            payload = {
                "chat_id": int(chat_id),
                "text": text_out,
                "reply_to_message_id": msg.get("message_id"),
            }
            if topic:
                payload["message_thread_id"] = topic
            tg_api(c, "sendMessage", payload)
        except Exception as e:
            print(f"forum rating ack failed: {e}", flush=True)

    if int(sub["user_id"]) == int(user_id):
        ack("Своё описание оценивать не нужно 🙂")
        return True

    if round_id is None:
        round_id = int(sub["round_id"])

    avg = save_human_rating(
        conn,
        round_id=round_id,
        submission_id=submission_id,
        rater_user_id=int(user_id),
        rater_username=user.get("username"),
        score=score,
        source="forum_reply",
    )
    label = player_label(sub["username"], sub["display_name"], int(sub["user_id"]))
    bot_score = sub["score"]
    bot_bit = f", бот: {bot_score}%" if bot_score is not None else ""
    ack(f"⭐ Оценка {score}% для описания {label} принята.\nСредняя оценка людей: {avg}%{bot_bit}")
    return True


def publish_session_discussion_to_forum(
    c: dict,
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    path: Path,
    caption: str,
    score_body: str,
) -> None:
    """After reveal only: painting + queued descriptions/chat + scores → supergroup topic."""
    if not row["discussion_chat_id"] or not row["topic_id"]:
        return

    group_id = int(row["discussion_chat_id"])
    photo_mid = send_photo_to_forum(c, row, path, caption)
    map_forum_message(
        conn, group_id, photo_mid, round_id=int(row["id"]), submission_id=None, kind="photo"
    )
    if not photo_mid:
        print(f"WARNING: photo not posted to forum for round {row['id']}", flush=True)

    mid = send_to_forum(
        c,
        row,
        f"🔓 Сессия {row['join_code']} раскрыта.\n"
        f"Фото загаданной картины — выше.\n"
        f"Ниже описания участников. Чтобы оценить: ответьте на описание числом 0–100.",
    )
    map_forum_message(
        conn, group_id, mid, round_id=int(row["id"]), submission_id=None, kind="reveal_header"
    )

    subs = conn.execute(
        "SELECT * FROM submissions WHERE round_id=? ORDER BY id ASC",
        (row["id"],),
    ).fetchall()
    if subs:
        send_to_forum(c, row, "—— Описания (ответьте цифрой 0–100) ——")
        for sub in subs:
            label = player_label(sub["username"], sub["display_name"], int(sub["user_id"]))
            score = sub["score"]
            score_bit = f"\nОценка бота: {score}%" if score is not None else ""
            text = (
                f"📝 Описание от {label}:{score_bit}\n"
                f"{(sub['description'] or '')[:3200]}\n\n"
                f"↳ Ответьте на это сообщение числом 0–100."
            )
            desc_mid = send_to_forum(c, row, text)
            if desc_mid:
                conn.execute(
                    "UPDATE submissions SET forum_message_id=?, forum_chat_id=? WHERE id=?",
                    (desc_mid, group_id, sub["id"]),
                )
                map_forum_message(
                    conn,
                    group_id,
                    desc_mid,
                    round_id=int(row["id"]),
                    submission_id=int(sub["id"]),
                    kind="description",
                )
                conn.commit()
    else:
        send_to_forum(c, row, "Описаний не было.")

    chats = conn.execute(
        """
        SELECT * FROM room_messages
        WHERE round_id=? AND kind='chat'
        ORDER BY id ASC
        """,
        (row["id"],),
    ).fetchall()
    if chats:
        send_to_forum(c, row, "—— Комментарии (накопленные до раскрытия) ——")
        for m in chats:
            label = player_label(m["username"], m["display_name"], int(m["user_id"] or 0))
            send_to_forum(c, row, f"💬 {label}:\n{(m['text'] or '')[:3500]}")

    if score_body:
        send_to_forum(c, row, score_body)


def create_session_forum_topic(c: dict, conn: sqlite3.Connection, round_id: int, join_code: str) -> None:
    group_id = c.get("discussion_group_id")
    if not group_id:
        return
    join_url = session_join_url(c, join_code)
    try:
        res = tg_api(
            c,
            "createForumTopic",
            {
                "chat_id": int(group_id),
                "name": f"Картина {join_code}"[:128],
                "icon_color": 7322096,
            },
        )
        topic_id = (res.get("result") or {}).get("message_thread_id")
        if topic_id:
            conn.execute(
                "UPDATE rounds SET topic_id=?, discussion_chat_id=? WHERE id=?",
                (int(topic_id), int(group_id), round_id),
            )
            conn.commit()
            if join_url:
                text = (
                    f"🖼 Сессия <b>{html_escape(join_code)}</b> — опиши картину.\n\n"
                    f"👉 <a href=\"{html_escape(join_url)}\">Войти в сессию</a>\n"
                    f"или команда в боте: /join_{html_escape(join_code)}\n\n"
                    "До раскрытия ответы пишутся боту в личку.\n"
                    "В этом топике всё появится после таймера."
                )
                payload = {
                    "chat_id": int(group_id),
                    "message_thread_id": int(topic_id),
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "reply_markup": {
                        "inline_keyboard": [
                            [{"text": "🎮 Войти в сессию", "url": join_url}]
                        ]
                    },
                }
            else:
                payload = {
                    "chat_id": int(group_id),
                    "message_thread_id": int(topic_id),
                    "text": (
                        f"Сессия {join_code}.\n"
                        f"В боте: /join_{join_code}"
                    ),
                    "disable_web_page_preview": True,
                }
            tg_api(c, "sendMessage", payload)
    except Exception as e:
        print(f"createForumTopic failed: {e}", flush=True)


def room_intro_text(join_code: str) -> str:
    return (
        f"Сессия {join_code}: пишите описание боту в личку — другие его не видят.\n"
        "Комментарии (/say или текст после описания) тоже копятся скрыто "
        "и появятся только в супергруппе после раскрытия картины.\n"
        "В личку бота чужие сообщения не приходят.\n"
        "После раскрытия в супергруппе: ответьте на описание числом 0–100 — "
        "бот соберёт оценки для обучения."
    )


def export_dataset(row: sqlite3.Row, meta: dict, subs: list[sqlite3.Row], conn: sqlite3.Connection | None = None) -> Path:
    """Write round folder + append index.jsonl for later scoring research."""
    rid = int(row["id"])
    out_dir = DATASET_ROUNDS / f"round_{rid}"
    out_dir.mkdir(parents=True, exist_ok=True)

    src = Path(row["image_path"])
    image_name = "image" + (src.suffix.lower() if src.suffix else ".jpg")
    image_dest = out_dir / image_name
    if src.exists():
        try:
            if not image_dest.exists() or image_dest.stat().st_size != src.stat().st_size:
                shutil.copy2(src, image_dest)
        except Exception as e:
            print(f"dataset image copy failed: {e}", flush=True)

    round_payload = {
        "round_id": rid,
        "join_code": row["join_code"],
        "object_id": row["object_id"],
        "title": row["title"],
        "artist": row["artist"],
        "object_url": row["object_url"],
        "downloaded_at": row["downloaded_at"],
        "reveal_at": row["reveal_at"],
        "created_at": row["created_at"],
        "host_user_id": row["user_id"],
        "host_username": row["host_username"],
        "meta": meta,
        "image_file": image_name if image_dest.exists() else None,
        "image_source_path": str(src),
    }
    (out_dir / "meta.json").write_text(
        json.dumps(round_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    submissions_payload = []
    for sub in subs:
        human = None
        try:
            human = sub["human_score"]
        except Exception:
            human = None
        item = {
            "submission_id": sub["id"],
            "user_id": sub["user_id"],
            "username": sub["username"],
            "display_name": sub["display_name"],
            "description": sub["description"],
            "score": sub["score"],
            "score_comment": sub["score_comment"],
            "human_score": human,
            "created_at": sub["created_at"],
            "chat_id": sub["chat_id"],
        }
        submissions_payload.append(item)
        index_line = {
            "round_id": rid,
            "object_id": row["object_id"],
            "join_code": row["join_code"],
            "title": row["title"],
            "artist": row["artist"],
            "meta": meta,
            "image_relpath": f"rounds/round_{rid}/{image_name}",
            "user_id": sub["user_id"],
            "username": sub["username"],
            "display_name": sub["display_name"],
            "description": sub["description"],
            "score_heuristic": sub["score"],
            "score_comment": sub["score_comment"],
            "human_score": human,
            "exported_at": iso(utcnow()),
        }
        with DATASET_INDEX.open("a", encoding="utf-8") as f:
            f.write(json.dumps(index_line, ensure_ascii=False) + "\n")

    (out_dir / "submissions.json").write_text(
        json.dumps(submissions_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if conn is not None:
        msgs = conn.execute(
            "SELECT * FROM room_messages WHERE round_id=? ORDER BY id ASC",
            (rid,),
        ).fetchall()
        (out_dir / "discussion_export.json").write_text(
            json.dumps([dict(m) for m in msgs], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return out_dir


def start_round(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int | None,
    username: str | None = None,
    display_name: str | None = None,
) -> None:
    if user_id:
        active = user_active_round(conn, int(user_id))
        if active:
            send_text(
                c,
                chat_id,
                f"Вы уже в сессии {active['join_code']}. "
                f"Опишите картину или выйдите: /leave\n"
                f"До раскрытия ~{mins_left(active['reveal_at'])} мин.",
            )
            return

    send_text(c, chat_id, "Выбираю картину…")
    try:
        obj = fetch_valid_object(c)
    except Exception as e:
        print(f"start_round fetch failed: {e}", flush=True)
        send_text(
            c,
            chat_id,
            "Не удалось выбрать картину (источник временно недоступен). "
            "Попробуйте /new ещё раз через минуту.",
        )
        return
    oid = int(obj["objectID"])
    meta = extract_meta(obj)
    title = meta["title"] or "Без названия"
    artist = meta["artist"] or "Неизвестный художник"
    object_url = (obj.get("objectURL") or "").strip()
    if not object_url and meta.get("source") != "russian":
        object_url = f"https://www.metmuseum.org/art/collection/search/{oid}"
    img_url = (obj.get("primaryImage") or obj.get("primaryImageSmall") or "").strip()
    if not img_url:
        send_text(c, chat_id, "У картины нет изображения. Попробуйте /new ещё раз.")
        return

    downloaded_at = utcnow()
    reveal_at = datetime.fromtimestamp(
        downloaded_at.timestamp() + c["reveal_delay_sec"], tz=timezone.utc
    )
    ext = ".jpg"
    low = img_url.lower()
    if ".png" in low:
        ext = ".png"
    elif ".webp" in low:
        ext = ".webp"
    image_path = IMAGES / f"{oid}_{int(downloaded_at.timestamp())}{ext}"
    try:
        http_download(
            img_url,
            image_path,
            ua=COMMONS_UA if meta.get("source") == "russian" else MET_UA,
        )
    except Exception as e:
        print(f"start_round download failed: {e}", flush=True)
        send_text(c, chat_id, "Не удалось скачать картину. Попробуйте /new ещё раз.")
        return

    join_code = make_join_code(conn)
    cur = conn.execute(
        """
        INSERT INTO rounds (
            chat_id, user_id, object_id, title, artist, object_url,
            image_path, downloaded_at, reveal_at, description, revealed, created_at,
            meta_json, join_code, host_username, host_display_name
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, ?)
        """,
        (
            chat_id,
            user_id,
            oid,
            title,
            artist,
            object_url,
            str(image_path),
            iso(downloaded_at),
            iso(reveal_at),
            iso(downloaded_at),
            json.dumps(meta, ensure_ascii=False),
            join_code,
            username,
            display_name,
        ),
    )
    round_id = int(cur.lastrowid)
    conn.commit()

    if user_id:
        add_participant(conn, round_id, chat_id, int(user_id), username, display_name)

    create_session_forum_topic(c, conn, round_id, join_code)
    # re-read row for topic fields
    row = conn.execute("SELECT * FROM rounds WHERE id=?", (round_id,)).fetchone()

    mins = max(1, c["reveal_delay_sec"] // 60)
    join_url = session_join_url(c, join_code)
    invite = (
        f'<a href="{html_escape(join_url)}">Войти в сессию</a>\n'
        f"или /join_{join_code}"
        if join_url
        else f"/join_{join_code}"
    )
    send_text(
        c,
        chat_id,
        "Я загадал картину.\n\n"
        f"Код сессии: <b>{html_escape(join_code)}</b>\n"
        f"Приглашение: {invite}\n"
        "Список чужих сессий: /sessions\n\n"
        f"{html_escape(room_intro_text(join_code))}\n\n"
        f"Через ~{mins} мин. покажу картину и % точности "
        f"(скачано {iso(downloaded_at)} UTC).",
        parse_mode="HTML",
    )
    log_room_message(conn, round_id, user_id, username, display_name, "system", f"Сессия {join_code} создана")


def join_round(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    username: str | None,
    display_name: str | None,
    code: str,
) -> None:
    code = normalize_join_code(code)
    if not code:
        send_text(
            c,
            chat_id,
            "Укажите код сессии.\n"
            "Форматы: /join_AB12  или  /join AB12\n"
            "Список: /sessions",
        )
        return

    active = user_active_round(conn, user_id)
    row = conn.execute(
        "SELECT * FROM rounds WHERE upper(join_code)=? AND revealed=0",
        (code,),
    ).fetchone()
    if not row:
        # fuzzy help: show what we parsed + open codes
        open_codes = [
            r["join_code"]
            for r in conn.execute(
                "SELECT join_code FROM rounds WHERE revealed=0 AND join_code IS NOT NULL AND join_code!='' "
                "ORDER BY id DESC LIMIT 10"
            ).fetchall()
        ]
        hint = ", ".join(open_codes) if open_codes else "нет открытых"
        send_text(
            c,
            chat_id,
            f"Неверный код сессии: «{code}».\n"
            f"Сейчас открыты: {hint}\n\n"
            "Войдите так: /join_КОД  (одной командой, без пробела)\n"
            "Или: /sessions",
        )
        return

    if active and int(active["id"]) == int(row["id"]):
        send_text(
            c,
            chat_id,
            f"Вы уже в сессии {code}. Пишите описание картины.\n"
            f"До раскрытия ~{mins_left(row['reveal_at'])} мин.",
        )
        return
    if active and int(active["id"]) != int(row["id"]):
        send_text(
            c,
            chat_id,
            f"Сначала выйдите из текущей сессии {active['join_code']}: /leave",
        )
        return

    is_new = add_participant(conn, int(row["id"]), chat_id, user_id, username, display_name)
    host = player_label(row["host_username"], row["host_display_name"], int(row["user_id"] or 0))
    n = conn.execute(
        "SELECT COUNT(*) AS c FROM participants WHERE round_id=?", (row["id"],)
    ).fetchone()["c"]
    left = mins_left(row["reveal_at"])

    send_text(
        c,
        chat_id,
        f"{'Вы в сессии' if is_new else 'Снова в сессии'} {code} "
        f"(ведущий {host}).\n"
        f"Участников: {n}. До раскрытия ~{left} мин.\n\n"
        f"{room_intro_text(code)}",
    )

    if is_new:
        label = player_label(username, display_name, user_id)
        join_msg = f"{label} присоединился к сессии {code}. Участников: {n}."
        # Only log — no DM fan-out, no forum until reveal
        log_room_message(conn, int(row["id"]), user_id, username, display_name, "join", join_msg)


def leave_round(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
) -> None:
    active = user_active_round(conn, user_id)
    if not active:
        send_text(c, chat_id, "Вы не в активной сессии.")
        return
    # Host leaving: if others remain, keep round; if alone, still keep until reveal
    # (painting already downloaded). Just remove participant + their unfinished submission.
    code = active["join_code"]
    conn.execute(
        "DELETE FROM participants WHERE round_id=? AND user_id=?",
        (active["id"], user_id),
    )
    # remove unscored submission if any
    conn.execute(
        "DELETE FROM submissions WHERE round_id=? AND user_id=? AND score IS NULL",
        (active["id"], user_id),
    )
    conn.commit()
    send_text(c, chat_id, f"Вы вышли из сессии {code}. Можно /new или /join.")


def cmd_sessions(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int | None) -> None:
    rows = conn.execute(
        """
        SELECT r.id, r.join_code, r.reveal_at, r.host_username, r.host_display_name, r.user_id,
               (SELECT COUNT(*) FROM participants p WHERE p.round_id=r.id) AS n_part,
               (SELECT COUNT(*) FROM submissions s WHERE s.round_id=r.id) AS n_sub
        FROM rounds r
        WHERE r.revealed=0 AND r.join_code IS NOT NULL AND r.join_code != ''
        ORDER BY r.reveal_at ASC
        LIMIT 20
        """
    ).fetchall()
    if not rows:
        send_text(c, chat_id, "Сейчас нет открытых сессий. Начните свою: /new")
        return

    my = user_active_round(conn, int(user_id)) if user_id else None
    lines = ["Открытые сессии (одна картина на код):\n"]
    for r in rows:
        host = player_label(r["host_username"], r["host_display_name"], int(r["user_id"] or 0))
        marker = " ← вы здесь" if my and int(my["id"]) == int(r["id"]) else ""
        code = r["join_code"]
        url = session_join_url(c, code)
        if url:
            enter = f'<a href="{html_escape(url)}">войти</a> · /join_{html_escape(code)}'
        else:
            enter = f"/join_{html_escape(code)}"
        lines.append(
            f"• <b>{html_escape(code)}</b> — ведущий {html_escape(host)}, "
            f"участников {r['n_part']}, описаний {r['n_sub']}, "
            f"~{mins_left(r['reveal_at'])} мин{html_escape(marker)}\n"
            f"  {enter}"
        )
    lines.append("\nКартина не показывается до раскрытия. /leave — выйти из своей сессии.")
    send_text(c, chat_id, "\n".join(lines), parse_mode="HTML")


def save_description(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    username: str | None,
    display_name: str | None,
    text: str,
) -> None:
    row = user_active_round(conn, user_id)
    if not row:
        send_text(
            c,
            chat_id,
            "Вы не в сессии. /new — своя картина, /sessions — чужие, /join КОД — войти.",
        )
        return

    round_id = int(row["id"])
    add_participant(conn, round_id, chat_id, user_id, username, display_name)

    now = iso(utcnow())
    existing = conn.execute(
        "SELECT id, description FROM submissions WHERE round_id=? AND user_id=?",
        (round_id, user_id),
    ).fetchone()
    if existing:
        desc = (existing["description"] + "\n" + text).strip()
        conn.execute(
            "UPDATE submissions SET description=?, username=?, display_name=?, chat_id=? WHERE id=?",
            (desc, username, display_name, chat_id, existing["id"]),
        )
    else:
        desc = text.strip()
        conn.execute(
            """
            INSERT INTO submissions (
                round_id, chat_id, user_id, username, display_name, description, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (round_id, chat_id, user_id, username, display_name, desc, now),
        )
    conn.execute("UPDATE rounds SET description=? WHERE id=?", (desc, round_id))
    conn.commit()

    n = conn.execute(
        "SELECT COUNT(*) AS c FROM submissions WHERE round_id=?", (round_id,)
    ).fetchone()["c"]
    log_room_message(conn, round_id, user_id, username, display_name, "description", desc)

    send_text(
        c,
        chat_id,
        f"Описание принято (сессия {row['join_code']}). "
        f"Его увидят другие только в супергруппе после раскрытия картины. "
        f"Описаний в сессии: {n}. "
        f"Дальше можете писать комментарии — они тоже откроются после раскрытия. "
        f"До раскрытия ~{mins_left(row['reveal_at'])} мин.",
    )


def room_say(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    username: str | None,
    display_name: str | None,
    text: str,
) -> None:
    row = user_session_round(conn, user_id)
    if not row:
        send_text(c, chat_id, "Сначала войдите в сессию: /sessions или /new")
        return
    text = text.strip()
    if not text:
        send_text(c, chat_id, "Пустое сообщение. Пример: /say Интересно, там море?")
        return

    log_room_message(conn, int(row["id"]), user_id, username, display_name, "chat", text)

    # After reveal: publish only to supergroup (never fan-out to bot DMs)
    if int(row["revealed"] or 0) == 1:
        label = player_label(username, display_name, user_id)
        send_to_forum(c, row, f"💬 [{row['join_code']}] {label}:\n{text}")
        send_text(c, chat_id, "Отправлено в топик супергруппы.")
        return

    send_text(
        c,
        chat_id,
        "Комментарий сохранён. Другие увидят его в супергруппе только после раскрытия картины "
        f"(сессия {row['join_code']}, ~{mins_left(row['reveal_at'])} мин).",
    )


def cmd_rate(
    c: dict,
    conn: sqlite3.Connection,
    chat_id: int,
    user_id: int,
    username: str | None,
    display_name: str | None,
    arg: str,
) -> None:
    """Peer rating for training: /rate @user 80  or  /rate 80 (last other submission)."""
    row = user_session_round(conn, user_id)
    if not row:
        send_text(c, chat_id, "Нет сессии для оценки.")
        return

    arg = arg.strip()
    m = re.match(
        r"(?:@?([A-Za-z0-9_]{3,32})\s+)?(\d{1,3})\s*$",
        arg,
    )
    if not m:
        send_text(c, chat_id, "Формат: /rate @username 75   или   /rate 75")
        return
    target_name = m.group(1)
    score = int(m.group(2))
    if score > 100:
        send_text(c, chat_id, "Оценка 0–100.")
        return

    if target_name:
        sub = conn.execute(
            """
            SELECT * FROM submissions
            WHERE round_id=? AND lower(username)=lower(?)
            """,
            (row["id"], target_name),
        ).fetchone()
    else:
        sub = conn.execute(
            """
            SELECT * FROM submissions
            WHERE round_id=? AND user_id!=?
            ORDER BY id DESC LIMIT 1
            """,
            (row["id"], user_id),
        ).fetchone()
    if not sub:
        send_text(c, chat_id, "Не нашёл описание для оценки.")
        return
    if int(sub["user_id"]) == int(user_id):
        send_text(c, chat_id, "Своё описание оценивать не нужно.")
        return

    avg = save_human_rating(
        conn,
        round_id=int(row["id"]),
        submission_id=int(sub["id"]),
        rater_user_id=int(user_id),
        rater_username=username,
        score=score,
        source="bot_command",
    )
    label = player_label(sub["username"], sub["display_name"], int(sub["user_id"]))
    rater = player_label(username, display_name, user_id)
    msg = (
        f"⭐ Оценка человека ({row['join_code']}): {rater} поставил {score}% описанию {label}.\n"
        f"Средняя людей: {avg}% · бот: {sub['score'] if sub['score'] is not None else '—'}%"
    )
    log_room_message(conn, int(row["id"]), user_id, username, display_name, "rate", msg)
    send_to_forum(c, row, msg)
    send_text(c, chat_id, f"Принято: {score}% для {label} (средняя людей: {avg}%).")


def reveal_notify_targets(conn: sqlite3.Connection, row: sqlite3.Row) -> set[int]:
    chats: set[int] = {int(row["chat_id"])}
    for r in conn.execute(
        "SELECT DISTINCT chat_id FROM participants WHERE round_id=?", (row["id"],)
    ).fetchall():
        chats.add(int(r["chat_id"]))
    for r in conn.execute(
        "SELECT DISTINCT chat_id FROM submissions WHERE round_id=?", (row["id"],)
    ).fetchall():
        chats.add(int(r["chat_id"]))
    return chats


def reveal_due(c: dict, conn: sqlite3.Connection) -> None:
    now = iso(utcnow())
    rows = conn.execute(
        "SELECT * FROM rounds WHERE revealed=0 AND reveal_at<=? ORDER BY id ASC LIMIT 10",
        (now,),
    ).fetchall()
    for row in rows:
        path = Path(row["image_path"])
        meta = {}
        if row["meta_json"]:
            try:
                meta = json.loads(row["meta_json"])
            except Exception:
                meta = {}
        if not meta:
            meta = {"title": row["title"], "artist": row["artist"], "tags": []}

        subs = conn.execute(
            "SELECT * FROM submissions WHERE round_id=? ORDER BY id ASC",
            (row["id"],),
        ).fetchall()
        if not subs and row["description"] and row["user_id"]:
            conn.execute(
                """
                INSERT OR IGNORE INTO submissions (
                    round_id, chat_id, user_id, username, display_name, description, created_at
                ) VALUES (?, ?, ?, NULL, NULL, ?, ?)
                """,
                (row["id"], row["chat_id"], row["user_id"], row["description"], row["created_at"]),
            )
            conn.commit()
            subs = conn.execute(
                "SELECT * FROM submissions WHERE round_id=? ORDER BY id ASC",
                (row["id"],),
            ).fetchall()

        score_lines: list[str] = []
        scored_subs: list[sqlite3.Row] = []
        for sub in subs:
            score, comment = score_submission(
                c,
                sub["description"],
                meta,
                Path(row["image_path"]) if row["image_path"] else None,
            )
            conn.execute(
                "UPDATE submissions SET score=?, score_comment=? WHERE id=?",
                (score, comment, sub["id"]),
            )
            upsert_player(
                conn,
                int(sub["user_id"]),
                sub["username"],
                sub["display_name"],
                score,
            )
            label = player_label(sub["username"], sub["display_name"], int(sub["user_id"]))
            score_lines.append(f"{label}: {score}% — {comment}")
        conn.commit()

        # re-read with scores for dataset
        scored_subs = conn.execute(
            "SELECT * FROM submissions WHERE round_id=? ORDER BY id ASC",
            (row["id"],),
        ).fetchall()
        try:
            export_dataset(row, meta, scored_subs, conn)
        except Exception as e:
            print(f"dataset export failed: {e}", flush=True)

        caption_parts = [
            f"Сессия {row['join_code'] or ''}".strip(),
            f"«{row['title']}»",
            row["artist"] or "",
            "",
            f"Скачано: {row['downloaded_at']} UTC",
            f"Источник: {meta.get('source_label') or 'Open Access'}",
        ]
        if row["object_url"]:
            caption_parts.append(row["object_url"])
        caption = "\n".join(p for p in caption_parts if p)[:1024]

        targets = reveal_notify_targets(conn, row)

        for cid in targets:
            try:
                if path.exists():
                    send_photo_file(c, int(cid), path, caption)
                else:
                    send_text(c, int(cid), caption + "\n\n(файл изображения не найден)")
            except Exception as e:
                try:
                    send_text(c, int(cid), caption + f"\n\nНе удалось отправить фото: {e}")
                except Exception:
                    pass

        if score_lines:
            body, body_html = reveal_results_body(c, row["join_code"] or "", score_lines)
        else:
            body, body_html = reveal_results_body(c, row["join_code"] or "", [])
        # Personal results in bot DMs (scores only — not other people's live comments)
        notify_chats(c, targets, body_html, parse_mode="HTML")
        try:
            publish_session_discussion_to_forum(c, conn, row, path, caption, body)
        except Exception as e:
            print(f"forum publish failed: {e}", flush=True)
        log_room_message(
            conn,
            int(row["id"]),
            None,
            None,
            None,
            "reveal",
            body,
        )

        conn.execute("UPDATE rounds SET revealed=1 WHERE id=?", (row["id"],))
        conn.commit()


def cmd_top(c: dict, conn: sqlite3.Connection, chat_id: int) -> None:
    rows = conn.execute(
        """
        SELECT user_id, username, display_name, games, total_score, best_score,
               CASE WHEN games>0 THEN total_score*1.0/games ELSE 0 END AS avg_score
        FROM players
        WHERE games>0
        ORDER BY avg_score DESC, best_score DESC, games DESC
        LIMIT 15
        """
    ).fetchall()
    if not rows:
        send_text(c, chat_id, "Пока нет результатов. Сыграйте /new и опишите картину.")
        return
    lines = ["Топ участников (средний %):\n"]
    for i, r in enumerate(rows, 1):
        label = player_label(r["username"], r["display_name"], int(r["user_id"]))
        avg = r["avg_score"]
        lines.append(
            f"{i}. {label} — ср. {avg:.0f}% · лучший {r['best_score']}% · игр {r['games']}"
        )
    send_text(c, chat_id, "\n".join(lines))


def cmd_stats(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int) -> None:
    row = conn.execute("SELECT * FROM players WHERE user_id=?", (user_id,)).fetchone()
    if not row or int(row["games"]) == 0:
        send_text(c, chat_id, "У вас ещё нет оценённых игр. /new → описание → раскрытие.")
        return
    avg = int(row["total_score"]) / int(row["games"])
    label = player_label(row["username"], row["display_name"], user_id)
    recent = conn.execute(
        """
        SELECT s.score, s.score_comment, r.title, r.artist, s.created_at
        FROM submissions s
        JOIN rounds r ON r.id = s.round_id
        WHERE s.user_id=? AND s.score IS NOT NULL
        ORDER BY s.id DESC
        LIMIT 5
        """,
        (user_id,),
    ).fetchall()
    lines = [
        f"Статистика {label}:",
        f"Игр: {row['games']}",
        f"Средний результат: {avg:.0f}%",
        f"Лучший: {row['best_score']}%",
        f"Сумма очков: {row['total_score']}",
        "",
        "Последние:",
    ]
    for s in recent:
        title = (s["title"] or "?")[:40]
        lines.append(f"• {s['score']}% — «{title}»")
    send_text(c, chat_id, "\n".join(lines))


def cmd_status(c: dict, conn: sqlite3.Connection, chat_id: int, user_id: int | None) -> None:
    row = user_active_round(conn, int(user_id)) if user_id else None
    if not row:
        send_text(c, chat_id, "Вы не в сессии. /new или /sessions")
        return
    n_part = conn.execute(
        "SELECT COUNT(*) AS c FROM participants WHERE round_id=?", (row["id"],)
    ).fetchone()["c"]
    n_sub = conn.execute(
        "SELECT COUNT(*) AS c FROM submissions WHERE round_id=?", (row["id"],)
    ).fetchone()["c"]
    host = player_label(row["host_username"], row["host_display_name"], int(row["user_id"] or 0))
    send_text(
        c,
        chat_id,
        f"Сессия {row['join_code']}\n"
        f"Ведущий: {host}\n"
        f"Скачано: {row['downloaded_at']} UTC\n"
        f"Раскрытие: {row['reveal_at']} UTC (~{mins_left(row['reveal_at'])} мин)\n"
        f"Участников: {n_part}, описаний: {n_sub}\n"
        f"Пригласить: /join_{row['join_code']}",
    )


def handle_update(c: dict, conn: sqlite3.Connection, upd: dict) -> None:
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return

    # Supergroup: reply-to description with a number
    if handle_forum_reply_rating(c, conn, msg):
        return

    user = msg.get("from") or {}
    user_id = user.get("id")
    username = user.get("username")
    display_name = " ".join(
        x for x in [user.get("first_name") or "", user.get("last_name") or ""] if x
    ).strip() or None
    text = (msg.get("text") or "").strip()
    if not text:
        return

    # /cmd@BotName args  OR  /join_AB12
    parts = text.split(maxsplit=1)
    raw_cmd = parts[0]
    cmd = raw_cmd.lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    # /join_AB12  (Telegram-friendly single token — можно нажать в сообщении)
    if cmd.startswith("/join_"):
        arg = cmd[len("/join_") :] + ((" " + arg) if arg else "")
        cmd = "/join"

    if cmd == "/start":
        mins = max(1, c["reveal_delay_sec"] // 60)
        # deep-link: /start join_AB12
        if arg.lower().startswith("join_"):
            if user_id:
                join_round(
                    c, conn, int(chat_id), int(user_id), username, display_name, arg
                )
            return
        send_text(
            c,
            chat_id,
            "Вас приветствуетъ «Картина» — тренировка воображения.\n\n"
            "Я загадаю картину — из собрания музея Метрополитен или русских художников. "
            "Опишите, какой вы её видите, можно отправлять несколькими сообщениями: "
            "/desc … — описание, /say … или !… — комментарий.\n"
            f"Через ~{mins} мин. открою изображение и покажу % точности.\n"
            "Описания и чат видят все участники сессии; можете оценить чужое "
            "описание: /rate @user 75.\n\n"
            "Команды:\n"
            "/new — начать сессию (свой код)\n"
            "/sessions — чужие открытые сессии\n"
            "/join_КОД — войти в ту же картину (пример: /join_AB12)\n"
            "/leave — выйти из сессии\n"
            "/say … или !… — комментарий (откроется в группе после раскрытия)\n"
            "/desc … — описание картины\n"
            "/rate @user 75 — оценка чужого описания\n"
            "/status — ваша текущая сессия\n"
            "/top · /stats — рейтинг",
        )
        return
    if cmd in ("/new", "/zagadka"):
        start_round(
            c,
            conn,
            int(chat_id),
            int(user_id) if user_id else None,
            username,
            display_name,
        )
        return
    if cmd == "/join":
        if not user_id:
            return
        join_round(c, conn, int(chat_id), int(user_id), username, display_name, arg)
        return
    if cmd == "/leave":
        if not user_id:
            return
        leave_round(c, conn, int(chat_id), int(user_id))
        return
    if cmd in ("/sessions", "/games", "/lobby"):
        cmd_sessions(c, conn, int(chat_id), int(user_id) if user_id else None)
        return
    if cmd == "/status":
        cmd_status(c, conn, int(chat_id), int(user_id) if user_id else None)
        return
    if cmd in ("/top", "/leaderboard"):
        cmd_top(c, conn, int(chat_id))
        return
    if cmd in ("/stats", "/me"):
        if not user_id:
            return
        cmd_stats(c, conn, int(chat_id), int(user_id))
        return
    if cmd in ("/say", "/chat", "/msg"):
        if not user_id:
            return
        room_say(c, conn, int(chat_id), int(user_id), username, display_name, arg)
        return
    if cmd in ("/desc", "/describe", "/opisanie"):
        if not user_id:
            return
        if not arg:
            send_text(c, chat_id, "Пример: /desc На картине море и лодка на закате")
            return
        save_description(c, conn, int(chat_id), int(user_id), username, display_name, arg)
        return
    if cmd == "/rate":
        if not user_id:
            return
        cmd_rate(c, conn, int(chat_id), int(user_id), username, display_name, arg)
        return
    if text.startswith("/"):
        send_text(
            c,
            chat_id,
            "Команды: /new /sessions /join_КОД /leave /say /desc /rate /status /top /stats",
        )
        return

    # Bare session code typed alone (e.g. 4M4G)
    if user_id:
        maybe = normalize_join_code(text)
        if re.fullmatch(r"[A-Z0-9]{3,8}", maybe) and " " not in text.strip():
            open_row = conn.execute(
                "SELECT 1 FROM rounds WHERE upper(join_code)=? AND revealed=0",
                (maybe,),
            ).fetchone()
            if open_row:
                join_round(
                    c, conn, int(chat_id), int(user_id), username, display_name, maybe
                )
                return

    if not user_id:
        return

    # !message → session chat
    if text.startswith("!") and len(text) > 1:
        room_say(c, conn, int(chat_id), int(user_id), username, display_name, text[1:].lstrip())
        return

    # In session: first text = description, later texts = room chat
    active = user_active_round(conn, int(user_id))
    if active and user_has_description(conn, int(active["id"]), int(user_id)):
        room_say(c, conn, int(chat_id), int(user_id), username, display_name, text)
        return

    save_description(
        c,
        conn,
        int(chat_id),
        int(user_id),
        username,
        display_name,
        text,
    )


def main() -> None:
    c = cfg()
    conn = db()
    offset = 0
    print(
        f"met-art-bot started, reveal_delay={c['reveal_delay_sec']}s, "
        f"llm={'on:'+c['llm'].get('model','') if c['llm'].get('enabled') else 'off'}",
        flush=True,
    )

    while True:
        try:
            reveal_due(c, conn)
            res = tg_api(
                c,
                "getUpdates",
                {"offset": offset, "timeout": 25, "allowed_updates": ["message"]},
                http_get=True,
            )
            if not res.get("ok"):
                time.sleep(2)
                continue
            for upd in res.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                try:
                    handle_update(c, conn, upd)
                except Exception as e:
                    print(f"handle_update error: {e}", flush=True)
                    try:
                        chat = ((upd.get("message") or {}).get("chat") or {}).get("id")
                        if chat:
                            send_text(c, int(chat), f"Ошибка: {e}")
                    except Exception:
                        pass
        except urllib.error.HTTPError as e:
            print(f"HTTPError {e.code}: {e}", flush=True)
            time.sleep(5)
        except Exception as e:
            print(f"loop error: {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
