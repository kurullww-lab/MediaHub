import hashlib
import html
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import requests

from .ad_detector import fast_ad_check
from .ai_editor import preprocess_text, rewrite_news
from .config import settings
from .db import (
    add_draft,
    fingerprint_seen,
    mark_fingerprint_seen,
    mark_url_seen,
    set_ad_result,
    url_seen,
)

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "fbclid", "gclid", "yclid", "ymclid",
    "from", "ref", "source",
}

STOP_WORDS = {
    "и", "в", "во", "на", "под", "над", "из", "к", "ко", "о", "об", "обо",
    "от", "до", "за", "при", "по", "с", "со", "у", "для", "без", "про",
    "через", "между", "после", "перед", "из-за", "из-под", "а", "но", "или",
    "да", "же", "ли", "бы", "б", "ни", "не", "что", "кто", "где", "когда",
    "как", "почему", "зачем", "который", "которая", "которое", "которые",
    "это", "этот", "эта", "эти", "того", "тому", "тем", "том", "его", "её",
    "их", "мы", "вы", "они", "он", "она", "оно", "я", "ты", "свой", "своя",
    "свои", "своё", "все", "всё", "вся", "весь", "уже", "ещё", "еще", "только",
    "лишь", "также", "тоже", "будет", "были", "быть", "стал", "стала",
    "стали", "сообщил", "сообщила", "сообщили", "заявил", "заявила", "заявили",
    "рассказал", "рассказала", "рассказали", "сми", "новость", "новости",
}


def clean_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_url(url):
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        scheme = (parts.scheme or "https").lower()
        netloc = parts.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        path = re.sub(r"/+$", "", parts.path or "")
        filtered_query = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
        ]
        query = urlencode(sorted(filtered_query))
        return urlunsplit((scheme, netloc, path, query, ""))
    except Exception:
        return raw


def build_fingerprint(title, body=""):
    text = f"{title or ''} {(body or '')[:220]}".lower()
    text = text.replace("ё", "е")
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[^\w\s-]+", " ", text)
    tokens = [
        tok.strip("-")
        for tok in text.split()
        if len(tok.strip("-")) > 1 and tok.strip("-") not in STOP_WORDS
    ]
    if not tokens:
        return ""
    key_tokens = sorted(dict.fromkeys(tokens))[:10]
    payload = " ".join(key_tokens)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _fetch_feed(url):
    try:
        response = requests.get(
            url,
            timeout=20,
            headers={"User-Agent": "MediaHub/1.0 (+RSS reader)"},
        )
        response.raise_for_status()
        return feedparser.parse(response.content)
    except Exception as error:
        print(f"Ошибка загрузки RSS {url}: {type(error).__name__}: {error}")
        return None


def collect_news():
    sources_file = Path(settings.rss_sources_path)
    if not sources_file.exists():
        raise FileNotFoundError(f"Не найден {sources_file}")

    sources = json.loads(sources_file.read_text(encoding="utf-8"))
    created = 0

    for source in sources:
        if not source.get("enabled", True):
            continue

        feed = _fetch_feed(source["url"])
        if not feed:
            continue

        for entry in feed.entries[:20]:
            raw_url = entry.get("link", "").strip()
            norm_url = normalize_url(raw_url)
            title = clean_html(entry.get("title", ""))
            summary = clean_html(entry.get("summary", ""))

            if not raw_url or not title:
                continue

            if url_seen(raw_url) or (norm_url and url_seen(norm_url)):
                continue

            original_body = summary or (
                "Краткое описание отсутствует. "
                "Необходимо открыть первоисточник и подготовить текст."
            )
            fingerprint = build_fingerprint(title, summary)

            if fingerprint_seen(fingerprint):
                mark_url_seen(raw_url)
                if norm_url and norm_url != raw_url:
                    mark_url_seen(norm_url)
                continue

            category = source.get("category", "Новости")
            effective_url = norm_url or raw_url

            is_ad, ad_reason = fast_ad_check(title, original_body)
            if is_ad:
                draft_id = add_draft(
                    "news",
                    title[:250],
                    original_body[:3500],
                    effective_url,
                    category,
                    ai_status="ad_skipped",
                    content_fingerprint=fingerprint,
                )
                set_ad_result(draft_id, True, ad_reason, "fast")

                mark_url_seen(raw_url)
                if norm_url and norm_url != raw_url:
                    mark_url_seen(norm_url)
                mark_fingerprint_seen(fingerprint, sample_title=title)
                created += 1
                continue

            try:
                new_title, new_body = rewrite_news(
                    title=title,
                    body=original_body[:10000],
                    category=category,
                    source_url=effective_url,
                )
                ai_status = "gemini"

            except Exception as error:
                print(
                    f"ИИ-редактура не выполнена для {effective_url}: "
                    f"{type(error).__name__}: {str(error)[:200]}"
                )
                new_title = f"⚠️ НУЖНА РУЧНАЯ РЕДАКТУРА: {preprocess_text(title)}"
                new_body = preprocess_text(original_body[:3500])
                ai_status = "manual"

            final_fingerprint = build_fingerprint(new_title, new_body) or fingerprint

            add_draft(
                "news",
                new_title[:250],
                new_body[:3500],
                effective_url,
                category,
                ai_status=ai_status,
                content_fingerprint=final_fingerprint,
            )

            mark_url_seen(raw_url)
            if norm_url and norm_url != raw_url:
                mark_url_seen(norm_url)
            mark_fingerprint_seen(final_fingerprint, sample_title=new_title)
            created += 1

    return created
