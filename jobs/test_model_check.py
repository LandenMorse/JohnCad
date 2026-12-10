"""The model check (model_check.py), the print choices it ticks, the brim,
the plate picture on /review/ and the print options sent to Bambuddy."""
import json
import struct
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from attachments.models import Attachment

from .bambuddy_client import BambuddyClient
from .model_check import check_model
from .models import Job
from .services import approve_job, check_next_model
from .slicing import slice_to_3mf
from .tests import PROJECT_SETTINGS, ReviewTestBase, fake_orca
from .threemf import BRIM_SETTINGS, SUPPORT_SETTINGS, read_stl

# A box's faces, as corners (x, y, z bits: 1, 2, 4) counter-clockwise seen
# from outside, so every normal points out.
BOX_FACES = ((0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5))


def box(x0, y0, z0, x1, y1, z1):
    """A box as a list of triangles, each three (x, y, z) corners."""
    corner = [
        (x1 if i & 1 else x0, y1 if i & 2 else y0, z1 if i & 4 else z0) for i in range(8)
    ]
    return [
        (corner[a], corner[b], corner[c])
        for a, b, c, d in BOX_FACES
        for a, b, c in ((a, b, c), (a, c, d))
    ]


def mesh(triangles):
    """`triangles` as check_model takes them: vertices and index triples."""
    vertices = [v for t in triangles for v in t]
    return vertices, [(i, i + 1, i + 2) for i in range(0, len(vertices), 3)]


def binary_stl(triangles):
    return (
        b'\0' * 80 + struct.pack('<I', len(triangles))
        + b''.join(struct.pack('<12x9f2x', *(c for v in t for c in v)) for t in triangles)
    )


CUBE = box(0, 0, 0, 20, 20, 20)
TOWER = box(0, 0, 0, 8, 8, 40)
# A 10 mm stem holding up a 40 mm plate: the plate's underside overhangs.
TEE = box(15, 15, 0, 25, 25, 20) + box(0, 0, 20, 40, 40, 22)
# Stands on one corner.
POINT_DOWN = [
    ((0, 0, 0), (10, 0, 10), (0, 10, 10)),
    ((0, 0, 0), (0, 10, 10), (-10, -10, 10)),
    ((0, 0, 0), (-10, -10, 10), (10, 0, 10)),
    ((10, 0, 10), (-10, -10, 10), (0, 10, 10)),
]


class CheckModelTests(SimpleTestCase):
    def test_a_cube_needs_nothing(self):
        result = check_model(*mesh(CUBE))
        self.assertEqual(
            (result['height'], result['base_area'], result['overhang_area']), (20, 400, 0))
        self.assertEqual((result['suggest'], result['notes']), ([], []))

    def test_a_tall_thin_model_gets_a_brim(self):
        result = check_model(*mesh(TOWER))
        self.assertEqual(result['suggest'], ['brim'])
        self.assertIn('40 mm tall on a 64 mm', result['notes'][0])

    def test_a_small_base_gets_a_brim(self):
        self.assertEqual(check_model(*mesh(box(0, 0, 0, 5, 5, 3)))['suggest'], ['brim'])

    def test_an_overhang_gets_supports(self):
        result = check_model(*mesh(TEE))
        self.assertEqual(result['suggest'], ['supports'])
        self.assertEqual(result['base_area'], 100)
        self.assertGreaterEqual(result['overhang_area'], 1500)

    def test_a_model_on_a_point_gets_auto_orient(self):
        result = check_model(*mesh(POINT_DOWN))
        self.assertEqual(result['suggest'], ['auto_orient'])

    def test_it_reads_an_stl(self):
        self.assertEqual(check_model(*read_stl(binary_stl(TOWER)))['suggest'], ['brim'])

    def test_an_empty_model(self):
        self.assertEqual(check_model([], [])['suggest'], [])


class CheckNextModelTests(ReviewTestBase):
    def job_for(self, triangles, **kwargs):
        attachment = Attachment.objects.create(
            user=self.student, name='model',
            file=SimpleUploadedFile('model.stl', binary_stl(triangles)),
        )
        return self.make_job(attachment=attachment, **kwargs)

    def test_it_ticks_what_a_pending_job_needs(self):
        job = self.job_for(TEE)
        self.assertTrue(check_next_model())
        job.refresh_from_db()
        self.assertEqual((job.supports, job.brim, job.auto_orient), (True, False, False))
        self.assertEqual(job.model_check['suggest'], ['supports'])
        self.assertFalse(check_next_model())

    def test_it_leaves_other_jobs_alone(self):
        self.job_for(TEE, status=Job.Status.APPROVED)
        self.job_for(TEE, model_check={'suggest': [], 'notes': []})
        self.assertFalse(check_next_model())

    def test_it_never_unticks(self):
        job = self.job_for(CUBE, brim=True)
        check_next_model()
        job.refresh_from_db()
        self.assertTrue(job.brim)

    def test_a_bad_file_is_noted_not_raised(self):
        attachment = Attachment.objects.create(
            user=self.student, name='bad', file=SimpleUploadedFile('bad.stl', b'not an stl'))
        job = self.make_job(attachment=attachment)
        self.assertTrue(check_next_model())
        job.refresh_from_db()
        self.assertTrue(job.model_check['error'])
        self.assertFalse(check_next_model())

    def test_the_slice_worker_checks_models(self):
        job = self.job_for(TOWER)
        call_command('slice_worker', once=True)
        job.refresh_from_db()
        self.assertTrue(job.brim)

    def test_the_review_page_shows_what_it_found(self):
        self.job_for(TOWER)
        check_next_model()
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, 'brim ticked')
        self.assertContains(response, 'name="brim" checked')


class BrimTests(ReviewTestBase):
    def setUp(self):
        self.printer = self.make_printer()
        self.client.force_login(self.teacher)

    def test_approve_sets_brim(self):
        job = self.make_job()
        self.client.post(reverse('job-review-approve', args=[job.pk]), {
            'target': f'{self.printer.pk}:{self.template.pk}', 'brim': 'on',
        })
        job.refresh_from_db()
        self.assertEqual((job.status, job.brim, job.supports), (Job.Status.APPROVED, True, False))

    def test_approve_job_refuses_unknown_choices(self):
        with self.assertRaises(TypeError):
            approve_job(self.make_job(), self.printer, rafts=True)

    @override_settings(ORCA_SLICER_CMD='orca')
    def test_brim_and_supports_go_in_the_project(self):
        projects = []
        job = self.make_job(
            status=Job.Status.APPROVED, template=self.template, brim=True, supports=True)
        with mock.patch('jobs.slicing.subprocess.run', side_effect=fake_orca([], projects)):
            slice_to_3mf(job)
        self.assertEqual(
            json.loads(projects[0]['Metadata/project_settings.config']),
            {**PROJECT_SETTINGS, **SUPPORT_SETTINGS, **BRIM_SETTINGS},
        )


class PlatePictureOnReviewTests(ReviewTestBase):
    def test_a_sliced_job_shows_its_plate(self):
        job = self.make_job(status=Job.Status.QUEUED, sliced_file='sliced/1.gcode.3mf')
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('job-review'))
        self.assertContains(response, reverse('job-picture', args=[job.pk]))

    def test_an_unsliced_job_does_not(self):
        job = self.make_job()
        self.client.force_login(self.teacher)
        response = self.client.get(reverse('job-review'))
        self.assertNotContains(response, reverse('job-picture', args=[job.pk]))


class PrintOptionsTests(SimpleTestCase):
    def test_print_options(self):
        self.assertEqual(BambuddyClient.print_options(), {})
        self.assertEqual(
            BambuddyClient.print_options(bed_levelling=True, first_layer_inspection=True),
            {'bed_levelling': True, 'layer_inspect': True},
        )

    def test_enqueue_sends_them(self):
        client = BambuddyClient('http://bambuddy.test', 'key')
        response = mock.Mock(status_code=200, content=b'{"id": 3}')
        response.json.return_value = {'id': 3}
        with mock.patch.object(BambuddyClient, '_send', return_value=response) as send:
            client.enqueue('9', 4, True, print_options={'bed_levelling': True})
        self.assertEqual(send.call_args.kwargs['json'], {
            'library_file_id': 9, 'printer_id': 4, 'manual_start': True, 'bed_levelling': True,
        })
