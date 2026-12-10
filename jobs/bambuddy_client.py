"""Bambuddy REST API details and a small client, with no Django imports.

Shared by the Django side (jobs/bambuddy.py, which fills the settings in)
and by the print agent on the school Pi (agent/johncad_agent.py), which runs
without Django. Every Bambuddy-specific detail (paths, field names, header
names, status values) lives here so it can be corrected in one place.

Checked against Bambuddy's source (github.com/maziggy/bambuddy, commit
98ecaf5, 2026-10-22): backend/app/api/routes/library.py and print_queue.py,
schemas/library.py and print_queue.py, core/auth.py, and
services/notification_service.py. Not yet checked against a running
instance; Bambuddy's API browser is at <BAMBUDDY_URL>/docs.
"""
import re

import requests

API_PREFIX = '/api/v1'
# core/auth.py accepts X-API-Key or "Authorization: Bearer bb_...". The key
# needs Bambuddy's "Manage Library" (upload), "Add to queue" (enqueue and
# start a staged item) and "Read status" (polling) permissions.
API_KEY_HEADER = 'X-API-Key'

# POST /library/files/ takes a multipart "file" and returns
# FileUploadResponse {"id", "filename", ...}.
UPLOAD_PATH = '/library/files/'
UPLOAD_FIELD = 'file'

# POST /queue/ takes PrintQueueItemCreate: either archive_id or
# library_file_id, plus printer_id and manual_start ("staged": the item waits
# for POST /queue/{id}/start). Returns PrintQueueItemResponse {"id", ...}.
QUEUE_PATH = '/queue/'
QUEUE_ITEM_PATH = '/queue/{item_id}'
START_PATH = '/queue/{item_id}/start'
# POST /queue/{id}/cancel marks a pending item (staged or not) "cancelled";
# 400 for any other status, 404 if it's gone. Covered by the API key's "Add
# to queue" (print_queue.py on main, read 2026-12-04; not yet run against a
# live Bambuddy).
CANCEL_PATH = '/queue/{item_id}/cancel'

# PrintQueueItem.status: pending, printing, completed, failed, skipped,
# cancelled. Used for status polling; "pending" maps to no event.
QUEUE_STATUS_EVENTS = {
    'printing': 'started',
    'completed': 'completed',
    'failed': 'failed',
    'skipped': 'failed',
    'cancelled': 'failed',
}
# What queue_item_status() returns when Bambuddy no longer has the item.
MISSING = 'missing'

# Printers (https://wiki.bambuddy.cool/reference/api/, "Printers", read
# 2026-11-13; not yet run against a live Bambuddy). POST /printers takes
# {"name", "ip_address", "access_code", "serial_number"}. GET /printers lists
# [{"id", "name", "ip_address", "serial_number", "model", ...}].
# GET /printers/{id}/status has "connected": true once Bambuddy has reached the
# printer. DELETE /printers/{id}?delete_archives=false removes one.
# Listing and status work with the API key ("Read status"; a key limited to
# some printers doesn't see a new one). Adding and deleting printers need
# printers:create / printers:delete, which Bambuddy never grants an API key
# (403 "API keys cannot be used for administrative operations", core/auth.py
# on main, read 2026-12-02), so those two calls use a Bambuddy user's login.
PRINTERS_PATH = '/printers/'
PRINTER_PATH = '/printers/{printer_id}'
PRINTER_STATUS_PATH = '/printers/{printer_id}/status'

# POST /auth/login takes {"username", "password"} and returns
# {"access_token", "token_type": "bearer", ...}, or {"requires_2fa": true,
# ...} with no token when the user has two-factor login. The token is sent
# as "Authorization: Bearer <token>" and lasts 24 hours by default.
LOGIN_PATH = '/auth/login'

# GET /printers/{id}/status is PrinterStatus (schemas/printer.py, read at
# Bambuddy commit 960cf41, 2026-11-29): "state" is the printer's gcode_state
# (IDLE, PREPARE, RUNNING, PAUSE, FINISH, FAILED), "progress" 0-100,
# "remaining_time" in minutes, "layer_num"/"total_layers", "subtask_name" (the
# print's name), "hms_errors" [{"description"}], "awaiting_plate_clear",
# "tray_now" (loaded tray; 255 = none) and the spools: "ams" [{"tray": [...]}]
# and "vt_tray" (external spool), each tray with "tray_type"/"tray_sub_brands",
# "state" (9 empty, 10 spool present, 11 loaded) and "exists" (None = unknown).
NO_TRAY = 255
SPOOL_STATES = {10, 11}
# States in which the printer is working on a print.
BUSY_STATES = {'PREPARE', 'RUNNING', 'PAUSE'}
# What JohnCad keeps of a printer's status: summarize_printer_status() makes
# it on the agent, clean_printer_status() checks it on the site. `print_name`
# is the printer's subtask name and `print_file` its gcode_file (a path such
# as "/Metadata/plate_1.gcode", or the .3mf name on some firmware): together
# they tell a JohnCad job (johncad-job-<id>) from a print started elsewhere.
STATUS_FIELDS = {
    'connected': bool, 'state': str, 'print_name': str, 'print_file': str, 'error': str,
    'progress': int, 'remaining_minutes': int, 'layer': int, 'total_layers': int,
    'filament': bool, 'spools': list, 'plate_needs_clearing': bool,
}

# Camera (api/routes/camera.py at commit 960cf41): GET
# /printers/{id}/camera/snapshot returns one JPEG frame (Bambuddy captures it,
# up to 15 s; 503 while its own live view is starting). It takes no API key,
# only "?token=" from POST /printers/camera/stream-token, which the API key
# gets with "Read status" and which lasts 60 minutes.
CAMERA_TOKEN_PATH = '/printers/camera/stream-token'
SNAPSHOT_PATH = '/printers/{printer_id}/camera/snapshot'
JPEG_START = b'\xff\xd8'
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024

# Print archives (archives.py on main, read 2026-12-04; not yet run against a
# live Bambuddy): every print a printer runs, however it was started. GET
# /archives/?limit= returns a bare list, newest first, each with "id",
# "printer_id", "print_name", "filename", "status" and "started_at" (naive
# ISO, UTC). Needs the key's "Read status".
ARCHIVES_PATH = '/archives/'
ARCHIVE_LIMIT = 50
# What JohnCad keeps of an archive: summarize_archive() on the agent,
# clean_print_run() on the site.
RUN_FIELDS = ('id', 'printer_id', 'name', 'file', 'status', 'started_at')
RUN_STATUS_EVENTS = {
    'printing': 'started',
    'completed': 'completed',
    'failed': 'failed',
    'aborted': 'failed',
    'cancelled': 'failed',
}

UPLOAD_NAME = 'johncad-job-{job_id}.gcode.3mf'
JOB_NAME_RE = re.compile(r'\bjohncad-job-(\d+)\b')


def upload_name(job_id):
    return UPLOAD_NAME.format(job_id=job_id)


def job_id_from_names(*names):
    """The JohnCad job id in a print's name or file (johncad-job-<id>; the
    printer may report it as johncad-job-5, johncad-job-5.3mf, ...), or None
    for a print that isn't a JohnCad job."""
    for name in names:
        match = JOB_NAME_RE.search(str(name or ''))
        if match:
            return int(match.group(1))
    return None


def summarize_archive(data):
    """The part of a Bambuddy print archive JohnCad keeps, or None if it
    isn't one."""
    if not isinstance(data, dict):
        return None
    run = clean_print_run({
        'id': data.get('id'),
        'printer_id': data.get('printer_id'),
        'name': data.get('print_name'),
        'file': data.get('filename'),
        'status': data.get('status'),
        'started_at': data.get('started_at'),
    })
    return run if run['id'] is not None else None


def clean_print_run(data):
    """`data` reduced to RUN_FIELDS: ids as ints (None if not), text short,
    times left as the strings Bambuddy sent (the site parses them)."""
    data = data if isinstance(data, dict) else {}
    clean = {}
    for name in RUN_FIELDS:
        value = data.get(name)
        if name in ('id', 'printer_id'):
            value = as_int(value)
            clean[name] = value if isinstance(value, int) and value > 0 else None
        else:
            clean[name] = str(value or '').strip()[:200]
    clean['status'] = clean['status'].lower()
    return clean


class BambuddyNotConfigured(Exception):
    pass


class BambuddyError(Exception):
    pass


def as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _has_spool(tray):
    if tray.get('exists') is not None:
        return tray['exists'] is True
    if tray.get('state') is not None:
        return tray['state'] in SPOOL_STATES
    return bool(tray.get('tray_type'))


def summarize_printer_status(data):
    """The part of Bambuddy's PrinterStatus that JohnCad shows teachers."""
    data = data if isinstance(data, dict) else {}
    trays = [tray for unit in data.get('ams') or [] if isinstance(unit, dict)
             for tray in unit.get('tray') or []] + list(data.get('vt_tray') or [])
    spools = [tray for tray in trays if isinstance(tray, dict) and _has_spool(tray)]
    errors = [e.get('description') for e in data.get('hms_errors') or [] if isinstance(e, dict)]
    return clean_printer_status({
        'connected': data.get('connected') is True,
        'state': data.get('state'),
        'print_name': data.get('subtask_name'),
        'print_file': data.get('gcode_file'),
        'error': next((e for e in errors if e), ''),
        'progress': data.get('progress'),
        'remaining_minutes': data.get('remaining_time'),
        'layer': data.get('layer_num'),
        'total_layers': data.get('total_layers'),
        'filament': as_int(data.get('tray_now', NO_TRAY)) != NO_TRAY or bool(spools),
        'spools': sorted({t.get('tray_sub_brands') or t.get('tray_type') or '' for t in spools} - {''}),
        'plate_needs_clearing': data.get('awaiting_plate_clear') is True,
    })


def clean_printer_status(data):
    """`data` reduced to STATUS_FIELDS with the right types: numbers are
    non-negative ints or None, text is short, unknown keys are dropped."""
    clean = {}
    for name, kind in STATUS_FIELDS.items():
        value = data.get(name) if isinstance(data, dict) else None
        if kind is bool:
            clean[name] = value is True
        elif kind is int:
            try:
                clean[name] = max(int(float(value)), 0)
            except (TypeError, ValueError, OverflowError):
                clean[name] = None
        elif kind is list:
            clean[name] = [str(v)[:40] for v in value[:8]] if isinstance(value, list) else []
        else:
            clean[name] = str(value or '').strip()[:200]
    clean['state'] = clean['state'].upper()
    if clean['progress'] is not None:
        clean['progress'] = min(clean['progress'], 100)
    return clean


class BambuddyClient:
    def __init__(self, base_url, api_key, timeout=60, admin_username='', admin_password=''):
        if not base_url or not api_key:
            raise BambuddyNotConfigured('BAMBUDDY_URL and BAMBUDDY_API_KEY must be set.')
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.timeout = timeout
        # A Bambuddy user for adding and removing printers (see LOGIN_PATH).
        self.admin_username = admin_username
        self.admin_password = admin_password
        self._token = None          # in memory only
        self._camera_token = None

    @property
    def can_manage_printers(self):
        return bool(self.admin_username and self.admin_password)

    def _send(self, method, path, headers, **kwargs):
        url = self.base_url + API_PREFIX + path
        try:
            return requests.request(method, url, headers=headers, timeout=self.timeout, **kwargs)
        except requests.RequestException as exc:
            raise BambuddyError(f'Could not reach Bambuddy at {self.base_url}: {exc}') from exc

    def _request(self, method, path, admin=False, **kwargs):
        """Call Bambuddy with the API key, or with admin=True as the
        admin user (logging in again once if the token has expired)."""
        if admin:
            response = self._send(method, path, self._admin_headers(), **kwargs)
            if response.status_code == 401:
                self._token = None
                response = self._send(method, path, self._admin_headers(), **kwargs)
        else:
            response = self._send(method, path, {API_KEY_HEADER: self.api_key}, **kwargs)
        return self._result(method, path, response)

    @staticmethod
    def _result(method, path, response):
        if response.status_code >= 400:
            raise BambuddyError(
                f'Bambuddy {method} {path} returned {response.status_code}: {response.text[:500]}'
            )
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise BambuddyError(
                f'Bambuddy {method} {path} returned non-JSON: {response.text[:200]}'
            ) from exc

    def _admin_headers(self):
        return {'Authorization': f'Bearer {self.admin_token()}'}

    def admin_token(self):
        """Log in as the admin user (once; the token is reused until it
        expires). Raises BambuddyNotConfigured without a username/password."""
        if not self.can_manage_printers:
            raise BambuddyNotConfigured(
                'Adding printers needs BAMBUDDY_ADMIN_USERNAME and BAMBUDDY_ADMIN_PASSWORD.')
        if self._token is None:
            response = self._send('POST', LOGIN_PATH, {}, json={
                'username': self.admin_username, 'password': self.admin_password,
            })
            if response.status_code == 401:
                raise BambuddyError(
                    f'Bambuddy refused the login for "{self.admin_username}": check '
                    'BAMBUDDY_ADMIN_USERNAME and BAMBUDDY_ADMIN_PASSWORD.')
            data = self._result('POST', LOGIN_PATH, response)
            if isinstance(data, dict) and data.get('requires_2fa'):
                raise BambuddyError(
                    f'The Bambuddy user "{self.admin_username}" has two-factor login '
                    'switched on; the agent cannot use it.')
            token = data.get('access_token') if isinstance(data, dict) else None
            if not token:
                raise BambuddyError('Bambuddy login returned no access_token.')
            self._token = token
        return self._token

    @staticmethod
    def _id(data, what):
        if isinstance(data, dict) and data.get('id') not in (None, ''):
            return str(data['id'])
        raise BambuddyError(f'Bambuddy {what} response has no id: {data!r}'[:500])

    def upload_file(self, fileobj, filename):
        """Upload a sliced .gcode.3mf to Bambuddy's library. Returns its file id."""
        data = self._request('POST', UPLOAD_PATH, files={UPLOAD_FIELD: (filename, fileobj)})
        return self._id(data, 'upload')

    def enqueue(self, file_id, printer_id, manual_start, print_options=None):
        """Add a library file to a printer's queue. Returns the queue item id.
        With manual_start the item waits for start_item() (plate cleared).
        `print_options` (see print_options()) go in the queue item as they are."""
        body = {
            'library_file_id': as_int(file_id),
            'printer_id': as_int(printer_id),
            'manual_start': bool(manual_start),
            **(print_options or {}),
        }
        return self._id(self._request('POST', QUEUE_PATH, json=body), 'queue')

    @staticmethod
    def print_options(bed_levelling=False, first_layer_inspection=False):
        """Queue item fields that make the printer check before and while it
        prints (Bambuddy's PrintQueueItemCreate). Left out, Bambuddy uses
        bed_levelling "auto" (the printer decides) and layer_inspect False.
        True is sent, not "on": Bambuddy reads True as "on", and older
        Bambuddy versions took a plain bool."""
        options = {}
        if bed_levelling:
            options['bed_levelling'] = True
        if first_layer_inspection:
            options['layer_inspect'] = True
        return options

    def start_item(self, queue_id):
        """Release a staged queue item: the plate is clear, print it next.

        Bambuddy answers 409 if the loaded spool looks short on filament, and
        400 if the item is no longer pending; both raise BambuddyError.
        """
        self._request('POST', START_PATH.format(item_id=queue_id))

    def cancel_item(self, queue_id):
        """Cancel a pending queue item so it can't be started any more.
        Returns True if this cancelled it, False if it was no longer pending
        (printing, done or gone). A refusal is checked by reading the item:
        if it is still pending (e.g. this Bambuddy has no cancel route, which
        is a 404 too) BambuddyError is raised, so the cancel is retried."""
        try:
            self._request('POST', CANCEL_PATH.format(item_id=queue_id))
        except BambuddyError as exc:
            if ' returned 400:' not in str(exc) and ' returned 404:' not in str(exc):
                raise
            if self.queue_item_status(queue_id) == 'pending':
                raise BambuddyError(f'Queue item {queue_id} is still pending: {exc}') from exc
            return False
        return True

    def recent_archives(self, limit=ARCHIVE_LIMIT):
        """summarize_archive() of the newest print archives, all printers."""
        data = self._request('GET', ARCHIVES_PATH, params={'limit': limit})
        if not isinstance(data, list):
            raise BambuddyError(f'Bambuddy archive list is not a list: {data!r}'[:500])
        return [run for run in map(summarize_archive, data) if run is not None]

    def queue_item(self, queue_id):
        """(status, reason) of a queue item: its raw status (lowercase), or
        MISSING if Bambuddy no longer has it, and the reason Bambuddy gives
        when it failed (`error_message`, e.g. "No filament loaded on this
        printer matches the file. ..."), '' if none."""
        try:
            data = self._request('GET', QUEUE_ITEM_PATH.format(item_id=queue_id))
        except BambuddyError as exc:
            if ' returned 404:' in str(exc):
                return MISSING, ''
            raise
        reason = data.get('error_message')
        return str(data.get('status', '')).lower(), reason.strip() if isinstance(reason, str) else ''

    def queue_item_status(self, queue_id):
        """The queue item's raw status (lowercase), or MISSING if Bambuddy no
        longer has it."""
        return self.queue_item(queue_id)[0]

    def queue_item_event(self, queue_id):
        """'started'/'completed'/'failed' for a queue item's current status,
        None while it's pending, or MISSING if Bambuddy no longer has it."""
        status = self.queue_item_status(queue_id)
        if status == MISSING:
            return MISSING
        return QUEUE_STATUS_EVENTS.get(status)

    def add_printer(self, name, ip_address, access_code, serial_number):
        """Register a printer with Bambuddy. Use find_printer_id() afterwards
        for its id, and printer_connected() to see whether Bambuddy reached it.
        Uses the admin login."""
        self._request('POST', PRINTERS_PATH, admin=True, json={
            'name': name,
            'ip_address': ip_address,
            'access_code': access_code,
            'serial_number': serial_number,
        })

    def find_printer_id(self, serial_number):
        """Bambuddy's id (an int) for the printer with this serial number, or
        None if it has no such printer."""
        printers = self._request('GET', PRINTERS_PATH)
        if not isinstance(printers, list):
            raise BambuddyError(f'Bambuddy printer list is not a list: {printers!r}'[:500])
        wanted = str(serial_number).strip().upper()
        for printer in printers:
            if not isinstance(printer, dict):
                continue
            if str(printer.get('serial_number', '')).strip().upper() == wanted:
                printer_id = as_int(printer.get('id'))
                if isinstance(printer_id, int):
                    return printer_id
        return None

    def printer_status(self, printer_id):
        """summarize_printer_status() of what the printer is doing now."""
        return summarize_printer_status(
            self._request('GET', PRINTER_STATUS_PATH.format(printer_id=printer_id)))

    def printer_connected(self, printer_id):
        """True once Bambuddy has a live connection to the printer."""
        return self.printer_status(printer_id)['connected']

    def camera_snapshot(self, printer_id):
        """One JPEG frame (bytes) from the printer's camera."""
        path = SNAPSHOT_PATH.format(printer_id=printer_id)
        for renew in (False, True):
            if renew or self._camera_token is None:
                data = self._request('POST', CAMERA_TOKEN_PATH)
                self._camera_token = data.get('token') if isinstance(data, dict) else None
                if not self._camera_token:
                    raise BambuddyError('Bambuddy gave no camera token.')
            response = self._send('GET', path, {}, params={'token': self._camera_token})
            if response.status_code not in (401, 403):
                break           # else the token expired: get a new one, once
        if response.status_code >= 400:
            self._result('GET', path, response)         # raises with the detail
        frame = response.content
        if not frame.startswith(JPEG_START) or len(frame) > MAX_SNAPSHOT_BYTES:
            raise BambuddyError(f'Bambuddy GET {path} did not return a JPEG of at most 2 MB.')
        return frame

    def delete_printer(self, printer_id):
        """Remove a printer from Bambuddy (its print archives are kept).
        Uses the admin login."""
        self._request(
            'DELETE', PRINTER_PATH.format(printer_id=printer_id), admin=True,
            params={'delete_archives': 'false'},
        )
