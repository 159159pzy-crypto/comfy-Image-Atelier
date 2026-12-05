"""Selecting one effect must not require importing or executing the other."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


spec = importlib.util.spec_from_file_location("nvidia_feature_probe", Path(__file__).resolve().parents[1] / "launcher/scripts/check_nvidia_runtime.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_vsr_verification_does_not_require_dlss_paths_or_backend():
    with patch.dict(sys.modules, {"torch": SimpleNamespace()}), \
            patch.object(probe, "probe", return_value={"supported": True, "generation": "rtx40"}), \
            patch.object(probe, "verify_vsr", return_value={"vfxOutput": [512, 512]}) as vsr, \
            patch.object(probe, "verify_dlss", side_effect=AssertionError("DLSS must stay dormant")):
        result = probe.verify(None, None, "rtx40", ("nvidia",))
        assert result["ready"] and result["features"] == ["nvidia"]
        vsr.assert_called_once()


def test_dlss_verification_does_not_require_vfx_runtime(tmp_path):
    with patch.dict(sys.modules, {"torch": SimpleNamespace()}), \
            patch.object(probe, "probe", return_value={"supported": True, "generation": "rtx40"}), \
            patch.object(probe, "verify_dlss", return_value={"dlssOutput": [256, 256]}) as dlss, \
            patch.object(probe, "verify_vsr", side_effect=AssertionError("VFX must stay dormant")):
        result = probe.verify(tmp_path, tmp_path, "rtx40", ("dlss",))
        assert result["ready"] and result["features"] == ["dlss"]
        dlss.assert_called_once()


def test_probe_performs_a_real_operation_on_the_selected_logical_device():
    cuda = SimpleNamespace(is_available=lambda: True, device_count=lambda: 2, current_device=lambda: 1,
                           get_device_properties=Mock(return_value=SimpleNamespace(name="RTX 4060", uuid="selected-uuid")))
    values = Mock()
    values.square.return_value.sum.return_value.item.return_value = 25.0
    torch = SimpleNamespace(cuda=cuda, tensor=Mock(return_value=values), float32="float32", __version__="fixture")
    with patch.dict(sys.modules, {"torch": torch}):
        result = probe.probe()
        assert result["gpu"] == "RTX 4060" and result["deviceIdentity"] == "selected-uuid"
        assert result["deviceCount"] == 2 and result["deviceIndex"] == 1
        cuda.get_device_properties.assert_called_once_with(1)
        torch.tensor.assert_called_once_with([3.0, 4.0], device="cuda:1", dtype="float32")
        values.square.return_value.sum.return_value.item.return_value = 24.0
        with pytest.raises(RuntimeError, match="failed a basic calculation"):
            probe.probe()


def test_verify_rejects_a_different_gpu_of_the_same_generation():
    with patch.dict(sys.modules, {"torch": SimpleNamespace()}), \
            patch.object(probe, "probe", return_value={"supported": True, "generation": "rtx40", "deviceIdentity": "gpu-b"}), \
            patch.object(probe, "verify_vsr") as vsr, \
            pytest.raises(RuntimeError, match="device identity changed"):
        probe.verify(None, None, "rtx40", ("nvidia",), "gpu-a")
    vsr.assert_not_called()


@pytest.mark.parametrize("expected", [{"torch_version": "2.13.0+cu130"}, {"python_tag": "cp311"}])
def test_verify_rejects_changed_python_or_torch_before_native_processing(expected):
    runtime = {"supported": True, "generation": "rtx40", "deviceIdentity": "gpu", "torchVersion": "2.15.0+cu132", "pythonTag": "cp314"}
    with patch.dict(sys.modules, {"torch": SimpleNamespace()}), \
            patch.object(probe, "probe", return_value=runtime), \
            patch.object(probe, "verify_vsr") as vsr, \
            pytest.raises(RuntimeError, match="Python or PyTorch changed"):
        probe.verify(None, None, "rtx40", ("nvidia",), "gpu", **expected)
    vsr.assert_not_called()
