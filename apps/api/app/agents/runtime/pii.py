"""PII masking for audit entries and log records (SPEC §7 security; GOV-AUTH §5.3).

The audit ledger stores *masked* inputs. The raw payload stays only in `agent_runs.input_payload`, the
operational system of record, which sits behind the API's access controls.
"""
from __future__ import annotations

import logging
import re
from typing import Any

# Keys whose values are always masked, whatever they look like.
SENSITIVE_KEYS = {
    "email", "phone", "phone_number", "mobile", "date_of_birth", "dob", "ssn", "tax_id", "fein",
    "drivers_license", "license_number", "account_number_full", "bank_account", "routing_number",
    "card_number", "iban", "password", "api_key", "token", "secret",
}
NAME_KEYS = {"first_name", "last_name", "full_name", "contact_name", "claimant_name"}
ADDRESS_KEYS = {"address", "address_line1", "address_line2", "street", "mailing_address", "loss_address"}

PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "[EMAIL]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN]"),
    (re.compile(r"\b(?:\d[ -]?){13,16}\b"), "[CARD]"),
    (re.compile(r"(?<!\w)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b"), "[PHONE]"),
]


def _mask_value(key: str, value: Any) -> Any:
    if value is None or value == "":
        return value
    text = str(value)
    if key in {"email"} and "@" in text:
        local, _, domain = text.partition("@")
        return f"{local[:1]}***@{domain}"
    if key in {"phone", "phone_number", "mobile"}:
        digits = re.sub(r"\D", "", text)
        return f"***-***-{digits[-4:]}" if len(digits) >= 4 else "***"
    if key in {"date_of_birth", "dob"}:
        return f"{text[:4]}-**-**" if len(text) >= 4 else "****"
    return "***REDACTED***"


def mask_text(text: str) -> str:
    for pattern, repl in PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask_pii(obj: Any, *, _key: str = "") -> Any:
    """Return a deep copy of `obj` with PII masked. Non-container scalars pass through regex masking."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in SENSITIVE_KEYS:
                out[k] = _mask_value(lk, v)
            elif lk in NAME_KEYS and isinstance(v, str) and v:
                out[k] = v[0] + "***"
            elif lk in ADDRESS_KEYS and isinstance(v, str) and v:
                out[k] = "***REDACTED***"
            else:
                out[k] = mask_pii(v, _key=lk)
        return out
    if isinstance(obj, (list, tuple)):
        return [mask_pii(v, _key=_key) for v in obj]
    if isinstance(obj, str):
        # identifiers (uuids, business numbers) are not PII and must stay joinable
        return obj if _key == "id" or _key.endswith(("_id", "_ids", "_number")) else mask_text(obj)
    return obj


class PIIMaskingFilter(logging.Filter):
    """Masks PII in every log record's rendered message (installed on the root handlers at app start)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - malformed record; let logging report it
            return True
        masked = mask_text(msg)
        if masked != msg:
            record.msg, record.args = masked, None
        return True


def install_log_filter() -> None:
    root = logging.getLogger()
    flt = PIIMaskingFilter()
    if not any(isinstance(f, PIIMaskingFilter) for f in root.filters):
        root.addFilter(flt)
    for handler in root.handlers:
        if not any(isinstance(f, PIIMaskingFilter) for f in handler.filters):
            handler.addFilter(flt)
