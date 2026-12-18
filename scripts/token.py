import argparse

from app.core.auth import Principal, Role
from app.services.mcp_client import internal_token


def main() -> None:
    parser = argparse.ArgumentParser(description="签发本机演示用的五分钟访问令牌")
    parser.add_argument("--role", choices=[role.value for role in Role], required=True)
    parser.add_argument("--advertiser-id", required=True)
    parser.add_argument("--subject", required=True)
    args = parser.parse_args()
    print(internal_token(Principal(args.subject, Role(args.role), args.advertiser_id)))


if __name__ == "__main__":
    main()
