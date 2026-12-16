# GEMINI.md — Wellfound Assistant Rules
1. Always use `google-genai` SDK (`from google import genai`, `from google.genai import types`) with Pydantic JSON outputs.
2. Never automate username/password login or bypass CAPTCHAs/anti-bot checks; reuse `./data/chrome_profile` from `--login-only`.
3. Generate JD-tailored resumes via `../career-ops-assistant/resume_cli.py` and keep cover notes grounded in `profile.json`.
4. Never commit `.env`, `profile.json`, `*.pdf`, `.venv/`, or `data/`.
