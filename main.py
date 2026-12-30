import io
import os
import sys
import threading
from pathlib import Path

import flet as ft
import youtube_to_fb2


class StreamToLog(io.TextIOBase):
    def __init__(self, on_line, fallback_stream=None):
        super().__init__()
        self.on_line = on_line
        self.fallback_stream = fallback_stream
        self._buf = ""

    def write(self, s):
        if not s:
            return 0
        if self.fallback_stream:
            try:
                self.fallback_stream.write(s)
            except Exception:
                pass
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self.on_line(line.rstrip("\r"))
        return len(s)

    def flush(self):
        if self._buf.strip():
            self.on_line(self._buf.strip())
            self._buf = ""
        if self.fallback_stream:
            try:
                self.fallback_stream.flush()
            except Exception:
                pass


def main(page: ft.Page):
    page.title = "YouTube → FB2 (Nemotron)"
    page.theme_mode = ft.ThemeMode.DARK
    page.padding = 20
    page.window_width = 420
    page.window_height = 760
    page.scroll = ft.ScrollMode.AUTO

    work_dir = youtube_to_fb2.resolve_work_dir()
    key_file = work_dir / youtube_to_fb2.DEFAULT_KEY_FILE
    existing_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not existing_key and key_file.exists():
        existing_key = key_file.read_text(encoding="utf-8").lstrip("\ufeff").strip()

    api_key_input = ft.TextField(
        label="NVIDIA API Key",
        value=existing_key,
        password=True,
        can_reveal_password=True,
        hint_text="nvapi-...",
    )

    links_input = ft.TextField(
        label="Ссылки на YouTube (по одной на строку)",
        multiline=True,
        min_lines=5,
        max_lines=10,
        hint_text="https://youtu.be/...\nhttps://youtu.be/...",
    )

    log = ft.Text(
        value="",
        selectable=True,
        font_family="monospace",
        size=11,
        color=ft.colors.GREY_300,
    )
    progress = ft.ProgressBar(
        value=0,
        color=ft.colors.BLUE_400,
        bgcolor=ft.colors.GREY_800,
    )
    status = ft.Text(
        "Готов к работе",
        color=ft.colors.GREEN_400,
        size=14,
        weight=ft.FontWeight.BOLD,
    )
    btn = ft.ElevatedButton(
        "Создать книгу",
        icon=ft.icons.MENU_BOOK,
        disabled=False,
        style=ft.ButtonStyle(padding=18),
    )

    def append_log(text: str):
        log.value += text + "\n"
        try:
            page.update()
        except Exception:
            pass

    def set_status(text: str, color: str):
        status.value = text
        status.color = color
        try:
            page.update()
        except Exception:
            pass

    def run_worker(links_text: str, api_key_text: str):
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        try:
            current_dir = youtube_to_fb2.resolve_work_dir()
            current_dir.mkdir(parents=True, exist_ok=True)

            if api_key_text:
                os.environ["NVIDIA_API_KEY"] = api_key_text
                (current_dir / youtube_to_fb2.DEFAULT_KEY_FILE).write_text(
                    api_key_text + "\n", encoding="utf-8"
                )

            links_file = current_dir / youtube_to_fb2.DEFAULT_LINKS_FILE
            links_file.write_text(links_text.strip() + "\n", encoding="utf-8")
            append_log(f"📝 Ссылки сохранены в {links_file}")

            set_status("Работаю…", ft.colors.ORANGE_400)
            btn.disabled = True
            page.update()

            def on_line(line: str):
                append_log(line)
                if "Обрабатываю часть" in line:
                    progress.value = min((progress.value or 0.0) + 0.08, 0.9)
                    try:
                        page.update()
                    except Exception:
                        pass
                elif "Добавлена глава" in line:
                    progress.value = min((progress.value or 0.0) + 0.15, 0.95)
                    try:
                        page.update()
                    except Exception:
                        pass

            stream = StreamToLog(on_line, old_stdout)
            sys.stdout = stream
            sys.stderr = stream

            rc = youtube_to_fb2.run_pipeline()
            stream.flush()

            if rc == 0:
                progress.value = 1.0
                set_status("✅ Книга готова!", ft.colors.GREEN_400)
                append_log(f"🎉 Готово! Файл: {current_dir / youtube_to_fb2.DEFAULT_FB2_FILE}")
            else:
                progress.value = 0.0
                set_status(f"❌ Ошибка (код {rc})", ft.colors.RED_400)

        except Exception as e:
            append_log(f"💥 Исключение: {e}")
            set_status("Критическая ошибка", ft.colors.RED_400)
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
            btn.disabled = False
            try:
                page.update()
            except Exception:
                pass

    def on_click(e):
        txt = (links_input.value or "").strip()
        key_txt = (api_key_input.value or "").strip()
        if not txt:
            set_status("Вставь хотя бы одну ссылку!", ft.colors.RED_400)
            return
        log.value = ""
        progress.value = 0
        page.update()
        threading.Thread(target=run_worker, args=(txt, key_txt), daemon=True).start()

    btn.on_click = on_click

    page.add(
        ft.Column(
            [
                ft.Row(
                    [
                        ft.Icon(ft.icons.VIDEO_LIBRARY, size=28, color=ft.colors.BLUE_400),
                        ft.Text("YouTube → FB2", size=24, weight=ft.FontWeight.BOLD),
                    ],
                    alignment=ft.MainAxisAlignment.CENTER,
                ),
                ft.Divider(height=14),
                api_key_input,
                ft.Text("Ссылки на видео:", weight=ft.FontWeight.W_500),
                links_input,
                ft.Container(height=6),
                btn,
                ft.Container(height=8),
                ft.Row([ft.Icon(ft.icons.TIMELINE, size=18), ft.Text("Прогресс:")], spacing=6),
                progress,
                status,
                ft.Divider(height=14),
                ft.Row([ft.Icon(ft.icons.TERMINAL, size=18), ft.Text("Лог:")], spacing=6),
                ft.Container(
                    content=ft.Column([log], scroll=ft.ScrollMode.AUTO),
                    height=260,
                    bgcolor=ft.colors.BLACK12,
                    border_radius=8,
                    padding=10,
                    border=ft.border.all(1, ft.colors.GREY_800),
                ),
                ft.Text(
                    f"Папка файлов: {work_dir}",
                    size=11,
                    color=ft.colors.GREY_500,
                ),
            ],
            spacing=8,
        )
    )


if __name__ == "__main__":
    ft.app(target=main)
