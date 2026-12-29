"""Ограничения веб-поиска. Живут в коде, а не в промпте: текст страницы может уговорить
модель нарушить инструкцию, но не может обойти проверку вызова инструмента."""
import logging
import os
import re
from urllib.parse import urlsplit

from sources import host_matches

logger = logging.getLogger("locus.guard")

TRUSTED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trusted_domains.txt")

# В режиме исследования агенту доступны только эти инструменты: ни shell, ни скиллов
RESEARCH_TOOLS = ["Read", "Write", "Edit", "WebSearch", "WebFetch"]

_RAW_DOC_RE = re.compile(r'^\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*\.md$')
# Сюда WebFetch сам складывает скачанные PDF и просит открыть их через Read
_FETCHED_PDF_RE = re.compile(r'[/\\]tool-results[/\\]webfetch-[\w-]+\.pdf$', re.IGNORECASE)
_UNSEARCHABLE_RE = re.compile(r"^API Error: 400 The following domains are not accessible to our user agent: \[([^\]]*)\]")

# Домены, которые поисковик отказался обслуживать (узнаём из его ошибки, живёт до рестарта)
_unsearchable = set()


def load_trusted_domains() -> list:
    with open(TRUSTED_FILE, "r", encoding="utf-8") as f:
        lines = [line.split("#", 1)[0] for line in f]
    lines += os.getenv("TRUSTED_DOMAINS_EXTRA", "").split(",")
    return list(dict.fromkeys(d.strip().lower() for d in lines if d.strip()))


def _split_strict(url: str):
    """Разбор URL с отказом на всём, что разные парсеры понимают по-разному."""
    if re.search(r'[\s\\\x00-\x1f]', url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            return None
        if parts.port not in (None, 80, 443):
            return None
    except ValueError:
        return None
    return parts


def _url_key(url: str):
    parts = _split_strict(url)
    if not parts:
        return None
    return parts.hostname.lower().removeprefix("www."), parts.path.rstrip("/"), parts.query


class ToolGuard:
    """Хуки Agent SDK, проверяющие каждый вызов инструмента.

    WebSearch в любом режиме идёт только по доверенным доменам. В режиме research
    дополнительно: WebFetch — доверенные домены и ссылки самого владельца; запись —
    только новый конспект в raw/ (own_doc — конспект этой же сессии, его править можно);
    любой другой инструмент запрещён.
    """

    def __init__(self, vault_path: str, research: bool, owner_urls=(), own_doc: str = None):
        self.vault = os.path.realpath(vault_path)
        self.research = research
        self.domains = load_trusted_domains()
        self.owner_urls = {k for k in map(_url_key, owner_urls) if k}
        self.own_docs = {self._abs(own_doc)} if own_doc else set()

    def _abs(self, path: str) -> str:
        return os.path.normcase(os.path.realpath(os.path.join(self.vault, path)))

    def _check_fetch(self, url: str):
        parts = _split_strict(url)
        if parts and (host_matches(parts.hostname, self.domains) or _url_key(url) in self.owner_urls):
            return None
        return "Домен не входит в список доверенных. Не пытайтесь обойти запрет, возьмите другой источник."

    def _check_write(self, path: str):
        target = self._abs(path)
        if target in self.own_docs:
            return None
        in_raw = os.path.dirname(target) == self._abs("raw")
        if in_raw and _RAW_DOC_RE.match(os.path.basename(target)) and not os.path.exists(target):
            self.own_docs.add(target)
            return None
        return "Можно создать только новый файл raw/YYYY-MM-DD-slug.md (существующие не перезаписывать)."

    def check(self, tool: str, args: dict):
        """Возвращает (причина отказа | None, изменённые аргументы | None)."""
        if tool == "WebSearch":
            allowed = [d for d in self.domains if d not in _unsearchable]
            if not allowed:
                return "Поиск недоступен: не осталось доверенных доменов.", None  # пустой список = без ограничений
            asked = args.get("allowed_domains") or []
            narrowed = [d for d in asked if host_matches(d, allowed)]
            new_args = {k: v for k, v in args.items() if k != "blocked_domains"}
            new_args["allowed_domains"] = narrowed or allowed
            return None, new_args
        if not self.research:
            return None, None
        if tool == "WebFetch":
            return self._check_fetch(args.get("url") or ""), None
        path = args.get("file_path") or ""
        if tool == "Write":
            return self._check_write(path), None
        if tool == "Edit":
            return (None if self._abs(path) in self.own_docs else "Править можно только конспект этой сессии."), None
        if tool == "Read":
            target = self._abs(path)
            ok = target in self.own_docs | {self._abs("AGENTS.md")} or _FETCHED_PDF_RE.search(target)
            return (None if ok else "Доступны только AGENTS.md, скачанные PDF и конспект этой сессии."), None
        return f"Инструмент {tool} недоступен в режиме исследования.", None

    async def pre_tool_use(self, data, tool_use_id, context) -> dict:
        tool = data.get("tool_name", "")
        try:
            reason, new_args = self.check(tool, data.get("tool_input") or {})
        except Exception:
            # Ошибка проверки = запрет: иначе вызов прошёл бы без неё
            logger.exception(f"Guard check failed for {tool}")
            reason, new_args = "Внутренняя ошибка проверки вызова.", None
        if reason:
            logger.warning(f"Blocked {tool}: {str(data.get('tool_input'))[:300]}")
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": reason}}
        if new_args is None and not self.research:
            return {}
        out = {"hookEventName": "PreToolUse", "permissionDecision": "allow"}
        if new_args is not None:
            out["updatedInput"] = new_args
        return {"hookSpecificOutput": out}

    async def post_tool_use(self, data, tool_use_id, context) -> dict:
        """Один недоступный домен роняет весь поиск — запоминаем его и просим повторить."""
        # Только служебная ошибка поиска, а не такая же фраза внутри чужой страницы
        response = data.get("tool_response")
        results = response.get("results") if isinstance(response, dict) else None
        if not results or response.get("searchCount") or not isinstance(results[0], str):
            return {}
        m = _UNSEARCHABLE_RE.search(results[0])
        bad = set(re.findall(r"[\w.-]+\.\w+", m.group(1))) & set(self.domains) if m else set()
        if not bad:
            return {}
        _unsearchable.update(bad)
        logger.warning(f"Search refused domains, excluded until restart: {sorted(bad)}")
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext":
                "Недоступные поиску домены исключены. Повторите тот же WebSearch без allowed_domains."}}
