# JohnCad

A Django app for a small 3D-printing pipeline: Students upload `.stl` files,
request prints, a teacher reviews and approves them, OrcaSlicer converts the
approved files to `.gcode.3mf`, and a print agent at the printers hands them
to Bambu printers through a self-hosted
[Bambuddy](https://github.com/maziggy/bambuddy). Django never talks to the
printers directly.

It runs on **two Raspberry Pis**:

```
students/teachers ──HTTPS──> site Pi (Pi 5, at home)
                             Caddy -> gunicorn (JohnCad) + Postgres + slice_worker (OrcaSlicer)
                                   ^
                                   │ HTTPS 443, outbound only, every 15 s
                                   │
printer Pi (Pi 3, at school): johncad-agent -> Bambuddy -> printers (LAN)
```

| | Site Pi | Printer Pi |
|---|---|---|
| Runs | the website, database, slicer, nightly backups | the print agent and Bambuddy |
| Where | anywhere with a public web address | on the printers' network |
| Set up with | `scripts/setup-site.sh` | [agent/README.md](agent/README.md) |

The printer Pi only makes outbound HTTPS connections, so the school network
needs no inbound access, tunnel or VPN.

## Quick start

**Running it for a class.** You need two Raspberry Pis (Raspberry Pi OS
64-bit) and a domain name.

1. **Site Pi.** Clone and run the installer:
   ```bash
   sudo apt install -y git
   git clone https://github.com/LandenMorse/JohnCad.git && cd JohnCad
   scripts/setup-site.sh
   ```
   It installs everything, starts the site and sets up nightly backups.
2. **A web address** for the site Pi: follow
   [Site Pi setup](#site-pi-setup-production), step 2.
3. **Printer Pi:** follow [agent/README.md](agent/README.md), then add your
   printers on the site's **Printers** page and upload a slicer template for
   them ([Slicer templates](#slicer-templates)).

**Working on the code:** see [CONTRIBUTING.md](CONTRIBUTING.md). You can run
and test it on any computer in about five minutes, without a Pi or a printer.

## Documentation

| | |
|---|---|
| This README | Installing, configuring, and what each part of the program does |
| [docs/operations.md](docs/operations.md) | Updating, backups, restoring, rolling back, troubleshooting |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development setup, tests, CI, conventions, migration rules |
| [agent/README.md](agent/README.md) | The printer Pi: print agent and Bambuddy |
| [docs/bambuddy.md](docs/bambuddy.md) | How JohnCad uses Bambuddy, its API details, and the optional direct mode |
| [CLAUDE.md](CLAUDE.md) | Production standards, architecture notes, and what is still open or unconfirmed |

## Contents

- [Quick start](#quick-start)
- [Setup](#setup) (development)
- [Site Pi setup](#site-pi-setup-production)
- [Production checklist](#production-checklist)
- [Printer Pi](#printer-pi-print-agent-and-bambuddy)
- [Helper commands](#helper-commands)
- [Program layout](#program-layout)
- [Models](#models)
- [Features](#features)

## Setup

For local development. The shortest path (SQLite, no Docker) is in
[CONTRIBUTING.md](CONTRIBUTING.md); the steps below use Postgres, like
production.

### Requirements

- Python 3.13
- Docker + Docker Compose (for Postgres)
- (Production only) OrcaSlicer 2.1 or newer, installed as a Flatpak
  (`com.orcaslicer.OrcaSlicer`), on the host running Django

### 1. Clone and create a virtualenv

```bash
git clone <repo-url> JohnCad
cd JohnCad
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash
# or: source .venv/bin/activate  # Linux/Mac
pip install -r requirements.txt
```

### 2. Configure environment variables

```bash
cp .env.example .env
```

Then edit `.env` as needed (`.env.example` has comments on each). The first
group matters on every production site:

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Django secret key. Without `DEBUG=True` the site won't start until this is a real value; `setup-site.sh` generates one |
| `DEBUG` | `False` unless set to `True`. Only for local development |
| `ALLOWED_HOSTS` | Comma-separated hostnames |
| `CSRF_TRUSTED_ORIGINS` | Comma-separated origins, e.g. `https://print.example.org`. Needed once the site is served through Caddy on a real domain |
| `HTTPS_ENABLED` | `True` once the site is served over HTTPS (marks cookies Secure) |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | Postgres credentials |
| `POSTGRES_HOST` / `POSTGRES_PORT` | Default `localhost` and `5432`: Postgres runs in Docker and publishes its port on this machine only |
| `BAMBUDDY_VIA_AGENT` | `True` (the supported setup): a print agent on the printer Pi pulls jobs from `/agent-api/` (see [`agent/`](agent/README.md)). `setup-site.sh` sets it |
| `BAMBUDDY_STAGED` | `True` (default): jobs wait in Bambuddy until staff release them after clearing the plate |
| `BACKUP_DIR` / `BACKUP_KEEP` | Where `scripts/backup.sh` writes (default `backups/`; use a USB drive) and how many to keep (default 14) |

The rest have defaults that suit most sites:

| Variable | Purpose |
|---|---|
| `ORCA_SLICER_CMD` | Command to launch OrcaSlicer, default `flatpak run com.orcaslicer.OrcaSlicer` |
| `ORCA_SLICER_DATADIR` | Optional OrcaSlicer `--datadir` |
| `ORCA_SLICER_TIMEOUT` | Slicing timeout in seconds, default `300` |
| `AGENT_CLAIM_TIMEOUT` | Seconds before a job an agent stopped downloading is offered again, default `900` |
| `AGENT_POLL_INTERVAL` | Seconds between agent check-ins, sent to agents, default `15` |
| `LOG_DIR` / `LOG_LEVEL` | Where `johncad.log` is written (default `logs/`) and how much is logged (default `INFO`). Not in `.env.example`; add them if you need them |
| `DATABASE_ENGINE` | `sqlite` for local development without Postgres. Leave blank on a real site |
| `BAMBUDDY_URL` / `BAMBUDDY_API_KEY` / `BAMBUDDY_WEBHOOK_SECRET` / `BAMBUDDY_PRINTER_ID` / `BAMBUDDY_TIMEOUT` | **Direct mode only** (no print agent; [docs/bambuddy.md](docs/bambuddy.md)). With an agent these live in the printer Pi's `/etc/johncad-agent.env` instead |
| `BAMBUDDY_VERSION` / `BAMBUDDY_PORT` | Image tag and port for the compose `bambuddy` service (set on the printer Pi) |

The print agent has its own settings:
[`agent/johncad-agent.env.example`](agent/johncad-agent.env.example).

### 3. Start Postgres

```bash
docker compose up -d db
```

### 4. Migrate and create a superuser

```bash
python manage.py migrate
python manage.py createsuperuser
```

### 5. Run the dev server

```bash
python manage.py runserver
```

Visit `http://127.0.0.1:8000/`. Log into `/admin/` with the superuser you just
created. Teachers: create a user with **Staff status** ticked (not
superuser). A teacher creates a class at `/classes/` and generates a signup
code; Students sign up at `/signup/` with that code. Teachers approve jobs at
`/review/`.

### Site Pi setup (production)

The site Pi (the school's is a Pi 5) runs **gunicorn directly on the host**, so
it can call the OrcaSlicer Flatpak, **Postgres in Docker**, and **Caddy** for
HTTPS. Day-to-day running (updates, backups, restoring, troubleshooting) is in
[docs/operations.md](docs/operations.md).

**1. Install.** On the Pi (Raspberry Pi OS 64-bit; Python 3.13 is required,
which Raspberry Pi OS 13 "Trixie" includes):

```bash
sudo apt install -y git
git clone https://github.com/LandenMorse/JohnCad.git && cd JohnCad
scripts/setup-site.sh
```

The script is safe to run again, and does the following:

| Step | What happens |
|---|---|
| Packages | Installs Docker, Python venv support, Flatpak and the OrcaSlicer Flatpak (`--no-orca` skips OrcaSlicer) |
| Python | Creates `.venv/` and installs `requirements.txt` |
| Settings | Writes `.env` from `.env.example` with a new `SECRET_KEY` and `POSTGRES_PASSWORD`, `DEBUG=False`, `BAMBUDDY_VIA_AGENT=True`, and this Pi's names in `ALLOWED_HOSTS`. An existing `.env` is never touched |
| Database | Starts Postgres (`docker compose up -d db`), runs `migrate` and `collectstatic` |
| Services | Installs the units in [`deploy/systemd/`](deploy/systemd/): `johncad` (gunicorn on `127.0.0.1:8000`), `johncad-slicer`, and a nightly `johncad-backup` timer |
| Admin login | Asks for a username and password if no admin exists yet |

When it finishes, the site answers on the Pi itself at
`http://127.0.0.1:8000/`. Gunicorn listens on localhost only; the next step
makes it reachable. Static files are served by WhiteNoise.

Without `johncad-slicer` running, approved jobs sit at "Waiting to slice". For
a one-off run without the service: `python manage.py slice_worker --once`.

**2. A web address: Caddy.** Needs a domain name pointing at the Pi (an
A/AAAA record; use a dynamic-DNS client if your home IP changes) with TCP
ports 80 and 443 forwarded to it from your router.

```bash
sudo apt install -y caddy
sudo cp deploy/caddy/Caddyfile.example /etc/caddy/Caddyfile
sudo nano /etc/caddy/Caddyfile        # replace print.example.org with your domain
sudo systemctl reload caddy
```

Caddy fetches and renews the HTTPS certificate by itself and redirects
`http://` to `https://`. It returns 404 for `/api/` (the local-only Bambuddy
webhook of the optional direct mode); the print agent's `/agent-api/` stays
reachable. Then set, in `.env`:

```
ALLOWED_HOSTS=<your-domain>,localhost,127.0.0.1
CSRF_TRUSTED_ORIGINS=https://<your-domain>
HTTPS_ENABLED=True
```

and `sudo systemctl restart johncad johncad-slicer`. Don't put comments on the
same line as a value in `.env`: systemd doesn't strip them. Uploads up to
512 MB are allowed (`max_size` in the Caddyfile, `DATA_UPLOAD_MAX_MEMORY_SIZE`
in `cms/settings.py`).

**3. Slicer templates.** Nothing to configure on the Pi: teachers upload them
on the site's **Printers** page (see [Slicer templates](#slicer-templates)).
They are stored in `private_media/slicer_templates/`, which the setup script
already lets the OrcaSlicer sandbox read, and which the backups include.

Smoke-test slicing before relying on it. OrcaSlicer won't load a template on
its own (it has nothing on its plate), so for each job JohnCad first puts the
`.stl` into a copy of the template; the script below builds that same project.
Then this is the command JohnCad runs:

```bash
mkdir -p private_media/slicing_tmp
.venv/bin/python scripts/strip_3mf.py private_media/slicer_templates/your_template.3mf \
  --stl some_model.stl -o private_media/slicing_tmp/job.3mf
flatpak run com.orcaslicer.OrcaSlicer \
  --allow-newer-file \
  --arrange 1 \
  --slice 0 \
  --export-3mf "$PWD/private_media/slicing_tmp/output.gcode.3mf" \
  "$PWD/private_media/slicing_tmp/job.3mf"
```

It should write `output.gcode.3mf`, the file JohnCad sends to Bambuddy. If it
fails for lack of a display, try
`ORCA_SLICER_CMD=xvfb-run -a flatpak run com.orcaslicer.OrcaSlicer` in `.env`
(`sudo apt install xvfb`).

**4. The printers.** Set up the [printer Pi](#printer-pi-print-agent-and-bambuddy).

**5. Keep it healthy.** To get a new version later:

```bash
scripts/update.sh
```

It backs up first, then updates, restarts and checks the site. Backups run
nightly into `backups/`; set `BACKUP_DIR` in `.env` to a USB drive so they
survive the SD card failing. Restoring, rolling back and troubleshooting:
[docs/operations.md](docs/operations.md).

<details>
<summary>Installing by hand instead of with the script</summary>

```bash
sudo apt update
sudo apt install -y git curl flatpak python3-venv docker.io docker-compose-plugin
sudo usermod -aG docker $USER      # log out/in afterwards
flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub com.orcaslicer.OrcaSlicer

python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env     # then set SECRET_KEY, DEBUG=False, BAMBUDDY_VIA_AGENT=True,
                         # ALLOWED_HOSTS, POSTGRES_PASSWORD (before the first
                         # "docker compose up": Postgres only reads it when it
                         # creates its volume)

docker compose up -d db
.venv/bin/python manage.py migrate
.venv/bin/python manage.py collectstatic --noinput
.venv/bin/python manage.py createsuperuser
flatpak override --user --filesystem=$PWD/private_media com.orcaslicer.OrcaSlicer

# Services: replace @USER@ and @DIR@ in johncad.service, johncad-slicer.service,
# johncad-backup.service and johncad-backup.timer under deploy/systemd/, copy
# them to /etc/systemd/system/, then:
sudo systemctl daemon-reload
sudo systemctl enable --now johncad johncad-slicer johncad-backup.timer
```

</details>

### Production checklist

What a site used by real students should have. `setup-site.sh` does the first
three; the rest are yours.

- [ ] `DEBUG=False`, and `SECRET_KEY` and `POSTGRES_PASSWORD` are generated values
- [ ] gunicorn and Postgres listen on `127.0.0.1` only
- [ ] `johncad`, `johncad-slicer` and `johncad-backup.timer` are enabled
- [ ] Caddy serves the site over HTTPS, and `ALLOWED_HOSTS`,
      `CSRF_TRUSTED_ORIGINS` and `HTTPS_ENABLED=True` are set to match
- [ ] `BACKUP_DIR` is on another device, and you have restored a backup once
      ([docs/operations.md](docs/operations.md#restoring))
- [ ] A copy of `.env` is kept somewhere safe (backups leave it out)
- [ ] An uptime monitor watches `https://<your-domain>/healthz/`
- [ ] `BAMBUDDY_VERSION` on the printer Pi is pinned to a release, not `latest`
- [ ] Both Pis run the same JohnCad version: update the site Pi first, then
      the printer Pi
- [ ] Teachers have **Staff status** only; superusers are kept to whoever runs
      the site

### Printer Pi: print agent and Bambuddy

A second Pi on the printers' network (the school's is a Pi 3) runs Bambuddy in
Docker and the print agent as a service. The full steps are in
[agent/README.md](agent/README.md). In short:

1. **Site Pi:** create the agent's key in `/admin/` > **Printer agents**
   (or `python manage.py create_agent_key school-pi`).
2. **Printer Pi:** clone JohnCad, run `docker compose up -d bambuddy`,
   create a Bambuddy API key and a Bambuddy user for adding printers (an API
   key can't), put them, the agent's key and the site's address in
   `/etc/johncad-agent.env`, and install the `johncad-agent` service.
3. **Teachers add the printers** on the **Printers** page (`/printers/`):
   name, IP address, access code and serial number. The print agent adds the
   printer to Bambuddy and the page shows when it is connected.
4. **Teachers upload a slicer template** on the same page and choose it for
   the printer ([Slicer templates](#slicer-templates)). The printer is then
   ready, and can be chosen when approving a job on `/review/`.

The printer Pi needs outbound HTTPS to the site's domain and nothing else; ask
school IT to allow that domain if it is blocked. More on the network and the
Bambuddy API: [docs/bambuddy.md](docs/bambuddy.md).

### OrcaSlicer

Slicing (`jobs/slicing.py`) shells out to the OrcaSlicer CLI, installed as a
Flatpak on the Pi and run on the host alongside Django (not in Docker). It
slices into a template `.3mf` that holds the machine, process and filament
settings: see [Slicer templates](#slicer-templates).

The Flatpak sandbox must be able to read the STL and the template and write
its output. All three are under `MEDIA_ROOT` (`attachments/`,
`slicer_templates/`, `slicing_tmp/`), so one grant covers them (the setup
script does this):

```bash
flatpak override --user --filesystem=/path/to/JohnCad/private_media com.orcaslicer.OrcaSlicer
```

### Slicer templates

A slicer template is an OrcaSlicer or Bambu Studio project (`.3mf`) saved with
the printer, filament and process settings you want. JohnCad adds the
Student's `.stl` to it, arranges it and slices, so the template decides
everything about how the job prints. There are no preset files, paths or
`.env` settings to maintain.

To make one: in OrcaSlicer or Bambu Studio choose the printer, filament and
process, and use **File > Save Project As**. Any version works: JohnCad slices
with `--allow-newer-file`, so a project saved by Bambu Studio or by a newer
OrcaSlicer than the one on the site Pi is still sliced (settings the Pi's
OrcaSlicer doesn't know are ignored). What's on the plate doesn't matter
either: on upload JohnCad removes every model and keeps only the settings
(`scripts/strip_3mf.py` does the same to files on your own computer). Then on
the site's **Printers** page:

1. **Upload a template**: give it a name teachers will recognise (for example
   "X1C PLA 0.2mm") and tick the printers it is for. The page shows the
   printer, process and filament presets found in the file.
2. **Manage** a printer to tick which templates it offers and which one is
   the default. Templates are a shared library: one upload can serve every
   printer of the same kind.

When approving a job on `/review/` a teacher picks a printer and one of its
templates in one dropdown. A printer with no template shows as
**Needs a template** and can't be chosen. A template can be deleted unless a
job is waiting to be sliced with it; jobs already printed keep their history.

## Helper commands

Standard Django management commands, run from the project root with the
virtualenv active:

```bash
python manage.py runserver              # dev server
python manage.py migrate                # apply migrations
python manage.py makemigrations         # generate migrations after model changes
python manage.py createsuperuser        # create an admin login
python manage.py collectstatic          # gather static files (needed in prod; setup-site.sh and update.sh do it)
python manage.py check                  # system checks, catches config errors
python manage.py shell                  # interactive Python shell with models loaded
```

Scripts (site Pi; see [docs/operations.md](docs/operations.md)):

```bash
scripts/setup-site.sh            # first-time install (safe to run again)
scripts/update.sh                # back up, update, migrate, restart, health check
scripts/backup.sh                # back up now
scripts/restore.sh <backup dir>  # restore a backup
```

Docker Compose (the site's Postgres; Bambuddy on the printer Pi):

```bash
docker compose up -d db          # Postgres (the setup script does this)
docker compose logs -f db        # its logs
docker compose up -d bambuddy    # printer Pi only: Bambuddy
```

Useful one-offs via `manage.py shell -c "..."`:

```bash
# Create a print agent and print its key (shown once); --rotate replaces it
python manage.py create_agent_key school-pi

# Slice everything waiting, then exit (the johncad-slicer service does this continuously)
python manage.py slice_worker --once

# Direct mode only: send waiting jobs to Bambuddy and poll once
python manage.py dispatch_worker --once
```

## Program layout

Three Django apps, split by feature, plus one project-level shared template:

```
JohnCad/
├── cms/                        # Django project: settings, root URLs, /healthz/, test runner
├── templates/base.html         # shared layout every app's templates extend
├── static/                     # site.css, live.js (live page refresh), font
├── accounts/                   # login, signup codes, classes
│   ├── models.py               # Classroom, SignupCode
│   ├── permissions.py          # staff_required, classes_visible_to
│   └── views.py, forms.py, urls.py, admin.py, templates/
├── attachments/                # raw .stl upload and ownership
│   ├── models.py               # Attachment
│   └── views.py, forms.py, urls.py, admin.py, templates/
├── jobs/                       # the print pipeline
│   ├── models.py               # Job, Printer, SlicerTemplate, PrinterAgent, ...
│   ├── views.py, forms.py, urls.py   # export, queue, review, printers, templates
│   ├── services.py             # approve, reject, delete, slice claims, queue estimates
│   ├── slicing.py              # OrcaSlicer command line
│   ├── threemf.py              # reads, checks and builds .3mf files
│   ├── model_check.py          # suggests supports, brim or auto-orient for a model
│   ├── agent_api.py, agent_urls.py   # print agent API, mounted at /agent-api/v1/
│   ├── dispatch.py             # sending and releasing jobs (agent and direct mode)
│   ├── printer_tickets.py      # add-printer requests
│   ├── printer_activity.py     # follows what the printers really print
│   ├── bambuddy_client.py      # every Bambuddy API detail; no Django, shared with agent/
│   ├── bambuddy.py, api_views.py, api_urls.py   # direct mode only: wrapper and webhook
│   └── management/commands/    # slice_worker, create_agent_key, dispatch_worker (direct mode)
├── agent/                      # print agent for the printer Pi, its systemd unit and README
├── scripts/                    # setup-site, update, backup, restore, restore-drill, strip_3mf
├── deploy/                     # systemd units and the Caddyfile example
├── docs/                       # operations.md (runbook), bambuddy.md (Bambuddy API)
├── .github/                    # CI workflow, Dependabot, code owners, pull request template
├── docker-compose.yml          # db (site Pi) and bambuddy (printer Pi)
├── requirements.txt            # pinned dependencies (requirements-dev.txt: ruff, pip-audit)
└── .env.example                # the site's settings, with comments
```

Dependency direction is one-way: `jobs` imports from `attachments` (the `Job.attachment`
FK, and `attachment_export`'s need for the `Attachment` model) — never the
reverse, aside from `attachments`'s home view doing one read-only `Job`
query to populate the "My Jobs" table on a Student's dashboard.

## Models

`Classroom` and `SignupCode` live in `accounts/models.py`, `Attachment` in
`attachments/models.py`, and the rest in `jobs/models.py`.

### `Classroom`, `SignupCode`

| Model | Fields | Notes |
|---|---|---|
| `Classroom` | `name`, `teachers` (M2M), `students` (M2M), `created_by`, `created_at` | "Class" on the site. Decides which teachers review a job |
| `SignupCode` | `code`, `classroom`, `created_by`, `created_at`, `expires_at` | 8 characters, any number of uses, expires after 24 hours. Revoking it sets `expires_at` to now |

### `Attachment`

The raw file a Student uploads.

| Field | Notes |
|---|---|
| `user` | FK to `User`, `related_name='attachments'` |
| `name` | Display name given at upload time |
| `file` | The `.stl` itself — `FileExtensionValidator` restricts to `.stl`. Stored under `MEDIA_ROOT` (`private_media/`), never mounted at a public URL — only reachable via `attachment_download`: by its owner, teachers of a class it was submitted to, and superusers |
| `uploaded_at` | Auto-set on creation |

One Attachment can have many `Job`s (a Student can export/request-print the
same file more than once).

### Printers and templates

| Model | Fields | Notes |
|---|---|---|
| `SlicerTemplate` | `name`, `file`, `machine_preset`, `process_preset`, `filament_presets`, `saved_with`, `uploaded_by`, `uploaded_at` | An OrcaSlicer or Bambu Studio project `.3mf` uploaded by a teacher, stored in `MEDIA_ROOT/slicer_templates/` without its models. The preset fields and the program that saved it are read from the file at upload, for display. The file is never replaced: upload a new template instead |
| `Printer` | `name`, `bambuddy_printer_id`, `serial_number`, `templates` (M2M), `default_template` (FK), `is_active`, `live_status`, `status_at`, `plate_cleared_at`, `snapshot_requested_at` | Created by a successful add-printer ticket. `templates` are the ones teachers can choose for it. `live_status` is what the print agent last reported; it is ignored once out of date. Its IP address and access code are kept by Bambuddy, not here |
| `AddPrinterTicket` | `name`, `ip_address`, `access_code`, `serial_number`, `status`, `error`, `bambuddy_printer_id`, `printer`, `requested_by`, `agent`, timestamps | A teacher's request to add a printer. Status: `pending -> adding -> succeeded`/`failed`, or `cancelled` |
| `PrinterAgent` | `name`, `printers` (M2M), `handles_unassigned`, `is_active`, `key_hash`, `key_hint`, `last_seen_at` | A print agent and its key (stored hashed). No printers ticked = all printers |
| `PrinterSnapshot` | `printer`, `image`, `taken_at` | The latest camera picture of a printer. Replaced by each new one, and left out of backups |
| `PrintRun` | `printer`, `bambuddy_archive_id`, `name`, `status`, `started_at`, `job` | One print from Bambuddy's print archive, whether or not JohnCad started it. Kept for 90 days |

A job is sliced into `Job.template`, which the teacher picks from the
printer's templates when approving. There is no fallback: a job with no
template (or whose template was deleted before slicing) stops with a
slicing error until a teacher retries it with one.

### `Job`

One specific request to print an `Attachment`. This is the thing that
actually moves through the approval → slicing → printing pipeline.

| Field | Notes |
|---|---|
| `user` | FK to `User`, `related_name='jobs'` — who requested this print |
| `attachment` | FK to `Attachment`, `related_name='jobs'` — what's being printed |
| `classroom` | The class it was submitted to, which decides the teachers who review it. Null for a Student in no class |
| `printer` / `template` | The `Printer` and `SlicerTemplate` the teacher chose when approving: where the job is sent and what it is sliced into. Null until approved |
| `supports` / `brim` / `auto_orient` | The teacher's print choices when approving |
| `model_check` | What the model check found, and the choices it suggested |
| `status` | One of `pending`/`approved`/`queued`/`working`/`finished`/`rejected`/`failed` — see status table below |
| `sliced_file` | Sliced `.gcode.3mf`, populated by `slicing.slice_to_3mf()` once a job is approved and slicing succeeds. Blank until then. |
| `print_seconds` / `filament_grams` | The slicer's estimate, read from the sliced file |
| `created_at` | Set when the Student clicks Export |
| `slicing_started_at` | Set while the slice worker is slicing the job; blank otherwise |
| `slicing_error` | Why the last slice failed; blank if none. Cleared on retry |
| `approved_at` | Set when a teacher approves; drives FIFO ordering of the queue |
| `bambuddy_file_id` / `bambuddy_queue_id` | Bambuddy's ids for the uploaded file and the queue item; set by the print agent (or the dispatch worker in direct mode) |
| `agent` | The print agent that took the job |
| `dispatch_started_at` | Set while the print agent (or dispatch worker) is sending the job |
| `dispatch_error` | Why the last dispatch or print failed; blank if none. Cleared on retry |
| `dispatched_at` | When the job reached Bambuddy's queue |
| `release_requested_at` / `released_at` / `release_error` | When staff pressed Plate cleared, when the print was started, and why it couldn't be |
| `cancel_queue_id` | A leftover Bambuddy queue item the agent still has to cancel, for a job that was printed another way |
| `working_at` / `finished_at` / `failed_at` | Set from the print agent's reports (or Bambuddy's webhook, in direct mode) |

#### Job status lifecycle

| Status | Set by | Meaning |
|---|---|---|
| `pending` | Student (Export click) | Waiting for a teacher's review |
| `approved` | Teacher | Signed off; waiting for the `slice_worker` to slice it (shown as Waiting to slice / Slicing… / Slicing failed) |
| `queued` | System, automatically | Sliced; being sent to Bambuddy by the print agent, then waiting there for the plate to be cleared (FIFO by `approved_at`) |
| `working` | Print agent (reads Bambuddy's queue) | The print started |
| `finished` | Print agent | The print completed |
| `failed` | Print agent | The print failed or was stopped; a teacher can Retry it |
| `rejected` | Teacher | Declined instead of approved — terminal |

If slicing fails or the slicer isn't configured, the job stays parked in
`approved` rather than silently disappearing — the reason
(`SlicerNotConfigured`, e.g. binary missing, or `SlicingFailed` with
OrcaSlicer's captured stderr) is saved in `Job.slicing_error` and shown on the
review page, where a teacher can click **Retry**.

## Features

### Accounts

Standard Django session auth: `/login/` and `/logout/` (POST-only, per
Django 5+). No password reset flow currently.

### Classes & signup codes (`/classes/`, `/signup/`)

Teachers create classes and generate **signup codes** for them. A code is 8
characters (no look-alike 0/O/1/I/L), works for any number of students, and
expires 24 hours after it's generated (or when revoked). `/signup/` asks for
the code, username, first/last name, email and password, creates a regular
(non-staff) account and puts it in the code's class; the account keeps
working after the code expires. The class page shows a `/signup/?code=…` link
that pre-fills the code. Students who already have an account join further
classes by entering a code on `/classes/`.

A class can have several teachers; any of them can manage the roster
(remove students), codes and co-teachers, but the last teacher can't be
removed. Superusers see and manage every class. Classes and codes are also
editable in `/admin/`.

When a Student exports an attachment they pick which of their classes it's
for (no picker if they're in exactly one; students in no class submit
without one). The review page only shows a teacher jobs submitted to their
classes, plus their own; superusers see everything, including classless
jobs, and the page has a class filter.

### Attachment upload & management (`/`)

A Student's home page: upload form (name + `.stl` file), a table of their
own attachments with download/export/delete actions, and a "My Jobs" table
showing every job they've ever requested and its current status. All scoped
to `request.user` — Students never see each other's attachments here.

### Export → Job creation

Clicking **Export** on an attachment (`attachment_export` view, in
`jobs/views.py` — it creates a `Job`, so it lives with `jobs` even though
its URL is still `attachments/<id>/export/`) creates a new `Job` in
`pending` status. A Student can export the same attachment multiple times,
producing multiple independent jobs.

### Teacher review page (`/review/`)

Staff accounts (`is_staff`, e.g. teachers) review jobs at `/review/`
(`jobs/views.py`, shared logic in `jobs/services.py`). Jobs are cards grouped
by status, with the ones waiting for review first and the newest first in each
group. The number waiting is also shown in the menu. Non-staff users get a 403.

- **Approve** (or **Retry** after slicing failed): pick a printer and one of
  its slicer templates in one dropdown ("X1C: PLA 0.2mm"). Both can be changed
  on a retry.
- **Print choices**, next to the dropdown: **Supports** (tree supports),
  **Brim** (5 mm) and **Auto-orient** (let OrcaSlicer turn the model onto its
  best side). Without Supports or Brim the template decides; without
  Auto-orient the model is sliced the way the Student exported it.
- **Model check**: when it has nothing to slice, the slice worker checks each
  pending model for a flat base, height and overhangs, ticks the choices it seems to
  need and says why on the card. These are rules of thumb; the teacher
  decides.
- **Progress**: Waiting to slice / Slicing… / Slicing failed (with the
  reason), then Sending to printer… and Waiting for plate clear. Sliced jobs
  show the plate picture, print time and filament.
- **Retry** also re-sends a job that couldn't be sent or whose print failed.
- **Reject** a pending job, or **Delete** any job that isn't queued or
  printing. The Student's uploaded file is kept.

### Admin (`/admin/`, superusers only)

The Django admin is restricted to superusers (`cms/admin.py`; staff-only
accounts can't log in). To make a teacher account, tick **Staff status** only.
It contains `Job` (registered in `jobs/admin.py`, changelist at
`/admin/jobs/job/`) alongside the default `User` (`accounts/admin.py`) and
`Attachment` (`attachments/admin.py`) admin. Two custom bulk actions on the
Job changelist:

- **Approve selected jobs** — moves `pending → approved` and stamps
  `approved_at`; the slice worker then slices it (see status table above).
- **Reject selected jobs** — moves `pending → rejected`.

### Slicing (`jobs/slicing.py`)

The `slice_worker` management command (`jobs/management/commands/`, logic in
`jobs/services.py`) polls for `approved` jobs without a sliced file, claims the oldest
one atomically, and calls `slice_to_3mf`. Failures are stored on the job, so
a failing job isn't retried in a loop until a teacher clicks Retry. Claims left
by a crashed worker are released after `ORCA_SLICER_TIMEOUT` + 60s.

`slice_to_3mf(job)` first writes `<tmp>/job.3mf`: the template's settings with
the job's `.stl` on the plate (`jobs/threemf.py` `build_job_project`;
OrcaSlicer's command line refuses a project with an empty plate, which is how
templates are stored). It then invokes OrcaSlicer as a subprocess
(`<ORCA_SLICER_CMD> --allow-newer-file --arrange 1 --slice 0 --export-3mf
<tmp>/output.gcode.3mf [--datadir <dir>] <tmp>/job.3mf`), so the model is
arranged and sliced with the template's settings, and the generated
`.gcode.3mf` is saved into `job.sliced_file`. The job then advances to
`queued`. The model is sliced the way the student exported it, unless
OrcaSlicer finds "an empty first layer" (the model touches the bed only at a
point or an edge): then it is sliced once more with `--orient 1`, which turns
it onto its flattest side. The teacher's print choices apply here too:
**Auto-orient** passes `--orient 1` from the start, and **Supports** and
**Brim** override the template's settings in `job.3mf`. The template is the job's `SlicerTemplate` file; a job without one
stops in `approved` with the reason in `slicing_error`. No shell interpolation (`shell=True`) is used. Configurable via
the `ORCA_SLICER_*` env vars above.

### Printers page (`/printers/`, teachers only)

Teachers add a printer by filling in its name, IP address, LAN access
code and serial number. That files an **add-printer ticket**
(`AddPrinterTicket`), because the site can't reach the school network itself.
The print agent picks the ticket up on its next check-in, adds the printer to
Bambuddy, waits until Bambuddy is connected to it, and reports Bambuddy's id
for it; the site then creates the `Printer`. The page lists earlier requests
with their status (waiting, adding, added, or failed with the reason, such as
a wrong access code) and refreshes by itself while one is in progress. A
request the agent hasn't started on can be cancelled. The access code is
never shown again and is erased from the ticket as soon as it is closed.

The top of the page is a grid with one card per printer: its name, serial
number, whether it is **Ready**, **Not in use** or **Needs a template**, and
the templates it offers. From the print agent's reports, each card also shows:

- **Live status**: printing, idle or offline, time left, layer, the filament
  loaded, and the plate filling in as it prints. Problems are listed under
  "Needs attention" at the top of the page.
- **Plate cleared**, when it isn't printing: starts the job waiting for that
  printer. With none waiting, the next job to arrive starts straight away
  (**Undo plate cleared** takes that back).
- **A camera picture**, about once a minute while printing, or on request with
  **Take a picture** when it isn't.
- **Recent prints**, including ones started on the printer's screen or in
  Bambuddy.

**Manage** opens the printer's own page
(`/printers/<id>/`), where a teacher can rename it, take it out of use, and
tick its templates and default. Below the grid is the slicer template
library (upload, download, delete; see [Slicer templates](#slicer-templates)).
Logic: `jobs/printer_tickets.py`, `jobs/forms.py`, `jobs/threemf.py`.

### Print queue (`/queue/`)

Any logged-in Student (not just teachers) can see what's currently `queued` or
`working`: attachment name, uploader's username, status, time left and an
estimated finish. Prints started outside JohnCad are counted in the estimates.
There's no way for a Student to reorder or cancel jobs from here. Staff also
see when the print agent last checked in, and a **Plate cleared, release
next** button for each printer with a job waiting.

### Print agent (`/agent-api/v1/`, `BAMBUDDY_VIA_AGENT=True`)

How jobs reach the printers: a print agent next to Bambuddy on the printer Pi
(`agent/johncad_agent.py`, run as a systemd service) polls the site over HTTPS,
claims sliced jobs, downloads them with HTTP Range requests (resumable,
SHA-256 checked), uploads and enqueues them in its Bambuddy as staged items,
and reports the queue item back. **Plate cleared** (on `/queue/` and
`/printers/`) only records a request; the agent carries it out on its next
check-in (a failure, such as a short spool, shows on `/queue/`), and only on a
printer it knows is connected and not printing. If another print starts on that
printer first, the plate has to be cleared again. Failures are
stored on the job and shown on `/review/` with a **Retry** button, and a failed
print can be retried the same way. The agent reports print status from
Bambuddy's queue, the printer's own status and Bambuddy's print archive, so a
job reprinted from the printer's screen is followed too. Agents authenticate with a key managed in `/admin/` >
Printer agents (stored hashed, revocable, optionally limited to some
printers). API and setup: [`agent/README.md`](agent/README.md).

### Direct mode (optional): dispatch worker and webhook

For a setup where Bambuddy runs on the same Pi as the site
(`BAMBUDDY_VIA_AGENT=False`; not used at the school). The `dispatch_worker`
command (logic in `jobs/dispatch.py`, Bambuddy calls in `jobs/bambuddy.py`)
claims the oldest sliced `queued` job, uploads its `.gcode.3mf` as
`johncad-job-<id>.gcode.3mf`, and adds it to the printer's Bambuddy queue as a
staged item, polling each queue item every 60 s. Bambuddy reports print events
to `POST /api/bambuddy/webhook/` (`BAMBUDDY_WEBHOOK_SECRET` as
`Authorization: Bearer <secret>` or `?secret=`; Caddy returns 404 for `/api/`
so only Bambuddy on the same Pi reaches it). Jobs are matched by the
`johncad-job-<id>` name Bambuddy reports as `filename`: `print_start` moves a
job to `working`, `print_complete` to `finished`, `print_failed` and
`print_stopped` to `failed`; repeats are no-ops and invalid transitions return
`409`. Setup notes: [docs/bambuddy.md](docs/bambuddy.md).

### Deployment

Production is two Raspberry Pis (see the top of this file). The site Pi runs
gunicorn and the slicer on the host, installed by `scripts/setup-site.sh`;
Postgres runs in Docker (`docker-compose.yml`, `db` service); Caddy provides
HTTPS. Static files are served by WhiteNoise from within the Django process,
so no separate static file server is needed. The printer Pi runs Bambuddy
(`docker-compose.yml`, `bambuddy` service) and the print agent. Every change is
checked by CI, including a full install of the site, a print agent connecting
to it, and a backup-and-restore drill (see
[CONTRIBUTING.md](CONTRIBUTING.md#what-ci-checks)).

The site is not run in Docker: slicing needs the host's OrcaSlicer Flatpak.
