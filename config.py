"""Настройки из .env и рутина из routine.yaml. Падаем сразу, если чего-то не хватает."""
import datetime
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

load_dotenv()

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _require(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise SystemExit(f"[FATAL] {name} не задан")
    return val


def _parse_time(value, where: str) -> datetime.time:
    m = _TIME.match(str(value).strip())
    if not m:
        raise SystemExit(f"[FATAL] {where}: время должно быть HH:MM, получено {value!r}")
    return datetime.time(int(m[1]), int(m[2]))


@dataclass
class Routine:
    id: str
    title: str
    after: str = ""
    remind_at: datetime.time | None = None
    days: list[int] = field(default_factory=lambda: list(range(7)))  # 0 = пн
    per_week: int = 0  # >0 — недельная цель, дни не важны

    @property
    def label(self) -> str:
        """«Добавки (после завтрака)» — привязка видна в каждом сообщении."""
        return f"{self.title} (после {self.after})" if self.after else self.title

    def due_on(self, day: datetime.date) -> bool:
        return self.per_week == 0 and day.weekday() in self.days


@dataclass
class Schedule:
    morning_at: datetime.time
    evening_prompt_at: datetime.time
    auto_summary_at: datetime.time
    routines: list[Routine]

    def by_id(self, rid: str) -> Routine | None:
        return next((r for r in self.routines if r.id == rid), None)


def _parse_days(value, rid: str) -> list[int]:
    if value in (None, "daily"):
        return list(range(7))
    if value == "weekdays":
        return list(range(5))
    if value == "weekends":
        return [5, 6]
    if isinstance(value, list) and all(str(d).lower()[:3] in WEEKDAYS for d in value):
        return sorted({WEEKDAYS.index(str(d).lower()[:3]) for d in value})
    raise SystemExit(f"[FATAL] routine.yaml, {rid}: days = daily | weekdays | weekends | [mon, ...]")


def load_schedule(path: str | Path) -> Schedule:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    routines, seen = [], set()
    for i, item in enumerate(raw.get("routines") or []):
        rid = str(item.get("id", "")).strip()
        if not re.fullmatch(r"[a-z0-9_]+", rid) or rid in seen:
            raise SystemExit(f"[FATAL] routine.yaml, пункт {i + 1}: id латиницей и без повторов")
        seen.add(rid)
        per_week = int(item.get("per_week") or 0)
        routines.append(Routine(
            id=rid,
            title=str(item.get("title") or rid),
            after=str(item.get("after") or ""),
            remind_at=_parse_time(item["remind_at"], rid) if item.get("remind_at") else None,
            days=[] if per_week else _parse_days(item.get("days"), rid),
            per_week=per_week,
        ))
    return Schedule(
        morning_at=_parse_time(raw.get("morning_at", "08:30"), "morning_at"),
        evening_prompt_at=_parse_time(raw.get("evening_prompt_at", "21:00"), "evening_prompt_at"),
        auto_summary_at=_parse_time(raw.get("auto_summary_at", "23:30"), "auto_summary_at"),
        routines=routines,
    )


def load_settings() -> dict:
    raw_ids = os.environ.get("ALLOWED_USER_IDS", "").strip()
    try:
        allowed = [int(x) for x in raw_ids.split(",") if x.strip()]
    except ValueError:
        raise SystemExit("[FATAL] ALLOWED_USER_IDS: нужны числа через запятую")
    if not allowed:
        raise SystemExit("[FATAL] ALLOWED_USER_IDS пуст — бот не стартует")
    owner = os.environ.get("OWNER_CHAT_ID", "").strip()
    return {
        "tg_token": _require("TG_TOKEN"),
        "allowed_ids": allowed,
        # Куда бот пишет сам (утро, напоминания). В личке chat_id = user_id.
        "owner_chat_id": int(owner) if owner else allowed[0],
        "gemini_key": _require("GEMINI_API_KEY"),
        "gemini_model": os.environ.get("GEMINI_MODEL", "gemini-3.6-flash").strip(),
        "miro_token": _require("MIRO_TOKEN"),
        "miro_board_id": _require("MIRO_BOARD_ID"),
        "tz": ZoneInfo(os.environ.get("TIMEZONE", "Asia/Dubai").strip()),
        "db_path": os.environ.get("DB_PATH", "data/coach.db").strip(),
        "routine_path": os.environ.get("ROUTINE_PATH", "routine.yaml").strip(),
    }
