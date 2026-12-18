import httpx

from services.broker_busy import BrokerBusyError, broker_busy_result
from utils.logging import get_logger

logger = get_logger(__name__)


def broker_book_error_result(error: Exception, book: str) -> tuple[bool, dict[str, str], int]:
    if isinstance(error, BrokerBusyError):
        return broker_busy_result(error, f"{book} request")
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 503:
        logger.warning("Broker API unavailable while fetching %s (HTTP 503)", book.lower())
        return (
            False,
            {
                "status": "error",
                "message": f"The broker API is temporarily unavailable. {book} data could not be "
                "refreshed; please try again shortly.",
            },
            503,
        )
    logger.exception("Error processing %s data: %s", book.lower(), error)
    return False, {"status": "error", "message": str(error)}, 500
