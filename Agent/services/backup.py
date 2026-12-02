"""Database backup, verification and restore (OPS-01).

The application is fully local, so the shop's machine is a single point of
failure. This module implements the 3-2-1 rule in the smallest form that is
actually honest:

  3 copies   — the live database, a local copy, an off-site copy
  2 media    — the internal disk and something that is not the internal disk
  1 off-site — a copy that survives theft, fire and a flooded shop

Three things make this a backup rather than a file copy:

* **Verified.** Every dump is read back and checksummed, and the row counts at
  backup time are stored with it. An unverified dump is a guess.
* **Versioned, not synced.** A folder that syncs to the cloud propagates a
  mistaken DELETE in seconds. Dated snapshots with a retention policy do not.
* **Recorded.** Every run writes to ``backup_runs``, so the Overview page can
  say "last good backup: 3 hours ago" instead of nothing at all.

``docs/backup_strategy.md`` explains why these choices and not the others.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from services.db import _cfg, get_connection

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BACKUP_DIR = ROOT / "backups"

#: Tables whose row counts are recorded with each dump and compared on restore.
VERIFY_TABLES = (
    "medicines", "medicine_batches", "stock_movements",
    "sales_transactions", "sales_items", "bills", "bill_items", "customers",
)

#: Retention: keep every backup for a week, then one a week for two months.
KEEP_DAILY_DAYS = 7
KEEP_WEEKLY_WEEKS = 8


class BackupError(RuntimeError):
    """A backup or restore could not be completed."""


# --------------------------------------------------------------------------- helpers


def _tool(name: str) -> str:
    """Find mysqldump / mysql, giving a useful message when it is missing."""
    path = shutil.which(name)
    if not path:
        raise BackupError(
            f"'{name}' was not found on PATH. It ships with MySQL/MariaDB — on Windows "
            f"add the MySQL 'bin' folder to PATH, on Linux install mysql-client."
        )
    return path


def _defaults_file(cfg: dict[str, Any]) -> Path:
    """Write credentials to a 0600 temp file.

    Never pass a password on the command line: it shows up in the process list
    and in shell history, where any other user on the machine can read it.
    """
    fd, name = tempfile.mkstemp(prefix="pharmtwin-my-", suffix=".cnf")
    os.close(fd)
    p = Path(name)
    p.write_text(
        "[client]\n"
        f"host={cfg['host']}\n"
        f"port={cfg['port']}\n"
        f"user={cfg['user']}\n"
        f"password={cfg['password']}\n",
        encoding="utf-8",
    )
    os.chmod(p, 0o600)
    return p


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def row_counts() -> dict[str, int]:
    """Rows per table right now — the yardstick a restore is checked against."""
    counts: dict[str, int] = {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for t in VERIFY_TABLES:
                try:
                    cur.execute(f"SELECT COUNT(*) AS n FROM `{t}`")
                    counts[t] = int(cur.fetchone()["n"])
                except Exception:      # table not created yet (older schema)
                    continue
    finally:
        conn.close()
    return counts


def _log_start(kind: str) -> int | None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_runs (started_at, status, kind) VALUES (%s,'RUNNING',%s)",
                (datetime.now(), kind),
            )
            bid = int(cur.lastrowid)
        conn.commit()
        return bid
    except Exception:
        return None            # never let bookkeeping stop a backup
    finally:
        conn.close()


def _log_finish(backup_id: int | None, **fields: Any) -> None:
    if backup_id is None:
        return
    conn = get_connection()
    try:
        sets = ", ".join(f"{k}=%s" for k in fields)
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE backup_runs SET finished_at=%s, {sets} WHERE backup_id=%s",
                (datetime.now(), *fields.values(), backup_id),
            )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


# --------------------------------------------------------------------------- backup


def create_backup(
    out_dir: Path | str | None = None,
    *,
    mirrors: list[Path | str] | None = None,
    kind: str = "MANUAL",
    prune: bool = True,
) -> dict[str, Any]:
    """Dump, compress, verify, copy and record. Returns what happened.

    ``mirrors`` are the other places the file is copied to: a second local disk,
    a USB drive, a mounted network share, or a folder an encrypted cloud client
    watches. A mirror that fails is reported but does not fail the backup —
    the primary copy still exists and the log says which copy is missing.
    """
    cfg = _cfg()
    out = Path(out_dir or DEFAULT_BACKUP_DIR)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = out / f"pharmtwinai-{stamp}.sql.gz"

    backup_id = _log_start(kind)
    counts = row_counts()
    creds = _defaults_file(cfg)
    try:
        # --single-transaction gives a consistent snapshot of InnoDB tables
        # without locking the shop out of the counter while it runs.
        cmd = [
            _tool("mysqldump"),
            f"--defaults-extra-file={creds}",
            "--single-transaction",
            "--quick",
            "--routines",
            "--triggers",
            "--events",
            "--set-gtid-purged=OFF",
            "--default-character-set=utf8mb4",
            cfg["database"],
        ]
        with gzip.open(target, "wb") as gz:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", "replace").strip()
                # --set-gtid-purged is MySQL-only; retry without it for MariaDB.
                if "set-gtid-purged" in err or "unknown option" in err.lower():
                    cmd.remove("--set-gtid-purged=OFF")
                    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if proc.returncode != 0:
                    raise BackupError(
                        "mysqldump failed: " + proc.stderr.decode("utf-8", "replace").strip()[:400]
                    )
            gz.write(proc.stdout)

        size = target.stat().st_size
        digest = _sha256(target)
        verified, note = _verify_dump(target)

        copies: list[str] = []
        problems: list[str] = []
        for m in mirrors or []:
            try:
                mdir = Path(m)
                mdir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, mdir / target.name)
                copies.append(str(mdir))
            except Exception as exc:                          # noqa: BLE001
                problems.append(f"{m}: {exc}")

        pruned: list[str] = []
        if prune:
            pruned = prune_backups(out)

        _log_finish(
            backup_id,
            status="OK" if verified else "FAILED",
            file_path=str(target),
            file_bytes=size,
            sha256=digest,
            row_counts=json.dumps(counts),
            copies=", ".join(copies)[:512] or None,
            verified=bool(verified),
            message=("; ".join([note] + problems))[:512] or None,
        )
        return {
            "ok": bool(verified),
            "path": target,
            "bytes": size,
            "sha256": digest,
            "verified": verified,
            "verify_note": note,
            "row_counts": counts,
            "mirrors_written": copies,
            "mirror_problems": problems,
            "pruned": pruned,
        }
    except Exception as exc:
        _log_finish(backup_id, status="FAILED", message=str(exc)[:512],
                    file_path=str(target), verified=False)
        if target.exists():
            target.unlink()          # never leave a half-written dump looking valid
        raise
    finally:
        try:
            creds.unlink()
        except OSError:
            pass


def _verify_dump(path: Path) -> tuple[bool, str]:
    """Read the dump back and check it is complete.

    Cheap but real: gzip integrity (catches a truncated write or a bad disk),
    plus the marker mysqldump writes on its last line, which is only there if
    the dump ran to the end.
    """
    try:
        tables = 0
        tail = b""
        with gzip.open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                tables += chunk.count(b"CREATE TABLE")
                tail = chunk[-4096:]
        if b"Dump completed" not in tail:
            return False, "dump has no completion marker — it was cut short"
        if tables < 5:
            return False, f"only {tables} tables in the dump — expected the full schema"
        return True, f"verified: gzip intact, {tables} tables, completion marker present"
    except OSError as exc:
        return False, f"dump could not be read back: {exc}"


def prune_backups(out_dir: Path | str | None = None) -> list[str]:
    """Apply the retention policy. Returns the names deleted.

    Keep everything for a week, then one per ISO week for two months, then
    nothing. Unlimited retention fills the disk and then backups start failing
    silently, which is worse than having fewer of them.
    """
    out = Path(out_dir or DEFAULT_BACKUP_DIR)
    if not out.exists():
        return []
    now = datetime.now()
    files = sorted(out.glob("pharmtwinai-*.sql.gz"))
    keep: set[Path] = set()
    weekly: dict[tuple[int, int], Path] = {}

    for f in files:
        try:
            when = datetime.strptime(f.name[13:28], "%Y%m%d-%H%M%S")
        except ValueError:
            keep.add(f)                      # unexpected name: never delete it
            continue
        if now - when <= timedelta(days=KEEP_DAILY_DAYS):
            keep.add(f)
            continue
        if now - when <= timedelta(weeks=KEEP_WEEKLY_WEEKS):
            wk = when.isocalendar()[:2]
            if wk not in weekly or when > datetime.strptime(weekly[wk].name[13:28], "%Y%m%d-%H%M%S"):
                weekly[wk] = f
    keep |= set(weekly.values())
    if files:
        keep.add(files[-1])                  # always keep the newest, whatever its age

    removed = []
    for f in files:
        if f not in keep:
            f.unlink()
            removed.append(f.name)
    return removed


# --------------------------------------------------------------------------- status


def backup_status() -> dict[str, Any]:
    """When the last good backup was, and whether that is good enough."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM backup_runs WHERE status='OK' AND verified=1 "
                "ORDER BY started_at DESC LIMIT 1"
            )
            last_ok = cur.fetchone()
            cur.execute(
                "SELECT COUNT(*) AS n FROM backup_runs WHERE status='FAILED' "
                "AND started_at > DATE_SUB(NOW(), INTERVAL 7 DAY)"
            )
            failures = int(cur.fetchone()["n"])
    except Exception as exc:                                   # noqa: BLE001
        return {"ok": False, "message": f"Backup log unavailable: {exc}"}
    finally:
        conn.close()

    if not last_ok:
        return {
            "ok": False, "last_backup_at": None, "age_hours": None,
            "recent_failures": failures,
            "message": "No verified backup has ever run. The shop's data exists in one place only.",
        }
    age = datetime.now() - last_ok["started_at"]
    hours = age.total_seconds() / 3600
    return {
        "ok": hours <= 36,
        "last_backup_at": last_ok["started_at"],
        "age_hours": round(hours, 1),
        "file_path": last_ok["file_path"],
        "file_bytes": last_ok["file_bytes"],
        "copies": last_ok["copies"],
        "recent_failures": failures,
        "message": (
            f"Last verified backup {hours:.1f} hours ago."
            if hours <= 36
            else f"Last verified backup was {hours / 24:.1f} DAYS ago — that is too old."
        ),
    }


# --------------------------------------------------------------------------- restore


def restore_drill(dump_path: Path | str, *, scratch_db: str = "pharmtwinai_restore_test") -> dict[str, Any]:
    """Restore a dump into a scratch database and compare row counts.

    This is the only thing that proves a backup works, and it is the step
    everyone skips. It never touches the live database: it creates (and drops)
    a separate schema whose name must not be the live one.
    """
    cfg = _cfg()
    if scratch_db.strip().lower() == str(cfg["database"]).strip().lower():
        raise BackupError(
            f"Refusing to restore over the live database '{cfg['database']}'. "
            f"A drill restores into a scratch schema."
        )
    path = Path(dump_path)
    if not path.exists():
        raise BackupError(f"Dump not found: {path}")

    creds = _defaults_file(cfg)
    try:
        mysql = _tool("mysql")
        base = [mysql, f"--defaults-extra-file={creds}"]
        subprocess.run(
            base + ["-e", f"DROP DATABASE IF EXISTS `{scratch_db}`; "
                          f"CREATE DATABASE `{scratch_db}` "
                          f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"],
            check=True, capture_output=True,
        )
        # Stream the DECOMPRESSED dump into mysql. Handing subprocess the gzip
        # file object does not work: it passes the underlying file descriptor,
        # so mysql would receive the compressed bytes. Chunked so a large dump
        # never has to fit in memory.
        proc = subprocess.Popen(
            base + [scratch_db],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            with gzip.open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    proc.stdin.write(chunk)
        except BrokenPipeError:
            pass                       # mysql died early; the error is on stderr
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        err = proc.stderr.read()
        proc.stderr.close()
        proc.stdout.close()
        proc.wait()
        if proc.returncode != 0:
            raise BackupError(
                "restore failed: " + err.decode("utf-8", "replace").strip()[:400]
            )

        restored: dict[str, int] = {}
        for t in VERIFY_TABLES:
            q = subprocess.run(
                base + [scratch_db, "-N", "-B", "-e", f"SELECT COUNT(*) FROM `{t}`"],
                capture_output=True,
            )
            if q.returncode == 0 and q.stdout.strip():
                restored[t] = int(q.stdout.strip())

        live = row_counts()
        diffs = {t: (live.get(t), restored.get(t))
                 for t in set(live) | set(restored) if live.get(t) != restored.get(t)}
        subprocess.run(base + ["-e", f"DROP DATABASE `{scratch_db}`;"],
                       check=False, capture_output=True)
        return {
            "ok": not diffs,
            "dump": str(path),
            "restored_counts": restored,
            "live_counts": live,
            "differences": diffs,
            "note": (
                "Restore drill passed: every table came back with the same row count."
                if not diffs else
                "Row counts differ. That is expected if the shop has traded since the dump "
                "was taken — check the differences are only in sales/bills, not in medicines."
            ),
        }
    finally:
        try:
            creds.unlink()
        except OSError:
            pass
