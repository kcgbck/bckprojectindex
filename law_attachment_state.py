"""Durable attachment budget for the isolated GitHub validation state branch."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
import json
import re
import tempfile
from time import monotonic, sleep
from uuid import uuid4

from law_attachment_daily import KST, SLOT_LIMIT, daily_ledger
from law_publication import git, remote_commit, snapshot_tree
from law_release_package import COMMIT, digest, encoded, require


REF = "refs/heads/codex/law-v22-validation-ledger"
T25_LEDGER_REF = "refs/heads/codex/law-v22-t25-ledger"
LIVE_RETRY_LEDGER_REF = "refs/heads/codex/law-v22-live-retry-r2-ledger"
SCHEDULER_CARRY_LEDGER_REF = "refs/heads/codex/law-scheduler-carry-ledger-r2"
GRANT_SIZE = 8
FILES = {
    "control": ("version,first_day,pause_until,reason", "version"),
    "requests": ("day,slot,seq,category,started", "day,slot"),
    "work": ("seq,identity,category,state,attempted,verified,digest", "seq"),
}


class LedgerState:
    def __init__(self, repository, stream, *, initialize=False, target=REF):
        require(COMMIT.fullmatch(stream), "Expected the validation code commit")
        require(target in (REF, T25_LEDGER_REF, LIVE_RETRY_LEDGER_REF, SCHEDULER_CARRY_LEDGER_REF),
                "Unapproved ledger branch")
        self.repository = repository
        self.target = target
        self.stream = stream
        self.owner = uuid4().hex
        self.last_push = 0.0
        self.on_github = git(repository, "remote", "get-url", "origin").strip().startswith(b"https://github.com/")
        self.commit = remote_commit(repository, target)
        self.grant = None
        self.order = ()
        self.phase = "ready"
        self.restored_grant = 0
        self.inherited_charge = 0
        self.receipts = []
        self.loaded = None
        if initialize:
            require(self.commit is None, "Validation state already exists")
        else:
            require(self.commit is not None, "Missing durable attachment state")
            git(repository, "fetch", "--no-tags", "origin", self.commit)
            require(git(repository, "ls-tree", "--name-only", self.commit).decode().splitlines()
                    == ["ledger.json", "manifest.json"], "Unexpected durable ledger files")
            payload = git(repository, "show", f"{self.commit}:ledger.json")
            manifest = json.loads(git(repository, "show", f"{self.commit}:manifest.json"))
            parents = git(repository, "cat-file", "-p", self.commit).split(b"\n\n", 1)[0].splitlines()
            parent, = [line[7:].decode() for line in parents if line.startswith(b"parent ")] or [None]
            require(manifest == {"schema": 1, "stream": stream, "parent": parent, "sha256": digest(payload)},
                    "Durable ledger stream, parent or digest mismatch")
            self.loaded = json.loads(payload)
            self.phase = self.loaded["phase"]
            self.receipts = self.loaded.get("receipts", [])

    def save(self, daily):
        state = {"day": daily.day, "phase": self.phase, "grant": self.grant, "rows": {}}
        if self.receipts:
            state["receipts"] = self.receipts
        for table, (columns, order) in FILES.items():
            if table == "requests":
                # Older daily totals stay in the branch history.
                yesterday = datetime.fromisoformat(daily.day).date() - timedelta(days=1)
                rows = daily.db.execute(f"SELECT {columns} FROM requests WHERE day>=? ORDER BY {order}",
                                        (yesterday.isoformat(),))
            else:
                rows = daily.db.execute(f"SELECT {columns} FROM {table} ORDER BY {order}")
            state["rows"][table] = rows.fetchall()
        raw = (json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        manifest = encoded({"schema": 1, "stream": self.stream, "parent": self.commit, "sha256": digest(raw)})
        with tempfile.TemporaryDirectory() as folder:
            scratch = Path(folder)
            ledger = scratch / "ledger.json"
            meta = scratch / "manifest.json"
            ledger.write_bytes(raw)
            meta.write_bytes(manifest)
            tree = snapshot_tree(self.repository, {"ledger.json": ledger, "manifest.json": meta}, scratch)
            parent = ["-p", self.commit] if self.commit else []
            commit = git(self.repository, "-c", "user.name=law-v2[bot]", "-c",
                         "user.email=law-v2@users.noreply.github.com", "commit-tree", tree, *parent,
                         "-m", f"Checkpoint attachment ledger {daily.day} {self.owner}").decode().strip()
            require(remote_commit(self.repository, self.target) == self.commit, "Durable ledger advanced in another run")
            if self.on_github:
                sleep(max(0, 11 - (monotonic() - self.last_push)))
            git(self.repository, "push", "--no-follow-tags", "origin", f"{commit}:{self.target}")
            self.last_push = monotonic()
            require(remote_commit(self.repository, self.target) == commit, "Durable ledger push could not be verified")
            self.commit = commit

    def restore(self, daily):
        if not self.loaded:
            return
        previous_day = self.loaded["day"]
        require(datetime.fromisoformat(previous_day).date().isoformat() == previous_day and previous_day <= daily.day,
                "Durable ledger clock moved backwards")
        with daily.db:
            daily.db.execute("DELETE FROM control")
            for table, (columns, _) in FILES.items():
                places = ",".join("?" for _ in columns.split(","))
                daily.db.executemany(f"INSERT INTO {table}({columns}) VALUES({places})", self.loaded["rows"][table])
            grant = self.loaded["grant"]
            if grant:
                opened = datetime.fromisoformat(grant["opened"])
                require(grant["day"] == previous_day and 1 <= grant["through"] <= SLOT_LIMIT
                        and opened.tzinfo is not None and opened.astimezone(KST).date().isoformat() == previous_day
                        and 1 <= len(set(grant["ids"])) == len(grant["ids"]) <= GRANT_SIZE
                        and all(re.fullmatch(r"[0-9]+", seq) for seq in grant["ids"]),
                        "Invalid interrupted grant")
                used, = daily.db.execute("SELECT count(*) FROM requests WHERE day=?", (previous_day,)).fetchone()
                require(used <= grant["through"], "Interrupted grant below recorded requests")
                self.restored_grant = grant["through"] - used
                daily.db.executemany("INSERT INTO requests VALUES(?,?,?,?,?)",
                    ((previous_day, n, "", "unconfirmed", grant["opened"])
                     for n in range(used + 1, grant["through"] + 1)))
                # Any selected file in this interrupted grant may have reached the server.
                daily.db.executemany(
                    "UPDATE work SET state='RESERVED',attempted=? WHERE seq=? AND state!='DONE'",
                    ((grant["opened"], seq) for seq in grant["ids"]))
        self.inherited_charge = daily.used()

    def reserve(self, daily, seq):
        if self.grant and seq in self.grant["ids"] and daily.used() < self.grant["through"]:
            return
        capacity = min(GRANT_SIZE, daily.ceiling - daily.used())
        require(capacity > 0, "No slots left for a durable reservation")
        if seq in self.order:
            start = self.order.index(seq)
            ids = list(self.order[start:start + capacity])
        else:
            ids = [seq]  # An annex fallback discovered after the main collection.
            capacity = 1
        self.grant = {"day": daily.day, "opened": daily.now().isoformat(),
                      "ids": ids, "through": daily.used() + capacity}
        self.save(daily)

    def finish(self, daily):
        self.grant = None
        self.save(daily)


@contextmanager
def durable_daily(repository, stream, *, initialize=False, clock=lambda: datetime.now(KST), transport=None,
                  target=REF):
    state = LedgerState(repository, stream, initialize=initialize, target=target)
    first = state.loaded["rows"]["control"][0][1] if state.loaded else None
    with tempfile.TemporaryDirectory() as folder:
        with daily_ledger(Path(folder) / "daily.sqlite3", initialize=True, clock=clock,
                          transport=transport, durable=state) as daily:
            state.restore(daily)
            if first:
                daily.first = datetime.fromisoformat(first).replace(tzinfo=KST)
            if initialize:
                state.save(daily)
            yield daily, state
            state.finish(daily)
