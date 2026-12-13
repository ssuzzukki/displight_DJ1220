"""Displight DJ1220 パッケージ。"""

from __future__ import annotations


def main(argv: list[str] | None = None) -> None:
    from .app import main as _main

    _main(argv)


__all__ = ["main"]
