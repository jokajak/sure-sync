from core.helpers.logger import log


class AccountsClient:
    def __init__(self, base_client):
        self.base = base_client

    def list(self, params=None):
        # TODO: support pagination retrieval
        log("Sending GET request to /accounts")
        response = self.base.get("/accounts", params=params)
        return response.get("accounts", [])
