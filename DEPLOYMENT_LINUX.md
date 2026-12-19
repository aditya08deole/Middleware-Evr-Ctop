# Linux Deployment Guide

This runbook covers one-command installation on Ubuntu 22.04 or 24.04,
Cloudflare Quick Tunnel access, two-server deployment, and recovery.

The release ZIP is a private credential bundle. It contains the installer,
application payload, and payload checksum in one file. The installer deploys
the app under `/opt/ctop-middleware`, installs Docker and Cloudflare Tunnel,
starts the services, and prints a temporary public link. Keep the bundle
private and transfer it only to the intended server.

## 1. Prepare the Ubuntu server

Connect to an Ubuntu 22.04 or 24.04 server using a normal user with sudo
access. The package is created in one release folder on Windows.

From Windows PowerShell, transfer the release ZIP and its checksum together:

    scp "C:\path\release-bundles\ctop-middleware-YYYYMMDD-HHMMSS\ctop-middleware-YYYYMMDD-HHMMSS.zip" "C:\path\release-bundles\ctop-middleware-YYYYMMDD-HHMMSS\ctop-middleware-YYYYMMDD-HHMMSS.zip.sha256" USER@SERVER:/tmp/

On Ubuntu, extract the bundle into the permanent application folder. It must
be empty for a first installation:

    sudo install -d -o "$USER" -g "$(id -gn)" /opt/ctop-middleware
    python3 -m zipfile -e /tmp/ctop-middleware-YYYYMMDD-HHMMSS.zip /opt/ctop-middleware

Then run the single install command from that folder:

    cd /opt/ctop-middleware && sudo bash install.sh

It verifies the payload checksum, detects the server and OS, installs Docker
and cloudflared, applies secret permissions, starts the app and tunnel, waits
for health and a Quick Tunnel link, then prints the link. It saves the current
link in `/opt/ctop-middleware/public-url`. The server's IP is reported when
available; Cloudflare Tunnel uses an outbound connection, so a public IP is
not required.

The installer refuses to replace an existing deployment. Use the GitHub
deployment workflow for updates so server secrets and persistent data remain.
The generated Quick Tunnel URL is temporary and can change after a restart;
Cloudflare lists Quick Tunnels as a development/testing option without an
uptime guarantee. Anyone who obtains the link can reach the dashboard, subject
to the app's own sign-in controls. See the
[Quick Tunnel documentation](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/).
Each server gets its own temporary URL; Quick Tunnel does not create one
shared hostname or failover link for both servers.

The Windows packager includes `.env`, `encryption.key`, and
`service-account-key.json`. If the local `.env` project ID differs, it writes
the service-account project ID into the bundled `.env` without changing the
original file. Firebase access still requires that service account to have
permission to the intended project. Keep the original encryption key backed
up because replacing it prevents decryption of stored credentials.

    sudo systemctl status ctop-middleware ctop-cloudflare-tunnel --no-pager
    cd /opt/ctop-middleware && docker compose ps
    cat /opt/ctop-middleware/public-url

## 4. Configure automatic deployment from GitHub

The deployment workflow uses two separate self-hosted runner labels so one
verified commit can deploy to two servers in parallel. Register one runner on
each server in GitHub Settings → Actions → Runners. Use `evara-middleware` on
the first server and `evara-middleware-2` on the second. Each registration
token expires; create and use it during runner setup.

    cd /opt/ctop-middleware
    sudo env RUNNER_TOKEN='TOKEN' REPO_URL='REPOSITORY_URL' RUNNER_LABEL='evara-middleware' bash scripts/bootstrap-ubuntu.sh --deploy-dir /opt/ctop-middleware --with-runner --skip-start

On server 2, use `RUNNER_LABEL='evara-middleware-2'`. Replace the token and
repository URL with your values. Never commit the runner token.

In GitHub, set the Actions repository variable DEPLOY_DIR to
/opt/ctop-middleware. Configure the production environment protection rules
and require CI checks in branch protection for main. The Ubuntu bootstrap
installs Python 3, used by the standard-library release synchronizer to
snapshot and restore application files while retaining secrets and data.

Push a reviewed change to main.

    git add FILES
    git commit -m "Describe the change"
    git push origin main

Keep both self-hosted runners online for each rollout. GitHub schedules each
matrix job only on a runner with its matching label. If one runner is offline,
that target remains queued and GitHub cannot run rollback commands on an
unreachable host. The other target may already have started; the workflow
coordinates rollback when a deployment failure is reported. Restore the
runner connection and rerun or wait for the next scheduled reconciliation.

The deployment workflow waits for the complete CI workflow to succeed, checks
out that exact commit on both servers, and deploys it through a source-and-image
rollback gate. A GitHub scheduled workflow checks `main`
every 15 minutes and consults CI for that exact SHA, so it can reconcile a
missed event without bypassing failed checks. It skips an already-deployed
SHA and refuses to redeploy a SHA that previously failed and rolled back.
Fix the issue and push a new commit; that SHA can deploy after CI succeeds.
A deliberate manual workflow dispatch can explicitly retry a failed SHA.

Before deployment, the runner confirms the candidate is still the latest
`main` commit. It snapshots the application files while preserving `.env`,
`encryption.key`, Firebase credentials, `instance/`, backups, and deployment
state. A failed source sync, preflight, image build, startup, or health check
restores the previous source tree and image, then verifies the previous
health endpoint and dashboard route. Before a release is marked stable, the
deploy requires a running telemetry worker or a standby server that can verify
another worker owns the shared Firestore lease. The active server also waits
up to 180 seconds for at least one enabled device to have a verified online
or offline status. If all configured devices are disabled, device telemetry
is optional. Set `TELEMETRY_READY_TIMEOUT` to change the wait period.

Every server loads the same Firestore device mappings and CTOP destinations.
A server refreshes them before it takes over and every 120 seconds while it
sends. Set `DELIVERY_CONFIG_REFRESH_SECONDS` in `.env` to tune that interval
(minimum 60 seconds). Use the service account and encryption key for the same
Firestore deployment on every server. Keep each server's `instance/` directory
persistent and separate. Its MQTT client ID survives restarts without colliding
with clients on other hosts. Stop an active localhost forwarding process when
you want a deployed server to take over the shared worker lease.

The failed SHA is recorded in
`.deploy-state/failed-<sha>` so scheduled runs do not retry it repeatedly. A
release is marked current only after the deployment checks pass.

If the server has no previous stable image (for example, a failed first
install), the candidate is stopped and `.deploy-state/blocked-start` prevents
systemd or `make up` from starting unverified source. A newer CI-approved SHA
can still deploy; a successful release clears that guard.

If rollback itself cannot restore the prior source or health, deployment stops
and creates `.deploy-state/needs-manual-recovery`. New automatic releases are
blocked until an operator restores the saved source snapshot, confirms the
previous release is healthy, and clears that marker. The source-only snapshot
is stored beside the deployment directory in `<DEPLOY_DIR>.rollback/`; it
does not contain the server secret files or runtime data.

For manual recovery, inspect the marker to find the retained snapshot, restore
its source tree, start the recorded previous image, and verify both routes:

    cd /opt/ctop-middleware
    cat .deploy-state/needs-manual-recovery
    SNAPSHOT='/opt/ctop-middleware.rollback/<snapshot-from-marker>'
    python3 "$SNAPSHOT/scripts/sync_deployment_tree.py" "$SNAPSHOT" /opt/ctop-middleware
    if [ -s .deploy-state/current-tag ]; then
      IMAGE_TAG="$(cat .deploy-state/current-tag)" docker compose up -d --remove-orphans
      curl --fail --show-error http://127.0.0.1:8090/health
      curl --fail --show-error --location http://127.0.0.1:8090/
      rm .deploy-state/needs-manual-recovery .deploy-state/blocked-start
    else
      docker compose down --remove-orphans
      rm .deploy-state/needs-manual-recovery
      # Keep blocked-start: no known-good image exists to start. A new
      # CI-approved commit can deploy and will clear this marker on success.
    fi

When a previous image exists, clear the markers only after both checks
succeed. If no previous image exists, keep `blocked-start` and leave the
service stopped; the next scheduled run can deploy the latest commit whose
CI has passed.

Monitor deployments in GitHub Actions or on the server.

    cd /opt/ctop-middleware
    sudo journalctl -u ctop-middleware -f
    docker compose logs -f --tail=100 middleware
    make status

## 5. Deploy manually or roll back

Use the same deployment process from the server.

    cd /opt/ctop-middleware
    make deploy

To restore the previous recorded image:

    make rollback
    make rollback-list

## 6. Access the production dashboard

The Compose stack exposes nginx on port 80. On a reachable network, open
http://SERVER_ADDRESS/ in a browser. For internet access, point DNS to the
server, configure TLS certificates in nginx, enable the HTTPS listener in
docker-compose.yml, and open the required firewall ports. Do not use an
ephemeral preview tunnel as a production domain.

## 7. Start a Linux preview and create a temporary link

For local preview on minimal Ubuntu, install Python 3.11 or later, venv, pip,
and curl.

    sudo apt-get update
    sudo apt-get install -y python3 python3-venv python3-pip curl make

From a development checkout, configure a local .env with valid development
service settings. Start a local dashboard.

    cd REPOSITORY_DIRECTORY
    make preview

The command creates .venv, installs Python dependencies, starts the preview,
waits for /health, and prints http://127.0.0.1:8090.

To create a temporary public link:

    make preview-tunnel

This is Cloudflare's temporary Quick Tunnel mode and does not require an
account or domain. Anyone with the generated URL can access the local
service while the tunnel runs. See the
[Cloudflare Quick Tunnel documentation](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/).

On first use, this downloads Cloudflare Tunnel into .tools, starts the tunnel,
waits for a trycloudflare.com link, and prints it. Keep the link private.
Press Ctrl+C to stop both processes. The link expires when the process ends.
For a persistent public address, configure a named Cloudflare Tunnel with an
account, DNS, and access policy.

## 8. Backups and recovery

Check timers and application state.

    make status
    make health
    sudo systemctl status ctop-backup.timer ctop-watchdog.timer --no-pager

Run and inspect a backup.

    make backup
    ls -lh backups/
    tar -tzf backups/ctop-backup-TIMESTAMP.tar.gz

Copy backups to separate storage. A backup kept only on the production disk
cannot recover that disk.

If the service fails, inspect preflight, container state, logs, and health.

    bash scripts/preflight.sh
    docker compose ps
    docker compose logs --tail=150 middleware
    curl -i http://127.0.0.1:8090/health

If a release is healthy but behaves incorrectly, roll back with make rollback
and investigate before redeploying.

## 9. Linux readiness checklist

- Ubuntu 22.04 or 24.04 and Git access are ready.
- A validated deployment ZIP was installed; the original encryption key is backed up securely.
- Preflight passes and instance/ is writable by the container user.
- Middleware is healthy and nginx serves the dashboard.
- Runner, DEPLOY_DIR, production environment, and main branch protection are configured.
- A test commit completes CI and automatic deployment.
- Backup and watchdog timers are active and backups are copied off-host.
