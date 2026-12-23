"""python -m ankiscribe [--port N] [--no-browser] [add [words…] | open]

With no command it runs the app. `add` puts words into the editor's list from anywhere;
`open` opens the editor, starting the background service if needed.
"""

from __future__ import annotations

import argparse
import errno
import sys
import webbrowser

from . import __version__, cli


def parse(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="ankiscribe", description="AI bulk-add editor for Anki")
    ap.add_argument("--port", type=int, help="default: $ANKISCRIBE_PORT or 8977")
    ap.add_argument("--no-browser", action="store_true", help="don't open the editor in a browser")
    sub = ap.add_subparsers(dest="command", metavar="{add,open}")
    add = sub.add_parser("add", help="add words to the editor's list",
                         description="Add words to the editor's list: the words given, or what is piped in.")
    add.add_argument("words", nargs="*", help="the text to add")
    add.add_argument("--clipboard", action="store_true", help="add what is on the clipboard")
    add.add_argument("--quiet", action="store_true", help="no notification unless it fails")
    opened = sub.add_parser("open", help="open the editor, starting AnkiScribe if needed")
    for command in (add, opened):  # --port works before or after the command
        command.add_argument("--port", type=int, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.port is None:
        args.port = cli.default_port()
    return args


def run_app(port: int, browser: bool) -> int:
    from .server import serve

    url = f"http://127.0.0.1:{port}/"
    try:
        httpd = serve(port)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        if cli.probe(port, "/") != "ours":
            print(f"Port {port} is used by another program (choose another with --port).", file=sys.stderr)
            return 1
        print(f"AnkiScribe is already running: {url}")
        if not browser:
            return 1  # under systemd: try again later, to take over when the other one ends
        webbrowser.open(url)
        return 0
    print(f"AnkiScribe {__version__} — {url}  (Ctrl+C to stop)", flush=True)
    if browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        httpd.server_close()
    return 0


def main(argv=None) -> None:
    args = parse(argv)
    if args.command == "add":
        code = cli.add(args.words, args.clipboard, args.quiet, args.port)
    elif args.command == "open":
        code = cli.open_app(args.port)
        if code is None:
            code = run_app(args.port, browser=True)
    else:
        code = run_app(args.port, browser=not args.no_browser)
    sys.exit(code)


if __name__ == "__main__":
    main()
