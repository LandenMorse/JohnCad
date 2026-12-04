"""Live printer status (agent -> /agent-api/v1/printers/status/ -> Printer.live),
queue time estimates, the plate picture and the teacher conveniences around them."""
import io
import json
import zipfile
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import dispatch
from .bambuddy_client import clean_printer_status, summarize_printer_status
from .models import Job, Printer, PrinterAgent, PrinterSnapshot
from .services import estimate_queue
from .templatetags.jobs_extras import clock, duration
from .tests import ReviewTestBase
from .threemf import read_estimate, read_plate_picture

PNG = b'\x89PNG\r\n\x1a\nfake'
PRINTING = {
    'connected': True, 'state': 'RUNNING', 'subtask_name': 'johncad-job-3',
    'progress': 42.7, 'remaining_time': 75, 'layer_num': 12, 'total_layers': 140,
    'tray_now': 255, 'hms_errors': [],
    'ams': [{'id': 0, 'tray': [
        {'id': 0, 'tray_type': 'PLA', 'tray_sub_brands': 'PLA Basic', 'state': 11},
        {'id': 1, 'tray_type': 'PETG', 'state': 9},
    ]}],
    'vt_tray': [{'id': 254, 'tray_type': ''}],
}


def sliced_3mf(seconds='1830', grams='12.5', picture=PNG):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as archive:
        archive.writestr('Metadata/plate_1.gcode', 'G28')
        archive.writestr('Metadata/slice_info.config', (
            '<config><plate><metadata key="index" value="1"/>'
            f'<metadata key="prediction" value="{seconds}"/>'
            f'<metadata key="weight" value="{grams}"/></plate></config>'
        ))
        if picture:
            archive.writestr('Metadata/plate_1.png', picture)
    return out.getvalue()


class StatusSummaryTests(SimpleTestCase):
    def test_printing_with_an_ams_spool(self):
        status = summarize_printer_status(PRINTING)
        self.assertEqual(status, {
            'connected': True, 'state': 'RUNNING', 'print_name': 'johncad-job-3',
            'print_file': '', 'error': '',
            'progress': 42, 'remaining_minutes': 75, 'layer': 12, 'total_layers': 140,
            'filament': True, 'spools': ['PLA Basic'], 'plate_needs_clearing': False,
        })

    def test_no_filament_and_errors(self):
        status = summarize_printer_status({
            'connected': True, 'state': 'pause', 'tray_now': 255,
            'ams': [{'tray': [{'tray_type': 'PLA', 'exists': False, 'state': 11}]}],
            'hms_errors': [{'code': '0700'}, {'description': 'Filament ran out.'}],
            'awaiting_plate_clear': True,
        })
        self.assertEqual(
            (status['filament'], status['state'], status['error'], status['plate_needs_clearing']),
            (False, 'PAUSE', 'Filament ran out.', True),
        )

    def test_junk_is_cleaned(self):
        self.assertEqual(summarize_printer_status(None)['connected'], False)
        clean = clean_printer_status({
            'progress': '250', 'remaining_minutes': -4, 'layer': 'x', 'spools': ['a'] * 20,
            'connected': 'yes', 'state': 'x' * 500, 'access_code': 'secret',
        })
        self.assertEqual((clean['progress'], clean['remaining_minutes'], clean['layer']), (100, 0, None))
        self.assertEqual((len(clean['spools']), clean['connected'], len(clean['state'])), (8, False, 200))
        self.assertNotIn('access_code', clean)


class SlicedFileTests(SimpleTestCase):
    def test_estimate_and_picture(self):
        data = sliced_3mf()
        self.assertEqual(read_estimate(io.BytesIO(data)), (1830, 12.5))
        self.assertEqual(read_plate_picture(io.BytesIO(data)), PNG)

    def test_missing_or_not_a_zip(self):
        self.assertEqual(read_estimate(io.BytesIO(b'not a zip')), (None, None))
        self.assertIsNone(read_plate_picture(io.BytesIO(sliced_3mf(picture=None))))

    def test_filters(self):
        self.assertEqual([duration(v) for v in (None, 0, 42, 125)], ['', '0m', '42m', '2h 05m'])
        self.assertEqual(duration(5430, 's'), '1h 30m')
        now = timezone.now()
        self.assertNotIn(' ', clock(now).split(':')[0])          # "2:45 PM": no day
        self.assertEqual(len(clock(now + timedelta(days=2)).split()), 3)   # "Thu 2:45 PM"


@override_settings(BAMBUDDY_VIA_AGENT=True, AGENT_POLL_INTERVAL=15)
class LiveStatusBase(ReviewTestBase):
    def setUp(self):
        self.x1c = self.make_printer('X1C', 4)
        self.p1s = self.make_printer('P1S', 9)
        self.agent = PrinterAgent(name='school-pi')
        self.key = self.agent.set_new_key()
        self.agent.save()

    def post_status(self, body):
        return self.client.post(
            '/agent-api/v1/printers/status/', json.dumps(body), content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {self.key}',
        )

    def set_live(self, printer, raw=PRINTING, age=0):
        Printer.objects.filter(pk=printer.pk).update(
            live_status=summarize_printer_status(raw),
            status_at=timezone.now() - timedelta(seconds=age),
        )



class LiveStatusTests(LiveStatusBase):
    def test_poll_lists_printers_in_scope(self):
        poll = self.client.get('/agent-api/v1/poll/', HTTP_AUTHORIZATION=f'Bearer {self.key}')
        self.assertEqual(poll.json()['printers'], [4, 9])
        self.agent.printers.add(self.x1c)
        poll = self.client.get('/agent-api/v1/poll/', HTTP_AUTHORIZATION=f'Bearer {self.key}')
        self.assertEqual(poll.json()['printers'], [4])

    def test_agent_reports_status(self):
        self.agent.printers.add(self.x1c)
        response = self.post_status({'printers': {
            '4': summarize_printer_status(PRINTING), '9': summarize_printer_status(PRINTING),
        }})
        self.assertEqual(response.json(), {'status': 'ok', 'updated': 1})
        live = Printer.objects.get(pk=self.x1c.pk).live
        self.assertEqual((live['label'], live['busy'], live['problems']), ('Printing', True, []))
        self.assertAlmostEqual(
            (live['finishes_at'] - timezone.now()).total_seconds(), 75 * 60, delta=5)
        self.assertIsNone(Printer.objects.get(pk=self.p1s.pk).live)    # not this agent's
        self.assertEqual(self.post_status({'printers': []}).status_code, 400)

    def test_stale_status_is_ignored(self):
        self.set_live(self.x1c, age=15 * 4 + 31)
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).live)

    def test_problems(self):
        self.set_live(self.x1c, {'connected': True, 'state': 'IDLE', 'awaiting_plate_clear': True})
        # A plate to clear is the card's "Plate cleared" button, not a problem.
        self.assertEqual(Printer.objects.get(pk=self.x1c.pk).live['problems'],
                         ['No filament loaded'])
        self.set_live(self.x1c, {'connected': False})
        self.assertEqual(Printer.objects.get(pk=self.x1c.pk).live['problems'], ['Offline'])

    def queued(self, printer, seconds, **kwargs):
        kwargs.setdefault('status', Job.Status.QUEUED)
        return self.make_job(printer=printer, print_seconds=seconds,
                             approved_at=timezone.now(), **kwargs)

    def printing_job(self, job):
        """The X1C is printing `job` (PRINTING, under the job's name)."""
        self.set_live(self.x1c, {**PRINTING, 'subtask_name': f'johncad-job-{job.pk}'})

    def test_estimate_queue(self):
        printing = self.queued(self.x1c, 7200, status=Job.Status.WORKING, working_at=timezone.now())
        self.printing_job(printing)
        first = self.queued(self.x1c, 1800)
        unknown = self.queued(self.x1c, None)
        after_unknown = self.queued(self.x1c, 600)
        elsewhere = self.queued(self.p1s, 3600)
        jobs = estimate_queue(Job.objects.filter(pk__in=[
            first.pk, unknown.pk, after_unknown.pk, elsewhere.pk, printing.pk,
        ]).order_by('approved_at'))
        self.assertEqual(jobs[0], printing)
        left = {job.pk: job.minutes_left for job in jobs}
        self.assertEqual(left, {printing.pk: 75, first.pk: 105, unknown.pk: None,
                                after_unknown.pk: None, elsewhere.pk: 60})

    def test_printing_job_without_live_status_uses_the_slicer_estimate(self):
        job = self.queued(self.p1s, 3600, status=Job.Status.WORKING,
                          working_at=timezone.now() - timedelta(minutes=20))
        self.assertEqual(estimate_queue([job])[0].minutes_left, 40)

    def test_queue_page_shows_time_left(self):
        self.printing_job(
            self.queued(self.x1c, 3600, status=Job.Status.WORKING, working_at=timezone.now()))
        self.queued(self.x1c, 1800)
        self.client.force_login(self.student)
        response = self.client.get(reverse('queue'))
        self.assertContains(response, '--progress: 42%')
        self.assertContains(response, '1h 15m')
        self.assertContains(response, '~1h 45m')

    def test_printers_page_shows_live_status_and_picture(self):
        self.set_live(self.p1s, {'connected': True, 'state': 'IDLE', 'tray_now': 255})
        job = self.queued(self.x1c, 3600, status=Job.Status.WORKING, working_at=timezone.now())
        self.printing_job(job)
        job.sliced_file.save('job.gcode.3mf', ContentFile(sliced_3mf()))
        self.queued(self.p1s, 1800)
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('printers'))
        self.assertContains(response, 'Printing')
        self.assertContains(response, 'layer 12/140')
        self.assertContains(response, reverse('job-picture', args=[job.pk]))
        self.assertContains(response, '<strong>P1S</strong>: No filament loaded')
        self.assertContains(response, '1 waiting')
        self.assertContains(response, 'PLA Basic')

        picture = self.client.get(reverse('job-picture', args=[job.pk]))
        self.assertEqual((picture['Content-Type'], picture.content), ('image/png', PNG))

    def test_picture_is_scoped_like_downloads(self):
        job = self.queued(self.x1c, 60)
        job.sliced_file.save('job.gcode.3mf', ContentFile(sliced_3mf()))
        outsider = User.objects.create_user('other', password='pw', is_staff=True)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(reverse('job-picture', args=[job.pk])).status_code, 404)
        self.client.force_login(self.student)
        self.assertNotEqual(self.client.get(reverse('job-picture', args=[job.pk])).status_code, 200)

    def test_nav_counts_jobs_waiting_for_review(self):
        self.make_job()
        self.make_job()
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse('queue')), 'title="Jobs waiting for review">2<')
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(reverse('queue')), 'nav-count')

    def test_queue_flags_an_offline_agent(self):
        PrinterAgent.objects.filter(pk=self.agent.pk).update(
            last_seen_at=timezone.now() - timedelta(hours=2))
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse('queue')), 'Offline</span>')


JPEG = b'\xff\xd8\xff\xe0camera-frame'


class CameraSnapshotClientTests(SimpleTestCase):
    """camera_snapshot(): a camera token from the API key, reused, renewed once
    when Bambuddy turns it down."""

    def setUp(self):
        from unittest import mock

        from .bambuddy_client import BambuddyClient
        self.bambuddy = BambuddyClient('http://bb.test', 'key')
        self.calls, self.tokens, self.valid = [], 0, set()
        self.frame = JPEG
        patcher = mock.patch('jobs.bambuddy_client.requests.request', side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake(self, method, url, headers, timeout, **kwargs):
        from unittest import mock
        path = url.removeprefix('http://bb.test/api/v1')
        self.calls.append((method, path))
        if path == '/printers/camera/stream-token':
            assert headers == {'X-API-Key': 'key'}
            self.tokens += 1
            token = f't{self.tokens}'
            self.valid.add(token)
            body = json.dumps({'token': token}).encode()
            response = mock.Mock(status_code=200, content=body, text=body.decode())
            response.json.return_value = {'token': token}
            return response
        ok = kwargs['params']['token'] in self.valid
        return mock.Mock(status_code=200 if ok else 401, content=self.frame if ok else b'no',
                         text='' if ok else 'expired')

    def test_token_is_reused_and_renewed(self):
        self.assertEqual(self.bambuddy.camera_snapshot(4), JPEG)
        self.assertEqual(self.bambuddy.camera_snapshot(4), JPEG)
        self.assertEqual(self.tokens, 1)
        self.valid.clear()                                  # token expired
        self.assertEqual(self.bambuddy.camera_snapshot(4), JPEG)
        self.assertEqual(self.tokens, 2)
        self.assertEqual(self.calls[-1], ('GET', '/printers/4/camera/snapshot'))

    def test_not_a_jpeg(self):
        self.frame = b'<html>'
        with self.assertRaisesMessage(Exception, 'did not return a JPEG'):
            self.bambuddy.camera_snapshot(4)


class SnapshotSiteTests(LiveStatusBase):
    def post_snapshot(self, bambuddy_id, image):
        return self.client.post(
            f'/agent-api/v1/printers/{bambuddy_id}/snapshot/', image, content_type='image/jpeg',
            HTTP_AUTHORIZATION=f'Bearer {self.key}',
        )

    def test_latest_snapshot_replaces_the_last(self):
        self.assertEqual(self.post_snapshot(4, JPEG).status_code, 200)
        self.assertEqual(self.post_snapshot(4, JPEG + b'2').status_code, 200)
        self.assertEqual(bytes(PrinterSnapshot.objects.get(printer=self.x1c).image), JPEG + b'2')
        self.assertEqual(PrinterSnapshot.objects.count(), 1)
        self.assertEqual(self.post_snapshot(4, b'GIF89a').status_code, 400)
        self.assertEqual(self.post_snapshot(77, JPEG).status_code, 404)
        self.agent.printers.add(self.p1s)
        self.assertEqual(self.post_snapshot(4, JPEG).status_code, 404)    # out of scope

    def test_snapshot_is_kept_when_the_print_ends(self):
        # The last frame shows the finished print, until it is too old to show.
        self.post_snapshot(4, JPEG)
        self.post_status({'printers': {'4': summarize_printer_status(
            {'connected': True, 'state': 'FINISH'})}})
        self.assertTrue(PrinterSnapshot.objects.exists())

    def test_staff_ask_for_a_picture(self):
        self.client.force_login(self.teacher)
        self.set_live(self.x1c, {'connected': True, 'state': 'FINISH'})
        request_url = reverse('printer-snapshot-request', args=[self.x1c.pk])
        self.assertContains(self.client.get(reverse('printers')), 'Take a picture of the plate')
        self.client.post(request_url)
        self.assertContains(self.client.get(reverse('printers')), 'Taking a picture')
        poll = self.client.get('/agent-api/v1/poll/', HTTP_AUTHORIZATION=f'Bearer {self.key}')
        self.assertEqual(poll.json()['snapshots'], [4])

        self.post_snapshot(4, JPEG)
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).snapshot_requested_at)
        page = self.client.get(reverse('printers'))
        self.assertContains(page, reverse('printer-snapshot', args=[self.x1c.pk]))
        self.assertContains(page, 'New picture')
        poll = self.client.get('/agent-api/v1/poll/', HTTP_AUTHORIZATION=f'Bearer {self.key}')
        self.assertEqual(poll.json()['snapshots'], [])

        # An unanswered request lapses, so the agent doesn't try forever.
        Printer.objects.filter(pk=self.x1c.pk).update(
            snapshot_requested_at=timezone.now() - PrinterSnapshot.REQUEST_FOR)
        poll = self.client.get('/agent-api/v1/poll/', HTTP_AUTHORIZATION=f'Bearer {self.key}')
        self.assertEqual(poll.json()['snapshots'], [])
        self.client.force_login(self.student)
        self.client.post(request_url)
        self.assertFalse(Printer.objects.get(pk=self.x1c.pk).snapshot_pending)

    def test_printers_page_shows_a_recent_snapshot_to_staff_only(self):
        self.set_live(self.x1c)
        self.post_snapshot(4, JPEG)
        url = reverse('printer-snapshot', args=[self.x1c.pk])
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse('printers')), f'src="{url}?t=')
        response = self.client.get(url)
        self.assertEqual((response['Content-Type'], response.content), ('image/jpeg', JPEG))

        PrinterSnapshot.objects.update(taken_at=timezone.now() - timedelta(minutes=4))
        self.assertNotContains(self.client.get(reverse('printers')), url)
        self.client.force_login(self.student)
        self.assertNotEqual(self.client.get(url).status_code, 200)


class PlateClearedTests(LiveStatusBase):
    def clear(self, printer):
        return self.client.post(reverse('queue-release-next'),
                                {'printer': printer.pk, 'next': 'printers'}, follow=True)

    def staged(self, **kwargs):
        kwargs.setdefault('bambuddy_queue_id', '70')
        return self.make_job(printer=self.x1c, status=Job.Status.QUEUED, approved_at=timezone.now(),
                             dispatched_at=timezone.now(), **kwargs)

    def test_button_only_on_printers_that_are_not_printing(self):
        self.client.force_login(self.teacher)
        self.set_live(self.x1c)
        self.set_live(self.p1s, {'connected': True, 'state': 'FINISH'})
        page = self.client.get(reverse('printers'))
        self.assertContains(page, 'Plate cleared</button>', count=1)
        self.assertNotContains(page, 'release the next job')

    def test_releases_the_staged_job(self):
        job = self.staged()
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse('printers')),
                            f'Plate cleared, start {job.attachment.name}')
        response = self.clear(self.x1c)
        self.assertEqual(response.redirect_chain[-1][0], reverse('printers'))
        job.refresh_from_db()
        self.assertIsNotNone(job.release_requested_at)
        self.assertContains(response, f'Starting {job.attachment.name}')
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)

    def test_with_nothing_waiting_the_next_job_starts_on_its_own(self):
        self.client.force_login(self.teacher)
        response = self.clear(self.x1c)
        self.assertContains(response, 'X1C is ready')
        self.assertContains(response, 'the next job sent here starts straight away')
        self.assertContains(response, 'Plate cleared</button>', count=1)     # P1S only

        first, second = self.staged(bambuddy_queue_id=''), self.staged(bambuddy_queue_id='')
        dispatch.agent_report_dispatched(first, '7', '71')
        dispatch.agent_report_dispatched(second, '8', '72')
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.release_requested_at)
        self.assertIsNone(second.release_requested_at)      # one cleared plate, one job
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)

    def test_undo(self):
        self.client.force_login(self.teacher)
        undo = reverse('printer-plate-undo', args=[self.x1c.pk])
        self.assertContains(self.clear(self.x1c), undo)
        response = self.client.post(undo, follow=True)
        self.assertContains(response, 'will wait for its plate to be cleared again')
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)
        job = self.staged(bambuddy_queue_id='')
        dispatch.agent_report_dispatched(job, '7', '71')
        job.refresh_from_db()
        self.assertIsNone(job.release_requested_at)             # waits for a real clear
        self.assertContains(self.client.post(undo, follow=True), 'nothing to undo')
        self.client.force_login(self.student)
        self.assertNotEqual(self.client.post(undo).status_code, 302)

    def test_waiting_on_the_agent_is_marked_pending(self):
        # live.js checks every 3 s instead of 15 while an .is-pending is shown.
        self.client.force_login(self.teacher)
        self.assertNotContains(self.client.get(reverse('printers')), 'is-pending')
        self.staged()
        self.assertContains(self.clear(self.x1c), 'is-pending', count=1)
        self.client.post(reverse('printer-snapshot-request', args=[self.p1s.pk]))
        self.assertContains(self.client.get(reverse('printers')), 'is-pending', count=2)

    def test_a_print_started_elsewhere_uses_up_the_cleared_plate(self):
        self.client.force_login(self.teacher)
        self.clear(self.x1c)
        self.post_status({'printers': {'4': summarize_printer_status(PRINTING)}})
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)

    @override_settings(BAMBUDDY_STAGED=False)
    def test_not_kept_when_jobs_are_not_staged(self):
        self.client.force_login(self.teacher)
        self.assertContains(self.clear(self.x1c), 'No job is waiting')
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)
