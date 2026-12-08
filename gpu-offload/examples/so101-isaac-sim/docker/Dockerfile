# syntax=docker/dockerfile:1.7
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Simulated SO-101 fleet client: NVIDIA's Sim-to-Real SO-101 workshop image (Isaac Lab
# with the SO-101 scenes) plus the remoter runtime, so each simulated arm offloads its
# policy to a GPU server through remote.yaml without LeRobot on this side of the wire.
ARG WORKSHOP_IMAGE=so101-sim:latest
FROM ${WORKSHOP_IMAGE}

ENV PYTHON=/workspace/isaaclab/_isaac_sim/python.sh
ENV PYTHONUNBUFFERED=1

COPY --from=runtime / /opt/xavier/offload/runtime/

# The base image pins numpy, torch, and packaging for Isaac Sim; the runtime's own pins
# are for its Python 3.12 packaging and its code runs on Isaac Sim's 3.11, so it is
# installed without dependencies and the few libraries it needs are added under the
# base image's constraints.
RUN printf '%s\n' "numpy==1.26.0" "torch==2.7.0" "packaging==23.0" > /tmp/constraints.txt \
    && $PYTHON -m pip install --no-cache-dir --ignore-requires-python --no-deps /opt/xavier/offload/runtime \
    && $PYTHON -m pip install --no-cache-dir -c /tmp/constraints.txt \
      cryptography msgpack pyyaml requests termcolor watchfiles flask kubernetes eclipse-zenoh==1.10.1 \
    && rm /tmp/constraints.txt

# The workshop image expects its source tree and an env file to be bind-mounted at run
# time (its entrypoint sources /root/env and installs the package on every start). Bake
# both in so the image runs on its own; the entrypoint's install then finds it done.
COPY --from=workshop source /workspace/Sim-to-Real-SO-101-Workshop/source
RUN $PYTHON -m pip install --no-cache-dir --no-deps -e /workspace/Sim-to-Real-SO-101-Workshop/source/sim_to_real_so101 \
    && touch /root/env

COPY docker/sim_fleet.py /opt/xavier/sim/sim_fleet.py
