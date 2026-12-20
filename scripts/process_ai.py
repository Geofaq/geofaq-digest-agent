import os
import json
import re
from datetime import datetime, timezone, date

import psycopg2
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DB_URL = os.getenv("SUPABASE_DB_URL")
MODEL = os.getenv("OPENAI_MODEL") or "gpt-6-luna"

if not OPENAI_API_KEY:
    raise RuntimeError("OPENAI_API_KEY is missing.")
if not DB_URL:
    raise RuntimeError("SUPABASE_DB_URL is missing.")

client = OpenAI(api_key=OPENAI_API_KEY)


def model_params(temperature: float) -> dict:
    """
    Старые модели GPT-4.x принимают temperature.
    Новые (gpt-6-luna и др.) по умолчанию «рассуждают»; reasoning_effort="none"
    даёт поведение ближе к старому, temperature не передаём.
    """
    if MODEL.startswith("gpt-4"):
        return {"temperature": temperature}
    return {"reasoning_effort": "none"}


def db_connect():
    try:
        return psycopg2.connect(DB_URL, connect_timeout=20)
    except psycopg2.OperationalError as e:
        if "password authentication failed" in str(e):
            raise RuntimeError(
                "База Supabase не приняла пароль из секрета SUPABASE_DB_URL. "
                "Скопируйте свежую строку подключения (Session pooler) в Supabase "
                "и обновите секрет в Settings -> Secrets and variables -> Actions."
            ) from e
        raise

FETCH_QUERY = """
select id, source, url, text, published_at, metrics
from content_ai.ai_feed
where published_at >= now() - interval '24 hours'
  and length(text) >= 200
  and text !~* 'голосуем реакциями|правильные ответы|соберем \\d+ реакц'
order by published_at desc
limit 300;
"""


def fetch_items():
    conn = db_connect()
    cur = conn.cursor()

    cur.execute(FETCH_QUERY)
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]

    items = []
    for row in rows:
        item = dict(zip(cols, row))

        pa = item.get("published_at")
        if hasattr(pa, "isoformat"):
            item["published_at"] = pa.isoformat()

        if item.get("metrics") is None:
            item["metrics"] = {}

        items.append(item)

    cur.close()
    conn.close()
    return items


def build_prompt(items):
    schema_hint = {
        "top_topics": "array(5)",
        "what_is_growing": "array",
        "geofaq_ideas": "array",
        "digest": {
            "title": "string",
            "bullets": "array(string)",
            "links": "array({title,url})"
        }
    }

    return (
        "Ты аналитик GeoFAQ.\n"
        "На основе списка материалов за сутки сформируй:\n"
        "1) top_topics — РОВНО 5 тем дня\n"
        "2) what_is_growing — сигналы роста\n"
        "3) geofaq_ideas — идеи для GeoFAQ\n"
        "4) digest — объект {title, bullets[], links[{title,url}]}\n\n"
        "Верни строго валидный JSON. Без markdown. Без ```.\n"
        f"Схема:\n{json.dumps(schema_hint, ensure_ascii=False)}\n\n"
        f"Дата (UTC): {datetime.now(timezone.utc).date().isoformat()}\n\n"
        f"Items:\n{json.dumps(items, ensure_ascii=False, default=str)}"
    )


def clean_json(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def repair_json(bad_text: str) -> dict:
    repair_prompt = (
        "Исправь текст так, чтобы он стал валидным JSON и соответствовал схеме.\n"
        "Верни только JSON, без markdown.\n\n"
        f"{bad_text}"
    )

    resp = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": "Return ONLY valid JSON."},
            {"role": "user", "content": repair_prompt},
        ],
        **model_params(0.0),
    )

    fixed = clean_json(resp.choices[0].message.content)
    return json.loads(fixed)


def analyze_with_ai(items):
    prompt = build_prompt(items)

    resp = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": "Return ONLY valid JSON. No markdown."},
            {"role": "user", "content": prompt},
        ],
        **model_params(0.2),
    )

    text = clean_json(resp.choices[0].message.content)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return repair_json(text)


def ensure_list(x):
    if x is None:
        return []
    if isinstance(x, list):
        return x
    if isinstance(x, str):
        return [x.strip()] if x.strip() else []
    return []


def render_markdown(result):
    if not isinstance(result, dict):
        return "# GeoFAQ Digest\n\n- Ошибка формата результата\n"

    digest = result.get("digest", {})

    if isinstance(digest, str):
        title = "GeoFAQ Digest"
        bullets = [digest.strip()] if digest.strip() else []
        links = []
    elif isinstance(digest, dict):
        title = digest.get("title") or "GeoFAQ Digest"
        bullets = ensure_list(digest.get("bullets"))
        links = ensure_list(digest.get("links"))
    else:
        title = "GeoFAQ Digest"
        bullets = []
        links = []

    md = f"# {title}\n\n"

    if bullets:
        for b in bullets:
            md += f"- {b}\n"
    else:
        md += "- (Пустой дайджест)\n"

    if links:
        md += "\n## Ссылки\n"
        for l in links:
            if isinstance(l, dict):
                t = (l.get("title") or "link").strip()
                u = (l.get("url") or "").strip()
                if u:
                    md += f"- {t}: {u}\n"
            elif isinstance(l, str) and l.strip():
                md += f"- {l.strip()}\n"

    return md


def save_digest(result_json, digest_md, items_count):
    """
    Таблица content_ai.digest_runs: kind in ('daily','weekly').
    Уникального ограничения на kind в базе нет, поэтому ON CONFLICT (kind)
    не работает. Обновляем последнюю строку 'daily', а если её нет, вставляем новую.
    """
    conn = db_connect()
    cur = conn.cursor()

    params = (
        date.today(),
        items_count,
        MODEL,
        json.dumps(result_json, ensure_ascii=False),
        digest_md,
    )

    cur.execute(
        """
        update content_ai.digest_runs
        set run_date    = %s,
            items_count = %s,
            model       = %s,
            result_json = %s,
            digest_md   = %s,
            created_at  = now()
        where id = (
            select id from content_ai.digest_runs
            where kind = 'daily'
            order by created_at desc nulls last
            limit 1
        );
        """,
        params,
    )

    if cur.rowcount == 0:
        cur.execute(
            """
            insert into content_ai.digest_runs
                (kind, run_date, items_count, model, result_json, digest_md)
            values
                ('daily', %s, %s, %s, %s, %s);
            """,
            params,
        )

    conn.commit()
    cur.close()
    conn.close()


def main():
    print("Fetching items...")
    items = fetch_items()
    print(f"Fetched {len(items)} items")

    if not items:
        print("No items found.")
        return

    print("Analyzing with AI...")
    result = analyze_with_ai(items)

    print("Rendering markdown...")
    digest_md = render_markdown(result)

    print("Saving to database...")
    save_digest(result, digest_md, len(items))

    print("Done.")


if __name__ == "__main__":
    main()
