import os
import re
import sys
import time
import json
import glob
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from openai import OpenAI, APIError
import yt_dlp

SCRIPT_VERSION = "v4-android-flet"

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"
ET.register_namespace("", FB2_NS)

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
MODEL_NAME = "nvidia/nemotron-3-ultra-550b-a55b"

# === НАСТРОЙКИ ===
BOOK_DIR = ""                     # пусто = авто-выбор папки (Download/YT2FB2 на Android или папка проекта)
DEFAULT_FB2_FILE = "моя_книга.fb2"
DEFAULT_LINKS_FILE = "links.txt"
DEFAULT_KEY_FILE = "nvidia_key.txt"
DEFAULT_PROGRESS_FILE = "progress.json"
DEFAULT_BOOK_TITLE = "Сборник разборов и интервью"

SKIP_ON_429 = True
TRANSLATE_TITLES_TO_RU = True
CHUNK_CHARS = 22000
SLEEP_BETWEEN_CHUNKS = 5
MAX_RETRIES = 5
SUB_RETRIES = 4


def get_script_dir() -> Path:
    if "__file__" in globals():
        return Path(__file__).resolve().parent
    return Path.cwd()


def resolve_work_dir() -> Path:
    script_dir = get_script_dir()
    if BOOK_DIR.strip():
        target = Path(BOOK_DIR.strip())
        target.mkdir(parents=True, exist_ok=True)
        return target

    android_download = Path("/storage/emulated/0/Download")
    if android_download.exists() and os.access(android_download, os.W_OK):
        target = android_download / "YT2FB2"
        try:
            target.mkdir(parents=True, exist_ok=True)
            return target
        except Exception:
            pass

    return script_dir


def ensure_fb2_exists(fb2_path: Path, book_title: str) -> None:
    if fb2_path.exists():
        return
    root = ET.Element(f"{{{FB2_NS}}}FictionBook")
    desc = ET.SubElement(root, f"{{{FB2_NS}}}description")
    title_info = ET.SubElement(desc, f"{{{FB2_NS}}}title-info")
    ET.SubElement(title_info, f"{{{FB2_NS}}}genre").text = "nonfiction"
    author = ET.SubElement(title_info, f"{{{FB2_NS}}}author")
    ET.SubElement(author, f"{{{FB2_NS}}}first-name").text = "YouTube"
    ET.SubElement(author, f"{{{FB2_NS}}}last-name").text = "Сборник"
    ET.SubElement(title_info, f"{{{FB2_NS}}}book-title").text = book_title
    ET.SubElement(title_info, f"{{{FB2_NS}}}lang").text = "ru"
    ET.SubElement(root, f"{{{FB2_NS}}}body")
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    tree.write(fb2_path, encoding="utf-8", xml_declaration=True)


def load_api_key(script_dir: Path, book_dir: Path) -> str:
    env_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if env_key:
        return env_key
    for folder in (book_dir, script_dir):
        key_path = folder / DEFAULT_KEY_FILE
        if key_path.exists():
            return key_path.read_text(encoding="utf-8").lstrip("\ufeff").strip()
    return ""


def load_links_from_file(path: Path) -> list[str]:
    if not path.exists():
        return []
    links = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.lstrip("\ufeff").strip()
        if s and not s.startswith("#"):
            links.append(s)
    return links


def load_progress(path: Path) -> set[str]:
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return set(data.get("done", []))


def save_progress(path: Path, done: set[str]) -> None:
    path.write_text(
        json.dumps({"done": sorted(done)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def clean_vtt(raw_text: str) -> str:
    lines = []
    prev = ""
    for line in raw_text.splitlines():
        s = line.strip()
        if not s or s.startswith("WEBVTT") or s.startswith("Kind:") or s.startswith("Language:"):
            continue
        if "-->" in s or re.fullmatch(r"\d+", s):
            continue
        s = re.sub(r"<[^>]+>", "", s)
        s = re.sub(r"\s+", " ", s).strip()
        if s and s != prev:
            lines.append(s)
            prev = s
    return " ".join(lines)


def _pick_subtitle_track(info: dict) -> tuple[str | None, str | None, list[dict]]:
    subs = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    all_keys = list(subs.keys()) + [k for k in auto.keys() if k not in subs]
    for target_lang in ("en", "ru"):
        matches = [
            k for k in all_keys
            if k.lower() == target_lang
            or k.lower().startswith(f"{target_lang}-")
            or k.lower().startswith(f"{target_lang}_")
        ]
        if matches:
            matches.sort(key=lambda k: (
                0 if k.lower().endswith("-orig") else
                1 if k.lower() == target_lang else
                2
            ))
            chosen = matches[0]
            formats = subs.get(chosen) or auto.get(chosen) or []
            return chosen, target_lang, formats
    return None, None, []


def _download_sub_directly(formats: list[dict]) -> str:
    preferred = [f for f in formats if f.get("ext") in ("vtt", "srv1", "ttml", "json3")]
    candidates = preferred if preferred else formats
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    for fmt in candidates:
        url = fmt.get("url")
        if not url:
            continue
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_bytes = resp.read()
            text = raw_bytes.decode("utf-8", errors="ignore")
            if fmt.get("ext") == "json3":
                data = json.loads(text)
                parts = []
                for ev in data.get("events", []):
                    segs = ev.get("segs") or []
                    line = "".join(seg.get("utf8", "") for seg in segs).strip()
                    if line and line != "\n":
                        parts.append(line)
                cleaned = re.sub(r"\s+", " ", " ".join(parts)).strip()
            else:
                cleaned = clean_vtt(text)
            if cleaned:
                return cleaned
        except Exception:
            continue
    return ""


def fetch_transcript_and_title(url: str) -> tuple[str, str, str]:
    clean_url = url.lstrip("\ufeff").strip()
    max_attempts = 1 if SKIP_ON_429 else SUB_RETRIES
    for attempt in range(1, max_attempts + 1):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_tmpl = os.path.join(tmpdir, "sub")
            meta_opts = {"skip_download": True, "quiet": True, "no_warnings": True}
            try:
                with yt_dlp.YoutubeDL(meta_opts) as ydl:
                    info = ydl.extract_info(clean_url, download=False)
                title = info.get("title") or "Новая глава"
                track_code, lang, formats = _pick_subtitle_track(info)
                if not track_code or not lang:
                    raise RuntimeError("Не найдены ни английские, ни русские субтитры.")
                mode_label = "редактура (RU)" if lang == "ru" else "перевод (EN->RU)"
                print(f"  Дорожка: «{track_code}» | Режим: {mode_label}", flush=True)
                transcript = ""
                dl_opts = {
                    "skip_download": True,
                    "writesubtitles": True,
                    "writeautomaticsub": True,
                    "subtitleslangs": [track_code],
                    "subtitlesformat": "vtt",
                    "outtmpl": out_tmpl,
                    "sleep_interval": 2,
                    "max_sleep_interval": 5,
                    "quiet": True,
                    "no_warnings": True,
                }
                try:
                    with yt_dlp.YoutubeDL(dl_opts) as ydl_dl:
                        ydl_dl.download([clean_url])
                    sub_files = glob.glob(os.path.join(tmpdir, "*.vtt"))
                    if sub_files:
                        raw_sub = Path(sub_files[0]).read_text(encoding="utf-8", errors="ignore")
                        transcript = clean_vtt(raw_sub)
                except Exception as dl_err:
                    if "429" in str(dl_err):
                        print("  yt-dlp словил 429, пробую забрать субтитры напрямую...", flush=True)
                        transcript = _download_sub_directly(formats)
                        if not transcript:
                            raise
                    else:
                        raise
                if not transcript:
                    transcript = _download_sub_directly(formats)
                if not transcript:
                    raise RuntimeError("Не удалось получить непустые субтитры.")
                return title, lang, transcript
            except Exception as e:
                msg = str(e)
                if "429" in msg and not SKIP_ON_429 and attempt < max_attempts:
                    wait_sec = 20 * attempt
                    print(f"  [YouTube 429] Попытка {attempt}/{max_attempts}, жду {wait_sec} сек...", flush=True)
                    time.sleep(wait_sec)
                    continue
                raise


def translate_chapter_title(client: OpenAI, raw_title: str, lang: str) -> str:
    clean_title = re.sub(r"\s+", " ", raw_title).strip()
    if not clean_title:
        return "Новая глава"
    if not TRANSLATE_TITLES_TO_RU or lang == "ru":
        return clean_title
    system_prompt = (
        "Ты переводчик заголовков. Переведи название видео на естественный русский язык. "
        "Верни только переведённый заголовок без кавычек, пояснений и примечаний."
    )
    user_prompt = f"Переведи на русский язык заголовок:\n{clean_title}"
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = client.chat.completions.create(
                model=MODEL_NAME,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.2,
                max_tokens=256,
                extra_body={"reasoning_effort": "none"},
            )
            content = resp.choices[0].message.content if resp.choices else None
            if content and content.strip():
                translated = content.strip().strip("«»\"'")
                if translated:
                    return translated
        except Exception:
            if attempt < MAX_RETRIES:
                time.sleep(2 * attempt)
    return clean_title


def split_into_chunks(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    chunks = []
    current = ""
    for sent in sentences:
        if len(current) + len(sent) + 1 <= max_chars:
            current = f"{current} {sent}".strip()
        else:
            if current:
                chunks.append(current)
            current = sent
    if current:
        chunks.append(current)
    return chunks


def process_chunk(
    client: OpenAI,
    chunk: str,
    lang: str,
    video_title: str,
    part_idx: int,
    total_parts: int,
) -> str:
    if lang == "ru":
        system_prompt = (
            "Ты редактор текста. Перед тобой расшифровка русской речи (субтитры). "
            "Не переводи текст, а бережно исправь явные ошибки распознавания речи, убери лишние повторы "
            "и «мусор», расставь пунктуацию и разбей текст на логичные читаемые абзацы через пустую строку. "
            "Не добавляй вступлений и комментариев от себя."
        )
        user_prompt = (
            f"Отредактируй фрагмент русской расшифровки видео «{video_title}» "
            f"(часть {part_idx} из {total_parts}):\n\n{chunk}"
        )
    else:
        system_prompt = (
            "Ты профессиональный переводчик и редактор. Переведи текст на естественный, живой русский язык, "
            "сохраняя смысл, факты, числа и термины без сокращений, но убирая лишний «мусор» автосубтитров. "
            "Разбей текст на читаемые абзацы через пустую строку, списки и сравнения оформи аккуратно. "
            "Не добавляй вступлений и комментариев от себя."
        )
        user_prompt = (
            f"Переведи на русский язык фрагмент транскрипта видео «{video_title}» "
            f"(часть {part_idx} из {total_parts}):\n\n{chunk}"
        )
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = client.chat.completions.create(
                model=MODEL_NAME,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.3,
                max_tokens=16384,
                extra_body={"reasoning_effort": "none"},
            )
            content = resp.choices[0].message.content if resp.choices else None
            if content and content.strip():
                return content.strip()
            raise RuntimeError("Пустой ответ от модели.")
        except APIError as e:
            wait_sec = SLEEP_BETWEEN_CHUNKS * attempt * 2
            print(f"  [APIError {e.status_code}] Попытка {attempt}/{MAX_RETRIES}, жду {wait_sec} сек...", flush=True)
            time.sleep(wait_sec)
        except Exception as e:
            wait_sec = SLEEP_BETWEEN_CHUNKS * attempt
            print(f"  [Ошибка: {e}] Попытка {attempt}/{MAX_RETRIES}, жду {wait_sec} сек...", flush=True)
            time.sleep(wait_sec)
    raise RuntimeError("Не удалось обработать фрагмент после всех попыток.")


def append_chapter_to_fb2(fb2_path: Path, chapter_title: str, paragraphs: list[str]) -> None:
    tree = ET.parse(fb2_path)
    root = tree.getroot()
    body = root.find(f"{{{FB2_NS}}}body")
    if body is None:
        raise RuntimeError("В FB2-файле не найден тег <body>.")
    section = ET.SubElement(body, f"{{{FB2_NS}}}section")
    title_el = ET.SubElement(section, f"{{{FB2_NS}}}title")
    title_p = ET.SubElement(title_el, f"{{{FB2_NS}}}p")
    title_p.text = chapter_title
    for para in paragraphs:
        p_clean = para.strip()
        if p_clean:
            p_el = ET.SubElement(section, f"{{{FB2_NS}}}p")
            p_el.text = p_clean
    ET.indent(tree, space="  ")
    tree.write(fb2_path, encoding="utf-8", xml_declaration=True)


def run_pipeline() -> int:
    print(f"=== ЗАПУЩЕН СКРИПТ {SCRIPT_VERSION} ===", flush=True)
    script_dir = get_script_dir()
    book_dir = resolve_work_dir()
    print(f"Рабочая папка: {book_dir}", flush=True)

    api_key = load_api_key(script_dir, book_dir)
    if not api_key:
        print("❌ Не найден ключ API. Укажи ключ в поле выше или положи nvidia_key.txt.", flush=True)
        return 1

    links_path = book_dir / DEFAULT_LINKS_FILE
    if not links_path.exists():
        print(f"❌ Нет файла {links_path}.", flush=True)
        return 1

    links = load_links_from_file(links_path)
    if not links:
        print("❌ В файле ссылок нет активных ссылок.", flush=True)
        return 1

    fb2_path = book_dir / DEFAULT_FB2_FILE
    ensure_fb2_exists(fb2_path, DEFAULT_BOOK_TITLE)
    progress_path = book_dir / DEFAULT_PROGRESS_FILE
    done = load_progress(progress_path)

    client = OpenAI(api_key=api_key, base_url=NVIDIA_BASE_URL)

    tree = ET.parse(fb2_path)
    body = tree.getroot().find(f"{{{FB2_NS}}}body")
    existing_sections = len(body.findall(f"{{{FB2_NS}}}section")) if body is not None else 0
    next_num = existing_sections + 1

    for idx, url in enumerate(links, start=1):
        if url in done:
            print(f"[{idx}/{len(links)}] Уже обработано, пропускаю: {url}", flush=True)
            continue
        print(f"\n[{idx}/{len(links)}] Обрабатываю: {url}", flush=True)
        try:
            raw_title, lang, transcript = fetch_transcript_and_title(url)
            ru_title = translate_chapter_title(client, raw_title, lang)
            chunks = split_into_chunks(transcript, CHUNK_CHARS)
            mode_label = "редактура (RU)" if lang == "ru" else "перевод (EN->RU)"
            print(f"  Видео: «{ru_title}» (исходно: «{raw_title}») | Режим: {mode_label} | Частей: {len(chunks)}", flush=True)

            processed_parts = []
            for c_idx, chunk in enumerate(chunks, start=1):
                print(f"  Обрабатываю часть {c_idx}/{len(chunks)}...", flush=True)
                part_text = process_chunk(client, chunk, lang, ru_title, c_idx, len(chunks))
                processed_parts.append(part_text)
                if c_idx < len(chunks):
                    time.sleep(SLEEP_BETWEEN_CHUNKS)

            full_text = "\n\n".join(processed_parts)
            paragraphs = [p.strip() for p in re.split(r"\n\s*\n", full_text) if p.strip()]
            chapter_title = f"{next_num}. {ru_title}"

            append_chapter_to_fb2(fb2_path, chapter_title, paragraphs)
            done.add(url)
            save_progress(progress_path, done)
            next_num += 1
            print(f"  ✅ Готово! Добавлена глава: «{chapter_title}»", flush=True)

            if idx < len(links):
                time.sleep(SLEEP_BETWEEN_CHUNKS)

        except Exception as e:
            print(f"  ❌ [ОШИБКА по ссылке {url}]: {e}", flush=True)
            print("  Перехожу к следующей ссылке (прогресс сохранён).", flush=True)

    print(f"\n🎉 Работа завершена! Файл книги: {fb2_path}", flush=True)
    return 0


def main() -> int:
    return run_pipeline()


if __name__ == "__main__":
    sys.exit(main())
