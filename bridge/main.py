import os
import sys
import re
import yaml
import httpx
import shutil
import asyncio
import logging
import subprocess
from datetime import datetime, date
from dotenv import load_dotenv

# Import our helper modules
from agent import run_locus_agent
from telegram_out import (
    send_document,
    send_markdown_text,
    strip_markdown,
    build_post_parts,
    escape_html,
    GALLERY_MAX
)
from archive import archive_post
from sources import MAX_REQUEST_LEN, MAX_SOURCES, extract_urls, is_video_url, is_web_request, number_urls

# Setup data dir and logging
_DATA_DIR = os.getenv("LOCUS_DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
os.makedirs(_DATA_DIR, exist_ok=True)
log_file = os.path.join(_DATA_DIR, "bridge.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding="utf-8")
    ]
)
logger = logging.getLogger("locus.main")


class SecretRedactingFormatter(logging.Formatter):
    """Вырезает токен бота из готовой строки лога, включая трейсбеки.

    Токен — часть URL Bot API, поэтому попадает в любой лог, где есть адрес запроса.
    """
    _TOKEN_RE = re.compile(r'\d{6,}:[A-Za-z0-9_-]{30,}')

    def format(self, record: logging.LogRecord) -> str:
        return self._TOKEN_RE.sub("<BOT_TOKEN>", super().format(record))


for _handler in logging.getLogger().handlers:
    _handler.setFormatter(SecretRedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
# httpx на INFO пишет полный URL каждого запроса (long polling — каждые 30 секунд)
logging.getLogger("httpx").setLevel(logging.WARNING)

# Load environment
env_path = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(env_path)

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_CHAT_ID = os.getenv("OWNER_CHAT_ID")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
CLAUDE_CODE_OAUTH_TOKEN = os.getenv("CLAUDE_CODE_OAUTH_TOKEN")
ARCHIVE_CHANNEL_ID = os.getenv("ARCHIVE_CHANNEL_ID")
TASK_TIMEOUT_SEC = int(os.getenv("TASK_TIMEOUT_MIN", "30")) * 60
# Фаза 2 (память/вики по Карпатому) временно отключена; вернуть — WIKI_ENABLED=1
WIKI_ENABLED = os.getenv("WIKI_ENABLED", "0").lower() in ("1", "true", "yes")

# ANTHROPIC_API_KEY перекрывает подписочную аутентификацию — убираем принудительно (EPIC 2.1)
if os.environ.pop("ANTHROPIC_API_KEY", None):
    logging.getLogger("locus.main").warning("ANTHROPIC_API_KEY удалён из окружения (перекрывал бы подписку)")

if not BOT_TOKEN or not OWNER_CHAT_ID:
    logger.critical("BOT_TOKEN and OWNER_CHAT_ID must be configured in bridge/.env")
    sys.exit(1)

try:
    OWNER_CHAT_ID = int(OWNER_CHAT_ID)
except ValueError:
    logger.critical("OWNER_CHAT_ID must be an integer")
    sys.exit(1)

# Paths
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAULT_DIR = os.path.join(BASE_DIR, "vault")
PROMPTS_DIR = os.path.join(BASE_DIR, "prompts")

# Global state
queue = asyncio.Queue()
active_task = None
tasks_processed_today = 0
last_processed_date = date.today()
# Reply map: bot_message_id -> session_id (persisted to disk)
SESSION_MAP_FILE = os.path.join(_DATA_DIR, "session_map.json")

import json as _json

def _load_session_map() -> dict:
    if os.path.exists(SESSION_MAP_FILE):
        try:
            with open(SESSION_MAP_FILE, "r", encoding="utf-8") as f:
                raw = _json.load(f)
            # Keys must be ints (message_id); JSON stores them as strings
            return {int(k): v for k, v in raw.items()}
        except Exception as e:
            logger.error(f"Error loading session_map: {e}")
    return {}

def _save_session_map():
    try:
        with open(SESSION_MAP_FILE, "w", encoding="utf-8") as f:
            _json.dump(reply_session_map, f, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Error saving session_map: {e}")

reply_session_map = _load_session_map()

def session_entry(session_id: str, research: bool, doc: str = None) -> dict:
    """Запись для reply_session_map. Сессия исследования помнит свой режим: в её контексте
    лежат чужие страницы, поэтому и продолжать её можно только с теми же ограничениями."""
    return {"id": session_id, "research": research, "doc": doc}

TYPE_EMOJI = {"video": "📹", "article": "📄", "multi": "🧩", "research": "🔎"}

def type_emoji_for(dtype: str) -> str:
    return TYPE_EMOJI.get(dtype, "✍️")

def get_token_info():
    """
    Returns setup-token release date information.
    """
    # Hardcoded or read from README
    token_issue_date = date(2026, 7, 13)
    days_left = 365 - (date.today() - token_issue_date).days
    return token_issue_date, days_left

def extract_tldr_from_file(file_path: str) -> str:
    if not os.path.exists(file_path):
        return "Архивный документ"
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        # Strip front-matter
        content_clean = re.sub(r'^---\s*\n.*?\n---\s*\n', '', content, flags=re.DOTALL)
        # Look for TL;DR section or paragraph
        lines = content_clean.strip().splitlines()
        tldr_lines = []
        in_tldr = False
        for line in lines:
            line_strip = line.strip()
            if not line_strip:
                if tldr_lines:
                    break
                continue
            if "TL;DR" in line_strip or "Резюме" in line_strip:
                in_tldr = True
                # If the line has more than just the title, extract it
                t_part = re.sub(r'^.*?TL;DR[:\s\-]*', '', line_strip, flags=re.IGNORECASE)
                if t_part:
                    tldr_lines.append(t_part)
                continue
            if in_tldr:
                # Stop if we hit the next header
                if line_strip.startswith("#"):
                    break
                tldr_lines.append(line_strip)
        if tldr_lines:
            return "\n".join(tldr_lines).strip()
        # Fallback to first few non-empty lines after front-matter
        fallback_lines = [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")][:3]
        return "\n".join(fallback_lines)
    except Exception as e:
        logger.error(f"Error extracting TL;DR: {e}")
    return "Архивный документ"

def extract_gallery_from_file(file_path: str) -> list:
    """
    Достаёт галерею кадров видео из front-matter конспекта (поле `gallery:`
    со списком {path, caption}, пишет /watch-скилл при +frames). Путь в
    front-matter — относительный (см. prompts/ingest_video.md), резолвим
    относительно _DATA_DIR (в проде LOCUS_DATA_DIR=/app/data). Несуществующие
    файлы отбрасываем молча (могли не докопироваться/уже почищены), список
    обрезаем до GALLERY_MAX.
    """
    meta = parse_yaml_front_matter(file_path)
    raw_items = meta.get("gallery")
    if not isinstance(raw_items, list):
        return []
    result = []
    for item in raw_items:
        if len(result) >= GALLERY_MAX:
            break
        if not isinstance(item, dict) or not item.get("path"):
            continue
        abs_path = os.path.join(_DATA_DIR, item["path"])
        if not os.path.exists(abs_path):
            logger.warning(f"Gallery: файл кадра не найден, пропускаю: {abs_path}")
            continue
        result.append({
            "id": f"shot{len(result) + 1}",
            "path": abs_path,
            "caption": item.get("caption") or "",
        })
    return result

def build_digest_from_file(file_path: str):
    """
    Готовит пост-выжимку для чата бота: суть сверху, разделы аккордеоном
    (<details>-плашки вместо оглавления). Длинные выжимки делятся на части
    «— Ч.N». Если в front-matter есть `gallery` (кадры видео, флаг +frames) —
    свайп-галерея встаёт первым блоком в первую часть.
    Возвращает (parts: list[str], gallery: list[dict]) — пустые списки при ошибке.
    """
    if not os.path.exists(file_path):
        return [], []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        gallery = extract_gallery_from_file(file_path)
        captions = [g["caption"] for g in gallery] if gallery else None
        return build_post_parts(content, gallery_captions=captions), gallery
    except Exception as e:
        logger.error(f"Error building digest from {file_path}: {e}")
        return [], []

def _cleanup_old_subdirs(root: str, max_age_days: float, label: str):
    """
    Общая логика: удаляет подкаталоги root старше max_age_days. Не падает,
    если root ещё не существует (соответствующий флаг ни разу не запускали).
    """
    if not os.path.isdir(root):
        return
    cutoff_sec = max_age_days * 86400
    now = datetime.now().timestamp()
    try:
        for name in os.listdir(root):
            sub_path = os.path.join(root, name)
            if not os.path.isdir(sub_path):
                continue
            try:
                if now - os.path.getmtime(sub_path) > cutoff_sec:
                    shutil.rmtree(sub_path, ignore_errors=True)
                    logger.info(f"{label} cleanup: удалён устаревший каталог {sub_path}")
            except Exception as e:
                logger.warning(f"{label} cleanup: ошибка на {sub_path}: {e}")
    except Exception as e:
        logger.warning(f"{label} cleanup: не удалось перечислить {root}: {e}")

def cleanup_old_media_dirs():
    """
    Чистит устаревшие рабочие каталоги в <DATA_DIR>/gallery и <DATA_DIR>/frames.

    gallery/<slug> (TTL 7 дней): кадры нужны только на момент отправки первой
    части поста — дальше галерея живёт в Telegram как file_id, а локальные
    JPEG на диске просто занимают место.

    frames/<slug> (TTL 1 день): сырые ~50 кадров + скачанное видео (десятки МБ)
    — это чисто временный рабочий мусор одной ingest-сессии. Агент должен сам
    удалять его после отбора кадров в галерею (см. prompts/ingest_video.md),
    но если сессия упала на середине (например ушла в фон и не вернулась),
    каталог остаётся навсегда — короткий TTL страхует от накопления мусора.
    """
    _cleanup_old_subdirs(os.path.join(_DATA_DIR, "gallery"), max_age_days=7, label="Gallery")
    _cleanup_old_subdirs(os.path.join(_DATA_DIR, "frames"), max_age_days=1, label="Frames")

async def handle_callback_query(cq: dict):
    cq_id = cq["id"]
    from_user = cq.get("from", {})
    user_id = from_user.get("id")
    
    if user_id != OWNER_CHAT_ID:
        logger.warning(f"Unauthorized callback query from {user_id}")
        await send_tg_api("answerCallbackQuery", {
            "callback_query_id": cq_id,
            "text": "Доступ запрещен!",
            "show_alert": True
        })
        return
        
    data = cq.get("data", "")
    logger.info(f"Received callback query {cq_id} with data: {data}")
    
    if data.startswith("get_file:"):
        slug = data[9:]
        # Find file in vault/raw/
        raw_dir = os.path.join(VAULT_DIR, "raw")
        matched_file = None
        if os.path.exists(raw_dir):
            for filename in os.listdir(raw_dir):
                if filename.endswith(".md") and slug in filename:
                    matched_file = filename
                    break
                
        if matched_file:
            # Answer callback query to stop loading state
            await send_tg_api("answerCallbackQuery", {
                "callback_query_id": cq_id,
                "text": "Отправка файла..."
            })
            # Send document
            doc_path = os.path.join(raw_dir, matched_file)
            send_document(OWNER_CHAT_ID, BOT_TOKEN, doc_path, caption=f"📄 {matched_file}")
        else:
            await send_tg_api("answerCallbackQuery", {
                "callback_query_id": cq_id,
                "text": "Файл не найден!",
                "show_alert": True
            })

async def handle_backfill_cmd(chat_id: int, status_msg_id: int):
    if not ARCHIVE_CHANNEL_ID:
        await edit_status_message(chat_id, status_msg_id, "❌ ARCHIVE_CHANNEL_ID не настроен в .env.")
        return

    raw_dir = os.path.join(VAULT_DIR, "raw")
    if not os.path.exists(raw_dir) or not os.listdir(raw_dir):
        await edit_status_message(chat_id, status_msg_id, "🗄️ Архив пуст, нечего переносить.")
        return

    from archive import load_archive_index, archive_post
    index = load_archive_index()
    
    files = [f for f in os.listdir(raw_dir) if f.endswith(".md")]
    to_post = [f for f in files if f not in index]
    
    if not to_post:
        await edit_status_message(chat_id, status_msg_id, "✅ Все файлы из архива уже загружены в канал.")
        return
        
    total = len(to_post)
    await edit_status_message(chat_id, status_msg_id, f"🔄 Начинаю backfill {total} файлов в канал...")
    
    posted_count = 0
    for idx, file in enumerate(to_post):
        rel_path = f"raw/{file}"

        logger.info(f"Backfilling {file} ({idx+1}/{total})...")
        success = False

        # Throttling and retry logic
        retries = 1
        while retries >= 0:
            success = archive_post(rel_path, BOT_TOKEN, ARCHIVE_CHANNEL_ID, VAULT_DIR)
            if success:
                posted_count += 1
                break
            else:
                logger.warning(f"Failed to post {file} during backfill. Retrying...")
                await asyncio.sleep(3)
                retries -= 1
                
        # Update progress in Telegram every 3 files or on completion
        if (idx + 1) % 3 == 0 or idx + 1 == total:
            await edit_status_message(chat_id, status_msg_id, f"🔄 Backfill в процессе: {idx+1}/{total} обработано, {posted_count} отправлено.")
            
        # Throttling delay between messages (Telegram channel limit is ~20 msg/min)
        await asyncio.sleep(3)
        
    await edit_status_message(chat_id, status_msg_id, f"✅ Backfill завершен! Обработано файлов: {total}, Успешно отправлено: {posted_count}.")

def read_prompt_template(filename: str) -> str:
    path = os.path.join(PROMPTS_DIR, filename)
    if not os.path.exists(path):
        logger.error(f"Prompt template not found: {path}")
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()

def build_multi_prompt(urls: list, frames: bool, instructions: str) -> str:
    """Промпт на несколько источников в одном конспекте. Шаги работы с видео берутся
    из ingest_video.md (между метками video-steps), чтобы не держать их в двух местах."""
    videos = [u for u in urls if is_video_url(u)]
    listing = "\n".join(f"{i}. [{'видео' if u in videos else 'сайт'}] {u}" for i, u in enumerate(urls, 1))
    video_steps = ""
    if videos:
        m = re.search(r'<!-- video-steps:start -->\n(.*?)<!-- video-steps:end -->',
                      read_prompt_template("ingest_video.md"), re.DOTALL)
        if not m:
            raise RuntimeError("В prompts/ingest_video.md нет меток video-steps")
        video_steps = read_prompt_template("multi_video_steps.md").replace(
            "{{VIDEO_STEPS}}", m.group(1).replace("{{URL}}", "<URL видео>"))
    return (read_prompt_template("ingest_multi.md")
            .replace("{{VIDEO_BLOCK}}", video_steps)
            .replace("{{FRAMES_ENABLED}}", "True" if frames else "False")
            .replace("{{FIRST_URL}}", urls[0])
            .replace("{{SOURCES}}", listing)
            .replace("{{INSTRUCTIONS}}", instructions or "none"))

def build_research_prompt(topic: str, urls: list, doc: str = None) -> str:
    return (read_prompt_template("research_web.md")
            .replace("{{TODAY}}", date.today().isoformat())
            .replace("{{OWNER_URLS}}", "\n".join(f"- {u}" for u in urls) or "нет")
            .replace("{{CONTEXT_DOC}}", f"`{doc}` — владелец отвечает на этот конспект, сначала прочитайте его. Если он "
                     "просит дополнить или исправить конспект, правьте этот файл через Edit и укажите его в RESULT; "
                     "иначе создайте новый." if doc else "нет")
            .replace("{{TOPIC}}", topic or "раскрыть тему материалов по ссылкам владельца"))

def parse_yaml_front_matter(file_path: str) -> dict:
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        match = re.match(r'^---\s*\n(.*?)\n---\s*\n', content, re.DOTALL)
        if match:
            return yaml.safe_load(match.group(1)) or {}
    except Exception as e:
        logger.error(f"Error parsing YAML front matter from {file_path}: {e}")
    return {}

def run_git_command(cwd, args):
    try:
        logger.info(f"Running git command in {cwd}: git {' '.join(args)}")
        res = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, check=True)
        return res.stdout
    except subprocess.CalledProcessError as e:
        logger.error(f"Git command failed: stderr={e.stderr!r} stdout={e.stdout!r}")
        raise

def commit_vault_changes(rel_path, prefix="Ingested"):
    """
    Adds and commits changes to the vault repository.
    Message matches the document title if available.
    """
    abs_path = os.path.join(VAULT_DIR, rel_path)
    title = "Updated base"

    if os.path.exists(abs_path) and rel_path.startswith("raw/"):
        meta = parse_yaml_front_matter(abs_path)
        title = meta.get("title", f"Ingested {os.path.basename(rel_path)}")

    try:
        run_git_command(VAULT_DIR, ["add", "."])
        run_git_command(VAULT_DIR, ["commit", "-m", f"{prefix}: {title}"])
        logger.info(f"Committed changes for {rel_path} in vault")
    except subprocess.CalledProcessError as e:
        if "nothing to commit" in (e.stdout or ""):
            logger.info(f"Vault: nothing to commit ({prefix}: {title})")
        else:
            logger.error(f"Failed to commit changes in vault: {e}")
    except Exception as e:
        logger.error(f"Failed to commit changes in vault: {e}")

async def send_tg_api(method: str, payload: dict) -> httpx.Response:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    async with httpx.AsyncClient() as client:
        return await client.post(url, json=payload, timeout=20)

async def edit_status_message(chat_id: int, message_id: int, text: str):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text
    }
    await send_tg_api("editMessageText", payload)

# Все флаги сообщения и их короткие алиасы в одном месте, чтобы не рассинхронивать
# is_deep/frames_enabled и текстовую справку пользователю.
# Порядок внутри regex важен: длинные варианты (+deep, +frames) идут раньше коротких
# (+d, +f), иначе при альтернации "+f" мог бы откусить префикс от "+frames" раньше,
# чем движок дойдёт до полного слова.
FLAG_ALIASES = {
    "deep": ("deep", "d"),
    "frames": ("frames", "f"),
}
_FLAG_PATTERN = re.compile(
    r'(?<!\S)\+(' + "|".join(
        alias for aliases in FLAG_ALIASES.values() for alias in sorted(aliases, key=len, reverse=True)
    ) + r')(?!\S)',
    re.IGNORECASE,
)
_ALIAS_TO_FLAG = {alias: flag for flag, aliases in FLAG_ALIASES.items() for alias in aliases}


def parse_flags(text: str) -> tuple[set, str]:
    """Разбирает флаги вида +deep/+d, +frames/+f из текста сообщения.

    Флаг распознаётся только как отдельный токен (границы — пробел или начало/конец
    строки), поэтому "+deep" внутри URL или слова не сработает. Регистронезависимо
    (+D, +Frames тоже считаются). Возвращает (набор_канонических_флагов, текст_без_флагов),
    вырезая распознанные флаги из текста один раз — дальше по коду повторных
    .replace(...) для флагов быть не должно.
    """
    found = set()

    def _consume(m: "re.Match") -> str:
        found.add(_ALIAS_TO_FLAG[m.group(1).lower()])
        return ""

    text_clean = _FLAG_PATTERN.sub(_consume, text)
    # Схлопываем пробелы, оставшиеся после вырезания флагов
    text_clean = re.sub(r'\s+', ' ', text_clean).strip()
    return found, text_clean

async def process_task(task: dict):
    global tasks_processed_today, last_processed_date
    
    # Update date counter if needed
    if date.today() != last_processed_date:
        tasks_processed_today = 0
        last_processed_date = date.today()

    chat_id = task["chat_id"]
    text = task["text"].strip()
    reply_to_id = task.get("reply_to_message_id")
    
    # Send initial status
    res = await send_tg_api("sendMessage", {
        "chat_id": chat_id,
        "text": "⏳ Инициализация агента...",
        "reply_to_message_id": task["message_id"]
    })
    if res.status_code != 200:
        logger.error(f"Failed to send initial status: {res.text}")
        return
        
    status_msg_id = res.json()["result"]["message_id"]

    # Determine command/type
    is_command = text.startswith("/")
    cmd_name = text.split()[0].lower() if is_command else ""
    
    # Extract flags — единая точка разбора: и +deep/+d, и +frames/+f вырезаются
    # здесь разом, чтобы дальше по коду (в т.ч. в ветке видео) не было повторного
    # .replace(...) и риска рассинхронить длинную/короткую форму флага.
    flags, text_clean = parse_flags(text)
    is_deep = "deep" in flags
    frames_flag_set = "frames" in flags

    effort = "high" if is_deep else "medium"
    
    # Handle Dialog resume
    resume_id = None
    research = False        # поиск в интернете: урезанные инструменты, доверенные домены
    own_doc = None
    web_reply = False
    timeout_sec = TASK_TIMEOUT_SEC
    max_turns = 80
    notes = []              # что владелец должен узнать вместе с результатом
    urls, instructions = extract_urls(text_clean)
    if reply_to_id and reply_to_id in reply_session_map:
        entry = reply_session_map[reply_to_id]
        if isinstance(entry, dict):
            resume_id, research, own_doc = entry["id"], entry["research"], entry.get("doc")
        else:
            resume_id = entry  # записи до появления режимов — просто id сессии
        if not research and (cmd_name == "/research" or is_web_request(instructions, near="reply")):
            # Искать в интернете — только в отдельной сессии без shell. Связь с конспектом,
            # на который отвечают, сохраняется: новая сессия может его прочитать и дополнить.
            resume_id = None
            web_reply = True
        logger.info(f"Resuming session {resume_id} for message reply {reply_to_id}")

    prompt = ""
    is_ask_only = False
    is_lint = False
    
    if resume_id:
        # Standard follow-up
        prompt = re.sub(r'^/research\b\s*', '', text_clean, flags=re.IGNORECASE) or text_clean
    elif cmd_name == "/ask":
        is_ask_only = True
        question = text_clean[5:].strip()
        if not question:
            await edit_status_message(chat_id, status_msg_id, "❌ Пожалуйста, введите вопрос после /ask.")
            return
        template = read_prompt_template("ask_wiki.md")
        prompt = template.replace("{{QUESTION}}", question)
    elif cmd_name == "/lint":
        is_ask_only = True
        is_lint = True
        prompt = "Выполните ручную гигиену вики по AGENTS.md. Найдите дубликаты, битые ссылки, устаревшую информацию. Исправьте найденные проблемы и выведите отчёт."
    elif cmd_name == "/digest":
        # No agent needed! Reading log.md directly.
        log_path = os.path.join(VAULT_DIR, "wiki/log.md")
        if os.path.exists(log_path):
            with open(log_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            digest = escape_html("".join(lines[-25:]))[:3800]
            await send_tg_api("editMessageText", {
                "chat_id": chat_id,
                "message_id": status_msg_id,
                "text": f"<b>Сводка изменений (wiki/log.md):</b>\n\n{digest}",
                "parse_mode": "HTML"
            })
        else:
            await edit_status_message(chat_id, status_msg_id, "❌ Файл wiki/log.md не найден.")
        return
    elif cmd_name == "/stats":
        token_date, days_left = get_token_info()
        stats_text = (
            f"📊 <b>Статистика LOCUS:</b>\n\n"
            f"• Обработано задач сегодня: {tasks_processed_today}\n"
            f"• Задач в очереди: {queue.qsize()}\n"
            f"• Дата выпуска токена: {token_date.strftime('%Y-%m-%d')}\n"
            f"• Дней до обновления токена: {days_left}\n"
        )
        if days_left <= 30:
            stats_text += f"\n⚠️ <b>ВНИМАНИЕ: Срок действия токена истекает через {days_left} дн.! Обновите его через 'claude setup-token'.</b>"
            
        await send_tg_api("editMessageText", {
            "chat_id": chat_id,
            "message_id": status_msg_id,
            "text": stats_text,
            "parse_mode": "HTML"
        })
        return
    elif cmd_name == "/archive":
        # Get count N
        parts = text_clean.split()
        n_val = 10
        if len(parts) > 1:
            try:
                n_val = int(parts[1])
                n_val = max(1, min(n_val, 50))
            except ValueError:
                pass
        
        raw_dir = os.path.join(VAULT_DIR, "raw")
        if not os.path.exists(raw_dir) or not os.listdir(raw_dir):
            await edit_status_message(chat_id, status_msg_id, "🗄️ Архив пуст.")
            return

        # List files in raw sorted by name descending (latest date first)
        files = [f for f in os.listdir(raw_dir) if f.endswith(".md")]
        files.sort(reverse=True)
        latest_files = files[:n_val]

        keyboard = []
        text_lines = ["🗄️ <b>Последние документы в архиве:</b>\n"]
        for idx, file in enumerate(latest_files):
            meta = parse_yaml_front_matter(os.path.join(raw_dir, file))
            title = meta.get("title", file)
            dtype = meta.get("type", "text")
            date_str = meta.get("date_ingested", file[:10])
            
            type_emoji = type_emoji_for(dtype)
            text_lines.append(f"{idx+1}. {type_emoji} <code>{date_str}</code> · {title}")
            
            slug = file.replace(".md", "")
            keyboard.append([{"text": f"⬇️ Скачать файл {idx+1}", "callback_data": f"get_file:{slug}"[:64]}])

        await send_tg_api("editMessageText", {
            "chat_id": chat_id,
            "message_id": status_msg_id,
            "text": "\n".join(text_lines),
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": keyboard}
        })
        return

    elif cmd_name == "/find":
        query_words = text_clean[5:].strip()
        if not query_words:
            await edit_status_message(chat_id, status_msg_id, "❌ Пожалуйста, введите поисковый запрос после /find.")
            return
            
        raw_dir = os.path.join(VAULT_DIR, "raw")
        if not os.path.exists(raw_dir):
            await edit_status_message(chat_id, status_msg_id, "🗄️ Архив пуст.")
            return

        matched = []
        # Search in all md files
        for file in os.listdir(raw_dir):
            if not file.endswith(".md"):
                continue
            abs_file = os.path.join(raw_dir, file)
            with open(abs_file, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
                
            if re.search(re.escape(query_words), content, re.IGNORECASE):
                # find first line with match for snippet
                snippet = ""
                for line in content.splitlines():
                    if re.search(re.escape(query_words), line, re.IGNORECASE):
                        # extract snippet and escape html
                        snippet = line.strip()
                        # strip front matter lines if matched
                        if not snippet.startswith(("-", "url:", "type:", "title:", "author:", "date_ingested:", "tags:")):
                            snippet = escape_html(snippet)
                            if len(snippet) > 80:
                                snippet = snippet[:80] + "..."
                            break
                
                meta = parse_yaml_front_matter(abs_file)
                title = meta.get("title", file)
                dtype = meta.get("type", "text")
                matched.append({
                    "file": file,
                    "title": title,
                    "type": dtype,
                    "snippet": snippet
                })
                if len(matched) >= 10:
                    break

        if not matched:
            await edit_status_message(chat_id, status_msg_id, f"❌ Совпадений по запросу '{query_words}' не найдено.")
            return

        keyboard = []
        text_lines = [f"🔍 <b>Результаты поиска по запросу '{query_words}':</b>\n"]
        for idx, item in enumerate(matched):
            type_emoji = type_emoji_for(item["type"])
            snippet_str = f"\n   <i>\"{item['snippet']}\"</i>" if item["snippet"] else ""
            text_lines.append(f"{idx+1}. {type_emoji} <b>{item['title']}</b>{snippet_str}")
            
            slug = item["file"].replace(".md", "")
            keyboard.append([{"text": f"⬇️ Скачать файл {idx+1}", "callback_data": f"get_file:{slug}"[:64]}])

        await send_tg_api("editMessageText", {
            "chat_id": chat_id,
            "message_id": status_msg_id,
            "text": "\n".join(text_lines),
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": keyboard}
        })
        return

    elif cmd_name == "/get":
        slug = text_clean[4:].strip()
        if not slug:
            await edit_status_message(chat_id, status_msg_id, "❌ Пожалуйста, введите имя или часть имени файла после /get.")
            return
            
        raw_dir = os.path.join(VAULT_DIR, "raw")
        if not os.path.exists(raw_dir):
            await edit_status_message(chat_id, status_msg_id, "🗄️ Архив пуст.")
            return

        matches = [f for f in os.listdir(raw_dir) if f.endswith(".md") and slug.lower() in f.lower()]
        
        if not matches:
            await edit_status_message(chat_id, status_msg_id, f"❌ Файл по запросу '{slug}' не найден.")
            return
            
        if len(matches) == 1:
            file_path = os.path.join(raw_dir, matches[0])
            # Delete status message
            await send_tg_api("deleteMessage", {"chat_id": chat_id, "message_id": status_msg_id})
            send_document(chat_id, BOT_TOKEN, file_path, caption=f"📄 {matches[0]}")
            return
            
        # Multiple matches
        keyboard = []
        text_lines = [f"❓ Найдено несколько совпадений для '{slug}':\n"]
        for idx, file in enumerate(matches[:10]):
            meta = parse_yaml_front_matter(os.path.join(raw_dir, file))
            title = meta.get("title", file)
            text_lines.append(f"{idx+1}. <code>{file}</code> · {title}")
            
            file_slug = file.replace(".md", "")
            keyboard.append([{"text": f"📄 Скачать {idx+1}", "callback_data": f"get_file:{file_slug}"[:64]}])

        await send_tg_api("editMessageText", {
            "chat_id": chat_id,
            "message_id": status_msg_id,
            "text": "\n".join(text_lines),
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": keyboard}
        })
        return

    elif cmd_name == "/backfill":
        await handle_backfill_cmd(chat_id, status_msg_id)
        return

    elif is_command and cmd_name != "/research":
        # Неизвестная команда (/start, /help, опечатки) — НЕ запускать агента
        help_text = (
            "🤖 <b>LOCUS</b> — агент «ссылка → знание».\n\n"
            "Пришли <b>ссылку</b> (статья/видео) или <b>текст</b> — получишь конспект, "
            "база знаний обновится автоматически.\n"
            f"Несколько ссылок в одном сообщении (до {MAX_SOURCES}) — один общий конспект.\n"
            "«Собери информацию по …» — поиск в интернете по доверенным сайтам.\n"
            "Флаги: <code>+deep</code> / <code>+d</code> (глубокий анализ), "
            "<code>+frames</code> / <code>+f</code> (кадры видео, свайп-галерея).\n\n"
            "<b>Команды:</b>\n"
            "/research &lt;тема&gt; — собрать информацию в интернете\n"
            "/ask &lt;вопрос&gt; — вопрос к базе знаний\n"
            "/digest — последние изменения вики\n"
            "/archive [N] — последние документы\n"
            "/find &lt;слова&gt; — поиск по конспектам\n"
            "/get &lt;имя&gt; — документ файлом\n"
            "/backfill — догрузить архивный канал\n"
            "/lint — гигиена вики\n"
            "/stats — статистика"
        )
        await send_tg_api("editMessageText", {
            "chat_id": chat_id, "message_id": status_msg_id,
            "text": help_text, "parse_mode": "HTML"
        })
        return

    else:
        # Ingest flow (Article / Video / Text)
        cleanup_old_media_dirs()
        if cmd_name == "/research":
            instructions = re.sub(r'^/research\b\s*', '', instructions, flags=re.IGNORECASE)
            if not instructions and not urls:
                await edit_status_message(chat_id, status_msg_id, "❌ Напишите тему после /research.")
                return
            wants_web = True
        else:
            wants_web = web_reply or is_web_request(instructions, near="links" if urls else None)

        if len(urls) > MAX_SOURCES and len(instructions) > MAX_REQUEST_LEN and not wants_web:
            urls = []  # длинный текст с россыпью ссылок — материал сам по себе
        if len(urls) > MAX_SOURCES:
            await edit_status_message(chat_id, status_msg_id,
                                      f"❌ В сообщении {len(urls)} ссылок, а за один раз можно до {MAX_SOURCES}. "
                                      "Разбейте их на несколько сообщений.")
            return

        has_video = any(is_video_url(u) for u in urls)
        if wants_web and has_video:
            # Видео требует shell (yt-dlp), а поиск в интернете идёт строго без него
            wants_web = False
            notes.append("ℹ️ Обработаны только ссылки: поиск в интернете вместе с видео не запускается. "
                         "Пришлите тему отдельным сообщением.")

        if wants_web:
            research = True
            prompt = build_research_prompt(instructions, urls, own_doc)
        elif len(urls) > 1:
            prompt = build_multi_prompt(urls, frames_flag_set, number_urls(text_clean, urls) if instructions else "")
            extra = len(urls) - 1
            timeout_sec = min(TASK_TIMEOUT_SEC + extra * 600, max(TASK_TIMEOUT_SEC, 5400))
            max_turns += extra * 20
        elif urls:
            if has_video:
                template = read_prompt_template("ingest_video.md")
                template = template.replace("{{FRAMES_ENABLED}}", "True" if frames_flag_set else "False")
            else:
                template = read_prompt_template("ingest_article.md")
            prompt = template.replace("{{URL}}", urls[0]).replace("{{INSTRUCTIONS}}", instructions or "none")
        else:
            # Raw text
            template = read_prompt_template("ingest_text.md")
            prompt = template.replace("{{TEXT}}", text_clean).replace("{{INSTRUCTIONS}}", "none")

    # Run the Agent
    captured_session_id = None
    full_output = ""
    status_emoji_map = {
        "started": "⏳ Инициализация...",
        "reading": "🔎 Ищу и читаю доверенные источники..." if research
                   else "📖 Читаю источники..." if len(urls) > 1 and not resume_id
                   else "📖 Читаю источник...",
        "conspecting": "✍️ Конспектирую...",
        "updating_wiki": "🗂️ Обновляю базу знаний...",
        "finished": "✅ Почти готово..."
    }

    try:
        # Run agent calling helper with retry for network errors
        retries = 1
        success = False
        result_event = None

        while retries >= 0:
            try:
                async with asyncio.timeout(timeout_sec):
                    async for event in run_locus_agent(prompt, VAULT_DIR, effort, GROQ_API_KEY,
                                                       resume_session_id=resume_id, research=research,
                                                       owner_urls=tuple(urls), own_doc=own_doc,
                                                       max_turns=max_turns):
                        if event["type"] == "status":
                            status_text = status_emoji_map.get(event["status"], "⏳ Обработка...")
                            await edit_status_message(chat_id, status_msg_id, status_text)
                        elif event["type"] == "session_id":
                            captured_session_id = event["session_id"]
                        elif event["type"] == "result":
                            result_event = event
                            full_output = event["text"]
            except TimeoutError:
                result_event = {"success": False, "error": f"Задача превысила таймаут {timeout_sec // 60} мин и была прервана.", "text": full_output}
                    
            if result_event and result_event["success"]:
                success = True
                break
            else:
                # Check for rate limit or network error
                err_text = result_event["error"] if result_event else "Unknown error"
                if "rate limit" in err_text.lower() or "429" in err_text:
                    await edit_status_message(chat_id, status_msg_id, "⚠️ Достигнуты лимиты подписки Pro. Ожидание сброса лимитов (60 секунд)...")
                    await asyncio.sleep(60)
                    retries -= 1
                    await edit_status_message(chat_id, status_msg_id, "⏳ Повторный запуск...")
                else:
                    break # Don't retry non-ratelimit errors

        if not success:
            err_text = result_event["error"] if result_event else "Unknown error"
            await edit_status_message(chat_id, status_msg_id, f"❌ Ошибка выполнения агента:\n\n{err_text}")
            return

        # Parse markers from final text.
        # ВАЖНО: терпимы к оформлению — агент может обернуть маркер в **жирный**,
        # `код`, цитату или сдвинуть пробелами.
        marker_res = r'^[\s>*_`#-]*RESULT[\s*_`]*:[\s*_`]*(\S+)'
        marker_sum = r'^[\s>*_`#-]*SUMMARY[\s*_`]*:\s*(.+)$'
        res_matches = [m.strip('`*_') for m in re.findall(marker_res, full_output, re.MULTILINE)]
        sum_matches = [m.strip('`*_ ') for m in re.findall(marker_sum, full_output, re.MULTILINE)]

        result_val = res_matches[-1] if res_matches else "NONE"
        summary_val = sum_matches[-1] if sum_matches else full_output[:300] + "..."

        # Источники, которые не удалось прочитать (несколько ссылок в одном сообщении)
        marker_failed = r'^[\s>*_`#-]*FAILED[\s*_`]*:\s*(.+)$'
        failed = [m.strip('`*_ ') for m in re.findall(marker_failed, full_output, re.MULTILINE)]
        failed = list(dict.fromkeys(failed))
        if failed:
            notes.append("⚠️ Не удалось обработать:\n" + "\n".join(f"• {f[:300]}" for f in failed))

        if not res_matches:
            # Диагностика: маркер не найден — сохраняем хвост ответа агента в лог
            logger.warning(f"RESULT marker not found. Agent output tail: {full_output[-600:]!r}")

        # Нормализация пути: агент может добавить префикс ./ или vault/
        if result_val != "NONE":
            result_val = re.sub(r'^(\./)+|^vault/', '', result_val)
            # Доставляем только конспекты: путь пишет модель, и он может указать куда угодно
            result_abs = os.path.realpath(os.path.join(VAULT_DIR, result_val))
            is_digest = (result_abs.endswith(".md")
                         and os.path.dirname(result_abs) == os.path.realpath(os.path.join(VAULT_DIR, "raw")))
            if not os.path.exists(result_abs) or not (is_ask_only or is_digest):
                logger.warning(f"RESULT file does not exist: {result_val}")
                result_val = "NONE"

        if result_val == "NONE":
            # Sitemap confirmation or error
            await send_tg_api("editMessageText", {
                "chat_id": chat_id,
                "message_id": status_msg_id,
                "text": f"ℹ️ <b>Уведомление агента:</b>\n\n{escape_html(summary_val)}"
                        + "".join(f"\n\n{escape_html(n)}" for n in notes),
                "parse_mode": "HTML"
            })
            # If sitemap confirmation, save to map
            if captured_session_id:
                reply_session_map[status_msg_id] = session_entry(captured_session_id, research, own_doc)
                _save_session_map()
                logger.info(f"Saved session ID {captured_session_id} for bot message {status_msg_id}")
            return

        # Success! Deliver files & rich messages
        await edit_status_message(chat_id, status_msg_id, "📤 Доставка результатов...")
        
        # Determine files to send
        if is_ask_only:
            # Текст ответа rich-сообщением (длинный — несколькими); фолбэка нет
            if not send_markdown_text(chat_id, BOT_TOKEN, full_output):
                await edit_status_message(chat_id, status_msg_id,
                                          "❌ Не удалось отправить ответ rich-сообщением (см. логи).")
                return
            # /lint modifies wiki files — commit them
            if is_lint:
                commit_vault_changes("wiki/")
            # Delete status message
            await send_tg_api("deleteMessage", {"chat_id": chat_id, "message_id": status_msg_id})
        else:
            # Full ingest delivery (фаза 1 завершена: конспект создан)
            doc_abs_path = os.path.join(VAULT_DIR, result_val)

            # 1. Выжимка текстом прямо в чат (без файла), длинная — частями «Ч.N».
            #    message_id частей собираем: реплай на любую часть продолжит сессию.
            #    Если есть галерея кадров (+frames) — она едет ТОЛЬКО с первой частью,
            #    file_id отправленных фото копим в gallery_file_ids, чтобы архивный
            #    канал ниже не перезаливал те же картинки повторно.
            digest_parts, gallery = build_digest_from_file(doc_abs_path)
            digest_msg_ids = []
            gallery_file_ids = []
            if digest_parts:
                for idx, part in enumerate(digest_parts):
                    if idx == 0 and gallery:
                        send_markdown_text(chat_id, BOT_TOKEN, part, sent_ids=digest_msg_ids,
                                          gallery=gallery, out_file_ids=gallery_file_ids)
                    else:
                        send_markdown_text(chat_id, BOT_TOKEN, part, sent_ids=digest_msg_ids)
            else:
                # Фолбэк: если выжимку не удалось подготовить — отправляем файл
                send_document(chat_id, BOT_TOKEN, doc_abs_path, caption=f"📄 {os.path.basename(result_val)}")

            # 2. Архивный канал: rich-пост с выжимкой и хэштегами (файлы .md
            #    боты Telegram отдают с кривым MIME — читать их в TG нельзя).
            #    Кадры галереи уже загружены выше — передаём file_id, чтобы не грузить их второй раз.
            if ARCHIVE_CHANNEL_ID:
                try:
                    archive_post(result_val, BOT_TOKEN, ARCHIVE_CHANNEL_ID, VAULT_DIR,
                                gallery_file_ids=gallery_file_ids or None)
                except Exception as ae:
                    logger.error(f"Error posting to archive channel: {ae}")

            # 3. Git commit конспекта
            commit_vault_changes(result_val)
            tasks_processed_today += 1

            # 4. Фаза 2: обновление вики (память) — ПОСЛЕ доставки, чтобы не заставлять ждать
            wiki_ok = False
            if WIKI_ENABLED and captured_session_id:
                await edit_status_message(chat_id, status_msg_id,
                                          "🧠 Конспект доставлен. Обновляю базу знаний (память)...")
                wiki_prompt = read_prompt_template("update_wiki.md").replace("{{DOC_PATH}}", result_val)
                try:
                    async with asyncio.timeout(TASK_TIMEOUT_SEC):
                        async for event in run_locus_agent(wiki_prompt, VAULT_DIR, effort, GROQ_API_KEY,
                                                           resume_session_id=None if research else captured_session_id):
                            # Исследование: вики обновляет чистая сессия по готовому конспекту —
                            # чужие страницы из контекста не должны попасть к агенту с shell
                            if event["type"] == "session_id" and not research:
                                captured_session_id = event["session_id"]
                            elif event["type"] == "result":
                                wiki_ok = event["success"]
                                if not wiki_ok:
                                    logger.error(f"Wiki update phase failed: {event.get('error')}")
                except TimeoutError:
                    logger.error("Wiki update phase timed out")
                except Exception as we:
                    logger.exception(f"Wiki update phase error: {we}")
                if wiki_ok:
                    commit_vault_changes(result_val, prefix="Wiki update")

            # 5. Привязать сессию к статус-сообщению и всем частям выжимки —
            #    реплай на любое из них продолжит диалог с агентом
            if captured_session_id:
                entry = session_entry(captured_session_id, research, result_val)
                for mid in [status_msg_id, *digest_msg_ids]:
                    reply_session_map[mid] = entry
                _save_session_map()
                if not WIKI_ENABLED:
                    wiki_note = "память отключена"
                elif wiki_ok:
                    wiki_note = "память обновлена"
                else:
                    wiki_note = "⚠️ память НЕ обновлена (см. логи)"
                await edit_status_message(chat_id, status_msg_id,
                                          f"✅ Готово: конспект доставлен, {wiki_note}. "
                                          "Ответь реплаем на это сообщение, чтобы продолжить сессию."
                                          + "".join(f"\n\n{n}" for n in notes))
            else:
                # Delete status message
                await send_tg_api("deleteMessage", {"chat_id": chat_id, "message_id": status_msg_id})

    except Exception as e:
        logger.exception("Error during task execution")
        await edit_status_message(chat_id, status_msg_id, f"❌ Произошла системная ошибка при обработке: {e}")

async def polling_loop():
    offset = 0
    logger.info("Starting Telegram long polling loop...")
    
    while True:
        try:
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
            params = {"offset": offset, "timeout": 30}
            
            async with httpx.AsyncClient() as client:
                res = await client.get(url, params=params, timeout=35)
                
            if res.status_code != 200:
                logger.error(f"getUpdates status {res.status_code}: {res.text}")
                await asyncio.sleep(5)
                continue
                
            updates = res.json().get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                
                callback_query = update.get("callback_query")
                if callback_query:
                    try:
                        await handle_callback_query(callback_query)
                    except Exception as cq_err:
                        logger.error(f"Error handling callback query: {cq_err}")
                    continue
                    
                message = update.get("message")
                if not message:
                    continue
                    
                from_user = message.get("from", {})
                user_id = from_user.get("id")
                
                # Check owner limit
                if user_id != OWNER_CHAT_ID:
                    logger.warning(f"Ignored message from unauthorized user {user_id} (@{from_user.get('username')})")
                    continue
                    
                # Диагностика: метаданные присланных/пересланных документов
                if message.get("document"):
                    logger.info(f"Incoming document metadata: {message['document']}")

                text = message.get("text")
                if not text:
                    continue
                    
                message_id = message["message_id"]
                reply_to = message.get("reply_to_message")
                reply_to_msg_id = reply_to["message_id"] if reply_to else None
                
                # Add to queue
                task = {
                    "chat_id": OWNER_CHAT_ID,
                    "message_id": message_id,
                    "text": text,
                    "reply_to_message_id": reply_to_msg_id
                }
                
                queue_size = queue.qsize()
                if queue_size > 0 or active_task is not None:
                    # Notify about queue position
                    await send_tg_api("sendMessage", {
                        "chat_id": OWNER_CHAT_ID,
                        "text": f"⏳ Принято! Ваша задача добавлена в очередь (позиция {queue_size + 1}).",
                        "reply_to_message_id": message_id
                    })
                    
                await queue.put(task)
                logger.info(f"Queued task {message_id}, queue size = {queue.qsize()}")
                
        except httpx.RequestError as e:
            logger.error(f"Network error in getUpdates: {e}")
            await asyncio.sleep(5)
        except Exception as e:
            logger.exception("Unexpected error in polling loop")
            await asyncio.sleep(5)

async def queue_worker():
    global active_task
    logger.info("Starting Queue Worker task...")
    
    while True:
        task = await queue.get()
        active_task = task
        logger.info(f"Processing task from queue: message {task['message_id']}")
        try:
            await process_task(task)
        except Exception as e:
            logger.exception(f"Error processing task {task['message_id']}")
        finally:
            active_task = None
            queue.task_done()

async def register_commands():
    commands = [
        {"command": "research", "description": "Собрать информацию в интернете (ИИ)"},
        {"command": "ask", "description": "Задать вопрос по базе знаний (ИИ)"},
        {"command": "lint", "description": "Запустить гигиену базы знаний (ИИ)"},
        {"command": "archive", "description": "Показать последние конспекты (локально)"},
        {"command": "find", "description": "Поиск по тексту конспектов (локально)"},
        {"command": "get", "description": "Скачать конспект по названию (локально)"},
        {"command": "digest", "description": "Показать лог изменений базы (локально)"},
        {"command": "backfill", "description": "Догрузить файлы в архивный канал (локально)"},
        {"command": "stats", "description": "Показать статистику за сегодня и токен"}
    ]
    logger.info("Registering bot commands in Telegram...")
    try:
        response = await send_tg_api("setMyCommands", {"commands": commands})
        if response.status_code == 200 and response.json().get("ok"):
            logger.info("Bot commands registered successfully!")
        else:
            logger.error(f"Failed to register bot commands: {response.text}")
    except Exception as e:
        logger.error(f"Error registering bot commands: {e}")

async def main():
    # Register commands at startup
    await register_commands()
    
    # Run polling loop and queue worker concurrently
    await asyncio.gather(
        polling_loop(),
        queue_worker()
    )

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Application stopped by user.")
