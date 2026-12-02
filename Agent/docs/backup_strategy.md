# Backup Strategy — PharmTwinAI

Answers the question *"the application is fully local, so the machine is a single
point of failure — is cloud backup better, or a second local disk, or something
else?"*

**Short answer: neither on its own. Use both, local-first.** Nightly (ideally
hourly) verified dumps to the shop's disk, mirrored to a second physical disk,
with an encrypted copy off-site. That is the 3-2-1 rule, and it is the smallest
arrangement that survives every failure a pharmacy actually has.

Implemented in `services/backup.py` and `scripts/backup_db.py`.

---

## 1. Decide what you are protecting against first

Picking cloud-vs-local before listing the threats is how people end up with a
backup that does not cover the thing that happens to them.

| # | What goes wrong | How likely | Does a second local disk help? | Does cloud help? |
|---|---|---|---|---|
| 1 | The internal disk fails | **High** — SSDs do die | Yes | Yes |
| 2 | Someone deletes or overwrites the wrong rows | **High** | Only if copies are *dated*, not synced | Only if *versioned* |
| 3 | Ransomware encrypts the machine | Medium and rising | Only if the drive is normally **unplugged** | Only if versioned + immutable |
| 4 | The computer is stolen | Medium | **No** — the drive is usually next to it | Yes |
| 5 | Fire, or the shop floods | Low, not negligible in Navi Mumbai during monsoon | **No** | Yes |
| 6 | MySQL data files corrupt | Low | Yes | Yes |
| 7 | The internet is down when you need to restore | Medium | **Yes — this is local's advantage** | No |

Rows 4 and 5 are why local-only fails. Row 7 is why cloud-only fails. Rows 2
and 3 are why *any* approach based on a syncing folder fails.

> The project already models Navi Mumbai monsoon rainfall as a demand driver.
> The same monsoon is a physical risk to the machine under the counter. An
> off-site copy is not paranoia here; it is the same risk the forecasting
> module already takes seriously.

---

## 2. The options, honestly compared

### A. Second local disk or USB only

- **Good:** fast, free after the drive, restores with no internet, no third
  party ever holds the shop's data.
- **Fails:** theft, fire, flood. A drive left plugged in is also encrypted by
  the same ransomware that takes the machine.
- **Verdict:** necessary, not sufficient.

### B. Cloud backup only

- **Good:** survives everything physical.
- **Fails:** you cannot restore when the connection is down — which is exactly
  when a small shop is already having a bad day. Restoring a large dump over a
  slow uplink is slow. There is a recurring cost, and the shop's commercial
  data sits with a third party.
- **Verdict:** necessary for the off-site leg, bad as the only leg.

### C. A synced folder (Google Drive / Dropbox / OneDrive) — **the trap**

This looks like the easy answer and is the most common mistake.

> **Sync is not backup.** If you delete a table by accident, the deletion
> syncs. If ransomware encrypts the folder, the encrypted files sync. Within
> seconds your "backup" is as broken as the original.

It is only acceptable as a *transport* for dated, read-only dump files, with
the provider's own version history switched on and retained long enough to
notice a problem. Never point it at the live MySQL data directory.

### D. Replication to a second machine

Real-time, and genuinely useful if the shop cannot afford downtime. But a
replica applies your mistakes instantly too — a wrong `DELETE` is replicated
in milliseconds. **Replication is high availability, not backup.** Mentioning
this distinction is worth doing; it is a common viva question.

### E. 3-2-1 hybrid — **recommended**

Three copies, on two kinds of media, one of them off-site.

---

## 3. What we recommend, concretely

| Leg | What | How often | Why |
|---|---|---|---|
| 1 | Verified dump on the shop's own disk (`Agent/backups/`) | Hourly during trading hours | Instant restore from a slip five minutes ago |
| 2 | Same file mirrored to an external drive | Same run, via `--mirror` | Survives the internal disk dying |
| 3 | Encrypted copy off-site | Nightly | Survives theft, fire, flood |
| 4 | **Restore drill** | Monthly | The only step that proves any of the above works |

```bash
# nightly / hourly, from Task Scheduler (Windows) or cron (Linux)
py -3 scripts/backup_db.py --scheduled --mirror D:/PharmBackup --mirror E:/OffsiteSync

# once a month, by hand
py -3 scripts/backup_db.py --drill

# any time
py -3 scripts/backup_db.py --status
```

**Why hourly is reasonable here.** The dump is small and `--single-transaction`
does not lock the counter, so the cost of running it often is close to zero.
Hourly turns "we lost today's sales" into "we lost the last few invoices".

### Choosing the off-site leg

Either is defensible; pick one and actually do it.

| Option | Cost | Notes |
|---|---|---|
| **Two USB drives, rotated** — one in the shop, one at the owner's home, swapped weekly | ~₹1,200 one-off | No internet needed, no third party. Depends on a human remembering to swap. Honest and workable for one shop. |
| **Cloud object storage** with versioning and object-lock (S3-compatible, Backblaze B2, etc.) | ~₹100–300/month at this data size | Automatic, immutable, ransomware-resistant. Needs an encrypt-before-upload step. |

**Encrypt before upload**, always, and keep the key off the shop machine —
otherwise the key is stolen along with the computer it protects.

---

## 4. The three things that make this a backup

### Verified

Every dump is re-read, its gzip integrity checked, and the `-- Dump completed`
marker confirmed; the SHA-256 and the row counts at backup time are stored
alongside. A dump that fails verification is deleted rather than left sitting
there looking valid, and the run is logged as FAILED.

### Versioned, with a retention policy

`services/backup.py` keeps **every backup for 7 days, then one per week for 8
weeks**, and always keeps the newest. Dated snapshots are what let you recover
from a mistake you did not notice for three days. Unlimited retention is not
generous — it fills the disk, and then backups start failing silently.

### Recorded, and visible

Every run writes to the `backup_runs` table, and the Overview page reports the
age of the last verified backup. A backup system nobody can see is a backup
system nobody notices has stopped.

---

## 5. Decisions and their reasoning

| Decision | Why |
|---|---|
| `mysqldump --single-transaction` | A consistent snapshot of InnoDB without locking the shop out of the counter mid-backup. |
| Logical dump, not a file copy | Copying MySQL's data directory while the server is running produces a corrupt, unrestorable copy. |
| Credentials in a `0600` temp file, never on the command line | A password passed as an argument is visible in the process list and shell history to anyone on the machine. |
| gzip | The dump is mostly repetitive SQL; compression makes the off-site leg cheap. |
| A failed mirror does not fail the backup | The primary copy still exists. The run is logged with the problem so it is visible, rather than throwing away a good dump. |
| Drill restores into a scratch schema, and **refuses** to target the live database | A "restore test" that overwrites production is not a test. |

---

## 6. Recovery objectives, stated plainly

| Term | Meaning | Our target |
|---|---|---|
| **RPO** (Recovery Point Objective) | How much data you can afford to lose | ≤ 1 hour of invoices during trading hours |
| **RTO** (Recovery Time Objective) | How long you can be down | ≤ 1 hour: reinstall MySQL, restore the newest dump from the mirrored drive |

For a near-zero RPO the next step is **MySQL binary logging** plus archiving the
binlogs, which allows point-in-time recovery to any moment between dumps. That
is the correct upgrade and it is listed as future work rather than claimed.

---

## 7. What is not done yet

Stated here rather than left for someone to find.

1. **The off-site leg is a configuration, not code.** `--mirror` writes to any
   folder, including one a cloud client watches, but the project ships no
   uploader and no encryption step. The encrypt-and-upload command is the
   shop's to choose.
2. **No point-in-time recovery.** Binary logging is not enabled, so recovery
   lands on the last dump.
3. **Scheduling is external.** Task Scheduler or cron, not a daemon inside the
   application — deliberately, because a scheduler that only runs while the
   app is open is not a scheduler.
4. **Restore drills are manual.** `--drill` exists; nothing forces anyone to
   run it monthly.
