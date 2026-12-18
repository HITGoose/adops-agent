import os
from functools import lru_cache

from langfuse import Langfuse


@lru_cache
def tracing_client() -> Langfuse | None:
    url, public_key, secret_key = (os.getenv(name) for name in (
        "LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
    ))
    if not all((url, public_key, secret_key)):
        return None
    return Langfuse(base_url=url, public_key=public_key, secret_key=secret_key)
