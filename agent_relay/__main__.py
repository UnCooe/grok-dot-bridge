"""Run the loopback-only relay. Keep the configuration outside the checkout."""
import argparse
from pathlib import Path

from . import Relay, make_server
from .config import parse_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    settings = parse_json(args.config.read_bytes())
    with Relay(settings, args.db) as relay, make_server(relay, args.port) as server:
        print(f"Listening on http://127.0.0.1:{server.server_port}/mcp", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
