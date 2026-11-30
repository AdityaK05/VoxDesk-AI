"""Serve the local admin dashboard. Loopback only; token required for data routes."""

import argparse
import asyncio
import os
import secrets
import sys
from pathlib import Path

from .server import DashboardServer

ROOT = Path(__file__).resolve().parents[2]


def load_token(path: Path) -> str:
    value = os.environ.get('VOXDESK_DASHBOARD_TOKEN')
    if value:
        return value
    if path.is_file():
        return path.read_text(encoding='utf-8').strip()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
        output.write(token + '\n')
    print(f'Generated a new dashboard token in {path}', file=sys.stderr)
    return token


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='python -m voxdesk.dashboard', description=__doc__)
    parser.add_argument('--port', type=int, default=8800)
    args = parser.parse_args(argv)
    database = Path(os.environ.get('VOXDESK_DB') or ROOT / 'var' / 'voxdesk.sqlite3')
    status = os.environ.get('VOXDESK_STATUS_FILE')
    token = load_token(ROOT / 'var' / 'dashboard.token')

    async def run():
        server = DashboardServer(database, token, status_path=status, port=args.port)
        port = await server.start()
        print(f'Dashboard: http://127.0.0.1:{port}/ (token in var/dashboard.token; paste it on the page)',
              file=sys.stderr)
        await server.serve_forever()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print('Dashboard stopped.', file=sys.stderr)
        return 130
    except OSError as error:
        print(f'Dashboard: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
