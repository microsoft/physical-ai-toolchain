"""Batched shared-policy serving for the remoter runtime.

``scheduler`` merges concurrent requests into one model forward, ``sessions``
keeps one model per checkpoint and one session per client behind a session cap,
``cascade`` redirects loads to sibling or overflow servers when this server is
full or under GPU or metric pressure, and ``metrics_server`` is the mutable
JSON endpoint tests and operators use to simulate pressure. Framework-specific
session surfaces live in ``remoter.adapters``.
"""
