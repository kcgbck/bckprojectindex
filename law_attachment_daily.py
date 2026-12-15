"""Opt-in C03 attachment checks. One durable ledger per isolated stream, never per run."""
from contextlib import contextmanager, closing
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic
import sqlite3
from urllib.request import build_opener

from collect_law_attachments import Transfer, download, official_sequence
from law_attachment_priority import ROOT, annex_key, classify
from law_attachment_rotation import IdentityRedirect, KST, RequestBudget, RequestDeferred, SLOT_LIMIT
from law_release_package import encoded, read_json, require
from law_revision_refresh import (OBSERVATION_BYTES, OBSERVATION_SECONDS, allowed_type, readable_transfer,
                                  receive_changed, refresh_plan)

SCHEMA = """
CREATE TABLE control (version INTEGER, first_day TEXT, pause_until TEXT, reason TEXT);
CREATE TABLE requests (day TEXT, slot INTEGER, seq TEXT, category TEXT, started TEXT,
                       PRIMARY KEY(day,slot), CHECK(slot BETWEEN 1 AND 96));
CREATE TABLE work (seq TEXT PRIMARY KEY, identity TEXT, category TEXT, state TEXT, attempted TEXT,
                   verified TEXT, digest TEXT, body BLOB);
"""
URGENT_HEADROOM = 9  # Balanced targets of 59 weekly and 28 monthly leave 9 of 96 slots.


@contextmanager
def daily_ledger(path, *, initialize=False, clock=lambda: datetime.now(KST), transport=None, durable=None):
    """Explicit bootstrap only. Missing, corrupt or concurrently owned ledgers stop the run."""
    path = Path(path).resolve()
    with closing(sqlite3.connect(str(path) + ".lock", timeout=0)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        if initialize:
            path.touch(exist_ok=False)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, check_same_thread=False)) as db:
            if initialize:
                db.executescript(SCHEMA)
                with db:
                    db.execute("INSERT INTO control VALUES(1,?,NULL,NULL)", (clock().astimezone(KST).date().isoformat(),))
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Damaged request ledger")
            first, = db.execute("SELECT first_day FROM control WHERE version=1").fetchall()
            yield DailyChecks(db, clock, first[0], transport, durable)


class DailyChecks(RequestBudget):
    def __init__(self, db, clock, first, transport, durable=None):
        super().__init__(spacing=1 if transport is None else 0, seconds=35 * 60)
        self.db, self.clock, self.transport = db, clock, transport
        self.durable = durable
        self.ceiling = SLOT_LIMIT
        self.first = datetime.fromisoformat(first).replace(tzinfo=KST)
        self.day = self.now().date().isoformat()
        latest = self.db.execute("SELECT max(day) FROM requests").fetchone()[0]
        require(self.day >= (latest or first), "C03 clock moved backwards")
        self.attempted = set()
        self.index = {}
        self.restored = set()
        self.held = set()
        self.published = set()
        self.live = False
        self.sent = 0
        self.metrics = {}
        self.first_due = {}
        self.transfer_lock = Lock()

    def now(self):
        return self.clock().astimezone(KST)

    def used(self):
        return self.db.execute("SELECT count(*) FROM requests WHERE day=?", (self.day,)).fetchone()[0]

    def https_request(self, request):
        # This handler runs again on every allowed redirect, before the socket is opened.
        seq = official_sequence(request.full_url)
        super().https_request(request)
        now = self.now()
        pause, = self.db.execute("SELECT pause_until FROM control").fetchone()
        slot = self.used() + 1
        if (now.date().isoformat() != self.day or slot > self.ceiling
                or pause and now < datetime.fromisoformat(pause)):
            raise RequestDeferred()
        if self.durable:
            self.durable.reserve(self, seq)
            now = self.now()
            if now.date().isoformat() != self.day:
                raise RequestDeferred()
        with self.db:
            category, = self.db.execute("SELECT category FROM work WHERE seq=?", (seq,)).fetchone()
            self.db.execute("INSERT INTO requests VALUES(?,?,?,?,?)", (self.day, slot, seq, category, now.isoformat()))
            self.db.execute("UPDATE work SET state='RESERVED',attempted=? WHERE seq=?", (now.isoformat(), seq))
        self.sent += 1
        self.metrics.setdefault(seq, {"requests": 0, "received_bytes": 0, "elapsed_ms": 0})["requests"] += 1
        return request

    def https_response(self, request, response):
        value = response.headers.get("Retry-After")
        if response.code in (403, 429, 503) or value is not None:
            now = self.now()
            try:
                until = (now + timedelta(seconds=int(value)) if value and value.isdecimal()
                         else parsedate_to_datetime(value or "").astimezone(KST))
            except (ValueError, TypeError, OverflowError):
                until = now + timedelta(days=1)
            with self.db:
                self.db.execute("UPDATE control SET pause_until=?, reason=?",
                                (max(until, now + timedelta(seconds=1)).isoformat(), str(response.code)))
            self.stop_status = response.code
            if self.durable:
                self.durable.save(self)
        return response

    def plan(self, index, groups, changed, *, fresh=None):
        assigned = [s for group in groups.values() for s in group if s in index]
        require(len(assigned) == len(set(assigned)) and set(assigned) == index.keys()
                and changed.keys() <= index.keys(), "Incomplete C03 assignment")
        self.index = index
        self.changed = changed
        fresh = changed.keys() if fresh is None else set(fresh)
        self.published = set()
        now = self.now()
        critical = []
        regular = []
        urgent = []
        previous = {seq: tuple(record) for seq, *record in self.db.execute(
            "SELECT seq,identity,state,attempted,verified,digest,body IS NOT NULL FROM work")}
        self.periods = {}
        self.rehydrate = []
        with self.db:
            for name, days in (("weekly", 7), ("monthly", 30), ("on_change", None)):
                for pos, seq in enumerate(groups[name]):
                    if seq not in index:
                        continue
                    self.periods[seq] = days
                    if days:
                        self.first_due[seq] = self.first + timedelta(days=pos % days)
                    row = index[seq]
                    proof = row.get("verification", {})
                    key = self.identity(seq)
                    old, state, attempt, verified, digest, cached = previous.get(seq, (None,) * 6)
                    if state == "RESERVED" and attempt[:10] == self.day:
                        self.held.add(seq)
                        continue  # Unknown wire outcome. Never replay this reservation on its KST day.
                    published = (state == "DONE" and seq not in fresh and verified and digest
                                 and proof.get("last_verified_at") == verified
                                 and proof.get("last_verified_sha256") == digest)
                    if old != key and old is not None:
                        if seq in changed and not published:
                            state = "PENDING"
                        elif state == "DONE":
                            # Refreshing a related annex does not invalidate this published proof.
                            self.db.execute("UPDATE work SET identity=? WHERE seq=?", (key, seq))
                    last = verified or proof.get("last_verified_at")
                    due = None
                    ready = False
                    if days:
                        if last:
                            due = datetime.fromisoformat(last).astimezone(KST) + timedelta(days=days)
                            # Spread an inherited cohort before the first local check. Thereafter,
                            # aim one KST day ahead of the true deadline to leave room for retries.
                            lead = 1 if attempt else 3
                        else:
                            due = self.first_due[seq]
                            lead = 1
                        ready = now.date() >= due.date() - timedelta(days=lead)
                    status = proof.get("status")
                    failed = status not in (None, "COLLECTED", "PDF_ALTERNATIVE", "REFERENCE_ONLY", "BUDGET_DEFERRED")
                    if state == "DONE" and not ready:
                        if published:
                            self.published.add(seq)
                        # Recover a completed regular check lost before candidate assembly as well.
                        previous_at = proof.get("last_verified_at")
                        if (not self.durable or cached) and (seq in changed or not previous_at
                                or datetime.fromisoformat(previous_at) < datetime.fromisoformat(verified)):
                            self.rehydrate.append(seq)
                        continue
                    if state and state not in ("DONE", "PENDING"):
                        reason = "retry"
                    elif seq in changed:
                        reason = "changed"
                    elif failed and not verified:
                        reason = "retry"
                    elif state == "PENDING" or ready or (not days and status == "BUDGET_DEFERRED"):
                        reason = name if days else "retry"
                    else:
                        continue
                    self.db.execute("""INSERT INTO work(seq,identity,category,state,verified,digest)
                        VALUES(?,?,?,'PENDING',?,?) ON CONFLICT(seq) DO UPDATE SET
                        identity=excluded.identity,category=excluded.category,state='PENDING',
                        verified=coalesce(work.verified,excluded.verified),body=NULL""",
                        (seq, key, reason, last, proof.get("last_verified_sha256")))
                    if due and due.date() <= now.date():
                        critical.append((due, seq))
                    elif reason in ("changed", "retry"):
                        urgent.append((reason, seq))
                    else:
                        regular.append((due, seq))
        used_urgent, = self.db.execute(
            "SELECT count(*) FROM requests WHERE day=? AND category IN ('changed','retry','fallback')",
            (self.day,)).fetchone()
        credits = max(0, URGENT_HEADROOM - used_urgent)
        urgent_ids = [seq for _, seq in sorted(urgent, key=lambda pair: (pair[0] != "retry", pair[1]))]
        return ([seq for _, seq in sorted(critical)] + urgent_ids[:credits]
                + [seq for _, seq in sorted(regular)] + urgent_ids[credits:])

    def identity(self, seq):
        row = self.index[seq]
        return sha256(encoded([row["url"], row["kind"], row["owners"], self.changed.get(seq)])).hexdigest()

    def fetch(self, url, maximum):
        with self.transfer_lock:
            seq = official_sequence(url)
            counters = self.metrics.setdefault(seq, {"requests": 0, "received_bytes": 0, "elapsed_ms": 0})
            start = monotonic()
            result = self._fetch(url, maximum)
            counters["completed_at"] = self.now().isoformat()
            counters["received_bytes"] += result.received
            counters["elapsed_ms"] += round((monotonic() - start) * 1000)
            return result

    def _fetch(self, url, maximum):
        seq = official_sequence(url)
        # A periodic hash change can introduce more annex dependencies or a PDF fallback.
        with self.db:
            self.db.execute("""INSERT OR IGNORE INTO work(seq,identity,category,state)
                               VALUES(?,?,'fallback','PENDING')""", (seq, self.identity(seq)))
        state, attempt, digest, body = self.db.execute(
            "SELECT state,attempted,digest,body FROM work WHERE seq=?", (seq,)).fetchone()
        if state == "DONE" and body is None and (
                seq in self.published or self.durable and attempt and attempt[:10] == self.day):
            return Transfer("BUDGET_DEFERRED", None, 0, 0, "Verified body unavailable")
        if state == "DONE" and (seq in self.rehydrate or seq in self.attempted):
            require(body and sha256(body).hexdigest() == digest, "C03 cache digest mismatch")
            self.restored.add(seq)
            transfer = Transfer("RECEIVED", body, 0, 0)
            if self.live:
                require(readable_transfer(transfer).payload, "Unreadable C03 cached attachment")
            return transfer
        if seq in self.attempted or state == "RESERVED" and attempt[:10] == self.day:
            return Transfer("BUDGET_DEFERRED", None, 0, 0)
        if self.used() >= self.ceiling or self.stop_status:
            return Transfer("BUDGET_DEFERRED", None, 0, 0)
        if state == "DONE":
            with self.db:
                self.db.execute("UPDATE work SET state='PENDING',category='fallback' WHERE seq=?", (seq,))
        self.attempted.add(seq)
        handlers = [IdentityRedirect(), self]
        if self.transport is not None:
            handlers.append(self.transport)
        try:
            transfer = download(url, maximum, opener=build_opener(*handlers), attempts=1)
        except RequestDeferred:
            return Transfer("BUDGET_DEFERRED", None, 0, 0)
        if self.live:
            transfer = readable_transfer(transfer)
        payload = transfer.payload
        with self.db:
            if payload and allowed_type(payload, self.index[seq]["kind"]):
                self.db.execute("UPDATE work SET state='DONE',verified=?,digest=?,body=? WHERE seq=?",
                                (self.now().isoformat(), sha256(payload).hexdigest(), payload, seq))
            else:
                self.db.execute("UPDATE work SET state='FAILED' WHERE seq=?", (seq,))
        return transfer

    def collect(self, cache, index, groups, changed, *, fresh=None):
        selected = self.plan(index, groups, changed, fresh=fresh)
        if self.durable:
            self.durable.order = selected
        # Use durable, hash-checked bytes for downstream checks without HTTP.
        restore = sorted(self.rehydrate)
        observed, received = receive_changed(cache, index, restore + selected, self.fetch,
            budget=OBSERVATION_BYTES, seconds=OBSERVATION_SECONDS, workers=1, ordered=True)
        # A missed deadline must invalidate an affected PASS even without a new HTTP attempt.
        for seq in self.held:
            observed[seq] = {"status": "BUDGET_DEFERRED", "failure_detail": "RESERVED"}
        return observed, received, sum(row["status"] == "BUDGET_DEFERRED" for row in observed.values())

    def verified_at(self, seq):
        row = self.db.execute("SELECT verified FROM work WHERE seq=? AND state='DONE'", (seq,)).fetchone()
        return row and row[0]

    def report(self):
        pause, reason = self.db.execute("SELECT pause_until,reason FROM control").fetchone()
        return {"day_kst": self.day, "run_requests": self.sent, "requests": self.used(), "remaining": SLOT_LIMIT - self.used(),
                "by_category": dict(self.db.execute(
                    "SELECT category,count(*) FROM requests WHERE day=? GROUP BY category", (self.day,))),
                "states": dict(self.db.execute("SELECT state,count(*) FROM work GROUP BY state")),
                "restored": len(self.restored), "pause_until": pause, "pause_reason": reason}


def collect_current(daily, cache, old_index, catalog, rows, before, after, impact, stale):
    daily.live = True
    samples = read_json(ROOT / "verification/law-v22-material-audit.json")["priority"]
    groups, _ = classify(old_index, catalog, {annex_key(item) for item in samples})
    index, mandatory, _, _ = refresh_plan(old_index, rows, before, after, impact, stale)
    for seq in mandatory & old_index.keys():
        index[seq].setdefault("verification", old_index[seq].get("verification", {}))
    groups["on_change"].extend(sorted(index.keys() - old_index.keys()))
    # Stable even when the next collection only changes the batch timestamp.
    changed = {seq: sorted({after["docs"][key]["version"]["normalized_source_sha256"]
                            for key in owners}) for seq, owners in
               owner_keys(index, mandatory, after).items()}
    return daily.collect(cache, index, groups, changed, fresh=impact["revalidate_attachment_ids"])


def owner_keys(index, mandatory, after):
    keys = {doc["version"]["source_key"]: key for key, doc in after["docs"].items()}
    return {seq: {keys[o["source_key"]] for o in index[seq]["owners"]} for seq in mandatory}
