#!/usr/bin/env bash
set -euo pipefail

# Finder üzerinden çift tıklandığında Python yollarının bulunabilmesi için PATH ekle
export PATH="/Library/Frameworks/Python.framework/Versions/3.13/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "🏀 NBA Multi-Agent Council Web Paneli hazırlanıyor..."

if [ ! -d ".venv" ]; then
  echo "📦 Sanal ortam (.venv) oluşturuluyor..."
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  echo "ℹ️  .env dosyası henüz oluşturulmamış; şimdilik Mock Mod ile veya sonradan .env ekleyerek kullanabilirsiniz."
fi

echo "🚀 Sunucu başlatılıyor (http://localhost:8000)..."
exec .venv/bin/python start_dashboard.py
