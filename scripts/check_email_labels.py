"""Label patch self-check. Function level only: never boots the app or the pollers.

docker run --rm --network none -v $PWD:/app --entrypoint python -w /app \
  ghcr.io/odysseus-dev/odysseus:latest scripts/check_email_labels.py
"""
import os
import sys
import tempfile

sys.path.insert(0, "/app")
os.chdir("/app")
from routes.email import email_helpers as h  # noqa: E402
from routes.email import email_routes as r  # noqa: E402

h.SCHEDULED_DB = r.SCHEDULED_DB = os.path.join(tempfile.mkdtemp(), "t.db")
h._init_scheduled_db()
r._record_email_received_events = lambda *a, **k: None  # never fire mail events
UMLAUT_WIRE, UMLAUT = "Labels/B&APw-ro", "Büro"
QUOTED = 'Work "A" - x'


class Fake:
    """Folders: wire name -> list of Message-IDs. Refuses anything that writes."""

    def __init__(self, folders, fail=None):
        self.folders, self.fail, self.sel = folders, fail, None

    def list(self):
        lines = [b'(\\Noselect) "/" "Labels"', b'(\\Marked) "/" "INBOX"']
        lines += [('(\\Marked) "/" ' + r._q(n)).encode() for n in self.folders if n != "INBOX"]
        return "OK", lines

    def select(self, name, readonly=False):
        assert readonly is True
        self.sel = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if self.sel == self.fail:
            return "NO", [b""]
        return "OK", [str(len(self.folders[self.sel])).encode()]

    def _records(self):
        out = []
        for i, mid in enumerate(self.folders[self.sel], 1):
            out += [(f"{i} (UID {i * 10} BODY[HEADER.FIELDS (MESSAGE-ID)] {{9}}".encode(),
                     f"Message-ID: {mid}\r\n\r\n".encode()), b")"]
        return out

    def fetch(self, _set, query):
        assert "BODY.PEEK" in query
        return "OK", self._records()

    def noop(self):
        return "OK", [b""]

    def logout(self):
        return "BYE", [b""]

    def uid(self, cmd, *args):
        if cmd.upper() == "SEARCH":
            return "OK", [b" ".join(str(i * 10).encode() for i in range(1, len(self.folders[self.sel]) + 1))]
        assert cmd.upper() == "FETCH"
        if "RFC822.HEADER" not in args[-1]:
            assert "BODY.PEEK" in args[-1]
            return "OK", self._records()
        wanted = set((args[0].decode() if isinstance(args[0], bytes) else args[0]).split(","))
        out = []
        for i, mid in enumerate(self.folders[self.sel], 1):
            if str(i * 10) in wanted:
                out += [(f"{i} (UID {i * 10} FLAGS () RFC822.SIZE 1 RFC822.HEADER {{9}}".encode(),
                         f"Message-ID: {mid}\r\n\r\n".encode()), b")"]
        return "OK", out


# LIST parsing
assert r._parse_label_list_line(b'(\\Marked) "/" "Labels/Work - A"') == ("Labels/Work - A", "Work - A")
assert r._parse_label_list_line(b'(\\Noselect) "/" "Labels"') is None
assert r._parse_label_list_line(b'() "/" "Folders/x"') is None
assert r._parse_label_list_line(b'() "/" "Labels/a \\"b\\""') == ('Labels/a "b"', 'a "b"')
assert r._parse_label_list_line((b'() "/" {10}', b"Labels/lit")) == ("Labels/lit", "lit")
assert r._parse_label_list_line(b'() "/" Labels/atom') == ("Labels/atom", "atom")
assert r._decode_mutf7("A &- B&APw-") == "A & Bü"

folders = {UMLAUT_WIRE: ["<1@x>", "<2@x>"], "Labels/" + QUOTED: ["<2@x>"],
           "INBOX": ["<1@x>", "<9@x>", "<2@x>"]}


def labels(owner="alice", account="a1", mids=("<1@x>", "<2@x>", "<9@x>")):
    emails = [{"message_id": m, "tags": ["urgent"]} for m in mids]
    r._LABEL_TRIED[(owner, account)] = 1e18  # no background sync inside the test
    r._attach_labels(emails, owner, account)
    assert all(e["tags"] == ["urgent"] for e in emails)  # AI tags untouched
    return [e.get("labels", []) for e in emails]


r._sync_labels(Fake(folders), "alice", "a1")
assert labels() == [[UMLAUT], sorted([UMLAUT, QUOTED]), []]

# isolation
assert labels(owner="bob") == [[], [], []]
assert labels(account="a2") == [[], [], []]

# filter: UIDs of the selected folder, ascending, total = len
conn = Fake(folders)
conn.select('"INBOX"', readonly=True)
assert r._label_uids(conn, UMLAUT, "alice", "a1") == [b"10", b"30"]
assert r._label_uids(conn, QUOTED, "alice", "a1") == [b"30"]
assert r._label_uids(conn, UMLAUT, "bob", "a1") == []
assert r._label_uids(conn, UMLAUT.lower(), "alice", "a1") == []

# failure keeps old data
try:
    r._sync_labels(Fake({**folders, UMLAUT_WIRE: []}, fail="Labels/" + QUOTED), "alice", "a1")
    raise AssertionError("sync should have failed")
except RuntimeError:
    pass
assert labels()[0] == [UMLAUT]

# incomplete FETCH that still says OK keeps old data
short = Fake(folders)
short._records = lambda: []
try:
    r._sync_labels(short, "alice", "a1")
    raise AssertionError("incomplete sync should have failed")
except RuntimeError:
    pass
assert labels()[0] == [UMLAUT]
# raw non-ASCII Message-ID must not raise
assert isinstance(r._label_message_id(b"Message-ID: <\xfc\xff@x>\r\n\r\n"), str)

# success replaces; removed label disappears; no Labels/ hierarchy -> nothing
r._sync_labels(Fake({UMLAUT_WIRE: ["<9@x>"]}), "alice", "a1")
assert labels() == [[], [], [UMLAUT]]
r._sync_labels(Fake({"INBOX": []}), "alice", "a1")
assert labels() == [[], [], []]

# AI tag sanitiser unchanged
assert r._sanitize_visible_email_tags(["Urgent", "label:x", "Reply_Soon"]) == ["urgent", "reply-soon"]
# the real /list route: filter, total and pagination (no network, temp DB)
import asyncio  # noqa: E402

r._sync_labels(Fake(folders), "alice", "default")
r._LABEL_TRIED[("alice", "default")] = 1e18
r._imap_connect = lambda *a, **k: Fake(folders)
db = r._sql3.connect(r.SCHEDULED_DB)
with db:  # one AI-tagged mail that also carries both labels
    db.execute("INSERT INTO email_tags (message_id, owner, account_id, uid, folder, tags, created_at) "
               "VALUES ('<2@x>', 'alice', '', '30', 'INBOX', '[\"urgent\"]', 'now')")
db.close()
router = r.setup_email_routes()
list_emails = next(x.endpoint for x in router.routes if x.path.endswith("/list"))


def page(filter_, offset=0, refresh=0):
    res = asyncio.run(list_emails(
        folder="INBOX", limit=1, offset=offset, filter=filter_, from_addr=None, account_id=None,
        has_attachments=0, date_from=None, date_to=None, cached_only=0, cache_bust="1", refresh=refresh, owner="alice"))
    assert not res.get("error"), res["error"]
    return res["total"], [(e["uid"], e.get("labels")) for e in res["emails"]]


assert page("label:" + UMLAUT) == (2, [("30", sorted([UMLAUT, QUOTED]))])
assert page("label:" + UMLAUT, 1) == (2, [("10", [UMLAUT])])
assert page("label:" + QUOTED) == (1, [("30", sorted([UMLAUT, QUOTED]))])
assert page("label:nope") == (0, [])

# background sync: started by listing, one at a time, reported, then labels show
import threading  # noqa: E402
import time  # noqa: E402
gate, calls = threading.Event(), []


def slow_connect(*a, **k):
    calls.append(1)
    gate.wait(10)
    return Fake(folders)


r._imap_connect = slow_connect
mail = [{"message_id": "<1@x>"}]
assert r._attach_labels(mail, "carol", "c1") is True and "labels" not in mail[0]
assert r._attach_labels(mail, "carol", "c1") is True and len(calls) == 1
gate.set()
for _ in range(100):
    if not r._LABEL_BUSY:
        break
    time.sleep(0.05)
assert r._attach_labels(mail, "carol", "c1") is False and mail[0]["labels"] == [UMLAUT]
r._imap_connect = lambda *a, **k: Fake(folders)

# durable-index path carries labels too
idx = asyncio.run(list_emails(
    folder="INBOX", limit=5, offset=0, filter="all", from_addr=None, account_id=None, has_attachments=0,
    date_from=None, date_to=None, cached_only=1, cache_bust=None, refresh=0, owner="alice"))
assert idx["sync"]["source"] == "index" and any(e.get("labels") for e in idx["emails"])
# stale-while-revalidate path: served from the partial index, labels included
assert page("all") == (2, [("30", sorted([UMLAUT, QUOTED]))])
assert page("all", refresh=1)[0] == 3
assert page("tag:urgent") == (1, [("30", sorted([UMLAUT, QUOTED]))])
print("OK")
