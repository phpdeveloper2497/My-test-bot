# Telegram Quiz Bot (Fayldan ommaviy test yuklovchi)

## Imkoniyatlari
- `.txt` va `.docx` (Word) fayllardan testlarni bir martada yuklash
- 3 xil javob kaliti formatini avtomatik tanish:
  1. Variant yonida `*` belgisi (`C) Fekal-oral *`)
  2. Fayl oxirida matnli kalit (`1-C, 2-B, ...`)
  3. Fayl oxirida jadval ko'rinishidagi kalit (`| 1. A | 21. A | ...` yoki Word jadvali)
- **Savollarni aralashtirish** va **javob variantlarini aralashtirish** (QuizBot kabi)
- Savollar sonini tanlash (`Hammasi`, `25 ta`, `50 ta`, `100 ta`)
- 2 xil rejim: **Inline tugmalar** (uzun matnlar kesilmaydi) va **Quiz Poll** (Telegramning rasmiy quiz polli)
- Test oxirida natija va xato qilingan savollar tahlili

## Ishga tushirish
1. Telegramda `@BotFather` orqali yangi bot oching va token oling.
2. `.env.example` faylidan nusxa olib `.env` yarating va `BOT_TOKEN` ni yozing:
   ```bash
   cp .env.example .env
   ```
3. Botni ishga tushiring:
   ```bash
   .venv/bin/python bot.py
   ```
