class AccountsClient:
    def __init__(self, base_client):
        self.base = base_client

    def list(self, params=None):
        # TODO: support pagination retrieval. No request logging here: the URL
        # can carry credentials, and CLI --json output must stay parseable.
        response = self.base.get("/accounts", params=params)
        return response.get("accounts", [])
