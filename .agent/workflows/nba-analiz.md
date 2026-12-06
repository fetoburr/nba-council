---
description: NBA Multi-Agent Council ile tek komutta günlük bülten kontrolü, 8 ajanlı 3 turlu maç analizi ve karne güncelleme iş akışı
---

# NBA Konsey Analiz İş Akışı (`/nba-analiz`)

Bu iş akışı, Antigravity içinden `nba-council` projesini tek komutla çalıştırmak için hazırlanmıştır.

## Ön Koşul
Proje klasöründe sanal ortamın (`.venv`) ve `.env` dosyasının hazır olduğundan emin ol:
```bash
cd /Users/canaydindag/.gemini/antigravity/scratch/nba-council
```

## 1. Adım: Günün NBA Bültenini Gör
```bash
.venv/bin/python main.py maclar
```
*(API veya internet olmadan deneme için `--mock` bayrağını ekleyebilirsin.)*

## 2. Adım: Seçilen Maçı 8 Ajanlı Konseyde Tartıştır
İlk canlı denemeyi ekonomik `--profile budget` profiliyle, tam karar analizini ise `--profile production` ile çalıştırabilirsin. Örneğin `LAL` @ `BOS` maçı için:
```bash
.venv/bin/python main.py analiz LAL BOS --profile budget
# veya tam kapasite:
.venv/bin/python main.py analiz LAL BOS --profile production
```
- Tur 1'de 6 farklı model paralel görüş üretir.
- Tur 2A'da Şeytanın Avukatı çapraz denetim yapar.
- Tur 2B'de analistler eleştirilere yanıt verip oylarını revize eder.
- Tur 3'te Başantrenör nihai kararı verir; rapor `outputs/YYYY-AA-GG/` altına kaydedilir.

## 3. Adım (Opsiyonel): Bültendeki Birden Fazla Maçı Analiz Et
```bash
.venv/bin/python main.py gunluk --limit 3
```

## 4. Adım: Ertesi Gün Sonuçları Güncelle ve Karneyi İncele
Tamamlanan NBA maçlarının skorlarını ESPN üzerinden otomatik çekip `data/history.sqlite` içine işlemek için:
```bash
.venv/bin/python main.py sonuclari-guncelle
.venv/bin/python main.py karne
```
Manuel skor girmek istersen:
```bash
.venv/bin/python main.py sonuc <RUN_ID> <DEPLASMAN_SKOR> <EV_SKOR>
```
