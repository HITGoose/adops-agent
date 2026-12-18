from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    confidence_threshold: float = Field(ge=0, le=1)
    vector_backend: Literal["pgvector", "milvus"]
