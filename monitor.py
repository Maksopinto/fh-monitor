"""
FH Monitor — стежить за новими проєктами на Freelancehunt і шле підходящі в Telegram
разом з чернеткою відгуку від Claude. Запускається GitHub Actions кожні 2 хвилини (виклик з cron-job.org).
Під чернеткою — кнопки «Подати»/«Пропустити»; натискання обробляються на наступному запуску.

Секрети (GitHub → Settings → Secrets and variables → Actions):
  FH_TOKEN           — API-ключ Freelancehunt (freelancehunt.com/my/api2)
  TG_TOKEN           — токен Telegram-бота від @BotFather
  ANTHROPIC_API_KEY  — ключ Claude API (необов'язково: без нього прийде просто список проєктів)
  TG_CHAT_ID         — необов'язково: бот сам знайде твій чат, якщо ти йому щось написав
"""
import base64
import html
import io
import json
import os
import re
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

STATE_FILE = Path(__file__).with_name("state.json")
CONFIG_FILE = Path(__file__).with_name("config.json")

FH_TOKEN = os.environ.get("FH_TOKEN", "").strip()
TG_TOKEN = os.environ.get("TG_TOKEN", "").strip().removeprefix("bot")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()

CFG = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))

# вкладення (ТЗ), які віддаємо Claude
ATTACH_URL_RE = re.compile(r"https?://content\.freelancehunt\.com/[^\s\"'<>\\]+")
MAX_ATTACHMENTS = 3
MAX_ATTACH_BYTES = 8 * 1024 * 1024        # більші файли не качаємо
MAX_ATTACH_TEXT = 15000                   # символів тексту з одного docx/txt
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}
TEXT_EXT = {".txt", ".md", ".csv", ".json"}
FAIL_ALERT_AFTER = 5                      # стільки збоїв Freelancehunt поспіль (~10 хв) — і пишемо в Telegram
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


# ---------------- стан (що вже бачили) ----------------
def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"seen": [], "chat_id": None, "initialized": False, "tg_offset": 0, "pending": {}}


def save_state(st):
    st["seen"] = st["seen"][-500:]
    pend = st.get("pending") or {}
    if len(pend) > 50:  # зберігаємо лише останні 50 чернеток
        st["pending"] = dict(list(pend.items())[-50:])
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------- Freelancehunt ----------------
def fh_headers():
    return {"Authorization": f"Bearer {FH_TOKEN}", "Accept-Language": "uk"}


class FHAuthError(Exception):
    """Freelancehunt не приймає FH_TOKEN — це не мине саме, треба міняти секрет."""


def fh_get(url, params=None, tries=3):
    """GET до API Freelancehunt з повторами: тимчасові збої (мережа, 429, 5xx) пробуємо ще раз."""
    for attempt in range(1, tries + 1):
        try:
            r = requests.get(url, headers=fh_headers(), params=params, timeout=30)
        except requests.RequestException as ex:
            err = f"мережа: {ex}"
        else:
            if r.status_code in (401, 403):
                raise FHAuthError(f"HTTP {r.status_code}: {r.text[:200]}")
            if r.status_code != 429 and r.status_code < 500:
                r.raise_for_status()
                return r
            err = f"HTTP {r.status_code}"
        print(f"Freelancehunt, спроба {attempt}/{tries}: {err}")
        if attempt < tries:
            time.sleep(5 * attempt)
    raise RuntimeError(f"Freelancehunt недоступний після {tries} спроб ({err})")


def fetch_projects():
    params = {"filter[skill_id]": ",".join(str(s) for s in CFG["skill_ids"])}
    r = fh_get("https://api.freelancehunt.com/v2/projects", params=params)
    out = []
    for item in r.json().get("data", []):
        a = item.get("attributes", {})
        budget = a.get("budget") or {}
        out.append({
            "id": str(item.get("id")),
            "name": a.get("name", ""),
            "description": re.sub(r"\s+", " ", a.get("description") or "")[:3000],
            "skills": [s.get("name", "") for s in a.get("skills") or []],
            "budget": f'{budget.get("amount")} {budget.get("currency")}' if budget.get("amount") else "не вказано",
            "budget_amount": budget.get("amount"),
            "bids": a.get("bid_count", "?"),
            "published": a.get("published_at", ""),
            "status": (a.get("status") or {}).get("name", ""),
            "url": ((item.get("links") or {}).get("self") or {}).get("web", ""),
            "raw": item,
        })
    return out


def hard_excluded(p):
    """Повертає стоп-слово, через яке проєкт відкинуто, або None.
    Слово шукаємо лише з початку слова: «крипт» ловить «криптовалюту», але не «скрипт»."""
    text = (p["name"] + " " + p["description"]).lower()
    for w in CFG["exclude_words"]:
        if re.search(r"(?<!\w)" + re.escape(w.lower()), text):
            return w
    return None


# ---------------- вкладення (ТЗ) ----------------
def _urls_in(obj):
    """Усі посилання на content.freelancehunt.com у будь-якій JSON-структурі чи рядку."""
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return ATTACH_URL_RE.findall(html.unescape(s).replace("\\/", "/"))


def find_attachment_urls(p):
    """Шукає файли проєкту: спершу в API (список + деталі), потім на веб-сторінці проєкту."""
    urls = _urls_in(p.get("raw", {}))
    if not urls:
        try:
            r = requests.get(f'https://api.freelancehunt.com/v2/projects/{p["id"]}', headers=fh_headers(), timeout=30)
            if r.ok:
                urls = _urls_in(r.json())
        except Exception as ex:
            print("attach api:", ex)
    if not urls and p.get("url"):
        try:
            r = requests.get(p["url"], headers={"User-Agent": BROWSER_UA, "Accept-Language": "uk"}, timeout=30)
            if r.ok:
                urls = _urls_in(r.text)
        except Exception as ex:
            print("attach page:", ex)
    seen, out = set(), []
    for u in urls:
        u = u.rstrip(".,);")
        name = unquote(Path(urlparse(u).path).name)
        # аватарки, логотипи тощо не з проєкту — пропускаємо
        if "/project/" not in u or not name or u in seen:
            continue
        seen.add(u)
        out.append((u, name))
    return out[:MAX_ATTACHMENTS]


def docx_text(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    return html.unescape(re.sub(r"<[^>]+>", "", xml))


def load_attachments(p):
    """Повертає (blocks, read_names, unread_names). blocks — контент для Claude."""
    blocks, read, unread = [], [], []
    for url, name in find_attachment_urls(p):
        ext = Path(name).suffix.lower()
        try:
            r = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=60, stream=True)
            r.raise_for_status()
            data = r.raw.read(MAX_ATTACH_BYTES + 1, decode_content=True)
            if len(data) > MAX_ATTACH_BYTES:
                unread.append(f"{name} (завеликий)")
                continue
            if ext == ".pdf" or data[:5] == b"%PDF-":
                blocks.append({"type": "document", "title": name, "source": {
                    "type": "base64", "media_type": "application/pdf",
                    "data": base64.b64encode(data).decode()}})
            elif ext in IMAGE_TYPES:
                if len(data) > 5 * 1024 * 1024:
                    unread.append(f"{name} (завелике фото)")
                    continue
                blocks.append({"type": "image", "source": {
                    "type": "base64", "media_type": IMAGE_TYPES[ext],
                    "data": base64.b64encode(data).decode()}})
            elif ext == ".docx":
                blocks.append({"type": "text", "text": f"=== Вкладення {name} ===\n{docx_text(data)[:MAX_ATTACH_TEXT]}"})
            elif ext in TEXT_EXT:
                blocks.append({"type": "text", "text": f"=== Вкладення {name} ===\n"
                                                       f"{data.decode('utf-8', 'ignore')[:MAX_ATTACH_TEXT]}"})
            else:
                unread.append(f"{name} (формат {ext or '?'} не читаю)")
                continue
            read.append(name)
        except Exception as ex:
            print(f"attach {name}: {ex}")
            unread.append(f"{name} (не завантажився)")
    return blocks, read, unread


# ---------------- Claude ----------------
def build_prompt(p, read, unread):
    if read:
        att = ("ВКЛАДЕННЯ: замовник додав файли (" + ", ".join(read) + "), вони прикріплені до цього повідомлення. "
               "Це ТЗ або його частина — читай уважно, обсяг робіт і ціну оцінюй саме за ними, а не лише за коротким описом.")
        if unread:
            att += " Ще є файли, які не вдалося прочитати: " + ", ".join(unread) + "."
    elif unread:
        att = ("ВКЛАДЕННЯ: у проєкті є файли, які не вдалося прочитати (" + ", ".join(unread) + "). "
               "Справжній обсяг може бути більшим за опис — врахуй це в ризиках.")
    else:
        att = "ВКЛАДЕННЯ: немає."
    return f"""Ти допомагаєш фрилансеру вирішити, чи подаватись на проєкт Freelancehunt, і пишеш чернетку відгуку.

ПРО ФРИЛАНСЕРА:
{CFG["profile"]}

ПРОЄКТ:
Назва: {p["name"]}
Навички: {", ".join(p["skills"])}
Бюджет: {p["budget"]}
Ставок: {p["bids"]}
Опис: {p["description"]}
{att}

Правила оцінки:
- fit=true лише якщо задача реально по силах цьому фрилансеру і близька до його профілю: AI-боти, Telegram-боти, n8n/Make-автоматизація, інтеграції, RAG, нескладний парсинг, А ТАКОЖ адміністрування й DevOps (Linux-сервери, Docker, деплой ботів/сервісів на VPS, бекапи, моніторинг Zabbix/Grafana, VPN, базові мережі й MikroTik, SSL/DNS, захист серверів).
- Для задач з адміністрування/DevOps портфоліо на GitHub немає — посилайся на реальний досвід з профілю (розгортання систем, Zabbix + Grafana, мережі, Docker), не вигадуй проєктів, яких не було.
- fit=false для адміністрування Windows-домену 1С/ERP, кластерів Kubernetes, великих хмарних міграцій AWS/Azure та фізичних виїздів.
- fit=false для: навчання/уроків/курсів, спаму й масових розсилок, накруток, обходу блокувань чи правил платформ, гемблінгу, вейпів, крипти, дорослого контенту, великих веб- або мобільних застосунків без AI, задач, що вимагають досвіду, якого в профілі немає.

Оцінка обсягу і ціни (ЧЕСНА ЦІНА):
- Спершу оціни реальний обсяг робіт у днях для однієї людини (з урахуванням ТЗ із вкладень) і реалістичну ринкову ціну в гривнях (орієнтир для цього фрилансера: ~1200–1500 грн за робочий день).
- Якщо бюджет вказано і він покриває реальний обсяг — ціна 90–100% бюджету (Freelancehunt часто не приймає ставки, суттєво нижчі за бюджет).
- Якщо реалістична ціна більша за бюджет у 1.5+ раза — став реалістичну ціну, underpriced=true, у price_note коротко поясни чому, а у відгуку чесно й ввічливо скажи, що за такий обсяг бюджет нереальний, і запропонуй розбити роботу на етапи.
- Якщо бюджету немає — реалістична ціна.

Ризики і залежності:
- У risks перелічи те, від чого залежить результат, але що не контролює фрилансер: дозволи/перевірки платформ (напр. Meta App Review, Google verification, WhatsApp Business API), платні API чи сервіси, доступи, які має дати замовник, правила платформ (скрапінг, обхід обмежень), неповне ТЗ або нечитані вкладення. Якщо нічого такого немає — порожньо.
- Якщо такі залежності є, у відгуку чесно згадай найважливішу і НЕ обіцяй жорсткого терміну для того, що залежить від третьої сторони: термін days — лише за свою частину роботи.

Якщо fit=true — напиши відгук мовою замовника (українська, якщо опис українською): 3–5 речень, НЕ довше 800 символів, закінчи одним конкретним уточнювальним питанням про задачу замовника, конкретно по задачі (як саме зробиш, на чому; якщо є ТЗ — покажи, що прочитав його, назвавши 2–3 ключові вимоги), з посиланням на найдоречніший проєкт портфоліо, без шаблонних фраз «маю великий досвід». Якщо замовник просить щось указати у відгуку — врахуй.

Відповідай ТІЛЬКИ JSON без пояснень:
{{"fit": true/false, "why": "одне речення українською", "scope_days": "реальний обсяг у днях або порожньо", "underpriced": true/false, "price_note": "чому ціна вища за бюджет або порожньо", "risks": "ризики й залежності одним-двома реченнями або порожньо", "draft": "текст відгуку або порожньо", "price": "сума з валютою або порожньо", "days": "кількість днів або порожньо"}}"""


def call_claude(content):
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=120, headers={
        "x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": CFG["claude_model"], "max_tokens": 3000,
              "messages": [{"role": "user", "content": content}]})
    r.raise_for_status()
    return "".join(b.get("text", "") for b in r.json().get("content", []))


def parse_answer(text):
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except ValueError:
            pass
    # запасний розбір, якщо JSON зламаний чи обрізаний
    def field(name):
        mm = re.search(rf'"{name}"\s*:\s*"((?:[^"\\]|\\.)*)', text, re.S)
        return mm.group(1).replace('\\"', '"').replace("\\n", "\n") if mm else ""
    fit = not re.search(r'"fit"\s*:\s*false', text)
    return {"fit": fit, "why": field("why") or "відповідь Claude розібрано частково",
            "underpriced": bool(re.search(r'"underpriced"\s*:\s*true', text)),
            "price_note": field("price_note"), "risks": field("risks"), "scope_days": field("scope_days"),
            "draft": field("draft"), "price": field("price"), "days": field("days")}


def ask_claude(p):
    """Повертає dict: fit, why, draft, price, days, underpriced, price_note, risks, scope_days,
    а також attach_read / attach_unread — що з вкладень вдалося прочитати."""
    blocks, read, unread = load_attachments(p)
    try:
        text = call_claude(blocks + [{"type": "text", "text": build_prompt(p, read, unread)}])
    except requests.HTTPError as ex:
        if not blocks:
            raise
        # вкладення не пролізли (розмір, формат) — пробуємо без них, але позначаємо
        print("claude with attachments failed:", ex)
        files = [b for b in blocks if b["type"] in ("document", "image")]
        blocks = [b for b in blocks if b["type"] == "text"]       # текст із docx/txt лишаємо
        kept = {b["text"].split(" ===", 1)[0].removeprefix("=== Вкладення ") for b in blocks}
        unread = unread + [f"{n} (Claude не прийняв файл)" for n in read if n not in kept]
        read = [n for n in read if n in kept]
        if not files:
            raise
        text = call_claude(blocks + [{"type": "text", "text": build_prompt(p, read, unread)}])
    ai = parse_answer(text)
    ai["attach_read"], ai["attach_unread"] = read, unread
    return ai


# ---------------- Telegram ----------------
def tg(method, **data):
    """Виклик Telegram Bot API. Мережеві збої (обрив з'єднання) пробуємо ще двічі й не валимо запуск."""
    for attempt in range(1, 4):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=data, timeout=30)
            break
        except requests.RequestException as ex:
            print(f"Telegram {method}, спроба {attempt}/3: мережа: {ex}")
            if attempt == 3:
                return {"ok": False, "description": f"мережа: {ex}"}
            time.sleep(3 * attempt)
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "description": f"HTTP {r.status_code}"}


def find_chat_id(st):
    if TG_CHAT_ID:
        return TG_CHAT_ID
    if st.get("chat_id"):
        return st["chat_id"]
    me = tg("getMe")
    if not me.get("ok"):
        sys.exit(f"Telegram не приймає TG_TOKEN: {me.get('description')}. Перевір секрет TG_TOKEN.")
    print("Бот за токеном:", "@" + me["result"].get("username", "?"))
    upd = tg("getUpdates")
    if not upd.get("ok") and "webhook" in str(upd.get("description", "")).lower():
        tg("deleteWebhook")
        upd = tg("getUpdates")
    if not upd.get("ok"):
        print("getUpdates помилка:", upd.get("description"))
    print("Оновлень від Telegram:", len(upd.get("result", [])))
    for u in reversed(upd.get("result", [])):
        msg = u.get("message") or u.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") == "private":
            st["chat_id"] = str(chat["id"])
            return st["chat_id"]
    return None


def send(chat_id, text):
    for i in range(0, len(text), 3900):
        tg("sendMessage", chat_id=chat_id, text=text[i:i + 3900], parse_mode="HTML",
           disable_web_page_preview=True)
        time.sleep(0.5)


def fmt(p, ai=None):
    e = html.escape
    lines = []
    try:
        bids = int(p["bids"])
    except (TypeError, ValueError):
        bids = None
    if bids is not None and bids <= CFG.get("hot_bids", 5):
        lines.append(f'⚡ <b>Лише {bids} ставок — відповідай зараз, поки ти серед перших</b>')
    lines += [f'🆕 <b>{e(p["name"])}</b>',
             f'💰 {e(p["budget"])}  ·  📨 {e(str(p["bids"]))} ставок',
             f'🏷 {e(", ".join(p["skills"]))}',
             f'🔗 {e(p["url"])}']
    if ai:
        if ai.get("attach_read"):
            lines.append(f'📎 ТЗ прочитано: {e(", ".join(ai["attach_read"]))}')
        if ai.get("attach_unread"):
            lines.append(f'⚠️ Є вкладення, які я НЕ прочитав: {e(", ".join(ai["attach_unread"]))} — глянь сам перед ставкою')
        lines.append(f'\n💡 {e(ai.get("why", ""))}')
        if ai.get("scope_days"):
            lines.append(f'⏱ Реальний обсяг: ~{e(str(ai["scope_days"]))} дн.')
        if ai.get("underpriced"):
            lines.append(f'💸 Бюджет занижений: {e(ai.get("price_note", ""))}')
        if ai.get("risks"):
            lines.append(f'🚧 Ризики: {e(ai["risks"])}')
        if ai.get("draft"):
            lines.append(f'\n✍️ <b>Чернетка відгуку</b> (ціна: {e(ai.get("price", ""))}, термін: {e(str(ai.get("days", "")))} дн.):')
            lines.append(f'<code>{e(ai["draft"])}</code>')
    return "\n".join(lines)


# ---------------- кнопка «Подати» ----------------
def parse_bid(p, ai):
    """Сума, валюта, дні для ставки з відповіді Claude. None — якщо розібрати не вдалося."""
    price = str(ai.get("price") or "")
    m = re.search(r"\d[\d\s.,]*", price)
    if not m or not ai.get("draft"):
        return None
    amount = int(float(re.sub(r"[\s,]", "", m.group(0)).rstrip(".")))
    up = price.upper()
    budget_cur = ((p["raw"].get("attributes") or {}).get("budget") or {}).get("currency") or "UAH"
    if "USD" in up or "$" in price:
        cur = "USD"
    elif "EUR" in up or "€" in price:
        cur = "EUR"
    elif "UAH" in up or "ГРН" in up or "₴" in price:
        cur = "UAH"
    else:
        cur = budget_cur
    note = ""
    # Freelancehunt часто не приймає ставку, нижчу за бюджет замовника
    if p.get("budget_amount") and cur == budget_cur and amount < p["budget_amount"]:
        amount = int(p["budget_amount"])
        note = "піднято до бюджету замовника"
    dm = re.search(r"\d+", str(ai.get("days") or ""))
    days = int(dm.group(0)) if dm else 3
    return {"amount": amount, "currency": cur, "days": max(days, 1), "comment": ai["draft"],
            "name": p["name"], "url": p["url"], "note": note}


def place_bid(pid, b):
    body = {"days": b["days"], "budget": {"amount": b["amount"], "currency": b["currency"]},
            "safe_type": "employer", "comment": b["comment"]}
    r = requests.post(f"https://api.freelancehunt.com/v2/projects/{pid}/bids", headers=fh_headers(),
                      json=body, timeout=30)
    if r.status_code in (200, 201):
        return True, ""
    try:
        j = r.json()
        err = j.get("error") or j.get("errors") or j
        msg = json.dumps(err, ensure_ascii=False) if not isinstance(err, str) else err
    except ValueError:
        msg = r.text
    return False, f"HTTP {r.status_code}: {msg[:300]}"


def process_buttons(st, chat_id):
    """Забирає натискання кнопок з Telegram (з минулого запуску) і подає/пропускає ставки."""
    upd = tg("getUpdates", offset=st.get("tg_offset", 0), timeout=0,
             allowed_updates=["message", "callback_query"])
    if not upd.get("ok"):
        print("getUpdates:", upd.get("description"))
        return
    pend = st.setdefault("pending", {})
    for u in upd.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if not cq or str((cq.get("message") or {}).get("chat", {}).get("id")) != str(chat_id):
            continue
        action, _, pid = (cq.get("data") or "").partition(":")
        msg = cq.get("message") or {}
        b = pend.pop(pid, None)
        tg("editMessageReplyMarkup", chat_id=chat_id, message_id=msg.get("message_id"),
           reply_markup={"inline_keyboard": []})
        if action == "skip":
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Пропущено")
            continue
        if not b:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Чернетку вже оброблено")
            continue
        try:
            ok, err = place_bid(pid, b)
        except Exception as ex:
            ok, err = False, f"помилка мережі: {ex}"
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Подано ✅" if ok else "Помилка ❌")
        e = html.escape
        if ok:
            text = f'✅ Ставку подано: <b>{e(b["name"])}</b>\n{b["amount"]} {b["currency"]}, {b["days"]} дн.'
            if b.get("note"):
                text += f'\n(ціну {e(b["note"])})'
        else:
            text = (f'❌ Не вдалося подати ставку на <b>{e(b["name"])}</b>\n{e(err)}\n'
                    f'Подай вручну: {e(b["url"])}')
        tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
           reply_to_message_id=msg.get("message_id"), disable_web_page_preview=True)
        print("BID", pid, "ok" if ok else err)


def send_project(chat_id, text, pid, bid):
    """Шле картку проєкту; під останнім шматком — кнопки, якщо є готова ставка."""
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    for n, chunk in enumerate(chunks):
        data = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
        if bid and n == len(chunks) - 1:
            label = f'✅ Подати {bid["amount"]} {bid["currency"]} · {bid["days"]} дн.'
            data["reply_markup"] = {"inline_keyboard": [[
                {"text": label, "callback_data": f"bid:{pid}"},
                {"text": "⏭ Пропустити", "callback_data": f"skip:{pid}"}]]}
        tg("sendMessage", **data)
        time.sleep(0.5)


def main():
    if not FH_TOKEN or not TG_TOKEN:
        sys.exit("Немає FH_TOKEN або TG_TOKEN у секретах.")
    st = load_state()
    chat_id = find_chat_id(st)
    if not chat_id:
        save_state(st)
        sys.exit("Не знайшов чат: напиши своєму боту будь-яке повідомлення в Telegram і запусти ще раз.")

    if st.get("initialized"):
        process_buttons(st, chat_id)
        save_state(st)  # одразу фіксуємо оброблені натискання, щоб не подати ставку двічі

    try:
        projects = fetch_projects()
    except FHAuthError as ex:
        save_state(st)
        send(chat_id, f"⛔ FH Monitor: Freelancehunt не приймає FH_TOKEN ({html.escape(str(ex)[:120])}). "
                      f"Онови секрет FH_TOKEN у GitHub.")
        sys.exit(f"FH_TOKEN не працює: {ex}")
    except Exception as ex:
        # тимчасовий збій: запуск не валимо, наступний (через 2 хв) спробує знову
        st["fail_streak"] = st.get("fail_streak", 0) + 1
        print(f"::warning::Freelancehunt тимчасово недоступний ({st['fail_streak']} раз поспіль): {ex}")
        if st["fail_streak"] == FAIL_ALERT_AFTER:
            send(chat_id, f"⚠️ FH Monitor: Freelancehunt не відповідає вже {FAIL_ALERT_AFTER} запусків поспіль "
                          f"({html.escape(str(ex)[:120])}). Продовжую пробувати.")
        save_state(st)
        return
    if st.get("fail_streak", 0) >= FAIL_ALERT_AFTER:
        send(chat_id, "✅ FH Monitor: Freelancehunt знову відповідає, стежу далі.")
    st.pop("fail_streak", None)
    seen = set(st["seen"])
    new = [p for p in projects if p["id"] not in seen]

    if not st.get("initialized"):
        # перший запуск: не засипаємо старими проєктами, лише запам'ятовуємо
        st["seen"].extend(p["id"] for p in projects)
        st["initialized"] = True
        save_state(st)
        send(chat_id, f"✅ FH Monitor підключено! Стежу за {len(CFG['skill_ids'])} категоріями кожні 2 хвилини. "
                      f"Нові підходящі проєкти приходитимуть сюди.")
        return

    skills_key = ",".join(str(x) for x in sorted(CFG["skill_ids"]))
    if st.get("skills_key") != skills_key:
        # змінився список категорій: старі проєкти з нових категорій не шлемо, лише запам'ятовуємо
        st["seen"].extend(p["id"] for p in new)
        had_key = "skills_key" in st or len(st["seen"]) > 0
        st["skills_key"] = skills_key
        save_state(st)
        if had_key:
            send(chat_id, f"🔄 Оновив категорії: тепер стежу за {len(CFG['skill_ids'])}. "
                          f"Старі проєкти пропустив, шлю лише нові.")
        return

    sent = 0
    for p in reversed(new):  # від старіших до новіших
        st["seen"].append(p["id"])
        bad = hard_excluded(p)
        if bad:
            print(f'SKIP stop-word "{bad}": {p["id"]} {p["name"]}')
            continue
        ai = None
        if ANTHROPIC_KEY:
            try:
                ai = ask_claude(p)
            except Exception as ex:
                ai = {"fit": True, "why": f"Claude недоступний ({str(ex)[:80]}), перевір сам."}
            if not ai.get("fit"):
                print(f'SKIP claude: {p["id"]} {p["name"]} | {ai.get("why", "")}')
                continue
        bid = None
        if ai and ai.get("draft"):
            try:
                bid = parse_bid(p, ai)
            except Exception as ex:
                print("parse_bid:", ex)
        if bid:
            st.setdefault("pending", {})[p["id"]] = bid
        send_project(chat_id, fmt(p, ai), p["id"], bid)
        print(f'SENT: {p["id"]} {p["name"]}')
        sent += 1
    save_state(st)
    print(f"projects={len(projects)} new={len(new)} sent={sent}")


if __name__ == "__main__":
    main()
