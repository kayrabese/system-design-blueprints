# System Design Blueprints

Her gün otomatik olarak gerçek dünya **Sistem Tasarımı (System Design)** problemleri için mimari tasarım dokümanları, kapasite hesapları, trade-off tabloları ve **GitHub'da doğrudan render olan Mermaid diyagramları** üreten otonom kütüphane.

## Nasıl Çalışır?

1. **GitHub Actions** TR saatiyle `09:00–00:00` arasında saatlik kontrol yapar; script her gün **3–6 arasında değişken bir hedef** seçerek commit'leri gün içine doğal olarak yayar.
2. `scripts/generate_blueprint.py`, `topics.json` dosyasındaki sıradaki `pending` konuyu seçer. (Liste biterse Gemini API ile daha önce işlenmemiş yeni bir sistem tasarımı konusu üretir.)
3. Üretilen Markdown dokümanı otomatik **kalite kapısından (`validate_blueprint`)** geçer:
   - Gerekli teknik bölümlerin eksiksizliği (Gereksinimler, Kapasite Tahmini, Mimari, Veri Modeli & API, Trade-off, Ölçekleme)
   - En az 1 geçerli **Mermaid** mimari diyagramı (`flowchart` / `sequenceDiagram` / `erDiagram` sözdizimi ve ok/parantez kontrolü)
   - Hata varsa model otomatik düzeltme döngüsüne girer (self-healing, en fazla 3 deneme).
4. Doğrulamadan geçen blueprint `blueprints/<id>/README.md` altına kaydedilir, ana `README.md` güncellenir ve insan incelemesi (**Code Review → Approve → Merge**) için `github-actions[bot]` tarafından otomatik **Pull Request** açılır.

## Kurulum (GitHub Secrets)

Repo ayarlarından **Settings → Secrets and variables → Actions** altına ekle:

| Secret Adı | Zorunlu mu? | Açıklama |
| --- | --- | --- |
| `GEMINI_API_KEY` | Evet | Google AI Studio Gemini API anahtarı |
| `COMMIT_EMAIL` | Önerilen | GitHub hesabına bağlı e-posta (contribution grafiğinde görünmesi için) |
| `COMMIT_NAME` | Opsiyonel | Commit yazarı adı (varsayılan: GitHub kullanıcı adın) |

> **Not:** Otomatik PR açabilmek için **Settings → Actions → General → Workflow permissions** altında *"Allow GitHub Actions to create and approve pull requests"* seçeneği etkin olmalıdır (`github.token` kullanılır).

## Sistem Tasarımı Arşivi

<!-- BLUEPRINT_LIST -->
- **[Yüksek Ölçekli URL Kısaltıcı (TinyURL)](./blueprints/001_url_shortener/README.md)** `Core Web Systems` · `100M DAU · 10:1 Read/Write` — Base62 ID üretimi, dağıtık anahtar servisi, önbellekleme ve 301/302 yönlendirme mimarisi.
