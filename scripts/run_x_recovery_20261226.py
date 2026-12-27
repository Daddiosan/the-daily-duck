"""Wire the reviewed December library to the existing Actions backfill path."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

import requests

from scripts import publish_x
from scripts import x_recovery_20261226 as recovery


MANIFEST_SHA256 = '4d7453f02848b694346ebc8c73b13104f24791c4f44d6259824dee81bbb44d38'
PUBLICATION_SHA = 'd4501bfa89a692ca5d5908b99d1416ce08a56988'
RECOVERY_REF = 'refs/heads/fix/x-recovery-20261226'
WORKFLOW_REF = f'{recovery.REPOSITORY}/.github/workflows/x-backfill-publish-2026-10-11.yml@{RECOVERY_REF}'
PILOT = 'PUBLISH-X-PILOT-2026-12-10'
CONTINUE = 'CONTINUE-X-BACKFILL-2026-12'


def read_blob(ref: str, path: str) -> bytes:
    return subprocess.check_output(['git', 'show', f'{ref}:{path}'], timeout=30)


def assemble_package(cards: Path, package: Path):
    """Rehydrate only already published Git inputs. Keep approval metadata off new refs."""
    raw = (cards / 'validation.json').read_bytes()
    recovery.require(recovery.digest(raw) == MANIFEST_SHA256, 'Reviewed card manifest mismatch')
    items = json.loads(raw)['issues']
    recovery.require([item['issue_date'] for item in items] == recovery.DATES, 'Unexpected recovery dates')
    (package / 'validation.json').write_bytes(raw)
    for item in items:
        date = item['issue_date']
        issue = package / date
        issue.mkdir()
        (issue / 'ready.json').write_bytes(read_blob(item['ready_source_commit'], item['ready_source_path']))
        (issue / 'approved-image.png').write_bytes(read_blob(PUBLICATION_SHA, item['published_image_path']))
        filename = f'{date}-x-card.png'
        shutil.copyfile(cards / date / filename, issue / filename)
    return recovery.validate_package(package, MANIFEST_SHA256)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cards', type=Path)
    parser.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    with TemporaryDirectory(prefix='.daily-duck-x-recovery-', dir=Path.cwd()) as temporary:
        root = Path(temporary)
        if args.verify_only:
            items = assemble_package(args.cards, root)
            print(f'Verified package for {len(items)} issues; 0 X requests.')
            return
        env = os.environ
        recovery.require(env.get('GITHUB_REF') == RECOVERY_REF, 'Only the recovery branch can post')
        recovery.require(env.get('GITHUB_WORKFLOW_REF') == WORKFLOW_REF, 'Unexpected recovery workflow')
        confirmation = env.get('RECOVERY_CONFIRMATION')
        recovery.require(confirmation in (PILOT, CONTINUE), 'Owner confirmation missing')
        billing = json.loads(env['RECOVERY_BILLING'])
        pilot_readback = None if confirmation == PILOT else billing.get('pilot_readback')
        if confirmation == CONTINUE and billing.get('prepaid_continuation') is None:
            recovery.require(isinstance(pilot_readback, dict), 'Pilot charge evidence required')
        items = assemble_package(args.cards, root)
        with requests.Session() as session:
            uploader = recovery.Recovery(recovery.GitHubState(), session, publish_x.oauth(), MANIFEST_SHA256)
            state = uploader.run(items, root, billing, env, pilot=confirmation == PILOT,
                                 pilot_readback=pilot_readback)
        for date in recovery.DATES:
            if date not in state['records']:
                break
            record = state['records'][date]
            print(f"{date} {record['post_id']} {record['created_at']} {record['post_url']}")


if __name__ == '__main__':
    main()
