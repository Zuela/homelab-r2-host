"""Copies every message on the ntfy homelab-alerts topic into the Matrix homelab-alerts room (Dan 2026-11-02).
Keeps ntfy working as it was. Remembers the last message, so a Matrix outage delays alerts instead of losing them, within ntfy's 24 hours.
2026-12-07 (Dan): alert levels from /usr/local/lib/lab-notify/alert_policy.py. Home Assistant door/lock alerts pass through unchanged;
Kuma DOWN and healthcheck FAIL push with a mention, recoveries and WARN-only are silent m.notice.
2026-12-07 (Dan): the home-activity topic (Home Assistant doors and locks) goes to its own "Home activity" room:
priority default or higher is m.text (pushes if Dan's room setting allows), low and min are m.notice."""
import json, os, sys, time, urllib.request
sys.path[:0] = ['/usr/local/sbin', '/usr/local/lib/andr', '/usr/local/lib/lab-notify']
from matrix_client_simple import MatrixClient
from matrix_format import render
import alert_policy

BASE, TOKEN = os.environ['NTFY_BASE_URL'], open(os.environ['NTFY_TOKEN_FILE']).read().strip()
STATE = '/var/lib/ntfy-to-matrix/last'
_ROOMS = json.load(open('/root/.creds/matrix-namespace-rooms.json'))
ROOM, HOME_ROOM = _ROOMS['homelab_alerts_room_id'], _ROOMS['home_activity_room_id']
os.makedirs(os.path.dirname(STATE), exist_ok=True)


def deliver(e):
    text = '\n'.join(x for x in (e.get('title'), e.get('message', '')) if x)
    html = render(e.get('title') or '', e.get('message', ''))
    lv = [t[6:] for t in (e.get('tags') or []) if t.startswith('level-')]
    room = ROOM
    try:
        if e.get('topic') == 'home-activity':
            room = HOME_ROOM
            low = (e.get('priority') or 3) <= 2
            d = dict(post=True, msgtype='m.notice' if low else 'm.text', mention=False, level='home-' + ('low' if low else 'normal'))
        elif lv:  # lab-notify fallback: it already decided the level
            d = dict(post=True, msgtype='m.text' if lv[0] == 'urgent' else 'm.notice', mention=lv[0] == 'urgent', level=lv[0])
        else:
            d = alert_policy.decide(e.get('title') or '', e.get('message', ''), source='ntfy', tags=','.join(e.get('tags') or []))
    except Exception as err:  # never lose an alert over the policy
        print(f'policy failed, sending as before: {str(err)[:120]}', flush=True)
        d = dict(post=True, msgtype='m.text', mention=False, level='fallback')
    if not d['post']:
        return
    mentions = None
    if d['mention']:
        text, html, mentions = alert_policy.mention_parts(text, html)
    while True:
        try:
            c = MatrixClient()
            c.ensure_token()
            c.send_text(room, text, html=html, msgtype=d['msgtype'], mentions=mentions)
            print(f'level {d["level"]}', flush=True)
            return
        except Exception as err:
            print(f'matrix send failed, retrying: {str(err)[:120]}', flush=True)
            time.sleep(60)


since = open(STATE).read().strip() if os.path.exists(STATE) else str(int(time.time()))
while True:
    try:
        req = urllib.request.Request(f'{BASE}/homelab-alerts,home-activity/json?since={since}', headers={'Authorization': f'Bearer {TOKEN}'})
        with urllib.request.urlopen(req, timeout=120) as stream:
            for raw in stream:
                e = json.loads(raw)
                if e.get('event') != 'message':
                    continue
                deliver(e)
                since = e['id']
                open(STATE, 'w').write(since)
                print(f'forwarded {since}', flush=True)
    except Exception as err:
        print(f'stream ended: {str(err)[:120]}', flush=True)
        time.sleep(10)
