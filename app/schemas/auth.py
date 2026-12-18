from pydantic import BaseModel, Field


class AnonymousIn(BaseModel):
    device_hash: str = Field(min_length=16, max_length=128)


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
