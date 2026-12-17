# Windows Setup and Dashboard Guide

This runbook covers a local Windows preview, dependency installation, local
dashboard access, and an optional temporary public link. Production
automation in this repository targets Ubuntu. Use DEPLOYMENT_LINUX.md for
production deployment, systemd, backups, and GitHub automatic deploys.

## 1. Install prerequisites

Install Git for Windows and Python 3.11 or later. Verify them in PowerShell.

    git --version
    py -3.11 --version

If PowerShell blocks script execution, allow scripts for this PowerShell
process only.

    Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass

## 2. Clone the repository

Replace REPOSITORY_URL with the Git clone address.

    git clone REPOSITORY_URL ctop-middleware-deploy
    Set-Location .\ctop-middleware-deploy

## 3. Configure local services

Create and edit a local environment file.

    Copy-Item .env.example .env
    notepad .env

Set valid development values for the services you want to test. Keep
credentials out of Git. Copy production secrets to a development computer
only when required and only to a trusted machine.

The managed preview disables the production scheduler and uses the existing
dashboard sign-in behavior.

## 4. Start the dashboard

Run the local launcher.

    .\scripts\preview.ps1

On first run it creates .venv, installs requirements.txt, starts the preview,
waits for /health, and prints the local dashboard URL:

    http://127.0.0.1:8090

Open the link in a browser. Keep the PowerShell window open. Press Ctrl+C to
stop the preview. Logs are under .venv.

If port 8090 is in use, select another port.

    .\scripts\preview.ps1 -Port 8091

Then open http://127.0.0.1:8091.

## 5. Generate a temporary public link

For remote browser access, start the preview with tunnel mode.

    .\scripts\preview.ps1 -Tunnel

This uses Cloudflare Quick Tunnel mode. Anyone with the generated link can
reach the local service while the tunnel is running. See the
[Cloudflare Quick Tunnel documentation](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/).

On first use, this downloads the Cloudflare Tunnel executable into .tools,
starts it, and prints a temporary trycloudflare.com URL. Keep the URL
private, leave PowerShell running while using the dashboard, and press
Ctrl+C to stop both processes. The URL expires when the tunnel stops.

The tunnel exposes the preview to the internet. Use it only with the
dashboard's existing sign-in enabled. Use a DNS name, HTTPS, and a named
Cloudflare Tunnel for a stable production URL.

## 6. Update and verify the checkout

Stop the preview, pull changes, run tests, then restart.

    git pull --ff-only
    .\.venv\Scripts\python.exe -m pytest -q
    .\scripts\preview.ps1

## 7. Troubleshooting

Inspect preview and tunnel logs.

    Get-Content .venv\preview.err.log -Tail 80
    Get-Content .venv\tunnel.err.log -Tail 80
    Invoke-RestMethod http://127.0.0.1:8090/health

If dependencies fail, verify Python is at least 3.11 and rerun the launcher.
If health fails, inspect preview.err.log and verify .env. If tunnel startup
fails, check network access to GitHub and Cloudflare and inspect the tunnel
logs.

## 8. Windows readiness checklist

- Git and Python 3.11 or later are installed.
- Checkout and local .env are configured.
- The preview prints a local URL and /health succeeds.
- Dashboard opens and sign-in works.
- When tunnel mode is used, the temporary link opens remotely and stops working after Ctrl+C.

## 9. Build the production deployment ZIP

On the trusted machine that holds the production `.env`, original
`encryption.key`, and `service-account-key.json`, run:

    .\scripts\package-deploy.ps1

The script validates the required values and service-account JSON, then
creates a timestamped release folder under `release-bundles\` containing one
deployment ZIP and its checksum. The ZIP contains `install.sh`, the app
payload, its internal SHA-256 file, release metadata, `.env`, `encryption.key`,
and `service-account-key.json`; it is intentionally excluded from Git. Firebase
Admin uses the project embedded in the service-account key, so if the local
`.env` has a different `FIREBASE_PROJECT_ID`, the packager sets the bundled
`.env` to the service-account project ID, normalizes `USE_FIREBASE=true`, and
leaves the original `.env` untouched. The service account must have access to
the intended Firebase project. Extract the deployment ZIP directly into an
empty `/opt/ctop-middleware` folder on Ubuntu and run `sudo bash install.sh`.
The installer verifies the payload and creates a Cloudflare Quick Tunnel link.
That public link is temporary and anyone with it can reach the dashboard;
retain the app's existing sign-in controls. Keep the release folder private.
Do not email, commit, or upload the credential bundle to a public location.
