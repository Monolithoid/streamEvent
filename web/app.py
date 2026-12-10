"""Private overlay console. The relay only reads the atomically replaced PNG."""
import hmac
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from datetime import timedelta
from urllib.parse import urlsplit

from authlib.integrations.flask_client import OAuth
from authlib.integrations.base_client.errors import OAuthError
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session
from PIL import Image, ImageDraw, ImageFont


def atomic_write(path, content):
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('wb') as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def validate(document, width, height):
    if not isinstance(document, dict) or not isinstance(document.get('zones'), list) or len(document['zones']) > 24:
        raise ValueError('Utilisez au maximum 24 zones de texte.')
    zones = []
    for zone in document['zones']:
        if not isinstance(zone, dict):
            raise ValueError('Zone invalide.')
        cleaned = {}
        for key, limit in [('label', 60), ('text', 2000)]:
            value = zone.get(key)
            if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 and c != '\n' for c in value):
                raise ValueError(f'Champ {key} invalide (maximum {limit} caractères).')
            cleaned[key] = value
        for key, low, high in [('x', 0, width - 1), ('y', 0, height - 1), ('width', 1, width), ('height', 1, height), ('size', 8, 160)]:
            value = zone.get(key)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f'Valeur {key} invalide : {low} à {high}.')
            cleaned[key] = value
        if cleaned['x'] + cleaned['width'] > width or cleaned['y'] + cleaned['height'] > height:
            raise ValueError('Une zone dépasse les limites de l’image.')
        for key in ('color', 'background'):
            value = zone.get(key)
            if not isinstance(value, str) or not re.fullmatch(r'#[0-9a-fA-F]{8}', value):
                raise ValueError('Couleur attendue au format #RRGGBBAA.')
            cleaned[key] = value
        for flag in ('cycle', 'paste'):
            if type(zone.get(flag, False)) is not bool:
                raise ValueError(f'Champ {flag} invalide.')
            cleaned[flag] = zone.get(flag, False)
        zones.append(cleaned)
    cycle = document.get('cycle', {'visible': 10, 'hidden': 20})
    if not isinstance(cycle, dict):
        raise ValueError('Cycle invalide.')
    cycle_clean = {}
    for key in ('visible', 'hidden'):
        value = cycle.get(key)
        if type(value) is not int or not 1 <= value <= 3600:
            raise ValueError(f'Durée {key} invalide : 1 à 3600 secondes.')
        cycle_clean[key] = value
    return {'zones': zones, 'cycle': cycle_clean}


YOUTUBE_ID = re.compile(r'[A-Za-z0-9_-]{11}')
YOUTUBE_CHANNEL = re.compile(r'UC[A-Za-z0-9_-]{22}')


def parse_youtube(value):
    """Return {'kind', 'id'} from a video URL/ID or channel ID; {} clears it."""
    value = value.strip() if isinstance(value, str) else None
    if value is None or len(value) > 300:
        raise ValueError('Lien ou identifiant YouTube invalide.')
    if not value:
        return {}
    if YOUTUBE_CHANNEL.fullmatch(value):
        return {'kind': 'channel', 'id': value}
    if YOUTUBE_ID.fullmatch(value):
        return {'kind': 'video', 'id': value}
    try:
        parts = urlsplit(value if '//' in value else '//' + value)
        host = (parts.hostname or '').lower().removeprefix('www.').removeprefix('m.')
    except ValueError:
        raise ValueError('Lien ou identifiant YouTube invalide.') from None
    candidate = None
    if host == 'youtu.be':
        candidate = parts.path.strip('/')
    elif host in ('youtube.com', 'youtube-nocookie.com', 'studio.youtube.com'):
        segments = [part for part in parts.path.split('/') if part]
        if segments[:1] == ['watch']:
            candidate = re.search(r'(?:^|&)v=([^&]+)', parts.query)
            candidate = candidate.group(1) if candidate else None
        elif segments[:1] in (['live'], ['embed'], ['shorts']) and len(segments) > 1:
            candidate = segments[1]
        elif segments[:1] == ['channel'] and len(segments) > 1:
            if YOUTUBE_CHANNEL.fullmatch(segments[1]):
                return {'kind': 'channel', 'id': segments[1]}
        elif segments[:1] == ['video'] and len(segments) > 1:
            candidate = segments[1]
    if candidate and YOUTUBE_ID.fullmatch(candidate):
        return {'kind': 'video', 'id': candidate}
    raise ValueError('Lien ou identifiant YouTube invalide.')


def embed_url(youtube):
    if youtube.get('kind') == 'video':
        return f"https://www.youtube-nocookie.com/embed/{youtube['id']}?autoplay=1&mute=1&rel=0"
    if youtube.get('kind') == 'channel':
        return f"https://www.youtube-nocookie.com/embed/live_stream?channel={youtube['id']}&autoplay=1&mute=1&rel=0"
    return ''


def render(document, base, width, height, font_path, hide_cycle=False):
    image = Image.new('RGBA', (width, height))
    with Image.open(base) as source:
        image.alpha_composite(source.convert('RGBA'))
    for zone in document['zones']:
        if hide_cycle and zone.get('cycle'):
            continue
        layer = Image.new('RGBA', (zone['width'], zone['height']), zone['background'])
        draw = ImageDraw.Draw(layer)
        font = ImageFont.truetype(font_path, zone['size'])
        draw.multiline_text((8, 4), zone['text'], font=font, fill=zone['color'], spacing=4)
        image.alpha_composite(layer, (zone['x'], zone['y']))
    result = io.BytesIO()
    image.save(result, format='PNG')
    return result.getvalue()


def create_app(settings=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.getenv('WEB_SECRET_KEY') or secrets.token_hex(32),
        GOOGLE_CLIENT_ID=os.getenv('GOOGLE_CLIENT_ID', ''),
        GOOGLE_CLIENT_SECRET=os.getenv('GOOGLE_CLIENT_SECRET', ''),
        WEB_PUBLIC_URL=os.getenv('WEB_PUBLIC_URL', '').rstrip('/'),
        ALLOWED_EMAILS=os.getenv('GOOGLE_ALLOWED_EMAILS', ''),
        AUTH_CONFIGURED=bool(os.getenv('WEB_SECRET_KEY')),
        INGEST_PUBLIC_URL=os.getenv('INGEST_PUBLIC_URL', '').rstrip('/'),
        INGEST_PROTOCOL=os.getenv('INGEST_PROTOCOL', 'rtmp'),
        INGEST_PORT=os.getenv('INGEST_PORT', '1935'),
        INGEST_STREAM_KEY=os.getenv('INGEST_STREAM_KEY', 'live'),
        PUBLISH_USER=os.getenv('PUBLISH_USER', ''),
        PUBLISH_PASSWORD=os.getenv('PUBLISH_PASSWORD', ''),
        DATA_DIR=os.getenv('OVERLAY_DATA_DIR', '/data/overlay'),
        BASE_IMAGE=os.getenv('OVERLAY_BASE_IMAGE', '/assets/overlay.png'),
        CONTROL_FILE=os.getenv('RELAY_CONTROL_FILE', '/data/overlay/broadcast.json'),
        STATUS_FILE=os.getenv('RELAY_STATUS_FILE', '/data/status/relay.json'),
        FONT_PATH=os.getenv('OVERLAY_FONT', '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'),
        WIDTH=int(os.getenv('WIDTH', '1920')), HEIGHT=int(os.getenv('HEIGHT', '1080')),
        MAX_CONTENT_LENGTH=262144, SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )
    if settings:
        app.config.update(settings)
    cfg = app.config
    if not (16 <= cfg['WIDTH'] <= 3840 and 16 <= cfg['HEIGHT'] <= 2160):
        raise ValueError('Invalid overlay dimensions')
    allowed = {email.strip().lower() for email in cfg['ALLOWED_EMAILS'].split(',') if email.strip()}
    public = urlsplit(cfg['WEB_PUBLIC_URL'])
    configured = bool(cfg['AUTH_CONFIGURED'] and cfg['GOOGLE_CLIENT_ID'] and cfg['GOOGLE_CLIENT_SECRET'] and allowed
                      and public.scheme == 'https' and public.netloc and public.path == '')
    oauth = OAuth(app)
    google = oauth.register('google', client_id=cfg['GOOGLE_CLIENT_ID'], client_secret=cfg['GOOGLE_CLIENT_SECRET'],
                            server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
                            client_kwargs={'scope': 'openid email profile'})
    app.extensions['google_client'] = google
    directory = Path(cfg['DATA_DIR'])
    directory.mkdir(parents=True, exist_ok=True)
    state_file, png = directory / 'state.json', directory / 'overlay.png'
    png_off, cycle_file = directory / 'overlay_off.png', directory / 'overlay_cycle.json'
    settings_file = directory / 'settings.json'
    lock = threading.Lock()
    presence, presence_lock = {}, threading.Lock()
    ONLINE_SECONDS = 15

    def read_settings():
        try:
            value = json.loads(settings_file.read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def publish_files(document, content):
        # The relay reloads when overlay.png changes, so write it last.
        off = render(document, cfg['BASE_IMAGE'], cfg['WIDTH'], cfg['HEIGHT'], cfg['FONT_PATH'], hide_cycle=True)
        enabled = any(zone.get('cycle') for zone in document['zones'])
        atomic_write(png_off, off)
        atomic_write(cycle_file, json.dumps(dict(document['cycle'], enabled=enabled)).encode())
        atomic_write(png, content)

    if not state_file.exists():
        initial = {'zones': [], 'revision': 0, 'cycle': {'visible': 10, 'hidden': 20}}
        publish_files(initial, render(initial, cfg['BASE_IMAGE'], cfg['WIDTH'], cfg['HEIGHT'], cfg['FONT_PATH']))
        atomic_write(state_file, json.dumps(initial).encode())

    @app.before_request
    def protect():
        if request.endpoint in ('health', 'login', 'callback', 'static'):
            return None
        if not configured or session.get('email') not in allowed:
            if request.path.startswith('/api/'):
                return jsonify(error='Connexion Google requise.'), 401
            return redirect('/login')
        if request.method == 'POST' and not hmac.compare_digest(request.headers.get('X-CSRF-Token', ''), session.get('csrf', '') or 'missing'):
            abort(403)
        if request.endpoint != 'logout':
            sid = session.setdefault('sid', secrets.token_urlsafe(12))
            now = time.time()
            with presence_lock:
                known = presence.setdefault(sid, {'email': session['email'], 'since': now})
                known['last_seen'] = now
                for key in [key for key, item in presence.items() if now - item['last_seen'] > 3600]:
                    del presence[key]

    @app.after_request
    def headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self'; frame-src https://www.youtube-nocookie.com; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.get('/healthz')
    def health():
        return {'ok': png.is_file()}

    @app.get('/login')
    def login():
        if not configured:
            return render_template('login.html', unavailable=True), 503
        if request.args.get('google') == '1':
            return google.authorize_redirect(cfg['WEB_PUBLIC_URL'] + '/auth/callback')
        return render_template('login.html', unavailable=False)

    @app.get('/auth/callback')
    def callback():
        if not configured:
            abort(503)
        try:
            token = google.authorize_access_token()
            user = token.get('userinfo', {})
            email = user.get('email', '').lower()
            if user.get('email_verified') is not True or email not in allowed:
                session.clear()
                abort(403)
        except (OAuthError, ValueError, KeyError):
            session.clear()
            return 'Connexion Google invalide ou expirée. Réessayez depuis /login.', 400
        session.clear()
        session.permanent = True
        session.update(email=email, csrf=secrets.token_urlsafe(32))
        return redirect('/')

    @app.post('/logout')
    def logout():
        with presence_lock:
            presence.pop(session.get('sid'), None)
        session.clear()
        return {'ok': True}

    @app.get('/')
    def index():
        assets = Path(app.static_folder)
        version = hashlib.sha256((assets / 'app.js').read_bytes() + (assets / 'style.css').read_bytes()).hexdigest()[:12]
        return render_template('index.html', email=session['email'], csrf=session['csrf'], asset_version=version)

    @app.get('/api/overlay')
    def overlay():
        with lock:
            state = json.loads(state_file.read_text())
            state.setdefault('cycle', {'visible': 10, 'hidden': 20})
            return dict(state, width=cfg['WIDTH'], height=cfg['HEIGHT'], sha256=hashlib.sha256(png.read_bytes()).hexdigest())

    @app.get('/api/overlay.png')
    def image():
        return send_file(png, mimetype='image/png', download_name='overlay.png')

    @app.post('/api/preview')
    @app.post('/api/overlay')
    def update():
        document = request.get_json(silent=True)
        try:
            cleaned = validate(document, cfg['WIDTH'], cfg['HEIGHT'])
            content = render(cleaned, cfg['BASE_IMAGE'], cfg['WIDTH'], cfg['HEIGHT'], cfg['FONT_PATH'])
        except (ValueError, TypeError) as error:
            return jsonify(error=str(error)), 400
        if request.path == '/api/preview':
            return send_file(io.BytesIO(content), mimetype='image/png')
        with lock:
            current = json.loads(state_file.read_text())
            if document.get('revision') != current['revision']:
                return jsonify(error='Une autre console a modifié l’overlay. Rechargez la page pour récupérer sa version.'), 409
            cleaned.update(revision=current['revision'] + 1, updated_at=time.time())
            publish_files(cleaned, content)
            atomic_write(state_file, json.dumps(cleaned, ensure_ascii=False).encode())
        return dict(cleaned, sha256=hashlib.sha256(content).hexdigest())

    @app.get('/api/ingest')
    def ingest():
        # Only publisher credentials are passed to web; never the YouTube key.
        protocol = cfg['INGEST_PROTOCOL']
        if protocol not in ('rtmp', 'rtmps'):
            return jsonify(error='Protocole de réception invalide.'), 503
        server = cfg['INGEST_PUBLIC_URL']
        if not server:
            host = public.hostname
            if not host:
                return jsonify(error='Configurer WEB_PUBLIC_URL ou INGEST_PUBLIC_URL.'), 503
            if ':' in host:
                host = '[' + host + ']'
            server = f"{protocol}://{host}:{cfg['INGEST_PORT']}"
        try:
            parts = urlsplit(server)
            port = parts.port
        except ValueError:
            return jsonify(error='URL de réception invalide.'), 503
        if parts.path not in ('', '/') or parts.scheme != protocol or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            return jsonify(error='INGEST_PUBLIC_URL doit être une URL de serveur sans identifiants ni clé.'), 503
        result = {'server_url': server, 'stream_key': cfg['INGEST_STREAM_KEY'],
                  'authentication': protocol == 'rtmp'}
        if result['authentication']:
            result.update(username=cfg['PUBLISH_USER'], password=cfg['PUBLISH_PASSWORD'])
        return result

    @app.post('/api/broadcast')
    def broadcast():
        document = request.get_json(silent=True)
        if not isinstance(document, dict) or type(document.get('enabled')) is not bool:
            return jsonify(error='La commande doit préciser enabled : true ou false.'), 400
        try:
            observed = json.loads(Path(cfg['STATUS_FILE']).read_text())
            if (not isinstance(observed.get('run_id'), str) or not observed['run_id']
                    or not 0 <= time.time() - observed['updated_at'] < 10):
                raise ValueError()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return jsonify(error='Relais indisponible ou à mettre à jour. Réessayez après son démarrage.'), 503
        command = {'run_id': observed['run_id'], 'enabled': document['enabled']}
        try:
            with lock:
                atomic_write(Path(cfg['CONTROL_FILE']), json.dumps(command).encode())
        except OSError:
            return jsonify(error='Impossible de transmettre la commande au relais.'), 503
        return jsonify(command), 202

    @app.get('/api/settings')
    def get_settings():
        youtube = read_settings().get('youtube', {})
        return {'youtube': youtube, 'embed_url': embed_url(youtube)}

    @app.post('/api/settings')
    def set_settings():
        document = request.get_json(silent=True)
        try:
            if not isinstance(document, dict):
                raise ValueError('Paramètres invalides.')
            youtube = parse_youtube(document.get('youtube'))
        except ValueError as error:
            return jsonify(error=str(error)), 400
        with lock:
            atomic_write(settings_file, json.dumps(dict(read_settings(), youtube=youtube)).encode())
        return {'youtube': youtube, 'embed_url': embed_url(youtube)}

    @app.get('/api/admin')
    def admin():
        # Read-only: access is managed through GOOGLE_ALLOWED_EMAILS.
        now = time.time()
        with presence_lock:
            items = list(presence.values())
        users = []
        for email in sorted(allowed):
            seen = [item for item in items if item['email'] == email]
            last = max((item['last_seen'] for item in seen), default=None)
            users.append({'email': email, 'online': last is not None and now - last < ONLINE_SECONDS,
                          'sessions': sum(now - item['last_seen'] < ONLINE_SECONDS for item in seen),
                          'last_seen': last, 'since': min((item['since'] for item in seen), default=None)})
        return {'users': users, 'me': session['email']}

    @app.get('/api/status')
    def status():
        try:
            value = json.loads(Path(cfg['STATUS_FILE']).read_text())
            age = time.time() - value['updated_at']
            value['stale'] = not 0 <= age < 10
            return value
        except (OSError, ValueError, KeyError, TypeError):
            return {'stale': True, 'state': 'unknown'}

    return app
