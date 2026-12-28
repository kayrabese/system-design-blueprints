from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import random
import re
import shutil
import time
import urllib.error
import urllib.request

TOPICS_PATH = Path("topics.json")
ROOT_README_PATH = Path("README.md")
API_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
DEFAULT_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite")

MAX_ATTEMPTS = 3
API_MAX_RETRIES = 3
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
FALLBACK_STATUS_CODES = {404, 429, 500, 502, 503, 504}
REQUIRED_TOPIC_KEYS = ("slug", "title", "category", "scale", "description")

# Dogal dagilim ayarlari (diger repolarla ortak API kotasini guvenli kullanmak icin 3-6/gun)
DAILY_MIN_BLUEPRINTS = int(os.getenv("DAILY_MIN_BLUEPRINTS", "3"))
DAILY_MAX_BLUEPRINTS = int(os.getenv("DAILY_MAX_BLUEPRINTS", "6"))
WINDOW_END_HOUR_UTC = int(os.getenv("WINDOW_END_HOUR_UTC", "21"))
JITTER_MAX_SECONDS = int(os.getenv("JITTER_MAX_SECONDS", "120"))

VALID_MERMAID_HEADERS = (
    "flowchart",
    "graph",
    "sequencediagram",
    "erdiagram",
    "statediagram",
    "classdiagram",
)

REQUIRED_SECTION_KEYWORDS = (
    ("gereksinim", "Problem / Gereksinimler"),
    ("kapasite", "Kapasite Tahmini"),
    ("mimari", "Mimari Tasarım"),
    ("veri", "Veri Modeli / API"),
    ("trade", "Trade-off Analizi"),
    ("olcek", "Darboğazlar ve Ölçekleme"),
)


def normalize_tr(text: str) -> str:
    """Turkce karakterleri ASCII karsiliklarina indirger (baslik eslestirme icin)."""
    table = str.maketrans("çğıİöşüÇĞÖŞÜ", "cgiiosucgosu")
    return text.translate(table).lower()


class QuotaExhaustedError(RuntimeError):
    """Tum modellerde Gemini API kotasi (429) doldugunda firlatilir."""


def set_github_output(key: str, value: str) -> None:
    output_file = os.getenv("GITHUB_OUTPUT")
    if output_file:
        clean_value = str(value).replace("\r", " ").replace("\n", " ").strip()
        with open(output_file, "a", encoding="utf-8") as f:
            f.write(f"{key}={clean_value}\n")


def get_model_chain() -> list[str]:
    raw_models = os.getenv("LLM_MODELS", "").strip()
    if raw_models:
        models = [m.strip() for m in raw_models.split(",") if m.strip()]
        if models:
            return models
    single_model = os.getenv("LLM_MODEL", "").strip()
    if single_model:
        return [single_model]
    return list(DEFAULT_MODELS)


def get_daily_target(
    date_str: str,
    min_count: int = DAILY_MIN_BLUEPRINTS,
    max_count: int = DAILY_MAX_BLUEPRINTS,
) -> int:
    if max_count <= min_count:
        return min_count
    digest = hashlib.sha256(f"blueprint-target:{date_str}".encode("utf-8")).digest()
    span = max_count - min_count + 1
    return min_count + (int.from_bytes(digest[:4], "big") % span)


def should_run_in_slot(
    date_str: str,
    utc_hour: int,
    done_today: int,
    daily_target: int,
    window_end_hour: int = WINDOW_END_HOUR_UTC,
) -> bool:
    remaining = daily_target - done_today
    if remaining <= 0:
        return False

    slots_left = max(1, window_end_hour - utc_hour + 1)
    if remaining >= slots_left:
        return True

    digest = hashlib.sha256(f"blueprint-slot:{date_str}:{utc_hour}:{done_today}".encode("utf-8")).digest()
    roll = int.from_bytes(digest[:4], "big") / 0xFFFFFFFF
    return roll < (remaining / slots_left)


def call_gemini_text(messages: list[dict], temperature: float = 0.3, json_mode: bool = False) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY ortam degiskeni tanimli degil!")

    models = get_model_chain()
    last_error: Exception | None = None
    all_quota_exhausted = True

    for model_idx, model_name in enumerate(models):
        has_fallback = model_idx < len(models) - 1
        payload: dict = {
            "model": model_name,
            "messages": messages,
            "temperature": temperature,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        req = urllib.request.Request(
            API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )

        body = None
        for retry in range(1, API_MAX_RETRIES + 1):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")
                if exc.code in RETRYABLE_STATUS_CODES and retry < API_MAX_RETRIES:
                    wait_seconds = 5 * (2 ** (retry - 1))
                    print(
                        f"[{model_name}] gecici hata ({exc.code}), "
                        f"{wait_seconds} sn beklenip tekrar denenecek ({retry}/{API_MAX_RETRIES})...",
                        flush=True,
                    )
                    time.sleep(wait_seconds)
                    continue

                if exc.code != 429:
                    all_quota_exhausted = False

                if has_fallback and exc.code in FALLBACK_STATUS_CODES:
                    next_model = models[model_idx + 1]
                    print(
                        f"[{model_name}] basarisiz ({exc.code}), yedek modele geciliyor: [{next_model}]",
                        flush=True,
                    )
                    last_error = exc
                    break

                if exc.code == 429:
                    raise QuotaExhaustedError(f"Gemini API kotasi doldu (429): {err_body}") from exc
                raise RuntimeError(f"Gemini API hatasi ({exc.code}): {err_body}") from exc
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                all_quota_exhausted = False
                if retry < API_MAX_RETRIES:
                    wait_seconds = 5 * (2 ** (retry - 1))
                    print(
                        f"[{model_name}] baglanti hatasi ({exc}), "
                        f"{wait_seconds} sn beklenip tekrar denenecek ({retry}/{API_MAX_RETRIES})...",
                        flush=True,
                    )
                    time.sleep(wait_seconds)
                    continue

                if has_fallback:
                    next_model = models[model_idx + 1]
                    print(
                        f"[{model_name}] baglanti hatasi ({exc}), yedek modele geciliyor: [{next_model}]",
                        flush=True,
                    )
                    last_error = exc
                    break

                raise RuntimeError(f"Gemini API baglanti hatasi: {exc}") from exc

        if body is not None:
            choices = body.get("choices") if isinstance(body, dict) else None
            if not choices or not isinstance(choices, list):
                raise ValueError(f"Beklenmeyen API yanit yapisi: {body}")
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Model bos metin dondurdu.")
            return content.strip()

    if all_quota_exhausted:
        raise QuotaExhaustedError("Tum modellerde Gemini API kotasi doldu (429).") from last_error
    raise RuntimeError(f"Tum modeller basarisiz oldu ({', '.join(models)}): {last_error}") from last_error


def extract_json_object(raw_content: str) -> dict:
    cleaned = raw_content.strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        stripped = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped).strip()
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        parsed = json.loads(stripped[start : end + 1])

    if not isinstance(parsed, dict):
        raise ValueError("Model ciktisi JSON nesnesi degil.")
    return parsed


def sanitize_slug(raw_slug: str) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", raw_slug.lower()).strip("_")
    return slug[:40] or "system_blueprint"


def clean_markdown_output(raw_md: str) -> str:
    """Model tum dokumani dis ```markdown ... ``` ile sardiysa temizler."""
    text = raw_md.strip()
    if re.match(r"^```(?:markdown|md)\s*\n", text, flags=re.IGNORECASE) and text.endswith("```"):
        text = re.sub(r"^```(?:markdown|md)\s*\n", "", text, count=1, flags=re.IGNORECASE)
        text = text[:-3].rstrip()
    return text + "\n"


def validate_blueprint_markdown(md_text: str) -> list[str]:
    """Uretilen sistem tasarimi dokumaninin yapisini ve Mermaid diyagramlarini dogrular."""
    errors: list[str] = []
    if len(md_text.strip()) < 800:
        errors.append("Dokuman cok kisa (en az 800 karakter olmali).")

    if not re.search(r"^#\s+.+", md_text, flags=re.MULTILINE):
        errors.append("Ana baslik (# Baslik) eksik.")

    headings_norm = normalize_tr("\n".join(re.findall(r"^#{1,3}\s+(.+)$", md_text, flags=re.MULTILINE)))
    for keyword, label in REQUIRED_SECTION_KEYWORDS:
        if keyword not in headings_norm:
            errors.append(f"Gerekli bolum basligi eksik: {label} ('{keyword}')")

    mermaid_blocks = re.findall(r"```mermaid\s*\n(.*?)```", md_text, flags=re.DOTALL | re.IGNORECASE)
    if not mermaid_blocks:
        errors.append("En az 1 adet ```mermaid``` diyagram blogu zorunludur.")
    else:
        for idx, block in enumerate(mermaid_blocks, start=1):
            lines = [ln.strip() for ln in block.splitlines() if ln.strip() and not ln.strip().startswith("%%")]
            if len(lines) < 3:
                errors.append(f"Mermaid blogu #{idx} cok kisa (en az 3 satir olmali).")
                continue
            first_token = lines[0].split()[0].lower()
            if not any(first_token.startswith(h) for h in VALID_MERMAID_HEADERS):
                errors.append(f"Mermaid blogu #{idx} gecersiz diyagram tipiyle basliyor: '{lines[0]}'")
            if not any(arrow in block for arrow in ("-->", "->>", "-->>", "---", "||--", "}o--", "o|--")):
                errors.append(f"Mermaid blogu #{idx} icinde baglanti/ok tanimi bulunamadi.")
            if "<br" in block.lower() or "<div" in block.lower():
                errors.append(f"Mermaid blogu #{idx} icinde HTML etiketi kullanilmamali.")
            for line_no, raw_ln in enumerate(lines[1:], start=2):
                if raw_ln.count('"') % 2 != 0:
                    errors.append(f"Mermaid blogu #{idx} satir {line_no}: dengesiz cift tirnak.")
                    break
                if raw_ln.count("[") != raw_ln.count("]"):
                    errors.append(f"Mermaid blogu #{idx} satir {line_no}: dengesiz koseli parantez.")
                    break

    return errors


def invent_new_topic(existing_topics: list[dict]) -> dict:
    """topics.json tukendiginde Gemini ile benzersiz yeni bir sistem tasarimi konusu uretir."""
    existing_titles = {t["title"].strip().lower() for t in existing_topics if "title" in t}
    existing_ids = {t["id"] for t in existing_topics if "id" in t}
    next_num = len(existing_topics) + 1

    messages = [
        {
            "role": "system",
            "content": (
                "Sen kidemli bir Staff System Architect'sin. Gercek dunyada buyuk olcekli, mulakatlarda "
                "sik sorulan benzersiz bir Sistem Tasarimi konusu oner. "
                "SADECE su 5 string anahtara sahip duz bir JSON dondur:\n"
                '{"slug": "kisa_snake_case", "title": "Turkce Baslik", "category": "...", "scale": "orn. 50M DAU", "description": "Turkce kisa ozet"}'
            ),
        },
        {
            "role": "user",
            "content": (
                "Daha once tasarlanan sistemler:\n"
                + "\n".join(f"- {t['title']}" for t in existing_topics[-50:])
                + "\n\nBunlardan farkli, gercekci ve ilginc yeni bir sistem tasarimi konusu oner."
            ),
        },
    ]

    last_error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            raw = call_gemini_text(messages, temperature=0.7, json_mode=True)
            topic_data = extract_json_object(raw)
            missing = [
                k for k in REQUIRED_TOPIC_KEYS
                if not isinstance(topic_data.get(k), str) or not topic_data[k].strip()
            ]
            if missing:
                raise ValueError(f"Eksik alanlar: {', '.join(missing)}")

            title = topic_data["title"].strip()
            if title.lower() in existing_titles:
                raise ValueError(f"Tekrar eden konu onerildi: {title}")

            slug = sanitize_slug(topic_data["slug"])
            candidate_id = f"{next_num:03d}_{slug}"
            suffix = 2
            while candidate_id in existing_ids or (Path("blueprints") / candidate_id).exists():
                candidate_id = f"{next_num:03d}_{slug}_{suffix}"
                suffix += 1

            new_item = {
                "id": candidate_id,
                "title": title,
                "category": topic_data["category"].strip(),
                "scale": topic_data["scale"].strip(),
                "description": topic_data["description"].strip(),
                "status": "pending",
            }
            existing_topics.append(new_item)
            return new_item
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            print(f"Yeni konu uretimi deneme {attempt} hatasi: {exc}", flush=True)
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Onceki oneri gecersizdi ({exc}). Listede olmayan yeni bir konu sec ve "
                        'SADECE "slug", "title", "category", "scale", "description" anahtarli JSON dondur.'
                    ),
                }
            )

    raise RuntimeError(f"Yeni konu {MAX_ATTEMPTS} denemede uretilemedi: {last_error}")


def get_or_create_next_topic(topics: list[dict]) -> dict:
    for item in topics:
        if item.get("status") == "pending":
            return item
    print("Bekleyen konu kalmadi; Gemini ile yeni sistem tasarimi konusu uretiliyor...", flush=True)
    return invent_new_topic(topics)


def update_root_readme(item: dict) -> None:
    if not ROOT_README_PATH.exists():
        return

    content = ROOT_README_PATH.read_text(encoding="utf-8")
    marker = "<!-- BLUEPRINT_LIST -->"
    placeholder = "*İlk otomatik sistem tasarımı blueprint'i bekleniyor...*"
    new_entry = (
        f"- **[{item['title']}](./blueprints/{item['id']}/README.md)** "
        f"`{item['category']}` · `{item['scale']}` — {item['description']}"
    )

    if new_entry in content:
        return

    content = content.replace(f"{placeholder}\n", "")
    content = content.replace(placeholder, "")
    if marker in content:
        content = content.replace(marker, f"{marker}\n{new_entry}", 1)
    else:
        content = content.rstrip() + f"\n\n{new_entry}\n"

    ROOT_README_PATH.write_text(content, encoding="utf-8")


def main(now_utc: datetime | None = None) -> None:
    if not TOPICS_PATH.exists():
        raise FileNotFoundError("topics.json bulunamadi.")

    now = now_utc or datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    force_run = os.getenv("FORCE_RUN", "").strip().lower() in {"1", "true", "yes"}

    topics = json.loads(TOPICS_PATH.read_text(encoding="utf-8"))
    daily_target = get_daily_target(today_str)
    done_today = sum(1 for t in topics if t.get("completed_at") == today_str)

    if not force_run:
        if done_today >= daily_target:
            print(f"Bugunku hedef ({done_today}/{daily_target}) zaten tamamlandi. Atlaniyor.", flush=True)
            set_github_output("has_new_blueprint", "false")
            return

        if not should_run_in_slot(today_str, now.hour, done_today, daily_target):
            print(
                f"Dogal dagilim geregi bu saat ({now.hour:02d}:00 UTC) atlandi "
                f"(bugun {done_today}/{daily_target}).",
                flush=True,
            )
            set_github_output("has_new_blueprint", "false")
            return

        jitter_max = int(os.getenv("JITTER_MAX_SECONDS", str(JITTER_MAX_SECONDS)))
        if jitter_max > 0:
            delay = random.randint(0, jitter_max)
            print(f"Dogal zamanlama icin {delay} sn bekleniyor...", flush=True)
            time.sleep(delay)

    print(
        f"Gunluk ilerleme: {done_today}/{daily_target} (Tarih: {today_str}, Modeller: {' -> '.join(get_model_chain())})",
        flush=True,
    )

    try:
        item = get_or_create_next_topic(topics)
    except QuotaExhaustedError as exc:
        print(f"Kota sinirina ulasildi, bugunluk temiz cikiliyor: {exc}", flush=True)
        set_github_output("has_new_blueprint", "false")
        return

    print(f"Secilen blueprint: {item['id']} — {item['title']}", flush=True)

    system_prompt = (
        "Sen bir Staff Software & System Architect'sin. Verilen sistem tasarimi konusu icin "
        "GitHub'da portfolio olarak sergilenecek kalitede, net, somut rakamli ve Turkce bir "
        "Markdown dokumani yaz.\n"
        "KESIN KURALLAR:\n"
        "1. Yaniti SADECE saf Markdown olarak ver (JSON kullanma, tum cevabi tek ```markdown bloguna sarma).\n"
        "2. Asagidaki 6 bolum basligini mutlaka icer:\n"
        "   - # <Sistem Adi>\n"
        "   - ## 1. Problem ve Gereksinimler (Fonksiyonel & Fonksiyonel Olmayan)\n"
        "   - ## 2. Kapasite Tahmini (QPS, Depolama, Bant Genisligi)\n"
        "   - ## 3. Yuksek Seviye Mimari (en az 1 adet gecerli ```mermaid flowchart TD``` ve tercihen 1 adet ```mermaid sequenceDiagram```)\n"
        "   - ## 4. Veri Modeli ve API Tasarimi\n"
        "   - ## 5. Trade-off Analizi (Markdown tablosu ile)\n"
        "   - ## 6. Darbogazlar, Hata Toleransi ve Olcekleme\n"
        "3. Mermaid kurallari: Node etiketlerinde ozel karakter veya parantez varsa cift tirnak icine al "
        '(orn. A["API Gateway (L7)"]). HTML etiketi (<br>, <div>) KULLANMA.\n'
    )

    user_prompt = (
        f"Konu ID: {item['id']}\n"
        f"Baslik: {item['title']}\n"
        f"Kategori: {item['category']}\n"
        f"Hedef Olcek: {item['scale']}\n"
        f"Ozet: {item['description']}\n\n"
        "Gercekci rakamlar, net mimari kararlar ve hatasiz Mermaid diyagramlariyla kapsamli blueprint'i yaz."
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    blueprint_dir = Path("blueprints") / item["id"]
    blueprint_dir.mkdir(parents=True, exist_ok=True)
    blueprint_file = blueprint_dir / "README.md"

    valid = False
    last_errors: list[str] = []

    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"--- Deneme {attempt}/{MAX_ATTEMPTS} ---", flush=True)
        try:
            raw_md = call_gemini_text(messages, temperature=0.3, json_mode=False)
        except QuotaExhaustedError as exc:
            print(f"Kota sinirina ulasildi, temiz cikiliyor: {exc}", flush=True)
            shutil.rmtree(blueprint_dir, ignore_errors=True)
            set_github_output("has_new_blueprint", "false")
            return

        cleaned_md = clean_markdown_output(raw_md)
        errors = validate_blueprint_markdown(cleaned_md)
        if not errors:
            blueprint_file.write_text(cleaned_md, encoding="utf-8")
            valid = True
            print(f"Basarili! Blueprint kalite kapisindan {attempt}. denemede gecti.", flush=True)
            break

        last_errors = errors
        print(f"Deneme {attempt} dogrulama hatalari: {errors}", flush=True)
        messages.append({"role": "assistant", "content": cleaned_md})
        messages.append(
            {
                "role": "user",
                "content": (
                    "Dokuman asagidaki kalite kapisindan gecemedi:\n- "
                    + "\n- ".join(errors)
                    + "\n\nLutfen bu eksikleri giderip dokumanin tam ve duzeltilmis halini saf Markdown olarak ver."
                ),
            }
        )

    if not valid:
        shutil.rmtree(blueprint_dir, ignore_errors=True)
        raise RuntimeError(f"{MAX_ATTEMPTS} denemede gecerli blueprint uretilemedi: {last_errors}")

    item["status"] = "completed"
    item["completed_at"] = today_str
    TOPICS_PATH.write_text(
        json.dumps(topics, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    update_root_readme(item)

    set_github_output("has_new_blueprint", "true")
    set_github_output("blueprint_id", item["id"])
    set_github_output("blueprint_title", item["title"])
    set_github_output("blueprint_category", item["category"])

    print(f"Blueprint hazir ({done_today + 1}/{daily_target}): {blueprint_file}", flush=True)


if __name__ == "__main__":
    main()
