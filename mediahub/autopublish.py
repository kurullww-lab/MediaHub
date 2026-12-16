import os
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .db import (
    count_autopublished_since,
    count_autopublished_today,
    get_setting,
    log_autopublish,
    set_draft_quality,
    set_setting,
)
from .news_quality import score_newsworthiness

MIN_CONFIDENCE = float(os.getenv("AUTOPUBLISH_MIN_CONFIDENCE", "0.85"))
MAX_PER_HOUR = int(os.getenv("AUTOPUBLISH_MAX_PER_HOUR", "3"))
MAX_PER_DAY = int(os.getenv("AUTOPUBLISH_MAX_PER_DAY", "20"))
MAX_AGE_HOURS = int(os.getenv("AUTOPUBLISH_MAX_AGE_HOURS", "12"))
QUIET_START = int(os.getenv("AUTOPUBLISH_QUIET_START", "-1"))
QUIET_END = int(os.getenv("AUTOPUBLISH_QUIET_END", "-1"))
SOURCE_ALLOWLIST_RAW = os.getenv("AUTOPUBLISH_SOURCE_ALLOWLIST", "")
MIN_TITLE_LEN = int(os.getenv("AUTOPUBLISH_MIN_TITLE_LEN", "12"))
MIN_BODY_LEN = int(os.getenv("AUTOPUBLISH_MIN_BODY_LEN", "80"))


@dataclass
class Decision:
    publish: bool
    reason: str
    confidence: float = 0.0
    permanent: bool = True


def get_mode() -> str:
    return (get_setting("autopublish_mode", "off") or "off").strip().lower()


def set_mode(mode: str) -> None:
    set_setting("autopublish_mode", mode)


def _allowlist() -> set:
    return {
        x.strip().lower()
        for x in SOURCE_ALLOWLIST_RAW.split(",")
        if x.strip()
    }


def _source_key(item) -> str:
    url = (item["source_url"] or "").strip()
    if not url:
        return ""
    if "t.me/" in url:
        tail = url.split("t.me/")[-1]
        return tail.split("/")[0].split("?")[0].lower()
    try:
        host = urlsplit(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _in_quiet_hours() -> bool:
    if QUIET_START < 0 or QUIET_END < 0:
        return False
    hour = datetime.now(timezone.utc).hour
    if QUIET_START <= QUIET_END:
        return QUIET_START <= hour < QUIET_END
    return hour >= QUIET_START or hour < QUIET_END


def _is_stale(item) -> bool:
    if MAX_AGE_HOURS <= 0:
        return False
    created = item["created_at"]
    if not created:
        return False
    try:
        dt = datetime.strptime(created, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return False
    age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    return age_hours > MAX_AGE_HOURS


def rate_limit_reason():
    if _in_quiet_hours():
        return f"quiet hours ({QUIET_START}:00–{QUIET_END}:00 UTC)"
    if count_autopublished_since(1) >= MAX_PER_HOUR:
        return f"hourly limit ({MAX_PER_HOUR}/h)"
    if count_autopublished_today() >= MAX_PER_DAY:
        return f"daily limit ({MAX_PER_DAY}/day)"
    return None


def evaluate(item) -> Decision:
    if item["module"] != "news":
        return Decision(False, "module != news")

    if item["ai_status"] != "gemini":
        return Decision(False, f"ai_status={item['ai_status']}")

    if item["is_ad"]:
        return Decision(
            False,
            f"is_ad=1 ({item['ad_reason'] or 'без пояснения'})",
        )

    mod = item["moderation_status"] or "unchecked"
    if mod != "green":
        return Decision(False, f"moderation={mod}")

    if _is_stale(item):
        return Decision(False, f"stale > {MAX_AGE_HOURS}h")

    title = (item["title"] or "").strip()
    body = (item["body"] or "").strip()
    if len(title) < MIN_TITLE_LEN:
        return Decision(False, "title too short")
    if len(body) < MIN_BODY_LEN:
        return Decision(False, "body too short")

    allow = _allowlist()
    if allow:
        key = _source_key(item)
        if key not in allow:
            return Decision(False, f"source '{key}' not in allowlist")

    block = rate_limit_reason()
    if block:
        return Decision(False, block, permanent=False)

    score = item["quality_score"]
    why = item["quality_reason"] or ""
    if score is None:
        try:
            score, why = score_newsworthiness(title, body)
        except Exception as error:
            return Decision(
                False,
                f"quality score failed: {type(error).__name__}: {str(error)[:150]}",
                permanent=False,
            )
        try:
            set_draft_quality(item["id"], score, why)
        except Exception as error:
            print(f"Не удалось сохранить quality_score для #{item['id']}: {error}")

    if score < MIN_CONFIDENCE:
        return Decision(
            False,
            f"confidence {score:.2f} < {MIN_CONFIDENCE} ({why})",
            confidence=score,
        )

    return Decision(True, f"ok (score {score:.2f}: {why})", score)


def log_decision(item, decision: Decision, outcome: str) -> None:
    try:
        log_autopublish(
            draft_id=item["id"],
            decision=outcome,
            reason=decision.reason[:500],
            confidence=decision.confidence,
        )
    except Exception as error:
        print(f"Не удалось записать autopublish_log: {error}")
