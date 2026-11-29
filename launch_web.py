"""Double-click launcher companion; opens the local browser after startup."""
import sys
from pathlib import Path
import threading
import webbrowser

base = Path(__file__).resolve().parent
if (base / '.tools').is_dir():
    sys.path.insert(0, str(base / '.tools'))

if __name__ == '__main__':
    try:
        import uvicorn
        from web_server import app
    except ImportError as exc:
        print(f'Missing dependency: {exc}\nRun: python -m pip install -r requirements-web.txt')
        raise SystemExit(1)
    threading.Timer(1.5, lambda: webbrowser.open('http://localhost:8765')).start()
    uvicorn.run(app, host='127.0.0.1', port=8765)
