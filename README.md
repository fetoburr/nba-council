# NBA Multi-Agent Council

**NBA Multi-Agent Council**, tek bir yapay zeka modeline güvenmek yerine **8 farklı sağlayıcı ve mimarideki yapay zeka modelini** 3 turlu yapılandırılmış konsey tartışmasında bir araya getiren Python tabanlı NBA maç analiz ve tahmin motorudur.

Tüm terminal çıktıları, uzman istemleri (prompts), Markdown maç raporları ve model isabet karnesi **Türkçe** üretilir.

---

## Mimari ve 3 Turlu Konsey Akışı

```mermaid
flowchart TD
    Data["ESPN Canlı Veri Toplayıcı<br/>(Skor, Sakatlık, Oran, Fikstür, Haber)"] --> R1
    subgraph R1 ["Tur 1 — 6 Uzman Analist (Paralel)"]
        A1["1. Kadro & Sakatlık (Gemini 2.5 Pro)"]
        A2["2. İleri İstatistik (DeepSeek R1)"]
        A3["3. Taktik & Eşleşme (GPT-4.1)"]
        A4["4. Fikstür & Yorgunluk (Qwen3 235B)"]
        A5["5. Piyasa & Oran (Mistral Large)"]
        A6["6. Momentum & Gündem (Grok 3)"]
    end
    R1 --> R2A["Tur 2A — Şeytanın Avukatı (Llama 4 Maverick)<br/>Grup Düşüncesi & Kör Nokta Denetimi"]
    R2A --> R2B["Tur 2B — Analist Savunmaları & Oy Revizyonu (Paralel)"]
    R2B --> R3["Tur 3 — Başantrenör / Nihai Hakem (Claude Sonnet 4)<br/>Sentez, Güven Skoru & En İyi Bahis Tercihi"]
    R3 --> Out["outputs/YYYY-AA-GG/.../rapor.md + data/history.sqlite"]
```

---

## Proje Yapısı

```text
nba-council/
├── .env.example                 # OPENROUTER_API_KEY ve opsiyonel ayarlar
├── .gitignore
├── README.md                    # Kurulum, kullanım ve model değiştirme rehberi
├── requirements.txt             # httpx, openai, pydantic, python-dotenv, rich, typer, pyyaml
├── main.py                      # Typer tabanlı CLI giriş noktası
├── config/
│   └── agents.yaml              # 8 ajanın rolleri, OpenRouter model ID'leri, temperature ve ağırlıkları
├── prompts/                     # 8 uzman ajanın Türkçe sistem talimatları
├── src/
│   ├── schemas.py               # Pydantic v2 veri ve konsey şemaları
│   ├── llm_client.py            # OpenRouter Async istemcisi (retry, fallback, JSON doğrulama, maliyet)
│   ├── nba_data.py              # ESPN public JSON API veri toplayıcı (hata toleranslı)
│   ├── orchestrator.py          # 3 turlu paralel konsey tartışma motoru
│   ├── reporter.py              # Tarihli klasörlere Markdown & JSON rapor üreticisi
│   └── tracker.py               # SQLite tabanlı tahmin & model isabet karnesi
├── data/                        # history.sqlite veritabanı
├── outputs/                     # Tarihli maç raporları
└── .agent/workflows/nba-analiz.md
```

---

## Web Arayüzü (Dashboard), Kupon Takip ve Otomatik Sonuçlandırma

Terminal komutu kullanmadan tarayıcı üzerinden tüm sistemi yönetmek için karanlık temalı **NBA Council Web Paneli** dahildir (`http://localhost:8000`).

### Tek Tıkla Başlatma
- **macOS (Çift Tıklama):** Proje klasöründeki `Baslat.command` dosyasına çift tıklayın (sanal ortamı ve sunucuyu başlatıp tarayıcıyı otomatik açar).
- **Platform Bağımsız (Terminal):**
```bash
.venv/bin/python start_dashboard.py
```

### Web Panelinde Neler Var?
1. **Bülten & Konsey:** ESPN bülteninden tek tıkla 8 ajanlı konsey analizi başlatma, canlı 3 tur ilerleme çubuğu, `budget`/`production` profili ve `Mock Mod` anahtarı.
2. **Kupon Merkezi:** Konsey kararlarından veya manuel olarak kupon oluşturma (`MS`, `Handikap`, `Alt/Üst`, `Özel`), otomatik toplam oran/kazanç hesabı, ROI ve kümülatif kâr takibi.
3. **Geçmiş & Raporlar:** Tüm analizlerin detay rapor modalı ve manuel skor girişi.
4. **Model Karnesi & Grafikler:** Chart.js ile Tur 1 vs Tur 2 model isabet grafikleri, kupon dağılımı ve net kâr eğrisi.
5. **Otomatik Maç Sonuçlandırma (`web/scheduler.py`):** Arka planda periyodik olarak (varsayılan 120 sn) ESPN canlı/final skorlarını çeker; biten maçların hem konsey karnesini hem de kupon bacaklarını otomatik sonuçlandırır.

---

## Kurulum

1. Proje klasörüne geçin ve Python sanal ortamını oluşturun:
```bash
cd /Users/canaydindag/.gemini/antigravity/scratch/nba-council
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. `.env` dosyasını oluşturup OpenRouter API anahtarınızı ekleyin:
```bash
cp .env.example .env
# .env içindeki OPENROUTER_API_KEY alanına kendi sk-or-v1-... anahtarınızı yazın
```

---

## CLI Komutları

### 1. Ajan ve Model Kadrosunu Görüntüleme
```bash
python main.py ajanlar
python main.py ajanlar --profile budget
python main.py ajanlar --profile production
```

### 2. Günün NBA Maç Bültenini Listeleme
```bash
python main.py maclar
python main.py maclar --tarih 2026-12-06
python main.py maclar --mock   # API/internet olmadan örnek bülten
```

### 3. Tek Maç İçin 3 Turlu Konsey Analizi
İki model profili desteklenir:
- `--profile budget`: İlk gerçek API testleri ve düşük maliyetli günlük tarama için hızlı/ekonomik modeller (`gemini-2.5-flash`, `deepseek-chat`, `gpt-4.1-mini`, `claude-3.5-haiku` vb.).
- `--profile production` *(varsayılan)*: Tam kapsamlı amiral gemisi modelleri (`gemini-2.5-pro`, `deepseek-r1`, `gpt-4.1`, `claude-sonnet-4` vb.).

```bash
python main.py analiz LAL BOS --profile budget
python main.py analiz LAL BOS --profile production
python main.py analiz "LAL @ BOS" --tarih 2026-12-06
python main.py analiz LAL BOS --mock   # Simülasyon modu (maliyet $0)
```
Analiz sonunda:
- `outputs/YYYY-AA-GG/TAKIM1_vs_TAKIM2_HHMMSS/rapor.md` (zengin Türkçe Markdown rapor)
- `outputs/YYYY-AA-GG/TAKIM1_vs_TAKIM2_HHMMSS/konsey_verisi.json` (ham yapılandırılmış veri)
- `data/history.sqlite` (konsey ve tekil ajan tahmin kaydı)
otomatik olarak oluşturulur.

### 4. Günlük Toplu Analiz
Bültendeki ilk `N` maçı arka arkaya analiz etmek için:
```bash
python main.py gunluk --limit 3
```

### 5. Maç Sonuçlarını İşleme ve Model Karnesi
ESPN üzerinden tamamlanan maç skorlarını otomatik çekip bekleyen tahminleri kapatmak için:
```bash
python main.py sonuclari-guncelle
```
Manuel skor girmek için:
```bash
python main.py sonuc <RUN_ID> <DEPLASMAN_SKOR> <EV_SKOR>
```
Konsey genel isabet oranını ve 6 analistin Tur 1 vs Tur 2 model karnesini görmek için:
```bash
python main.py karne
python main.py karne --mock-dahil   # Simülasyon kayıtlarını da dahil eder
```

---

## Modelleri Değiştirme ve Özelleştirme

Tüm ajanların rolleri, OpenRouter model kimlikleri, yedek (`fallback_model`) modelleri, `temperature` değerleri ve ağırlıkları [config/agents.yaml](config/agents.yaml) dosyasında tanımlıdır. Kod değişikliği yapmadan sadece YAML dosyasını düzenleyerek herhangi bir ajanın modelini değiştirebilirsiniz:

```yaml
  - id: stats_analyst
    name: İleri İstatistik Analisti
    phase: analyst
    model: deepseek/deepseek-r1
    fallback_model: deepseek/deepseek-chat
    temperature: 0.2
    weight: 1.20
    prompt_file: prompts/02_stats_analyst.md
    input_cost_per_1m: 0.55
    output_cost_per_1m: 2.19
```

- **Yedek Model (`fallback_model`):** Birincil model OpenRouter'da geçici hata verir veya zaman aşımına uğrarsa istemci otomatik olarak yedek modele geçer.
- **Maliyet Takibi:** OpenRouter yanıtında doğrudan maliyet (`usage.cost`) döndürülürse o değer alınır; aksi halde `input_cost_per_1m` ve `output_cost_per_1m` alanlarından tahmini USD maliyeti hesaplanır.
- **Reasoning Modelleri:** `deepseek/deepseek-r1` gibi `<think>...</think>` etiketi veya `response_format` kısıtı çıkaran modeller istemci katmanında otomatik temizlenir ve onarılır.
