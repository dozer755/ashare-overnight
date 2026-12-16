"""Optional encrypted Bark relay. Only read the paired secret when actually needed."""
import base64
import json
import os
import re
import secrets
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

CN = timezone(timedelta(hours=8))


def now():
    return datetime.now(CN)


def credentials():
    return os.environ['BARK_DEVICE_KEY'], os.environ['BARK_AES_KEY']


def encrypt(device, key, title, body):
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',device) or not re.fullmatch(r'[!-~]{32}',key) or device==key:
        raise ValueError('Invalid pairing')
    iv = secrets.token_urlsafe(9)
    msg = dict(title=title,body=body,group='尾盘隔夜',level='active',isarchive='1',sound='birdsong')
    raw = json.dumps(msg,ensure_ascii=False).encode()
    sealed = AESGCM(key.encode('ascii')).encrypt(iv.encode(),raw,None)
    return dict(device_key=device,ciphertext=base64.b64encode(sealed).decode(),iv=iv)


def send_once(folder, day, title, body, pair=credentials, *, clock=now, post=requests.post):
    def current():
        dt = clock()
        return dt.date().isoformat()==day and dt.weekday()<5 and dt.hour==14 and 30<=dt.minute<55
    if not current():
        return 'expired'
    payload = encrypt(*pair(),title,body)
    folder = Path(folder)
    folder.mkdir(parents=True,exist_ok=True)
    if not current():
        return 'expired'
    # Reserve before sending. Never resend after a timeout with an unknown receipt.
    try:
        with (folder/(day+'.sent')).open('x',encoding='utf-8') as f:
            f.write('reserved')
    except FileExistsError:
        return 'duplicate'
    if not current():
        return 'expired'
    try:
        res = post('https://api.day.app/push',json=payload,timeout=(4,7),allow_redirects=False)
        return 'accepted' if res.status_code==200 and str(res.json().get('code'))=='200' else 'rejected'
    except (requests.RequestException,ValueError,AttributeError):
        return 'unconfirmed'
