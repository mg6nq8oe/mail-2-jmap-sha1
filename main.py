import base64
import json
import os
import socket
import ssl
import sys
import traceback
import imaplib
import poplib
import urllib.error
import urllib.request


def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def require_env(name: str) -> str:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        raise RuntimeError(
            f"Fehlende Umgebungsvariable/Secret '{name}'. "
            f"Bitte unter Settings -> Secrets and variables -> Actions setzen."
        )
    return val.strip()


def fetch_pop3() -> list[bytes]:
    host = require_env("MAIL_HOST")
    port_raw = os.getenv("MAIL_PORT", "1100").strip() or "1100"
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise RuntimeError(f"Ungültiger MAIL_PORT '{port_raw}': muss eine Zahl sein.") from exc

    user = require_env("MAIL_USER")
    password = require_env("MAIL_PASS")
    use_ssl = env_bool("MAIL_SSL", False)
    use_starttls = env_bool("MAIL_STARTTLS", False)
    limit = int(os.getenv("FETCH_LIMIT", "5") or "5")

    print(f"[POP3] Verbinde mit {host}:{port} (SSL={use_ssl}, STARTTLS={use_starttls})...")
    client = None
    try:
        if use_ssl:
            client = poplib.POP3_SSL(host, port, timeout=30)
        else:
            client = poplib.POP3(host, port, timeout=30)
            if use_starttls:
                client.stls(context=ssl.create_default_context())

        client.user(user)
        client.pass_(password)
        num_messages, _ = client.stat()
        count = min(num_messages, limit)
        print(f"[POP3] Login OK. Nachrichten im Postfach: {num_messages}, hole maximal: {count}")

        messages: list[bytes] = []
        for i in range(1, count + 1):
            _, lines, _ = client.retr(i)
            messages.append(b"\r\n".join(lines))
        return messages
    except poplib.error_proto as exc:
        raise RuntimeError(
            f"[POP3-Fehler] Server lehnte Befehl oder Login ab ({host}:{port}): {exc.args[0] if exc.args else exc}"
        ) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise RuntimeError(
            f"[POP3-Timeout] Keine Antwort von {host}:{port} innerhalb von 30s."
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"[POP3-Netzwerkfehler] Verbindung zu {host}:{port} fehlgeschlagen: {exc}"
        ) from exc
    finally:
        if client is not None:
            try:
                client.quit()
            except Exception:
                pass


def fetch_imap() -> list[bytes]:
    host = require_env("MAIL_HOST")
    port_raw = os.getenv("MAIL_PORT", "993").strip() or "993"
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise RuntimeError(f"Ungültiger MAIL_PORT '{port_raw}': muss eine Zahl sein.") from exc

    user = require_env("MAIL_USER")
    password = require_env("MAIL_PASS")
    mailbox = (os.getenv("IMAP_MAILBOX", "INBOX") or "INBOX").strip()
    use_ssl = env_bool("MAIL_SSL", True)
    use_starttls = env_bool("MAIL_STARTTLS", True)
    limit = int(os.getenv("FETCH_LIMIT", "5") or "5")

    print(f"[IMAP] Verbinde mit {host}:{port}, Ordner '{mailbox}' (SSL={use_ssl})...")
    client = None
    try:
        if use_ssl:
            client = imaplib.IMAP4_SSL(host, port, timeout=30)
        else:
            client = imaplib.IMAP4(host, port, timeout=30)
            if use_starttls:
                client.starttls(ssl_context=ssl.create_default_context())

        client.login(user, password)
        status, _ = client.select(mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError(
                f"[IMAP-Ordnerfehler] Konnte Ordner '{mailbox}' nicht öffnen (Status: {status})."
            )

        status, data = client.search(None, "ALL")
        if status != "OK":
            raise RuntimeError(f"[IMAP-Suchfehler] SEARCH fehlgeschlagen (Status: {status}).")
        if not data or not data[0]:
            print("[IMAP] Keine Nachrichten im Ordner gefunden.")
            return []

        msg_ids = data[0].split()[-limit:]
        print(f"[IMAP] Gefundene Nachrichten: {len(data[0].split())}, hole maximal: {len(msg_ids)}")

        messages: list[bytes] = []
        for msg_id in msg_ids:
            status, msg_data = client.fetch(msg_id, "(RFC822)")
            if status == "OK" and msg_data:
                for item in msg_data:
                    if isinstance(item, tuple) and len(item) > 1:
                        messages.append(item[1])
                        break
        return messages
    except imaplib.IMAP4.error as exc:
        raise RuntimeError(
            f"[IMAP-Protokollfehler] Login oder Befehl fehlgeschlagen ({host}:{port}): {exc}"
        ) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise RuntimeError(
            f"[IMAP-Timeout] Keine Antwort von {host}:{port} innerhalb von 30s."
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"[IMAP-Netzwerkfehler] Verbindung zu {host}:{port} fehlgeschlagen: {exc}"
        ) from exc
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


def build_jmap_auth_header(jmap_user: str, jmap_pass: str) -> str:
    raw = f"{jmap_user}:{jmap_pass}".encode("utf-8")
    encoded = base64.b64encode(raw).decode("ascii")
    return f"Basic {encoded}"


def http_json(
    url: str,
    auth_header: str,
    method: str = "GET",
    payload: dict | None = None,
) -> dict:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": auth_header}
    if payload is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
            try:
                return json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"[JMAP-JSON-Fehler] Antwort von {url} ist kein gültiges JSON: {raw_text[:200]}"
                ) from exc
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(
            f"[JMAP-HTTP-Fehler] {method} {url} antwortete mit HTTP {exc.code} ({exc.reason}): {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"[JMAP-Netzwerkfehler] {method} {url} nicht erreichbar: {exc.reason}"
        ) from exc


def get_jmap_session(session_url: str, auth_header: str) -> tuple[str, str, str]:
    print(f"[JMAP] Lade Session von {session_url}...")
    session = http_json(session_url, auth_header, method="GET")

    primary_accounts = session.get("primaryAccounts", {})
    account_id = primary_accounts.get("urn:ietf:params:jmap:mail")
    if not account_id and session.get("accounts"):
        account_id = next(iter(session["accounts"].keys()))
    if not account_id:
        raise RuntimeError(
            "[JMAP-Session-Fehler] Keine 'accountId' für Mail in der Session gefunden."
        )

    if "uploadUrl" not in session or "apiUrl" not in session:
        raise RuntimeError(
            "[JMAP-Session-Fehler] In der Session fehlen 'uploadUrl' oder 'apiUrl'."
        )

    upload_url = session["uploadUrl"].replace("{accountId}", account_id)
    api_url = session["apiUrl"]
    return account_id, upload_url, api_url


def get_target_mailbox_id(
    api_url: str,
    auth_header: str,
    account_id: str,
    target_name: str,
) -> str:
    res = http_json(
        api_url,
        auth_header,
        method="POST",
        payload={
            "using": ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
            "methodCalls": [
                ["Mailbox/get", {"accountId": account_id, "properties": ["id", "name", "role"]}, "m1"]
            ],
        },
    )
    try:
        mailboxes = res["methodResponses"][0][1]["list"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(
            f"[JMAP-Mailbox-Fehler] Unerwartete Mailbox/get-Antwort: {json.dumps(res)[:300]}"
        ) from exc

    for m in mailboxes:
        if m.get("name", "").lower() == target_name.lower() or (
            m.get("role") == "inbox" and target_name.lower() == "inbox"
        ):
            return m["id"]

    if not mailboxes:
        raise RuntimeError("[JMAP-Mailbox-Fehler] Keine JMAP-Ordner (Mailboxes) gefunden.")

    print(f"[JMAP] Ordner '{target_name}' nicht exakt gefunden, nutze '{mailboxes[0].get('name')}'.")
    return mailboxes[0]["id"]


def upload_and_import_email(
    raw_email: bytes,
    upload_url: str,
    api_url: str,
    auth_header: str,
    account_id: str,
    mailbox_id: str,
) -> dict:
    req = urllib.request.Request(
        upload_url,
        data=raw_email,
        method="POST",
        headers={
            "Authorization": auth_header,
            "Content-Type": "application/octet-stream",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_upload = resp.read().decode("utf-8", errors="replace")
            try:
                upload_info = json.loads(raw_upload)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"[JMAP-Upload-JSON-Fehler] Upload-Antwort ist kein gültiges JSON: {raw_upload[:200]}"
                ) from exc
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(
            f"[JMAP-Upload-Fehler] HTTP {exc.code} beim Blob-Upload: {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"[JMAP-Upload-Fehler] Netzwerkfehler beim Blob-Upload: {exc.reason}"
        ) from exc

    blob_id = upload_info.get("blobId")
    if not blob_id:
        raise RuntimeError(
            f"[JMAP-Upload-Fehler] Keine 'blobId' in Upload-Antwort erhalten: {upload_info}"
        )

    res = http_json(
        api_url,
        auth_header,
        method="POST",
        payload={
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

    try:
        import_resp = res["methodResponses"][0][1]
    except (KeyError, IndexError, TypeError):
        return res

    if "notCreated" in import_resp and import_resp["notCreated"]:
        raise RuntimeError(
            f"[JMAP-Import-Fehler] Email/import abgelehnt: {json.dumps(import_resp['notCreated'])}"
        )

    return res


def run() -> int:
    proto = (os.getenv("MAIL_PROTO", "pop3") or "pop3").strip().lower()
    dry_run = env_bool("DRY_RUN", True)

    print(f"[Start] MAIL_PROTO={proto}, DRY_RUN={dry_run}")

    if proto == "pop3":
        messages = fetch_pop3()
    elif proto == "imap":
        messages = fetch_imap()
    else:
        raise RuntimeError(
            f"[Konfigurationsfehler] Unbekanntes MAIL_PROTO '{proto}'. Erlaubt sind: 'pop3' oder 'imap'."
        )

    print(f"[Ergebnis] Abgerufene Nachrichten ({proto}): {len(messages)}")

    if dry_run:
        print("[Info] DRY_RUN ist aktiv – kein JMAP-Upload durchgeführt.")
        return 0

    session_url = require_env("JMAP_SESSION_URL")
    jmap_user = require_env("JMAP_USER")
    jmap_pass = require_env("JMAP_PASS")
    target_mailbox = (os.getenv("JMAP_MAILBOX", "Inbox") or "Inbox").strip()

    auth_header = build_jmap_auth_header(jmap_user, jmap_pass)
    account_id, upload_url, api_url = get_jmap_session(session_url, auth_header)
    mailbox_id = get_target_mailbox_id(api_url, auth_header, account_id, target_mailbox)
    print(f"[JMAP] Bereit (accountId={account_id}, mailboxId={mailbox_id})")

    for idx, raw_msg in enumerate(messages, start=1):
        result = upload_and_import_email(
            raw_msg,
            upload_url,
            api_url,
            auth_header,
            account_id,
            mailbox_id,
        )
        print(f"[JMAP] Nachricht {idx}/{len(messages)} importiert:", json.dumps(result))

    return 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    except SyntaxError as exc:
        print(f"FEHLER [SyntaxError] in Zeile {exc.lineno}: {exc.msg}", file=sys.stderr)
        sys.exit(1)
    except RuntimeError as exc:
        print(f"FEHLER {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"UNERWARTETER FEHLER ({type(exc).__name__}): {exc}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)
