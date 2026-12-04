"""Prints started outside JohnCad (on a printer's screen, or in Bambuddy):
jobs/printer_activity.py, fed by the agent's printer status and Bambuddy's
print archive, and the release guard (Printer.release_hold)."""
import json
from datetime import timedelta, timezone as dt_timezone
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from .bambuddy_client import (
    BambuddyClient, clean_printer_status, job_id_from_names, summarize_archive,
    summarize_printer_status,
)
from .models import Job, Printer, PrintRun
from .services import estimate_queue, outside_prints
from .test_status import LiveStatusBase

IDLE = {'connected': True, 'state': 'IDLE', 'tray_now': 0}
BENCHY = {'connected': True, 'state': 'RUNNING', 'subtask_name': 'Benchy', 'remaining_time': 50,
          'progress': 30, 'tray_now': 0}


def utc_naive(moment):
    """A time as Bambuddy sends it: naive ISO, UTC."""
    return moment.astimezone(dt_timezone.utc).replace(tzinfo=None).isoformat()


class NameAndArchiveTests(SimpleTestCase):
    def test_job_id_from_names(self):
        self.assertEqual(job_id_from_names('johncad-job-12'), 12)
        self.assertEqual(job_id_from_names('', 'johncad-job-7.3mf'), 7)
        self.assertIsNone(job_id_from_names('/Metadata/plate_1.gcode', None))
        self.assertIsNone(job_id_from_names('my-johncad-job-x'))

    def test_status_keeps_the_print_file(self):
        status = summarize_printer_status({'connected': True, 'gcode_file': '/Metadata/plate_1.gcode'})
        self.assertEqual(status['print_file'], '/Metadata/plate_1.gcode')
        self.assertEqual(clean_printer_status({})['print_file'], '')

    def test_summarize_archive(self):
        self.assertEqual(summarize_archive({
            'id': 5, 'printer_id': '4', 'print_name': 'Benchy', 'filename': 'benchy.3mf',
            'status': 'Completed', 'started_at': '2026-12-04T10:00:00', 'photos': ['x'],
        }), {'id': 5, 'printer_id': 4, 'name': 'Benchy', 'file': 'benchy.3mf',
             'status': 'completed', 'started_at': '2026-12-04T10:00:00'})
        self.assertIsNone(summarize_archive({'print_name': 'no id'}))
        self.assertIsNone(summarize_archive({'id': 0}))
        self.assertIsNone(summarize_archive('junk'))

    def test_cancel_item(self):
        """A refused cancel only counts if the item really is no longer pending."""
        client = BambuddyClient('http://bb.test', 'key')
        # (cancel answer, then the item's status if the cancel was refused)
        cases = iter([(200, None), (400, 'printing'), (404, None), (404, 'pending'), (500, None)])
        current = {}

        def fake(method, url, headers, timeout, **kwargs):
            if method == 'POST':
                self.assertEqual(url, 'http://bb.test/api/v1/queue/70/cancel')
                code, current['status'] = next(cases)
                return mock.Mock(status_code=code, content=b'', text='nope')
            self.assertEqual((method, url), ('GET', 'http://bb.test/api/v1/queue/70'))
            if current['status'] is None:
                return mock.Mock(status_code=404, content=b'', text='gone')
            body = json.dumps({'status': current['status']}).encode()
            response = mock.Mock(status_code=200, content=body, text=body.decode())
            response.json.return_value = {'status': current['status']}
            return response

        with mock.patch('jobs.bambuddy_client.requests.request', side_effect=fake):
            self.assertIs(client.cancel_item(70), True)
            self.assertIs(client.cancel_item(70), False)     # already printing
            self.assertIs(client.cancel_item(70), False)     # gone
            with self.assertRaisesMessage(Exception, 'still pending'):
                client.cancel_item(70)                       # no cancel route: retried
            with self.assertRaisesMessage(Exception, 'returned 500'):
                client.cancel_item(70)


class ActivityBase(LiveStatusBase):
    def report(self, printer, raw):
        response = self.post_status({'printers': {
            str(printer.bambuddy_printer_id): summarize_printer_status(raw)}})
        self.assertEqual(response.status_code, 200)

    def post_runs(self, runs):
        return self.client.post(
            '/agent-api/v1/printers/runs/', json.dumps({'runs': runs}),
            content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.key}',
        )

    def staged(self, printer=None, **kwargs):
        kwargs.setdefault('bambuddy_queue_id', '70')
        kwargs.setdefault('dispatched_at', timezone.now() - timedelta(hours=1))
        kwargs.setdefault('status', Job.Status.QUEUED)
        return self.make_job(printer=printer or self.x1c, approved_at=timezone.now(), **kwargs)

    def printing(self, job, **extra):
        return {'connected': True, 'state': 'RUNNING', 'subtask_name': f'johncad-job-{job.id}',
                **extra}

    def poll(self):
        return self.client.get('/agent-api/v1/poll/', HTTP_AUTHORIZATION=f'Bearer {self.key}').json()


class StatusTests(ActivityBase):
    def test_staged_job_started_on_the_screen(self):
        job = self.staged()
        self.report(self.x1c, self.printing(job))
        job.refresh_from_db()
        self.assertEqual((job.status, job.bambuddy_queue_id, job.cancel_queue_id),
                         (Job.Status.WORKING, '', '70'))
        self.assertIsNotNone(job.working_at)
        poll = self.poll()
        self.assertEqual(poll['cancel'], [{'id': job.id, 'bambuddy_queue_id': '70'}])
        self.assertEqual(poll['track'], [])      # its queue item says nothing about this print

        url = f'/agent-api/v1/jobs/{job.id}/queue-item-cancelled/'
        auth = {'HTTP_AUTHORIZATION': f'Bearer {self.key}'}
        wrong = self.client.post(url, json.dumps({'bambuddy_queue_id': '71'}),
                                 content_type='application/json', **auth)
        self.assertEqual(wrong.status_code, 409)
        done = self.client.post(url, json.dumps({'bambuddy_queue_id': '70'}),
                                content_type='application/json', **auth)
        self.assertEqual(done.status_code, 200)
        self.assertEqual(self.poll()['cancel'], [])

        # The printer finishes it: the job is done.
        self.report(self.x1c, {**self.printing(job), 'state': 'FINISH'})
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FINISHED)

    def test_a_held_release_does_not_keep_its_queue_item(self):
        # Release asked but not done (printer was busy): printed from the
        # screen, its staged item must still go, or it could print again.
        job = self.staged(release_requested_at=timezone.now())
        self.report(self.x1c, self.printing(job))
        job.refresh_from_db()
        self.assertEqual((job.status, job.bambuddy_queue_id, job.cancel_queue_id),
                         (Job.Status.WORKING, '', '70'))

    def test_released_job_keeps_its_queue_item(self):
        job = self.staged(release_requested_at=timezone.now(), released_at=timezone.now())
        self.report(self.x1c, self.printing(job))
        job.refresh_from_db()
        self.assertEqual((job.status, job.bambuddy_queue_id, job.cancel_queue_id),
                         (Job.Status.WORKING, '70', ''))

    def test_failure_on_the_printer(self):
        job = self.staged(status=Job.Status.WORKING, working_at=timezone.now())
        self.report(self.x1c, self.printing(job))
        self.report(self.x1c, {**self.printing(job), 'state': 'FAILED'})
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertIn('printer reported', job.dispatch_error)

    def test_a_job_retried_after_a_failure_is_not_failed_again(self):
        job = self.staged(status=Job.Status.WORKING, working_at=timezone.now())
        self.report(self.x1c, {**self.printing(job), 'state': 'FAILED'})   # no busy -> failed seen
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.WORKING)     # only a change counts
        Job.objects.filter(pk=job.pk).update(status=Job.Status.QUEUED, working_at=None)
        self.report(self.x1c, {**self.printing(job), 'state': 'FAILED'})
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)

    def test_another_print_does_not_finish_a_job(self):
        job = self.staged(status=Job.Status.WORKING, working_at=timezone.now())
        self.report(self.x1c, BENCHY)
        self.report(self.x1c, {**BENCHY, 'state': 'FINISH'})
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.WORKING)

    def test_a_print_by_hand_cancels_waiting_releases(self):
        job = self.staged(release_requested_at=timezone.now())
        Printer.objects.filter(pk=self.x1c.pk).update(plate_cleared_at=timezone.now())
        self.report(self.x1c, BENCHY)
        job.refresh_from_db()
        self.assertIsNone(job.release_requested_at)
        self.assertIn('plate is not clear', job.release_error)
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)

    def test_the_released_job_itself_does_not_cancel_its_release(self):
        job = self.staged(release_requested_at=timezone.now())
        self.report(self.x1c, self.printing(job))
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.WORKING)
        self.assertEqual(job.release_error, '')


class ReleaseGuardTests(ActivityBase):
    def test_release_waits_for_an_idle_printer(self):
        job = self.staged(release_requested_at=timezone.now())
        self.assertEqual(self.poll()['release'], [])                  # no status yet
        self.assertEqual(Printer.objects.get(pk=self.x1c.pk).release_hold,
                         'No live status from the print agent yet')
        self.set_live(self.x1c, {'connected': False})
        self.assertEqual(self.poll()['release'], [])
        self.set_live(self.x1c, IDLE)
        self.assertEqual([j['id'] for j in self.poll()['release']], [job.id])

    def test_plate_cleared_is_refused_while_printing(self):
        job = self.staged()
        self.set_live(self.x1c, BENCHY)
        self.client.force_login(self.teacher)
        response = self.client.post(reverse('queue-release-next'), {'printer': self.x1c.pk},
                                    follow=True)
        self.assertContains(response, 'X1C is printing: Benchy.')
        job.refresh_from_db()
        self.assertIsNone(job.release_requested_at)
        self.assertNotContains(response, 'Plate cleared on X1C, release next')
        self.assertContains(response, 'clear the plate once it has finished')


class RunTests(ActivityBase):
    def run_of(self, archive_id, name, status='completed', started=None, printer_id=4, **extra):
        return {'id': archive_id, 'printer_id': printer_id, 'name': name, 'status': status,
                'started_at': utc_naive(started) if started else '', **extra}

    def test_runs_are_kept_once_per_archive(self):
        self.assertEqual(self.post_runs([self.run_of(1, 'Benchy', 'printing')]).json()['kept'], 1)
        self.post_runs([self.run_of(1, 'Benchy', 'completed'), self.run_of(2, 'x', printer_id=77)])
        run = PrintRun.objects.get()
        self.assertEqual((run.printer, run.name, run.status, run.status_label, run.job),
                         (self.x1c, 'Benchy', 'completed', 'Finished', None))
        self.assertEqual(self.post_runs('junk').status_code, 400)

    def test_a_job_printed_and_finished_unseen(self):
        job = self.staged()
        self.post_runs([self.run_of(1, f'johncad-job-{job.id}', 'completed',
                                    started=timezone.now() - timedelta(minutes=30))])
        job.refresh_from_db()
        self.assertEqual((job.status, job.cancel_queue_id), (Job.Status.FINISHED, '70'))
        self.assertEqual(PrintRun.objects.get().job, job)

    def test_a_job_that_failed_on_the_screen(self):
        job = self.staged()
        self.post_runs([self.run_of(1, f'johncad-job-{job.id}', 'aborted',
                                    started=timezone.now() - timedelta(minutes=5))])
        job.refresh_from_db()
        self.assertEqual((job.status, job.cancel_queue_id), (Job.Status.FAILED, '70'))
        self.assertIn('"aborted"', job.dispatch_error)

    def test_an_attempt_from_before_a_retry_is_ignored(self):
        job = self.staged(dispatched_at=timezone.now())
        self.post_runs([self.run_of(1, f'johncad-job-{job.id}', 'failed',
                                    started=timezone.now() - timedelta(hours=2))])
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)

    def test_only_a_print_after_plate_cleared_uses_it_up(self):
        now = timezone.now()
        job = self.staged(release_requested_at=now)
        Printer.objects.filter(pk=self.x1c.pk).update(plate_cleared_at=now)
        self.post_runs([self.run_of(1, 'Benchy', started=now - timedelta(hours=1))])
        job.refresh_from_db()
        self.assertIsNotNone(job.release_requested_at)
        self.assertIsNotNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)
        # A short print that started and ended between two status reports.
        self.post_runs([self.run_of(2, 'Clip', started=now + timedelta(minutes=5))])
        job.refresh_from_db()
        self.assertIsNone(job.release_requested_at)
        self.assertIsNone(Printer.objects.get(pk=self.x1c.pk).plate_cleared_at)

    def test_old_runs_are_dropped(self):
        self.post_runs([self.run_of(1, 'Benchy')])
        PrintRun.objects.update(updated_at=timezone.now() - PrintRun.KEEP_FOR - timedelta(days=1))
        self.post_runs([self.run_of(2, 'Clip')])
        self.assertEqual(list(PrintRun.objects.values_list('bambuddy_archive_id', flat=True)), [2])

    def test_printers_page_lists_recent_prints(self):
        job = self.staged(status=Job.Status.FINISHED)
        self.post_runs([
            self.run_of(1, 'Benchy', started=timezone.now() - timedelta(hours=2)),
            self.run_of(2, f'johncad-job-{job.id}', started=timezone.now() - timedelta(hours=1)),
        ])
        self.client.force_login(self.teacher)
        page = self.client.get(reverse('printers'))
        self.assertContains(page, 'Recent prints')
        self.assertContains(page, 'Benchy <span class="cell-sub">(not from JohnCad)</span>')
        self.assertContains(page, f'({job.user.username})')

        # A teacher of another class sees that a job printed, not whose.
        outsider = User.objects.create_user('other', password='pw', is_staff=True)
        self.client.force_login(outsider)
        page = self.client.get(reverse('printers'))
        self.assertContains(page, 'A JohnCad job')
        self.assertNotContains(page, f'({job.user.username})')


class OutsidePrintDisplayTests(ActivityBase):
    def test_queue_counts_a_print_started_by_hand(self):
        self.set_live(self.x1c, BENCHY)
        waiting = self.staged(print_seconds=1800)
        outside = outside_prints(Printer.objects.all())
        self.assertEqual(outside, [self.x1c])
        self.assertEqual(estimate_queue([waiting], outside)[0].minutes_left, 80)

        self.client.force_login(self.student)
        page = self.client.get(reverse('queue'))
        self.assertContains(page, 'Benchy')
        self.assertContains(page, 'Not from JohnCad')
        self.assertContains(page, '~1h 20m')

    def test_a_working_job_does_not_take_another_prints_time(self):
        self.set_live(self.x1c, BENCHY)
        job = self.staged(status=Job.Status.WORKING, print_seconds=3600,
                          working_at=timezone.now() - timedelta(minutes=10))
        job = estimate_queue([job])[0]
        self.assertIsNone(job.live)
        self.assertEqual(job.minutes_left, 50)       # the slicer's hour, 10 minutes in

    def test_printer_card_names_the_print(self):
        self.set_live(self.x1c, BENCHY)
        job = self.staged(status=Job.Status.WORKING, working_at=timezone.now())
        self.client.force_login(self.teacher)
        page = self.client.get(reverse('printers'))
        self.assertContains(page, 'Not from JohnCad (started on the printer or in Bambuddy)')
        self.assertNotContains(page, reverse('job-picture', args=[job.pk]))
