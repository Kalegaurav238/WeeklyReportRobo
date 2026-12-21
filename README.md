# Automated WhatsApp Group Attendance & Work Hours Monitoring System

An enterprise-ready, automated attendance and work hours tracking pipeline built for field training organizations operating across distributed regional locations (e.g., Pune, Lonikand, Karegaon, Phaltan, Wagholi, Kharadi, Delhi).

---

## 🌟 Architecture & High-Level Flow

```mermaid
flowchart TD
    subgraph Field ["1. Field Operations (Distributed Centers)"]
        A["Trainer Arrives (Login)"] --> B["Capture Photo via 'Timestamp Camera' App"]
        C["Trainer Departs (Logout)"] --> D["Capture Photo via 'Timestamp Camera' App"]
        B --> E["Post to WhatsApp Attendance Group<br/>(Image + Caption 'Login'/'In')"]
        D --> F["Post to WhatsApp Attendance Group<br/>(Image + Caption 'Logout'/'Out')"]
    end

    subgraph Ingestion ["2. Ingestion & Webhook Layer"]
        E & F --> G["WhatsApp Provider<br/>(Green-API / Baileys / Cloud API)"]
        G -->|POST JSON Webhook| H["FastAPI Ingestion Endpoint<br/>/api/webhook/whatsapp"]
        H --> I["Group ID Validation & Deduplication"]
        I --> J["Media Downloader (Local Storage)"]
    end

    subgraph Processing ["3. Verification & Reconciliation Layer"]
        J --> K["OCR & Multimodal Vision Engine<br/>(Gemini Vision / GPT-4o-mini / Tesseract)"]
        K --> L["Extract Timestamp, Date & GPS Location"]
        L --> M{"OCR Succeeded?"}
        M -->|Yes| N["Parsed Watermark (Verified)"]
        M -->|No/Unclear| O["Fallback: WhatsApp Message Timestamp<br/>(Flag: ocr_verified = False)"]
        N & O --> P["Attendance Reconciliation Engine"]
        P --> Q["Pair Login & Logout per Trainer per Date"]
        Q --> R["Compute Work Hours = Logout - Login"]
        R --> S[("Database (SQLite / PostgreSQL)<br/>trainers, attendance_logs")]
    end

    subgraph Dispatch ["4. Automated Reporting & Scheduler"]
        T["APScheduler Cron<br/>(Every Saturday at 8:30 PM)"] --> U["Weekly Report Service"]
        U --> V["Fetch Mon-Sat Records"]
        V --> W["Generate Formatted Excel (.xlsx)<br/>KPI Cards, Summary & Detailed Logs"]
        W --> X["SMTP Email Dispatcher"]
        X -->|HTML Executive Summary + .xlsx Attachment| Y["Management & HR Team"]
    end
```

---

## 🏗️ Tech Stack

- **Backend Framework:** Python 3.10+, FastAPI (high-performance asynchronous endpoints).
- **Database ORM:** SQLAlchemy 2.0 (SQLite with Write-Ahead Logging `WAL` mode or PostgreSQL).
- **Task Scheduling:** APScheduler (CRON schedule: every Saturday at 20:30 `Asia/Kolkata`).
- **Computer Vision / OCR:** 
  - **Gemini 2.5 Flash / OpenAI GPT-4o-mini:** Multimodal LLM vision for accurate parsing of noisy timestamp overlays, Indian regional addresses, and timestamps.
  - **Tesseract OCR:** Offline local fallback.
- **Reporting Engine:** openpyxl & pandas (custom formatted workbooks with KPI blocks, conditional formatting, and formulas).
- **Email Delivery:** Python `smtplib` + MIME multipart supporting Gmail App Passwords, SendGrid, and standard SMTP relays.

---

## 📁 Repository Structure

```text
├── config.py                 # Pydantic Settings & environment variables
├── database.py               # Database engine, WAL mode, session factory
├── models.py                 # SQLAlchemy models (Trainer, AttendanceLog, RawWebhookMessage)
├── schemas.py                # Pydantic data schemas & validation
├── main.py                   # FastAPI application routes (Webhook, CRUD, Reports)
├── scheduler.py              # APScheduler Saturday 8:30 PM cron automation
├── seed_data.py              # Initial database seeder for trainers & sample logs
├── test_pipeline.py          # End-to-end pipeline verification test
├── requirements.txt          # Python dependencies
├── Dockerfile                # Production container specification
├── docker-compose.yml        # Docker Compose configuration
├── .env.example              # Environment variables template
└── services/
    ├── whatsapp_service.py   # Multi-provider webhook normalizer & media downloader
    ├── ocr_service.py        # Timestamp Camera OCR & Multimodal Vision parser
    ├── attendance_service.py # Attendance reconciliation & work hours calculator
    ├── report_service.py     # Stylized Excel workbook generator
    └── email_service.py      # HTML email generator & attachment dispatcher
```

---

## 📊 Database Schema

### 1. `trainers`
| Column | Type | Description |
|---|---|---|
| `id` | Integer (PK) | Auto-increment primary key |
| `name` | String(100) | Trainer full name |
| `phone_number` | String(20) | Unique normalized phone number (e.g., `919876543210`) |
| `default_location`| String(100) | Primary school/center (e.g., Lonikand, Karegaon, Delhi) |
| `is_active` | Boolean | Active status flag |
| `created_at` | DateTime | Timestamp of registration |

### 2. `attendance_logs`
| Column | Type | Description |
|---|---|---|
| `id` | Integer (PK) | Auto-increment primary key |
| `trainer_id` | Integer (FK) | Reference to `trainers.id` |
| `date` | Date | Attendance date (Indexed) |
| `login_time` | Time | Verified arrival time |
| `logout_time` | Time | Verified departure time |
| `login_location` | String(255) | Address extracted from Timestamp Camera watermark |
| `logout_location`| String(255) | Address extracted from Timestamp Camera watermark |
| `work_hours` | Float | Actual decimal hours worked (e.g., 8.50) |
| `status` | String(50) | `PRESENT`, `HALF_DAY`, `MISSING_LOGOUT`, `MISSING_LOGIN` |
| `ocr_verified` | Boolean | `True` if extracted from watermark, `False` if fallback |
| `notes` | Text | Audit remarks, multiple check-in notes, corrections |

### 3. `raw_webhook_messages`
Stores immutable incoming payloads for auditability, deduplication, and debugging.

---

## ⚙️ Quick Start & Local Setup

### 1. Clone & Configure Environment
```bash
git clone <repo-url>
cd Weekly_at_report
copy .env.example .env
```
Fill in your configuration details inside `.env`:
- WhatsApp Group ID
- Vision Provider (`gemini`, `openai`, `tesseract`, or `mock`)
- SMTP credentials for automated email dispatch

### 2. Install Dependencies
```bash
python -m venv venv
# Windows:
.\venv\Scripts\activate
# Linux/macOS:
source venv/bin/activate

pip install -r requirements.txt
```

### 3. Seed Database & Test Pipeline
```bash
# Seed initial trainers and sample attendance
python seed_data.py

# Run end-to-end pipeline simulation
python test_pipeline.py
```

### 4. Start the Application Server
```bash
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```
Interactive API documentation will be available at: `http://localhost:8000/docs`.

---

## 📲 WhatsApp Group Monitoring Setup Options

### Option A: Green-API (Recommended for Personal/Existing WhatsApp Groups)
1. Register at [green-api.com](https://green-api.com/).
2. Create an instance and scan the QR code using a secondary phone or WhatsApp bot number.
3. Add the bot number to your Field Attendance WhatsApp Group.
4. Obtain the Group ID (`...-...@g.us`) from Green-API console or `/api/webhook/whatsapp` logs.
5. In Green-API console, configure the Webhook URL:
   `https://your-server-domain.com/api/webhook/whatsapp`
6. Set `WHATSAPP_PROVIDER=green_api`, `GREEN_API_INSTANCE_ID`, and `GREEN_API_TOKEN` in `.env`.

### Option B: Meta WhatsApp Cloud API (Official Business API)
1. Create a Meta Developer App with the **WhatsApp product**.
2. Configure Webhooks:
   - Callback URL: `https://your-server-domain.com/api/webhook/whatsapp`
   - Verify Token: Matches `WHATSAPP_VERIFY_TOKEN` in `.env`
3. Subscribe to the `messages` webhook field.

---

## ⏰ Automated Weekly Schedule

- The background scheduler is powered by APScheduler.
- Trigger expression: `Every Saturday at 20:30 (8:30 PM)` in `Asia/Kolkata` timezone.
- Manual trigger endpoint for testing:
  ```bash
  curl -X POST http://localhost:8000/api/reports/generate \
       -H "Content-Type: application/json" \
       -d '{"send_email": false}'
  ```
- Instant download of current week's Excel report:
  `http://localhost:8000/api/reports/download-latest`
