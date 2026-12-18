from pydantic import BaseModel, Field


class AnonymousIn(BaseModel):
    device_hash: str = Field(min_length=16, max_length=128)


class RefreshIn(BaseModel):
    # Any non-empty string is accepted here; actual JWT validity (signature,
    # type, exp, sub) is enforced in the router. Pydantic should reject only
    # obvious garbage like an empty body, not do crypto.
    refresh_token: str = Field(min_length=1)


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
