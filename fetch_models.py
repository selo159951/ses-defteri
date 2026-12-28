"""Download the diarization models into ./models (run once before dev/build)."""
import hashlib
import tarfile
import urllib.request
from pathlib import Path

BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
FILES = [
    (BASE + "speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2", True),
    (BASE + "speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx", False),
    (BASE + "speech-enhancement-models/gtcrn_simple.onnx", False),  # noise cleanup, 0.5 MB
]
dest = Path(__file__).parent / "models"
dest.mkdir(exist_ok=True)
for url, archive in FILES:
    name = url.rsplit("/", 1)[1]
    target = dest / name
    if archive and (dest / name.replace(".tar.bz2", "")).exists() or (not archive and target.exists()):
        continue
    print("Downloading", name)
    urllib.request.urlretrieve(url, target)
    if archive:
        with tarfile.open(target) as t:
            t.extractall(dest)
        target.unlink()

# Speaker separation: NVIDIA Nemotron 3 Diarization, 8-bit ONNX (~120 MB). Pinned to one revision and checked, because
# a half-downloaded or changed file would only be noticed in the finished app.
NEMOTRON = "https://huggingface.co/onnx-community/Nemotron-3-Diarization-ONNX/resolve/353b6f8ad2cac3580e982d7fbdf0a010786b0406/onnx/"
NEMOTRON_FILES = {
    "model_quantized.onnx": "fff7d18c7439c9fdc1c6c4dfec924cb42d3344264ca879780dfaf7ee886e6c1e",
    "model_quantized.onnx_data": "002d7483e1c865c35c82220fdb378f185ff213c6d35922b38ae421c8ec72c338",
}


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


folder = dest / "nemotron-3-diarization"
folder.mkdir(exist_ok=True)
for name, digest in NEMOTRON_FILES.items():
    target = folder / name
    if target.exists() and sha256(target) == digest:
        continue
    print("Downloading", name)
    part = folder / (name + ".part")
    urllib.request.urlretrieve(NEMOTRON + name, part)
    if sha256(part) != digest:
        part.unlink()
        raise SystemExit(f"{name}: the download is damaged, run fetch_models.py again")
    part.replace(target)
# its licence has to travel with the model
(folder / "LICENSE.txt").write_bytes((Path(__file__).parent / "docs" / "nemotron-license.txt").read_bytes())
print("Models ready in", dest)
