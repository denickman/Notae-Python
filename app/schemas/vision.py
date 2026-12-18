from pydantic import BaseModel


class VisionScanOut(BaseModel):
    text: str
