from __future__ import annotations

import inspect
import logging
import os
import re
import sys
from typing import Any

# use by sitecustomize.py
import yaml

from . import msgsock, msgtcp, msgzenoh, remoter, rmtclass, rmtconfigkube, tlsconfig, zenohauth
from .simplelog import initlog


def replaceenvvars(o):
    if isinstance(o, str):
        # replace ${VAR} with environment variable
        pattern = re.compile(r"\$\{([^}]+)\}")

        def replacer(match):
            var_name = match.group(1)
            return os.environ.get(var_name, match.group(0))

        return pattern.sub(replacer, o)
    elif isinstance(o, dict):
        return {replaceenvvars(k): replaceenvvars(v) for k, v in o.items()}
    elif isinstance(o, list):
        return [replaceenvvars(i) for i in o]
    elif isinstance(o, tuple):
        return tuple(replaceenvvars(i) for i in o)
    else:
        return o


def load_config(configpath) -> dict:
    try:
        with open(configpath, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
            if cfg is None:
                return {}
            cfg = replaceenvvars(cfg)
            logger.info(f"Loaded config from {configpath}: {cfg}", color="green")
            return cfg
    except Exception as e:
        logger.error(f"Failed to load config: {e}")
        return {}


def get_main_script_dir():
    """
    Returns the absolute directory path of the main script
    that started the Python process.
    """
    try:
        # sys.argv[0] is the path to the main script
        main_path = os.path.abspath(sys.argv[0])
        return os.path.dirname(main_path)
    except Exception as e:
        # Fallback if something goes wrong
        print(f"Error determining main script directory: {e}")
        return None


def importmodule(mod):
    try:
        return remoter.import_allowed_module(mod)
    except remoter.ModuleNotAllowedError:
        raise
    except Exception as e:
        # if module not found, try to import from main script directory
        main_script_dir = get_main_script_dir()
        if main_script_dir is not None:
            sys.path.insert(0, main_script_dir)
            try:
                return remoter.import_allowed_module(mod)
            except Exception as e2:
                logger.error(f"Failed to import module {mod} from main script directory {main_script_dir}: {e2}")
                raise e2
        else:
            logger.error(f"Failed to import module {mod} and could not determine main script directory: {e}")
            raise e


def allow_configured_modules(cfg: dict[str, Any]) -> None:
    raw_module_names = cfg.get("allowedmodules", [])
    if not isinstance(raw_module_names, list):
        raise ValueError("allowedmodules must be a list of module names")
    module_names: list[str] = []
    for index, module_name in enumerate(raw_module_names):
        if not isinstance(module_name, str) or not module_name:
            raise ValueError(f"allowedmodules[{index}] must be a non-empty string")
        module_names.append(module_name)

    target_paths: list[str] = []
    for config_key in ("remotefuncs", "remoteclasses"):
        entries = cfg.get(config_key, [])
        if not isinstance(entries, list):
            raise ValueError(f"{config_key} must be a list")
        for index, item in enumerate(entries):
            if not isinstance(item, dict):
                raise ValueError(f"{config_key}[{index}] must be a mapping")
            for target_path in item:
                if not isinstance(target_path, str) or not target_path:
                    raise ValueError(f"{config_key}[{index}] target must be a non-empty string")
                target_paths.append(target_path)

    stubs = cfg.get("stubs", {})
    if not isinstance(stubs, dict):
        raise ValueError("stubs must be a mapping")
    for stub_path, target_path in stubs.items():
        if not isinstance(stub_path, str) or not stub_path:
            raise ValueError("stub source targets must be non-empty strings")
        if not isinstance(target_path, str) or not target_path:
            raise ValueError(f"stub target for {stub_path!r} must be a non-empty string")
        target_paths.extend((stub_path, target_path))

    modules_to_allow = set(module_names)
    for target_path in target_paths:
        module_name, separator, _ = target_path.partition("/")
        if not separator or not module_name:
            raise ValueError(f"Remote target must include a module path: {target_path!r}")
        modules_to_allow.add(module_name)

    for module_name in modules_to_allow:
        remoter.allow_module(module_name)


def configure_transport_security(cfg: dict[str, Any]) -> bool:
    """Install mutual TLS on the TCP transport when the config asks for it; returns whether it did."""
    settings = tlsconfig.load_tls_settings(cfg)
    if settings is None:
        msgtcp.tls_client_context = None
        msgtcp.tls_server_context = None
        msgtcp.tls_peer_policy = None
        msgzenoh.identity = None
        return False
    msgtcp.tls_client_context = tlsconfig.client_context(settings)
    msgtcp.tls_server_context = tlsconfig.server_context(settings)
    msgtcp.tls_peer_policy = tlsconfig.peer_policy(settings)
    # Zenoh frames cross a router, so each Zenoh connection agrees on its own key with this identity
    msgzenoh.identity = zenohauth.Identity.from_files(settings.ca, settings.cert, settings.key)
    policy = msgtcp.tls_peer_policy
    accepted = sorted(policy.extra | {policy.namespace or "(none)"})
    peers = "any namespace" if policy.any_namespace else ", ".join(accepted)
    logger.info(
        f"Enabled mutual TLS (CA {settings.ca}, hostname verification {'on' if settings.verify_hostname else 'off'}, "
        f"peers from {peers})"
    )
    return True


def configure_message_encryption(cfg: dict[str, Any]) -> None:
    tls_enabled = configure_transport_security(cfg)
    # TLS already authenticates and encrypts the TCP stream; the shared-key AES-GCM layer stays
    # off unless the config asks for both explicitly (Zenoh connections get their own keys)
    encryption_enabled = cfg.get("encryption", not tls_enabled)
    if not isinstance(encryption_enabled, bool):
        raise ValueError("encryption must be a boolean")
    if not encryption_enabled:
        msgsock.msgkey = None
        return

    key_file = os.environ.get("REMOTER_KEY_FILE")
    if not key_file:
        raise RuntimeError("REMOTER_KEY_FILE is required when encryption is enabled")
    with open(key_file, "rb") as file:
        key = file.read()
    if len(key) != 32:
        raise ValueError(f"REMOTER_KEY_FILE must contain exactly 32 bytes: {key_file}")
    msgsock.msgkey = key
    logger.info("Enabled AES-GCM message encryption")


def apply_decorators_from_config(configpath) -> bool:
    logger.info(f"Applying remoter decorators from config file: {configpath}", color="cyan")
    cfg = load_config(configpath)
    allow_configured_modules(cfg)
    isserver = remoter.remoterparams["server"]

    # print(f"Command line exe: {sys.argv[0]}\n{sys.argv}")
    if len(sys.argv) > 0:
        exe_path = os.path.abspath(sys.argv[0])
        if "remotescripts" in cfg:
            found = False
            for script_pattern in cfg["remotescripts"]:
                if re.match(script_pattern, exe_path):
                    found = True
                    logger.info(f"Applying remoter decorators for script {exe_path} matching pattern {script_pattern}")
                    break
            if not found:
                logger.info(
                    f"Skipping remoter decorators for script {exe_path} -- no matching pattern in remotescripts"
                )
                return False

    # convert cfg('remotefuncs', []) to dict
    funcparams = {}
    for func in cfg.get("remotefuncs", []):
        for target_path, params in func.items():
            funcparams[target_path] = params

    # do functions first since some classes may have methods which are also decorated as remotetasks
    # and we want to make sure to use the remotetask version of the method when decorating the class
    for func in cfg.get("remotefuncs", []):
        for target_path, params in func.items():
            if isserver:  # noqa: SIM102 vendored from microsoft/xavier, not refactored
                if cfg.get("stubs", {}).get(target_path, None) is not None:
                    logger.info(
                        f"Using actual function path for stub {target_path} using {cfg['stubs'][target_path]}",
                        color="cyan",
                    )
                    target_path = cfg["stubs"][target_path]  # use actual function path instead of stub

            # module_path, _, attr_name = target_path.rpartition(".")
            module_path, class_name, attr_name = target_path.split("/")
            try:
                mod = importmodule(module_path)
                if class_name:
                    cls = getattr(mod, class_name)
                    target = getattr(cls, attr_name)
                else:
                    target = getattr(mod, attr_name)
            except Exception as e:
                logger.error(f"Failed to import {target_path} (module {module_path}): {e}", color="red")
                continue

            taskkey = params.get("taskkey", remoter.default_func_key(target))
            functype = params.get("functype", "threadpooltask")
            timeout = params.get("timeout", None)

            if inspect.isfunction(target):
                new_target = remoter.createRemotedTask(
                    target,
                    taskkey,
                    functype,
                    timeout=timeout,
                    callable_key=target_path,
                )
                if class_name:
                    setattr(cls, attr_name, new_target)
                else:
                    setattr(mod, attr_name, new_target)
                logger.info(
                    f"Decorated function {target_path} with remotetask (taskkey={taskkey}, functype={functype}, module={mod})",  # noqa: E501 vendored from microsoft/xavier, not refactored
                    color="cyan",
                )
                if "remoteloc" in params:
                    remoter.setfixedlocs({target_path: params["remoteloc"]})
                if params.get("singleinstance", False):
                    remoter.addsingleinstancefunc(target_path)
            else:
                logger.info(f"Skipped {target_path}: not a function")

    for cls in cfg.get("remoteclasses", []):
        for target_path, params in cls.items():
            if isserver:  # noqa: SIM102 vendored from microsoft/xavier, not refactored
                if cfg.get("stubs", {}).get(target_path, None) is not None:
                    logger.info(
                        f"Using actual class path for stub {target_path} using {cfg['stubs'][target_path]}",
                        color="cyan",
                    )
                    target_path = cfg["stubs"][target_path]  # use actual class path instead of stub
                    remoter.remoterclassparams[target_path] = params

            # module_path, _, attr_name = target_path.rpartition(".")
            module_path, attr_name = target_path.split("/", 1)
            try:
                mod = importmodule(module_path)
                target = getattr(mod, attr_name)
            except Exception as e:
                logger.error(f"Failed to import {target_path} (module {module_path}): {e}", color="red")
                continue

            if inspect.isclass(target):
                logger.info(f"Add to remoted classes {target_path} from module {mod}", color="cyan")
                remoter.addremotedclass(target)
                rmtclass.allowallfunctions(target, isserver)
                rmtclass.addsingleinstance(target, params)
            else:
                logger.info(f"Skipped {target_path}: not a class")

    if "stubs" in cfg and not isserver:
        logger.info("Setting stub classes from config: " + str(cfg["stubs"]))
        remoter.setstubclasses(cfg["stubs"])

    return True


logger = initlog("autoremote.log", logging.DEBUG, logging.INFO)


def start(serveronly=True):
    import os

    # print(traceback.format_stack()[0].strip()) # for debugging to see who called autoremote

    remoteconfig = os.environ.get("REMOTER_CONFIG", "remote.yaml")
    remoteconfig = os.path.abspath(remoteconfig)

    # check if remoteconfig is in writeable location, since other files have to be written in this location as well
    # if it is not in writeable location, use a temporary directory which can persist for lifetime of the process
    if not os.access(os.path.dirname(remoteconfig), os.W_OK):
        import tempfile

        tempdir = tempfile.mkdtemp()
        newremoteconfig = os.path.join(tempdir, os.path.basename(remoteconfig))
        logger.info(
            f"Remote config {remoteconfig} is not in a writeable location. Copying to temporary directory {newremoteconfig}"  # noqa: E501 vendored from microsoft/xavier, not refactored
        )
        import shutil

        shutil.copy(remoteconfig, newremoteconfig)
        remoteconfig = newremoteconfig

    cfg = load_config(remoteconfig)

    locconfigfile = cfg.get("configfile", os.environ.get("CONFIGFILE", None))
    if locconfigfile is not None and not os.path.exists(locconfigfile):
        # check for configfile in same dir as remoteconfigpath
        dir, fname = os.path.split(remoteconfig)  # noqa: RUF059 vendored from microsoft/xavier, not refactored
        locconfigfile = os.path.abspath(os.path.join(dir, locconfigfile))
    logger.info(f"Location Config file: {locconfigfile} -- Remote Task config file: {remoteconfig}")
    if cfg.get("configfromkube", False) or os.environ.get("CONFIGFROMKUBE", "false").lower() == "true":
        locconfigfile = os.path.abspath(
            os.path.join(os.path.dirname(remoteconfig), "rmtconfigkube.yaml")
        )  # override locconfigfile
        # now also initialize rmtconfigkube
        remoter.Remoter.waituntillocation = True
        if ":" in os.environ.get("WRITE_READY_MESSAGE", ""):
            file, msg = os.environ["WRITE_READY_MESSAGE"].split(":", 1)
            remoter.Remoter.writeToReadyFile = (file, msg)
        cfg, newremoteconfig = rmtconfigkube.rmtconfigkube_init(remoteconfig, locconfigfile)
    else:
        newremoteconfig = remoteconfig

    runtime_config = load_config(newremoteconfig)
    configure_message_encryption(runtime_config)
    remoter.setparams(runtime_config)
    remoted = apply_decorators_from_config(newremoteconfig)
    if remoted:
        remoter.initRemoter(
            cfg,
            cfg.get("host", os.environ.get("REMOTERHOST", "0.0.0.0")),
            cfg.get("port", int(os.environ.get("REMOTERPORT", "9000"))),
            cfg.get("remotersock", os.environ.get("REMOTERSOCK", None)),
            cfg.get("remoteloc", os.environ.get("REMOTELOC", None)),
            cfg.get("remoteport", int(os.environ.get("REMOTEPORT", 0))),
            False,
            locconfigfile,
            # kubeconfig already handled - needs to be done prior to remoteable so that decorators can be applied correctly  # noqa: E501 vendored from microsoft/xavier, not refactored
            None,
            serveronly,
        )


if __name__ == "__main__":
    start(True)
