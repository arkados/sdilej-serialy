"""Authenticated encryption for Sdilej sessions saved outside the checkout."""
import base64
import hashlib
import hmac
from http.cookiejar import Cookie
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from cryptography.fernet import Fernet, InvalidToken
import requests

from .media.sdilej import BASE_URL, LOGIN_PAGE, USER_AGENT, SdilejError


class SourceSessionCache:
    def __init__(self, directory, key, email, password):
        self.directory = Path(directory)
        master = base64.b64decode(key, altchars=b'-_', validate=True)
        if len(master) != 32:
            raise ValueError('Invalid source session cache key')
        credentials = json.dumps([email, password]).encode()
        digest = hmac.digest(master, b'sdilej-cookie-encryption/v1\0' + credentials, hashlib.sha256)
        name = hmac.digest(master, b'sdilej-cookie-name/v1\0' + credentials, hashlib.sha256).hex()
        self.cipher = Fernet(base64.urlsafe_b64encode(digest))
        self.path = self.directory / f'{name}.fernet'

    @staticmethod
    def allowed(cookie):
        return cookie.domain.lstrip('.').lower() in {'sdilej.cz', 'www.sdilej.cz'} and not cookie.is_expired()

    def load(self, session):
        try:
            if self.path.is_symlink() or self.path.stat().st_size > 64 * 1024:
                return False
            payload = json.loads(self.cipher.decrypt(self.path.read_bytes()))
            for saved in payload:
                rest = saved.pop('_rest')
                cookie = Cookie(**saved, rest=rest)
                if self.allowed(cookie):
                    session.cookies.set_cookie(cookie)
        except (FileNotFoundError, InvalidToken, TypeError, ValueError, KeyError, AttributeError):
            session.cookies.clear()
            return False
        return any(cookie.name == 'SDILEJ' for cookie in session.cookies)

    def save(self, session):
        cookies = [c.__dict__ for c in session.cookies if self.allowed(c)]
        if not any(c['name'] == 'SDILEJ' for c in cookies):
            return
        encrypted = self.cipher.encrypt(json.dumps(cookies, separators=(',', ':')).encode())
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.directory, delete=False) as output:
            pending = Path(output.name)
            try:
                output.write(encrypted)
                output.close()
                pending.replace(self.path)
            finally:
                pending.unlink(missing_ok=True)

    def restore(self):
        session = requests.Session()
        accepted = False
        try:
            if not self.load(session):
                return None
            session.headers.update({'User-Agent': USER_AGENT})
            profile = session.get(f'{BASE_URL}/nastaveni', allow_redirects=False, timeout=30)
            redirected_to = urljoin(BASE_URL, profile.headers.get('Location', ''))
            if profile.status_code == 401 or (
                    profile.is_redirect and urlsplit(redirected_to)._replace(query='', fragment='').geturl() == LOGIN_PAGE):
                self.path.unlink(missing_ok=True)
                return None
            profile.raise_for_status()
            if (profile.status_code != 200
                    or not BeautifulSoup(profile.text, 'html.parser').select_one('.settings-card')
                    or not any(cookie.name == 'SDILEJ' and self.allowed(cookie) for cookie in session.cookies)):
                raise SdilejError('Cached source session verification is inconclusive')
            session.source_settings_html = profile.text
            session.source_session_restored = accepted = True
            return session
        finally:
            if not accepted:
                session.close()
