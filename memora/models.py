"""Pinned MIT releases. Download only when explicitly invoked as a module."""
from hashlib import file_digest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "models"
MODELS = {
    "small": ("614241f622f53c4eeff9890bdc4f31cfecc418b3", 384,
              "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665",
              "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),
    "base": ("d128750597153bb5987e10b1c3493a34e5a4502a", 768,
             "84a4d426f7e87a6bf5bf195f0bae2c4a7d15f675b23ca96f42fab8326d7a77aa",
             "62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626"),
}


INT8 = {
    "small": "dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88",
    "base": "2523551878658b305550d8759443822dbfda9ed9c8012ef2c354ba2c5b9de503",
}


def spec(name):
    family = name.removesuffix("-int8")
    rev, dim, graph, tokenizer = MODELS[family]
    if name != family:
        graph = INT8[family]
    return rev, dim, graph, tokenizer


def valid(path, digest):
    if not path.is_file():
        return False
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest() == digest


def install(name):
    import subprocess
    rev, _, graph, tokenizer = spec(name)
    family = name.removesuffix("-int8")
    source_graph = "onnx/model_qint8_avx512_vnni.onnx" if name != family else "onnx/model.onnx"
    folder = ROOT / name
    folder.mkdir(exist_ok=True, parents=True)
    for source, digest in [("tokenizer.json", tokenizer), (source_graph, graph)]:
        path = folder / ("model.onnx" if source == source_graph else source)
        if not valid(path, digest):
            part = path.with_suffix(".part")
            url = f"https://huggingface.co/intfloat/multilingual-e5-{family}/resolve/{rev}/{source}"
            subprocess.run(["curl.exe", "-fsSL", "--retry", "3", "--output", str(part), url],
                           check=True)
            if not valid(part, digest):
                raise ValueError(f"SHA256 mismatch: {path.name}")
            part.replace(path)
        print(name, path.name, "SHA256 OK", flush=True)


if __name__ == "__main__":
    import sys
    for model in sys.argv[1:]:
        install(model)
