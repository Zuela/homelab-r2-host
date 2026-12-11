"""Copies every message on the ntfy homelab-alerts topic into the Matrix homelab-alerts room (Dan 2026-11-02).
Keeps ntfy working as it was. Remembers the last message, so a Matrix outage delays alerts instead of losing them, within ntfy's 24 hours.
2026-12-07 (Dan): alert levels from /usr/local/lib/lab-notify/alert_policy.py. Home Assistant door/lock alerts pass through unchanged;
Kuma DOWN and healthcheck FAIL push with a mention, recoveries and WARN-only are silent m.notice.
2026-12-07 (Dan): the home-activity topic (Home Assistant doors and locks) goes to its own "Home activity" room:
priority default or higher is m.text (pushes if Dan's room setting allows), low and min are m.notice.
2026-12-09 (Dan): silent notices go to #homelab-log; Kuma Up edits the Down message instead of a new post; flaps edit one message.
2026-12-09 (Dan): door snapshots. A home-activity message with an ntfy attachment URL on Frigate (CT204) gets that
image (snapshot or preview GIF) uploaded to Matrix and shown inline in the same message.
2026-12-09 (Dan): the inline <img> carries width and height with area <= 256x256, so FluffyChat loads the full GIF
(animated) instead of a server thumbnail (a still PNG of the first frame).
2026-12-10 (Dan: "matrix records a bit easier to see what's happened w/o push"): quiet (low) home-activity events are
grouped into one silent message per burst of activity (next event within 5 min), one short timed line each, edited in
place as events arrive. Real alerts (default/urgent priority) still post on their own."""
import json, os, sys, time, urllib.request
sys.path[:0] = ['/usr/local/sbin', '/usr/local/lib/andr', '/usr/local/lib/lab-notify']
from matrix_client_simple import MatrixClient
from matrix_format import render
import alert_policy

BASE, TOKEN = os.environ['NTFY_BASE_URL'], open(os.environ['NTFY_TOKEN_FILE']).read().strip()
STATE = '/var/lib/ntfy-to-matrix/last'
_ROOMS = json.load(open('/root/.creds/matrix-namespace-rooms.json'))
ROOM, HOME_ROOM = _ROOMS['homelab_alerts_room_id'], _ROOMS['home_activity_room_id']
LOG_ROOM = _ROOMS.get('homelab_log_room_id', ROOM)
os.makedirs(os.path.dirname(STATE), exist_ok=True)


ATTACH_HOSTS = ('http://192.168.4.31:5000/',)  # Frigate API, LAN only


def _img_size(data):
    """(width, height) of a GIF or JPEG from its bytes, or (0, 0)."""
    try:
        if data[:3] == b'GIF':
            return int.from_bytes(data[6:8], 'little'), int.from_bytes(data[8:10], 'little')
        i = 2
        while data[:2] == b'\xff\xd8' and i < len(data) - 9:
            seg, ln = data[i + 1], int.from_bytes(data[i + 2:i + 4], 'big')
            if seg in (0xC0, 0xC1, 0xC2):
                return int.from_bytes(data[i + 7:i + 9], 'big'), int.from_bytes(data[i + 5:i + 7], 'big')
            i += 2 + ln
    except Exception:
        pass
    return 0, 0


def inline_image(c, e):
    """Return <img> HTML for an allowed ntfy attachment URL, or ''. Never raises."""
    url = ((e.get('attachment') or {}).get('url') or '')
    if e.get('topic') != 'home-activity' or not url.startswith(ATTACH_HOSTS):
        return ''
    import tempfile, pathlib
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            ctype = r.headers.get('Content-Type', 'image/jpeg').split(';')[0]
            data = r.read(8_000_000)
        suffix = '.gif' if 'gif' in ctype else '.jpg'
        with tempfile.NamedTemporaryFile(suffix=suffix) as f:
            f.write(data); f.flush()
            mxc = c.upload_media(pathlib.Path(f.name), content_type=ctype)
        w, h = _img_size(data)
        if w and h:  # FluffyChat downloads the full file (and so animates a GIF) only when width*height <= 256*256
            k = min(1.0, (65536 / (w * h)) ** 0.5)
            w, h = int(w * k), int(h * k)
        else:
            w, h = 320, 180
        e['_img_meta'] = dict(mxc=mxc, w=w, h=h, ctype=ctype, size=len(data), name='clip' + suffix)
        return f'<br><img src="{mxc}" alt="snapshot" width="{w}" height="{h}">'
    except Exception as err:
        print(f'attachment skipped: {str(err)[:120]}', flush=True)
        return ''


# 2026-12-11: Element X does not render <img> inside formatted_body, so the clip can go as a real m.image event
# (thumbnail_url = the GIF itself, so clients show it animated instead of a static server thumbnail).
# m.image is not m.notice, so it pushes unless the room is set to mentions-only. Off until Dan picks it:
# touch /var/lib/ntfy-to-matrix/gif_as_image to switch on, rm to switch back.
IMAGE_FLAG = '/var/lib/ntfy-to-matrix/gif_as_image'


def send_clip(c, room, text, html, e):
    """Post the door clip: m.image when IMAGE_FLAG exists (Element X), else inline <img> notice (FluffyChat)."""
    m = e.get('_img_meta')
    if m and os.path.exists(IMAGE_FLAG):
        info = {'mimetype': m['ctype'], 'size': m['size'], 'w': m['w'], 'h': m['h'],
                'thumbnail_url': m['mxc'], 'thumbnail_info': {'mimetype': m['ctype'], 'size': m['size'], 'w': m['w'], 'h': m['h']}}
        return c._send_event(room, {'msgtype': 'm.image', 'body': text.split('\n')[0][:200] or m['name'],
                                    'filename': m['name'], 'url': m['mxc'], 'info': info})
    return c.send_text(room, text, html=html + e['img'], msgtype='m.notice')


GALLERY_FLAG = '/var/lib/ntfy-to-matrix/gif_gallery'  # 2026-12-11 (Dan, Element X only): one gallery per visit


def _gallery_item(e, text):
    m = e['_img_meta']
    info = {'mimetype': m['ctype'], 'size': m['size'], 'w': m['w'], 'h': m['h'],
            'thumbnail_url': m['mxc'], 'thumbnail_info': {'mimetype': m['ctype'], 'size': m['size'], 'w': m['w'], 'h': m['h']}}
    return {'itemtype': 'm.image', 'body': text.split('\n')[0][:200], 'filename': m['name'], 'url': m['mxc'], 'info': info}


def send_gallery(c, room, v, fresh, e, text):
    """Post or extend this visit's clip gallery (MSC4274 dm.filament.gallery): first clip sends, later ones edit it."""
    if fresh or not v.get('gallery_id'):
        v['gallery'] = []
        v.pop('gallery_id', None)
    v['gallery'].append(_gallery_item(e, text))
    n = len(v['gallery'])
    content = {'msgtype': 'dm.filament.gallery', 'body': f'Door clips ({n})', 'itemtypes': v['gallery']}
    if v.get('gallery_id'):
        c._send_event(room, {**content, 'body': '* ' + content['body'], 'm.new_content': content,
                             'm.relates_to': {'rel_type': 'm.replace', 'event_id': v['gallery_id']}})
    else:
        v['gallery_id'] = c._send_event(room, content).get('event_id')


VISIT = '/var/lib/ntfy-to-matrix/home_visit.json'
VISIT_GAP, VISIT_MAX_LINES = 300, 30
ICONS = {'contact': '\U0001F6AA', 'camera': '\U0001F4F7'}


def _visit_line(e):
    """(text, html) for one quiet home-activity event: '5:15 PM  <icon> <title>'."""
    from html import escape
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tags = e.get('tags') or []
    title = (e.get('title') or e.get('message') or '').strip()
    t = datetime.fromtimestamp(e.get('time') or time.time(), ZoneInfo('America/New_York')).strftime('%-I:%M %p')
    if 'lock' in tags:
        icon = '\U0001F512' if title.endswith('locked') and not title.endswith('unlocked') else '\U0001F513'
    else:
        icon = next((ICONS[x] for x in tags if x in ICONS), '\u2022')
    if 'camera' in tags:  # '[person] front door (Door), 7 s, 5:15 PM' -> 'Person on front door (Door), 7 s'
        msg = (e.get('message') or '').replace('[person] ', '')
        title = 'Person on ' + ', '.join(msg.split(', ')[:-1] or [msg])
    low = title.lower()  # Dan 2026-12-10: area emoji after the event emoji
    icon += ('\U0001F3E0' if 'parlor' in low else '') + ('\U0001F338' if 'garden' in low else '')
    return f'{t}  {icon} {title}', f'{escape(t)} &nbsp;{icon} {escape(title)}'


HA_URL = 'http://192.168.4.20:8123'
AREAS = (('\U0001F3E0 Parlor', 'exterior door', 'binary_sensor.parlor_exterior_parlor_door_contact', 'lock.parlor_parlor'),
         ('\U0001F338 Garden', 'interior door', 'binary_sensor.garden_interior_garden_door_contact', 'lock.garden_garden'))


def _area_summary():
    """Wrap-up lines from Home Assistant now: green when the door is closed and locked, red otherwise. [] if HA is unreachable."""
    try:
        tok = open('/root/.creds/ha-token').read().strip().split('=', 1)[-1]
        def st(eid):
            req = urllib.request.Request(f'{HA_URL}/api/states/{eid}', headers={'Authorization': f'Bearer {tok}'})
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.load(r)['state']
        out = []
        for name, door, contact, lock in AREAS:
            c, l = st(contact), st(lock)
            ok = c == 'off' and l == 'locked'
            bad = [x for x in (('open' if c == 'on' else (None if c == 'off' else f'door {c}')),
                               (None if l == 'locked' else l)) if x]
            out.append(f'{name}: ' + ('\U0001F7E2 ' + door + ' closed and locked' if ok else '\U0001F534 ' + door + ' ' + ', '.join(bad)))
        return out
    except Exception as err:
        print(f'area summary skipped: {str(err)[:120]}', flush=True)
        return []


def deliver_home_quiet(e):
    """Append a quiet home-activity event to the current visit message (edit), or start a new one."""
    text, html = _visit_line(e)
    now = e.get('time') or time.time()
    try:
        v = json.load(open(VISIT))
    except Exception:
        v = {}
    while True:
        try:
            c = MatrixClient()
            c.ensure_token()
            if 'img' not in e:
                e['img'] = inline_image(c, e)
            # the GIF goes in its own notice below the log: inside an edited message FluffyChat shows it static (Dan 2026-12-10)
            line_html = html + (' <em>(clip below)</em>' if e['img'] else '')
            fresh = not v.get('event_id') or now - v.get('last', 0) > VISIT_GAP or len(v.get('lines', [])) >= VISIT_MAX_LINES
            v = {'started': now, 'lines': [], 'html': []} if fresh else json.loads(json.dumps(v))
            v['lines'].append(text)
            v['html'].append(line_html)
            v['last'] = now
            n = len(v['lines'])
            head = f'Home activity, {v["lines"][0].split("  ")[0]}' + (f' ({n} events)' if n > 1 else '')
            wrap = _area_summary()
            body = head + '\n' + '\n'.join(v['lines']) + ('\n\n' + '\n'.join(wrap) if wrap else '')
            body_html = (f'<p><strong>{head}</strong></p>' + '<br>'.join(v['html'])
                         # Element X drops the <p> margin after <br> lines, so an explicit blank line (Dan 2026-12-11)
                         + ('<br><br>' + '<br>'.join(wrap) if wrap else ''))
            if fresh:
                r = c.send_text(HOME_ROOM, body, html=body_html, msgtype='m.notice')
                v['event_id'] = r.get('event_id')
            else:
                c.edit_text(HOME_ROOM, v['event_id'], body, html=body_html, msgtype='m.notice')
            if e['img'] and e.get('_img_meta') and os.path.exists(GALLERY_FLAG):
                try:
                    send_gallery(c, HOME_ROOM, v, fresh, e, text)
                except Exception as err:
                    print(f'clip gallery failed: {str(err)[:120]}', flush=True)
                e['img'] = ''
            open(VISIT, 'w').write(json.dumps(v))
            if e['img']:
                try:
                    send_clip(c, HOME_ROOM, text, html, e)
                except Exception as err:
                    print(f'clip notice failed: {str(err)[:120]}', flush=True)
            print(f'level home-low room home visit {"new" if fresh else "edit"} lines {n}', flush=True)
            return
        except Exception as err:
            print(f'matrix send failed, retrying: {str(err)[:120]}', flush=True)
            try:
                v = json.load(open(VISIT))  # back to the last delivered state
            except Exception:
                v = {}
            time.sleep(60)


def deliver(e):
    if e.get('topic') == 'home-activity' and (e.get('priority') or 3) <= 2:
        return deliver_home_quiet(e)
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
    if d.get('room') == 'log':
        room = LOG_ROOM
    if d.get('text'):
        text, html = d['text'], render(d['text'].split('\n')[0], '\n'.join(d['text'].split('\n')[1:]))
    mentions = None
    if d['mention']:
        text, html, mentions = alert_policy.mention_parts(text, html)
    while True:
        try:
            c = MatrixClient()
            c.ensure_token()
            if 'img_html' not in d:
                d['img_html'] = inline_image(c, e)
                if d['img_html'] and not (e.get('_img_meta') and os.path.exists(IMAGE_FLAG)):
                    html = (html or text.replace('\n', '<br>')) + d['img_html']
            ed = d.get('edit')
            if ed and ed.get('event_id'):
                try:
                    c.edit_text(ed.get('room') or ROOM, ed['event_id'], ed['text'])
                except Exception as err:
                    print(f'edit failed: {str(err)[:120]}', flush=True)
            r = c.send_text(room, text, html=html, msgtype=d['msgtype'], mentions=mentions)
            if d['img_html'] and e.get('_img_meta') and os.path.exists(IMAGE_FLAG) and not d.get('clip_sent'):
                try:
                    send_clip(c, room, text, '', e)
                    d['clip_sent'] = True
                except Exception as err:
                    print(f'clip image failed: {str(err)[:120]}', flush=True)
            try:
                alert_policy.record_sent(d, r.get('event_id'), room)
            except Exception as err:
                print(f'record_sent failed: {str(err)[:120]}', flush=True)
            print(f'level {d["level"]} room {d.get("room", "alerts")}', flush=True)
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
