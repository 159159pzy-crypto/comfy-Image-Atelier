"""Shared wire contract. No Comfy, runtime or file access on import."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re

from .inspector import _relative_name

LOADER = "AtelierVerifiedUNETLoader"
CHECK = "AtelierCheckModelLoad"
SOURCE_SOCKET = "ATELIER_VERIFIED_WEIGHTS"
FORMATS = (".safetensors", ".sft")
WEIGHT_DTYPES = ("default", "fp8_e4m3fn", "fp8_e4m3fn_fast", "fp8_e5m2")
VERSION = 1


def validate_selection(unet_name: str, fingerprint: str) -> None:
    name = _relative_name(unet_name)
    if ":" in name or not name.casefold().endswith(FORMATS):
        raise ValueError("主模型核验只支持已注册的 safetensors 文件")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"v2:[0-9a-f]{64}", fingerprint):
        raise ValueError("主模型缺少当前文件指纹")


@dataclass(frozen=True)
class ModelTarget:
    """Current file selection, distinct from a model actually consumed at runtime."""
    unet_name: str
    fingerprint: str
    sha256: str

    def __post_init__(self):
        validate_selection(self.unet_name, self.fingerprint)
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("主模型缺少有效的内容摘要")

    def for_attempt(self, attempt_id: str) -> ModelAttempt:
        return ModelAttempt(self, attempt_id)

    def inputs(self, weight_dtype: str) -> dict:
        if weight_dtype not in WEIGHT_DTYPES:
            raise ValueError("主模型加载精度不支持")
        return {**asdict(self), "weight_dtype": weight_dtype}


@dataclass(frozen=True)
class ModelAttempt:
    target: ModelTarget
    attempt_id: str

    def __post_init__(self):
        value = self.attempt_id
        if not isinstance(value, str) or not value.strip() or len(value) > 128 or not value.isprintable():
            raise ValueError("缺少有效的模型核验尝试标识")

    def evidence(self, weight_dtype: str, source_id: str) -> dict:
        if not isinstance(source_id, str) or not re.fullmatch(r"[0-9a-f]{32}", source_id):
            raise ValueError("缺少实际加载来源标识")
        return {"version": VERSION, "scope": "attempt", "loader": LOADER, "check": CHECK,
                "attempt_id": self.attempt_id, "source_id": source_id, **self.target.inputs(weight_dtype)}


@dataclass(frozen=True)
class ModelReceipt:
    """Constructed by matching the check node's actual output to an expected attempt."""
    attempt: ModelAttempt
    weight_dtype: str
    source_id: str

    @classmethod
    def verified(cls, attempt: ModelAttempt, weight_dtype: str, output: dict) -> ModelReceipt:
        records = output.get("atelier_model_load") if isinstance(output, dict) else None
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
            raise ValueError("缺少唯一的主模型加载凭据")
        source_id = records[0].get("source_id")
        if records[0] != attempt.evidence(weight_dtype, source_id) or type(records[0]["version"]) is not int:
            raise ValueError("主模型加载凭据与本次尝试不匹配")
        return cls(attempt, weight_dtype, source_id)
