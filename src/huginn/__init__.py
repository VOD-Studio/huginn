"""Huginn: listens to the ArkClash Telegram groups and reports back to the maintainer."""


def main() -> None:
    from .app import main as run

    run()
