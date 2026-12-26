"""The agent register: every agent is a service account in Authentik, so no service keeps a list of its own.

The same file is used by anythingllm-mcp and agentreports. Change both copies together.

An agent is an active or inactive account of type service_account under one path (default "agents"). Its
username is the agent's name, its groups are its own access when it has no owner, and its attributes hold:

  {"agent": {"owner": "<uuid or username of the person it works for, or empty>",
             "keys": {"documents": ["<sha256 of the key, hex>"], "reports": ["..."]}}}

Only fingerprints are stored, never keys. A key opens one service, and only while the account is active.
An agent in the register is ruled by it alone: whatever the environment says about that name is ignored.

Fail-safe: when Authentik cannot be asked, the agents last seen are still recognised, but require() refuses,
so nobody gets access on old information.
"""

import hashlib
import json
import re
import threading
import time
import urllib.parse
import urllib.request

FINGERPRINT = re.compile(r"[0-9a-f]{64}")
RETRY_SECONDS = 5
MAX_PAGES = 50


class Unavailable(Exception):
    """Authentik cannot be asked right now."""


class Register:
    def __init__(self, url, token, path, service, user_agent, log, seconds=60, timeout=10):
        self.url, self.token, self.path = url.rstrip("/"), token, path.strip().strip("/")
        self.service, self.user_agent, self.log = service, user_agent, log
        self.seconds, self.timeout = seconds, timeout
        self.on = bool(self.url and self.token and self.path)
        self._lock = threading.Lock()
        self._agents, self._keys = {}, {}
        self._loaded = self._tried = 0.0
        self._failed = False
        self._said = set()

    # --- asking Authentik ---------------------------------------------------------------------

    def _fetch(self):
        accounts = []
        for page in range(1, MAX_PAGES + 1):
            query = urllib.parse.urlencode({"type": "service_account", "path": self.path, "include_groups": "true",
                                            "include_roles": "false", "ordering": "username",
                                            "page": page, "page_size": 100})
            req = urllib.request.Request(f"{self.url}/api/v3/core/users/?{query}", headers={
                "Authorization": f"Bearer {self.token}", "Accept": "application/json", "User-Agent": self.user_agent})
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read())
            accounts += data["results"]
            if not (data.get("pagination") or {}).get("next"):
                return accounts
        raise ValueError(f"more than {MAX_PAGES} pages of agents")

    def _read(self, accounts):
        agents, keys, problems = {}, {}, set()
        for a in accounts:
            # Checked here too: a filter that a later Authentik ignores must not let people in as agents.
            if a.get("type") != "service_account" or a.get("path") != self.path:
                continue
            name, about = a["username"], (a.get("attributes") or {}).get("agent")
            about = about if isinstance(about, dict) else {}
            owner, prints = about.get("owner", ""), (about.get("keys") or {}) if isinstance(about.get("keys"), dict) else {}
            mine = prints.get(self.service, [])
            ok = isinstance(owner, str) and isinstance(mine, list) and all(
                isinstance(p, str) and FINGERPRINT.fullmatch(p) for p in mine)
            if not ok:
                problems.add(f"{name}: its attributes in the register cannot be read, so it gets no access")
            agents[name] = {"name": name, "shown": " ".join(str(a.get("name") or name).split())[:60],
                            "owner": owner.strip() if ok else "", "active": bool(a.get("is_active")) and ok,
                            "has_key": bool(ok and mine), "groups": {g["name"] for g in a.get("groups_obj") or []}}
            for p in mine if ok else []:
                keys.setdefault(p, set()).add(name)
        for p, names in keys.items():
            if len(names) > 1:
                problems.add(f"{', '.join(sorted(names))}: share one key, so none of them gets in with it")
        for text in sorted(problems - self._said):
            self.log(f"register: {text}")
        self._said = problems
        return agents, {p: next(iter(names)) for p, names in keys.items() if len(names) == 1}

    def refresh(self):
        """Ask Authentik when the last answer is old. One caller asks. The others use what is there, unless it is
        so old (a quiet night) that somebody may have been switched off since: then they wait for the answer."""
        if not self.on or not self._due():
            return
        old = not self._loaded or time.monotonic() - self._loaded > 2 * self.seconds
        if not self._lock.acquire(blocking=old):
            return
        try:
            if not self._due():
                return
            try:
                self._agents, self._keys = self._read(self._fetch())
                self._loaded = time.monotonic()
                if self._failed:
                    self.log("register: Authentik answers again")
                self._failed = False
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                if not self._failed:
                    self.log(f"register: Authentik cannot be asked: {e}")
                self._failed = True
            self._tried = time.monotonic()
        finally:
            self._lock.release()

    def _due(self):
        return not self._tried or time.monotonic() - self._tried >= (min(RETRY_SECONDS, self.seconds) if self._failed else self.seconds)

    # --- what the services ask ----------------------------------------------------------------

    def find(self, key):
        """The name of the active agent this key belongs to, or None."""
        self.refresh()
        name = self._keys.get(hashlib.sha256(key.encode()).hexdigest()) if key else None
        return name if name and self._agents[name]["active"] else None

    def knows(self, name):
        """Is this name in the register, active or not? Never asks Authentik."""
        return name in self._agents

    def require(self, name):
        """The agent, on fresh information, or None when it is not in the register or switched off."""
        self.refresh()
        if self._failed:
            raise Unavailable("Your access cannot be checked right now. Try again in a minute.")
        agent = self._agents.get(name)
        return agent if agent and agent["active"] else None

    @property
    def failed(self):
        return self._failed

    def shown(self, name):
        """The name to show, or None. Never asks Authentik."""
        agent = self._agents.get(name)
        return agent["shown"] if agent else None

    def agents(self):
        return [self._agents[n] for n in sorted(self._agents)]
