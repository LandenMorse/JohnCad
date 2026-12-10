import io
import json
import os
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from django.urls import reverse

from accounts.models import Classroom
from attachments.models import Attachment

from . import bambuddy
from .bambuddy import BambuddyError
from .dispatch import (
    claim_next_dispatch,
    dispatch_claimed_job,
    reset_stale_dispatch_claims,
    retry_dispatch,
    sync_from_bambuddy,
)
from .models import Job, Printer, SlicerTemplate
from .services import approve_job, claim_next_job, reset_stale_claims, slice_claimed_job
from .slicing import SlicerNotConfigured, SlicingFailed, describe_failure, slice_to_3mf
from .threemf import SUPPORT_SETTINGS

User = get_user_model()


PROJECT_SETTINGS = {
    'printer_settings_id': 'Bambu Lab X1 Carbon 0.4 nozzle',
    'print_settings_id': '0.20mm Standard @BBL X1C',
    'filament_settings_id': ['Bambu PLA Basic @BBL X1C'],
}


SAVED_WITH = 'OrcaSlicer-2.5.1'

# The smallest .stl the slicer accepts: one triangle.
TRIANGLE_STL = (
    b'solid x\n facet normal 0 0 1\n  outer loop\n'
    b'   vertex 0 0 0\n   vertex 10 0 0\n   vertex 0 10 0\n'
    b'  endloop\n endfacet\nendsolid x\n'
)


def template_3mf(project_settings=PROJECT_SETTINGS, name='template.3mf', saved_with=SAVED_WITH):
    """An upload that looks like an OrcaSlicer project: a zip with the
    settings file in it. `project_settings=None` leaves the settings out;
    `saved_with=''` leaves out which program saved it."""
    buffer = io.BytesIO()
    application = f'<metadata name="Application">{saved_with}</metadata>' if saved_with else ''
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(
            '3D/3dmodel.model',
            f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter">\n {application}\n'
            ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources/>\n</model>',
        )
        if project_settings is not None:
            archive.writestr('Metadata/project_settings.config', json.dumps(project_settings))
    return SimpleUploadedFile(name, buffer.getvalue())


class ReviewTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.template = SlicerTemplate.objects.create(name='Standard', file=template_3mf())
        cls.student = User.objects.create_user('student', password='pw')
        cls.teacher = User.objects.create_user('teacher', password='pw', is_staff=True)
        cls.root = User.objects.create_superuser('root', password='pw')
        cls.attachment = Attachment.objects.create(
            user=cls.student,
            name='part',
            file=SimpleUploadedFile('part.stl', TRIANGLE_STL),
        )
        cls.classroom = Classroom.objects.create(name='Period 1')
        cls.classroom.teachers.add(cls.teacher)
        cls.classroom.students.add(cls.student)

    def make_job(self, **kwargs):
        kwargs.setdefault('classroom', self.classroom)
        kwargs.setdefault('attachment', self.attachment)
        return Job.objects.create(user=self.student, **kwargs)

    def make_printer(self, name='X1C', bambuddy_printer_id=1, templates=None, **kwargs):
        """A printer offering `templates` (default: the Standard one); the
        first is its default."""
        printer = Printer.objects.create(
            name=name, bambuddy_printer_id=bambuddy_printer_id, **kwargs,
        )
        printer.set_templates([self.template] if templates is None else templates)
        return printer

    def approve(self, job, printer, template=None, **kwargs):
        """POST the review page's approve form as the logged-in teacher."""
        template = template or printer.default_template
        return self.client.post(
            reverse('job-review-approve', args=[job.pk]),
            {'target': f'{printer.pk}:{template.pk}'},
            **kwargs,
        )


class ReviewAccessTests(ReviewTestBase):
    def test_anonymous_redirected_to_login(self):
        response = self.client.get(reverse('job-review'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response.url)

    def test_student_forbidden(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse('job-review')).status_code, 403)
        job = self.make_job()
        response = self.client.post(reverse('job-review-reject', args=[job.pk]))
        self.assertEqual(response.status_code, 403)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.PENDING)

    def test_staff_allowed(self):
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(reverse('job-review')).status_code, 200)

    def test_get_not_allowed_on_actions(self):
        self.client.force_login(self.teacher)
        job = self.make_job()
        response = self.client.get(reverse('job-review-reject', args=[job.pk]))
        self.assertEqual(response.status_code, 405)


class JobDeleteTests(ReviewTestBase):
    def test_teacher_deletes_job(self):
        job = self.make_job()
        self.client.force_login(self.teacher)
        self.client.post(reverse('job-review-delete', args=[job.pk]))
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        self.assertTrue(Attachment.objects.filter(pk=self.attachment.pk).exists())

    def test_student_cannot_delete(self):
        job = self.make_job()
        self.client.force_login(self.student)
        self.assertEqual(self.client.post(reverse('job-review-delete', args=[job.pk])).status_code, 403)
        self.assertTrue(Job.objects.filter(pk=job.pk).exists())

    def test_cannot_delete_queued_job(self):
        job = self.make_job()
        Job.objects.filter(pk=job.pk).update(status=Job.Status.QUEUED)
        self.client.force_login(self.teacher)
        self.client.post(reverse('job-review-delete', args=[job.pk]))
        self.assertTrue(Job.objects.filter(pk=job.pk).exists())

    def test_get_not_allowed(self):
        job = self.make_job()
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(reverse('job-review-delete', args=[job.pk])).status_code, 405)


class ReviewGroupingTests(ReviewTestBase):
    def test_jobs_grouped_by_status(self):
        rejected = self.make_job()
        Job.objects.filter(pk=rejected.pk).update(status=Job.Status.REJECTED)
        pending = self.make_job()
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('job-review'))
        groups = [(label, [j.pk for j in jobs]) for label, jobs in response.context['job_groups']]
        self.assertEqual(groups, [('Pending', [pending.pk]), ('Rejected', [rejected.pk])])


class DjangoAdminAccessTests(ReviewTestBase):
    def test_staff_cannot_use_admin(self):
        self.client.force_login(self.teacher)
        response = self.client.get('/admin/jobs/job/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response.url)

    def test_superuser_can_use_admin(self):
        self.client.force_login(self.root)
        self.assertEqual(self.client.get('/admin/jobs/job/').status_code, 200)


class ReviewListTests(ReviewTestBase):
    def test_lists_all_statuses_newest_first(self):
        old = self.make_job(status=Job.Status.FINISHED)
        mid = self.make_job(status=Job.Status.REJECTED)
        new = self.make_job()
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('job-review'))
        self.assertEqual(list(response.context['jobs']), [new, mid, old])
        self.assertEqual(response.context['pending_count'], 1)


class ReviewActionTests(ReviewTestBase):
    def setUp(self):
        self.printer = self.make_printer()
        self.client.force_login(self.teacher)

    @mock.patch('jobs.services.slice_to_3mf')
    def test_approve_returns_immediately_without_slicing(self, slice_mock):
        job = self.make_job()
        response = self.approve(job, self.printer)
        self.assertRedirects(response, reverse('job-review'))
        slice_mock.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.APPROVED)
        self.assertIsNotNone(job.approved_at)
        self.assertEqual(job.slicing_state, 'waiting')

    def test_retry_failed_job_clears_error(self):
        job = self.make_job(status=Job.Status.APPROVED, slicing_error='boom')
        self.approve(job, self.printer)
        job.refresh_from_db()
        self.assertEqual(job.slicing_error, '')
        self.assertEqual(job.slicing_state, 'waiting')

    def test_cannot_retry_job_being_sliced(self):
        job = self.make_job(
            status=Job.Status.APPROVED, slicing_started_at=timezone.now(), slicing_error='old',
        )
        self.approve(job, self.printer)
        job.refresh_from_db()
        self.assertEqual(job.slicing_error, 'old')

    def test_cannot_approve_rejected_or_finished(self):
        for status in (Job.Status.REJECTED, Job.Status.FINISHED):
            job = self.make_job(status=status)
            self.approve(job, self.printer)
            job.refresh_from_db()
            self.assertEqual(job.status, status)

    def test_reject_pending(self):
        job = self.make_job()
        self.client.post(reverse('job-review-reject', args=[job.pk]))
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.REJECTED)

    def test_cannot_reject_queued(self):
        job = self.make_job(status=Job.Status.QUEUED)
        self.client.post(reverse('job-review-reject', args=[job.pk]))
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)

    def test_page_shows_failure_and_retry(self):
        self.make_job(status=Job.Status.APPROVED, slicing_error='OrcaSlicer exited 1')
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, 'Slicing failed')
        self.assertContains(response, 'OrcaSlicer exited 1')
        self.assertContains(response, 'Retry')
        self.assertNotContains(response, 'http-equiv="refresh"')

    def test_page_auto_refreshes_while_slicing(self):
        self.make_job(status=Job.Status.APPROVED)
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, 'Waiting to slice')
        self.assertContains(response, 'http-equiv="refresh"')


class ExportClassTests(ReviewTestBase):
    def export(self, **data):
        self.client.force_login(self.student)
        return self.client.post(reverse('attachment-export', args=[self.attachment.pk]), data)

    def test_single_class_is_picked_automatically(self):
        self.export()
        self.assertEqual(Job.objects.get().classroom, self.classroom)

    def test_multiple_classes_require_a_choice(self):
        other = Classroom.objects.create(name='Period 2')
        other.students.add(self.student)
        self.export()
        self.assertFalse(Job.objects.exists())
        self.export(classroom=other.pk)
        self.assertEqual(Job.objects.get().classroom, other)

    def test_cannot_submit_to_class_student_is_not_in(self):
        Classroom.objects.create(name='Period 2').students.add(self.student)
        stranger = Classroom.objects.create(name='Not mine')
        self.export(classroom=stranger.pk)
        self.assertFalse(Job.objects.exists())

    def test_classless_student_exports_without_class(self):
        self.classroom.students.remove(self.student)
        self.export()
        self.assertIsNone(Job.objects.get().classroom)

    def test_picker_only_shown_for_multiple_classes(self):
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(reverse('attachment-list')), 'name="classroom"')
        Classroom.objects.create(name='Period 2').students.add(self.student)
        self.assertContains(self.client.get(reverse('attachment-list')), 'name="classroom"')


class ReviewScopeTests(ReviewTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.other_teacher = User.objects.create_user('other', password='pw', is_staff=True)
        cls.other_class = Classroom.objects.create(name='Period 2')
        cls.other_class.teachers.add(cls.other_teacher)

    def review_jobs(self, user, **params):
        self.client.force_login(user)
        return list(self.client.get(reverse('job-review'), params).context['jobs'])

    def test_teacher_sees_only_own_classes(self):
        mine = self.make_job()
        theirs = self.make_job(classroom=self.other_class)
        classless = self.make_job(classroom=None)
        self.assertEqual(self.review_jobs(self.teacher), [mine])
        self.assertEqual(self.review_jobs(self.other_teacher), [theirs])
        self.assertEqual(self.review_jobs(self.root), [classless, theirs, mine])

    def test_teacher_sees_own_job(self):
        own_attachment = Attachment.objects.create(
            user=self.other_teacher, name='mine', file=SimpleUploadedFile('m.stl', b'x'),
        )
        job = Job.objects.create(user=self.other_teacher, attachment=own_attachment)
        self.assertEqual(self.review_jobs(self.other_teacher), [job])

    def test_cannot_act_on_other_class_job(self):
        job = self.make_job()
        self.client.force_login(self.other_teacher)
        for name in ('job-review-approve', 'job-review-reject', 'job-review-delete'):
            self.assertEqual(self.client.post(reverse(name, args=[job.pk])).status_code, 404)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.PENDING)

    def test_class_filter(self):
        self.other_class.teachers.add(self.teacher)
        mine = self.make_job()
        theirs = self.make_job(classroom=self.other_class)
        self.assertEqual(self.review_jobs(self.teacher, classroom=self.classroom.pk), [mine])
        self.assertEqual(self.review_jobs(self.teacher, classroom=self.other_class.pk), [theirs])
        self.assertEqual(self.review_jobs(self.teacher), [theirs, mine])

    def test_filter_ignores_out_of_scope_class(self):
        mine = self.make_job()
        self.make_job(classroom=self.other_class)
        self.assertEqual(self.review_jobs(self.teacher, classroom=self.other_class.pk), [mine])
        self.assertEqual(self.review_jobs(self.teacher, classroom='none'), [mine])

    def test_superuser_no_class_filter(self):
        self.make_job()
        classless = self.make_job(classroom=None)
        self.assertEqual(self.review_jobs(self.root, classroom='none'), [classless])

    def test_action_keeps_filter(self):
        job = self.make_job()
        self.client.force_login(self.teacher)
        response = self.client.post(
            reverse('job-review-reject', args=[job.pk]), {'classroom': self.classroom.pk},
        )
        self.assertRedirects(response, f"{reverse('job-review')}?classroom={self.classroom.pk}")

    def test_staff_download_scoped(self):
        self.make_job()
        url = reverse('attachment-download', args=[self.attachment.pk])
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.other_teacher)
        self.assertEqual(self.client.get(url).status_code, 404)


class SliceWorkerTests(ReviewTestBase):
    def approved(self, **kwargs):
        return self.make_job(status=Job.Status.APPROVED, approved_at=timezone.now(), **kwargs)

    def test_claim_takes_oldest_waiting_job_once(self):
        first = self.approved()
        second = self.approved()
        self.assertEqual(claim_next_job(), first)
        self.assertEqual(claim_next_job(), second)
        self.assertIsNone(claim_next_job())

    def test_claim_skips_failed_pending_and_queued(self):
        self.approved(slicing_error='x')
        self.make_job()
        self.make_job(status=Job.Status.QUEUED)
        self.assertIsNone(claim_next_job())

    @mock.patch('jobs.services.slice_to_3mf')
    def test_success_clears_claim(self, slice_mock):
        job = self.approved()
        slice_claimed_job(claim_next_job())
        slice_mock.assert_called_once()
        job.refresh_from_db()
        self.assertIsNone(job.slicing_started_at)
        self.assertEqual(job.slicing_error, '')

    @mock.patch('jobs.services.slice_to_3mf', side_effect=SlicingFailed('boom'))
    def test_failure_records_error_and_is_not_retried(self, _slice):
        job = self.approved()
        self.assertFalse(slice_claimed_job(claim_next_job()))
        job.refresh_from_db()
        self.assertEqual(job.slicing_state, 'failed')
        self.assertEqual(job.slicing_error, 'boom')
        self.assertIsNone(claim_next_job())

    @mock.patch('jobs.services.slice_to_3mf', side_effect=SlicerNotConfigured('no slicer'))
    def test_not_configured_records_error(self, _slice):
        job = self.approved()
        slice_claimed_job(claim_next_job())
        job.refresh_from_db()
        self.assertEqual(job.slicing_error, 'no slicer')

    @mock.patch('jobs.services.slice_to_3mf', side_effect=RuntimeError('bug'))
    def test_unexpected_error_is_contained(self, _slice):
        job = self.approved()
        self.assertFalse(slice_claimed_job(claim_next_job()))
        job.refresh_from_db()
        self.assertEqual(job.slicing_state, 'failed')

    def test_stale_claim_released(self):
        stale = timezone.now() - timedelta(seconds=settings.ORCA_SLICER_TIMEOUT + 120)
        fresh = self.approved(slicing_started_at=timezone.now())
        old = self.approved(slicing_started_at=stale)
        self.assertEqual(reset_stale_claims(), 1)
        old.refresh_from_db()
        fresh.refresh_from_db()
        self.assertIsNone(old.slicing_started_at)
        self.assertIsNotNone(fresh.slicing_started_at)

    @mock.patch('jobs.services.slice_to_3mf')
    def test_command_once_drains_waiting_jobs(self, slice_mock):
        # The real slice_to_3mf moves the job to "queued"; mimic that so the
        # worker doesn't see the job as still waiting.
        slice_mock.side_effect = lambda job: Job.objects.filter(pk=job.pk).update(
            status=Job.Status.QUEUED,
        )
        self.approved()
        self.approved()
        call_command('slice_worker', '--once')
        self.assertEqual(slice_mock.call_count, 2)


BAMBUDDY_SETTINGS = dict(
    BAMBUDDY_URL='http://bambuddy.test',
    BAMBUDDY_API_KEY='key',
    BAMBUDDY_PRINTER_ID='1',
    BAMBUDDY_WEBHOOK_SECRET='s3cret',
    BAMBUDDY_STAGED=True,
)


@override_settings(**BAMBUDDY_SETTINGS)
class DispatchTestBase(ReviewTestBase):
    def sliced(self, **kwargs):
        kwargs.setdefault('status', Job.Status.QUEUED)
        kwargs.setdefault('approved_at', timezone.now())
        job = self.make_job(**kwargs)
        job.sliced_file.save(f'{job.id}.gcode.3mf', ContentFile(b'3mf'), save=True)
        return job

    def dispatched(self, **kwargs):
        kwargs.setdefault('bambuddy_file_id', '7')
        kwargs.setdefault('bambuddy_queue_id', '70')
        kwargs.setdefault('dispatched_at', timezone.now())
        return self.sliced(**kwargs)


class DispatchWorkerTests(DispatchTestBase):
    def test_claim_takes_oldest_undispatched_sliced_job_once(self):
        first = self.sliced()
        second = self.sliced()
        self.dispatched()
        self.sliced(dispatch_error='x')
        self.make_job(status=Job.Status.QUEUED)  # not sliced
        self.assertEqual(claim_next_dispatch(), first)
        self.assertEqual(claim_next_dispatch(), second)
        self.assertIsNone(claim_next_dispatch())

    @mock.patch('jobs.bambuddy.enqueue', return_value='55')
    @mock.patch('jobs.bambuddy.upload_file', return_value='9')
    def test_success_uploads_enqueues_and_stores_ids(self, upload, enqueue):
        job = self.sliced()
        self.assertTrue(dispatch_claimed_job(claim_next_dispatch()))
        self.assertEqual(upload.call_args.args[1], f'johncad-job-{job.id}.gcode.3mf')
        enqueue.assert_called_once_with('9', None)
        job.refresh_from_db()
        self.assertEqual((job.bambuddy_file_id, job.bambuddy_queue_id), ('9', '55'))
        self.assertIsNotNone(job.dispatched_at)
        self.assertIsNone(job.dispatch_started_at)
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual(job.dispatch_state, 'staged')

    @mock.patch('jobs.bambuddy.enqueue', side_effect=BambuddyError('queue down'))
    @mock.patch('jobs.bambuddy.upload_file', return_value='9')
    def test_failure_records_error_keeps_upload_and_is_not_retried(self, upload, _enqueue):
        job = self.sliced()
        self.assertFalse(dispatch_claimed_job(claim_next_dispatch()))
        job.refresh_from_db()
        self.assertEqual(job.dispatch_state, 'failed')
        self.assertEqual(job.dispatch_error, 'queue down')
        self.assertEqual(job.bambuddy_file_id, '9')
        self.assertIsNone(claim_next_dispatch())

        # Retry re-enqueues without uploading again.
        self.assertTrue(retry_dispatch(job))
        with mock.patch('jobs.bambuddy.enqueue', return_value='56'):
            self.assertTrue(dispatch_claimed_job(claim_next_dispatch()))
        self.assertEqual(upload.call_count, 1)

    @override_settings(BAMBUDDY_URL='')
    def test_not_configured_records_error(self):
        job = self.sliced()
        dispatch_claimed_job(claim_next_dispatch())
        job.refresh_from_db()
        self.assertIn('BAMBUDDY_URL', job.dispatch_error)

    def test_stale_claim_released(self):
        stale = timezone.now() - timedelta(seconds=settings.BAMBUDDY_TIMEOUT * 3 + 120)
        old = self.sliced(dispatch_started_at=stale)
        fresh = self.sliced(dispatch_started_at=timezone.now())
        self.assertEqual(reset_stale_dispatch_claims(), 1)
        old.refresh_from_db()
        fresh.refresh_from_db()
        self.assertIsNone(old.dispatch_started_at)
        self.assertIsNotNone(fresh.dispatch_started_at)

    @mock.patch('jobs.bambuddy.queue_item_event', return_value=None)
    @mock.patch('jobs.bambuddy.enqueue', side_effect=['1', '2'])
    @mock.patch('jobs.bambuddy.upload_file', side_effect=['a', 'b'])
    def test_command_once_drains_and_polls(self, _upload, enqueue, poll):
        self.sliced()
        self.sliced()
        call_command('dispatch_worker', '--once')
        self.assertEqual(enqueue.call_count, 2)
        self.assertEqual(sorted(c.args[0] for c in poll.call_args_list), ['1', '2'])

    @mock.patch('jobs.bambuddy.requests.request')
    def test_client_sends_key_and_queue_body(self, request):
        request.return_value = mock.Mock(status_code=200, content=b'{"id": 3}')
        request.return_value.json.return_value = {'id': 3}
        self.assertEqual(bambuddy.enqueue('9'), '3')
        method, url = request.call_args.args
        self.assertEqual((method, url), ('POST', 'http://bambuddy.test/api/v1/queue/'))
        self.assertEqual(request.call_args.kwargs['headers'], {'X-API-Key': 'key'})
        self.assertEqual(
            request.call_args.kwargs['json'],
            {'library_file_id': 9, 'printer_id': 1, 'manual_start': True},
        )

    @override_settings(BAMBUDDY_STAGED=False)
    @mock.patch('jobs.bambuddy.requests.request')
    def test_client_unstaged_queue_body(self, request):
        request.return_value = mock.Mock(status_code=200, content=b'{"id": 3}')
        request.return_value.json.return_value = {'id': 3}
        bambuddy.enqueue('9')
        self.assertIs(request.call_args.kwargs['json']['manual_start'], False)

    @mock.patch('jobs.bambuddy.requests.request')
    def test_client_upload(self, request):
        request.return_value = mock.Mock(status_code=200, content=b'{"id": 12}')
        request.return_value.json.return_value = {'id': 12, 'filename': 'x'}
        self.assertEqual(bambuddy.upload_file(b'3mf', 'johncad-job-1.gcode.3mf'), '12')
        method, url = request.call_args.args
        self.assertEqual((method, url), ('POST', 'http://bambuddy.test/api/v1/library/files/'))
        self.assertEqual(
            request.call_args.kwargs['files'], {'file': ('johncad-job-1.gcode.3mf', b'3mf')},
        )

    def test_default_url_is_localhost(self):
        from cms import settings as project_settings
        self.assertEqual(project_settings.BAMBUDDY_URL, 'http://127.0.0.1:8080')


class BambuddyAdminLoginTests(TestCase):
    """Adding/deleting printers uses a Bambuddy user's login, since Bambuddy
    refuses those to every API key."""

    def setUp(self):
        from .bambuddy_client import BambuddyClient
        self.client_ = BambuddyClient('http://bb.test', 'key', admin_username='agent',
                                      admin_password='pw')
        self.logins = 0
        self.login_reply = None
        self.expired = set()     # tokens Bambuddy now rejects
        self.calls = []
        patcher = mock.patch('jobs.bambuddy_client.requests.request', side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def reply(status, body=None):
        content = json.dumps(body).encode() if body is not None else b''
        response = mock.Mock(status_code=status, content=content, text=content.decode())
        response.json.return_value = body
        return response

    def fake(self, method, url, headers, timeout, **kwargs):
        path = url.removeprefix('http://bb.test/api/v1')
        self.calls.append((method, path, headers))
        if path == '/auth/login':
            if self.login_reply:
                return self.login_reply
            if kwargs['json'] != {'username': 'agent', 'password': 'pw'}:
                return self.reply(401, {'detail': 'Incorrect username or password'})
            self.logins += 1
            return self.reply(200, {'access_token': f'jwt{self.logins}', 'token_type': 'bearer'})
        if 'X-API-Key' in headers:
            if method in ('POST', 'DELETE') and path.startswith('/printers/'):
                return self.reply(
                    403, {'detail': 'API keys cannot be used for administrative operations'})
            return self.reply(200, [])
        token = headers.get('Authorization', '').removeprefix('Bearer ')
        if not token or token in self.expired:
            return self.reply(401, {'detail': 'Could not validate credentials'})
        return self.reply(200, {'id': 7})

    def test_add_and_delete_printer_use_the_login_once(self):
        self.client_.add_printer('X1C', '10.0.0.5', 'CODE', 'SERIAL')
        self.client_.delete_printer(7)
        self.assertEqual(self.logins, 1)
        self.assertEqual(
            [(m, p, h) for m, p, h in self.calls if p != '/auth/login'],
            [('POST', '/printers/', {'Authorization': 'Bearer jwt1'}),
             ('DELETE', '/printers/7', {'Authorization': 'Bearer jwt1'})],
        )

    def test_reads_still_use_the_api_key(self):
        self.assertIsNone(self.client_.find_printer_id('SERIAL'))
        self.assertEqual(self.calls, [('GET', '/printers/', {'X-API-Key': 'key'})])
        self.assertEqual(self.logins, 0)

    def test_expired_token_logs_in_again(self):
        self.client_.add_printer('X1C', '10.0.0.5', 'CODE', 'SERIAL')
        self.expired.add('jwt1')
        self.client_.add_printer('X1C', '10.0.0.5', 'CODE', 'SERIAL')
        self.assertEqual(self.logins, 2)
        self.assertEqual(self.calls[-1][2], {'Authorization': 'Bearer jwt2'})

    def test_wrong_password(self):
        self.client_.admin_password = 'nope'
        with self.assertRaisesMessage(BambuddyError, 'refused the login for "agent"'):
            self.client_.add_printer('X1C', '10.0.0.5', 'CODE', 'SERIAL')

    def test_two_factor_user_is_refused_clearly(self):
        self.login_reply = self.reply(200, {'requires_2fa': True, 'pre_auth_token': 'x'})
        with self.assertRaisesMessage(BambuddyError, 'two-factor login'):
            self.client_.add_printer('X1C', '10.0.0.5', 'CODE', 'SERIAL')

    def test_without_a_login_adding_is_not_configured(self):
        from .bambuddy_client import BambuddyClient, BambuddyNotConfigured
        client = BambuddyClient('http://bb.test', 'key')
        self.assertFalse(client.can_manage_printers)
        with self.assertRaises(BambuddyNotConfigured):
            client.add_printer('X1C', '10.0.0.5', 'CODE', 'SERIAL')
        self.assertEqual(self.calls, [])


class WebhookTests(DispatchTestBase):
    url = '/api/bambuddy/webhook/'

    def post(self, event, job=None, secret='s3cret', **variables):
        # Bambuddy's "generic" webhook payload: flat, with the print's
        # subtask name (upload name minus .gcode.3mf) as "filename".
        if job is not None:
            variables.setdefault('filename', f'johncad-job-{job.id}')
        payload = {
            'title': 'Print', 'message': '...', 'timestamp': '2026-10-29T03:00:00',
            'source': 'Bambuddy', 'event': event, 'printer': 'X1C', **variables,
        }
        return self.client.post(
            self.url,
            json.dumps(payload),
            content_type='application/json',
            headers={'Authorization': f'Bearer {secret}'} if secret else {},
        )

    def test_secret_required(self):
        job = self.dispatched()
        self.assertEqual(self.post('print_start', job, secret='nope').status_code, 403)
        self.assertEqual(self.post('print_start', job, secret='').status_code, 403)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)

    def test_secret_in_query_string(self):
        job = self.dispatched()
        response = self.client.post(
            self.url + '?secret=s3cret',
            json.dumps({'event': 'print_start', 'filename': f'johncad-job-{job.id}'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)

    @override_settings(BAMBUDDY_WEBHOOK_SECRET='')
    def test_blank_secret_rejects_everything(self):
        job = self.dispatched()
        self.assertEqual(self.post('print_start', job, secret='').status_code, 403)

    def test_full_lifecycle_and_idempotency(self):
        job = self.dispatched()
        self.assertEqual(self.post('print_start', job).json()['status'], 'ok')
        self.assertEqual(self.post('print_start', job).json()['status'], 'unchanged')
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.WORKING)
        self.assertIsNotNone(job.working_at)
        self.post('print_complete', job)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FINISHED)
        self.assertIsNotNone(job.finished_at)
        self.assertEqual(self.post('print_complete', job).json()['status'], 'unchanged')

    def test_complete_before_start_is_409(self):
        job = self.dispatched()
        self.assertEqual(self.post('print_complete', job).status_code, 409)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)

    def test_failed_and_stopped(self):
        job = self.dispatched(status=Job.Status.WORKING)
        self.post('print_failed', job, reason='Spaghetti detected')
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertIn('print_failed: Spaghetti detected', job.dispatch_error)
        other = self.dispatched(status=Job.Status.WORKING, bambuddy_file_id='8')
        self.post('print_stopped', other, reason='Unknown')
        other.refresh_from_db()
        self.assertEqual(other.status, Job.Status.FAILED)
        self.assertEqual(other.dispatch_error, 'Bambuddy reported print_stopped.')

    def test_full_filename_also_matches(self):
        job = self.dispatched()
        self.post('print_start', filename=f'johncad-job-{job.id}.gcode.3mf')
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.WORKING)

    def test_similar_name_does_not_match(self):
        job = self.dispatched()
        self.post('print_start', filename=f'johncad-job-{job.id}0')
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)

    def test_unknown_events_and_jobs_ignored(self):
        job = self.dispatched()
        self.assertEqual(self.post('print_progress', job).json()['status'], 'ignored')
        self.assertEqual(self.post('print_start', filename='benchy').json()['status'], 'ignored')
        self.assertEqual(self.post('test').json()['status'], 'ignored')
        undispatched = self.sliced()
        self.assertEqual(self.post('print_start', undispatched).json()['status'], 'ignored')

    def test_bad_json(self):
        response = self.client.post(
            self.url, 'nope', content_type='application/json',
            headers={'Authorization': 'Bearer s3cret'},
        )
        self.assertEqual(response.status_code, 400)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_old_printer_controller_api_is_gone(self):
        self.client.force_login(self.root)
        for path in ('/api/jobs/queue/', '/api/jobs/1/gcode/'):
            self.assertEqual(self.client.get(path).status_code, 404)
        for path in ('/api/jobs/1/working/', '/api/jobs/1/finished/'):
            self.assertEqual(self.client.post(path).status_code, 404)


class PollingFallbackTests(DispatchTestBase):
    def test_sync_applies_remote_status(self):
        started = self.dispatched(bambuddy_queue_id='1')
        done = self.dispatched(bambuddy_queue_id='2')  # missed its start webhook
        failed = self.dispatched(bambuddy_queue_id='3', status=Job.Status.WORKING)
        untouched = self.dispatched(bambuddy_queue_id='4')
        events = {'1': 'started', '2': 'completed', '3': 'failed', '4': None}
        with mock.patch('jobs.bambuddy.queue_item_event', side_effect=events.get):
            self.assertEqual(sync_from_bambuddy(), 3)
        statuses = [Job.objects.get(pk=j.pk).status for j in (started, done, failed, untouched)]
        self.assertEqual(
            statuses,
            [Job.Status.WORKING, Job.Status.FINISHED, Job.Status.FAILED, Job.Status.QUEUED],
        )

    @mock.patch('jobs.bambuddy.queue_item_event', return_value='missing')
    def test_missing_item_left_alone(self, _poll):
        job = self.dispatched()
        self.assertEqual(sync_from_bambuddy(), 0)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)

    @mock.patch('jobs.bambuddy.queue_item_event')
    def test_no_poll_when_nothing_in_flight(self, poll):
        self.sliced()
        self.assertEqual(sync_from_bambuddy(), 0)
        poll.assert_not_called()

    @mock.patch('jobs.bambuddy.requests.request')
    def test_queue_item_event_maps_statuses(self, request):
        expected = {
            'pending': None, 'printing': 'started', 'completed': 'completed',
            'failed': 'failed', 'skipped': 'failed', 'cancelled': 'failed',
        }
        for status, event in expected.items():
            request.return_value = mock.Mock(status_code=200, content=b'{}')
            request.return_value.json.return_value = {'id': 5, 'status': status}
            self.assertEqual(bambuddy.queue_item_event('5'), event, status)
        self.assertEqual(request.call_args.args, ('GET', 'http://bambuddy.test/api/v1/queue/5'))
        request.return_value = mock.Mock(status_code=404, content=b'{}', text='{"detail": "not found"}')
        self.assertEqual(bambuddy.queue_item_event('5'), 'missing')

    @mock.patch('jobs.bambuddy.requests.request')
    def test_queue_item_gives_bambuddys_reason(self, request):
        """What the print agent reports when a print fails."""
        client = bambuddy._client()
        request.return_value = mock.Mock(status_code=200, content=b'{}')
        for data, expected in (
            ({'status': 'failed', 'error_message': ' Printer rejected it. '},
             ('failed', 'Printer rejected it.')),
            ({'status': 'Printing', 'error_message': None}, ('printing', '')),
            ({'status': 'failed'}, ('failed', '')),
        ):
            request.return_value.json.return_value = {'id': 5, **data}
            self.assertEqual(client.queue_item('5'), expected)
        request.return_value = mock.Mock(status_code=404, content=b'{}', text='{"detail": "not found"}')
        self.assertEqual(client.queue_item('5'), ('missing', ''))


class DispatchButtonTests(DispatchTestBase):
    def test_review_retry_dispatch_error(self):
        job = self.sliced(dispatch_error='down')
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, 'Sending failed')
        self.assertContains(response, reverse('job-review-retry-dispatch', args=[job.pk]))
        self.client.post(reverse('job-review-retry-dispatch', args=[job.pk]))
        job.refresh_from_db()
        self.assertEqual(job.dispatch_state, 'waiting')

    def test_retry_failed_print_requeues(self):
        job = self.dispatched(
            status=Job.Status.FAILED, released_at=timezone.now(), failed_at=timezone.now(),
            dispatch_error='print_failed',
        )
        self.client.force_login(self.teacher)
        self.client.post(reverse('job-review-retry-dispatch', args=[job.pk]))
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual(job.bambuddy_queue_id, '')
        self.assertEqual(job.bambuddy_file_id, '7')
        self.assertEqual(claim_next_dispatch(), job)

    def test_cannot_retry_healthy_or_other_class_job(self):
        job = self.dispatched()
        self.client.force_login(self.teacher)
        self.client.post(reverse('job-review-retry-dispatch', args=[job.pk]))
        job.refresh_from_db()
        self.assertEqual(job.bambuddy_queue_id, '70')
        other_teacher = User.objects.create_user('other', password='pw', is_staff=True)
        self.client.force_login(other_teacher)
        failed = self.sliced(dispatch_error='x')
        response = self.client.post(reverse('job-review-retry-dispatch', args=[failed.pk]))
        self.assertEqual(response.status_code, 404)

    @mock.patch('jobs.bambuddy.start_item')
    def test_release_next_releases_oldest_staged(self, release):
        first = self.dispatched(dispatched_at=timezone.now() - timedelta(minutes=5), bambuddy_queue_id='81')
        second = self.dispatched()
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse('queue')), 'Plate cleared, release next')
        self.client.post(reverse('queue-release-next'))
        release.assert_called_once_with('81')
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.released_at)
        self.assertIsNone(second.released_at)
        self.assertEqual(first.dispatch_state, 'released')

    @mock.patch('jobs.bambuddy.start_item', side_effect=BambuddyError('offline'))
    def test_release_next_error_shown_and_not_marked(self, _release):
        job = self.dispatched()
        self.client.force_login(self.teacher)
        response = self.client.post(reverse('queue-release-next'), follow=True)
        self.assertContains(response, 'offline')
        job.refresh_from_db()
        self.assertIsNone(job.released_at)

    def test_release_next_staff_only(self):
        self.dispatched()
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(reverse('queue')), 'release next')
        self.assertEqual(self.client.post(reverse('queue-release-next')).status_code, 403)


class SlicingOutputTests(ReviewTestBase):
    @override_settings(ORCA_SLICER_CMD='orca')
    def test_exports_3mf_and_queues(self):
        job = self.make_job(status=Job.Status.APPROVED, template=self.template)
        commands = []
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca(commands)):
            slice_to_3mf(job)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertTrue(job.sliced_file.name.endswith('.gcode.3mf'))

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_command_is_the_template_command(self):
        job = self.make_job(status=Job.Status.APPROVED, template=self.template)
        commands = []
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca(commands)):
            slice_to_3mf(job)
        command = commands[0]
        export = command[command.index('--export-3mf') + 1]
        self.assertEqual(command[:7], [
            'orca', '--allow-newer-file', '--arrange', '1', '--slice', '0', '--export-3mf',
        ])
        self.assertTrue(os.path.isabs(export) and export.endswith('.gcode.3mf'))
        # One project is sliced: the template with the .stl in it, built next
        # to the output.
        self.assertEqual(command[-1], str(Path(export).parent / 'job.3mf'))
        self.assertNotIn(self.template.file.path, command)
        self.assertNotIn(job.attachment.file.path, command)
        # Presets are no longer loaded one by one: the template holds them.
        self.assertNotIn('--load-settings', command)
        self.assertNotIn('--load-filaments', command)

    @override_settings(ORCA_SLICER_CMD='orca', ORCA_SLICER_DATADIR='/orca/data')
    def test_datadir_goes_before_the_project(self):
        commands = []
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca(commands)):
            slice_to_3mf(self.make_job(status=Job.Status.APPROVED, template=self.template))
        command = commands[0]
        self.assertEqual(command[command.index('--datadir') + 1], '/orca/data')
        self.assertEqual(command.index('--datadir'), len(command) - 3)

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_the_project_is_the_template_with_the_stl_in_it(self):
        projects = []
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca([], projects)):
            slice_to_3mf(self.make_job(status=Job.Status.APPROVED, template=self.template))
        project = projects[0]
        self.assertEqual(
            json.loads(project['Metadata/project_settings.config']), PROJECT_SETTINGS)
        self.assertIn('<item objectid="2"', project['3D/3dmodel.model'].decode())
        self.assertIn(b'value="part"', project['Metadata/model_settings.config'])
        # The triangle, moved to be around its own middle.
        mesh = project['3D/Objects/object_1.model'].decode()
        self.assertIn('<vertex x="-5" y="-5" z="0"/>', mesh)
        self.assertIn('<triangle v1="0" v2="1" v3="2"/>', mesh)

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_supports_are_turned_on_in_the_project(self):
        projects = []
        job = self.make_job(status=Job.Status.APPROVED, template=self.template, supports=True)
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca([], projects)):
            slice_to_3mf(job)
        settings = json.loads(projects[0]['Metadata/project_settings.config'])
        self.assertEqual(settings, {**PROJECT_SETTINGS, **SUPPORT_SETTINGS})
        self.assertEqual(settings['enable_support'], '1')

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_auto_orient_orients_on_the_first_run(self):
        commands = []
        job = self.make_job(status=Job.Status.APPROVED, template=self.template, auto_orient=True)
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca(commands)):
            slice_to_3mf(job)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][commands[0].index('--orient') + 1], '1')

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_auto_orient_is_not_retried(self):
        commands = []
        job = self.make_job(status=Job.Status.APPROVED, template=self.template, auto_orient=True)
        fails = self.orca_that_fails_flat(commands, fail_with_orient=True)
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fails):
            with self.assertRaises(SlicingFailed):
                slice_to_3mf(job)
        self.assertEqual(len(commands), 1)

    def orca_that_fails_flat(self, commands, fail_with_orient=False):
        """Orca that reports an empty first layer, unless told to orient."""
        empty_first_layer = (
            "AJ Belt: One object has an empty first layer and can't be printed. "
            'Please Cut the bottom or enable supports.'
        )
        sliced = fake_orca(commands)

        def run(command, **kwargs):
            if '--orient' not in command or fail_with_orient:
                commands.append(command)
                return mock.Mock(returncode=156, stdout=empty_first_layer, stderr='')
            return sliced(command, **kwargs)
        return run

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_an_empty_first_layer_is_sliced_again_oriented(self):
        commands = []
        job = self.make_job(status=Job.Status.APPROVED, template=self.template)
        with mock.patch('jobs.slicing.subprocess.run', side_effect=self.orca_that_fails_flat(commands)):
            slice_to_3mf(job)
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual(len(commands), 2)
        self.assertNotIn('--orient', commands[0])
        orient = commands[1].index('--orient')
        self.assertEqual(commands[1][orient + 1], '1')
        self.assertEqual(commands[1][-1], commands[0][-1])

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_other_failures_are_not_sliced_again(self):
        result = mock.Mock(returncode=156, stdout='Nothing to be sliced', stderr='')
        job = self.make_job(status=Job.Status.APPROVED, template=self.template)
        with mock.patch('jobs.slicing.subprocess.run', return_value=result) as run:
            with self.assertRaises(SlicingFailed):
                slice_to_3mf(job)
        self.assertEqual(run.call_count, 1)

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_an_empty_first_layer_after_orienting_says_what_to_do(self):
        commands = []
        job = self.make_job(status=Job.Status.APPROVED, template=self.template)
        fails = self.orca_that_fails_flat(commands, fail_with_orient=True)
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fails):
            with self.assertRaises(SlicingFailed) as caught:
                slice_to_3mf(job)
        self.assertEqual(len(commands), 2)
        message = str(caught.exception)
        self.assertTrue(message.startswith('The model has no flat side to stand on'))
        self.assertIn('Retry with Supports ticked', message)
        self.assertIn('slicing failed', message)

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_an_unreadable_stl_fails_without_running_orca(self):
        empty = Attachment.objects.create(
            user=self.student, name='empty',
            file=SimpleUploadedFile('empty.stl', b'solid nothing\nendsolid\n'),
        )
        job = self.make_job(status=Job.Status.APPROVED, template=self.template, attachment=empty)
        with mock.patch('jobs.slicing.subprocess.run') as run:
            with self.assertRaisesMessage(SlicingFailed, 'no triangles'):
                slice_to_3mf(job)
        run.assert_not_called()

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_newer_template_error_explains_what_to_do(self):
        job = self.make_job(status=Job.Status.APPROVED, template=self.template)
        output = '\n'.join(f'progress {n}' for n in range(40)) + '\nVersion Check: not supported'
        result = mock.Mock(returncode=232, stdout=output, stderr='')
        with mock.patch('jobs.slicing.subprocess.run', return_value=result):
            with self.assertRaises(SlicingFailed) as caught:
                slice_to_3mf(job)
        message = str(caught.exception)
        self.assertTrue(message.startswith('OrcaSlicer exited 232 (-24): the template was saved by a newer'))
        self.assertIn('flatpak update com.orcaslicer.OrcaSlicer', message)
        self.assertIn('The template was saved with OrcaSlicer-2.5.1.', message)
        # Only the end of OrcaSlicer's output is kept.
        self.assertIn('Version Check: not supported', message)
        self.assertNotIn('progress 10\n', message)

    def test_exit_codes_are_read_as_orcaslicers_negative_codes(self):
        for returncode, expected in (
            (232, 'OrcaSlicer exited 232 (-24): the template was saved by a newer'),
            (4294967272, 'OrcaSlicer exited 4294967272 (-24): the template was saved'),
            (-24, 'OrcaSlicer exited -24: the template was saved'),
            (204, 'OrcaSlicer exited 204 (-52): the model sticks out past the edge'),
            (1, 'OrcaSlicer exited 1'),
        ):
            with self.subTest(returncode=returncode):
                result = mock.Mock(returncode=returncode, stdout='', stderr='')
                self.assertTrue(describe_failure(result, self.template).startswith(expected))
        result = mock.Mock(returncode=1, stdout='', stderr='boom')
        self.assertEqual(describe_failure(result, self.template), 'OrcaSlicer exited 1\nboom')

    def test_review_page_keeps_the_errors_line_breaks(self):
        self.make_job(status=Job.Status.APPROVED, slicing_error='OrcaSlicer exited 1\nboom')
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse('job-review')), 'OrcaSlicer exited 1<br>boom')

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_no_3mf_output_fails(self):
        job = self.make_job(status=Job.Status.APPROVED, template=self.template)
        result = mock.Mock(returncode=0, stdout='', stderr='')
        with mock.patch('jobs.slicing.subprocess.run', return_value=result):
            with self.assertRaises(SlicingFailed):
                slice_to_3mf(job)


def fake_orca(outputs, projects=None):
    """subprocess.run stand-in that records the command and writes a .3mf.
    The project it was given (the last argument) is read into `projects`."""
    def run(command, **kwargs):
        outputs.append(command)
        if projects is not None:
            with zipfile.ZipFile(command[-1]) as project:
                projects.append({name: project.read(name) for name in project.namelist()})
        Path(command[command.index('--export-3mf') + 1]).write_bytes(b'3mf')
        return mock.Mock(returncode=0, stdout='', stderr='')
    return run


class ApprovalChoiceTests(ReviewTestBase):
    """The teacher picks a printer and one of its templates on /review/."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.fine = SlicerTemplate.objects.create(name='Fine', file=template_3mf())
        cls.petg = SlicerTemplate.objects.create(name='PETG', file=template_3mf())

    def setUp(self):
        self.p1 = self.make_printer('X1C', 4, templates=[self.template, self.fine])
        self.p2 = self.make_printer('P1S', 9, templates=[self.petg])
        self.client.force_login(self.teacher)

    def test_approve_sets_printer_and_template(self):
        job = self.make_job()
        response = self.approve(job, self.p1, self.fine, follow=True)
        job.refresh_from_db()
        self.assertEqual(
            (job.status, job.printer, job.template), (Job.Status.APPROVED, self.p1, self.fine),
        )
        self.assertContains(response, 'approved for X1C with &quot;Fine&quot;')

    def test_approve_sets_supports_and_auto_orient(self):
        job = self.make_job()
        self.client.post(reverse('job-review-approve', args=[job.pk]), {
            'target': f'{self.p1.pk}:{self.fine.pk}', 'supports': 'on', 'auto_orient': 'on',
        })
        job.refresh_from_db()
        self.assertEqual((job.status, job.supports, job.auto_orient), (Job.Status.APPROVED, True, True))

    def test_slicing_retry_can_turn_the_toggles_off(self):
        job = self.make_job(
            status=Job.Status.APPROVED, slicing_error='spaghetti', printer=self.p1,
            template=self.template, supports=True, auto_orient=True,
        )
        self.client.post(reverse('job-review-approve', args=[job.pk]), {
            'target': f'{self.p1.pk}:{self.template.pk}',
        })
        job.refresh_from_db()
        self.assertEqual((job.slicing_error, job.supports, job.auto_orient), ('', False, False))

    def test_the_review_page_offers_the_toggles(self):
        self.make_job()
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, 'name="supports"')
        self.assertContains(response, 'name="auto_orient"')

    def test_approve_without_a_choice_is_refused(self):
        job = self.make_job()
        response = self.client.post(reverse('job-review-approve', args=[job.pk]), follow=True)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.PENDING)
        self.assertContains(response, 'Choose a printer and template.')

    def test_bad_choices_are_refused(self):
        inactive = self.make_printer('Old', 2, is_active=False)
        bare = Printer.objects.create(name='Bare', bambuddy_printer_id=3)
        job = self.make_job()
        for target in (
            f'{self.p2.pk}:{self.fine.pk}',  # another printer's template
            f'{inactive.pk}:{self.template.pk}',
            f'{bare.pk}:{self.template.pk}',
            f'99999:{self.template.pk}',
            f'{self.p1.pk}:99999',
            f'{self.p1.pk}',
            'abc',
        ):
            with self.subTest(target=target):
                response = self.client.post(
                    reverse('job-review-approve', args=[job.pk]), {'target': target}, follow=True,
                )
                job.refresh_from_db()
                self.assertEqual((job.status, job.printer, job.template), (Job.Status.PENDING, None, None))
                self.assertContains(response, 'no longer available')

    def test_slicing_retry_can_change_printer_and_template(self):
        job = self.make_job(
            status=Job.Status.APPROVED, slicing_error='bad template',
            printer=self.p1, template=self.template,
        )
        self.approve(job, self.p2, self.petg)
        job.refresh_from_db()
        self.assertEqual((job.printer, job.template, job.slicing_error), (self.p2, self.petg, ''))

    def test_admin_style_approve_uses_the_printers_default_template(self):
        job = self.make_job()
        self.assertFalse(approve_job(job))
        job.printer = self.p1
        job.save()
        self.assertTrue(approve_job(job))
        job.refresh_from_db()
        self.assertEqual(job.template, self.template)

    def test_approve_job_keeps_the_jobs_template_on_the_same_printer(self):
        job = self.make_job(
            status=Job.Status.APPROVED, slicing_error='boom', printer=self.p1, template=self.fine,
        )
        self.assertTrue(approve_job(job))
        job.refresh_from_db()
        self.assertEqual(job.template, self.fine)

    def test_approve_job_refuses_a_template_the_printer_does_not_offer(self):
        job = self.make_job()
        self.assertFalse(approve_job(job, self.p1, self.petg))
        bare = Printer.objects.create(name='Bare', bambuddy_printer_id=3)
        self.assertFalse(approve_job(job, bare))
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.PENDING)

    def test_review_page_offers_each_printers_templates(self):
        self.make_job()
        self.make_job(status=Job.Status.APPROVED, printer=self.p1, template=self.fine)
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, 'name="target"')
        self.assertContains(
            response, f'<option value="{self.p1.pk}:{self.template.pk}">X1C: Standard (default)</option>',
        )
        self.assertContains(response, f'<option value="{self.p1.pk}:{self.fine.pk}">X1C: Fine</option>')
        self.assertContains(response, f'<option value="{self.p2.pk}:{self.petg.pk}">P1S: PETG (default)</option>')
        self.assertNotContains(response, f'value="{self.p2.pk}:{self.fine.pk}"')
        # The approved job's row names its printer and template.
        self.assertContains(response, '<div class="cell-sub">Fine</div>')

    def test_retry_preselects_the_jobs_choice(self):
        self.make_job(
            status=Job.Status.APPROVED, slicing_error='boom', printer=self.p1, template=self.fine,
        )
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, f'<option value="{self.p1.pk}:{self.fine.pk}" selected>')

    def test_inactive_or_templateless_printers_are_not_offered(self):
        self.p2.is_active = False
        self.p2.save()
        self.p1.set_templates([])
        self.make_job()
        response = self.client.get(reverse('job-review'))
        self.assertNotContains(response, 'X1C:')
        self.assertNotContains(response, 'P1S:')
        self.assertContains(response, 'No printer is ready to print')

    def test_printer_with_jobs_cannot_be_deleted(self):
        from django.db.models import ProtectedError
        self.make_job(printer=self.p1)
        with self.assertRaises(ProtectedError):
            self.p1.delete()


@override_settings(ORCA_SLICER_CMD='orca')
class TemplateSlicingTests(ReviewTestBase):
    def slice(self, job):
        commands = []
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca(commands)):
            slice_to_3mf(job)
        return commands[0]

    def test_slices_into_the_jobs_template(self):
        other_settings = {**PROJECT_SETTINGS, 'print_settings_id': '0.12mm Fine'}
        other = SlicerTemplate.objects.create(name='Other', file=template_3mf(other_settings))
        projects = []
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca([], projects)):
            slice_to_3mf(self.make_job(status=Job.Status.APPROVED, template=other))
        self.assertEqual(
            json.loads(projects[0]['Metadata/project_settings.config']), other_settings)
        # Built in the scratch dir under MEDIA_ROOT, which the Flatpak can read.
        command = self.slice(self.make_job(status=Job.Status.APPROVED, template=other))
        self.assertTrue(command[-1].startswith(str(settings.MEDIA_ROOT)))

    def test_job_without_a_template_is_not_configured(self):
        job = self.make_job(status=Job.Status.APPROVED)
        with mock.patch('jobs.slicing.subprocess.run') as run:
            with self.assertRaisesMessage(SlicerNotConfigured, 'No slicer template was chosen'):
                slice_to_3mf(job)
        run.assert_not_called()

    def test_missing_template_file_names_the_template(self):
        gone = SlicerTemplate.objects.create(name='Gone', file=template_3mf())
        os.remove(gone.file.path)
        job = self.make_job(status=Job.Status.APPROVED, template=gone)
        with mock.patch('jobs.slicing.subprocess.run') as run:
            with self.assertRaisesMessage(SlicerNotConfigured, 'slicer template "Gone" is missing'):
                slice_to_3mf(job)
        run.assert_not_called()

    def test_worker_stores_the_missing_template_error_for_review(self):
        job = self.make_job(status=Job.Status.APPROVED, approved_at=timezone.now())
        self.assertFalse(slice_claimed_job(claim_next_job()))
        job.refresh_from_db()
        self.assertIn('No slicer template was chosen', job.slicing_error)
        self.assertEqual(job.slicing_state, 'failed')


class PrinterDispatchTests(DispatchTestBase):
    def setUp(self):
        self.p1 = Printer.objects.create(name='X1C', bambuddy_printer_id=4)
        self.p2 = Printer.objects.create(name='P1S', bambuddy_printer_id=9)

    @mock.patch('jobs.bambuddy.enqueue', return_value='55')
    @mock.patch('jobs.bambuddy.upload_file', return_value='9')
    def test_dispatch_uses_the_jobs_bambuddy_printer(self, _upload, enqueue):
        self.sliced(printer=self.p2)
        dispatch_claimed_job(claim_next_dispatch())
        enqueue.assert_called_once_with('9', 9)

    @mock.patch('jobs.bambuddy.requests.request')
    def test_enqueue_body_uses_given_printer_id(self, request):
        request.return_value = mock.Mock(status_code=200, content=b'{"id": 3}')
        request.return_value.json.return_value = {'id': 3}
        bambuddy.enqueue('9', 4)
        self.assertEqual(
            request.call_args.kwargs['json'],
            {'library_file_id': 9, 'printer_id': 4, 'manual_start': True},
        )

    @mock.patch('jobs.bambuddy.start_item')
    def test_release_is_per_printer(self, release):
        a = self.dispatched(printer=self.p1, bambuddy_queue_id='81')
        b = self.dispatched(printer=self.p2, bambuddy_queue_id='82')
        self.client.force_login(self.teacher)
        page = self.client.get(reverse('queue'))
        self.assertContains(page, 'Plate cleared on X1C, release next')
        self.assertContains(page, 'Plate cleared on P1S, release next')
        self.client.post(reverse('queue-release-next'), {'printer': self.p2.pk})
        release.assert_called_once_with('82')
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertIsNone(a.released_at)
        self.assertIsNotNone(b.released_at)

    @mock.patch('jobs.bambuddy.start_item')
    def test_release_picks_oldest_staged_on_that_printer_only(self, release):
        self.dispatched(printer=self.p1, bambuddy_queue_id='90',
                        dispatched_at=timezone.now() - timedelta(minutes=9))
        self.dispatched(printer=self.p2, bambuddy_queue_id='91',
                        dispatched_at=timezone.now() - timedelta(minutes=5))
        self.dispatched(printer=self.p2, bambuddy_queue_id='92')
        self.client.force_login(self.teacher)
        self.client.post(reverse('queue-release-next'), {'printer': self.p2.pk})
        release.assert_called_once_with('91')

    @mock.patch('jobs.bambuddy.start_item')
    def test_jobs_without_printer_still_release_with_no_printer_field(self, release):
        self.dispatched(bambuddy_queue_id='70')
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse('queue')), 'Plate cleared, release next')
        self.client.post(reverse('queue-release-next'))
        release.assert_called_once_with('70')

    def test_release_unknown_printer_is_an_error(self):
        self.client.force_login(self.teacher)
        response = self.client.post(reverse('queue-release-next'), {'printer': '999'}, follow=True)
        self.assertContains(response, 'no longer exists')

    def test_queue_page_shows_printer_column(self):
        self.dispatched(printer=self.p1)
        self.client.force_login(self.student)
        self.assertContains(self.client.get(reverse('queue')), '<td>X1C</td>', html=False)
