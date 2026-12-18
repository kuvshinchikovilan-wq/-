import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus, urlparse

import requests

CACHE_FILE = "sent_news.json"
MAX_CACHE_IDS = 2000
MAX_SENT_HEADLINES = 30
MAX_AGE_HOURS = 16
MAX_PER_FEED = 12        # כמה כותרות לקחת מכל חיפוש (החדשות ביותר)
BATCH_SIZE = 25          # כמה כותרות ה-AI בודק בכל ריצה
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "3"))
MIN_SCORE = int(os.environ.get("MIN_IMPACT_SCORE", "8"))
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

# מקורות מאושרים. רק כתבות מהאתרים האלה נבדקות.
# להוספת אתר: מוסיפים שורה כאן, או דרך משתנה EXTRA_TRUSTED_DOMAINS (מופרד בפסיקים).
TRUSTED_DOMAINS = {
    # סוכנויות ועיתונות פיננסית
    "reuters.com", "bloomberg.com", "wsj.com", "ft.com", "cnbc.com", "apnews.com",
    "barrons.com", "marketwatch.com", "economist.com", "nikkei.com", "fortune.com",
    # חדשות כלליות ופוליטיקה
    "nytimes.com", "washingtonpost.com", "bbc.com", "bbc.co.uk", "theguardian.com",
    "cnn.com", "foxbusiness.com", "axios.com", "politico.com", "politico.eu",
    "scmp.com",
    # טכנולוגיה, תשתיות וקריפטו
    "theinformation.com", "techcrunch.com", "theverge.com", "datacenterdynamics.com",
    "utilitydive.com", "spglobal.com", "coindesk.com", "theblock.co",
    # גופים רשמיים
    "federalreserve.gov", "sec.gov", "cftc.gov", "ftc.gov", "justice.gov",
    "treasury.gov", "commerce.gov", "whitehouse.gov", "europa.eu",
    "bankofengland.co.uk", "boj.or.jp",
}
TRUSTED_DOMAINS |= {
    d.strip().lower()
    for d in os.environ.get("EXTRA_TRUSTED_DOMAINS", "").split(",")
    if d.strip()
}

# מודלי גיבוי של Google, אם לא הוגדר LLM_FALLBACK_MODELS
GOOGLE_FALLBACK_MODELS = "gemini-3.6-flash,gemini-3.5-flash-lite"

# צבע הפס בצד בדיסקורד (שדה הקטגוריה לא מוצג כטקסט בפוסט)
CATEGORY_COLORS = {
    "smart_money": 0xF1C40F,   # זהב - כסף חכם ודמויות מפתח
    "politics_reg": 0xE74C3C,  # אדום - פוליטיקאים, ממשל ורגולציה
    "macro": 0xE67E22,         # כתום - בנקים מרכזיים ומאקרו
    "deals": 0x00B8D9,         # כחול-טורקיז - עסקאות ושרשרת אספקה
    "infra": 0x9B59B6,         # סגול - תשתיות, דאטה סנטרים ואנרגיה
    "credit": 0x2ECC71,        # ירוק - אשראי, חוב ואירועי שוק חריגים
}

STOPWORDS = {
    "the", "a", "an", "to", "of", "in", "on", "for", "and", "or", "as",
    "at", "by", "with", "is", "are", "was", "were", "from", "over", "after",
    "says", "said", "new", "its", "his", "her", "their", "be", "will", "about",
}


def build_google_news_url(query):
    return (
        f"https://news.google.com/rss/search?q={quote_plus(query)}"
        "&hl=en-US&gl=US&ceid=US:en"
    )


# גוגל מתעלם מסוף החיפוש כשיש בו יותר מכ-32 מילים, ולכן החיפושים קצרים
# והגבלת הזמן (when:12h) נמצאת בהתחלה.
RSS_FEEDS = [
    # כסף חכם
    build_google_news_url(
        'when:12h ("Michael Burry" OR "Bill Ackman" OR "Warren Buffett" OR "Berkshire Hathaway" OR "Stanley Druckenmiller" OR "David Tepper" OR "Ken Griffin" OR "Ray Dalio")'
    ),
    # דמויות מפתח
    build_google_news_url(
        'when:12h ("Jamie Dimon" OR "Larry Fink" OR "Howard Marks" OR "Steve Cohen" OR "Cathie Wood" OR "Jensen Huang" OR "Elon Musk") (warns OR stake OR bet OR sells OR buys)'
    ),
    # ממשל ארה"ב וסחר
    build_google_news_url(
        'when:12h (Trump OR "White House" OR Bessent OR Lutnick OR Greer OR Congress) (tariff OR chip OR semiconductor OR Nvidia OR China OR crypto OR oil OR sanctions OR bank)'
    ),
    # בנקים מרכזיים
    build_google_news_url(
        'when:12h ("Federal Reserve" OR Warsh OR FOMC OR "Bank of Japan" OR Ueda OR ECB OR Lagarde OR "Bank of England" OR PBOC) (rate OR inflation OR yield OR intervention OR stimulus)'
    ),
    # רגולציה ומשפט
    build_google_news_url(
        'when:12h (SEC OR CFTC OR DOJ OR FTC OR "European Commission") (lawsuit OR probe OR settlement OR antitrust OR crypto OR ETF OR stablecoin OR merger)'
    ),
    # שבבים
    build_google_news_url(
        'when:12h (Micron OR Apple OR Nvidia OR TSMC OR Broadcom OR AMD OR ASML OR Intel) (billion OR acquisition OR contract OR guidance OR capex OR "AI chips")'
    ),
    # ענקיות טכנולוגיה
    build_google_news_url(
        'when:12h (Microsoft OR Meta OR Amazon OR Google OR Oracle OR Palantir OR OpenAI) (billion OR acquisition OR merger OR contract OR guidance OR capex)'
    ),
    # תשתיות ואנרגיה
    build_google_news_url(
        'when:12h ("data center" OR "power grid" OR nuclear OR uranium OR LNG OR copper) (halted OR delayed OR cancelled OR shortage OR outage OR gigawatt)'
    ),
    # נפט וגיאופוליטיקה
    build_google_news_url(
        'when:12h (OPEC OR "crude oil" OR Hormuz OR Taiwan OR gold) (embargo OR strike OR "output cut" OR sanctions OR blockade OR surge OR plunge)'
    ),
    # אשראי וחוב
    build_google_news_url(
        'when:12h (bankruptcy OR default OR "bank failure" OR "sovereign debt" OR "bond auction" OR "credit rating" OR "debt ceiling")'
    ),
    # אירועי שוק חריגים
    build_google_news_url(
        'when:12h ("short seller" OR "short report" OR "activist investor" OR "margin call" OR "spin-off" OR IPO)'
    ),
]

SYSTEM_PROMPT = """אתה עורך חדשות שוק הון חריף ובררני מאוד.
תקבל רשימה ממוספרת של כותרות חדשותיות מהשעות האחרונות, וכן רשימת אירועים שכבר פורסמו לאחרונה.

תפקידך לבחור את האירועים המשמעותיים, החדשים והמעניינים באמת למשקיעים (עד 5 אירועים; לרוב יהיו 0 או 1), מתוך:
- smart_money: פוזיציות לונג/שורט מדווחות (13F, 13D, דוח שורט), אקטיביזם, עסקאות בעלי עניין גדולות, או אמירה/אזהרה חדשה של משקיע או מנכ"ל בולט.
- politics_reg: הצהרות או מהלכים של בכירים וממשלים (למשל הבית הלבן, אוצר/מסחר, קונגרס, SEC/DOJ/FTC/אירופה) שמשפיעים ישירות על מניות, סחר, שבבים, מכסים, קריפטו או סקטור שלם.
- macro: החלטות ריבית מפתיעות, מהלכי בנקים מרכזיים (פד, BOJ, ECB, BOE, PBOC), התערבות מטבע, אינפלציה, נזילות או תמריצים.
- deals: הסכמי אספקה, מיזוגים ורכישות במיליארדים, שינוי משמעותי ב-CapEx או עדכון תחזית (Guidance) רוחבי.
- infra: הקפאה, עיכוב או ביטול של דאטה סנטרים, בעיות רשת חשמל, חוזי אנרגיה/גרעין, סחורות, נפט וגיאופוליטיקה פיזית.
- credit: אירועי אשראי, שוק האג"ח/חוב ריבוני, פשיטות רגל גדולות, כשלים בבנקים, הורדות דירוג מהותיות או IPO ענק.

חובה לפסול (לא לכלול ברשימה):
- כתבות דעה, תחזיות שבועיות, המלצות קנייה/מכירה, קליקבייט ("3 מניות לקנות") או סיכומי מסחר יומיים שגרתיים.
- העלאות/הורדות מחיר יעד שגרתיות של אנליסטים.
- מיחזור ציטוטים ישנים, כתבות כלליות בלי פעולה/הצהרה/מספר, או חזרה על אירוע שכבר פורסם ברשימה למטה.

ציון חשיבות (impact_score) - דרג בכנות, בלי לנפח:
- 9-10: אירוע שמזיז את השוק כולו (החלטת ריבית מפתיעה, כשל בנק גדול, מכסים רחבים).
- 8: אירוע מהותי לסקטור שלם או לחברת ענק.
- 6-7: מעניין אבל לא חובה לדעת היום.
- 1-5: שגרתי.

אם כמה כותרות עוסקות באותו אירוע, החזר אותו פעם אחת בלבד.

כללי דיוק וסגנון:
- אל תמציא שום מספר, היקף כספי, תאריך או סיבה שלא הופיעו במפורש בכותרת.
- בפוזיציות כסף חכם: ציין אם מדובר בדיווח תקופתי (כגון 13F), דוח שורט או אמירה חדשה — אל תציג דיווח בדיעבד כעסקה מהבוקר.
- כתיבה בעברית טבעית, חדה, עניינית וללא המלצות השקעה. בלי אימוג'ים.
- אל תוסיף שמות קטגוריה או ציון חשיבות בתוך הטקסט של headline / what_happened / why_it_matters.

החזר JSON תקני בלבד (ללא טקסט מסביב).
בראשי תיבות בעברית השתמש בגרשיים ״ (ארה״ב, מנכ״ל) ולא ב-", ואל תשתמש במירכאות " בתוך הטקסט.
אם אין אף כותרת ראויה:
{"items": []}

אם יש:
{
  "items": [
    {
      "article_index": 1,
      "category": "smart_money | politics_reg | macro | deals | infra | credit",
      "impact_score": 8,
      "headline": "כותרת חדה וקצרה בעברית (עד 10-12 מילים)",
      "what_happened": "1-2 משפטים עובדתיים בלבד על מה דווח",
      "why_it_matters": [
        "נקודה קצרה וברורה ראשונה למה זה משנה לשוק",
        "נקודה קצרה וברורה שנייה (עד 3 נקודות מקסימום)"
      ]
    }
  ]
}"""


def load_cache():
    if not os.path.exists(CACHE_FILE):
        return {"seen_ids": [], "sent_headlines": []}
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        print(f"WARNING: {CACHE_FILE} is corrupted ({e}) - starting with empty memory.")
        return {"seen_ids": [], "sent_headlines": []}
    if isinstance(data, list):
        return {"seen_ids": data, "sent_headlines": []}
    return {
        "seen_ids": data.get("seen_ids", []),
        "sent_headlines": data.get("sent_headlines", []),
    }


def save_cache(cache):
    payload = {
        "seen_ids": cache["seen_ids"][-MAX_CACHE_IDS:],
        "sent_headlines": cache["sent_headlines"][-MAX_SENT_HEADLINES:],
    }
    # כותבים לקובץ זמני ומחליפים, כדי שהפסקה באמצע לא תשבש את הזיכרון
    tmp_file = CACHE_FILE + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_file, CACHE_FILE)


def title_tokens(text):
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


def is_similar_title(tokens, seen_token_sets, threshold=0.55):
    if not tokens:
        return False
    for other in seen_token_sets:
        if not other:
            continue
        inter = len(tokens & other)
        union = len(tokens | other)
        if union and (inter / union) >= threshold:
            return True
    return False


def parse_pub_date(pub_text):
    if not pub_text:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        dt = parsedate_to_datetime(pub_text.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def is_trusted_source(source_url):
    host = (urlparse(source_url or "").hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in TRUSTED_DOMAINS)


def fetch_feed(url, limit=MAX_PER_FEED):
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = requests.get(url, headers=headers, timeout=15)
    if resp.status_code == 429:  # גוגל מבקש להאט: מחכים ומנסים פעם אחת נוספת
        time.sleep(15)
        resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    items = []
    now_utc = datetime.now(timezone.utc)
    raw_items = root.findall(".//item")
    untrusted = 0

    for item in raw_items:
        title_el = item.find("title")
        link_el = item.find("link")
        source_el = item.find("source")
        pub_el = item.find("pubDate")
        if title_el is None or link_el is None:
            continue

        raw_title = (title_el.text or "").strip()
        link = (link_el.text or "").strip()
        source_name = (
            (source_el.text or "").strip() if source_el is not None else "מקור חיצוני"
        )
        if not raw_title or not link:
            continue

        pub_dt = parse_pub_date(pub_el.text if pub_el is not None else "")
        age_hours = (now_utc - pub_dt).total_seconds() / 3600.0
        if age_hours > MAX_AGE_HOURS:  # כולל כתבות בלי תאריך תקין
            continue

        if not is_trusted_source(
            source_el.get("url", "") if source_el is not None else ""
        ):
            untrusted += 1
            continue

        if source_name and raw_title.endswith(f" - {source_name}"):
            title = raw_title[: -(len(source_name) + 3)].strip()
        else:
            title = raw_title

        item_id = hashlib.md5(link.encode("utf-8")).hexdigest()[:12]
        items.append(
            {
                "id": item_id,
                "title": title,
                "source": source_name or "מקור חיצוני",
                "link": link,
                "pub_dt": pub_dt,
            }
        )
    items.sort(key=lambda x: x["pub_dt"], reverse=True)
    print(
        f"Feed: {len(raw_items)} results, {untrusted} from unapproved sources, "
        f"{len(items)} usable."
    )
    return items[:limit]


def extract_json(raw_text):
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    # גרשיים בתוך מילה עברית (ארה"ב, מנכ"ל) שוברים את ה-JSON, לכן מחליפים ל-״
    cleaned = re.sub(r'(?<=[א-ת])"(?=[א-ת])', "״", cleaned)
    return json.loads(cleaned)


def parse_llm_items(raw_text):
    """מחזיר רשימת אירועים. זורק ValueError אם התשובה לא במבנה הנדרש."""
    data = extract_json(raw_text)
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError("missing 'items' list")
    return [i for i in items if isinstance(i, dict)]


def evaluate_headlines(articles, sent_headlines):
    api_url = os.environ["LLM_API_URL"].strip()
    api_key = os.environ["LLM_API_KEY"].strip()
    primary_model = os.environ["LLM_MODEL"].strip()
    is_google = "generativelanguage.googleapis.com" in api_url
    fallback_raw = os.environ.get("LLM_FALLBACK_MODELS", "").strip()
    if not fallback_raw and is_google:
        fallback_raw = GOOGLE_FALLBACK_MODELS
    fallback_models = [m.strip() for m in fallback_raw.split(",") if m.strip()]
    models_to_try = [primary_model] + [
        m for m in fallback_models if m != primary_model
    ]

    numbered = "\n".join(
        f"[{idx}] {a['title']} | {a['source']}"
        for idx, a in enumerate(articles, start=1)
    )
    recent_text = (
        "\n".join(f"- {h['title']}" for h in sent_headlines[-20:])
        if sent_headlines
        else "אין"
    )
    user_msg = (
        f"אירועים שכבר פורסמו לאחרונה (אל תחזור עליהם):\n{recent_text}\n\n"
        f"כותרות חדשות לבדיקה:\n{numbered}"
    )

    temp_env = os.environ.get("LLM_TEMPERATURE", "").strip()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    max_attempts = 2
    permanent_errors = []
    had_temporary_error = False

    for m_idx, model in enumerate(models_to_try):
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
        }
        if temp_env:
            payload["temperature"] = float(temp_env)
        if is_google:
            payload["reasoning_effort"] = "low"  # תשובה מהירה יותר
            payload["response_format"] = {"type": "json_object"}

        for attempt in range(1, max_attempts + 1):
            print(f"Evaluating with model '{model}' (attempt {attempt}/{max_attempts})...")
            try:
                resp = requests.post(
                    api_url, json=payload, headers=headers, timeout=90
                )
                if resp.status_code == 400 and "reasoning_effort" in payload:
                    print(f"400 from '{model}': {resp.text[:300]} - retrying with basic settings.")
                    del payload["reasoning_effort"]
                    payload.pop("response_format", None)
                    resp = requests.post(
                        api_url, json=payload, headers=headers, timeout=90
                    )
            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
            ) as e:
                had_temporary_error = True
                print(f"Network/timeout error on '{model}': {e}")
                if m_idx < len(models_to_try) - 1:
                    print("Switching to fallback model...")
                    break  # מודל תקוע: עוברים מיד לגיבוי
                if attempt < max_attempts:
                    time.sleep(10)
                continue

            if resp.ok:
                try:
                    content = resp.json()["choices"][0]["message"].get("content") or ""
                    return parse_llm_items(content)
                except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
                    had_temporary_error = True
                    print(f"Unusable answer from '{model}': {e!r}")
                    continue

            print(
                f"LLM API error {resp.status_code} on '{model}': {resp.text[:500]}"
            )
            if resp.status_code in RETRYABLE_STATUS_CODES:
                had_temporary_error = True
                if attempt < max_attempts:
                    wait_sec = 20 if resp.status_code == 429 else 12
                    print(
                        f"Temporary error ({resp.status_code}), retrying in {wait_sec}s..."
                    )
                    time.sleep(wait_sec)
                elif m_idx < len(models_to_try) - 1:
                    print("Switching to fallback model...")
                continue

            # שגיאה קבועה (למשל מודל שהוסר): אין טעם לנסות שוב, עוברים למודל הבא
            permanent_errors.append(f"{model}: HTTP {resp.status_code}")
            break

    if permanent_errors and not had_temporary_error:
        raise RuntimeError("All LLM models failed: " + "; ".join(permanent_errors))
    return None


def select_items(results, batch):
    """בודק את תשובת ה-AI ומחזיר [(ציון, אירוע, כתבה)] מהחשוב לפחות חשוב."""
    selected, used = [], set()
    for data in results:
        idx = data.get("article_index")
        if isinstance(idx, bool) or not isinstance(idx, int) or not 1 <= idx <= len(batch):
            print(f"Invalid article_index ({idx}) - ignoring item.")
            continue
        try:
            score = int(data.get("impact_score", 0))
        except (TypeError, ValueError):
            score = 0
        headline = str(data.get("headline") or "").strip()
        what_happened = str(data.get("what_happened") or "").strip()
        if score < MIN_SCORE:
            print(f"Score {score} below {MIN_SCORE}: {batch[idx - 1]['title']}")
            continue
        if not headline or not what_happened or idx in used:
            print(f"Incomplete or duplicate item for article {idx} - ignoring.")
            continue
        used.add(idx)
        bullets = data.get("why_it_matters") or []
        if not isinstance(bullets, list):
            bullets = [bullets]
        clean = {
            "headline": headline,
            "what_happened": what_happened,
            "category": str(data.get("category") or ""),
            "why_it_matters": [str(b) for b in bullets if b],
        }
        selected.append((score, clean, batch[idx - 1]))
    selected.sort(key=lambda x: x[0], reverse=True)
    return selected


def build_discord_embed(data, link, source_name):
    bullets = data.get("why_it_matters") or []
    if isinstance(bullets, str):
        bullets = [bullets]
    bullets_text = "\n".join(f"• {b.strip()}" for b in bullets[:3] if b.strip())

    parts = ["**מה קרה**", data["what_happened"].strip()]
    if bullets_text:
        parts.extend(["", "**למה זה משנה**", bullets_text])
    parts.extend(["", f"מקור: [{source_name}]({link})"])

    embed = {
        "title": data["headline"].strip()[:256],
        "description": "\n".join(parts)[:4096],
        "color": CATEGORY_COLORS.get(data.get("category", ""), 0x3498DB),
        "footer": {"text": "IlanKuv Market Radar"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return {"embeds": [embed]}


def build_whatsapp_text(data, link, source_name):
    bullets = data.get("why_it_matters") or []
    if isinstance(bullets, str):
        bullets = [bullets]
    bullets_text = "\n".join(f"• {b.strip()}" for b in bullets[:3] if b.strip())

    parts = [f"*{data['headline'].strip()}*", "", data["what_happened"].strip()]
    if bullets_text:
        parts.extend(["", "*למה זה משנה:*", bullets_text])
    parts.extend(["", f"לקריאה ב-{source_name}:", link])
    return "\n".join(parts)


def send_discord(payload, webhook_url):
    resp = requests.post(webhook_url, json=payload, timeout=15)
    if not resp.ok:
        print(f"Discord error {resp.status_code}: {resp.text[:500]}")
        resp.raise_for_status()


def send_whatsapp(wa_text):
    send_url = os.environ.get("WHATSAPP_SEND_URL", "").strip()
    chat_id = os.environ.get("WHATSAPP_CHAT_ID", "").strip()
    auth_header = os.environ.get("WHATSAPP_AUTH_HEADER", "").strip()
    if not send_url or not chat_id:
        print("WhatsApp auto-send not configured — skipping.")
        return

    headers = {"Content-Type": "application/json"}
    if auth_header:
        headers["Authorization"] = auth_header

    # שמות השדות (chatId / message) משתנים בהתאם לספק השער שתבחר
    payload = {"chatId": chat_id, "message": wa_text}
    resp = requests.post(send_url, json=payload, headers=headers, timeout=20)
    if not resp.ok:
        print(f"WhatsApp error {resp.status_code}: {resp.text[:500]}")
        resp.raise_for_status()


def main():
    cache = load_cache()
    seen_set = set(cache["seen_ids"])
    seen_token_sets = [
        title_tokens(h.get("title", "")) for h in cache["sent_headlines"]
    ]
    candidates = []

    for n, feed_url in enumerate(RSS_FEEDS):
        if n:
            time.sleep(2)
        try:
            candidates.extend(fetch_feed(feed_url))
        except Exception as e:
            print(f"Feed error ({feed_url}): {e}")

    # מיון מהכותרת החדשה ביותר לישנה ביותר וניקוי כפילויות בין אתרים
    candidates.sort(key=lambda x: x["pub_dt"], reverse=True)
    fresh = []
    for item in candidates:
        if item["id"] in seen_set:
            continue
        toks = title_tokens(item["title"])
        if is_similar_title(toks, seen_token_sets):
            continue
        seen_set.add(item["id"])
        seen_token_sets.append(toks)
        fresh.append(item)

    if not fresh:
        print("No new headlines found.")
        return

    batch = fresh[:BATCH_SIZE]
    print(f"Found {len(fresh)} fresh headlines; evaluating top {len(batch)}.")
    results = evaluate_headlines(batch, cache["sent_headlines"])
    if results is None:
        # סימון אדום ב-GitHub, כדי שהרצה בלי תשובת AI לא תיראה כהצלחה
        raise SystemExit("No usable LLM answer from any model - will retry next run.")

    selected = select_items(results, batch)
    to_send, waiting = selected[:MAX_POSTS_PER_RUN], selected[MAX_POSTS_PER_RUN:]

    # כתבות שנבחרו לא מסומנות "נראו" עד שנשלחו בפועל, כדי שלא ילכו לאיבוד
    selected_ids = {article["id"] for _, _, article in selected}
    cache["seen_ids"].extend(a["id"] for a in batch if a["id"] not in selected_ids)
    save_cache(cache)

    if not selected:
        print("Nothing strong enough right now.")
        return
    if waiting:
        print(f"{len(waiting)} more item(s) will be considered again next run.")

    failures = 0
    for score, data, article in to_send:
        try:
            send_discord(
                build_discord_embed(data, article["link"], article["source"]),
                os.environ["DISCORD_NEWS_WEBHOOK"],
            )
        except requests.exceptions.RequestException as e:
            failures += 1
            print(f"Discord send failed ({type(e).__name__}) - will retry next run.")
            continue
        print(f"Sent to Discord: {data['headline']} (internal score: {score})")

        # שומרים מיד אחרי דיסקורד, כדי שתקלה בוואטסאפ לא תגרום לשליחה כפולה
        cache["seen_ids"].append(article["id"])
        cache["sent_headlines"].append(
            {
                "title": f"{data['headline']} | {article['title']}",
                "url": article["link"],
                "sent_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        save_cache(cache)

        wa_text = build_whatsapp_text(data, article["link"], article["source"])
        preview_webhook = os.environ.get("DISCORD_WA_PREVIEW_WEBHOOK", "").strip()
        if preview_webhook:
            try:
                send_discord({"content": wa_text[:1950]}, preview_webhook)
            except requests.exceptions.RequestException as e:
                print(f"WhatsApp preview failed ({type(e).__name__}) - continuing.")
        try:
            send_whatsapp(wa_text)
        except requests.exceptions.RequestException as e:
            print(f"WhatsApp send failed ({type(e).__name__}) - continuing.")

    # יוצאים עם שגיאה רק אם שום דבר לא נשלח. אחרת GitHub מדלג על שמירת הזיכרון
    # ומה שכבר נשלח יישלח שוב בהרצה הבאה.
    if failures == len(to_send):
        raise SystemExit(f"All {failures} Discord message(s) failed.")


if __name__ == "__main__":
    main()