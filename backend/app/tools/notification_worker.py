"""Run with: python -m app.tools.notification_worker [--send]. Default: dry run."""
import argparse
import json

from app.notification_worker import tick


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--send', action='store_true', help='Requires NOTIFICATION_SENDING_ENABLED=true')
    args = parser.parse_args()
    print(json.dumps(tick(dry_run=not args.send), ensure_ascii=False, default=str, indent=2))


if __name__ == '__main__':
    main()
