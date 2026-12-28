import asyncio

from app.config import load_settings
from app.db import apply_schema

if __name__ == "__main__":
    asyncio.run(apply_schema(load_settings().database_url))
    print("schema applied")
