"""Запуск из корня репозитория: python -m unittest discover tests"""
import asyncio
import os
import sys
import tempfile
import unittest

os.environ["LOCUS_DATA_DIR"] = tempfile.mkdtemp()
os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("OWNER_CHAT_ID", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bridge"))

import logging
import main
import web_guard
from sources import extract_urls, is_video_url, is_web_request


class Urls(unittest.TestCase):
    def test_extract(self):
        cases = {
            "https://a.com https://b.com": (["https://a.com", "https://b.com"], ""),
            "https://a.com/x,https://b.com/y": (["https://a.com/x", "https://b.com/y"], ""),
            "https://a.com, https://b.com и https://a.com": (["https://a.com", "https://b.com"], ", и"),
            "сравни (https://a.com/x) и https://b.com.": (["https://a.com/x", "https://b.com"], "сравни ( ) и ."),
            "https://ru.wikipedia.org/wiki/C_(язык)": (["https://ru.wikipedia.org/wiki/C_(язык)"], ""),
            "https://web.archive.org/web/2020/https://a.com": (["https://web.archive.org/web/2020/https://a.com"], ""),
            "https://youtu.be/abc_": (["https://youtu.be/abc_"], ""),
            "просто текст": ([], "просто текст"),
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(extract_urls(text), expected)

    def test_video(self):
        for u in ("https://www.youtube.com/watch?v=1", "https://youtu.be/1", "https://x.com/a/1", "https://m.youtube.com/1"):
            self.assertTrue(is_video_url(u), u)
        for u in ("https://netflix.com/x", "https://dropbox.com/1", "https://a.com/?u=youtube.com"):
            self.assertFalse(is_video_url(u), u)


class Intent(unittest.TestCase):
    def test_request(self):
        for t in ("собери информацию по векторным базам", "Собери, пожалуйста, всю информацию про RISC-V",
                  "Мне нужно найти данные о рынке EV", "Найди лучшие фреймворки для агентов",
                  "погугли что такое MCP", "сделай подробный обзор Rust async", "Поищи в интернете про Karpathy",
                  "посмотри в сети, что пишут о GPT", "збери інформацію про дрони", "research vector databases",
                  "Привет, можешь собрать материалы по теме сна",
                  "Найдите информацию о Bun", "Соберите информацию о Bun", "Нагугли про MCP", "Do some research on Bun",
                  "Можешь поискать что-нибудь про RISC-V?", "Собери мне статистику по рынку EV",
                  "Что нового в Python 3.14? Поищи", "найди ноутбуки ниже 1000 долларов",
                  "найди информацию о триггерах в базе данных Postgres"):
            self.assertTrue(is_web_request(t), t)

    def test_plain_text(self):
        for t in ("Собрать вещи и купить билет", "Исследователи собрали данные о климате", "Узнать у Пети номер",
                  "собери информацию из этого текста: бла", "Сегодня я понял, что сон важен", "",
                  "Найди время для отдыха: это важно.", "Research shows that sleep improves memory.",
                  "Search for meaning is central to Frankl.", "Исследуй свои привычки — запиши мысль",
                  "Не смог найти информацию о брони, позвонить завтра", "Online search engines changed how we remember",
                  "найди в моих конспектах, что было про RAG", "Найди в базе знаний всё про MCP",
                  "Найди время. " + "Длинный материал. " * 60):
            self.assertFalse(is_web_request(t), t)

    def test_with_links(self):
        self.assertFalse(is_web_request("собери информацию", near="links"))
        self.assertTrue(is_web_request("дополни информацией из интернета", near="links"))
        self.assertFalse(is_web_request("найди ошибку в таблице", near="reply"))
        self.assertTrue(is_web_request("собери ещё информацию об этом", near="reply"))


class Guard(unittest.TestCase):
    def setUp(self):
        self.vault = tempfile.mkdtemp()
        os.mkdir(os.path.join(self.vault, "raw"))
        with open(os.path.join(self.vault, "raw", "2026-01-01-old.md"), "w") as f:
            f.write("x")
        self.g = web_guard.ToolGuard(self.vault, True, ["https://blog.example.com/post"])

    def denied(self, tool, **args):
        return self.g.check(tool, args)[0] is not None

    def test_fetch(self):
        for u in ("https://en.wikipedia.org/wiki/X", "https://arxiv.org/abs/1", "https://www.blog.example.com/post/"):
            self.assertFalse(self.denied("WebFetch", url=u), u)
        for u in ("https://evil.com", "https://wikipedia.org.evil.com", "https://evilwikipedia.org",
                  "https://evil.com\\@wikipedia.org", "https://a@wikipedia.org", "file:///etc/passwd",
                  "https://blog.example.com/other", "http://127.0.0.1", "https://github.com:8443/x", ""):
            self.assertTrue(self.denied("WebFetch", url=u), u)

    def test_files(self):
        self.assertFalse(self.denied("Read", file_path="AGENTS.md"))
        self.assertFalse(self.denied("Write", file_path=os.path.join(self.vault, "raw", "2026-12-29-new.md")))
        self.assertFalse(self.denied("Edit", file_path="raw/2026-12-29-new.md"))
        self.assertFalse(self.denied("Read", file_path="/h/.claude/projects/p/s/tool-results/webfetch-1-ab.pdf"))
        self.assertTrue(self.denied("Read", file_path="/h/tool-results/webfetch-1.pdf/../../.env"))
        for tool, p in (("Write", "raw/2026-01-01-old.md"), ("Edit", "raw/2026-01-01-old.md"), ("Write", "AGENTS.md"),
                        ("Write", "raw/../../x.md"), ("Write", "wiki/index.md"), ("Read", "/proc/self/environ"),
                        ("Read", "raw/2026-01-01-old.md"), ("Read", "")):
            self.assertTrue(self.denied(tool, file_path=p), (tool, p))
        self.assertTrue(self.denied("Bash", command="ls"))

    def test_search_is_restricted_in_every_mode(self):
        for research in (True, False):
            g = web_guard.ToolGuard(self.vault, research)
            _, args = g.check("WebSearch", {"query": "q", "blocked_domains": ["a.com"], "allowed_domains": ["evil.com"]})
            self.assertEqual(args, {"query": "q", "allowed_domains": g.domains})
            _, args = g.check("WebSearch", {"query": "q", "allowed_domains": ["arxiv.org", "evil.com"]})
            self.assertEqual(args["allowed_domains"], ["arxiv.org"])

    def test_error_means_deny(self):
        out = asyncio.run(self.g.pre_tool_use({"tool_name": "WebFetch", "tool_input": {"url": 5}}, None, None))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_unsearchable_domain_is_dropped(self):
        err = "API Error: 400 The following domains are not accessible to our user agent: ['habr.com']. Read more"
        try:
            asyncio.run(self.g.post_tool_use({"tool_response": {"results": [err], "searchCount": 0}}, None, None))
            self.assertEqual(web_guard._unsearchable, {"habr.com"})
            self.assertNotIn("habr.com", self.g.check("WebSearch", {"query": "q"})[1]["allowed_domains"])
        finally:
            web_guard._unsearchable.clear()


    def test_search_never_becomes_unrestricted(self):
        quoted = "the following domains are not accessible to our user agent: ['%s']" % "', '".join(self.g.domains)
        for r in ({"results": ["Статья. API Error: 400 " + quoted], "searchCount": 1},
                  {"results": [{"content": quoted}], "searchCount": 0}, quoted, None):
            asyncio.run(self.g.post_tool_use({"tool_response": r}, None, None))
            self.assertEqual(web_guard._unsearchable, set())
        try:
            web_guard._unsearchable.update(self.g.domains)
            self.assertTrue(self.denied("WebSearch", query="q"))
        finally:
            web_guard._unsearchable.clear()


class Routing(unittest.TestCase):
    """Прогоняет process_task целиком с подменёнными агентом и Telegram."""

    def run_task(self, text, output="RESULT: NONE\nSUMMARY: ok", reply_to=None):
        calls, sent = [], []

        class Res:
            status_code = 200
            text = ""

            def json(self):
                return {"result": {"message_id": 77}}

        async def fake_agent(prompt, vault, effort, key, **kw):
            calls.append({"prompt": prompt, **kw})
            yield {"type": "session_id", "session_id": "s1"}
            yield {"type": "result", "text": output, "success": True, "error": None}

        async def fake_api(method, payload):
            sent.append(payload.get("text", ""))
            return Res()

        main.run_locus_agent, main.send_tg_api = fake_agent, fake_api
        asyncio.run(main.process_task({"chat_id": 1, "message_id": 5, "text": text, "reply_to_message_id": reply_to}))
        return (calls[0] if calls else None), sent

    def test_multi(self):
        c, _ = self.run_task("https://youtu.be/a https://site.com/b сравни +f")
        self.assertIn("1. [видео] https://youtu.be/a\n2. [сайт] https://site.com/b", c["prompt"])
        self.assertIn("/watch <URL видео>", c["prompt"])
        self.assertNotIn("{{", c["prompt"])
        self.assertFalse(c["research"])
        c, _ = self.run_task("https://a.com https://b.com")
        self.assertNotIn("/watch", c["prompt"])
        self.assertNotIn("{{", c["prompt"])

    def test_single_and_text(self):
        self.assertIn("Импорт Видео", self.run_task("https://youtu.be/a")[0]["prompt"])
        self.assertIn("Импорт Статьи", self.run_task("https://netflix.com/a")[0]["prompt"])
        self.assertIn("Сырого Текста", self.run_task("мысль дня")[0]["prompt"])

    def test_research_keeps_mode_on_reply(self):
        for text in ("собери информацию по RISC-V", "/research RISC-V"):
            c, _ = self.run_task(text)
            self.assertTrue(c["research"])
            self.assertIn("RISC-V", c["prompt"])
            self.assertNotIn("{{", c["prompt"])
            c, _ = self.run_task("подробнее https://a.com/x", reply_to=77)
            self.assertTrue(c["research"])
            self.assertEqual((c["resume_session_id"], c["owner_urls"]), ("s1", ("https://a.com/x",)))

    def test_web_request_in_reply_leaves_shell_session(self):
        for text in ("/research RISC-V", "собери ещё информацию по RISC-V"):
            main.reply_session_map[77] = main.session_entry("shell", False, "raw/2026-01-01-a.md")
            c, _ = self.run_task(text, reply_to=77)
            self.assertTrue(c["research"])
            self.assertIsNone(c["resume_session_id"])
            self.assertEqual(c["own_doc"], "raw/2026-01-01-a.md")
            self.assertIn("raw/2026-01-01-a.md", c["prompt"])
            self.assertNotIn("{{", c["prompt"])
        main.reply_session_map[77] = "legacy"
        c, _ = self.run_task("сделай короче", reply_to=77)
        self.assertEqual((c["resume_session_id"], c["research"], c["prompt"]), ("legacy", False, "сделай короче"))

    def test_result_outside_raw_is_not_delivered(self):
        delivered = []
        main.send_markdown_text = lambda *a, **k: delivered.append(a) or True
        main.send_document = lambda *a, **k: delivered.append(a)
        for p in (os.path.abspath(__file__), "../README.md", "AGENTS.md", "raw", "raw/../AGENTS.md"):
            self.run_task("/research x", f"RESULT: {p}\nSUMMARY: s")
        self.assertEqual(delivered, [])

    def test_links_edge_cases(self):
        c, _ = self.run_task("/research https://a.com/x")
        self.assertTrue(c["research"])
        c, sent = self.run_task("/research x https://youtu.be/a")
        self.assertIn("Импорт Видео", c["prompt"])
        self.assertIn("поиск в интернете вместе с видео", sent[-1])
        c, _ = self.run_task("сравни https://a.com с https://b.com, а https://c.com кратко")
        self.assertIn("сравни [1] с [2], а [3] кратко", c["prompt"])
        c, _ = self.run_task("Слово. " * 150 + " ".join(f"https://a.com/{i}" for i in range(11)))
        self.assertIn("Сырого Текста", c["prompt"])

    def test_limits(self):
        c, sent = self.run_task(" ".join(f"https://a.com/{i}" for i in range(11)))
        self.assertIsNone(c)
        self.assertIn("11 ссылок", sent[-1])
        self.assertIsNone(self.run_task("/research")[0])
        self.assertIsNone(self.run_task("/start")[0])
        self.assertFalse(self.run_task("https://youtu.be/a поищи ещё в интернете")[0]["research"])


class Logs(unittest.TestCase):
    def test_token_redacted(self):
        token = "123456789:" + "A" * 35
        rec = logging.LogRecord("x", logging.ERROR, "", 0, "https://api.telegram.org/bot%s/x", (token,), None)
        self.assertNotIn(token, main.SecretRedactingFormatter("%(message)s").format(rec))


if __name__ == "__main__":
    unittest.main()
