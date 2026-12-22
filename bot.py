#!/usr/bin/env python3
"""Мониторинг входящих писем mail.spbstu.ru по IMAP и уведомления в Telegram."""

from __future__ import annotations

import argparse
import dataclasses
import email
import email.header
import email.policy
import email.utils
import html
import imaplib
import json
import logging
import os
import re
import signal
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Optional, Sequence

from dotenv import dotenv_values

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = BASE_DIR / ".env"
DEFAULT_IMAP_HOST = "mail.spbstu.ru"
DEFAULT_IMAP_PORT = 993
DEFAULT_IMAP_MAILBOX = "INBOX"
DEFAULT_CHECK_INTERVAL_SEC = 300
DEFAULT_STATE_FILE = "state.json"
IMAP_TIMEOUT_SEC = 60
IMAP_MAX_ATTEMPTS = 2
IMAP_RETRY_DELAY_SEC = 5
TELEGRAM_TIMEOUT_SEC = 20
MAX_TELEGRAM_TEXT_LEN = 4096
MAX_FIELD_LEN = 1200

HEADER_FETCH_QUERY = "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
_WHITESPACE_RE = re.compile(r"\s+")

logger = logging.getLogger("spbstu_mail_bot")


class ConfigError(ValueError):
    """Ошибка конфигурации приложения."""


class StateError(RuntimeError):
    """Ошибка чтения или валидации файла состояния."""


class TelegramAPIError(RuntimeError):
    """Ошибка при обращении к Telegram Bot API."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclasses.dataclass(frozen=True)
class Config:
    imap_host: str
    imap_port: int
    imap_user: str
    imap_pass: str
    imap_mailbox: str
    tg_bot_token: str
    tg_chat_id: str
    check_interval_sec: int
    init_skip_existing: bool
    state_file: Path
    ssl_cert_file: Optional[str]


@dataclasses.dataclass(frozen=True)
class EmailHeaderInfo:
    uid: int
    sender: str
    subject: str
    date: str


@dataclasses.dataclass
class BotState:
    seen_uids: set[int] = dataclasses.field(default_factory=set)
    uidvalidity: Optional[int] = None


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    """Преобразовать строковое значение переменной окружения в bool."""
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ConfigError(
        f"Некорректное булево значение: {value!r} (ожидается true/false)."
    )


def _read_env_map(env_file: Path) -> dict[str, str]:
    """Прочитать .env без перезаписи os.environ (чтобы SSL_CERT_FILE не ломал Telegram)."""
    values: dict[str, str] = {}
    if env_file.is_file():
        raw = dotenv_values(env_file)
        for key, val in raw.items():
            if val is not None:
                values[key] = val
    for key, val in os.environ.items():
        values[key] = val
    return values


def load_config(
    env_file: Path = DEFAULT_ENV_FILE,
    *,
    require_telegram: bool = True,
    require_imap_creds: bool = True,
) -> Config:
    """Загрузить и провалидировать конфигурацию из переменных окружения и .env."""
    env = _read_env_map(env_file)

    imap_host = (env.get("IMAP_HOST") or DEFAULT_IMAP_HOST).strip()
    imap_port_raw = (env.get("IMAP_PORT") or str(DEFAULT_IMAP_PORT)).strip()
    try:
        imap_port = int(imap_port_raw)
        if not (1 <= imap_port <= 65535):
            raise ValueError("port out of range")
    except ValueError as exc:
        raise ConfigError(
            f"Некорректный IMAP_PORT: {imap_port_raw!r} (нужно число 1..65535)."
        ) from exc

    imap_user = (env.get("IMAP_USER") or "").strip()
    imap_pass = env.get("IMAP_PASS") or ""
    imap_mailbox = (env.get("IMAP_MAILBOX") or DEFAULT_IMAP_MAILBOX).strip()

    tg_bot_token = (env.get("TG_BOT_TOKEN") or "").strip()
    tg_chat_id = (env.get("TG_CHAT_ID") or "").strip()

    interval_raw = (
        env.get("CHECK_INTERVAL_SEC") or str(DEFAULT_CHECK_INTERVAL_SEC)
    ).strip()
    try:
        check_interval_sec = int(interval_raw)
        if check_interval_sec < 1:
            raise ValueError("interval must be >= 1")
    except ValueError as exc:
        raise ConfigError(
            f"Некорректный CHECK_INTERVAL_SEC: {interval_raw!r} (нужно целое число >= 1)."
        ) from exc

    init_skip_existing = parse_bool(env.get("INIT_SKIP_EXISTING"), default=True)

    state_file_raw = (env.get("STATE_FILE") or DEFAULT_STATE_FILE).strip()
    state_path = Path(state_file_raw)
    if not state_path.is_absolute():
        state_path = BASE_DIR / state_path

    ssl_cert_raw = (env.get("SSL_CERT_FILE") or "").strip()
    ssl_cert_file = ssl_cert_raw or None

    missing: list[str] = []
    if require_imap_creds:
        if not imap_user:
            missing.append("IMAP_USER")
        if not imap_pass:
            missing.append("IMAP_PASS")
    if require_telegram:
        if not tg_bot_token:
            missing.append("TG_BOT_TOKEN")
        if not tg_chat_id:
            missing.append("TG_CHAT_ID")

    if missing:
        raise ConfigError(
            "Не заданы обязательные переменные окружения: " + ", ".join(missing)
        )

    return Config(
        imap_host=imap_host,
        imap_port=imap_port,
        imap_user=imap_user,
        imap_pass=imap_pass,
        imap_mailbox=imap_mailbox,
        tg_bot_token=tg_bot_token,
        tg_chat_id=tg_chat_id,
        check_interval_sec=check_interval_sec,
        init_skip_existing=init_skip_existing,
        state_file=state_path,
        ssl_cert_file=ssl_cert_file,
    )


def build_imap_ssl_context(ssl_cert_file: Optional[str] = None) -> ssl.SSLContext:
    """Создать строгий TLS-контекст для IMAP. Проверка сертификата всегда включена."""
    context = ssl.create_default_context()
    if ssl_cert_file:
        cert_path = Path(ssl_cert_file).expanduser()
        if not cert_path.is_file():
            raise FileNotFoundError(
                f"Указанный SSL_CERT_FILE не найден: {cert_path}"
            )
        context.load_verify_locations(cafile=str(cert_path))
    return context


def format_tls_error_message(
    exc: BaseException,
    host: str,
    port: int,
    ssl_cert_file: Optional[str] = None,
) -> str:
    """Сформировать понятную диагностику TLS/SSL-ошибки без отключения проверки."""
    detail = getattr(exc, "verify_message", None) or str(exc)
    cert_hint = (
        f"Текущее значение SSL_CERT_FILE: {ssl_cert_file}. Проверьте, что файл "
        "содержит актуальную цепочку/корневой сертификат в формате PEM."
        if ssl_cert_file
        else "Если сервер использует корпоративный или национальный корневой сертификат, "
        "укажите путь к проверенному CA-бандлу в .env: SSL_CERT_FILE=/path/to/ca-bundle.pem."
    )
    if isinstance(exc, ssl.SSLCertVerificationError):
        return (
            f"Ошибка проверки TLS-сертификата для {host}:{port}: {detail}. "
            "Проверка SSL НЕ отключена в целях безопасности. "
            "Обновите системные корневые сертификаты (например, пакет ca-certificates) "
            f"и проверьте цепочку командой: openssl s_client -connect {host}:{port} "
            f"-servername {host} -showcerts </dev/null. {cert_hint}"
        )
    return (
        f"Ошибка TLS/SSL при подключении к {host}:{port}: {detail}. "
        f"Проверка SSL остаётся включённой. {cert_hint}"
    )


def _normalize_whitespace(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def decode_mime_header(value: Any) -> str:
    """Декодировать RFC 2047 заголовок (включая кириллицу в UTF-8/CP1251/KOI8-R)."""
    if value is None:
        return ""
    raw = str(value)
    if not raw:
        return ""

    chunks: list[str] = []
    for part, charset in email.header.decode_header(raw):
        if isinstance(part, bytes):
            encoding = (charset or "utf-8").strip().lower()
            if encoding in {"unknown-8bit", "x-unknown", "default"}:
                encoding = "utf-8"
            try:
                decoded = part.decode(encoding, errors="replace")
            except LookupError:
                decoded = part.decode("utf-8", errors="replace")
            chunks.append(decoded)
        else:
            chunks.append(part)
    return _normalize_whitespace("".join(chunks))


def format_sender(raw_from: Any) -> str:
    """Аккуратно декодировать и отформатировать заголовок From."""
    if raw_from is None:
        return "не указан"
    raw = str(raw_from).strip()
    if not raw:
        return "не указан"

    name, addr = email.utils.parseaddr(raw)
    decoded_name = decode_mime_header(name)
    addr = _normalize_whitespace(addr)

    if decoded_name and addr:
        return f"{decoded_name} <{addr}>"
    if decoded_name:
        return decoded_name
    if addr:
        return addr

    fallback = decode_mime_header(raw)
    return fallback or "не указан"


def format_date(raw_date: Any, target_tz: Optional[tzinfo] = None) -> str:
    """Отформатировать дату из заголовка Date в читаемый вид."""
    if raw_date is None:
        return "не указана"
    raw = str(raw_date).strip()
    if not raw:
        return "не указана"

    try:
        dt: datetime = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return decode_mime_header(raw) or "не указана"

    if dt.tzinfo is not None:
        dt = dt.astimezone(target_tz)
        return dt.strftime("%d.%m.%Y %H:%M %z")
    return dt.strftime("%d.%m.%Y %H:%M")


def parse_email_headers(
    uid: int,
    raw_headers: bytes,
    *,
    target_tz: Optional[tzinfo] = None,
) -> EmailHeaderInfo:
    """Разобрать байты заголовков FROM/SUBJECT/DATE в EmailHeaderInfo."""
    message = email.message_from_bytes(raw_headers, policy=email.policy.compat32)
    sender = format_sender(message.get("From"))
    subject = decode_mime_header(message.get("Subject")) or "(без темы)"
    date = format_date(message.get("Date"), target_tz=target_tz)
    return EmailHeaderInfo(uid=uid, sender=sender, subject=subject, date=date)


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def format_telegram_message(info: EmailHeaderInfo) -> str:
    """Сформировать HTML-сообщение для Telegram (только отправитель, тема, дата)."""
    sender = html.escape(_truncate(info.sender, MAX_FIELD_LEN))
    subject = html.escape(_truncate(info.subject, MAX_FIELD_LEN))
    date = html.escape(_truncate(info.date, 200))

    text = (
        "<b>Новое письмо (СПбПУ)</b>\n"
        f"<b>От:</b> {sender}\n"
        f"<b>Тема:</b> {subject}\n"
        f"<b>Дата:</b> {date}"
    )
    if len(text) > MAX_TELEGRAM_TEXT_LEN:
        text = text[: MAX_TELEGRAM_TEXT_LEN - 1].rstrip() + "…"
    return text


def load_state(state_file: Path) -> Optional[BotState]:
    """Загрузить state.json. Возвращает None, если файл ещё не создан."""
    if not state_file.exists():
        return None
    try:
        raw_text = state_file.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(
            f"Не удалось прочитать файл состояния {state_file}: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise StateError(f"Файл состояния {state_file} должен содержать JSON-объект.")

    raw_uids = data.get("seen_uids", [])
    if not isinstance(raw_uids, list):
        raise StateError(
            f"Поле seen_uids в {state_file} должно быть списком чисел."
        )

    seen_uids: set[int] = set()
    for item in raw_uids:
        try:
            seen_uids.add(int(item))
        except (TypeError, ValueError) as exc:
            raise StateError(
                f"Некорректный UID в {state_file}: {item!r}"
            ) from exc

    uidvalidity: Optional[int] = None
    raw_uidvalidity = data.get("uidvalidity")
    if raw_uidvalidity is not None:
        try:
            uidvalidity = int(raw_uidvalidity)
        except (TypeError, ValueError) as exc:
            raise StateError(
                f"Некорректный uidvalidity в {state_file}: {raw_uidvalidity!r}"
            ) from exc

    return BotState(seen_uids=seen_uids, uidvalidity=uidvalidity)


def save_state_atomic(state_file: Path, state: BotState) -> None:
    """Атомарно сохранить state.json (временный файл + fsync + os.replace)."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "uidvalidity": state.uidvalidity,
        "seen_uids": sorted(state.seen_uids),
    }
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{state_file.name}.",
        suffix=".tmp",
        dir=str(state_file.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(serialized)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, state_file)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def select_new_uids(all_unseen_uids: Sequence[int], seen_uids: set[int]) -> list[int]:
    """Вернуть отсортированные уникальные UID, которых ещё нет в seen_uids."""
    return sorted({uid for uid in all_unseen_uids if uid not in seen_uids})


def _extract_uidvalidity(conn: imaplib.IMAP4_SSL) -> Optional[int]:
    _, data = conn.response("UIDVALIDITY")
    if not data or data[0] is None:
        return None
    raw = data[0].decode("ascii", errors="ignore").strip() if isinstance(data[0], bytes) else str(data[0]).strip()
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_uid_search_response(data: Sequence[Any]) -> list[int]:
    uids: list[int] = []
    if not data:
        return uids
    for part in data:
        if not part:
            continue
        text = part.decode("ascii", errors="ignore") if isinstance(part, (bytes, bytearray)) else str(part)
        for token in text.split():
            if token.isdigit():
                uids.append(int(token))
    return sorted(set(uids))


def _extract_header_bytes(fetch_data: Sequence[Any]) -> Optional[bytes]:
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def open_imap_connection(config: Config) -> tuple[imaplib.IMAP4_SSL, Optional[int]]:
    """Подключиться по IMAP4_SSL с проверкой сертификата и выбрать папку readonly."""
    ssl_context = build_imap_ssl_context(config.ssl_cert_file)
    conn = imaplib.IMAP4_SSL(
        host=config.imap_host,
        port=config.imap_port,
        ssl_context=ssl_context,
        timeout=IMAP_TIMEOUT_SEC,
    )
    try:
        conn.login(config.imap_user, config.imap_pass)
        status, select_data = conn.select(config.imap_mailbox, readonly=True)
        if status != "OK":
            raise imaplib.IMAP4.error(
                f"Не удалось открыть папку {config.imap_mailbox!r}: {status} {select_data!r}"
            )
        uidvalidity = _extract_uidvalidity(conn)
        return conn, uidvalidity
    except Exception:
        close_imap_connection(conn)
        raise


def close_imap_connection(conn: imaplib.IMAP4_SSL) -> None:
    """Корректно завершить IMAP-сессию без падения при оборванном сокете."""
    try:
        conn.logout()
    except Exception:
        try:
            conn.shutdown()
        except Exception:
            pass


def fetch_unseen_uids(conn: imaplib.IMAP4_SSL) -> list[int]:
    """Получить список UID непрочитанных писем (UNSEEN)."""
    status, data = conn.uid("SEARCH", None, "UNSEEN")
    if status != "OK":
        raise imaplib.IMAP4.error(f"Ошибка IMAP UID SEARCH UNSEEN: {status} {data!r}")
    return _parse_uid_search_response(data)


def fetch_email_headers(conn: imaplib.IMAP4_SSL, uid: int) -> Optional[EmailHeaderInfo]:
    """Загрузить заголовки письма через BODY.PEEK, не помечая его прочитанным."""
    status, data = conn.uid("FETCH", str(uid), HEADER_FETCH_QUERY)
    if status != "OK":
        raise imaplib.IMAP4.error(
            f"Ошибка IMAP UID FETCH для UID {uid}: {status} {data!r}"
        )
    if not data:
        return None
    raw_headers = _extract_header_bytes(data)
    if raw_headers is None:
        return None
    return parse_email_headers(uid, raw_headers)


def _telegram_api_request(
    token: str,
    method: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    timeout: int = TELEGRAM_TIMEOUT_SEC,
    max_retries: int = 3,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Выполнить запрос к Telegram Bot API с обработкой 429 и временных сбоев."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    data_bytes: Optional[bytes] = None
    headers: dict[str, str] = {}
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    ssl_context = ssl.create_default_context()

    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(url, data=data_bytes, headers=headers)
        try:
            with urllib.request.urlopen(
                req, timeout=timeout, context=ssl_context
            ) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            description = f"HTTP {exc.code}"
            retry_after: Optional[int] = None
            try:
                parsed = json.loads(body) if body else {}
                if isinstance(parsed, dict):
                    if parsed.get("description"):
                        description = f"HTTP {exc.code}: {parsed['description']}"
                    params = parsed.get("parameters")
                    if isinstance(params, dict) and params.get("retry_after") is not None:
                        retry_after = int(params["retry_after"])
            except (ValueError, TypeError):
                pass

            if exc.code == 429 and attempt < max_retries:
                wait_sec = min(max(retry_after or 5, 1), 120)
                logger.warning(
                    "Лимит Telegram API (429), повтор %d/%d через %d с (%s).",
                    attempt,
                    max_retries,
                    wait_sec,
                    description,
                )
                sleep_fn(wait_sec)
                continue

            if 500 <= exc.code < 600 and attempt < max_retries:
                wait_sec = min(2 ** attempt, 30)
                logger.warning(
                    "Временная ошибка Telegram API, повтор %d/%d через %d с (%s).",
                    attempt,
                    max_retries,
                    wait_sec,
                    description,
                )
                sleep_fn(wait_sec)
                continue

            raise TelegramAPIError(
                f"Ошибка Telegram API ({method}): {description}",
                status_code=exc.code,
            ) from None
        except ssl.SSLError as exc:
            raise TelegramAPIError(
                format_tls_error_message(exc, "api.telegram.org", 443)
            ) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            if attempt < max_retries:
                wait_sec = min(2 ** attempt, 30)
                logger.warning(
                    "Сетевая ошибка Telegram API (%s), повтор %d/%d через %d с.",
                    exc,
                    attempt,
                    max_retries,
                    wait_sec,
                )
                sleep_fn(wait_sec)
                continue
            raise TelegramAPIError(
                f"Сетевая ошибка Telegram API ({method}): {exc}"
            ) from None

        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise TelegramAPIError(
                f"Некорректный JSON от Telegram API ({method}): {exc}"
            ) from None

        if not isinstance(parsed, dict) or not parsed.get("ok"):
            desc = (
                parsed.get("description", "unknown error")
                if isinstance(parsed, dict)
                else "unexpected response"
            )
            raise TelegramAPIError(f"Telegram API вернул ok=false ({method}): {desc}")

        return parsed

    raise TelegramAPIError(f"Не удалось выполнить запрос Telegram API ({method}).")


def send_telegram_message(
    token: str,
    chat_id: str,
    text: str,
    *,
    timeout: int = TELEGRAM_TIMEOUT_SEC,
    max_retries: int = 3,
) -> None:
    """Отправить HTML-сообщение в указанный Telegram-чат."""
    _telegram_api_request(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=timeout,
        max_retries=max_retries,
    )


def verify_telegram_token(token: str) -> str:
    """Проверить токен бота через getMe и вернуть username."""
    resp = _telegram_api_request(token, "getMe", timeout=15, max_retries=2)
    result = resp.get("result")
    if isinstance(result, dict):
        username = result.get("username") or result.get("first_name") or "bot"
        return str(username)
    return "bot"


def _check_once_attempt(config: Config, *, dry_run: bool = False) -> int:
    """Одна попытка цикла проверки почты."""
    state = load_state(config.state_file)
    is_first_run = state is None
    if state is None:
        state = BotState()

    conn: Optional[imaplib.IMAP4_SSL] = None
    try:
        conn, uidvalidity = open_imap_connection(config)
        unseen_uids = fetch_unseen_uids(conn)

        if (
            not is_first_run
            and state.uidvalidity is not None
            and uidvalidity is not None
            and state.uidvalidity != uidvalidity
        ):
            logger.warning(
                "UIDVALIDITY изменился (%s -> %s). Сбрасываем seen_uids.",
                state.uidvalidity,
                uidvalidity,
            )
            state.seen_uids.clear()
            is_first_run = True

        state.uidvalidity = uidvalidity

        if is_first_run and config.init_skip_existing:
            if dry_run:
                logger.info(
                    "[dry-run] Первый запуск с INIT_SKIP_EXISTING=true: "
                    "было бы пропущено %d непрочитанных писем (state.json не изменён).",
                    len(unseen_uids),
                )
                return 0
            state.seen_uids.update(unseen_uids)
            save_state_atomic(config.state_file, state)
            logger.info(
                "Первый запуск: пропущено %d существующих непрочитанных писем, "
                "сохранено в %s.",
                len(unseen_uids),
                config.state_file,
            )
            return 0

        new_uids = select_new_uids(unseen_uids, state.seen_uids)
        if not new_uids:
            logger.info("Новых писем нет (всего UNSEEN: %d).", len(unseen_uids))
            if not dry_run and not config.state_file.exists():
                save_state_atomic(config.state_file, state)
            return 0

        logger.info("Найдено новых непрочитанных писем: %d.", len(new_uids))
        processed = 0

        for idx, uid in enumerate(new_uids):
            info = fetch_email_headers(conn, uid)
            if info is None:
                logger.warning("Не удалось получить заголовки для UID %d.", uid)
                continue

            message_text = format_telegram_message(info)

            if dry_run:
                print(f"--- [dry-run] UID {uid} ---")
                print(message_text)
                print()
                processed += 1
                continue

            try:
                send_telegram_message(
                    config.tg_bot_token,
                    config.tg_chat_id,
                    message_text,
                )
            except TelegramAPIError as exc:
                logger.error(
                    "Не удалось отправить уведомление для UID %d: %s "
                    "(будет повторная попытка в следующем цикле).",
                    uid,
                    exc,
                )
                continue

            state.seen_uids.add(uid)
            save_state_atomic(config.state_file, state)
            processed += 1
            logger.info("Отправлено уведомление для UID %d (%s).", uid, info.subject)

            if idx + 1 < len(new_uids):
                time.sleep(0.3)

        return processed
    finally:
        if conn is not None:
            close_imap_connection(conn)


def check_once(
    config: Config,
    *,
    dry_run: bool = False,
    max_attempts: int = IMAP_MAX_ATTEMPTS,
    retry_delay_sec: float = IMAP_RETRY_DELAY_SEC,
) -> int:
    """Выполнить цикл проверки с повтором при временном таймауте/обрыве IMAP."""
    attempts = max(1, max_attempts)
    for attempt in range(1, attempts + 1):
        try:
            return _check_once_attempt(config, dry_run=dry_run)
        except (ssl.SSLError, FileNotFoundError):
            raise
        except (TimeoutError, socket.timeout, ConnectionError, imaplib.IMAP4.abort) as exc:
            if attempt >= attempts:
                raise
            logger.warning(
                "Временная ошибка IMAP/сети (%s), повтор %d/%d через %.0f с.",
                exc,
                attempt,
                attempts,
                retry_delay_sec,
            )
            time.sleep(retry_delay_sec)
    return 0


def run_check_connection(config: Config) -> int:
    """Проверить TLS, IMAP-вход и Telegram Bot API без изменений состояния."""
    ok = True
    conn: Optional[imaplib.IMAP4_SSL] = None
    try:
        conn, uidvalidity = open_imap_connection(config)
        unseen_uids = fetch_unseen_uids(conn)
        logger.info(
            "IMAP OK: %s:%d, папка=%s, UIDVALIDITY=%s, UNSEEN=%d.",
            config.imap_host,
            config.imap_port,
            config.imap_mailbox,
            uidvalidity,
            len(unseen_uids),
        )
    except (ssl.SSLError, FileNotFoundError) as exc:
        logger.error(
            "%s",
            format_tls_error_message(
                exc, config.imap_host, config.imap_port, config.ssl_cert_file
            ),
        )
        ok = False
    except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
        logger.error("IMAP ошибка: %s", exc)
        ok = False
    finally:
        if conn is not None:
            close_imap_connection(conn)

    if config.tg_bot_token:
        try:
            bot_name = verify_telegram_token(config.tg_bot_token)
            logger.info("Telegram Bot API OK: @%s.", bot_name)
        except TelegramAPIError as exc:
            logger.error("Telegram ошибка: %s", exc)
            ok = False
    else:
        logger.warning("TG_BOT_TOKEN не задан — проверка Telegram пропущена.")

    return 0 if ok else 1


def _handle_cycle_exception(exc: BaseException, config: Config) -> None:
    if isinstance(exc, (ssl.SSLError, FileNotFoundError)):
        logger.error(
            "%s",
            format_tls_error_message(
                exc, config.imap_host, config.imap_port, config.ssl_cert_file
            ),
        )
    elif isinstance(exc, (imaplib.IMAP4.abort, imaplib.IMAP4.error)):
        logger.error("Ошибка IMAP: %s", exc)
    elif isinstance(exc, (TimeoutError, socket.timeout, ConnectionError, OSError)):
        logger.error("Сетевая ошибка: %s", exc)
    elif isinstance(exc, StateError):
        logger.error("Ошибка состояния: %s", exc)
    elif isinstance(exc, TelegramAPIError):
        logger.error("Ошибка Telegram API: %s", exc)
    else:
        logger.exception("Непредвиденная ошибка в цикле опроса: %s", exc)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Telegram-бот уведомлений о новых письмах mail.spbstu.ru (IMAP)."
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help="Путь к .env файлу (по умолчанию .env рядом с bot.py).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="Выполнить один цикл проверки и завершиться.",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Подключиться к IMAP и вывести уведомления в консоль без отправки в Telegram и без записи state.json.",
    )
    mode.add_argument(
        "--check-connection",
        action="store_true",
        help="Проверить TLS/IMAP-подключение и Telegram-токен без отправки писем и без записи state.json.",
    )
    return parser.parse_args(argv)


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    setup_logging()
    args = parse_args(argv)

    require_telegram = not (args.dry_run or args.check_connection)
    try:
        config = load_config(
            env_file=args.env_file,
            require_telegram=require_telegram,
            require_imap_creds=True,
        )
    except ConfigError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        return 2

    if args.check_connection:
        return run_check_connection(config)

    if args.dry_run or args.once:
        try:
            check_once(config, dry_run=args.dry_run)
            return 0
        except Exception as exc:
            _handle_cycle_exception(exc, config)
            return 1

    stop_event = threading.Event()

    def _request_stop(signum: int, _frame: Any) -> None:
        logger.info("Получен сигнал %d, завершаем работу...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    logger.info(
        "Запуск мониторинга %s:%d (папка=%s, интервал=%d с, INIT_SKIP_EXISTING=%s).",
        config.imap_host,
        config.imap_port,
        config.imap_mailbox,
        config.check_interval_sec,
        config.init_skip_existing,
    )

    while not stop_event.is_set():
        try:
            check_once(config, dry_run=False)
        except Exception as exc:
            _handle_cycle_exception(exc, config)

        stop_event.wait(config.check_interval_sec)

    logger.info("Бот остановлен.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
