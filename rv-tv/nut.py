"""A small NUT (Network UPS Tools) client: reads a UPS and sends it commands over the plain-text protocol on TCP 3493.
Standard library only, Python 3.9-compatible; tvserver.py and upswatch.py both use it.

    read_vars("starlink-ups.lan")                       -> {"ups.status": "OL", "battery.charge": "100", ...}
    command("starlink-ups.lan", "shutdown.return", user="u", password="p")
    set_var("starlink-ups.lan", "ups.delay.shutdown", "20", user="u", password="p")
Any failure raises NutError with the server's words (ERR DATA-STALE, ERR ACCESS-DENIED, ...) or the socket error.
"""
import re
import socket

PORT = 3493
_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")


class NutError(Exception):
    pass


class _Conn:
    def __init__(self, host, port, timeout):
        try:
            self.s = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise NutError("cannot reach %s:%s (%s)" % (host, port, e))
        self.f = self.s.makefile("rb")

    def ask(self, line):
        try:
            self.s.sendall((line + "\n").encode())
            got = self.f.readline()
        except OSError as e:
            raise NutError("connection lost (%s)" % e)
        if not got:
            raise NutError("connection closed")
        return got.decode("utf-8", "replace").rstrip("\r\n")

    def lines_until(self, end):
        out = []
        while True:
            try:
                got = self.f.readline()
            except OSError as e:                 # the bridge stalled part-way through its reply (2026-12-16)
                raise NutError("connection lost (%s)" % e)
            if not got:
                raise NutError("connection closed")
            t = got.decode("utf-8", "replace").rstrip("\r\n")
            if t == end:
                return out
            out.append(t)

    def close(self):
        try:
            self.s.sendall(b"LOGOUT\n")
        except OSError:
            pass
        for c in (self.f, self.s):
            try:
                c.close()
            except OSError:
                pass


def _check(word, what):
    if not _SAFE.match(str(word)):
        raise NutError("bad %s: %r" % (what, word))
    return str(word)


def _quote(v):
    return '"%s"' % str(v).replace("\\", "\\\\").replace('"', '\\"')


def read_vars(host, ups="ups", port=PORT, timeout=5.0):
    c = _Conn(host, port, timeout)
    try:
        first = c.ask("LIST VAR %s" % _check(ups, "UPS name"))
        if first.startswith("ERR"):
            raise NutError(first)
        if first != "BEGIN LIST VAR %s" % ups:
            raise NutError("unexpected reply: %s" % first[:80])
        out = {}
        for t in c.lines_until("END LIST VAR %s" % ups):
            m = re.match(r'^VAR \S+ (\S+) "(.*)"$', t)
            if m:
                out[m.group(1)] = m.group(2).replace('\\"', '"').replace("\\\\", "\\")
        return out
    finally:
        c.close()


def _login(c, ups, user, password):
    for line in ("USERNAME %s" % _quote(user), "PASSWORD %s" % _quote(password), "LOGIN %s" % ups):
        r = c.ask(line)
        if not r.startswith("OK"):
            raise NutError("%s (%s)" % (r, line.split(" ")[0]))


def command(host, cmd, user, password, ups="ups", port=PORT, timeout=5.0):
    """INSTCMD, for example shutdown.return. Needs the NUT username and password set on the bridge."""
    c = _Conn(host, port, timeout)
    try:
        _login(c, _check(ups, "UPS name"), user, password)
        r = c.ask("INSTCMD %s %s" % (ups, _check(cmd, "command")))
        if not r.startswith("OK"):
            raise NutError(r)
        return r
    finally:
        c.close()


def set_var(host, var, value, user, password, ups="ups", port=PORT, timeout=5.0):
    c = _Conn(host, port, timeout)
    try:
        _login(c, _check(ups, "UPS name"), user, password)
        r = c.ask("SET VAR %s %s %s" % (ups, _check(var, "variable"), _quote(value)))
        if not r.startswith("OK"):
            raise NutError(r)
        return r
    finally:
        c.close()


def flags(status):
    """'OL CHRG' -> {"OL", "CHRG"}."""
    return set(str(status or "").split())
