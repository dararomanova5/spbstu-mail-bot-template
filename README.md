# Почта СПбПУ → Telegram (личный бот 24/7)

Бесплатный шаблон личного Telegram-бота, который проверяет студенческую почту СПбПУ (`mail.spbstu.ru`) и присылает уведомления о новых письмах прямо на телефон (отправитель, тема, дата — без тела письма и вложений).

- **Каждый студент использует свою копию** — ваши логин и пароль хранятся только в секретах **вашего** приватного GitHub-репозитория и никуда не передаются.
- **Работает 24/7 бесплатно** на GitHub Actions (без VPS и без постоянно включённого компьютера).
- **Не помечает письма прочитанными** на сервере (`readonly=True` и `BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)]`).
- Корректно декодирует кириллицу (RFC 2047) и не дублирует уведомления (хранит только числовые UID в отдельной ветке `state`).

---

## Быстрая настройка за 5 минут (GitHub Actions)

### Шаг 1. Создайте свою приватную копию

1. Нажмите зелёную кнопку **Use this template → Create a new repository** вверху этой страницы.
2. Дайте любое имя (например, `my-spbstu-mail-bot`).
3. Выберите **Private** (приватный репозиторий) и нажмите **Create repository**.

> Внимание: не делайте свою рабочую копию публичной.

### Шаг 2. Создайте своего Telegram-бота и узнайте свой ID

1. Откройте в Telegram **`@BotFather`**, отправьте `/newbot` и следуйте подсказкам.
   Сохраните полученный токен (вида `123456789:AAF...`) — это **`TG_BOT_TOKEN`**.
2. Откройте чат со **своим новым ботом** и обязательно нажмите **Start** (`/start`) — иначе бот не сможет писать вам первым.
3. Откройте **`@userinfobot`**, нажмите **Start** и скопируйте число из строки **`Id:`** — это **`TG_CHAT_ID`**.

> **Частая ошибка:** `TG_CHAT_ID` — это **ваш личный ID**, а **не** цифры в начале `TG_BOT_TOKEN` (иначе Telegram вернёт ошибку `HTTP 403: the bot can't send messages to the bot`).

### Шаг 3. Добавьте 4 секрета в GitHub

В **вашем новом приватном репозитории** откройте:

**Settings →** прокрутите левое меню вниз до блока **Security** → **Secrets and variables → Actions** → кнопка **New repository secret**.

*(Не перепутайте с верхним пунктом `Actions` в меню Settings — секреты находятся именно внутри `Secrets and variables → Actions`.)*

Добавьте по очереди 4 секрета (только значения, без кавычек и лишних пробелов):

| Name | Secret (значение) |
| --- | --- |
| `IMAP_USER` | ваш логин почты СПбПУ |
| `IMAP_PASS` | ваш пароль от почты СПбПУ (или пароль приложения, если включена 2FA) |
| `TG_BOT_TOKEN` | токен бота от `@BotFather` |
| `TG_CHAT_ID` | ваш личный числовой ID от `@userinfobot` |

*(В **Settings → Actions → General** можно оставить значение по умолчанию — права на запись ветки `state` уже прописаны в файле `.github/workflows/check-mail.yml`.)*

### Шаг 4. Первый запуск и проверка

1. Откройте вкладку **Actions** (вверху репозитория) → **Check SPbPU Mail** → зелёная кнопка **Run workflow**.
2. Сначала выберите режим **`check-connection`** и нажмите **Run workflow**:
   - должно стать зелёным (✅) за ~20–30 секунд;
   - в логе шага **Run bot** должны быть строки `IMAP OK` и `Telegram Bot API OK`.
3. Затем снова нажмите **Run workflow**, выберите режим **`once`** и запустите:
   - при первом запуске бот запомнит текущие непрочитанные письма (чтобы не завалить вас старыми уведомлениями) и создаст ветку **`state`** с файлом `state.json`.
4. Проверьте живую работу: отправьте себе тестовое письмо на почту СПбПУ — через 5–15 минут придёт уведомление в вашего Telegram-бота!

### Что стоит знать про GitHub Actions
- Расписание `*/5 * * * *` на бесплатном тарифе обычно срабатывает каждые **5–15 минут**.
- Если в репозитории **60 дней** не было коммитов (например, летом без новых писем), GitHub автоматически приостанавливает расписание — просто откройте вкладку **Actions** и нажмите **Enable workflow**.
- По желанию можно менять настройки через **Settings → Secrets and variables → Actions → Variables**:
  - `IMAP_HOST` (по умолчанию `mail.spbstu.ru`)
  - `IMAP_PORT` (по умолчанию `993`)
  - `IMAP_MAILBOX` (по умолчанию `INBOX`)
  - `INIT_SKIP_EXISTING` (по умолчанию `true`)

---

## Частые ошибки

- **`HTTP 403: Forbidden: the bot can't send messages to the bot`**
  В `TG_CHAT_ID` указан ID бота, а не ваш личный ID. Возьмите `Id:` из `@userinfobot`.
- **`HTTP 403: Forbidden: bot was blocked by the user` или `chat not found`**
  Вы не нажали `/start` в чате со своим новым ботом.
- **`AUTHENTICATIONFAILED` / ошибка входа IMAP**
  Проверьте `IMAP_USER` и `IMAP_PASS` в GitHub Secrets (без пробелов по краям).
- **Ошибка проверки TLS-сертификата**
  Проверка TLS **не отключается** в целях безопасности. При локальном запуске укажите проверенный CA-бандл через `SSL_CERT_FILE=/path/to/ca-bundle.pem` в `.env`.

---

## Локальный запуск (по желанию, вместо GitHub Actions)

### macOS / Linux

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# заполните IMAP_USER, IMAP_PASS, TG_BOT_TOKEN, TG_CHAT_ID в .env

# Проверка подключения
python bot.py --check-connection

# Тестовый вывод без отправки в Telegram и без записи state.json
python bot.py --dry-run

# Непрерывный запуск
python bot.py
```

### Фоновый запуск на macOS (`launchd`)

Скопируйте `ru.spbstu.mailbot.plist.example` в `~/Library/LaunchAgents/ru.spbstu.mailbot.plist`, замените `/PATH/TO/spbstu-mail-bot` на полный путь к вашей папке проекта и запустите:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ru.spbstu.mailbot.plist
```

### Фоновый запуск на Linux/VPS (`systemd`)

Создайте `/etc/systemd/system/spbstu-mail-bot.service`:

```ini
[Unit]
Description=SPbPU Mail Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=YOUR_USER
WorkingDirectory=/path/to/spbstu-mail-bot
ExecStart=/path/to/spbstu-mail-bot/venv/bin/python /path/to/spbstu-mail-bot/bot.py
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
```

Активация:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now spbstu-mail-bot
sudo journalctl -u spbstu-mail-bot -f
```

## Тесты

```bash
python3 -m unittest -v test_bot.py
```

## Безопасность

- Никогда не коммитьте `.env`, `state.json`, `bot.log` и `venv/` (они уже добавлены в `.gitignore`).
- Не передавайте никому свой пароль от почты СПбПУ и `TG_BOT_TOKEN`.
- Проверка TLS включена всегда и не отключается по умолчанию.
