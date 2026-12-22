#!/usr/bin/env python3
"""Модульные тесты с мок-данными для spbstu-mail-bot."""

from __future__ import annotations

import base64
import email.header
import email.utils
import io
import json
import os
import socket
import ssl
import tempfile
import unittest
import urllib.error
from datetime import timezone
from pathlib import Path
from unittest import mock

import bot


def _encode_b(text: str, charset: str) -> str:
    payload = base64.b64encode(text.encode(charset)).decode("ascii")
    return f"=?{charset}?B?{payload}?="


class FakeIMAP:
    """Минимальная имитация imaplib.IMAP4_SSL для проверки логики check_once."""

    def __init__(
        self,
        unseen_uids: list[int],
        headers_by_uid: dict[int, bytes],
        uidvalidity: int = 42,
    ) -> None:
        self.unseen_uids = unseen_uids
        self.headers_by_uid = headers_by_uid
        self.uidvalidity = uidvalidity
        self.selected_readonly: list[tuple[str, bool]] = []
        self.fetch_queries: list[tuple[str, str]] = []
        self.logged_out = False

    def select(self, mailbox: str, readonly: bool = False):
        self.selected_readonly.append((mailbox, readonly))
        return "OK", [b"10"]

    def response(self, code: str):
        if code == "UIDVALIDITY":
            return code, [str(self.uidvalidity).encode("ascii")]
        return code, [None]

    def uid(self, command: str, *args: str):
        cmd = command.upper()
        if cmd == "SEARCH":
            joined = " ".join(str(u) for u in self.unseen_uids).encode("ascii")
            return "OK", [joined]
        if cmd == "FETCH":
            uid_str, query = args[0], args[1]
            self.fetch_queries.append((uid_str, query))
            raw = self.headers_by_uid.get(int(uid_str))
            if raw is None:
                return "OK", [None]
            return "OK", [(f"{uid_str} (BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {{{len(raw)}}}".encode("ascii"), raw), b")"]
        raise AssertionError(f"Unexpected IMAP command: {command} {args}")

    def logout(self):
        self.logged_out = True


class HeaderDecodingTests(unittest.TestCase):
    def test_decode_utf8_base64_and_cp1251_and_koi8r(self) -> None:
        subj_utf8 = _encode_b("Расписание экзаменов в СПбПУ", "utf-8")
        subj_cp1251 = _encode_b("Приказ о стипендии № 123", "windows-1251")
        subj_koi8r = _encode_b("Уведомление от деканата", "koi8-r")

        self.assertEqual(bot.decode_mime_header(subj_utf8), "Расписание экзаменов в СПбПУ")
        self.assertEqual(bot.decode_mime_header(subj_cp1251), "Приказ о стипендии № 123")
        self.assertEqual(bot.decode_mime_header(subj_koi8r), "Уведомление от деканата")

    def test_decode_folded_mixed_header(self) -> None:
        h = email.header.Header()
        h.append("Важно: ", "utf-8")
        h.append("сессия 2026 ", "utf-8")
        h.append("(группа 3530901)", "ascii")
        folded = h.encode(maxlinelen=35)
        self.assertEqual(bot.decode_mime_header(folded), "Важно: сессия 2026 (группа 3530901)")

    def test_decode_unknown_charset_fallback(self) -> None:
        raw = f"=?x-no-such-charset?B?{base64.b64encode('Тест'.encode('utf-8')).decode('ascii')}?="
        self.assertEqual(bot.decode_mime_header(raw), "Тест")

    def test_parse_email_headers_and_format_telegram_message(self) -> None:
        sender_name = _encode_b("Деканат ИКНК", "utf-8")
        subject = _encode_b("Срочно: <зачёт> & документы", "utf-8")
        raw = (
            f"From: {sender_name} <dekanat@spbstu.ru>\r\n"
            f"Subject: {subject}\r\n"
            "Date: Mon, 21 Dec 2026 14:30:00 +0300\r\n"
            "\r\n"
        ).encode("ascii")

        info = bot.parse_email_headers(101, raw, target_tz=timezone.utc)
        self.assertEqual(info.uid, 101)
        self.assertEqual(info.sender, "Деканат ИКНК <dekanat@spbstu.ru>")
        self.assertEqual(info.subject, "Срочно: <зачёт> & документы")
        self.assertEqual(info.date, "21.12.2026 11:30 +0000")

        msg = bot.format_telegram_message(info)
        self.assertIn("<b>Новое письмо (СПбПУ)</b>", msg)
        self.assertIn("Деканат ИКНК &lt;dekanat@spbstu.ru&gt;", msg)
        self.assertIn("Срочно: &lt;зачёт&gt; &amp; документы", msg)
        self.assertIn("21.12.2026 11:30 +0000", msg)
        self.assertNotIn("вложение", msg.lower())

    def test_missing_subject_and_invalid_date(self) -> None:
        raw = b"From: noreply@spbstu.ru\r\nDate: not-a-date\r\n\r\n"
        info = bot.parse_email_headers(5, raw)
        self.assertEqual(info.sender, "noreply@spbstu.ru")
        self.assertEqual(info.subject, "(без темы)")
        self.assertEqual(info.date, "not-a-date")


class StateAndDeduplicationTests(unittest.TestCase):
    def test_select_new_uids(self) -> None:
        self.assertEqual(bot.select_new_uids([15, 3, 7, 15, 10], {3, 10}), [7, 15])

    def test_atomic_save_and_load_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            self.assertIsNone(bot.load_state(state_path))

            state = bot.BotState(seen_uids={10, 2, 7}, uidvalidity=999)
            bot.save_state_atomic(state_path, state)

            # Убеждаемся, что временных файлов не осталось
            files = list(Path(tmpdir).iterdir())
            self.assertEqual([f.name for f in files], ["state.json"])

            loaded = bot.load_state(state_path)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.seen_uids, {2, 7, 10})
            self.assertEqual(loaded.uidvalidity, 999)

    def test_corrupted_state_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            state_path.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(bot.StateError):
                bot.load_state(state_path)


class CheckOnceFlowTests(unittest.TestCase):
    def _make_config(self, state_file: Path, *, init_skip_existing: bool = True) -> bot.Config:
        return bot.Config(
            imap_host="mail.spbstu.ru",
            imap_port=993,
            imap_user="student@spbstu.ru",
            imap_pass="secret",
            imap_mailbox="INBOX",
            tg_bot_token="123:FAKE_TOKEN",
            tg_chat_id="456",
            check_interval_sec=300,
            init_skip_existing=init_skip_existing,
            state_file=state_file,
            ssl_cert_file=None,
        )

    def _make_header(self, sender: str, subject: str, date_str: str) -> bytes:
        return (
            f"From: {_encode_b(sender, 'utf-8')} <user@spbstu.ru>\r\n"
            f"Subject: {_encode_b(subject, 'utf-8')}\r\n"
            f"Date: {date_str}\r\n\r\n"
        ).encode("ascii")

    def test_init_skip_existing_then_notify_only_new_with_body_peek(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            cfg = self._make_config(state_path, init_skip_existing=True)

            headers = {
                1: self._make_header("Преподаватель", "Старое письмо", "Sun, 20 Dec 2026 10:00:00 +0300"),
                2: self._make_header("Деканат", "Новое письмо 1", "Mon, 21 Dec 2026 12:00:00 +0300"),
                3: self._make_header("Кафедра", "Новое письмо 2", "Mon, 21 Dec 2026 12:05:00 +0300"),
            }

            sent: list[str] = []

            # Первый запуск: старый UID 1 должен быть пропущен
            imap1 = FakeIMAP([1], headers, uidvalidity=100)
            with mock.patch.object(bot, "open_imap_connection", return_value=(imap1, 100)):
                with mock.patch.object(bot, "send_telegram_message", side_effect=lambda t, c, m: sent.append(m)):
                    count = bot.check_once(cfg)
            self.assertEqual(count, 0)
            self.assertEqual(sent, [])
            self.assertTrue(imap1.logged_out)
            state1 = bot.load_state(state_path)
            assert state1 is not None
            self.assertEqual(state1.seen_uids, {1})

            # Второй запуск: приходят UID 2 и 3; для UID 2 отправка падает (должен остаться непросмотренным)
            imap2 = FakeIMAP([1, 2, 3], headers, uidvalidity=100)

            def flaky_send(_token: str, _chat_id: str, text: str) -> None:
                if "Новое письмо 1" in text:
                    raise bot.TelegramAPIError("temporary fail")
                sent.append(text)

            with mock.patch.object(bot, "open_imap_connection", return_value=(imap2, 100)):
                with mock.patch.object(bot, "send_telegram_message", side_effect=flaky_send):
                    with mock.patch.object(bot.time, "sleep"):
                        count2 = bot.check_once(cfg)

            self.assertEqual(count2, 1)
            self.assertEqual(len(sent), 1)
            self.assertIn("Новое письмо 2", sent[0])
            self.assertNotIn("Старое письмо", sent[0])
            # Проверяем использование BODY.PEEK
            for _uid, query in imap2.fetch_queries:
                self.assertEqual(query, bot.HEADER_FETCH_QUERY)
                self.assertIn("BODY.PEEK", query)

            state2 = bot.load_state(state_path)
            assert state2 is not None
            self.assertEqual(state2.seen_uids, {1, 3})

            # Третий запуск: UID 2 досылается, а UID 1 и 3 не дублируются
            imap3 = FakeIMAP([1, 2, 3], headers, uidvalidity=100)
            with mock.patch.object(bot, "open_imap_connection", return_value=(imap3, 100)):
                with mock.patch.object(bot, "send_telegram_message", side_effect=lambda t, c, m: sent.append(m)):
                    count3 = bot.check_once(cfg)

            self.assertEqual(count3, 1)
            self.assertEqual(len(sent), 2)
            self.assertIn("Новое письмо 1", sent[1])
            state3 = bot.load_state(state_path)
            assert state3 is not None
            self.assertEqual(state3.seen_uids, {1, 2, 3})

    def test_dry_run_does_not_modify_state_or_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            cfg = self._make_config(state_path, init_skip_existing=False)
            headers = {
                7: self._make_header("СПбПУ", "Тестовая тема", "Mon, 21 Dec 2026 15:00:00 +0300")
            }
            imap = FakeIMAP([7], headers, uidvalidity=55)
            buf = io.StringIO()
            with mock.patch.object(bot, "open_imap_connection", return_value=(imap, 55)):
                with mock.patch.object(bot, "send_telegram_message") as mock_send:
                    with mock.patch("sys.stdout", buf):
                        count = bot.check_once(cfg, dry_run=True)

            self.assertEqual(count, 1)
            mock_send.assert_not_called()
            self.assertFalse(state_path.exists())
            self.assertIn("Тестовая тема", buf.getvalue())
            self.assertEqual(imap.fetch_queries, [("7", bot.HEADER_FETCH_QUERY)])

    def test_retries_on_transient_socket_timeout_and_does_not_retry_ssl(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            cfg = self._make_config(state_path, init_skip_existing=False)
            imap = FakeIMAP([], {}, uidvalidity=55)

            with mock.patch.object(
                bot,
                "open_imap_connection",
                side_effect=[socket.timeout("The read operation timed out"), (imap, 55)],
            ) as mock_open:
                with mock.patch.object(bot.time, "sleep") as mock_sleep:
                    count = bot.check_once(cfg, max_attempts=2, retry_delay_sec=1)

            self.assertEqual(count, 0)
            self.assertEqual(mock_open.call_count, 2)
            mock_sleep.assert_called_once_with(1)

            # Ошибка TLS не должна повторяться
            ssl_err = ssl.SSLCertVerificationError(1, "cert verify failed")
            with mock.patch.object(bot, "open_imap_connection", side_effect=ssl_err) as mock_ssl:
                with self.assertRaises(ssl.SSLError):
                    bot.check_once(cfg, max_attempts=2, retry_delay_sec=1)
            self.assertEqual(mock_ssl.call_count, 1)


class TLSErrorAndConfigTests(unittest.TestCase):
    def test_tls_diagnostic_message(self) -> None:
        exc = ssl.SSLCertVerificationError(1, "self-signed certificate in certificate chain")
        msg = bot.format_tls_error_message(exc, "mail.spbstu.ru", 993, None)
        self.assertIn("mail.spbstu.ru:993", msg)
        self.assertIn("SSL_CERT_FILE", msg)
        self.assertIn("НЕ отключена", msg)
        self.assertIn("openssl s_client", msg)

    def test_missing_ssl_cert_file_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            bot.build_imap_ssl_context("/nonexistent/path/ca-bundle.pem")

    def test_env_loading_does_not_pollute_os_environ(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                "IMAP_USER=u@spbstu.ru\n"
                "IMAP_PASS=p\n"
                "TG_BOT_TOKEN=tok\n"
                "TG_CHAT_ID=123\n"
                "SSL_CERT_FILE=/tmp/custom-ca.pem\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = bot.load_config(env_file=env_path)
                self.assertEqual(cfg.ssl_cert_file, "/tmp/custom-ca.pem")
                self.assertNotIn("SSL_CERT_FILE", os.environ)

    def test_telegram_429_retries_and_redacts_token(self) -> None:
        token = "999999:SUPER_SECRET_TOKEN"
        err_body = json.dumps(
            {
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests: retry after 1",
                "parameters": {"retry_after": 1},
            }
        ).encode("utf-8")
        http_err = urllib.error.HTTPError(
            url=f"https://api.telegram.org/bot{token}/sendMessage",
            code=429,
            msg="Too Many Requests",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(err_body),
        )

        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value.read.return_value = b'{"ok": true, "result": {}}'
        ok_resp.__exit__.return_value = False

        sleeps: list[int] = []
        with mock.patch("urllib.request.urlopen", side_effect=[http_err, ok_resp]):
            res = bot._telegram_api_request(
                token,
                "sendMessage",
                {"chat_id": "1", "text": "hi"},
                max_retries=2,
                sleep_fn=sleeps.append,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(sleeps, [1])

        # Теперь постоянная ошибка 401 — токен не должен попасть в текст исключения
        unauth = urllib.error.HTTPError(
            url=f"https://api.telegram.org/bot{token}/sendMessage",
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"ok": false, "description": "Unauthorized"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=unauth):
            with self.assertRaises(bot.TelegramAPIError) as ctx:
                bot._telegram_api_request(token, "sendMessage", {"chat_id": "1", "text": "hi"})
        self.assertNotIn(token, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
