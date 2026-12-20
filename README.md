# Homelab Pi-hole image

A thin wrapper around the official Pi-hole v6 Docker image, matching the sibling
`image-*` projects: pinned upstream, Makefile, named volumes, Renovate, upver,
branch builds and multi-architecture GHCR releases.

The upstream image version is pinned in `Dockerfile`. Local releases use
`v<upstream>-<revision>` tags at `ghcr.io/andygodish/pihole`.

`version.txt` starts at the unreleased bootstrap value `0.0.0-0`. On the first
main push, upver compares it with `ARG PIHOLE_VERSION="2026.10.0"` and proposes
`2026.10.0-0` in a release PR. Do not pre-seed the intended release version:
that would cause upver to propose `-1` instead. Only the Dockerfile's upstream
ARG is the base image version; `version.txt` identifies this wrapper's release.

## Runtime contract

- Preserve upstream entrypoint, command and healthcheck. Initialization and cron
  start as root; the entrypoint runs FTL as `pihole`, UID/GID `10006:10006`.
  This is an explicit exception to a container-wide non-root `USER`: setting
  `USER` would break upstream initialization and capability handling.
- `/etc/pihole` uses the project-scoped named volume `image-pihole_pihole_data`.
  `make down` preserves it. Never use `down -v` for ordinary upgrades.
- No DHCP, NTP server, host networking, privileged mode or added NET_ADMIN/SYS_TIME
  capabilities. UniFi remains DHCP server; the host keeps its own time service.
- DNS defaults to loopback port 1053, and HTTP admin to loopback port 8080.
  LAN exposure and the eventual replacement address must be chosen at cutover.
- Credentials come from an ignored local file through a Compose secret.
  Local Compose secrets are file mounts, not an encrypted secret store.
- DNS providers and the local DNS domain belong in Compose/.env, not the image.

## Prepare and validate

Requires Docker Engine, Compose v2, Make and Python 3. These commands are for the
operator to run on the chosen Docker host. Nothing is deployed by creating this repo.

Copy the non-secret configuration:

```sh
cp .env.example .env
```

Create the secret directory and file without putting a password in shell history:

```sh
mkdir -p .secrets
chmod 700 .secrets
bash -c 'umask 077; read -r -s -p "Pi-hole admin password: " password; printf "\n"; test -n "$password" && printf "%s" "$password" > .secrets/pihole_password'
```

Save that password in your password manager. Review `.env`, including external
upstreams, then validate, build and check the image:

```sh
make config
make build
make test
```

Start a separate local test instance using `docker-compose.local.yaml` and the
`pihole:local` build tag (works even before the first GHCR release):

```sh
make up-local
make status
```

The upstream healthcheck should become healthy. If a production port preflight
reports `Permission denied` for port 53, run `sudo make up` on the Docker host:
the current preflight tests port binding directly and therefore needs permission
to bind privileged ports. This error alone does not mean the port is occupied.

On that Docker host:

```sh
dig @127.0.0.1 -p 1053 _kerberos._udp.home.arpa SRV +short
dig @127.0.0.1 -p 1053 example.com A +short
curl -I http://127.0.0.1:8080/admin/
```

Expect `freeipa.home.arpa.` port 88, public DNS answers, and a web response.
On a remote host, use an SSH tunnel for the loopback-bound admin interface.
For the current Docker host (`192.168.1.202`), run on the Mac:

```sh
ssh -o IdentitiesOnly=yes -i ~/.ssh/id_ecdsa -N -L 18080:127.0.0.1:8080 ubuntu@192.168.1.202
```

Keep that terminal open and visit `http://127.0.0.1:18080/admin/`. Log in with
the password saved in `.secrets/pihole_password`. The operator confirmed login
through this tunnel succeeded.

`make test` is a binary/defaults check; live DNS and web behavior require these
separate operator checks. After changing ports or other settings in `.env`, use
`sudo make restart`. It validates Compose and the password secret, prepares the
optional proxy network, and recreates only Pi-hole with the current configuration.
It also restarts Pi-hole when no settings changed. The named volume is preserved;
DNS briefly pauses while the container is replaced, but no full stack teardown
is needed. Compose honors the `COMPOSE_FILE` selection in `.env`.

Restart uses `--pull never`, so run `make pull` first when changing the image tag.
If the selected image is not cached, restart fails rather than fetching it during
the operation. The bind preflight used by `make up` is skipped during restart
because the running container owns its ports; Docker checks replacement bindings.
A conflicting new binding can still prevent startup and requires correcting the
configuration and retrying. For a process-only restart without applying configuration
changes, use `docker compose restart pihole` directly.

After publishing the initial release, `make up` uses the pinned GHCR tag.
After the first upver release is merged, `make build-multiarch` publishes both
the version tag and `latest`; it is an
explicit publishing action, separate from normal local builds.

## Local DNS

Compose treats `DNS_DOMAIN` (default `home.arpa`) as local to Pi-hole, with
`FTLCONF_dns_domain_local=true`. Configure the local A and CNAME records in
Pi-hole. External queries use `PIHOLE_UPSTREAMS`. No FreeIPA forwarder is enabled.

`FTLCONF_misc_dnsmasq_lines` is explicitly empty to clear the old
`server=/home.arpa/192.168.1.125` rule from persisted configuration. This setting
manages the entire custom dnsmasq-lines list; review it before adding other custom
rules. Existing local records, the data volume and the password secret are kept.
Older `FREEIPA_DOMAIN` and `FREEIPA_DNS_IP` entries in `.env` are no longer used;
replace them with `DNS_DOMAIN=home.arpa`.

Apply this Compose change with `make config` followed by `make restart`.
Recreation briefly interrupts DNS. No image rebuild or volume replacement is
needed. Validate public DNS and local A/AAAA/HTTPS responses afterward. The
FreeIPA VM itself is unchanged; integrated FreeIPA records are no longer
automatically discovered through the previous domain forwarder.

Environment-managed v6 settings are read-only in the web UI. Imported custom
configuration or separately configured conditional forwarders should also be
reviewed if forwarding persists.

### Historical FreeIPA integration (disabled)

The following records the earlier setup and troubleshooting, not the current
deployment instructions. References to `.14`, `.202` and FreeIPA forwarding
describe historical checkpoints.

Compose previously injected this v6 dnsmasq line via `FTLCONF_misc_dnsmasq_lines`:

```ini
server=/home.arpa/192.168.1.125
```

Compose also sets `FTLCONF_dns_domain_name` to `FREEIPA_DOMAIN` and
`FTLCONF_dns_domain_local` to `false`. These settings allow Pi-hole v6 to
forward the domain instead of generating the conflicting `local=/home.arpa/`
rule. The domain-specific server rule above keeps those queries directed to
FreeIPA. All three settings are required for this fresh-deployment setup.

The first runtime check returned `NXDOMAIN` despite the correct forwarding
rule and a successful direct FreeIPA query. The operator set
`dns.domain.name=home.arpa` and `dns.domain.local=false` through the FTL CLI,
then restarted Pi-hole. Those manual settings persist in that named volume;
Compose now supplies them for new volumes too. The post-fix query through
Pi-hole returned `0 100 88 freeipa.home.arpa.`, confirming Kerberos SRV
discovery through the domain-specific forwarder. The external query through
Pi-hole returned `172.66.147.243` and `104.20.23.154`; Compose reported the
container healthy. Admin login through the SSH tunnel passed. The operator
chose to recreate required DNS records instead of importing the old deployment.
They added `freeipa.home.arpa -> 192.168.1.125` through Settings > Local DNS
Records, and the reverse query through Pi-hole returned `freeipa.home.arpa.`.
The operator changed `.env` to `DNS_BIND_IP=192.168.1.202` and `DNS_PORT=53`,
then recreated the container with the same named volume. The Python preflight
could not bind privileged port 53 as the ordinary Ubuntu user; `sudo make up`
completed the check and started the service. From the Mac, both Kerberos SRV
and external A queries to `192.168.1.202:53` passed. FreeIPA still forwards
external queries to the old `.14` at that checkpoint. The operator subsequently
changed FreeIPA's per-server forwarder to `.202` (policy `only`) and verified
public A resolution through FreeIPA. UniFi LAN DHCP now advertises only `.202`;
both old DNS addresses were removed. The Mac received `.202` after DHCP renewal.

Direct A queries from the Mac to Pi-hole return `192.168.1.125`. Native macOS
lookups still fail for `freeipa.home.arpa`, while external names resolve. Cache
clearing did not help; the failed native lookup did not appear in the Pi-hole
query log. Inspection identified a managed DNS-over-HTTPS profile on the work
Mac. This is the leading explanation, not a confirmed traffic trace. No managed
profile was modified. Confirm normal resolution on an unmanaged client and
coordinate any local-domain DNS exception with the profile owner.

During comparison testing, the operator temporarily recreated `uds.dev` and
`sso.uds.dev` records from the old resolver, then identified possible company
use of `uds.dev` and removed both records from the new Pi-hole. No `uds.dev`
record or wildcard is part of the intended deployment. Leave company-domain
configuration unchanged; FreeIPA continues to use `home.arpa`. Any future
homelab Kubernetes domain migration is a separate task, including ingress and
application configuration. The Docker VM's own resolver initially retained `.14`, `.11`, `1.1.1.1` and
`8.8.8.8` in merged installer Netplan files. The operator removed saved
nameservers from both `50-cloud-init.yaml` and `00-installer-config.yaml`,
corrected the former's permissions to 0600, and confirmed `netplan try`.
`resolvectl status ens18` then showed only `.202`; a normal system lookup with
`getent ahostsv4 freeipa.home.arpa` returned `192.168.1.125`.
`getent ahostsv4 example.com` also returned the expected public addresses,
confirming native external resolution after the Netplan repair. The managed
work Mac's native-resolution issue remains separate and unresolved.

The Ubuntu template had disabled cloud-init networking. Source fixes in
`packer-ubuntu-2604` remove that disable file and installer Netplan settings at
cleanup; `tofu-proxmox` now explicitly supplies Ubuntu DHCP and optional DNS
settings. These source fixes have been validated but not rebuilt/applied to
infrastructure. Existing VM configuration was repaired manually as above.

Only `home.arpa` goes to FreeIPA. External queries use `PIHOLE_UPSTREAMS`.
Never set FreeIPA as the global upstream while FreeIPA forwards external queries
back to Pi-hole: that creates a loop. Do not forward the LAN reverse zone to
FreeIPA; it does not host one. Preserve the existing PTR for
`192.168.1.125 -> freeipa.home.arpa` in Pi-hole during migration.

Environment-managed v6 settings are read-only in the web UI. Change `.env` or
Compose and recreate the service to change them. There is no custom dnsmasq
file mount required for a fresh deployment. Review any imported `local=`,
`address=`, conditional-forwarding or local-zone settings for conflicts.

## Historical v5 migration and rollback plan

This section preserves the original migration plan and its old addresses.
It is not the current Wayne deployment or recovery procedure.

The existing service is Pi-hole v5.18.2 / FTL v5.25.1 / Web v5.21, Docker tag
2024.03.2, on `192.168.1.14`. `.11` is retired. FreeIPA uses `.14` for external
DNS and already has working integrated DNS, Kerberos, LDAP/StartTLS and HTTPS.

1. Export a Teleporter backup through the old web UI. Recover and save its
   original Compose definition, environment, mount locations and image tag
   before cutover. Record local A/PTR/CNAME entries, lists, client groups,
   upstream providers and any custom dnsmasq configuration. Treat backups as
   sensitive. Do not delete the old container or its data.
2. Validate the new instance separately on test ports and its own named volume.
   Review the v5-to-v6 migration guide before importing supported Teleporter data
   through the new UI. Do not point v6 at the live v5 data directory. Recheck all
   DNS tests and imported local/reverse records after import.
3. Choose the actual Docker host and production address. Keeping `.14` minimizes
   changes because FreeIPA forwards there. Bind DNS TCP/UDP port 53 to the
   selected LAN IP; keep admin loopback-bound unless LAN access is intentional.
   Do not assume `.14` can be bound on a different host without moving that IP.
4. Schedule a short DNS outage, stop the old service without deleting its data,
   and start the new service on the agreed production bindings. A local port
   preflight cannot prove that a LAN address is free on another host.
5. Test A, SRV, PTR, external DNS and admin login through the production IP, from
   both a LAN client and FreeIPA. Confirm the router advertises only the active
   resolver. If the Pi-hole IP changes, update FreeIPA's forwarder before relying
   on the new address, and review DHCP DNS separately.
6. For rollback, stop the new service and restart the old Compose service with
   its original image and untouched data at the old address. Never downgrade v6
   data in place into v5. Keep the old export and deployment until migration is verified.

FreeIPA follow-up is paused in `../tofu-proxmox/docs/freeipa/clickops.md` until
this DNS migration is complete. CA recovery backup and browser login remain pending.

## Automation and releases

`version.txt`, `upver.yaml`, `CHANGELOG.md` and the release workflow follow the
sibling projects. Main pushes open/update a `release/upver` PR; a version-file
change publishes a git tag and amd64/arm64 images. As with the sibling repos,
GitHub Actions must be allowed to create pull requests and write packages.
In Settings > Actions > General, enable **Allow GitHub Actions to create and
approve pull requests**. Install/enable the Renovate GitHub App for this repo.
Create and push the GitHub repository from an authenticated machine.
Renovate tracks the official image ARG, action dependencies, upver, the validator
image and the published Compose tag (via this project's git tags). Only custom
regex and GitHub Actions managers are enabled, avoiding duplicate Dockerfile or
Compose detection. Wrapper revisions use a numeric `build` component, so `-1`
is newer than `-0`, rather than a prerelease/compatibility label.

Release sequence:

1. Push the bootstrap project to `main`: CI validates/builds/tests; upver opens
   the first release PR with `2026.10.0-0` and its generated changelog.
2. Merge that PR: the release workflow validates/builds/tests again, publishes
   amd64/arm64 images, then creates git tag `v2026.10.0-0`.
3. Clone or pull `main` on the Docker VM. `make build` builds locally from the
   pinned official Pi-hole Dockerfile image; `make up-local` uses that local
   build. Alternatively `make up` pulls the published wrapper image.
4. When Renovate updates the upstream Dockerfile ARG, upver resets the revision
   to `-0`. Changes with an unchanged upstream increment the revision (`-1`,
   `-2`, ...). Updating the pending release PR recomputes from `main` so it
   does not consume revisions before release. Compose-only changes skip the
   release workflow, preventing Renovate's deployment-pin updates from creating
   an endless sequence of new image releases.

See [first GitHub publication](docs/publish.md) for repository bootstrap.

Inspect automation locally with `make renovate-validate` and
`make renovate-dry-run`. The latter performs dependency extraction without
creating PRs. Pass `RENOVATE_TOKEN` for authenticated GitHub dependency checks;
without it, extraction may report token-required skips and return nonzero.
GitHub App access and the first hosted Renovate run must still
be verified after the repo exists.

References:

- [Official image releases](https://github.com/pi-hole/docker-pi-hole/releases)
- [Docker configuration and secrets](https://docs.pi-hole.net/docker/configuration/)
- [v6 DNS configuration](https://docs.pi-hole.net/ftldns/configfile/)
- [v5-to-v6 migration](https://docs.pi-hole.net/docker/upgrading/v5-v6/)
- [Upstream startup and privilege dropping](https://github.com/pi-hole/docker-pi-hole/blob/2026.10.0/src/start.sh)

## Optional browser access through Caddy

For `https://pihole.home.arpa/admin/`, add the local A record
`pihole.home.arpa -> 192.168.1.202`. With their `docker-compose.proxy.yaml` overlays enabled, Pi-hole and
`image-caddy` join the same external Docker network, `homelab-proxy`, on the
`.202` host. Create that network once before starting this optional integration:

```sh
docker network inspect homelab-proxy >/dev/null 2>&1 || docker network create homelab-proxy
```

The Caddy route is `reverse_proxy pihole-new:80` with `tls internal` in its
local Caddyfile. See the [image-caddy integration guide](https://github.com/andygodish/image-caddy#optional-pi-hole-integration-on-the-same-docker-host) for the route, validation and
application steps. Update both repositories before enabling this route.
Enable the optional network with:

```sh
docker compose -f docker-compose.yaml -f docker-compose.proxy.yaml config --quiet
docker compose -f docker-compose.yaml -f docker-compose.proxy.yaml up -d --no-deps pihole
```

Use the corresponding overlay in `image-caddy` too. `docker compose restart`
alone does not attach an existing container to the new network; `make restart`
recreates Pi-hole using the overlays selected in `.env`. Recreating the
container briefly interrupts DNS and preserves the named data volume and secret.
No image rebuild is required.

The admin host binding stays on `127.0.0.1:8080`; the SSH tunnel remains an
optional recovery path. Normal access uses Caddy's existing LAN ports 80/443.
Devices need working LAN DNS and trust in Caddy's local CA. The work Mac's
managed DNS remains a separate unresolved issue. Caddy can continue serving its
other routes when Pi-hole is stopped; Pi-hole can run independently of Caddy
as long as the external network exists. Neither project removes that network
when brought down. The overlay does not change DNS bindings or forwarding policy.

### Why an optional shared network?

The base `docker-compose.yaml` runs this service independently. Ordinary
`docker compose up -d` or `make up` does not require `homelab-proxy`, a sibling
repository, or the other container. Image builds and image runtime defaults do
not depend on this network. The local DNS domain and upstream policy are
configured separately, as documented above.

Each Compose project normally has its own private default bridge. A container
on one project's default bridge cannot discover the other project's service
through Docker DNS. Also, `127.0.0.1` inside Caddy refers to Caddy itself, not
the Docker host or Pi-hole. The optional shared bridge gives Caddy a stable
Docker name, `pihole-new`, through which it can reach Pi-hole's internal HTTP
port 80. No fixed container IP or additional LAN web port is needed.

This bridge exists only inside one Docker host. It is not a UniFi VLAN, a LAN
DNS zone, or a replacement for Pi-hole's DNS service. Browser requests still
resolve `pihole.home.arpa` to the host's LAN IP and connect to Caddy on 443.
Caddy then makes a separate HTTP request over the bridge to Pi-hole. DNS
queries from LAN clients still use Pi-hole's published host port 53. The
`.202` address and `pihole.home.arpa` name describe this homelab, not required
values for another developer.

The overlay is optional because another deployment may run only one service,
use another reverse proxy, or put the services on different machines. For
separate machines, configure a reachable, appropriately protected backend
address instead; this single-host bridge cannot connect them. A standalone
Pi-hole installation can use its published admin port, and standalone Caddy
can proxy any configured reachable backend.

When this integration is enabled, create `homelab-proxy` once on the Docker
host. `external: true` means the operator owns its lifecycle: neither Compose
project creates or deletes it. The services have no cross-project startup
ordering or `depends_on`. Caddy starts without Pi-hole, but requests to the
Pi-hole route return 502 while the backend is unavailable. Pi-hole continues
serving DNS without Caddy. Only trusted proxy backends should share this
network, since members can reach each other's container ports.

To keep the overlay enabled across ordinary Makefile operations, add this line
once to each project's local `.env` (preserving existing settings):

```dotenv
COMPOSE_FILE=docker-compose.yaml:docker-compose.proxy.yaml
```

Compose reads this setting itself; the Makefiles do not source `.env` as shell
code. Then `make config`, `make up`, `make down`, `make restart`, `make status`,
and `make logs` use the same selection. `make up` and `make restart` create `homelab-proxy` if the
proxy overlay is selected and the network is missing. With no `COMPOSE_FILE`
setting, ordinary startup remains standalone and creates no shared network.
The colon separator applies on Linux/macOS.

After editing Pi-hole's `.env`, use `sudo make restart` to recreate it with the
selected networks while preserving the named volume and password secret. Plan
for a brief DNS interruption. If changing the image tag, run `make pull` first
while DNS is available; restart uses only the cached image. For initial startup,
`make up` uses `--pull missing`, and its privileged-port preflight may require
`sudo make up`. Apply Caddy's configuration through its own repository workflow.

To return to standalone operation, remove the Pi-hole route from Caddy's local
Caddyfile, remove the `COMPOSE_FILE` line in each `.env`, and recreate each
service through its repository workflow (`make restart` for Pi-hole). The external network remains on the host;
remove it separately only when no deployment uses it. Do not use `down -v`.

See [Docker's cross-project networking documentation](https://docs.docker.com/compose/how-tos/networking/#connecting-multiple-compose-projects).

`make up-local` explicitly selects the base and local-image override files for
development; it does not enable the proxy overlay from `.env`.

## Nightly backup

The host-side backup in `scripts/backup.py` does not change the container image.
Deployment settings live in the ignored local `.env`, alongside the Compose
settings. The tracked `.env.example` includes a generic `BACKUP_` block.
The script has no built-in container,
volume, checkout, or NAS source values. Missing or invalid settings fail before
Docker is stopped.
Dependencies are Python 3, Docker, GNU tar/coreutils, Git, `dig` (`dnsutils`),
and the existing NFS client/mount configuration. Docker must use its local
daemon; a remote Docker context is unsupported.

Configure the NFS automount in the host's `/etc/fstab`, substituting your export
and mount path. For example:

```fstab
nas.example.net:/pihole-backups /mnt/pihole-backups nfs rw,nosuid,nodev,noexec,_netdev,nofail,x-systemd.automount,x-systemd.mount-timeout=30s 0 0
```

### Install and check without interrupting DNS

From the checkout on the Docker host:

```bash
# Add/adapt the BACKUP_ block from .env.example in the EXISTING .env.
# Do not overwrite the deployment's existing settings or password secret.
${EDITOR:-vi} .env
sudo make backup-check
sudo make backup-install
sudo /usr/local/sbin/pihole-backup --check
systemd-analyze calendar '*-*-* 03:00:00 America/Denver'
```

Five literal settings are required in `.env`:

| Field | Meaning |
| --- | --- |
| `BACKUP_CONTAINER` | Existing Pi-hole container to stop and start |
| `BACKUP_VOLUME` | Expected Docker volume mounted at `/etc/pihole` |
| `BACKUP_SOURCE` | Exact NFS export reported by `findmnt`; retains the wrong-mount safeguard |
| `BACKUP_DESTINATION` | Absolute NFS mount point where completed sets are written |
| `BACKUP_STAGING` | Absolute private local staging path, outside the NAS mount |

The checkout path is derived from the `.env` location. The backup parser reads
only these variables as data, supporting single/double quotes and inline
comments. It does not execute the file, expand variables/commands, or support
multiline backup values. Unknown/duplicate `BACKUP_` keys and missing/empty
settings fail validation. Unrelated Compose settings are ignored by this parser.

The check reads deployment metadata, checks UDP and TCP resolution, probes NAS
write access, and checks free space. It does not stop or restart Pi-hole.
Installation copies the script and units into root-owned system paths and
generates root-owned `/etc/pihole-backup.json` with mode 0600 from the five
backup variables and inferred checkout path. This installed JSON is generated
state, not another file to maintain; it excludes unrelated `.env` settings.
The installed service reads that snapshot. Direct script invocation defaults
to that path; use `--env-file /absolute/path/.env` to read local settings instead.
Installation does not enable the timer. Re-run installation after updating
the script, units, or local settings; the existing `.env` is not replaced
by a Git pull. The manifest records the effective backup settings for recovery.

For existing installations upgrading from the earlier hardcoded or manually
configured JSON script, add the five variables to `.env`, run
`sudo make backup-check`, reinstall, and check the
installed copy before the next scheduled backup. There is no DNS interruption
for installation or check-only runs. Keep the original working settings when
performing this migration. The example NFS source must be replaced with your
actual export. A legacy checkout `backup.json` is no longer used by the Makefile
and remains ignored by Git. Existing timers need no re-enabling. The schedule
remains in the timer unit; the template uses Denver time.

After checks pass, enable the nightly schedule:

```bash
sudo systemctl enable --now pihole-backup.timer
systemctl list-timers --all pihole-backup.timer
```

This starts the timer, not a backup immediately. The explicit time zone follows
Denver daylight saving time. `Persistent=false` deliberately skips missed
runs instead of catching up during daytime. A skipped or failed daily run can
exceed the desired 24-hour RPO; external monitoring remains necessary.
See [systemd timer semantics](https://manpages.debian.org/trixie/systemd/systemd.timer.5.en.html).

### Capture and verification

The job requires an already-running Pi-hole, validates the exact NFS source
and mount type, and acquires a lock to prevent overlapping backup jobs. It
records the Git commit, dirty-worktree status, running image reference, image
ID and available registry digests. A dirty checkout is recorded, not backed
up: push the intended deployment revision to Git before relying on recovery.
Avoid concurrent deployment changes while a backup runs.

It archives `.env` and `.secrets`, stops Pi-hole with a 30-second grace period,
and creates an uncompressed local volume archive under `/var/lib/pihole-backup`.
The archive operation has a five-minute timeout; size and storage performance
determine actual downtime. A forced-kill exit is rejected. A `finally` handler
attempts to restart the existing container even if stopping or archiving fails.
Graceful termination also runs that handler; power loss or SIGKILL cannot.
The script never removes or recreates the volume and never pulls an image.

After restart, UDP and TCP DNS checks must pass. Compression, archive listing,
and all NAS transfer operations occur after restart. A successful set is stored
directly under `<destination>/<UTC-timestamp>-<unique-suffix>/`, for example
`/mnt/pihole-backups/20261123T100000Z-abcdefgh/`. There is no hostname directory;
the originating hostname is recorded in `manifest.json`:

- `pihole-data.tar.gz`: the stopped `/etc/pihole` volume, with numeric ownership,
  permissions, ACLs and extended attributes preserved by GNU tar.
- `config.tar.gz`: `.env` and `.secrets`, including the password file.
- `manifest.json`: deployment references and elapsed stop-through-DNS-check time.
- `SHA256SUMS`: checksums for the three files above.

Each copied file is flushed and read back for checksum verification before the
remote `.partial` directory is renamed into a completed set. Local staging is
deleted only after successful publication. Failed staging and remote partial
sets remain for investigation. After successful publication, retention keeps the 30 newest recognized
completed backup sets for this source hostname and volume and deletes older
recognized sets. Failed backups skip cleanup. Incomplete, foreign, malformed,
unexpected or symlinked sets are excluded from the count and left untouched.
This check recognizes published sets by name, expected files, manifest and
checksum-list format; it does not rehash every old backup. Counted sets are not
necessarily usable: periodically verify checksums and exercise restoration.
A dry run lists the current count and deletion candidates without stopping
Pi-hole or deleting anything:

```bash
sudo make backup-retention-dry-run
```

A successful manual backup creates a new set and may change that list by one.
Review the preview before starting the backup. Retention counts sets, not days;
manual backups count too. Deletion failures fail the job after the new backup
has been published. Failed local staging and remote partial sets are not
automatically pruned. The lock is local, so use one writer for this source.
Because this is a hard NFS mount, NAS I/O may block beyond the initial mount
timeout. The service has no overall timeout; a blocked transfer keeps the
backup lock, with Pi-hole already restarted. A NAS failure during preflight
leaves DNS running.

During a maintenance window, run the first real backup and inspect it:

```bash
sudo systemctl start --no-block pihole-backup.service
sudo journalctl -fu pihole-backup.service
```

Ctrl-C exits the journal viewer, not the backup. After completion:

```bash
systemctl status pihole-backup.service --no-pager
sudo journalctl -u pihole-backup.service -n 60 --no-pager
```

A successful oneshot service returns to `inactive (dead)` with exit status 0.
Verify `sha256sum -c SHA256SUMS` inside the completed NAS set. Listing an archive
and matching checksums establish transfer integrity, not recoverability.

### Remaining DR work

Before calling this a verified recovery solution:

- Restrict the NAS export and share ACLs to the DNS host and backup administrators;
  archives contain plaintext secrets. NFS transport does not itself provide
  encrypted backup storage. Choose NAS encryption/snapshot protection as needed.
- Exercise a restore into an empty, separate volume on an isolated test instance,
  with the recorded Git revision/image and restored configuration. Preserve
  numeric ownership when extracting as root. Never merge a restore into the
  production volume. Test UDP/TCP DNS, local records, filtering and admin access,
  and measure recovery time (RTO).
- Add external alerts for failed/stale backups, missing scheduled runs, low
  space, and DNS recovery failures. Currently failures are visible only through
  service exit status and the journal; no email/webhook is configured.
- Verify count-based retention and monitor storage, including failed staging and
  partial sets that are excluded from cleanup.
- Provision the second independent resolver, then implement one-way shared
  configuration replication separately. No replication is implemented here.

Run `make backup-test` for isolated safety tests; they do not contact Docker or
the NAS. Production validation still requires the check, first overnight backup,
and isolated restore exercise above.

## Secondary local DNS synchronization

The host-side `scripts/sync-local-dns.py` copies Pi-hole v6 `dns.hosts` and
`dns.cnameRecords` from the newest completed, checksummed primary backup into
an existing secondary. It does not restore the volume, `.env`, credentials,
query history, filtering lists, DHCP or upstream settings. This is one-way
replication, not a backup or automatic client failover. Use a separate retained
backup for recovery. Do not edit either Pi-hole during a run.

The default values are specific to the homelab: read-only NFS mount
`/mnt/pihole-backups` from `192.168.1.55:/pihole.home.arpa`, source hostname
`wayne`, container `pihole-new` and secondary address `192.168.1.63`. The
script's options can override these values for manual use; customize the
service unit for another deployment. It needs Python 3.11 or later, Docker,
`findmnt`, `stat`, and `dig`. No remote Docker context is supported. It checks
that the mount is the expected read-only NFS export, accepts only the newest
completed set younger than 48 hours, checks all backup files and manifest,
requires the source hostname and exact image reference to match, and validates
record syntax. It rejects an empty record set, deletions, address changes and
more than 10 additions unless a reviewed manual apply explicitly permits the
latter three. An invalid newest backup stops the job; it does not silently fall
back to an older one. Checksums do not establish that valid records are correct.

On the secondary, after pulling the version containing these files, run:

```bash
sudo make local-dns-sync-install
sudo /usr/local/sbin/pihole-local-dns-sync
```

The first command installs the script and units without enabling the timer;
the second previews the newest backup and differences. Review the output and
compare the records with the primary UI. Apply additions with:

```bash
sudo /usr/local/sbin/pihole-local-dns-sync --apply --backup PREVIEWED_SET_NAME
```

If the preview shows intended removals, changed addresses or more than ten
additions, review the entire output before a manual run with `--apply --backup PREVIEWED_SET_NAME
--allow-removals`. Never add that override to the timer. The script saves the
previous record lists under `/var/lib/pihole-local-dns-sync/previous.json`,
applies both settings through FTL and checks their configuration and local A,
AAAA and CNAME responses over UDP and TCP. On failure it attempts and checks a
rollback. A power loss, forced termination, or failed rollback may require
manual intervention. Review the output and the secondary UI; test public DNS
and reverse records separately. Only after a successful manual run and UI check:

```bash
sudo systemctl enable --now pihole-local-dns-sync.timer
systemctl list-timers --all pihole-local-dns-sync.timer
sudo systemctl status pihole-local-dns-sync.service --no-pager
```

The timer checks hourly and catches up after downtime. It does not change a
running backup and refuses stale or invalid backups. Reinstall after script or
unit changes. Failures are recorded in the systemd journal; external alerts
are not implemented. A hard NFS mount can block the job and hold its lock.
Verify synchronization freshness independently. An unsuccessful update leaves
the last good state when rollback succeeds, and the secondary should continue
serving DNS while the NAS or primary is unavailable. The DNS validation does not
prove client failover or that the source records are correct.
