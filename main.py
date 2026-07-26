"""Найпростіший веб-додаток на http.server (ДЗ3).

Маршрути:
    GET  /               → templates/index.html
    GET  /message        → templates/message.html
    GET  /message.html   → templates/message.html
    GET  /read           → шаблон Jinja2 з усіма повідомленнями
    GET  /style.css      → static/style.css
    GET  /logo.png       → static/logo.png
    POST /message        → зберігає повідомлення і робить redirect на /
    будь-що інше         → 404 + templates/error.html
"""

import json
import logging
import mimetypes
import os
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
STORAGE_DIR = BASE_DIR / "storage"
DATA_FILE = STORAGE_DIR / "data.json"

HOST = "0.0.0.0"
PORT = 3000

# Обмеження на розмір тіла POST-запиту, щоб великий запит не з'їв усю пам'ять.
MAX_BODY_SIZE = 1 * 1024 * 1024  # 1 МБ
# Скільки байтів завеликого тіла ще дочитуємо і викидаємо, щоб клієнт устиг
# отримати відповідь 413, а не обрив з'єднання.
MAX_DISCARD_SIZE = 8 * 1024 * 1024  # 8 МБ
# Скільки секунд максимум чекаємо на це «зайве» тіло.
DISCARD_TIMEOUT = 2.0

jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)

# Сервер багатопотоковий, тому запис у файл захищаємо блокуванням.
storage_lock = threading.Lock()


# --------------------------------------------------------------------------
# Робота зі сховищем
# --------------------------------------------------------------------------
def read_storage() -> tuple:
    """Читає storage/data.json.

    Повертає пару (дані, чи вдалося прочитати). Другий елемент потрібен,
    щоб під час запису не затерти файл, який ми просто не змогли розібрати.
    """
    if not DATA_FILE.exists():
        return {}, True
    try:
        raw = DATA_FILE.read_text(encoding="utf-8")
    except OSError as err:
        logging.warning("Не вдалося прочитати %s: %s", DATA_FILE, err)
        return {}, False

    if not raw.strip():
        return {}, True

    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as err:
        logging.warning("Пошкоджений JSON у %s: %s", DATA_FILE, err)
        return {}, False

    if not isinstance(data, dict):
        logging.warning("У %s очікувався об'єкт JSON, а не %s", DATA_FILE, type(data).__name__)
        return {}, False
    return data, True


def load_messages() -> dict:
    """Повертає збережені повідомлення (порожній словник, якщо файл недоступний)."""
    data, _ = read_storage()
    return data


def save_message(username: str, message: str) -> str:
    """Дописує одне повідомлення у storage/data.json.

    Ключ — час отримання повідомлення: datetime.now().
    Запис іде через тимчасовий файл, щоб при збої не лишився побитий JSON.
    """
    with storage_lock:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)

        data, readable = read_storage()
        if not readable and DATA_FILE.exists():
            # Файл є, але прочитати його не вдалося. Не затираємо дані мовчки —
            # відкладаємо копію поруч, щоб її можна було відновити руками.
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            broken_copy = DATA_FILE.with_name(f"{DATA_FILE.name}.{stamp}.broken")
            try:
                os.replace(DATA_FILE, broken_copy)
                logging.warning("Пошкоджений файл збережено як %s", broken_copy)
            except OSError as err:
                logging.error("Не вдалося зберегти копію пошкодженого файлу: %s", err)
            data = {}

        moment = datetime.now()
        timestamp = str(moment)
        # Захист від збігу ключів, якщо два повідомлення прийшли в ту саму мікросекунду.
        while timestamp in data:
            moment += timedelta(microseconds=1)
            timestamp = str(moment)

        data[timestamp] = {"username": username, "message": message}

        tmp_file = DATA_FILE.with_name(DATA_FILE.name + ".tmp")
        with open(tmp_file, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_file, DATA_FILE)

    return timestamp


class BodyError(Exception):
    """Помилка читання тіла запиту: несе HTTP-статус і текст для клієнта."""

    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status = status
        self.text = text


# --------------------------------------------------------------------------
# HTTP-обробник
# --------------------------------------------------------------------------
class HomeworkHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HW3Server/1.0"
    # Розриваємо з'єднання, яке мовчить: інакше зависла вкладка тримає потік.
    timeout = 15

    # --- маршрутизація --------------------------------------------------
    def do_GET(self) -> None:
        # GET із тілом ми не обробляємо. Щоб залишок не був розібраний як
        # наступний запит, після відповіді закриваємо з'єднання.
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True

        route = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(route.path)

        if path in ("/", "/index.html"):
            self.send_html_file("index.html")
        elif path in ("/message", "/message.html"):
            self.send_message_page()
        elif path == "/read":
            self.send_read_page()
        elif self.send_static_file(path):
            return
        else:
            self.send_html_file("error.html", status=404)

    def do_POST(self) -> None:
        route = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(route.path)

        # Тіло читаємо завжди — навіть для 404. Інакше воно лишиться в сокеті
        # і буде розібране як наступний запит.
        try:
            raw_body = self.read_request_body()
        except BodyError as err:
            self.close_connection = True
            self.send_bytes(err.status, "text/plain; charset=utf-8", err.text.encode("utf-8"))
            return

        if path != "/message":
            self.send_html_file("error.html", status=404)
            return

        username, message = self.parse_form_data(raw_body)

        if not username or not message:
            # Обидва поля обов'язкові. Повертаємо форму з поясненням і тим,
            # що користувач уже встиг ввести, щоб не набирати заново.
            logging.info("Форму відхилено: не заповнені обов'язкові поля")
            self.send_message_page(
                error="Заповніть обидва поля: ім'я та повідомлення.",
                username=username,
                message=message,
            )
            return

        save_message(username, message)
        # POST/Redirect/GET: після відправки форми повертаємо користувача на головну.
        self.redirect("/")

    def do_HEAD(self) -> None:
        # HEAD обробляємо як GET, але без тіла — цим користуються браузери і проксі.
        self.do_GET()

    # --- обробка форми --------------------------------------------------
    def read_request_body(self) -> bytes:
        """Читає рівно стільки байтів, скільки обіцяє Content-Length."""
        if self.headers.get("Transfer-Encoding"):
            raise BodyError(400, "Transfer-Encoding не підтримується")

        headers = self.headers.get_all("Content-Length") or []
        if len(headers) > 1:
            # Два різні Content-Length — класичний спосіб «підкласти» зайвий запит.
            raise BodyError(400, "Дубльований заголовок Content-Length")

        if not headers:
            # Довжина тіла невідома, тому далі це з'єднання не переиспользуємо.
            self.close_connection = True
            return b""

        header = headers[0]
        try:
            length = int(header)
        except (TypeError, ValueError):
            raise BodyError(400, "Некоректний заголовок Content-Length")

        if length < 0:
            raise BodyError(400, "Некоректний заголовок Content-Length")
        if length > MAX_BODY_SIZE:
            self.discard_body(length)
            raise BodyError(413, "Тіло запиту завелике")
        if length == 0:
            return b""

        body = self.rfile.read(length)
        if len(body) != length:
            raise BodyError(400, "Тіло запиту обірване")
        return body

    def discard_body(self, length: int) -> None:
        """Дочитує і викидає тіло, яке ми не збираємось обробляти.

        Обмежено і за обсягом, і за часом: клієнт, який перестав надсилати дані,
        не має тримати потік до самого таймауту з'єднання.
        """
        remaining = min(length, MAX_DISCARD_SIZE)
        deadline = time.monotonic() + DISCARD_TIMEOUT
        self.connection.settimeout(DISCARD_TIMEOUT)
        try:
            while remaining > 0 and time.monotonic() < deadline:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (TimeoutError, OSError):
            pass
        finally:
            try:
                self.connection.settimeout(self.timeout)
            except OSError:
                pass
        if remaining > 0:
            # Дочитати все не вдалося — з'єднання далі непридатне.
            self.close_connection = True

    @staticmethod
    def parse_form_data(raw_body: bytes) -> tuple:
        """Перетворює байт-рядок форми у словник і дістає потрібні поля."""
        parsed = urllib.parse.parse_qs(raw_body.decode("utf-8", errors="replace"))
        username = parsed.get("username", [""])[0].strip()
        message = parsed.get("message", [""])[0].strip()
        return username, message

    # --- відповіді ------------------------------------------------------
    def redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_html_file(self, filename: str, status: int = 200) -> None:
        """Віддає готову HTML-сторінку з теки templates."""
        try:
            body = (TEMPLATES_DIR / filename).read_bytes()
        except OSError as err:
            logging.error("Немає шаблону %s: %s", filename, err)
            self.send_bytes(500, "text/plain; charset=utf-8", b"500 Internal Server Error")
            return
        self.send_bytes(status, "text/html; charset=utf-8", body)

    def send_message_page(self, error: str = "", username: str = "", message: str = "") -> None:
        """Рендерить сторінку з формою. error заповнюється, коли форму відхилено."""
        template = jinja_env.get_template("message.html")
        body = template.render(error=error, username=username, message=message).encode("utf-8")
        self.send_bytes(200, "text/html; charset=utf-8", body)

    def send_read_page(self) -> None:
        """Рендерить сторінку /read шаблоном Jinja2."""
        messages = load_messages()
        # Сортуємо за ключем: ключ — це час, тому рядкове сортування = хронологічне.
        ordered = sorted(messages.items(), key=lambda item: item[0])
        template = jinja_env.get_template("read.html")
        body = template.render(messages=ordered, total=len(ordered)).encode("utf-8")
        self.send_bytes(200, "text/html; charset=utf-8", body)

    def send_static_file(self, path: str) -> bool:
        """Віддає файл зі static/. Повертає False, якщо такого файлу немає."""
        relative = path.lstrip("/")
        if not relative:
            return False

        try:
            static_root = STATIC_DIR.resolve()
            candidate = (static_root / relative).resolve()
            # Захист від виходу за межі static/ (наприклад /../main.py).
            if not candidate.is_file() or not candidate.is_relative_to(static_root):
                return False
            payload = candidate.read_bytes()
        except (ValueError, OSError):
            # ValueError — наприклад нульовий байт у шляху (/style.css%00).
            return False

        content_type, _ = mimetypes.guess_type(str(candidate))
        self.send_bytes(200, content_type or "application/octet-stream", payload)
        return True

    def send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Клієнт пішов, не дочитавши відповідь. Це не помилка сервера.
            self.close_connection = True
            logging.info("Клієнт розірвав з'єднання під час відповіді")

    # --- службове -------------------------------------------------------
    def handle_one_request(self) -> None:
        # Клієнт міг закрити вкладку посеред keep-alive з'єднання. Це штатна
        # ситуація, а не помилка сервера, тому не показуємо traceback.
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def log_message(self, format: str, *args) -> None:
        logging.info("%s - %s", self.address_string(), format % args)

    def log_error(self, format: str, *args) -> None:
        message = format % args
        if "timed out" in message:
            # Браузер тримає кілька keep-alive з'єднань про запас і не шле в них
            # запитів. Ми закриваємо такі з'єднання за таймаутом — це штатна
            # поведінка, а не помилка, тому в звичайний лог вона не потрапляє.
            logging.debug("%s - %s", self.address_string(), message)
            return
        logging.warning("%s - %s", self.address_string(), message)


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)

    # ThreadingHTTPServer, а не HTTPServer: браузер тримає кілька keep-alive
    # з'єднань одночасно, і однопотоковий сервер на них зависає.
    server = ThreadingHTTPServer((HOST, PORT), HomeworkHandler)
    logging.info("Сервер запущено на http://localhost:%s", PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Зупинка сервера")
    finally:
        server.server_close()


if __name__ == "__main__":
    run()
