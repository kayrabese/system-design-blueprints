# Yüksek Ölçekli URL Kısaltıcı (TinyURL)

## 1. Problem ve Gereksinimler (Fonksiyonel & Fonksiyonel Olmayan)

### Fonksiyonel Gereksinimler
1. **URL Kısaltma:** Kullanıcı uzun bir URL girer ve sistem benzersiz, kısa bir alternatif üretir.
2. **Yönlendirme:** Kullanıcı kısa URL'ye tıkladığında, sistem orijinal URL'ye yönlendirir (`HTTP 301` veya `HTTP 302`).
3. **Özel Kısayol:** Kullanıcılar kendi belirledikleri özel kısa kodları (custom alias) talep edebilir.
4. **Analitik (Opsiyonel Temel):** Tıklama sayısı ve son erişim zamanı gibi temel metrikler tutulur.
5. **Kısıtlama:** Kısa URL'lerin varsayılan bir geçerlilik süresi yoktur (aksi belirtilmedikçe kalıcıdır).

### Fonksiyonel Olmayan Gereksinimler
1. **Düşük Gecikme (Low Latency):** Yönlendirme işlemi `p99 < 10ms` seviyesinde gerçekleşmelidir.
2. **Yüksek Erişilebilirlik (High Availability):** Sistem `99.999%` uptime oranına sahip olmalıdır. Yönlendirme servisi asla kesintiye uğramamalıdır.
3. **Ölçeklenebilirlik:** Yazma ve okuma trafiğindeki ani patlamalara (traffic spikes) karşı yatayda ölçeklenebilmelidir.
4. **Kısıtlanmamış Çakışmasız ID Üretimi:** Üretilen kısa kodlar asla çakışmamalı (collision-free) ve tahmin edilemez olmalıdır.

---

## 2. Kapasite Tahmini (QPS, Depolama, Bant Genisliği)

### Trafik ve Kullanıcı Metrikleri
- **Günlük Aktif Kullanıcı (DAU):** 100,000,000 (100M)
- **Okuma/Yazma Oranı:** 10:1 (10 okuma / 1 yazma)
- **Günlük Yeni URL Yazma (Create):** Her kullanıcı günde ortalama 2 URL kısaltsın = 200M yazma / gün.
- **Günlük Okuma (Redirect):** 200M * 10 = 2,000M (2 Milyar) okuma / gün.

### QPS (Query Per Second) Hesaplamaları
- **Yazma QPS (Write QPS):** 
  $$\frac{200,000,000 \text{ yazma}}{86,400 \text{ saniye}} \approx 2,315 \text{ QPS}$$
- **Tepe Yazma QPS (Peak Write QPS - 3x):** $\approx 7,000 \text{ QPS}$
- **Okuma QPS (Read QPS):** 
  $$\frac{2,000,000,000 \text{ okuma}}{86,400 \text{ saniye}} \approx 23,150 \text{ QPS}$$
- **Tepe Okuma QPS (Peak Read QPS - 3x):** $\approx 70,000 \text{ QPS}$

### Depolama ve Bant Genisliği Hesaplamaları
- **Kayıt Boyutu Tahmini:**
  - `short_key`: ~7 karakter (7 Byte)
  - `long_url`: ~2048 Byte (ortalama maksimum)
  - `created_at`: 8 Byte
  - `user_id`: 8 Byte
  - **Toplam Satır Boyutu:** $\approx 2.1 \text{ KB}$
- **Yıllık Depolama İhtiyacı (Yazma):**
  - $200,000,000 \text{ URL/gün} \times 365 = 73 \text{ Milyar URL/yıl}$
  - $73,000,000,000 \times 2.1 \text{ KB} \approx 153.3 \text{ TB / yıl}$ (İndeksler ve replikasyon hariç, ham veri).
- **Bant Genisliği İhtiyacı:**
  - **Yazma Bant Genişliği:** $2,315 \text{ QPS} \times 2.1 \text{ KB} \approx 4.86 \text{ MB/s}$
  - **Okuma Bant Genişliği (Yönlendirme Header Boyutu ~500 Byte):** $23,150 \text{ QPS} \times 500 \text{ Byte} \approx 11.57 \text{ MB/s}$

---

## 3. Yuksek Seviye Mimari

```mermaid
flowchart TD
    Client["Client (Browser / Mobile)"] --> DNS["Cloudflare DNS / Anycast"]
    DNS --> LB["Load Balancer (L7 / Nginx)"]
    
    LB --> API["API Gateway / App Cluster"]
    
    subgraph App Cluster
        API --> WriteService["URL Shortening Service (Write Path)"]
        API --> ReadService["Redirection Service (Read Path)"]
    end
    
    WriteService --> IDGen["Distributed ID Generator / Snowflake"]
    WriteService --> DB[(Distributed SQL / NoSQL Cluster)]
    
    ReadService --> Cache["Redis Cache Cluster"]
    Cache -- "Cache Miss" --> DB
    
    DB -. "Async Replication" .-> ReadReplica[(Read Replicas)]
    ReadService --> ReadReplica
```

### Akış Diyagramı (Yönlendirme Senaryosu)

```mermaid
sequenceDiagram
    autonumber
    actor User as Kullanıcı
    participant CDN as CDN / Edge Cache
    participant LB as Load Balancer
    participant App as Redirection Service
    participant Redis as Redis Cache
    participant DB as Veritabanı

    User->>CDN: GET /abc1234
    alt Edge Hit
        CDN-->>User: HTTP 301 / 302 (Location: https://...)
    else Edge Miss
        CDN->>LB: İstek İletilir
        LB->>App: HTTP GET /abc1234
        App->>Redis: GET /abc1234
        alt Cache Hit
            Redis-->>App: https://uzun-url.com
        else Cache Miss
            App->>DB: SELECT long_url FROM urls WHERE short_key = 'abc1234'
            DB-->>App: https://uzun-url.com
            App->>Redis: SETEX /abc1234 86400 https://uzun-url.com
        end
        App-->>User: HTTP 301 Moved Permanently (Location: https://...)
    end
```

---

## 4. Veri Modeli ve API Tasarimi

### Veritabanı Şeması (NoSQL / Wide-Column veya Distributed SQL - Örn: Cassandra / DynamoDB)

| Kolon Adı | Veri Tipi | Açıklama |
| :--- | :--- | :--- |
| `short_key` (PK) | VARCHAR(8) | Base62 formatında üretilen benzersiz anahtar |
| `long_url` | TEXT | Orijinal uzun URL |
| `user_id` | BIGINT | URL'yi oluşturan kullanıcı ID'si (Opsiyonel) |
| `created_at` | TIMESTAMP | Oluşturulma zamanı |
| `access_count` | COUNTER | Toplam tıklanma sayısı |

### API Tasarımı

#### 1. URL Kısaltma Endpoint'i
- **Endpoint:** `POST /api/v1/urls`
- **Request Headers:** `Authorization: Bearer <token>`, `Content-Type: application/json`
- **Request Body:**
  ```json
  {
    "long_url": "https://www.ornekuzunadres.com/kategori/urun/detay?ref=12345",
    "custom_alias": "yaz-kampanyasi"
  }
  ```
- **Response (201 Created):**
  ```json
  {
    "short_key": "yaz-kampanyasi",
    "short_url": "https://p.tiny/yaz-kampanyasi",
    "long_url": "https://www.ornekuzunadres.com/kategori/urun/detay?ref=12345",
    "created_at": "2026-03-30T10:00:00Z"
  }
  ```

#### 2. Yönlendirme Endpoint'i
- **Endpoint:** `GET /{short_key}`
- **Response (301 Moved Permanently / 302 Found):**
  - Headers: `Location: https://www.ornekuzunadres.com/kategori/urun/detay?ref=12345`

---

## 5. Trade-off Analizi

| Karar Noktası | Seçilen Yöntem | Alternatif Yöntem | Avantajları | Dezavantajları / Riskler |
| :--- | :--- | :--- | :--- | :--- |
| **ID Üretim Stratejisi** | Dağıtık Snowflake / Key-Generation Service (KGS) | MD5 / SHA-256 Hash'in ilk 7 karakteri | Çakışma riski sıfır, sabit uzunluk, deterministik olmayan yapı. | Ek bir servis maliyeti veya sıra yönetimi gerektirir. |
| **Yönlendirme Kodu** | HTTP 301 (Moved Permanently) | HTTP 302 (Found) | Tarayıcılar URL'yi cache'ler, sunucu yükü minimuma iner (`%70` azalma). | Tıklama istatistikleri ve analitikler tarayıcı cache'i nedeniyle eksik ölçülür. |
| **Önbellekleme Katmanı** | Redis Cluster (LRU Eviction Policy) | Memcached | Veri tipleri zenginliği, replikasyon ve failover yetenekleri yüksek. | Bellek maliyeti yüksektir, cache stampede riski barındırır. |
| **Veritabanı Seçimi** | Dağıtık NoSQL (Cassandra / DynamoDB) | İlişkisel DB (PostgreSQL + Sharding) | Yatayda sonsuz ölçeklenebilirlik, yüksek yazma performansı (`O(1)`). | Karmaşık sorgular ve join işlemleri desteklenmez. |

---

## 6. Darbogazlar, Hata Toleransi ve Olcekleme

### 1. Darboğazlar ve Çözümleri
- **Hotspot (Popüler URL'ler):** Viral olan tek bir kısa URL (örn. Super Bowl reklamı), Redis üzerinde aşırı yük yaratabilir.
  - *Çözüm:* Redis Replica node'ları önünde yerel in-memory cache (örn. Go/Java uygulama içi lru-cache) veya Read-Through proxy katmanı konumlandırmak.
- **Cache Stampede (Thundering Herd):** Popüler bir URL'in Redis cache süresi dolduğunda binlerce eşzamanlı isteğin veritabanına yüklenmesi.
  - *Çözüm:* "Mutex Lock" veya "Probabilistic Early Expiration" (XFetch) algoritması kullanarak tek bir thread'in DB'ye gitmesini sağlamak.

### 2. Hata Toleransı (Fault Tolerance)
- **Veritabanı Erişilemezliği:** Çoklu veri merkezi (Multi-Region) aktif-aktif replikasyon ve otomatik failover mekanizmaları (örn. Raft tabanlı dağıtık veritabanları).
- **ID Üretici Kesintisi:** Önceden üretilmiş ID bloklarının (Token Bucket / Pre-allocated ranges) uygulama sunucularının yerel belleğinde saklanması, böylece KGS geçici olarak düşse bile sistemin çalışmaya devam etmesi.

### 3. Ölçekleme Stratejileri
- **Okuma Ölçekleme:** Edge CDN katmanında (Cloudflare Workers / AWS CloudFront) popüler yönlendirmelerin cache'lenmesi. Böylece istekler origin sunuculara hiç ulaşmaz.
- **Yazma Ölçekleme:** API Gateway arkasındaki yazma servislerinin stateless (durumsuz) tasarlanması ve Kubernetes HPA (Horizontal Pod Autoscaler) ile CPU/QPSmetriklerine göre otomatik ölçeklendirilmesi.
