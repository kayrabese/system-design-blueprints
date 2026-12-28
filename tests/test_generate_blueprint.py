from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import generate_blueprint as gb


def make_http_response(content: str) -> MagicMock:
    payload = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
    resp = MagicMock()
    resp.read.return_value = payload
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def make_http_error(code: int, message: str = "err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=gb.API_URL,
        code=code,
        msg=message,
        hdrs={},
        fp=io.BytesIO(message.encode("utf-8")),
    )


VALID_BLUEPRINT_MD = """# Yüksek Ölçekli URL Kısaltıcı (TinyURL)

## 1. Problem ve Gereksinimler
- Fonksiyonel: Uzun URL'leri 7 karakterlik kısa kodlara çevirme ve yönlendirme.
- Fonksiyonel Olmayan: %99.99 erişilebilirlik, p99 < 20ms okuma gecikmesi, 100M DAU.

## 2. Kapasite Tahmini
- Yazma QPS: ~1.150 istek/sn (100M yeni URL / gün).
- Okuma QPS: ~11.500 istek/sn (10:1 okuma/yazma oranı).
- 5 yıllık depolama: ~180B kayıt x 500 byte ≈ 90 TB.

## 3. Yüksek Seviye Mimari

```mermaid
flowchart TD
    Client["İstemci (Browser / Mobile)"] --> LB["Load Balancer (L7)"]
    LB --> API["URL Service Cluster"]
    API --> Cache["Redis Cache Cluster"]
    API --> DB["Sharded PostgreSQL"]
```

```mermaid
sequenceDiagram
    Client->>API: GET /abc1234
    API->>Cache: GET abc1234
    Cache-->>API: https://example.com
    API-->>Client: 302 Found
```

## 4. Veri Modeli ve API Tasarimi
- `POST /api/v1/urls` -> `{"short_code": "aB9x2K1"}`
- `GET /{short_code}` -> HTTP 302 yönlendirme.
- Tablo: `urls(id BIGINT PK, short_code VARCHAR(8) UNIQUE, long_url TEXT, created_at TIMESTAMP)`.

## 5. Trade-off Analizi

| Karar | Seçenek A | Seçenek B | Tercih |
| --- | --- | --- | --- |
| Yönlendirme | 301 Permanent | 302 Temporary | Analitik için 302 |
| ID Üretimi | Hash + Çakışma | Snowflake + Base62 | Çakışmasız Base62 |

## 6. Darboğazlar, Hata Toleransı ve Ölçekleme
- Sıcak anahtarlar (hot keys) için CDN + L1 lokal önbellek kullanılır.
- Veritabanı `short_code` hash'ine göre yatay olarak bölünür (sharding) ve çok bölgeli read-replica ile ölçeklenir.
"""


class TestSystemDesignBlueprints(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        os.chdir(self.tmp_path)

        (self.tmp_path / "README.md").write_text(
            "# System Design Blueprints\n\n<!-- BLUEPRINT_LIST -->\n*İlk otomatik sistem tasarımı blueprint'i bekleniyor...*\n",
            encoding="utf-8",
        )
        (self.tmp_path / "topics.json").write_text(
            json.dumps(
                [
                    {
                        "id": "001_url_shortener",
                        "title": "URL Shortener",
                        "category": "Core Web Systems",
                        "scale": "100M DAU",
                        "description": "Base62 URL kisaltici.",
                        "status": "pending",
                    }
                ],
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self.tmp.cleanup()

    def test_validate_blueprint_accepts_valid_turkish_and_ascii_headings(self) -> None:
        self.assertEqual(gb.validate_blueprint_markdown(VALID_BLUEPRINT_MD), [])
        ascii_md = VALID_BLUEPRINT_MD.replace("Ölçekleme", "Olcekleme").replace("Yüksek", "Yuksek")
        self.assertEqual(gb.validate_blueprint_markdown(ascii_md), [])

    def test_validate_blueprint_rejects_broken_mermaid_and_html_tags(self) -> None:
        bad_md = VALID_BLUEPRINT_MD.replace("flowchart TD", "gantt")
        errs = gb.validate_blueprint_markdown(bad_md)
        self.assertTrue(any("gecersiz diyagram tipi" in e for e in errs))

        html_md = VALID_BLUEPRINT_MD.replace('LB["Load Balancer (L7)"]', 'LB["Load<br/>Balancer"]')
        errs_html = gb.validate_blueprint_markdown(html_md)
        self.assertTrue(any("HTML etiketi" in e for e in errs_html))

        unbalanced_quote_md = VALID_BLUEPRINT_MD.replace('LB["Load Balancer (L7)"]', 'LB["Load Balancer (L7)]')
        errs_quote = gb.validate_blueprint_markdown(unbalanced_quote_md)
        self.assertTrue(any("dengesiz cift tirnak" in e for e in errs_quote))

        unbalanced_bracket_md = VALID_BLUEPRINT_MD.replace('LB["Load Balancer (L7)"]', 'LB["Load Balancer (L7)"')
        errs_bracket = gb.validate_blueprint_markdown(unbalanced_bracket_md)
        self.assertTrue(any("dengesiz koseli parantez" in e for e in errs_bracket))

    def test_daily_target_varies_between_3_and_6_and_pacing_hits_target(self) -> None:
        targets = [gb.get_daily_target(f"2026-12-{day:02d}", 3, 6) for day in range(1, 31)]
        self.assertTrue(all(3 <= t <= 6 for t in targets))
        self.assertGreaterEqual(len(set(targets)), 3)

        for day in range(1, 15):
            date_str = f"2026-12-{day:02d}"
            target = gb.get_daily_target(date_str, 3, 6)
            done = 0
            for hour in range(6, 22):
                if gb.should_run_in_slot(date_str, hour, done, target, window_end_hour=21):
                    done += 1
            self.assertEqual(done, target)

    def test_self_healing_fixes_missing_mermaid_on_second_attempt(self) -> None:
        gh_out = self.tmp_path / "github_output.txt"
        broken_md = "# Eksik Tasarim\n\nCok kisa ve diyagramsiz."
        with (
            patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "test-key",
                    "GITHUB_OUTPUT": str(gh_out),
                    "FORCE_RUN": "true",
                    "JITTER_MAX_SECONDS": "0",
                },
            ),
            patch("urllib.request.urlopen") as mock_open,
        ):
            mock_open.side_effect = [
                make_http_response(broken_md),
                make_http_response(f"```markdown\n{VALID_BLUEPRINT_MD}\n```"),
            ]
            gb.main(now_utc=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc))

        bp_file = self.tmp_path / "blueprints" / "001_url_shortener" / "README.md"
        self.assertTrue(bp_file.exists())
        self.assertNotIn("```markdown", bp_file.read_text(encoding="utf-8"))
        self.assertIn("has_new_blueprint=true", gh_out.read_text(encoding="utf-8"))
        self.assertIn("URL Shortener", (self.tmp_path / "README.md").read_text(encoding="utf-8"))

    def test_fallback_model_and_auto_invent_topic(self) -> None:
        # Mevcut konuyu tamamlanmis yap -> otomatik yeni konu uretsin
        topics = json.loads((self.tmp_path / "topics.json").read_text(encoding="utf-8"))
        topics[0]["status"] = "completed"
        (self.tmp_path / "topics.json").write_text(json.dumps(topics), encoding="utf-8")

        new_topic_json = json.dumps(
            {
                "slug": "metrics_tsdb",
                "title": "Dağıtık Zaman Serisi Veritabanı (TSDB)",
                "category": "Observability",
                "scale": "10M Metrik/sn",
                "description": "Gorilla sıkıştırma ve TSM tabanlı metrik depolama.",
            }
        )

        with (
            patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "test-key",
                    "LLM_MODELS": "primary-model,backup-model",
                    "FORCE_RUN": "true",
                    "JITTER_MAX_SECONDS": "0",
                },
            ),
            patch("urllib.request.urlopen") as mock_open,
            patch("time.sleep"),
        ):
            mock_open.side_effect = [
                make_http_error(404, "NOT_FOUND"),         # invent_new_topic -> fallback
                make_http_response(new_topic_json),        # invent_new_topic -> backup succeeds
                make_http_response(VALID_BLUEPRINT_MD),    # blueprint generation
            ]
            gb.main(now_utc=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc))

        updated_topics = json.loads((self.tmp_path / "topics.json").read_text(encoding="utf-8"))
        self.assertEqual(len(updated_topics), 2)
        self.assertEqual(updated_topics[1]["id"], "002_metrics_tsdb")
        self.assertEqual(updated_topics[1]["status"], "completed")
        self.assertTrue((self.tmp_path / "blueprints" / "002_metrics_tsdb" / "README.md").exists())

    def test_quota_exhausted_exits_cleanly(self) -> None:
        gh_out = self.tmp_path / "github_output.txt"
        with (
            patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "test-key",
                    "GITHUB_OUTPUT": str(gh_out),
                    "FORCE_RUN": "true",
                    "JITTER_MAX_SECONDS": "0",
                },
            ),
            patch("urllib.request.urlopen", side_effect=make_http_error(429, "QUOTA")),
            patch("time.sleep"),
        ):
            gb.main(now_utc=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc))

        self.assertIn("has_new_blueprint=false", gh_out.read_text(encoding="utf-8"))
        self.assertFalse((self.tmp_path / "blueprints" / "001_url_shortener").exists())

    def test_project_files_and_existing_blueprints_valid(self) -> None:
        topics = json.loads((PROJECT_ROOT / "topics.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(topics), 15)
        self.assertEqual(len(topics), len({t["id"] for t in topics}))

        workflow = (PROJECT_ROOT / ".github" / "workflows" / "daily_blueprint.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "0 6-21 * * *"', workflow)
        self.assertIn("has_new_blueprint == 'true'", workflow)
        self.assertIn("pull-requests: write", workflow)
        self.assertIn("GH_TOKEN: ${{ secrets.GH_PAT }}", workflow)
        self.assertIn("gh pr create", workflow)

        # Repo icinde uretilmis tum blueprint'ler de kalite kapisindan gecmeli
        blueprints_root = PROJECT_ROOT / "blueprints"
        if blueprints_root.exists():
            for md_file in blueprints_root.glob("*/README.md"):
                errors = gb.validate_blueprint_markdown(md_file.read_text(encoding="utf-8"))
                self.assertEqual(errors, [], f"{md_file} dogrulama hatasi: {errors}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
