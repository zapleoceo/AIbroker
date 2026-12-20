"""Keep request validation for credential-bearing management bodies confidential."""
from __future__ import annotations

import logging

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)


class SecretManagementRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def secret_route(request: Request):
            try:
                return await handle(request)
            except RequestValidationError:
                # The default validation body echoes submitted input (including on JSON parsing errors).
                return JSONResponse({"detail": "Invalid management request"}, status_code=422,
                                    headers={"Cache-Control": "no-store"})
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
                raise
            except SQLAlchemyError as exc:
                logger.warning("Management database operation failed (%s)", type(exc).__name__)
                return JSONResponse({"detail": "Management temporarily unavailable"},
                                    status_code=503, headers={"Cache-Control": "no-store"})

        return secret_route
