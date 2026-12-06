import requests

DEFAULT_TIMEOUT = 10


class BaseClient:
    def __init__(self, base_url, api_key):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _headers(self):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-Api-Key"] = f"{self.api_key}"

        return headers

    def get(self, path, params=None):
        res = requests.get(
            f"{self.base_url}{path}",
            headers=self._headers(),
            params=params,
            timeout=DEFAULT_TIMEOUT,
        )

        res.raise_for_status()

        if not res.content:
            return {}

        try:
            return res.json()
        except ValueError:
            return res.text

    def post(self, path, json=None):
        res = requests.post(
            f"{self.base_url}{path}",
            headers=self._headers(),
            json=json,
            timeout=DEFAULT_TIMEOUT,
        )

        res.raise_for_status()
        return res.json()

    def get_response(self, path, params=None):
        """GET and return the raw ``requests.Response`` without raising.

        Redirects are not followed, so the API key is only ever sent to the
        configured origin. Transport errors (timeout, connection) still raise.
        """
        return requests.get(
            f"{self.base_url}{path}",
            headers=self._headers(),
            params=params,
            timeout=DEFAULT_TIMEOUT,
            allow_redirects=False,
        )

    def post_response(self, path, json=None):
        """POST and return the raw ``requests.Response`` without raising.

        For callers that need the status code and headers (201 vs 200,
        ``Retry-After``). Redirects are not followed: the API key and the
        write stay on the configured origin (requests only strips
        ``Authorization`` on a cross-host redirect, not ``X-Api-Key``).
        Transport errors (timeout, connection) still raise.
        """
        return requests.post(
            f"{self.base_url}{path}",
            headers=self._headers(),
            json=json,
            timeout=DEFAULT_TIMEOUT,
            allow_redirects=False,
        )
