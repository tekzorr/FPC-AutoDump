# 🧩 AutoDump (`v1.0.0`)

Плагин для **[FunPay Cardinal](https://github.com/sidor0912/FunPayCardinal)** (`v0.1.17+`) · FunPay Cardinal Plugin

> **Автор:** [@tekzorr](https://t.me/tekzorr)  
> **Канал с бесплатными плагинами и обновами:** [@tekzorr_fpc](https://t.me/tekzorr_fpc)  
> **Telegram-бот со всеми плагинами:** [@tekzorr_fpc_bot](https://t.me/tekzorr_fpc_bot)

Автодемпинг цен FunPay с минимальным порогом и мониторингом конкурентов.

Открытый `.py` плагин для FunPay Cardinal, MIT.

---

## ⚙️ Возможности

- Настройка минимальной допустимой цены и конкурентов.
- Проверка рынка перед изменением цены; при неизвестном состоянии изменение пропускается.

## 🛠 Управление в Telegram

Команды: `/autodump`.

Требуется доступ к FunPay; проверь лимиты цены на тестовом лоте.

## 📥 Установка

### Способ 1 — через Telegram-бота Cardinal
1. Скачай файл `AutoDump.py` из этого репозитория (или в боте [@tekzorr_fpc_bot](https://t.me/tekzorr_fpc_bot)).
2. Открой `/plugins` → **«➕ Добавить плагин»** и отправь файл.
3. Перезапусти Cardinal командой `/restart`.

### Способ 2 — одной командой на VPS / Linux
```bash
wget https://raw.githubusercontent.com/tekzorr/FPC-AutoDump/main/AutoDump.py -O plugins/AutoDump.py
```

---

## 🧪 Проверка

Исходник совпадает с файлом действующего каталога Tekzorr; синтаксис и исправления проверены офлайн. Реальные покупки, возвраты, внешние API и действия в рабочем Cardinal не проверялись.

## 🔗 Ресурсы Tekzorr Hub

- 📢 **Канал с релизами:** https://t.me/tekzorr_fpc
- 🤖 **Каталог бесплатных плагинов:** https://t.me/tekzorr_fpc_bot
- 👤 **Связь с автором:** https://t.me/tekzorr
- 📦 **Общая коллекция:** https://github.com/tekzorr/FunPayCardinal-Plugins
