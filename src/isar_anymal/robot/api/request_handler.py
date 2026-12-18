import logging
import warnings
from typing import Any

import requests
from pydantic import BaseModel, ValidationError
from requests.exceptions import HTTPError, RequestException
from requests.models import Response
from robot_interface.models.exceptions.robot_exceptions import RobotAPIException

from isar_anymal.config import settings

logger = logging.getLogger(__name__)


class RequestHandler:
    def get_token(self) -> str:
        if not settings.API_TOKEN:
            raise RequestException("ANYMAL_API_TOKEN is not set")
        return settings.API_TOKEN

    def _base_request(
        self,
        url: str,
        method: str,
        headers: dict | None,
        json_body: Any,
        timeout: float | None,
        data: Any = None,
        params: dict | None = None,
        **kwargs,
    ) -> Response:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                if headers is None:
                    headers = {"Authorization": f"Bearer {self.get_token()}"}
                response = requests.request(
                    url=url,
                    method=method,
                    headers=headers,
                    timeout=timeout,
                    json=json_body,
                    data=data,
                    params=params,
                    verify=False,
                    **kwargs,
                )
        except RequestException:
            raise
        except Exception as e:
            logger.exception("An unhandled exception occurred during a request")
            raise RequestException from e

        try:
            response.raise_for_status()
        except HTTPError as e:
            try:
                payload = response.json()
            except requests.JSONDecodeError:
                payload = response.text
            message = (
                payload.get("message", payload.get("detail", payload))
                if isinstance(payload, dict)
                else payload
            )
            raise RequestException(
                f"HTTP {response.status_code}: {message}", response=response
            ) from e
        return response

    def get(
        self,
        url: str,
        json_body=None,
        request_timeout: float | None = settings.API_REQUEST_TIMEOUT,
        headers: dict | None = None,
        data: dict | None = None,
        stream: bool = False,
        params: dict | None = None,
        **kwargs,
    ) -> Response:
        return self._base_request(
            url=url,
            method="GET",
            headers=headers,
            timeout=request_timeout,
            json_body=json_body,
            data=data,
            stream=stream,
            params=params,
            **kwargs,
        )

    def post(
        self,
        url: str,
        json_body=None,
        request_timeout: float | None = settings.API_REQUEST_TIMEOUT,
        headers: dict | None = None,
        data: Any = None,
        params: dict | None = None,
        **kwargs,
    ) -> Response:
        return self._base_request(
            url=url,
            method="POST",
            headers=headers,
            timeout=request_timeout,
            json_body=json_body,
            data=data,
            params=params,
            **kwargs,
        )

    def delete(self, url: str) -> Response:
        return self._base_request(
            url=url,
            method="DELETE",
            headers=None,
            timeout=settings.API_REQUEST_TIMEOUT,
            json_body=None,
        )


def parse_response[TModel: BaseModel](
    response: Response, model_type: type[TModel]
) -> TModel:
    try:
        return model_type.model_validate(response.json())
    except (requests.JSONDecodeError, ValidationError) as e:
        message = f"Invalid API response for {model_type.__name__}: {e}"
        logger.exception(message)
        raise RobotAPIException(message) from e
