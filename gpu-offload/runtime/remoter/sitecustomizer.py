from __future__ import annotations

import os

# The server starts autoremote itself (SERVER=true), so the hook must stay out of its way.
# On the client side the runtime only starts when an offload config is actually present:
# REMOTER_CONFIG names one, or the default remote.yaml sits in the working directory.
# Workload images run plenty of commands with no offload at all (calibration, teleoperation,
# shells), and those must behave exactly like the upstream tool.
if os.environ.get("SERVER") != "true" and (
    os.environ.get("REMOTER_CONFIG") or os.path.exists(os.environ.get("REMOTER_CONFIG", "remote.yaml"))
):
    from remoter import autoremote

    autoremote.start(False)
