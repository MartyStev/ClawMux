"""Keep secrets that integrations can only pass in the URL out of the access log."""

import logging
import re

_SECRET_QUERY = re.compile(r"([?&](?:secret|secure|access_token|token|api_key)=)[^&\s\"]+", re.IGNORECASE)


def redact_query_secrets(text: str) -> str:
    return _SECRET_QUERY.sub(r"\1[REDACTED]", text)


class RedactQuerySecretsFilter(logging.Filter):
    """Redacts secret query parameters in uvicorn access log records (the path is args[2])."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact_query_secrets(a) if isinstance(a, str) else a for a in record.args)
        return True
