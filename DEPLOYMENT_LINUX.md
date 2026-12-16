# Linux Deployment Guide

This runbook covers the supported production deployment on Ubuntu 22.04 or
24.04, automatic deployment from GitHub, temporary preview links, and recovery.

Production uses Docker Compose, systemd, and a GitHub Actions self-hosted
runner. The initial release ZIP includes the application and the required
production secret files. Treat that ZIP as a credential bundle. Use the
preview tunnel for development only. For production access, configure DNS
and HTTPS on the nginx reverse proxy.

## 1. Prepare the Ubuntu server

Connect to an Ubuntu 22.04 or 24.04 server using a user with sudo access.
Transfer the release ZIP and its SHA-256 sidecar from the trusted Windows
machine. No individual secret files need to be copied to the server.

    sudo apt-get update
    sudo apt-get update
    sudo apt-get install -y ca-certificates curl unzip python3

Verify the archive before extracting. Replace the filenames below with the
names produced by the Windows packaging command.

    sha256sum -c ctop-middleware-YYYYMMDD-HHMMSS.zip.sha256
    mkdir -p /tmp/ctop-release
    python3 -m zipfile -e ctop-middleware-YYYYMMDD-HHMMSS.zip /tmp/ctop-release
    cd /tmp/ctop-release
    bash scripts/deploy-zip.sh

The installer validates required files, applies restrictive secret-file
permissions, bootstraps Docker and systemd, runs preflight, deploys the
container, and waits for the health endpoint. It installs to
/opt/ctop-middleware by default. To use another location, set DEPLOY_DIR
before running the installer. Do not extract the ZIP into the deployment
directory itself.

The packaging step refuses to create the ZIP if the Firebase project ID in
.env differs from the service-account JSON. Resolve that mismatch on the
trusted Windows machine before packaging. Keep the original encryption key
backed up because replacing it prevents decryption of stored credentials.

    sudo systemctl status ctop-middleware --no-pager
    docker compose ps
    curl --fail --show-error http://127.0.0.1:8090/health

## 4. Configure automatic deployment from GitHub

In the GitHub repository, open Settings, Actions, Runners, then New
self-hosted runner. Generate a registration token. It expires, so run the
following command promptly on Ubuntu.

    cd /opt/ctop-middleware
    sudo env RUNNER_TOKEN='TOKEN' REPO_URL='REPOSITORY_URL' bash scripts/bootstrap-ubuntu.sh --deploy-dir /opt/ctop-middleware --with-runner --skip-start

Replace TOKEN and REPOSITORY_URL with the generated runner token and
repository clone URL. Never commit the runner token.

In GitHub, set the Actions repository variable DEPLOY_DIR to
/opt/ctop-middleware. Configure the production environment protection rules
and require CI checks in branch protection for main.

Push a reviewed change to main.

    git add FILES
    git commit -m "Describe the change"
    git push origin main

GitHub runs lint, formatting checks, tests, and a Docker build. If they pass,
the self-hosted runner overlays the verified application code while retaining
the server's secret files and persistent data, then runs the deployment
script, checks /health and the dashboard route, and attempts automatic
rollback if deployment health checks fail.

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
