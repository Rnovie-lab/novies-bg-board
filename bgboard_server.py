#!/usr/bin/env python3
"""
bgboard_server.py — Local server for BGBoard with PDF import support.

Usage:
    python3 bgboard_server.py

Then open: http://localhost:8765

Serves BGBoard.html and handles PDF-to-JSON parsing via POST /parse-pdf.
Requires: pdfplumber  (pip install pdfplumber --break-system-packages)
"""

import sys
import os
import json
import re
import uuid
import tempfile
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote
import webbrowser
import threading

# ── Parser — delegate to parse_shootsked.py ───────────────────────────────────
# Both files live in the same directory; import the shared module.

import sys as _sys
_sys.path.insert(0, str(Path(__file__).parent))

try:
    from parse_shootsked import parse_shootsked as _parse_shootsked
    def parse_shootsked_pdf(pdf_path):
        return _parse_shootsked(pdf_path)
except ImportError:
    # Fallback: inline minimal Movie Magic parser if module missing
    def parse_shootsked_pdf(pdf_path):
        raise RuntimeError("parse_shootsked.py not found in the same directory as bgboard_server.py")

try:
    from schedule_parser import parse_shooting_schedule
    from schedule_to_bgboard import convert_schedule_to_bgboard
    HAS_SCHEDULE_PARSER = True
except ImportError:
    HAS_SCHEDULE_PARSER = False

try:
    from parse_extras_breakdown import parse_extras_breakdown
    HAS_BREAKDOWN_PARSER = True
except ImportError:
    HAS_BREAKDOWN_PARSER = False


# ── HTTP Server ────────────────────────────────────────────────────────────────

SERVER_DIR   = Path(__file__).parent
SAVES_DIR    = Path(os.environ.get('BGBOARD_SAVES_DIR', str(SERVER_DIR / 'saves')))
USAGE_FILE   = SERVER_DIR / 'usage_counter.json'
PORT = int(os.environ.get('PORT', 8765))
IS_LOCAL = PORT == 8765  # running locally vs hosted

# ── Static files: only the app's own pages and pictures ──────────────────
# The static part of do_GET used to join any asked-for path onto SERVER_DIR
# and send the file: the server's own code, the usage counter, a saved board
# (around the sign-in check on /saves/<id>), and with ".." or a link, files
# outside the folder. Now a request gets a file only if it is one plain name,
# ends in one of these page types, and really sits in the app folder.
# No .json on purpose: saved boards and the usage counter are .json.
STATIC_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.css':  'text/css; charset=utf-8',
    '.js':   'text/javascript; charset=utf-8',
    '.png':  'image/png',
    '.jpg':  'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.svg':  'image/svg+xml',
    '.ico':  'image/x-icon',
}


def _static_file(name):
    """The file a static request for `name` may get, or None.

    `name` is the request path after the leading slashes, still %-encoded.
    """
    try:
        name = unquote(name or '', errors='strict')
    except (UnicodeDecodeError, ValueError):
        return None
    if not name or name.startswith('.') or any(c in name for c in ('/', '\\', '\x00')):
        return None
    if Path(name).suffix.lower() not in STATIC_TYPES:
        return None
    try:
        root = SERVER_DIR.resolve()
        real = (root / name).resolve()
    except (OSError, ValueError):
        return None
    # resolve() follows links, so a link that points elsewhere fails here.
    if real.parent != root or not real.is_file():
        return None
    return real

# ── Clerk auth ────────────────────────────────────────────────────────────────
# Verifies Clerk session JWTs locally via JWKS — no Clerk API round-trip per
# request. When env vars are absent (local dev), auth is OFF: anyone can hit
# /saves. When CLERK_PUBLISHABLE_KEY is set (Railway), auth is REQUIRED.

CLERK_PUBLISHABLE_KEY = os.environ.get('CLERK_PUBLISHABLE_KEY', '')
CLERK_SECRET_KEY      = os.environ.get('CLERK_SECRET_KEY', '')
AUTH_ENABLED          = bool(CLERK_PUBLISHABLE_KEY)

try:
    import jwt
    from jwt import PyJWKClient
    HAS_JWT = True
except ImportError:
    HAS_JWT = False
    if AUTH_ENABLED:
        print("⚠ CLERK_PUBLISHABLE_KEY is set but PyJWT is not installed — auth will FAIL CLOSED")

def _clerk_domain():
    """Decode the Clerk frontend-API domain from the publishable key."""
    if not CLERK_PUBLISHABLE_KEY:
        return None
    import base64
    try:
        parts = CLERK_PUBLISHABLE_KEY.split('_', 2)
        if len(parts) < 3:
            return None
        return base64.b64decode(parts[2]).decode('utf-8').rstrip('$')
    except Exception:
        return None

_jwks_client = None
def _get_jwks_client():
    """One-time JWKS client init (caches keys internally)."""
    global _jwks_client
    if _jwks_client is not None:
        return _jwks_client
    if not HAS_JWT:
        return None
    domain = _clerk_domain()
    if not domain:
        return None
    _jwks_client = PyJWKClient(f'https://{domain}/.well-known/jwks.json')
    return _jwks_client

def verify_clerk_token(token):
    """Verify a Clerk session JWT. Returns Clerk user_id (sub claim) or None."""
    client = _get_jwks_client()
    if not client or not token:
        return None
    try:
        signing_key = client.get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token, signing_key.key, algorithms=['RS256'],
            # Clerk session JWTs don't include an `aud` claim by default
            options={'verify_aud': False},
        )
        return payload.get('sub')
    except Exception as e:
        if IS_LOCAL:
            print(f"  ✗ JWT verify failed: {e}")
        return None

if AUTH_ENABLED:
    print(f"✓ Clerk auth ENABLED (domain: {_clerk_domain()})")
else:
    print("ℹ Clerk auth DISABLED (CLERK_PUBLISHABLE_KEY not set) — running open")

def _read_usage():
    offset = int(os.environ.get('USAGE_OFFSET', 0))
    if USAGE_FILE.exists():
        try:
            return json.loads(USAGE_FILE.read_text()).get('count', 0) + offset
        except Exception:
            pass
    return offset

def _write_usage(count):
    USAGE_FILE.write_text(json.dumps({'count': count}))

class BGBoardHandler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        # Use the parent's format string correctly, then print cleanly
        try:
            msg = format % args
            print(f"  {msg}")
        except Exception:
            pass  # never let logging crash the server

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', len(body))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def _authed_user_id(self):
        """Returns the Clerk user_id from Bearer token, or None if not authed.
        When AUTH_ENABLED is False, returns the sentinel '__open__' so save
        scoping still works (single shared workspace in local dev)."""
        if not AUTH_ENABLED:
            return '__open__'
        auth = self.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return None
        return verify_clerk_token(auth[7:])

    def _require_auth(self):
        """Send 401 + return None if not authed; otherwise return user_id."""
        user_id = self._authed_user_id()
        if not user_id:
            self.send_json({'error': 'auth_required'}, 401)
            return None
        return user_id

    def do_GET(self):
        path = self.path.split('?')[0].lstrip('/')
        if path == '' or path == 'BGBoard.html':
            path = 'BGBoard.html'
        # ── Public config (Clerk publishable key for frontend bootstrap) ──
        if path == 'config':
            self.send_json({'clerkPublishableKey': CLERK_PUBLISHABLE_KEY})
            return
        # ── Saves API (auth-gated) ─────────────────────────────
        if path == 'saves':
            self._saves_list(); return
        if path.startswith('saves/'):
            self._saves_load(path[6:]); return
        if path == 'usage':
            self.send_json({'count': _read_usage()}); return
        # ── Static files ───────────────────────────────────────
        file_path = _static_file(path)
        if file_path is None:
            self.send_response(404); self.end_headers()
            return
        ctype = STATIC_TYPES[file_path.suffix.lower()]
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', len(data))
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'POST, GET, DELETE, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.end_headers()

    def do_DELETE(self):
        m = re.match(r'^/saves/([^/]+)$', self.path)
        if m:
            self._saves_delete(m.group(1))
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        if self.path == '/parse-pdf':
            self._handle_parse_pdf()
        elif self.path == '/parse-schedule':
            self._handle_parse_schedule()
        elif self.path == '/saves':
            self._saves_create()
        elif re.match(r'^/saves/[^/]+/duplicate$', self.path):
            self._saves_duplicate(self.path.split('/')[2])
        elif re.match(r'^/saves/[^/]+/rename$', self.path):
            self._saves_rename(self.path.split('/')[2])
        elif self.path == '/usage/increment':
            count = _read_usage() + 1
            _write_usage(count)
            self.send_json({'count': count})
        else:
            self.send_response(404); self.end_headers()

    # ── Saves API ─────────────────────────────────────────────────────────────

    # ── Saves API ─────────────────────────────────────────────────────────────
    # All save endpoints require auth and scope by Clerk user_id. Each save
    # carries a `_userId` field; list filters by it, load/delete/duplicate
    # 404 (not 403) when the save isn't owned by the caller — don't leak
    # existence to other users.

    def _saves_list(self):
        user_id = self._require_auth()
        if not user_id: return
        SAVES_DIR.mkdir(exist_ok=True)
        saves = []
        for f in sorted(SAVES_DIR.glob('*.json'), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                data = json.loads(f.read_text())
                # Filter by ownership only when auth is enabled. In local-dev
                # mode (AUTH_ENABLED=False), show every save including legacy
                # ones with no _userId.
                if AUTH_ENABLED and data.get('_userId') != user_id:
                    continue
                saves.append({
                    'id':        data.get('_saveId', f.stem),
                    'name':      data.get('_saveName', 'Untitled'),
                    'savedAt':   data.get('_savedAt', ''),
                    'show':      data.get('show', {}),
                    'dayCount':  len(data.get('days', [])),
                    'roleCount': sum(len(sc.get('roles', []))
                                     for d in data.get('days', [])
                                     for sc in d.get('scenes', [])),
                })
            except Exception:
                pass
        self.send_json({'saves': saves})

    def _saves_load(self, save_id):
        user_id = self._require_auth()
        if not user_id: return
        f = SAVES_DIR / f'{save_id}.json'
        if not f.exists():
            self.send_json({'error': 'Not found'}, 404); return
        data = json.loads(f.read_text())
        if AUTH_ENABLED and data.get('_userId') != user_id:
            # 404 not 403: don't leak existence of someone else's save
            self.send_json({'error': 'Not found'}, 404); return
        self.send_json({'ok': True, 'state': data})

    def _saves_create(self):
        user_id = self._require_auth()
        if not user_id: return
        length = int(self.headers.get('Content-Length', 0))
        body   = json.loads(self.rfile.read(length))
        save_id   = body.get('id') or str(uuid.uuid4())[:8]
        # A save id is one plain name: no folders, no "..", so a save can only
        # ever be written inside SAVES_DIR (security pass, Nov 28).
        if not isinstance(save_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', save_id):
            self.send_json({'error': 'Bad save id'}, 400); return
        save_name = body.get('name', 'Untitled')
        state_data = body.get('state', {})
        # If updating an existing save, verify ownership first
        existing = SAVES_DIR / f'{save_id}.json'
        if existing.exists():
            prev = json.loads(existing.read_text())
            if AUTH_ENABLED and prev.get('_userId') and prev.get('_userId') != user_id:
                self.send_json({'error': 'Not found'}, 404); return
        state_data['_saveId']   = save_id
        state_data['_saveName'] = save_name
        state_data['_savedAt']  = body.get('savedAt', '')
        state_data['_userId']   = user_id
        SAVES_DIR.mkdir(exist_ok=True)
        (SAVES_DIR / f'{save_id}.json').write_text(json.dumps(state_data, indent=2))
        print(f"  ✓ Saved: '{save_name}' ({save_id}) for {user_id}")
        self.send_json({'ok': True, 'id': save_id})

    def _saves_delete(self, save_id):
        user_id = self._require_auth()
        if not user_id: return
        f = SAVES_DIR / f'{save_id}.json'
        if not f.exists():
            self.send_json({'error': 'Not found'}, 404); return
        data = json.loads(f.read_text())
        if AUTH_ENABLED and data.get('_userId') != user_id:
            self.send_json({'error': 'Not found'}, 404); return
        f.unlink()
        print(f"  ✓ Deleted save: {save_id}")
        self.send_json({'ok': True})

    def _saves_rename(self, save_id):
        user_id = self._require_auth()
        if not user_id: return
        f = SAVES_DIR / f'{save_id}.json'
        if not f.exists():
            self.send_json({'error': 'Not found'}, 404); return
        data = json.loads(f.read_text())
        if AUTH_ENABLED and data.get('_userId') != user_id:
            self.send_json({'error': 'Not found'}, 404); return
        length = int(self.headers.get('Content-Length', 0))
        body   = json.loads(self.rfile.read(length)) if length > 0 else {}
        new_name = (body.get('name') or '').strip()
        if not new_name:
            self.send_json({'error': 'name required'}, 400); return
        old_name = data.get('_saveName', '')
        data['_saveName'] = new_name
        f.write_text(json.dumps(data, indent=2))
        print(f"  ✓ Renamed save {save_id}: '{old_name}' → '{new_name}'")
        self.send_json({'ok': True, 'name': new_name})

    def _saves_duplicate(self, save_id):
        import copy
        user_id = self._require_auth()
        if not user_id: return
        f = SAVES_DIR / f'{save_id}.json'
        if not f.exists():
            self.send_json({'error': 'Not found'}, 404); return
        orig = json.loads(f.read_text())
        if AUTH_ENABLED and orig.get('_userId') != user_id:
            self.send_json({'error': 'Not found'}, 404); return
        length = int(self.headers.get('Content-Length', 0))
        body   = json.loads(self.rfile.read(length)) if length > 0 else {}
        new_state = copy.deepcopy(orig)
        new_id    = str(uuid.uuid4())[:8]
        new_state['_saveId']   = new_id
        new_state['_saveName'] = body.get('name', orig.get('_saveName', 'Untitled') + ' (copy)')
        new_state['_savedAt']  = body.get('savedAt', '')
        new_state['_userId']   = user_id
        # If caller opts out of standins, wipe roster + per-day overrides
        if not body.get('carryStandins', True):
            new_state['standins'] = []
            for day in new_state.get('days', []):
                day['standinOff']   = {}
                day['standinHours'] = {}
        SAVES_DIR.mkdir(exist_ok=True)
        (SAVES_DIR / f'{new_id}.json').write_text(json.dumps(new_state, indent=2))
        print(f"  ✓ Duplicated '{orig.get('_saveName')}' → '{new_state['_saveName']}' ({new_id})")
        self.send_json({'ok': True, 'id': new_id, 'state': new_state})

    def _handle_parse_pdf(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            ctype  = self.headers.get('Content-Type', '')
            print(f"  POST /parse-pdf  Content-Length={length}  Content-Type={ctype[:60]}")

            # Read however many bytes the browser says it's sending
            if length > 0:
                pdf_data = self.rfile.read(length)
            else:
                # No Content-Length — read in chunks until connection closes
                chunks = []
                while True:
                    chunk = self.rfile.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                pdf_data = b''.join(chunks)

            print(f"  Read {len(pdf_data)} bytes")

            if len(pdf_data) < 100:
                self.send_json({'error': f'Upload too small ({len(pdf_data)} bytes) — try again'}, 400)
                return

            # Write to temp file and parse
            with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tf:
                tf.write(pdf_data)
                tmp_path = tf.name

            try:
                state = self._parse_with_keepalive(tmp_path)
                scene_count = sum(len(d['scenes']) for d in state['days'])
                role_count  = sum(len(s['roles']) for d in state['days'] for s in d['scenes'])
                print(f"  ✓ Parsed: {len(state['days'])} days, {scene_count} scenes, {role_count} BG roles")
            finally:
                os.unlink(tmp_path)

        except Exception as e:
            import traceback
            traceback.print_exc()
            self.send_json({'error': str(e)}, 500)

    def _parse_with_keepalive(self, tmp_path):
        """
        Run parse_shootsked_pdf in a thread while streaming newline keepalives
        so Railway / browser proxies don't kill the connection on slow OCR jobs.
        Result is sent as a single JSON object once parsing completes.
        """
        import threading

        result_box = [None]
        error_box  = [None]

        def worker():
            try:
                result_box[0] = parse_shootsked_pdf(tmp_path)
            except Exception as exc:
                error_box[0] = exc

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        # Send chunked headers immediately so the connection stays open
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Transfer-Encoding', 'chunked')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()

        # Drip a tiny keepalive chunk every 5 s while parsing runs
        import time
        keepalive = b'  \n'   # JSON whitespace — harmless once prepended to the real payload
        while t.is_alive():
            t.join(timeout=5)
            if t.is_alive():
                # Write a chunk: hex-length CRLF data CRLF
                self.wfile.write(f'{len(keepalive):x}\r\n'.encode())
                self.wfile.write(keepalive)
                self.wfile.write(b'\r\n')
                self.wfile.flush()

        if error_box[0] is not None:
            raise error_box[0]

        body = json.dumps({'ok': True, 'state': result_box[0]}).encode()
        self.wfile.write(f'{len(body):x}\r\n'.encode())
        self.wfile.write(body)
        self.wfile.write(b'\r\n')
        # Terminating chunk
        self.wfile.write(b'0\r\n\r\n')
        self.wfile.flush()
        return result_box[0]

    def _handle_parse_schedule(self):
        """Handle /parse-schedule endpoint for Shamel and other formats"""
        if not HAS_SCHEDULE_PARSER:
            self.send_json({'error': 'Schedule parser not available'}, 501)
            return

        try:
            length = int(self.headers.get('Content-Length', 0))
            ctype  = self.headers.get('Content-Type', '')
            print(f"  POST /parse-schedule  Content-Length={length}  Content-Type={ctype[:60]}")

            # Read PDF bytes
            if length > 0:
                pdf_data = self.rfile.read(length)
            else:
                chunks = []
                while True:
                    chunk = self.rfile.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                pdf_data = b''.join(chunks)

            print(f"  Read {len(pdf_data)} bytes")

            if len(pdf_data) < 100:
                self.send_json({'error': f'Upload too small ({len(pdf_data)} bytes)'}, 400)
                return

            # Write to temp file and parse with schedule parser
            with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tf:
                tf.write(pdf_data)
                tmp_path = tf.name

            try:
                # Detect format — EP one-line (Cineapse/Showbiz) needs column-aware parsing
                import pdfplumber as _pdfplumber
                with _pdfplumber.open(tmp_path) as _pdf:
                    _sample = ''
                    for _p in _pdf.pages[:2]:
                        _words = _p.extract_words(x_tolerance=3, y_tolerance=3)
                        _sample += ' '.join(w['text'] for w in _words) + ' '
                # Detect format
                is_extras_breakdown = bool(
                    re.search(r'EXTRAS\s+BREAKDOWN', _sample, re.I) or
                    re.search(r'NUMBER\s+ROLE\s+RATES', _sample, re.I)
                )
                is_shootsked = bool(
                    re.search(r'\d{3}\s+Sc\s+\S+\s+(INT|EXT)', _sample) or  # EP one-line
                    'End of DAY' in _sample or                                 # EP one-line
                    re.search(r'Shoot\s+Day\s+#', _sample, re.I) or           # Movie Magic
                    re.search(r'End\s+Day\s+#', _sample, re.I)                # Movie Magic
                )

                if is_extras_breakdown and HAS_BREAKDOWN_PARSER:
                    print('  Format detected: Extras Breakdown')
                    bgboard_data = parse_extras_breakdown(tmp_path)
                elif is_shootsked:
                    print('  Format detected: Shooting Schedule (Movie Magic / EP one-line)')
                    bgboard_data = parse_shootsked_pdf(tmp_path)
                else:
                    print('  Format detected: heuristic (Shamel/other)')
                    bgboard_data = convert_schedule_to_bgboard(tmp_path)

                total_scenes = sum(len(day['scenes']) for day in bgboard_data['days'])
                total_roles = sum(len(scene['roles']) for day in bgboard_data['days'] for scene in day['scenes'])
                print(f"  ✓ Imported: {bgboard_data['show']['name']} — {len(bgboard_data['days'])} days, {total_scenes} scenes, {total_roles} BG roles")
                self.send_json({'ok': True, 'state': bgboard_data})
            finally:
                os.unlink(tmp_path)

        except Exception as e:
            import traceback
            # Convert the "this isn't a schedule" error to a clear user-facing
            # 400 with the doc-type message rather than a 500 with a traceback.
            try:
                from schedule_parser import WrongDocumentTypeError
                if isinstance(e, WrongDocumentTypeError):
                    self.send_json({'error': e.message, 'doc_type': e.doc_type}, 400)
                    return
            except ImportError:
                pass
            traceback.print_exc()
            self.send_json({'error': str(e)}, 500)


def main():
    # Check pdfplumber
    try:
        import pdfplumber
    except ImportError:
        print("ERROR: pdfplumber not installed.")
        print("Run: pip install pdfplumber --break-system-packages")
        sys.exit(1)

    host = '0.0.0.0'  # bind all interfaces (required for Railway)
    print(f"\n{'═'*50}")
    print(f"  Novie's BG Board Server")
    print(f"{'═'*50}")
    print(f"  Listening on {host}:{PORT}")
    if IS_LOCAL:
        print(f"  Open: http://localhost:{PORT}")
        print(f"  Press Ctrl+C to stop")
    print(f"{'═'*50}\n")

    # Auto-open browser only when running locally
    if IS_LOCAL:
        def open_browser():
            import time; time.sleep(0.5)
            webbrowser.open(f"http://localhost:{PORT}")
        threading.Thread(target=open_browser, daemon=True).start()

    server = HTTPServer((host, PORT), BGBoardHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Server stopped.")


if __name__ == '__main__':
    main()
