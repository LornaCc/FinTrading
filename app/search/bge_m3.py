"""Offline inference with the official BGE-M3 dense CLS representation."""
import hashlib
from pathlib import Path
from threading import Lock
import time

MODEL_ID = 'BAAI/bge-m3'
REVISION = '5617a9f61b028005a4858fdac845db406aefb181'
DIMENSION = 1024
FILES = {
    'config.json': '26159e7ad065073448460117eb24b7a4572f6f4e78eadff65dc0a11c052449fa',
    'tokenizer_config.json': 'a62b2b6784f990259fddef5f16388693a8043be4f69179e6a5257eeb3f9abac4',
    'tokenizer.json': '21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08',
    'special_tokens_map.json': '8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835',
    'pytorch_model.bin': 'b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38',
}
_MODEL_LOCK = Lock()
_LOADED = None


class DenseError(Exception):
    def __init__(self, code, message, trace=None):
        super().__init__(message)
        self.code, self.trace = code, trace or {}


def model_version(device):
    precision = 'fp16' if device == 'mps' else 'fp32'
    return f'{MODEL_ID}@{REVISION}/dense-cls-{precision}/chunk-input-v1'


def _digest(path):
    checksum = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def _load(model_dir, device):
    import torch
    from transformers import AutoModel, AutoTokenizer

    if not model_dir:
        raise ValueError('请设置 BGE_M3_MODEL_DIR 并准备已固定版本的本地权重')
    folder = Path(model_dir).expanduser()
    for filename, expected in FILES.items():
        if _digest(folder / filename) != expected:
            raise ValueError(f'{filename} 的 SHA-256 与固定模型版本不一致')
    if device == 'mps' and not torch.backends.mps.is_available():
        raise ValueError('BGE_M3_DEVICE=mps 不可用')
    # Explicit file selection ensures the verified weights are the weights loaded.
    tokenizer = AutoTokenizer.from_pretrained(folder, local_files_only=True, use_fast=True)
    model = AutoModel.from_pretrained(folder, local_files_only=True, use_safetensors=False,
                                     torch_dtype=torch.float16 if device == 'mps' else torch.float32)
    return tokenizer, model.to(device).eval(), torch


def ensure_time(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise DenseError('deadline_exceeded', '材料向量操作超过任务时限')


def encode(settings, texts, deadline=None):
    global _LOADED
    ensure_time(deadline)
    key = settings.bge_m3_model_dir, settings.bge_m3_device
    if deadline is None:
        _MODEL_LOCK.acquire()
    elif not _MODEL_LOCK.acquire(timeout=max(0, deadline - time.monotonic())):
        raise DenseError('deadline_exceeded', '等待本地 BGE-M3 超过任务时限')
    try:
        ensure_time(deadline)
        if _LOADED is None or _LOADED[0] != key:
            _LOADED = (key, *_load(*key))
        _, tokenizer, model, torch = _LOADED
        ensure_time(deadline)
        batch = tokenizer(texts, padding=True, truncation=True, max_length=8192,
                          pad_to_multiple_of=32, return_tensors='pt')
        with torch.inference_mode():
            vectors = model(**batch.to(key[1])).last_hidden_state[:, 0].float().cpu().numpy()
        if key[1] == 'mps':
            # Shapes vary across a long report. Release cached Metal allocations
            # before the next batch so they do not build up in unified memory.
            torch.mps.empty_cache()
        ensure_time(deadline)
        return vectors
    except DenseError:
        raise
    except Exception as error:
        raise DenseError('dense_model_unavailable', f'本地 BGE-M3 无法编码：{error}') from error
    finally:
        _MODEL_LOCK.release()
