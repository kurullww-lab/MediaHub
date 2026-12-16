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


# (regex, человекочитаемая причина). Проверяем по title + body.
AD_PATTERNS = [
    (r"(?i)\bреклама\b", "маркер «реклама»"),
    (r"(?i)\berid\b", "erid (рекламный идентификатор)"),
    (r"(?i)на\s+правах\s+рекламы", "«на правах рекламы»"),
    (r"(?i)по\s+вопросам\s+рекламы", "«по вопросам рекламы»"),
    (r"(?i)заказа?ть\s+реклам", "призыв заказать рекламу"),
    (r"(?i)промокод", "промокод"),
    (r"(?i)\bрозыгрыш\b", "розыгрыш"),
    (r"(?i)\bконкурс\b.*\bприз", "конкурс с призами"),
    (r"(?i)\bраспродаж", "распродажа"),
    (r"(?i)\bакция\b.*\b(?:скидк|%|руб)", "акция со скидкой"),
    (r"(?i)скидк[аиу]\s*(?:до\s*)?\d+\s*%", "скидка N%"),
    (r"(?i)жми(?:те)?\s+(?:на\s+)?ссылк", "призыв «жми на ссылку»"),
    (r"(?i)переходи(?:те)?\s+по\s+ссылк", "призыв «переходи по ссылке»"),
    (r"(?i)ссылка\s+в\s+(?:шапке|описании|профиле)", "«ссылка в шапке»"),
    (r"(?i)не\s+забудь(?:те)?\s+подписаться", "призыв подписаться"),
    (r"(?i)подписывай(?:ся|тесь)\s+на\s+(?:наш|этот)\s+канал", "призыв подписаться на канал"),
    (r"(?i)наш\s+(?:магазин|сайт|интернет-магазин)", "«наш магазин/сайт»"),
    (r"t\.me/[\w_]+.*[?&]start=", "реферальная ссылка"),
    (r"(?i)куп(?:и|ите|ать)\s+.*\b(?:по|со)\s+скидк", "«купи со скидкой»"),
    (r"(?i)\bцена\b\s*[—–-]?\s*от\s*\d+", "«цена от N»"),
    (r"(?i)\bзаказа?ть\b", "призыв «заказать»"),
]


def fast_ad_check(title: str, body: str) -> tuple:
    """Дешёвая проверка рекламы по регуляркам. Возвращает (bool, reason)."""
    text = f"{title or ''} {body or ''}"
    for pattern, reason in AD_PATTERNS:
        if re.search(pattern, text):
            return True, reason

    urls = re.findall(r"https?://\S+|t\.me/\S+", body or "")
    if len(urls) >= 4:
        return True, f"слишком много ссылок ({len(urls)})"

    return False, ""


AD_LLM_PROMPT = """Ты — редактор новостного Telegram-канала. Определи, является ли этот пост РЕКЛАМОЙ или ПРОМО (is_ad).

Признаки рекламы (is_ad=true):
- Прямые призывы купить / заказать / оформить / перейти по ссылке
- Промокоды, скидки, акции, распродажи, специальные предложения
- Упоминание брендов/магазинов с призывом (без новостного повода)
- Партнёрские и реферальные ссылки, реф-коды
- Маркеры «реклама», «erid», «на правах рекламы»
- Розыгрыши, конкурсы с призами

НЕ реклама (is_ad=false), даже если есть упоминание компаний:
- Новость о компании с фактами (отчёт, суд, скандал, IPO, назначение)
- Критика/осуждение бренда
- Цитата представителя компании в новостном контексте
- Анонс собственного канала/продукта без явного призыва покупать
- Информация о скидках/акциях как новость (например, «ЦБ снизил ставку»)

Оценивай контекст, а не отдельные слова. Если новость про маркетплейс — это не реклама.

Верни строго JSON без Markdown:
{"is_ad": true|false, "confidence": 0.0-1.0, "reason": "кратко по-русски, до 200 символов"}

ЗАГОЛОВОК:
{title}

ТЕКСТ:
{body}
"""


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


def llm_ad_check(title: str, body: str) -> tuple:
    """LLM-проверка рекламы. Возвращает (is_ad, confidence, reason)."""
    prompt = AD_LLM_PROMPT.format(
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
        raise RuntimeError("Gemini вернул ответ по рекламе в неверном формате") from exc

    if not isinstance(data, dict):
        raise RuntimeError("Gemini вернул ответ по рекламе не в виде объекта")

    is_ad = bool(data.get("is_ad", False))
    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    reason = str(data.get("reason", "")).strip()[:400] or ("Реклама" if is_ad else "Не реклама")
    return is_ad, confidence, reason
