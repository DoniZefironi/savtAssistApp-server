import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.config import settings
from app.models.embedding import E5_EMBEDDING_DIM

# Один поток владеет токенизатором и сессией ONNX. ORT использует свой CPU-пул.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="e5")
_encoder = None


class _Encoder:
    def __init__(self) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        model_dir = Path(settings.local_e5_model_dir)
        if not (model_dir / "model_int8.onnx").is_file() or not (model_dir / "tokenizer.json").is_file():
            raise RuntimeError("Подготовьте файлы E5 командой python -m app.prepare_e5_index --download-only")

        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, settings.local_e5_threads)
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = ort.InferenceSession(
            str(model_dir / "model_int8.onnx"), sess_options=options, providers=["CPUExecutionProvider"],
        )
        self.inputs = {item.name for item in self.session.get_inputs()}

    def encode(self, text: str) -> list[float]:
        import numpy as np

        encoded = self.tokenizer.encode(text)
        mask = np.asarray([encoded.attention_mask], dtype=np.int64)
        inputs = {"input_ids": np.asarray([encoded.ids], dtype=np.int64), "attention_mask": mask}
        if "token_type_ids" in self.inputs:
            inputs["token_type_ids"] = np.asarray([encoded.type_ids], dtype=np.int64)
        hidden = self.session.run(["last_hidden_state"], inputs)[0][0]
        pooled = hidden[mask[0].astype(bool)].mean(axis=0)
        norm = np.linalg.norm(pooled)
        if pooled.shape != (E5_EMBEDDING_DIM,) or not np.isfinite(norm) or norm == 0:
            raise RuntimeError("E5 вернул некорректный эмбеддинг")
        return (pooled / norm).tolist()


def _encode(text: str) -> list[float]:
    global _encoder
    if _encoder is None:
        _encoder = _Encoder()
    return _encoder.encode(text)


async def embed(text: str, *, query: bool) -> list[float]:
    prefix = "query: " if query else "passage: "
    return await asyncio.get_running_loop().run_in_executor(_executor, _encode, prefix + text)
