import argparse
import asyncio
import json
import logging

from app.config import settings
from app.database import AsyncSessionLocal, engine
from app.services.bot_indexer import reindex_all


async def main(force: bool) -> int:
    if settings.effective_embedding_provider != "aiai" or not settings.aiai_api_key.get_secret_value().strip():
        raise SystemExit("Задайте EMBEDDING_PROVIDER=aiai и AIAI_API_KEY")
    try:
        async with AsyncSessionLocal() as session:
            stats = await reindex_all(session, force=force)
    finally:
        await engine.dispose()
    print(json.dumps(stats), flush=True)
    return int(stats["failed"] != 0)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Подготовить индекс для AIAI.BY")
    parser.add_argument("--force", action="store_true", help="Повторно обработать все материалы")
    raise SystemExit(asyncio.run(main(parser.parse_args().force)))
