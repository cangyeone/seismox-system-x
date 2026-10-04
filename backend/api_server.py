"""Start one isolated module on loopback; the display gateway is the public port."""

import argparse
import uvicorn
from .config import settings
from .routing import ROLES, port_for
from .api_roles import create_app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=ROLES, required=True)
    args = parser.parse_args()
    uvicorn.run(
        create_app(args.role),
        host="127.0.0.1",
        port=port_for(args.role, settings.service_base_port),
        access_log=False,
        timeout_graceful_shutdown=15,
    )


if __name__ == "__main__":
    main()
