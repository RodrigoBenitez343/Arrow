"""AI/gpu_probe.py: CPU-first placement, GPU only when the binary offers one.

Measured on the dev box: `llama-server --list-devices` reports
``Vulkan0: AMD Radeon(TM) Graphics (8085 MiB, 7680 MiB free)`` and
``Vulkan1: NVIDIA GeForce RTX 3090 (24540 MiB, 23771 MiB free)``.  Before this
the app asked for ``--gpu-layers 0 --device none`` on every start, so the
3090 sat idle.
"""

import os
import subprocess
import sys

import pytest

from AI import gpu_probe as gp

SAMPLE = """\
ggml_backend_load_all: loaded backend Vulkan
Available devices:
  Vulkan0: AMD Radeon(TM) Graphics (8085 MiB, 7680 MiB free)
  Vulkan1: NVIDIA GeForce RTX 3090 (24540 MiB, 23771 MiB free)
"""


@pytest.fixture(autouse=True)
def _gpu_env_clean(monkeypatch):
    """A LOOPER_GPU=0 left in the runner's shell must not decide these tests."""
    monkeypatch.delenv("LOOPER_GPU", raising=False)


def test_parse_reads_every_device_with_free_vram():
    devs = gp.parse(SAMPLE)
    assert [d["name"] for d in devs] == ["Vulkan0", "Vulkan1"]
    assert devs[1]["desc"] == "NVIDIA GeForce RTX 3090"
    assert (devs[1]["total_mib"], devs[1]["free_mib"]) == (24540, 23771)
    assert devs[1]["backend"] == "VULKAN"


def test_pick_takes_the_most_free_vram(monkeypatch):
    monkeypatch.setattr(gp, "devices", lambda exe, ttl=gp._TTL: gp.parse(SAMPLE))
    assert gp.pick("x")["name"] == "Vulkan1"   # the 3090, not the iGPU


def test_pick_cuda_beats_vulkan_on_the_same_card(monkeypatch):
    text = ("  Vulkan0: NVIDIA GeForce RTX 3090 (24540 MiB, 23000 MiB free)\n"
            "  CUDA0: NVIDIA GeForce RTX 3090 (24540 MiB, 23000 MiB free)\n")
    monkeypatch.setattr(gp, "devices", lambda exe, ttl=gp._TTL: gp.parse(text))
    assert gp.pick("x")["name"] == "CUDA0"


def test_pick_ignores_a_full_device(monkeypatch):
    text = "  Vulkan0: NVIDIA GeForce RTX 3090 (24540 MiB, 900 MiB free)\n"
    monkeypatch.setattr(gp, "devices", lambda exe, ttl=gp._TTL: gp.parse(text))
    assert gp.pick("x") is None


def test_no_gpu_backend_means_cpu(monkeypatch, tmp_path):
    monkeypatch.setattr(gp, "devices", lambda exe, ttl=gp._TTL: [])
    model = tmp_path / "m.gguf"
    model.write_bytes(b"GGUF")
    assert gp.plan(str(model), "x") == (0, "")


def test_small_model_goes_fully_on_the_gpu(monkeypatch, tmp_path):
    monkeypatch.setattr(gp, "pick",
                        lambda exe, min_free_mib=gp._MIN_FREE_MIB: gp.parse(SAMPLE)[1])
    model = tmp_path / "m.gguf"
    model.write_bytes(b"\0" * 1024)
    layers, device = gp.plan(str(model), "x")
    assert layers == 999 and device == "Vulkan1"


def test_oversized_model_gets_a_partial_offload(monkeypatch, tmp_path):
    from conftest import build_gguf
    monkeypatch.setattr(gp, "pick",
                        lambda exe, min_free_mib=gp._MIN_FREE_MIB: gp.parse(SAMPLE)[1])
    model = tmp_path / "big.gguf"
    header = build_gguf(3, {"general.architecture": "qwen3",
                            "qwen3.block_count": 40})
    model.write_bytes(header)
    # 20 GiB does not fit the 17.3 GiB budget -> a partial offload.
    monkeypatch.setattr(gp.os.path, "getsize", lambda p: 20 * 1024 ** 3)
    layers, _ = gp.plan(str(model), "x")
    assert 0 < layers < 40


def test_looper_gpu_off_forces_cpu(monkeypatch, tmp_path):
    monkeypatch.setenv("LOOPER_GPU", "0")
    monkeypatch.setattr(gp, "pick",
                        lambda exe, min_free_mib=gp._MIN_FREE_MIB: gp.parse(SAMPLE)[1])
    model = tmp_path / "m.gguf"
    model.write_bytes(b"\0" * 1024)
    assert gp.plan(str(model), "x") == (0, "")


def test_real_bundled_binary_probe_is_safe():
    """The probe never raises on the shipped binary - GPU or CPU box alike."""
    exe = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "AI", "bin", "llama-server.exe")
    if not os.path.exists(exe):
        pytest.skip("bundled llama-server.exe not built in this tree")
    found = gp.devices(exe)
    assert isinstance(found, list)
    for dev in found:
        assert dev["free_mib"] >= 0 and dev["name"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows llama.cpp binaries")
def test_probe_survives_a_binary_that_cannot_start(tmp_path):
    empty = tmp_path / "not-a-binary.exe"
    empty.write_bytes(b"")
    assert gp.devices(str(empty)) == []
