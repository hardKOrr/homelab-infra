# Rundeck

`bootstrap-rundeck.sh` is the only file copied to the Proxmox node. In the guest,
it installs locale and clone prerequisites, then runs `runner-setup.sh` from a fresh
root-owned temporary clone of `REPO_BRANCH`. That checkout supplies root setup scripts
and restart-hook files; it is removed on exit. The separate `REPO_DIR` checkout belongs
to Rundeck and supplies jobs.

## Driving jobs with rd

Load the operator-owned environment file containing `RD_URL` and `RD_TOKEN` with
export enabled, then check project access and running executions:

```sh
set -a; . "<operator-home>/.config/ai/homelab-infra/rundeck-access.env"; set +a
rd projects info -p homelab-infra
rd executions list -p homelab-infra
```

An empty execution list means no jobs are running. Run a job by group/name, or by ID
with its documented options after `--`; follow an existing execution by ID:

```sh
rd run -j '<group>/<name>' -p homelab-infra -f
rd run -i <id> -- -<option> <value>
rd executions follow -e <id> -f
```

An agent or any reader that pays per line filters the followed log. The filter strips
colour codes, drops the repeated TLS warning and drops every TASK banner that no result
line follows; failures and findings pass through, and Rundeck keeps the full log:

```sh
rd executions follow -e <id> -f | python3 rundeck/log-brief.py
```

SABnzbd Deploy registers the selected download client in deployed Usenet consumers and
creates missing categories. **Manage / Integrations / Wire Media Stack** remains the
stack-wide reconciliation job: it registers every compatible download client, syncs *arr
applications with Prowlarr, and connects Bazarr. Both operations can be rerun safely;
Deploy no longer requires a separate Wire Media Stack run for its SABnzbd connections.

Read option names from `jobs/*.yaml`. After changing job definitions, run
**Setup / Automation / Reimport Jobs** to update jobs by UUID and preserve history:

```sh
rd run -j 'Setup/Automation/Reimport Jobs' -p homelab-infra -f
```

Playbook changes are tested by running `lab-run` directly from a candidate checkout
([`../ansible/README.md`](../ansible/README.md#running-directly)). To test job definitions
on a branch, re-run the node-side bootstrap with `REPO_BRANCH=<branch>`, using
the same private bootstrap inputs. This rewrites `LAB_BRANCH` in
`/etc/homelab-infra/lab-run.env`. Reimport Jobs once that branch is configured if its
job definitions changed; restore the usual branch through bootstrap afterward.

Ordinary jobs may run at the same time and use the runner checkout as it stands. A push or
changing `LAB_BRANCH` does not change files under a running job. Reimport Jobs is the
one path that refreshes the shared checkout; run it only when no other job is using that
checkout.

## Bootstrap

Use the [root README](../README.md#bootstrap) for bootstrap, enrollment, and cutover.
For input defaults and overrides, see the header of `bootstrap-rundeck.sh`. With
`LAB_CONFIG_DIR`, the script hands the directory to `config-intake.py` inside the runner,
whose header gives its copy and fill rules.

Run bootstrap only for a new runner, a change to bootstrap or the runner itself, or to
point the runner at a branch. Run one attempt at a time: start it as one identifiable
process on the node, follow its output, and wait for it to finish. An attempt keeps
running after the shell or tool call that started it times out, so check for it before
starting another. On failure, read the error, fix the repository and run again.

Vaultwarden identity inputs are first-run answers, not identity-change controls.
Both direct bootstrap Enrollment and the Rundeck Enrollment job use the preserved
`config/infrastructure.yml` declaration: `vaultwarden.owner_email` and
`vaultwarden.automation_email` (default `homelab-infra@<domain>` when absent).
A nonempty `VAULTWARDEN_OWNER_EMAIL` or `VAULTWARDEN_AUTOMATION_EMAIL` must match
that effective declaration exactly. A conflict stops bootstrap before enrollment,
or stops Enrollment before admin authentication or invitations. Unset the conflicting
input or align it with the preserved declaration, then retry. An undeclared owner
must be declared through the supported configuration path first; an environment
input cannot supply a different identity for just one invocation. The check does
not rewrite configuration, rotate credentials, or reconcile existing accounts or
organizations. Changing the declared identity requires a separate explicit decision
and recovery plan; do not change it merely to bypass a conflict on a rerun.

Runner sizing inputs (`CT_CORES`, `CT_MEMORY`, `CT_SWAP`, `CT_DISK`) apply to a
**new** guest: defaults are 4 cores, 8192 MB RAM, 512 MB swap and 16 GiB rootfs.
On a rerun, bootstrap reads the selected guest's current PVE sizing. An explicit
sizing input must match that sizing or bootstrap stops before container convergence;
it never resizes an existing runner or describes an unapplied resize. Pending PVE
changes are not treated as current resources. A guest with unrestricted cores or
an undiscoverable rootfs size is rejected rather than assigned fictitious sizing.

`config/apps/rundeck.yml` is a self-description, not a resize request. Bootstrap
refreshes its guest identity, sizing, rootfs storage and `net0` fields from current
PVE, including bridge/VLAN rather than fresh defaults. It preserves unrelated
`proxmox` keys, existing `app`/`routing` answers and other user-owned sections;
missing application/routing defaults are filled in. An unchanged declaration is
not rewritten. When guest facts need correction, YAML formatting/comments may be
normalized, but unrelated authored values remain. Bootstrap does not move an
existing guest by changing identity/network/storage environment inputs.

Bootstrap reruns preserve `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`,
and `NODE_EXTRA_CA_CERTS` already declared in `/etc/homelab-infra/lab-run.env`.
Each must name an existing absolute CA file; unrelated environment entries are not
copied. `lab-run` exports them to every run unless the caller already set them (bootstrap's
Seed steps reach it through `sudo`, which drops the caller's environment), and warns and
skips them if one is unusable. This supports private or staging certificate authorities
without disabling TLS verification or changing system trust.
The installed `lab-run` symlink resolves its source checkout before loading the CA
helper, including Seed runs with checkout refresh disabled.
Bootstrap's Vaultwarden HTTPS readiness check uses the same validated declarations
inside its root `pct exec` context, retaining nonempty caller CA settings. Invalid
declarations or unsuccessful verified HTTPS keep enrollment pending. The check reads
only CA declarations and changes neither credentials nor system trust.

`DEPLOY_VAULTWARDEN=1` is the default. Set `DEPLOY_VAULTWARDEN=0` only for a
runner-only recovery or diagnostic run. The shell script does not contain a second
Vaultwarden provisioner: it invokes the normal Ansible playbook, and later inventory
refreshes find `tag_vaultwarden` and reuse that guest.

A recovery rebuild can set `RUNDECK_PACKAGE_VERSION_PIN` to the exact Debian package
version recorded in the handover. The bootstrap verifies that version and records the
installed Rundeck and Ansible versions plus the AES-GCM storage format. This makes the
compatibility boundary explicit before persisted database or encrypted Key Storage state
is trusted; it does not rotate or replace any identity or decryption material.

The database, encrypted Key Storage, converter password, runner identity, and execution
logs are not reproducible from this checkout. The independent retention and restore
contract is [RUNNER-RECOVERY.md](RUNNER-RECOVERY.md); it also covers the shared
[new/existing guest restore](jobs/restore-guest.yaml) route and the offline route when the
original runner is unavailable.

The new runner's resolver is set explicitly before its first boot: `CT_DNS`, then
`LAB_NET_DNS`, then `CT_GW`. This prevents a runner on a service VLAN from inheriting
a management-only resolver from the Proxmox host. Existing containers keep their DNS
configuration; Proxmox stages DNS changes to a running container for its next restart.

### What it asks

The script asks for the lab network, provider choices, and owner and automation identities.
Each prompt also has an environment-variable form, so `NONINTERACTIVE=1` supports scripted
bootstrap. The script header owns the current input list and defaults.

Outbound mail is optional: `LAB_MAIL_PROVIDER` defaults to `none`. Owner and automation
addresses may be synthetic; enrollment does not require a monitored mailbox or working
mail. Selecting `smtp` asks for `LAB_MAIL_HOST`, `LAB_MAIL_PORT` (default `587`),
`LAB_MAIL_ENCRYPTION` (default `starttls`), `LAB_MAIL_FROM_ADDRESS`,
`LAB_MAIL_FROM_NAME` (default `Homelab`), and `LAB_MAIL_USERNAME` (default From address).
Only these nonsecret fields enter `config/infrastructure.yml`.
Bootstrap SMTP intake requires an AUTH username and password. Unauthenticated internal
relays are outside this intake; keep `LAB_MAIL_PROVIDER=none` rather than inventing a
credential.

The SMTP password is a hidden prompt, or `LAB_MAIL_PASSWORD` for unattended input. Load
it from a root-owned `0600` environment file rather than putting a credential in command
arguments, shell history or job options. Run without shell tracing:

```sh
set +x
set -a
source /root/bootstrap-private.env
set +a
NONINTERACTIVE=1 bash /root/bootstrap-rundeck.sh
```

Bootstrap stages the single-line password only in
`/etc/homelab-infra/secrets.d/mail.env` (`0600 rundeck:rundeck`, directory `0700` with the
same owner). The Seed wrapper reads it literally, without executing its contents; the
existing cutover imports it into `homelab-infra/mail` (`password`). Reruns preserve authored
config and an existing sink, even if different environment answers are supplied. A
missing sink for an already configured SMTP provider can be supplied before cutover;
after the vault-mode marker exists bootstrap neither prompts nor restages it. After
cutover use **Store Secret** with item `homelab-infra/mail`, field `password` for new or
rotated input, and the supported configuration path for nonsecret changes. No mail is
sent or provider account validated by this intake.

Everything else is discovered from the node it runs on: the node name, the API address,
storages, bridges, template storage, the timezone.

Recovery handover values land in `/root/.rundeck-bootstrap` (0600) inside the container:
`pct exec <runner-vmid> -- cat /root/.rundeck-bootstrap`.

### The Proxmox role

The script creates a role rather than reusing `root@pam`, with the privileges the
playbooks actually call:

| Group | Why |
|---|---|
| `VM.Allocate`, `VM.Clone`, `VM.Config.*`, `VM.PowerMgmt`, `VM.Console`, `VM.Monitor`, `VM.Migrate`, `VM.Snapshot*`, `VM.Backup` | creating, configuring, powering and destroying LXCs and VMs (`tasks/proxmox/lxc-create.yml`, `vm-create.yml`, `vm-clone.yml`) |
| `VM.Audit`, `Pool.Audit`, `Datastore.Audit`, `Sys.Audit` | the dynamic inventory and Lab Status enumerate guests and read node facts |
| `Datastore.AllocateSpace`, `Datastore.AllocateTemplate` | rootfs and disk allocation, and `pveam` template downloads |
| `Datastore.Allocate` | registering PBS as a storage backend (`tasks/bootstrap/configure-pbs.yml`) |
| `Sys.Modify` | the bridge on a new NIC, and the cluster-level vzdump backup job `configure-pbs.yml` creates |
| `SDN.Audit`, `SDN.Use` | bridge selection on PVE 8+; dropped automatically on releases that do not have them |

Be clear-eyed about the size of the reduction. The API token cannot manage users, realms,
permissions or ACLs, which is real — but `Sys.Modify` at `/` is broad because creating a
storage backend and a cluster backup job are cluster-configuration writes. Separately,
the existing provisioning contract delegates `pct`/`qm` readiness, DHCP-discovery and
sanitized-metadata commands to the PVE node over SSH. The bootstrap therefore authorizes
the platform's dedicated SSH identity for node root. The API credential is scoped; the
node-local command channel is not yet. The role is granted on `/` with propagation so the
platform can create guests on any node without the script enumerating them.

A token secret is displayed once, at creation, and can never be re-read. Re-runs therefore
keep the existing token; `ROTATE_PROXMOX_TOKEN=1` mints a new one.

## Jobs

`jobs/*.yaml` is the source job set. An ordinary source file defines one job; an action
template expands into one job per applicable application. Each rendered job has a single
script step that runs one playbook. `bootstrap-rundeck.sh` and **Reimport Jobs** validate
and render every source before posting it to the REST import endpoint. Job UUIDs are stable
and imports use `dupeOption=update&uuidOption=preserve`, so a group change updates the
existing job and keeps its execution history and schedule.

Three files own classification:

- `../catalog/applications.yml` classifies every deployable application by human purpose and
  application type. The renderer projects each one to a leaf folder named after the
  application: `<root>/<category>[/<type>]/<name>`.
- `app-actions.yml` names the day-2 action templates and the facts each requires. The
  renderer expands each template into one job per application it applies to, under
  `<that application's folder>/Maintenance`. `jobs/deploy-app.yaml` is the Deploy job of
  every application except the five with their own file (Caddy, k3s Cluster, PBS,
  OPNsense, PDM).
- `job-groups.yml` classifies the jobs that act on the lab rather than on one application.

The source job keeps the projected `group:` for reviewability; a template declares the
literal placeholders `'%GROUP%'` and `'%UUID%'` instead, so it can never be mistaken for a
job and imported as itself. Before any import, `render-job.py --check` rejects a missing or
extra job, duplicate classification, stale group, an application name that no longer matches
its catalog entry, a template that no application selects, and any UUID collision across the
whole expanded set. Hosting kind, stack, dependencies, and other execution details do not
control navigation.

The top-level tree is:

| Root | Purpose |
|---|---|
| `Applications` | Browse optional applications by purpose, type, and name |
| `Platform` | Deploy access, identity, monitoring, backup, and hosting capabilities |
| `Manage` | Lab-wide configuration, integration, health, and storage actions |
| `Operate` | Read-only diagnosis and operator troubleshooting actions |
| `Recover` | Recover guests and credentials |
| `Setup` | Establish credentials, bootstrap the platform, and reload automation definitions |

Run `python3 rundeck/render-job.py --check rundeck/jobs` to validate the complete tree.
Normally, use **Reimport Jobs** rather than importing an individual raw source file: the
renderer also injects the secure Key Storage options required by that job.

Read job options from quoted `RD_OPTION_*` environment variables. Pass each playbook
input as `lab-run ... --option <variable> "<value>"`. Use `--instance-option` for
instance names, including restore targets. The runner validates those names before
preflight and encodes every value as an Ansible literal string. Secure inputs used
for runner authentication stay in the environment. Configure App refuses to save new
Jinja syntax because subsequent playbooks template the authored config.

### One folder per application

Everything an operator does to one application is in that application's own folder: its
Deploy job and a `Maintenance` folder with its implemented day-2 jobs.

The renderer resolves values the platform already knows from
`../catalog/applications.yml` and `../ansible/vars/app-defaults/<app>.yml`:

| Input | Resolution |
|---|---|
| `instance` | estate-aware default, and offered as a live dropdown on Deploy and Maintenance jobs |
| `app` (when an instance is named differently) | baked into the step |
| `stack` (Rollback) | resolved from the instance override over application defaults |
| `source_config_path` (Migrate) | defaulted to `/var/lib/<app>` |

Every application gets the standard actions (`app-actions.yml` `actions`) except where a
fact rules one out: no `recovery.methods` means no Backup or Restore, no Docker form in
`hosting.supported` means no Rollback, an ISO appliance gets no Restart or Tail, and
`essential` means no Remove. A catalog `exclude:` withholds an action one application
cannot implement truthfully, with its reason beside it: Authentik, Plane, Karakeep and
other multi-service Compose projects exclude Rollback, which pins one image. A job offered
for every method refuses, before it changes anything, on an instance whose method lacks it:
Rollback on a native or Kubernetes instance, for example. Catalog `extra:` adds an
app-specific action (`app_actions`), such as Migrate or the k3s cluster's own Remove.

An application marked `essential:` in the catalog gets no Remove job. The platform does not
offer a one-click removal of the reverse proxy or the vault every other job depends on.

### Instances are a dropdown, not a memory test

Each application job's `instance` option has a one-click default and offers every instance
of that application from
`/var/lib/rundeck/app-instances/<app>.json`. `../ansible/scripts/app-instances.py` rewrites
those files before and after every job from the `config/apps/*.yml` that exist right then,
so a second instance created by Configure is offered when the operator opens the next job
without a reimport. Bootstrap creates the directory and its files owned by `rundeck`, the
account that runs job steps, so later list changes remain writable.

In a single-estate lab, the instance form is `<app>[-<variant>]` (`radarr`, `radarr-4k`).
When `domains:` declares two or more estates, exactly one estate must be the explicit
default and every estate-scoped instance is `<app>-<estate>[-<variant>]`
(`app-estate`, `app-estate-variant`). The dropdown labels include the estate. The
longest matching application slug wins, so `uptime-kuma` is not read as an instance of
`uptime`.

Only applications the catalog marks `scope: estate` are suffixed. A `scope: lab` service
keeps its ordinary name because one deployment serves every estate.

**The suffix never reaches a URL.** Every routed application declares `routing.subdomain`
in `../ansible/vars/app-defaults/<app>.yml`, so `<app>-<estate>` can publish
`<subdomain>.<estate-domain>`. Without that declaration the hostname falls back to the
instance name and the estate suffix would show up in the address; the gate rejects a routed
application that omits it.

Use the instance option to select another deployment.

### Withdrawing a job

`retired-jobs.yml` lists job UUIDs this repository has withdrawn, and **Reimport Jobs**
deletes each one after importing the current set. Import is otherwise additive — a job that
stops being generated survives in Rundeck's database as a clickable orphan in a group
nothing else occupies. Only ever list a UUID this repository issued: deleting a job takes
its execution history with it.

A UUID that is already gone is reported as such, not as a failure.

### Every step is one `lab-run` call

No job file contains a path, a venv, or a `cd`. A step looks like this:

```bash
#!/bin/bash
set -euo pipefail
exec lab-run playbooks/apps/caddy.yml -e "instance=$RD_OPTION_INSTANCE"
```

`lab-run` is `/usr/local/bin/lab-run`, a symlink into the checkout at
`ansible/scripts/lab-run.sh` — so the wrapper itself ships in the repo and arrives via the
clone; only the symlink and `/etc/homelab-infra/lab-run.env` live on the host. It:

1. resolves `LAB_REPO`, `LAB_VENV` and `LAB_BRANCH` from that env file and logs the
   checkout's revision; it runs the checkout as it stands and never changes it
2. permits temporary seed files only for the explicit Caddy/Vaultwarden enrollment,
   cutover, and recovery playbooks before the durable marker exists
3. in Vault mode, logs in and unlocks the dedicated automation account, synchronizes all
   canonical items, and writes the runner SSH key only to execution-private state
4. runs `config-doctor` — a missing key fails here, at the front door
5. runs `ansible-playbook` through `with-proxmox-env.sh`, then locks/logs out and removes
   all temporary CLI/session state while preserving the playbook exit status

Every run logs the revision that produced it. A push alone does not change the shared
checkout or files used by a running job.

`LAB_DOCTOR=0` skips the config check (the diagnostic configuration jobs set
this themselves — they exist to diagnose and fix a config the doctor is complaining
about).

Reimport Jobs fetches and resets the runner checkout to `origin/$LAB_BRANCH` before it
imports the current job definitions.

Job options reach the script as `RD_OPTION_*` environment variables rather than
`${option.x}` tokens, which would collide with shell expansion.

### Refresh the runner checkout and job definitions

Ordinary playbook runs use the current runner checkout; Reimport Jobs updates it to the
tracked branch. **Job definitions** live in Rundeck's
database and only change when something imports them. Run **Reimport Jobs** after a change
to `rundeck/jobs/*.yaml` reaches the tracked branch — a new job, a new option, or a
changed description. That operation refreshes the checkout before importing; playbook-only
changes do not need a job reimport.

Job definitions are imported from the repository. Reimport Jobs overwrites UI edits.

## Credentials

`config/proxmox.yml` carries connection shape only. Before cutover, the bootstrap script
uses minimum temporary seed files. After exact Vaultwarden readback, the files are removed
and ordinary jobs cannot read replacements.

| Where | What | Role |
|---|---|---|
| Key Storage `keys/project/homelab-infra/vaultwarden-machine/client-id` | automation API client ID | secure option on vault-backed jobs |
| `.../client-secret` | automation API client secret | secure option on vault-backed jobs |
| `.../master-password` | automation master password | secure option on vault-backed jobs |
| `.../admin-token` | Vaultwarden server administration token | enrollment/cutover only |
| `config/vaultwarden.yml` on the runner | automation client ID, client secret and master password, each Ansible Vault encrypted | direct `lab-run` outside Rundeck; written by **Vaultwarden Login File** |
| `keys/project/homelab-infra/rundeck/api-token` | Rundeck API token | job import/cutover only |
| `keys/project/homelab-infra/bootstrap/cloudflare-api-token` | temporary token scoped to Zone Read and DNS Edit | Caddy Seed bootstrap and cutover; deleted after exact Vaultwarden readback |

Rundeck OSS exposes Key Storage values to scripts through secure job options. Source job
files stay uncluttered: `render-job.py` centrally adds the required project-scoped options
at import. The wrapper consumes only their `RD_OPTION_*` environment variables; neither
secret interpolation nor ordinary option values are used.

The full `/keys` tree and Rundeck's project configuration use Rundeck 6.0's AES-256-GCM
converter. Its password is supplied through the root-owned systemd EnvironmentFile
`/etc/rundeck/.storage-password` (`root:rundeck`, `0440`), and the generated handover copy
must be backed up separately. Both converter namespaces use that one recovery value.
Encryption protects stored values; root on a running runner can still access the converter
key and job memory.

The pre-cutover `keys/proxmox/api-token`, `keys/rundeck/homelab-ssh`, and Cloudflare
bootstrap entries are imported into their canonical Vaultwarden items, verified, then
deleted. Recovery is documented in [VAULTWARDEN-RECOVERY.md](VAULTWARDEN-RECOVERY.md).

For control-plane loss, follow [RUNNER-RECOVERY.md](RUNNER-RECOVERY.md).

### Rundeck API token rotation

The Rundeck control-plane token has exactly two persisted consumers:

- `RUNDECK_API_TOKEN` in `/root/.rundeck-bootstrap` inside the Rundeck container
- `keys/project/homelab-infra/rundeck/api-token` in Rundeck Key Storage

The checkout `.env` contains only `RUNDECK_URL` and `RUNDECK_PROJECT`. Do not add the token
there. Rotate in this order so the current token remains the rollback path until the
replacement is proven:

1. Create a replacement `homelab-infra` token and retain its token ID and one-time secret.
2. Replace the bootstrap-file value without changing its ownership or `0600` mode.
3. Replace the Key Storage value.
4. Confirm the replacement can read the `homelab-infra` project.
5. Run **Reimport Jobs**. Its successful import proves the secure option received the new
   Key Storage value and could authenticate back to Rundeck.
6. Delete the old token by ID, then confirm it is rejected while the replacement still
   authenticates.

## Reading and changing config from the UI

`config/` lives on the runner. The supported UI operations read and change it without an
interactive SSH session:

- **Configure App** writes `config/apps/<instance>.yml` from a form. Fields are overrides;
  blank keeps the current value. `extra_yaml` covers anything the form does not name.
- **Get Config** reads the set back out, redacted, and writes an unredacted `tar.gz`
  restore point under `artifacts/` on the runner. Rundeck OSS serves no artifacts, so fetch
  that file over scp if you want it off the host — or rely on PBS, which backs up the runner
  along with it.
- **Store Secret** writes one field of one canonical Vaultwarden item from a form, with
  the value as a secure option — masked in the form, masked in the log, passed to Ansible
  through the environment rather than argv, and stored as a hidden field. It is the only
  post-cutover route into the vault: **Vaultwarden Cutover** exports `LAB_SEED_MODE=1` and
  `lab-run.sh` refuses Seed mode once the vault-mode marker exists, so a credential
  authored later cannot go through the importer.
- **Config Doctor** validates everything and names each problem by file and key path.
  It rejects an `apps/<instance>.yml` whose `hosting` is not a mapping
  (`hosting.method: docker|kubernetes|native`), before a route rebuild trips on it.

Every write first copies the current file to `<dir>/.backups/<file>.<timestamp>`, prunes
that file's backups to the newest 20, and writes the diff to the job log. This is
point-in-time recovery, not a commit history.

### Decommission handoff

**Manage / Lab / Maintenance / Decommission Lab Preflight** projects the repository-owned
[`decommission.yml`](../ansible/playbooks/maintenance/decommission.yml) plan/unwire route.
Its description contains the recovery/export prerequisites, literal confirmation,
provider availability requirements and precise outside-runner authority transfer.
Final execution is never a runner job: independent node root supervises the runner's last
destruction and subsequent credential withdrawal. Existing unstamped/adopted/shared
objects and independent datastores/artifacts remain outside automatic erasure authority.
The [maintenance guide](../ansible/playbooks/maintenance/README.md#whole-lab-decommission)
documents the private request/plan/journal formats, exact node helper options and partial
retry. Reimport Jobs is needed to project this definition after the implementation is
available to `LAB_BRANCH`; implementation itself performs no import or lab operation.
