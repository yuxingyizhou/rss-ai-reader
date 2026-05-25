"""LLM 摘要模块 - DeepSeek / MiniMax (HTTP 直连)"""

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Tuple

import requests

from .fetcher import Article
from .log_utils import get_logger

logger = get_logger(__name__)


MIN_SUMMARY_LENGTH = 60
MIN_CONTENT_LENGTH = 20
REQUIRED_MARKERS = 3
EXPECTED_MARKERS = frozenset({'🏷️', '📌', '💡', '📋', '⭐'})

_THINK_BLOCK_RE = re.compile(r'<think>.*?</think>\s*', re.DOTALL | re.IGNORECASE)
_OPEN_THINK_RE = re.compile(r'<think>', re.IGNORECASE)
_CLOSE_THINK_RE = re.compile(r'</think>\s*', re.IGNORECASE)


def _strip_thinking(text: str) -> str:
    """剥离推理模型 (e.g. MiniMax-M2.7) 的 <think>...</think> 思维链块。

    - 闭合的 <think>...</think>：删除整块
    - 只剩 </think>：取其后的内容
    - 只剩 <think>：思维链被截断，无最终答案，返回空
    """
    if not text:
        return text
    text = _THINK_BLOCK_RE.sub('', text)
    m = _CLOSE_THINK_RE.search(text)
    if m:
        text = text[m.end():]
    if _OPEN_THINK_RE.search(text):
        return ''
    return text.strip()


def _build_reflection_prompt(issue: str, format_spec: str) -> str:
    """根据具体的不合格原因，构造发回给模型的反思修正提示。`format_spec` 会原样回放，强化格式约束。"""
    return (
        f"你上一次的输出**不合格**，原因：**{issue}**\n\n"
        "请基于这条反馈，**重新输出修正后的摘要**。\n\n"
        "## 再次强调原始格式要求（务必逐字符遵守）\n\n"
        f"{format_spec}\n\n"
        "## 额外注意\n"
        "1. 必须以 🏷️ 开头，依次包含 🏷️ 📌 💡 📋 ⭐ 五个标记\n"
        "2. 不要任何 <think> 思考块、解释、道歉、开场白或结束语\n"
        "3. 不要保留方括号占位符（如 [中文标题翻译]），要换成真实内容\n"
        "4. 不要英文原文、不要重复本次反馈、不要重复原文章标题\n"
        "5. 直接输出最终结构化内容"
    )

REJECTION_PATTERNS = [
    "i cannot", "i'm unable", "i am unable",
    "cannot summarize", "cannot provide", "cannot generate",
    "无法总结", "无法提供", "无法生成", "我无法", "抱歉，我无法",
]

BOILERPLATE_PATTERNS = [
    "please enable javascript",
    "enable cookies",
    "javascript is required",
    "请启用javascript",
]


def _is_content_valid(content: str) -> bool:
    text = content.strip()
    if len(text) < MIN_CONTENT_LENGTH:
        return False

    lower = text.lower()
    for pattern in BOILERPLATE_PATTERNS:
        if pattern in lower:
            return False

    lines = [l.strip() for l in text.split('\n') if l.strip()]
    if lines:
        url_lines = sum(1 for l in lines if l.startswith('http'))
        if url_lines / len(lines) > 0.8:
            return False

    return True


def _is_summary_valid(summary: str) -> Optional[str]:
    text = summary.strip()

    if len(text) < MIN_SUMMARY_LENGTH:
        return f"过短 ({len(text)} 字 < {MIN_SUMMARY_LENGTH})"

    if not text.startswith('🏷️'):
        return f"未以 🏷️ 开头（前30字: {text[:30]!r}）"

    lower = text.lower()
    for pattern in REJECTION_PATTERNS:
        if pattern in lower:
            return f"通用拒绝回复 (匹配: '{pattern}')"

    marker_count = sum(1 for m in EXPECTED_MARKERS if m in text)
    if marker_count < REQUIRED_MARKERS:
        return f"格式不完整 (标记数: {marker_count}/{len(EXPECTED_MARKERS)}, 要求 ≥{REQUIRED_MARKERS})"

    return None


class _OpenAICompatibleProvider:
    """OpenAI 兼容 API 基类 (HTTP 直连)"""

    def __init__(self, model: str, api_key: str, base_url: str, timeout: int):
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout

    def invoke(self, messages: List[dict], max_tokens: int) -> str:
        resp = requests.post(
            f"{self.base_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": self.model,
                "messages": messages,
                "max_tokens": max_tokens,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"] or ""


class _DeepSeekProvider(_OpenAICompatibleProvider):
    def __init__(self, config: dict, timeout: int):
        super().__init__(
            model=config.get('model', 'deepseek-chat'),
            api_key=config.get('api_key', ''),
            base_url=config.get('base_url', 'https://api.deepseek.com'),
            timeout=timeout,
        )


class _MiniMaxProvider(_OpenAICompatibleProvider):
    def __init__(self, config: dict, timeout: int):
        super().__init__(
            model=config.get('model', 'minimax-text-2.7'),
            api_key=config.get('api_key', ''),
            base_url=config.get('base_url', 'https://api.minimax.chat'),
            timeout=timeout,
        )


_PROVIDERS = {
    'deepseek': _DeepSeekProvider,
    'minimax': _MiniMaxProvider,
}


class Summarizer:
    def __init__(self, config: dict):
        provider_name = config.get('provider', 'deepseek')
        provider_cls = _PROVIDERS.get(provider_name)
        if provider_cls is None:
            raise ValueError(
                f"未知的 LLM provider: {provider_name}，可用: {list(_PROVIDERS.keys())}"
            )

        provider_cfg = config.get(provider_name, {})
        self.max_retries = config.get('max_retries', 2)
        self.max_tokens = config.get('max_tokens', 500)
        self.max_workers = config.get('max_workers', 3)
        self.prompt_template = config.get('summary_prompt', self._default_prompt())
        self._format_spec = self._extract_format_spec(self.prompt_template)
        self._provider = provider_cls(provider_cfg, config.get('timeout', 30))

    @staticmethod
    def _extract_format_spec(template: str) -> str:
        """从 prompt 模板里提取'格式规范'子段（'请严格按以下格式输出...' 之后到结束）。
        找不到关键词就回放整个模板（保底）。"""
        markers = (
            '请严格按以下格式输出',
            '严格按以下格式输出',
            '请按以下格式输出',
            '按以下格式输出',
        )
        for marker in markers:
            idx = template.find(marker)
            if idx >= 0:
                return template[idx:].strip()
        return template.strip()

    def _default_prompt(self) -> str:
        return """请用中文为以下文章生成简洁摘要（3-5句话）：
标题：{title}
内容：{content}

要求：突出核心观点，帮助读者快速判断是否值得阅读原文。"""

    def summarize(self, article: Article) -> Optional[str]:
        if not _is_content_valid(article.content):
            logger.warning(f"  [跳过] 内容质量不足 ({article.title[:40]}...)")
            return None

        prompt = self.prompt_template.format(
            title=article.title,
            content=article.content
        )
        messages = [{"role": "user", "content": prompt}]
        title_short = article.title[:40]

        last_error = None
        for attempt in range(1 + self.max_retries):
            # 1) 调用 API；网络/HTTP 错误走指数退避重试，不带反思
            try:
                raw = self._provider.invoke(messages, self.max_tokens)
            except Exception as e:
                last_error = e
                if attempt < self.max_retries:
                    wait = 2 ** attempt
                    logger.warning(f"  [重试 {attempt + 1}/{self.max_retries}] ({title_short}...) 网络错误，等待 {wait}s: {e}")
                    time.sleep(wait)
                continue

            # 2) 剥离 <think>；如果被剥光说明模型只输出了思考
            cleaned = _strip_thinking(raw)
            if not cleaned:
                issue = "你的回答中只有 <think> 思考块，没有任何最终的格式化摘要内容。"
            else:
                issue = _is_summary_valid(cleaned)

            if issue is None:
                return cleaned

            # 3) 不合格 —— 把具体原因反馈给模型，下一轮自我修正
            last_error = ValueError(f"摘要质量不合格: {issue}")
            logger.warning(f"  [反思 {attempt + 1}/{self.max_retries}] ({title_short}...) {issue}")
            if attempt < self.max_retries:
                # 把模型的"可见输出"作为 assistant turn 回放（cleaned 优先，避免回灌 <think>）
                visible = cleaned if cleaned else raw[:800]
                messages.append({"role": "assistant", "content": visible})
                messages.append({"role": "user", "content": _build_reflection_prompt(issue, self._format_spec)})

        logger.error(f"[错误] LLM 摘要失败 ({title_short}...): {last_error}")
        return None

    def summarize_batch(
        self,
        articles: List[Article],
    ) -> List[Tuple[Article, Optional[str]]]:
        if not articles:
            return []

        results = {}
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {
                executor.submit(self.summarize, article): article
                for article in articles
            }
            for future in as_completed(futures):
                article = futures[future]
                try:
                    summary = future.result()
                except Exception as e:
                    logger.error(f"[错误] 并发摘要异常 ({article.title[:40]}...): {e}")
                    summary = None
                results[article.url_hash] = (article, summary)

        return [results[a.url_hash] for a in articles]