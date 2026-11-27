"""One bounded Groq call with validated JSON and secret-safe failures."""

import json
import os
from time import monotonic

from groq import APIStatusError, Groq, GroqError
from pydantic import BaseModel, ValidationError


class GatewayError(RuntimeError):
    pass


def complete(instruction: str, data: dict, schema: type[BaseModel]) -> tuple[BaseModel, dict]:
    model = os.environ.get("GROQ_MODEL", "").strip()
    if not model:
        raise GatewayError("missing_model_configuration")
    started = monotonic()
    try:
        with Groq(timeout=30.0, max_retries=0) as client:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": instruction},
                    {"role": "user", "content": json.dumps(data)},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema.__name__, "strict": False,
                        "schema": schema.model_json_schema(),
                    },
                },
                max_completion_tokens=2048,
            )
        parsed = schema.model_validate_json(response.choices[0].message.content or "")
    except APIStatusError as error:
        # Provider messages can include request details; expose only the status code.
        raise GatewayError(f"provider_error_{error.status_code}") from None
    except (GroqError, ValidationError, ValueError, IndexError):
        raise GatewayError("provider_or_output_failure") from None
    usage = response.usage
    return parsed, {
        "model": model,
        "latency_ms": round((monotonic() - started) * 1000),
        "tokens_in": usage.prompt_tokens if usage else None,
        "tokens_out": usage.completion_tokens if usage else None,
        "tokens_total": usage.total_tokens if usage else None,
    }
