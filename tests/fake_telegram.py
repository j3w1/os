"""A standard-library fake of the Telegram Bot API on 127.0.0.1, for the relay tests.

It keeps Telegram's rules that the relay depends on: one getUpdates consumer at a time (a newer
request ends an older one with 409), updates retained until an offset confirms them or 24 hours
pass, getUpdates refused while a webhook is set, full Message objects from sendMessage and
editMessageText (entities, reply_markup, edit_date), plain text with caller entities echoed back,
deleteMessage (and a message that cannot be deleted), getFile and file downloads, 401 for a bad or
revoked token, 404 for an unknown method, and 429 with retry_after on request.

Not named test_*.py: it is a fixture, not a test. Every token it sees is synthetic.
"""
import email.parser
import email.policy
import hashlib
import html.parser
import http.server
import json
import socketserver
import threading
import time
import urllib.parse

RETENTION = 24 * 3600
SENDS = ('sendMessage', 'sendRichMessage', 'sendPhoto', 'sendDocument', 'sendVideo', 'sendAudio', 'sendVoice',
         'sendAnimation')
TRUE = ('answerCallbackQuery', 'sendChatAction', 'setMessageReaction', 'setMyCommands', 'deleteMyCommands',
        'setMyShortDescription', 'editForumTopic', 'sendMessageDraft', 'sendRichMessageDraft', 'logOut', 'close',
        'unpinChatMessage', 'banChatMember')


class Clock:
    """A settable clock shared by the fake and the relay."""

    def __init__(self, now=1_790_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _Html(html.parser.HTMLParser):
    """Telegram's HTML parse mode, enough of it: <b>, <i> and <code> become entities."""

    KINDS = {'b': 'bold', 'strong': 'bold', 'i': 'italic', 'em': 'italic', 'code': 'code'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text, self.entities, self.open = '', [], []

    def _offset(self):
        return len(self.text.encode('utf-16-le')) // 2

    def handle_starttag(self, tag, attrs):
        if tag in self.KINDS:
            self.open.append((tag, self._offset()))

    def handle_endtag(self, tag):
        for i in range(len(self.open) - 1, -1, -1):
            if self.open[i][0] == tag:
                _, start = self.open.pop(i)
                if self._offset() > start:
                    self.entities.append({'offset': start, 'length': self._offset() - start, 'type': self.KINDS[tag]})
                return

    def handle_data(self, data):
        self.text += data


def render(text, parse_mode):
    if parse_mode != 'HTML':
        return text, None
    p = _Html()
    p.feed(text)
    p.close()
    return p.text, (sorted(p.entities, key=lambda e: e['offset']) or None)


def fields_of(content_type, body):
    """The request's parameters, decoded loosely (the fake is not the thing under test)."""
    if not body:
        return {}
    msg = email.message_from_string('Content-Type: ' + (content_type or '') + '\n\n')
    mime = msg.get_content_type()
    if mime == 'application/json':
        return json.loads(body)
    if mime == 'application/x-www-form-urlencoded':
        raw = dict(urllib.parse.parse_qsl(body.decode()))
    elif mime == 'multipart/form-data':
        parsed = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b'Content-Type: ' + content_type.encode() + b'\r\n\r\n' + body)
        raw = {}
        for part in parsed.iter_parts():
            name = part.get_param('name', header='content-disposition')
            raw[name] = part.get_payload(decode=True) if part.get_filename() else part.get_content()
    else:
        return {}
    out = {}
    for key, value in raw.items():
        if isinstance(value, str) and value[:1] in ('{', '['):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        elif isinstance(value, str) and value.lstrip('-').isdigit():
            value = int(value)
        elif value in ('true', 'false'):
            value = value == 'true'
        out[key] = value
    return out


class Call:
    def __init__(self, method, fields, body, content_type):
        self.method, self.fields, self.body, self.content_type = method, fields, body, content_type

    def __repr__(self):
        return 'Call(' + self.method + ')'


class FakeTelegram:
    def __init__(self, token, *, username='ce_test_bot', clock=None):
        self.token = token
        self.bot_id = int(token.split(':')[0])
        self.username = username
        self.clock = clock or Clock()
        self.cond = threading.Condition()
        self.queue = []                 # [(received_at, update)], unconfirmed
        self._replays = set()           # queued object identities: one late poll response may repeat an old update
        self.next_update = 5000
        self.next_message = 100
        self.messages = {}              # (chat_id, message_id) -> message
        self.files = {}                 # file_id -> (file_path, bytes, declared size)
        self.webhook = ''
        self.calls = []
        self.command_menus = {}
        self.limited = {}               # method -> retry_after, once
        self.missing = set()            # message ids Telegram cannot find as a reply target (deleted)
        self.revoked = False
        self.me = None                  # a different getMe answer (a changed bot)
        self.pinned = []
        self.poll_gen = 0
        self.deleted = []               # (chat_id, message_id) deleteMessage removed
        self.undeletable = set()        # message ids deleteMessage refuses
        self.mangle = None              # a test's change to what sendMessage answers (the self-check)
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                fake._handle(self)

            do_GET = do_POST

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            block_on_close = False

            def server_bind(self):
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[0], self.server_address[1]

        self.server = Server(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.05), daemon=True)

    @property
    def base(self):
        return 'http://127.0.0.1:' + str(self.server.server_address[1])

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        with self.cond:
            self.poll_gen += 1
            self.cond.notify_all()
        self.server.shutdown()
        self.server.server_close()

    # ----- what the tests look at -----

    def methods(self):
        return [c.method for c in self.calls]

    def called(self, method):
        return [c for c in self.calls if c.method == method]

    def pending_ids(self):
        with self.cond:
            return [u['update_id'] for _, u in self.queue]

    # ----- what the tests inject -----

    def user(self, user_id, is_bot=False):
        return {'id': user_id, 'is_bot': is_bot, 'first_name': 'U' + str(user_id)}

    def chat(self, chat_id, kind='private'):
        return {'id': chat_id, 'type': kind, **({'first_name': 'Owner'} if kind == 'private' else {'title': 'G'})}

    def push(self, kind, payload):
        with self.cond:
            self.next_update += 1
            update = {'update_id': self.next_update, kind: payload}
            self.queue.append((self.clock(), update))
            self.cond.notify_all()
        return update

    def message(self, from_id, text, chat_id=None, chat_type='private', kind='message', entities=None, **extra):
        with self.cond:
            self.next_message += 1
            mid = self.next_message
        msg = {'message_id': mid, 'from': self.user(from_id), 'chat': self.chat(from_id if chat_id is None else chat_id,
                                                                             chat_type),
               'date': int(self.clock()), 'text': text, **extra}
        if entities:
            msg['entities'] = entities
        if kind == 'edited_message':
            msg['edit_date'] = int(self.clock())
        return self.push(kind, msg)

    def command(self, from_id, text, **extra):
        name = text.split()[0]
        return self.message(from_id, text, entities=[{'offset': 0, 'length': len(name), 'type': 'bot_command'}], **extra)

    def reply(self, from_id, text, to, kind='message', **extra):
        """The owner's reply to a message in the chat: reply_to_message is that message as Telegram copies it
        (without its own reply_to_message)."""
        target = json.loads(json.dumps(to if isinstance(to, dict) else self.messages[(from_id, to)]))
        target.pop('reply_to_message', None)
        return self.message(from_id, text, kind=kind, reply_to_message=target, **extra)

    def forwarded(self, from_id, text, **extra):
        origin = {'type': 'user', 'date': int(self.clock()), 'sender_user': self.user(99999)}
        return self.message(from_id, text, forward_origin=origin, **extra)

    def via_bot(self, from_id, text, **extra):
        return self.message(from_id, text, via_bot=self.user(77777, is_bot=True), **extra)

    def inline_query(self, from_id, query='q'):
        return self.push('inline_query', {'id': 'iq1', 'from': self.user(from_id), 'query': query, 'offset': ''})

    def callback(self, from_id, message, data, **extra):
        with self.cond:
            self.next_message += 1
            cq_id = 'cq' + str(self.next_message)
        payload = {'id': cq_id, 'from': self.user(from_id), 'chat_instance': 'ci', 'data': data, **extra}
        if message is not None:
            payload['message'] = json.loads(json.dumps(message))
        return self.push('callback_query', payload)

    def inaccessible(self, chat_id, message_id):
        return {'chat': self.chat(chat_id), 'message_id': message_id, 'date': 0}

    def add_file(self, file_id, path, data, size=None):
        self.files[file_id] = (path, data, len(data) if size is None else size)

    def redeliver(self, update):
        """Repeat the original identity, as Telegram does after an unobserved offset acknowledgement."""
        with self.cond:
            copy = json.loads(json.dumps(update))
            self.queue.append((self.clock(), copy))
            self._replays.add(id(copy))
            self.cond.notify_all()

    def edit(self, update, **changes):
        """An edit keeps the original message id and date; its update id is new."""
        message = json.loads(json.dumps(update.get('message') or update['edited_message']))
        message.update(changes, edit_date=int(self.clock()))
        return self.push('edited_message', message)

    def attachment(self, from_id, field, media, *, caption=None, **extra):
        """A native attachment has no artificial text field (captionless inputs matter to #220)."""
        with self.cond:
            self.next_message += 1
            mid = self.next_message
        message = {'message_id': mid, 'from': self.user(from_id), 'chat': self.chat(from_id),
                   'date': int(self.clock()), field: media, **extra}
        if caption is not None:
            message['caption'] = caption
        return self.push('message', message)

    # ----- the Bot API -----

    def _reply(self, h, status, doc=None, raw=None, content_type='application/json'):
        body = raw if raw is not None else json.dumps(doc).encode()
        h.send_response(status)
        h.send_header('Content-Type', content_type)
        h.send_header('Content-Length', str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    def _handle(self, h):
        length = int(h.headers.get('Content-Length') or 0)
        body = h.rfile.read(length) if length else b''
        path = urllib.parse.urlsplit(h.path).path
        prefix, _, rest = path.lstrip('/').partition('/')
        if prefix == 'file':
            token, _, file_path = rest.partition('/')
            if token != 'bot' + self.token or self.revoked:
                return self._reply(h, 401, {'ok': False, 'error_code': 401, 'description': 'Unauthorized'})
            for stored, data, _ in self.files.values():
                if stored == file_path:
                    return self._reply(h, 200, raw=data, content_type='application/octet-stream')
            return self._reply(h, 404, {'ok': False, 'error_code': 404, 'description': 'Not Found'})
        if prefix != 'bot' + self.token or self.revoked:
            return self._reply(h, 401, {'ok': False, 'error_code': 401, 'description': 'Unauthorized'})
        method = rest
        fields = fields_of(h.headers.get('Content-Type'), body)
        self.calls.append(Call(method, fields, body, h.headers.get('Content-Type')))
        limit = method
        if method == 'setMessageReaction':     # 'setMessageReaction:👍' limits only that reaction, once
            emoji = next((item.get('emoji') for item in fields.get('reaction') or () if isinstance(item, dict)), None)
            if f'{method}:{emoji}' in self.limited:
                limit = f'{method}:{emoji}'
        if limit in self.limited:
            after = self.limited.pop(limit)
            return self._reply(h, 429, {'ok': False, 'error_code': 429, 'description': 'Too Many Requests: retry after '
                                        + str(after), 'parameters': {'retry_after': after}})
        reply = fields.get('reply_parameters')
        if isinstance(reply, str):
            reply = json.loads(reply)
        if isinstance(reply, dict) and reply.get('message_id') in self.missing:
            if not reply.get('allow_sending_without_reply'):
                return self._reply(h, 400, {'ok': False, 'error_code': 400,
                                            'description': 'Bad Request: message to be replied not found'})
            fields = {k: v for k, v in fields.items() if k != 'reply_parameters'}   # Telegram drops the quote
        handler = getattr(self, '_m_' + method, None)
        if handler is not None:
            status, doc = handler(fields)
        elif method in SENDS:
            status, doc = 200, {'ok': True, 'result': self._store(fields)}
        elif method in TRUE:
            status, doc = 200, {'ok': True, 'result': True}
        else:
            status, doc = 404, {'ok': False, 'error_code': 404, 'description': 'Not Found'}
        self._reply(h, status, doc)

    def _bad(self, description):
        return 400, {'ok': False, 'error_code': 400, 'description': 'Bad Request: ' + description}

    def _store(self, fields):
        with self.cond:
            self.next_message += 1
            mid = self.next_message
        chat_id = int(fields.get('chat_id', 0))
        msg = {'message_id': mid, 'from': {'id': self.bot_id, 'is_bot': True, 'first_name': 'CE',
                                           'username': self.username},
               'chat': self.chat(chat_id), 'date': int(self.clock())}
        if 'text' in fields:
            msg['text'], entities = render(fields['text'], fields.get('parse_mode'))
            if fields.get('parse_mode') is None and isinstance(fields.get('entities'), list):
                entities = fields['entities'] or None       # plain text: the caller's entities, as sent
            if entities:
                msg['entities'] = entities
        if fields.get('caption'):
            msg['caption'] = fields['caption']
        if isinstance(fields.get('document'), bytes):
            data = fields['document']
            msg['document'] = {'file_id': 'doc-' + str(mid), 'file_unique_id': hashlib.sha256(data).hexdigest()[:16],
                               'file_size': len(data)}
        markup = fields.get('reply_markup')
        if isinstance(markup, dict) and markup.get('inline_keyboard'):
            msg['reply_markup'] = markup
        if fields.get('protect_content'):
            msg['has_protected_content'] = True
        reply = fields.get('reply_parameters') or {}
        target = self.messages.get((chat_id, reply.get('message_id') or fields.get('reply_to_message_id')))
        if target:
            msg['reply_to_message'] = json.loads(json.dumps(target))
        if self.mangle is not None:
            msg = self.mangle(msg)
        self.messages[(chat_id, mid)] = msg
        return msg

    def _m_getMe(self, fields):
        return 200, {'ok': True, 'result': self.me or {'id': self.bot_id, 'is_bot': True, 'first_name': 'CE',
                                                       'username': self.username, 'can_join_groups': False}}

    def _m_getUpdates(self, fields):
        offset, limit = int(fields.get('offset') or 0), int(fields.get('limit') or 100)
        deadline = time.monotonic() + float(fields.get('timeout') or 0)
        with self.cond:
            if self.webhook:
                return 409, {'ok': False, 'error_code': 409, 'description':
                             "Conflict: can't use getUpdates method while webhook is active"}
            self.poll_gen += 1
            mine = self.poll_gen
            self.cond.notify_all()
            while True:
                now = self.clock()
                self.queue = [(t, u) for t, u in self.queue if t > now - RETENTION
                              and (u['update_id'] >= offset or id(u) in self._replays)]
                self._replays.intersection_update(id(u) for _, u in self.queue)
                if mine != self.poll_gen:
                    return 409, {'ok': False, 'error_code': 409, 'description':
                                 'Conflict: terminated by other getUpdates request'}
                ready = [u for _, u in self.queue][:limit]
                left = deadline - time.monotonic()
                if ready or left <= 0:
                    self._replays.difference_update(id(u) for u in ready)
                    return 200, {'ok': True, 'result': json.loads(json.dumps(ready))}
                self.cond.wait(left)

    def _m_editMessageText(self, fields):
        key = (int(fields.get('chat_id', 0)), int(fields.get('message_id', 0)))
        msg = self.messages.get(key)
        if msg is None:
            return self._bad('message to edit not found')
        text, entities = render(fields.get('text', ''), fields.get('parse_mode'))
        markup = fields.get('reply_markup') if isinstance(fields.get('reply_markup'), dict) else None
        if (text, entities, markup) == (msg.get('text'), msg.get('entities'), msg.get('reply_markup')):
            return self._bad('message is not modified: specified new message content and reply markup are exactly '
                             'the same as a current content and reply markup of the message')
        msg['text'] = text
        for key_, value in (('entities', entities), ('reply_markup', markup)):
            if value:
                msg[key_] = value
            else:
                msg.pop(key_, None)
        msg['edit_date'] = int(self.clock())
        return 200, {'ok': True, 'result': json.loads(json.dumps(msg))}

    def _m_deleteMessage(self, fields):
        key = (int(fields.get('chat_id', 0)), int(fields.get('message_id', 0)))
        if key[1] in self.undeletable:
            return self._bad("message can't be deleted")
        self.messages.pop(key, None)
        self.deleted.append(key)
        return 200, {'ok': True, 'result': True}

    def _m_pinChatMessage(self, fields):
        self.pinned.append(int(fields.get('message_id', 0)))
        return 200, {'ok': True, 'result': True}

    def _m_getChat(self, fields):
        return 200, {'ok': True, 'result': self.chat(int(fields.get('chat_id', 0)))}

    @staticmethod
    def _command_menu_key(fields):
        return json.dumps(fields.get('scope') or {'type': 'default'}, sort_keys=True), fields.get('language_code', '')

    def _m_getMyCommands(self, fields):
        key = self._command_menu_key(fields)
        if key in self.command_menus:
            return 200, {'ok': True, 'result': self.command_menus[key]}
        return 200, {'ok': True, 'result': []}

    def _m_setMyCommands(self, fields):
        self.command_menus[self._command_menu_key(fields)] = fields['commands']
        return 200, {'ok': True, 'result': True}

    def _m_deleteMyCommands(self, fields):
        self.command_menus.pop(self._command_menu_key(fields), None)
        return 200, {'ok': True, 'result': True}

    def _m_createForumTopic(self, fields):
        return 200, {'ok': True, 'result': {'message_thread_id': 7, 'name': fields.get('name', ''), 'icon_color': 0}}

    def _m_sendMediaGroup(self, fields):
        return 200, {'ok': True, 'result': [self._store(fields)]}

    def _m_getFile(self, fields):
        entry = self.files.get(fields.get('file_id'))
        if entry is None:
            return self._bad('invalid file_id')
        path, _, size = entry
        return 200, {'ok': True, 'result': {'file_id': fields['file_id'], 'file_unique_id': 'u' + fields['file_id'],
                                            'file_size': size, 'file_path': path}}

    def _m_setWebhook(self, fields):
        self.webhook = fields.get('url', '')
        return 200, {'ok': True, 'result': True}

    def _m_deleteWebhook(self, fields):
        with self.cond:
            self.webhook = ''
            if fields.get('drop_pending_updates'):
                self.queue = []
                self._replays.clear()
        return 200, {'ok': True, 'result': True}

    def _m_getWebhookInfo(self, fields):
        with self.cond:
            pending = len(self.queue)
        return 200, {'ok': True, 'result': {'url': self.webhook, 'has_custom_certificate': False,
                                            'pending_update_count': pending}}
