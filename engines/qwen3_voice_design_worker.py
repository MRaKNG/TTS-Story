"""Persistent Qwen3 VoiceDesign worker for the isolated Qwen environment."""

from __future__ import annotations

import gc
import json
import logging
import os
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = ROOT / "engines" / "qwen3"
MODEL_ROOT = ENGINE_ROOT / "models"
CACHE_ROOT = ENGINE_ROOT / "cache"
os.environ.setdefault("HF_HOME", str(CACHE_ROOT / "huggingface"))
os.environ.setdefault("HF_HUB_CACHE", str(CACHE_ROOT / "huggingface" / "hub"))
os.environ.setdefault("TORCH_HOME", str(CACHE_ROOT / "torch"))
os.environ["PATH"] = os.pathsep.join([
    str(ROOT / "tools" / "ffmpeg"),
    str(ROOT / "tools" / "sox"),
    str(ROOT / "tools" / "rubberband"),
    os.environ.get("PATH", ""),
])
MODEL_ROOT.mkdir(parents=True, exist_ok=True)

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
MODEL = None
MODEL_SIGNATURE = None


def resolve_device(value: str) -> str:
    import torch
    value = (value or "auto").lower()
    if value == "rocm":
        if not torch.version.hip or not torch.cuda.is_available():
            raise RuntimeError("AMD ROCm requires ROCm PyTorch and a visible compatible AMD GPU.")
        if os.name == "nt":
            # Use ATen convolution and math SDPA on Windows ROCm.
            torch.backends.cudnn.enabled = False
            torch.backends.cuda.enable_flash_sdp(False)
            torch.backends.cuda.enable_mem_efficient_sdp(False)
            torch.backends.cuda.enable_cudnn_sdp(False)
        # PyTorch exposes HIP devices through its torch.cuda API.
        return "cuda:0"
    if value != "auto":
        return value
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def resolve_dtype(value: str):
    import torch
    return {
        "float16": torch.float16,
        "bfloat16": torch.bfloat16,
        "float32": torch.float32,
    }.get((value or "bfloat16").lower(), torch.bfloat16)


def resolve_attention(value: str):
    requested = (value or "").strip()
    if requested != "flash_attention_2":
        return requested or None
    try:
        import flash_attn  # noqa: F401
        return requested
    except Exception:
        return "eager"


def ensure_model(model_id: str) -> Path:
    from huggingface_hub import snapshot_download
    target = MODEL_ROOT / model_id.replace("/", "_")
    if not target.exists() or not any(target.iterdir()):
        snapshot_download(repo_id=model_id, local_dir=str(target))
    return target


def get_model(request: dict):
    global MODEL, MODEL_SIGNATURE
    import torch

    model_id = request["model_id"]
    requested_device = request.get("device", "auto")
    device = resolve_device(requested_device)
    dtype_name = request.get("dtype", "bfloat16")
    rocm = requested_device == "rocm"
    attention = "sdpa" if rocm else resolve_attention(request.get("attention", "flash_attention_2"))
    signature = (model_id, device, dtype_name, attention)
    if MODEL is not None and signature == MODEL_SIGNATURE:
        return MODEL
    from qwen_tts import Qwen3TTSModel

    MODEL = None
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    model = Qwen3TTSModel.from_pretrained(
        str(ensure_model(model_id)),
        device_map=device,
        dtype=resolve_dtype(dtype_name),
        attn_implementation=attention,
    )
    if rocm:
        expected = torch.device(device)
        speech_tokenizer = model.model.speech_tokenizer.model
        if model.device != expected or speech_tokenizer.device != expected:
            raise RuntimeError("VoiceDesign and its speech tokenizer must both load on the AMD GPU.")
        logging.info("Qwen3 VoiceDesign using AMD ROCm on %s (%s), %s, attention=%s",
                     torch.cuda.get_device_name(expected), device, dtype_name, attention)
    MODEL = model
    MODEL_SIGNATURE = signature
    return MODEL


def generate(request: dict) -> dict:
    import soundfile as sf
    import torch
    model = get_model(request)
    seed = int(request["seed"])
    items = request.get("items")
    inputs = items if items is not None else [request]
    gpu = model.device if model.device.type == "cuda" else None
    if gpu is not None:
        torch.cuda.reset_peak_memory_stats(gpu)
    devices = list(range(torch.cuda.device_count())) if torch.cuda.is_available() else []
    started = time.perf_counter()
    with torch.random.fork_rng(devices=devices):
        torch.manual_seed(seed)
        if gpu is not None:
            torch.cuda.manual_seed_all(seed)
        wavs, sample_rate = model.generate_voice_design(
            text=[item["text"] for item in inputs],
            instruct=[item.get("instruct", "") for item in inputs],
            language=[item.get("language", "Russian") for item in inputs],
            non_streaming_mode=True,
            **(request.get("generation_kwargs") or {}),
        )
    if len(wavs) != len(inputs):
        raise RuntimeError(f"VoiceDesign returned {len(wavs)} previews for {len(inputs)} inputs")
    paths = []
    for item, wav in zip(inputs, wavs):
        output = Path(item["output_path"])
        output.parent.mkdir(parents=True, exist_ok=True)
        sf.write(output, wav, int(sample_rate))
        paths.append(str(output))
    result = {
        "sample_rate": int(sample_rate),
        "elapsed_seconds": time.perf_counter() - started,
    }
    if items is None:
        result["path"] = paths[0]
    else:
        result["paths"] = paths
    if gpu is not None:
        result.update({
            "backend": "rocm" if torch.version.hip else "cuda",
            "gpu_name": torch.cuda.get_device_name(gpu),
            "cuda_allocated_mb": round(torch.cuda.memory_allocated(gpu) / 1024**2, 1),
            "cuda_reserved_mb": round(torch.cuda.memory_reserved(gpu) / 1024**2, 1),
            "cuda_peak_allocated_mb": round(torch.cuda.max_memory_allocated(gpu) / 1024**2, 1),
            "cuda_peak_reserved_mb": round(torch.cuda.max_memory_reserved(gpu) / 1024**2, 1),
        })
    gc.collect()
    return result


def main() -> int:
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            result = generate(request)
            response = {"id": request["id"], "success": True, **result}
        except Exception as exc:
            response = {
                "id": request.get("id"),
                "success": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if not response["success"] and request.get("items"):
            import torch

            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        print("TTS_STORY_QWEN_RESULT " + json.dumps(response), flush=True)
    return 0


def check_rocm() -> None:
    import torch
    from qwen_tts import Qwen3TTSModel  # noqa: F401

    device = resolve_device("rocm")
    sample = torch.eye(8, device=device, dtype=torch.bfloat16)
    tokens = sample[None, None]
    attention = torch.nn.functional.scaled_dot_product_attention(tokens, tokens, tokens)
    conv = torch.nn.functional.conv1d(tokens[0, :, :1], sample.new_ones((1, 1, 1)))
    if (sample @ sample).sum().item() != 8 or conv.sum().item() != 1 or attention.sum().item() != 8:
        raise RuntimeError("AMD ROCm operator check failed.")
    print(f"AMD ROCm: {torch.cuda.get_device_name(device)} (PyTorch {torch.__version__})")


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-rocm"]:
        check_rocm()
    else:
        raise SystemExit(main())
