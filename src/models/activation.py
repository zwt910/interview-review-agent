from typing import Annotated

from pydantic import BaseModel, StringConstraints

ActivationCode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_-]{8,100}$")]


class CodeRequest(BaseModel):
    code: ActivationCode
