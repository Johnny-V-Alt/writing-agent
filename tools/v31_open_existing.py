"""Reopen this project's running local app without starting a second server."""
from __future__ import annotations
import argparse
import json
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    expected = (Path(__file__).resolve().parents[1] / 'data').resolve()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open('http://127.0.0.1:8899/api/health', timeout=2) as response:
            health = json.load(response)
        if health.get('app') != 'novel-agent' or not health.get('ok'):
            return 1
        if Path(str(health.get('data_root') or '')).resolve() != expected:
            return 1
    except (OSError, ValueError, urllib.error.URLError):
        return 1
    if not args.check_only:
        webbrowser.open('http://127.0.0.1:8899/')
    print('The saved project is already running at http://127.0.0.1:8899/')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
