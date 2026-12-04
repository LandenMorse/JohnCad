"""Keeping jobs in line with what the printers really print, since teachers
also start prints on a printer's screen or in Bambuddy. Fed by the agent's
printer status (record_status) and Bambuddy's print archive (record_runs).
See docs/bambuddy.md, "Prints started outside JohnCad"."""
import logging
from datetime import timedelta, timezone as dt_timezone

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import dispatch
from .bambuddy_client import BUSY_STATES, RUN_STATUS_EVENTS, clean_print_run, job_id_from_names
from .models import Job, Printer, PrintRun

logger = logging.getLogger(__name__)

# Bambuddy's times come from the printer Pi's clock, not this one.
CLOCK_SKEW = timedelta(minutes=2)
# Printer states that end a print, and the job event each one means.
END_STATES = {'FINISH': 'completed', 'FAILED': 'failed'}
PLATE_USED = (
    'A print was started on the printer before this job could start, so the plate is not '
    'clear any more. Clear it and press Plate cleared again.'
)


def _job_on(printer, job_id):
    """The JohnCad job `job_id` if it is one for `printer`, else None."""
    if job_id is None:
        return None
    return Job.objects.filter(pk=job_id, printer=printer).first()


def _start(job):
    """The printer is printing queued `job`: it is now working. Unless its
    staged queue item was released, that item is still waiting in Bambuddy
    (where it could be started again): hand it to the agent to cancel."""
    if job.status != Job.Status.QUEUED or not job.bambuddy_queue_id:
        return False
    fields = {'status': Job.Status.WORKING, 'working_at': timezone.now()}
    outside = not job.released_at
    if outside:
        fields.update(bambuddy_queue_id='', cancel_queue_id=job.bambuddy_queue_id)
    started = Job.objects.filter(
        pk=job.pk, status=Job.Status.QUEUED, bambuddy_queue_id=job.bambuddy_queue_id,
    ).update(**fields)
    if started:
        for name, value in fields.items():
            setattr(job, name, value)
        logger.info('Job #%s is printing%s.', job.id,
                    ' (started on the printer, not from its queue item)' if outside else '')
    return bool(started)


def _apply(job, event, detail=''):
    """Move `job` along for what the printer did with it: 'started',
    'completed' or 'failed'. A queued job is started first, so a print that
    began and ended unseen still lands in the right state."""
    if job.status == Job.Status.QUEUED:
        _start(job)
    if event != 'started' and job.status == Job.Status.WORKING:
        dispatch.apply_event(job, event, detail)


def _plate_used(printer, keep_job_id=None, started_before=None):
    """A print other than job `keep_job_id` started on `printer` (before
    `started_before`, if given): forget its "Plate cleared" and the releases
    waiting for the plate that were made before then."""
    cleared = Printer.objects.filter(pk=printer.pk, plate_cleared_at__isnull=False)
    waiting = Job.objects.filter(
        printer=printer, status=Job.Status.QUEUED,
        released_at__isnull=True, release_requested_at__isnull=False,
    )
    if keep_job_id is not None:
        waiting = waiting.exclude(pk=keep_job_id)
    if started_before is not None:
        cleared = cleared.filter(plate_cleared_at__lt=started_before - CLOCK_SKEW)
        waiting = waiting.filter(release_requested_at__lt=started_before - CLOCK_SKEW)
    cleared.update(plate_cleared_at=None)
    voided = waiting.update(release_requested_at=None, release_error=PLATE_USED)
    if voided:
        logger.warning('%s: another print started; %s release(s) need the plate cleared again.',
                       printer, voided)


def record_status(printer, previous, status):
    """`printer` reports `status` (clean_printer_status); `previous` is what
    it reported before (None if nothing)."""
    previous = previous if isinstance(previous, dict) else {}
    job_id = job_id_from_names(status['print_name'], status['print_file'])
    if status['connected'] and status['state'] in BUSY_STATES:
        job = _job_on(printer, job_id)
        if job is not None:
            _apply(job, 'started')
        _plate_used(printer, keep_job_id=job_id)
        return
    # A print just ended (busy last time, finished or failed now): the job
    # it was finishes too. Only on that change, so a job retried after a
    # failure isn't failed again by the printer still showing "Failed".
    was_busy = previous.get('connected') and previous.get('state') in BUSY_STATES
    event = END_STATES.get(status['state']) if status['connected'] else None
    if not (was_busy and event):
        return
    was_job = job_id_from_names(previous.get('print_name'), previous.get('print_file'))
    if was_job is None or job_id not in (None, was_job):
        return
    job = _job_on(printer, was_job)
    if job is not None and job.status == Job.Status.WORKING:
        dispatch.apply_event(job, event, f'The printer reported the print as {status["state"]}.')


def _parse_time(value):
    try:
        moment = parse_datetime(value) if value else None
    except ValueError:
        return None
    if moment is not None and timezone.is_naive(moment):
        moment = timezone.make_aware(moment, dt_timezone.utc)     # Bambuddy stores UTC
    return moment


def _current_attempt(job, started):
    """Whether a print that began at `started` can be the job's current
    attempt rather than one from before a Retry."""
    if job.dispatched_at is None:
        return False
    return started is None or started >= job.dispatched_at - CLOCK_SKEW


def record_run(printer, run):
    """Keep one print archive `run` (clean_print_run) of `printer`, and act
    on it if it is new or its status changed. Returns the PrintRun."""
    started = _parse_time(run['started_at'])
    job_id = job_id_from_names(run['name'], run['file'])
    job = _job_on(printer, job_id)
    values = {'name': run['name'] or run['file'], 'status': run['status'],
              'started_at': started, 'job': job}
    obj, created = PrintRun.objects.get_or_create(
        printer=printer, bambuddy_archive_id=run['id'], defaults=values,
    )
    changed = created or obj.status != run['status']
    if not created:
        for name, value in values.items():
            setattr(obj, name, value)
        obj.save()
    if not changed:
        return obj
    if started is not None:
        _plate_used(printer, keep_job_id=job_id, started_before=started)
    event = RUN_STATUS_EVENTS.get(run['status'])
    if job is not None and event and _current_attempt(job, started):
        _apply(job, event, f'Bambuddy recorded the print as "{run["status"]}".')
    return obj


def record_runs(agent, runs):
    """Print archives from `agent` (oldest first). Returns how many were kept."""
    printers = {}
    for printer in agent.printers_in_scope():
        printers.setdefault(printer.bambuddy_printer_id, []).append(printer)
    kept = 0
    for raw in runs:
        run = clean_print_run(raw)
        if run['id'] is None:
            continue
        for printer in printers.get(run['printer_id'], []):
            record_run(printer, run)
            kept += 1
    PrintRun.objects.filter(updated_at__lt=timezone.now() - PrintRun.KEEP_FOR).delete()
    return kept


def agent_cancel_jobs(agent):
    """Jobs whose leftover Bambuddy queue item `agent` should cancel."""
    return agent.jobs_in_scope().exclude(cancel_queue_id='').order_by('id')


def queue_item_cancelled(job, queue_id):
    """The agent cancelled `job`'s leftover queue item. Returns False if
    that wasn't one waiting to be cancelled."""
    return bool(Job.objects.filter(pk=job.pk, cancel_queue_id=queue_id).exclude(
        cancel_queue_id='').update(cancel_queue_id=''))
