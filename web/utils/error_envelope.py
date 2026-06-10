"""Standardized JSON error envelope for all API responses.

All error responses follow this shape:
  {
    "error": "Human-readable message",
    "code": "ERROR_CODE",
    "status": 400|404|409|500
  }

Usage in routes:
  from web.utils.error_envelope import error_response
  raise HTTPException(
    status_code=400,
    detail=error_response("Invalid input", "INVALID_INPUT")
  )

Or use the helper:
  raise error_response_exc(400, "Invalid input", "INVALID_INPUT")
"""
from __future__ import annotations

from fastapi import HTTPException
from fastapi.responses import JSONResponse


def error_response(message: str, code: str) -> str:
    """Return a JSON string for use in HTTPException detail field.

    Args:
        message: Human-readable error message
        code: Machine-readable error code (ALL_CAPS_SNAKE_CASE)

    Returns:
        JSON string ready for HTTPException(detail=...)
    """
    import json
    return json.dumps({"error": message, "code": code})


def error_response_exc(status_code: int, message: str, code: str) -> HTTPException:
    """Convenience: raise HTTPException with standardized envelope.

    Args:
        status_code: HTTP status (400, 404, 409, 500, etc.)
        message: Human-readable error message
        code: Machine-readable error code (ALL_CAPS_SNAKE_CASE)

    Raises:
        HTTPException with standardized error body
    """
    import json
    body = {"error": message, "code": code, "status": status_code}
    return HTTPException(
        status_code=status_code,
        detail=json.dumps(body)
    )


def json_error_response(status_code: int, message: str, code: str) -> JSONResponse:
    """Return a JSONResponse with standardized error envelope.

    Use when you need raw JSONResponse (not HTTPException).

    Args:
        status_code: HTTP status (400, 404, 409, 500, etc.)
        message: Human-readable error message
        code: Machine-readable error code (ALL_CAPS_SNAKE_CASE)

    Returns:
        JSONResponse with envelope body
    """
    return JSONResponse(
        status_code=status_code,
        content={"error": message, "code": code, "status": status_code}
    )


# Common error codes (not exhaustive, add as needed)
ERROR_CODES = {
    # 400 — Bad Request
    "INVALID_INPUT": "Request payload validation failed",
    "MISSING_REQUIRED_FIELD": "Required field is missing",
    "INVALID_DISTRICT": "District name is invalid or not found",
    "INVALID_EXPERIENCE": "Experience years must be 0–50",
    "INVALID_LANE": "Education lane format is invalid",
    "UNSUPPORTED_FILE_TYPE": "Only PDF files are supported",
    "FILE_TOO_LARGE": "Uploaded file exceeds size limit",
    "INVALID_PDF_PAGES": "PDF exceeds maximum page count",

    # 403 — Forbidden
    "UNAUTHORIZED": "Admin key is invalid or missing",
    "INSUFFICIENT_PERMISSION": "Your role lacks permission for this action",

    # 404 — Not Found
    "NOT_FOUND": "Resource not found",
    "DISTRICT_NOT_FOUND": "District does not exist in the database",
    "SALARY_DATA_NOT_FOUND": "No salary schedule available for this combination",
    "JOB_NOT_FOUND": "Job listing not found",
    "PDF_NOT_FOUND": "Uploaded PDF not found",

    # 409 — Conflict
    "DUPLICATE_ENTRY": "This entry already exists",
    "CONFLICT": "Operation conflicts with existing data",

    # 500 — Internal Server Error
    "INTERNAL_ERROR": "An unexpected error occurred",
    "DATABASE_ERROR": "Database operation failed",
    "CALCULATION_FAILED": "Salary calculation failed",
    "ANALYSIS_FAILED": "Analysis generation failed",
    "STORAGE_ERROR": "File storage operation failed",
    "EXTERNAL_SERVICE_ERROR": "An external service call failed",
}
