"""Install the isolated Qwen3 VoiceDesign runtime for AMD ROCm on Windows."""

import argparse
import os
import re
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "engines" / "qwen3"
RUNTIME = ENGINE / ".venv-rocm"
AMD_INDEX = "https://stable.repo.amd.com/rocm/whl-next/"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--amd-target", required=True, help="GPU architecture, for example gfx1101 for RX 7800 XT")
    args = parser.parse_args()
    if args.amd_target != "all" and not re.fullmatch(r"gfx[0-9a-f]{3,4}", args.amd_target):
        parser.error("--amd-target must be 'all' or an AMD architecture such as gfx1101")
    if os.name != "nt" or not shutil.which("uv"):
        parser.error("This installer requires Windows and uv. Install Python 3.12 x64 first.")

    env = dict(os.environ, UV_CACHE_DIR=str(ENGINE / "cache" / "uv-rocm"),
               PIP_CACHE_DIR=str(ENGINE / "cache" / "pip-rocm"))
    python = RUNTIME / "Scripts" / "python.exe"
    ready = RUNTIME / ".rocm_ready"
    ready.unlink(missing_ok=True)
    if not python.is_file():
        subprocess.run(["uv", "venv", "--python", "3.12", "--no-python-downloads", RUNTIME],
                       env=env, check=True)
    subprocess.run([python, "-m", "ensurepip"], env=env, check=True)
    subprocess.run([
        python, "-m", "pip", "install", "--timeout", "60", "--extra-index-url", AMD_INDEX,
        f"torch[device-{args.amd_target}]==2.15.0+rocm10.2.0",
        "torchaudio==2.11.1+rocm10.2.0", "qwen-tts==0.1.1",
    ], env=env, check=True)
    subprocess.run([python, "-X", "utf8", ROOT / "engines" / "qwen3_voice_design_worker.py", "--check-rocm"],
                   cwd=ROOT, env=env, check=True)
    ready.touch()
    print("Choose AMD ROCm under Settings > Engines > Qwen3-TTS > Voice Design.")


if __name__ == "__main__":
    main()
