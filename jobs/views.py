import os
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.permissions import classes_visible_to, staff_required
from attachments.models import Attachment

from .bambuddy import BambuddyError, BambuddyNotConfigured
from . import printer_tickets
from .dispatch import move_job, move_targets, next_staged_jobs, plate_cleared, retry_dispatch
from .forms import AddPrinterTicketForm, JobApprovalForm, PrinterForm, SlicerTemplateForm
from .models import (
    AddPrinterTicket, Job, Printer, PrinterAgent, PrinterSnapshot, PrintRun, SlicerTemplate,
)
from .services import (
    approve_job, delete_job, delete_template, estimate_queue, jobs_visible_to, outside_prints,
    reject_job,
)
from .threemf import read_plate_picture


@login_required
def attachment_export(request, pk):
    attachment = get_object_or_404(Attachment, pk=pk, user=request.user)
    if request.method == 'POST':
        classes = list(request.user.classes.all())
        if len(classes) == 1:
            classroom = classes[0]
        elif not classes:
            classroom = None
        else:
            chosen = request.POST.get('classroom', '')
            classroom = next((c for c in classes if str(c.pk) == chosen), None)
            if classroom is None:
                messages.error(request, f'Choose which class to submit "{attachment.name}" to.')
                return redirect('attachment-list')
        Job.objects.create(user=request.user, attachment=attachment, classroom=classroom)
        where = f' to {classroom.name}' if classroom else ''
        messages.success(request, f'Export requested for "{attachment.name}"{where}.')
    return redirect('attachment-list')


@login_required
def queue(request):
    jobs = Job.objects.filter(
        status__in=[Job.Status.QUEUED, Job.Status.WORKING],
    ).select_related('user', 'attachment', 'printer').order_by('approved_at')
    agents = []
    if request.user.is_staff and settings.BAMBUDDY_VIA_AGENT:
        agents = list(PrinterAgent.objects.filter(is_active=True))
    outside = outside_prints(Printer.objects.filter(is_active=True))
    return render(request, 'jobs/queue.html', {
        'jobs': estimate_queue(jobs, outside),
        'outside': outside,
        'next_staged': next_staged_jobs() if request.user.is_staff else [],
        'via_agent': settings.BAMBUDDY_VIA_AGENT,
        'agents': agents,
    })


@staff_required
@require_POST
def queue_release_next(request):
    """Staff confirm one printer's plate is clear: Bambuddy starts that
    printer's next staged job, or the next one to reach it if none is waiting.
    Posted from /queue/ and from the printer cards on /printers/ (next=printers)."""
    back = 'printers' if request.POST.get('next') == 'printers' else 'queue'
    chosen = request.POST.get('printer', '')
    printer = None
    if chosen:
        printer = Printer.objects.filter(pk=chosen).first() if chosen.isdigit() else None
        if printer is None:
            messages.error(request, 'That printer no longer exists.')
            return redirect(back)
        live = printer.live
        if live and live['busy']:
            what = f': {live["print_name"] or live["print_file"]}' if live['outside'] else ''
            messages.error(
                request,
                f'{printer.name} is printing{what}. '
                'Press Plate cleared once it has finished and the plate is clear.',
            )
            return redirect(back)
    try:
        job = plate_cleared(printer)
    except (BambuddyError, BambuddyNotConfigured) as exc:
        messages.error(request, f'Could not release the next job: {exc}')
        return redirect(back)
    if job is None:
        if printer is not None and settings.BAMBUDDY_STAGED:
            messages.success(
                request,
                f'{printer.name} is ready: the next job sent to it will start straight away.',
            )
        else:
            messages.error(request, 'No job is waiting for the plate to be cleared.')
    else:
        where = f' on {job.printer.name}' if job.printer_id else ''
        if settings.BAMBUDDY_VIA_AGENT:
            messages.success(
                request,
                f'Release of "{job.attachment.name}"{where} requested; the print '
                'agent will start it on its next check-in.',
            )
        else:
            messages.success(request, f'Released "{job.attachment.name}"{where}.')
    return redirect(back)


@staff_required
def review(request):
    classes = list(classes_visible_to(request.user))
    selected = request.GET.get('classroom', '')
    jobs = jobs_visible_to(request.user).select_related(
        'user', 'attachment', 'classroom', 'printer', 'template',
    ).order_by('-created_at')
    if selected == 'none' and request.user.is_superuser:
        jobs = jobs.filter(classroom__isnull=True)
    elif selected.isdigit() and any(c.pk == int(selected) for c in classes):
        jobs = jobs.filter(classroom_id=int(selected))
    else:
        selected = ''
    jobs = list(jobs)
    for job in jobs:
        job.move_targets = list(move_targets(job)) if job.status == Job.Status.QUEUED else []
    return render(request, 'jobs/review.html', {
        'jobs': jobs,
        'job_groups': _group_by_status(jobs),
        'classes': classes,
        'printers': JobApprovalForm.approval_choices(),
        'selected_classroom': selected,
        'auto_refresh': any(
            job.slicing_state in ('waiting', 'slicing')
            or job.dispatch_state in ('waiting', 'dispatching')
            for job in jobs
        ),
        'pending_count': sum(job.status == Job.Status.PENDING for job in jobs),
    })


REVIEW_STATUS_ORDER = [
    Job.Status.PENDING, Job.Status.APPROVED, Job.Status.QUEUED, Job.Status.WORKING,
    Job.Status.FAILED, Job.Status.FINISHED, Job.Status.REJECTED,
]


def _group_by_status(jobs):
    """[(status label, jobs)] for the statuses that have jobs, needs-attention
    first; each group keeps the newest-first order of `jobs`."""
    return [
        (status.label, [job for job in jobs if job.status == status])
        for status in REVIEW_STATUS_ORDER
        if any(job.status == status for job in jobs)
    ]


def _back_to_review(request):
    """Redirect to /review/, keeping the class filter the action was taken under."""
    url = reverse('job-review')
    classroom = request.POST.get('classroom', '')
    if classroom:
        url += '?' + urlencode({'classroom': classroom})
    return redirect(url)


@staff_required
@require_POST
def review_approve(request, pk):
    job = get_object_or_404(jobs_visible_to(request.user), pk=pk)
    form = JobApprovalForm(request.POST)
    if not form.is_valid():
        messages.error(request, f'Job #{job.id}: {form.errors["target"][0]}')
        return _back_to_review(request)
    printer, template = form.cleaned_data['printer'], form.cleaned_data['template']
    if approve_job(job, printer, template, **form.print_choices()):
        messages.success(
            request,
            f'Job #{job.id} approved for {printer.name} with "{template.name}". It is '
            'being sliced and will join the print queue when ready.',
        )
    else:
        messages.error(request, f'Job #{job.id} can no longer be approved or retried.')
    return _back_to_review(request)


@staff_required
@require_POST
def review_reject(request, pk):
    job = get_object_or_404(jobs_visible_to(request.user), pk=pk)
    if reject_job(job):
        messages.success(request, f'Job #{job.id} rejected.')
    else:
        messages.error(request, f'Job #{job.id} is no longer pending.')
    return _back_to_review(request)


@staff_required
@require_POST
def review_delete(request, pk):
    job = get_object_or_404(jobs_visible_to(request.user), pk=pk)
    if delete_job(job):
        messages.success(request, f'Job #{pk} deleted.')
    else:
        messages.error(request, f'Job #{pk} is queued or printing and cannot be deleted.')
    return _back_to_review(request)


@staff_required
@require_POST
def review_retry_dispatch(request, pk):
    job = get_object_or_404(jobs_visible_to(request.user), pk=pk)
    if retry_dispatch(job):
        messages.success(request, f'Job #{job.id} will be sent to the printer again.')
    else:
        messages.error(request, f'Job #{job.id} can no longer be retried.')
    return _back_to_review(request)


@staff_required
@require_POST
def review_move(request, pk):
    """Move a queued job that hasn't started to another printer that offers
    its template (dispatch.move_job)."""
    job = get_object_or_404(jobs_visible_to(request.user), pk=pk)
    chosen = request.POST.get('printer', '')
    printer = Printer.objects.filter(pk=chosen).first() if chosen.isdigit() else None
    if printer is not None and move_job(job, printer):
        messages.success(
            request,
            f'Job #{job.id} moved to {printer.name}; it will be sent there shortly.',
        )
    else:
        messages.error(
            request,
            f'Job #{job.id} can no longer be moved to that printer: it may be starting '
            'or being sent to its printer. Try again in a minute.',
        )
    return _back_to_review(request)


@staff_required
def job_picture(request, pk):
    """The slicer's picture of the job's plate (from its sliced file)."""
    job = get_object_or_404(jobs_visible_to(request.user).exclude(sliced_file=''), pk=pk)
    try:
        with job.sliced_file.open('rb') as f:
            picture = read_plate_picture(f)
    except (OSError, ValueError):
        picture = None
    if picture is None:
        raise Http404('The sliced file has no picture of the plate.')
    response = HttpResponse(picture, content_type='image/png')
    response['Cache-Control'] = 'private, max-age=86400'
    return response


@staff_required
def printer_snapshot(request, pk):
    """The latest camera frame of a printing printer (sent by the agent)."""
    snapshot = get_object_or_404(PrinterSnapshot, printer_id=pk)
    response = HttpResponse(bytes(snapshot.image), content_type='image/jpeg')
    # Each frame has its own URL (?t=), so a cached one is never stale.
    response['Cache-Control'] = 'private, max-age=600'
    return response


@staff_required
@require_POST
def printer_plate_undo(request, pk):
    """Take back a "Plate cleared" that is still waiting for a job to arrive.
    A job already on its way to the printer can't be called back from here."""
    printer = get_object_or_404(Printer, pk=pk)
    if Printer.objects.filter(pk=pk, plate_cleared_at__isnull=False).update(plate_cleared_at=None):
        messages.success(request, f'{printer.name} will wait for its plate to be cleared again.')
    else:
        messages.error(request, f'{printer.name} was not waiting for a job; nothing to undo.')
    return redirect('printers')


@staff_required
@require_POST
def printer_snapshot_request(request, pk):
    """Ask the print agent for a camera picture now, e.g. to check the plate."""
    printer = get_object_or_404(Printer, pk=pk)
    if not settings.BAMBUDDY_VIA_AGENT:
        messages.error(request, 'Camera pictures come from the print agent, which is switched off.')
    elif not printer.snapshot_pending:
        Printer.objects.filter(pk=pk).update(snapshot_requested_at=timezone.now())
    return redirect('printers')


TICKET_HISTORY = 25
# Each printer card lists its last few prints (PrintRun), JohnCad or not.
RECENT_RUNS = 3
RECENT_RUNS_FOR = timedelta(days=7)


@staff_required
def printers(request):
    """The printers as a grid, the slicer template library, and the "add a
    printer" form with how earlier requests went. Adding one files an
    AddPrinterTicket, which the print agent carries out."""
    if request.method == 'POST':
        form = AddPrinterTicketForm(request.POST)
        if form.is_valid():
            ticket = form.save(commit=False)
            ticket.requested_by = request.user
            ticket.save()
            messages.success(
                request,
                f'Request to add "{ticket.name}" sent. The print agent will add it on its '
                'next check-in; this page shows when it is done.',
            )
            return redirect('printers')
    else:
        form = AddPrinterTicketForm()

    printer_tickets.reset_stale_claims()
    tickets = list(
        AddPrinterTicket.objects.select_related('requested_by', 'printer')[:TICKET_HISTORY]
    )
    queued = Q(jobs__status=Job.Status.QUEUED)
    printer_list = list(
        Printer.objects.select_related('default_template').prefetch_related('templates')
        .annotate(waiting=Count('jobs', filter=queued),
                  waiting_seconds=Sum('jobs__print_seconds', filter=queued))
    )
    printing = {
        job.printer_id: job for job in jobs_visible_to(request.user)
        .filter(status=Job.Status.WORKING).select_related('attachment', 'user')
    }
    snapshots = dict(PrinterSnapshot.objects.filter(
        taken_at__gte=timezone.now() - PrinterSnapshot.SHOW_FOR,
    ).values_list('printer_id', 'taken_at'))
    staged = {job.printer_id: job for job in next_staged_jobs()}
    recent = {}
    for run in PrintRun.objects.filter(
        started_at__gte=timezone.now() - RECENT_RUNS_FOR,
    ).select_related('job__attachment', 'job__user'):
        recent.setdefault(run.printer_id, [])
        if len(recent[run.printer_id]) < RECENT_RUNS:
            recent[run.printer_id].append(run)
    # Name and student only for jobs this teacher may see, like the rest of the page.
    shown_runs = [run for runs in recent.values() for run in runs if run.job_id]
    visible = set(jobs_visible_to(request.user).filter(
        pk__in=[run.job_id for run in shown_runs]).values_list('pk', flat=True))
    for run in shown_runs:
        run.visible_job = run.job if run.job_id in visible else None
    for printer in printer_list:
        job = printing.get(printer.pk)
        printer.current_job = job if job and not Printer.busy_with_other(printer.live, job) else None
        printer.snapshot_at = snapshots.get(printer.pk)
        printer.next_staged = staged.get(printer.pk)
        printer.recent_runs = recent.get(printer.pk, [])
    return render(request, 'jobs/printers.html', {
        'form': form,
        'tickets': tickets,
        'printers': printer_list,
        'alerts': [(printer, problem) for printer in printer_list if printer.is_active
                   and printer.live for problem in printer.live['problems']],
        'templates': SlicerTemplate.objects.select_related('uploaded_by').prefetch_related('printers'),
        'via_agent': settings.BAMBUDDY_VIA_AGENT,
        'agents': list(PrinterAgent.objects.filter(is_active=True)),
    })


@staff_required
@require_POST
def printer_ticket_cancel(request, pk):
    ticket = get_object_or_404(AddPrinterTicket, pk=pk)
    if printer_tickets.cancel(ticket):
        messages.success(request, f'Request to add "{ticket.name}" cancelled.')
    else:
        messages.error(
            request,
            f'The request to add "{ticket.name}" has already been picked up or finished.',
        )
    return redirect('printers')


@staff_required
def printer_detail(request, pk):
    """Manage one printer: rename it, take it out of use, and choose which
    slicer templates teachers can pick for it."""
    printer = get_object_or_404(Printer, pk=pk)
    form = PrinterForm(request.POST or None, instance=printer)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'{printer.name} saved.')
        return redirect('printers')
    return render(request, 'jobs/printer_detail.html', {
        # Re-read so a rejected rename doesn't show as the page heading.
        'printer': Printer.objects.get(pk=pk),
        'form': form,
        'has_templates': SlicerTemplate.objects.exists(),
    })


@staff_required
def template_upload(request):
    """Add a .3mf to the template library. `?printer=<id>` ticks that printer."""
    if request.method == 'POST':
        form = SlicerTemplateForm(request.POST, request.FILES, uploaded_by=request.user)
        if form.is_valid():
            template = form.save()
            messages.success(request, f'Template "{template.name}" uploaded.')
            return redirect('printers')
    else:
        form = SlicerTemplateForm(initial={'printers': request.GET.getlist('printer')})
    return render(request, 'jobs/template_upload.html', {'form': form})


@staff_required
def template_download(request, pk):
    template = get_object_or_404(SlicerTemplate, pk=pk)
    return FileResponse(
        template.file.open('rb'),
        as_attachment=True,
        filename=os.path.basename(template.file.name),
    )


@staff_required
@require_POST
def template_delete(request, pk):
    template = get_object_or_404(SlicerTemplate, pk=pk)
    if delete_template(template):
        messages.success(request, f'Template "{template.name}" deleted.')
    else:
        messages.error(
            request,
            f'Template "{template.name}" is in use by a job waiting to be sliced. '
            'Try again once it has been sliced.',
        )
    return redirect('printers')
