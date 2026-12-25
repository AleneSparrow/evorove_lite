"""A real local SMTP server (aiosmtpd) and a real, minimal IMAPS server,
both on 127.0.0.1 with a throwaway TLS certificate -- for the end-to-end
test to connect Settings' "Other" email provider to an actual mailbox over
the wire, the same as a real client would, and to let the real
app.outreach.send_first_letters / poll_replies pipeline talk real SMTP/IMAP
instead of the in-memory FakeSmtp/fake_imap doubles the rest of the suite
uses.

The IMAP server implements only the commands app.outreach.imap_fetch and
app.business_setup's connectivity check actually issue: LOGIN, SELECT
INBOX, UID SEARCH ALL / UID SEARCH UID n:* / UID SEARCH SINCE <date>, UID
FETCH (BODY.PEEK[]), LOGOUT. It is not a general-purpose IMAP server.
"""
import asyncio
import re
import socket
import ssl
import subprocess
import threading
from email.message import EmailMessage

from aiosmtpd.controller import Controller


def make_cert(tmp_path):
    cert, key = tmp_path / 'mailcert.pem', tmp_path / 'mailkey.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(cert), '-days', '1', '-subj', '/CN=localhost'],
                   check=True, capture_output=True)
    return cert, key


class SmtpCatcher:
    """A real SMTP server: every message actually sent to it (SMTP STARTTLS,
    AUTH PLAIN) is stored, raw, for the test to inspect or forward into the
    IMAP server below as the "client's" inbox."""

    def __init__(self, cert, key, user='sales@acme.example', password='smtp-secret'):
        self.received = []
        self.user, self.password = user, password
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        self.port = sock.getsockname()[1]
        sock.close()
        handler = self
        controller_self = self

        class Handler:
            async def handle_DATA(self, server, session, envelope):
                controller_self.received.append(envelope.content)
                return '250 Message accepted for delivery'

        def auth_callback(mechanism, login, password):
            return login.decode() == controller_self.user and password.decode() == controller_self.password

        self.controller = Controller(Handler(), hostname='127.0.0.1', port=self.port,
                                     tls_context=context, require_starttls=True, auth_required=True,
                                     auth_require_tls=True, auth_callback=auth_callback)

    def start(self):
        self.controller.start()

    def stop(self):
        self.controller.stop()


class ImapStub:
    """A real IMAPS server (implicit TLS on connect, like imaplib.IMAP4_SSL
    expects) backed by an in-memory list of raw RFC 5322 messages. inject()
    adds a message as though the client had just replied."""

    LITERAL = re.compile(rb'\{(\d+)\}$')

    def __init__(self, cert, key, user='sales@acme.example', password='imap-secret'):
        self.user, self.password = user, password
        self.messages = []  # list of (uid, raw_bytes)
        self._next_uid = 1
        self.uidvalidity = 1
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self._ssl_context = context
        self._sock = socket.socket()
        self._sock.bind(('127.0.0.1', 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(8)
        self._stop = False
        self._thread = threading.Thread(target=self._serve_forever, daemon=True)

    def inject(self, raw_bytes):
        uid = self._next_uid
        self._next_uid += 1
        self.messages.append((uid, raw_bytes))
        return uid

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop = True
        try:
            closer = socket.create_connection(('127.0.0.1', self.port), timeout=1)
            closer.close()
        except OSError:
            pass
        self._sock.close()

    def _serve_forever(self):
        while not self._stop:
            try:
                raw_conn, _ = self._sock.accept()
            except OSError:
                return
            if self._stop:
                raw_conn.close()
                return
            try:
                conn = self._ssl_context.wrap_socket(raw_conn, server_side=True)
            except ssl.SSLError:
                raw_conn.close()
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _send(self, conn, line):
        conn.sendall(line if isinstance(line, bytes) else line.encode())

    def _readline(self, buf):
        while b'\r\n' not in buf['data']:
            chunk = buf['conn'].recv(4096)
            if not chunk:
                return None, buf['data']
            buf['data'] += chunk
        line, _, rest = buf['data'].partition(b'\r\n')
        buf['data'] = rest
        return line, rest

    def _read_exact(self, buf, n):
        while len(buf['data']) < n:
            chunk = buf['conn'].recv(4096)
            if not chunk:
                break
            buf['data'] += chunk
        value, buf['data'] = buf['data'][:n], buf['data'][n:]
        return value

    def _handle(self, conn):
        buf = {'conn': conn, 'data': b''}
        authed = False
        try:
            self._send(conn, '* OK IMAP4rev1 Service Ready\r\n')
            while True:
                line, _ = self._readline(buf)
                if line is None:
                    return
                parts = line.decode(errors='replace').split(' ', 2)
                if len(parts) < 2:
                    continue
                tag, cmd = parts[0], parts[1].upper()
                rest = parts[2] if len(parts) > 2 else ''
                if cmd == 'LOGIN':
                    user, _, password = rest.strip().partition(' ')
                    user, password = user.strip('"'), password.strip('"')
                    authed = user == self.user and password == self.password
                    self._send(conn, f'{tag} {"OK" if authed else "NO"} LOGIN completed\r\n')
                elif cmd in ('SELECT', 'EXAMINE') and authed:
                    count = len(self.messages)
                    self._send(conn, f'* {count} EXISTS\r\n* 0 RECENT\r\n'
                                     f'* OK [UIDVALIDITY {self.uidvalidity}] UIDs valid\r\n'
                                     f'* OK [UIDNEXT {self._next_uid}] Predicted next UID\r\n')
                    self._send(conn, f'{tag} OK [READ-ONLY] {cmd} completed\r\n')
                elif cmd == 'UID' and authed:
                    self._handle_uid(conn, tag, rest.strip())
                elif cmd == 'LOGOUT':
                    self._send(conn, '* BYE logging out\r\n')
                    self._send(conn, f'{tag} OK LOGOUT completed\r\n')
                    return
                elif cmd == 'CAPABILITY':
                    self._send(conn, '* CAPABILITY IMAP4rev1\r\n')
                    self._send(conn, f'{tag} OK CAPABILITY completed\r\n')
                elif cmd == 'NOOP':
                    self._send(conn, f'{tag} OK NOOP completed\r\n')
                else:
                    self._send(conn, f'{tag} BAD command unknown or not authenticated\r\n')
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _matching_uids(self, query):
        query = query.strip()
        if query.upper() == 'ALL':
            return [uid for uid, _ in self.messages]
        match = re.match(r'UID\s+(\d+):\*', query, re.IGNORECASE)
        if match:
            floor = int(match[1])
            return [uid for uid, _ in self.messages if uid >= floor]
        if query.upper().startswith('SINCE'):
            return [uid for uid, _ in self.messages]
        return []

    def _handle_uid(self, conn, tag, rest):
        sub, _, rest = rest.partition(' ')
        sub = sub.upper()
        if sub == 'SEARCH':
            uids = self._matching_uids(rest)
            body = ' '.join(str(uid) for uid in sorted(uids))
            self._send(conn, f'* SEARCH {body}\r\n'.replace('SEARCH  ', 'SEARCH '))
            self._send(conn, f'{tag} OK UID SEARCH completed\r\n')
        elif sub == 'FETCH':
            uid_text, _, _ = rest.partition(' ')
            uid = int(uid_text)
            raw = next((data for stored_uid, data in self.messages if stored_uid == uid), b'')
            header = f'* 1 FETCH (UID {uid} BODY[] {{{len(raw)}}}\r\n'.encode()
            self._send(conn, header)
            self._send(conn, raw)
            self._send(conn, b')\r\n')
            self._send(conn, f'{tag} OK UID FETCH completed\r\n')
        else:
            self._send(conn, f'{tag} BAD unsupported UID subcommand\r\n')


def client_reply_message(*, sender, to, subject, body, in_reply_to=None, references=None):
    message = EmailMessage()
    message['From'] = sender
    message['To'] = to
    message['Subject'] = subject
    if in_reply_to:
        message['In-Reply-To'] = in_reply_to
    if references:
        message['References'] = references
    message.set_content(body)
    return message.as_bytes()
