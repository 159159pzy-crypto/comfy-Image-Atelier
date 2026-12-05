"""Probe or execute the installed NVIDIA effects without downloading any files."""
from __future__ import annotations

import argparse
import ctypes
import importlib.metadata
import importlib.util
import json
from pathlib import Path
import platform
import re
import sys
import sysconfig


def probe() -> dict:
    import torch
    gpu, identity, index = "", "", None
    count = torch.cuda.device_count() if torch.cuda.is_available() else 0
    if count:
        index = torch.cuda.current_device()
        properties = torch.cuda.get_device_properties(index)
        gpu = properties.name
        identity = str(getattr(properties, "uuid", None) or f"{index}:{gpu}:{properties.total_memory}")
        values = torch.tensor([3.0, 4.0], device=f"cuda:{index}", dtype=torch.float32)
        if values.square().sum().item() != 25.0:
            raise RuntimeError("The selected CUDA device failed a basic calculation")
    match = re.search(r"\bRTX\s*([345])\d{2,3}\b", gpu, re.I)
    try:
        vfx = importlib.metadata.version("nvidia-vfx")
    except importlib.metadata.PackageNotFoundError:
        vfx = ""
    vc = False
    if sys.platform == "win32":
        try:
            ctypes.WinDLL("vcruntime140.dll")
            ctypes.WinDLL("msvcp140.dll")
            vc = True
        except OSError:
            pass
    generation = "rtx" + match.group(1) + "0" if match else ""
    supported = sys.platform == "win32" and platform.machine().lower() in {"amd64", "x86_64"} and bool(generation)
    python_tag = f"cp{sys.version_info.major}{sys.version_info.minor}" + ("t" if sysconfig.get_config_var("Py_GIL_DISABLED") else "")
    return {"supported": supported, "generation": generation, "gpu": gpu, "deviceIdentity": identity, "deviceCount": count,
            "deviceIndex": index, "pythonTag": python_tag,
            "pythonVersion": platform.python_version(), "torchVersion": torch.__version__, "vfxVersion": vfx, "vcRuntime": vc}


def verify(dlss_root: Path | None, state_dir: Path | None, generation: str,
           features: tuple[str, ...] = ("nvidia", "dlss"), device_identity: str | None = None,
           torch_version: str | None = None, python_tag: str | None = None) -> dict:
    import torch
    result = probe()
    if (not result["supported"] or result["generation"] != generation
            or (device_identity is not None and result.get("deviceIdentity") != device_identity)):
        raise RuntimeError("NVIDIA device identity changed; check the installation again")
    if ((torch_version is not None and result.get("torchVersion") != torch_version)
            or (python_tag is not None and result.get("pythonTag") != python_tag)):
        raise RuntimeError("Python or PyTorch changed since the NVIDIA runtime check; check the installation again")
    outputs = {}
    if "nvidia" in features:
        outputs.update(verify_vsr(torch, result.get("deviceIndex")))
    if "dlss" in features:
        if dlss_root is None or state_dir is None:
            raise RuntimeError("DLSS node and state directories are required")
        outputs.update(verify_dlss(dlss_root, state_dir, generation))
    return {**result, "ready": True, "features": list(features), **outputs}


def verify_vsr(torch, device_index: int) -> dict:
    import nvvfx
    if nvvfx.__version__ != "0.1.0.1":
        raise RuntimeError("The installed NVIDIA VFX runtime does not match the installation plan")
    # Exercise the native SDK and its model assets. Import success alone is insufficient.
    with torch.cuda.device(device_index), nvvfx.VideoSuperRes(nvvfx.effects.QualityLevel.ULTRA) as effect:
        frame = torch.linspace(0.05, 0.95, 3 * 256 * 256, device=f"cuda:{device_index}").reshape(3, 256, 256).contiguous()
        effect.output_width = 512
        effect.output_height = 512
        effect.load()
        output = torch.from_dlpack(effect.run(frame).image).clone()
        if tuple(output.shape) != (3, 512, 512) or not torch.isfinite(output).all().item():
            raise RuntimeError("NVIDIA VFX smoke test returned an invalid image")
    del frame, output
    torch.cuda.empty_cache()
    return {"vfxOutput": [512, 512]}


def verify_dlss(dlss_root: Path, state_dir: Path, generation: str) -> dict:
    import numpy as np
    # Load only the backend; importing the node package would invoke its lazy downloader.
    spec = importlib.util.spec_from_file_location("anima_dlss_runtime_check", dlss_root / "dlss_engine.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    state_dir.mkdir(parents=True, exist_ok=True)
    engine.configure(str(dlss_root / "vendor/dlssnr_host.dll"), str(dlss_root / "vendor" / generation / "nvngx_dlssnr.dll"), str(state_dir / "dlss-check.log"))
    session = engine.Live(256, 256, {"preset": 1})
    try:
        rgba = np.full((256, 256, 4), 128, dtype=np.uint8)
        rgba[..., 3] = 255
        processed = session.process(rgba, reset=True)
        if processed is None or processed.shape != rgba.shape:
            raise RuntimeError("DLSS Feature 18 smoke test did not produce an image")
    finally:
        session.close()
    return {"dlssOutput": [256, 256]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--dlss-root", type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--generation", choices=("rtx30", "rtx40", "rtx50"))
    parser.add_argument("--device-identity")
    parser.add_argument("--torch-version")
    parser.add_argument("--python-tag")
    parser.add_argument("--features", nargs="+", choices=("nvidia", "dlss"), default=["nvidia", "dlss"])
    args = parser.parse_args()
    try:
        result = probe() if args.probe else verify(args.dlss_root, args.state_dir, args.generation, tuple(args.features),
                                                  args.device_identity, args.torch_version, args.python_tag)
    except Exception as error:
        print(json.dumps({"ready": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
