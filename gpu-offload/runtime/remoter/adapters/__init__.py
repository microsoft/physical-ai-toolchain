"""Framework adapters: the client-facing policy surfaces served by ``remoter.batching``.

Each adapter is what a ``stubs`` entry in ``remote.yaml`` points the upstream
policy class and its load function to, so unmodified application code gets a
batched, cascading server-side session.
"""
