import logging
import math
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Job, Printer
from .slicing import SlicerNotConfigured, SlicingFailed, slice_to_3mf

logger = logging.getLogger(__name__)


def jobs_visible_to(user):
    """Jobs `user` may review: all for superusers; otherwise jobs submitted to
    a class they teach, plus their own."""
    if user.is_superuser:
        return Job.objects.all()
    return Job.objects.filter(Q(classroom__teachers=user) | Q(user=user)).distinct()


def outside_prints(printers):
    """The printers among `printers` busy with a print that isn't a JohnCad
    job (started on the printer's screen, or in Bambuddy)."""
    return [printer for printer in printers if printer.live and printer.live['outside']]


def estimate_queue(jobs, outside=()):
    """Queued and printing jobs, printing first, each given `minutes_left`
    (until it is done, if every plate is cleared as soon as the print before
    it ends; None if unknown) and `done_at`. A printing job also gets `live`,
    its printer's status, if the printer is printing that job. Each printer's
    jobs are taken in the order given, behind any print from `outside_prints`
    on it."""
    now = timezone.now()
    ahead = {printer.pk: printer.live['remaining_minutes'] for printer in outside}
    jobs = sorted(jobs, key=lambda job: job.status != Job.Status.WORKING)
    for job in jobs:
        own = math.ceil(job.print_seconds / 60) if job.print_seconds else None
        if job.status == Job.Status.WORKING:
            job.live = job.printer.live if job.printer_id else None
            if Printer.busy_with_other(job.live, job):
                job.live = None
            left = job.live['remaining_minutes'] if job.live and job.live['busy'] else None
            if left is None and own is not None and job.working_at:
                left = max(own - int((now - job.working_at).total_seconds() // 60), 0)
        else:
            before = ahead.get(job.printer_id, 0)
            left = None if before is None or own is None else before + own
        ahead[job.printer_id] = left
        job.minutes_left = left
        job.done_at = None if left is None else now + timedelta(minutes=left)
    return jobs


def _template_for_approval(job, printer, template):
    """The template to slice `job` into on `printer`, or None. A template the
    caller names must be one of the printer's; with none named, the job keeps
    the one it had for this printer, else the printer's default."""
    offered = set(printer.templates.all())
    if template is not None:
        return template if template in offered else None
    kept = job.template if job.printer_id == printer.pk else None
    return next((t for t in (kept, printer.default_template) if t in offered), None)


def approve_job(job, printer=None, template=None, supports=None, auto_orient=None):
    """Approve a pending job, or re-queue one whose slicing failed.

    `printer` and `template` are the teacher's choice: the printer decides
    which Bambuddy printer the job goes to, the template (one of that
    printer's) is what it is sliced into. Without a printer the job's existing
    one is kept; without a template, see `_template_for_approval`. A job can't
    be approved without both (returns False). `supports` and `auto_orient`
    (see Job) are set when given and kept when None.

    Slicing itself happens later in the `slice_worker` command, so this returns
    immediately. Returns False if the job wasn't in a state that can be
    (re)approved, e.g. it's already being sliced or was rejected.
    """
    printer = printer or job.printer
    if printer is None:
        return False
    template = _template_for_approval(job, printer, template)
    if template is None:
        return False
    options = {'printer': printer, 'template': template}
    if supports is not None:
        options['supports'] = supports
    if auto_orient is not None:
        options['auto_orient'] = auto_orient
    approved = Job.objects.filter(pk=job.pk, status=Job.Status.PENDING).update(
        status=Job.Status.APPROVED,
        approved_at=timezone.now(),
        slicing_error='',
        **options,
    )
    if approved:
        return True
    # Retry: only a job whose slice failed, never one a worker is slicing. The
    # printer and template may change here, since a wrong template is a common
    # reason to fail.
    return bool(
        Job.objects.filter(
            pk=job.pk,
            status=Job.Status.APPROVED,
            slicing_started_at__isnull=True,
        ).exclude(slicing_error='').update(
            slicing_error='', **options,
        )
    )


def delete_template(template):
    """Delete a slicer template and its file. Returns False (and deletes
    nothing) while a job is still waiting to be sliced with it."""
    with transaction.atomic():
        waiting = Job.objects.select_for_update().filter(
            template=template, status=Job.Status.APPROVED, sliced_file='',
        )
        if waiting.exists():
            return False
        stored_file = template.file
        template.delete()
        transaction.on_commit(lambda: stored_file.delete(save=False))
    return True


def reject_job(job):
    """Reject a pending job. Returns False if it was no longer pending."""
    updated = Job.objects.filter(pk=job.pk, status=Job.Status.PENDING).update(
        status=Job.Status.REJECTED,
    )
    return bool(updated)


def delete_job(job):
    """Delete a job and its print history row. Returns False (and deletes
    nothing) while the job is queued or printing, so a running print is never
    orphaned. The student's uploaded file is kept."""
    deleted, _ = Job.objects.filter(pk=job.pk).exclude(
        status__in=[Job.Status.QUEUED, Job.Status.WORKING],
    ).delete()
    return bool(deleted)


def reset_stale_claims():
    """Release jobs a crashed/killed worker claimed but never finished."""
    cutoff = timezone.now() - timedelta(seconds=settings.ORCA_SLICER_TIMEOUT + 60)
    released = Job.objects.filter(
        status=Job.Status.APPROVED,
        slicing_started_at__lt=cutoff,
    ).update(slicing_started_at=None)
    if released:
        logger.warning('Released %s stale slicing claim(s).', released)
    return released


def claim_next_job():
    """Atomically claim the oldest approved job awaiting slicing, or None."""
    with transaction.atomic():
        job = (
            # of=('self',): lock the job row only. Postgres refuses FOR UPDATE on
            # the nullable template join otherwise.
            Job.objects.select_for_update(skip_locked=True, of=('self',))
            .select_related('attachment', 'template')
            .filter(
                status=Job.Status.APPROVED,
                sliced_file='',
                slicing_error='',
                slicing_started_at__isnull=True,
            )
            .order_by('approved_at', 'id')
            .first()
        )
        if job is not None:
            job.slicing_started_at = timezone.now()
            job.save(update_fields=['slicing_started_at'])
        return job


def slice_claimed_job(job):
    """Slice a job returned by claim_next_job(). Returns True on success.

    On failure the error is stored on the job (shown on the review page) and
    the job stays "approved" until a teacher retries it.
    """
    try:
        slice_to_3mf(job)
    except (SlicerNotConfigured, SlicingFailed) as exc:
        if isinstance(exc, SlicerNotConfigured):
            logger.warning('Job #%s not sliced, slicer not configured: %s', job.id, exc)
        else:
            logger.error('Job #%s slicing failed: %s', job.id, exc)
        Job.objects.filter(pk=job.pk).update(
            slicing_error=str(exc) or exc.__class__.__name__,
            slicing_started_at=None,
        )
        return False
    except Exception:
        logger.exception('Job #%s slicing crashed unexpectedly.', job.id)
        Job.objects.filter(pk=job.pk).update(
            slicing_error='Unexpected error while slicing; see the server log.',
            slicing_started_at=None,
        )
        return False
    Job.objects.filter(pk=job.pk).update(slicing_started_at=None)
    logger.info('Job #%s sliced and queued.', job.id)
    return True
