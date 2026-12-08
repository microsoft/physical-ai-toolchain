"""Who may ask for a placement: only a workload's own placement front.

``POST /place`` starts servers, and its answer names server addresses, so the
orchestrator does not take the caller's word for which workload it speaks for.
Each placement front mounts a projected service account token for the
``xavier-orchestrator`` audience (the controller adds it) and sends it as a
bearer token. The orchestrator checks it with a Kubernetes TokenReview, which
yields the front pod's namespace and, on Kubernetes 1.30 and later, its pod name.
A placement is accepted only for a workload in that namespace, and, when the pod
name is known, only from a pod of that workload's front Deployment.

Tokens are short-lived and bound to the pod, so a token taken from a deleted pod
stops working. Reviews are cached briefly to keep a TokenReview off every call.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("xavier.orchestrator.auth")

AUDIENCE = "xavier-orchestrator"
POD_NAME_EXTRA = "authentication.kubernetes.io/pod-name"
CACHE_S = 60.0
_SERVICE_ACCOUNT_PREFIX = "system:serviceaccount:"


class Unauthorized(Exception):
    """No valid token: answered with 401."""


class Forbidden(Exception):
    """A valid token, but not for this workload: answered with 403."""


@dataclass(frozen=True)
class Caller:
    namespace: str
    service_account: str
    pod: str  # empty when the cluster does not report it


def bearer_token(header: str) -> str:
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise Unauthorized("missing bearer token")
    return token.strip()


class TokenReviewAuth:
    """Authenticates callers with the Kubernetes TokenReview API."""

    def __init__(self, authentication_api: Any, *, audience: str = AUDIENCE, cache_s: float = CACHE_S) -> None:
        self.api = authentication_api
        self.audience = audience
        self.cache_s = cache_s
        self._cache: dict[str, tuple[float, Caller]] = {}
        self._lock = threading.Lock()
        self._warned_no_pod = False

    def caller(self, token: str) -> Caller:
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(digest)
            if cached is not None and now - cached[0] < self.cache_s:
                return cached[1]
        from kubernetes import client

        review = self.api.create_token_review(
            client.V1TokenReview(spec=client.V1TokenReviewSpec(token=token, audiences=[self.audience]))
        )
        status = review.status
        if status is None or not status.authenticated:
            raise Unauthorized((status.error if status is not None else "") or "token not accepted")
        if self.audience not in (status.audiences or []):
            raise Unauthorized(f"token is not for the {self.audience} audience")
        username = status.user.username or ""
        if not username.startswith(_SERVICE_ACCOUNT_PREFIX):
            raise Unauthorized("only service account tokens are accepted")
        namespace, _, account = username[len(_SERVICE_ACCOUNT_PREFIX) :].partition(":")
        pods = (status.user.extra or {}).get(POD_NAME_EXTRA) or []
        if not pods and not self._warned_no_pod:
            logger.warning("tokens carry no pod name (before Kubernetes 1.30): placements are checked by namespace")
            self._warned_no_pod = True
        caller = Caller(namespace, account, pods[0] if pods else "")
        with self._lock:
            self._cache = {key: value for key, value in self._cache.items() if now - value[0] < self.cache_s}
            self._cache[digest] = (now, caller)
        return caller


def authorize(caller: Caller, workload_id: str, front_deployment: str) -> None:
    """Raise Forbidden unless ``caller`` is the front of ``workload_id`` (namespace/Kind/name)."""
    namespace = workload_id.split("/", 1)[0]
    if caller.namespace != namespace:
        raise Forbidden(f"a caller in namespace {caller.namespace!r} cannot place {workload_id}")
    if caller.pod and not caller.pod.startswith(f"{front_deployment}-"):
        raise Forbidden(f"pod {caller.pod} is not a placement front of {workload_id}")
