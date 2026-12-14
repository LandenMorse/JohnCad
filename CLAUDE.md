# JohnCad

Django CMS for a 3D-printing pipeline: Students upload `.stl` files,
request prints, teachers approve them, OrcaSlicer slices them to
`.gcode.3mf`, and a **print agent** hands them to Bambu printers through a
self-hosted **Bambuddy**. Django never talks to printers or to Bambuddy.

**Production runs on two Raspberry Pis** (see `README.md` for the diagram):
- the **site Pi** (a Pi 5, at home): gunicorn + `slice_worker` (OrcaSlicer
  Flatpak) on the host, Postgres in Docker, Caddy for HTTPS,
  `BAMBUDDY_VIA_AGENT=True`. Installed by `scripts/setup-site.sh`.
- the **printer Pi** (a Pi 3, at the school): Bambuddy in Docker and the
  `johncad-agent` service (`agent/`). It only makes outbound HTTPS calls to
  the site, so the school network needs no inbound access. There is no tunnel
  or VPN (frp and Tailscale are not used).

`docs/bambuddy.md` has how JohnCad uses Bambuddy and its API details;
`docs/operations.md` is the runbook.

## Current state (implemented)

- Django 6.1 + Postgres, native `auth.User` (referred to as "Students" in
  product language, even though the underlying model is still
  `django.contrib.auth.User`).
- Three Django apps, split by feature (plus the standalone `agent/`): `accounts` (Student identity, classes,
  signup codes; depends on no other app),
  `attachments` (raw `.stl` upload), `jobs` (the print pipeline + Bambuddy
  dispatch and webhook). Dependency direction is one-way — `jobs` imports from `attachments`
  (the `Job.attachment` FK, and the `attachment_export` view), never the
  reverse, aside from `attachments`'s home view doing one read-only `Job`
  query for its "My Jobs" table. Shared page layout lives at project-level
  `templates/base.html`, not inside any single app.
- `Attachment` model (`attachments/models.py`): a Student's uploaded `.stl`
  file, `FileField`-backed, stored under `MEDIA_ROOT` (private — never
  mounted at a public URL, only reachable through authenticated views).
- **Slicer templates** replace printer models, filaments and every preset
  path/`.env` slicer setting (migration 0010 deleted `PrinterModel`, `Filament`
  and `PrinterFilament`). `SlicerTemplate` (`jobs/models.py`): `name` (unique),
  `file` (an OrcaSlicer project `.3mf` in `MEDIA_ROOT/slicer_templates/`, so
  the Flatpak grant and the backups already cover it), the preset names read
  from it at upload (`machine_preset`, `process_preset`, `filament_presets`;
  display only), `uploaded_by`, `uploaded_at`. `jobs/threemf.py` (no model
  imports) validates the upload: a zip with `Metadata/project_settings.config`
  (JSON object), at most 50 MB; it is the model field's validator, so forms
  and the admin share it. On upload `SlicerTemplate.save()` stores
  `threemf.strip_models()` of the file: models, thumbnails and plate previews
  dropped, settings files and the "saved by" metadata kept, so a project saved
  with something on its plate is safe (`scripts/strip_3mf.py` runs the same
  code on local files). The file is never replaced after upload (read-only
  in the admin): upload a new template instead.
- `Printer` model (`jobs/models.py`): name, Bambuddy printer id,
  `serial_number`, `is_active`, `templates` (M2M to `SlicerTemplate`: the ones
  teachers may choose for it) and `default_template` (FK, `SET_NULL`). The
  library is shared, so one upload serves every printer of a kind. Change the
  two together through `Printer.set_templates()` / `offer_template()`, which
  keep the default one of the offered templates.
  `Printer.objects.approvable()` = in use and has a template; only those can
  be chosen for a job.
- **Approving** (`/review/`): one dropdown lists each approvable printer's
  templates and posts `target=<printer id>:<template id>`
  (`JobApprovalForm`); `services.approve_job(job, printer, template)` sets
  `Job.printer` (`PROTECT`) and `Job.template` (`SET_NULL`) and refuses a
  template the printer does not offer. Called without a template (the admin
  bulk action) it keeps the job's template for that printer, else the
  printer's default. Checkboxes beside the dropdown, **Supports**, **Brim**
  and **Auto-orient**, set `Job.supports` / `brim` / `auto_orient`
  (`Job.PRINT_CHOICES`; kept on a Retry only if ticked again). A **model
  check** pre-ticks them: the slice worker, when it has nothing to slice,
  runs `services.check_next_model()` on pending jobs (`jobs/model_check.py`,
  no Django: bed contact, height, overhangs facing down within 30 degrees of
  flat) and stores `Job.model_check` (`suggest`, `notes`, or `error`), shown
  on the job card; it only ticks, never unticks, and only while pending.
  Thresholds are rules of thumb, not yet tuned on real student models. Sliced
  jobs show their plate picture (`job-picture`) on `/review/`. **There is no fallback**: no printer or no template
  means the job can't be approved, and a job that reaches the slicer without
  a template fails with a clear `slicing_error`. The printer also decides the
  Bambuddy printer the job is enqueued on and which "Plate cleared, release
  next" button (one per printer on `/queue/`) starts it. Jobs with no printer
  only exist from before printers did; the agent still handles those.
- **Moving a queued job** (`/review/`, `job-review-move`,
  `dispatch.move_targets()`/`move_job()`): a queued job that isn't starting
  or being sent can be moved to another in-use printer that offers the
  template it was sliced with (same sliced file). Not yet sent: only
  `Job.printer` changes. Already staged in Bambuddy (agent mode with
  `BAMBUDDY_STAGED` only): its queue item goes to `Job.cancel_queue_id` for
  the agent to cancel and the job is sent again, reusing `bambuddy_file_id`.
  Not yet run against a live Bambuddy.
- **Printers page** (`/printers/`, staff only; `jobs/views.py`,
  `jobs/forms.py`): a grid of printer cards (Ready / Not in use / Needs a
  template, serial, templates with the default marked), the template library
  table (presets, which printers use it, download, delete) and the add-printer
  form with its requests table. `/printers/<id>/` (`PrinterForm`) renames a
  printer, takes it out of use and ticks its templates and default.
  `/printers/templates/upload/` (`SlicerTemplateForm`; `?printer=<id>`
  pre-ticks one) uploads a template and offers it on the ticked printers.
  `services.delete_template()` refuses while an approved job is still waiting
  to be sliced with it, then deletes the row and the file.
- **Adding printers** (same page; state changes in
  `jobs/printer_tickets.py`): the form
  creates an `AddPrinterTicket` (name, IP, access code, serial;
  `pending -> adding -> succeeded/failed`, or `cancelled`). The agent gets
  open tickets in `poll/` (`printer_tickets`), claims one
  (`printer-tickets/<id>/claim/`), looks the serial up in Bambuddy (so a
  retry never adds twice), `POST`s the printer, waits for
  `GET /printers/<id>/status` `connected` (default 60s,
  `AGENT_PRINTER_CONNECT_TIMEOUT`; deletes the printer it just created if it
  never connects), and reports `done` (`bambuddy_printer_id`) or `failed`
  through its on-disk outbox. `complete()` creates the `Printer` (with no
  template yet), links it to
  the ticket and adds it to the agent's printer scope if the agent has one.
  The access code is only sent to an authenticated agent and is blanked when
  the ticket closes; it is never rendered. Stale claims are re-offered after
  `AGENT_CLAIM_TIMEOUT`.
  Agent side tested against a fake Bambuddy; **the Bambuddy printer endpoints
  are from the API reference and not yet run against a live Bambuddy.**
- `Job` model (`jobs/models.py`): one specific request to print a
  Student's `Attachment`. Status lifecycle: `pending -> approved -> queued ->
  working -> finished`, plus `rejected` (terminal, from `pending`) and
  `failed` (print failed in Bambuddy; teacher Retry re-queues it). See table
  below for who/what sets each status.
- Session-based login/logout (`accounts` app). **Code-gated signup** at
  `/signup/`: a teacher creates a `Classroom` ("Class" in the UI) at
  `/classes/` and generates a `SignupCode` (`accounts/models.py`; 8 chars,
  multi-use, expires 24h after creation, revocable). Signing up with a valid
  code creates a non-staff account (username, first/last name, email,
  password) and adds it to that class; accounts outlive the code. Logged-in
  students join more classes by entering a code on `/classes/`. A class can
  have several teachers (any teacher of it manages roster, codes and
  co-teachers; can't remove the last one); superusers manage all classes.
  Permission helpers (`staff_required`, `classes_visible_to`) live in
  `accounts/permissions.py`. Attachment list page
  (`attachments` app, `/`) lets a Student upload, download their own files,
  and click **Export** to create a `Job` (view lives in `jobs/views.py` since
  it creates a `Job`, even though its URL is `attachments/<id>/export/`); the
  same page also shows the Student's own job history/status.
- Each `Job` has a nullable `classroom` FK: on Export the Student picks one
  of their classes (auto-picked if they have exactly one; `None` if they have
  none). Teachers (`is_staff`) approve/reject jobs at `/review/`
  (`jobs/views.py`, logic in `jobs/services.py`; newest first), scoped by
  `jobs_visible_to()` to jobs submitted to classes they teach plus their own;
  superusers see everything, including classless jobs. `?classroom=<id>`
  (or `none`, superusers) filters the list. Staff attachment downloads are
  scoped the same way. Django `/admin/` is
  superuser-only (`cms/admin.py` `SuperuserAdminSite`).
- Admin (`jobs/admin.py`) has **Approve selected** / **Reject selected** bulk
  actions on `Job`, at `/admin/jobs/job/`. Approving only sets `approved_at`;
  slicing runs asynchronously in the `slice_worker` management command
  (`jobs/management/commands/slice_worker.py`, claim/slice logic in
  `jobs/services.py`; run as the `johncad-slicer` systemd service on the
  site Pi). On success the job auto-advances to `queued`; on failure it stays in
  `approved` with `Job.slicing_error` set (shown on `/review/`; Retry clears
  it). `AttachmentAdmin` lives in
  `attachments/admin.py`; the `User` re-registration lives in
  `accounts/admin.py`.
- **Slicing** (`jobs/slicing.py`): `slice_to_3mf(job)` shells out to
  the OrcaSlicer CLI (`subprocess.run`, no `shell=True`, `--export-3mf`) to
  convert the attachment's `.stl` into a `.gcode.3mf` in `job.sliced_file`
  (renamed from `gcode` in migration 0004). OrcaSlicer is a **Flatpak on the site Pi**
  (`ORCA_SLICER_CMD`, default `flatpak run com.orcaslicer.OrcaSlicer`) and
  runs on the host, which is why the site is not run in Docker. Config via settings/env:
  `ORCA_SLICER_DATADIR`, `ORCA_SLICER_TIMEOUT` (300s); the template is
  `job.template.file` (`template_path_for`), never a setting. The
  command is `<cmd> --allow-newer-file --arrange 1 --slice 0 --export-3mf
  <scratch>/output.gcode.3mf [--datadir D] <scratch>/job.3mf`. The model is
  sliced as the student exported it; only if Orca reports an "empty first
  layer" (it touches the bed at a point or edge) is it sliced again with
  `--orient 1` (Orca's auto-orient, which runs before arranging and puts it
  back on the bed). `job.3mf` is
  built first by `threemf.build_job_project`: the template's settings files
  with the stl on the plate as one object, laid out as OrcaSlicer saves a
  one-stl project (mesh in `3D/Objects/object_1.model`, component object 2,
  `model_settings.config` part and plate instance). Orca's CLI throws -6 "The
  supplied file couldn't be read because it's empty" for a 3mf with no
  objects, so the (stripped, empty-plate) template can't be passed with the
  stl as a second file. `slicing.project_overrides(job)` passes
  `build_job_project(..., overrides=)` the settings the choices replace:
  `threemf.SUPPORT_SETTINGS` (`enable_support`, `support_type: tree(auto)`)
  and `BRIM_SETTINGS` (`brim_type: outer_only`, `brim_width: 5`); with
  `Job.auto_orient` the first run already has `--orient 1` (and is not
  retried). Neither has been run on the site Pi yet. `read_stl` reads binary and ASCII stl, merging equal
  corners. The template supplies all settings (no
  `--load-settings`/`--load-filaments`).
  `--allow-newer-file` (OrcaSlicer 2.1+) skips Orca's version check, which
  rejects (-24) any project newer than itself and judges a Bambu Studio project
  by Bambu's `02.xx` version, so Bambu Studio and newer-Orca templates slice;
  an older Orca fails with -2 "Invalid option". Scratch output goes in
  `MEDIA_ROOT/slicing_tmp` (not `/tmp`) because the Flatpak sandbox has a
  private `/tmp`; the sandbox needs `flatpak override --filesystem=` for
  `MEDIA_ROOT` only (templates live there too). Raises `SlicerNotConfigured` if
  the job has no template, the template file is missing, or the command isn't found, `SlicingFailed` (with captured
  stderr) on non-zero exit/timeout/no `.3mf` output — both caught by the
  slice worker and stored in `slicing_error`. Slicing is in production use;
  the `job.3mf` step is not yet run on the site Pi.
- Public **`/queue/`** page (`jobs` app; any logged-in Student, not just
  admins) lists `queued`/`working` jobs — attachment name, username, status.
- Staff see a **Plate cleared, release next** button on `/queue/`. With a
  print agent it records `Job.release_requested_at` for the agent to carry out
  (see below); in direct mode it asks Bambuddy to start the oldest staged job's
  queue item (`dispatch.release_next` -> `POST /queue/<id>/start`). The same
  view backs a **Plate cleared** button on each `/printers/` card that isn't
  printing (`dispatch.plate_cleared`): with nothing staged for that printer it
  sets `Printer.plate_cleared_at`, and the next job dispatched to it is
  released at once (`dispatch.start_if_plate_cleared`, one job per clear;
  a status report that the printer is busy also clears it; the card's **Undo
  plate cleared**, `printer-plate-undo`, takes it back until a job uses it).
  Only with `BAMBUDDY_STAGED`.
- **Direct-mode dispatch** (optional, `BAMBUDDY_VIA_AGENT=False`, **not used
  in production**; `jobs/dispatch.py`, `dispatch_worker` command, the
  `johncad-dispatcher` unit that `setup-site.sh` does not install): claims sliced `queued` jobs with no
  `bambuddy_queue_id`, uploads the file as `johncad-job-<id>.gcode.3mf`,
  enqueues it staged ("Queue Only") on the job's printer
  (`Job.printer.bambuddy_printer_id`, else the `BAMBUDDY_PRINTER_ID` fallback), stores
  `bambuddy_file_id`/`bambuddy_queue_id`/`dispatched_at`. Errors go in
  `dispatch_error`, shown on `/review/` with a Retry button. The worker also
  polls each in-flight job's queue item (`GET /queue/<id>`) every 60s as a
  fallback for missed webhooks.
- **Print agent** (`BAMBUDDY_VIA_AGENT=True`, `agent/README.md`): the way jobs
  reach the printers in production (site Pi 5 at home, printer Pi 3 and
  printers at school behind a network that only allows outbound HTTPS).
  `agent/johncad_agent.py` (no
  Django; needs `requests`, imports `jobs/bambuddy_client.py` from a repo
  checkout; systemd `johncad-agent`, config `/etc/johncad-agent.env`) runs
  next to Bambuddy and polls `/agent-api/v1/` (`jobs/agent_api.py`, state
  changes in `jobs/dispatch.py` `agent_*`): claims sliced jobs (`Job.agent`,
  claim kept alive by each file request, lapses after `AGENT_CLAIM_TIMEOUT`),
  downloads with HTTP Range chunks + SHA-256, uploads/enqueues in Bambuddy,
  reports `dispatched`/`dispatch-failed`. Each enqueue sends
  `bed_levelling`/`layer_inspect` true (`BambuddyClient.print_options`,
  `AGENT_BED_LEVELLING`/`AGENT_FIRST_LAYER_INSPECTION`, default on; that
  Bambuddy passes them to the printer is unchecked). Reports are saved to disk until
  delivered, so a job is never sent twice, and a lock allows one agent per
  state dir. "Release next" only sets `Job.release_requested_at`; the agent
  starts it and reports `released` or `release-failed` (`Job.release_error`,
  shown on `/queue/`). Print status comes from the agent reading Bambuddy's
  queue (`event`), the printer's status and Bambuddy's print archive (see
  "Prints started outside JohnCad"), not the webhook. `PrinterAgent` model (`/admin/`, or
  `manage.py create_agent_key`): key `jca_...` stored as SHA-256, revocable,
  optional printer scope. The API 404s unless agent mode is on, and the
  `dispatch_worker` idles in agent mode. Under `/agent-api/`, not `/api/`, so
  Caddy doesn't block it. Tested against a fake Bambuddy over real HTTP, and in
  production use at the school. CI also checks that an agent can connect to a
  freshly installed site (`agent/johncad_agent.py --check`).
- **Live printer status** (agent mode only): each poll lists the agent's
  in-use printers (`printers`); the agent reads Bambuddy's
  `GET /printers/<id>/status`, reduces it with
  `bambuddy_client.summarize_printer_status()` (state, progress, minutes left,
  layers, filament yes/no, spools, first HMS error, plate waiting) and posts
  it to `printers/status/`; the site keeps it on `Printer.live_status` /
  `status_at` (`clean_printer_status()` again) and `Printer.live` ignores it
  once older than `agent_offline_after()`. `/printers/` cards show it, with a
  "Needs attention" list (offline, no filament, errors; a plate to clear is
  the card's Plate cleared button instead) and a
  picture of the plate (`job-picture`, `Metadata/plate_1.png` from the sliced
  file, scoped like downloads) coloured in from the bottom as it prints.
  `/queue/` shows time left and an estimated finish per job
  (`services.estimate_queue`: the printer's minutes left for the printing
  job, then the slicer's estimates, `Job.print_seconds`/`filament_grams` read
  by `threemf.read_estimate` when slicing, for the jobs behind it).
  `static/js/live.js` refreshes elements marked `data-live` every 15s (every
  3s while an `.is-pending` element, e.g. a picture or release waiting on the
  agent, shows a spinner; no full-page reload on `/printers/`), and gives
  forms marked `data-busy` a spinner and a disabled button once sent. The nav shows how many jobs wait
  for review (`jobs.context_processors`). **Camera snapshots**: while a
  printer prints, the agent takes a frame at most every
  `AGENT_SNAPSHOT_INTERVAL` seconds (default 60, 0 = off) with
  `BambuddyClient.camera_snapshot()` (a camera stream token from the API key,
  then `GET /printers/<id>/camera/snapshot?token=`) and posts the JPEG to
  `printers/<bambuddy id>/snapshot/`. The site keeps one `PrinterSnapshot` per
  printer (own table, so printer queries don't load it), replaced by each new
  frame, left out of backups; staff see it on the card (`printer-snapshot`) if
  under 3 minutes old. When a printer isn't printing its card shows that
  picture or a **Take a picture** button (to check the plate is clear):
  `printer-snapshot-request` sets `Printer.snapshot_requested_at`, the poll
  lists it in `snapshots` for 2 minutes (`PrinterSnapshot.REQUEST_FOR`), the
  agent sends a frame regardless of `AGENT_SNAPSHOT_INTERVAL`, and the upload
  clears the request. Camera endpoints are from Bambuddy's source, not yet run
  against a live Bambuddy. The Bambuddy status fields are from
  its source, not yet run against a live Bambuddy, and Orca's CLI may not
  write the plate picture on a headless Pi (the card then shows a plain fill).
- **Prints started outside JohnCad** (agent mode; teachers also print from
  the printer screen and Bambuddy's UI; details in `docs/bambuddy.md`):
  `jobs/printer_activity.py` matches the printer's status (`print_name`,
  `print_file`) and Bambuddy's print archive (`PrintRun`) against
  `johncad-job-<id>`; anything else is `live['outside']`. A job printed
  without its released queue item still moves on, and the item goes to
  `Job.cancel_queue_id` for the agent to cancel. Job events apply only on a
  change (busy -> FINISH/FAILED, or a new/changed archive started after
  `dispatched_at`), so a Retry isn't undone. **Release guard**: the agent
  only releases on a printer whose `release_hold` is '' (fresh status,
  connected, idle); any other print voids a Plate cleared or waiting
  release.
- **Bambuddy client** (`jobs/bambuddy_client.py`, no Django imports, shared
  with the agent; `jobs/bambuddy.py` wraps it with settings and parses the
  webhook): every Bambuddy API detail lives here as constants, checked against Bambuddy's source (commit `98ecaf5`,
  2026-10-22) and in use against a live Bambuddy through the agent. Base `/api/v1`, key in
  `X-API-Key`; upload `POST /library/files/` (multipart `file`, returns
  `id`); enqueue `POST /queue/` with `library_file_id`, `printer_id`,
  `manual_start`; release `POST /queue/<id>/start`; queue item status
  `pending|printing|completed|failed|skipped|cancelled`. Key permissions:
  Manage library, Add to queue, Read status.
- **Webhook** (direct mode only, not used in production)
  `POST /api/bambuddy/webhook/` (`jobs/api_views.py`, plain
  Django view; DRF was removed with the Arduino API): shared secret
  (`BAMBUDDY_WEBHOOK_SECRET`, as `Authorization: Bearer` from Bambuddy's
  webhook "Auth header" setting, or `?secret=`). Bambuddy's generic payload
  is flat (`event`, `filename`, `printer`, `reason`, ...) with no
  printer/archive/queue ids, so jobs are matched by `johncad-job-<id>` in
  `filename` (Bambuddy strips `.gcode.3mf`). Maps
  `print_start -> working`, `print_complete -> finished`,
  `print_failed`/`print_stopped` -> `failed`; repeats are no-ops, invalid
  transitions 409. Local-only: the Caddyfile 404s `/api/`, and Bambuddy
  (host networking) posts to gunicorn on `127.0.0.1:8000`.
- Settings/env: `BAMBUDDY_VIA_AGENT` (True in production), `BAMBUDDY_STAGED`
  (default True, the agent follows it), `AGENT_CLAIM_TIMEOUT`,
  `AGENT_POLL_INTERVAL`. Direct mode only: `BAMBUDDY_URL`, `BAMBUDDY_API_KEY`,
  `BAMBUDDY_WEBHOOK_SECRET`, `BAMBUDDY_PRINTER_ID`, `BAMBUDDY_TIMEOUT`; with an
  agent these live in the printer Pi's `/etc/johncad-agent.env`.
- `docker-compose.yml` has two services used on different machines: `db`
  (Postgres 16, site Pi) and `bambuddy` (`ghcr.io/maziggy/bambuddy`, host
  networking, port 8080, AGPL-3.0; printer Pi). The site itself is not run in
  Docker (it needs the host's OrcaSlicer Flatpak), so there is no Dockerfile.

## Development and operations

- **Run the checks CI runs** before finishing a change: `ruff check .`,
  `python manage.py test` (works from a clean clone; SQLite via
  `DATABASE_ENGINE=sqlite` is fine locally, CI uses Postgres 16),
  `python manage.py makemigrations --check --dry-run`, and
  `shellcheck -x scripts/*.sh` if a script changed. Details:
  `CONTRIBUTING.md`.
- **CI** (`.github/workflows/ci.yml`): lint, Postgres tests with deprecation
  warnings as errors, `check --deploy`, `pip-audit`, and an install drill that
  runs `scripts/setup-site.sh` twice, checks an agent can connect to the site
  (`agent/johncad_agent.py --check`), then runs `scripts/restore-drill.sh`, on a
  clean Ubuntu runner.
- **Tests** use `cms/test_runner.py` (plain static storage, temporary
  `MEDIA_ROOT`). `jobs/test_agent.py` is skipped on Windows (`fcntl`).
- **Settings**: `DEBUG` defaults to `False`; without `DEBUG=True` the app
  won't start unless `SECRET_KEY` is set to a real value.
- **Install and operate** the site Pi with `scripts/`: `setup-site.sh`
  (one-command install, idempotent), `update.sh` (backup, pull, migrate, restart, check
  `/healthz/`), `backup.sh`/`restore.sh` (Postgres dump + `private_media`
  archive). systemd units live in `deploy/systemd/` (`johncad-dispatcher` is
  direct-mode only and not installed by default; `lib.sh` only restarts it where
  it is enabled). Caddy config example: `deploy/caddy/`. Runbook:
  `docs/operations.md`.
- **Migrations must keep the previous release working** (rollback is a code
  checkout, never a schema rollback): see `CONTRIBUTING.md`, "Database
  migrations". **Migration 0010 is a deliberate exception** (the owner chose
  to drop the old tables and columns at once): code from before it does not
  run against a database migrated past it, so going back means restoring the
  backup `update.sh` takes. Say so in the pull request and release notes.
- The scripts are **not yet run on a real Raspberry Pi** from scratch (the
  production Pis predate them); CI covers Ubuntu x86 without the OrcaSlicer
  Flatpak, Caddy or the printer Pi.

## Job status enum

| Status     | Set by                             | Meaning |
|------------|-------------------------------------|---------|
| `pending`  | Student (via Export click)          | Job created, awaiting admin review |
| `approved` | Admin                               | Admin signed off; slicing attempted here |
| `queued`   | System (auto, on slicing success)   | `.gcode.3mf` ready; dispatched to Bambuddy, then staged until staff release it |
| `working`  | Bambuddy webhook / poll             | Print started |
| `finished` | Bambuddy webhook / poll             | Print completed |
| `failed`   | Bambuddy webhook / poll             | Print failed or stopped; teacher Retry re-queues |
| `rejected` | Admin                               | Declined instead of approved; terminal |

## Still open / not implemented

- Check the outside-print handling on the printer Pi: start a short print
  from a printer's screen and confirm its `subtask_name`/`gcode_file`, that
  an archive appears in `GET /archives/` (and its time format), and that
  `POST /queue/<id>/cancel` cancels a staged item with the agent's API key.
  Pushing changes over Bambuddy's WebSocket (`/api/v1/ws`) instead of the
  15 s poll is not done.

- Run an add-printer ticket end to end against the real Bambuddy on the
  printer Pi (endpoint paths and the POST response are from the docs only;
  the Bambuddy user login the agent needs for it, because Bambuddy refuses
  printer add/delete to every API key, is from Bambuddy's source only).
- After migration 0010 every existing printer has no template and can't be
  chosen until a teacher uploads one on `/printers/`; jobs approved but not
  yet sliced at that moment fail with "No slicer template was chosen" and need
  a Retry. `ORCA_SLICER_TEMPLATE` / `ORCA_SLICER_SETTINGS` /
  `ORCA_SLICER_FILAMENTS` in an old `.env` are ignored.
- Template slicing (`--arrange 1`, template before the stl) has not been run
  on the real site Pi yet; check one job end to end, with a template from
  Bambu Studio and one from OrcaSlicer (`--allow-newer-file` and the
  built `job.3mf` are checked against Orca's source only).
  The `--orient 1` retry on "empty first layer" is checked against Orca's
  main-branch source only; run it once on the site Pi with a model that hits
  it.
  Templates uploaded before stripping keep whatever was on their plate. The preset names read
  from a template (`printer_settings_id`, `print_settings_id`,
  `filament_settings_id` in `Metadata/project_settings.config`) have not been
  checked against a real OrcaSlicer project file either.
- Migration 0010 was only run on SQLite locally; CI runs it (and its test,
  `TemplateLibraryMigrationTests`) on Postgres.
- No teacher-facing way to delete a printer (rename and "not in use" are on
  `/printers/<id>/`; delete is admin only, and blocked while it has jobs), or
  to rename a template or see which jobs used it.

- "Any X1C"-style automatic printer choice: teachers pick the printer by
  hand on `/review/` for now.
- Pin the Bambuddy image version on the printer Pi (`BAMBUDDY_VERSION`,
  currently `latest`).
- **Direct mode** (`dispatch_worker`, the webhook, `jobs/bambuddy.py`,
  `BAMBUDDY_URL`/`API_KEY`/`WEBHOOK_SECRET` on the site) is kept as an
  alternative but is not used or tested against a live Bambuddy. Remove it if
  it stays unused; the agent path does not depend on it, though `dispatch.py`
  is shared.
- No installer for the printer Pi yet (it is set up by hand following
  `agent/README.md`); HTTPS/Caddy setup on the site Pi is manual too.
- LICENSE file, and configurable domain settings (the examples use
  `print.example.org`).
