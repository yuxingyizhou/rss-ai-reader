#!/usr/bin/env python3
"""RSS AI Reader - 主入口"""

import argparse
import os
import random
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import List

import yaml
import schedule

from rss_reader.fetcher import fetch_all_feeds, filter_by_age
from rss_reader.storage import Storage
from rss_reader.summarizer import Summarizer
from rss_reader.notifier import Notifier
from rss_reader.log_utils import get_logger

logger = get_logger(__name__)


def parse_feed_pool(pool_path: str) -> List[dict]:
    """解析随机源池文件（all_feeds.txt），提取 feed 列表"""
    with open(pool_path, 'r', encoding='utf-8') as f:
        content = f.read()
    pattern = r'- name: (.+?)\n  url: (.+)'
    matches = re.findall(pattern, content)
    feeds = []
    for name, url in matches:
        feeds.append({
            'name': name.strip(),
            'url': url.strip(),
            'category': 'tech'
        })
    return feeds


def select_random_feeds(pool_path: str, count: int, fixed_feeds: List[dict]) -> List[dict]:
    """从池中随机选取 count 个不在固定订阅中的 feed"""
    all_candidates = parse_feed_pool(pool_path)
    fixed_names = {f['name'] for f in fixed_feeds}
    fixed_urls = {f['url'] for f in fixed_feeds}
    remaining = [f for f in all_candidates
                  if f['name'] not in fixed_names and f['url'] not in fixed_urls]
    selected = random.sample(remaining, min(count, len(remaining)))
    return selected


def load_config(config_path: str = "config.yaml") -> dict:
    with open(config_path, 'r', encoding='utf-8') as f:
        content = f.read()

    def replace_env(match):
        var_name = match.group(1)
        return os.environ.get(var_name) or match.group(0)

    content = re.sub(r'\$\{(\w+)\}', replace_env, content)
    return yaml.safe_load(content)


def allocate_quota(fixed_articles: list, random_articles: list, config: dict) -> list:
    """
    按配额分配文章处理队列

    1. 固定订阅：每个 feed 保底 1 篇 → 按 feed 轮询填充至 fixed_quota
    2. 随机订阅：固定未用完的额度可以溢出给随机，上限 random_quota + leftover
    3. 总文章不超过 max_articles_per_run
    """
    schedule_config = config.get('schedule', {})
    max_articles = schedule_config.get('max_articles_per_run', 12)
    fixed_quota = schedule_config.get('fixed_quota', 8)
    random_quota = schedule_config.get('random_quota', 4)

    # 按 feed 分组
    fixed_by_feed = defaultdict(deque)
    for article in fixed_articles:
        fixed_by_feed[article.feed_name].append(article)

    feed_names = list(fixed_by_feed.keys())
    taken = []

    # Round 1: 每个有文章的 feed 保底 1 篇
    for feed in feed_names:
        if fixed_by_feed[feed]:
            taken.append(fixed_by_feed[feed].popleft())
            if len(taken) >= fixed_quota:
                break

    # Round 2: 按 feed 轮询填充剩余固定配额
    while len(taken) < fixed_quota:
        any_taken = False
        for feed in feed_names:
            if fixed_by_feed[feed]:
                taken.append(fixed_by_feed[feed].popleft())
                any_taken = True
                if len(taken) >= fixed_quota:
                    break
        if not any_taken:
            break

    # 随机配额：固定未用完的额度溢出给随机
    fixed_taken_count = len(taken)
    leftover_fixed = max(0, fixed_quota - fixed_taken_count)
    overflow = leftover_fixed if schedule_config.get('random_overflow', True) else 0
    max_random = random_quota + overflow
    remaining = max_articles - fixed_taken_count
    random_cap = min(max_random, remaining)

    random_by_feed = defaultdict(deque)
    for article in random_articles:
        random_by_feed[article.feed_name].append(article)

    random_feed_names = list(random_by_feed.keys())
    random_taken = []

    for feed in random_feed_names:
        if random_by_feed[feed]:
            random_taken.append(random_by_feed[feed].popleft())
            if len(random_taken) >= random_cap:
                break

    while len(random_taken) < random_cap:
        any_taken = False
        for feed in random_feed_names:
            if random_by_feed[feed]:
                random_taken.append(random_by_feed[feed].popleft())
                any_taken = True
                if len(random_taken) >= random_cap:
                    break
        if not any_taken:
            break

    return taken + random_taken


def _process_and_push(articles: list, sentinel: str, config: dict, storage: Storage, notifier: Notifier, is_pending: bool = False):
    """统一处理：摘要 + 推送 + 标记"""
    import time
    from rss_reader.fetcher import Article as _Article
    from rss_reader.summarizer import Summarizer, MIN_SUMMARY_LENGTH

    llm_config = config.get('llm', {})
    summarizer = Summarizer(llm_config)

    article_objs = []
    for a in articles:
        if isinstance(a, dict):
            article_objs.append(_Article(
                title=a.get('title', ''),
                url=a.get('url', ''),
                content=a.get('content') or '',
                published=None,
                feed_name=a.get('feed_name', ''),
                category=a.get('category', 'tech')
            ))
        else:
            article_objs.append(a)

    logger.info(f"并行生成 {len(article_objs)} 篇摘要 (workers={summarizer.max_workers})...")
    results = summarizer.summarize_batch(article_objs)

    # 重试失败的摘要（最多 2 轮）
    for retry_round in range(2):
        failed = [(i, article) for i, (article, s) in enumerate(results)
                  if not s or len(s.strip()) < MIN_SUMMARY_LENGTH]
        if not failed:
            break
        logger.info(f"[重试] 第 {retry_round + 1} 轮，{len(failed)} 篇重试中...")
        for idx, article in failed:
            time.sleep(1)
            s = summarizer.summarize(article)
            if s and len(s.strip()) >= MIN_SUMMARY_LENGTH:
                results[idx] = (article, s)

    if notifier.has_notifiers:
        notifier.send_text(sentinel)

    success_count = 0
    for i, (article, summary) in enumerate(results, 1):
        logger.info(f"")
        logger.info(f"--- 文章 {i}/{len(results)} ---")
        logger.info(f"标题: {article.title[:60]}...")
        logger.info(f"来源: {article.feed_name}")

        if summary and len(summary.strip()) >= MIN_SUMMARY_LENGTH:
            logger.info(f"摘要: {summary[:100]}...")
            if notifier.has_notifiers:
                for channel, ok in notifier.notify(article, summary).items():
                    status = "OK" if ok else "FAIL"
                    logger.info(f"  [{status}] {channel}")
            if is_pending:
                storage.mark_pushed(article.url_hash)
            else:
                storage.mark_processed(article, summary, pushed=1)
            success_count += 1
        else:
            if not summary:
                logger.warning(f"[跳过] 摘要失败")
            else:
                logger.warning(f"[跳过] 摘要内容不足 ({len(summary.strip())}字): {summary[:200]}")
            if is_pending:
                storage.mark_pushed(article.url_hash)
            else:
                storage.mark_processed(article, None)

    return success_count


def run_once(config: dict, storage: Storage):
    logger.info("")
    logger.info("=" * 50)
    logger.info("运行 RSS AI Reader")
    logger.info("=" * 50)

    fixed_feeds = config.get('fixed_feeds', [])

    schedule_cfg = config.get('schedule', {})
    random_feed_count = schedule_cfg.get('random_feed_count', 0)
    random_feed_pool = schedule_cfg.get('random_feed_pool', 'all_feeds.txt')
    max_articles = schedule_cfg.get('max_articles_per_run', 12)
    auto_fill = schedule_cfg.get('auto_fill_pending', True)

    if random_feed_count > 0 and Path(random_feed_pool).exists():
        random_feeds = select_random_feeds(random_feed_pool, random_feed_count, fixed_feeds)
        logger.info(f"[随机] 本次从池中选取 {len(random_feeds)} 个订阅: {[f['name'] for f in random_feeds]}")
    else:
        random_feeds = config.get('random_feeds', [])
        if not random_feeds:
            logger.warning("[警告] 没有配置随机订阅源")

    if not fixed_feeds and not random_feeds:
        logger.warning("[警告] 没有配置任何 feeds")
        return

    max_age_hours = schedule_cfg.get('max_age_hours', 24)

    new_fixed = []
    if fixed_feeds:
        logger.info("")
        logger.info("[固定订阅] 抓取中...")
        all_fixed = fetch_all_feeds(fixed_feeds)
        recent_fixed = filter_by_age(all_fixed, max_age_hours)
        new_fixed = storage.filter_new_articles(recent_fixed)
        logger.info(f"固定订阅新文章: {len(new_fixed)} 篇")

    new_random = []
    if random_feeds:
        logger.info("")
        logger.info("[随机订阅] 抓取中...")
        all_random = fetch_all_feeds(random_feeds)
        recent_random = filter_by_age(all_random, max_age_hours)
        new_random = storage.filter_new_articles(recent_random)
        logger.info(f"随机订阅新文章: {len(new_random)} 篇")

    articles_to_process = allocate_quota(new_fixed, new_random, config)

    notify_config = config.get('notify', {})
    notifier = Notifier(notify_config)

    if not notifier.has_notifiers:
        logger.warning("[警告] 没有启用任何推送渠道，摘要将只保存到数据库")

    # Store excess articles as pending
    if articles_to_process:
        from rss_reader.summarizer import _is_content_valid
        selected_set = {id(a) for a in articles_to_process}
        excess = [a for a in new_fixed + new_random if id(a) not in selected_set]
        skipped = 0
        for article in excess:
            if not _is_content_valid(article.content):
                storage.mark_processed(article, None)  # 永久跳过，不进 pending
                skipped += 1
                continue
            storage.store_pending(article)
        kept = len(excess) - skipped
        if kept:
            logger.info(f"[待推送] 已存入 {kept} 篇待推送")
        if skipped:
            logger.info(f"[待推送] 跳过 {skipped} 篇内容过短/无效（已标记为已处理）")

    if not articles_to_process:
        # No new content, try pending backlog
        pending = storage.get_pending_articles(max_articles)
        if pending:
            logger.info("")
            logger.info(f"[存稿] 从数据库恢复 {len(pending)} 篇存稿")
            _process_and_push(pending, "📦 以下是之前存储的内容", config, storage, notifier, is_pending=True)
        else:
            logger.info("")
            logger.info("没有新文章需要处理")
        return

    logger.info(f"")
    logger.info(f"本次处理 {len(articles_to_process)} 篇")
    fixed_count = sum(1 for a in articles_to_process if a in new_fixed)
    random_count = len(articles_to_process) - fixed_count
    logger.info(f"  - 固定订阅: {fixed_count} 篇")
    logger.info(f"  - 随机订阅: {random_count} 篇")

    total_pushed = 0

    # Push new articles
    new_success = _process_and_push(
        articles_to_process,
        "📬 以下是最新内容",
        config, storage, notifier, is_pending=False
    )
    total_pushed += new_success

    # Auto-fill from pending if enabled and quota not met
    pending_to_fill = []
    if auto_fill and len(articles_to_process) < max_articles:
        remaining = max_articles - len(articles_to_process)
        pending_to_fill = storage.get_pending_articles(remaining)
        if pending_to_fill:
            logger.info(f"")
            logger.info(f"[补全] 新内容不足({len(articles_to_process)}篇)，从存稿补全 {len(pending_to_fill)} 篇")
            fill_success = _process_and_push(
                pending_to_fill,
                f"📦 从存稿补全 {len(pending_to_fill)} 篇",
                config, storage, notifier, is_pending=True
            )
            total_pushed += fill_success

    logger.info("")
    logger.info("=" * 50)
    logger.info(f"完成! 成功推送 {total_pushed} 篇文章")
    stats = storage.get_stats()
    logger.info(f"数据库共记录 {stats['total_articles']} 篇文章")
    if stats.get('pending_articles', 0) > 0:
        logger.info(f"待推送存稿: {stats['pending_articles']} 篇")
    logger.info("=" * 50)


def run_scheduler(config: dict, storage: Storage):
    interval = config.get('schedule', {}).get('interval_minutes', 60)

    logger.info(f"启动定时任务，每 {interval} 分钟执行一次")
    logger.info("按 Ctrl+C 停止")
    logger.info("")

    run_once(config, storage)

    schedule.every(interval).minutes.do(run_once, config=config, storage=storage)

    while True:
        schedule.run_pending()
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(
        description='RSS AI Reader - 自动抓取、摘要、推送',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python main.py --once
  python main.py
  python main.py --config my.yaml
  python main.py --stats
        """
    )

    parser.add_argument(
        '--config', '-c',
        default='config.yaml',
        help='配置文件路径 (默认: config.yaml)'
    )
    parser.add_argument(
        '--once',
        action='store_true',
        help='只执行一次，不启动定时任务'
    )
    parser.add_argument(
        '--stats',
        action='store_true',
        help='显示统计信息并退出'
    )
    parser.add_argument(
        '--db',
        default='rss_reader.db',
        help='数据库文件路径 (默认: rss_reader.db)'
    )

    args = parser.parse_args()

    if not Path(args.config).exists():
        logger.error(f"[错误] 配置文件不存在: {args.config}")
        return 1

    try:
        config = load_config(args.config)
    except Exception as e:
        logger.error(f"[错误] 加载配置文件失败: {e}")
        return 1

    storage = Storage(args.db)

    if args.stats:
        stats = storage.get_stats()
        logger.info("")
        logger.info("RSS Reader 统计")
        logger.info("=" * 40)
        logger.info(f"总文章数: {stats['total_articles']}")
        if stats.get('pending_articles', 0) > 0:
            logger.info(f"待推送: {stats['pending_articles']} 篇")
        logger.info("")
        logger.info("按来源统计:")
        for feed, count in stats['by_feed'].items():
            logger.info(f"  - {feed}: {count}")
        return 0

    try:
        if args.once:
            run_once(config, storage)
        else:
            run_scheduler(config, storage)
    except KeyboardInterrupt:
        logger.info("")
        logger.info("已停止")
        return 0

    return 0


if __name__ == '__main__':
    try:
        exit(main())
    except Exception:
        logging.exception("程序异常退出")
        sys.exit(1)
