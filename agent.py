# agent.py
import os
import sys
import base64
import json
import logging
import requests
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from googleapiclient.discovery import build
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
import ollama
from dotenv import load_dotenv
import argparse

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / '.env')

SCOPES         = ['https://www.googleapis.com/auth/gmail.modify']
IMPORTANT_LABEL = 'AGENT_IMPORTANT'
CACHE_FILE     = BASE_DIR / 'processed_emails.json'
LAST_RUN_FILE  = BASE_DIR / 'last_run.txt'
LOG_FILE       = BASE_DIR / 'agent.log'

TELEGRAM_TOKEN   = os.getenv('TELEGRAM_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')

MAX_CACHE_RUNS     = 2
MIN_INTERVAL_HOURS = 5

# ── Logging ───────────────────────────────────────────────────────────────────

_handlers: list[logging.Handler] = [
    RotatingFileHandler(LOG_FILE, maxBytes=1 * 1024 * 1024, backupCount=1),
]
if sys.stdout.isatty():
    _handlers.append(logging.StreamHandler())

logging.basicConfig(
    level=logging.INFO,
    handlers=_handlers,
    format='%(asctime)s %(message)s',
    datefmt='%H:%M',
)
log = logging.getLogger(__name__)

# ── Schedule ──────────────────────────────────────────────────────────────────

def check_too_soon() -> bool:
    if LAST_RUN_FILE.exists():
        content = LAST_RUN_FILE.read_text().strip()
        if not content:
            return False
        last = datetime.fromisoformat(content)
        diff = datetime.now() - last
        if diff.total_seconds() < MIN_INTERVAL_HOURS * 3600:
            remaining = MIN_INTERVAL_HOURS - diff.total_seconds() / 3600
            log.info("Last run was %.1fh ago, skipping (next in %.1fh)", diff.total_seconds() / 3600, remaining)
            return True
    return False

def save_last_run() -> None:
    LAST_RUN_FILE.write_text(datetime.now().isoformat())

# ── Cache ─────────────────────────────────────────────────────────────────────

def load_cache() -> list:
    if CACHE_FILE.exists():
        try:
            content = CACHE_FILE.read_text().strip()
            return json.loads(content) if content else []
        except (json.JSONDecodeError, ValueError):
            return []
    return []

def save_cache(cache: list, new_ids: list[str]) -> None:
    updated = (cache + [new_ids])[-MAX_CACHE_RUNS:]
    CACHE_FILE.write_text(json.dumps(updated))

def get_processed_ids(cache: list) -> set[str]:
    return {eid for run in cache for eid in run}

# ── Auth ──────────────────────────────────────────────────────────────────────

def get_gmail_service():
    token_path = BASE_DIR / 'token.json'
    creds_path = BASE_DIR / 'credentials.json'
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(creds_path, SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json())
    return build('gmail', 'v1', credentials=creds)

# ── Gmail helpers ─────────────────────────────────────────────────────────────

def fetch_recent_emails(service, processed_ids: set[str], hours: int = 24, max_results: int = 30) -> list[dict]:
    after = int((datetime.now() - timedelta(hours=hours)).timestamp())
    results = service.users().messages().list(
        userId='me',
        q=f'after:{after} -category:social',
        maxResults=max_results,
    ).execute()

    messages = []
    for msg in results.get('messages', []):
        if msg['id'] in processed_ids:
            continue

        full = service.users().messages().get(
            userId='me', id=msg['id'], format='full'
        ).execute()

        headers = {h['name']: h['value'] for h in full['payload']['headers']}
        body = extract_body(full['payload'])

        messages.append({
            'id': msg['id'],
            'subject': headers.get('Subject', '(no subject)'),
            'from': headers.get('From', ''),
            'date': headers.get('Date', ''),
            'snippet': full.get('snippet', ''),
            'body': body[:4000],
        })
    return messages

def extract_body(payload: dict) -> str:
    if 'parts' in payload:
        for part in payload['parts']:
            if part['mimeType'] == 'text/plain':
                data = part['body'].get('data', '')
                return base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
    data = payload.get('body', {}).get('data', '')
    if data:
        return base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
    return ''

def get_or_create_label(service, name: str) -> str:
    labels = service.users().labels().list(userId='me').execute().get('labels', [])
    for label in labels:
        if label['name'] == name:
            return label['id']
    created = service.users().labels().create(
        userId='me',
        body={'name': name, 'labelListVisibility': 'labelShow', 'messageListVisibility': 'show'},
    ).execute()
    return created['id']

def apply_label(service, msg_id: str, label_id: str) -> None:
    service.users().messages().modify(
        userId='me', id=msg_id,
        body={'addLabelIds': [label_id]},
    ).execute()

# ── Telegram ──────────────────────────────────────────────────────────────────

def send_telegram(message: str) -> None:
    try:
        resp = requests.post(
            f'https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage',
            json={'chat_id': TELEGRAM_CHAT_ID, 'text': message, 'parse_mode': 'Markdown'},
            timeout=10,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        log.warning("Telegram send failed: %s", e)

# ── LLM analysis ─────────────────────────────────────────────────────────────

def analyze_emails(emails: list[dict], retries: int = 3) -> dict:
    email_text = '\n'.join(
        f"--- Email {i + 1} (id: {e['id']}) ---\n"
        f"From: {e['from']}\n"
        f"Subject: {e['subject']}\n"
        f"Date: {e['date']}\n"
        f"Body: {e['body'] or e['snippet']}\n"
        for i, e in enumerate(emails)
    )

    prompt = f"""You are a personal email assistant. Analyze these emails and respond ONLY with valid JSON.

Emails:
{email_text}

Respond with this exact structure:
{{
  "digest": "3-5 sentence high-level summary of what happened in the inbox. Write it as natural prose, not a list. Example: 'Received an invoice from Acme Corp and a delivery notification from a courier. Also received a few promotional emails.'",
  "action_items": [
    {{"email_id": "...", "subject": "...", "action": "what needs to be done", "due": "deadline if mentioned or null"}}
  ],
  "important_ids": ["email_id1", "email_id2"],
  "important_reasons": {{"email_id": "reason it's important"}}
}}

Mark as important: bills, payment deadlines, calendar invites, anything requiring a response within 48h, legal/official documents, delivery notifications.
# Add sender-specific rules here, e.g: "any emails from boss@company.com"
For EVERY action item, prefix the action with the sender name extracted from the From field. Format: "SenderName: action description". Example: "Acme Corp: pay invoice", "Courier: track incoming package". Never write an action item without the sender name prefix.

CRITICAL: Each email is a separate item. Never mix up details between emails. Use only the exact email_id, subject, and body content for each entry.
Do not assign tracking numbers or details from one email to another."""

    for attempt in range(retries):
        response = ollama.chat(
            model='qwen3:14b',
            messages=[{'role': 'user', 'content': prompt}],
            options={'temperature': 0.1},
        )

        raw = response['message']['content'].strip()
        if '<think>' in raw:
            raw = raw[raw.rfind('</think>') + len('</think>'):].strip()

        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            log.info("Invalid JSON on attempt %d, retrying...", attempt + 1)
            time.sleep(2)

    raise ValueError("LLM failed to return valid JSON after 3 attempts")

# ── Main ──────────────────────────────────────────────────────────────────────

def run() -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise EnvironmentError("TELEGRAM_TOKEN and TELEGRAM_CHAT_ID must be set in .env")

    log.info("Fetching emails...")
    service = get_gmail_service()

    cache = load_cache()
    processed_ids = get_processed_ids(cache)
    emails = fetch_recent_emails(service, processed_ids, hours=24)

    if not emails:
        log.info("No new emails since last run.")
        send_telegram("📬 No new emails since last run.")
        return

    log.info("Analyzing %d new emails with qwen3:14b...", len(emails))
    result = analyze_emails(emails)

    log.info("=" * 50)
    log.info("📬 DAILY EMAIL DIGEST")
    log.info("=" * 50)
    log.info(result['digest'])

    if result['action_items']:
        log.info("⚡ ACTION ITEMS")
        for item in result['action_items']:
            due = f" (due: {item['due']})" if item.get('due') else ""
            log.info("  • [%s] %s%s", item['subject'], item['action'], due)

    if result['important_ids']:
        valid_ids = {e['id'] for e in emails}
        important_ids = [eid for eid in result['important_ids'] if eid in valid_ids]
        skipped = set(result['important_ids']) - valid_ids
        if skipped:
            log.warning("LLM returned unknown email IDs (hallucinated), skipping: %s", skipped)
        if important_ids:
            label_id = get_or_create_label(service, IMPORTANT_LABEL)
            log.info("🔴 IMPORTANT (%d emails labeled)", len(important_ids))
            for email_id in important_ids:
                apply_label(service, email_id, label_id)
                reason = result['important_reasons'].get(email_id, '')
                subject = next((e['subject'] for e in emails if e['id'] == email_id), email_id)
                log.info("  • %s: %s", subject, reason)

    save_cache(cache, [e['id'] for e in emails])

    msg = f"📬 *Email Digest*\n\n{result['digest']}"
    if result['action_items']:
        msg += "\n\n⚡ *Action Items*"
        for item in result['action_items']:
            due = f" _(due: {item['due']})_" if item.get('due') else ""
            msg += f"\n• {item['action']}{due}"
    if result['important_ids']:
        msg += f"\n\n🔴 *Important:* {len(result['important_ids'])} emails labeled in Gmail"
    send_telegram(msg)

    log.info("✅ Done")


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--scheduled', action='store_true')
    args = parser.parse_args()

    try:
        if not args.scheduled and check_too_soon():
            exit(0)
        run()
        save_last_run()
    except Exception as e:
        send_telegram(f"❌ Email agent crashed: {str(e)}")
        raise
