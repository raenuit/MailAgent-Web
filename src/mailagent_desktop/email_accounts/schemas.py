from pydantic import BaseModel, ConfigDict, Field, SecretStr


class BindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    email: str = Field(min_length=1, max_length=254)
    auth_code: SecretStr = Field(min_length=1, max_length=128)


class AccountSummary(BaseModel):
    id: int
    email: str
