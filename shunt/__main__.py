import argparse
import asyncio
import getpass
import logging
import sys
from pathlib import Path

from . import config as config_module
from .auth import set_password
from .server import password_file, serve


def main() -> None:
    parser = argparse.ArgumentParser(prog="shunt", description="Camp consumables dashboard")
    parser.add_argument("command", nargs="?", choices=["run", "find", "set-password"], default="run")
    parser.add_argument("--config", help="settings file (default: config.toml if it exists)")
    args = parser.parse_args()
    path = args.config or ("config.toml" if Path("config.toml").exists() else None)
    if args.command == "find":
        from .bluetooth import find

        try:
            asyncio.run(find(config_module.load_relay(path)))
        except (OSError, ValueError) as error:
            sys.exit(f"shunt: {error}")
        except Exception as error:
            sys.exit(f"shunt: Bluetooth is not working: {error}")
        return
    try:
        config = config_module.load(path)
        if args.command == "set-password":
            password = getpass.getpass("Password for viewing from outside camp: ")
            if password != getpass.getpass("Again: "):
                raise ValueError("The passwords did not match.")
            set_password(password_file(config), password)
            print("Saved. Restart Shunt to use it.")
            return
    except (OSError, ValueError) as error:
        sys.exit(f"shunt: {error}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        asyncio.run(serve(config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
