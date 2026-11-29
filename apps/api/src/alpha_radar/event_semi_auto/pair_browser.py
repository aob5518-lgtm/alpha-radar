"""Issue a one-time browser authorization link from the server console."""

from argparse import ArgumentParser
from asyncio import run
from urllib.parse import urlsplit

from alpha_radar.config import get_settings
from alpha_radar.errors import AppError
from alpha_radar.event_semi_auto.operator_sessions import issue_pairing


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("origin", help="HTTPS origin of Alpha Radar")
    origin = urlsplit(str(parser.parse_args().origin))
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username is not None
        or origin.path not in ("", "/")
        or origin.query
        or origin.fragment
    ):
        parser.error("Provide the Alpha Radar HTTPS origin without a path or credentials.")
    settings = get_settings()
    if not settings.event_semi_auto_available or not settings.event_signal_shadow_enabled:
        parser.exit(1, "Semi-Auto is disabled.\n")
    try:
        code = run(issue_pairing())
    except AppError:
        parser.exit(1, "Could not issue a pairing link. Check Redis.\n")
    print(f"https://{origin.netloc}/event-contracts?mode=semi-auto#pair={code}")


if __name__ == "__main__":
    main()
