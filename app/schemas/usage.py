from pydantic import BaseModel


class QuotaPair(BaseModel):
    used: int
    quota: int


class UsageOut(BaseModel):
    tier: str
    voice: QuotaPair
    image: QuotaPair
