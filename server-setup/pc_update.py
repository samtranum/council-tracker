"""
pc_update.py - update the council document archive from a home PC
==================================================================

Dublin City Council's website refuses connections from the Hetzner server
(HTTP 403), but works from a home connection. This script, run daily on the PC
(Windows Task Scheduler), does the crawl here and sends the results to the server:

  1. downloads the server's current index.json,
  2. runs council_crawler.py's crawl on it (new meetings, late papers, and filling
     in council/committee names) - text files are written to a local folder,
  3. uploads the new text files, then the updated index (swapped in atomically).

Settings can be changed with environment variables:
  COUNCIL_SERVER   (default root@178.105.145.32)
  COUNCIL_SSH_KEY  (default: ~/.ssh/council_key)
  COUNCIL_REMOTE   (default /opt/dcc-search)
"""

import contextlib
import hashlib
import os
import shutil
import subprocess
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
WORK = os.environ.get("COUNCIL_WORK", os.path.join(HOME, "council-crawl"))
# settings.json (written by setup_pc.ps1) holds the SSH key that works.
try:
    import json as _json
    with open(os.path.join(WORK, "settings.json"), encoding="utf-8-sig") as _f:
        SETTINGS = _json.load(_f)
except (OSError, ValueError):
    SETTINGS = {}
SERVER = os.environ.get("COUNCIL_SERVER", SETTINGS.get("server", "root@178.105.145.32"))
SSH_KEY = os.environ.get("COUNCIL_SSH_KEY", SETTINGS.get("ssh_key", os.path.join(HOME, ".ssh", "council_key")))
REMOTE = os.environ.get("COUNCIL_REMOTE", SETTINGS.get("remote", "/opt/dcc-search")).rstrip("/")
LOG = os.path.join(WORK, "log.txt")

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=30"]
if SSH_KEY and os.path.exists(SSH_KEY):
    SSH_OPTS = ["-i", SSH_KEY] + SSH_OPTS


def run(cmd, what):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"FAILED: {what}\n{(r.stderr or r.stdout).strip()}")
    return r.stdout


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def update():
    sys.path.insert(0, HERE)
    import council_crawler as cc

    data_dir = os.path.join(WORK, "data")
    shutil.rmtree(data_dir, ignore_errors=True)       # only this run's new files go up
    os.makedirs(data_dir, exist_ok=True)
    local_index = os.path.join(WORK, "index.json")

    cc.log(f"Downloading the index from {SERVER}")
    run(["scp"] + SSH_OPTS + [f"{SERVER}:{REMOTE}/index.json", local_index], "download index.json")
    before = sha(local_index)

    # At most 150 meetings per run, newest first, so each run finishes and uploads
    # even if the laptop is closed soon after; older meetings follow in later runs.
    council = dict(cc.COUNCILS["dcc"], index=local_index, data_dir=data_dir,
                   record_data_dir=f"{REMOTE}/data", max_meetings=150)
    if not cc.crawl_council("dcc", council, full_history="--full" in sys.argv):
        raise SystemExit("Crawl did not complete (see above).")

    if sha(local_index) == before:
        cc.log("Nothing changed - nothing to upload.")
        return

    folders = sorted(d for d in os.listdir(data_dir)
                     if d.startswith("meeting_") and os.listdir(os.path.join(data_dir, d)))
    if folders:
        cc.log(f"Uploading text files for {len(folders)} meeting(s)")
        for i in range(0, len(folders), 40):
            batch = [os.path.join(data_dir, d) for d in folders[i:i + 40]]
            run(["scp", "-r"] + SSH_OPTS + batch + [f"{SERVER}:{REMOTE}/data/"], "upload text files")
    cc.log("Uploading the updated index")
    run(["scp"] + SSH_OPTS + [local_index, f"{SERVER}:{REMOTE}/.index-upload.json"], "upload index")
    run(["ssh"] + SSH_OPTS + [SERVER,
         f"cp -p {REMOTE}/index.json {REMOTE}/index.json.previous && "
         f"python3 -c \"import json; json.load(open('{REMOTE}/.index-upload.json'))\" && "
         f"chmod 644 {REMOTE}/.index-upload.json && mv {REMOTE}/.index-upload.json {REMOTE}/index.json"],
        "swap in the new index")
    cc.log(f"Server updated: {council.get('new_documents', 0)} new documents.")


def main():
    os.makedirs(WORK, exist_ok=True)
    if os.path.exists(LOG) and os.path.getsize(LOG) > 5 * 1024 * 1024:
        os.replace(LOG, LOG + ".old")
    quiet = "--quiet" in sys.argv                       # used by the scheduled task
    with open(LOG, "a", encoding="utf-8") as logf:
        out = logf if quiet else Tee(sys.stdout, logf)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            print(f"\n===== {datetime.now():%Y-%m-%d %H:%M} pc_update =====", flush=True)
            try:
                update()
                return 0
            except SystemExit as e:
                print(e, flush=True)
                return 1
            except Exception as e:
                print(f"ERROR: {e!r}", flush=True)
                return 1


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            try:
                st.write(s)
            except UnicodeEncodeError:
                st.write(s.encode("ascii", "replace").decode())
        return len(s)

    def flush(self):
        for st in self.streams:
            st.flush()


if __name__ == "__main__":
    sys.exit(main())
