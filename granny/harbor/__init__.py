"""Harbor container registry (read-only REST v2.0 client)."""

from granny.harbor.client import HarborClient, HarborError, credentials_from_openbao

__all__ = ["HarborClient", "HarborError", "credentials_from_openbao"]
