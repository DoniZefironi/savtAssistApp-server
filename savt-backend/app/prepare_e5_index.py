import argparse
import asyncio
import hashlib
import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from app.config import settings

# INT8 ONNX-экспорт intfloat/multilingual-e5-small для CPU.
_BASE = "https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78"
_ARTIFACTS = {
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
    "onnx/model_int8.onnx": "4d24e2bc01a447951524466ef533e52944bf48509e6552810bcee1a2711cb02c",
}


def download_model(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for source, expected_sha in _ARTIFACTS.items():
        target = directory / Path(source).name
        if target.is_file():
            with target.open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() == expected_sha:
                    continue
        with NamedTemporaryFile(dir=directory, delete=False) as file:
            temporary = Path(file.name)
        try:
            logging.info("Загрузка E5: %s", source)
            sha = hashlib.sha256()
            with urlopen(f"{_BASE}/{source}", timeout=60) as response, temporary.open("wb") as file:
                for block in iter(lambda: response.read(1024 * 1024), b""):
                    sha.update(block)
                    file.write(block)
            if sha.hexdigest() != expected_sha:
                raise RuntimeError(f"Контрольная сумма файла E5 не совпала: {source}")
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


async def _reindex(scope: str, force: bool) -> int:
    from app.database import AsyncSessionLocal, engine
    from app.services.bot_indexer import reindex_all
    try:
        async with AsyncSessionLocal() as session:
            stats = await reindex_all(session, scope=scope, force=force)
    finally:
        await engine.dispose()
    print(json.dumps(stats), flush=True)
    return int(bool(stats["failed"]))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Подготовить локальную модель и индекс E5")
    parser.add_argument("--download-only", action="store_true", help="Загрузить только файлы модели")
    parser.add_argument("--scope", choices=("knowledge", "all"), default="knowledge")
    parser.add_argument("--force", action="store_true", help="Пересчитать ранее проиндексированные записи")
    args = parser.parse_args()
    if not args.download_only and settings.effective_embedding_provider != "local":
        parser.error("Для переиндексации задайте EMBEDDING_PROVIDER=local")
    download_model(Path(settings.local_e5_model_dir))
    if not args.download_only:
        raise SystemExit(asyncio.run(_reindex(args.scope, args.force)))
