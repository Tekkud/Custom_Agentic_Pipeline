import ctypes
import contextlib
import os

import llama_cpp.llama_cpp as _lcpp
from llama_cpp import Llama
from llama_cpp import llama_tokenize
from . import constants as c


class _TensorBuftOverride(ctypes.Structure):
    """Mirror of llama.cpp's struct llama_model_tensor_buft_override."""
    _fields_ = [("pattern", ctypes.c_char_p), ("buft", ctypes.c_void_p)]


def _cpu_buffer_type():
    """Pointer to ggml's CPU buffer type, or None if unavailable."""
    lib_dir = os.path.join(os.path.dirname(os.path.abspath(_lcpp.__file__)), "lib")
    for lib_name in ("libggml-base.so", "libggml-cpu.so", "libggml.so"):
        lib_path = os.path.join(lib_dir, lib_name)
        if not os.path.exists(lib_path):
            continue
        try:
            dll = ctypes.CDLL(lib_path)
            dll.ggml_backend_cpu_buffer_type.restype = ctypes.c_void_p
            buft = dll.ggml_backend_cpu_buffer_type()
            if buft:
                return buft
        except OSError:
            continue
    return None


@contextlib.contextmanager
def _load_with_extra_files(extra_paths, cpu_tensors=("per_layer_token_embd",)):
    """Load the model together with extra GGUF files via llama.cpp's multi-split loader.

    Split models ship as ``<name>-00001-of-00002.gguf``. When the trailing shard is
    absent, its tensors (for Qwen4 the per-layer embedding table) live in a separate
    engram/PLE file. ``Llama`` only loads a single path, so while it constructs we
    redirect its single-file load through ``llama_model_load_from_splits`` with the
    extra files appended. The loader skips the missing shard and appends the engram.

    The engram tensor (~10.7 GiB for Qwen4-35B-A3B) is pinned to host RAM via a
    tensor buffer override, mirroring llama-server's ``-ot per_layer_token_embd=CPU``;
    without it the full-GPU load overflows VRAM next to the backbone.
    """
    original = _lcpp.llama_model_load_from_file
    cpu_buft = _cpu_buffer_type() if cpu_tensors else None

    def patched(path_model, params):
        paths = [path_model] + [os.fspath(p).encode("utf-8") for p in extra_paths]
        arr = (ctypes.c_char_p * len(paths))(*paths)
        if cpu_buft is not None:
            overrides = (_TensorBuftOverride * (len(cpu_tensors) + 1))()
            for i, pattern in enumerate(cpu_tensors):
                overrides[i] = _TensorBuftOverride(pattern.encode("utf-8"), cpu_buft)
            overrides[-1] = _TensorBuftOverride(None, None)  # NULL-terminated
            params.tensor_buft_overrides = ctypes.cast(overrides, ctypes.c_void_p)
        return _lcpp.llama_model_load_from_splits(arr, len(paths), params)

    _lcpp.llama_model_load_from_file = patched
    try:
        yield
    finally:
        _lcpp.llama_model_load_from_file = original


def load_model(model_path, ple_path = None, n_gpu_layers = -1, n_ctx = None, use_mmap = False, verbose = False, temperature = .7, min_p = 0.0, top_p = .9, top_k = 0, repeat_penalty = 1.15):
    if n_ctx == None:
        n_ctx = c.context_total
    kwargs = dict(
        model_path = model_path,
        n_gpu_layers = n_gpu_layers,
        n_ctx = n_ctx,
        use_mmap = use_mmap,
        verbose = verbose,
        temperature = temperature,
        top_p = top_p,
        min_p = min_p,
        top_k = top_k,
        flash_attn = False,
        repeat_penalty = repeat_penalty,
    )
    if ple_path:
        with _load_with_extra_files([ple_path]):
            llm = Llama(**kwargs)
    else:
        llm = Llama(**kwargs)
    return llm