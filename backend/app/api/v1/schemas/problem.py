from pydantic import BaseModel, ConfigDict


class Problem(BaseModel):
    """RFC 9457 problem details (docs/spec/15-errors.md, "Response format").

    request_id comes from RequestContextMiddleware (Day 1C); `errors` and the `code` enum
    generated from the exception registry arrive with the catalogue (Day 2).
    """

    model_config = ConfigDict(extra="forbid")

    type: str
    title: str
    status: int
    code: str
    detail: str | None = None
    retry_after_s: int | None = None
    request_id: str | None = None
