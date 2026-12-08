"""Utilities to convert class instances to plain dictionaries and back.

The produced dictionary embeds the fully qualified type name under the
``__type__`` key so the original object can be reconstructed later.
"""

from __future__ import annotations

import enum
import importlib
import uuid
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from pathlib import Path, PosixPath, PurePath, PurePosixPath, PureWindowsPath, WindowsPath
from threading import Lock
from types import GetSetDescriptorType, MemberDescriptorType
from typing import Any

from .safe_codec import CONFIGURED_LIMITS, CodecLimits, CodecLimitsError

TYPE_KEY = "__type__"
VALUE_KEY = "__value__"
TENSOR_KEY = "__tensor__"

_PRIMITIVES = (str, bytes, int, float, bool, uuid.UUID, type(None))
_NAME_TO_TYPE: dict[str, type[Any]] = {}
_TYPE_TO_NAME: dict[type[Any], str] = {}
_TYPE_TO_DECODER: dict[type[Any], Callable[[dict[str, Any]], Any]] = {}
_VALUE_DECODERS: dict[type[Any], Callable[[Any], Any]] = {
    date: date.fromisoformat,
    datetime: datetime.fromisoformat,
    tuple: tuple,
    set: set,
    frozenset: frozenset,
    Path: Path,
    PosixPath: PosixPath,
    WindowsPath: WindowsPath,
    PurePath: PurePath,
    PurePosixPath: PurePosixPath,
    PureWindowsPath: PureWindowsPath,
}
_UNAVAILABLE_TENSOR_DEVICES: dict[str, None] = {}
_UNAVAILABLE_TENSOR_DEVICES_LOCK = Lock()
_UNAVAILABLE_TENSOR_DEVICES_MAX_SIZE = 32


def _qualname(cls: type) -> str:
    return _TYPE_TO_NAME.get(cls, f"{cls.__module__}:{cls.__qualname__}")


def _register_wire_name(cls: type[Any], wire_name: str) -> None:
    module_name, separator, qualname = wire_name.partition(":")
    if not separator or not module_name or not qualname:
        raise ValueError("class2dict type name must use the format 'module:qualname'")
    registered_type = _NAME_TO_TYPE.get(wire_name)
    if registered_type is not None and registered_type is not cls:
        raise ValueError(f"class2dict type name {wire_name!r} is already registered")
    _NAME_TO_TYPE[wire_name] = cls


def register_type(
    cls: type[Any],
    *,
    name: str | None = None,
    decode_state: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Register a stable wire name for a class2dict-serialized type."""
    wire_name = name or _qualname(cls)
    registered_name = _TYPE_TO_NAME.get(cls)
    if registered_name is not None and registered_name != wire_name:
        raise ValueError(f"class {cls!r} is already registered as {registered_name!r}")

    _register_wire_name(cls, wire_name)
    _TYPE_TO_NAME[cls] = wire_name
    if decode_state is not None:
        _TYPE_TO_DECODER[cls] = decode_state


def register_type_alias(cls: type[Any], *, name: str) -> None:
    """Register a receiving wire name while preserving the class's encoding name."""
    if cls not in _TYPE_TO_NAME:
        raise ValueError(f"class {cls!r} must be registered before adding a wire alias")
    _register_wire_name(cls, name)


def registered_wire_type(wire_name: str) -> type[Any] | None:
    """The class a wire name decodes to, or None if it has none."""
    return _NAME_TO_TYPE.get(wire_name)


def _resolve(path: str) -> type[Any]:
    if not isinstance(path, str):
        raise TypeError("class2dict type name must be a string")
    registered_type = _NAME_TO_TYPE.get(path)
    if registered_type is not None:
        return registered_type
    raise TypeError(
        f"Cannot reconstruct unregistered class2dict type {path!r}; "
        "register it locally with remoter.register_class2dict_type(...)"
    )


def _get_torch() -> Any | None:
    try:
        return importlib.import_module("torch")
    except ModuleNotFoundError:
        return None


def _is_torch_tensor_type(cls: type[Any]) -> bool:
    return any(base.__module__ == "torch" and base.__name__ == "Tensor" for base in cls.__mro__)


def _is_tensor_device_unavailable(device: str) -> bool:
    with _UNAVAILABLE_TENSOR_DEVICES_LOCK:
        return device in _UNAVAILABLE_TENSOR_DEVICES


def _remember_unavailable_tensor_device(device: str) -> None:
    with _UNAVAILABLE_TENSOR_DEVICES_LOCK:
        _UNAVAILABLE_TENSOR_DEVICES[device] = None
        if len(_UNAVAILABLE_TENSOR_DEVICES) > _UNAVAILABLE_TENSOR_DEVICES_MAX_SIZE:
            del _UNAVAILABLE_TENSOR_DEVICES[next(iter(_UNAVAILABLE_TENSOR_DEVICES))]


def _tensor_byte_length(shape: list[int], itemsize: int, max_bytes_length: int) -> int:
    numel = 1
    for size in shape:
        numel *= size
    tensor_bytes = numel * itemsize
    if tensor_bytes > max_bytes_length:
        raise CodecLimitsError(f"tensor bytes {tensor_bytes} exceed max_bytes_length={max_bytes_length}")
    return tensor_bytes


def _tensor_to_dict(obj: Any) -> dict[str, Any] | None:
    if not _is_torch_tensor_type(type(obj)):
        return None
    torch = _get_torch()
    if torch is None or not isinstance(obj, torch.Tensor):
        return None
    if obj.layout != torch.strided:
        raise TypeError(f"Cannot serialize tensor with layout {obj.layout}; register an explicit adapter")

    contiguous = obj.detach().cpu().contiguous().reshape(-1)
    data = contiguous.view(torch.uint8).numpy().tobytes() if contiguous.numel() else b""
    return {
        TYPE_KEY: _qualname(type(obj)),
        TENSOR_KEY: {
            "data": data,
            "device": str(obj.device),
            "dtype": str(obj.dtype).removeprefix("torch."),
            "requires_grad": obj.requires_grad,
            "shape": list(obj.shape),
        },
    }


def _tensor_from_dict(target: type[Any], payload: Any, device: Any | None, limits: CodecLimits) -> Any:
    torch = _get_torch()
    if torch is None or not issubclass(target, torch.Tensor):
        raise TypeError(f"Cannot reconstruct tensor type {target!r}: PyTorch is not installed")
    if not isinstance(payload, dict):
        raise TypeError("Tensor payload must be a mapping")

    dtype_name = payload.get("dtype")
    dtype = getattr(torch, dtype_name, None) if isinstance(dtype_name, str) else None
    if not isinstance(dtype, torch.dtype):
        raise TypeError(f"Tensor payload has unsupported dtype {dtype_name!r}")

    shape = payload.get("shape")
    if not isinstance(shape, list) or not all(isinstance(size, int) and size >= 0 for size in shape):
        raise TypeError("Tensor payload shape must be a list of non-negative integers")
    data = payload.get("data")
    if not isinstance(data, bytes):
        raise TypeError("Tensor payload data must be bytes")
    expected_bytes = _tensor_byte_length(shape, dtype.itemsize, limits.max_bytes_length)
    if len(data) != expected_bytes:
        raise TypeError(f"Tensor payload data length {len(data)} does not match expected length {expected_bytes}")
    source_device = payload.get("device", "cpu")
    if not isinstance(source_device, str):
        raise TypeError("Tensor payload device must be a string")

    if data:  # noqa: SIM108 vendored from microsoft/xavier, not refactored
        tensor = torch.frombuffer(bytearray(data), dtype=dtype).reshape(shape)
    else:
        tensor = torch.empty(shape, dtype=dtype)
    target_device = device if device is not None else source_device
    if device is None and _is_tensor_device_unavailable(source_device):
        target_device = "cpu"
    try:
        tensor = tensor.to(target_device)
    except (AssertionError, RuntimeError, TypeError, ValueError):
        if device is not None or target_device == "cpu":
            raise
        _remember_unavailable_tensor_device(source_device)
        tensor = tensor.to("cpu")
    tensor.requires_grad_(bool(payload.get("requires_grad", False)))
    if target is torch.Tensor:
        return tensor
    return tensor.as_subclass(target)


def to_dict(obj: Any) -> Any:
    """Recursively convert ``obj`` into JSON friendly primitives."""
    if isinstance(obj, enum.Enum):
        return {TYPE_KEY: _qualname(type(obj)), VALUE_KEY: obj.value}
    if isinstance(obj, PurePath):
        return {TYPE_KEY: _qualname(type(obj)), VALUE_KEY: str(obj)}
    if isinstance(obj, _PRIMITIVES):
        return obj
    tensor_data = _tensor_to_dict(obj)
    if tensor_data is not None:
        return tensor_data
    if isinstance(obj, (datetime, date)):
        return {TYPE_KEY: _qualname(type(obj)), VALUE_KEY: obj.isoformat()}
    if isinstance(obj, (list, tuple, set)):
        items = [to_dict(item) for item in obj]
        if isinstance(obj, list):
            return items
        return {TYPE_KEY: _qualname(type(obj)), VALUE_KEY: items}
    if isinstance(obj, dict):
        return {key: to_dict(value) for key, value in obj.items()}

    if is_dataclass(obj):
        data = {f.name: to_dict(getattr(obj, f.name)) for f in fields(obj)}
    elif hasattr(obj, "__dict__"):
        data = {k: to_dict(v) for k, v in vars(obj).items()}
    elif hasattr(obj, "__slots__"):
        data = {name: to_dict(getattr(obj, name)) for name in obj.__slots__ if hasattr(obj, name)}
    else:
        raise TypeError(f"Cannot serialize object of type {type(obj)!r}")

    data[TYPE_KEY] = _qualname(type(obj))
    return data


def _restore_state(target: type[Any], payload: dict[str, Any]) -> Any:
    if any(not isinstance(key, str) or not key.isidentifier() or key.startswith("__") for key in payload):
        raise TypeError("class2dict state fields must be identifiers without a double-underscore prefix")
    if is_dataclass(target) and payload.keys() != {field.name for field in fields(target)}:
        raise TypeError("class2dict state must contain exactly the declared dataclass fields")

    descriptors = {}
    for base in reversed(target.__mro__):
        descriptors.update(vars(base))
    dict_descriptor = descriptors.get("__dict__")
    slots = {}
    for key in payload:
        descriptor = descriptors.get(key)
        if isinstance(descriptor, MemberDescriptorType):
            slots[key] = descriptor
        elif descriptor is not None and hasattr(type(descriptor), "__set__"):
            raise TypeError(f"class2dict state field {key!r} has a custom descriptor; register a state decoder")
        elif not isinstance(dict_descriptor, GetSetDescriptorType):
            raise TypeError(f"class2dict state field {key!r} has no storage; register a state decoder")
    instance = object.__new__(target)
    for key, value in payload.items():
        if key in slots:
            slots[key].__set__(instance, value)
        else:
            dict_descriptor.__get__(instance, target)[key] = value
    return instance


def _decode_tensor(payload: dict[str, Any], device: Any | None, limits: CodecLimits) -> Any:
    if payload.keys() != {TYPE_KEY, TENSOR_KEY}:
        raise TypeError("Tensor class2dict payload must contain only type and tensor fields")
    torch = _get_torch()
    if torch is None:
        raise TypeError("Cannot reconstruct torch:Tensor: PyTorch is not installed")
    return _tensor_from_dict(torch.Tensor, payload[TENSOR_KEY], device, limits)


# Fixed wire decoders are independent of the set of modules loaded by the peer.
_BUILTIN_DECODERS = {"torch:Tensor": _decode_tensor}
for _builtin_type in _VALUE_DECODERS:
    # Python 3.13 exposes path classes through pathlib._local.
    _module = "pathlib" if issubclass(_builtin_type, PurePath) else _builtin_type.__module__
    register_type(_builtin_type, name=f"{_module}:{_builtin_type.__qualname__}")


def from_dict(
    data: Any,
    cls: type | None = None,
    *,
    device: Any | None = None,
    limits: CodecLimits | None = None,
) -> Any:
    """Rebuild an object on ``device``, or use the source device with CPU fallback."""
    limits = limits or CONFIGURED_LIMITS
    if isinstance(data, _PRIMITIVES):
        return data
    if isinstance(data, list):
        return [from_dict(item, device=device, limits=limits) for item in data]
    if not isinstance(data, dict):
        return data

    if TYPE_KEY not in data and cls is None:
        return {key: from_dict(value, device=device, limits=limits) for key, value in data.items()}

    if cls is None:
        wire_name = data[TYPE_KEY]
        if not isinstance(wire_name, str):
            raise TypeError("class2dict type name must be a string")
        builtin_decoder = _BUILTIN_DECODERS.get(wire_name)
        if builtin_decoder is not None:
            return builtin_decoder(data, device, limits)
    target = cls if cls is not None else _resolve(data[TYPE_KEY])

    payload = {k: from_dict(v, device=device, limits=limits) for k, v in data.items() if k != TYPE_KEY}
    decoder = _TYPE_TO_DECODER.get(target)
    if decoder is not None:
        return decoder(payload)

    if TENSOR_KEY in data:
        if cls is not None:
            return _tensor_from_dict(target, data[TENSOR_KEY], device, limits)
        raise TypeError("Custom tensor types require an explicit state decoder")

    if VALUE_KEY in data:
        if payload.keys() != {VALUE_KEY}:
            raise TypeError("class2dict value payload must contain only a value field")
        value = payload[VALUE_KEY]
        if issubclass(target, enum.Enum):
            for member in target.__members__.values():
                if member.value == value:
                    return member
            raise TypeError(f"Unknown value for registered enum {target!r}")
        value_decoder = _VALUE_DECODERS.get(target)
        if value_decoder is None:
            raise TypeError(f"class2dict value type {target!r} requires an explicit state decoder")
        return value_decoder(value)

    if target in _VALUE_DECODERS or issubclass(target, enum.Enum):
        raise TypeError("class2dict value type requires a value field")
    return _restore_state(target, payload)


__all__ = ["TENSOR_KEY", "TYPE_KEY", "VALUE_KEY", "from_dict", "register_type", "register_type_alias", "to_dict"]
