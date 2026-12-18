import copy
import os
from typing import Any

import uvicorn
from uvicorn.config import LOGGING_CONFIG

from health_sync.app import create_app


def log_config() -> dict[str, Any]:
    """Uvicorn's own logging, with the secret MCP address hidden in the access log."""
    config = copy.deepcopy(LOGGING_CONFIG)
    config["filters"] = {"hide_secret": {"()": "health_sync.app.HideSecretPaths"}}
    config["handlers"]["access"]["filters"] = ["hide_secret"]
    return config


def main() -> None:
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_config=log_config(),
    )


if __name__ == "__main__":
    main()
