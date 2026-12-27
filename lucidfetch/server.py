"""Launch the local LUCID agent-search/1 HTTP server."""

from __future__ import annotations

import argparse
import logging

from lucidfetch.api import create_server


def main() -> None:
    from lucidfetch._env import load_env_for_entry_point
    load_env_for_entry_point()

    parser = argparse.ArgumentParser(description="Run the LUCID HTTP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    server = create_server(host=args.host, port=args.port)
    logging.getLogger(__name__).info(
        "LUCID listening on http://%s:%d", args.host, args.port
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
