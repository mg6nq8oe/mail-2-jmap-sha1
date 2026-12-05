import os
import poplib
import imaplib
import json
import urllib.request
import urllib.error
import ssl


def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def fetch_pop3() -> list[bytes]:
    host = os.environ["MAIL_HOST"]
    port = int(os.getenv("MAIL_PORT", "1100"))
    user = os.environ["MAIL_USER"]
    password = os.environ["MAIL_PASS"]
    use_ssl = env_bool("MAIL_SSL", False)
    use_starttls = env_bool("MAIL_STARTTLS", False)
    limit = int(os.getenv("FETCH_LIMIT", "5"))

    if use_ssl:
        client = poplib.POP3_SSL(host, port, timeout=30)
    else:
        client = poplib.POP3(host, port, timeout=30)
        if use_starttls:
            client.stls(context=ssl.create_default_context())

    try:
        client.user(user)
        client.pass_(password)
        num_messages, _ = client.stat()
        count = min(num_messages, limit)
        messages: list[bytes] = []
        for i in range(1, count + 1):
            _, lines, _ = client.retr(i)
            messages.append(b"\r\n".join(lines))
        return messages
    finally:
        try:
            client.quit()
        except Exception:
            pass


def fetch_imap() -> list[bytes]:
    host = os.environ["MAIL_HOST"]
    port = int(os.getenv("MAIL_PORT", "993"))
    user = os.environ["MAIL_USER"]
    password = os.environ["MAIL_PASS"]
    mailbox = os.getenv("IMAP_MAILBOX", "INBOX")
    use_ssl = env_bool("MAIL_SSL", True)
    limit = int(os.getenv("FETCH_LIMIT", "5"))

    if use_ssl:
        client = imaplib.IMAP4_SSL(host, port, timeout=30)
    else:
        client = imaplib.IMAP4(host, port, timeout=30)
        if env_bool("MAIL_STARTTLS", True):
            client.starttls(ssl_context=ssl.create_default_context())

    try:
        client.login(user, password)
        status, _ = client.select(mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Konnte Ordner '{mailbox}' nicht öffnen.")

        status, data = client.search(None, "ALL")
        if status != "OK" or not data or not data[0]:
            return []

        msg_ids = data[0].split()[-limit:]
        messages: list[bytes] = []
        for msg_id in msg_ids:
            status, msg_data = client.fetch(msg_id, "(RFC822)")
            if status == "OK" and msg_data:
                for item in msg_data:
                    if isinstance(item, tuple) and len(item) > 1:
                        messages.append(item[1])
                        break
        return messages
    finally:
        try:
            client.logout()
        except Exception:
            pass


def jmap_request(url: str, token: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_jmap_session(session_url: str, token: str) -> tuple[str, str, str]:
    req = urllib.request.Request(
        session_url,
        method="GET",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        session = json.loads(resp.read().decode("utf-8"))

    primary_accounts = session.get("primaryAccounts", {})
    account_id = primary_accounts.get("urn:ietf:params:jmap:mail")
    if not account_id and session.get("accounts"):
        account_id = next(iter(session["accounts"].keys()))
    if not account_id:
        raise RuntimeError("Keine JMAP accountId in der Session gefunden.")

    upload_url = session["uploadUrl"].replace("{accountId}", account_id)
    api_url = session["apiUrl"]
    return account_id, upload_url, api_url


def get_target_mailbox_id(api_url: str, token: str, account_id: str, target_name: str) -> str:
    res = jmap_request(
        api_url,
        token,
        {
            "using": ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
            "methodCalls": [
                ["Mailbox/get", {"accountId": account_id, "properties": ["id", "name", "role"]}, "m1"]
            ],
        },
    )
    mailboxes = res["methodResponses"][0][1]["list"]
    for m in mailboxes:
        if m.get("name", "").lower() == target_name.lower() or m.get("role") == "inbox" and target_name.lower() == "inbox":
            return m["id"]
    if not mailboxes:
        raise RuntimeError("Keine JMAP-Mailboxen gefunden.")
    return mailboxes[0]["id"]


def upload_and_import_email(
    raw_email: bytes,
    upload_url: str,
    api_url: str,
    token: str,
    account_id: str,
    mailbox_id: str,
) -> dict:
    req = urllib.request.Request(
        upload_url,
        data=raw_email,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        upload_info = json.loads(resp.read().decode("utf-8"))

    blob_id = upload_info["blobId"]

    return jmap_request(
        api_url,
        token,
        {
            "using": ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
            "methodCalls": [
                [
                    "Email/import",
                    {
                        "accountId": account_id,
                        "emails": {
                            "imp1": {
                                "blobId": blob_id,
                                "mailboxIds": {mailbox_id: True},
                                "keywords": {},
                            }
                        },
                    },
                    "i1",
                ]
            ],
        },
    )


def main() -> None:
    proto = os.getenv("MAIL_PROTO", "pop3").strip().lower()
    dry_run = env_bool("DRY_RUN", True)

    if proto == "pop3":
        messages = fetch_pop3()
    elif proto == "imap":
        messages = fetch_imap()
    else:
        raise ValueError(f"Unbekanntes MAIL_PROTO: {proto}")

    print(f"Abgerufene Nachrichten ({proto}): {len(messages)}")

    if dry_run:
        print("DRY_RUN ist aktiv – kein JMAP-Upload durchgeführt.")
        return

    session_url = os.environ["JMAP_SESSION_URL"]
    token = os.environ["JMAP_TOKEN"]
    target_mailbox = os.getenv("JMAP_MAILBOX", "Inbox")

    account_id, upload_url, api_url = get_jmap_session(session_url, token)
    mailbox_id = get_target_mailbox_id(api_url, token, account_id, target_mailbox)
    print(f"JMAP bereit (accountId={account_id}, mailboxId={mailbox_id})")

    for idx, raw_msg in enumerate(messages, start=1):
        result = upload_and_import_email(raw_msg, upload_url, api_url, token, account_id, mailbox_id)
        print(f"Nachricht {idx}/{len(messages)} importiert:", json.dumps(result))


if __name__ == "__main__":
    main()
