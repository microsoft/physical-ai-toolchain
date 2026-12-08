"""Only a workload's own placement front may ask where its sessions go."""

from __future__ import annotations

from types import SimpleNamespace

import auth
import pytest


class FakeAuthenticationApi:
    def __init__(self, status):
        self.status = status
        self.reviews = []

    def create_token_review(self, review):
        self.reviews.append(review)
        return SimpleNamespace(status=self.status)


def _status(username="system:serviceaccount:robots:default", audiences=("xavier-orchestrator",), pod="r0-front-1"):
    extra = {auth.POD_NAME_EXTRA: [pod]} if pod else {}
    return SimpleNamespace(
        authenticated=True, audiences=list(audiences), error=None, user=SimpleNamespace(username=username, extra=extra)
    )


def test_a_front_token_names_its_namespace_and_pod_and_is_reviewed_once():
    api = FakeAuthenticationApi(_status())
    reviewer = auth.TokenReviewAuth(api)
    caller = reviewer.caller("t0k3n")
    assert caller == auth.Caller("robots", "default", "r0-front-1")
    assert reviewer.caller("t0k3n") == caller and len(api.reviews) == 1
    assert api.reviews[0].spec.audiences == ["xavier-orchestrator"]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (SimpleNamespace(authenticated=False, error="token expired", audiences=[], user=None), "expired"),
        (_status(audiences=["https://kubernetes.default.svc"]), "audience"),
        (_status(username="alice@example.com"), "service account"),
    ],
)
def test_tokens_that_are_not_a_fronts_are_refused(status, reason):
    with pytest.raises(auth.Unauthorized, match=reason):
        auth.TokenReviewAuth(FakeAuthenticationApi(status)).caller("t")


def test_only_the_workloads_own_front_may_place_it():
    front = "r0-remote-server-gpu"
    auth.authorize(auth.Caller("robots", "default", f"{front}-5d9c7-x2x"), "robots/Job/r0", front)
    auth.authorize(auth.Caller("robots", "default", f"{front}-selector-ab12cd34-5d9c7-x2x"), "robots/Job/r0", front)
    auth.authorize(auth.Caller("robots", "default", ""), "robots/Job/r0", front)  # no pod name: namespace only
    with pytest.raises(auth.Forbidden, match="namespace"):
        auth.authorize(auth.Caller("intruder", "default", f"{front}-1"), "robots/Job/r0", front)
    with pytest.raises(auth.Forbidden, match="not a placement front"):
        auth.authorize(auth.Caller("robots", "default", "debug-shell"), "robots/Job/r0", front)


def test_a_bearer_header_is_required():
    assert auth.bearer_token("Bearer abc") == "abc"
    for header in ("", "Basic abc", "Bearer "):
        with pytest.raises(auth.Unauthorized):
            auth.bearer_token(header)
