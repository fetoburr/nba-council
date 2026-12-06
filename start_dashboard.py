"""NBA Multi-Agent Council Web Dashboard platform bağımsız başlatıcısı."""

from __future__ import annotations

import argparse
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def _open_browser_when_ready(host: str, port: int) -> None:
    """Sunucu ayağa kalkana kadar /api/health uç noktasını bekler ve tarayıcıyı açar."""
    check_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    health_url = f"http://{check_host}:{port}/api/health"
    ui_url = f"http://localhost:{port}"

    for _ in range(40):
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    print(f"[NBA Council] Tarayıcı açılıyor: {ui_url}")
                    webbrowser.open(ui_url)
                    return
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.25)

    print(f"[NBA Council] Sunucu adresinden erişebilirsiniz: {ui_url}")


def main() -> None:
    parser = argparse.ArgumentParser(description="NBA Multi-Agent Council Web Paneli Başlatıcısı")
    parser.add_argument("--host", default="127.0.0.1", help="Dinlenecek IP adresi (varsayılan: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Sunucu portu (varsayılan: 8000)")
    parser.add_argument("--no-browser", action="store_true", help="Tarayıcıyı otomatik açma")
    args = parser.parse_args()

    load_dotenv(BASE_DIR / ".env")
    print("=" * 60)
    print("  NBA Multi-Agent Council — Web Arayüzü Başlatılıyor")
    print(f"  Adres: http://localhost:{args.port}")
    print("  Kapatmak için bu pencerede Ctrl+C tuşlarına basın.")
    print("=" * 60)

    if not args.no_browser:
        threading.Thread(
            target=_open_browser_when_ready,
            args=(args.host, args.port),
            daemon=True,
        ).start()

    uvicorn.run(
        "web.app:app",
        host=args.host,
        port=args.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
