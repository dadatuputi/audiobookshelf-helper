"""Round-trip the real engine, then the host protocol, on this OS.

Against a fake library and a fake "device" directory: catches the
path-separator and encoding bugs that unit tests on Linux alone would miss.
CI runs it on every OS and Python the native host is tested on:

    python tests/host_smoke.py      # from the repository root
"""
import json, struct, subprocess, sys, tempfile, pathlib
sys.path.insert(0, ".")
from absh import device, sync, index

# 1. The engine, downloading from a stand-in server onto a fake device.
tmp = pathlib.Path(tempfile.mkdtemp())
dev = tmp / "dev"
dev.mkdir(parents=True)

class Resp:
    headers = {"Content-Type": "audio/mp4",
               "Content-Disposition": 'attachment; filename="Title.m4b"'}
    def __init__(self): self.body = b"x" * 2048
    def read(self, n=-1):
        out, self.body = (self.body, b"") if n is None or n < 0 else (self.body[:n], self.body[n:])
        return out
    def __enter__(self): return self
    def __exit__(self, *a): return False

class Client:
    def __init__(self): self.fetched = []
    def open_download(self, item_id, timeout=None):
        self.fetched.append(item_id); return Resp()

client = Client()
item = {"id": "i1", "title": "Title", "author": "Author",
        "series": "", "relPath": "Author/Title", "numTracks": 1, "size": 2048}
opts = {"devicePath": str(dev), "subdir": "AUDIOBOOKS", "renameM4b": True,
        "folderTemplate": "{author} - {title}"}

rep = sync.pull(client, [item], opts)
assert rep["copied"] == 1 and not rep["errors"], rep
expected = dev / "AUDIOBOOKS" / "Author - Title.m4a"
assert expected.exists(), sorted(p.name for p in (dev / "AUDIOBOOKS").iterdir())

st = device.status(str(dev), "AUDIOBOOKS", [item])
assert [b["matchedBy"] for b in st["both"]] == ["id"], st
assert st["serverOnly"] == [] and st["deviceOnly"] == [], st

rep = sync.pull(client, [item], opts)
assert rep["skipped"] == 1 and client.fetched == ["i1"], \
    "a re-run must not download the book again"

rep = sync.remove(["Author - Title.m4a"], opts)
assert rep["removed"] == ["Author - Title.m4a"], rep
assert not expected.exists(), "remove did not delete the file"
assert index.load(str(dev))["entries"] == {}, "index not cleaned up"

bad = sync.remove(["../../escape"], opts)
assert bad["removed"] == [] and bad["errors"], bad
print("engine OK - download, status, skip-on-rerun, remove, refusal")

# 2. The host binary the browser actually launches, on this OS.
cfgfile = tmp / "config.json"
cfgfile.write_text(json.dumps({"devicePath": str(tmp / "absent")}))
import os
env = dict(os.environ, ABSH_CONFIG=str(cfgfile))
# By request id: ping is answered as soon as it is read, so replies
# do not come back in the order they were asked.
msgs = [{"cmd": "ping", "rid": 1}, {"cmd": "status", "rid": 2}, {"cmd": "nope", "rid": 7}]
payload = b"".join(struct.pack("<I", len(b)) + b
                   for b in (json.dumps(m).encode() for m in msgs))
p = subprocess.run([sys.executable, "native/absh_host.py"], input=payload,
                   capture_output=True, timeout=120, env=env)
assert p.returncode == 0, p.stderr.decode()[:800]
out, replies, i = p.stdout, [], 0
while i < len(out):
    n = struct.unpack("<I", out[i:i + 4])[0]; i += 4
    replies.append(json.loads(out[i:i + n])); i += n
for r in replies:
    print("  host replied:", json.dumps(r)[:160])
assert len(replies) == 3, replies
by = {r["rid"]: r for r in replies}
assert by[1]["ok"] and by[1]["tags"] in ("mutagen", "builtin"), by
assert not by[2]["ok"] and "not mounted" in by[2]["error"], by
assert not by[7]["ok"], by
print("host OK - protocol, framing, request ids, errors as answers")
