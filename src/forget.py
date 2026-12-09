"""Phase 8: `forget <email>`: never contact this address again and erase what we hold about the person.

Kept (needed so it can never happen again, and for the sending caps / bounce statistics):
  - the address on the do-not-contact list (reason 'forget request'; with --company the whole company domain too),
  - the outreach rows (date, stage, status), with subject and .eml path cleared.
Erased: the contact's name/title/notes/source page, every draft text for it (unsent drafts superseded), the reply
snippets, the draft .txt and sent .eml files in exports/, and its row(s) in config/manual_contacts.csv.
Files already committed stay in git history: rewriting history is a separate, manual step (printed as a reminder).
"""
from __future__ import annotations

import csv
import io
import sqlite3
from typing import Any

from . import config


def forget(conn: sqlite3.Connection, email: str, company: bool = False) -> dict[str, Any]:
    from .contacts import FREE_MAIL, add_dnc
    from .replies import init_schema

    init_schema(conn)
    email = email.strip().lower()
    if "@" not in email:
        raise ValueError("not an email address")
    out: dict[str, Any] = {"email": email, "contacts": 0, "drafts": 0, "outreach": 0, "replies": 0,
                           "files_deleted": [], "manual_csv_rows": 0, "domain_blocked": None}
    domain = email.split("@", 1)[1]
    block_domain = domain if company and domain not in FREE_MAIL else None
    add_dnc(conn, email, block_domain, "forget request")
    out["domain_blocked"] = block_domain

    ids = [r["id"] for r in conn.execute("SELECT id FROM contacts WHERE email = ?", (email,))]
    files: list[str] = []
    for cid in ids:
        files += [r["file_path"] for r in conn.execute("SELECT file_path FROM drafts WHERE contact_id = ?", (cid,))
                  if r["file_path"]]
        files += [r["eml_path"] for r in conn.execute("SELECT eml_path FROM outreach WHERE contact_id = ?", (cid,))
                  if r["eml_path"]]
        out["drafts"] += conn.execute("""UPDATE drafts SET body = '[forgotten]', subject = '[forgotten]',
                                         file_path = NULL, review_reason = 'forget request',
                                         status = CASE WHEN status = 'sent' THEN 'sent' ELSE 'superseded' END
                                         WHERE contact_id = ?""", (cid,)).rowcount
        out["outreach"] += conn.execute("UPDATE outreach SET subject = NULL, eml_path = NULL WHERE contact_id = ?",
                                        (cid,)).rowcount
        out["replies"] += conn.execute("UPDATE replies SET snippet = NULL, subject = NULL WHERE contact_id = ?",
                                       (cid,)).rowcount
    out["contacts"] = conn.execute("""UPDATE contacts SET status = 'rejected', reject_reason = 'forget request',
                                      name = NULL, title = NULL, notes = NULL, source_url = NULL
                                      WHERE email = ?""", (email,)).rowcount
    conn.execute("UPDATE replies SET snippet = NULL, subject = NULL, from_email = NULL WHERE from_email = ?", (email,))
    conn.commit()

    for rel in dict.fromkeys(files):
        p = config.ROOT / rel
        if p.is_file():
            p.unlink()
            out["files_deleted"].append(rel)

    path = config.CONFIG_DIR / "manual_contacts.csv"
    if path.is_file():
        rows = list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))
        keep = [r for r in rows if (r.get("email") or "").strip().lower() != email]
        if len(keep) != len(rows):
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()), lineterminator="\n")
            w.writeheader()
            w.writerows(keep)
            path.write_text(buf.getvalue(), encoding="utf-8", newline="\n")
            out["manual_csv_rows"] = len(rows) - len(keep)
    return out
