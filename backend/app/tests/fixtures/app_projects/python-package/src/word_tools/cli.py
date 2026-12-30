import argparse

from .words import make_address


def main() -> None:
    parser = argparse.ArgumentParser(description="Turns a title into the last part of a web address.")
    parser.add_argument("title")
    parser.add_argument("--longest", type=int, default=80, help="most letters")
    options = parser.parse_args()
    print(make_address(options.title, options.longest))
