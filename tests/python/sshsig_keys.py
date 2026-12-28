"""SSHSIG test keys made by the system's own ssh-keygen, so the tests that
need an SSHSIG signature run wherever the helper would check one - without
the `cryptography` package, which only the release signer uses."""
import base64
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from absh import signing  # noqa: E402

TOOL = signing.ssh_keygen()
WHY_NOT = "no ssh-keygen with SSHSIG support (OpenSSH 8.1+) at a system path"


class SshKey:
    """An Ed25519 key pair in a private temporary folder."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="absh-sshkey-"))
        self.path = self.dir / "key"
        subprocess.run([str(TOOL), "-q", "-t", "ed25519", "-N", "", "-C", "test",
                        "-f", str(self.path)], check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        blob = base64.b64decode(self.path.with_suffix(".pub").read_text().split()[1])
        self.public = blob[-32:]            # string "ssh-ed25519", string key

    def sign(self, data, namespace=signing.SSH_NAMESPACE):
        f = self.dir / "data"
        f.write_bytes(data)
        out = f.with_name("data.sig")
        out.unlink(missing_ok=True)
        subprocess.run([str(TOOL), "-Y", "sign", "-f", str(self.path), "-n", namespace,
                        str(f)], check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return out.read_bytes()

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)
