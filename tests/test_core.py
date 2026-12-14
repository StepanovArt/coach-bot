import datetime
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest  # noqa: E402

from config import load_schedule  # noqa: E402
from db import DB  # noqa: E402
from llm import parse_summary  # noqa: E402
from miro import estimate_height, is_summary, summary_html  # noqa: E402

TZ = ZoneInfo("Asia/Dubai")
ROOT = os.path.dirname(os.path.dirname(__file__))


@pytest.fixture
def db(tmp_path):
    return DB(str(tmp_path / "t.db"))


def test_example_routine_loads():
    s = load_schedule(os.path.join(ROOT, "tests", "routine_example.yaml"))
    assert [b.id for b in s.blocks] == ["morning", "day", "evening"]
    morning = s.block("morning")
    assert morning.start == datetime.time(8, 0) and morning.end == datetime.time(12, 0)  # конец = начало следующего
    assert s.blocks[-1].end == datetime.time(22, 0)
    assert s.by_id("supplements").label == "Витамины (после завтрака)"
    assert s.by_id("strength").per_week == 2
    sunday = datetime.date(2026, 12, 13)
    assert not s.by_id("desk").due_on(sunday) and s.by_id("desk").due_on(datetime.date(2026, 12, 14))


def _write(tmp_path, body):
    p = tmp_path / "r.yaml"
    p.write_text(body, encoding="utf-8")
    return p


def test_days_parsing(tmp_path):
    s = load_schedule(_write(tmp_path, "blocks:\n  - id: m\n    start: '08:00'\n    end: '12:00'\n    items:\n"
                                      "      - {id: gym, title: Зал, days: [mon, wed, fri]}\n"
                                      "      - {id: rest, title: Отдых, days: weekends}\n"))
    assert s.by_id("gym").due_on(datetime.date(2026, 12, 14))      # понедельник
    assert not s.by_id("gym").due_on(datetime.date(2026, 12, 15))  # вторник
    assert s.by_id("rest").due_on(datetime.date(2026, 12, 13))     # воскресенье


@pytest.mark.parametrize("body", [
    "blocks:\n  - {id: m, start: '08:00', end: '12:00', items: [{id: Завтрак, title: x}]}\n",  # id не латиницей
    "blocks:\n  - {id: m, start: '08:00', items: []}\n",                                          # нет end
    "blocks:\n  - {id: a, start: '12:00', items: []}\n  - {id: b, start: '08:00', end: '20:00', items: []}\n",
])
def test_bad_routine_fails_closed(tmp_path, body):
    with pytest.raises(SystemExit):
        load_schedule(_write(tmp_path, body))


def test_pending_hides_marked_and_finished_weekly(db):
    from bot import block_view, pending
    s = load_schedule(os.path.join(ROOT, "tests", "routine_example.yaml"))
    mon = datetime.date(2026, 12, 14)
    morning, evening = s.block("morning"), s.block("evening")
    assert [r.id for r in pending(s, db, morning, mon)] == ["breakfast", "supplements", "desk"]
    db.mark(mon, "breakfast", "done", "button")
    db.mark(mon, "desk", "skipped", "button")
    text, kb = block_view(s, db, morning, mon)
    assert text.splitlines()[0] == "Утро · до 12:00"
    assert [row[0].text for row in kb.inline_keyboard] == ["✅ Витамины (после завтрака)"]  # нажатые исчезли
    db.mark(mon, "supplements", "done", "button")
    text, kb = block_view(s, db, morning, mon)
    assert text.startswith("Утро ✅ всё отмечено") and kb is None
    # силовая 2 раза в неделю: после двух раз в эту неделю больше не показывается
    db.mark(mon, "strength", "done", "button")
    db.mark(mon + datetime.timedelta(days=1), "strength", "done", "button")
    assert "strength" not in [r.id for r in pending(s, db, evening, mon + datetime.timedelta(days=3))]
    assert "strength" in [r.id for r in pending(s, db, evening, mon + datetime.timedelta(days=7))]


def test_report_day_shifts_after_midnight():
    os.environ.setdefault("TG_TOKEN", "x")
    from bot import report_day
    assert report_day(datetime.datetime(2026, 12, 14, 1, 30, tzinfo=TZ)) == datetime.date(2026, 12, 13)
    assert report_day(datetime.datetime(2026, 12, 13, 21, 0, tzinfo=TZ)) == datetime.date(2026, 12, 13)


def test_marks_toggle_and_weekly_count(db):
    d = datetime.date(2026, 12, 14)
    db.mark(d, "strength", "done", "button")
    db.mark(d + datetime.timedelta(days=2), "strength", "done", "voice")
    db.mark(d + datetime.timedelta(days=7), "strength", "done", "button")  # следующая неделя
    assert db.done_count("strength", d, d + datetime.timedelta(days=6)) == 2
    db.mark(d, "strength", "skipped", "button")
    assert db.marks_for(d) == {"strength": "skipped"}
    db.unmark(d, "strength")
    assert db.marks_for(d) == {}


def test_fragments_and_summary_keep_corrections_and_miro_id(db):
    d = datetime.date(2026, 12, 13)
    assert db.add_fragment(d, "voice", "готовился к экзамену") == 1
    assert db.add_fragment(d, "text", "два собеса") == 2
    assert db.fragments(d) == ["готовился к экзамену", "два собеса"]
    db.save_summary(d, {"done": ["a"]}, "draft")
    db.set_summary_status(d, "confirmed", "miro-1")
    db.save_summary(d, {"done": ["b"]}, "draft", correction="замени a на b")
    s = db.summary(d)
    assert s["data"] == {"done": ["b"]} and s["status"] == "draft"
    assert s["corrections"] == ["замени a на b"] and s["miro_item_id"] == "miro-1"


def test_parse_summary_drops_unknown_ids():
    raw = ('{"done": ["подготовка к экзамену", " "], "unfinished": [{"task": "CW2", "stopped_at": "графики"}, "отчёт"],'
           ' "notes": ["бот задач надо упростить"], "routine_done": ["breakfast", "hack"]}')
    s = parse_summary(raw, {"breakfast", "lunch"})
    assert s["done"] == ["подготовка к экзамену"]
    assert s["unfinished"] == [{"task": "CW2", "stopped_at": "графики"}, {"task": "отчёт", "stopped_at": ""}]
    assert s["notes"] == ["бот задач надо упростить"]
    assert s["routine_done"] == ["breakfast"]


def test_parse_summary_survives_garbage():
    assert parse_summary("не json", set()) == {"done": [], "unfinished": [], "notes": [], "routine_done": []}


def test_summary_html_and_markers():
    h = summary_html(["сделал <x>"], [{"task": "CW2", "stopped_at": "графики"}], ["мысль"])
    assert h == "<p>✓ сделал &lt;x&gt;</p><p>↻ CW2 — остановился: графики</p><p>✎ мысль</p>"
    assert is_summary({"data": {"content": h}})
    assert is_summary({"data": {"content": "<p>✎ только мысли</p>"}})
    assert not is_summary({"data": {"content": "<p>• купить молоко</p>"}})
    assert estimate_height(h) == 3 * 20 + 10


def test_score_and_streak(db):
    from bot import day_score, progress_line, streak
    s = load_schedule(os.path.join(ROOT, "tests", "routine_example.yaml"))
    mon = datetime.date(2026, 12, 14)  # в примере по будням 5 ежедневных пунктов, силовая — недельная
    daily = ["breakfast", "supplements", "desk", "lunch", "dinner"]
    assert day_score(s, {}, mon) == (0, 5)
    assert day_score(s, {"breakfast": "done", "desk": "skipped"}, mon) == (1, 4)  # пропуск не в счёт
    for i in (1, 2):  # суббота и воскресенье закрыты полностью (desk только по будням)
        d = mon - datetime.timedelta(days=i)
        for rid in daily:
            if s.by_id(rid).due_on(d):
                db.mark(d, rid, "done", "button")
    assert streak(s, db, mon) == 2               # сегодня ещё не закрыт — серия не обрывается
    for rid in daily:
        db.mark(mon, rid, "done", "button")
    assert streak(s, db, mon) == 3
    assert progress_line(s, db, mon) == "Сегодня 5/5 · 🔥 3 дня подряд"
