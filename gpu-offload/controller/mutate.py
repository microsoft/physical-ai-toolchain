from __future__ import annotations

import argparse
import base64
import copy
import datetime as dt
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import ssl
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import yaml
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from kubernetes import client, config, watch

logger = logging.getLogger(__name__)

SUPPORTED_KINDS = {"Pod", "Deployment", "Job", "StatefulSet"}
SUPPORTED_OPERATIONS = {"CREATE"}
XAVIER_CONFIG_ANNOTATION = "xavierconfig"
XAVIER_LABEL = "xavier"
XAVIER_PARENT_KIND_LABEL = "xavier-parent-kind"
XAVIER_PARENT_NAME_LABEL = "xavier-parent-name"
XAVIER_DEPLOYMENT_LABEL = "xavierdeployment"
XAVIER_NETWORK_POLICY_LABEL = "xaviernetworkpolicy"
# comma-separated CIDRs outside the cluster that may reach a server stage (for example a
# simulator host); carried on the server Deployment so the NetworkPolicy can be rebuilt from it
XAVIER_NETWORK_POLICY_CIDRS_ANNOTATION = "xavier-network-policy-cidrs"
SERVER_SELECTOR_LABEL = "apprmt"
XAVIER_CONFIG_VOLUME_NAME = "xavierconfig"
XAVIER_CONFIG_MOUNT_PATH = "/xavierconfig"
REMOTE_CONFIG_PATH = f"{XAVIER_CONFIG_MOUNT_PATH}/remote.yaml"
REMOTER_KEY_VOLUME_NAME = "xavier-remoter-key"
REMOTER_KEY_MOUNT_PATH = "/var/run/xavier-remoter"
REMOTER_KEY_PATH = f"{REMOTER_KEY_MOUNT_PATH}/key"
REMOTER_KEY_DATA_NAME = "key"
XAVIER_ENCRYPTION_SECRET_LABEL = "xavier-encryption-secret"
# mutual TLS: one CA per controller, one certificate Secret per workload signed by it
REMOTER_TLS_VOLUME_NAME = "xavier-remoter-tls"
# A shareable server outlives the workload that created it: it gets its own config,
# identity, and service account (owned by the server Deployment), and every client
# that joins it is added to the Deployment's owners, so Kubernetes garbage-collects
# it only after the last client is gone.
XAVIER_SHAREABLE_LABEL = "xavier-shareable"
# A stage with placement: orchestrated gets a placement front instead of a server: a
# remoter process that loads nothing and redirects each call to the server the
# orchestrator picks (remoter.placementfront). The orchestrator creates the servers.
PLACEMENT_CONTROLLER = "controller"
PLACEMENT_ORCHESTRATED = "orchestrated"
XAVIER_PLACEMENT_FRONT_LABEL = "xavier-placement-front"
ORCHESTRATOR_URL_ENV = "XAVIER_ORCHESTRATOR_URL"
ORCHESTRATOR_SERVICE = "xavier-orchestrator"
ORCHESTRATOR_PORT = 8080
PLACEMENT_FRONT_HOOK = "remoter.placementfront:dispatch"
# a placement front proves to the orchestrator which pod it is with a token for this audience
ORCHESTRATOR_TOKEN_AUDIENCE = "xavier-orchestrator"
ORCHESTRATOR_TOKEN_VOLUME = "xavier-orchestrator-token"
ORCHESTRATOR_TOKEN_DIR = "/var/run/secrets/xavier/orchestrator"
ORCHESTRATOR_TOKEN_SECONDS = 3600
# a front needs no GPU; these would make the NVIDIA runtime hand it one anyway
_GPU_ENV_NAMES = {"NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES"}
REMOTER_TLS_MOUNT_PATH = "/var/run/xavier-remoter-tls"
REMOTER_TLS_CA_DATA_NAME = "ca.crt"
REMOTER_TLS_CERT_DATA_NAME = "tls.crt"
REMOTER_TLS_KEY_DATA_NAME = "tls.key"
REMOTER_TLS_ENV = {
    "REMOTER_TLS_CA": f"{REMOTER_TLS_MOUNT_PATH}/{REMOTER_TLS_CA_DATA_NAME}",
    "REMOTER_TLS_CERT": f"{REMOTER_TLS_MOUNT_PATH}/{REMOTER_TLS_CERT_DATA_NAME}",
    "REMOTER_TLS_KEY": f"{REMOTER_TLS_MOUNT_PATH}/{REMOTER_TLS_KEY_DATA_NAME}",
}
XAVIER_TLS_SECRET_LABEL = "xavier-tls-secret"
XAVIER_TLS_CA_SECRET_LABEL = "xavier-tls-ca"
TLS_CA_SECRET_NAME_ENV = "XAVIER_TLS_CA_SECRET"
DEFAULT_TLS_CA_SECRET_NAME = "xavier-offload-ca"
TLS_CA_NAMESPACE_ENV = "XAVIER_TLS_CA_NAMESPACE"
# a URI SAN naming the workload's namespace; the runtime accepts peers from its own
# namespace only (remoter.tlsconfig.PeerPolicy), though one CA signs for the cluster
WORKLOAD_IDENTITY_URI_PREFIX = "spiffe://xavier.offload/ns/"
CONTROLLER_NAMESPACE_ENV = "CONTROLLER_NAMESPACE"
SERVICE_ACCOUNT_NAMESPACE_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
TLS_CERT_DAYS_ENV = "XAVIER_TLS_CERT_DAYS"
DEFAULT_TLS_CERT_DAYS = 365
TLS_CA_DAYS = 3650
TLS_RENEW_BEFORE_MAX_DAYS = 30
DEFAULT_TLS_CERT_PATH = "/tls/tls.crt"
DEFAULT_TLS_KEY_PATH = "/tls/tls.key"
DEFAULT_PORT = 8443
ALLOWED_SERVER_HOST_PATHS_ENV = "ALLOWED_SERVER_HOST_PATHS"
INITIAL_SYNC_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
WATCH_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
_NODE_SELECTOR_UNSET = object()

READINESS_PROBE = {
    "exec": {"command": ["cat", "/ready.txt"]},
    "initialDelaySeconds": 5,
    "periodSeconds": 5,
}

# "secret" is deliberately excluded: the client and server are separately-specified
# workloads (potentially different images/nodes), and copying a client's Secret
# volume onto the server would expose its credentials outside their intended scope.
ALLOWED_SERVER_VOLUME_TYPES = {
    "configMap",
    "downwardAPI",
    "emptyDir",
    "ephemeral",
    "hostPath",
    "persistentVolumeClaim",
    "projected",
}


class XavierConfigError(ValueError):
    """Raised when a Xavier workload config is malformed or incompatible."""


def _json_error(message: str, status: HTTPStatus) -> tuple[int, dict[str, Any]]:
    return status, {"error": message}


def _safe_yaml_mapping(raw: str, *, source: str) -> dict[str, Any]:
    try:
        loaded = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise XavierConfigError(f"{source} is not valid YAML: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise XavierConfigError(f"{source} must decode to a mapping")
    return copy.deepcopy(loaded)


def _normalize_bool(value: Any, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "false"}:
            return lowered == "true"
    raise XavierConfigError(f"{field} must be a boolean")


def _validate_string(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise XavierConfigError(f"{field} must be a non-empty string")
    return value


def _validate_string_map(value: Any, *, field: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise XavierConfigError(f"{field} must be a mapping")
    normalized: dict[str, str] = {}
    for key, item in value.items():
        normalized[str(_validate_string(key, field=f"{field} key"))] = str(
            _validate_string(item, field=f"{field}[{key!r}]")
        )
    return normalized


def _validate_node_selector(
    value: Any,
    *,
    field: str,
) -> dict[str, str] | list[dict[str, str]]:
    if isinstance(value, dict):
        return _validate_string_map(value, field=field)
    if not isinstance(value, list) or not value:
        raise XavierConfigError(f"{field} must be a mapping or non-empty list of mappings")
    selectors = [_validate_string_map(selector, field=f"{field}[{index}]") for index, selector in enumerate(value)]
    serialized = [json.dumps(selector, sort_keys=True, separators=(",", ":")) for selector in selectors]
    if len(serialized) != len(set(serialized)):
        raise XavierConfigError(f"{field} must not contain duplicate mappings")
    return selectors


def _validate_env_list(value: Any, *, field: str) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise XavierConfigError(f"{field} must be a list")
    normalized: list[dict[str, str]] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise XavierConfigError(f"{field}[{index}] must be a mapping")
        name = _validate_string(entry.get("name"), field=f"{field}[{index}].name")
        if "value" not in entry:
            raise XavierConfigError(f"{field}[{index}].value is required")
        env_value = entry["value"]
        if not isinstance(env_value, str):
            raise XavierConfigError(f"{field}[{index}].value must be a string")
        normalized.append({"name": name, "value": env_value})
    return normalized


def _validate_cidr_list(value: Any, *, field: str) -> list[str]:
    cidrs = _validate_string_list(value, field=field)
    normalized: list[str] = []
    for cidr in cidrs:
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise XavierConfigError(f"{field} entry {cidr!r} is not a valid CIDR") from exc
        normalized.append(str(network))
    return normalized


def _validate_string_list(value: Any, *, field: str) -> list[str]:
    if not isinstance(value, list):
        raise XavierConfigError(f"{field} must be a list")
    return [_validate_string(item, field=f"{field}[{index}]") for index, item in enumerate(value)]


def _validate_resources(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise XavierConfigError(f"{field} must be a mapping")
    return copy.deepcopy(value)


def _validate_security_context(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise XavierConfigError(f"{field} must be a mapping")
    normalized = copy.deepcopy(value)
    if normalized.get("privileged") is True:
        raise XavierConfigError(f"{field}.privileged=true is not supported")
    run_as_user = normalized.get("runAsUser")
    if run_as_user == 0:
        raise XavierConfigError(f"{field}.runAsUser=0 is not supported")
    if normalized.get("runAsNonRoot") is False:
        raise XavierConfigError(f"{field}.runAsNonRoot=false is not supported")
    if normalized.get("allowPrivilegeEscalation") is True:
        raise XavierConfigError(f"{field}.allowPrivilegeEscalation=true is not supported")
    capabilities = normalized.get("capabilities")
    if isinstance(capabilities, dict) and capabilities.get("add"):
        raise XavierConfigError(f"{field}.capabilities.add is not supported")
    seccomp_profile = normalized.get("seccompProfile")
    if isinstance(seccomp_profile, dict) and seccomp_profile.get("type") == "Unconfined":
        raise XavierConfigError(f"{field}.seccompProfile.type=Unconfined is not supported")
    return normalized


def _validate_stage(stage: Any, *, index: int) -> dict[str, Any]:
    if not isinstance(stage, dict):
        raise XavierConfigError(f"serverstages[{index}] must be a mapping")
    normalized = copy.deepcopy(stage)
    normalized["name"] = str(stage.get("name", ""))
    if "encryption" in normalized:
        raise XavierConfigError("encryption is a top-level setting and cannot be configured per server stage")
    if "tls" in normalized:
        raise XavierConfigError("tls is a top-level setting and cannot be configured per server stage")
    if "networkPolicy" in normalized:
        raise XavierConfigError("networkPolicy is a top-level setting and cannot be configured per server stage")
    if "networkPolicyAllowedCidrs" in normalized:
        raise XavierConfigError(
            "networkPolicyAllowedCidrs is a top-level setting and cannot be configured per server stage"
        )
    if "perclient" in normalized:
        normalized["perclient"] = _normalize_bool(normalized["perclient"], field=f"serverstages[{index}].perclient")
    if "noserverdeployment" in normalized:
        normalized["noserverdeployment"] = _normalize_bool(
            normalized["noserverdeployment"],
            field=f"serverstages[{index}].noserverdeployment",
        )
    if "serverimage" in normalized:
        normalized["serverimage"] = _validate_string(
            normalized["serverimage"],
            field=f"serverstages[{index}].serverimage",
        )
    if "shareable" in normalized:
        normalized["shareable"] = _normalize_bool(normalized["shareable"], field=f"serverstages[{index}].shareable")
    if "sharedworkload" in normalized:
        normalized["sharedworkload"] = _validate_string(
            normalized["sharedworkload"], field=f"serverstages[{index}].sharedworkload"
        )
        # a client joining another workload's server never creates one of its own
        normalized["noserverdeployment"] = True
        if normalized.get("shareable") is True:
            raise XavierConfigError(
                f"serverstages[{index}] cannot both join (sharedworkload) and own (shareable) a server"
            )
    if "placement" in normalized:
        placement = normalized["placement"]
        if placement not in (PLACEMENT_CONTROLLER, PLACEMENT_ORCHESTRATED):
            raise XavierConfigError(
                f"serverstages[{index}].placement must be {PLACEMENT_CONTROLLER!r} or {PLACEMENT_ORCHESTRATED!r}"
            )
        if placement == PLACEMENT_ORCHESTRATED:
            for field in ("shareable", "sharedworkload", "perclient", "noserverdeployment"):
                if normalized.get(field):
                    raise XavierConfigError(
                        f"serverstages[{index}] cannot combine placement: orchestrated with {field}; "
                        "the orchestrator decides which server each client uses"
                    )
    if "serverreplicas" in normalized:
        replicas = normalized["serverreplicas"]
        if not isinstance(replicas, int) or replicas < 1:
            raise XavierConfigError(f"serverstages[{index}].serverreplicas must be a positive integer")
    if "nodeSelector" in normalized:
        normalized["nodeSelector"] = _validate_node_selector(
            normalized["nodeSelector"],
            field=f"serverstages[{index}].nodeSelector",
        )
    if "securityContext" in normalized:
        normalized["securityContext"] = _validate_security_context(
            normalized["securityContext"],
            field=f"serverstages[{index}].securityContext",
        )
    if "env" in normalized:
        normalized["env"] = _validate_env_list(normalized["env"], field=f"serverstages[{index}].env")
    if "remoteableenv" in normalized:
        normalized["remoteableenv"] = _validate_string_list(
            normalized["remoteableenv"],
            field=f"serverstages[{index}].remoteableenv",
        )
    if "resources" in normalized:
        normalized["resources"] = _validate_resources(normalized["resources"], field=f"serverstages[{index}].resources")
    return normalized


def validate_xavier_config(
    raw_config: dict[str, Any],
    *,
    source: str,
    require_remoteablecm: bool,
    require_execution_section: bool = False,
    materialize_default_stage: bool = True,
) -> dict[str, Any]:
    normalized = copy.deepcopy(raw_config)
    for section in ("remoteclasses", "remotefuncs"):
        if section in normalized and not isinstance(normalized[section], list):
            raise XavierConfigError(f"{source}.{section} must be a list")
    if require_execution_section and not any(
        isinstance(normalized.get(section), list) and normalized[section]
        for section in ("serverstages", "remoteclasses", "remotefuncs")
    ):
        raise XavierConfigError(
            f"{source} must define a non-empty serverstages, remoteclasses, or remotefuncs execution section"
        )
    if require_remoteablecm:
        normalized["remoteablecm"] = _validate_string(normalized.get("remoteablecm"), field=f"{source}.remoteablecm")
    elif "remoteablecm" in normalized:
        normalized["remoteablecm"] = _validate_string(normalized["remoteablecm"], field=f"{source}.remoteablecm")

    if "remoteableconts" in normalized:
        normalized["remoteableconts"] = _validate_string_list(
            normalized["remoteableconts"],
            field=f"{source}.remoteableconts",
        )
    if "serverimage" in normalized:
        normalized["serverimage"] = _validate_string(normalized["serverimage"], field=f"{source}.serverimage")
    if "serverreplicas" in normalized:
        replicas = normalized["serverreplicas"]
        if not isinstance(replicas, int) or replicas < 1:
            raise XavierConfigError(f"{source}.serverreplicas must be a positive integer")
    if "nodeSelector" in normalized:
        normalized["nodeSelector"] = _validate_node_selector(normalized["nodeSelector"], field=f"{source}.nodeSelector")
    if "securityContext" in normalized:
        normalized["securityContext"] = _validate_security_context(
            normalized["securityContext"],
            field=f"{source}.securityContext",
        )
    if "env" in normalized:
        normalized["env"] = _validate_env_list(normalized["env"], field=f"{source}.env")
    if "remoteableenv" in normalized:
        normalized["remoteableenv"] = _validate_string_list(
            normalized["remoteableenv"], field=f"{source}.remoteableenv"
        )
    if "resources" in normalized:
        normalized["resources"] = _validate_resources(normalized["resources"], field=f"{source}.resources")
    if "noserverdeployment" in normalized:
        normalized["noserverdeployment"] = _normalize_bool(
            normalized["noserverdeployment"],
            field=f"{source}.noserverdeployment",
        )
    if "tls" in normalized:
        normalized["tls"] = _normalize_bool(normalized["tls"], field=f"{source}.tls")
    elif materialize_default_stage:
        normalized["tls"] = False
    if "encryption" in normalized:
        normalized["encryption"] = _normalize_bool(normalized["encryption"], field=f"{source}.encryption")
    elif materialize_default_stage:
        # TLS already authenticates and encrypts the stream; the message layer is redundant on top of it
        normalized["encryption"] = not normalized["tls"]
    if "networkPolicy" in normalized:
        normalized["networkPolicy"] = _normalize_bool(
            normalized["networkPolicy"],
            field=f"{source}.networkPolicy",
        )
    else:
        normalized["networkPolicy"] = True
    if "networkPolicyAllowedCidrs" in normalized:
        normalized["networkPolicyAllowedCidrs"] = _validate_cidr_list(
            normalized["networkPolicyAllowedCidrs"], field=f"{source}.networkPolicyAllowedCidrs"
        )

    top_level_perclient = False
    if "perclient" in normalized:
        top_level_perclient = _normalize_bool(normalized["perclient"], field=f"{source}.perclient")
        normalized["perclient"] = top_level_perclient

    stages = normalized.get("serverstages")
    if stages is None:
        if materialize_default_stage:
            normalized["serverstages"] = [{"name": "", "perclient": top_level_perclient}]
    else:
        if not isinstance(stages, list):
            raise XavierConfigError(f"{source}.serverstages must be a list")
        normalized["serverstages"] = [_validate_stage(stage, index=index) for index, stage in enumerate(stages)]
    return normalized


def _load_annotation_config(raw_annotation: str, *, strict: bool) -> dict[str, Any] | None:
    try:
        parsed = _safe_yaml_mapping(raw_annotation, source=XAVIER_CONFIG_ANNOTATION)
        return validate_xavier_config(
            parsed,
            source=XAVIER_CONFIG_ANNOTATION,
            require_remoteablecm=True,
            materialize_default_stage=False,
        )
    except XavierConfigError:
        if strict:
            raise
        return None


def get_metadata_spec(
    obj: dict[str, Any],
    *,
    strict: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    kind = obj.get("kind")
    if kind == "Pod":
        metadata = obj.get("metadata", {})
        spec = obj.get("spec", {})
    elif kind in {"Deployment", "Job", "StatefulSet"}:
        metadata = obj.get("metadata", {})
        spec = obj.get("spec", {}).get("template", {}).get("spec", {})
    else:
        return None, None, None

    annotations = metadata.get("annotations") or {}
    raw_annotation = annotations.get(XAVIER_CONFIG_ANNOTATION)
    if raw_annotation is None:
        return metadata, spec, None
    return metadata, spec, _load_annotation_config(raw_annotation, strict=strict)


def get_template_metadata(obj: dict[str, Any]) -> dict[str, Any] | None:
    if obj.get("kind") in {"Deployment", "Job", "StatefulSet"}:
        template = obj.setdefault("spec", {}).setdefault("template", {})
        return template.setdefault("metadata", {})
    return None


def kubernetes_object_to_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return copy.deepcopy(obj)
    return client.ApiClient().sanitize_for_serialization(obj)


def env_vars_to_dict(container: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for env_var in container.get("env", []) or []:
        name = env_var.get("name")
        value = env_var.get("value")
        if isinstance(name, str) and isinstance(value, str):
            result[name] = value
    return result


def get_env_var(container: dict[str, Any], name: str) -> str | None:
    for env_var in container.get("env", []) or []:
        if env_var.get("name") == name and "value" in env_var:
            return env_var["value"]
    return None


def set_env_var_if_not_exists(container: dict[str, Any], name: str, value: Any) -> bool:
    env_vars = container.setdefault("env", [])
    for env_var in env_vars:
        if env_var.get("name") == name:
            return False
    env_vars.append({"name": name, "value": str(value)})
    return True


def ensure_env_var(container: dict[str, Any], name: str, value: str) -> bool:
    env_vars = container.setdefault("env", [])
    for env_var in env_vars:
        if env_var.get("name") != name:
            continue
        if env_var == {"name": name, "value": value}:
            return False
        raise XavierConfigError(f"{name} is managed by the GPU offload controller")
    env_vars.append({"name": name, "value": value})
    return True


def add_configmap_volume(spec: dict[str, Any], cm_name: str) -> bool:
    volumes = spec.setdefault("volumes", [])
    for volume in volumes:
        if volume.get("name") == XAVIER_CONFIG_VOLUME_NAME:
            return False
    volumes.append({"name": XAVIER_CONFIG_VOLUME_NAME, "configMap": {"name": cm_name}})
    return True


def add_volume_mounts_to_container(container: dict[str, Any]) -> bool:
    mounts = container.setdefault("volumeMounts", [])
    for mount in mounts:
        if mount.get("name") == XAVIER_CONFIG_VOLUME_NAME:
            return False
    mounts.append(
        {
            "name": XAVIER_CONFIG_VOLUME_NAME,
            "mountPath": XAVIER_CONFIG_MOUNT_PATH,
            "readOnly": True,
        }
    )
    return True


def add_encryption_secret_volume(spec: dict[str, Any], secret_name: str) -> bool:
    desired = {
        "name": REMOTER_KEY_VOLUME_NAME,
        "secret": {
            "secretName": secret_name,
            "items": [{"key": REMOTER_KEY_DATA_NAME, "path": REMOTER_KEY_DATA_NAME}],
        },
    }
    volumes = spec.setdefault("volumes", [])
    for volume in volumes:
        if volume.get("name") == REMOTER_KEY_VOLUME_NAME:
            if volume == desired:
                return False
            raise XavierConfigError(f"Volume {REMOTER_KEY_VOLUME_NAME!r} is managed by the GPU offload controller")
    volumes.append(desired)
    return True


def add_encryption_secret_mount(container: dict[str, Any]) -> bool:
    desired = {
        "name": REMOTER_KEY_VOLUME_NAME,
        "mountPath": REMOTER_KEY_MOUNT_PATH,
        "readOnly": True,
    }
    mounts = container.setdefault("volumeMounts", [])
    for mount in mounts:
        if mount.get("name") == REMOTER_KEY_VOLUME_NAME:
            if mount == desired:
                return False
            raise XavierConfigError(
                f"Volume mount {REMOTER_KEY_VOLUME_NAME!r} is managed by the GPU offload controller"
            )
    mounts.append(desired)
    return True


def add_tls_secret_volume(spec: dict[str, Any], secret_name: str) -> bool:
    desired = {
        "name": REMOTER_TLS_VOLUME_NAME,
        "secret": {
            "secretName": secret_name,
            "items": [
                {"key": name, "path": name}
                for name in (REMOTER_TLS_CA_DATA_NAME, REMOTER_TLS_CERT_DATA_NAME, REMOTER_TLS_KEY_DATA_NAME)
            ],
        },
    }
    volumes = spec.setdefault("volumes", [])
    for volume in volumes:
        if volume.get("name") == REMOTER_TLS_VOLUME_NAME:
            if volume == desired:
                return False
            raise XavierConfigError(f"Volume {REMOTER_TLS_VOLUME_NAME!r} is managed by the GPU offload controller")
    volumes.append(desired)
    return True


def add_tls_secret_mount(container: dict[str, Any]) -> bool:
    desired = {"name": REMOTER_TLS_VOLUME_NAME, "mountPath": REMOTER_TLS_MOUNT_PATH, "readOnly": True}
    mounts = container.setdefault("volumeMounts", [])
    for mount in mounts:
        if mount.get("name") == REMOTER_TLS_VOLUME_NAME:
            if mount == desired:
                return False
            raise XavierConfigError(
                f"Volume mount {REMOTER_TLS_VOLUME_NAME!r} is managed by the GPU offload controller"
            )
    mounts.append(desired)
    return True


def add_tls_env(container: dict[str, Any]) -> bool:
    changed = False
    for name, value in REMOTER_TLS_ENV.items():
        changed |= ensure_env_var(container, name, value)
    return changed


def has_tls_secret_mount(spec: dict[str, Any], container: dict[str, Any], secret_name: str) -> bool:
    volume = next(
        (item for item in spec.get("volumes", []) or [] if item.get("name") == REMOTER_TLS_VOLUME_NAME),
        None,
    )
    mount = next(
        (item for item in container.get("volumeMounts", []) or [] if item.get("name") == REMOTER_TLS_VOLUME_NAME),
        None,
    )
    secret = volume.get("secret", {}) if isinstance(volume, dict) else {}
    return (
        secret.get("secretName") == secret_name
        and isinstance(mount, dict)
        and mount.get("mountPath") == REMOTER_TLS_MOUNT_PATH
        and mount.get("readOnly") is True
        and all(get_env_var(container, name) == value for name, value in REMOTER_TLS_ENV.items())
    )


def has_encryption_secret_mount(
    spec: dict[str, Any],
    container: dict[str, Any],
    secret_name: str,
) -> bool:
    volume = next(
        (item for item in spec.get("volumes", []) or [] if item.get("name") == REMOTER_KEY_VOLUME_NAME),
        None,
    )
    mount = next(
        (item for item in container.get("volumeMounts", []) or [] if item.get("name") == REMOTER_KEY_VOLUME_NAME),
        None,
    )
    secret = volume.get("secret", {}) if isinstance(volume, dict) else {}
    return (
        secret.get("secretName") == secret_name
        and secret.get("items") == [{"key": REMOTER_KEY_DATA_NAME, "path": REMOTER_KEY_DATA_NAME}]
        and isinstance(mount, dict)
        and mount.get("mountPath") == REMOTER_KEY_MOUNT_PATH
        and mount.get("readOnly") is True
        and get_env_var(container, "REMOTER_KEY_FILE") == REMOTER_KEY_PATH
    )


def serverlabelkey() -> str:
    return SERVER_SELECTOR_LABEL


def serverlabelval(name: str) -> str:
    return f"{name}-remote-server"


def getserverlabel(name: str) -> str:
    return f"{serverlabelkey()}={serverlabelval(name)}"


def _all_containers(spec: dict[str, Any]) -> list[dict[str, Any]]:
    return [*(spec.get("containers", []) or []), *(spec.get("initContainers", []) or [])]


def _is_parent_labeled_pod(metadata: dict[str, Any]) -> bool:
    labels = metadata.get("labels") or {}
    return bool(labels.get(XAVIER_PARENT_NAME_LABEL))


def _is_opted_root_workload(metadata: dict[str, Any]) -> bool:
    annotations = metadata.get("annotations") or {}
    return XAVIER_CONFIG_ANNOTATION in annotations


def _has_xavier_label(metadata: dict[str, Any]) -> bool:
    labels = metadata.get("labels") or {}
    return labels.get(XAVIER_LABEL) in ("true", "True", "TRUE", "1")


def _has_remoterport_env(spec: dict[str, Any]) -> bool:
    return any(get_env_var(container, "REMOTERPORT") is not None for container in _all_containers(spec))


def _is_fully_opted_root_workload(metadata: dict[str, Any], spec: dict[str, Any]) -> bool:
    """Require all three opt-in signals from the contract (annotation, label, REMOTERPORT).

    The admission webhook is only ever invoked for labeled objects because the
    MutatingWebhookConfiguration's objectSelector filters CREATE requests by the
    `xavier` label at the Kubernetes API server -- so `_is_opted_root_workload`
    (annotation only) is sufficient there. Reconciliation is a separate watch loop
    with no such selector, so it must check all three signals itself before
    creating a server Deployment for an object.
    """
    return _is_opted_root_workload(metadata) and _has_xavier_label(metadata) and _has_remoterport_env(spec)


def _has_xavier_env(container: dict[str, Any]) -> bool:
    return get_env_var(container, "XAVIER_CONTAINER") == "true"


# env var names the controller itself injects onto the client (see _add_client_env
# below); these are offload-protocol metadata, not client-authored data, so they
# always transfer to the generated server regardless of remoteableenv
_PROTOCOL_ENV_NAMES = {
    "REMOTER_CONFIG",
    "REMOTERPORT",
    "CONFIGFROMKUBE",
    "SERVERLABEL",
    "XAVIER_CONTAINER",
    "STAGE_NAME",
    "PERCLIENTSERVERLABEL",
}


def _add_client_env(
    container: dict[str, Any],
    server_label: str,
    *,
    perclient_label: str | None,
    encryption_enabled: bool,
    tls_enabled: bool = False,
) -> bool:
    changed = False
    changed |= set_env_var_if_not_exists(container, "REMOTER_CONFIG", REMOTE_CONFIG_PATH)
    changed |= set_env_var_if_not_exists(container, "CONFIGFROMKUBE", "true")
    changed |= set_env_var_if_not_exists(container, "SERVERLABEL", server_label)
    changed |= set_env_var_if_not_exists(container, "XAVIER_CONTAINER", "true")
    changed |= set_env_var_if_not_exists(container, "STAGE_NAME", "client")
    if perclient_label is not None:
        changed |= set_env_var_if_not_exists(container, "PERCLIENTSERVERLABEL", perclient_label)
    if encryption_enabled:
        changed |= ensure_env_var(container, "REMOTER_KEY_FILE", REMOTER_KEY_PATH)
    if tls_enabled:
        changed |= add_tls_env(container)
    return changed


def DoMutate(
    obj: dict[str, Any],
    objOrig: dict[str, Any] | None = None,
    *,
    strict: bool = False,
    resolved_config: dict[str, Any] | None = None,
) -> bool:
    kind = obj.get("kind")
    if kind not in SUPPORTED_KINDS:
        return False

    metadata, spec, xaviercfg = get_metadata_spec(obj, strict=strict)
    if metadata is None or spec is None:
        return False

    if _is_parent_labeled_pod(metadata):
        changed = False
        for container in _all_containers(spec):
            if _has_xavier_env(container):
                pod_name = metadata.get("name")
                perclient_label = getserverlabel(pod_name) if pod_name else "unknown"
                changed |= set_env_var_if_not_exists(container, "PERCLIENTSERVERLABEL", perclient_label)
        return changed

    if xaviercfg is None:
        return False

    effective_config = resolved_config if resolved_config is not None else xaviercfg
    tls_enabled = effective_config.get("tls", False) is True
    encryption_enabled = effective_config.get("encryption", not tls_enabled) is True
    changed = False
    template_metadata = get_template_metadata(obj)
    if template_metadata is not None:
        labels = template_metadata.setdefault("labels", {})
        if labels.get(XAVIER_LABEL) != "true":
            labels[XAVIER_LABEL] = "true"
            changed = True
        if labels.get(XAVIER_PARENT_KIND_LABEL) != kind:
            labels[XAVIER_PARENT_KIND_LABEL] = kind
            changed = True
        parent_name = metadata.get("name", "")
        if labels.get(XAVIER_PARENT_NAME_LABEL) != parent_name:
            labels[XAVIER_PARENT_NAME_LABEL] = parent_name
            changed = True

    changed |= add_configmap_volume(spec, xaviercfg["remoteablecm"])
    if encryption_enabled:
        changed |= add_encryption_secret_volume(spec, encryption_secret_name(obj))
    if tls_enabled:
        changed |= add_tls_secret_volume(spec, tls_secret_name(obj))

    remoteable_containers = set(xaviercfg.get("remoteableconts", []) or [])
    workload_name = metadata.get("name", "unknown")
    perclient_label = getserverlabel(workload_name) if kind == "Pod" else None
    joined = shared_workload_name(effective_config)
    server_label = getserverlabel(joined or workload_name)
    for container in _all_containers(spec):
        if remoteable_containers and container.get("name") not in remoteable_containers:
            continue
        changed |= add_volume_mounts_to_container(container)
        if encryption_enabled:
            changed |= add_encryption_secret_mount(container)
        if tls_enabled:
            changed |= add_tls_secret_mount(container)
        changed |= _add_client_env(
            container,
            server_label,
            perclient_label=perclient_label,
            encryption_enabled=encryption_enabled,
            tls_enabled=tls_enabled,
        )
    return changed


def getparam(xavierconfig: dict[str, Any], stage: str, param: str) -> Any:
    for stageobj in xavierconfig.get("serverstages", []):
        if stageobj.get("name", "") == stage and param in stageobj:
            return stageobj[param]
    return xavierconfig.get(param)


def get_xavier_container(spec: dict[str, Any]) -> dict[str, Any] | None:
    for container in _all_containers(spec):
        if _has_xavier_env(container):
            return container
    return None


_MAX_K8S_LABEL_LENGTH = 63


def _bounded_kubernetes_name(name: str) -> str:
    if len(name) <= _MAX_K8S_LABEL_LENGTH:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    prefix_len = _MAX_K8S_LABEL_LENGTH - len(digest) - 1
    return f"{name[:prefix_len].rstrip('-')}-{digest}"


def _server_selector_value(metadata: dict[str, Any], stage: str) -> str:
    server_selector = f"{metadata['name']}-remote-server"
    if stage:
        server_selector = f"{server_selector}-{stage}"
    return _validate_server_selector(server_selector)


def _deployment_name(
    metadata: dict[str, Any],
    stage: str,
    selector_suffix: str | None = None,
) -> str:
    deployment_name = f"{metadata['name']}-remote-server"
    if stage:
        deployment_name = f"{deployment_name}-{stage}"
    if selector_suffix is not None:
        deployment_name = f"{deployment_name}-selector-{selector_suffix}"
    normalized = re.sub(r"[^a-z0-9-]+", "-", deployment_name.lower())
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    if not normalized:
        raise XavierConfigError("Generated server Deployment name is empty")
    return _bounded_kubernetes_name(normalized)


def _selector_suffix(selector: dict[str, str]) -> str:
    serialized = json.dumps(selector, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()[:8]


def _app_label(deployment_name: str) -> str:
    return _bounded_kubernetes_name(deployment_name)


def _validate_server_selector(server_selector: str) -> str:
    valid_format = re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?",
        server_selector,
    )
    if valid_format is None:
        raise XavierConfigError(f"Generated server selector {server_selector!r} is not a valid Kubernetes label value")
    return _bounded_kubernetes_name(server_selector)


def encryption_secret_name(obj: dict[str, Any]) -> str:
    metadata = obj.get("metadata", {})
    labels = metadata.get("labels") or {}
    owner_name = labels.get(XAVIER_PARENT_NAME_LABEL) or metadata["name"]
    owner_kind = labels.get(XAVIER_PARENT_KIND_LABEL) or obj.get("kind", "workload")
    return _bounded_kubernetes_name(f"{owner_name}-{str(owner_kind).lower()}-remoter-key")


def shared_workload_name(xavierconfig: dict[str, Any]) -> str | None:
    """The workload whose server this client joins, if any stage names one."""
    for stage in xavierconfig.get("serverstages", []) or []:
        if isinstance(stage, dict) and stage.get("sharedworkload"):
            return str(stage["sharedworkload"])
    return None


def shared_server_resource_names(deployment_name: str) -> dict[str, str]:
    """Names of the objects a shareable server owns itself instead of borrowing from its creator."""
    return {
        "serviceaccount": deployment_name,
        "configmap": _bounded_kubernetes_name(f"{deployment_name}-config"),
        "tls": _bounded_kubernetes_name(f"{deployment_name}-tls"),
    }


def tls_secret_name(obj: dict[str, Any]) -> str:
    metadata = obj.get("metadata", {}) or {}
    labels = (metadata.get("labels") or {}) if isinstance(metadata.get("labels"), dict) else {}
    owner_name = labels.get(XAVIER_PARENT_NAME_LABEL) or metadata["name"]
    owner_kind = labels.get(XAVIER_PARENT_KIND_LABEL) or obj.get("kind", "workload")
    return _bounded_kubernetes_name(f"{owner_name}-{str(owner_kind).lower()}-remoter-tls")


def _api_version_for_owner(owner_obj: dict[str, Any]) -> str:
    api_version = owner_obj.get("apiVersion") or owner_obj.get("api_version")
    if isinstance(api_version, str) and api_version:
        return api_version
    if owner_obj.get("kind") in {"Deployment", "StatefulSet"}:
        return "apps/v1"
    if owner_obj.get("kind") == "Job":
        return "batch/v1"
    return "v1"


def add_owner_reference(deployment: dict[str, Any], owner_obj: dict[str, Any]) -> None:
    owner_metadata = owner_obj.get("metadata", {})
    uid = owner_metadata.get("uid")
    if not uid:
        return
    deployment.setdefault("metadata", {})["ownerReferences"] = [
        {
            "apiVersion": _api_version_for_owner(owner_obj),
            "kind": owner_obj["kind"],
            "name": owner_metadata["name"],
            "uid": uid,
            "blockOwnerDeletion": True,
        }
    ]


def _volume_lookup(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {volume.get("name"): volume for volume in spec.get("volumes", []) or [] if volume.get("name")}


def _allowed_server_host_paths() -> set[str]:
    raw = os.getenv(ALLOWED_SERVER_HOST_PATHS_ENV, "[]")
    try:
        configured_paths = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise XavierConfigError(f"{ALLOWED_SERVER_HOST_PATHS_ENV} must be a JSON list of paths") from exc
    if not isinstance(configured_paths, list) or not all(
        isinstance(path, str) and path.startswith("/") for path in configured_paths
    ):
        raise XavierConfigError(f"{ALLOWED_SERVER_HOST_PATHS_ENV} must be a JSON list of absolute paths")
    return set(configured_paths)


def _volume_is_allowed_for_server(volume: dict[str, Any], allowed_host_paths: set[str]) -> bool:
    if "hostPath" in volume:
        host_path = volume.get("hostPath")
        return isinstance(host_path, dict) and host_path.get("path") in allowed_host_paths
    if "projected" in volume:
        # a projected volume can combine a "secret" source with otherwise-safe ones
        # (configMap, downwardAPI, serviceAccountToken); reject it if it does, same
        # as a bare "secret" volume
        sources = volume.get("projected", {}).get("sources", []) or []
        return not any(isinstance(source, dict) and "secret" in source for source in sources)
    return any(key in volume for key in ALLOWED_SERVER_VOLUME_TYPES)


def copy_allowed_volumes_and_mounts(
    destination_spec: dict[str, Any],
    source_spec: dict[str, Any],
    from_container: dict[str, Any],
) -> None:
    source_volumes = _volume_lookup(source_spec)
    allowed_host_paths = _allowed_server_host_paths()
    mount_names = {mount.get("name") for mount in from_container.get("volumeMounts", []) or [] if mount.get("name")}
    destination_volumes = destination_spec.setdefault("volumes", [])
    existing_volume_names = {volume.get("name") for volume in destination_volumes}
    for mount_name in mount_names:
        source_volume = source_volumes.get(mount_name)
        if source_volume is None or not _volume_is_allowed_for_server(source_volume, allowed_host_paths):
            continue
        if mount_name not in existing_volume_names:
            destination_volumes.append(copy.deepcopy(source_volume))
            existing_volume_names.add(mount_name)

    destination_container = destination_spec["containers"][0]
    destination_mounts = destination_container.setdefault("volumeMounts", [])
    existing_mount_names = {mount.get("name") for mount in destination_mounts}
    for mount in from_container.get("volumeMounts", []) or []:
        mount_name = mount.get("name")
        if mount_name not in existing_volume_names or mount_name in existing_mount_names:
            continue
        destination_mounts.append(copy.deepcopy(mount))
        existing_mount_names.add(mount_name)


def _merge_env_lists(*env_lists: list[dict[str, str]] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    for env_list in env_lists:
        if env_list is None:
            continue
        for env_var in env_list:
            merged[env_var["name"]] = env_var["value"]
    return merged


def _append_value_from_envs(
    destination_container: dict[str, Any], source_container: dict[str, Any], allowed_names: set[str]
) -> None:
    existing = {env.get("name") for env in destination_container.get("env", []) or []}
    for env_var in source_container.get("env", []) or []:
        name = env_var.get("name")
        if name in existing or name not in allowed_names:
            continue
        if "valueFrom" in env_var:
            destination_container.setdefault("env", []).append(copy.deepcopy(env_var))
            existing.add(name)


def create_server_deployment_spec(
    metadata: dict[str, Any],
    spec: dict[str, Any],
    xavierconfig: dict[str, Any],
    stage: str,
    obj: dict[str, Any],
    *,
    deployment_name: str | None = None,
    server_selector: str | None = None,
    node_selector: dict[str, str] | object | None = _NODE_SELECTOR_UNSET,
) -> dict[str, Any] | None:
    if getparam(xavierconfig, stage, "noserverdeployment") is True:
        return None

    xavier_container = get_xavier_container(spec)
    if xavier_container is None:
        return None

    serverimage = getparam(xavierconfig, stage, "serverimage") or xavier_container.get("image")
    if not serverimage:
        return None

    replicas = getparam(xavierconfig, stage, "serverreplicas") or 1
    deployment_name = deployment_name or _deployment_name(metadata, stage)
    server_selector = server_selector or _server_selector_value(metadata, stage)
    app_label = _app_label(deployment_name)
    namespace = metadata.get("namespace", "default")
    network_policy_enabled = xavierconfig.get("networkPolicy", True) is True
    allowed_cidrs = xavierconfig.get("networkPolicyAllowedCidrs") or []
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": deployment_name,
            "namespace": namespace,
            "labels": {
                "app": app_label,
                XAVIER_DEPLOYMENT_LABEL: "true",
                XAVIER_NETWORK_POLICY_LABEL: str(network_policy_enabled).lower(),
            },
        },
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": app_label}},
            "template": {
                "metadata": {
                    "labels": {
                        "app": app_label,
                        SERVER_SELECTOR_LABEL: server_selector,
                    }
                },
                "spec": {
                    "terminationGracePeriodSeconds": 0,
                    "containers": [
                        {
                            "name": "remote-server",
                            "image": serverimage,
                            "command": ["python3", "-m", "remoter.autoremote"],
                            "readinessProbe": copy.deepcopy(READINESS_PROBE),
                        }
                    ],
                },
            },
        },
    }

    if spec.get("serviceAccountName"):
        deployment["spec"]["template"]["spec"]["serviceAccountName"] = spec["serviceAccountName"]
    if spec.get("imagePullSecrets"):
        deployment["spec"]["template"]["spec"]["imagePullSecrets"] = copy.deepcopy(spec["imagePullSecrets"])
    if spec.get("runtimeClassName"):
        deployment["spec"]["template"]["spec"]["runtimeClassName"] = spec["runtimeClassName"]

    copy_allowed_volumes_and_mounts(deployment["spec"]["template"]["spec"], spec, xavier_container)

    container = deployment["spec"]["template"]["spec"]["containers"][0]
    encryption_enabled = xavierconfig.get("encryption", xavierconfig.get("tls", False) is not True) is True
    secret_name = encryption_secret_name(obj)
    client_encryption_enabled = has_encryption_secret_mount(spec, xavier_container, secret_name)
    if encryption_enabled != client_encryption_enabled:
        raise XavierConfigError(
            "the encryption setting does not match the admitted client workload; recreate the workload "
            "after changing encryption"
        )
    if encryption_enabled:
        add_encryption_secret_volume(deployment["spec"]["template"]["spec"], secret_name)
        add_encryption_secret_mount(container)
    tls_enabled = xavierconfig.get("tls", False) is True
    tls_name = tls_secret_name(obj)
    if tls_enabled != has_tls_secret_mount(spec, xavier_container, tls_name):
        raise XavierConfigError(
            "the tls setting does not match the admitted client workload; recreate the workload after changing tls"
        )
    if tls_enabled:
        # the server presents the same workload identity its client holds; both chain to the controller CA
        add_tls_secret_volume(deployment["spec"]["template"]["spec"], tls_name)
        add_tls_secret_mount(container)
    if "imagePullPolicy" in xavier_container:
        container["imagePullPolicy"] = xavier_container["imagePullPolicy"]
    # the client's env is not trusted by default -- forwarding everything (including
    # hardcoded credentials) to a separately specified server image/node would
    # violate least privilege, so only offload-protocol fields and explicitly
    # allow-listed names (remoteableenv) transfer
    allowed_env_names = set(getparam(xavierconfig, stage, "remoteableenv") or []) | _PROTOCOL_ENV_NAMES
    env_dict = {name: value for name, value in env_vars_to_dict(xavier_container).items() if name in allowed_env_names}
    env_dict.update(_merge_env_lists(xavierconfig.get("env"), getparam(xavierconfig, stage, "env")))
    env_dict.update(
        {
            "SERVER": "true",
            "DEPLOYMENT_NAME": deployment_name,
            "STAGE_NAME": stage,
            "WRITE_READY_MESSAGE": "/ready.txt:Server ready",
            "REMOTER_CONFIG": REMOTE_CONFIG_PATH,
        }
    )
    if encryption_enabled:
        env_dict["REMOTER_KEY_FILE"] = REMOTER_KEY_PATH
    if tls_enabled:
        env_dict.update(REMOTER_TLS_ENV)
    if env_dict.get("PERCLIENTSERVERLABEL") == "unknown":
        # recompute rather than strip "-{stage}" off deployment_name: once
        # _deployment_name truncates+hashes for length, that suffix isn't there
        base_server_selector = _server_selector_value(metadata, "")
        env_dict["PERCLIENTSERVERLABEL"] = f"{serverlabelkey()}={base_server_selector}"
    container["env"] = [{"name": name, "value": value} for name, value in env_dict.items()]
    _append_value_from_envs(container, xavier_container, allowed_env_names)

    if allowed_cidrs:
        deployment["metadata"]["annotations"] = {XAVIER_NETWORK_POLICY_CIDRS_ANNOTATION: ",".join(allowed_cidrs)}

    if node_selector is _NODE_SELECTOR_UNSET:
        node_selector = getparam(xavierconfig, stage, "nodeSelector")
        if isinstance(node_selector, list):
            raise XavierConfigError("nodeSelector lists require server deployment fan-out")
    if node_selector is not None:
        deployment["spec"]["template"]["spec"]["nodeSelector"] = copy.deepcopy(node_selector)

    resources = getparam(xavierconfig, stage, "resources")
    if resources is not None:
        container["resources"] = copy.deepcopy(resources)

    security_context = getparam(xavierconfig, stage, "securityContext")
    if security_context is not None:
        container["securityContext"] = copy.deepcopy(security_context)

    if getparam(xavierconfig, stage, "placement") == PLACEMENT_ORCHESTRATED:
        if not tls_enabled:
            raise XavierConfigError(
                "placement: orchestrated needs tls: true; a client's sessions may land on any server"
            )
        make_placement_front(deployment, metadata, obj, stage)

    if getparam(xavierconfig, stage, "shareable") is True:
        if not tls_enabled:
            raise XavierConfigError(
                "a shareable server needs tls: true; key-based encryption binds the key to one workload"
            )
        own = shared_server_resource_names(deployment_name)
        pod_spec = deployment["spec"]["template"]["spec"]
        pod_spec["serviceAccountName"] = own["serviceaccount"]
        for volume in pod_spec.get("volumes", []) or []:
            if volume.get("name") == XAVIER_CONFIG_VOLUME_NAME and "configMap" in volume:
                volume["configMap"]["name"] = own["configmap"]
            if volume.get("name") == REMOTER_TLS_VOLUME_NAME and "secret" in volume:
                volume["secret"]["secretName"] = own["tls"]
        deployment["metadata"]["labels"][XAVIER_SHAREABLE_LABEL] = "true"

    add_owner_reference(deployment, obj)
    _canonicalize_pod_template(deployment["spec"]["template"]["spec"])
    return deployment


def orchestrator_url() -> str:
    configured = os.environ.get(ORCHESTRATOR_URL_ENV, "").strip()
    if configured:
        return configured
    return f"http://{ORCHESTRATOR_SERVICE}.{controller_namespace()}.svc:{ORCHESTRATOR_PORT}"


def make_placement_front(deployment: dict[str, Any], metadata: dict[str, Any], obj: dict[str, Any], stage: str) -> None:
    """Turn a stage's server Deployment into its placement front.

    The front keeps the server's image, config, identity, and routing label, so
    clients reach it exactly as they would the server, but loads nothing: one
    replica, no resources, no GPU.
    """
    deployment["spec"]["replicas"] = 1
    deployment["metadata"]["labels"][XAVIER_PLACEMENT_FRONT_LABEL] = "true"
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    container.pop("resources", None)
    env = [item for item in container.get("env", []) if item.get("name") not in _GPU_ENV_NAMES]
    workload = f"{metadata.get('namespace', 'default')}/{obj.get('kind', '')}/{metadata.get('name', '')}"
    env += [
        {"name": "REMOTER_DISPATCH_HOOK", "value": PLACEMENT_FRONT_HOOK},
        {"name": ORCHESTRATOR_URL_ENV, "value": orchestrator_url()},
        {"name": "XAVIER_PLACEMENT_WORKLOAD", "value": workload},
        {"name": "XAVIER_PLACEMENT_STAGE", "value": stage},
        {"name": "XAVIER_ORCHESTRATOR_TOKEN_FILE", "value": f"{ORCHESTRATOR_TOKEN_DIR}/token"},
    ]
    container["env"] = env
    # a short-lived token bound to this pod; the kubelet refreshes the file before it expires
    pod_spec = deployment["spec"]["template"]["spec"]
    pod_spec.setdefault("volumes", []).append(
        {
            "name": ORCHESTRATOR_TOKEN_VOLUME,
            "projected": {
                "sources": [
                    {
                        "serviceAccountToken": {
                            "audience": ORCHESTRATOR_TOKEN_AUDIENCE,
                            "expirationSeconds": ORCHESTRATOR_TOKEN_SECONDS,
                            "path": "token",
                        }
                    }
                ]
            },
        }
    )
    container.setdefault("volumeMounts", []).append(
        {"name": ORCHESTRATOR_TOKEN_VOLUME, "mountPath": ORCHESTRATOR_TOKEN_DIR, "readOnly": True}
    )


def _canonicalize_pod_template(pod_spec: dict[str, Any]) -> None:
    """Order volumes and mounts by name so re-rendering never changes the template hash.

    Admission and reconciliation assemble the same volumes in different orders;
    without a fixed order every controller restart produced a new pod-template
    hash, rolled the server Deployment, and killed the sessions it hosted.
    """
    volumes = pod_spec.get("volumes")
    if isinstance(volumes, list):
        volumes.sort(key=lambda item: str(item.get("name", "")))
    for container in _all_containers(pod_spec):
        mounts = container.get("volumeMounts")
        if isinstance(mounts, list):
            mounts.sort(key=lambda item: str(item.get("name", "")))


def build_stage_server_deployments(
    metadata: dict[str, Any],
    spec: dict[str, Any],
    xavierconfig: dict[str, Any],
    stage: str,
    obj: dict[str, Any],
) -> dict[str, dict[str, Any] | None]:
    base_name = _deployment_name(metadata, stage)
    server_selector = _server_selector_value(metadata, stage)
    node_selector = getparam(xavierconfig, stage, "nodeSelector")
    selectors = node_selector if isinstance(node_selector, list) else [node_selector]
    if getparam(xavierconfig, stage, "noserverdeployment") is True:
        return {base_name: None}

    deployments: dict[str, dict[str, Any] | None] = {}
    for selector in selectors:
        deployment_name = (
            _deployment_name(metadata, stage, _selector_suffix(selector))
            if isinstance(node_selector, list)
            else base_name
        )
        if deployment_name in deployments:
            raise XavierConfigError(f"nodeSelector entries generate the same Deployment name: {deployment_name}")
        deployments[deployment_name] = create_server_deployment_spec(
            metadata,
            spec,
            xavierconfig,
            stage,
            obj,
            deployment_name=deployment_name,
            server_selector=server_selector,
            node_selector=selector,
        )
    return deployments


def get_metadata_spec_parent(
    obj: dict[str, Any],
    apps_api: client.AppsV1Api,
    batch_api: client.BatchV1Api,
    core_api: client.CoreV1Api | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    del core_api
    if obj.get("kind") != "Pod":
        return None, None, None
    metadata = obj.get("metadata", {})
    labels = metadata.get("labels") or {}
    parent_name = labels.get(XAVIER_PARENT_NAME_LABEL)
    parent_kind = labels.get(XAVIER_PARENT_KIND_LABEL)
    if not parent_name or not parent_kind:
        return None, None, None
    namespace = metadata.get("namespace", "default")
    kind = str(parent_kind).lower()
    if kind == "deployment":
        parent_obj = apps_api.read_namespaced_deployment(name=parent_name, namespace=namespace)
    elif kind == "job":
        parent_obj = batch_api.read_namespaced_job(name=parent_name, namespace=namespace)
    elif kind == "statefulset":
        parent_obj = apps_api.read_namespaced_stateful_set(name=parent_name, namespace=namespace)
    else:
        return None, None, None
    return get_metadata_spec(kubernetes_object_to_dict(parent_obj), strict=True)


def merge_configmap_config(
    core_api: client.CoreV1Api,
    xaviercfg: dict[str, Any],
    namespace: str,
) -> dict[str, Any]:
    configmap = core_api.read_namespaced_config_map(name=xaviercfg["remoteablecm"], namespace=namespace)
    configmap_raw = configmap.data.get("remote.yaml", "{}") if configmap.data else "{}"
    configmap_cfg = validate_xavier_config(
        _safe_yaml_mapping(configmap_raw, source=f"ConfigMap {namespace}/{xaviercfg['remoteablecm']} remote.yaml"),
        source=f"ConfigMap {namespace}/{xaviercfg['remoteablecm']} remote.yaml",
        require_remoteablecm=False,
        materialize_default_stage=False,
    )
    merged = copy.deepcopy(configmap_cfg)
    for key, value in xaviercfg.items():
        if key != "remoteablecm":
            if key == "env":
                merged_env = _merge_env_lists(merged.get("env"), value)
                merged["env"] = [{"name": name, "value": env_value} for name, env_value in merged_env.items()]
            else:
                merged[key] = copy.deepcopy(value)
    merged["remoteablecm"] = xaviercfg["remoteablecm"]
    return validate_xavier_config(
        merged,
        source="merged xavier config",
        require_remoteablecm=True,
        require_execution_section=True,
    )


def _merge_desired_deployments(
    desired: dict[str, dict[str, Any] | None],
    additions: dict[str, dict[str, Any] | None],
) -> None:
    duplicate_names = set(desired) & set(additions)
    if duplicate_names:
        names = ", ".join(sorted(duplicate_names))
        raise XavierConfigError(f"Server deployment names collide: {names}")
    desired.update(additions)


def build_desired_server_deployments(
    obj: dict[str, Any],
    *,
    core_api: client.CoreV1Api,
    apps_api: client.AppsV1Api,
    batch_api: client.BatchV1Api,
) -> dict[str, dict[str, Any] | None]:
    desired: dict[str, dict[str, Any] | None] = {}
    metadata, spec, xaviercfg = get_metadata_spec(obj, strict=True)
    if (
        metadata is not None
        and spec is not None
        and xaviercfg is not None
        and not _is_parent_labeled_pod(metadata)
        and _is_fully_opted_root_workload(metadata, spec)
    ):
        xavierconfig = merge_configmap_config(core_api, xaviercfg, metadata.get("namespace", "default"))
        for stageobj in xavierconfig.get("serverstages", []):
            if stageobj.get("perclient", False) and obj.get("kind") != "Pod":
                continue
            stage_name = stageobj.get("name", "")
            _merge_desired_deployments(
                desired,
                build_stage_server_deployments(metadata, spec, xavierconfig, stage_name, obj),
            )
    if obj.get("kind") == "Pod":
        _, _, parent_cfg = get_metadata_spec_parent(obj, apps_api, batch_api, core_api)
        if metadata is not None and spec is not None and parent_cfg is not None:
            xavierconfig = merge_configmap_config(core_api, parent_cfg, metadata.get("namespace", "default"))
            for stageobj in xavierconfig.get("serverstages", []):
                if not stageobj.get("perclient", False):
                    continue
                stage_name = stageobj.get("name", "")
                _merge_desired_deployments(
                    desired,
                    build_stage_server_deployments(metadata, spec, xavierconfig, stage_name, obj),
                )
    return desired


def owned_server_deployment_names(
    apps_api: client.AppsV1Api,
    *,
    namespace: str,
    owner_uid: str,
) -> set[str]:
    deployments = apps_api.list_namespaced_deployment(
        namespace=namespace,
        label_selector=f"{XAVIER_DEPLOYMENT_LABEL}=true",
    )
    names: set[str] = set()
    for item in deployments.items:
        deployment = kubernetes_object_to_dict(item)
        owner_references = deployment.get("metadata", {}).get("ownerReferences", []) or []
        if any(reference.get("uid") == owner_uid for reference in owner_references):
            name = deployment.get("metadata", {}).get("name")
            if isinstance(name, str):
                names.add(name)
    return names


def _normalize_deployment_for_compare(deployment_obj: Any) -> dict[str, Any]:
    deployment = kubernetes_object_to_dict(deployment_obj)
    metadata = deployment.setdefault("metadata", {})
    metadata.pop("creationTimestamp", None)
    metadata.pop("resourceVersion", None)
    metadata.pop("uid", None)
    metadata.pop("generation", None)
    metadata.pop("managedFields", None)
    deployment.pop("status", None)
    return deployment


def _is_subset(desired: Any, actual: Any) -> bool:
    """True if every key/value `desired` specifies is present with an equal value
    in `actual`. Kubernetes populates many fields we never set (spec.strategy,
    revisionHistoryLimit, progressDeadlineSeconds, restartPolicy, container
    terminationMessagePolicy, etc.); comparing for exact equality against the
    stored object would never match, forcing a patch -- and therefore a MODIFIED
    watch event that re-triggers reconciliation -- on every single pass.
    """
    if isinstance(desired, dict):
        return isinstance(actual, dict) and all(
            key in actual and _is_subset(value, actual[key]) for key, value in desired.items()
        )
    if isinstance(desired, list):
        return (
            isinstance(actual, list)
            and len(desired) == len(actual)
            and all(_is_subset(d, a) for d, a in zip(desired, actual, strict=True))
        )
    return desired == actual


def reconcile_named_server_deployment(
    apps_api: client.AppsV1Api,
    *,
    namespace: str,
    deployment_name: str,
    desired_spec: dict[str, Any] | None,
    owner_uid: str | None = None,
) -> str:
    try:
        existing = apps_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
    except client.exceptions.ApiException as exc:
        if exc.status != 404:
            raise
        if desired_spec is None:
            return "absent"
        apps_api.create_namespaced_deployment(namespace=namespace, body=desired_spec)
        return "created"

    existing_dict = kubernetes_object_to_dict(existing)
    if owner_uid is not None:
        metadata = existing_dict.get("metadata", {})
        labels = metadata.get("labels", {}) or {}
        owner_references = metadata.get("ownerReferences", []) or []
        managed = labels.get(XAVIER_DEPLOYMENT_LABEL) == "true"
        owned = any(reference.get("uid") == owner_uid for reference in owner_references)
        if not managed or not owned:
            raise XavierConfigError(
                f"Deployment {namespace}/{deployment_name} exists but is not owned by this workload"
            )

    if desired_spec is None:
        apps_api.delete_namespaced_deployment(name=deployment_name, namespace=namespace)
        return "deleted"

    desired_compare = _normalize_deployment_for_compare(desired_spec)
    existing_compare = _normalize_deployment_for_compare(existing)
    desired_owners = desired_compare.get("metadata", {}).pop("ownerReferences", None) or []
    existing_owners = existing_compare.get("metadata", {}).pop("ownerReferences", None) or []
    existing_owner_uids = {reference.get("uid") for reference in existing_owners}
    owners_present = all(reference.get("uid") in existing_owner_uids for reference in desired_owners)
    if owners_present and _is_subset(desired_compare, existing_compare):
        return "unchanged"
    if existing_owners:
        # a shared server keeps the owners other clients added; only add ours
        desired_spec = copy.deepcopy(desired_spec)
        merged = list(existing_owners) + [r for r in desired_owners if r.get("uid") not in existing_owner_uids]
        desired_spec.setdefault("metadata", {})["ownerReferences"] = merged
    apps_api.patch_namespaced_deployment(name=deployment_name, namespace=namespace, body=desired_spec)
    return "patched"


def _owner_reference_to(obj: dict[str, Any]) -> dict[str, Any]:
    metadata = obj.get("metadata", {})
    return {
        "apiVersion": _api_version_for_owner(obj),
        "kind": obj["kind"],
        "name": metadata["name"],
        "uid": metadata["uid"],
        "blockOwnerDeletion": True,
    }


def _create_or_update(create, read, patch, *, name: str, namespace: str, body: dict[str, Any], update: bool) -> str:
    """Create ``body``, or bring an existing object of this name in line with it.

    An existing object is touched only if it is one the controller made for the same
    owner (its labels and its owner reference): a user's object that happens to have
    the derived name is neither overwritten nor reused, and nor would it be deleted
    with the server through an owner reference added to it.
    """
    try:
        existing = read(name=name, namespace=namespace)
    except client.exceptions.ApiException as exc:
        if exc.status != 404:
            raise
        create(namespace=namespace, body=body)
        return "created"
    current = kubernetes_object_to_dict(existing)
    current_metadata = current.get("metadata", {}) or {}
    wanted_metadata = body["metadata"]
    labels = current_metadata.get("labels") or {}
    owner_uids = {reference.get("uid") for reference in current_metadata.get("ownerReferences", []) or []}
    if any(labels.get(key) != value for key, value in wanted_metadata.get("labels", {}).items()) or not owner_uids & {
        reference["uid"] for reference in wanted_metadata.get("ownerReferences", [])
    }:
        raise XavierConfigError(
            f"{body['kind']} {namespace}/{name} already exists and was not created by the controller for this server; "
            "rename or delete it"
        )
    if update:
        patch(name=name, namespace=namespace, body=body)
        return "patched"
    return "unchanged"


def reconcile_shared_server_resources(
    core_api: client.CoreV1Api,
    rbac_api: client.RbacAuthorizationV1Api,
    networking_api: client.NetworkingV1Api | None,
    *,
    namespace: str,
    deployment_name: str,
    creator: dict[str, Any],
    xaviercfg: dict[str, Any],
    apps_api: client.AppsV1Api,
) -> dict[str, str]:
    """Give a shareable server its own config, identity, and service account.

    Everything is owned by the server Deployment, so it lives exactly as long as the
    server does, however many of the clients that share it come and go. The config
    and identity start as copies of the creating client's.
    """
    deployment = kubernetes_object_to_dict(
        apps_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
    )
    deployment.setdefault("apiVersion", "apps/v1")
    deployment.setdefault("kind", "Deployment")
    if not deployment.get("metadata", {}).get("uid"):
        return {}  # not persisted yet; the next pass owns its resources to it
    owner = [_owner_reference_to(deployment)]
    own = shared_server_resource_names(deployment_name)
    labels = {XAVIER_DEPLOYMENT_LABEL: "true", XAVIER_SHAREABLE_LABEL: "true"}
    outcomes: dict[str, str] = {}

    source_cm = core_api.read_namespaced_config_map(name=xaviercfg["remoteablecm"], namespace=namespace)
    outcomes[own["configmap"]] = _create_or_update(
        core_api.create_namespaced_config_map,
        core_api.read_namespaced_config_map,
        core_api.patch_namespaced_config_map,
        name=own["configmap"],
        namespace=namespace,
        body={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": own["configmap"], "namespace": namespace, "labels": labels, "ownerReferences": owner},
            "data": dict(source_cm.data or {}),
        },
        update=True,
    )

    source_tls = _secret_data(core_api.read_namespaced_secret(name=tls_secret_name(creator), namespace=namespace))
    outcomes[own["tls"]] = _create_or_update(
        core_api.create_namespaced_secret,
        core_api.read_namespaced_secret,
        core_api.patch_namespaced_secret,
        name=own["tls"],
        namespace=namespace,
        body={
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "kubernetes.io/tls",
            "metadata": {"name": own["tls"], "namespace": namespace, "labels": labels, "ownerReferences": owner},
            "data": {key: base64.b64encode(value).decode("ascii") for key, value in source_tls.items()},
        },
        update=True,  # follows the creator's certificate when it is renewed
    )

    account = own["serviceaccount"]
    outcomes[f"serviceaccount/{account}"] = _create_or_update(
        core_api.create_namespaced_service_account,
        core_api.read_namespaced_service_account,
        core_api.patch_namespaced_service_account,
        name=account,
        namespace=namespace,
        body={
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": account, "namespace": namespace, "labels": labels, "ownerReferences": owner},
        },
        update=False,
    )
    # the server lists pods to find its sibling replicas for the session-cap cascade
    outcomes[f"role/{account}"] = _create_or_update(
        rbac_api.create_namespaced_role,
        rbac_api.read_namespaced_role,
        rbac_api.patch_namespaced_role,
        name=account,
        namespace=namespace,
        body={
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {"name": account, "namespace": namespace, "labels": labels, "ownerReferences": owner},
            "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]}],
        },
        update=False,
    )
    outcomes[f"rolebinding/{account}"] = _create_or_update(
        rbac_api.create_namespaced_role_binding,
        rbac_api.read_namespaced_role_binding,
        rbac_api.patch_namespaced_role_binding,
        name=account,
        namespace=namespace,
        body={
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": account, "namespace": namespace, "labels": labels, "ownerReferences": owner},
            "subjects": [{"kind": "ServiceAccount", "name": account, "namespace": namespace}],
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": account},
        },
        update=False,
    )
    if networking_api is not None:
        policy = create_server_network_policy_spec(deployment)
        if policy is not None:
            policy["metadata"]["ownerReferences"] = owner
            policy_name = policy["metadata"]["name"]
            outcomes[policy_name] = reconcile_named_network_policy(
                networking_api, namespace=namespace, policy_name=policy_name, desired_spec=policy
            )
    return outcomes


def shared_server_deployment_names(
    apps_api: client.AppsV1Api, *, namespace: str, workload: str, stage: str
) -> list[str]:
    """The server Deployments of ``workload``'s ``stage``: one, or one per nodeSelector entry."""
    selector = _server_selector_value({"name": workload}, stage)
    deployments = apps_api.list_namespaced_deployment(
        namespace=namespace, label_selector=f"{XAVIER_DEPLOYMENT_LABEL}=true"
    )
    names = []
    for item in deployments.items:
        template_metadata = getattr(getattr(getattr(item, "spec", None), "template", None), "metadata", None)
        template_labels = getattr(template_metadata, "labels", None) or {}
        if template_labels.get(SERVER_SELECTOR_LABEL) == selector:
            names.append(item.metadata.name)
    return sorted(names)


def join_shared_server(
    apps_api: client.AppsV1Api,
    *,
    namespace: str,
    deployment_name: str,
    client_obj: dict[str, Any],
) -> str:
    """Add a joining client to the owners of the server it shares."""
    try:
        existing = kubernetes_object_to_dict(
            apps_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
        )
    except client.exceptions.ApiException as exc:
        if exc.status != 404:
            raise
        # the creator has not started yet; the periodic relist retries
        return "waiting"
    metadata = existing.get("metadata", {})
    if metadata.get("deletionTimestamp"):
        # its last owner is gone; joining now would not keep it, and nothing recreates it
        logger.warning(
            "%s %s cannot join %s/%s: it is being deleted; recreate the workload that serves it",
            client_obj.get("kind"),
            client_obj.get("metadata", {}).get("name"),
            namespace,
            deployment_name,
        )
        return "deleting"
    if (metadata.get("labels") or {}).get(XAVIER_SHAREABLE_LABEL) != "true":
        # the client still reaches the server through SERVERLABEL, but the server keeps
        # depending on its creator and goes away with it, as before shareable servers
        logger.warning(
            "%s %s uses %s/%s, which is not shareable: it lives only as long as the workload that created it; "
            "set shareable on that workload's server stage to let joined clients keep it",
            client_obj.get("kind"),
            client_obj.get("metadata", {}).get("name"),
            namespace,
            deployment_name,
        )
        return "not-shareable"
    owners = metadata.get("ownerReferences", []) or []
    reference = _owner_reference_to(client_obj)
    if any(owner.get("uid") == reference["uid"] for owner in owners):
        return "joined"
    apps_api.patch_namespaced_deployment(
        name=deployment_name, namespace=namespace, body={"metadata": {"ownerReferences": [*owners, reference]}}
    )
    logger.info("%s %s joined shared server %s/%s", client_obj["kind"], reference["name"], namespace, deployment_name)
    return "joined"


def _network_policy_name(deployment_name: str) -> str:
    return _bounded_kubernetes_name(f"{deployment_name}-rpc")


def _server_remoter_port(deployment: dict[str, Any]) -> int:
    containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    if not containers:
        raise XavierConfigError("Generated server Deployment does not contain a container")
    raw_port = get_env_var(containers[0], "REMOTERPORT") or "9000"
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise XavierConfigError(f"REMOTERPORT must be an integer: {raw_port!r}") from exc
    if not 1 <= port <= 65535:
        raise XavierConfigError(f"REMOTERPORT must be between 1 and 65535: {port}")
    return port


def create_server_network_policy_spec(deployment: dict[str, Any]) -> dict[str, Any] | None:
    metadata = deployment.get("metadata", {})
    labels = metadata.get("labels", {}) or {}
    if labels.get(XAVIER_NETWORK_POLICY_LABEL) != "true":
        return None

    deployment_name = metadata["name"]
    namespace = metadata.get("namespace", "default")
    annotations = metadata.get("annotations", {}) or {}
    allowed_cidrs = [
        cidr.strip()
        for cidr in (annotations.get(XAVIER_NETWORK_POLICY_CIDRS_ANNOTATION) or "").split(",")
        if cidr.strip()
    ]
    policy = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": _network_policy_name(deployment_name),
            "namespace": namespace,
            "labels": {
                XAVIER_DEPLOYMENT_LABEL: "true",
                XAVIER_NETWORK_POLICY_LABEL: "true",
            },
        },
        "spec": {
            "podSelector": {"matchLabels": {"app": deployment_name}},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [{"podSelector": {}}] + [{"ipBlock": {"cidr": cidr}} for cidr in allowed_cidrs],
                    "ports": [
                        {"protocol": "TCP", "port": _server_remoter_port(deployment)},
                        {"protocol": "UDP", "port": _server_remoter_port(deployment)},
                    ],
                }
            ],
        },
    }
    owner_references = metadata.get("ownerReferences")
    if owner_references:
        policy["metadata"]["ownerReferences"] = copy.deepcopy(owner_references)
    return policy


def reconcile_named_network_policy(
    networking_api: client.NetworkingV1Api,
    *,
    namespace: str,
    policy_name: str,
    desired_spec: dict[str, Any] | None,
) -> str:
    try:
        existing = networking_api.read_namespaced_network_policy(name=policy_name, namespace=namespace)
    except client.exceptions.ApiException as exc:
        if exc.status != 404:
            raise
        if desired_spec is None:
            return "absent"
        networking_api.create_namespaced_network_policy(namespace=namespace, body=desired_spec)
        return "created"

    if desired_spec is None:
        networking_api.delete_namespaced_network_policy(name=policy_name, namespace=namespace)
        return "deleted"

    if _is_subset(_normalize_deployment_for_compare(desired_spec), _normalize_deployment_for_compare(existing)):
        return "unchanged"
    networking_api.patch_namespaced_network_policy(name=policy_name, namespace=namespace, body=desired_spec)
    return "patched"


def _create_encryption_secret_spec(secret_name: str, namespace: str, owner_obj: dict[str, Any]) -> dict[str, Any]:
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": secret_name,
            "namespace": namespace,
            "labels": {XAVIER_ENCRYPTION_SECRET_LABEL: "true"},
        },
        "type": "Opaque",
        "data": {REMOTER_KEY_DATA_NAME: base64.b64encode(secrets.token_bytes(32)).decode("ascii")},
    }
    add_owner_reference(secret, owner_obj)
    return secret


def controller_namespace() -> str:
    """Namespace the controller runs in: where the offload CA Secret lives."""
    configured = os.environ.get(CONTROLLER_NAMESPACE_ENV)
    if configured:
        return configured
    try:
        with open(SERVICE_ACCOUNT_NAMESPACE_FILE, encoding="utf-8") as file:
            found = file.read().strip()
            if found:
                return found
    except OSError:
        # not running in a pod: no service account namespace to read
        logger.debug("No service account namespace file; using the default namespace")
    return "default"


def _pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _cert_builder(subject: x509.Name, issuer: x509.Name, public_key: Any, days: int) -> x509.CertificateBuilder:
    now = dt.datetime.now(dt.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
    )


def generate_ca(common_name: str = "xavier-offload-ca") -> tuple[bytes, bytes]:
    """New EC P-256 certificate authority; returns (cert PEM, key PEM)."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    cert = (
        _cert_builder(name, name, key.public_key(), TLS_CA_DAYS)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        # Python 3.13+ verifies strictly (VERIFY_X509_STRICT): a CA needs its key identifier
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return _pem(cert), _key_pem(key)


def workload_certificate_days() -> int:
    raw = os.environ.get(TLS_CERT_DAYS_ENV, str(DEFAULT_TLS_CERT_DAYS))
    try:
        days = int(raw)
    except ValueError:
        days = 0
    if days < 2:
        raise XavierConfigError(f"{TLS_CERT_DAYS_ENV} must be a whole number of days, at least 2; got {raw!r}")
    return days


def workload_identity_uri(namespace: str, name: str) -> str:
    return f"{WORKLOAD_IDENTITY_URI_PREFIX}{namespace}/workload/{name}"


def _certificate_uris(cert: x509.Certificate) -> list[str]:
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return []
    return list(names.get_values_for_type(x509.UniformResourceIdentifier))


def certificate_needs_reissue(
    cert_pem: bytes, ca_cert_pem: bytes, bundled_ca_pem: bytes, namespace: str | None = None
) -> str | None:
    """Why a workload certificate should be issued again, or None while it is good.

    It is renewed once less than a third of its lifetime (at most 30 days) is left, so
    a workload restarted in that window picks up a fresh one; when it comes from
    another CA or carries an older copy of the CA; when it lacks the key identifiers
    strict verifiers (Python 3.13+) require; and when it does not name ``namespace``,
    which the runtime checks peers against.
    """
    cert = x509.load_pem_x509_certificate(cert_pem)
    ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)
    if bundled_ca_pem.strip() != ca_cert_pem.strip():
        return "the CA certificate changed"
    try:
        cert.verify_directly_issued_by(ca_cert)
    except (ValueError, TypeError, InvalidSignature):
        return "it was not issued by the current CA"
    try:
        cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)
    except x509.ExtensionNotFound:
        return "it has no authority key identifier"
    if namespace is not None and not any(
        uri.startswith(f"{WORKLOAD_IDENTITY_URI_PREFIX}{namespace}/") for uri in _certificate_uris(cert)
    ):
        return f"it does not name namespace {namespace}"
    lifetime = cert.not_valid_after_utc - cert.not_valid_before_utc
    renew_before = min(lifetime / 3, dt.timedelta(days=TLS_RENEW_BEFORE_MAX_DAYS))
    if cert.not_valid_after_utc - dt.datetime.now(dt.UTC) < renew_before:
        return f"it expires {cert.not_valid_after_utc:%Y-%m-%d}"
    return None


def issue_workload_certificate(
    ca_cert_pem: bytes, ca_key_pem: bytes, common_name: str, namespace: str
) -> tuple[bytes, bytes]:
    """Certificate for one workload, valid as server and as client; returns (cert PEM, key PEM).

    Its URI SAN names the namespace: peers in other namespaces refuse it, as it refuses them.
    """
    ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)
    ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    cert = (
        _cert_builder(subject, ca_cert.subject, key.public_key(), workload_certificate_days())
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        # Python 3.13+ verifies strictly (VERIFY_X509_STRICT) and wants both key identifiers
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_agreement=True,
                key_cert_sign=False,
                crl_sign=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(common_name),
                    x509.UniformResourceIdentifier(workload_identity_uri(namespace, common_name)),
                ]
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return _pem(cert), _key_pem(key)


def _secret_data(secret_obj: Any) -> dict[str, bytes]:
    secret = kubernetes_object_to_dict(secret_obj)
    decoded: dict[str, bytes] = {}
    for name, value in (secret.get("data") or {}).items():
        if not isinstance(value, str):
            raise XavierConfigError(f"Secret data {name!r} is not a string")
        try:
            decoded[name] = base64.b64decode(value, validate=True)
        except ValueError as exc:
            raise XavierConfigError(f"Secret data {name!r} is not valid base64") from exc
    return decoded


def tls_ca_namespace() -> str:
    """Where the offload CA Secret lives: ``XAVIER_TLS_CA_NAMESPACE``, else the controller's namespace.

    Whoever can read Secrets there can issue certificates every workload trusts, so a
    namespace only the controller and cluster administrators can read is best.
    """
    return os.environ.get(TLS_CA_NAMESPACE_ENV, "").strip() or controller_namespace()


def ensure_offload_ca(core_api: client.CoreV1Api) -> tuple[bytes, bytes]:
    """Return (cert PEM, key PEM) of the controller's CA, creating the Secret on first use.

    The CA key stays in its Secret (``tls_ca_namespace``); workloads receive only
    ``ca.crt`` next to their own certificate.
    """
    namespace = tls_ca_namespace()
    name = os.environ.get(TLS_CA_SECRET_NAME_ENV, DEFAULT_TLS_CA_SECRET_NAME)
    try:
        existing = core_api.read_namespaced_secret(name=name, namespace=namespace)
    except client.exceptions.ApiException as exc:
        if exc.status != 404:
            raise
        cert_pem, key_pem = generate_ca()
        try:
            core_api.create_namespaced_secret(
                namespace=namespace,
                body={
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {
                        "name": name,
                        "namespace": namespace,
                        "labels": {XAVIER_TLS_CA_SECRET_LABEL: "true"},
                    },
                    "type": "Opaque",
                    "data": {
                        REMOTER_TLS_CA_DATA_NAME: base64.b64encode(cert_pem).decode("ascii"),
                        REMOTER_TLS_KEY_DATA_NAME: base64.b64encode(key_pem).decode("ascii"),
                    },
                },
            )
        except client.exceptions.ApiException as create_exc:
            if create_exc.status != 409:
                raise
            # another controller replica created it first: use theirs
            existing = core_api.read_namespaced_secret(name=name, namespace=namespace)
        else:
            logger.info("Created the offload CA Secret in namespace %s", namespace)
            return cert_pem, key_pem
    data = _secret_data(existing)
    cert_pem, key_pem = data.get(REMOTER_TLS_CA_DATA_NAME), data.get(REMOTER_TLS_KEY_DATA_NAME)
    if not cert_pem or not key_pem:
        raise XavierConfigError(
            f"CA Secret {namespace}/{name} must contain {REMOTER_TLS_CA_DATA_NAME} and {REMOTER_TLS_KEY_DATA_NAME}"
        )
    return _store_upgraded_ca(core_api, namespace, name, cert_pem, key_pem), key_pem


def upgrade_existing_offload_ca(core_api: client.CoreV1Api) -> bool:
    """Add a subject key identifier to an existing CA certificate; never creates a CA.

    Runs at startup, so a CA an earlier controller made can sign off-cluster identities
    (issue_tls_identity.sh) before any ``tls: true`` workload is reconciled. Returns
    whether the certificate was upgraded.
    """
    namespace = tls_ca_namespace()
    name = os.environ.get(TLS_CA_SECRET_NAME_ENV, DEFAULT_TLS_CA_SECRET_NAME)
    try:
        existing = core_api.read_namespaced_secret(name=name, namespace=namespace)
    except client.exceptions.ApiException as exc:
        if exc.status == 404:
            return False
        raise
    data = _secret_data(existing)
    cert_pem, key_pem = data.get(REMOTER_TLS_CA_DATA_NAME), data.get(REMOTER_TLS_KEY_DATA_NAME)
    if not cert_pem or not key_pem:
        return False  # ensure_offload_ca reports it when a workload needs the CA
    return _store_upgraded_ca(core_api, namespace, name, cert_pem, key_pem) is not cert_pem


def _store_upgraded_ca(core_api: client.CoreV1Api, namespace: str, name: str, cert_pem: bytes, key_pem: bytes) -> bytes:
    """The CA certificate to use: ``cert_pem``, or its upgrade, written back to the Secret."""
    upgraded = upgrade_ca_certificate(cert_pem, key_pem)
    if upgraded is None:
        return cert_pem
    # same key and subject, so certificates it issued still verify; workloads get the
    # new copy as their certificates are renewed (certificate_needs_reissue)
    core_api.patch_namespaced_secret(
        name=name,
        namespace=namespace,
        body={"data": {REMOTER_TLS_CA_DATA_NAME: base64.b64encode(upgraded).decode("ascii")}},
    )
    logger.info("Added a subject key identifier to the offload CA certificate in namespace %s", namespace)
    return upgraded


def upgrade_ca_certificate(cert_pem: bytes, key_pem: bytes) -> bytes | None:
    """The CA certificate signed again with a subject key identifier, if it lacks one; else None.

    Earlier controllers made CAs without it, and strict verifiers (Python 3.13+) reject them.
    """
    cert = x509.load_pem_x509_certificate(cert_pem)
    try:
        cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
        return None
    except x509.ExtensionNotFound:
        pass
    key = serialization.load_pem_private_key(key_pem, password=None)
    builder = (
        x509.CertificateBuilder()
        .subject_name(cert.subject)
        .issuer_name(cert.issuer)
        .public_key(cert.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(cert.not_valid_before_utc)
        .not_valid_after(cert.not_valid_after_utc)
    )
    for extension in cert.extensions:
        builder = builder.add_extension(extension.value, extension.critical)
    builder = builder.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    return _pem(builder.sign(key, hashes.SHA256()))


def _create_tls_secret_spec(
    secret_name: str, namespace: str, owner_obj: dict[str, Any], ca_cert_pem: bytes, cert_pem: bytes, key_pem: bytes
) -> dict[str, Any]:
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": secret_name,
            "namespace": namespace,
            "labels": {XAVIER_TLS_SECRET_LABEL: "true"},
        },
        "type": "kubernetes.io/tls",
        "data": {
            REMOTER_TLS_CA_DATA_NAME: base64.b64encode(ca_cert_pem).decode("ascii"),
            REMOTER_TLS_CERT_DATA_NAME: base64.b64encode(cert_pem).decode("ascii"),
            REMOTER_TLS_KEY_DATA_NAME: base64.b64encode(key_pem).decode("ascii"),
        },
    }
    add_owner_reference(secret, owner_obj)
    return secret


def _validate_managed_tls_secret(secret_obj: Any, secret_name: str, owner_obj: dict[str, Any]) -> None:
    secret = kubernetes_object_to_dict(secret_obj)
    _validate_managed_encryption_secret_owner(secret, secret_name, owner_obj, label=XAVIER_TLS_SECRET_LABEL)
    data = _secret_data(secret)
    for name in (REMOTER_TLS_CA_DATA_NAME, REMOTER_TLS_CERT_DATA_NAME, REMOTER_TLS_KEY_DATA_NAME):
        if not data.get(name):
            raise XavierConfigError(f"Managed Secret {secret_name!r} does not contain {name}")
    try:
        x509.load_pem_x509_certificate(data[REMOTER_TLS_CERT_DATA_NAME])
    except ValueError as exc:
        raise XavierConfigError(f"Managed Secret {secret_name!r} contains an invalid certificate") from exc


def reconcile_tls_secret(
    core_api: client.CoreV1Api,
    *,
    namespace: str,
    secret_name: str,
    owner_obj: dict[str, Any],
    enabled: bool,
) -> str:
    try:
        existing = core_api.read_namespaced_secret(name=secret_name, namespace=namespace)
    except client.exceptions.ApiException as exc:
        if exc.status != 404:
            raise
        if not enabled:
            return "absent"
        ca_cert_pem, ca_key_pem = ensure_offload_ca(core_api)
        cert_pem, key_pem = issue_workload_certificate(
            ca_cert_pem, ca_key_pem, owner_obj["metadata"]["name"], namespace
        )
        core_api.create_namespaced_secret(
            namespace=namespace,
            body=_create_tls_secret_spec(secret_name, namespace, owner_obj, ca_cert_pem, cert_pem, key_pem),
        )
        return "created"

    if enabled:
        _validate_managed_tls_secret(existing, secret_name, owner_obj)
        data = _secret_data(existing)
        ca_cert_pem, ca_key_pem = ensure_offload_ca(core_api)
        reason = certificate_needs_reissue(
            data[REMOTER_TLS_CERT_DATA_NAME], ca_cert_pem, data[REMOTER_TLS_CA_DATA_NAME], namespace
        )
        if reason is None:
            return "unchanged"
        cert_pem, key_pem = issue_workload_certificate(
            ca_cert_pem, ca_key_pem, owner_obj["metadata"]["name"], namespace
        )
        renewed = _create_tls_secret_spec(secret_name, namespace, owner_obj, ca_cert_pem, cert_pem, key_pem)
        core_api.patch_namespaced_secret(name=secret_name, namespace=namespace, body={"data": renewed["data"]})
        # mounted Secrets update in place; the runtime reads its certificate when it starts
        # names the workload, not the Secret or what was read from it
        logger.info(
            "Renewed the TLS identity of %s %s/%s", owner_obj.get("kind"), namespace, owner_obj["metadata"]["name"]
        )
        return "renewed"
    secret = kubernetes_object_to_dict(existing)
    labels = (secret.get("metadata", {}) or {}).get("labels", {}) or {}
    if labels.get(XAVIER_TLS_SECRET_LABEL) != "true":
        return "absent"
    _validate_managed_encryption_secret_owner(secret, secret_name, owner_obj, label=XAVIER_TLS_SECRET_LABEL)
    core_api.delete_namespaced_secret(name=secret_name, namespace=namespace)
    return "deleted"


def _expected_owner_reference(owner_obj: dict[str, Any]) -> dict[str, str]:
    metadata = owner_obj.get("metadata", {}) or {}
    owner_reference = {
        "apiVersion": _api_version_for_owner(owner_obj),
        "kind": owner_obj.get("kind"),
        "name": metadata.get("name"),
        "uid": metadata.get("uid"),
    }
    if not all(isinstance(value, str) and value for value in owner_reference.values()):
        raise XavierConfigError("Encryption Secret owner must have apiVersion, kind, name, and uid")
    return owner_reference


def _validate_managed_encryption_secret_owner(
    secret: dict[str, Any],
    secret_name: str,
    owner_obj: dict[str, Any],
    *,
    label: str = XAVIER_ENCRYPTION_SECRET_LABEL,
) -> None:
    metadata = secret.get("metadata", {}) or {}
    labels = metadata.get("labels", {}) or {}
    if labels.get(label) != "true":
        raise XavierConfigError(
            f"Secret {secret_name!r} already exists and is not managed by the GPU offload controller"
        )
    expected_owner = _expected_owner_reference(owner_obj)
    owner_references = metadata.get("ownerReferences") or []
    if len(owner_references) != 1 or any(
        owner_references[0].get(field) != expected_value for field, expected_value in expected_owner.items()
    ):
        raise XavierConfigError(
            f"Managed Secret {secret_name!r} is not owned by "
            f"{expected_owner['kind']} {expected_owner['name']!r} with uid {expected_owner['uid']!r}"
        )


def _validate_managed_encryption_secret(
    secret_obj: Any,
    secret_name: str,
    owner_obj: dict[str, Any],
) -> None:
    secret = kubernetes_object_to_dict(secret_obj)
    _validate_managed_encryption_secret_owner(secret, secret_name, owner_obj)
    encoded_key = (secret.get("data") or {}).get(REMOTER_KEY_DATA_NAME)
    if not isinstance(encoded_key, str):
        raise XavierConfigError(f"Managed Secret {secret_name!r} does not contain key data")
    try:
        key = base64.b64decode(encoded_key, validate=True)
    except ValueError as exc:
        raise XavierConfigError(f"Managed Secret {secret_name!r} contains invalid key data") from exc
    if len(key) != 32:
        raise XavierConfigError(f"Managed Secret {secret_name!r} must contain a 32-byte key")


def reconcile_encryption_secret(
    core_api: client.CoreV1Api,
    *,
    namespace: str,
    secret_name: str,
    owner_obj: dict[str, Any],
    enabled: bool,
) -> str:
    try:
        existing = core_api.read_namespaced_secret(name=secret_name, namespace=namespace)
    except client.exceptions.ApiException as exc:
        if exc.status != 404:
            raise
        if not enabled:
            return "absent"
        core_api.create_namespaced_secret(
            namespace=namespace,
            body=_create_encryption_secret_spec(secret_name, namespace, owner_obj),
        )
        return "created"

    if enabled:
        _validate_managed_encryption_secret(existing, secret_name, owner_obj)
        return "unchanged"
    secret = kubernetes_object_to_dict(existing)
    labels = (secret.get("metadata", {}) or {}).get("labels", {}) or {}
    if labels.get(XAVIER_ENCRYPTION_SECRET_LABEL) != "true":
        return "absent"
    _validate_managed_encryption_secret_owner(secret, secret_name, owner_obj)
    core_api.delete_namespaced_secret(name=secret_name, namespace=namespace)
    return "deleted"


def _orphaned_server_deployment_names(
    apps_api: client.AppsV1Api,
    *,
    namespace: str,
    parent_name: str,
    parent_uid: str,
    desired_names: set[str],
) -> list[str]:
    """Names of previously-created server Deployments for `parent_name` that are no
    longer in `desired_names` -- e.g. because a stage was renamed or removed from
    serverstages. Without this, reconcile_object only ever touches the current
    desired set and an old server Deployment (and its GPU allocation) is never
    cleaned up while the parent workload still exists.

    Only a Deployment whose ownerReference actually points back to `parent_uid` is
    treated as an orphan: names are not unique across kinds, so an unrelated
    object (e.g. a Pod) can legally share a name with an opted-in Deployment that
    owns an active, in-use `<name>-remote-server*` Deployment.
    """
    if not parent_name or not parent_uid:
        return []
    prefix = f"{parent_name}-remote-server"
    existing = apps_api.list_namespaced_deployment(
        namespace=namespace,
        label_selector=f"{XAVIER_DEPLOYMENT_LABEL}=true",
    )
    orphans = []
    for item in existing.items:
        name = item.metadata.name
        if not name.startswith(prefix) or name in desired_names:
            continue
        owners = getattr(item.metadata, "owner_references", None) or []
        if any(getattr(owner, "uid", None) == parent_uid for owner in owners):
            orphans.append(name)
    return orphans


def release_shared_server(
    apps_api: client.AppsV1Api, *, namespace: str, deployment_name: str, owner_uid: str
) -> str | None:
    """Drop ``owner_uid`` from a server other clients also own, instead of deleting it.

    Returns None when the owner is the only one, and the caller deletes the server.
    """
    deployment = kubernetes_object_to_dict(
        apps_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
    )
    metadata = deployment.get("metadata", {})
    owners = metadata.get("ownerReferences", []) or []
    remaining = [owner for owner in owners if owner.get("uid") != owner_uid]
    if not remaining:
        return None
    # the resourceVersion test makes a concurrent join or release retry on the next pass
    # rather than lose an owner
    apps_api.patch_namespaced_deployment(
        name=deployment_name,
        namespace=namespace,
        body=[
            {"op": "test", "path": "/metadata/resourceVersion", "value": metadata.get("resourceVersion")},
            {"op": "replace", "path": "/metadata/ownerReferences", "value": remaining},
        ],
    )
    logger.info("Released shared server %s/%s; %d other owner(s) keep it", namespace, deployment_name, len(remaining))
    return "released"


def reconcile_object(
    obj: dict[str, Any],
    *,
    core_api: client.CoreV1Api,
    apps_api: client.AppsV1Api,
    batch_api: client.BatchV1Api,
    networking_api: client.NetworkingV1Api | None = None,
    rbac_api: client.RbacAuthorizationV1Api | None = None,
) -> dict[str, str]:
    if obj.get("kind") not in SUPPORTED_KINDS:
        return {}
    outcomes: dict[str, str] = {}
    xavierconfig: dict[str, Any] | None = None
    metadata, spec, xaviercfg = get_metadata_spec(obj, strict=True)
    is_opted_root = (
        metadata is not None
        and spec is not None
        and xaviercfg is not None
        and not _is_parent_labeled_pod(metadata)
        and _is_fully_opted_root_workload(metadata, spec)
    )
    if is_opted_root:
        namespace = metadata.get("namespace", "default")
        xavierconfig = merge_configmap_config(core_api, xaviercfg, namespace)
        tls_enabled = xavierconfig.get("tls", False) is True
        encryption_enabled = xavierconfig.get("encryption", not tls_enabled) is True
        xavier_container = get_xavier_container(spec)
        tls_name = tls_secret_name(obj)
        if tls_enabled != (xavier_container is not None and has_tls_secret_mount(spec, xavier_container, tls_name)):
            raise XavierConfigError(
                "the tls setting does not match the admitted client workload; recreate the workload after changing tls"
            )
        tls_outcome = reconcile_tls_secret(
            core_api, namespace=namespace, secret_name=tls_name, owner_obj=obj, enabled=tls_enabled
        )
        if tls_outcome != "absent":
            outcomes[tls_name] = tls_outcome
        secret_name = encryption_secret_name(obj)
        client_encryption_enabled = xavier_container is not None and has_encryption_secret_mount(
            spec, xavier_container, secret_name
        )
        if encryption_enabled != client_encryption_enabled:
            raise XavierConfigError(
                "the encryption setting does not match the admitted client workload; recreate the workload "
                "after changing encryption"
            )
        secret_outcome = reconcile_encryption_secret(
            core_api,
            namespace=namespace,
            secret_name=secret_name,
            owner_obj=obj,
            enabled=encryption_enabled,
        )
        if secret_outcome != "absent":
            outcomes[secret_name] = secret_outcome

        # a client joining another workload's shareable server becomes one of its owners
        for stageobj in xavierconfig.get("serverstages", []):
            joined = stageobj.get("sharedworkload")
            if joined:
                stage_name = stageobj.get("name", "")
                shared_names = shared_server_deployment_names(
                    apps_api, namespace=namespace, workload=joined, stage=stage_name
                )
                if not shared_names:
                    # the creator has not started yet; the periodic relist retries
                    outcomes[f"join/{_deployment_name({'name': joined}, stage_name)}"] = "waiting"
                for shared_name in shared_names:
                    outcomes[f"join/{shared_name}"] = join_shared_server(
                        apps_api, namespace=namespace, deployment_name=shared_name, client_obj=obj
                    )

    desired_deployments = build_desired_server_deployments(
        obj,
        core_api=core_api,
        apps_api=apps_api,
        batch_api=batch_api,
    )
    namespace = obj.get("metadata", {}).get("namespace", "default")
    for deployment_name, desired_spec in desired_deployments.items():
        shareable = (
            desired_spec is not None
            and (desired_spec["metadata"].get("labels") or {}).get(XAVIER_SHAREABLE_LABEL) == "true"
        )
        if networking_api is not None and not shareable:
            policy_name = _network_policy_name(deployment_name)
            desired_policy = create_server_network_policy_spec(desired_spec) if desired_spec is not None else None
            policy_outcome = reconcile_named_network_policy(
                networking_api,
                namespace=namespace,
                policy_name=policy_name,
                desired_spec=desired_policy,
            )
            if policy_outcome != "absent":
                outcomes[policy_name] = policy_outcome
        outcomes[deployment_name] = reconcile_named_server_deployment(
            apps_api,
            namespace=namespace,
            deployment_name=deployment_name,
            desired_spec=desired_spec,
        )
        if shareable:
            if rbac_api is None or xavierconfig is None:
                raise XavierConfigError("shareable servers need the controller's RBAC client and the workload config")
            outcomes.update(
                reconcile_shared_server_resources(
                    core_api,
                    rbac_api,
                    networking_api,
                    namespace=namespace,
                    deployment_name=deployment_name,
                    creator=obj,
                    xaviercfg=xavierconfig,
                    apps_api=apps_api,
                )
            )

    # Orphan cleanup only makes sense -- and is only safe -- for an object that is
    # itself a fully opted-in root workload: that's the only case where this
    # object is the (sole) owner of a `<name>-remote-server*` family of
    # Deployments, and the only case where "no longer in serverstages" is a
    # meaningful signal at all.
    if is_opted_root:
        orphan_names = _orphaned_server_deployment_names(
            apps_api,
            namespace=namespace,
            parent_name=metadata.get("name", ""),
            parent_uid=metadata.get("uid", ""),
            desired_names=set(desired_deployments),
        )
        for deployment_name in orphan_names:
            released = release_shared_server(
                apps_api, namespace=namespace, deployment_name=deployment_name, owner_uid=metadata.get("uid", "")
            )
            if released is not None:
                outcomes[deployment_name] = released
                continue
            if networking_api is not None:
                policy_name = _network_policy_name(deployment_name)
                policy_outcome = reconcile_named_network_policy(
                    networking_api,
                    namespace=namespace,
                    policy_name=policy_name,
                    desired_spec=None,
                )
                if policy_outcome != "absent":
                    outcomes[policy_name] = policy_outcome
            outcomes[deployment_name] = reconcile_named_server_deployment(
                apps_api,
                namespace=namespace,
                deployment_name=deployment_name,
                desired_spec=None,
            )
    return outcomes


def _json_pointer_escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def create_json_patch(source: Any, target: Any, path: str = "") -> list[dict[str, Any]]:
    if source == target:
        return []
    if isinstance(source, dict) and isinstance(target, dict):
        patch: list[dict[str, Any]] = []
        source_keys = set(source)
        target_keys = set(target)
        for key in sorted(source_keys - target_keys):
            patch.append({"op": "remove", "path": f"{path}/{_json_pointer_escape(key)}"})
        for key in sorted(target_keys - source_keys):
            patch.append(
                {
                    "op": "add",
                    "path": f"{path}/{_json_pointer_escape(key)}",
                    "value": copy.deepcopy(target[key]),
                }
            )
        for key in sorted(source_keys & target_keys):
            patch.extend(create_json_patch(source[key], target[key], f"{path}/{_json_pointer_escape(key)}"))
        return patch
    if isinstance(source, list) and isinstance(target, list):
        return [{"op": "replace", "path": path or "/", "value": copy.deepcopy(target)}]
    return [{"op": "replace", "path": path or "/", "value": copy.deepcopy(target)}]


def admission_response(
    *,
    uid: str,
    allowed: bool,
    patch: list[dict[str, Any]] | None = None,
    status_message: str | None = None,
) -> dict[str, Any]:
    response: dict[str, Any] = {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "response": {
            "uid": uid,
            "allowed": allowed,
        },
    }
    if status_message is not None:
        response["response"]["status"] = {"message": status_message}
    if patch:
        patch_bytes = json.dumps(patch, separators=(",", ":")).encode("utf-8")
        response["response"]["patchType"] = "JSONPatch"
        response["response"]["patch"] = base64.b64encode(patch_bytes).decode("ascii")
    return response


class XavierAdmissionController:
    def __init__(
        self,
        *,
        core_api: client.CoreV1Api | None = None,
        apps_api: client.AppsV1Api | None = None,
        batch_api: client.BatchV1Api | None = None,
        networking_api: client.NetworkingV1Api | None = None,
        readiness_check: Callable[[], tuple[bool, str]] | None = None,
    ) -> None:
        self.core_api = core_api
        self.apps_api = apps_api
        self.batch_api = batch_api
        self.networking_api = networking_api
        # shares the core client's connection settings; only shareable servers use it
        self.rbac_api = (
            client.RbacAuthorizationV1Api(core_api.api_client) if isinstance(core_api, client.CoreV1Api) else None
        )
        self.readiness_check = readiness_check

    def readiness_status(self) -> tuple[bool, str]:
        if self.readiness_check is None:
            return True, "ready"
        try:
            return self.readiness_check()
        except Exception:
            logger.exception("Readiness check failed")
            return False, "readiness check failed"

    def handle_admission_review(self, review: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if review.get("apiVersion") != "admission.k8s.io/v1" or review.get("kind") != "AdmissionReview":
            return _json_error("Request must be an admission.k8s.io/v1 AdmissionReview", HTTPStatus.BAD_REQUEST)

        request = review.get("request")
        if not isinstance(request, dict):
            return _json_error("AdmissionReview.request is required", HTTPStatus.BAD_REQUEST)

        uid = request.get("uid")
        if not isinstance(uid, str) or not uid:
            return _json_error("AdmissionReview.request.uid is required", HTTPStatus.BAD_REQUEST)

        operation = request.get("operation")
        obj = request.get("object")
        if not isinstance(obj, dict):
            return HTTPStatus.OK, admission_response(
                uid=uid, allowed=False, status_message="AdmissionReview.request.object must be a JSON object"
            )
        if operation not in SUPPORTED_OPERATIONS:
            return HTTPStatus.OK, admission_response(uid=uid, allowed=True)

        kind = obj.get("kind")
        if kind not in SUPPORTED_KINDS:
            return HTTPStatus.OK, admission_response(uid=uid, allowed=True)

        metadata = obj.get("metadata") or {}
        if not _is_opted_root_workload(metadata) and not _is_parent_labeled_pod(metadata):
            return HTTPStatus.OK, admission_response(uid=uid, allowed=True)

        try:
            original = copy.deepcopy(obj)
            mutated = copy.deepcopy(obj)
            resolved_config = None
            metadata, _, xaviercfg = get_metadata_spec(mutated, strict=True)
            if (
                self.core_api is not None
                and metadata is not None
                and xaviercfg is not None
                and not _is_parent_labeled_pod(metadata)
            ):
                resolved_config = merge_configmap_config(
                    self.core_api,
                    xaviercfg,
                    metadata.get("namespace", "default"),
                )
            changed = DoMutate(mutated, original, strict=True, resolved_config=resolved_config)
        except XavierConfigError as exc:
            return HTTPStatus.OK, admission_response(uid=uid, allowed=False, status_message=str(exc))
        except Exception as exc:  # pragma: no cover - defensive path
            logger.exception("Unhandled mutation failure")
            return HTTPStatus.OK, admission_response(
                uid=uid, allowed=False, status_message=f"Unhandled mutation failure: {exc}"
            )

        if not changed:
            return HTTPStatus.OK, admission_response(uid=uid, allowed=True)

        patch = create_json_patch(original, mutated)
        return HTTPStatus.OK, admission_response(uid=uid, allowed=True, patch=patch)

    def reconcile_object(self, obj: dict[str, Any]) -> dict[str, str]:
        if self.core_api is None or self.apps_api is None or self.batch_api is None or self.networking_api is None:
            raise RuntimeError("Kubernetes clients are not configured for reconciliation")
        return reconcile_object(
            obj,
            core_api=self.core_api,
            apps_api=self.apps_api,
            batch_api=self.batch_api,
            networking_api=self.networking_api,
            rbac_api=self.rbac_api,
        )


class AdmissionHTTPRequestHandler(BaseHTTPRequestHandler):
    server_version = "gpu-offload-controller/1.0"

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        if path != "/readyz":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        ready, reason = self.server.controller.readiness_status()
        if ready:
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"status": "not ready", "reason": reason})

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/mutate":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length must be an integer"})
            return
        body = self.rfile.read(content_length)
        try:
            review = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Request body must be valid JSON: {exc}"})
            return
        status_code, payload = self.server.controller.handle_admission_review(review)
        self._send_json(status_code, payload)

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class AdmissionHTTPServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        controller: XavierAdmissionController,
        *,
        ssl_context: ssl.SSLContext | None,
    ) -> None:
        super().__init__(server_address, AdmissionHTTPRequestHandler)
        self.controller = controller
        if ssl_context is not None:
            self.socket = ssl_context.wrap_socket(self.socket, server_side=True)


def build_ssl_context(cert_file: str, key_file: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=cert_file, keyfile=key_file)
    return context


def load_kubernetes_clients(
    kubeconfig_path: str | None,
) -> tuple[client.CoreV1Api, client.AppsV1Api, client.BatchV1Api, client.NetworkingV1Api]:
    if kubeconfig_path:
        config.load_kube_config(config_file=kubeconfig_path)
    else:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
    return client.CoreV1Api(), client.AppsV1Api(), client.BatchV1Api(), client.NetworkingV1Api()


class ReconcileRuntime:
    _WORKER_KINDS = ("Pod", "Deployment", "Job", "StatefulSet")

    def __init__(
        self,
        controller: XavierAdmissionController,
        *,
        initial_sync_retry_delays: tuple[float, ...] = INITIAL_SYNC_RETRY_DELAYS,
        watch_retry_delays: tuple[float, ...] = WATCH_RETRY_DELAYS,
    ) -> None:
        self.controller = controller
        self.stop_event = threading.Event()
        self.threads: dict[str, threading.Thread] = {}
        self.initial_sync_complete = threading.Event()
        self.initial_sync_retry_delays = initial_sync_retry_delays
        self.watch_retry_delays = watch_retry_delays
        self.state_lock = threading.Lock()
        self.initial_sync_error: str | None = None
        self.worker_available: dict[str, bool] = {}

    def start(self) -> None:
        try:
            upgrade_existing_offload_ca(self.controller.core_api)
        except Exception:
            # not fatal: ensure_offload_ca upgrades it when a tls: true workload is reconciled
            logger.exception("Could not check the offload CA certificate at startup")
        attempt = 0
        while not self.stop_event.is_set():
            try:
                self.reconcile_existing_objects()
            except Exception as exc:
                with self.state_lock:
                    self.initial_sync_error = type(exc).__name__
                delay = self._retry_delay(self.initial_sync_retry_delays, attempt)
                attempt += 1
                logger.exception("Initial reconciliation failed; retrying in %.1f seconds", delay)
                if self.stop_event.wait(delay):
                    return
                continue
            with self.state_lock:
                self.initial_sync_error = None
            self.initial_sync_complete.set()
            break

        if self.stop_event.is_set():
            return
        for kind, list_fn in (
            ("Pod", self.controller.core_api.list_pod_for_all_namespaces),
            ("Deployment", self.controller.apps_api.list_deployment_for_all_namespaces),
            ("Job", self.controller.batch_api.list_job_for_all_namespaces),
            ("StatefulSet", self.controller.apps_api.list_stateful_set_for_all_namespaces),
        ):
            thread = threading.Thread(
                target=self._watch_kind,
                args=(kind, list_fn),
                name=f"reconcile-watch-{kind.lower()}",
                daemon=True,
            )
            with self.state_lock:
                self.threads[kind] = thread
                self.worker_available[kind] = True
            thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def readiness_status(self) -> tuple[bool, str]:
        if self.stop_event.is_set():
            return False, "reconciliation is stopping"
        if not self.initial_sync_complete.is_set():
            return False, "initial reconciliation is pending"
        with self.state_lock:
            missing = [kind for kind in self._WORKER_KINDS if kind not in self.threads]
            stopped = [kind for kind, thread in self.threads.items() if not thread.is_alive()]
            disconnected = [kind for kind, available in self.worker_available.items() if not available]
        unavailable = sorted(set(missing + stopped + disconnected))
        if unavailable:
            return False, f"reconciliation workers unavailable: {', '.join(unavailable)}"
        return True, "ready"

    @staticmethod
    def _retry_delay(delays: tuple[float, ...], attempt: int) -> float:
        if not delays:
            return 0.0
        return delays[min(attempt, len(delays) - 1)]

    def reconcile_existing_objects(self) -> None:
        for list_fn in (
            self.controller.core_api.list_pod_for_all_namespaces,
            self.controller.apps_api.list_deployment_for_all_namespaces,
            self.controller.batch_api.list_job_for_all_namespaces,
            self.controller.apps_api.list_stateful_set_for_all_namespaces,
        ):
            for item in list_fn().items:
                obj = kubernetes_object_to_dict(item)
                self._reconcile_obj(obj, raise_api_errors=True)

    def _watch_kind(self, kind: str, list_fn: Callable[..., Any]) -> None:
        attempt = 0
        # "0" starts a watch from the API server's watch cache instead of a quorum-read
        # version the cache may not have reached yet (on clusters where the cache lags etcd
        # that fails every attempt with "Too large resource version"). It also replays every
        # object as ADDED, so it is used only to start and after an error; each 30 s
        # restart otherwise resumes from the last version seen, replaying nothing.
        resource_version = "0"
        while not self.stop_event.is_set():
            watcher = watch.Watch()
            try:
                for event in watcher.stream(list_fn, timeout_seconds=30, resource_version=resource_version):
                    if self.stop_event.is_set():
                        watcher.stop()
                        break
                    obj = event.get("object")
                    if obj is None:
                        continue
                    event_type = event.get("type")
                    if event_type not in {"ADDED", "MODIFIED"}:
                        continue
                    obj_dict = kubernetes_object_to_dict(obj)
                    if obj_dict.get("metadata", {}).get("deletionTimestamp") is not None:
                        continue
                    with self.state_lock:
                        self.worker_available[kind] = True
                    self._reconcile_obj(obj_dict)
                with self.state_lock:
                    self.worker_available[kind] = True
                attempt = 0
                resource_version = watcher.resource_version or resource_version
            except Exception:  # pragma: no cover - defensive path around watch loops
                # an expired version (410) or a failed stream: start over from the cache
                resource_version = "0"
                with self.state_lock:
                    self.worker_available[kind] = False
                delay = self._retry_delay(self.watch_retry_delays, attempt)
                attempt += 1
                logger.exception("Watch for %s failed; restarting in %.1f seconds", kind, delay)
                if self.stop_event.wait(delay):
                    return

    def _reconcile_obj(self, obj: dict[str, Any], *, raise_api_errors: bool = False) -> None:
        try:
            self.controller.reconcile_object(obj)
        except XavierConfigError as exc:
            logger.warning(
                "Skipping reconcile for %s/%s: %s", obj.get("kind"), obj.get("metadata", {}).get("name"), exc
            )
        except client.exceptions.ApiException as exc:
            if raise_api_errors:
                raise
            logger.warning(
                "Kubernetes API error while reconciling %s/%s: %s",
                obj.get("kind"),
                obj.get("metadata", {}).get("name"),
                exc,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="GPU offload Xavier-compatible admission controller")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address for the admission server")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Admission server port")
    parser.add_argument("--cert-file", default=DEFAULT_TLS_CERT_PATH, help="TLS certificate path")
    parser.add_argument("--key-file", default=DEFAULT_TLS_KEY_PATH, help="TLS private key path")
    parser.add_argument("--kubeconfig", default=None, help="Optional kubeconfig path for out-of-cluster use")
    parser.add_argument(
        "--disable-reconcile", action="store_true", help="Run admission only without background reconciliation"
    )
    parser.add_argument("--disable-tls", action="store_true", help="Disable TLS for local debugging only")
    parser.add_argument("--log-level", default="INFO", help="Python logging level")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO), format="%(asctime)s %(levelname)s %(message)s"
    )

    core_api = apps_api = batch_api = networking_api = None
    runtime: ReconcileRuntime | None = None
    if not args.disable_reconcile:
        core_api, apps_api, batch_api, networking_api = load_kubernetes_clients(args.kubeconfig)
    controller = XavierAdmissionController(
        core_api=core_api,
        apps_api=apps_api,
        batch_api=batch_api,
        networking_api=networking_api,
    )
    if not args.disable_reconcile:
        runtime = ReconcileRuntime(controller)
        controller.readiness_check = runtime.readiness_status
        # Run the initial cluster-wide sync and watch loops in the background so the
        # webhook server below can start accepting requests immediately instead of
        # only after the sync completes -- otherwise Kubernetes can route admission
        # requests (or pass a readiness probe) to this Pod before anything is
        # actually listening for them.
        threading.Thread(target=runtime.start, name="reconcile-runtime", daemon=True).start()

    ssl_context = None if args.disable_tls else build_ssl_context(args.cert_file, args.key_file)
    server = AdmissionHTTPServer((args.host, args.port), controller, ssl_context=ssl_context)

    def _shutdown_handler(signum: int, frame: Any) -> None:
        del signum, frame
        server.shutdown()

    signal.signal(signal.SIGINT, _shutdown_handler)
    signal.signal(signal.SIGTERM, _shutdown_handler)

    try:
        server.serve_forever()
    finally:
        if runtime is not None:
            runtime.stop()
        server.server_close()


__all__ = [
    "READINESS_PROBE",
    "REMOTE_CONFIG_PATH",
    "AdmissionHTTPServer",
    "DoMutate",
    "XavierAdmissionController",
    "XavierConfigError",
    "admission_response",
    "build_desired_server_deployments",
    "create_json_patch",
    "create_server_deployment_spec",
    "create_server_network_policy_spec",
    "get_metadata_spec",
    "get_metadata_spec_parent",
    "getserverlabel",
    "merge_configmap_config",
    "reconcile_named_network_policy",
    "reconcile_named_server_deployment",
    "reconcile_object",
    "validate_xavier_config",
]


if __name__ == "__main__":
    main()
