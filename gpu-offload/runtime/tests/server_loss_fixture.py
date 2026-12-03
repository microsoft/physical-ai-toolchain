"""Remote class for the server-loss test."""

from __future__ import annotations

import time


class Session:
    def __init__(self, value: int) -> None:
        self.value = value

    def add(self, amount: int) -> int:
        self.value += amount
        return self.value

    def wait(self, seconds: float) -> int:
        time.sleep(seconds)
        return self.value
