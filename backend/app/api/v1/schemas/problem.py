from typing import Annotated

from pydantic import BaseModel, ConfigDict, WithJsonSchema

from app.api.error_codes import error_codes

# The enum exists only in the schema: values come from exception classes, never from input.
ErrorCode = Annotated[str, WithJsonSchema({"type": "string", "enum": error_codes()})]


class ProblemField(BaseModel):
    """One item of `errors`: Pydantic's loc, type and msg, never its input or ctx (S-27)."""

    model_config = ConfigDict(extra="forbid")

    field: str
    code: str
    message: str


class Problem(BaseModel):
    """RFC 9457 problem details (docs/spec/15-errors.md, "Response format")."""

    model_config = ConfigDict(extra="forbid")

    type: str
    title: str
    status: int
    code: ErrorCode
    detail: str | None = None
    retry_after_s: int | None = None
    request_id: str | None = None
    # Only with validation_error and event_not_publishable.
    errors: list[ProblemField] | None = None
