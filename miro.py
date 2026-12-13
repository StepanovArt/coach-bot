"""Miro: читаем план дня из ячейки календаря и пишем туда итог дня.

Календарь — фрейм «Календарь · <Месяц> <год>», день — прямоугольник с числом.
План пишет бот задач: текстовые пункты «• …» сверху ячейки.
Итог пишет этот бот: один зелёный блок «✓ …» и «↻ …» внизу ячейки.
"""
import datetime
import html
import re
import time
import urllib.parse

import requests

MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
          "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
GREEN = "#067429"
DONE_GRAY = "#8a8a8a"
SUMMARY_MARKS = ("✓", "↻")   # по ним бот задач обходит блок итога
_FONT, _LINE_H, _CHARS = 16, 23, 40
_PAD, _BOTTOM_PAD = 20, 14
_CACHE_TTL = 300


def plain(content: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", content or "")).strip()


def is_summary(item: dict) -> bool:
    return plain(item.get("data", {}).get("content", "")).startswith(SUMMARY_MARKS)


def is_plan_item(item: dict) -> bool:
    return plain(item.get("data", {}).get("content", "")).startswith("•")


def summary_html(done: list[str], unfinished: list[dict]) -> str:
    lines = [f"✓ {html.escape(t)}" for t in done]
    for u in unfinished:
        stop = f" — остановился: {u['stopped_at']}" if u.get("stopped_at") else ""
        lines.append(f"↻ {html.escape(u['task'] + stop)}")
    return "".join(f"<p>{line}</p>" for line in lines)


def estimate_height(content_html: str) -> float:
    lines = re.findall(r"<p>(.*?)</p>", content_html) or [content_html]
    rows = sum(max(1, -(-len(plain(l)) // _CHARS)) for l in lines)
    return rows * _LINE_H + 10


class Miro:
    def __init__(self, token: str, board_id: str):
        self.api = f"https://api.miro.com/v2/boards/{urllib.parse.quote(board_id, safe='')}"
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self._cache: dict[tuple, tuple] = {}

    def _req(self, method: str, path: str, **kw) -> dict:
        resp = requests.request(method, self.api + path, headers=self.headers, timeout=10, **kw)
        if not resp.ok:
            raise RuntimeError(f"Miro вернул {resp.status_code}: {resp.text[:300]}")
        return resp.json() if resp.content else {}

    def _items(self, params: dict) -> list:
        out, cursor = [], None
        while True:
            page = self._req("GET", "/items", params={**params, "limit": 50, **({"cursor": cursor} if cursor else {})})
            out += page.get("data", [])
            cursor = page.get("cursor")
            if not cursor:
                return out

    def cell(self, day: datetime.date):
        """(frame_id, left, top, w, h) ячейки дня или None. Координаты — относительно фрейма."""
        key = (day.year, day.month)
        cached = self._cache.get(key)
        if not cached or time.monotonic() - cached[0] > _CACHE_TTL:
            title = f"Календарь · {MONTHS[day.month - 1]} {day.year}"
            frame = next((f for f in self._items({"type": "frame"})
                          if (f.get("data", {}).get("title") or "").strip() == title), None)
            cells = {}
            if frame:
                for s in self._items({"type": "shape", "parent_item_id": frame["id"]}):
                    m = re.match(r"\s*(\d{1,2})\b", plain(s.get("data", {}).get("content")))
                    if m:
                        w, h = s["geometry"]["width"], s["geometry"]["height"]
                        cells[int(m[1])] = (s["position"]["x"] - w / 2, s["position"]["y"] - h / 2, w, h)
            cached = (time.monotonic(), (frame["id"], cells) if frame else None)
            self._cache[key] = cached
        if not cached[1] or day.day not in cached[1][1]:
            return None
        frame_id, cells = cached[1]
        return (frame_id, *cells[day.day])

    def _texts_in(self, cell) -> list[dict]:
        frame_id, left, top, w, h = cell
        return [t for t in self._items({"type": "text", "parent_item_id": frame_id})
                if left <= t["position"]["x"] <= left + w and top <= t["position"]["y"] <= top + h]

    def plan(self, day: datetime.date) -> list[dict]:
        """Пункты плана из ячейки дня: [{id, text}] сверху вниз."""
        cell = self.cell(day)
        if not cell:
            return []
        items = sorted((t for t in self._texts_in(cell) if is_plan_item(t)), key=lambda t: t["position"]["y"])
        return [{"id": t["id"], "text": plain(t["data"]["content"]).lstrip("• ").strip()} for t in items]

    def strike(self, item_id: str, text: str) -> None:
        """Пункт плана выполнен: зачёркнут и серый."""
        self._req("PATCH", f"/texts/{item_id}", json={
            "data": {"content": f"<p><s>• {html.escape(text)}</s></p>"},
            "style": {"color": DONE_GRAY},
        })

    def write_summary(self, day: datetime.date, content_html: str, item_id: str | None) -> str:
        """Блок итога прижат к низу ячейки. Есть старый — обновляем его. Возвращает id блока."""
        cell = self.cell(day)
        if not cell:
            raise RuntimeError(f"нет календаря «{MONTHS[day.month - 1]} {day.year}» в Miro")
        frame_id, left, top, w, h = cell
        width = w - 2 * _PAD
        x = left + w / 2
        bottom = top + h - _BOTTOM_PAD

        def place(height: float) -> dict:
            return {"x": x, "y": bottom - height / 2}

        est = estimate_height(content_html)
        style = {"fontSize": str(_FONT), "textAlign": "left", "color": GREEN}
        if item_id:
            try:
                item = self._req("PATCH", f"/texts/{item_id}", json={
                    "data": {"content": content_html}, "style": style, "position": place(est)})
            except RuntimeError as e:
                if "404" not in str(e):
                    raise
                item_id = None  # блок удалили руками — создаём заново
        if not item_id:
            item = self._req("POST", "/texts", json={
                "data": {"content": content_html}, "style": style, "position": place(est),
                "geometry": {"width": width}, "parent": {"id": frame_id}})
        real = (item.get("geometry") or {}).get("height")
        if real and abs(real - est) > 2:  # Miro ставит текст по центру: подвигаем на реальную высоту
            self._req("PATCH", f"/texts/{item['id']}", json={"position": place(real)})
        return item["id"]
