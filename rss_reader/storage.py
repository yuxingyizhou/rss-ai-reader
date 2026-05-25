"""SQLite 存储模块 - 用于去重和待推送管理"""

import sqlite3
from pathlib import Path
from datetime import datetime
from typing import List, Optional

from .fetcher import Article


class Storage:
    """SQLite 存储管理"""

    def __init__(self, db_path: str = "rss_reader.db"):
        self.db_path = Path(db_path)
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS processed_articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url_hash TEXT UNIQUE NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT,
                    feed_name TEXT,
                    category TEXT,
                    summary TEXT,
                    pushed INTEGER DEFAULT 0,
                    processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_url_hash
                ON processed_articles(url_hash)
            """)
            try:
                conn.execute("""
                    ALTER TABLE processed_articles ADD COLUMN category TEXT
                """)
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("""
                    ALTER TABLE processed_articles ADD COLUMN pushed INTEGER DEFAULT 0
                """)
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("""
                    ALTER TABLE processed_articles ADD COLUMN content TEXT
                """)
            except sqlite3.OperationalError:
                pass
            conn.commit()

    def is_processed(self, article: Article) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                "SELECT 1 FROM processed_articles WHERE url_hash = ?",
                (article.url_hash,)
            )
            return cursor.fetchone() is not None

    def mark_processed(
        self,
        article: Article,
        summary: Optional[str] = None,
        pushed: int = 1
    ):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                INSERT OR REPLACE INTO processed_articles
                (url_hash, url, title, feed_name, category, summary, pushed, processed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                article.url_hash,
                article.url,
                article.title,
                article.feed_name,
                article.category,
                summary,
                pushed,
                datetime.now().isoformat()
            ))
            conn.commit()

    def filter_new_articles(self, articles: List[Article]) -> List[Article]:
        return [a for a in articles if not self.is_processed(a)]

    def store_pending(self, article: Article):
        with sqlite3.connect(self.db_path) as conn:
            try:
                conn.execute("""
                    INSERT OR IGNORE INTO processed_articles
                    (url_hash, url, title, feed_name, category, content, summary, pushed, processed_at)
                    VALUES (?, ?, ?, ?, ?, ?, NULL, 0, ?)
                """, (
                    article.url_hash,
                    article.url,
                    article.title,
                    article.feed_name,
                    article.category,
                    article.content,
                    datetime.now().isoformat()
                ))
                conn.commit()
            except sqlite3.OperationalError:
                pass

    def get_pending_articles(self, limit: int = 12) -> List[dict]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT id, url_hash, url, title, feed_name, category, content, summary, pushed, processed_at
                FROM processed_articles
                WHERE pushed = 0 AND summary IS NULL
                ORDER BY processed_at ASC
                LIMIT ?
            """, (limit,))
            return [dict(row) for row in cursor.fetchall()]

    def mark_pushed(self, url_hash: str):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                UPDATE processed_articles
                SET pushed = 1
                WHERE url_hash = ?
            """, (url_hash,))
            conn.commit()

    def get_recent_articles(self, limit: int = 50) -> List[dict]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("""
                SELECT url_hash, url, title, feed_name, category, summary, processed_at
                FROM processed_articles
                ORDER BY processed_at DESC
                LIMIT ?
            """, (limit,))
            return [dict(row) for row in cursor.fetchall()]

    def get_stats(self) -> dict:
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM processed_articles"
            )
            total = cursor.fetchone()[0]

            cursor = conn.execute("""
                SELECT feed_name, COUNT(*) as count
                FROM processed_articles
                GROUP BY feed_name
                ORDER BY count DESC
            """)
            by_feed = {row[0]: row[1] for row in cursor.fetchall()}

            cursor = conn.execute(
                "SELECT COUNT(*) FROM processed_articles WHERE pushed = 0"
            )
            pending = cursor.fetchone()[0]

            return {
                'total_articles': total,
                'pending_articles': pending,
                'by_feed': by_feed
            }
