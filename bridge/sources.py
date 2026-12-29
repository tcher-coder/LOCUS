"""Разбор входящего сообщения: какие в нём ссылки и просят ли поискать в интернете."""
import re
from urllib.parse import urlsplit

# Больше — не влезает в лимиты подписки и таймаут одной задачи
MAX_SOURCES = 10

VIDEO_DOMAINS = ("youtube.com", "youtu.be", "tiktok.com", "vimeo.com", "x.com", "twitter.com")

# Ссылки, склеенные через запятую, разделяем; URL внутри URL (web.archive.org/…/https://…) — нет
_URL_RE = re.compile(r'https?://\S+?(?=[,;|]+https?://|\s|$)', re.IGNORECASE)


def host_matches(host: str, domains) -> bool:
    """host — это один из domains или его поддомен (netflix.com не совпадает с x.com)."""
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)


def is_video_url(url: str) -> bool:
    try:
        return host_matches(urlsplit(url).hostname, VIDEO_DOMAINS)
    except ValueError:
        return False


def _trim_url(url: str) -> str:
    """Срезает пунктуацию, прилипшую к концу ссылки; парные скобки (Википедия) сохраняет."""
    while url:
        last = url[-1]
        if last in ".,;:!?\"'»”>…*|":
            url = url[:-1]
        elif last == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        elif last == "]" and url.count("]") > url.count("["):
            url = url[:-1]
        else:
            break
    return url


def extract_urls(text: str) -> tuple[list, str]:
    """Возвращает (уникальные ссылки в порядке появления, текст без ссылок)."""
    urls = []

    def _consume(m: "re.Match") -> str:
        url = _trim_url(m.group(0))
        if url not in urls:
            urls.append(url)
        return " " + m.group(0)[len(url):]

    rest = _URL_RE.sub(_consume, text)
    rest = re.sub(r'\s+', ' ', rest).strip()
    # Остались одни разделители между ссылками — инструкций нет
    if not re.search(r'\w', rest):
        rest = ""
    return urls, rest


def number_urls(text: str, urls: list) -> str:
    """Заменяет ссылки их номерами в списке: «сравни [1] с [2]» — чтобы было ясно, где какая."""
    def _label(m: "re.Match") -> str:
        url = _trim_url(m.group(0))
        return f"[{urls.index(url) + 1}]" + m.group(0)[len(url):]

    return _URL_RE.sub(_label, text)


# --- Просьба поискать в интернете -------------------------------------------------
# Правила вместо LLM-классификатора: бесплатно, мгновенно и предсказуемо.
# Для формулировок, которые сюда не попали, есть явная команда /research.

# Длиннее — это уже присланный материал, а не просьба
MAX_REQUEST_LEN = 700

_POLITE = (r'^(?:(?:пожалуйста|привет|бот|locus|локус|слушай|можешь|можно|а|и|ну|мне|нужно|надо|хочу|'
           r'чтобы|ты|будь ласка|привіт|можеш|please|can you|could you)[\s,!.:]+)*')

# Однозначные «поищи/погугли» — в любом месте сообщения
_SEARCH = re.compile(r'\b(?:поищи|загугли|погугли|нагугли|пошукай)(?:те)?\b')

# Повелительная форма в начале сообщения — достаточно сама по себе
_STRONG = re.compile(
    _POLITE + r'(?:(?:найди|разузнай|исследуй|знайди|досліди)(?:те)?\b'
    r'(?!\s+(?:время|силы|себ\w+|в себе|сво\w+|час\b))|'
    r'(?:do (?:some |a )?research|research|investigate|look up|search for)\b'
    r'(?!\s+(?:\w+\s+)?(?:is|are|was|has|shows?|suggests?|found|says)\b)|'
    r'(?:проведи|сделай|подготовь|зроби|підготуй)(?:те)?\s+(?:\S+\s+){0,2}?'
    r'(?:ресерч|research|исследование|обзор|подборку|справку|дослідження|огляд|добірку)\b)')

# Слабые глаголы бывают и в заметках («собрать вещи») — нужен ещё предмет поиска рядом
_WEAK = re.compile(
    r'\b(?:(?:собери|узнай|изучи|подбери|найди|збери|дізнайся)(?:те)?|собрать|найти|узнать|изучить|подобрать|'
    r'зібрати|знайти|gather|collect|find)\b.{0,40}?'
    r'\b(?:информаци\w*|инфу|инфо|данные|данных|материал\w*|источник\w*|стать[ия]\w*|статистик\w*|новост\w*|'
    r'факты|сведения|что известно|все о|все про|все по|інформаці\w*|дані|матеріал\w*|джерел\w*|новини|'
    r'info|information|data|sources|articles|news)\b'
    r'|\b(?:поискать|погуглить|загуглить|нагуглить|пошукати)\b.{0,30}?\b(?:про|о|об|по|информаци\w*|інформаці\w*)\b')

_WEB = re.compile(r'\b(?:в интернете|в интернет|из интернета|в сети|в гугле|в інтернеті|з інтернету|'
                  r'on the web|on the internet)\b')
_WEB_VERB = re.compile(r'\b(?:поищи|искать|поискать|ищи|найди|найти|собери|собрать|посмотри|глянь|узнай|дополни|'
                       r'проверь|пошукай|знайди|збери|доповни|перевір|search|find|look)')

# Искать нечего: материал прислан здесь же, речь о своей базе или о том, что не вышло найти
_NOT_WEB = re.compile(
    r'\b(?:эт\w+|следующ\w+|данн\w+|ц\w+|this|following)\s+(?:текст\w*|замет\w*|сообщени\w*|стать\w*|text|note)\b'
    r'|\b(?:текст\w*|список|сообщени\w*|стать\w*|замет\w*|text)\s+(?:ниже|нижче|below)\b'
    r'|\b(?:ниже|нижче|below)\s*:'
    r'|\b(?:в|по)\s+(?:мо\w+\s+|сво\w+\s+|наш\w+\s+)?(?:баз\w+(?!\s+данн)\b|конспект\w*|архив\w*|заметк\w*|вики)'
    r'|\bне\s+(?:смог|успел|могу|удалось|получилось|вышло)\w*\s+(?:найти|узнать|собрать|поискать)\b')


def is_web_request(text: str, near: str = None) -> bool:
    """Просит ли владелец найти информацию в интернете.

    near — рядом с чем написана просьба:
      "links" — со ссылками: «собери информацию» относится к ним, нужно прямое упоминание интернета;
      "reply" — в ответ на конспект: «найди ошибку» относится к нему, голого глагола мало.
    """
    t = re.sub(r'\s+', ' ', text.lower().replace("ё", "е")).strip()
    if not t or len(t) > MAX_REQUEST_LEN or _NOT_WEB.search(t):
        return False
    if _WEB.search(t) and _WEB_VERB.search(t):
        return True
    if near == "links":
        return False
    weak = _WEAK.search(t)
    if weak and weak.start() <= 80:
        return True
    return near is None and bool(_STRONG.search(t) or _SEARCH.search(t))
