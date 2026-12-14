"""Gemini: расшифровка голосовых и сборка итога дня. Каждый вызов пишется в llm_calls."""
import json
import time

TRANSCRIBE_VERSION = "t1"
SUMMARY_VERSION = "s2"

TRANSCRIBE_PROMPT = (
    "Transcribe this voice note in Russian or English. Return ONLY the cleaned text: "
    "word for word, but without filler words (э, ну, типа, короче, um) and without false starts "
    "(when the speaker breaks off and restarts, keep only the finished version). "
    "Change a word only if it was clearly misheard and the context makes the intended word obvious. "
    "Do not summarize, do not add anything."
)

SUMMARY_PROMPT = """You turn a person's end-of-day voice notes into a short day journal entry.
Write in the language the person used (usually Russian). Return ONLY JSON:
{{
  "done": ["..."],
  "unfinished": [{{"task": "...", "stopped_at": "..."}}],
  "notes": ["..."],
  "routine_done": ["routine_id"]
}}
Rules:
- done: what they did today, one short line each, in their own words, no filler.
  Small steps count ("разобрался, почему падал скрипт").
- unfinished: what they started but did not finish; stopped_at is where they stopped, if they said it, else "".
- notes: their thoughts, ideas and observations that are not tasks, one short line each.
- routine_done: ids from the routine list that they say they did. Only ids from the list.
- Keep their meaning; drop repetitions and filler. Do not invent anything. Nothing for a field means [].

Routine (id: title):
{routines}

Voice notes in order:
{notes}
{correction}"""


class LLM:
    def __init__(self, api_key: str, model: str, db):
        self.api_key, self.model, self.db = api_key, model, db
        self._client = None

    def _gen(self, contents, json_mode: bool):
        from google import genai
        from google.genai import types

        if self._client is None:
            self._client = genai.Client(api_key=self.api_key)
        cfg = types.GenerateContentConfig(response_mime_type="application/json") if json_mode else None
        return self._client.models.generate_content(model=self.model, contents=contents, config=cfg).text

    def _logged(self, purpose: str, version: str, log_input: str, contents, json_mode: bool) -> str:
        start = time.monotonic()
        try:
            out = self._gen(contents, json_mode)
        except Exception as e:
            self.db.log_llm(self.model, purpose, version, log_input, None,
                            int((time.monotonic() - start) * 1000), False, str(e)[:500])
            raise
        self.db.log_llm(self.model, purpose, version, log_input, out, int((time.monotonic() - start) * 1000), True)
        return out

    def transcribe(self, audio_path: str) -> str:
        from google.genai import types

        with open(audio_path, "rb") as f:
            audio = f.read()
        contents = [types.Part.from_bytes(data=audio, mime_type="audio/ogg"), TRANSCRIBE_PROMPT]
        out = self._logged("transcribe", TRANSCRIBE_VERSION, f"<audio {len(audio)} bytes>", contents, False)
        return (out or "").strip()  # пустой ответ модели — не исключение, а повод повторить

    def summarize(self, notes: list[str], routines: dict[str, str],
                  correction: str = "", previous: dict | None = None) -> dict:
        corr = ""
        if correction:
            corr = (f"\nPrevious summary: {json.dumps(previous, ensure_ascii=False)}\n"
                    f"The person asked to correct it like this: {correction}\n"
                    "Apply the correction and return the full corrected JSON.")
        prompt = SUMMARY_PROMPT.format(
            routines="\n".join(f"{k}: {v}" for k, v in routines.items()) or "(none)",
            notes="\n".join(f"- {n}" for n in notes) or "(none)",
            correction=corr,
        )
        raw = self._logged("summarize", SUMMARY_VERSION, prompt, prompt, True)
        return parse_summary(raw, set(routines))


def parse_summary(raw: str, routine_ids: set[str]) -> dict:
    """Ответ модели → проверенный итог. Чужие id отбрасываем, а не верим им."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    def strings(xs):
        return [str(x).strip() for x in xs if str(x).strip()] if isinstance(xs, list) else []

    unfinished = []
    for u in data.get("unfinished") or []:
        if isinstance(u, dict) and str(u.get("task", "")).strip():
            unfinished.append({"task": str(u["task"]).strip(), "stopped_at": str(u.get("stopped_at") or "").strip()})
        elif isinstance(u, str) and u.strip():
            unfinished.append({"task": u.strip(), "stopped_at": ""})
    return {
        "done": strings(data.get("done")),
        "unfinished": unfinished,
        "notes": strings(data.get("notes")),
        "routine_done": [r for r in strings(data.get("routine_done")) if r in routine_ids],
    }
