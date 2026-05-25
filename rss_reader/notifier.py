"""推送模块 - 飞书/Email"""

import smtplib
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Dict

import requests

from .fetcher import Article
from .log_utils import get_logger

logger = get_logger(__name__)


class FeishuNotifier:
    """飞书 Webhook 推送（带主动节流 + 11232 限频重试）"""

    DEFAULT_MIN_INTERVAL_SEC = 1.2     # 自定义机器人约 5 msg/sec，留余量
    DEFAULT_MAX_RATE_LIMIT_RETRIES = 3 # 收到 11232 时的重试次数

    def __init__(
        self,
        webhook_url: str,
        min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
        max_rate_limit_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
    ):
        self.webhook_url = webhook_url
        self.min_interval_sec = float(min_interval_sec)
        self.max_rate_limit_retries = int(max_rate_limit_retries)
        self._last_send_at = 0.0    # 最近一次成功 post 完成的时间（monotonic）

    def _wait_for_slot(self):
        elapsed = time.monotonic() - self._last_send_at
        if 0 < elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)

    def _post_with_retry(self, payload: dict, label: str = "") -> bool:
        """统一 POST：节流等待 + 解析 + 11232 限频重试。"""
        suffix = f" {label}" if label else ""
        for attempt in range(self.max_rate_limit_retries + 1):
            self._wait_for_slot()
            try:
                response = requests.post(
                    self.webhook_url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=10,
                )
            except Exception as e:
                logger.error(f"[飞书] 发送异常{suffix}: {e}")
                return False
            self._last_send_at = time.monotonic()

            if response.status_code != 200:
                logger.error(f"[飞书] HTTP 错误{suffix}: {response.status_code}")
                return False

            try:
                result = response.json()
            except ValueError:
                logger.error(f"[飞书] 非 JSON 响应{suffix}: {response.text[:200]}")
                return False

            if result.get('code') == 0 or result.get('StatusCode') == 0:
                return True

            if result.get('code') == 11232 and attempt < self.max_rate_limit_retries:
                backoff = 2 ** attempt + 1   # 2, 3, 5
                logger.warning(
                    f"[飞书] 限频 (11232){suffix}，{backoff}s 后重试 "
                    f"({attempt + 1}/{self.max_rate_limit_retries})"
                )
                time.sleep(backoff)
                continue

            logger.error(f"[飞书] 发送失败{suffix}: {result}")
            return False
        return False

    def send(self, article: Article, summary: str) -> bool:
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"📰 {article.feed_name}"},
                    "template": "blue",
                },
                "elements": [
                    {"tag": "note", "elements": [
                        {"tag": "plain_text", "content": f"原标题: {article.title}"}
                    ]},
                    {"tag": "hr"},
                    {"tag": "markdown", "content": summary},
                    {"tag": "hr"},
                    {"tag": "action", "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "🔗 阅读原文"},
                            "type": "primary",
                            "url": article.url,
                        }
                    ]},
                ],
            },
        }
        return self._post_with_retry(payload, label=article.title[:20])

    def send_text(self, text: str) -> bool:
        payload = {"msg_type": "text", "content": {"text": text}}
        return self._post_with_retry(payload, label="text")


class EmailNotifier:
    """Email SMTP 推送"""

    def __init__(
        self,
        smtp_host: str,
        smtp_port: int,
        username: str,
        password: str,
        to_address: str
    ):
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.username = username
        self.password = password
        self.to_address = to_address

    def send(self, article: Article, summary: str) -> bool:
        html_content = f"""
        <html>
        <body style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
            <div style="background: #f5f5f5; padding: 20px; border-radius: 8px;">
                <p style="color: #666; margin: 0;">📰 {article.feed_name}</p>
                <h2 style="margin: 10px 0;">{article.title}</h2>
                <p style="line-height: 1.6;">{summary}</p>
                <a href="{article.url}"
                   style="display: inline-block; background: #1a73e8; color: white;
                          padding: 10px 20px; text-decoration: none; border-radius: 4px;">
                    🔗 阅读原文
                </a>
                <p style="color: #999; font-size: 12px; margin-top: 20px;">
                    分类: {article.category}
                </p>
            </div>
        </body>
        </html>
        """

        msg = MIMEMultipart('alternative')
        msg['Subject'] = f"[RSS] {article.title}"
        msg['From'] = self.username
        msg['To'] = self.to_address

        msg.attach(MIMEText(html_content, 'html', 'utf-8'))

        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port) as server:
                server.starttls()
                server.login(self.username, self.password)
                server.send_message(msg)
            return True

        except Exception as e:
            logger.error(f"[Email] 发送失败: {e}")
            return False

    def send_text(self, text: str) -> bool:
        msg = MIMEText(text, 'plain', 'utf-8')
        msg['Subject'] = "[RSS Reader] 通知"
        msg['From'] = self.username
        msg['To'] = self.to_address
        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port) as server:
                server.starttls()
                server.login(self.username, self.password)
                server.send_message(msg)
            return True
        except Exception as e:
            logger.error(f"[Email] 发送失败: {e}")
            return False


class Notifier:
    """统一的通知管理器"""

    def __init__(self, config: dict):
        self.notifiers = []

        feishu_config = config.get('feishu', {})
        if feishu_config.get('enabled') and feishu_config.get('webhook_url'):
            self.notifiers.append(
                ('飞书', FeishuNotifier(
                    feishu_config['webhook_url'],
                    min_interval_sec=feishu_config.get(
                        'min_interval_sec', FeishuNotifier.DEFAULT_MIN_INTERVAL_SEC
                    ),
                    max_rate_limit_retries=feishu_config.get(
                        'max_rate_limit_retries', FeishuNotifier.DEFAULT_MAX_RATE_LIMIT_RETRIES
                    ),
                ))
            )

        email_config = config.get('email', {})
        if email_config.get('enabled') and email_config.get('username'):
            self.notifiers.append(
                ('Email', EmailNotifier(
                    email_config['smtp_host'],
                    email_config['smtp_port'],
                    email_config['username'],
                    email_config['password'],
                    email_config['to']
                ))
            )

    def notify(self, article: Article, summary: str) -> Dict[str, bool]:
        results = {}

        for name, notifier in self.notifiers:
            logger.info(f"[推送] {name}: {article.title[:30]}...")
            results[name] = notifier.send(article, summary)

        return results

    def send_text(self, text: str) -> Dict[str, bool]:
        results = {}
        for name, notifier in self.notifiers:
            if hasattr(notifier, 'send_text'):
                results[name] = notifier.send_text(text)
            else:
                results[name] = False
        return results

    @property
    def has_notifiers(self) -> bool:
        return len(self.notifiers) > 0
