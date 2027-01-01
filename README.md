# AUT Sync

Serverless data synchronization backend for the **AUT Smart Academic Assistant** (Amirkabir University of Technology). This repository automates scraping academic data from the **AUT Portal** and **AUT Courses (Moodle)** using Python and GitHub Actions, pushing structured payloads to an **n8n** workflow for storage, change detection, and Telegram AI Agent interactions.

---

## Architecture Overview

```text
n8n (Schedule Trigger: 08:00 & 17:00 Tehran / AI Agent On-Demand Tools)
   │
   ▼  POST /actions/workflows/{workflow}/dispatches (Fine-grained PAT)
GitHub Actions (Serverless Runner)
   ├── aut_portal_sync.py   (Playwright + Requests)
   └── aut_courses_sync.py  (BeautifulSoup4 + Requests)
   │
   ▼  JSON Payload via Webhook
n8n Pipelines (Memory Diff → Data Tables Upsert → Telegram Notifications)
```

---

## Repository Structure

```text
aut-sync/
├── .github/
│   └── workflows/
│       ├── aut-portal-sync.yml    # GitHub Actions workflow for AUT Portal
│       └── aut-courses-sync.yml   # GitHub Actions workflow for AUT Courses
├── aut_portal_sync.py             # Portal scraper (grades, schedule, exams, notices, transcript)
├── aut_courses_sync.py            # Courses scraper (assignments, deadlines, grades, resources)
└── README.md
```

---

## Workflows

Both workflows are configured exclusively with `workflow_dispatch` (with `concurrency` protection and a 10-minute timeout) to avoid GitHub's built-in cron queue delays and ensure exact execution timing controlled by n8n.

| Workflow | File | Runtime & Dependencies | Trigger Source |
| :--- | :--- | :--- | :--- |
| **AUT Portal Sync** | `.github/workflows/aut-portal-sync.yml` | Python 3.12, `requests`, `playwright` (cached Chromium headless shell) | n8n Schedule (08:00 & 17:00 `Asia/Tehran`) + `refresh_portal` AI tool |
| **AUT Courses Sync** | `.github/workflows/aut-courses-sync.yml` | Python 3.11, `requests`, `beautifulsoup4` | n8n Schedule (08:00 & 17:00 `Asia/Tehran`) + `refresh_courses` AI tool |

---

## Required GitHub Secrets

Configure the following secrets under **Settings → Secrets and variables
