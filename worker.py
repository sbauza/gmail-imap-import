import os
import time
import json
import ssl
import random
import base64
import hashlib
import datetime
import email
import imaplib
import socket
from typing import Dict, Optional, Tuple

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError


# =========================
# CONFIG (ENV + DEFAULTS)
# =========================

DATA_ROOT = "/data/data"
SPOOL_ROOT = os.path.join(DATA_ROOT, "spool")
LOG_PATH = os.path.join(DATA_ROOT, "logs", "worker.log")
METRICS_PATH = os.path.join(DATA_ROOT, "logs", "metrics.json")

POLL_SECONDS = int(os.getenv("POLL", "60"))

# Rate limit imports to Gmail (imports/sec). 6-10 is usually comfortable.
GMAIL_RATE = float(os.getenv("GMAIL_RATE", "8"))

# How many messages max to process per poll per account (prevents long loops)
BATCH_LIMIT = int(os.getenv("BATCH_LIMIT", "500"))

# Gmail OAuth token path
TOKEN_PATH = "/data/token.json"
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]

# IMAP timeouts / retries
IMAP_TIMEOUT_SECONDS = int(os.getenv("IMAP_TIMEOUT_SECONDS", "25"))
IMAP_CONNECT_RETRIES = int(os.getenv("IMAP_CONNECT_RETRIES", "3"))

# Exponential backoff cap in seconds (per message)
BACKOFF_CAP = int(os.getenv("BACKOFF_CAP", "3600"))

# When cleaning IMAP, do we expunge? Yes.
DO_EXPUNGE = True

# Accounts: edit here or pass via env and parse JSON if you prefer.
ACCOUNTS = [
    {
        "name": "free",
        "imap_host": "imap.free.fr",
        "imap_user": os.getenv("FREE_USER", ""),
        "imap_pass": os.getenv("FREE_PASS", ""),
        "gmail_label_name": "sbauza@free.fr",
    },
    {
        "name": "orange",
        "imap_host": "imap.wanadoo.fr",
        "imap_user": os.getenv("ORANGE_USER", ""),
        "imap_pass": os.getenv("ORANGE_PASS", ""),
        "gmail_label_name": "sbauza@wanadoo.fr",
    },
    {
        "name": "ovh",
        "imap_host": "ssl0.ovh.net",
        "imap_user": os.getenv("OVH_USER", ""),
        "imap_pass": os.getenv("OVH_PASS", ""),
        "gmail_label_name": "sylvain@bauza.org",
    },
]


# =========================
# UTILITIES
# =========================

def ensure_dirs():
    os.makedirs(os.path.join(DATA_ROOT, "logs"), exist_ok=True)
    os.makedirs(SPOOL_ROOT, exist_ok=True)
    for acc in ACCOUNTS:
        os.makedirs(os.path.join(SPOOL_ROOT, acc["name"]), exist_ok=True)

def now_ts() -> float:
    return time.time()

def iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")

def log(msg: str):
    line = f"{iso_now()} {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def load_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def save_json(path: str, obj: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()

def sanitize_msgid(msgid: str) -> str:
    # Gmail query rfc822msgid: expects the raw Message-ID without angle brackets sometimes,
    # but Gmail is usually forgiving. We'll strip <> and quotes.
    x = msgid.strip().strip("<>").strip()
    x = x.strip('"')
    return x

def jitter(seconds: float) -> float:
    return seconds * (0.5 + random.random() * 0.5)  # 0.5x..1.0x

def backoff_seconds(attempts: int) -> int:
    # attempts: 1,2,3...
    base = min(BACKOFF_CAP, 2 ** min(20, attempts))  # cap exponent
    return int(jitter(base))

def spool_dir(account_name: str, uid: str) -> str:
    return os.path.join(SPOOL_ROOT, account_name, uid)

def meta_path(account_name: str, uid: str) -> str:
    return os.path.join(spool_dir(account_name, uid), "meta.json")

def eml_path(account_name: str, uid: str) -> str:
    return os.path.join(spool_dir(account_name, uid), "raw.eml")

def metrics_write(metrics: dict):
    tmp = METRICS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(metrics, f, ensure_ascii=False, indent=2)
    os.replace(tmp, METRICS_PATH)

def file_exists(path: str) -> bool:
    try:
        return os.path.exists(path)
    except Exception:
        return False


# =========================
# RATE LIMITER
# =========================

class RateLimiter:
    def __init__(self, rate_per_sec: float):
        self.rate = max(0.1, rate_per_sec)
        self.min_interval = 1.0 / self.rate
        self._last = 0.0

    def wait(self):
        t = now_ts()
        delta = t - self._last
        if delta < self.min_interval:
            time.sleep(self.min_interval - delta)
        self._last = now_ts()


# =========================
# GMAIL CLIENT
# =========================

def gmail_service():
    creds = Credentials.from_authorized_user_file(TOKEN_PATH, scopes=SCOPES)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)

def gmail_label_ids(svc) -> Dict[str, str]:
    res = svc.users().labels().list(userId="me").execute()
    out = {}
    for lab in res.get("labels", []):
        out[lab["name"]] = lab["id"]
    return out

def gmail_message_exists_by_id(svc, gmail_id: str) -> bool:
    try:
        svc.users().messages().get(userId="me", id=gmail_id, format="metadata").execute()
        return True
    except HttpError as e:
        if e.resp.status == 404:
            return False
        raise

def gmail_find_by_rfc822msgid(svc, msgid: str) -> Optional[str]:
    # Returns a Gmail message id if found
    q = f"rfc822msgid:{sanitize_msgid(msgid)}"
    res = svc.users().messages().list(userId="me", q=q, maxResults=1).execute()
    msgs = res.get("messages", [])
    if msgs:
        return msgs[0]["id"]
    return None

def gmail_import(svc, raw_bytes: bytes, label_ids: Tuple[str, str]) -> str:
    raw_b64 = base64.urlsafe_b64encode(raw_bytes).decode("utf-8")
    resp = svc.users().messages().import_(
        userId="me",
        body={"raw": raw_b64, "labelIds": list(label_ids)},
        internalDateSource="dateHeader",
        # IMPORTANT: on NE met PAS neverMarkSpam=True -> Gmail gère le spam normalement
    ).execute()
    return resp["id"]


# =========================
# IMAP CLIENT (HARDENED)
# =========================

def imap_connect(host: str, user: str, password: str) -> imaplib.IMAP4_SSL:
    # Apply socket default timeout
    socket.setdefaulttimeout(IMAP_TIMEOUT_SECONDS)

    context = ssl.create_default_context()
    last_err = None
    for attempt in range(1, IMAP_CONNECT_RETRIES + 1):
        try:
            m = imaplib.IMAP4_SSL(host, ssl_context=context)
            m.login(user, password)
            return m
        except Exception as e:
            last_err = e
            log(f"IMAP connect failed host={host} attempt={attempt}/{IMAP_CONNECT_RETRIES} err={type(e).__name__}: {e}")
            time.sleep(min(10, attempt * 2))
    raise RuntimeError(f"IMAP connect failed after retries: {host}: {last_err}")

def imap_select_inbox(m: imaplib.IMAP4_SSL):
    typ, _ = m.select("INBOX")
    if typ != "OK":
        raise RuntimeError("IMAP select INBOX failed")

def imap_list_uids(m: imaplib.IMAP4_SSL) -> list:
    # UID SEARCH ALL
    typ, data = m.uid("SEARCH", None, "ALL")
    if typ != "OK":
        raise RuntimeError("IMAP UID SEARCH failed")
    uids = data[0].split()
    # Process oldest->newest is fine; you can reverse if you want newest first.
    return [uid.decode("ascii", errors="ignore") for uid in uids]

def imap_fetch_rfc822(m: imaplib.IMAP4_SSL, uid: str) -> bytes:
    typ, data = m.uid("FETCH", uid, "(RFC822)")
    if typ != "OK" or not data or not data[0]:
        raise RuntimeError(f"IMAP fetch failed uid={uid}")
    # data[0] is (b'UID ...', raw_bytes)
    raw = data[0][1]
    if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
        raise RuntimeError(f"IMAP fetch empty uid={uid}")
    return bytes(raw)

def imap_delete_uid(m: imaplib.IMAP4_SSL, uid: str):
    # Mark deleted then expunge
    typ, _ = m.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")
    if typ != "OK":
        raise RuntimeError(f"IMAP STORE \\Deleted failed uid={uid}")

def imap_expunge(m: imaplib.IMAP4_SSL):
    typ, _ = m.expunge()
    if typ != "OK":
        raise RuntimeError("IMAP EXPUNGE failed")


# =========================
# SPOOL / MESSAGE STATE
# =========================

def default_meta(account: str, uid: str) -> dict:
    return {
        "account": account,
        "imap_uid": uid,
        "created_at": iso_now(),
        "status": "pending",          # pending | imported
        "attempts": 0,
        "next_attempt_ts": 0.0,       # epoch seconds
        "message_id": None,
        "sha256": None,
        "gmail_id": None,
        "last_error": None,
        "last_update": iso_now(),
    }

def read_meta(account: str, uid: str) -> dict:
    mp = meta_path(account, uid)
    if not file_exists(mp):
        return default_meta(account, uid)
    return load_json(mp)

def write_meta(account: str, uid: str, meta: dict):
    meta["last_update"] = iso_now()
    os.makedirs(spool_dir(account, uid), exist_ok=True)
    save_json(meta_path(account, uid), meta)

def ensure_spooled(account: str, uid: str, raw_bytes: bytes) -> dict:
    os.makedirs(spool_dir(account, uid), exist_ok=True)
    ep = eml_path(account, uid)
    if not file_exists(ep):
        with open(ep, "wb") as f:
            f.write(raw_bytes)

    meta = read_meta(account, uid)
    if meta.get("sha256") is None:
        meta["sha256"] = sha256_bytes(raw_bytes)

    if meta.get("message_id") is None:
        try:
            msg = email.message_from_bytes(raw_bytes)
            mid = msg.get("Message-ID")
            meta["message_id"] = mid
        except Exception:
            meta["message_id"] = None

    write_meta(account, uid, meta)
    return meta

def load_spooled_raw(account: str, uid: str) -> bytes:
    with open(eml_path(account, uid), "rb") as f:
        return f.read()

def cleanup_spool(account: str, uid: str):
    d = spool_dir(account, uid)
    # Remove files then dir
    try:
        for name in ["raw.eml", "meta.json"]:
            p = os.path.join(d, name)
            if file_exists(p):
                os.remove(p)
        # Remove dir if empty
        try:
            os.rmdir(d)
        except OSError:
            pass
    except Exception as e:
        log(f"Spool cleanup failed account={account} uid={uid} err={type(e).__name__}: {e}")


# =========================
# MAIN WORKER
# =========================

def process_uid(
    acc: dict,
    uid: str,
    m: imaplib.IMAP4_SSL,
    gmail_svc,
    gmail_label_id: str,
    limiter: RateLimiter,
    metrics: dict,
):
    account_name = acc["name"]

    # If already spooled, we don't fetch again unless missing raw.eml
    meta = read_meta(account_name, uid)

    # If imported already, just ensure Gmail has it then delete IMAP.
    if meta.get("status") == "imported":
        gmail_id = meta.get("gmail_id")
        msgid = meta.get("message_id")

        try:
            exists = False
            if gmail_id:
                exists = gmail_message_exists_by_id(gmail_svc, gmail_id)
            elif msgid:
                found_id = gmail_find_by_rfc822msgid(gmail_svc, msgid)
                if found_id:
                    meta["gmail_id"] = found_id
                    write_meta(account_name, uid, meta)
                    exists = True

            if exists:
                imap_delete_uid(m, uid)
                metrics["deleted_on_source"] += 1
                cleanup_spool(account_name, uid)
                metrics["spool_cleaned"] += 1
                return
            else:
                # Not found - revert to pending so we can re-import from spool
                meta["status"] = "pending"
                meta["last_error"] = "Gmail message not found on verification; will retry import"
                write_meta(account_name, uid, meta)

        except Exception as e:
            meta["last_error"] = f"verify imported failed: {type(e).__name__}: {e}"
            write_meta(account_name, uid, meta)
            metrics["errors"] += 1
            return

    # Pending: respect next_attempt_ts
    if meta.get("next_attempt_ts", 0.0) > now_ts():
        metrics["skipped_backoff"] += 1
        return

    # Ensure we have raw.eml spooled
    if not file_exists(eml_path(account_name, uid)):
        raw = imap_fetch_rfc822(m, uid)
        meta = ensure_spooled(account_name, uid, raw)
    else:
        raw = load_spooled_raw(account_name, uid)
        # Ensure meta has message_id/sha
        meta = ensure_spooled(account_name, uid, raw)

    # Pre-check: if Gmail already has this Message-ID, don't re-import; just delete source
    msgid = meta.get("message_id")
    if msgid:
        try:
            found = gmail_find_by_rfc822msgid(gmail_svc, msgid)
            if found:
                meta["gmail_id"] = found
                meta["status"] = "imported"
                meta["last_error"] = None
                write_meta(account_name, uid, meta)

                imap_delete_uid(m, uid)
                metrics["dedup_hits"] += 1
                cleanup_spool(account_name, uid)
                metrics["spool_cleaned"] += 1
                return
        except Exception as e:
            # If the pre-check fails, we can still attempt import; but be conservative.
            log(f"Precheck failed account={account_name} uid={uid} err={type(e).__name__}: {e}")

    # Import to Gmail
    try:
        limiter.wait()
        gmail_id = gmail_import(
            gmail_svc,
            raw_bytes=raw,
            label_ids=("UNREAD", gmail_label_id),
        )
        meta["gmail_id"] = gmail_id
        meta["status"] = "imported"
        meta["last_error"] = None
        write_meta(account_name, uid, meta)
        metrics["imported"] += 1

        # Delete on source only after successful import
        imap_delete_uid(m, uid)
        metrics["deleted_on_source"] += 1

        # Cleanup spool now
        cleanup_spool(account_name, uid)
        metrics["spool_cleaned"] += 1

    except HttpError as e:
        meta["attempts"] = int(meta.get("attempts", 0)) + 1
        meta["last_error"] = f"Gmail HttpError {e.resp.status}: {e}"
        meta["next_attempt_ts"] = now_ts() + backoff_seconds(meta["attempts"])
        write_meta(account_name, uid, meta)
        metrics["gmail_fail"] += 1

    except Exception as e:
        meta["attempts"] = int(meta.get("attempts", 0)) + 1
        meta["last_error"] = f"{type(e).__name__}: {e}"
        meta["next_attempt_ts"] = now_ts() + backoff_seconds(meta["attempts"])
        write_meta(account_name, uid, meta)
        metrics["errors"] += 1


def run_once(gmail_svc, label_cache: Dict[str, str], limiter: RateLimiter, metrics: dict):
    for acc in ACCOUNTS:
        name = acc["name"]
        host = acc["imap_host"]
        user = acc["imap_user"]
        pw = acc["imap_pass"]
        label_name = acc["gmail_label_name"]

        if not user or not pw:
            log(f"CONFIG ERROR: missing IMAP creds for account={name}")
            metrics["config_errors"] += 1
            continue

        if label_name not in label_cache:
            log(f"CONFIG ERROR: Gmail label not found: '{label_name}' (account={name})")
            metrics["config_errors"] += 1
            continue

        label_id = label_cache[label_name]

        m = None
        try:
            m = imap_connect(host, user, pw)
            imap_select_inbox(m)

            uids = imap_list_uids(m)
            metrics["imap_uids_seen"] += len(uids)

            # limit per run to avoid super long loop if huge backlog
            to_process = uids[:BATCH_LIMIT]

            for uid in to_process:
                try:
                    process_uid(acc, uid, m, gmail_svc, label_id, limiter, metrics)
                except Exception as e:
                    log(f"UID FAIL account={name} uid={uid} err={type(e).__name__}: {e}")
                    metrics["errors"] += 1

            if DO_EXPUNGE:
                try:
                    imap_expunge(m)
                except Exception as e:
                    log(f"IMAP EXPUNGE FAIL account={name} err={type(e).__name__}: {e}")
                    metrics["errors"] += 1

        except Exception as e:
            log(f"ACCOUNT FAIL account={name} err={type(e).__name__}: {e}")
            metrics["errors"] += 1

        finally:
            try:
                if m is not None:
                    m.logout()
            except Exception:
                pass


def count_spool_items() -> int:
    total = 0
    try:
        for acc in ACCOUNTS:
            base = os.path.join(SPOOL_ROOT, acc["name"])
            if os.path.isdir(base):
                total += len([d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d))])
    except Exception:
        pass
    return total


def main():
    ensure_dirs()

    metrics = {
        "started_at": iso_now(),
        "imported": 0,
        "deleted_on_source": 0,
        "dedup_hits": 0,
        "gmail_fail": 0,
        "errors": 0,
        "config_errors": 0,
        "skipped_backoff": 0,
        "spool_cleaned": 0,
        "imap_uids_seen": 0,
    }

    limiter = RateLimiter(GMAIL_RATE)

    log("Starting Gmail IMAP Import Worker (hardened, no sqlite)")
    log(f"poll={POLL_SECONDS}s gmail_rate={GMAIL_RATE}/s batch_limit={BATCH_LIMIT}")

    # Build Gmail client + cache label IDs
    while True:
        try:
            gmail_svc = gmail_service()
            label_cache = gmail_label_ids(gmail_svc)

            # sanity log
            for acc in ACCOUNTS:
                ln = acc["gmail_label_name"]
                ok = "OK" if ln in label_cache else "MISSING"
                log(f"Label check account={acc['name']} label='{ln}' => {ok}")

            break
        except Exception as e:
            log(f"Gmail init failed: {type(e).__name__}: {e} (retry in 15s)")
            time.sleep(15)

    while True:
        loop_start = now_ts()
        try:
            run_once(gmail_svc, label_cache, limiter, metrics)
        except Exception as e:
            log(f"RUN FAIL: {type(e).__name__}: {e}")
            metrics["errors"] += 1

        # write metrics snapshot
        snap = dict(metrics)
        snap["last_run"] = iso_now()
        snap["spool_items"] = count_spool_items()
        metrics_write(snap)

        # sleep until next poll
        elapsed = now_ts() - loop_start
        sleep_for = max(1.0, POLL_SECONDS - elapsed)
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()

