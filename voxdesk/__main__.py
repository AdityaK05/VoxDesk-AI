"""Local operator commands; no network services or third-party imports."""

import argparse
import json
import os
import platform
import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict
from importlib import metadata
from pathlib import Path

from . import appointments, calls, knowledge
from .database import SCHEMA_VERSION, DatabaseError, open_database
from .knowledge import KnowledgeError


DEFAULT_DB = Path(__file__).resolve().parent.parent / "var" / "voxdesk.sqlite3"


def doctor(path: Path) -> dict[str, object]:
    versions = {}
    for package in (
        "fastapi", "pydantic", "SQLAlchemy", "websockets", "faster-whisper", "ctranslate2",
        "silero-vad", "piper-tts", "chromadb", "sentence-transformers",
    ):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    return {
        "system": platform.system(), "machine": platform.machine(), "macos": platform.mac_ver()[0] or None,
        "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "database": {"path": str(path), "exists": path.is_file()},
        "commands_on_path": {
            name: shutil.which(name) for name in ("brew", "node", "docker", "ollama", "asterisk", "linphone")
        },
        "python_distributions": versions,
        "live_call": "not tested",
    }


def parse_arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m voxdesk", description="VoxDesk local operator console")
    parser.add_argument("--db", type=Path, default=os.environ.get("VOXDESK_DB") or DEFAULT_DB,
                        help="database file (default: VOXDESK_DB or var/voxdesk.sqlite3)")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("doctor", help="report local tool inventory without running tools or creating files")
    commands.add_parser("init", help="initialize the local clinic database")
    booking = commands.add_parser("book", help="reserve an interval on the clinic calendar")
    booking.add_argument("--name", required=True)
    booking.add_argument("--start", required=True, help="ISO date and time with a UTC offset")
    booking.add_argument("--minutes", type=int, default=30)
    listing = commands.add_parser("list", help="list bookings in time order")
    listing.add_argument("--all", action="store_true", help="include cancelled bookings")
    moving = commands.add_parser("reschedule", help="move a booking, retaining its duration")
    moving.add_argument("id", type=int)
    moving.add_argument("--start", required=True)
    cancellation = commands.add_parser("cancel", help="cancel a booking and release its interval")
    cancellation.add_argument("id", type=int)
    commands.add_parser("calls", help="list gateway call history (metadata only)")
    kb = commands.add_parser("kb", help="manage the clinic knowledge base")
    kb_commands = kb.add_subparsers(dest="kb_action", required=True)
    kb_commands.add_parser("list")
    kb_add = kb_commands.add_parser("add", help="index a .txt/.docx/.pdf document")
    kb_add.add_argument("path", type=Path)
    kb_remove = kb_commands.add_parser("remove")
    kb_remove.add_argument("name")
    kb_commands.add_parser("reindex", help="rebuild chunks for every stored document")
    kb_search = kb_commands.add_parser("search")
    kb_search.add_argument("query")
    backup = commands.add_parser("backup", help="copy the live database to a new private file")
    backup.add_argument("--out", required=True, type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    options = parse_arguments(argv)
    try:
        path = options.db.expanduser().resolve()
        if options.action == "doctor":
            result = doctor(path)
        else:
            with open_database(path, initialize=options.action == "init") as connection:
                match options.action:
                    case "init":
                        result = {"database": str(path), "schema_version": SCHEMA_VERSION}
                    case "book":
                        result = asdict(appointments.book(connection, options.name, options.start, options.minutes))
                    case "reschedule":
                        result = asdict(appointments.reschedule(connection, options.id, options.start))
                    case "cancel":
                        result = asdict(appointments.cancel(connection, options.id))
                    case "list":
                        result = [asdict(item) for item in appointments.list_appointments(connection, include_cancelled=options.all)]
                    case "calls":
                        result = [{**asdict(item), "summary": calls.summarize(item)} for item in calls.list_calls(connection)]
                    case "kb":
                        match options.kb_action:
                            case "list":
                                result = knowledge.list_documents(connection)
                            case "add":
                                result = knowledge.add_document(connection, options.path.name,
                                                                options.path.read_bytes())
                            case "remove":
                                knowledge.remove_document(connection, options.name)
                                result = {"removed": options.name}
                            case "reindex":
                                result = knowledge.reindex(connection)
                            case "search":
                                result = knowledge.search(connection, options.query)
                    case "backup":
                        target = options.out.expanduser().resolve()
                        if target.exists():
                            raise DatabaseError("Backup target already exists; choose a new file.")
                        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        with closing(sqlite3.connect(target)) as copy:
                            connection.backup(copy)
                        if os.name == "posix":
                            os.chmod(target, 0o600)
                        result = {"backup": str(target)}
        print(json.dumps(result, indent=2))
    except (appointments.AppointmentError, KnowledgeError, DatabaseError, sqlite3.Error, OSError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())