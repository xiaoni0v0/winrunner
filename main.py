"""Start the WinRunner service and local console."""

import sys


def main() -> None:
    if sys.platform != "win32":
        sys.exit("WinRunner only supports Windows")

    from winrunner.server import main as serve_main

    serve_main()


if __name__ == "__main__":
    main()
