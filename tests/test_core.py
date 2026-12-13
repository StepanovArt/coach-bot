import datetime
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest  # noqa: E402

from config import load_schedule  # noqa: E402
from db import DB  # noqa: E402
from llm import parse_summary  # noqa: E402
from miro import estimate_height, is_plan_item, is_summary, summary_html  # noqa: E402

TZ = ZoneInfo("Asia/Dubai")
ROOT = os.path.dirname(os.path.dirname(__file__))


@pytest.fixture
def db(tmp_path):
    return DB(str(tmp_path / "t.db"))


def test_example_routine_loads():
    s = load_schedule(os.path.join(ROOT, "routine.yaml"))
    assert [r.id for r in s.routines] == ["breakfast", "supplements", "lunch", "strength"]
    sup = s.by_id("supplements")
    assert sup.label == "Добавки (после завтрака)"
    assert sup.remind_at == datetime.time(10, 30)
    assert s.by_id("strength").per_week == 2
    assert not s.by_id("strength").due_on(datetime.date(2026, 12, 14))  # недельная цель — без дней


def test_days_parsing(tmp_path):
    p = tmp_path / "r.yaml"
    p.write_text("routines:\n  - {id: gym, title: Зал, days: [mon, wed, fri]}\n"
                 "  - {id: rest, title: Отдых, days: weekends}\n", encoding="utf-8")
    s = load_schedule(p)
    assert s.by_id("gym").due_on(datetime.date(2026, 12, 14))      # понедельник
    assert not s.by_id("gym").due_on(datetime.date(2026, 12, 15))  # вторник
    assert s.by_id("rest").due_on(datetime.date(2026, 12, 13))     # воскресенье


def test_bad_routine_fails_closed(tmp_path):
    p = tmp_path / "r.yaml"
    p.write_text("routines:\n  - {id: Завтрак, title: x}\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        load_schedule(p)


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


def test_parse_summary_drops_unknown_ids_and_bad_indexes():
    raw = ('{"done": ["подготовка к экзамену", " "], "unfinished": [{"task": "CW2", "stopped_at": "графики"}, "отчёт"],'
           ' "routine_done": ["breakfast", "hack"], "plan_done": [0, 5, "1"]}')
    s = parse_summary(raw, {"breakfast", "lunch"}, plan_len=2)
    assert s["done"] == ["подготовка к экзамену"]
    assert s["unfinished"] == [{"task": "CW2", "stopped_at": "графики"}, {"task": "отчёт", "stopped_at": ""}]
    assert s["routine_done"] == ["breakfast"]
    assert s["plan_done"] == [0, 1]


def test_parse_summary_survives_garbage():
    assert parse_summary("не json", set(), 0) == {"done": [], "unfinished": [], "routine_done": [], "plan_done": []}


def test_summary_html_and_markers():
    h = summary_html(["сделал <x>"], [{"task": "CW2", "stopped_at": "графики"}])
    assert h == "<p>✓ сделал &lt;x&gt;</p><p>↻ CW2 — остановился: графики</p>"
    assert is_summary({"data": {"content": h}})
    assert not is_plan_item({"data": {"content": h}})
    assert is_plan_item({"data": {"content": "<p>• купить молоко</p>"}})
    assert estimate_height(h) == 2 * 23 + 10
