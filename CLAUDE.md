# JohnCad

Django site for a school 3D-printing pipeline: Students upload `.stl` files
and request prints, teachers approve them, OrcaSlicer slices them to
`.gcode.3mf`, and a **print agent** hands them to Bambu printers through a
self-hosted **Bambuddy**. Django never talks to printers or to Bambuddy.

It is live and holds real student data, so treat every change as a
production change.

**Production is two Raspberry Pis** (diagram in `README.md`):

- **site Pi** (Pi 5, at home): gunicorn and `slice_worker` (OrcaSlicer
  Flatpak) on the host, Postgres 16 in Docker, Caddy for HTTPS,
  `BAMBUDDY_VIA_AGENT=True`. Installed by `scripts/setup-site.sh`.
- **printer Pi** (Pi 3, at the school): Bambuddy in Docker and the
  `johncad-agent` service (`agent/`). It only makes outbound HTTPS calls to
  the site. There is no tunnel or VPN.

Where things are written down: `README.md` (install, config, features),
`docs/operations.md` (runbook), `CONTRIBUTING.md` (dev setup, conventions,
migration rules), `agent/README.md` (printer Pi), `docs/bambuddy.md`
(Bambuddy API facts).

## Production standards

**Before finishing a change**, run what CI runs:

```bash
ruff check .
python manage.py test                                # DATABASE_ENGINE=sqlite is fine locally
python manage.py makemigrations --check --dry-run
shellcheck -x scripts/*.sh                           # only if a script changed
```

`jobs/test_agent.py` is skipped on Windows (`fcntl`), so agent changes made
there are first tested by CI: say so in the pull request.

**Shipping**

- `master` is what production runs: `scripts/update.sh` pulls it. Changes
  reach it through a pull request, one concern each, with every CI job green.
- CI (`.github/workflows/ci.yml`): ruff and shellcheck; Postgres 16 tests with
  deprecation warnings as errors; `check --deploy`; `pip-audit`; and an
  install drill (`setup-site.sh` twice, an agent connecting with `--check`,
  `restore-drill.sh`). Fix the cause of a failure; never skip or silence it
  without a comment saying why.
- Update the site Pi first, then the printer Pi. The site must keep working
  with an agent one release older (new poll keys are ignored by old agents).
- Say in the pull request what was **not** run on the real Pis or against a
  live Bambuddy, and add it to "Not yet confirmed in production" below.

**Database**

- A migration must leave the previous release working, because a rollback is a
  code checkout, never a schema rollback. New columns are nullable or have a
  default (`db_default` if the old code inserts rows). Details:
  `CONTRIBUTING.md`, "Database migrations".
- Never edit or squash a migration that is on `master`.
- Migration 0010 is the one deliberate exception (it dropped the old printer
  model and filament tables at once): code from before it needs a restored
  backup.

**Security and privacy**

- `DEBUG` defaults to `False`, and without it the site refuses to start
  without a real `SECRET_KEY`. New settings are read from the environment in
  `cms/settings.py` with a safe default, and added to `.env.example` and the
  README table. Never commit a secret.
- Uploads live in `MEDIA_ROOT` (`private_media/`) and are only served through
  authenticated views, never a public URL.
- Scope every job, file and picture a teacher sees with `jobs_visible_to()` /
  `classes_visible_to()`, and guard teacher views with `staff_required`.
  `/admin/` is superuser-only.
- Printer access codes are only sent to an authenticated agent, never
  rendered, and blanked when the ticket closes. Agent keys are stored hashed.
- Run OrcaSlicer without `shell=True`.
- gunicorn listens on `127.0.0.1` only; Caddy is the only way in, and it
  returns 404 for `/api/`.

**Physical safety**: a print must never start on a plate that isn't clear.
Jobs are staged in Bambuddy and start only after staff press **Plate
cleared**; one press starts one job. Keep the release guard (below) intact.

**Code and docs**

- `accounts` imports from no other app. `jobs` imports from `attachments`,
  never the reverse, except that `attachments`' home view reads `Job` for "My
  Jobs".
- Teacher-facing text is plain English: what happened and what to do next.
- The Pi is small: prefer the standard library and Django to a new package.
- Docs change in the same pull request as the behaviour they describe.

## Architecture

Python 3.13, Django 6.1, native `auth.User` ("Students" in product language;
teachers are `is_staff`). Shared layout: `templates/base.html`.

| Part | What it holds |
|---|---|
| `accounts/` | Login, code-gated signup, classes (`Classroom`, `SignupCode`), `permissions.py` |
| `attachments/` | `Attachment`: a Student's uploaded `.stl` |
| `jobs/` | The print pipeline: jobs, printers, templates, slicing, agent API |
| `agent/` | The print agent. No Django; imports `jobs/bambuddy_client.py` from its repo checkout |
| `cms/` | Settings, root URLs, `/healthz/`, test runner (plain static storage, temporary `MEDIA_ROOT`) |
| `scripts/`, `deploy/` | Install, update, backup and restore; systemd units and the Caddy example |

The site is not run in Docker because slicing needs the host's OrcaSlicer
Flatpak; there is no Dockerfile. `docker-compose.yml` holds `db` (site Pi) and
`bambuddy` (printer Pi).

### Job status

| Status | Set by | Meaning |
|---|---|---|
| `pending` | Student (Export) | Waiting for a teacher |
| `approved` | Teacher | Waiting to slice, slicing, or failed (`slicing_error`) |
| `queued` | Slice worker | Sliced; sent to Bambuddy, then staged until the plate is cleared |
| `working` | Print agent | Printing |
| `finished` | Print agent | Done |
| `failed` | Print agent | Failed or stopped; a teacher's Retry re-queues it |
| `rejected` | Teacher | Declined; terminal |

`Job.slicing_state` and `Job.dispatch_state` split `approved` and `queued`
into the steps the pages show.

### Accounts and classes

- A teacher creates a `Classroom` ("Class" in the UI) at `/classes/` and
  generates a `SignupCode` (8 characters, multi-use, 24 hours, revocable).
  `/signup/` needs a valid code; the account outlives it. Students join more
  classes with a code on `/classes/`.
- A class can have several teachers; the last one can't be removed.
  Superusers manage all classes.
- `Job.classroom` is picked on Export (automatic with one class, `None` with
  none). Teachers see jobs from classes they teach plus their own; superusers
  see everything, including classless jobs.

### Review and approval (`/review/`)

- Job cards grouped by status, newest first in each group. State changes live
  in `jobs/services.py`. Teachers can delete a job unless it is queued or
  printing.
- One dropdown posts `target=<printer id>:<template id>` (`JobApprovalForm`).
  `approve_job()` refuses a template the printer doesn't offer. **There is no
  fallback**: no printer or no template means no approval. The admin bulk
  action passes no template: the job's own for that printer, else the
  printer's default, is used.
- **Print choices** (`Job.PRINT_CHOICES`): Supports, Brim, Auto-orient.
- **Model check** (`jobs/model_check.py`, no Django): when it has nothing to
  slice, the slice worker checks pending jobs' models and ticks the choices
  they seem to need. It only ticks, never unticks, and only while pending.

### Slicer templates and slicing

- `SlicerTemplate` is an OrcaSlicer or Bambu Studio project (`.3mf`) uploaded
  on `/printers/`. It holds every machine, process and filament setting; no
  setting or path in `.env` does. `jobs/threemf.py` validates it (max 50 MB)
  and `save()` stores it without its models (`strip_models`). The file is
  never replaced: upload a new template instead.
- `Printer.templates` / `default_template` say what teachers may choose. Change
  them only through `set_templates()` / `offer_template()`.
  `Printer.objects.approvable()` = in use and has a template.
- `slice_worker` (service `johncad-slicer`) claims approved jobs and calls
  `slice_to_3mf(job)` (`jobs/slicing.py`). Errors go in `Job.slicing_error`,
  shown on `/review/` with Retry.
- The command is `<ORCA_SLICER_CMD> --allow-newer-file --arrange 1 [--orient 1]
  --slice 0 --export-3mf <scratch>/output.gcode.3mf [--datadir D]
  <scratch>/job.3mf`. Things that will bite you:
  - Orca refuses a project with an empty plate (-6), so
    `threemf.build_job_project` first writes `job.3mf`: the template's
    settings with the `.stl` on the plate. Supports and Brim override settings
    there (`slicing.project_overrides`).
  - `--allow-newer-file` needs OrcaSlicer 2.1+ (older: -2). Without it Orca
    rejects projects saved by Bambu Studio or a newer Orca (-24).
  - Models are sliced as exported. Only on "empty first layer" is it retried
    once with `--orient 1`; Auto-orient passes that from the start.
  - Scratch files go in `MEDIA_ROOT/slicing_tmp`, not `/tmp`: the Flatpak has
    a private `/tmp` and is granted `MEDIA_ROOT` only.
- `Job.print_seconds` / `filament_grams` are read from the sliced file.

### Print agent (`/agent-api/v1/`)

- `agent/johncad_agent.py` polls the site every 15 s, claims sliced jobs,
  downloads them (HTTP Range, SHA-256), uploads and enqueues them in Bambuddy
  as staged items, and reports back. Endpoints: `jobs/agent_api.py`; state
  changes: `jobs/dispatch.py` (`agent_*`). The API is a 404 unless
  `BAMBUDDY_VIA_AGENT=True`.
- Reports are saved to disk until delivered, so a job is never sent twice. A
  lock allows one agent per state folder. Claims lapse after
  `AGENT_CLAIM_TIMEOUT`.
- `PrinterAgent` (`/admin/` or `manage.py create_agent_key`): key `jca_...`
  stored as SHA-256, revocable, optional printer scope.
- **Every Bambuddy API detail lives in `jobs/bambuddy_client.py`**, which must
  stay free of Django imports. Uploads are named
  `johncad-job-<id>.gcode.3mf`; that name is how a print is matched to a job.

### Printers and queue

- `/printers/` (staff): a card per printer with live status, the template
  library, and the add-printer form. `/printers/<id>/` renames a printer,
  takes it out of use and picks its templates.
- **Adding a printer** files an `AddPrinterTicket`
  (`jobs/printer_tickets.py`; `pending -> adding -> succeeded/failed`, or
  `cancelled`) that the agent carries out. Bambuddy never lets an API key add
  or delete printers, so the agent logs in as a Bambuddy user
  (`BAMBUDDY_ADMIN_USERNAME`/`PASSWORD`); without one, tickets wait and jobs
  keep flowing.
- **Live status**: the agent posts a summary each round, kept in
  `Printer.live_status`. Always read it through `Printer.live`, which is
  `None` once out of date. `/queue/` (any logged-in user) shows time left from
  it and the slicer's estimates (`services.estimate_queue`).
- **Plate cleared** (`/queue/` and `/printers/`) sets
  `Job.release_requested_at` for the agent. With nothing staged it sets
  `Printer.plate_cleared_at`, and the next job to arrive starts at once.
- **Release guard**: the agent is only offered a release while
  `Printer.release_hold` is empty (fresh status, connected, idle). Any other
  print that starts voids the cleared plate and waiting releases.
- **Prints started outside JohnCad** (printer screen, Bambuddy's UI):
  `jobs/printer_activity.py` matches the printer's status and Bambuddy's print
  archive (`PrintRun`, kept 90 days) to jobs. A job printed without its staged
  item still moves on, and the item is cancelled through
  `Job.cancel_queue_id`. Events apply only on a change, so a Retry isn't
  undone.
- **Camera pictures**: one `PrinterSnapshot` per printer, replaced by each new
  one, in its own table and left out of backups. Taken every
  `AGENT_SNAPSHOT_INTERVAL` seconds while printing, or when staff ask.
- `static/js/live.js` refreshes `data-live` elements every 15 s (3 s while
  something `.is-pending` is shown); `data-busy` forms get a spinner.

### Direct mode (not used in production)

`BAMBUDDY_VIA_AGENT=False`: the site talks to a Bambuddy on the same host
through `dispatch_worker`, `jobs/bambuddy.py` and the webhook at
`/api/bambuddy/webhook/`. `setup-site.sh` does not install it. `dispatch.py` is
shared with the agent path. See `docs/bambuddy.md`.

## Not yet confirmed in production

Built from Bambuddy's or OrcaSlicer's source or docs and covered by tests with
fakes. Remove an item once it has been seen working on the real Pis.

- **Adding a printer** end to end (the agent's Bambuddy login itself works).
- **Live status fields and camera pictures** from Bambuddy.
- **Outside prints**: start a short print on a printer's screen; check its
  `subtask_name`/`gcode_file`, that `GET /archives/` lists it (and its time
  format), and that `POST /queue/<id>/cancel` works with the agent's API key.
- **Supports, Brim and ticked Auto-orient** in a real slice, and the model
  check's thresholds on real student models.
- **Bed levelling and first-layer inspection**: that Bambuddy passes the
  queue item's options to the printer.
- **Plate picture**: Orca's CLI may not write one on a headless Pi (the page
  then shows a plain fill).
- **`setup-site.sh` on a real Raspberry Pi from scratch**: the production Pis
  predate it. CI covers Ubuntu x86 without the Flatpak, Caddy or printer Pi.

## Still open

- Pin the Bambuddy image on the printer Pi (`BAMBUDDY_VERSION`, now `latest`).
- No installer for the printer Pi; Caddy on the site Pi is set up by hand.
- Templates uploaded before stripping (PR #22) keep whatever was on their
  plate; upload them again.
- Teachers can't delete a printer (admin only, blocked while it has jobs),
  rename a template, or see which jobs used one.
- No automatic printer choice ("any X1C").
- No password reset.
- Status is polled every 15 s; Bambuddy's WebSocket is not used.
- Remove direct mode if it stays unused.
- No LICENSE file.
