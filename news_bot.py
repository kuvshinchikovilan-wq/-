import hashlib
import html
import json
import os
import re
import sys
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
# הרצה מענף שאינו main היא הרצת ניסיון: הפוסט נכתב ליומן בלבד ולא נשלח לאף ערוץ
DRY_RUN = os.environ.get("GITHUB_REF_NAME", "main") != "main"
if DRY_RUN:
    MIN_SCORE = min(MIN_SCORE, 6)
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
GOOGLE_HOST = "generativelanguage.googleapis.com"
GOOGLE_FALLBACK_MODELS = "gemini-3.6-flash,gemini-3.5-flash-lite"

# צבע הפס בצד בדיסקורד (שדה הקטגוריה לא מוצג כטקסט בפוסט)
CATEGORY_COLORS = {
    "smart_money": 0xF1C40F,   # זהב - כסף חכם ודמויות מפתח
    "politics_reg": 0xE74C3C,  # אדום - פוליטיקאים, ממשל ורגולציה
    "macro": 0xE67E22,         # כתום - בנקים מרכזיים ומאקרו
    "deals": 0x00B8D9,         # כחול-טורקיז - עסקאות ושרשרת אספקה
    "infra": 0x9B59B6,         # סגול - תשתיות, דאטה סנטרים ואנרגיה
    "breaking": 0xFF0000,      # אדום בוהק - אירוע מתפרץ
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
    # חדשות מתפרצות: תנועות חדות בשוק
    build_google_news_url(
        'when:12h ("trading halted" OR "circuit breaker" OR "stocks plunge" OR "stocks tumble" OR "stocks surge" OR "market crash" OR selloff OR "emergency meeting" OR "emergency rate")'
    ),
    # חדשות מתפרצות: אירועים ביטחוניים, סייבר ואסונות שמשפיעים על השווקים
    build_google_news_url(
        'when:12h (cyberattack OR earthquake OR missile OR airstrike OR invasion OR ceasefire OR explosion OR coup OR "state of emergency") (markets OR stocks OR oil OR economy OR investors)'
    ),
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

# פידים של האתרים עצמם. הם כוללים תקציר לכל כתבה, ומהם מגיע הפירוט בפוסט.
SUMMARY_FEEDS = [
    "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "https://www.cnbc.com/id/20910258/device/rss/rss.html",
    "https://www.cnbc.com/id/10000664/device/rss/rss.html",
    "https://feeds.bloomberg.com/markets/news.rss",
    "https://feeds.bloomberg.com/economics/news.rss",
    "https://feeds.bloomberg.com/technology/news.rss",
    "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",
    "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://www.theguardian.com/business/rss",
    "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml",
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
- breaking: אירוע מתפרץ שמשפיע על השווקים - מלחמה או הסלמה, מתקפת סייבר, אסון גדול, עצירת מסחר או תנועה חדה וחריגה במדדים. אירוע ביטחוני או אסון בלי השפעה ממשית על השווקים - לא לכלול.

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
      "category": "smart_money | politics_reg | macro | deals | infra | credit | breaking",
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


WRITER_PROMPT = """אתה אנליסט מאקרו ושווקים בכיר שכותב בעברית לקהילת משקיעים.
תקבל כותרת של ידיעה אחת, ולעיתים כותרות נוספות על אותו נושא. כתוב עליה פוסט מפורט ומעמיק.

דיוק - הכלל החשוב ביותר:
- כל עובדה, מספר, שם, ציטוט ותאריך חייבים להופיע במידע שקיבלת או בתוצאות החיפוש. אל תמציא ואל תשלים מהזיכרון.
- אם פרט לא ידוע או שהמקורות סותרים, אמור זאת או השמט אותו. עדיף פוסט קצר ומדויק מפוסט ארוך עם ניחושים.
- הפרד בין עובדות (what_happened, key_facts, background) לבין פרשנות (insights).
- אם מתברר שהידיעה ישנה, שגויה או שהכותרת מטעה, החזר {"skip": true, "reason": "הסבר קצר"}.

תובנות:
- הסבר את המנגנון: מה גורם למה, דרך איזה ערוץ (ריבית, תשואות, מטבע, רווחיות, ביקוש) ועל מי זה משפיע.
- אם המידע שקיבלת אומר זאת, ציין אם האירוע היה צפוי או הפתיע, מה כבר תומחר ואיך השוק הגיב. אם זה לא ידוע, אל תנחש.
- ציין סקטורים, נכסים או חברות שחשופים לאירוע, ולאיזה כיוון.
- כלול לפחות תובנה אחת לא מובנת מאליה, או תרחיש נגדי: מה יכול להפוך את המסקנה.
- בלי קלישאות כמו "המשקיעים יעקבו מקרוב" או "עלול להגביר את התנודתיות", אלא אם מוסבר בדיוק למה.
- נסח פרשנות בזהירות ("עשוי", "אם"). בלי המלצות קנייה או מכירה ובלי יעדי מחיר משלך.

מונחים: ריבית של בנק מרכזי היא "ריבית המדיניות" או "הריבית" (לא "ריבית הניכיון", אלא אם המקור מדבר עליה במפורש). ודא שהתובנות עקביות עם המספרים שבפוסט.

סגנון: עברית טבעית וברורה, משפטים קצרים, הסבר קצר למונח מקצועי. בלי אימוג'ים, בלי סימוני מקור כמו [1] ובלי Markdown.
השתמש בגרשיים ״ (ארה״ב, מנכ״ל) ולא ב-" בתוך הטקסט.

החזר JSON תקני בלבד:
{
  "headline": "כותרת חדה (עד 12 מילים)",
  "what_happened": "3-5 משפטים: מי, מה, מתי, כמה, ומה נאמר",
  "key_facts": ["2-4 נתונים או פרטים מרכזיים"],
  "background": "2-3 משפטי הקשר: מה קדם לזה ולמה זה קורה עכשיו",
  "insights": ["3-4 תובנות, 1-2 משפטים כל אחת"],
  "watch_next": ["1-3 דברים ספציפיים לעקוב אחריהם, עם תאריך אם ידוע"]
}
שדה שאין לגביו מידע מבוסס - השאר ריק."""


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


STUCK_MODELS = set()
RUN_STARTED = time.monotonic()
RESEARCH_BUDGET_SEC = 240  # אחרי זמן כזה לא מתחילים עוד חיפושים, ומה שנשאר נכתב מהכותרות


def models_in_order():
    """המודל הראשי ואחריו מודלי הגיבוי."""
    api_url = os.environ["LLM_API_URL"].strip()
    primary_model = os.environ["LLM_MODEL"].strip()
    fallback_raw = os.environ.get("LLM_FALLBACK_MODELS", "").strip()
    if not fallback_raw and GOOGLE_HOST in api_url:
        fallback_raw = GOOGLE_FALLBACK_MODELS
    fallback_models = [m.strip() for m in fallback_raw.split(",") if m.strip()]
    ordered = [primary_model] + [m for m in fallback_models if m != primary_model]
    # מודל שנתקע כבר בהרצה הזו עובר לסוף התור
    return sorted(ordered, key=lambda m: m in STUCK_MODELS)


def evaluate_headlines(articles, sent_headlines):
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
    return call_llm(SYSTEM_PROMPT, user_msg, parse_llm_items)


def call_llm(system_prompt, user_msg, parse):
    api_url = os.environ["LLM_API_URL"].strip()
    api_key = os.environ["LLM_API_KEY"].strip()
    is_google = GOOGLE_HOST in api_url
    models_to_try = models_in_order()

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
                {"role": "system", "content": system_prompt},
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
                STUCK_MODELS.add(model)
                print(f"Network/timeout error on '{model}': {type(e).__name__}")
                if m_idx < len(models_to_try) - 1:
                    print("Switching to fallback model...")
                    break  # מודל תקוע: עוברים מיד לגיבוי
                if attempt < max_attempts:
                    time.sleep(10)
                continue

            if resp.ok:
                try:
                    content = resp.json()["choices"][0]["message"].get("content") or ""
                    return parse(content)
                except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
                    had_temporary_error = True
                    print(f"Unusable answer from '{model}': {e!r}")
                    continue

            print(
                f"LLM API error {resp.status_code} on '{model}': {resp.text[:500]}"
            )
            if resp.status_code in RETRYABLE_STATUS_CODES:
                had_temporary_error = True
                if m_idx < len(models_to_try) - 1:
                    STUCK_MODELS.add(model)
                    print("Switching to fallback model...")
                    break
                if attempt < max_attempts:
                    wait_sec = 20 if resp.status_code == 429 else 12
                    print(
                        f"Temporary error ({resp.status_code}), retrying in {wait_sec}s..."
                    )
                    time.sleep(wait_sec)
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


def parse_post(raw_text):
    data = extract_json(raw_text)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    if data.get("skip"):
        return data
    if not str(data.get("headline") or "").strip() or not str(
        data.get("what_happened") or ""
    ).strip():
        raise ValueError("missing headline or what_happened")
    return data


_summaries = None


def load_summaries():
    """טוען פעם אחת בהרצה את תקצירי הכתבות מכל הפידים."""
    global _summaries
    if _summaries is not None:
        return _summaries
    _summaries = []
    now_utc = datetime.now(timezone.utc)
    for url in SUMMARY_FEEDS:
        host = urlparse(url).hostname
        try:
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            resp.raise_for_status()
            count = 0
            for item in ET.fromstring(resp.content).findall(".//item"):
                title = (item.findtext("title") or "").strip()
                text = html.unescape(re.sub(r"<[^>]+>", " ", item.findtext("description") or ""))
                text = re.sub(r"\s+", " ", text).strip()
                age = now_utc - parse_pub_date(item.findtext("pubDate"))
                if title and text and age.total_seconds() < 36 * 3600:
                    _summaries.append((title, text[:1200], host))
                    count += 1
            print(f"Summaries from {host}: {count}")
        except Exception as e:
            print(f"Summaries unavailable from {host}: {type(e).__name__}")
    return _summaries


def related_summaries(article, limit=8):
    tokens = title_tokens(article["title"])
    scored = []
    for title, text, host in load_summaries():
        in_title = len(title_tokens(title) & tokens)
        overlap = len(title_tokens(f"{title} {text}") & tokens)
        if in_title >= 1 and overlap >= 3:
            scored.append((in_title + overlap, f"{title} | {host}\n  {text}"))
    scored.sort(key=lambda x: x[0], reverse=True)
    return list(dict.fromkeys(t for _, t in scored))[:limit]


def related_headlines(article, limit=12):
    """כותרות של אתרים מאושרים אחרים על אותו אירוע."""
    tokens = title_tokens(article["title"])
    words = [w for w in re.findall(r"[A-Za-z0-9]+", article["title"]) if w.lower() in tokens]
    try:
        items = fetch_feed(
            build_google_news_url("when:1d " + " ".join(words[:5])), limit=40
        )
    except Exception as e:
        print(f"Related headlines unavailable: {type(e).__name__}")
        return []
    related = [
        i for i in items
        if i["title"] != article["title"] and len(title_tokens(i["title"]) & tokens) >= 2
    ]
    return [f"{i['title']} | {i['source']}" for i in related[:limit]]


search_blocked = False


def write_with_google_search(user_msg):
    """כתיבה עם חיפוש Google. מחזיר (פוסט, מקורות) או None אם לא זמין."""
    global search_blocked
    if search_blocked or GOOGLE_HOST not in os.environ["LLM_API_URL"]:
        return None
    for model in models_in_order():
        if time.monotonic() - RUN_STARTED > RESEARCH_BUDGET_SEC:
            print("Research time budget used up.")
            return None
        name = model.removeprefix("models/")
        print("Researching the story with Google Search...")
        try:
            resp = requests.post(
                f"https://{GOOGLE_HOST}/v1beta/models/{name}:generateContent",
                headers={"x-goog-api-key": os.environ["LLM_API_KEY"].strip()},
                json={
                    "systemInstruction": {"parts": [{"text": WRITER_PROMPT}]},
                    "contents": [{"role": "user", "parts": [{"text":
                        user_msg + "\n\nחפש בגוגל את פרטי הידיעה לפני הכתיבה, והעדף מקורות ראשוניים ועיתונות פיננסית."
                    }]}],
                    "tools": [{"google_search": {}}],
                },
                timeout=75,
            )
            if not resp.ok:
                print(f"Google Search writing failed: HTTP {resp.status_code}")
                if resp.status_code == 429:  # דורש חשבון Gemini בתשלום
                    print("Google Search is not available on this Gemini plan - skipping it.")
                    search_blocked = True
                    return None
                continue
            cand = resp.json()["candidates"][0]
            text = "".join(
                p.get("text", "") for p in cand["content"]["parts"] if not p.get("thought")
            )
            post = parse_post(text)
            chunks = (cand.get("groundingMetadata") or {}).get("groundingChunks") or []
            if not chunks:
                print("No search sources returned - not trusting this answer.")
                continue
            sources = []
            for c in chunks:
                title = (c.get("web") or {}).get("title")
                if title and title not in sources:
                    sources.append(title)
            return post, sources
        except (requests.exceptions.RequestException, ValueError, KeyError,
                IndexError, TypeError, AttributeError) as e:
            if isinstance(e, requests.exceptions.RequestException):
                STUCK_MODELS.add(model)
            print(f"Google Search writing failed: {type(e).__name__}: {str(e)[:150]}")
    return None


def write_full_post(data, article):
    """מרחיב ידיעה שנבחרה לפוסט מלא. מחזיר None אם התברר שלא כדאי לפרסם."""
    related = related_headlines(article)
    summaries = related_summaries(article)
    user_msg = (
        f"התאריך היום: {datetime.now(timezone.utc):%Y-%m-%d}\n"
        f"הידיעה: {article['title']} | {article['source']} | "
        f"פורסמה {article['pub_dt']:%Y-%m-%d %H:%M} UTC\n"
        "כותרות נוספות שאולי קשורות (התעלם ממה שלא שייך לאותו אירוע):\n"
        + ("\n".join(f"- {h}" for h in related) or "אין")
        + "\n\nתקצירי כתבות שאולי קשורים (התעלם ממה שלא שייך לאותו אירוע):\n"
        + ("\n".join(f"- {t}" for t in summaries) or "אין")
    )
    print(
        f"Writing full post ({len(related)} related headlines, "
        f"{len(summaries)} article summaries)..."
    )
    found = write_with_google_search(user_msg)
    if found:
        post, sources = found
        print(f"Post based on Google Search, {len(sources)} sources.")
    else:
        sources = []
        try:
            post = call_llm(WRITER_PROMPT, user_msg, parse_post)
        except RuntimeError as e:
            print(e)
            post = None
        print("Post based on headlines only." if post else "Full post unavailable - using short version.")
    if post is None:
        return data
    if post.get("skip"):
        print(f"Dropped after research: {post.get('reason', '')}")
        return None
    return {**post, "category": data["category"], "sources": sources}


def as_list(value):
    if not isinstance(value, list):
        value = [value] if value else []
    return [str(v).strip() for v in value if v and str(v).strip()]


def post_sections(data):
    """[(כותרת מקטע, טקסט)] לפי סדר ההופעה בפוסט."""
    bullets = lambda key, n: "\n".join(f"• {b}" for b in as_list(data.get(key))[:n])
    sections = [
        ("מה קרה", str(data["what_happened"]).strip()),
        ("הנתונים המרכזיים", bullets("key_facts", 4)),
        ("הרקע", str(data.get("background") or "").strip()),
        ("תובנות", bullets("insights", 4)),
        ("למה זה משנה", bullets("why_it_matters", 3)),
        ("על מה להסתכל עכשיו", bullets("watch_next", 3)),
    ]
    return [(title, text) for title, text in sections if text]


def build_discord_embed(data, link, source_name):
    body = "\n\n".join(f"**{t}**\n{x}" for t, x in post_sections(data))
    footer = f"\n\nמקור: [{source_name}]({link})"
    if data.get("sources"):
        footer += "\nמקורות נוספים: " + ", ".join(data["sources"][:5])
    embed = {
        "title": str(data["headline"]).strip()[:256],
        "description": body[: 4096 - len(footer)] + footer,
        "color": CATEGORY_COLORS.get(data.get("category", ""), 0x3498DB),
        "footer": {"text": "IlanKuv Market Radar"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return {"embeds": [embed]}


def build_whatsapp_text(data, link, source_name):
    parts = [f"*{str(data['headline']).strip()}*"]
    parts += [f"*{t}*\n{x}" for t, x in post_sections(data)]
    parts.append(f"לקריאה ב-{source_name}:\n{link}")
    return "\n\n".join(parts)


def split_text(text, size=1900):
    """מחלק הודעה ארוכה בין שורות, לפי מגבלת האורך של דיסקורד."""
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > size:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:size])
            line = line[size:]
        if current and len(current) + len(line) + 1 > size:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current.strip():
        chunks.append(current)
    return chunks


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
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # היומן מתעדכן בזמן אמת
    if DRY_RUN:
        print("=== TEST RUN: nothing is sent or saved ===")
    cache = {"seen_ids": [], "sent_headlines": []} if DRY_RUN else load_cache()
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
    if not DRY_RUN:
        save_cache(cache)

    if not selected:
        print("Nothing strong enough right now.")
        return
    if waiting:
        print(f"{len(waiting)} more item(s) will be considered again next run.")

    failures = 0
    for score, data, article in to_send:
        full = write_full_post(data, article)
        if full is None:
            cache["seen_ids"].append(article["id"])
            if not DRY_RUN:
                save_cache(cache)
            continue
        data = full
        if DRY_RUN:
            embed = build_discord_embed(data, article["link"], article["source"])["embeds"][0]
            print(f"----- score {score} -----\n{embed['title']}\n\n{embed['description']}\n-----")
            continue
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
                for chunk in split_text(wa_text):
                    send_discord({"content": chunk}, preview_webhook)
            except requests.exceptions.RequestException as e:
                print(f"WhatsApp preview failed ({type(e).__name__}) - continuing.")
        try:
            send_whatsapp(wa_text)
        except requests.exceptions.RequestException as e:
            print(f"WhatsApp send failed ({type(e).__name__}) - continuing.")

    # יוצאים עם שגיאה רק אם שום דבר לא נשלח. אחרת GitHub מדלג על שמירת הזיכרון
    # ומה שכבר נשלח יישלח שוב בהרצה הבאה.
    if failures and failures == len(to_send):
        raise SystemExit(f"All {failures} Discord message(s) failed.")


if __name__ == "__main__":
    main()