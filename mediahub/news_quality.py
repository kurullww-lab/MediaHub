import json
import os
import re
import threading
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def _client():
    global _CLIENT
    if _CLIENT is None:
        with _CLIENT_LOCK:
            if _CLIENT is None:
                api_key = os.getenv("GEMINI_API_KEY", "").strip()
                if not api_key:
                    raise RuntimeError("Не найден GEMINI_API_KEY в .env")
                _CLIENT = genai.Client(
                    api_key=api_key,
                    http_options=types.HttpOptions(timeout=30000),
                )
    return _CLIENT


def _extract_json(raw: str) -> str:
    cleaned = (raw or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        json.loads(cleaned)
        return cleaned
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            return cleaned[start:end + 1]
        return cleaned


PROMPT = """Ты — выпускающий редактор новостного Telegram-канала.
Оцени, можно ли опубликовать этот материал БЕЗ участия человека прямо сейчас.

Критерии высокой оценки (0.8–1.0):
- Это законченная новость с конкретными фактами: кто, что, где, когда.
- Есть проверяемые детали (имена, должности, организации, числа, даты).
- Текст грамотный, без артефактов парсинга, без «воды».
- Нет кликбейта, слухов без указания источника, рекламы, призывов.

Критерии низкой оценки (0.0–0.4):
- Мало фактов, общие слова, пересказ без конкретики.
- Спекуляции, «по слухам», «возможно», без подтверждения.
- Явная реклама, призывы подписаться, ссылки на соцсети.
- Обрывки текста, склеенные слова, мусор парсинга.
- Материал устарел или не является новостью (анонс, афиша, опрос).

Верни строго JSON без Markdown:
{"score": 0.0-1.0, "reason": "краткое объяснение по-русски, до 200 символов"}

ЗАГОЛОВОК:
{title}

ТЕКСТ:
{body}
"""


def score_newsworthiness(title: str, body: str) -> tuple:
    prompt = PROMPT.format(
        title=(title or "")[:300],
        body=(body or "")[:6000],
    )
    response = _client().models.generate_content(
        model=MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.1,
            max_output_tokens=250,
            response_mime_type="application/json",
        ),
    )
    payload = _extract_json(response.text or "")
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Gemini вернул оценку в неверном формате") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Gemini вернул оценку не в виде объекта")
    try:
        score = float(data.get("score"))
    except (TypeError, ValueError):
        raise RuntimeError("Gemini вернул нечисловую оценку")
    score = max(0.0, min(1.0, score))
    reason = str(data.get("reason", "")).strip()[:400] or "Без пояснения"
    return score, reason
