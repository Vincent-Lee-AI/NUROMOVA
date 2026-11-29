"""Double-click launcher companion; opens the local browser after startup."""
import sys
from pathlib import Path
import threading
import webbrowser
import argparse
import os

base = Path(__file__).resolve().parent
if (base / '.tools').is_dir():
    sys.path.insert(0, str(base / '.tools'))

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--recordings', type=Path)
    args = parser.parse_args()
    if args.recordings:
        os.environ['NUROMOVA_RECORDINGS'] = str(args.recordings.resolve())
    try:
        import uvicorn
        from web_server import app
    except ImportError as exc:
        print(f'Missing dependency: {exc}\nRun: python -m pip install -r requirements-web.txt')
        raise SystemExit(1)
    threading.Timer(1.5, lambda: webbrowser.open(f'http://localhost:{args.port}')).start()
    uvicorn.run(app, host='127.0.0.1', port=args.port)
