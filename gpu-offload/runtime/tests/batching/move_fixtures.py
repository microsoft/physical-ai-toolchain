"""An object built around a policy session, like the fleet's inference engine, for move tests.

The client holds ``HolderStub`` proxies; the server runs ``Holder``. Moving a
client's sessions must recreate the holder around the policy's new session.
"""

from __future__ import annotations

from typing import Any


class HolderStub:
    def __init__(self, policy: Any, label: str) -> None:
        raise NotImplementedError("client-facing stub; the server runs Holder")

    def policy_session(self) -> str:
        raise NotImplementedError("client-facing stub")

    def label(self) -> str:
        raise NotImplementedError("client-facing stub")

    def child(self, label: str) -> HolderStub:
        raise NotImplementedError("client-facing stub")


class Holder:
    def __init__(self, policy: Any, label: str) -> None:
        self.policy = policy
        self._label = label

    def policy_session(self) -> str:
        return str(self.policy.get_batching_stats()["session_id"])

    def label(self) -> str:
        return self._label

    def child(self, label: str) -> Holder:
        """An object a method makes on the server: it must move with its maker."""
        return Holder(self.policy, label)
