# Gmail IMAP Import Worker

Robust IMAP → Gmail synchronization worker.

This project continuously:

- Fetches emails from external IMAP accounts (Free, Orange/Wanadoo, OVH, etc.)
- Imports them into a Gmail account via Gmail API
- Applies a custom Gmail label per source account
- Archives messages directly (no INBOX label)
- Marks them as **unread**
- Deletes messages from the source IMAP account **only after successful Gmail import**
- Ensures no data loss using local spooling and retry logic

---

## ✨ Features

- ✅ No email loss (delete-after-ack)
- ✅ Retry with exponential backoff
- ✅ Local spool for crash safety
- ✅ Deduplication via Message-ID
- ✅ Automatic Gmail token refresh
- ✅ Multiple workers supported in one container
- ✅ No local database growth (no SQLite history accumulation)

---

## 🏗 Architecture

---

## 📦 Requirements

- Docker
- Gmail account
- Google Cloud project with Gmail API enabled

---

## 🔐 Google Cloud Setup

1. Go to Google Cloud Console
2. Create a project
3. Enable **Gmail API**
4. Create an OAuth Client ID
   - Type: **Desktop application**
5. Configure OAuth Consent Screen
   - Set to **Production**
   - Add required information
6. Download `credentials.json`

---

## 🔑 Generate OAuth Token

On your local machine:

```bash
pip install google-auth google-auth-oauthlib
python auth_local.py
```

This generates:

```token.json```

Copy it to your NAS:

```
scp token.json user@nas:/volume1/docker/gmail-imap-import/data/<profile>/token.json
```


