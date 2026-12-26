#!/usr/bin/env python3
"""AgentReports: agents publish reports over MCP, people read them behind a password or a single sign-on.

Agents can add and change reports, never remove or hide them, and never touch the start page: it
is generated from each report's title, description and category. Every publish is a new version;
a person can restore an old one or archive a report from the browser.

Environment:
  REPORTS_PASSWORD      the password people sign in with (20+ characters)
  MCP_KEYS              name:key pairs, comma separated, one per agent installation (keys 32+ characters)
  AGENT_NAMES           optional display names: name=Shown name,name2=Other (default: the key's name)
  SITE_TITLE            heading of the start page (default "Reports"); SITE_SUBTITLE below it
  REPORTS_LANG          en or sv (default en)
  PUBLIC_URL            e.g. https://reports.example.com, for the links agents get back
  FILES_DIR, FILES_ROUTE   optional read-only folder served under FILES_ROUTE (default /files) to
                        people who are signed in, e.g. the source documents a report links to
  TRUSTED_PROXY_HEADER  e.g. CF-Connecting-IP or X-Forwarded-For, when behind a proxy that sets it
                        (for the lockout; from a list, the last address is used)
  REPORT_STYLE          on (default) or off: offer agents the report kit (/static/report.css, the tool
                        report_style and a line in the MCP instructions) so reports look like the site
  AGENT_BRANDING        on (default) or off: agents may change logo, fonts and colours over MCP
                        (get_brand, update_brand, restore_brand), as a versioned layer over BRAND_DIR
                        that people can roll back at /brand
  UPDATE_CHECK          on (default) or off: compare the version with the one on GitHub (UPDATE_REPO,
                        default magnusfroste/agentreports) and show it to people when a newer one exists
  DEPLOY_HOOK_URL       optional: a deploy trigger of the platform (Easypanel's "Deployment Trigger", a
                        redeploy endpoint); people get an "Update now" button that calls it
  BRAND_DIR             optional folder: logo.svg/.png, logo-dark.svg/.png, favicon.svg/.png/.ico,
                        apple-touch-icon.png, font files and brand.json (colours, fonts; see README);
                        whatever is there replaces the default, the rest stays
  DATA_DIR / PORT       default /data, 8000

Single sign-on instead of the password (AUTH=oidc), e.g. with Authentik, Keycloak or Entra:
  OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET   a confidential client; its redirect URI is
                        PUBLIC_URL/auth/callback. OIDC_SCOPES default "openid profile email"
  OIDC_REQUIRED_GROUP   optional: only people with this group in the ID token's groups claim get in
  SESSION_HOURS         how long a sign-in lasts (default 12 with oidc, 720 with the password)

Two levels (optional): reports marked restricted are seen only by people in RESTRICTED_GROUP (from
the groups claim) and by the agents allowed to; for everyone else they do not exist.
  RESTRICTED_GROUP      e.g. reports-management; empty = one level, as before
  RESTRICTED_LABEL      what the level is called on the site, e.g. Management
  RESTRICTED_KEYS       agent key names that may see and publish restricted reports
  AGENT_OWNERS          name=owner pairs: an agent that works for one person gets that person's level,
                        and may publish only while the person may sign in; needs AUTHENTIK_URL and
                        AUTHENTIK_TOKEN (view users and groups) to look the owner up, at most a minute old
  AGENTS_PATH           default agents. With AUTHENTIK_URL and AUTHENTIK_TOKEN, agents come from a register in
                        Authentik (see register.py): one service account per agent under this path, with its
                        owner and the fingerprint of its key. MCP_KEYS, AGENT_NAMES, AGENT_OWNERS and
                        RESTRICTED_KEYS are then only for agents that are not in the register. An agent without
                        an owner has the restricted level when its own account is in RESTRICTED_GROUP.
  With AUTH=oidc, AUTHENTIK_URL and AUTHENTIK_TOKEN also make people follow Authentik: someone switched off
  or taken out of the group is out within a minute, and a new level applies without signing in again.
  People with the restricted level can mark a report restricted, or not, in its details view; agents
  then keep that (a person's "restricted" is locked, see store.LOCKABLE) until someone unlocks it.

Routes: / | /<slug>.html | /r/<slug> | /r/<slug>/v/<n> | /api/reports... | POST /mcp | /login | /auth/callback | /health
"""
import base64
import hashlib
import hmac
import html
import http.cookies
import json
import mimetypes
import os
import platform
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import brandstore
import checks
import mdreport
from register import Register, Unavailable
from store import FORMATS, LOCKABLE, RESERVED, SLUG, Conflict, Store, slugify

TEXT_FIELDS = ("title", "description", "category")  # what the details form in the browser edits

VERSION = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")).read().strip()
UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
DATA = os.environ.get("DATA_DIR", "/data")
PASSWORD = os.environ.get("REPORTS_PASSWORD", "")
TITLE = os.environ.get("SITE_TITLE", "Reports")
SUBTITLE = os.environ.get("SITE_SUBTITLE", "")
LANG = os.environ.get("REPORTS_LANG", "en") if os.environ.get("REPORTS_LANG", "en") in ("en", "sv") else "en"
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
FILES_DIR = os.environ.get("FILES_DIR", "")
FILES_ROUTE = "/" + os.environ.get("FILES_ROUTE", "/files").strip("/")
PROXY_HEADER = os.environ.get("TRUSTED_PROXY_HEADER", "")
BRAND_DIR = os.environ.get("BRAND_DIR", "")
UPDATE_CHECK = os.environ.get("UPDATE_CHECK", "on").strip().lower() not in ("off", "0", "false", "no")
UPDATE_REPO = os.environ.get("UPDATE_REPO", "magnusfroste/agentreports").strip()
DEPLOY_HOOK_URL = os.environ.get("DEPLOY_HOOK_URL", "").strip()
REPORT_STYLE = os.environ.get("REPORT_STYLE", "on").strip().lower() not in ("off", "0", "false", "no")
AGENT_BRANDING = os.environ.get("AGENT_BRANDING", "on").strip().lower() not in ("off", "0", "false", "no")
AUTH = os.environ.get("AUTH", "password").strip().lower()
OIDC_ISSUER = os.environ.get("OIDC_ISSUER", "").strip()
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "").strip()
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_SCOPES = os.environ.get("OIDC_SCOPES", "").strip() or "openid profile email"
OIDC_REQUIRED_GROUP = os.environ.get("OIDC_REQUIRED_GROUP", "").strip()
RESTRICTED_GROUP = os.environ.get("RESTRICTED_GROUP", "").strip()
LEVELS = bool(RESTRICTED_GROUP)
RESTRICTED_LABEL = (" ".join(os.environ.get("RESTRICTED_LABEL", "").split())[:40]
                    or {"en": "Restricted", "sv": "Begränsad"}[LANG])
RESTRICTED_KEYS = {n.strip() for n in os.environ.get("RESTRICTED_KEYS", "").split(",") if n.strip()}
AGENT_OWNERS = {k.strip(): v.strip() for k, _, v in
                (p.partition("=") for p in os.environ.get("AGENT_OWNERS", "").split(",")) if k.strip() and v.strip()}
AUTHENTIK_URL = os.environ.get("AUTHENTIK_URL", "").strip().rstrip("/")
AUTHENTIK_TOKEN = os.environ.get("AUTHENTIK_TOKEN", "")
AUTHENTIK_CACHE_SECONDS = float(os.environ.get("AUTHENTIK_CACHE_SECONDS", "") or 60)  # tests set 0
SESSION_DAYS = 30
SESSION_SECONDS = int(float(os.environ.get("SESSION_HOURS", "") or (12 if AUTH == "oidc" else SESSION_DAYS * 24)) * 3600)
LOCKOUT_FAILS, LOCKOUT_SECONDS = 10, 900
COOKIE = "ar_session"
FLOW_COOKIE = "ar_oidc"
REPORT_CSP = ("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox allow-forms allow-modals "
              "allow-downloads allow-top-navigation-by-user-activation; frame-ancestors 'self'")
PAGE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

RESERVED.update({"brand"})
RESERVED.add(FILES_ROUTE.strip("/").split("/")[0])
store = Store(DATA)
brands = brandstore.BrandStore(DATA)


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z {msg}", flush=True)


# --- words ----------------------------------------------------------------------------------

WORDS = {
    "en": {"search": "Search reports", "sort_updated": "Recently updated", "sort_created": "Newest",
           "sort_title": "Title A–Z", "sort_category": "By category", "show_archived": "Archive",
           "all": "All", "logout": "Sign out", "empty": "No reports yet. Agents publish them with publish_report.",
           "empty_filtered": "Nothing matches.", "new": "New", "updated": "Updated", "archived": "Archived",
           "archive": "Archive", "unarchive": "Restore to start page",
           "archive_confirm": "Hide this report from the start page? It stays available, with all versions.",
           "edit_details": "Rename", "f_title": "Title", "f_description": "Description", "f_category": "Category",
           "save": "Save", "cancel": "Cancel", "unlock": "Release all",
           "edit_hint": "The link stays the same. Agents keep publishing to this report, and new versions keep what you set here.",
           "locked_note": "Set here, kept in agents' new versions:", "unlock_one": "Let agents set it again", "unlock_confirm": "Let agents change this again?",
           "restrict": "Only for {label}", "unrestrict": "Show to everyone",
           "restrict_confirm": "Show this report only to {label}? Everyone else stops seeing it at once.",
           "unrestrict_confirm": "Show this report to everyone with access to the site?",
           "archived_toast": "Archived", "undo": "Undo", "copy_link": "Copy link", "copied": "Link copied",
           "details": "Versions & details", "open": "Open", "reports": "reports", "report": "report",
           "categories": "categories", "category": "category", "last_updated": "last updated", "by": "by",
           "version": "Version", "versions": "Versions", "created": "Created", "restore": "Restore",
           "restore_confirm": "Publish this version again as the newest one? Nothing is lost.",
           "restored": "Restored", "current": "current", "view": "View", "note": "Note", "size": "Size",
           "back": "All reports", "uncategorized": "Other", "sign_in_title": "Sign in", "password": "Password",
           "sign_in": "Sign in", "wrong_password": "Wrong password.",
           "locked_out": "Too many attempts. Try again in a quarter of an hour.", "format": "Format",
           "link": "Link", "when": "When", "who": "Who", "error": "Something went wrong", "menu": "More",
           "not_found": "Not found", "not_found_text": "There is no report at this address.",
           "details_changed": "Details changed", "view_mode": "View", "view_cards": "Cards", "view_list": "List",
           "theme": "Theme", "theme_system": "System", "theme_light": "Light", "theme_dark": "Dark",
           "brand": "Look", "brand_title": "The site's look", "brand_lead": "Logo, fonts and colours. Agents can change them over MCP; every change is a version you can go back to.",
           "brand_base": "Back to the base look", "brand_base_confirm": "Remove what agents changed and go back to the base look? It stays in the history.",
           "brand_restore_confirm": "Make this version the current look? Nothing is lost.", "brand_none": "Agents have not changed the look.",
           "brand_changed": "Changed", "brand_current_base": "the base look", "brand_off": "Agents may not change the look on this site (AGENT_BRANDING=off).",
           "update_available": "New version", "update_now": "Update now", "update_started": "Updating — the page reloads when it is back",
           "update_confirm": "Update the site now? It is away for a minute while the platform deploys.", "whats_new": "What is new",
           "drafts": "Drafts", "overview": "Overview", "pinned": "Pinned", "pin": "Pin", "unpin": "Unpin", "open_tab": "Open in a new tab",
           "panel": "Panel", "menu_open": "Open the menu", "not_found_report": "That report does not exist (any more).",
           "empty_archive": "Nothing archived. Archive a report from its menu (⋯) to hide it from the start page."},
    "sv": {"search": "Sök rapporter", "sort_updated": "Senast uppdaterad", "sort_created": "Nyast",
           "sort_title": "Titel A–Ö", "sort_category": "Per kategori", "show_archived": "Arkiv",
           "all": "Alla", "logout": "Logga ut", "empty": "Inga rapporter än. Agenterna publicerar dem med publish_report.",
           "empty_filtered": "Inget matchar.", "new": "Ny", "updated": "Uppdaterad", "archived": "Arkiverad",
           "archive": "Arkivera", "unarchive": "Tillbaka till startsidan",
           "archive_confirm": "Dölja rapporten från startsidan? Den finns kvar, med alla versioner.",
           "edit_details": "Byt namn", "f_title": "Titel", "f_description": "Beskrivning", "f_category": "Kategori",
           "save": "Spara", "cancel": "Avbryt", "unlock": "Släpp alla",
           "edit_hint": "Länken är densamma. Agenterna publicerar vidare till rapporten, och nya versioner behåller det du sätter här.",
           "locked_note": "Satt här, behålls i agenternas nya versioner:", "unlock_one": "Låt agenterna styra det igen", "unlock_confirm": "Låta agenterna ändra detta igen?",
           "restrict": "Bara för {label}", "unrestrict": "Visa för alla",
           "restrict_confirm": "Visa rapporten bara för {label}? Alla andra slutar se den direkt.",
           "unrestrict_confirm": "Visa rapporten för alla som har tillgång till sajten?",
           "archived_toast": "Arkiverad", "undo": "Ångra", "copy_link": "Kopiera länk", "copied": "Länken kopierad",
           "details": "Versioner och detaljer", "open": "Öppna", "reports": "rapporter", "report": "rapport",
           "categories": "kategorier", "category": "kategori", "last_updated": "senast uppdaterad", "by": "av",
           "version": "Version", "versions": "Versioner", "created": "Skapad", "restore": "Återställ",
           "restore_confirm": "Publicera den här versionen igen som den senaste? Inget går förlorat.",
           "restored": "Återställd", "current": "aktuell", "view": "Visa", "note": "Notering", "size": "Storlek",
           "back": "Alla rapporter", "uncategorized": "Övrigt", "sign_in_title": "Logga in", "password": "Lösenord",
           "sign_in": "Logga in", "wrong_password": "Fel lösenord.",
           "locked_out": "För många försök. Försök igen om en kvart.", "format": "Format",
           "link": "Länk", "when": "När", "who": "Vem", "error": "Något gick fel", "menu": "Mer",
           "not_found": "Hittades inte", "not_found_text": "Det finns ingen rapport på den här adressen.",
           "details_changed": "Detaljer ändrade", "view_mode": "Visning", "view_cards": "Kort", "view_list": "Lista",
           "theme": "Tema", "theme_system": "System", "theme_light": "Ljust", "theme_dark": "Mörkt",
           "brand": "Profil", "brand_title": "Sidans profil", "brand_lead": "Logga, typsnitt och färger. Agenter kan ändra dem via MCP; varje ändring är en version du kan gå tillbaka till.",
           "brand_base": "Tillbaka till grundprofilen", "brand_base_confirm": "Ta bort det agenterna ändrat och gå tillbaka till grundprofilen? Det finns kvar i historiken.",
           "brand_restore_confirm": "Gör den här versionen till den aktuella profilen? Inget går förlorat.", "brand_none": "Agenterna har inte ändrat profilen.",
           "brand_changed": "Ändrat", "brand_current_base": "grundprofilen", "brand_off": "Agenter får inte ändra profilen på den här sidan (AGENT_BRANDING=off).",
           "update_available": "Ny version", "update_now": "Uppdatera nu", "update_started": "Uppdaterar — sidan laddas om när den är tillbaka",
           "update_confirm": "Uppdatera sidan nu? Den är borta en minut medan plattformen deployar.", "whats_new": "Vad som är nytt",
           "drafts": "Utkast", "overview": "Översikt", "pinned": "Fästa", "pin": "Fäst", "unpin": "Lossa", "open_tab": "Öppna i ny flik",
           "panel": "Panel", "menu_open": "Öppna menyn", "not_found_report": "Den rapporten finns inte (längre).",
           "empty_archive": "Inget arkiverat. Arkivera en rapport från dess meny (⋯) för att dölja den från startsidan."},
}
T = WORDS[LANG]
T["restricted"] = RESTRICTED_LABEL
T["f_restricted"] = RESTRICTED_LABEL
for _k in ("restrict", "restrict_confirm"):
    T[_k] = T[_k].replace("{label}", RESTRICTED_LABEL)
T.update({"en": {"signed_out": "Signed out", "signed_out_text": "You are signed out of the reports.",
                 "sign_in_failed": "Sign-in did not work", "sign_in_failed_text": "Open the reports again to sign in.",
                 "no_access": "No access", "no_access_text": "You do not have access to these reports. Ask your administrator."},
          "sv": {"signed_out": "Utloggad", "signed_out_text": "Du är utloggad från rapporterna.",
                 "sign_in_failed": "Inloggningen fungerade inte", "sign_in_failed_text": "Öppna rapporterna igen för att logga in.",
                 "no_access": "Ingen åtkomst", "no_access_text": "Du har inte tillgång till rapporterna. Fråga din administratör."}}[LANG])


# --- people: password, session cookie, lockout ----------------------------------------------

SESSION_KEY = hmac.new((OIDC_CLIENT_SECRET if AUTH == "oidc" else PASSWORD).encode(), b"agentreports-session-v1",
                       hashlib.sha256).digest()
_fails, _fails_lock = {}, threading.Lock()


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(kind, obj, seconds):
    """A value only this server can have made: exp.payload.mac, payload base64 JSON."""
    exp, payload = str(int(time.time()) + seconds), b64(json.dumps(obj, separators=(",", ":")).encode())
    return f"{exp}.{payload}.{hmac.new(SESSION_KEY, f'{kind}.{exp}.{payload}'.encode(), hashlib.sha256).hexdigest()}"


def unsign(kind, value):
    parts = (value or "").split(".")
    if len(parts) != 3:
        return None
    exp, payload, mac = parts
    good = hmac.new(SESSION_KEY, f"{kind}.{exp}.{payload}".encode(), hashlib.sha256).hexdigest()
    if not (hmac.compare_digest(mac, good) and exp.isdigit() and int(exp) > time.time()):
        return None
    try:
        return json.loads(unb64(payload))
    except ValueError:
        return None


def make_session(viewer):
    """viewer: {"n": name, "e": e-mail, "r": sees restricted reports}. The password gives one shared viewer."""
    return sign("session", viewer, SESSION_SECONDS)


def session_viewer(value):
    if AUTH == "password" and (value or "").count(".") == 1:
        # A session from before 0.4 (exp.mac): still good until it runs out.
        exp, _, mac = value.partition(".")
        good = hmac.new(SESSION_KEY, exp.encode(), hashlib.sha256).hexdigest()
        ok = bool(mac) and hmac.compare_digest(mac, good) and exp.isdigit() and int(exp) > time.time()
        return {"n": "", "r": True} if ok else None
    viewer = unsign("session", value)
    return viewer if isinstance(viewer, dict) else None


def sees(meta, level):
    """May this reader or agent see the report? A restricted report does not exist for the others."""
    return bool(meta) and (not LEVELS or not meta.get("restricted") or bool(level))


def visible(level):
    return [m for m in store.all() if sees(m, level)]


# --- single sign-on (AUTH=oidc) -------------------------------------------------------------

_oidc = {"at": 0, "doc": None}


def http_json(url, form=None, headers=None):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode() if form is not None else None,
                                 headers={"Accept": "application/json", "User-Agent": f"agentreports/{VERSION}",
                                          **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def oidc_config():
    if not _oidc["doc"] or time.time() - _oidc["at"] > 3600:
        doc = http_json(OIDC_ISSUER.rstrip("/") + "/.well-known/openid-configuration")
        if doc.get("issuer") != OIDC_ISSUER:
            raise ValueError(f"the provider calls itself {doc.get('issuer')!r}, OIDC_ISSUER is {OIDC_ISSUER!r}")
        _oidc.update(at=time.time(), doc=doc)
    return _oidc["doc"]


def oidc_claims(code, flow):
    """Exchange the code and check the ID token. The token comes straight from the provider's token endpoint
    over verified TLS, authenticated with the client secret, so its issuer is proven by the connection
    (OpenID Connect Core 3.1.3.7, step 6); the claims are checked here."""
    doc = oidc_config()
    tok = http_json(doc["token_endpoint"], {
        "grant_type": "authorization_code", "code": code, "redirect_uri": PUBLIC_URL + "/auth/callback",
        "client_id": OIDC_CLIENT_ID, "client_secret": OIDC_CLIENT_SECRET, "code_verifier": flow["v"]})
    parts = str(tok.get("id_token") or "").split(".")
    if len(parts) != 3:
        raise ValueError("no ID token (is the openid scope allowed?)")
    c = json.loads(unb64(parts[1]))
    aud = c.get("aud") if isinstance(c.get("aud"), list) else [c.get("aud")]
    if c.get("iss") != OIDC_ISSUER:
        raise ValueError(f"ID token from {c.get('iss')!r}")
    if OIDC_CLIENT_ID not in aud or (len(aud) > 1 and c.get("azp") != OIDC_CLIENT_ID):
        raise ValueError("ID token for another client")
    if not isinstance(c.get("exp"), (int, float)) or c["exp"] < time.time() - 60:
        raise ValueError("ID token expired")
    if not c.get("nonce") or not hmac.compare_digest(str(c["nonce"]), flow["n"]):
        raise ValueError("ID token for another sign-in (nonce)")
    if not c.get("sub"):
        raise ValueError("ID token without sub")
    return c


# --- agents that work for one person: their level follows the person -------------------------

_owners = {}
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def person_state(ident):
    """{"ok": may sign in, "r": restricted level, "name"} for an Authentik user (uuid or username), at most a
    minute old. Raises OSError/ValueError when Authentik cannot be asked."""
    hit = _owners.get(ident)
    if hit and time.time() - hit[0] < AUTHENTIK_CACHE_SECONDS:
        return hit[1]
    field = "uuid" if UUID.match(ident) else "username"
    people = http_json(f"{AUTHENTIK_URL}/api/v3/core/users/?{field}={urllib.parse.quote(ident)}&include_groups=true",
                       headers={"Authorization": f"Bearer {AUTHENTIK_TOKEN}"}).get("results", [])
    person = people[0] if len(people) == 1 else {}
    groups = {g.get("name") for g in person.get("groups_obj") or []}
    ok = bool(person.get("is_active")) and (not OIDC_REQUIRED_GROUP or OIDC_REQUIRED_GROUP in groups)
    state = {"ok": ok, "r": bool(ok and LEVELS and RESTRICTED_GROUP in groups), "name": person.get("name") or ident}
    _owners[ident] = (time.time(), state)
    return state


def register_entry(who):
    """The agent in the register, or None when it is not there. Raises ValueError when it is switched off or
    Authentik cannot be asked: the caller refuses then."""
    if not REG.knows(who):
        return None
    try:
        entry = REG.require(who)
    except Unavailable as e:
        raise ValueError(str(e))
    if not entry:
        raise ValueError("This agent is switched off.")
    return entry


def owner_of(who):
    """The person an agent works for (username or uuid), or None."""
    entry = register_entry(who)
    return (entry["owner"] or None) if entry else AGENT_OWNERS.get(who)


def owner_state(who, owner):
    """person_state for the owner of an agent. Raises ValueError when Authentik cannot be asked: the caller
    refuses then."""
    try:
        return person_state(owner)
    except (OSError, ValueError) as e:
        log(f"{who}: owner {owner} could not be looked up: {e}")
        raise ValueError("Your owner's access cannot be checked right now. Try again in a minute.")


def follows_authentik():
    return AUTH == "oidc" and bool(AUTHENTIK_URL and AUTHENTIK_TOKEN)


def live_viewer(viewer):
    """The session's viewer, with access and level as Authentik has them now (when follows_authentik). None
    when the person may no longer get in. If Authentik cannot be asked, the session stands as it was signed."""
    if not viewer or not follows_authentik() or not viewer.get("u"):
        return viewer
    try:
        state = person_state(viewer["u"])
    except (OSError, ValueError) as e:
        log(f"{viewer.get('n')}: could not be looked up, keeping the session's level: {e}")
        return viewer
    if not state["ok"]:
        return None
    return {**viewer, "r": state["r"]}


def agent_level(who):
    entry = register_entry(who)
    if not LEVELS or (not entry and who in RESTRICTED_KEYS):
        return True
    owner = owner_of(who)
    if owner:
        return owner_state(who, owner)["r"]
    return bool(entry) and RESTRICTED_GROUP in entry["groups"]


def password_ok(given):
    return hmac.compare_digest(hashlib.sha256(given.encode()).digest(), hashlib.sha256(PASSWORD.encode()).digest())


def locked(ip):
    with _fails_lock:
        recent = [t for t in _fails.get(ip, []) if time.time() - t < LOCKOUT_SECONDS]
        _fails[ip] = recent
        return len(recent) >= LOCKOUT_FAILS


def failed(ip):
    with _fails_lock:
        _fails.setdefault(ip, []).append(time.time())


# --- agents: keys -----------------------------------------------------------------------------

def load_keys():
    keys = {}
    for pair in os.environ.get("MCP_KEYS", "").split(","):
        name, _, key = pair.strip().partition(":")
        if name and len(key) >= 32:
            keys[key] = name
        elif name:
            log(f"key for {name!r} ignored: shorter than 32 characters")
    return keys


KEYS = load_keys()


def load_names():
    names = {}
    for pair in os.environ.get("AGENT_NAMES", "").split(","):
        key, _, shown = pair.partition("=")
        if key.strip() and shown.strip():
            names[key.strip()] = " ".join(shown.split())[:60]
    return names


NAMES = load_names()
REG = Register(AUTHENTIK_URL, AUTHENTIK_TOKEN, os.environ.get("AGENTS_PATH", "agents"), "reports", f"agentreports/{VERSION}",
               log, seconds=AUTHENTIK_CACHE_SECONDS)


def shown(name):
    return (REG.shown(name) or NAMES.get(name, name)) if name else ""


def who_text(by, requested_by=None):
    """'Ana Lind via Hermes' when an agent says who asked; the agent's own name is always there."""
    agent_name = shown(by)
    return f"{requested_by} via {agent_name}" if requested_by and requested_by != agent_name else agent_name


def agent(header):
    """The agent this key belongs to, or None. Raises Unavailable when only Authentik could have said."""
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    found = REG.find(token) if token else None
    if found:
        return found
    for key, name in KEYS.items():
        if token and hmac.compare_digest(token, key):
            found = name
    if found and REG.knows(found):
        return None   # the register rules it: the key was replaced there, or the agent is switched off
    if token and not found and REG.failed:
        raise Unavailable("Your key cannot be checked right now. Try again in a minute.")
    return found


# --- reports as the outside sees them -------------------------------------------------------

def url_of(slug, version=None):
    """The address to share: the report inside the site (panel on the left); /<slug>.html is the bare page."""
    path = f"/r/{slug}/v/{version}" if version else f"/r/{slug}"
    return PUBLIC_URL + path


def public(meta):
    return {"slug": meta["slug"], "title": meta["title"], "description": meta.get("description", ""),
            "category": meta.get("category", ""), "tags": meta.get("tags", []), "format": meta.get("format"),
            "version": meta["version"], "created": meta.get("created"), "created_by": meta.get("created_by"),
            "created_for": meta.get("created_for"), "updated": meta.get("updated"), "updated_by": meta.get("updated_by"),
            "updated_for": meta.get("updated_for"),
            "created_by_text": who_text(meta.get("created_by"), meta.get("created_for")),
            "updated_by_text": who_text(meta.get("updated_by"), meta.get("updated_for")),
            "archived": bool(meta.get("archived")), "draft": bool(meta.get("draft")),
            "restricted": bool(LEVELS and meta.get("restricted")),
            "set_by_person": sorted(meta.get("locked") or {}), "url": url_of(meta["slug"])}


# --- MCP tools ------------------------------------------------------------------------------

def restricted_arg(a, level):
    """publish_report's and update_report_details' restricted: None = leave as it is."""
    if not LEVELS or a.get("restricted") is None:
        return None
    if a["restricted"] and not level:
        raise ValueError(f"You may not publish {RESTRICTED_LABEL} reports.")
    return bool(a["restricted"])


def t_publish(a, who, level):
    title = a.get("title")
    slug = a.get("slug") or slugify(title or "")
    existed = store.get(slug)
    if existed and not sees(existed, level):
        raise ValueError(f"The address '{slug}' is taken. Choose another slug.")
    restricted = restricted_arg(a, level)
    fmt = a.get("format") or "html"
    description = a.get("description") if a.get("description") is not None else (existed or {}).get("description")
    attachments = decode_attachments(a.get("attachments"))
    data = {**(store.attachments(slug) if existed else {}), **{n: b for n, b in attachments.items() if b is not None}}
    for n, b in attachments.items():
        if b is None:
            data.pop(n, None)
    errors, warnings = checks.check(a.get("content") or "", fmt, {"description": description}, REPORT_STYLE, data)
    if errors:
        raise ValueError("Not published. " + " ".join(errors))
    draft = a.get("draft")
    meta, changed = store.publish(slug, a.get("content") or "", who, fmt=fmt,
                                  note=a.get("note"), expected_version=a.get("expected_version"),
                                  requested_by=a.get("requested_by"), draft=None if draft is None else bool(draft),
                                  attachments=attachments,
                                  title=title, description=a.get("description"), category=a.get("category"),
                                  tags=a.get("tags"), restricted=restricted)
    log(f"{who}: published {slug} v{meta['version']}{' (draft)' if meta.get('draft') else ''}"
        f"{'' if changed else ' (same content)'}{f', {len(warnings)} warnings' if warnings else ''}")
    kept = meta.pop("kept", {})
    if kept:
        warnings.append("Kept as a person set it in the browser, not what you sent: " + "; ".join(
            f"{k} {v!r}" for k, v in kept.items()) + ". Use these from now on" + (
            ", also as the report's own heading (# line)." if "title" in kept else "."))
    elif "title" in (meta.get("locked") or {}):
        heading = heading_of(a.get("content") or "", fmt)
        if heading and heading != meta["title"]:
            warnings.append(f"A person named this report {meta['title']!r} in the browser; its heading still says "
                            f"{heading!r}. Use the same name in the next version.")
    note = ("A draft: people can open it at the url, but it is not on the start page or in list_reports. Publish "
            "again with draft=false when it is right." if meta.get("draft") else
            "The start page lists it automatically. Earlier versions are kept." if changed else
            "Content identical to the current version: no new version, details updated.")
    return {**public(meta), "new_report": not existed, "new_version": changed, "warnings": warnings, "note": note}


def heading_of(content, fmt):
    """The report's own first heading: the markdown '# ' line or the first <h1>."""
    m = (re.search(r"(?m)^# +(.+?)\s*$", content) if fmt == "markdown"
         else re.search(r"(?is)<h1\b[^>]*>(.*?)</h1>", content))
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).split()) if m else ""


def decode_attachments(items):
    """publish_report's attachments: [{name, content}] (content a CSV/JSON string, or null to remove one)."""
    out = {}
    for item in items or []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ValueError("attachments: each entry is {name, content}, e.g. {\"name\": \"invoices.csv\", \"content\": \"...\"}")
        c = item.get("content")
        out[item["name"]] = None if c is None else (c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)).encode()
    return out


def t_check(a, level):
    fmt = a.get("format") or "html"
    data = {n: b for n, b in decode_attachments(a.get("attachments")).items() if b is not None}
    existing = store.get(a["slug"]) if a.get("slug") else None
    existing = existing if sees(existing, level) else None
    if existing:
        data = {**store.attachments(a["slug"]), **data}
    description = a.get("description") if a.get("description") is not None else (existing or {}).get("description")
    errors, warnings = checks.check(a.get("content") or "", fmt, {"description": description}, REPORT_STYLE, data)
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "note": "Errors stop publish_report; warnings do not, but each is worth fixing." if errors or warnings
                    else "Nothing to fix."}


def t_details(a, who, level):
    try:
        if not sees(store.get(a.get("slug") or ""), level):
            raise KeyError(a.get("slug"))
        meta = store.update_details(a.get("slug"), who, title=a.get("title"), description=a.get("description"),
                                    category=a.get("category"), tags=a.get("tags"), restricted=restricted_arg(a, level))
    except KeyError:
        raise ValueError(f"No report '{a.get('slug')}'. See list_reports.")
    return public(meta)


def t_list(a, level):
    q = (a.get("query") or "").lower()
    rows = [m for m in visible(level)
            if (a.get("include_archived") or not m.get("archived"))
            and (a.get("include_drafts") or not m.get("draft"))
            and (not a.get("category") or (m.get("category") or "").lower() == a["category"].lower())
            and (not q or q in " ".join([m["slug"], m["title"], m.get("description", ""), m.get("category", "")]
                                        + m.get("tags", [])).lower())]
    cats = {}
    for m in visible(level):
        if not m.get("archived"):
            cats[m.get("category") or ""] = cats.get(m.get("category") or "", 0) + 1
    return {"count": len(rows), "reports": [public(m) for m in rows],
            "categories": dict(sorted(cats.items())),
            "note": "Reuse an existing category when one fits, so the start page stays tidy."}


def t_read(a, level):
    found = store.content(a.get("slug") or "", a.get("version"))
    if not found or not sees(found[0], level):
        raise ValueError(f"No report '{a.get('slug')}'" + (f" version {a['version']}" if a.get("version") else ""))
    meta, data, info = found
    return {**public(meta), "content_version": info["version"], "content_format": info["format"],
            "attachments": info.get("attachments") or {},
            "published_by": info["by"], "requested_by": info.get("requested_by"), "published": info["at"], "content": data.decode("utf-8", "replace"),
            "note": "Pass expected_version=version to publish_report to make sure nobody published in between."}


def t_versions(a, level):
    meta = store.get(a.get("slug") or "")
    if not sees(meta, level):
        raise ValueError(f"No report '{a.get('slug')}'.")
    return {"slug": meta["slug"], "current": meta["version"],
            "versions": [{**v, "url": url_of(meta["slug"], v["version"])} for v in store.versions(meta["slug"])]}


MARKDOWN_EXAMPLE = """# Overview — Q3 2026
What the quarter cost, per month and kind, and how much is tied to projects.

::kpis
- 3 752 294 kr | Total cost | +8 % on Q2
- 87,8 % | tied to a project
- 249 | invoices | 12 scanned
::

::note warn
252 832 kr is not in the books yet — see the reconciliation.
::

## Per month
```chart stacked title="Cost per month" unit="kr"
Month, Transport, Storage, Assembly
2026-07, 312000, 81000, 40000
2026-08, 298000, 84000, 52000
2026-09, 412000, 88000, 61000
```

## Largest projects
| Project | Customer | Cost (kr) |
|---|---|---:|
| SO03427 | Example AB | 412 000 |
| **Total** | | 1 204 000 |

::details How the numbers are counted
Invoices dated in the quarter; a credit note is subtracted from its invoice.
::

::sources
Built from the invoice service and the ledger on 2026-10-27. Not readable: 12 scanned invoices.
::
"""

REPORT_SKELETON = """<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Title of the report</title>
<link rel="stylesheet" href="/static/report.css">
<script src="/static/report.js" defer></script>
<link rel="icon" href="/favicon.ico">
</head>
<body>
<main class="r-page">
  <a class="r-back" href="/">← {back}</a>
  <p class="r-eyebrow">Category</p>
  <h1>Title of the report</h1>
  <p class="r-lead">What the reader learns here, in one or two sentences.</p>
  <p class="r-meta"><span>Data up to 2026-10-26</span><span>Source: …</span></p>
  <nav class="r-nav"><a href="x-overview.html" aria-current="page">Overview</a><a href="x-details.html">Details</a></nav>

  <div class="r-kpis">
    <div class="r-kpi"><div class="r-kpi-value">3 752 294 kr</div><div class="r-kpi-label">Total cost</div><div class="r-kpi-note r-up">+12 % vs last month</div></div>
  </div>

  <h2>Per month</h2>
  <div class="r-note warn">Something the reader should check.</div>
  <div class="r-table-wrap"><table class="r-table">
    <thead><tr><th>Month</th><th class="num">Amount</th><th>Share</th></tr></thead>
    <tbody><tr><td>2026-10</td><td class="num">412 000</td><td><span class="r-bar c1"><span style="width:42%"></span></span></td></tr></tbody>
    <tfoot><tr><td>Total</td><td class="num">412 000</td><td></td></tr></tfoot>
  </table></div>

  <footer class="r-sources"><p>Built from …, on 2026-10-26. Not readable: …</p></footer>
</main>
</body>
</html>"""

STYLE_CLASSES = {
    "r-page": "the page container (wrap everything in <main class=\"r-page\">)",
    "r-back": "link back to the start page: <a class=\"r-back\" href=\"/\">",
    "r-eyebrow, h1, r-lead, r-meta": "header: category line, title, one-sentence summary, date and sources",
    "r-nav": "links between the pages of one report set; mark the current one with aria-current=\"page\"",
    "r-kpis > r-kpi (r-kpi-value, r-kpi-label, r-kpi-note)": "key figures; add r-up / r-down to a note for change",
    "r-card, r-grid": "a panel, and a responsive grid of panels",
    "r-note (warn, bad, good)": "a highlighted remark",
    "r-tag (c1–c6)": "a small label, optionally in one of six series colours",
    "r-toolbar, r-search, r-chips > r-chip[aria-pressed]": "filters; keep the filter state in the URL, not storage",
    "r-table-wrap > table.r-table": "tables with a sticky header; th.num/td.num right-align figures; tr.r-group, "
                                     "tr.r-total or tfoot for subtotals; r-muted for secondary text",
    "r-bar (c1–c6) > span[style=width:N%]": "a simple horizontal bar in a table cell",
    "r-legend": "a legend: <span><i style=\"background:var(--c1)\"></i>Series A</span>",
    "details.r-details": "a collapsible section",
    "r-sources": "the footer with sources and what could not be read",
}


def t_style(_):
    return {"recommended": "markdown — publish_report(format=\"markdown\"): far less to write than HTML, checked "
                           "on publish, and always drawn in the site's look with charts. Use HTML only for what "
                           "markdown cannot do (e.g. an interactive filter).",
            "markdown": {
                "example": MARKDOWN_EXAMPLE,
                "blocks": {"# Title": "the report's heading; the paragraph right after it is the lead",
                           "::kpis … ::": "key figures, one per line: - value | label | note (a note starting "
                                          "with + or - is coloured as up/down)",
                           "::note warn|bad|good … ::": "a highlighted remark",
                           "```chart bar|stacked|hbar|line|donut title=\"…\" unit=\"…\"": "CSV: a header row "
                           "(label, series…) then one row per label; numbers may use spaces and a decimal comma",
                           "| table |": "markdown tables; numeric columns are right-aligned, a row whose first cell "
                                        "is **bold** is a total",
                           "```datatable file.csv search filter=\"A, B\" sort=\"Date desc\" sum=\"Amount\" page=\"50\"\n```":
                               "an interactive table from a data file sent with the report (attachments): search, "
                               "a dropdown per filter column, click-to-sort headers, totals that follow the filter, "
                               "paging and CSV download. Link columns: [text](url) or a /path or https URL. Deep "
                               "link: report.html?Carrier=X preselects a filter. CSV inside the block works too",
                           "```chart bar data=\"file.csv\" x=\"Month\" y=\"Amount\" group=\"Carrier\"\n```":
                               "a chart summed from the same data file (without y: a count of rows; order=\"value\" "
                               "sorts by size; top=\"10\" keeps the ten largest x values, by total, other=\"Others\" adds one bar "
                               "for the rest; more than six groups are folded into Other)",
                           "{{sum(\"Amount\")}}": "a figure computed from the data file when the page is drawn, in "
                               "::kpis or anywhere in the text — use these instead of typing numbers, so the figures "
                               "always match the table and chart: count(), distinct(\"Customer\"), sum/avg/min/max"
                               "(\"Amount\"), share(\"Amount\", where=\"Carrier = Alpha\") (a percent), "
                               "top(\"Customer\", \"Amount\") (the largest, rank=\"2\" the next), "
                               "topvalue(\"Customer\", \"Amount\") (its total), topshare(\"Customer\", \"Amount\") (its share, a percent — "
                               "follows whoever is largest, unlike share with a fixed name); where=\"A = x and B != ''\" (=, !=, >, <; '' is empty) "
                               "filters any of them; the file name first when there are several (sum(file.csv, "
                               "\"Amount\")); | kr adds a unit. Example: - {{sum(\"Amount\") | kr}} | Total cost",
                           "::details Title … ::": "a section the reader can fold out",
                           "::grid … ::, ::card … ::": "panels side by side",
                           "::sources … ::": "the footer: what the report is built on and when (always)"},
                "links": "relative links to other reports ('other-slug.html') open them inside the site",
                "data": "Large data never goes through you: a script writes it to a CSV/JSON file from the data "
                        "services and publishes it as an attachment; the markdown only names the file. Keep the "
                        "columns plain (dates as 2026-09-02, numbers without units), one row per record. Then let the page "
                        "compute the key figures from it ({{sum(\"Amount\")}}) rather than writing them yourself."},
            "stylesheet": '<link rel="stylesheet" href="/static/report.css"><script src="/static/report.js" defer></script>',
            "charts_in_html": '<div class="r-chart" data-type="bar|stacked|hbar|line|donut"><script type="application/json">'
                              '{"labels": ["Jul", "Aug"], "unit": "kr", "series": [{"name": "Transport", "values": [312000, 298000]}]}'
                              '</script></div> — drawn by /static/report.js in the site\'s colours, with hover values',
            "how": "Link the stylesheet in <head> and build the page from the classes below. Do not set your own "
                   "colours, fonts or background: the site's look (and dark mode) comes from the stylesheet, so a "
                   "report looks like the start page and changes with it. Inline CSS only for layout the kit lacks. "
                   "For charts use the series colours var(--c1)…var(--c6) and var(--accent).",
            "colours": {"accent": "var(--accent)", "text": "var(--text)", "muted": "var(--muted)",
                        "surface": "var(--surface)", "series": ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)",
                                                                "var(--c5)", "var(--c6)"],
                        "brand_values": BRAND_INFO.get("colours", {})},
            "fonts": {"heading": BRAND_INFO.get("heading_font") or "system sans-serif",
                      "body": BRAND_INFO.get("body_font") or "system sans-serif",
                      "note": "Loaded by the stylesheet; do not add font links."},
            "classes": STYLE_CLASSES,
            "skeleton": REPORT_SKELETON.replace("{lang}", LANG).replace("{back}", T["back"]),
            "rules": ["A complete HTML document with data inline; no external scripts unless needed for a chart.",
                      "Reports run in a sandbox: localStorage and cookies do not work; keep filter state in the URL.",
                      "Must work at 390 px wide: tables inside r-table-wrap, no fixed widths.",
                      "Write numbers with the unit and the definition used (e.g. which invoices are counted).",
                      "End with r-sources: what the report is built on and what could not be read."]}


BRAND_HELP = ("Colours as #rrggbb or #rrggbbaa: " + ", ".join(brandstore.COLOURS) + "; dark: an object with "
              + ", ".join(brandstore.DARK) + " for dark mode; heading_font, body_font (family names, the font files "
              "given in files and declared in fonts); heading_weight 100–900; heading_scale 0.7–1.6; radius 0–24; "
              "series: up to six chart colours; fonts: [{family, file, weight, style, unicode_range}].")


def t_get_brand(_):
    cur = brands.current()
    return {"version": cur, "current": f"v{cur}" if cur else "the base look (no agent changes)",
            "settings": BRAND_INFO.get("settings", {}), "agent_layer": brands.settings(),
            "files": {n: ("agent" if n in brands.files() else "site") for n in BRANDING["files"]
                      if BRANDING["files"][n] != DEFAULT_ICONS.get(n)} | {f"fonts/{n}": "font" for n in BRANDING["fonts"]},
            "history": brands.history(20), "allowed": BRAND_HELP,
            "files_allowed": f"{', '.join(brandstore.IMAGES)} (images up to {brandstore.MAX_IMAGE // 1024} kB) and fonts "
                             f"named like body.woff2 (up to {brandstore.MAX_FONT // 1024} kB)",
            "note": "update_brand changes it, restore_brand(version) goes back, version 0 is the base look. People see "
                    "the history at /brand and can restore it too."}


def t_update_brand(a, who):
    files = dict(brandstore.decode_file(item) for item in (a.get("files") or []))
    meta = brands.update(who, settings=a.get("settings"), files=files, note=a.get("note"),
                         base_dirs=[BRAND_DIR] if BRAND_DIR else [])
    reload_brand()
    log(f"{who}: brand v{meta['version']} ({', '.join(meta['settings'] + meta['files'])})")
    return {**meta, "url": PUBLIC_URL + "/brand",
            "result": "Live now on the start page and in reports that link /static/report.css (within minutes). "
                      "Check it in the browser; restore_brand goes back."}


def t_restore_brand(a, who):
    try:
        meta = brands.restore(a.get("version", 0), who)
    except (KeyError, ValueError, TypeError):
        raise ValueError("No such version; see get_brand for the history (0 is the base look).")
    reload_brand()
    log(f"{who}: brand v{meta['version']} ({meta['note']})")
    return meta


S = {"type": "string"}
TOOLS = [
    ("publish_report", lambda a, c: t_publish(a, c["who"], c["level"]),
     "Publish a report, or a new version of one, for people to read in the browser. Give a title, the "
     "content — preferably markdown (format=markdown, see report_style: key figures, notes, charts and tables in "
     "a few lines, always in the site's look) or a complete HTML page — a one-or-two sentence description "
     "and a category: the start page shows them as a card, so you never write an index page yourself. "
     "Publishing the same slug again adds a version; earlier ones are kept and a person can restore them. "
     "Reports cannot be deleted or hidden by agents. A title, description or category a person set in the "
     "browser is kept; the result's warnings say so. Link between reports with relative links "
     "('other-slug.html').",
     {"title": {**S, "description": "Shown on the card and in lists"},
      "content": {**S, "description": "The report: a full HTML document (inline CSS/JS) or markdown"},
      "slug": {**S, "description": "Address: lowercase, digits, hyphens. Default: made from the title. "
                                   "Use the same slug to update a report. The slug is the report's lasting id: "
                                   "people may rename it in the browser, so find it with list_reports"},
      "format": {**S, "enum": list(FORMATS), "description": "html (default) or markdown"},
      "description": {**S, "description": "What the reader finds in it, one or two sentences"},
      "category": {**S, "description": "Groups cards on the start page; reuse existing ones (list_reports)"},
      "tags": {"type": "array", "items": S, "description": "Optional keywords"},
      "note": {**S, "description": "What changed in this version"},
      "requested_by": {**S, "description": "The person who asked for this report, when several people share "
                                          "this agent; shown as '<person> via <agent>'"},
      "expected_version": {"type": "integer", "description": "Refuse if the report is no longer at this version"},
      "draft": {"type": "boolean", "description": "true: a new report as a draft, not on the start page yet; "
                                                  "false: make a draft public"},
      "attachments": {"type": "array", "items": {"type": "object"},
                      "description": "Data files for ```datatable``` and charts with data=: [{name: 'invoices.csv', "
                                     "content: '<CSV or JSON>'}]; kept with later versions unless given again (content "
                                     "null removes one). Send large data from a script, not through the model"}},
     ["title", "content"]),
    ("check_report", lambda a, c: t_check(a, c["level"]),
     "Check a report before publishing it: errors that would stop it (a script instead of a page, markdown that "
     "does not parse) and warnings (no description, own colours, own menu, too wide for a phone, no sources). "
     "publish_report runs the same checks and returns the warnings.",
     {"content": S, "format": {**S, "enum": list(FORMATS)}, "description": S, "slug": S,
      "attachments": {"type": "array", "items": {"type": "object"}}}, ["content"]),
    ("update_report_details", lambda a, c: t_details(a, c["who"], c["level"]),
     "Change the title, description, category or tags of a report without publishing new content. Not those a "
     "person set in the browser (set_by_person in list_reports).",
     {"slug": S, "title": S, "description": S, "category": S, "tags": {"type": "array", "items": S}}, ["slug"]),
    ("list_reports", lambda a, c: t_list(a, c["level"]),
     "The published reports with title, description, category, version and link, and the categories in use.",
     {"category": S, "query": {**S, "description": "Words in slug, title, description, category or tags"},
      "include_archived": {"type": "boolean"}, "include_drafts": {"type": "boolean"}}, []),
    ("read_report", lambda a, c: t_read(a, c["level"]),
     "Read a report's content (the current version, or an older one), e.g. to build on it.",
     {"slug": S, "version": {"type": "integer"}}, ["slug"]),
    ("report_versions", lambda a, c: t_versions(a, c["level"]),
     "Every version of a report: when, by whom, the note and a link to each.", {"slug": S}, ["slug"]),
]
if AGENT_BRANDING:
    TOOLS += [
        ("get_brand", lambda a, c: t_get_brand(a),
         "The site's look: current logo, fonts and colours, what agents changed, the history, and what may be set.",
         {}, []),
        ("update_brand", lambda a, c: t_update_brand(a, c["who"]),
         "Change the site's look: colours, fonts, logo and icons, in one change that becomes one version (people "
         "can roll it back). E.g. to match a company's website: take its logo, fonts and colours. Files can be "
         "URLs (https, public sites), fetched by the server, so they do not pass through you. " + BRAND_HELP,
         {"settings": {"type": "object", "description": "brand.json keys to set; null removes one"},
          "files": {"type": "array", "description": "[{name, url} | {name, base64} | {name, remove: true}]; names: "
                                                    + ", ".join(brandstore.IMAGES) + ", or fonts like body.woff2",
                    "items": {"type": "object"}},
          "note": {**S, "description": "What changed and why, e.g. 'colours and fonts from example.com'"}}, ["note"]),
        ("restore_brand", lambda a, c: t_restore_brand(a, c["who"]),
         "Go back to an earlier look (a version from get_brand), or to the base look with version 0.",
         {"version": {"type": "integer"}}, ["version"]),
    ]
if REPORT_STYLE:
    TOOLS.insert(1, ("report_style", lambda a, c: t_style(a),
                     "How reports on this site should look: the stylesheet to link, the classes to use, a page "
                     "skeleton and the rules. Call it before building a report.", {}, []))
if LEVELS:
    RESTRICTED_PROP = {"type": "boolean", "description": f"true: a {RESTRICTED_LABEL} report, seen only by people in "
                       f"{RESTRICTED_LABEL} and agents allowed to; for everyone else it does not exist. false: everyone "
                       "with access sees it. Leave out to keep it as it is (new reports: everyone)."}
    for _n, _f, _d, _p, _r in TOOLS:
        if _n in ("publish_report", "update_report_details"):
            _p["restricted"] = RESTRICTED_PROP
BY_NAME = {n: fn for n, fn, *_ in TOOLS}


def tool_list():
    return [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r},
             "annotations": {"readOnlyHint": n not in ("publish_report", "update_report_details", "update_brand",
                                                       "restore_brand"),
                             "destructiveHint": False}} for n, _, d, p, r in TOOLS]


def rpc(msg, who):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "agentreports", "version": VERSION},
                   "instructions": f"{TITLE}: publish reports for people with publish_report. The start page is "
                                   "generated from title, description and category. Nothing you publish replaces "
                                   "history: each publish is a version."
                                   + (" Write reports in markdown (format=markdown) where you can: key figures, notes, "
                                      "charts and tables in a few lines, drawn in the site's look. For HTML, link "
                                      "/static/report.css and /static/report.js and use the r-* classes, no colours or "
                                      "fonts of your own. report_style has the details; check_report finds problems "
                                      "first." if REPORT_STYLE else "")})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": tool_list()})
    if method == "tools/call":
        fn = BY_NAME.get(params.get("name"))
        if not fn:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool: {params.get('name')}"}}
        args = params.get("arguments") or {}
        try:
            ctx = {"who": who, "level": agent_level(who)}
            works_for = owner_of(who)
            if works_for:
                owner = owner_state(who, works_for)
                if not owner["ok"]:
                    raise ValueError("The person this agent works for has no access to the reports any more.")
                if params.get("name") == "publish_report" and not args.get("requested_by"):
                    args = {**args, "requested_by": owner["name"]}
            result = fn(args, ctx)
            return ok({"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}],
                       "structuredContent": result, "isError": False})
        except (ValueError, KeyError, TypeError) as e:
            return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


# --- pages ----------------------------------------------------------------------------------

def asset(name):
    with open(os.path.join(UI, name), "rb") as f:
        return f.read()


def hex_color(value):
    return value if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", value) else None


def ink_for(color, dark="#08201d"):
    """Dark or white text on a button of this colour, whichever reads better."""
    r, g, b = (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    return dark if 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2] > 0.3 else "#ffffff"


def font_name(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9 _-]{1,60}", value) else None


BRAND_INFO = {}
BRAND_FILES = ("logo.svg", "logo.png", "logo-dark.svg", "logo-dark.png", "favicon.svg", "favicon.png",
               "favicon.ico", "apple-touch-icon.png")


def brand_layers():
    """BRAND_DIR (the operator's) first, then the layer agents maintain, when that is allowed."""
    layers = [BRAND_DIR] if BRAND_DIR else []
    agent_dir = brands.layer_dir() if AGENT_BRANDING else None
    return layers + ([agent_dir] if agent_dir else [])


def merged_settings(layers):
    cfg = {}
    for layer in layers:
        try:
            with open(os.path.join(layer, "brand.json"), encoding="utf-8") as f:
                more = json.load(f)
        except (OSError, ValueError):
            continue
        for key, value in more.items():
            cfg[key] = {**cfg.get("dark", {}), **value} if key == "dark" and isinstance(value, dict) else value
    return cfg


def layer_file(layers, name):
    """The path of name in the last layer that has it."""
    for layer in reversed(layers):
        path = os.path.join(layer, name)
        if os.path.isfile(path):
            return path
    return None


def brand():
    """Files, fonts and colours from the brand layers over the defaults. Returns (assets, css)."""
    layers = brand_layers()
    found = {}
    for name in BRAND_FILES:
        path = layer_file(layers, name)
        if path and os.path.getsize(path) <= 2 * 1024 * 1024:
            with open(path, "rb") as f:
                found[name] = f.read()
    cfg = merged_settings(layers)
    if "favicon.svg" not in found and "favicon.png" not in found and "logo.svg" in found:
        found["favicon.svg"] = found["logo.svg"]

    rules, light, root = [], {}, []
    text = hex_color(cfg.get("text"))
    for key, var in (("background", "--bg"), ("surface", "--surface"), ("surface_2", "--surface-2"),
                     ("text", "--text"), ("muted", "--muted"), ("faint", "--faint"), ("line", "--line"),
                     ("line_strong", "--line-strong"), ("accent", "--accent"), ("accent_text", "--accent-text")):
        if hex_color(cfg.get(key)):
            light[var] = cfg[key]
    if "--bg" in light:
        light["--bg-grad"] = "none"
    if "--accent" in light:
        light["--accent-ink"] = hex_color(cfg.get("accent_ink")) or ink_for(light["--accent"], text or "#08201d")
        light["--accent-soft"] = f"color-mix(in srgb, {light['--accent']} 16%, {light.get('--surface', '#ffffff')})"
    # Fonts: files in BRAND_DIR, declared in brand.json, served from this site (nothing from a font CDN).
    for font in cfg.get("fonts") or []:
        family, file = font_name(font.get("family")), str(font.get("file") or "")
        path = layer_file(layers, file) if re.fullmatch(r"[A-Za-z0-9._-]+\.woff2?", file) else None
        if not family or not path:
            log(f"brand.json: font {font!r} skipped (family, and a .woff2 file in the brand folder)")
            continue
        with open(path, "rb") as f:
            found["fonts/" + file] = f.read()
        weight = str(font.get("weight") or "400")
        style = "italic" if font.get("style") == "italic" else "normal"
        rng = font.get("unicode_range")
        rng = f" unicode-range: {rng};" if isinstance(rng, str) and re.fullmatch(r"[Uu0-9A-Fa-f+?, -]+", rng) else ""
        rules.append(f"@font-face {{ font-family: '{family}'; src: url('/brand/fonts/{file}') "
                     f"format('{'woff2' if file.endswith('2') else 'woff'}'); font-weight: {weight if re.fullmatch(r'[0-9 ]+', weight) else '400'}; "
                     f"font-style: {style}; font-display: swap;{rng} }}")
    if font_name(cfg.get("body_font")):
        root.append(f"--font-body: '{cfg['body_font']}', ui-sans-serif, system-ui, sans-serif;")
    if font_name(cfg.get("heading_font")):
        root.append(f"--font-heading: '{cfg['heading_font']}', Georgia, serif;")
        root.append("--heading-tracking: 0;")
    if str(cfg.get("heading_weight", "")).isdigit():
        root.append(f"--heading-weight: {int(cfg['heading_weight'])};")
    if isinstance(cfg.get("heading_scale"), (int, float)) and 0.7 <= cfg["heading_scale"] <= 1.6:
        root.append(f"--heading-scale: {cfg['heading_scale']};")
    series = [c for c in (cfg.get("series") or []) if hex_color(c)][:6]
    root += [f"--c{i}: {c};" for i, c in enumerate(series, 1)]
    if isinstance(cfg.get("radius"), int) and 0 <= cfg["radius"] <= 24:
        root.append(f"--radius: {cfg['radius']}px; --radius-control: {min(cfg['radius'], 11)}px;")
    root += [f"{k}: {v};" for k, v in light.items()]
    if root:
        rules.append(":root { " + " ".join(root) + " }")
    night = cfg.get("dark") if isinstance(cfg.get("dark"), dict) else {}
    dark_vars = {var: night[key] for key, var in (("background", "--bg"), ("surface", "--surface"),
                                                  ("surface_2", "--surface-2"), ("text", "--text"), ("muted", "--muted"),
                                                  ("faint", "--faint"), ("line", "--line"), ("line_strong", "--line-strong"))
                 if hex_color(night.get(key))}
    if "--bg" in dark_vars:
        dark_vars["--bg-grad"] = "none"
    dark = hex_color(cfg.get("accent_dark")) or light.get("--accent")
    if dark:
        dark_vars.update({"--accent": dark, "--accent-text": dark, "--accent-ink": ink_for(dark, dark_vars.get("--bg", "#08201d")),
                          "--accent-soft": f"color-mix(in srgb, {dark} 18%, {dark_vars.get('--surface', '#131c1e')})"})
    if dark_vars:
        block = " ".join(f"{k}: {v};" for k, v in dark_vars.items())
        rules.append("@media (prefers-color-scheme: dark) { :root:not([data-theme=\"light\"]) { " + block + " } }")
        rules.append(":root[data-theme=\"dark\"] { " + block + " }")
    if cfg and not rules:
        log("brand.json: nothing usable in it (colours are #rrggbb, fonts need a file); ignored")
    BRAND_INFO.clear()
    BRAND_INFO.update(settings=cfg, colours={k: cfg[k] for k in ("accent", "accent_text", "background", "surface", "text", "muted")
                               if hex_color(cfg.get(k))},
                      heading_font=font_name(cfg.get("heading_font")), body_font=font_name(cfg.get("body_font")))
    return found, "\n".join(rules).encode()


def brand_html(found):
    """The <link rel=icon> lines and the logo element, from whatever the brand provides."""
    icons = []
    if "favicon.png" in found:
        icons.append('<link rel="icon" href="/favicon.png?v={v}" type="image/png">')
    else:
        icons.append('<link rel="icon" href="/favicon.svg?v={v}" type="image/svg+xml">')
    icons.append('<link rel="icon" href="/favicon.ico?v={v}" sizes="any">')
    icons.append('<link rel="apple-touch-icon" href="/apple-touch-icon.png?v={v}">')
    logo = next((f"/{n}" for n in ("logo.svg", "logo.png") if n in found), "/favicon.svg")
    dark = next((f"/{n}" for n in ("logo-dark.svg", "logo-dark.png") if n in found), None)

    def logo_el(height):
        img = f'<img src="{logo}?v={{v}}" alt="" height="{height}">'
        if not dark:
            return img
        # Both, and CSS shows one: a <picture> media query would follow the system, not the theme switch.
        return (f'<img class="logo-light" src="{logo}?v={{v}}" alt="" height="{height}">'
                f'<img class="logo-dark" src="{dark}?v={{v}}" alt="" height="{height}">')
    return "\n".join(icons), logo_el(32), logo_el(56)


ASSETS = {n: asset(n) for n in os.listdir(UI)}
REPORT_KIT = ASSETS.pop("report.css")
REPORT_JS = ASSETS.pop("report.js")  # not through the week-long cache of /static/*: reports link it without a version
DEFAULT_ICONS = {n: ASSETS[n] for n in ("favicon.svg", "favicon.ico", "apple-touch-icon.png")}
BRANDING = {}          # the current brand, swapped as a whole when it changes
_brand_lock = threading.Lock()


def reload_brand():
    files, css = brand()
    served = {**DEFAULT_ICONS, **{n: d for n, d in files.items() if not n.startswith("fonts/")}}
    v = hashlib.sha256(b"".join(ASSETS[n] for n in sorted(ASSETS)) + css
                       + b"".join(files[n] for n in sorted(files))).hexdigest()[:10]
    icons, logo_32, logo_56 = (x.replace("{v}", v) for x in brand_html(files))
    global BRANDING
    with _brand_lock:  # one new dict, swapped in whole: a request never sees half a brand
        BRANDING = dict(files=served, fonts={n[6:]: d for n, d in files.items() if n.startswith("fonts/")},
                        css=css, report_css=REPORT_KIT + b"\n/* brand */\n" + css, v=v,
                        icons=icons, logo_32=logo_32, logo_56=logo_56)


reload_brand()
TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
         ".ico": "image/x-icon", ".png": "image/png", ".html": "text/html; charset=utf-8"}


def esc(s):
    return html.escape(str(s if s is not None else ""), quote=True)


def json_script(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/").replace("<!--", "<\\!--")


THEME_SWITCH = """<div class="theme" role="group" aria-label="{theme}">
        <button type="button" data-theme-set="system" title="{system}" aria-label="{system}"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg></button>
        <button type="button" data-theme-set="light" title="{light}" aria-label="{light}"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button>
        <button type="button" data-theme-set="dark" title="{dark}" aria-label="{dark}"><svg viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg></button>
      </div>"""


def top_actions():
    switch = THEME_SWITCH.format(theme=esc(T["theme"]), system=esc(T["theme_system"]), light=esc(T["theme_light"]),
                                 dark=esc(T["theme_dark"]))
    link = f'<a class="btn ghost small" href="/brand">{esc(T["brand"])}</a>' if AGENT_BRANDING or BRAND_DIR else ""
    return (f'<div class="top-actions">{switch}{link}<form method="post" action="/logout">'
            f'<button class="btn ghost small" type="submit">{esc(T["logout"])}</button></form></div>')


def page(name, **values):
    """Fill a template in one pass, so text from a report can never fill in another placeholder."""
    values.setdefault("lang", LANG)
    values.setdefault("v", BRANDING["v"])
    values.setdefault("site_title", esc(TITLE))
    values.setdefault("icons", BRANDING["icons"])
    values.setdefault("top_actions", top_actions())
    values.setdefault("logo_32", BRANDING["logo_32"])
    values.setdefault("logo_56", BRANDING["logo_56"])

    def fill(m):
        if m.group(1):
            return esc(T.get(m.group(2), m.group(2)))
        return str(values.get(m.group(2), ""))
    return re.sub(r"\{\{(t\.)?(\w+)\}\}", fill, ASSETS[name].decode()).encode()


# Appended to a report shown inside the app: it tells the app which report is showing, and sends links to
# the start page or to another report's app address (/r/<slug>) to the app instead of opening the whole
# site inside the frame. It carries nothing but a slug or such a path.
FRAME_SCRIPT = """<script>(function(){var s=%s;try{parent.postMessage({agentreports:s},"*")}catch(e){}
document.addEventListener("click",function(e){var a=e.target.closest&&e.target.closest("a[href]");
if(!a||(a.target&&a.target!=="_self")||e.metaKey||e.ctrlKey||e.shiftKey)return;var u;try{u=new URL(a.href)}catch(x){return}
if(u.host!==location.host)return;if(u.pathname==="/"||/^\\/r\\/[a-z0-9-]+\\/?$/.test(u.pathname)){e.preventDefault();
parent.postMessage({agentreportsGo:u.pathname},"*")}},true)})();</script>"""


_update = {"at": 0, "info": None}
_update_lock = threading.Lock()


def _parse_version(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


def update_info():
    """The newest version on GitHub, asked at most every six hours; never blocks the page for long."""
    if not UPDATE_CHECK or not re.fullmatch(r"[\w.-]+/[\w.-]+", UPDATE_REPO):
        return None
    with _update_lock:
        if time.time() - _update["at"] < 6 * 3600 and _update["info"] is not None:
            return _update["info"]
        info = {"current": VERSION, "repo_url": f"https://github.com/{UPDATE_REPO}"}
        try:
            req = urllib.request.Request(f"https://raw.githubusercontent.com/{UPDATE_REPO}/main/app/VERSION",
                                         headers={"User-Agent": f"agentreports/{VERSION}"})
            with urllib.request.urlopen(req, timeout=4) as r:
                latest = r.read(64).decode().strip()
            info.update(latest=latest, update=_parse_version(latest) > _parse_version(VERSION))
            req = urllib.request.Request(f"https://api.github.com/repos/{UPDATE_REPO}/commits/main",
                                         headers={"User-Agent": f"agentreports/{VERSION}", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=4) as r:
                c = json.load(r)
            info.update(subject=str(c.get("commit", {}).get("message", "")).split("\n")[0][:140],
                        date=c.get("commit", {}).get("committer", {}).get("date"))
        except (OSError, ValueError) as e:
            info.setdefault("update", False)
            info["error"] = str(e)[:120]
        _update.update(at=time.time(), info=info)
        return info


def shell(slug=None, level=True):
    """The app: reports in a panel on the left; the overview, or one report, on the right."""
    reports = [public(m) for m in visible(level)]
    return page("dashboard.html", subtitle=esc(SUBTITLE),
                data=json_script({"lang": LANG, "words": T, "reports": reports, "open": slug,
                                  "site": TITLE, "brand_page": bool(AGENT_BRANDING or BRAND_DIR),
                                  "version": VERSION, "update_check": UPDATE_CHECK, "can_update": bool(DEPLOY_HOOK_URL)}))


def fmt_time(iso):
    """A <time> the page shows in the reader's own time zone; UTC until the script has run."""
    try:
        text = datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError):
        return ""
    return f'<time datetime="{esc(iso)}">{text}</time>'



def fmt_size(n):
    n = int(n or 0)
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} kB"


def details(slug, level=True):
    meta = store.get(slug)
    if not sees(meta, level):
        return None
    rows = []
    for v in store.versions(slug):
        current = v["version"] == meta["version"]
        restore = "" if current else (f'<button class="btn small" data-action="restore" data-slug="{esc(slug)}" '
                                      f'data-version="{v["version"]}">{esc(T["restore"])}</button>')
        rows.append(f'<tr><td><b>v{v["version"]}</b>{" <span class=badge>" + esc(T["current"]) + "</span>" if current else ""}'
                    f'</td><td>{fmt_time(v["at"])}</td><td title="{esc(v["by"])}">{esc(who_text(v["by"], v.get("requested_by")))}</td><td>{esc(v.get("note") or "")}</td>'
                    f'<td class="num">{esc(fmt_size(v["bytes"]))}</td><td class="actions">'
                    f'<a class="btn small ghost" href="/r/{esc(slug)}/v/{v["version"]}">{esc(T["view"])}</a>{restore}</td></tr>')
    archived = bool(meta.get("archived"))
    tags = "".join(f'<span class="tag">{esc(t)}</span>' for t in meta.get("tags", []))
    locked = meta.get("locked") or {}
    locked_note = "" if not locked else (
        f'<p class="locked-note">{esc(T["locked_note"])} '
        + "".join(f'<span class="lock-chip">{esc(T["f_" + k])}<button type="button" data-action="unlock" data-slug="{esc(slug)}" '
                  f'data-field="{k}" title="{esc(T["unlock_one"])}" aria-label="{esc(T["unlock_one"])}: {esc(T["f_" + k])}">×</button></span>'
                  for k in LOCKABLE if k in locked)
        + (f' <button class="link-btn" data-action="unlock" data-slug="{esc(slug)}">{esc(T["unlock"])}</button>' if len(locked) > 1 else "")
        + '</p>')
    cats = sorted({m.get("category") for m in visible(level) if m.get("category")})
    restricted = bool(LEVELS and meta.get("restricted"))
    level_button = "" if not (LEVELS and level) else (
        f'<button class="btn ghost" data-action="restricted" data-slug="{esc(slug)}" data-on="{"false" if restricted else "true"}">'
        f'{esc(T["unrestrict"] if restricted else T["restrict"])}</button>')
    return page("details.html", level_button=level_button, title=esc(meta["title"]), slug=esc(slug), description=esc(meta.get("description") or ""),
                category=esc(meta.get("category") or T["uncategorized"]), tags=tags,
                category_raw=esc(meta.get("category") or ""), locked_note=locked_note,
                restricted_badge=(f'<span class="badge restricted">{esc(T["restricted"])}</span>'
                                  if LEVELS and meta.get("restricted") else ""),
                category_options="".join(f'<option value="{esc(c)}">' for c in cats),
                created=fmt_time(meta.get("created")), created_by=esc(who_text(meta.get("created_by"), meta.get("created_for"))),
                updated=fmt_time(meta.get("updated")), updated_by=esc(who_text(meta.get("updated_by"), meta.get("updated_for"))),
                version=meta["version"], format=esc(meta.get("format")), rows="".join(rows),
                archived_class="is-archived" if archived else "",
                archive_action="unarchive" if archived else "archive",
                archive_label=esc(T["unarchive"] if archived else T["archive"]),
                data=json_script({"lang": LANG, "words": T}))


def brand_page():
    cur = brands.current()
    cfg = BRAND_INFO.get("settings", {})
    sw = []
    for key in ("background", "surface", "text", "accent", "accent_text"):
        if brandstore.HEX.match(str(cfg.get(key, ""))):
            sw.append(f'<span class="swatch" data-colour="{esc(cfg[key])}" title="{esc(key)} {esc(cfg[key])}"></span>')
    for i, c in enumerate(cfg.get("series") or []):
        if brandstore.HEX.match(str(c)):
            sw.append(f'<span class="swatch small" data-colour="{esc(c)}" title="series {i + 1} {esc(c)}"></span>')
    fonts = " · ".join(esc(cfg[k]) for k in ("heading_font", "body_font") if cfg.get(k))
    rows = []
    for h in brands.history():
        changed = ", ".join(h.get("settings", []) + h.get("files", []))
        restore = "" if h["version"] == cur else (
            f'<button class="btn small" data-action="brand-restore" data-version="{h["version"]}">{esc(T["restore"])}</button>')
        rows.append(f'<tr><td><b>v{h["version"]}</b>{" <span class=badge>" + esc(T["current"]) + "</span>" if h["version"] == cur else ""}</td>'
                    f'<td>{fmt_time(h.get("at"))}</td><td title="{esc(h.get("by"))}">{esc(shown(h.get("by")))}</td>'
                    f'<td>{esc(h.get("note") or "")}</td><td>{esc(changed)}</td><td class="actions">{restore}</td></tr>')
    if not rows:
        rows.append(f'<tr><td colspan="6">{esc(T["brand_none"] if AGENT_BRANDING else T["brand_off"])}</td></tr>')
    current = f'{esc(T["current"]).capitalize()}: ' + (f"v{cur}" if cur else esc(T["brand_current_base"])) + (f" · {fonts}" if fonts else "")
    base = (f'<button class="btn" data-action="brand-restore" data-version="0">{esc(T["brand_base"])}</button>'
            if cur and AGENT_BRANDING else "")
    return page("brand.html", swatches="".join(sw), current=current, base_button=base, rows="".join(rows),
                data=json_script({"lang": LANG, "words": T}))


def kit_version():
    """Changes with the report kit and the brand, so a cache in front never serves an old kit to a new page."""
    return hashlib.sha256(REPORT_JS + BRANDING["report_css"]).hexdigest()[:10]


def markdown_page(meta, data, version=None):
    text = data.decode("utf-8", "replace")
    try:
        return mdreport.render(text, meta["title"], meta.get("category") or "", LANG,
                               store.attachments(meta["slug"], version), kit_version()).encode()
    except mdreport.MarkdownError as e:  # stored before it was checked: show it as text rather than fail
        return (f'<!doctype html><html lang="{LANG}"><head><meta charset="utf-8"><title>{esc(meta["title"])}</title>'
                f'<link rel="stylesheet" href="/static/report.css"></head><body><main class="r-page">'
                f'<div class="r-note bad">{esc(str(e))}</div><pre>{esc(text)}</pre></main></body></html>').encode()


# --- http -----------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "agentreports", ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def ip(self):
        # X-Forwarded-For can be a list; the last entry is the one our own proxy added.
        value = (self.headers.get(PROXY_HEADER) if PROXY_HEADER else None) or ""
        return value.split(",")[-1].strip() or self.client_address[0]

    def send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        for k, v in (headers or {}).items():
            for one in (v if isinstance(v, list) else [v]):
                self.send_header(k, one)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def json(self, code, obj, headers=None):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json", headers)

    def ours(self, body, code=200):
        self.send(code, body, headers={"Content-Security-Policy": PAGE_CSP, "Cache-Control": "no-store",
                                       "X-Frame-Options": "DENY"})

    def redirect(self, where, headers=None):
        self.send(303, b"", headers={"Location": where, **(headers or {})})

    def read_cookie(self, name):
        c = http.cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return None
        return c[name].value if name in c else None

    def viewer(self):
        """The signed-in person, {"n", "e", "r", "u"}, or None."""
        if not hasattr(self, "_viewer"):
            self._viewer = live_viewer(session_viewer(self.read_cookie(COOKIE)))
        return self._viewer

    def signed_in(self):
        return self.viewer() is not None

    def level(self):
        return bool((self.viewer() or {}).get("r"))

    def cookie(self, value, max_age, name=COOKIE, path="/"):
        secure = "; Secure" if PUBLIC_URL.startswith("https://") else ""
        return f"{name}={value}; Path={path}; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}"

    def body(self, limit):
        """The request body, read once. Connections are reused (HTTP/1.1): a body left unread would be taken
        for the start of the next request ("{}GET")."""
        if getattr(self, "_body", None) is None:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 20 * 1024 * 1024:
                self.close_connection = True
                raise ValueError("too large")
            self._body = self.rfile.read(n)
        if len(self._body) > limit:
            raise ValueError("too large")
        return self._body

    def not_found(self):
        self.ours(page("message.html", title=esc(T["not_found"]), text=esc(T["not_found_text"])), 404)

    # --- GET ---

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self.__dict__.pop("_viewer", None)
        path, _, query = self.path.partition("?")
        if path == "/health":
            return self.json(200, {"ok": True, "version": VERSION})
        name = path.lstrip("/")
        b = BRANDING
        if name in b["files"]:
            # A brand image may come from an agent: an SVG is shown, never run.
            extra = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"} if name.endswith(".svg") else {}
            return self.send(200, b["files"][name], TYPES.get(os.path.splitext(name)[1], "application/octet-stream"),
                             {"Cache-Control": "public, max-age=604800", **extra})
        if path == "/static/brand.css":
            return self.send(200, b["css"], "text/css; charset=utf-8", {"Cache-Control": "public, max-age=604800"})
        if path.startswith("/static/") and path[8:] in ASSETS and not path.endswith(".html"):
            name = path[8:]
            return self.send(200, ASSETS[name], TYPES.get(os.path.splitext(name)[1], "application/octet-stream"),
                             {"Cache-Control": "public, max-age=604800"})
        if path.startswith("/brand/fonts/") and path[13:] in b["fonts"]:
            # Reports run sandboxed (an opaque origin), and fonts are always fetched with CORS.
            return self.send(200, b["fonts"][path[13:]], "font/woff2" if path.endswith("2") else "font/woff",
                             {"Cache-Control": "public, max-age=31536000, immutable", "Access-Control-Allow-Origin": "*"})
        if path == "/static/report.css":  # always served: markdown reports are drawn with it
            return self.send(200, b["report_css"], "text/css; charset=utf-8",
                             {"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*"})
        if path == "/static/report.js":
            return self.send(200, REPORT_JS, "text/javascript; charset=utf-8",
                             {"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*"})
        if path == "/mcp":
            return self.send(405, b"", headers={"Allow": "POST"})
        if path == "/robots.txt":
            return self.send(200, b"User-agent: *\nDisallow: /\n", "text/plain")
        if path == "/login":
            if self.signed_in():
                return self.redirect("/")
            q = urllib.parse.parse_qs(query)
            if AUTH == "oidc":
                if "out" in q:
                    return self.ours(page("message.html", title=esc(T["signed_out"]), text=esc(T["signed_out_text"])))
                return self.oidc_start(q.get("next", ["/"])[0])
            return self.ours(page("login.html", error="", next=esc(q.get("next", ["/"])[0])))
        if path == "/auth/callback" and AUTH == "oidc":
            return self.oidc_callback(urllib.parse.parse_qs(query))
        if not self.signed_in():
            return self.redirect("/login?next=" + urllib.parse.quote(self.path, safe=""))
        level = self.level()

        if path in ("/", "/index.html"):
            return self.redirect("/") if path != "/" else self.ours(shell(level=level))
        if path == "/brand":
            return self.ours(brand_page())
        if path == "/api/system/version":
            info = update_info() or {"current": VERSION}
            return self.json(200, {**info, "can_update": bool(DEPLOY_HOOK_URL)}, {"Cache-Control": "no-store"})
        if path == "/api/reports":
            return self.json(200, {"reports": [public(m) for m in visible(level)]}, {"Cache-Control": "no-store"})
        m = re.match(r"^/r/([a-z0-9-]+)/?$", path)
        if m:
            return self.ours(shell(m.group(1), level)) if sees(store.get(m.group(1)), level) else self.not_found()
        m = re.match(r"^/r/([a-z0-9-]+)/info$", path)
        if m:
            body = details(m.group(1), level)
            return self.ours(body) if body else self.not_found()
        m = re.match(r"^/r/([a-z0-9-]+)/v/(\d+)/data/([a-z0-9][a-z0-9._-]{0,60}\.(?:csv|json))$", path)
        if m:
            blob = store.attachments(m.group(1), int(m.group(2))).get(m.group(3)) if sees(store.get(m.group(1)), level) else None
            if blob is None:
                return self.not_found()
            ctype = "text/csv; charset=utf-8" if m.group(3).endswith(".csv") else "application/json"
            return self.send(200, blob, ctype, {"Content-Disposition": f'attachment; filename="{m.group(3)}"',
                                                "Content-Security-Policy": "sandbox", "Cache-Control": "private, no-cache"})
        m = re.match(r"^/r/([a-z0-9-]+)/v/(\d+)$", path)
        if m:
            return self.report(m.group(1), int(m.group(2)), level)
        m = re.match(r"^/([a-z0-9][a-z0-9-]*)(\.html|\.md)?$", path)
        if m:
            if m.group(2) != ".html":  # /slug and /slug.md lead to the page
                return self.redirect(f"/{m.group(1)}.html") if sees(store.get(m.group(1)), level) else self.not_found()
            return self.report(m.group(1), None, level)
        if FILES_DIR and (path + "/").startswith(FILES_ROUTE + "/"):
            return self.file(urllib.parse.unquote(path[len(FILES_ROUTE):]))
        return self.not_found()

    def report(self, slug, version=None, level=False):
        found = store.content(slug, version) if SLUG.match(slug) else None
        if not found or not sees(found[0], level):
            return self.not_found()
        meta, data, info = found
        if info["format"] == "markdown":
            data = markdown_page(meta, data, info["version"])
        if self.headers.get("Sec-Fetch-Dest") == "iframe":
            # Inside the site's panel: tell the page around it which report is showing, so a link from one
            # report to another updates the address bar and the panel. Only the slug, only to the parent.
            data += (FRAME_SCRIPT % json.dumps(meta["slug"])).encode()
        # The report runs in a sandbox: its scripts work, but it has no access to the session or to the
        # start page, so a report can not archive, restore or read anything on behalf of the reader.
        self.send(200, data, "text/html; charset=utf-8", {"Content-Security-Policy": REPORT_CSP,
                                                          "Cache-Control": "private, no-cache"})

    def file(self, rel):
        parts = [p for p in rel.split("/") if p]
        root = os.path.realpath(FILES_DIR)
        full = os.path.realpath(os.path.join(root, *parts)) if parts else root
        if (not parts or any(p.startswith(".") for p in parts) or not full.startswith(root + os.sep)
                or not os.path.isfile(full)):
            return self.not_found()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype == "image/svg+xml" or ctype.startswith("text/") or ctype.endswith(("xml", "json", "javascript")):
            ctype = "text/plain; charset=utf-8"  # shown, never run
        size = os.path.getsize(full)
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(full))
        self.send_response(200)
        for k, v in {"Content-Type": ctype, "Content-Length": str(size), "X-Content-Type-Options": "nosniff",
                     "Content-Security-Policy": "sandbox", "Cache-Control": "private, max-age=300",
                     "Content-Disposition": f'inline; filename="{safe}"'}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            with open(full, "rb") as f:
                try:
                    shutil.copyfileobj(f, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    # --- POST ---

    def do_POST(self):
        self._body = None
        self.__dict__.pop("_viewer", None)
        try:
            self.body(20 * 1024 * 1024)  # always consume it, whatever the route does with it
        except ValueError:
            return self.json(413, {"error": "too large"})
        path = self.path.partition("?")[0]
        if path == "/mcp":
            return self.mcp()
        if path == "/login":
            return self.login()
        # Everything else is a person acting in the browser: signed in, from our own page.
        same_origin = self.headers.get("X-Requested-With") == "agentreports" and (
            not self.headers.get("Origin") or urllib.parse.urlparse(self.headers["Origin"]).netloc == self.headers.get("Host"))
        if path == "/logout":
            return self.redirect("/login?out=1" if AUTH == "oidc" else "/login", {"Set-Cookie": self.cookie("", 0)})
        if not self.signed_in():
            return self.json(401, {"error": "sign in"})
        if not same_origin:
            return self.json(403, {"error": "forbidden"})
        if path == "/api/system/update":
            if not DEPLOY_HOOK_URL:
                return self.json(404, {"error": "not configured"})
            try:
                req = urllib.request.Request(DEPLOY_HOOK_URL, data=b"", method="POST",
                                             headers={"User-Agent": f"agentreports/{VERSION}"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    status = r.status
            except OSError as e:
                log(f"browser ({self.ip()}): update via deploy hook failed: {e}")
                return self.json(502, {"error": "the platform did not accept the deploy"})
            log(f"browser ({self.ip()}): update requested via the deploy hook ({status})")
            return self.json(200, {"started": True, "from": VERSION})
        who = (self.viewer() or {}).get("n") or "browser"
        if path == "/api/brand/restore" and AGENT_BRANDING:
            try:
                meta = brands.restore(int(json.loads(self.body(10_000) or b"{}").get("version", 0)), who)
            except (KeyError, ValueError, TypeError):
                return self.json(404, {"error": "not found"})
            reload_brand()
            log(f"{who} ({self.ip()}): brand v{meta['version']} ({meta['note']})")
            return self.json(200, meta)
        m = re.match(r"^/api/reports/([a-z0-9-]+)/(archive|unarchive|restore|details|unlock|restricted)$", path)
        if not m:
            return self.json(404, {"error": "not found"})
        slug, action = m.groups()
        if not sees(store.get(slug), self.level()):
            return self.json(404, {"error": "not found"})
        if action == "restricted" and not (LEVELS and self.level()):
            return self.json(404 if not LEVELS else 403, {"error": "not found" if not LEVELS else "forbidden"})
        try:
            if action == "restricted":
                on = json.loads(self.body(10_000) or b"{}").get("restricted")
                if not isinstance(on, bool):
                    return self.json(400, {"error": "restricted must be true or false"})
                meta = store.update_details(slug, who, person=True, restricted=on)
                action = f"restricted={'on' if on else 'off'}"
            elif action == "restore":
                v = int(json.loads(self.body(10_000) or b"{}").get("version"))
                meta = store.restore(slug, v, who)
            elif action == "details":
                body = json.loads(self.body(10_000) or b"{}")
                try:
                    meta = store.update_details(slug, who, person=True,
                                                **{k: body[k] for k in TEXT_FIELDS if isinstance(body.get(k), str)})
                except ValueError as e:
                    if store.get(slug):
                        return self.json(400, {"error": str(e)})
                    raise
            elif action == "unlock":
                fields = json.loads(self.body(10_000) or b"{}").get("fields")
                meta = store.unlock(slug, who, [f for f in fields if f in LOCKABLE] if isinstance(fields, list) else None)
            else:
                meta = store.set_archived(slug, action == "archive", who)
        except (KeyError, ValueError, TypeError):
            return self.json(404, {"error": "not found"})
        log(f"{who} ({self.ip()}): {action} {slug}")
        return self.json(200, public(meta))

    def login(self):
        ip = self.ip()
        try:
            form = urllib.parse.parse_qs(self.body(10_000).decode())
        except ValueError:
            return self.send(400)
        nxt = form.get("next", ["/"])[0]
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        if locked(ip):
            return self.ours(page("login.html", error=f'<p class="error">{esc(T["locked_out"])}</p>', next=esc(nxt)), 429)
        if AUTH != "password":
            return self.redirect("/login")
        if password_ok(form.get("password", [""])[0]):
            log(f"signed in from {ip}")
            return self.redirect(nxt, {"Set-Cookie": self.cookie(make_session({"n": "", "r": True}), SESSION_SECONDS)})
        failed(ip)
        log(f"wrong password from {ip}")
        time.sleep(0.5)
        return self.ours(page("login.html", error=f'<p class="error">{esc(T["wrong_password"])}</p>', next=esc(nxt)), 401)

    def oidc_start(self, nxt):
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        try:
            doc = oidc_config()
        except (OSError, ValueError) as e:
            log(f"sign-in: the provider cannot be reached: {e}")
            return self.ours(page("message.html", title=esc(T["sign_in_failed"]), text=esc(T["sign_in_failed_text"])), 502)
        state, nonce, verifier = (secrets.token_urlsafe(24) for _ in range(3))
        flow = sign("flow", {"s": state, "n": nonce, "v": verifier, "x": nxt}, 600)
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": OIDC_CLIENT_ID, "redirect_uri": PUBLIC_URL + "/auth/callback",
            "scope": OIDC_SCOPES, "state": state, "nonce": nonce, "code_challenge_method": "S256",
            "code_challenge": b64(hashlib.sha256(verifier.encode()).digest())})
        sep = "&" if "?" in doc["authorization_endpoint"] else "?"
        return self.redirect(doc["authorization_endpoint"] + sep + query,
                             {"Set-Cookie": self.cookie(flow, 600, FLOW_COOKIE, "/auth/")})

    def oidc_callback(self, q):
        flow = unsign("flow", self.read_cookie(FLOW_COOKIE))
        done = self.cookie("", 0, FLOW_COOKIE, "/auth/")
        failed_page = lambda code: self.send(code, page("message.html", title=esc(T["sign_in_failed"]),
                                                         text=esc(T["sign_in_failed_text"])),
                                             headers={"Content-Security-Policy": PAGE_CSP, "Cache-Control": "no-store",
                                                      "Set-Cookie": done})
        if not flow or not hmac.compare_digest(q.get("state", [""])[0], flow["s"]):
            log(f"sign-in from {self.ip()}: no or wrong state (expired, or not started here)")
            return failed_page(400)
        if "error" in q or "code" not in q:
            log(f"sign-in from {self.ip()}: the provider answered {q.get('error', ['no code'])[0]}")
            return failed_page(403)
        try:
            c = oidc_claims(q["code"][0], flow)
        except (OSError, ValueError, KeyError) as e:
            log(f"sign-in from {self.ip()}: {e}")
            return failed_page(403)
        groups = c.get("groups") if isinstance(c.get("groups"), list) else []
        name = " ".join(str(c.get("name") or c.get("preferred_username") or c.get("email") or c["sub"]).split())[:80]
        if OIDC_REQUIRED_GROUP and OIDC_REQUIRED_GROUP not in groups:
            log(f"sign-in: {name} is not in {OIDC_REQUIRED_GROUP}")
            return self.send(403, page("message.html", title=esc(T["no_access"]), text=esc(T["no_access_text"])),
                             headers={"Content-Security-Policy": PAGE_CSP, "Cache-Control": "no-store", "Set-Cookie": done})
        viewer = {"n": name, "e": str(c.get("email") or "")[:120], "r": bool(LEVELS and RESTRICTED_GROUP in groups)}
        ident = str(c["sub"]) if UUID.match(str(c["sub"])) else str(c.get("preferred_username") or "")
        if ident:
            viewer["u"] = ident[:150]
        log(f"{name} signed in from {self.ip()}{f' ({RESTRICTED_LABEL})' if viewer['r'] else ''}")
        return self.redirect(flow.get("x") or "/", {"Set-Cookie": [done, self.cookie(make_session(viewer), SESSION_SECONDS)]})

    def mcp(self):
        try:
            who = agent(self.headers.get("Authorization", ""))
        except Unavailable as e:
            return self.json(503, {"error": str(e)}, {"Retry-After": "30"})
        if not who:
            return self.json(401, {"error": "Missing or wrong key. Send Authorization: Bearer <key>."},
                             {"WWW-Authenticate": "Bearer"})
        try:
            msg = json.loads(self.body(20 * 1024 * 1024) or b"null")
        except ValueError:
            return self.json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}})
        batch = msg if isinstance(msg, list) else [msg]
        answers = [a for a in (rpc(m, who) for m in batch if isinstance(m, dict)) if a is not None]
        if not answers:
            return self.send(202, b"", "application/json")
        return self.json(200, answers if isinstance(msg, list) else answers[0])


def banner(title, tagline, rows):
    """Printed once at start, like LiteLLM's: which build this is and how it is set up. No secrets."""
    inner = max(len(title), len(tagline)) + 4
    print("\n".join([f"╭{'─' * inner}╮", f"│  {title.ljust(inner - 2)}│", f"│  {tagline.ljust(inner - 2)}│",
                     f"╰{'─' * inner}╯"] + [f"  {k:<9} {v}" for k, v in rows]), flush=True)


def main():
    problems = []
    if AUTH == "password" and len(PASSWORD) < 20:
        problems.append("REPORTS_PASSWORD must be at least 20 characters")
    if AUTH == "oidc":
        problems += [f"{n} must be set" for n, v in (("OIDC_ISSUER", OIDC_ISSUER), ("OIDC_CLIENT_ID", OIDC_CLIENT_ID),
                                                      ("OIDC_CLIENT_SECRET", OIDC_CLIENT_SECRET), ("PUBLIC_URL", PUBLIC_URL)) if not v]
        local = re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?/", OIDC_ISSUER + "/")
        if OIDC_ISSUER and not OIDC_ISSUER.startswith("https://") and not local:
            problems.append("OIDC_ISSUER must be https://")
    if AUTH not in ("password", "oidc"):
        problems.append("AUTH must be password or oidc")
    if AGENT_OWNERS and not (AUTHENTIK_URL and AUTHENTIK_TOKEN):
        problems.append("AGENT_OWNERS needs AUTHENTIK_URL and AUTHENTIK_TOKEN")
    if problems:
        for p in problems:
            log(p)
        log("Refusing to start.")
        sys.exit(1)
    REG.refresh()
    registered = [a["name"] + ("" if a["active"] else " (off)") for a in REG.agents() if a["has_key"]]
    in_env = sorted(n for n in set(KEYS.values()) if not REG.knows(n))
    if not in_env and not registered:
        log("no agent has a key, neither in the register nor in MCP_KEYS: agents cannot publish.")
    port = int(os.environ.get("PORT", "8000"))
    reports = store.all()
    banner(f"AgentReports {VERSION}", "Reports agents publish over MCP, for people to read", [
        ("site", f"{TITLE} on :{port}, {PUBLIC_URL or '(PUBLIC_URL not set)'}, {LANG}"),
        ("mcp", f"POST :{port}/mcp, {len(TOOLS)} tools"),
        ("sign-in", f"single sign-on, {OIDC_ISSUER}" + (f", group {OIDC_REQUIRED_GROUP}" if OIDC_REQUIRED_GROUP else "")
         if AUTH == "oidc" else "password"),
        ("levels", f"{RESTRICTED_LABEL}: group {RESTRICTED_GROUP}, agents {', '.join(sorted(RESTRICTED_KEYS)) or '-'}"
                   + (f", owners {', '.join(f'{a}={o}' for a, o in sorted(AGENT_OWNERS.items()))}" if AGENT_OWNERS else "")
                   + (f", people follow Authentik ({AUTHENTIK_CACHE_SECONDS:g} s)" if follows_authentik() else "")
         if LEVELS else "one"),
        ("agents", f"{len(in_env)} in MCP_KEYS: {', '.join(in_env) or '-'}"
                   + (f"; {len(registered)} in the register: {', '.join(registered) or '-'}" if REG.on else "")),
        ("reports", f"{len(reports)} ({sum(1 for m in reports if m.get('archived'))} archived) in {DATA}"),
        ("files", f"{FILES_DIR} at {FILES_ROUTE}" if FILES_DIR else "off"),
        ("brand", (', '.join(sorted(n for n in BRANDING['files'] if n not in DEFAULT_ICONS
                                    or BRANDING['files'][n] != DEFAULT_ICONS[n])) or 'default icons')
         + (" + styles" if BRANDING['css'] else "")
         + (f", agent layer v{brands.current()}" if AGENT_BRANDING and brands.current() else "")),
        ("updates", f"checks {UPDATE_REPO}" + (", deploy hook set" if DEPLOY_HOOK_URL else "") if UPDATE_CHECK else "off"),
        ("python", f"{platform.python_version()}, started {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC"),
    ])
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    if sys.argv[1:2] == ["import"]:
        import importer
        importer.main(sys.argv[2:], store)
    else:
        main()
