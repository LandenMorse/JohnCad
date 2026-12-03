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

from .bambuddy_client import clean_printer_status, summarize_printer_status
from .models import Job, Printer, PrinterAgent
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
            'connected': True, 'state': 'RUNNING', 'print_name': 'johncad-job-3', 'error': '',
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
class LiveStatusTests(ReviewTestBase):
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
        self.assertEqual(Printer.objects.get(pk=self.x1c.pk).live['problems'],
                         ['No filament loaded', 'Plate needs clearing'])
        self.set_live(self.x1c, {'connected': False})
        self.assertEqual(Printer.objects.get(pk=self.x1c.pk).live['problems'], ['Offline'])

    def queued(self, printer, seconds, **kwargs):
        kwargs.setdefault('status', Job.Status.QUEUED)
        return self.make_job(printer=printer, print_seconds=seconds,
                             approved_at=timezone.now(), **kwargs)

    def test_estimate_queue(self):
        self.set_live(self.x1c)
        printing = self.queued(self.x1c, 7200, status=Job.Status.WORKING, working_at=timezone.now())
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
        self.set_live(self.x1c)
        self.queued(self.x1c, 3600, status=Job.Status.WORKING, working_at=timezone.now())
        self.queued(self.x1c, 1800)
        self.client.force_login(self.student)
        response = self.client.get(reverse('queue'))
        self.assertContains(response, '--progress: 42%')
        self.assertContains(response, '1h 15m')
        self.assertContains(response, '~1h 45m')

    def test_printers_page_shows_live_status_and_picture(self):
        self.set_live(self.x1c)
        self.set_live(self.p1s, {'connected': True, 'state': 'IDLE', 'tray_now': 255})
        job = self.queued(self.x1c, 3600, status=Job.Status.WORKING, working_at=timezone.now())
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
