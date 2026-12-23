# Outlook Mail Automation

The Windows Admin and Automation clients share one FastAPI service for authentication,
device approval, admin actions, and reporting. The Qt clients and Firefox automation
run on Windows.

## Deploy the API on Vercel

1. Import `genz613/Sanke-` from GitHub, select the **FastAPI** preset, and leave the
   **Root Directory** at the repository root.
2. Set `DATABASE_URL` to a persistent PostgreSQL connection URL and `AUTH_JWT_SECRET`
   to a securely generated random value of at least 32 characters. The database role
   needs permission to create and update the application's schema.
3. Deploy. A request to `/auth/me` without credentials should return HTTP 401 from the API.
4. To create the first administrator, install `requirements-server.txt` locally, set
   `DATABASE_URL` in your terminal using a `postgresql+psycopg://` URL, and run
   `python -m server.create_admin admin@example.com "Admin Name"`. Enter the password
   in the prompt. If an administrator forgets the password, run
   `python -m server.create_admin --reset admin@example.com` the same way.
5. When running from source, point both desktop clients at the deployed HTTPS origin using
   `AUTOMATION_AUTH_URL` or the local `config/auth.json` file with a `url` field. Packaged
   apps ignore both and use only the address given to the packaging script.

A user's new password takes effect only after an administrator approves it under **Password
Requests** in the Admin app. Missing tables and columns are added when the service starts, so
update the service before handing out new desktop builds.

## Run the Windows clients from source

Install `requirements-desktop.txt`, then run `python -m desktop.admin_app` or
`python main.py`. For Outlook automation, supply the local campaign data and Firefox/
GeckoDriver installation. For the Windows packaging script, place `geckodriver.exe`
in `OutLook-Mail-Automation-2/OutLook-Mail-Automation/drivers/` and supply that engine's
local `config/settings.json` and schedule settings.

Build both apps into a new folder with
`python packaging/build_desktop.py --auth-url https://your-server --out dist/new`.
Then `python packaging/build_desktop.py --installer dist/new/Automation` packs Automation into one
`MailAutomation-Setup.exe` for users (needs Inno Setup 6; Admin is left out). It installs per user, and
an update or uninstall keeps the user's schedule, workspace choice and results.

Automation opens in test mode. A live run also needs a verified `consent.json` in the
workspace (see `desktop/consent.py`) and a sending schedule with a daily cap for that day.
