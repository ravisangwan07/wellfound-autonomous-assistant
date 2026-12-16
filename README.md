# Wellfound Autonomous Job Assistant

Automated startup job search, Gemini scoring + founder pitch generation, JD-tailored PDF resume upload, and Telegram evening briefing for Wellfound.

## Quick Start
```bash
cd wellfound-autonomous-assistant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
.venv/bin/python -m src.wellfound_worker --login-only
.venv/bin/python -m src.wellfound_worker --dry-run
```
