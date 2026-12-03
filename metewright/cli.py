import argparse
import json
import sys
from pathlib import Path

from metewright.config import load_config
from metewright.server import serve
from metewright.service import status_document
from metewright.store import IdempotencyConflictError, ObservationStore
from metewright.validation import validate_observation

DEFAULT_DB = "~/.metewright/metewright.db"


def print_json(document):
    print(json.dumps(document, indent=2))


def add_common_arguments(parser):
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite database path (default: {DEFAULT_DB})")
    parser.add_argument("--config", help="metewright.config.v1 JSON file")


def build_parser():
    parser = argparse.ArgumentParser(prog="metewright", description="Measure, predict, and allocate agent capacity.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve_parser = subparsers.add_parser("serve", help="start the local HTTP service")
    add_common_arguments(serve_parser)
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8780)

    status_parser = subparsers.add_parser("status", help="print fleet status")
    add_common_arguments(status_parser)

    ingest_parser = subparsers.add_parser("ingest", help="validate and append one observation")
    add_common_arguments(ingest_parser)
    ingest_parser.add_argument("file", help="observation JSON file, or '-' for stdin")

    journal_parser = subparsers.add_parser("journal", help="print the append-only observation journal")
    add_common_arguments(journal_parser)
    return parser


def load_config_or_exit(path):
    try:
        return load_config(path)
    except ValueError as exc:
        print(f"FAIL config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def run(argv=None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config_or_exit(args.config)
    store = ObservationStore(args.db)
    try:
        if args.command == "serve":
            serve(store, config, args.host, args.port)
            return 0
        if args.command == "status":
            print_json(status_document(store, config))
            return 0
        if args.command == "journal":
            print_json(store.journal())
            return 0
        if args.command == "ingest":
            try:
                raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
                observation = json.loads(raw)
            except (OSError, json.JSONDecodeError) as exc:
                print(f"FAIL ingest: cannot load observation JSON: {exc}", file=sys.stderr)
                return 2
            errors = validate_observation(observation)
            if errors:
                for error in errors:
                    print(f"FAIL ingest: {error}", file=sys.stderr)
                return 2
            try:
                result = store.ingest(observation)
            except IdempotencyConflictError as exc:
                print(f"FAIL ingest: {exc}", file=sys.stderr)
                return 2
            print_json({"status": "duplicate" if result["duplicate"] else "ingested", **result})
            return 0
        raise AssertionError(f"unhandled command {args.command}")
    except KeyboardInterrupt:
        return 130
    finally:
        store.close()


def main():
    raise SystemExit(run())


if __name__ == "__main__":
    main()
