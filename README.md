# UDAAN HUB — Real-Time Desktop & iOS Conference Control

A modern, real-time conference administration app for **UDAAN : HIGH FIVE**, built to run as a native Windows Desktop App while syncing live across iOS (iPhone / iPad) and web clients.

## What works
- **Modern Minimal SaaS UI** with glassmorphic Light mode + Dark mode toggle
- **Native Windows Desktop App** (`pywebview` Edge WebView2 window) with automatic local + LAN/Remote server
- **Real-time synchronization** via Server-Sent Events (SSE) across Desktop, iOS devices, and background Google Forms sync
- **iOS PWA & Remote Access**:
  - Built-in pairing QR code + LAN Wi-Fi URLs under **iOS, Remote & Backup**
  - Remote HTTPS tunnel support (`cloudflared` / `ngrok` quick tunnel launcher or custom HTTPS base URL)
  - iOS Safari **Add to Home Screen** support (`manifest.webmanifest`, Apple Touch icons, safe-area bottom tab navigation)
- **Registration & Payment Review**:
  - Add, edit, search, filter, and delete registrations (with local or Google Drive proof previews)
  - Split-pane Payment Review with optional Tesseract OCR, duplicate UTR detection, internal notes, and approval email trigger
  - Slab pricing & open/closed management with optional Pending-TBD backfill
- **Live Check-In Desk & Entry Passes**:
  - Rapid gate check-in & undo check-in, camera QR scanner (when opened over HTTPS/localhost), printable Entry Passes, and Room/Transport logistics
- **CSV Export, Full ZIP Backup, and Announcements**

## Run on Windows 10/11 (3 Modes)
1. **Desktop App with Minimize-to-Tray (`run_windows.bat`):**
   - Double-click `run_windows.bat` to open the native Desktop window and start the real-time iOS server + Cloudflare tunnel support.
   - Clicking `X` minimizes UDAAN HUB to the **Windows System Tray** (by the clock) so iOS devices and the HTTPS tunnel keep running in the background. Double-click the tray icon to reopen, or right-click → **Quit Completely** to stop.
2. **Headless Background Server (`run_server.bat`):**
   - Double-click `run_server.bat` (or run `python app.py --server`) to run the server without opening a desktop window.
3. **24/7 Always-On Cloud + Cloud Desktop (`render.yaml` / `Dockerfile` / `run_cloud_desktop.bat`):**
   - Deploy this repo to **Render**, **Railway**, or any **Docker** host so iOS works 24/7 even when your Windows PC is completely turned off.
   - Use **iOS, Remote & Backup → Download Full Backup (.zip)** on Windows and **Restore backup** on your cloud URL to migrate all registrations, settings, and uploads in one click.
   - Then double-click `run_cloud_desktop.bat` (or run `python app.py --remote https://your-cloud-url`) on Windows to open your Desktop App connected directly to your 24/7 cloud database.

First-run login: `admin` / `Udaan@123`. Change your password immediately under **iOS, Remote & Backup**.

## Cloud Deployment Quick Start (100% Free Render + Neon / Docker)
- **100% Free Render + Neon Postgres (`$0/mo`, no credit card)**:
  1. Create a free PostgreSQL database at [neon.tech](https://neon.tech) and copy its `DATABASE_URL`.
  2. Connect this repository on Render using `render.yaml` (`plan: free`) and paste `DATABASE_URL` + `UDAAN_ADMIN_PASSWORD`.
  3. All registrations, settings, and uploaded proof files are saved in Neon Postgres so nothing is lost when Render Free sleeps or redeploys.
- **Docker / VPS**:
  ```bash
  docker build -t udaan-hub .
  docker run -d -p 5000:5000 -v udaan_data:/data -e UDAAN_SECRET_KEY=change-this-secret udaan-hub
  ```

## Project Structure
- `app.py` — Flask app factory, Gunicorn/local auto-sync, Desktop (`pywebview`) + System Tray, and `--remote` Cloud launcher
- `udaan_hub/` — Modular backend (`config.py`, `db.py`, `realtime.py`, `services.py`, `assets.py`, `tray.py`, `routes.py`)
- `templates/` — Responsive Jinja2 templates for Desktop & iOS
- `static/` — CSS design system (`css/app.css`), SSE frontend runtime (`js/app.js`), PWA manifest/service worker, and generated app icons
- `tests/` — Automated unit & HTTP/SSE integration tests (`python -m unittest discover -s tests`)

## Data and backups
- Local database: `udaan_hub.db` (or `$UDAAN_DATA_DIR/udaan_hub.db` in cloud deployments), running in SQLite WAL mode.
- Uploaded proofs: `uploads/`.
- Use **iOS, Remote & Backup → Download Full Backup (.zip)** and **Restore backup** to back up or migrate data.

## Important security notes
- Change the default `admin` password under **iOS, Remote & Backup** before enabling remote tunnels or cloud hosting.
- Set `UDAAN_ADMIN_USER`, `UDAAN_ADMIN_PASSWORD`, and `UDAAN_SECRET_KEY` environment variables before initial setup on a new cloud host.
- Registration categories with TBD prices cannot be used for new manual registrations until a price is set in **Slab pricing**.

\n## Google Forms sync + payment-confirmation email\n\nThis build supports your existing Google Form response Sheet. The importer recognizes the columns in the supplied OG Gang export: `Timestamp`, `Email`, `Full Name`, `Mobile Number`, `Home Club`, `Zone`, `Food`, `Slab Type`, `Payment Screenshot`, and `Id Proof ( Aadhar Card or Driving License)`.\n\n### Required email setup\nThe supplied OG Gang CSV has nine rows and the `Email` column is blank for all nine. In the existing Google Form, enable **Collect email addresses** or add a required email question. Test a submission and confirm the response Sheet has a populated Email column.\n\n### Install Apps Script\n1. Open the Google Sheet linked to your existing form.\n2. Choose Extensions → Apps Script.\n3. Copy the contents of `static/google_apps_script.gs` into the editor.\n4. Replace `REPLACE_WITH_A_LONG_RANDOM_SECRET` with a long private token.\n5. Save. In the Apps Script function selector, choose `authorizeServices` and click Run. Approve the Google permissions for reading the spreadsheet and sending email.\n6. Then Deploy → New deployment → Web app. Choose Execute as: Me and access: Anyone. The script checks the secret token on each request; keep the URL and token private.\n6. Copy the `/exec` URL. In UDAAN HUB → Google Sync, save the URL and same token.\n7. Click Sync Google Sheets now to import new rows. Existing sheet rows are skipped by row number.\n\n### Email behavior\nForm submission imports a participant with payment status Pending. No email is sent at submission. When an admin approves the payment in UDAAN HUB, the app asks Apps Script to send the final confirmation email. If the email field is blank or Apps Script is not configured, the payment is still approved and a warning is displayed.\n\n### Local-mode limitation\nBecause this version runs on your laptop at `127.0.0.1`, Google cannot push rows directly to it. After you configure Google Sync, the app checks for new rows about once per minute while the local Flask process is running. You can also click the Sync button. If the laptop/app is off, syncing pauses and resumes when you restart it.\n\nGoogle Drive upload links still require the admin's Google account to have permission to view the uploaded files. The integration imports the links; it does not bypass Drive permissions.\n

## Data flow: Google Form → Google Sheet → UDAAN HUB database

1. Google Forms natively writes submitted responses to its linked Google Sheet.
2. The bound Google Apps Script bridge exposes the response rows to UDAAN HUB using a private token.
3. UDAAN HUB imports new rows into its local `udaan_hub.db` SQLite database. The Google Sheet row number is used to prevent importing the same row twice.
4. Payment proof and ID proof URLs are retained as Google Drive links. The admin Google account must have permission to open those files.
5. Payment method from the Google Form is stored in the UDAAN HUB database and shown in the registrations and payment review screens.

Expected response headings include: `Timestamp`, `Email` or `Email Address`, `Full Name`, `Mobile Number`, `Home Club`, `Zone`, `Food`, `Slab Type`, `Payment Method`, `Payment Screenshot`, and `ID Proof ...`. The importer accepts header variants containing those key words.


## Multi-form slab setup (current UDAAN workflow)

UDAAN uses a separate Google Form and response Sheet for each slab. Therefore:
- Do NOT add a `Slab Type` question. The slab is assigned by which source connection is used.
- Do NOT add a `Payment Method` question. Participants upload their payment screenshot; the team checks the transaction manually.
- Keep Google Forms' automatic email collection enabled, and remove the separate manual Email Address question.
- The response Sheet may retain the old duplicate Email Address heading from earlier responses. The importer checks duplicate email columns in order and uses the first non-empty cell.

### Connect the four form response Sheets
The Google Sync page now has four connection cards: OG Gang, Slab 1, Slab 2 and Couple.
For each form's linked response Sheet, install the same `static/google_apps_script.gs`, use a private token, run `authorizeServices`, and deploy as a Web App. Paste each deployment URL and token into its matching slab card. You can connect only the current slab first and add the other forms later.
When you click Sync All Connected Forms, each participant is assigned to the slab belonging to that form connection. Registration amount is taken from the corresponding slab configuration in UDAAN HUB.

## UDAAN visual refresh + payment review (updated)
- The admin interface now uses the supplied UDAAN : HIGH FIVE logo and a responsive burgundy, cream and gold visual system.
- Payment Review displays expected slab amount, OCR-detected amount, mismatch state, payment proof, ID proof, internal review notes and admin approval controls.
- OCR is advisory only. An amount match never marks a payment as received. The admin must independently verify the transaction before approving.
- OCR runs on locally uploaded image files only. Google Drive proof URLs are still opened in Drive; automatic authenticated downloading of those files is not implemented in this build. For a Drive-hosted screenshot, download it from Drive and upload a local copy through the registration edit screen before using OCR.
- Install the Tesseract OCR engine separately on Windows and ensure `tesseract.exe` is on PATH. Python packages are installed from `requirements.txt`. If Tesseract is unavailable, manual review remains available.
- New database fields (`ocr_amount`, `ocr_reference`, `ocr_status`, `review_note`) are added automatically when the app starts. Existing registrations are retained.

## Updating an existing installation safely
1. Stop UDAAN HUB with Ctrl+C in its terminal.
2. Make a backup copy of `udaan_hub.db` and the entire `uploads` folder.
3. Extract this updated project to a separate temporary folder first.
4. Copy the updated `app.py`, the full `templates` folder, and `static/udaan-logo.png` plus `static/google_apps_script.gs` into your existing project, replacing those code files only.
5. Do NOT replace or delete your existing `udaan_hub.db`, `uploads` folder, `.venv`, or your saved Google Apps Script URL/token settings.
6. In the existing project terminal, activate `.venv` and run `pip install -r requirements.txt`, then start with `python app.py` (or your existing run script).
7. Open `http://127.0.0.1:5000` and check Dashboard, Registrations, Google Sync and Payment Review.
