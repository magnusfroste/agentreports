"""Single sign-on (AUTH=oidc) and the two levels, against a small fake sign-in provider that also answers the
Authentik user lookups. Standard library only:  python -m unittest discover -s tests"""
import base64
import hashlib
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

from test_server import APP, NoRedirect, free_port

SECRET = "s" * 40
CLIENT = "reports"
BOSS_KEY, STAFF_KEY, SITE_KEY, PLAIN_KEY, GONE_KEY, MOVED_KEY = (
    "b" * 40, "t" * 40, "w" * 40, "p" * 40, "g" * 40, "m" * 40)
PEOPLE = {  # username -> (name, active, groups)
    "ana": ("Ana Lind", True, ["reports", "reports-mgmt"]),
    "bo": ("Bo Ek", True, ["reports"]),
    "cy": ("Cy Holm", True, []),
    "di": ("Di Berg", False, ["reports", "reports-mgmt"]),
}


REG_KEYS = {n: (n + "_") * 12 for n in ("ana2", "bo2", "cy2", "solo", "solomgmt", "off", "moved", "docs")}
REGISTER = {  # username -> (key, owner, active, groups, service)
    "r_ana": ("ana2", "ana", True, [], "reports"), "r_bo": ("bo2", "bo", True, [], "reports"),
    "r_cy": ("cy2", "cy", True, [], "reports"), "r_solo": ("solo", "", True, [], "reports"),
    "r_solomgmt": ("solomgmt", "", True, ["reports-mgmt"], "reports"), "r_off": ("off", "ana", False, [], "reports"),
    "moved": ("moved", "bo", True, [], "reports"), "r_docs": ("docs", "ana", True, [], "documents"),
}


def register_accounts():
    return [{"username": n, "name": "Agent " + n, "type": "service_account", "path": "agents", "is_active": active,
             "groups_obj": [{"name": g} for g in groups], "attributes": {"agent": {"owner": owner, "keys": {
                 service: [hashlib.sha256(REG_KEYS[key].encode()).hexdigest()]}}}}
            for n, (key, owner, active, groups, service) in REGISTER.items()]


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class IdP(http.server.BaseHTTPRequestHandler):
    """Issuer, token endpoint and /api/v3/core/users/. Codes are made by the test (give_code)."""
    codes = {}
    issuer = ""
    down = False

    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/.well-known/openid-configuration":
            return self.reply(200, {"issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize",
                                    "token_endpoint": self.issuer + "/token"})
        if path == "/api/v3/core/users/":
            if self.headers.get("Authorization") != "Bearer ak-token" or IdP.down:
                return self.reply(503 if IdP.down else 403, {})
            q = urllib.parse.parse_qs(query)
            if q.get("type") == ["service_account"]:
                return self.reply(200, {"results": register_accounts(), "pagination": {"next": 0}})
            hit = PEOPLE.get(q.get("username", [""])[0])
            return self.reply(200, {"results": [] if not hit else [
                {"name": hit[0], "is_active": hit[1], "groups_obj": [{"name": g} for g in hit[2]]}]})
        self.reply(404, {})

    def do_POST(self):
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        one = {k: v[0] for k, v in form.items()}
        grant = self.codes.pop(one.get("code"), None)
        if (self.path != "/token" or not grant or one.get("client_secret") != SECRET or one.get("client_id") != CLIENT
                or b64(hashlib.sha256(one.get("code_verifier", "").encode()).digest()) != grant["challenge"]
                or one.get("redirect_uri") != grant["redirect_uri"]):
            return self.reply(400, {"error": "invalid_grant"})
        token = ".".join([b64(b'{"alg":"RS256"}'), b64(json.dumps(grant["claims"]).encode()), b64(b"sig")])
        self.reply(200, {"access_token": "x", "token_type": "Bearer", "id_token": token})


class SingleSignOn(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.idp = http.server.ThreadingHTTPServer(("127.0.0.1", 0), IdP)
        IdP.issuer = f"http://127.0.0.1:{cls.idp.server_port}"
        threading.Thread(target=cls.idp.serve_forever, daemon=True).start()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        env = {**os.environ, "DATA_DIR": os.path.join(cls.tmp.name, "data"), "PORT": str(cls.port),
               "PUBLIC_URL": cls.base, "AUTH": "oidc", "OIDC_ISSUER": IdP.issuer, "OIDC_CLIENT_ID": CLIENT,
               "OIDC_CLIENT_SECRET": SECRET, "OIDC_REQUIRED_GROUP": "reports", "RESTRICTED_GROUP": "reports-mgmt",
               "RESTRICTED_LABEL": "Management",
               "MCP_KEYS": f"boss:{BOSS_KEY},staff:{STAFF_KEY},site:{SITE_KEY},plain:{PLAIN_KEY},gone:{GONE_KEY},moved:{MOVED_KEY}",
               "RESTRICTED_KEYS": "site,moved", "AGENT_OWNERS": "boss=ana,staff=bo,gone=di",
               "AUTHENTIK_URL": IdP.issuer, "AUTHENTIK_TOKEN": "ak-token", "AUTHENTIK_CACHE_SECONDS": "0",
               "PYTHONDONTWRITEBYTECODE": "1", "UPDATE_CHECK": "off", "REPORTS_PASSWORD": ""}
        cls.proc = subprocess.Popen([sys.executable, "server.py"], cwd=APP, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        for _ in range(50):
            try:
                urllib.request.urlopen(cls.base + "/health", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        cls.opener = urllib.request.build_opener(NoRedirect)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)
        cls.idp.shutdown()
        cls.tmp.cleanup()

    # --- helpers ---

    def req(self, path, data=None, cookie=None, headers=None):
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = cookie
        try:
            resp = self.opener.open(urllib.request.Request(self.base + path, data=data, headers=h), timeout=10)
        except urllib.error.HTTPError as e:
            resp = e
        return resp.code, resp.headers, resp.read()

    def tool(self, key, name, **args):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": args}}).encode()
        code, _, out = self.req("/mcp", body, headers={"Authorization": f"Bearer {key}",
                                                       "Content-Type": "application/json"})
        self.assertEqual(code, 200, out)
        r = json.loads(out)["result"]
        return r if r["isError"] else r["structuredContent"]

    def start(self, nxt="/"):
        """GET /login: returns (authorize query, flow cookie)."""
        code, h, _ = self.req("/login?next=" + urllib.parse.quote(nxt, safe=""))
        self.assertEqual(code, 303)
        url = urllib.parse.urlsplit(h["Location"])
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", IdP.issuer + "/authorize")
        flow = h["Set-Cookie"]
        self.assertIn("Path=/auth/", flow)
        self.assertIn("HttpOnly", flow)
        return {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}, flow.split(";")[0]

    def give_code(self, q, user, **override):
        name, _, groups = PEOPLE[user]
        claims = {"iss": IdP.issuer, "aud": CLIENT, "exp": time.time() + 300, "nonce": q["nonce"], "sub": "uuid-" + user,
                  "preferred_username": user, "name": name, "email": f"{user}@example.com", "groups": groups, **override}
        code = os.urandom(8).hex()
        IdP.codes[code] = {"claims": claims, "challenge": q["code_challenge"], "redirect_uri": q["redirect_uri"]}
        return code

    def sign_in(self, user, nxt="/"):
        q, flow = self.start(nxt)
        code, h, _ = self.req(f"/auth/callback?code={self.give_code(q, user)}&state={q['state']}", cookie=flow)
        self.assertEqual(code, 303, user)
        cookies = h.get_all("Set-Cookie")
        self.assertTrue(any(c.startswith("ar_oidc=;") and "Max-Age=0" in c for c in cookies), cookies)
        session = next(c for c in cookies if c.startswith("ar_session="))
        self.assertIn("HttpOnly", session)
        return h["Location"], session.split(";")[0]

    def slugs(self, cookie):
        code, _, out = self.req("/api/reports", cookie=cookie)
        self.assertEqual(code, 200)
        return {r["slug"]: r["restricted"] for r in json.loads(out)["reports"]}

    # --- tests ---

    def test_01_sign_in_goes_to_the_provider_with_pkce(self):
        code, h, _ = self.req("/")
        self.assertEqual(code, 303)
        self.assertTrue(h["Location"].startswith("/login"))
        q, _ = self.start()
        self.assertEqual((q["response_type"], q["client_id"], q["code_challenge_method"]), ("code", CLIENT, "S256"))
        self.assertEqual(q["redirect_uri"], self.base + "/auth/callback")
        self.assertIn("openid", q["scope"].split())
        self.assertTrue(len(q["state"]) > 20 and len(q["nonce"]) > 20)
        q2, _ = self.start()
        self.assertNotEqual(q["state"], q2["state"])

    def test_02_sign_in_and_back_where_you_were(self):
        where, cookie = self.sign_in("bo", "/api/reports")
        self.assertEqual(where, "/api/reports")
        self.assertEqual(self.req("/", cookie=cookie)[0], 200)
        where, _ = self.sign_in("bo", "//evil.example/x")
        self.assertEqual(where, "/")
        # The password form is not a way in.
        code, h, _ = self.req("/login", urllib.parse.urlencode({"password": "x" * 30}).encode(),
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 303)
        self.assertNotIn("ar_session=", h.get("Set-Cookie") or "")

    def test_03_bad_callbacks_are_refused(self):
        q, flow = self.start()
        good = self.give_code(q, "bo")
        for path, cookie, want in (
                (f"/auth/callback?code={good}&state={q['state']}", None, 400),          # not started in this browser
                (f"/auth/callback?code={good}&state=wrong", flow, 400),                 # wrong state
                (f"/auth/callback?error=access_denied&state={q['state']}", flow, 403),  # the provider said no
                (f"/auth/callback?code=unknown&state={q['state']}", flow, 403)):        # the code does not work
            code, h, _ = self.req(path, cookie=cookie)
            self.assertEqual(code, want, path)
            self.assertNotIn("ar_session=", " ".join(h.get_all("Set-Cookie") or []))
        for override in ({"nonce": "other"}, {"aud": "another-app"}, {"iss": "https://elsewhere"},
                         {"exp": time.time() - 600}, {"sub": ""}):
            q, flow = self.start()
            code, h, _ = self.req(f"/auth/callback?code={self.give_code(q, 'bo', **override)}&state={q['state']}",
                                  cookie=flow)
            self.assertEqual(code, 403, override)
            self.assertNotIn("ar_session=", " ".join(h.get_all("Set-Cookie") or []))
        # A tampered flow cookie is no flow.
        q, flow = self.start()
        code, _, _ = self.req(f"/auth/callback?code={self.give_code(q, 'bo')}&state={q['state']}", cookie=flow + "x")
        self.assertEqual(code, 400)

    def test_04_only_the_group_gets_in(self):
        q, flow = self.start()
        code, h, body = self.req(f"/auth/callback?code={self.give_code(q, 'cy')}&state={q['state']}", cookie=flow)
        self.assertEqual(code, 403)
        self.assertNotIn("ar_session=", " ".join(h.get_all("Set-Cookie") or []))

    def test_05_a_forged_session_is_nothing(self):
        _, cookie = self.sign_in("bo")
        name, _, value = cookie.partition("=")
        exp, payload, mac = value.split(".")
        forged = base64.urlsafe_b64encode(json.dumps({"n": "Bo Ek", "r": True}).encode()).rstrip(b"=").decode()
        for bad in (f"{exp}.{forged}.{mac}", f"{int(exp) + 9999}.{payload}.{mac}", value[:-2]):
            self.assertEqual(self.req("/api/reports", cookie=f"{name}={bad}")[0], 303)

    def test_06_management_sees_more(self):
        self.assertEqual(self.tool(SITE_KEY, "publish_report", slug="board-pack", title="Board pack",
                                   content="# Board\n\nPlans.", format="markdown", restricted=True)["slug"], "board-pack")
        self.assertEqual(self.tool(SITE_KEY, "publish_report", slug="weekly", title="Weekly",
                                   content="# Weekly\n\nAll good.", format="markdown")["slug"], "weekly")
        _, boss = self.sign_in("ana")
        _, staff = self.sign_in("bo")
        self.assertEqual(self.slugs(boss), {"board-pack": True, "weekly": False})
        self.assertEqual(self.slugs(staff), {"weekly": False})
        for path in ("/r/board-pack", "/r/board-pack/info", "/board-pack.html", "/r/board-pack/v/1", "/board-pack"):
            self.assertEqual(self.req(path, cookie=boss)[0] in (200, 301, 302, 303), True, path)
            self.assertEqual(self.req(path, cookie=staff)[0], 404, path)
        code, _, page = self.req("/r/board-pack/info", cookie=boss)
        self.assertIn(b'class="badge restricted">Management<', page)
        self.assertNotIn(b"board-pack", self.req("/", cookie=staff)[2])
        # A person without the level cannot act on it either; the one who can is named in the history.
        ajax = {"Content-Type": "application/json", "X-Requested-With": "agentreports"}
        code, _, _ = self.req("/api/reports/board-pack/archive", b"{}", cookie=staff, headers=ajax)
        self.assertEqual(code, 404)
        code, _, out = self.req("/api/reports/board-pack/archive", b"{}", cookie=boss, headers=ajax)
        self.assertEqual(code, 200, out)
        with open(os.path.join(self.tmp.name, "data", "reports", "board-pack", "meta.json")) as f:
            self.assertEqual(json.load(f)["archived_by"], "Ana Lind")
        self.assertEqual(self.req("/api/reports/board-pack/unarchive", b"{}", cookie=boss, headers=ajax)[0], 200)

    def test_07_agents_follow_their_key_or_owner(self):
        self.tool(SITE_KEY, "publish_report", slug="salaries", title="Salaries", content="# Pay\n\nNumbers.",
                  format="markdown", restricted=True)
        # An agent without the level does not see it, cannot take its address, cannot publish restricted.
        self.assertNotIn("salaries", [r["slug"] for r in self.tool(PLAIN_KEY, "list_reports")["reports"]])
        self.assertTrue(self.tool(PLAIN_KEY, "read_report", slug="salaries")["isError"])
        r = self.tool(PLAIN_KEY, "publish_report", slug="salaries", title="Mine", content="# x\n\ny", format="markdown")
        self.assertTrue(r["isError"])
        self.assertIn("taken", r["content"][0]["text"])
        self.assertTrue(self.tool(PLAIN_KEY, "publish_report", slug="plain-secret", title="S", content="# x\n\ny",
                                  format="markdown", restricted=True)["isError"])
        # Ana's agent has her level and publishes in her name; Bo's has his.
        boss = self.tool(BOSS_KEY, "publish_report", slug="forecast", title="Forecast", content="# F\n\nUp.",
                         format="markdown", restricted=True)
        self.assertTrue(boss["restricted"])
        self.assertIn("salaries", [r["slug"] for r in self.tool(BOSS_KEY, "list_reports")["reports"]])
        with open(os.path.join(self.tmp.name, "data", "reports", "forecast", "meta.json")) as f:
            self.assertEqual(json.load(f)["created_for"], "Ana Lind")
        self.assertNotIn("forecast", [r["slug"] for r in self.tool(STAFF_KEY, "list_reports")["reports"]])
        self.assertTrue(self.tool(STAFF_KEY, "publish_report", slug="bo-secret", title="S", content="# x\n\ny",
                                  format="markdown", restricted=True)["isError"])
        self.assertFalse(self.tool(STAFF_KEY, "publish_report", slug="bo-open", title="Open", content="# x\n\ny",
                                   format="markdown")["restricted"])
        # Moving a report between levels needs the level.
        self.assertTrue(self.tool(STAFF_KEY, "update_report_details", slug="forecast", restricted=False)["isError"])
        self.assertFalse(self.tool(BOSS_KEY, "update_report_details", slug="forecast", restricted=False)["restricted"])
        # The agent of someone who has left can do nothing.
        r = self.tool(GONE_KEY, "list_reports")
        self.assertTrue(r["isError"])
        self.assertIn("no access", r["content"][0]["text"])

    def test_09_people_follow_authentik(self):
        _, bo = self.sign_in("bo")
        self.assertNotIn("board-pack", self.slugs(bo))
        try:
            PEOPLE["bo"] = ("Bo Ek", True, ["reports", "reports-mgmt"])    # given the level: no new sign-in needed
            self.assertTrue(self.slugs(bo)["board-pack"])
            PEOPLE["bo"] = ("Bo Ek", True, ["reports"])                    # and taken away again
            self.assertNotIn("board-pack", self.slugs(bo))
            PEOPLE["bo"] = ("Bo Ek", False, ["reports"])                   # switched off: out at once
            self.assertEqual(self.req("/api/reports", cookie=bo)[0], 303)
            PEOPLE["bo"] = ("Bo Ek", True, [])                             # out of the group: out
            self.assertEqual(self.req("/api/reports", cookie=bo)[0], 303)
        finally:
            PEOPLE["bo"] = ("Bo Ek", True, ["reports"])
        self.assertEqual(self.req("/api/reports", cookie=bo)[0], 200)

    def test_10_management_sets_the_level_in_the_browser(self):
        ajax = {"Content-Type": "application/json", "X-Requested-With": "agentreports"}
        _, boss = self.sign_in("ana")
        _, staff = self.sign_in("bo")
        self.tool(SITE_KEY, "publish_report", slug="plan", title="Plan", content="# Plan\n\nSoon.", format="markdown")
        self.assertIn(b'data-action="restricted"', self.req("/r/plan/info", cookie=boss)[2])
        self.assertNotIn(b'data-action="restricted"', self.req("/r/plan/info", cookie=staff)[2])
        set_level = lambda cookie, on: self.req("/api/reports/plan/restricted", json.dumps({"restricted": on}).encode(),
                                                cookie=cookie, headers=ajax)
        self.assertEqual(set_level(staff, True)[0], 403)
        self.assertEqual(self.req("/api/reports/plan/restricted", b'{"restricted": "yes"}', cookie=boss, headers=ajax)[0], 400)
        code, _, out = set_level(boss, True)
        self.assertEqual(code, 200, out)
        self.assertNotIn("plan", self.slugs(staff))
        self.assertIn(b'data-on="false"', self.req("/r/plan/info", cookie=boss)[2])
        # Set by a person: an agent, even one with the level, cannot make it public again.
        self.assertTrue(self.tool(BOSS_KEY, "update_report_details", slug="plan", restricted=False)["isError"])
        r = self.tool(BOSS_KEY, "publish_report", slug="plan", title="Plan", content="# Plan\n\nNow.", format="markdown",
                      restricted=False)
        self.assertTrue(r["restricted"])
        self.assertNotIn("plan", self.slugs(staff))
        # Made public by a person: not locked, so an agent can still restrict it.
        self.assertEqual(set_level(boss, False)[0], 200)
        self.assertIn("plan", self.slugs(staff))
        self.assertTrue(self.tool(BOSS_KEY, "update_report_details", slug="plan", restricted=True)["restricted"])
        with open(os.path.join(self.tmp.name, "data", "reports", "plan", "meta.json")) as f:
            self.assertNotIn("restricted", json.load(f).get("locked", {}))

    def test_08_sign_out(self):
        _, cookie = self.sign_in("bo")
        code, h, _ = self.req("/logout", b"", cookie=cookie)
        self.assertEqual(code, 303)
        self.assertEqual(h["Location"], "/login?out=1")
        self.assertIn("Max-Age=0", h["Set-Cookie"])
        code, _, page = self.req("/login?out=1")
        self.assertEqual(code, 200)
        self.assertIn(b"Signed out", page)

    # --- the agent register ---

    def mcp_status(self, key):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        return self.req("/mcp", body, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})[0]

    def sees_secret(self, key):
        return "reg-secret" in json.dumps(self.tool(key, "list_reports"))

    def test_register(self):
        made = self.tool(BOSS_KEY, "publish_report", slug="reg-secret", title="Secret", content="<p>x</p>", restricted=True)
        self.assertFalse(made.get("isError"), made)
        for key, level in (("ana2", True), ("bo2", False), ("solo", False), ("solomgmt", True), ("moved", False)):
            with self.subTest(key):
                self.assertEqual(self.sees_secret(REG_KEYS[key]), level)
        for key in (REG_KEYS["off"], REG_KEYS["docs"], MOVED_KEY, "n" * 40):   # off, another service, replaced, unknown
            self.assertEqual(self.mcp_status(key), 401)
        self.assertTrue(self.sees_secret(SITE_KEY))   # not in the register: as before
        refused = self.tool(REG_KEYS["cy2"], "list_reports")   # the owner has no Reports
        self.assertTrue(refused.get("isError"))
        self.assertIn("no access", refused["content"][0]["text"])
        by = self.tool(REG_KEYS["bo2"], "publish_report", slug="reg-bo", title="Bo", content="<p>x</p>")
        self.assertFalse(by.get("isError"), by)
        self.assertIn("Bo Ek", json.dumps(self.tool(REG_KEYS["bo2"], "list_reports"), ensure_ascii=False))

    def test_register_when_authentik_is_down(self):
        self.assertEqual(self.mcp_status(REG_KEYS["ana2"]), 200)
        IdP.down = True
        try:
            for key in ("ana2", "solomgmt"):
                refused = self.tool(REG_KEYS[key], "list_reports")
                self.assertTrue(refused.get("isError"))
                self.assertIn("cannot be checked", refused["content"][0]["text"])
            self.assertEqual(self.mcp_status("n" * 40), 503)
            self.assertFalse(self.tool(SITE_KEY, "list_reports").get("isError"))
        finally:
            IdP.down = False
        self.assertFalse(self.tool(REG_KEYS["ana2"], "list_reports").get("isError"))


if __name__ == "__main__":
    unittest.main()
