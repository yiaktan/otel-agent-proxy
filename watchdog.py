#!/usr/bin/env python3
"""Keep the OTel proxy alive.

config.yaml points model.base_url at this proxy, so a dead proxy means Hermes cannot make a single
model call. Runs from cron every 5 minutes and restarts the proxy if /healthz does not answer.
"""
import datetime, os, socket, subprocess

HOST = "127" + ".0.0.1"
PORT = 8110
HERE = os.path.dirname(os.path.abspath(__file__))
START = os.environ.get("PROXY_START", os.path.join(HERE, "start.sh"))
LOG = os.environ.get("PROXY_LOG", os.path.join(HERE, "watchdog.log"))


def healthy():
    try:
        s = socket.create_connection((HOST, PORT), timeout=3)
    except OSError:
        return False
    try:
        s.sendall(b"GET /healthz HTTP/1.1\r\nHost: proxy\r\nConnection: close\r\n\r\n")
        return s.recv(64).startswith(b"HTTP/1.1 200")
    except OSError:
        return False
    finally:
        s.close()


def main():
    if healthy():
        return
    with open(LOG, "a") as fh:
        fh.write("%s proxy unhealthy, restarting\n" % datetime.datetime.now().isoformat(timespec="seconds"))
        r = subprocess.run([START], capture_output=True, text=True)
        fh.write((r.stdout or "") + (r.stderr or ""))
    if not healthy():
        open(LOG, "a").write("still unhealthy after restart\n")


if __name__ == "__main__":
    main()
