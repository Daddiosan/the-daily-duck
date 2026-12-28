"""One-time X reorder: delete original 27, post archived 26, re-create 27.

Isolated state is committed BEFORE each irreversible X API action. Never auto-retry
an ambiguous mutation. No website or current-day content changes are made.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import requests
from PIL import Image
from scripts import build_x_card, publish_x, x_backfill_2026_10_26 as duplicate

ISSUE26 = '2026-12-26'
ISSUE27 = '2026-12-27'
TITLE26 = "ROME'S LONG-LOST FLAVOR"
OLD27_ID = '2137353367555019090'
IMAGE26 = Path('assets/ducks/2026-12-26-hidden-herb.png')
IMAGE26_SHA256 = 'e9af730eb49857ffdda3df3372e638d4bde5efa57fba297f7e2cbad91d33a5c8'
IMAGE27 = Path('automation_images/x/2026-12-27-x-card.png')
CARD26 = Path('automation_images/x_backfill/2026-12-26-x-card.png')
STATE = Path('automation_state/x_reorder_2026_12_26_27.json')
READY27 = Path('automation_state/ready_to_publish.json')
X27RESULT = Path('automation_state/x_publish_result.json')
ARCHIVE26 = Path('automation_state/archive_only_2026-12-26_result.json')
URL26 = 'https://www.thedailyduck.ai/ducks/2026-12-26/'
URL27 = 'https://www.thedailyduck.ai/ducks/2026-12-27/'
START = '2026-12-25T00:00:00Z'


def time_now():
    return datetime.now(timezone.utc).isoformat()


def load(path):
    data = json.loads(path.read_text(encoding='utf-8'))
    assert isinstance(data, dict), f'JSON object required: {path}'
    return data


def write_state(data):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exact_state(name):
    assert STATE.is_file(), 'One-time state missing; do not post manually'
    obj = load(STATE)
    assert obj['state'] == name, f'Expected {name}, found {obj["state"]}'
    assert obj['old27_id'] == OLD27_ID
    return obj


def verify_repository():
    assert IMAGE26.is_file() and digest(IMAGE26) == IMAGE26_SHA256, 'Wrong 26 image'
    assert IMAGE27.is_file(), 'Original 27 X card absent'
    with Image.open(IMAGE27) as im:
        assert im.format == 'PNG' and im.size == (1500, 1200), '27 X card mismatch'
    assert TITLE26 in Path('ducks/2026-12-26/index.html').read_text(encoding='utf-8')
    pub26 = load(ARCHIVE26)
    assert pub26['action']=='ARCHIVE_ONLY_PUBLISHED' and pub26['issue_date']==ISSUE26
    assert pub26['x_publish_requested'] is False
    archive = json.loads(Path('data/archive.json').read_text(encoding='utf-8'))
    assert sum(x.get('date')==ISSUE26 for x in archive)==1
    assert sum(x.get('date')==ISSUE27 for x in archive)==1
    a26 = next(x for x in archive if x.get('date')==ISSUE26)
    assert a26['storyTitleEn'] == TITLE26 and a26['image'] == IMAGE26.as_posix()
    assert load(Path('data/today.json'))['date'] == ISSUE27
    assert load(READY27)['issue_date']==ISSUE27
    r27 = load(X27RESULT)
    assert r27['action']=='X_POSTED' and r27['issue_date']==ISSUE27
    assert r27['x_post_id']==OLD27_ID, 'Shared 27 X record changed: STOP'
    assert r27['image_path']==IMAGE27.as_posix(), '27 media changed'
    assert r27['post_text'].endswith(URL27), '27 original post text changed'
    return a26, r27


def oauth():
    return publish_x.oauth()


def complete_scan(auth, target):
    duplicate.TARGET_ARTICLE_URL = URL26 if target==ISSUE26 else URL27
    duplicate.DUPLICATE_SCAN_START = START
    result = duplicate.find_existing_post_complete(auth)
    assert result.get('found') is True or result.get('complete') is True, 'Incomplete X scan'
    return result


def original_post_exists(auth):
    me=requests.get(publish_x.ME_URL, auth=auth, timeout=30)
    assert me.status_code==200, f'Cannot verify X owner: HTTP {me.status_code}'
    user=me.json().get('data',{})
    assert isinstance(user,dict) and user.get('id'), 'X owner missing'
    tw=requests.get(f'https://api.x.com/2/tweets/{OLD27_ID}',auth=auth,
                    params={'tweet.fields':'author_id,entities'},timeout=30)
    assert tw.status_code==200, f'27 original tweet unavailable: HTTP {tw.status_code}'
    row=tw.json().get('data',{})
    assert isinstance(row,dict) and str(row.get('id'))==OLD27_ID
    assert str(row.get('author_id'))==str(user['id']), 'Tweet author differs'
    duplicate.TARGET_ARTICLE_URL = URL27
    assert duplicate._row_contains_article_url(row), 'Original X post must link to 27th article'
    return row


def prepare():
    assert not STATE.exists() and not CARD26.exists(), 'Existing recovery attempt; stop; never duplicate'
    a26,r27=verify_repository()
    auth=oauth()
    tw=original_post_exists(auth)
    scan26=complete_scan(auth,ISSUE26)
    assert scan26.get('found') is False, '26 X already posted; do not reorder'
    scan27=complete_scan(auth,ISSUE27)
    assert scan27.get('found') and str(scan27.get('post_id'))==OLD27_ID, '27 X does not match original ID'
    # Prepare the two finished images and exact texts before deleting anything.
    text26=publish_x.trim_english_for_x(a26['archiveSummaryEn'],URL26)
    text27=r27['post_text']
    assert text26.endswith(URL26) and text27.endswith(URL27)
    assert publish_x.x_weighted_length(text26)<=280 and publish_x.x_weighted_length(text27)<=280
    ready={'issue_date':ISSUE26,'selected_title':TITLE26,'selected_image_number':2,
           'published_image_path':IMAGE26.as_posix(),
           'gate_a_approved_story':{'issue_date':ISSUE26,
             'selected_story':{'x_en':a26['archiveSummaryEn'],'source':a26['sourceLabel'],
                               'en_copy':a26['storyEn']}}}
    previous=build_x_card.OUT_DIR
    try:
        build_x_card.OUT_DIR=CARD26.parent
        actual,_=build_x_card.render_card(ready)
    finally:
        build_x_card.OUT_DIR=previous
    assert actual==CARD26
    with Image.open(CARD26) as im:
        assert im.format=='PNG' and im.size==(1500,1200)
    state={'state':'PREPARED','issue26':ISSUE26,'issue27':ISSUE27,'old27_id':OLD27_ID,
           'posted26':False,'reposted27':False,'old27_deleted':False,
           'image26_sha256':IMAGE26_SHA256,'card26_sha256':digest(CARD26),
           'card27_sha256':digest(IMAGE27),'post26_text':text26,'post27_text':text27,
           'scan26':scan26,'scan27':scan27,'at':time_now(), 'automatic_retry_allowed':False}
    write_state(state)
    print('PREPARED=YES')


def arm_delete():
    s=exact_state('PREPARED')
    verify_repository()
    assert digest(CARD26)==s['card26_sha256'] and digest(IMAGE27)==s['card27_sha256']
    # Preflight again after persistence and before a future irreversible deletion.
    auth=oauth()
    original_post_exists(auth)
    assert not complete_scan(auth,ISSUE26).get('found')
    scan27=complete_scan(auth,ISSUE27)
    assert scan27.get('found') and scan27.get('post_id')==OLD27_ID
    s.update(state='DELETE_ARMED',armed_at=time_now())
    write_state(s)
    print('DELETE_ARMED=YES')


def delete27():
    s=exact_state('DELETE_ARMED')
    # DELETE_ARMED was already committed by the workflow. Do not ever auto-retry.
    s.update(state='DELETE_RESULT_UNKNOWN',delete_attempted_at=time_now())
    write_state(s)
    try:
        res=requests.delete(f'https://api.x.com/2/tweets/{OLD27_ID}',auth=oauth(),timeout=40)
        if res.status_code!=200 or res.json().get('data',{}).get('deleted') is not True:
            raise RuntimeError(f'X delete failed HTTP {res.status_code}: {res.text[:300]}')
    except Exception as exc:
        s.update(state='DELETE_RESULT_UNKNOWN',error=str(exc),at=time_now())
        write_state(s)
        raise
    s.update(state='27_DELETED',old27_deleted=True,deleted_at=time_now())
    write_state(s)
    print('ORIGINAL_27_DELETED=YES')


def arm26():
    s=exact_state('27_DELETED')
    assert digest(CARD26)==s['card26_sha256']
    assert not complete_scan(oauth(),ISSUE26).get('found'), '26 already posted'
    s.update(state='POST26_ARMED',armed_at=time_now())
    write_state(s)


def post26():
    s=exact_state('POST26_ARMED')
    assert digest(CARD26)==s['card26_sha256']
    # A duplicate scan can safely stop before a second POST.
    assert not complete_scan(oauth(),ISSUE26).get('found'), '26 is already posted'
    s.update(state='POST26_RESULT_UNKNOWN',post26_attempted_at=time_now())
    write_state(s)
    try:
        auth=oauth()
        media=publish_x.upload_image(CARD26,auth)
        post_id,_=publish_x.create_post(s['post26_text'],media,auth)
    except Exception as exc:
        s.update(state='POST26_RESULT_UNKNOWN',error=str(exc),at=time_now())
        write_state(s)
        raise
    s.update(state='26_POSTED',posted26=True,new26_id=post_id,
             new26_url=f'https://x.com/i/web/status/{post_id}',post26_at=time_now())
    write_state(s)
    print('POST26_URL='+s['new26_url'])


def arm27():
    s=exact_state('26_POSTED')
    assert digest(IMAGE27)==s['card27_sha256']
    # The successful create API response is authoritative; avoid temporary
    # timeline indexing delay preventing restoration of the 27th post.
    assert s['posted26'] is True and s.get('new26_id')
    s.update(state='POST27_ARMED',armed_at=time_now())
    write_state(s)


def post27():
    s=exact_state('POST27_ARMED')
    assert digest(IMAGE27)==s['card27_sha256']
    # Do not repost if another 27 has appeared.
    found=complete_scan(oauth(),ISSUE27)
    assert not found.get('found'), '27 still posted; duplicate blocked'
    s.update(state='POST27_RESULT_UNKNOWN',post27_attempted_at=time_now())
    write_state(s)
    try:
        auth=oauth()
        media=publish_x.upload_image(IMAGE27,auth)
        post_id,_=publish_x.create_post(s['post27_text'],media,auth)
    except Exception as exc:
        s.update(state='POST27_RESULT_UNKNOWN',error=str(exc),at=time_now())
        write_state(s)
        raise
    s.update(state='27_REPOSTED',reposted27=True,new27_media_id=media,new27_id=post_id,
             new27_url=f'https://x.com/i/web/status/{post_id}',post27_at=time_now())
    write_state(s)
    print('REPOST27_URL='+s['new27_url'])


def finalize():
    s=exact_state('27_REPOSTED')
    assert s['posted26'] is True and s['reposted27'] is True and s['old27_deleted'] is True
    _,r27=verify_repository()  # The authoritative old 27 terminal record is updated ONLY here.
    ready=load(READY27)
    result=load(X27RESULT)
    assert ready['x_post_id']==OLD27_ID and result['x_post_id']==OLD27_ID
    now=time_now()
    ready.update(x_post_id=s['new27_id'],x_post_url=s['new27_url'],
                 x_posted_at=now,replaced_original_x_post_id=OLD27_ID)
    result.update(x_post_id=s['new27_id'],x_post_url=s['new27_url'],
                  x_media_id=s['new27_media_id'],
                  at=now,replaced_original_x_post_id=OLD27_ID)
    result.pop('response',None)  # The old API response is no longer authoritative.
    READY27.write_text(json.dumps(ready,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    X27RESULT.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    s.update(state='COMPLETE',completed_at=now)
    write_state(s)
    print('X_ORDER_RECOVERED=YES')
    print('26='+s['new26_url'])
    print('27='+s['new27_url'])


def main():
    p=argparse.ArgumentParser()
    p.add_argument('command',choices=['prepare','arm-delete','delete27','arm26','post26','arm27','post27','finalize'])
    args=p.parse_args()
    globals()[args.command.replace('-','_')]() if '-' in args.command else globals()[args.command]()

if __name__=='__main__':
    main()
