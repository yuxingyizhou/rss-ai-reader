"""RSS Feed 抓取模块"""

import feedparser
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional
from datetime import datetime

from .log_utils import get_logger

logger = get_logger(__name__)

CACHE_FILE = Path("feed_cache.json")


@dataclass
class Article:
    """文章数据结构"""
    title: str
    url: str
    content: str
    published: Optional[datetime]
    feed_name: str
    category: str

    @property
    def url_hash(self) -> str:
        import hashlib
        return hashlib.sha256(self.url.encode()).hexdigest()[:16]


def load_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text())
        except (json.JSONDecodeError, IOError):
            pass
    return {}


def save_cache(cache: dict):
    CACHE_FILE.write_text(json.dumps(cache, indent=2))


def clean_html(raw_html: str) -> str:
    text = re.sub(r'<[^>]+>', '', raw_html)
    text = html.unescape(text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def parse_published_date(entry) -> Optional[datetime]:
    if hasattr(entry, 'published_parsed') and entry.published_parsed:
        try:
            return datetime(*entry.published_parsed[:6])
        except (TypeError, ValueError):
            pass
    if hasattr(entry, 'updated_parsed') and entry.updated_parsed:
        try:
            return datetime(*entry.updated_parsed[:6])
        except (TypeError, ValueError):
            pass
    return None


def fetch_feed(feed_config: dict, cache: dict) -> List[Article]:
    name = feed_config['name']
    url = feed_config['url']
    category = feed_config.get('category', 'general')

    articles = []

    feed_cache = cache.get(url, {})
    etag = feed_cache.get('etag')
    modified = feed_cache.get('modified')

    try:
        feed = feedparser.parse(url, etag=etag, modified=modified)

        if hasattr(feed, 'status') and feed.status == 304:
            logger.info(f"  [跳过] {name} 无更新 (304)")
            return articles

        if hasattr(feed, 'etag') and feed.etag:
            feed_cache['etag'] = feed.etag
        if hasattr(feed, 'modified') and feed.modified:
            feed_cache['modified'] = feed.modified
        cache[url] = feed_cache

        if feed.bozo and not feed.entries:
            logger.warning(f"[警告] Feed 解析错误 ({name}): {feed.bozo_exception}")
            return articles

        for entry in feed.entries:
            title = entry.get('title', '无标题')

            link = entry.get('link', '')
            if not link:
                continue

            content = ''
            if hasattr(entry, 'content') and entry.content:
                content = entry.content[0].get('value', '')
            elif hasattr(entry, 'summary'):
                content = entry.summary
            elif hasattr(entry, 'description'):
                content = entry.description

            content = clean_html(content)

            if len(content) > 3000:
                content = content[:3000] + '...'

            article = Article(
                title=title,
                url=link,
                content=content,
                published=parse_published_date(entry),
                feed_name=name,
                category=category
            )
            articles.append(article)

    except Exception as e:
        logger.error(f"[错误] 抓取 {name} 失败: {e}")

    return articles


def fetch_all_feeds(feeds_config: List[dict]) -> List[Article]:
    all_articles = []
    cache = load_cache()

    for feed_config in feeds_config:
        logger.info(f"[抓取] {feed_config['name']}...")
        articles = fetch_feed(feed_config, cache)
        all_articles.extend(articles)
        if articles:
            logger.info(f"  -> 获取 {len(articles)} 篇文章")

    save_cache(cache)

    return all_articles


def filter_by_age(articles: List[Article], max_age_hours: int) -> List[Article]:
    from datetime import timedelta

    now = datetime.now()
    cutoff = now - timedelta(hours=max_age_hours)

    filtered = []
    for article in articles:
        if article.published is None:
            filtered.append(article)
        elif article.published >= cutoff:
            filtered.append(article)

    return filtered
