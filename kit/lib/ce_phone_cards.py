"""The approved phone start card shared by the controller, relay and owner admission."""

import datetime
import re

import ce_browser_instances as instances


def phone_record(phones):
    """Read the single device record from a list or mapping."""
    if phones == [] or phones == {}:
        return None
    if isinstance(phones, dict):
        phones = [phones] if 'id' in phones else list(phones.values())
    if not isinstance(phones, list) or len(phones) != 1 or not isinstance(phones[0], dict):
        raise ValueError('Configure at most one phone record.')
    row = phones[0]
    ident = row.get('id')
    if not isinstance(ident, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,31}', ident):
        raise ValueError('The phone id must be a short lowercase word.')
    # These names already hold the dev phone lease and the shared app routes.
    if ident in ('dev', 'routes'):
        raise ValueError('The phone id conflicts with an existing state file.')
    return row


def configured_phone_id():
    """Share one startup identity across admission, the relay and the controller."""
    try:
        settings = instances.protected_json_file(instances.MAIN.settings, private=False, refusal=ValueError, unique=None)
        if isinstance(settings, dict):
            row = phone_record(settings.get('phones', []))
            if row is not None:
                return row['id']
    except (OSError, ValueError):
        # The controller separately validates the full record before enabling the phone.
        pass
    return 'phone'


PHONE_ID = configured_phone_id()

# Skip an IPv4 address but capture the port after its colon. Keep signs on
# standalone numbers so a negative port fails validation instead of changing value.
FOLD_REPLY_NUMBERS = re.compile(
    r'(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])'
    r'|(?<![\w.+\-−])([+\-−]?[0-9]+)(?!\w|\.[0-9])'
)
#: Asia/Shanghai, which has no daylight saving time: the zone j3w1 reads times in.
CHINA_TIME = datetime.timezone(datetime.timedelta(hours=8))
FOLD_SETUP_EXPIRY_S = 300
FOLD_PORT_HINT_TTL_S = 900
FOLD_READY_PORT = re.compile(
    r'(?i)^\s*(fold\s+ready)\b'
    r'(?:\s*[:,\-]\s*|\s+)'
    r'(?:port\s*[:=\-]?\s*)?'
    r'(?:(?:[0-9]{1,3}\.){3}[0-9]{1,3}:)?'
    r'([0-9]{4,5})(?![0-9])'
    r'(.*)$',
    re.DOTALL,
)
FOLD_START_REFERENCE = f'phone-start-{PHONE_ID}'
FOLD_VNC_START_PROMPT = 'Start droidVNC-NG on phone.'
FOLD_ADB_START_PROMPT = (
    'On phone, connect to Wi-Fi, then turn on Wireless debugging in Settings → Developer options. '
    "Tap Started when it's on."
)
FOLD_ADB_PAIR_PROMPT = (
    FOLD_ADB_START_PROMPT + ' For first setup, tap Pair device with pairing code before you tap Started, '
    'and leave the pairing screen open.'
)
FOLD_START_PROMPTS = (FOLD_VNC_START_PROMPT, FOLD_ADB_START_PROMPT, FOLD_ADB_PAIR_PROMPT)
FOLD_START_OPTIONS = ('Started', 'Not now')
LEGACY_FOLD_SETUP_CODE_TEXTS = (
    'phone setup\n\n'
    '1. Open droidVNC-NG and tap Start. Allow its battery-optimisation exemption so it stays awake.\n\n'
    '2. Open Settings → Developer options → Wireless debugging. Note the port in IP address & Port, '
    'then tap Pair device with pairing code.\n\n'
    'Reply directly to this protected card with three numbers separated by spaces: the pairing port, '
    'the debugging port, then the six-digit pairing code.',
    'phone setup\n\n'
    'Open Settings → Developer options → Wireless debugging. Turn it off and back on if it is already on. '
    'Note the new port in IP address & Port. Tap Pair device with pairing code and leave that screen open.\n\n'
    'Reply directly to this protected card with three fresh numbers separated by spaces: the pairing port, '
    'the debugging port, then the six-digit pairing code. Enter the port numbers without the IP addresses.',
    'phone setup\n\n'
    'Open Settings → Developer options → Wireless debugging. Turn it off and back on if it is already on. '
    'Note the new port in IP address & Port. Tap Pair device with pairing code and leave that screen open.\n\n'
    'Reply directly to this protected card with the pairing port, the debugging port, and the six-digit '
    'pairing code. You can include IP addresses, labels, or commas.\n\n'
    'Example with made-up numbers:\n37121 41993 482915',
)
FOLD_SETUP_CODE_TEXT = (
    'phone setup\n\n'
    'Open Settings → Developer options → Wireless debugging → Pair device with pairing code. '
    'In that dialog, find the pairing port after the IP address and the six-digit pairing code. '
    'Leave the dialog open.\n\n'
    'Reply directly to this card with those two numbers. You can include IP addresses, labels, or commas. '
    'If you also have the connection port from IP address & Port on the main Wireless debugging screen, '
    'put it between the pairing port and code.\n\n'
    'Example with made-up numbers:\n37121 482915'
)
LEGACY_FOLD_CONNECTION_PORT_TEXTS = (
    'phone connection port\n\n'
    'On the main Wireless debugging screen, look under IP address & Port. '
    'Reply directly to this card with the number after the IP address.',
)
FOLD_CONNECTION_PORT_TEXT = (
    'phone connection port\n\n'
    'On the main Wireless debugging screen, look under IP address & Port. '
    'Reply directly to this card with the number after the IP address.\n\n'
    '{deadline}'
)
FOLD_PORT_HEADSUP_TEXT = (
    'The phone needs its wireless-debugging port: open Developer options and reply on the next card.'
)
FOLD_PORT_TIMEOUT_TEXT = (
    'The phone’s wireless debugging port did not answer over Tailscale. '
    'In Tailscale → App split tunneling → ⋮, choose Exclude selected apps and leave all apps unselected.'
)


def china_expiry_words(created: float, expires: float) -> str:
    """`Expires 19:02.` in China time; the weekday is added when it crosses midnight."""
    made = datetime.datetime.fromtimestamp(created, CHINA_TIME)
    ends = datetime.datetime.fromtimestamp(expires, CHINA_TIME)
    day = '' if ends.date() == made.date() else ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[ends.weekday()] + ' '
    return f'Expires {day}{ends.hour:02d}:{ends.minute:02d}.'


def _valid_upfront_port(digits: str) -> int | None:
    if not digits.isdigit() or len(digits) > 5:
        return None
    port = int(digits)
    return port if 1024 <= port <= 65535 and port != 5555 else None


FOLD_START_PORT_REPLY = re.compile(
    r'(?i)^\s*(?:(?:started|ready|fold\s+ready|on|done)\b(?:\s*[:,\-]\s*|\s+)?)?'
    r'(?:port\s*[:=\-]?\s*)?'
    r'(?:(?:[0-9]{1,3}\.){3}[0-9]{1,3}:)?'
    r'([0-9]{4,5})\s*\.?\s*$'
)


def extract_fold_port_from_text(text: str) -> int | None:
    """Return one valid wireless-debugging port from an explicit port reply to a phone start card, else None."""
    if not isinstance(text, str):
        return None
    match = FOLD_START_PORT_REPLY.fullmatch(text)
    if match is None:
        return None
    return _valid_upfront_port(match.group(1))


def extract_fold_ready_port(text: str) -> tuple[int, str] | None:
    """Extract (port, sanitized_text) from a plain 'fold ready <port>' message, else None."""
    if not isinstance(text, str):
        return None
    match = FOLD_READY_PORT.fullmatch(text)
    if match is None:
        return None
    port = _valid_upfront_port(match.group(2))
    if port is None:
        return None
    head, tail = match.group(1), match.group(3).lstrip(' \t')
    if tail and tail[0] in ',;:-–—':
        sanitized = f'{head}{tail}'.strip()
    elif tail:
        sanitized = f'{head} {tail}'.strip()
    else:
        sanitized = head
    return port, sanitized
