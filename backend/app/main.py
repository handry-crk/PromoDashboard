"""CRK Promo Calculator — FastAPI backend."""
from __future__ import annotations

import copy
import csv
import hashlib
import hmac
import io
import json
import logging
import re
import os
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import engine as E
from . import seed as S
from . import timing as T

log = logging.getLogger("crk-promo")
logging.basicConfig(level=logging.INFO)

# ---------------------------------------------------------------------------
# database
# ---------------------------------------------------------------------------
USE_MOCK = os.getenv("USE_MOCK_DB", "true").lower() == "true" or not os.getenv("MONGO_URL")
if USE_MOCK:
    import mongomock
    _client = mongomock.MongoClient()
    DB_KIND = "mock"
else:
    from pymongo import MongoClient
    _client = MongoClient(os.environ["MONGO_URL"], serverSelectionTimeoutMS=8000)
    DB_KIND = "mongo"
db = _client[os.getenv("DB_NAME", "crk_promo")]

SECRET_KEY = os.getenv("SECRET_KEY", "change-me")
DEFAULT_ADMIN_PIN = os.getenv("DEFAULT_ADMIN_PIN", "1234")
METRICS_API_KEY = os.getenv("METRICS_API_KEY", "change-me-metrics")
for k, v, d in (("SECRET_KEY", SECRET_KEY, "change-me"), ("DEFAULT_ADMIN_PIN", DEFAULT_ADMIN_PIN, "1234"),
                ("METRICS_API_KEY", METRICS_API_KEY, "change-me-metrics")):
    if v == d:
        log.warning("%s masih memakai nilai bawaan — ganti di environment variables Railway.", k)

SESSION_DAYS = int(os.getenv("SESSION_DAYS", "30"))

AREA_NAMES = {"bandung": "Bandung Raya", "jakarta": "Jabodetabek"}
ROLES = {
    "head": "Marketing Manager",
    "team_leader": "Marketing Team Leader",
    "revenue_growth": "Revenue Growth Specialist",
    "planner": "Promo Planner / Marketing",
    "finance": "Finance / Cost Control",
    "data_tech": "Data & Tech Manager",
    "channel_pic": "Channel PIC (Delivery / Marketplace)",
    "viewer": "Viewer",
}

# Hak akses: role baru memakai hak role dasar
PERM_ALIAS = {"team_leader": "planner", "revenue_growth": "finance", "data_tech": "data"}
# Hak "data" (Data & Tech Manager): melihat semua angka termasuk HPP, mengelola Data belajar dan momen kalender, membuka Riwayat,
# mengunduh backup dan export. Tidak membuat/menyetujui promo, tidak mengubah HPP, biaya platform, anggota, atau Settings.
# Slot pendaftaran mandiri (role → kuota). Role lain hanya bisa diberikan Marketing Manager.
SIGNUP_SLOTS = {"team_leader": 1, "revenue_growth": 1, "data_tech": 1}
EMAIL_DOMAIN = os.getenv("EMAIL_DOMAIN", "citarasakuliner.com").lower().lstrip("@")


def perm_of(role: str) -> str:
    return PERM_ALIAS.get(role, role)


def slot_status():
    out = []
    for role, quota in SIGNUP_SLOTS.items():
        used = db.members.count_documents({"role": role, "status": {"$in": ["pending", "approved", "invited"]}, "active": {"$ne": False}})
        out.append({"role": role, "label": ROLES[role], "quota": quota, "used": used, "open": used < quota})
    return out


app = FastAPI(title="CRK Promo Calculator")
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("CORS_ORIGINS", "*").split(","), allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def today():
    return datetime.now().date()


def clean(doc):
    if doc is None:
        return None
    if isinstance(doc, list):
        return [clean(d) for d in doc]
    d = dict(doc)
    d.pop("_id", None)
    return d


def err(code, msg):
    raise HTTPException(code, msg)


# ---------------------------------------------------------------------------
# settings & auth
# ---------------------------------------------------------------------------

def hash_pin(pin: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac("sha256", (pin + SECRET_KEY).encode(), salt.encode(), 120_000).hex()
    return f"{salt}${h}"


def check_pin(pin: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return secrets.compare_digest(hash_pin(pin, salt), stored)


def get_settings() -> dict:
    s = db.settings.find_one({"_id": "main"})
    if not s:
        s = {"_id": "main", **copy.deepcopy(E.DEFAULT_SETTINGS), "shareToken": secrets.token_urlsafe(24),
             "adminPinHash": hash_pin(DEFAULT_ADMIN_PIN), "adminEmail": "", "appName": "CRK Promo Calculator",
             "baselines": copy.deepcopy(S.BASELINES)}
        db.settings.insert_one(s)
    return s


def public_settings(s):
    s = clean(s)
    s.pop("adminPinHash", None)
    s["focusProducts"] = focus_map(s)
    return s


LOCK_MAX, LOCK_WINDOW = 5, 900          # 5 salah dalam 15 menit → kunci 15 menit (per akun)
IP_MAX = 20                              # 20 salah dalam 15 menit dari satu IP → kunci IP


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")) or "?"


def recent_fails(key: str) -> int:
    since = time.time() - LOCK_WINDOW
    return db.login_fails.count_documents({"key": key, "t": {"$gte": since}})


def guard_lock(key: str, limit: int = LOCK_MAX):
    if recent_fails(key) >= limit:
        err(429, "Terlalu banyak percobaan salah. Coba lagi dalam 15 menit atau minta Marketing Manager reset PIN.")


def fail(*keys: str):
    for k in keys:
        db.login_fails.insert_one({"key": k, "t": time.time()})


def clear_fails(key: str):
    db.login_fails.delete_many({"key": key})


def make_session(member: dict, request: Request | None = None, how: str = "login") -> str:
    tok = secrets.token_urlsafe(32)
    db.sessions.insert_one({"token": tok, "memberId": member["id"], "at": now_iso()})
    activity(member, how, request)
    if secrets.randbelow(20) == 0:
        prune_activity()
    return tok


def current_user(authorization: Optional[str] = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        err(401, "Silakan login dulu.")
    tok = authorization[7:]
    s = db.sessions.find_one({"token": tok})
    if not s:
        err(401, "Sesi berakhir. Silakan login lagi.")
    try:
        if (datetime.now(timezone.utc) - datetime.fromisoformat(s["at"])).days >= SESSION_DAYS:
            db.sessions.delete_one({"token": tok})
            err(401, "Sesi berakhir. Silakan login lagi.")
    except (KeyError, ValueError):
        pass
    m = db.members.find_one({"id": s["memberId"]})
    if not m or not m.get("active", True) or m.get("status", "approved") != "approved":
        err(401, "Akun tidak aktif atau belum disetujui Marketing Manager.")
    m = clean(m)
    m.pop("pinHash", None)
    m["perm"] = perm_of(m["role"])
    return m


def require(*roles):
    def dep(user=Depends(current_user)):
        if user.get("isAdmin") or user["perm"] in roles:
            return user
        err(403, "Akses ditolak untuk role Anda.")
    return dep


def is_viewer(user: dict) -> bool:
    return not user.get("isAdmin") and user.get("perm") == "viewer"


def no_viewer(user=Depends(current_user)):
    if is_viewer(user):
        err(403, "Viewer tidak punya akses ke perhitungan margin.")
    return user


SUMMARY_PUBLIC = ("listPrice", "customerPays", "discountTotal", "discountPct", "health", "margin", "menarik", "quadrant", "gate",
                  "targetUnits", "targetTakeRate")


def redact_summary(sm: dict) -> dict:
    out = {}
    for a, x in (sm or {}).items():
        y = {k: x.get(k) for k in SUMMARY_PUBLIC if k in x}
        y["takeaway"] = f"Sehat: {x['health']['label']} · Margin: {x['margin']['label']} · Menarik: {x['menarik']['label']}."
        out[a] = y
    return out


def redact_results(res: dict) -> dict:
    out = {}
    for a, o in (res or {}).items():
        u = o["unit"]
        out[a] = {"area": a, "platformLabel": o.get("platformLabel"), "channelType": o.get("channelType"), "mechanism": o.get("mechanism"),
                  "unit": None, "redacted": True,
                  "price": {"listPrice": u["listPrice"], "customerPays": u["customerPays"], "discountTotal": u["discountTotal"],
                            "discountPct": u["discountPct"]},
                  "health": {"score": o["health"]["score"], "label": o["health"]["label"], "components": [], "hardFails": []},
                  "margin": {"score": o["margin"]["score"], "label": o["margin"]["label"]},
                  "menarik": {"score": o["menarik"]["score"], "label": o["menarik"]["label"], "components": []},
                  "quadrant": o["quadrant"], "gate": {"status": o["gate"]["status"], "conditions": []},
                  "takeaway": f"Sehat: {o['health']['label']} · Margin: {o['margin']['label']} · Menarik: {o['menarik']['label']}.",
                  "durationAdvice": o.get("durationAdvice")}
    return out


PROMO_ACT = {"create": "Membuat promo", "recalc": "Mengubah / menghitung ulang promo", "submit": "Mengajukan promo ke Finance / Cost Control",
             "review_ok": "Menyetujui pricing promo", "return": "Mengembalikan promo ke draft", "approve": "Menyetujui promo",
             "reject": "Menolak promo", "actual_input": "Mengisi hasil aktual promo", "edit": "Mengubah promo", "delete": "Menghapus promo",
             "run_direct": "Menjalankan promo langsung dari rekomendasi"}


def audit(user, category: str, action: str, target: str = "", detail: str = "", file=None):
    """Riwayat perubahan: siapa, apa, kapan. Tidak pernah menggagalkan aksi utamanya."""
    try:
        u = user or {}
        db.audit.insert_one({"id": secrets.token_hex(6), "at": now_iso(), "byId": u.get("id"), "byName": u.get("name") or "Sistem",
                             "role": ROLES.get(u.get("role"), "") if u else "", "category": category, "action": action,
                             "target": (target or "")[:120], "detail": (detail or "")[:600], "file": file})
    except Exception as e:  # pragma: no cover
        log.warning("Gagal mencatat riwayat: %s", e)


def fmt_num(v):
    try:
        return f"{int(round(float(v))):,}".replace(",", ".")
    except (TypeError, ValueError):
        return str(v)


def log_promo(pid, user, action, note=""):
    db.promo_logs.insert_one({"promoId": pid, "at": now_iso(), "byId": user["id"], "byName": user["name"],
                              "action": action, "note": note})
    p = db.promos.find_one({"id": pid}) or {}
    audit(user, "promo", PROMO_ACT.get(action, action), f"{p.get('kode', pid)} {p.get('nama', '')}".strip(), note)


# ---------------------------------------------------------------------------
# data helpers
# ---------------------------------------------------------------------------

def products_map():
    return {p["id"]: clean(p) for p in db.products.find({})}


def profiles_map():
    return {p["id"]: clean(p) for p in db.profiles.find({})}


def baseline_for(settings, pid, area):
    return ((settings.get("baselines") or {}).get(pid) or {}).get(area) or {}


def perf_of(achievement, rating, uplift):
    if achievement is not None:
        return float(achievement)
    if rating:
        return T.PERF_RATING.get(int(rating))
    if uplift is not None:
        return max(0.4, min(1.4, 1 + (float(uplift) - 10) / 50))  # +10% uplift dianggap sesuai target
    return None


def learning_records():
    """Real promo results: promos closed in the dashboard + results entered by hand."""
    profs = profiles_map()
    st = get_settings()
    out = []

    def add(src, rid, d, ach, rating, uplift, take, note):
        try:
            ds, de = date.fromisoformat(d["periodStart"]), date.fromisoformat(d["periodEnd"])
        except Exception:
            return
        if de < ds:
            return
        prof = profs.get(d.get("platformProfileId"), {})
        feat = T.window_features(ds, de, moments_between(ds, de, st))
        out.append({"id": rid, "source": src, "nama": d.get("nama"), "platformProfileId": d.get("platformProfileId"),
                    "platformId": d.get("platformProfileId"), "platformLabel": prof.get("label", "?"),
                    "channelType": prof.get("channelType"), "mechanism": d.get("mechanism"), "objective": d.get("objective"),
                    "objective2": d.get("objective2"),
                    "areas": d.get("areas") or [], "periodStart": ds.isoformat(), "periodEnd": de.isoformat(),
                    "takeRate": take, "upliftPct": uplift, "achievement": ach, "rating": rating, "perf": perf_of(ach, rating, uplift),
                    "note": note, "by": d.get("by") or d.get("createdBy"), "byId": d.get("byId"),
                    "discountPct": d.get("discountPct"), "editedBy": d.get("editedBy"), "editedAt": d.get("editedAt"), **feat})

    for p in db.promos.find({"status": "done"}):
        a = p.get("actual") or {}
        add("promo", p["id"], p, a.get("achievement"), None, None, a.get("takeRate"), a.get("learningHeadline") or a.get("learning"))
    for r in db.learnings.find({}):
        add("manual", r["id"], r, r.get("achievement"), r.get("rating"), r.get("upliftPct"), r.get("takeRate"), r.get("note"))
    out.sort(key=lambda x: x["periodStart"], reverse=True)
    return out


def history_list():
    return [{"mechanism": r["mechanism"], "platformId": r["platformId"], "takeRate": r["takeRate"], "achievement": r["perf"]}
            for r in learning_records() if r["takeRate"] is not None or r["perf"] is not None]


def effective_status(p):
    st = p.get("status")
    try:
        start = date.fromisoformat(p.get("periodStart"))
        end = date.fromisoformat(p.get("periodEnd"))
    except Exception:
        return st, False
    if st == "approved" and today() >= start:
        st = "running"
    waiting = st == "running" and today() > end
    return st, waiting


def area_inputs(promo, areas, settings, prof_id):
    """Split outlets and fixed costs across areas so a multi-area promo is not double counted."""
    if len(areas) <= 1:
        return {a: promo for a in areas}
    ap = promo.get("areaParams") or {}
    base = {a: baseline_for(settings, prof_id, a) for a in areas}
    outlets = {}
    if all((ap.get(a) or {}).get("outlets") for a in areas):
        outlets = {a: float(ap[a]["outlets"]) for a in areas}
    elif promo.get("outlets"):
        tot = float(promo["outlets"])
        if all(base[a].get("outlets") for a in areas):
            bsum = sum(float(base[a]["outlets"]) for a in areas)
            outlets = {a: tot * float(base[a]["outlets"]) / bsum for a in areas}
        else:
            outlets = {a: tot / len(areas) for a in areas}
    else:
        outlets = {a: float((ap.get(a) or {}).get("outlets") or base[a].get("outlets") or 1) for a in areas}
    total = sum(outlets.values()) or 1
    out = {}
    for a in areas:
        share = outlets[a] / total
        p = dict(promo)
        p["areaParams"] = {**ap, a: {**(ap.get(a) or {}), "outlets": round(outlets[a], 2)}}
        p["fixedCosts"] = [{**f, "amount": E.r(float(f.get("amount") or 0) * share)} for f in promo.get("fixedCosts") or []]
        p["_areaShare"] = share
        out[a] = p
    return out


def compute(promo, areas=None):
    s = get_settings()
    P = products_map()
    prof = profiles_map().get(promo.get("platformProfileId"))
    if not prof:
        err(400, "Pilih platform/channel promo dulu.")
    prof = {**prof, "_asOf": promo.get("periodStart") or today().isoformat()}   # tarif platform mengikuti tanggal mulai promo
    areas = areas or promo.get("areas") or ["bandung"]
    if prof.get("channelType") == "event":
        areas = areas[:1]  # satu event = satu lokasi; mencegah event dihitung dua kali
    ps, pe = promo.get("periodStart"), promo.get("periodEnd")
    if ps and pe:
        try:
            if date.fromisoformat(pe) < date.fromisoformat(ps):
                err(400, "Tanggal selesai harus sama atau setelah tanggal mulai.")
        except ValueError:
            err(400, "Format tanggal promo tidak valid.")
    hist = history_list()
    per = area_inputs(promo, areas, s, prof["id"])
    out = {}
    for a in areas:
        try:
            out[a] = E.run(per[a], P, prof, a, s, baseline_for(s, prof["id"], a), hist)
            out[a]["areaShare"] = per[a].get("_areaShare", 1)
            out[a]["durationAdvice"] = advice_for(per[a], out[a], prof.get("channelType"))
        except E.CalcError as e:
            err(400, str(e))
    return out


def summary_of(results):
    sm = {}
    for a, o in (results or {}).items():
        u = o["unit"]
        sm[a] = {"listPrice": u["listPrice"], "customerPays": u["customerPays"], "discountTotal": u["discountTotal"],
                 "discountPct": u["discountPct"], "cm": u["cm"], "cmPct": u["cmPct"], "hpp": u["hpp"],
                 "platformFees": u["platformFees"], "effectiveTakeRate": u["effectiveTakeRate"],
                 "health": {"score": o["health"]["score"], "label": o["health"]["label"]},
                 "margin": {"score": o["margin"]["score"], "label": o["margin"]["label"]},
                 "menarik": {"score": o["menarik"]["score"], "label": o["menarik"]["label"]},
                 "quadrant": o["quadrant"], "gate": o["gate"]["status"], "takeaway": o["takeaway"],
                 "targetContribution": o["scenarios"]["target"]["contribution"],
                 "targetUnits": o["scenarios"]["target"]["totalUnits"],
                 "targetIncRevenue": o["scenarios"]["target"]["incRevenue"],
                 "targetIncCM": o["scenarios"]["target"]["incCM"],
                 "targetTakeRate": o["scenarios"]["target"]["takeRate"]}
    return sm


PROMO_FIELDS = ["nama", "objective", "objective2", "mechanism", "platformProfileId", "areas", "periodStart", "periodEnd", "outlets",
                "outletsLabel", "openRate", "trxPerOutletDay", "items", "params", "areaParams", "funding",
                "programsJoined", "overrides", "maxPerTrx", "quotaPerOutletDay", "capacityPerOutletDay",
                "variableCostPerUnit", "fixedCosts", "segmentMix", "scenarioInputs", "strategic", "trackingReady",
                "description"]


def pick(d, keys):
    return {k: d.get(k) for k in keys if k in d}


def next_code(start: str | None):
    try:
        d = date.fromisoformat(start)
    except Exception:
        d = today()
    pre = f"PR-{d:%y%m}-"
    n = db.promos.count_documents({"kode": {"$regex": f"^{pre}"}}) + 1
    while db.promos.find_one({"kode": f"{pre}{n:02d}"}):
        n += 1
    return f"{pre}{n:02d}"


def enrich_product(p, s):
    return {**p, **E.product_flags(p, s)}


def migrate_event_profiles():
    """Add event templates to databases seeded before they existed. Never touches existing profiles."""
    try:
        if db.products.count_documents({}) == 0:
            return
        for prof in S.PROFILES:
            if prof["channelType"] == "event" and not db.profiles.find_one({"id": prof["id"]}):
                db.profiles.insert_one(copy.deepcopy(prof))
                log.info("Profil event ditambahkan: %s", prof["label"])
        db.profiles.update_one({"id": "event", "channelType": "offline"}, {"$set": {"label": "Event / Booth (lama)", "channelType": "event",
                               "eventDefaults": next(p for p in S.PROFILES if p["id"] == "event_bazaar")["eventDefaults"], "eventFixedTemplate": [], "verified": False}})
    except Exception as e:  # pragma: no cover
        log.warning("Migrasi profil event gagal: %s", e)


migrate_event_profiles()


KIOS_ONLY_WORDS = ("mentai", "takoyaki", "kare")


def migrate_kios_only_products():
    """Arahan Marketing Manager 17 Nov 2026: minuman dan Japanese series (takoyaki, kare, mentai) tidak dijual di gerobak.
    Jalan sekali saja; setelah itu channel produk diatur manual di Produk & HPP."""
    key = "kios_only_2026_11_17"
    try:
        s_ = db.settings.find_one({"_id": "main"})
        if not s_ or key in (s_.get("migrations") or []) or db.products.count_documents({}) == 0:
            return
        changed = []
        for p in db.products.find({}):
            nama = (p.get("nama") or "").lower()
            if (p.get("kategori") == "minuman" or any(w in nama for w in KIOS_ONLY_WORDS)) and "gerobak" in (p.get("channels") or []):
                db.products.update_one({"id": p["id"]}, {"$set": {"channels": [c for c in p["channels"] if c != "gerobak"]}})
                changed.append(p)
        db.settings.update_one({"_id": "main"}, {"$addToSet": {"migrations": key}})
        if changed:
            ids = {p["id"] for p in changed}
            hit = [f"{x.get('kode', '')} {x.get('nama', '')}".strip() for x in db.promos.find({"platformProfileId": "offline_gerobak"})
                   if x.get("status") not in ("done", "rejected") and ids & {i.get("productId") for i in x.get("items") or []}]
            audit(None, "produk", "Mengubah channel produk", f"{len(changed)} produk tidak lagi dijual di gerobak",
                  ", ".join(p["nama"] for p in changed) + (f". Promo gerobak yang perlu direvisi: {'; '.join(hit)}" if hit else ""))
            log.info("Produk khusus kios: %s", ", ".join(p["nama"] for p in changed))
    except Exception as e:  # pragma: no cover
        log.warning("Migrasi produk khusus kios gagal: %s", e)


# ---------------------------------------------------------------------------
# routes: health & auth
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health():
    try:
        db.command("ping") if not USE_MOCK else None
        ok = True
    except Exception:
        ok = False
    return {"ok": ok, "db": DB_KIND, "version": (os.getenv("RAILWAY_GIT_COMMIT_SHA") or "")[:7]}


ENABLE_ADMIN_PIN = os.getenv("ENABLE_ADMIN_PIN", "false").lower() == "true"
INVITE_DAYS = int(os.getenv("INVITE_DAYS", "7"))


@app.get("/api/public/members")
def public_members():
    # Sengaja tidak mengirim daftar nama anggota.
    return {"hasAny": db.members.count_documents({"hidden": {"$ne": True}}) > 0, "emailDomain": EMAIL_DOMAIN,
            "adminPin": ENABLE_ADMIN_PIN, "roles": ROLES}


def find_invite(token: str):
    if not token:
        return None
    inv = db.invites.find_one({"token": token})
    if not inv or inv.get("usedAt") or inv.get("revoked"):
        return None
    if datetime.fromisoformat(inv["expiresAt"]) < datetime.now(timezone.utc):
        return None
    return inv


@app.get("/api/public/invite/{token}")
def public_invite(token: str):
    inv = find_invite(token)
    if not inv:
        err(404, "Link undangan tidak valid, sudah dipakai, atau kedaluwarsa. Minta link baru ke Marketing Manager.")
    return {"role": inv["role"], "label": ROLES.get(inv["role"], inv["role"]), "expiresAt": inv["expiresAt"],
            "emailDomain": EMAIL_DOMAIN}


@app.post("/api/auth/register")
def register(body: dict, request: Request):
    ip = f"ipreg:{client_ip(request)}"
    guard_lock(ip, IP_MAX)
    fail(ip)  # setiap percobaan daftar dihitung untuk membatasi spam
    name = (body.get("name") or "").strip()
    pin = str(body.get("pin") or "")
    role = body.get("role") or ""
    email = (body.get("email") or "").strip().lower()
    if not name:
        err(400, "Isi nama lengkap.")
    if not email.endswith("@" + EMAIL_DOMAIN) or email.count("@") != 1 or len(email) <= len(EMAIL_DOMAIN) + 1:
        err(400, f"Gunakan email kantor @{EMAIL_DOMAIN}.")
    if not (pin.isdigit() and 4 <= len(pin) <= 6):
        err(400, "PIN harus 4–6 angka.")
    first = db.members.count_documents({"hidden": {"$ne": True}}) == 0
    inv = None
    if not first:
        inv = find_invite(body.get("invite") or "")
        if not inv:
            err(403, "Pendaftaran hanya lewat link undangan dari Marketing Manager.")
        if inv.get("email") and inv["email"] != email:
            err(400, f"Undangan ini untuk {inv['email']}.")
        role = inv["role"]
    if db.members.find_one({"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}, "status": {"$ne": "rejected"}}):
        err(400, "Nama sudah terdaftar. Gunakan nama lengkap yang berbeda.")
    if db.members.find_one({"email": email, "status": {"$ne": "rejected"}}):
        err(400, "Email ini sudah terdaftar.")
    if not first and role in SIGNUP_SLOTS:
        slot = next((x for x in slot_status() if x["role"] == role), None)
        if not slot:
            err(400, "Pilih slot yang tersedia: " + ", ".join(ROLES[k] for k in SIGNUP_SLOTS) + ".")
        if not slot["open"]:
            err(400, f"Slot {slot['label']} sudah terisi. Hubungi Marketing Manager.")
    if not first and role not in ROLES:
        err(400, "Role undangan tidak dikenal.")
    m = {"id": secrets.token_hex(6), "name": name, "role": "head" if first else role, "email": email,
         "phone": body.get("phone", ""), "pinHash": hash_pin(pin), "active": True, "isAdmin": first,
         "status": "approved" if first else "pending", "platforms": [], "createdAt": now_iso()}
    db.members.insert_one(m)
    if inv:
        db.invites.update_one({"token": inv["token"]}, {"$set": {"usedAt": now_iso(), "usedBy": m["id"], "usedByName": name}})
        audit(m, "anggota", "Mendaftar lewat undangan", name, f"{ROLES.get(role, role)} · {email}")
    get_settings()
    if not first:
        return {"pending": True, "message": f"Pendaftaran {ROLES[role]} terkirim. Anda bisa login setelah disetujui Marketing Manager."}
    return {"token": make_session(m, request), "user": {k: v for k, v in clean(m).items() if k != "pinHash"}}


@app.post("/api/auth/login")
def login(body: dict, request: Request):
    ident = (body.get("identifier") or "").strip()
    ip = f"ip:{client_ip(request)}"
    guard_lock(ip, IP_MAX)
    m = None
    if ident:
        if "@" in ident:
            m = db.members.find_one({"email": ident.lower(), "status": {"$ne": "rejected"}})
        else:
            m = db.members.find_one({"name": {"$regex": f"^{re.escape(ident)}$", "$options": "i"}, "status": {"$ne": "rejected"},
                                     "hidden": {"$ne": True}})
    key = f"m:{m['id']}" if m else f"u:{ident.lower()}"
    guard_lock(key)
    if m and m.get("status") == "invited":
        err(403, "Akun belum diaktifkan. Buka link aktivasi dari Marketing Manager untuk membuat PIN.")
    if not m or not m.get("active", True) or not check_pin(str(body.get("pin") or ""), m.get("pinHash", "")):
        fail(key, ip)
        activity(m if m else None, "login_gagal", request, detail="PIN salah" if m else "Nama/email tidak dikenal", name=ident[:60])
        err(401, "Nama/email atau PIN salah.")
    clear_fails(key)
    if m.get("status", "approved") == "pending":
        err(403, "Akun Anda masih menunggu approval Marketing Manager.")
    if m.get("status") == "invited":
        err(403, "Akun belum diaktifkan. Buka link aktivasi dari Marketing Manager untuk membuat PIN.")
    if m.get("status") == "rejected":
        err(403, "Pendaftaran Anda ditolak. Hubungi Marketing Manager.")
    return {"token": make_session(m, request), "user": {k: v for k, v in clean(m).items() if k != "pinHash"}}


@app.post("/api/auth/admin-login")
def admin_login(body: dict, request: Request):
    if not ENABLE_ADMIN_PIN:
        err(404, "Login PIN Admin dinonaktifkan.")
    ip = f"ip:{client_ip(request)}"
    guard_lock(ip, IP_MAX)
    guard_lock("admin")
    s = get_settings()
    if not check_pin(str(body.get("pin") or ""), s["adminPinHash"]):
        fail("admin", ip)
        err(401, "PIN Admin salah.")
    m = db.members.find_one({"id": "admin"})
    if not m:
        m = {"id": "admin", "name": "Admin", "role": "head", "isAdmin": True, "active": True, "pinHash": "x$x",
             "createdAt": now_iso(), "hidden": True}
        db.members.insert_one(m)
    return {"token": make_session(m, request), "user": {k: v for k, v in clean(m).items() if k != "pinHash"}}


@app.post("/api/auth/logout")
def logout(request: Request, authorization: Optional[str] = Header(None)):
    if authorization:
        se = db.sessions.find_one({"token": authorization[7:]})
        if se:
            activity(db.members.find_one({"id": se["memberId"]}), "logout", request)
        db.sessions.delete_one({"token": authorization[7:]})
    return {"ok": True}


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------

def promo_view(p):
    p = clean(p)
    st, waiting = effective_status(p)
    p["effectiveStatus"] = st
    p["waitingActual"] = waiting
    p.pop("results", None)
    return p


def hide_pricing(v: dict):
    """Viewer tidak melihat angka HPP/CM dalam catatan approval pricing."""
    if v.get("pricingApproval"):
        v["pricingApproval"] = {k: x for k, x in v["pricingApproval"].items() if k != "pricing"}
    return v


@app.get("/api/state")
def state(user=Depends(current_user)):
    s = get_settings()
    promos = [promo_view(p) for p in db.promos.find({}).sort("createdAt", -1)]
    viewer = is_viewer(user)
    if viewer:
        for p in promos:
            hide_pricing(p)
            p["summary"] = redact_summary(p.get("summary"))
            if p.get("actual"):
                p["actual"] = {k: v for k, v in p["actual"].items() if k not in ("contribution", "platformFees", "merchantDiscount")}
    members = []
    if user.get("isAdmin"):
        members = [{**{k: v for k, v in clean(m).items() if k != "pinHash"}, "status": m.get("status", "approved")}
                   for m in db.members.find({"hidden": {"$ne": True}, "status": {"$ne": "rejected"}})]
    ps_ = public_settings(s)
    if not (user.get("isAdmin") or user.get("perm") == "head"):
        ps_.pop("shareToken", None)
    return {"user": user, "roles": ROLES, "slots": slot_status(), "emailDomain": EMAIL_DOMAIN, "settings": ps_,
            "products": [({k: v for k, v in enrich_product(p, s).items() if k not in ("hpp", "hppBreakdown", "gmPct")} if viewer
                          else enrich_product(p, s)) for p in products_map().values()],
            "profiles": list(profiles_map().values()), "promos": promos, "members": members,
            "mechanisms": E.MECHANISMS, "objectives": E.OBJECTIVES, "empty": db.products.count_documents({}) == 0,
            "updates": updates_for(user)}


# ---------------------------------------------------------------------------
# calculations
# ---------------------------------------------------------------------------

@app.post("/api/calc")
def api_calc(body: dict, user=Depends(no_viewer)):
    promo = body.get("promo") or body
    return {"results": compute(promo, body.get("areas"))}


@app.post("/api/calc/compare-platforms")
def api_compare(body: dict, user=Depends(no_viewer)):
    promo = body.get("promo") or {}
    area = body.get("area") or (promo.get("areas") or ["bandung"])[0]
    s = get_settings()
    P = products_map()
    rows = []
    for prof in profiles_map().values():
        if not all(E.sells_on(P.get(i.get("productId"), {}), prof) for i in promo.get("items") or [] if i.get("productId") in P):
            continue
        pr = {**promo, "platformProfileId": prof["id"]}
        if prof["channelType"] == "offline":
            pr["programsJoined"] = []
            if pr.get("mechanism") in E.ONLINE_ONLY_MECHS:
                continue
        else:
            pr["programsJoined"] = [x for x in (promo.get("programsJoined") or [])
                                    if x in [g["programKey"] for g in prof.get("programs") or []]]
        try:
            o = E.run(pr, P, prof, area, s, baseline_for(s, prof["id"], area), light=True)
        except E.CalcError:
            continue
        u = o["unit"]
        rows.append({"platformId": prof["id"], "label": prof["label"], "channelType": prof["channelType"],
                     "verified": prof.get("verified"), "customerPays": u["customerPays"], "discountTotal": u["discountTotal"],
                     "platformFees": u["platformFees"] + u["adsCost"], "effectiveTakeRate": u["effectiveTakeRate"],
                     "cm": u["cm"], "cmPct": u["cmPct"], "health": o["health"]["label"], "margin": o["margin"]["label"],
                     "menarik": o["menarik"]["label"], "menarikScore": o["menarik"]["score"], "gate": o["gate"]["status"]})
    if rows:
        best_m = max(rows, key=lambda x: x["cm"])["platformId"]
        best_a = max(rows, key=lambda x: x["menarikScore"])["platformId"]
        for r_ in rows:
            r_["bestMargin"] = r_["platformId"] == best_m
            r_["bestAttract"] = r_["platformId"] == best_a
    return {"area": area, "rows": rows}


@app.post("/api/calc/settlement")
def api_settlement(body: dict, user=Depends(no_viewer)):
    prof = profiles_map().get(body.get("profileId"))
    if not prof:
        err(400, "Pilih profil platform.")
    if body.get("profileOverride"):
        prof = {**prof, **body["profileOverride"]}
    P = products_map()
    area = body.get("area", "bandung")
    items = body.get("items") or []
    lst = 0
    hpp = 0
    units = 0
    for it in items:
        p = P.get(it.get("productId"))
        if not p:
            continue
        q = int(it.get("qty") or 1)
        lp = E.list_price(p, prof, area) or 0
        lst += lp * q
        hpp += p["hpp"] * q
        units += q
    if not units:
        err(400, "Tambahkan item ke keranjang simulasi.")
    disc = E.r(lst * float(body.get("discountPct") or 0) / 100)
    s = E.settle(prof, lst, disc, float(body.get("merchantPct", 100)), is_promo=disc > 0,
                 programs=body.get("programs") or [], units_per_order=1)
    return {"listPrice": lst, "discount": disc, "hpp": hpp, **s, "cm": s["merchantNet"] - hpp,
            "effectiveTakeRate": E.pct(s["platformFees"] + s["adsCost"], s["merchantGross"])}


PRICE_STATUS = {"rugi": "Rugi", "tipis": "Tipis", "cukup": "Cukup", "sehat": "Sehat"}


def pricing_profiles(ids=None):
    profs = [p for p in profiles_map().values() if p.get("channelType") != "event" and not p.get("label", "").endswith("(lama)")]
    return [p for p in profs if not ids or p["id"] in ids]


def _target_for(body: dict, prof: dict):
    t = body.get("targets") or {}
    v = t.get(prof["id"], t.get(prof.get("channelType")))
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


@app.post("/api/pricing/check")
def pricing_check(body: dict, user=Depends(no_viewer)):
    """Harga jual normal yang sehat untuk satu produk (dari daftar, atau HPP yang diketik) di semua channel."""
    s = get_settings()
    area = body.get("area") if body.get("area") in AREA_NAMES else "bandung"
    prod = products_map().get(body.get("productId")) if body.get("productId") else None
    try:
        hpp = int(float(body.get("hpp"))) if body.get("hpp") not in (None, "") else (prod or {}).get("hpp")
        trial = int(float(body["tryPrice"])) if body.get("tryPrice") not in (None, "") else None
    except (TypeError, ValueError):
        err(400, "Angka tidak valid.")
    if not hpp or hpp <= 0:
        err(400, "Isi HPP produk dulu.")
    if hpp > 5_000_000 or (trial is not None and not 0 < trial <= 50_000_000):
        err(400, "Angka di luar batas wajar.")
    rows = []
    for prof in pricing_profiles(body.get("platformIds")):
        prof = {**prof, "_asOf": today().isoformat()}
        sold = bool(prod and E.sells_on(prod, prof))
        cur = E.list_price(prod, prof, area) if sold else None
        row = E.price_advice(prof, hpp, s, current=cur, target_pct=_target_for(body, prof))
        row["sold"] = sold if prod else None
        row["verified"] = bool(prof.get("verified"))
        if trial:
            t = E.price_point(prof, hpp, trial)
            cmp_ = t["cmPct"] * 100
            row["trial"] = {**t, "status": "rugi" if t["cm"] < 0 else "tipis" if cmp_ < row["floorPct"] else "cukup" if cmp_ < row["targetPct"] else "sehat"}
        rows.append(row)
    return {"hpp": hpp, "area": area, "product": ({"id": prod["id"], "nama": prod["nama"]} if prod else None),
            "nama": (prod or {}).get("nama") or (body.get("nama") or "Produk baru"), "rows": rows, "statusLabels": PRICE_STATUS,
            "targetExtra": E.PRICE_TARGET_EXTRA}


@app.post("/api/pricing/overview")
def pricing_overview(body: dict, user=Depends(no_viewer)):
    """Semua produk di satu channel: harga sekarang sehat atau tidak, dan berapa harga minimumnya."""
    s = get_settings()
    prof = profiles_map().get(body.get("platformProfileId"))
    if not prof or prof.get("channelType") == "event":
        err(400, "Pilih channel (selain event).")
    area = body.get("area") if body.get("area") in AREA_NAMES else "bandung"
    prof = {**prof, "_asOf": today().isoformat()}
    tgt = _target_for(body, prof)
    rows = []
    for p in products_map().values():
        if not E.sells_on(p, prof) or not p.get("hpp"):
            continue
        cur = E.list_price(p, prof, area)
        if not cur:
            continue
        a = E.price_advice(prof, p["hpp"], s, current=cur, target_pct=tgt)
        rows.append({"id": p["id"], "nama": p["nama"], "kategori": p.get("kategori"), "hpp": p["hpp"], "price": cur,
                     "cm": a["current"]["cm"], "cmPct": a["current"]["cmPct"], "status": a["status"], "breakeven": a["breakeven"],
                     "minHealthy": a["minHealthy"], "target": a["target"], "promoRoomPct": a.get("promoRoomPct"),
                     "gapToMin": a.get("gapToMin"), "gapToTarget": a.get("gapToTarget")})
    order = {"rugi": 0, "tipis": 1, "cukup": 2, "sehat": 3}
    rows.sort(key=lambda r: (order[r["status"]], r["cmPct"]))
    counts = {k: sum(1 for r in rows if r["status"] == k) for k in order}
    first = E.price_advice(prof, 1000, s, target_pct=tgt)
    return {"platformProfileId": prof["id"], "platformLabel": prof["label"], "channelType": prof.get("channelType"), "area": area,
            "floorPct": first["floorPct"], "targetPct": first["targetPct"], "verified": bool(prof.get("verified")),
            "unitsPerOrder": float(prof.get("avgUnitsPerOrder") or 1), "rows": rows, "counts": counts, "statusLabels": PRICE_STATUS}


@app.post("/api/recommend")
def api_recommend(body: dict, user=Depends(no_viewer)):
    s = get_settings()
    prof = profiles_map().get(body.get("platformProfileId"))
    if not prof:
        err(400, "Pilih platform/channel.")
    area = body.get("area", "bandung")
    if prof.get("channelType") == "event":
        body = {**body, "fixedCosts": body.get("fixedCosts") or copy.deepcopy(prof.get("eventFixedTemplate") or []),
                "trackingReady": True}
    return {"results": recommend_core(body, prof, s, area)}


def focus_map(s: dict) -> dict:
    """Produk prioritas promo: {productId: 1 (prioritas) | 2 (prioritas utama)}.
    Bawaan (arahan Marketing Manager 17 Nov 2026): minuman dan varian Kuah Keju = prioritas; Da Hong Pao = prioritas utama."""
    saved = s.get("focusProducts")
    if isinstance(saved, dict):
        return {k: int(v) for k, v in saved.items() if v in (1, 2)}
    out = {}
    for p in products_map().values():
        if p.get("kategori") in ("minuman", "kuah_keju"):
            out[p["id"]] = 2 if "da hong pao" in p.get("nama", "").lower() else 1
    return out


def recommend_core(body: dict, prof: dict, s: dict, area: str, top: int = 5) -> list:
    s = {**s, "focusProducts": focus_map(s)}
    prof = {**prof, "_asOf": body.get("asOf") or (today() + timedelta(days=7)).isoformat()}
    res = E.recommend(body, products_map(), prof, s, baseline_for(s, prof["id"], area), history_list(), top=top)
    for x in res:
        x["promo"]["platformProfileId"] = prof["id"]
        x["promo"]["areas"] = [area]
        u = x["result"]["unit"]
        adv = T.duration_advice(x["promo"]["mechanism"], body.get("objective"), prof.get("channelType"), u["discountPct"] * 100,
                                x["result"]["health"]["label"], (x["promo"].get("params") or {}).get("n"),
                                (prof.get("eventDefaults") or {}).get("days") if prof.get("channelType") == "event" else None,
                                hist=duration_history(x["promo"]["mechanism"]))
        x["result"]["durationAdvice"] = adv
        if not x["promo"].get("periodStart"):
            start = today() + timedelta(days=7)
            x["promo"]["periodStart"] = start.isoformat()
            x["promo"]["periodEnd"] = (start + timedelta(days=adv["rec"] - 1)).isoformat()
    return res


# ---------------------------------------------------------------------------
# promos
# ---------------------------------------------------------------------------

@app.get("/api/promos/{pid}")
def get_promo(pid: str, user=Depends(current_user)):
    p = db.promos.find_one({"id": pid})
    if not p:
        err(404, "Promo tidak ditemukan.")
    v = promo_view(p)
    v["results"] = clean(p).get("results")
    v["targets"] = aggregate_targets(p.get("summary") or {})
    if is_viewer(user):
        hide_pricing(v)
        v["results"] = redact_results(v["results"])
        v["summary"] = redact_summary(v.get("summary"))
        v["targets"] = {k: v["targets"].get(k) for k in ("targetUnits", "targetTakeRate")}
        if v.get("actual"):
            v["actual"] = {k: x for k, x in v["actual"].items() if k not in ("contribution", "platformFees", "merchantDiscount")}
            if v["actual"].get("achievementDetail"):
                v["actual"]["achievementDetail"] = {k: x for k, x in v["actual"]["achievementDetail"].items() if k != "contribution"}
    v["timeline"] = clean(list(db.promo_logs.find({"promoId": pid}).sort("at", 1)))
    v["comments"] = clean(list(db.comments.find({"promoId": pid}).sort("at", 1)))
    pv = (get_settings().get("priceVersion") or 1)
    v["stale"] = (p.get("priceVersion") or 1) != pv or any(
        (profiles_map().get(p.get("platformProfileId")) or {}).get("version", 1) != p.get("profileVersion", 1) for _ in [0])
    return v


def save_results(doc):
    doc["objective2"] = E.objective2_of(doc)
    res = compute(doc)
    doc["results"] = res
    doc["summary"] = summary_of(res)
    doc["priceVersion"] = get_settings().get("priceVersion") or 1
    doc["profileVersion"] = (profiles_map().get(doc.get("platformProfileId")) or {}).get("version", 1)
    return doc


@app.post("/api/promos")
def create_promo(body: dict, user=Depends(require("planner", "channel_pic", "head"))):
    doc = pick(body, PROMO_FIELDS)
    if not doc.get("nama"):
        err(400, "Isi nama promo.")
    doc.update({"id": secrets.token_hex(6), "kode": next_code(doc.get("periodStart")), "status": "draft",
                "createdBy": user["name"], "createdById": user["id"], "createdAt": now_iso(), "updatedAt": now_iso()})
    save_results(doc)
    db.promos.insert_one(doc)
    log_promo(doc["id"], user, "create")
    return get_promo(doc["id"], user)


@app.post("/api/promos/run-now")
def run_now(body: dict, user=Depends(require("planner", "channel_pic", "head"))):
    """Dari kartu rekomendasi langsung jadi promo berjalan.
    Marketing Manager: langsung Approved (Running bila mulai hari ini). Role lain: dibuat lalu diajukan ke Finance."""
    doc = pick(body.get("promo") or {}, PROMO_FIELDS)
    if not doc.get("nama"):
        err(400, "Isi nama promo.")
    try:
        start = date.fromisoformat(str(body.get("startDate") or today().isoformat()))
    except ValueError:
        err(400, "Tanggal mulai tidak valid.")
    if start < today():
        err(400, "Tanggal mulai tidak boleh sebelum hari ini.")
    try:
        days = int(body.get("days") or 0)
    except (TypeError, ValueError):
        days = 0
    if not days:
        try:
            days = (date.fromisoformat(doc["periodEnd"]) - date.fromisoformat(doc["periodStart"])).days + 1
        except Exception:
            days = 7
    if not 1 <= days <= 120:
        err(400, "Durasi promo 1–120 hari.")
    end = start + timedelta(days=days - 1)
    doc.update({"periodStart": start.isoformat(), "periodEnd": end.isoformat()})
    direct = bool(user.get("isAdmin") or user.get("perm") == "head")
    try:
        save_results(doc)
    except E.CalcError as e:
        err(400, str(e))
    gates = [o["gate"]["status"] for o in (doc.get("results") or {}).values()]
    prods = {i.get("productId") for i in doc.get("items") or [] if i.get("productId")}
    areas = set(doc.get("areas") or ["bandung"])
    warnings = []
    for r in promo_rows():
        if r["effectiveStatus"] not in ("approved", "running") or r["platformProfileId"] != doc.get("platformProfileId"):
            continue
        if r["periodEnd"] < start.isoformat() or r["periodStart"] > end.isoformat():
            continue
        if areas & set(r["areas"]) and prods & set(r["products"]):
            warnings.append(f"Bentrok dengan {r['nama']} ({r['periodStart']} s.d. {r['periodEnd']}): produk yang sama di platform dan area yang sama.")
    if "GO WITH CONDITION" in gates:
        warnings.append("Gate GO WITH CONDITION: jalankan sambil memantau syaratnya di halaman promo.")
    running = start <= today()
    info = {"periodStart": start.isoformat(), "periodEnd": end.isoformat(), "days": days, "direct": direct, "warnings": warnings,
            "gate": "HOLD" if "HOLD" in gates else ("GO WITH CONDITION" if "GO WITH CONDITION" in gates else "GO"),
            "resultStatus": ("running" if running else "approved") if direct else "review_finance"}
    if "HOLD" in gates:
        if body.get("dryRun"):
            return {**info, "blocked": "Promo berstatus HOLD pada periode ini. Buka di kalkulator untuk memperbaikinya."}
        err(400, "Promo berstatus HOLD. Buka di kalkulator untuk memperbaikinya.")
    if body.get("dryRun"):
        return info
    doc.update({"id": secrets.token_hex(6), "kode": next_code(doc["periodStart"]), "status": "approved" if direct else "review_finance",
                "createdBy": user["name"], "createdById": user["id"], "createdAt": now_iso(), "updatedAt": now_iso(),
                "source": "rekomendasi"})
    if direct:
        doc.update({"approvedBy": user["name"], "approvedAt": now_iso()})
    db.promos.insert_one(doc)
    log_promo(doc["id"], user, "create", "Dari rekomendasi")
    if direct:
        log_promo(doc["id"], user, "run_direct", f"{doc['periodStart']} s.d. {doc['periodEnd']} ({days} hari), tanpa review Finance")
    else:
        log_promo(doc["id"], user, "submit", "Diajukan langsung dari rekomendasi")
    return {**info, "promo": get_promo(doc["id"], user)}


@app.put("/api/promos/{pid}")
def update_promo(pid: str, body: dict, user=Depends(require("planner", "channel_pic", "head"))):
    p = db.promos.find_one({"id": pid})
    if not p:
        err(404, "Promo tidak ditemukan.")
    if p["status"] in ("done",):
        err(400, "Promo yang sudah selesai tidak bisa diubah.")
    upd = pick(body, PROMO_FIELDS)
    doc = {**clean(p), **upd, "updatedAt": now_iso()}
    mech_changed = any(json.dumps(p.get(k), sort_keys=True, default=str) != json.dumps(doc.get(k), sort_keys=True, default=str)
                       for k in ("items", "params", "areaParams", "mechanism", "funding", "programsJoined", "platformProfileId"))
    if p["status"] == "rejected" and upd:
        doc["status"] = "draft"
        log_promo(pid, user, "edit", "Promo yang ditolak direvisi — kembali ke draft")
    elif mech_changed and p["status"] in ("approved", "review_head", "review_finance", "running"):
        doc["status"] = "draft"
        doc.pop("pricingApproval", None)
        log_promo(pid, user, "edit", "Mekanisme berubah setelah review — status kembali ke draft, pricing perlu disetujui ulang")
    save_results(doc)
    db.promos.replace_one({"id": pid}, doc)
    log_promo(pid, user, "recalc")
    return get_promo(pid, user)


@app.delete("/api/promos/{pid}")
def delete_promo(pid: str, user=Depends(require("head"))):
    p = db.promos.find_one({"id": pid}) or {}
    audit(user, "promo", "Menghapus promo", f"{p.get('kode', pid)} {p.get('nama', '')}".strip(),
          f"Status {p.get('status', '-')}; periode {p.get('periodStart', '-')} s.d. {p.get('periodEnd', '-')}; dibuat {p.get('createdBy', '-')}")
    db.promos.delete_one({"id": pid})
    return {"ok": True}


@app.post("/api/promos/{pid}/submit")
def submit_promo(pid: str, body: dict | None = None, user=Depends(require("planner", "channel_pic", "head"))):
    p = db.promos.find_one({"id": pid})
    if not p:
        err(404, "Promo tidak ditemukan.")
    if p["status"] != "draft":
        err(400, f"Promo berstatus {p['status']}; hanya draft yang bisa diajukan.")
    gates = [o["gate"]["status"] for o in (p.get("results") or {}).values()]
    prof = profiles_map().get(p.get("platformProfileId")) or {}
    units = [o.get("unit") or {} for o in (p.get("results") or {}).values()]
    if prof.get("channelType") != "event" and units and all(
            not (u.get("discountTotal") or 0) and not (u.get("perceivedSaving") or 0) and not (u.get("extraCost") or 0) for u in units):
        err(400, "Promo ini belum memberi keuntungan apa pun ke customer (hemat Rp0). Isi diskon, harga promo, atau item gratis dulu.")
    strat = (p.get("strategic") or {})
    if "HOLD" in gates and not (strat.get("isStrategic") and strat.get("reason")):
        err(400, "Promo berstatus HOLD. Perbaiki atau isi alasan strategis sebelum mengajukan.")
    db.promos.update_one({"id": pid}, {"$set": {"status": "review_finance", "updatedAt": now_iso()}})
    log_promo(pid, user, "submit", (body or {}).get("note", ""))
    return get_promo(pid, user)


@app.post("/api/promos/{pid}/review")
def review_promo(pid: str, body: dict, user=Depends(require("finance", "head"))):
    p = db.promos.find_one({"id": pid})
    if not p or p["status"] != "review_finance":
        err(400, "Promo tidak sedang menunggu review Finance / Cost Control.")
    if body.get("decision") == "approve":
        snap = {a: {k: (o.get("unit") or {}).get(k) for k in ("listPrice", "customerPays", "hpp", "platformFees", "cm", "cmPct")}
                for a, o in (p.get("results") or {}).items()}
        appr = {"byId": user["id"], "byName": user["name"], "byRole": ROLES.get(user.get("role"), ""), "at": now_iso(),
                "note": (body.get("note") or "")[:500], "pricing": snap}
        db.promos.update_one({"id": pid}, {"$set": {"status": "review_head", "pricingApproval": appr}})
        detail = "; ".join(f"{AREA_NAMES.get(a, a)}: {E.rp(x['listPrice'])} → {E.rp(x['customerPays'])}, CM {E.rp(x['cm'])}" for a, x in snap.items()
                           if x.get("listPrice") is not None)
        log_promo(pid, user, "review_ok", " · ".join(x for x in (detail, body.get("note", "")) if x))
    else:
        if not body.get("note"):
            err(400, "Tulis catatan alasan pengembalian.")
        db.promos.update_one({"id": pid}, {"$set": {"status": "draft"}, "$unset": {"pricingApproval": ""}})
        log_promo(pid, user, "return", body["note"])
    return get_promo(pid, user)


@app.post("/api/promos/{pid}/approve")
def approve_promo(pid: str, body: dict, user=Depends(require("head"))):
    p = db.promos.find_one({"id": pid})
    if not p or p["status"] != "review_head":
        err(400, "Promo belum lolos review Finance.")
    if body.get("decision") == "approve":
        db.promos.update_one({"id": pid}, {"$set": {"status": "approved"}})
        log_promo(pid, user, "approve", body.get("note", ""))
    else:
        if not body.get("note"):
            err(400, "Tulis alasan penolakan.")
        db.promos.update_one({"id": pid}, {"$set": {"status": "rejected", "rejectNote": body["note"]}})
        log_promo(pid, user, "reject", body["note"])
    return get_promo(pid, user)


def aggregate_targets(summary):
    vals = list(summary.values())
    if not vals:
        return {}
    tot = lambda k: sum(v.get(k) or 0 for v in vals)
    units = tot("targetUnits")
    return {"targetUnits": units, "targetIncRevenue": tot("targetIncRevenue"), "targetIncCM": tot("targetIncCM"),
            "targetContribution": tot("targetContribution"),
            "targetTakeRate": sum((v.get("targetTakeRate") or 0) * (v.get("targetUnits") or 0) for v in vals) / units if units else vals[0].get("targetTakeRate"),
            "cmPct": vals[0].get("cmPct")}


@app.post("/api/promos/{pid}/actual")
def actual_promo(pid: str, body: dict, user=Depends(require("planner", "channel_pic", "head", "finance"))):
    p = db.promos.find_one({"id": pid})
    if not p:
        err(404, "Promo tidak ditemukan.")
    st, _ = effective_status(p)
    if st not in ("running", "done", "approved"):
        err(400, "Hasil aktual hanya untuk promo yang sudah berjalan.")
    sm = aggregate_targets(p.get("summary") or {})
    a = {k: body.get(k) for k in ("units", "orders", "transactions", "revenue", "aov", "takeRate", "incRevenue",
                                  "merchantDiscount", "platformFees", "fixedCost", "repeat30d", "learningHeadline",
                                  "learning", "nextAction")}
    num = lambda k: float(a.get(k) or 0)
    ratio = (sm.get("targetIncCM") / sm.get("targetIncRevenue")) if sm.get("targetIncRevenue") else (sm.get("cmPct") or 0)
    a["contribution"] = E.r(num("incRevenue") * ratio - num("fixedCost"))
    achs = []
    for k_act, k_tgt in (("units", "targetUnits"), ("incRevenue", "targetIncRevenue"), ("takeRate", "targetTakeRate")):
        if a.get(k_act) not in (None, "") and sm.get(k_tgt):
            achs.append(num(k_act) / sm[k_tgt])
    a["achievementDetail"] = {"units": num("units") / sm["targetUnits"] if sm.get("targetUnits") else None,
                              "incRevenue": num("incRevenue") / sm["targetIncRevenue"] if sm.get("targetIncRevenue") else None,
                              "takeRate": num("takeRate") / sm["targetTakeRate"] if sm.get("targetTakeRate") else None,
                              "contribution": a["contribution"] / sm["targetContribution"] if sm.get("targetContribution") else None}
    a["achievement"] = round(sum(achs) / len(achs), 3) if achs else None
    a["takeRate"] = num("takeRate") if a.get("takeRate") not in (None, "") else None
    a["at"] = now_iso()
    upd = {"actual": a}
    if body.get("finish"):
        if not a.get("units"):
            err(400, "Isi minimal jumlah unit aktual sebelum menutup promo.")
        upd["status"] = "done"
    db.promos.update_one({"id": pid}, {"$set": upd})
    log_promo(pid, user, "actual_input", "Promo ditutup" if body.get("finish") else "")
    return get_promo(pid, user)


@app.post("/api/promos/{pid}/comments")
def comment_promo(pid: str, body: dict, user=Depends(current_user)):
    if not (body.get("text") or "").strip():
        err(400, "Tulis komentar dulu.")
    db.comments.insert_one({"promoId": pid, "byId": user["id"], "byName": user["name"], "at": now_iso(), "text": body["text"]})
    pc_ = db.promos.find_one({"id": pid}) or {}
    audit(user, "promo", "Menambah komentar", f"{pc_.get('kode', pid)} {pc_.get('nama', '')}".strip(), body["text"][:200])
    return get_promo(pid, user)


# ---------------------------------------------------------------------------
# products & platforms
# ---------------------------------------------------------------------------

def bump_price_version(user, note):
    s = get_settings()
    v = (s.get("priceVersion") or 1) + 1
    db.settings.update_one({"_id": "main"}, {"$set": {"priceVersion": v}})
    db.price_versions.insert_one({"version": v, "at": now_iso(), "by": user["name"], "note": note,
                                  "products": list(products_map().values())})
    return v


@app.get("/api/price-versions")
def price_versions(user=Depends(no_viewer)):
    return [{"version": x["version"], "at": x["at"], "by": x["by"], "note": x["note"]}
            for x in db.price_versions.find({}).sort("version", -1)]


@app.post("/api/products")
def add_product(body: dict, user=Depends(require("finance", "head"))):
    if not body.get("nama") or body.get("hpp") in (None, ""):
        err(400, "Isi nama produk dan HPP.")
    p = {"id": body.get("id") or secrets.token_hex(5), "sku": body.get("sku") or "", "nama": body["nama"],
         "kategori": body.get("kategori", "reguler"), "porsi": body.get("porsi", "-"), "hpp": int(body["hpp"]),
         "prices": body.get("prices") or {}, "platformPrices": body.get("platformPrices") or {},
         "channels": body.get("channels") or ["kios"], "active": True}
    db.products.insert_one(p)
    bump_price_version(user, f"Tambah produk {p['nama']}")
    audit(user, "produk", "Menambah produk", p["nama"], f"HPP {fmt_num(p['hpp'])}; harga " + ", ".join(f"{a} {fmt_num(v)}" for a, v in p["prices"].items()))
    return clean(p)


@app.put("/api/products/{pid}")
def edit_product(pid: str, body: dict, user=Depends(current_user)):
    p = db.products.find_one({"id": pid})
    if not p:
        err(404, "Produk tidak ditemukan.")
    if not (user.get("isAdmin") or user["perm"] in ("finance", "head")):
        if user["perm"] == "channel_pic" and set(body.keys()) <= {"platformPrices"}:
            pass
        else:
            err(403, "Hanya Finance yang bisa mengubah HPP dan harga.")
    upd = {k: body[k] for k in ("nama", "sku", "kategori", "porsi", "hpp", "prices", "platformPrices", "channels",
                                "active", "marketplaceCategory") if k in body}
    if "hpp" in upd:
        upd["hpp"] = int(upd["hpp"])
    db.products.update_one({"id": pid}, {"$set": upd})
    changes = ", ".join(f"{k}" for k in upd)
    diffs = []
    if "hpp" in upd and upd["hpp"] != p.get("hpp"):
        diffs.append(f"HPP {fmt_num(p.get('hpp'))} → {fmt_num(upd['hpp'])}")
    for a in ("bandung", "jakarta"):
        if "prices" in upd and (upd["prices"] or {}).get(a) != (p.get("prices") or {}).get(a):
            diffs.append(f"Harga {a.title()} {fmt_num((p.get('prices') or {}).get(a))} → {fmt_num((upd['prices'] or {}).get(a))}")
    for k, lab in (("nama", "Nama"), ("kategori", "Kategori"), ("active", "Aktif"), ("channels", "Channel"), ("platformPrices", "Harga platform")):
        if k in upd and upd[k] != p.get(k, True if k == "active" else None):
            diffs.append(f"{lab} diubah" if k in ("channels", "platformPrices") else f"{lab}: {p.get(k)} → {upd[k]}")
    if diffs:
        audit(user, "produk", "Mengubah produk", p["nama"], "; ".join(diffs))
    bump_price_version(user, f"Ubah {p['nama']}: {changes}")
    return clean(db.products.find_one({"id": pid}))


@app.post("/api/products/import")
async def import_products(request: Request, user=Depends(require("finance", "head"))):
    text = (await request.body()).decode("utf-8-sig")
    n = 0
    first = text.split("\n", 1)[0]
    delim = ";" if first.count(";") > first.count(",") else ","

    def money(v):
        v = re.sub(r"[^0-9,.\-]", "", str(v or ""))
        if not v:
            return None
        if re.fullmatch(r"-?\d{1,3}([.,]\d{3})+", v):      # 10.080 atau 10,080 = pemisah ribuan
            v = re.sub(r"[.,]", "", v)
        try:
            return int(float(v.replace(",", ".")))
        except ValueError:
            return None

    for raw in csv.DictReader(io.StringIO(text), delimiter=delim):
        row = {(k or "").strip().lower().replace(" ", "_"): (v or "").strip() for k, v in raw.items()}
        if not row.get("nama"):
            continue
        pid = row.get("id") or re.sub(r"[^a-z0-9]+", "-", row["nama"].lower()).strip("-")
        prices = {}
        for a, keys in (("bandung", ("harga_bandung", "bandung", "bdg", "harga_bdg")), ("jakarta", ("harga_jakarta", "jakarta", "jkt", "harga_jkt", "jabodetabek"))):
            val = next((money(row[k]) for k in keys if row.get(k)), None)
            if val:
                prices[a] = val
        row["hpp"] = money(row.get("hpp")) or 0
        doc = {"id": pid, "sku": row.get("sku", ""), "nama": row["nama"], "kategori": row.get("kategori", "reguler"),
               "porsi": row.get("porsi", "-"), "hpp": row["hpp"], "prices": prices,
               "channels": [c.strip() for c in (row.get("channels") or "kios").split("|") if c.strip()], "active": True}
        existing = db.products.find_one({"id": pid})
        if existing:
            if not prices:                      # file hanya berisi HPP: harga lama dipertahankan
                doc.pop("prices")
            for k in ("sku", "kategori", "porsi", "channels"):
                if not row.get(k):
                    doc.pop(k, None)
            db.products.update_one({"id": pid}, {"$set": doc})
        else:
            doc["platformPrices"] = {}
            db.products.insert_one(doc)
        n += 1
    bump_price_version(user, f"Import CSV {n} produk")
    audit(user, "file", "Mengimport file produk & HPP", f"{n} produk", "", request.headers.get("x-filename"))
    return {"imported": n}


def can_edit_profile(user, prof):
    if user.get("isAdmin") or user["perm"] in ("finance", "head"):
        return True
    return user["perm"] == "channel_pic" and prof["id"] in (user.get("platforms") or [])


@app.post("/api/platform-profiles")
def add_profile(body: dict, user=Depends(require("finance", "head"))):
    if not body.get("label"):
        err(400, "Isi nama profil.")
    p = {**body, "id": body.get("id") or secrets.token_hex(5), "version": 1, "verified": False}
    p.setdefault("feeComponents", [])
    p.setdefault("programs", [])
    db.profiles.insert_one(p)
    audit(user, "platform", "Menambah profil platform", p.get("label", ""))
    return clean(p)


@app.put("/api/platform-profiles/{pid}")
def edit_profile(pid: str, body: dict, user=Depends(current_user)):
    p = db.profiles.find_one({"id": pid})
    if not p:
        err(404, "Profil tidak ditemukan.")
    if not can_edit_profile(user, p):
        err(403, "Anda hanya bisa mengubah profil platform yang Anda pegang.")
    body.pop("id", None)
    body.pop("_id", None)
    old = clean(p)
    db.profile_versions.insert_one({"profileId": pid, "version": old.get("version", 1), "at": now_iso(),
                                    "by": user["name"], "snapshot": old})
    new = {**old, **body, "version": old.get("version", 1) + 1, "verified": False, "updatedAt": now_iso(),
           "updatedBy": user["name"]}
    db.profiles.replace_one({"id": pid}, new)
    diffs = []
    oc = {c.get("key"): c for c in old.get("feeComponents") or []}
    val = lambda x: (f"{x.get('rate') or 0:g}%" if str(x.get("type", "")).startswith("percent") else f"Rp{fmt_num(x.get('amount') or 0)}")
    for c in new.get("feeComponents") or []:
        o = oc.pop(c.get("key"), None)
        if o is None:
            diffs.append(f"+ {c.get('label')} {val(c)}")
        elif val(o) != val(c) or o.get("active", True) != c.get("active", True) or o.get("base") != c.get("base"):
            diffs.append(f"{c.get('label')} {val(o)} → {val(c)}" + ("" if o.get("active", True) == c.get("active", True) else " (aktif/nonaktif)"))
    diffs += [f"− {o.get('label')}" for o in oc.values()]
    for k, lab in (("ppnPct", "PPN atas biaya"), ("adminFeeDiscountPct", "Diskon biaya admin"), ("avgUnitsPerOrder", "Porsi per order"), ("label", "Nama")):
        if old.get(k) != new.get(k):
            diffs.append(f"{lab} {old.get(k)} → {new.get(k)}")
    for k, lab in (("pricing", "Harga/markup"), ("costs", "Biaya channel"), ("ads", "Ads"), ("programs", "Program"),
                   ("eventDefaults", "Asumsi event"), ("eventFixedTemplate", "Template biaya tetap")):
        if old.get(k) != new.get(k):
            diffs.append(f"{lab} diubah")
    audit(user, "platform", "Mengubah biaya platform", new.get("label", pid), "; ".join(diffs) or "Disimpan tanpa perubahan angka")
    return clean(new)


@app.post("/api/platform-profiles/{pid}/duplicate")
def dup_profile(pid: str, user=Depends(require("finance", "head"))):
    p = clean(db.profiles.find_one({"id": pid}))
    if not p:
        err(404, "Profil tidak ditemukan.")
    p.update({"id": f"{pid}-{secrets.token_hex(2)}", "label": p["label"] + " (salinan)", "version": 1, "verified": False})
    db.profiles.insert_one(p)
    audit(user, "platform", "Menduplikat profil platform", p["label"])
    return clean(p)


@app.post("/api/platform-profiles/{pid}/verify")
def verify_profile(pid: str, body: dict | None = None, user=Depends(current_user)):
    p = db.profiles.find_one({"id": pid})
    if not p:
        err(404, "Profil tidak ditemukan.")
    if not can_edit_profile(user, p):
        err(403, "Anda tidak bisa memvalidasi profil ini.")
    note = (body or {}).get("sourceNote") or f"Divalidasi {user['name']}"
    db.profiles.update_one({"id": pid}, {"$set": {"verified": True, "verifiedBy": user["name"], "verifiedAt": now_iso(),
                                                  "sourceNote": note}})
    audit(user, "platform", "Memvalidasi biaya platform", p.get("label", pid), note)
    return clean(db.profiles.find_one({"id": pid}))


@app.get("/api/platform-profiles/{pid}/versions")
def profile_versions(pid: str, user=Depends(current_user)):
    return [{"version": x["version"], "at": x["at"], "by": x["by"]} for x in db.profile_versions.find({"profileId": pid}).sort("version", -1)]


# ---------------------------------------------------------------------------
# settings & members
# ---------------------------------------------------------------------------

@app.put("/api/settings")
def put_settings(body: dict, user=Depends(require("head"))):
    allowed = {"safeDiscountGm", "lowMarginGm", "offlineMarginFloorPct", "onlineMarginFloorPct", "marketplaceMarginFloorPct",
               "psychPoints", "roundingStep", "weights", "fit", "baselines", "adminEmail", "appName", "focusProducts"}
    upd = {k: v for k, v in body.items() if k in allowed}
    if "focusProducts" in upd:
        fp = upd["focusProducts"] if isinstance(upd["focusProducts"], dict) else {}
        known = products_map()
        upd["focusProducts"] = {k: int(v) for k, v in fp.items() if k in known and v in (1, 2)}
    if body.get("adminPin"):
        upd["adminPinHash"] = hash_pin(str(body["adminPin"]))
    if body.get("regenerateShareToken"):
        upd["shareToken"] = secrets.token_urlsafe(24)
    before = get_settings()
    db.settings.update_one({"_id": "main"}, {"$set": upd})
    names = {"safeDiscountGm": "GM aman diskon", "lowMarginGm": "GM hindari gratis", "offlineMarginFloorPct": "Batas CM offline",
             "onlineMarginFloorPct": "Batas CM online food", "marketplaceMarginFloorPct": "Batas CM marketplace",
             "roundingStep": "Pembulatan harga", "weights": "Bobot rekomendasi", "focusProducts": "Produk prioritas", "adminEmail": "Email admin", "fit": "Matriks objective",
             "psychPoints": "Harga psikologis", "adminPinHash": "PIN Admin cadangan diganti", "shareToken": "Link Reporting dibuat ulang"}
    ch = []
    for k, v in upd.items():
        if before.get(k) == v:
            continue
        if k in ("adminPinHash", "shareToken"):
            ch.append(names[k])
        elif k in ("weights", "fit", "psychPoints", "baselines", "focusProducts"):
            ch.append(names.get(k, k) + " diubah")
        else:
            ch.append(f"{names.get(k, k)} {before.get(k)} → {v}")
    if ch:
        audit(user, "settings", "Mengubah settings", "", "; ".join(ch))
    return public_settings(get_settings())


@app.put("/api/baselines")
def put_baselines(body: dict, user=Depends(require("head", "finance"))):
    s = get_settings()
    b = s.get("baselines") or {}
    pid, area = body.get("platformId"), body.get("area")
    old_b = dict((b.get(pid) or {}).get(area) or {})
    b.setdefault(pid, {})[area] = body.get("baseline") or {}
    db.settings.update_one({"_id": "main"}, {"$set": {"baselines": b}})
    nb = b[pid][area]
    audit(user, "settings", "Mengubah baseline", f"{(profiles_map().get(pid) or {}).get('label', pid)} · {area}",
          "; ".join(f"{k} {old_b.get(k)} → {nb.get(k)}" for k in sorted(set(old_b) | set(nb)) if old_b.get(k) != nb.get(k)))
    return b


@app.put("/api/members/{mid}")
def put_member(mid: str, body: dict, user=Depends(require("head"))):
    upd = {k: body[k] for k in ("role", "active", "platforms", "email", "phone") if k in body}
    target = db.members.find_one({"id": mid})
    if not target:
        err(404, "Anggota tidak ditemukan.")
    if "role" in upd and upd["role"] not in ROLES:
        err(400, "Role tidak dikenal.")
    losing = (upd.get("active") is False) or ("role" in upd and upd["role"] != "head")
    if losing and (target.get("isAdmin") or target.get("role") == "head"):
        if mid == user["id"]:
            err(400, "Anda tidak bisa menonaktifkan atau menurunkan role akun sendiri.")
        others = db.members.count_documents({"id": {"$ne": mid}, "active": {"$ne": False}, "hidden": {"$ne": True},
                                             "status": {"$nin": ["pending", "rejected", "invited"]},
                                             "$or": [{"isAdmin": True}, {"role": "head"}]})
        if others == 0:
            err(400, "Harus ada minimal satu Marketing Manager aktif.")
    if "role" in upd and upd["role"] in SIGNUP_SLOTS and target.get("role") != upd["role"]:
        slot = next(x for x in slot_status() if x["role"] == upd["role"])
        if not slot["open"]:
            err(400, f"Slot {slot['label']} sudah terisi.")
    db.members.update_one({"id": mid}, {"$set": upd})
    ch = []
    if "role" in upd and upd["role"] != target.get("role"):
        ch.append(f"Role {ROLES.get(target.get('role'), target.get('role'))} → {ROLES.get(upd['role'])}")
    if "active" in upd and upd["active"] != target.get("active", True):
        ch.append("Diaktifkan" if upd["active"] else "Dinonaktifkan")
    if "platforms" in upd and upd["platforms"] != target.get("platforms"):
        ch.append("Platform yang dipegang diubah")
    if ch:
        audit(user, "anggota", "Mengubah anggota", target.get("name", ""), "; ".join(ch))
    return {"ok": True}


AUDIT_CATS = {"promo": "Promo", "produk": "Produk & HPP", "platform": "Biaya platform", "settings": "Settings", "anggota": "Anggota",
              "belajar": "Data belajar", "kalender": "Kalender", "file": "File & import"}


AUDIT_KINDS = {"tambah": "Tambah", "ubah": "Ubah", "hapus": "Hapus", "lain": "Lainnya"}
WIB = timezone(timedelta(hours=7))


def audit_kind(action: str) -> str:
    """Kelompokkan aksi menjadi tambah / ubah / hapus supaya riwayat bisa difilter."""
    a = (action or "").lower()
    if a.startswith(("menghapus", "membatalkan")):
        return "hapus"
    if a.startswith("membuat ulang"):
        return "ubah"
    if a.startswith(("menambah", "membuat", "mengimport", "menduplikat", "mendaftar")):
        return "tambah"
    if a.startswith(("mengubah", "mereset", "memvalidasi", "mengisi", "mengaktifkan", "menyetujui", "menolak", "mengajukan",
                     "mengembalikan", "meloloskan", "menjalankan")):
        return "ubah"
    return "lain"


@app.get("/api/audit")
def list_audit(category: str = "", by: str = "", q: str = "", kind: str = "", date_from: str = "", date_to: str = "",
               limit: int = 200, user=Depends(no_viewer)):
    flt = {}
    if category in AUDIT_CATS:
        flt["category"] = category
    if by:
        flt["byId"] = by
    rng = {}
    try:
        if date_from:
            rng["$gte"] = datetime.combine(date.fromisoformat(date_from), datetime.min.time(), WIB).astimezone(timezone.utc).isoformat()
        if date_to:
            rng["$lt"] = datetime.combine(date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time(), WIB).astimezone(timezone.utc).isoformat()
    except ValueError:
        err(400, "Format tanggal tidak valid.")
    if rng:
        flt["at"] = rng
    rows = clean(list(db.audit.find(flt).sort("at", -1).limit(5000)))
    for r in rows:
        r["kind"] = audit_kind(r.get("action"))
        try:
            t = datetime.fromisoformat(r["at"]).astimezone(WIB)
            r["tanggal"], r["jam"] = t.strftime("%Y-%m-%d"), t.strftime("%H:%M:%S")
        except Exception:
            r["tanggal"], r["jam"] = "", ""
    if kind in AUDIT_KINDS:
        rows = [r for r in rows if r["kind"] == kind]
    if q:
        ql = q.lower()
        rows = [r for r in rows if ql in f"{r.get('action','')} {r.get('target','')} {r.get('detail','')} {r.get('byName','')} {r.get('file') or ''}".lower()]
    summary = {}
    for r in rows:
        srow = summary.setdefault(r.get("byId") or r.get("byName"), {"id": r.get("byId"), "name": r.get("byName"), "role": r.get("role"),
                                                                    "tambah": 0, "ubah": 0, "hapus": 0, "lain": 0, "last": r["at"]})
        srow[r["kind"]] += 1
    total = len(rows)
    rows = rows[:max(1, min(int(limit), 1000))]
    people = sorted({(r.get("byId"), r.get("byName")) for r in clean(list(db.audit.find({}, {"byId": 1, "byName": 1}))) if r.get("byId")},
                    key=lambda x: x[1] or "")
    return {"rows": rows, "categories": AUDIT_CATS, "kinds": AUDIT_KINDS, "people": [{"id": a, "name": b} for a, b in people],
            "summary": sorted(summary.values(), key=lambda x: -(x["tambah"] + x["ubah"] + x["hapus"] + x["lain"])), "total": total}


SETUP_DAYS = int(os.getenv("SETUP_DAYS", "14"))


def new_setup_token():
    return secrets.token_urlsafe(24), (datetime.now(timezone.utc) + timedelta(days=SETUP_DAYS)).isoformat()


def create_invited_member(name: str, email: str, role: str, by: dict | None):
    """Anggota yang ditambahkan langsung oleh Marketing Manager: sudah disetujui, tinggal membuat PIN lewat link aktivasi."""
    name, email = (name or "").strip(), (email or "").strip().lower()
    if not name:
        raise ValueError("Isi nama anggota.")
    if not email.endswith("@" + EMAIL_DOMAIN) or email.count("@") != 1:
        raise ValueError(f"Gunakan email kantor @{EMAIL_DOMAIN}.")
    if role not in ROLES or role == "head":
        raise ValueError("Pilih role anggota.")
    if db.members.find_one({"email": email, "status": {"$ne": "rejected"}}):
        raise ValueError("Email ini sudah terdaftar.")
    if db.members.find_one({"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}, "status": {"$ne": "rejected"}}):
        raise ValueError("Nama sudah terdaftar.")
    if role in SIGNUP_SLOTS:
        slot = next(x for x in slot_status() if x["role"] == role)
        if not slot["open"]:
            raise ValueError(f"Slot {slot['label']} sudah terisi.")
    tok, exp = new_setup_token()
    m = {"id": secrets.token_hex(6), "name": name, "role": role, "email": email, "phone": "", "pinHash": "", "active": True,
         "isAdmin": False, "status": "invited", "platforms": [], "createdAt": now_iso(), "setupToken": tok, "setupExpiresAt": exp,
         "addedBy": (by or {}).get("name") or "Sistem"}
    db.members.insert_one(m)
    audit(by, "anggota", "Menambah anggota", name, f"{ROLES[role]} · {email} (menunggu aktivasi)")
    return m


@app.post("/api/members")
def add_member(body: dict, user=Depends(require("head"))):
    try:
        m = create_invited_member(body.get("name"), body.get("email"), body.get("role"), user)
    except ValueError as e:
        err(400, str(e))
    return {"id": m["id"], "setupToken": m["setupToken"]}


@app.post("/api/members/{mid}/setup-link")
def renew_setup(mid: str, user=Depends(require("head"))):
    m = db.members.find_one({"id": mid})
    if not m or m.get("status") != "invited":
        err(400, "Anggota ini sudah aktif atau tidak ditemukan.")
    tok, exp = new_setup_token()
    db.members.update_one({"id": mid}, {"$set": {"setupToken": tok, "setupExpiresAt": exp}})
    audit(user, "anggota", "Membuat ulang link aktivasi", m.get("name", ""))
    return {"setupToken": tok}


def find_setup(token: str):
    if not token:
        return None
    m = db.members.find_one({"setupToken": token, "status": "invited", "active": {"$ne": False}})
    if not m or datetime.fromisoformat(m["setupExpiresAt"]) < datetime.now(timezone.utc):
        return None
    return m


@app.get("/api/public/setup/{token}")
def public_setup(token: str):
    m = find_setup(token)
    if not m:
        err(404, "Link aktivasi tidak valid atau kedaluwarsa. Minta link baru ke Marketing Manager.")
    return {"name": m["name"], "label": ROLES.get(m["role"], m["role"]), "email": m["email"]}


@app.post("/api/auth/setup")
def auth_setup(body: dict, request: Request):
    ip = f"ipreg:{client_ip(request)}"
    guard_lock(ip, IP_MAX)
    m = find_setup(body.get("token") or "")
    if not m:
        fail(ip)
        err(404, "Link aktivasi tidak valid atau kedaluwarsa. Minta link baru ke Marketing Manager.")
    pin = str(body.get("pin") or "")
    if not (pin.isdigit() and 4 <= len(pin) <= 6):
        err(400, "PIN harus 4–6 angka.")
    db.members.update_one({"id": m["id"]}, {"$set": {"pinHash": hash_pin(pin), "status": "approved", "activatedAt": now_iso(),
                                                    "phone": (body.get("phone") or "")[:20]},
                                           "$unset": {"setupToken": "", "setupExpiresAt": ""}})
    m = db.members.find_one({"id": m["id"]})
    audit(m, "anggota", "Mengaktifkan akun", m["name"], ROLES.get(m["role"], ""))
    return {"token": make_session(m, request, "aktivasi"), "user": {k: v for k, v in clean(m).items() if k not in ("pinHash",)}}


PRESET_MEMBERS = [
    ("Galuh Yusnindar", "galuh.yusnindar@citarasakuliner.com", "revenue_growth"),
    ("Kintan Asokawati", "kintan.asokawati@citarasakuliner.com", "team_leader"),
]


def seed_preset_members():
    """Tambahkan anggota yang diminta Marketing Manager (14 Nov 2026). Hanya jalan bila sudah ada Admin dan email belum terdaftar."""
    try:
        if db.members.count_documents({"isAdmin": True, "hidden": {"$ne": True}}) == 0:
            return
        for name, email, role in PRESET_MEMBERS:
            if db.members.find_one({"email": email}):
                continue
            try:
                create_invited_member(name, email, role, None)
                log.info("Anggota ditambahkan: %s (%s)", name, role)
            except ValueError as e:
                log.warning("Anggota %s tidak ditambahkan: %s", email, e)
    except Exception as e:  # pragma: no cover
        log.warning("Seed anggota gagal: %s", e)


def migrate_marketplace_fees():
    """Tarif marketplace dari Marketing Manager (17 Nov 2026) diterapkan sekali ke profil Shopee dan TikTok/Tokopedia yang belum divalidasi.
    Profil yang sudah divalidasi tidak disentuh. Setelah itu tarif diatur di Platform & Biaya."""
    key = "marketplace_fees_2026_11_17"
    try:
        s_ = db.settings.find_one({"_id": "main"})
        if not s_ or key in (s_.get("migrations") or []) or db.profiles.count_documents({}) == 0:
            return
        done = []
        for src in S.PROFILES:
            if src["id"] not in ("shopee", "tokopedia_tiktok"):
                continue
            cur = db.profiles.find_one({"id": src["id"]})
            if not cur or cur.get("verified"):
                continue
            db.profiles.update_one({"id": src["id"]}, {"$set": {
                "label": src["label"], "feeComponents": copy.deepcopy(src["feeComponents"]), "programs": copy.deepcopy(src["programs"]),
                "sourceNote": src["sourceNote"], "effectiveDate": src["effectiveDate"], "version": int(cur.get("version") or 1) + 1,
                "updatedAt": now_iso()}})
            done.append(src["label"])
        db.settings.update_one({"_id": "main"}, {"$addToSet": {"migrations": key}})
        if done:
            audit(None, "platform", "Mengubah biaya platform", ", ".join(done),
                  "Shopee: admin 6,75%, Gratis Ongkir XTRA 6% (9,5% mulai 1 Des 2026), proses Rp1.250/order. "
                  "TikTok Shop by Tokopedia: komisi 7,75%, komisi dinamis 6,5%, proses Rp1.250/order, logistik Rp990/order. "
                  "Sumber: Marketing Manager 17 Nov 2026; belum divalidasi ke Seller Center.")
    except Exception as e:  # pragma: no cover
        log.warning("Migrasi tarif marketplace gagal: %s", e)


# HPP Oktober 2026 dari Finance ("HPP - Menu PT CRK - HPP Oktober.csv"), diterapkan atas arahan Marketing Manager 8 Des 2026.
# Cimol reguler: HPP penuh (direct material + biaya outlet 1.731 + biaya offline 1.497) + bumbu isi 8 (1.800) untuk porsi kecil
# atau bumbu isi 16 (4.314) untuk porsi besar. Frozen: direct material saja, karena biaya online dihitung dari profil marketplace.
# "Keju" di file = "Mozza" di dashboard. Harga jual tidak diubah.
HPP_OKT_BASE = {"bojot": 4927, "mozza": 6392, "ayam": 6643, "beef": 6843}
HPP_OKT_BUMBU = {"k": 1800, "b": 4314}
HPP_OKT = {f"{k}-{sz}": base + add for k, base in HPP_OKT_BASE.items() for sz, add in HPP_OKT_BUMBU.items()}
HPP_OKT.update({"fz-mozza-asin": 9111, "fz-mozza-bawang": 9012, "fz-mozza-balado": 9117, "fz-mozza-bbq": 9106, "fz-mozza-jagung": 8715,
                "fz-ayam-asin": 9324, "fz-ayam-bawang": 9225, "fz-ayam-balado": 9111, "fz-ayam-bbq": 9060, "fz-ayam-jagung": 9119})


def migrate_hpp_oktober():
    """Jalan sekali. Setelah itu HPP diatur di Produk & HPP (edit atau import CSV)."""
    key = "hpp_oktober_2026_12_08"
    try:
        s_ = db.settings.find_one({"_id": "main"})
        if not s_ or key in (s_.get("migrations") or []) or db.products.count_documents({}) == 0:
            return
        changed = []
        for pid, hpp in HPP_OKT.items():
            p = db.products.find_one({"id": pid})
            if p and int(p.get("hpp") or 0) != hpp:
                db.products.update_one({"id": pid}, {"$set": {"hpp": hpp}})
                changed.append(f"{p['nama']} {fmt_num(p.get('hpp'))} → {fmt_num(hpp)}")
        db.settings.update_one({"_id": "main"}, {"$addToSet": {"migrations": key}})
        if changed:
            bump_price_version({"name": "Sistem"}, "HPP Oktober 2026 (file Finance, 8 Des 2026)")
            for i in range(0, len(changed), 6):          # dipecah supaya tiap catatan Riwayat terbaca utuh
                audit(None, "produk", "Mengubah HPP produk", f"HPP Oktober 2026 ({i + 1}–{min(i + 6, len(changed))} dari {len(changed)})",
                      "; ".join(changed[i:i + 6]), "HPP - Menu PT CRK - HPP Oktober.csv")
            log.info("HPP Oktober diterapkan ke %s produk", len(changed))
    except Exception as e:  # pragma: no cover
        log.warning("Migrasi HPP Oktober gagal: %s", e)


# HPP November 2026 proporsional (Google Sheet "HPP - Menu PT CRK", tab "HPP November Propotional", 12 Des 2026).
# Kolom HPP = direct material + biaya outlet & offline proporsional + bumbu + logistik 3%; Frozen = direct material + biaya online proporsional.
HPP_NOV = {"bojot-k": 5007, "bojot-b": 7275, "mozza-k": 7653, "mozza-b": 14139, "ayam-k": 6179, "ayam-b": 12815,
           "beef-k": 6289, "beef-b": 13102, "kuah-mozza": 8153,
           "mix-mozza-bojot": 13396, "mix-ayam-bojot": 11921, "mix-beef-bojot": 12032, "mix-mozza-ayam": 14567, "mix-mozza-beef": 14678,
           "fz-mozza-asin": 9956, "fz-mozza-bawang": 9811, "fz-mozza-balado": 10097, "fz-mozza-bbq": 9829, "fz-mozza-jagung": 10042,
           "fz-ayam-asin": 9747, "fz-ayam-bawang": 9586, "fz-ayam-balado": 9763, "fz-ayam-bbq": 9869, "fz-ayam-jagung": 9896}


def migrate_hpp_november():
    """Jalan sekali. Setelah itu HPP diatur di Produk & HPP (edit atau import CSV)."""
    key = "hpp_november_prop_2026_12_12"
    try:
        s_ = db.settings.find_one({"_id": "main"})
        if not s_ or key in (s_.get("migrations") or []) or db.products.count_documents({}) == 0:
            return
        changed = []
        for pid, hpp in HPP_NOV.items():
            p = db.products.find_one({"id": pid})
            if p and int(p.get("hpp") or 0) != hpp:
                db.products.update_one({"id": pid}, {"$set": {"hpp": hpp}})
                changed.append(f"{p['nama']} {fmt_num(p.get('hpp'))} → {fmt_num(hpp)}")
        db.settings.update_one({"_id": "main"}, {"$addToSet": {"migrations": key}})
        if changed:
            bump_price_version({"name": "Sistem"}, "HPP November 2026 proporsional (Google Sheet Finance, 12 Des 2026)")
            for i in range(0, len(changed), 6):
                audit(None, "produk", "Mengubah HPP produk", f"HPP November proporsional ({i + 1}–{min(i + 6, len(changed))} dari {len(changed)})",
                      "; ".join(changed[i:i + 6]), "HPP - Menu PT CRK › HPP November Propotional")
            log.info("HPP November diterapkan ke %s produk", len(changed))
    except Exception as e:  # pragma: no cover
        log.warning("Migrasi HPP November gagal: %s", e)


def migrate_rain_assumption():
    """Sekali: asumsi dampak hujan dari analisa sales 5–11 Des 2026 (keputusan Marketing Manager 12 Des 2026)."""
    key = "rain_assumption_2026_12_12"
    try:
        s_ = db.settings.find_one({"_id": "main"})
        if not s_ or key in (s_.get("migrations") or []):
            return
        cur = {**RAIN_DEFAULT, **(s_.get("rain") or {})}
        old = (s_.get("rain") or {})
        before = (old.get("rainDayPct", 50), old.get("dropPct", 30))
        if s_.get("rain"):
            db.settings.update_one({"_id": "main"}, {"$set": {"rain.rainDayPct": 75, "rain.dropPct": 40}})
        db.settings.update_one({"_id": "main"}, {"$addToSet": {"migrations": key}})
        audit(None, "settings", "Mengubah asumsi musim hujan", "Dari analisa sales vs hujan 5–11 Des 2026",
              f"Peluang hari hujan {before[0]} → 75; Penurunan saat hujan {before[1]} → 40")
    except Exception as e:  # pragma: no cover
        log.warning("Migrasi asumsi hujan gagal: %s", e)


seed_preset_members()
migrate_kios_only_products()
migrate_marketplace_fees()
migrate_hpp_oktober()
migrate_hpp_november()
migrate_rain_assumption()


@app.post("/api/invites")
def create_invite(body: dict, user=Depends(require("head"))):
    role = body.get("role")
    if role not in ROLES or role == "head":
        err(400, "Pilih role yang akan diundang.")
    if role in SIGNUP_SLOTS:
        slot = next(x for x in slot_status() if x["role"] == role)
        pending_inv = db.invites.count_documents({"role": role, "usedAt": None, "revoked": {"$ne": True},
                                                  "expiresAt": {"$gt": now_iso()}})
        if not slot["open"]:
            err(400, f"Slot {slot['label']} sudah terisi.")
        if pending_inv >= slot["quota"] - slot["used"]:
            err(400, f"Masih ada undangan {slot['label']} yang aktif. Batalkan dulu bila ingin membuat yang baru.")
    email = (body.get("email") or "").strip().lower()
    if email and not email.endswith("@" + EMAIL_DOMAIN):
        err(400, f"Email undangan harus @{EMAIL_DOMAIN}.")
    from datetime import timedelta
    inv = {"token": secrets.token_urlsafe(24), "role": role, "email": email or None, "createdBy": user["name"], "createdAt": now_iso(),
           "expiresAt": (datetime.now(timezone.utc) + timedelta(days=INVITE_DAYS)).isoformat(), "usedAt": None}
    db.invites.insert_one(inv)
    audit(user, "anggota", "Membuat link undangan", ROLES.get(role, role), email or "")
    return clean(inv)


@app.get("/api/invites")
def list_invites(user=Depends(require("head"))):
    out = []
    for i in db.invites.find({}).sort("createdAt", -1).limit(30):
        i = clean(i)
        i["state"] = "dipakai" if i.get("usedAt") else "dibatalkan" if i.get("revoked") else \
            "kedaluwarsa" if i["expiresAt"] < now_iso() else "aktif"
        out.append(i)
    return out


@app.delete("/api/invites/{token}")
def revoke_invite(token: str, user=Depends(require("head"))):
    inv = db.invites.find_one({"token": token}) or {}
    db.invites.update_one({"token": token}, {"$set": {"revoked": True}})
    audit(user, "anggota", "Membatalkan link undangan", ROLES.get(inv.get("role"), ""), inv.get("email") or "")
    return {"ok": True}


@app.post("/api/members/{mid}/approve")
def approve_member(mid: str, body: dict, user=Depends(require("head"))):
    m = db.members.find_one({"id": mid})
    if not m or m.get("status") != "pending":
        err(400, "Tidak ada pendaftaran yang menunggu untuk anggota ini.")
    if body.get("decision") == "approve":
        db.members.update_one({"id": mid}, {"$set": {"status": "approved", "approvedBy": user["name"], "approvedAt": now_iso()}})
    else:
        db.members.update_one({"id": mid}, {"$set": {"status": "rejected", "active": False, "rejectedBy": user["name"],
                                                     "rejectedAt": now_iso()}})
    audit(user, "anggota", "Menyetujui anggota" if body.get("decision") == "approve" else "Menolak pendaftaran", m.get("name", ""),
          f"{ROLES.get(m.get('role'), '')} · {m.get('email', '')}")
    return {"ok": True}


@app.post("/api/members/{mid}/reset-pin")
def reset_pin(mid: str, body: dict, user=Depends(require("head"))):
    pin = str(body.get("pin") or "")
    if not (pin.isdigit() and 4 <= len(pin) <= 6):
        err(400, "PIN baru harus 4–6 angka.")
    db.members.update_one({"id": mid}, {"$set": {"pinHash": hash_pin(pin)}})
    clear_fails(f"m:{mid}")
    audit(user, "anggota", "Mereset PIN anggota", (db.members.find_one({"id": mid}) or {}).get("name", ""))
    return {"ok": True}


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------
# Hari besar 2026–2027. Tanggal Islam & Imlek adalah *perkiraan, cek SKB pemerintah.
HOLIDAYS = [
    ("2026-12-12", None, "Harbolnas 12.12", "belanja"), ("2026-12-24", "2026-12-26", "Natal", "libur"),
    ("2026-12-31", "2027-01-01", "Tahun Baru", "libur"), ("2027-02-06", None, "Imlek*", "libur"),
    ("2027-02-08", "2027-03-09", "Ramadan*", "musim"), ("2027-02-14", None, "Valentine", "momen"),
    ("2027-03-10", "2027-03-11", "Idul Fitri*", "libur"), ("2027-03-09", None, "Nyepi*", "libur"),
    ("2027-03-26", None, "Jumat Agung*", "libur"), ("2027-05-01", None, "Hari Buruh", "libur"),
    ("2027-05-06", None, "Kenaikan Isa Almasih*", "libur"), ("2027-05-17", None, "Idul Adha*", "libur"),
    ("2027-05-20", None, "Waisak*", "libur"), ("2027-06-01", None, "Hari Lahir Pancasila", "libur"),
    ("2027-06-07", None, "Tahun Baru Islam*", "libur"), ("2027-08-17", None, "HUT RI", "libur"),
    ("2027-08-16", None, "Maulid Nabi*", "libur"), ("2027-12-12", None, "Harbolnas 12.12", "belanja"),
    ("2027-12-25", None, "Natal", "libur"),
]


def moments_between(start: date, end: date, settings: dict):
    out = []
    d = date(start.year, start.month, 1)
    while d <= end:
        y, m = d.year, d.month
        twin = date(y, m, m) if m <= 28 or m in (1, 3, 5, 7, 8, 10, 12) or m <= 30 else None
        if twin and start <= twin <= end and m >= 1:
            out.append({"date": twin.isoformat(), "end": None, "label": f"Tanggal kembar {m}.{m}", "type": "belanja"})
        g1 = date(y, m, 25)
        g2 = date(y, m, 28)
        if g2 >= start and g1 <= end:
            out.append({"date": g1.isoformat(), "end": g2.isoformat(), "label": "Gajian", "type": "gajian"})
        d = date(y + (m == 12), m % 12 + 1, 1)
    for a, b, label, typ in HOLIDAYS:
        da, db_ = date.fromisoformat(a), date.fromisoformat(b or a)
        if db_ >= start and da <= end:
            out.append({"date": a, "end": b, "label": label, "type": typ})
    for mo in settings.get("moments") or []:
        try:
            da, db_ = date.fromisoformat(mo["date"]), date.fromisoformat(mo.get("end") or mo["date"])
        except Exception:
            continue
        if db_ >= start and da <= end:
            out.append({"date": mo["date"], "end": mo.get("end"), "label": mo.get("label", "Momen"), "type": mo.get("type", "momen"),
                        "custom": True, "id": mo.get("id")})
    seen, uniq = set(), []
    for x in sorted(out, key=lambda x: x["date"]):
        k = (x["date"], x["label"])
        if k not in seen:
            seen.add(k)
            uniq.append(x)
    return uniq


@app.get("/api/calendar")
def calendar(start: str = "", end: str = "", user=Depends(current_user)):
    try:
        ds = date.fromisoformat(start) if start else date(today().year, today().month, 1)
        de = date.fromisoformat(end) if end else ds.replace(day=28)
    except ValueError:
        err(400, "Format tanggal harus YYYY-MM-DD.")
    if de < ds:
        ds, de = de, ds
    if (de - ds).days > 400:
        err(400, "Rentang kalender maksimal 400 hari.")
    s = get_settings()
    P = products_map()
    profs = profiles_map()
    rows = []
    for p in db.promos.find({}):
        try:
            a, b = date.fromisoformat(p.get("periodStart")), date.fromisoformat(p.get("periodEnd"))
        except Exception:
            continue
        if b < a:
            a, b = b, a
        st, waiting = effective_status(p)
        sm = next(iter((p.get("summary") or {}).values()), {})
        prof = profs.get(p.get("platformProfileId"), {})
        rows.append({"id": p["id"], "kode": p.get("kode"), "nama": p.get("nama"), "status": p.get("status"), "effectiveStatus": st,
                     "waitingActual": waiting, "platformProfileId": p.get("platformProfileId"), "platformLabel": prof.get("label", "?"),
                     "channelType": prof.get("channelType", "offline"), "areas": p.get("areas") or ["bandung"],
                     "periodStart": a.isoformat(), "periodEnd": b.isoformat(), "mechanism": E.MECHANISMS.get(p.get("mechanism"), ""),
                     "products": sorted({i.get("productId") for i in p.get("items") or [] if i.get("productId")}),
                     "productNames": [P.get(i.get("productId"), {}).get("nama", "?") for i in p.get("items") or []],
                     "quadrant": sm.get("quadrant"), "gate": sm.get("gate"), "health": (sm.get("health") or {}).get("label"),
                     "_a": a, "_b": b})
    active = [r for r in rows if r["effectiveStatus"] != "rejected"]
    conflicts = []
    for i in range(len(active)):
        for j in range(i + 1, len(active)):
            x, y = active[i], active[j]
            lo, hi = max(x["_a"], y["_a"]), min(x["_b"], y["_b"])
            if lo > hi or hi < ds or lo > de:
                continue
            areas = set(x["areas"]) & set(y["areas"])
            prods = set(x["products"]) & set(y["products"])
            if not areas or not prods:
                continue
            names = ", ".join(sorted({P.get(pid, {}).get("nama", pid) for pid in prods}))
            if x["platformProfileId"] == y["platformProfileId"]:
                typ, msg = "bentrok", f"{names} dipromokan dua kali di {x['platformLabel']} pada tanggal yang sama"
            elif x["channelType"] == y["channelType"] != "event":
                typ, msg = "harga", f"{names} punya harga promo berbeda di {x['platformLabel']} dan {y['platformLabel']}"
            else:
                continue
            conflicts.append({"type": typ, "a": x["id"], "b": y["id"], "aName": x["nama"], "bName": y["nama"],
                              "from": lo.isoformat(), "to": hi.isoformat(), "areas": sorted(areas), "message": msg})
    # too many concurrent promos on one platform
    by_plat = {}
    for r in active:
        by_plat.setdefault(r["platformProfileId"], []).append(r)
    d = ds
    flagged = set()
    while d <= de:
        for pid, lst in by_plat.items():
            live = [r for r in lst if r["_a"] <= d <= r["_b"]]
            if len(live) >= 3 and pid not in flagged:
                flagged.add(pid)
                conflicts.append({"type": "padat", "a": live[0]["id"], "b": live[1]["id"], "aName": live[0]["nama"], "bName": live[1]["nama"],
                                  "from": d.isoformat(), "to": d.isoformat(), "areas": [],
                                  "message": f"{len(live)} promo berjalan bersamaan di {live[0]['platformLabel']} — crew dan customer bisa bingung"})
        d = d.fromordinal(d.toordinal() + 1)
    for r in rows:
        r.pop("_a"), r.pop("_b")
    vis = [r for r in rows if r["periodEnd"] >= ds.isoformat() and r["periodStart"] <= de.isoformat()]
    moments = moments_between(ds, de, s)
    rc = rain_cfg(s)
    if rc["end"] >= ds.isoformat() and rc["start"] <= de.isoformat():
        re_ = rain_effective(rc, "bandung")
        moments.append({"date": rc["start"], "end": rc["end"], "label": f"Musim hujan (hujan {hh(re_['rainFrom'])}–{hh(re_['rainTo'])})", "type": "musim"})
        moments.sort(key=lambda x: x["date"])
    return {"start": ds.isoformat(), "end": de.isoformat(), "promos": vis, "conflicts": conflicts, "moments": moments}


def promo_rows():
    profs = profiles_map()
    rows = []
    for p in db.promos.find({}):
        try:
            a, b = date.fromisoformat(p.get("periodStart")), date.fromisoformat(p.get("periodEnd"))
        except Exception:
            continue
        st, _ = effective_status(p)
        prof = profs.get(p.get("platformProfileId"), {})
        rows.append({"id": p["id"], "nama": p.get("nama"), "effectiveStatus": st, "platformProfileId": p.get("platformProfileId"),
                     "platformLabel": prof.get("label", "?"), "channelType": prof.get("channelType", "offline"),
                     "areas": p.get("areas") or ["bandung"], "periodStart": min(a, b).isoformat(), "periodEnd": max(a, b).isoformat(),
                     "products": sorted({i.get("productId") for i in p.get("items") or [] if i.get("productId")})})
    return rows


def timing_history():
    return learning_records()


def duration_history(mechanism: str):
    return [(r["days"], r["perf"]) for r in learning_records() if r["mechanism"] == mechanism]


def advice_for(promo: dict, o: dict, ch: str) -> dict:
    u = o["unit"]
    cur = None
    try:
        cur = (date.fromisoformat(promo["periodEnd"]) - date.fromisoformat(promo["periodStart"])).days + 1
        cur = cur if cur > 0 else None
    except Exception:
        pass
    t = o["scenarios"]["target"]
    days = o["scenarios"]["meta"].get("days") or 1
    ev = (o["scenarios"]["meta"].get("event") or {}).get("days")
    strat = promo.get("strategic") or {}
    return T.duration_advice(promo.get("mechanism"), promo.get("objective"), ch, pct_of(u), o["health"]["label"],
                             (promo.get("params") or {}).get("n"), ev, (t.get("merchantDiscount") or 0) / days,
                             float(strat["maxInvestment"]) if strat.get("isStrategic") and strat.get("maxInvestment") else None,
                             duration_history(promo.get("mechanism")), cur)


def pct_of(u: dict) -> float:
    return (u.get("perceivedSaving", u.get("discountTotal", 0)) / u["listPrice"] * 100) if u.get("listPrice") else 0


def clean_ctx(ctx: dict) -> dict:
    """Drop or coerce anything that is not a valid timing input so bad values never crash the bot."""
    out = dict(ctx or {})
    for k in ("from", "to", "checkStart", "checkEnd"):
        if out.get(k) is not None:
            try:
                date.fromisoformat(str(out[k]))
            except ValueError:
                out.pop(k)
    if out.get("from") and out.get("to") and out["from"] > out["to"]:
        out["from"], out["to"] = out["to"], out["from"]
    if out.get("checkStart") and out.get("checkEnd") and out["checkEnd"] < out["checkStart"]:
        out.pop("checkEnd")
    if out.get("duration") is not None:
        try:
            out["duration"] = max(1, min(int(float(out["duration"])), 60))
        except (TypeError, ValueError):
            out.pop("duration")
    if out.get("objective") not in T.OBJ_LABEL:
        out.pop("objective", None)
    if out.get("objective2") not in T.OBJ_LABEL or out.get("objective2") == out.get("objective"):
        out.pop("objective2", None)
    for k in ("products", "areas"):
        if out.get(k) is not None and not isinstance(out[k], list):
            out.pop(k)
    if out.get("areas"):
        out["areas"] = [a for a in out["areas"] if a in ("bandung", "jakarta")] or None
        if not out["areas"]:
            out.pop("areas")
    for k in ("discountPct", "stampN"):
        if out.get(k) is not None:
            try:
                out[k] = float(out[k])
            except (TypeError, ValueError):
                out.pop(k)
    if out.get("mechanism") not in E.MECHANISMS:
        out.pop("mechanism", None)
    if out.get("intent") not in ("what", "when", "plan", "rain"):
        out.pop("intent", None)
    try:
        out["maxDiscountPct"] = max(5, min(50, int(float(out["maxDiscountPct"]))))
    except (KeyError, TypeError, ValueError):
        out.pop("maxDiscountPct", None)
    return out


AREA_LABEL = {"bandung": "Bandung Raya", "jakarta": "Jabodetabek"}


def bot_plan(ctx: dict, profs: dict, user: dict) -> dict:
    """Jawaban bot untuk 'rencana promo 3 bulan ke depan'."""
    back = [{"label": "Promo apa yang cocok?", "set": {"intent": "what"}}, {"label": "Kapan waktu terbaiknya?", "set": {"intent": "when"}}]
    if is_viewer(user):
        return {"context": ctx, "reply": "Rencana promo memuat angka margin, jadi hanya untuk tim yang menghitung promo.", "chips": back[1:]}
    prof = profs.get(ctx.get("platformProfileId"))
    if not prof or prof.get("channelType") == "event":
        return {"context": ctx, "reply": "Rencana 3 bulan mau disusun untuk channel mana? (Event dihitung terpisah di kalkulator event.)",
                "chips": [{"label": p["label"], "set": {"platformProfileId": p["id"]}} for p in profs.values()
                          if p.get("channelType") != "event" and not p["label"].endswith("(lama)")]}
    areas = [a for a in (ctx.get("areas") or []) if a in AREA_LABEL] or ["bandung", "jakarta"]
    plan = build_plan(prof, areas, 91, ctx.get("maxDiscountPct") or 20, user)
    items = plan["items"]
    if not items:
        return {"context": ctx, "chips": back + [{"label": "Ganti channel", "set": {"platformProfileId": None}}],
                "reply": f"Belum ada promo yang lolos untuk {prof['label']} dalam 3 bulan ke depan dengan diskon maksimal {plan['maxDiscountPct']}%."}
    lines = [f"Rencana promo {prof['label']} untuk 3 bulan ke depan ({T.fmt_range(date.fromisoformat(plan['from']), date.fromisoformat(plan['to']))}): "
             f"**{len(items)} promo**."]
    by_m = {}
    for x in items:
        by_m.setdefault(x["monthLabel"], []).append(x)
    for m, lst in by_m.items():
        lines.append(f"**{m}**: " + "; ".join(f"{x['range']} ({x['areaLabel']}) {x['promo']['nama']} — CM {E.rp(x['result']['unit']['cm'])}" for x in lst) + ".")
    if plan["existing"]:
        lines.append("Promo yang sudah terjadwal tidak saya timpa: " + "; ".join(sorted({f"{e['nama']} ({e['range']})" for e in plan["existing"]})) + ".")
    lines.append("Aturan: " + "; ".join(plan["rules"][:3]).lower() + ". Bulan kedua dan ketiga sebaiknya dihitung ulang tiap bulan.")
    if not plan["learning"]["active"]:
        lines.append(f"Catatan: baru ada {plan['learning']['n']} hasil promo untuk channel ini, jadi waktu masih memakai asumsi awal.")
    return {"context": ctx, "reply": "\n\n".join(lines), "link": {"to": "/rencana", "label": "Buka rencana 3 bulan", "platformProfileId": prof["id"]},
            "chips": back + [{"label": "Ganti channel", "set": {"platformProfileId": None}}]}


def bot_what(ctx: dict, profs: dict, user: dict) -> dict:
    """Jawaban bot untuk 'promo apa yang cocok': 3 promo terbaik + waktu terbaik untuk masing-masing."""
    if is_viewer(user):
        return {"context": ctx, "reply": "Rekomendasi promo memuat angka margin, jadi hanya untuk tim yang menghitung promo. "
                                        "Saya tetap bisa bantu soal kapan promo sebaiknya jalan.",
                "chips": [{"label": "Kapan waktu terbaiknya?", "set": {"intent": "when"}}]}
    prof = profs[ctx["platformProfileId"]]
    s = get_settings()
    area = (ctx.get("areas") or ["bandung"])[0]
    area = area if area in AREA_LABEL else "bandung"
    max_disc = ctx.get("maxDiscountPct") or 20
    body = {"platformProfileId": prof["id"], "objective": ctx["objective"], "objective2": ctx.get("objective2"), "area": area,
            "maxDiscountPct": max_disc, "includeProducts": ctx.get("products") or []}
    if prof.get("channelType") == "event":
        body.update({"fixedCosts": copy.deepcopy(prof.get("eventFixedTemplate") or []), "trackingReady": True})
    other = "jakarta" if area == "bandung" else "bandung"
    base_chips = [{"label": f"Area {AREA_LABEL[other]}", "set": {"areas": [other]}},
                  {"label": "Ganti objective", "set": {"objective": None, "objective2": None}},
                  {"label": "Ganti channel", "set": {"platformProfileId": None}}]
    try:
        res = recommend_core(body, prof, s, area, top=3)
    except E.CalcError as e:
        return {"context": ctx, "reply": str(e), "chips": base_chips}
    obj = T.OBJ_LABEL.get(ctx["objective"], ctx["objective"])
    o2 = f" (pendukung: {T.OBJ_LABEL[ctx['objective2']]})" if ctx.get("objective2") else ""
    if not res:
        up = min(50, max_disc + 10)
        return {"context": ctx, "chips": ([{"label": f"Diskon maks. {up}%", "set": {"maxDiscountPct": up}}] if up > max_disc else []) + base_chips,
                "reply": f"Untuk {obj}{o2} di {prof['label']} ({AREA_LABEL[area]}), belum ada promo yang tetap untung setelah HPP dan potongan "
                         f"platform dengan diskon maksimal {max_disc}%. Coba naikkan batas diskon, ganti objective, atau pilih channel lain."}
    cards = []
    for x in res:
        adv = x["result"].get("durationAdvice") or {}
        timing = None
        try:
            tr = run_timing({**ctx, "mechanism": x["promo"]["mechanism"], "duration": adv.get("rec") or 7,
                             "products": sorted({i["productId"] for i in x["promo"].get("items") or [] if i.get("productId")}),
                             "checkStart": None, "checkEnd": None, "excludeId": None})
            b = (tr.get("recommendations") or [None])[0]
            if b:
                timing = {k: b.get(k) for k in ("start", "end", "range", "score", "startDay")}
                timing["cautions"] = b.get("cautions") or []
                x["promo"]["periodStart"], x["promo"]["periodEnd"] = b["start"], b["end"]
        except HTTPException:
            pass
        cards.append({"rank": x.get("rank"), "badge": x.get("badge"), "reason": x.get("reason"), "score": x.get("score"), "focus": x.get("focus", 0),
                      "promo": x["promo"], "timing": timing, "mechanismLabel": E.MECHANISMS.get(x["promo"]["mechanism"]),
                      "result": {k: x["result"].get(k) for k in ("unit", "health", "margin", "menarik", "gate", "quadrant", "contribution", "durationAdvice")}})
    t = cards[0]
    u = t["result"]["unit"]
    lines = [f"Untuk {obj}{o2} di {prof['label']} ({AREA_LABEL[area]}), promo yang paling cocok: **{t['promo']['nama']}** "
             f"({(t['mechanismLabel'] or '').lower()})."]
    lines.append(f"Harga {E.rp(u['listPrice'])} → {E.rp(u['customerPays'])} (hemat {u['discountPct']*100:.0f}%), CM per unit "
                 f"**{E.rp(u['cm'])}** ({u['cmPct']*100:.1f}%). Sehat: {t['result']['health']['label']}, Margin: {t['result']['margin']['label']}, "
                 f"Menarik: {t['result']['menarik']['label']}, Gate **{t['result']['gate']}**.")
    d = t["result"].get("durationAdvice") or {}
    if t["timing"]:
        lines.append(f"Waktu terbaik menjalankannya: **{t['timing']['range']}** (skor {t['timing']['score']}/100)"
                     + (f", durasi saran {d['rec']} hari" if d.get("rec") else "") + "."
                     + (" Perhatian: " + "; ".join(t["timing"]["cautions"]) + "." if t["timing"]["cautions"] else ""))
    if len(cards) > 1:
        lines.append("Pilihan lain: " + "; ".join(
            f"{c['rank']}. {c['promo']['nama']} (CM {E.rp(c['result']['unit']['cm'])}, Gate {c['result']['gate']})" for c in cards[1:]) + ".")
    lines.append(f"Saya mencoba semua kombinasi produk dan jenis promo dengan diskon maksimal {max_disc}%, lalu hanya mengambil yang tetap "
                 "untung setelah HPP dan potongan platform. Urutan berdasarkan skor Sehat, Margin, Menarik, dan kecocokan objective.")
    chips = [{"label": "Kapan waktu terbaiknya?", "set": {"intent": "when", "mechanism": t["promo"]["mechanism"]}}]
    for up in (30, 40):
        if up > max_disc:
            chips.append({"label": f"Diskon maks. {up}%", "set": {"maxDiscountPct": up}})
            break
    if max_disc > 10:
        chips.append({"label": "Diskon maks. 10%", "set": {"maxDiscountPct": 10}})
    return {"context": ctx, "reply": "\n\n".join(lines), "promos": cards, "chips": chips + base_chips}


def run_timing(ctx: dict):
    ctx = clean_ctx(ctx)
    profs = profiles_map()
    prof = profs.get(ctx.get("platformProfileId"))
    if not prof:
        err(400, "Pilih platform/channel dulu.")
    t0 = today()
    req = {**ctx, "channelType": prof["channelType"]}
    h_to = date.fromisoformat(ctx["to"]) if ctx.get("to") else t0 + timedelta(days=120)
    mo = moments_between(t0, h_to + timedelta(days=70), get_settings())
    res = T.recommend_timing(req, promo_rows(), mo, t0, timing_history())
    res["platformLabel"] = prof["label"]
    return res


PLAN_OBJECTIVES = {"offline": ["aov", "trial", "jam_sepi", "repeat"], "online_food": ["online", "aov", "trial"],
                   "marketplace": ["online", "trial"]}
PLAN_GAP_DAYS = 3          # jeda antar promo utama di channel + area yang sama
PLAN_SAME_PRODUCT_GAP = 14  # jeda minimal untuk produk yang sama
PLAN_BUSY = ("approved", "running", "review_finance", "review_head")


def build_plan(prof: dict, areas: list, days: int, max_disc: int, user: dict) -> dict:
    """Rencana promo ke depan untuk satu channel: 1 promo utama per area dalam satu waktu, produk sama berjeda ≥ 14 hari."""
    s = get_settings()
    ch = prof.get("channelType")
    objs = PLAN_OBJECTIVES.get(ch)
    if not objs:
        raise ValueError("Rencana 3 bulan belum tersedia untuk channel event. Gunakan kalkulator event.")
    t0 = today()
    h_start, h_end = t0 + timedelta(days=7), t0 + timedelta(days=days)
    rows_all = promo_rows()
    items, existing = [], []
    national = ch == "marketplace"      # marketplace berlaku nasional: satu rencana, bukan per area
    if national:
        areas = areas[:1]
    gap_days = 7 if national else PLAN_GAP_DAYS
    for area in areas:
        busy = sorted((date.fromisoformat(r["periodStart"]), date.fromisoformat(r["periodEnd"]), r) for r in rows_all
                      if r["platformProfileId"] == prof["id"] and area in r["areas"] and r["effectiveStatus"] in PLAN_BUSY
                      and date.fromisoformat(r["periodEnd"]) >= t0)
        for a, b, r in busy:
            if a <= h_end:
                existing.append({"id": r["id"], "nama": r["nama"], "area": area, "periodStart": r["periodStart"], "periodEnd": r["periodEnd"],
                                 "status": r["effectiveStatus"], "range": T.fmt_range(a, b)})
        cache = {}

        def cands(obj):
            if obj not in cache:
                try:
                    cache[obj] = recommend_core({"platformProfileId": prof["id"], "objective": obj, "area": area, "maxDiscountPct": max_disc,
                                                 "asOf": (h_start + timedelta(days=14)).isoformat()},
                                                prof, s, area, top=5)
                except E.CalcError:
                    cache[obj] = []
            return cache[obj]

        cursor, i, last = h_start, 0, {}   # last: productId -> end date in this plan
        prev_mech = None
        used = set()
        top_focus_done = False
        guard = 0
        while cursor <= h_end and guard < 12:
            guard += 1
            obj = objs[i % len(objs)]
            pool = cands(obj)
            if not pool:
                i += 1
                if i > len(objs) * 2 and not items:
                    break
                if all(not cands(o) for o in objs):
                    break
                continue

            def ok(x, level):
                pids = {it.get("productId") for it in x["promo"].get("items") or []}
                if any(pid in last and (cursor - last[pid]).days < PLAN_SAME_PRODUCT_GAP for pid in pids):
                    return False
                if level >= 2 and pids & used:          # utamakan produk yang belum dipromokan di rencana ini
                    return False
                return level < 1 or x["promo"]["mechanism"] != prev_mech

            # promo pertama di tiap area mengutamakan produk prioritas utama (mis. Da Hong Pao), lalu urutan skor biasa
            order = sorted(pool, key=lambda x: -x.get("focus", 0)) if not top_focus_done else pool
            pick = next((x for lv in (2, 1, 0) for x in order if ok(x, lv)), None)
            if not pick:
                cursor += timedelta(days=7)
                i += 1
                continue
            adv = pick["result"].get("durationAdvice") or {}
            dur = int(adv.get("rec") or 7)
            pids = sorted({it.get("productId") for it in pick["promo"].get("items") or [] if it.get("productId")})
            start = end = None
            for _ in range(6):
                try:
                    tr = run_timing({"platformProfileId": prof["id"], "objective": obj, "duration": dur, "areas": [area], "products": pids,
                                     "mechanism": pick["promo"]["mechanism"], "from": cursor.isoformat(),
                                     "to": (cursor + timedelta(days=10)).isoformat()})
                    best = next((r for r in tr.get("recommendations") or [] if date.fromisoformat(r["start"]) >= cursor), None)
                except HTTPException:
                    best = None
                st_ = date.fromisoformat(best["start"]) if best else cursor
                en_ = st_ + timedelta(days=dur - 1)
                clash = next(((a, b) for a, b, _r in busy if a <= en_ and b >= st_), None)
                if clash:
                    cursor = clash[1] + timedelta(days=gap_days + 1)
                    continue
                start, end = st_, en_
                break
            if start is None or start > h_end:
                break
            promo = copy.deepcopy(pick["promo"])
            promo.update({"periodStart": start.isoformat(), "periodEnd": end.isoformat(), "areas": [area]})
            items.append({"key": f"{prof['id']}-{area}-{start.isoformat()}", "platformProfileId": prof["id"], "platformLabel": prof["label"],
                          "channelType": ch, "area": area, "areaLabel": "Nasional" if national else AREA_LABEL.get(area, area), "objective": obj,
                          "objectiveLabel": E.OBJECTIVES.get(obj, obj), "mechanismLabel": E.MECHANISMS.get(promo["mechanism"]),
                          "month": start.strftime("%Y-%m"), "monthLabel": f"{T.BULAN[start.month - 1]} {start.year}",
                          "range": T.fmt_range(start, end), "days": dur, "promo": promo, "reason": pick.get("reason"), "focus": pick.get("focus", 0),
                          "timing": ({"reasons": best.get("reasons") or [], "cautions": best.get("cautions") or [],
                                      "startDay": best.get("startDay")} if best else None),
                          "result": {k: pick["result"].get(k) for k in ("unit", "health", "margin", "menarik", "gate", "quadrant", "durationAdvice")}})
            for pid in pids:
                last[pid] = end
            used.update(pids)
            top_focus_done = top_focus_done or pick.get("focus", 0) >= 2 or not any(x.get("focus", 0) >= 2 for x in pool)
            prev_mech = promo["mechanism"]
            cursor = end + timedelta(days=gap_days + 1)
            i += 1
    items.sort(key=lambda x: (x["promo"]["periodStart"], x["area"]))
    ln = T.learn(timing_history(), ch)
    return {"platformProfileId": prof["id"], "platformLabel": prof["label"], "channelType": ch, "from": h_start.isoformat(), "to": h_end.isoformat(),
            "items": items, "existing": existing, "maxDiscountPct": max_disc,
            "learning": {"active": bool(ln.get("active")), "n": ln.get("n", 0)},
            "rules": [f"1 promo utama per channel per area dalam satu waktu, jeda {gap_days} hari antar promo",
                      f"Produk yang sama berjeda minimal {PLAN_SAME_PRODUCT_GAP} hari", f"Diskon maksimal {max_disc}%",
                      "Hanya promo yang tetap untung setelah HPP dan potongan platform",
                      "Promo yang sudah Approved, Running, atau sedang direview tidak ditimpa"]}


@app.post("/api/plan")
def api_plan(body: dict, user=Depends(no_viewer)):
    prof = profiles_map().get(body.get("platformProfileId"))
    if not prof:
        err(400, "Pilih platform/channel.")
    areas = [a for a in (body.get("areas") or ["bandung", "jakarta"]) if a in AREA_LABEL] or ["bandung"]
    try:
        months = max(1, min(int(body.get("months") or 3), 3))
        max_disc = max(5, min(50, int(body.get("maxDiscountPct") or 20)))
    except (TypeError, ValueError):
        err(400, "Angka tidak valid.")
    try:
        return build_plan(prof, areas, months * 30 + 1, max_disc, user)
    except ValueError as e:
        err(400, str(e))


@app.post("/api/timing")
def api_timing(body: dict, user=Depends(current_user)):
    return run_timing(body)


def ctx_from_promo(pid: str) -> dict:
    p = db.promos.find_one({"id": pid})
    if not p:
        return {}
    try:
        dur = (date.fromisoformat(p["periodEnd"]) - date.fromisoformat(p["periodStart"])).days + 1
    except Exception:
        dur = None
    return {"platformProfileId": p.get("platformProfileId"), "objective": p.get("objective"), "objective2": p.get("objective2"), "areas": p.get("areas"),
            "products": sorted({i.get("productId") for i in p.get("items") or [] if i.get("productId")}),
            "duration": dur, "excludeId": p["id"], "promoName": p.get("nama"), "mechanism": p.get("mechanism"),
            "discountPct": round((next(iter((p.get("summary") or {}).values()), {}).get("discountPct") or 0) * 100, 1),
            "health": (next(iter((p.get("summary") or {}).values()), {}).get("health") or {}).get("label"),
            "stampN": (p.get("params") or {}).get("n"),
            "checkStart": p.get("periodStart"), "checkEnd": p.get("periodEnd")}


@app.post("/api/bot")
def api_bot(body: dict, user=Depends(current_user)):
    P = products_map()
    profs = profiles_map()
    ctx = dict(body.get("context") or {})
    if body.get("promoId"):
        ctx.update({k: v for k, v in ctx_from_promo(body["promoId"]).items() if v})
    if body.get("prefill"):
        ctx.update({k: v for k, v in body["prefill"].items() if v not in (None, "", [])})
    msg = body.get("message") or ""
    if ctx.pop("durationAuto", None):
        ctx.pop("duration", None)
    if msg:
        intent = T.parse_intent(msg)
        if intent:
            ctx["intent"] = intent
        ctx = T.parse_message(msg, ctx, P, profs, today())
        m_disc = re.search(r"(?:diskon|potongan)\s*(?:maks(?:imal)?\.?|max)\s*(\d{1,2})\s*%?", msg.lower())
        if m_disc:
            ctx["maxDiscountPct"] = m_disc.group(1)
        mech, dpct = T.parse_mechanism(msg)
        if mech:
            ctx["mechanism"] = mech
        if dpct is not None:
            ctx["discountPct"] = dpct
    if body.get("set"):
        for k, v in body["set"].items():
            if v is None:
                ctx.pop(k, None)
            else:
                ctx[k] = v
    ctx = clean_ctx(ctx)
    if ctx.get("platformProfileId") not in profs:
        ctx.pop("platformProfileId", None)
    if ctx.get("intent") == "rain":
        return bot_rain(ctx, user)
    if ctx.get("intent") == "plan":
        return bot_plan(ctx, profs, user)
    need = T.missing(ctx)
    if need:
        if "platform" in need:
            return {"context": ctx, "reply": "Promo ini mau dijalankan di channel mana?",
                    "chips": [{"label": p["label"], "set": {"platformProfileId": p["id"]}} for p in profs.values()
                              if not p["label"].endswith("(lama)")]}
        return {"context": ctx, "reply": ("Tujuan utamanya apa? Ini menentukan jenis promo yang saya cari." if ctx.get("intent") == "what"
                                          else "Tujuan utamanya apa? Ini menentukan apakah saya cari hari ramai atau hari sepi."),
                "chips": [{"label": T.OBJ_LABEL[k].capitalize(), "set": {"objective": k}} for k in T.OBJ_LABEL]}
    if ctx.get("intent") == "what":
        return bot_what(ctx, profs, user)
    prof_b = profs.get(ctx["platformProfileId"]) or {}
    adv = T.duration_advice(ctx.get("mechanism"), ctx.get("objective"), prof_b.get("channelType"), ctx.get("discountPct"),
                            ctx.get("health"), ctx.get("stampN"),
                            (prof_b.get("eventDefaults") or {}).get("days") if prof_b.get("channelType") == "event" else None,
                            hist=duration_history(ctx.get("mechanism")) if ctx.get("mechanism") else None,
                            current=ctx.get("duration"))
    if not ctx.get("duration"):
        ctx["duration"] = adv["rec"]
        ctx["durationAuto"] = True
    res = run_timing(ctx)
    if res.get("error"):
        return {"context": ctx, "reply": res["error"], "chips": []}
    res["durationAdvice"] = adv
    prod = ", ".join(P[x]["nama"] for x in (ctx.get("products") or [])[:3] if x in P)
    who = f" untuk {prod}" if prod else ""
    lines = []
    if res.get("check"):
        c = res["check"]
        nm = f" untuk {ctx['promoName']}" if ctx.get("promoName") else ""
        lines.append(f"Tanggal **{c['range']}**{nm} mendapat skor **{c['score']}/100** ({c['verdict']}).")
        if c["reasons"]:
            lines.append("Alasannya: " + "; ".join(c["reasons"]) + ".")
        if c["cautions"]:
            lines.append("Perhatian: " + "; ".join(c["cautions"]) + ".")
        best = res["recommendations"][0] if res["recommendations"] else None
        if best and c["gapToBest"] >= 10:
            lines.append(f"Ada pilihan lebih baik: **{best['range']}** (skor {best['score']}).")
    else:
        best = res["recommendations"][0]
        o2 = f" (pendukung: {T.OBJ_LABEL[ctx['objective2']]})" if ctx.get("objective2") else ""
        lines.append(f"Untuk {T.OBJ_LABEL.get(res['objective'], res['objective'])}{o2} di {res['platformLabel']}{who}, waktu terbaik "
                     f"**{best['range']}** (mulai {best['startDay']}), skor **{best['score']}/100**.")
        lines.append("Alasannya: " + "; ".join(best["reasons"]) + ".")
        if best["cautions"]:
            lines.append("Perhatian: " + "; ".join(best["cautions"]) + ".")
        alts = res["recommendations"][1:]
        if alts:
            lines.append("Alternatif: " + ", ".join(f"{a['range']} (skor {a['score']})" for a in alts) + ".")
        av = res["avoid"]
        lines.append(f"Sebaiknya hindari {av['range']} (skor {av['score']}): {av['whyLow']}.")
    mech_l = f" untuk {E.MECHANISMS[ctx['mechanism']].lower()}" if ctx.get("mechanism") in E.MECHANISMS else ""
    if ctx.get("durationAuto"):
        dl = f"Durasi yang saya sarankan{mech_l}: **{adv['rec']} hari** (rentang wajar {adv['min']}–{adv['max']} hari)."
    elif adv["status"] == "pas":
        dl = f"Durasi {res['duration']} hari sudah pas{mech_l} (rentang wajar {adv['min']}–{adv['max']} hari)."
    else:
        dl = f"Durasi {res['duration']} hari **{adv['status']}**{mech_l}; saran saya **{adv['rec']} hari** (rentang {adv['min']}–{adv['max']} hari)."
    lines.append(dl + " " + "; ".join(adv["reasons"]) + "." + (f" {adv['checkpoint']}." if adv.get("checkpoint") else ""))
    lines.append(f"{res['method']} Skor 100 = pilihan terbaik dalam rentang yang dinilai. Persiapan minimal H-{res['leadDays']}.")
    if res.get("historyNote"):
        lines.append(res["historyNote"])
    recs_l = learning_records()
    sim = [r for r in recs_l if r["platformProfileId"] == ctx["platformProfileId"]
           and (r["mechanism"] == ctx.get("mechanism") if ctx.get("mechanism") else ctx.get("objective") in (r["objective"], r.get("objective2")))][:2]
    if sim:
        def how(r):
            if r["achievement"] is not None:
                return f"{r['achievement']*100:.0f}% target"
            return T.RATING_LABEL.get(r["rating"] or 0, "hasil tercatat").lower()
        lines.append("Promo serupa sebelumnya: " + "; ".join(
            f"{r['nama']} ({T.fmt_range(date.fromisoformat(r['periodStart']), date.fromisoformat(r['periodEnd']))}, {r['days']} hari) → {how(r)}"
            + (f", take rate {r['takeRate']:g}%" if r["takeRate"] is not None else "") for r in sim) + ".")
    ln = res.get("learning") or {}
    if not ln.get("active"):
        lines.append(f"Catatan: baru ada {ln.get('n', 0)} hasil promo untuk channel ini, jadi saya masih memakai asumsi awal. "
                     "Tambahkan hasil promo lama di menu Data belajar (minimal 3) supaya saran mengikuti data CRK.")
    chips = ([] if ctx.get("durationAuto") or adv["status"] == "pas" else
             [{"label": f"Pakai saran {adv['rec']} hari", "set": {"duration": adv["rec"]}}]) + [
             {"label": "7 hari", "set": {"duration": 7}}, {"label": "14 hari", "set": {"duration": 14}},
             {"label": "30 hari", "set": {"duration": 30}}, {"label": "Bulan depan", "message": "bulan depan"},
             {"label": "Ganti objective", "set": {"objective": None}}, {"label": "Ganti channel", "set": {"platformProfileId": None}}]
    if not is_viewer(user):
        chips.insert(0, {"label": "Promo apa yang cocok?", "set": {"intent": "what", "mechanism": None, "checkStart": None, "checkEnd": None,
                                                                 "excludeId": None, "promoName": None}})
    return {"context": ctx, "reply": "\n\n".join(lines), "result": res, "chips": chips}


LEARN_FIELDS = ("nama", "platformProfileId", "mechanism", "objective", "objective2", "areas", "periodStart", "periodEnd", "rating", "takeRate",
                "upliftPct", "achievement", "note", "discountPct")


def clean_learning(body: dict, profs: dict) -> dict:
    d = {k: body.get(k) for k in LEARN_FIELDS}
    if not (d["nama"] or "").strip():
        raise ValueError("Isi nama promo.")
    if d["platformProfileId"] not in profs:
        raise ValueError("Pilih channel/platform yang tersedia.")
    if d["mechanism"] not in E.MECHANISMS:
        raise ValueError("Pilih jenis promo.")
    if d["objective"] not in E.OBJECTIVES:
        d["objective"] = None
    d["objective2"] = E.objective2_of(d) if d["objective"] else None
    try:
        ds, de = date.fromisoformat(str(d["periodStart"])), date.fromisoformat(str(d["periodEnd"]))
    except ValueError:
        raise ValueError("Isi tanggal mulai dan selesai (YYYY-MM-DD).")
    if de < ds:
        raise ValueError("Tanggal selesai harus setelah tanggal mulai.")
    if ds > today():
        raise ValueError("Data belajar hanya untuk promo yang sudah berjalan.")
    def num(k, lo, hi):
        v = d.get(k)
        if v in (None, ""):
            return None
        v = float(str(v).replace(",", "."))
        if not lo <= v <= hi:
            raise ValueError(f"Nilai {k} di luar batas.")
        return v
    try:
        d["rating"] = int(num("rating", 1, 5)) if d.get("rating") not in (None, "") else None
        d["takeRate"] = num("takeRate", 0, 100)
        d["upliftPct"] = num("upliftPct", -100, 1000)
        ach = num("achievement", 0, 1000)
        d["achievement"] = (ach / 100 if ach is not None and ach > 5 else ach)
        d["discountPct"] = num("discountPct", 0, 100)
    except (TypeError, ValueError) as e:
        raise ValueError(str(e) if "batas" in str(e) else "Ada angka yang tidak valid.")
    if d["rating"] is None and d["achievement"] is None and d["upliftPct"] is None:
        raise ValueError("Isi minimal satu ukuran hasil: penilaian, pencapaian vs target, atau kenaikan revenue.")
    d["areas"] = [a for a in (d.get("areas") or []) if a in ("bandung", "jakarta")] or ["bandung"]
    d["nama"] = d["nama"].strip()[:80]
    d["note"] = (d.get("note") or "").strip()[:2000]
    return d


def learning_insights(recs):
    by_ch = {}
    for ch in ("offline", "online_food", "marketplace", "event"):
        L = T.learn(recs, ch)
        by_ch[ch] = {"n": L["n"], "active": L["n"] >= 3, "notes": L["notes"]}
    groups = {}
    for r in recs:
        if r["perf"] is None:
            continue
        groups.setdefault((r["mechanism"], r["platformLabel"]), []).append(r)
    mech = []
    for (m, pl), xs in groups.items():
        tr = [x["takeRate"] for x in xs if x["takeRate"] is not None]
        good = [x["days"] for x in xs if x["perf"] >= 1]
        mech.append({"mechanism": m, "label": E.MECHANISMS.get(m, m), "platformLabel": pl, "n": len(xs),
                     "avgPerf": sum(x["perf"] for x in xs) / len(xs), "avgTakeRate": sum(tr) / len(tr) if tr else None,
                     "bestDays": round(sum(good) / len(good)) if good else None})
    mech.sort(key=lambda x: -x["avgPerf"])
    return {"total": len(recs), "byChannel": by_ch, "mechanisms": mech}


@app.get("/api/learnings")
def list_learnings(user=Depends(current_user)):
    recs = learning_records()
    return {"records": recs, "insights": learning_insights(recs)}


@app.post("/api/learnings")
def add_learning(body: dict, user=Depends(require("head", "planner", "finance", "channel_pic", "data"))):
    try:
        d = clean_learning(body, profiles_map())
    except ValueError as e:
        err(400, str(e))
    d.update({"id": secrets.token_hex(5), "by": user["name"], "byId": user["id"], "createdAt": now_iso()})
    db.learnings.insert_one(d)
    audit(user, "belajar", "Menambah hasil promo", d["nama"], T.fmt_range(date.fromisoformat(d["periodStart"]), date.fromisoformat(d["periodEnd"])))
    return clean(d)


@app.put("/api/learnings/{lid}")
def edit_learning(lid: str, body: dict, user=Depends(require("head", "planner", "finance", "channel_pic", "data"))):
    r = db.learnings.find_one({"id": lid})
    if not r:
        err(404, "Data tidak ditemukan.")
    if not (user.get("isAdmin") or user["perm"] == "head" or r.get("byId") == user["id"]):
        err(403, "Hanya pembuat data atau Marketing Manager yang bisa mengubah.")
    try:
        d = clean_learning(body, profiles_map())
    except ValueError as e:
        err(400, str(e))
    labels = {"nama": "Nama", "platformProfileId": "Channel", "mechanism": "Jenis promo", "objective": "Tujuan", "objective2": "Tujuan pendukung",
              "areas": "Area", "periodStart": "Mulai", "periodEnd": "Selesai", "rating": "Penilaian", "takeRate": "Take rate",
              "upliftPct": "Kenaikan revenue", "achievement": "Pencapaian target", "discountPct": "Diskon", "note": "Catatan"}
    ch = []
    for k, lab in labels.items():
        if r.get(k) != d.get(k):
            if k == "note":
                ch.append("Catatan diubah")
            elif k == "achievement":
                f = lambda v: "-" if v is None else f"{v * 100:g}%"
                ch.append(f"{lab} {f(r.get(k))} → {f(d.get(k))}")
            else:
                ch.append(f"{lab} {r.get(k) if r.get(k) not in (None, '') else '-'} → {d.get(k) if d.get(k) not in (None, '') else '-'}")
    d.update({"editedBy": user["name"], "editedAt": now_iso()})
    db.learnings.update_one({"id": lid}, {"$set": d})
    audit(user, "belajar", "Mengubah hasil promo", d["nama"], "; ".join(ch) or "Disimpan tanpa perubahan")
    return clean(db.learnings.find_one({"id": lid}))


@app.delete("/api/learnings/{lid}")
def del_learning(lid: str, user=Depends(require("head", "planner", "finance", "channel_pic", "data"))):
    r = db.learnings.find_one({"id": lid})
    if not r:
        err(404, "Data tidak ditemukan.")
    if not (user.get("isAdmin") or user["perm"] == "head" or r.get("byId") == user["id"]):
        err(403, "Hanya pembuat data atau Marketing Manager yang bisa menghapus.")
    db.learnings.delete_one({"id": lid})
    audit(user, "belajar", "Menghapus hasil promo", r.get("nama", ""))
    return {"ok": True}


@app.post("/api/learnings/import")
async def import_learnings(request: Request, user=Depends(require("head", "planner", "finance", "channel_pic", "data"))):
    text = (await request.body()).decode("utf-8-sig")
    profs = profiles_map()
    sample = text.splitlines()[0] if text.strip() else ""
    delim = ";" if sample.count(";") > sample.count(",") else ","
    mech_by_label = {v.lower(): k for k, v in E.MECHANISMS.items()}
    obj_by_label = {v.lower(): k for k, v in E.OBJECTIVES.items()}
    ok, errors = 0, []
    for i, row in enumerate(csv.DictReader(io.StringIO(text), delimiter=delim), start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        if not any(row.values()):
            continue
        plat = row.get("platform", "").lower()
        pid = next((p["id"] for p in profs.values() if plat and (plat == p["id"] or plat in p["label"].lower())), None)
        mech = row.get("jenis_promo", "").lower()
        mid = mech if mech in E.MECHANISMS else mech_by_label.get(mech) or (T.parse_mechanism(mech)[0] if mech else None)
        obj = row.get("tujuan", "").lower()
        area = row.get("area", "").lower()
        body = {"nama": row.get("nama"), "platformProfileId": pid, "mechanism": mid,
                "objective": obj if obj in E.OBJECTIVES else obj_by_label.get(obj),
                "objective2": (lambda o: o if o in E.OBJECTIVES else obj_by_label.get(o))(row.get("tujuan_pendukung", "").lower()),
                "areas": ["jakarta"] if "jak" in area or "jabo" in area else ["bandung"],
                "periodStart": row.get("mulai"), "periodEnd": row.get("selesai"), "rating": row.get("hasil_1_5"),
                "takeRate": row.get("take_rate_pct"), "upliftPct": row.get("kenaikan_revenue_pct"),
                "achievement": row.get("pencapaian_target_pct"), "discountPct": row.get("diskon_pct"), "note": row.get("catatan")}
        if body["achievement"] not in (None, ""):
            try:
                body["achievement"] = float(str(body["achievement"]).replace(",", ".")) / 100
            except ValueError:
                pass
        try:
            d = clean_learning(body, profs)
        except ValueError as e:
            errors.append(f"Baris {i}: {e}")
            continue
        d.update({"id": secrets.token_hex(5), "by": user["name"], "byId": user["id"], "createdAt": now_iso()})
        db.learnings.insert_one(d)
        ok += 1
    audit(user, "file", "Mengimport file hasil promo", f"{ok} hasil promo", f"{len(errors)} baris ditolak" if errors else "",
          request.headers.get("x-filename"))
    return {"imported": ok, "errors": errors[:20]}


@app.get("/api/backup")
def backup(user=Depends(require("head", "data"))):
    data = {"exportedAt": now_iso(), "app": "CRK Promo Calculator"}
    for col in ("products", "profiles", "promos", "promo_logs", "comments", "learnings", "price_versions", "profile_versions", "invites", "direksi_notes"):
        data[col] = clean(list(db[col].find({})))
    data["settings"] = public_settings(get_settings())
    data["members"] = [{k: v for k, v in clean(m).items() if k not in ("pinHash", "setupToken")} for m in db.members.find({})]
    data["audit"] = clean(list(db.audit.find({})))
    data["updates"] = clean(list(db.updates.find({})))
    data["activity"] = [{k: v for k, v in r.items() if k != "ip" or user.get("isAdmin") or user.get("perm") == "head"}
                        for r in clean(list(db.activity.find({})))]
    if not (user.get("isAdmin") or user.get("perm") == "head"):
        data.pop("invites", None)                       # link undangan dan link laporan hanya untuk Marketing Manager
        data["settings"].pop("shareToken", None)
    audit(user, "file", "Mengunduh backup data", "Backup")
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="crk-promo-backup-{today().isoformat()}.json"'})


@app.post("/api/moments")
def add_moment(body: dict, user=Depends(require("head", "planner", "finance", "data"))):
    try:
        date.fromisoformat(body.get("date") or "")
        if body.get("end"):
            date.fromisoformat(body["end"])
    except ValueError:
        err(400, "Isi tanggal momen dengan benar.")
    if body.get("end") and body["end"] < body["date"]:
        err(400, "Tanggal selesai momen harus setelah tanggal mulai.")
    if not (body.get("label") or "").strip():
        err(400, "Isi nama momen.")
    mo = {"id": secrets.token_hex(4), "date": body["date"], "end": body.get("end") or None, "label": body["label"].strip()[:60],
          "type": body.get("type") or "momen", "by": user["name"]}
    db.settings.update_one({"_id": "main"}, {"$push": {"moments": mo}})
    audit(user, "kalender", "Menambah momen", mo["label"],
          T.fmt_range(date.fromisoformat(mo["date"]), date.fromisoformat(mo.get("end") or mo["date"])))
    return mo


@app.delete("/api/moments/{mid}")
def del_moment(mid: str, user=Depends(require("head", "planner", "finance", "data"))):
    old_m = next((x for x in get_settings().get("moments") or [] if x.get("id") == mid), {})
    db.settings.update_one({"_id": "main"}, {"$pull": {"moments": {"id": mid}}})
    audit(user, "kalender", "Menghapus momen", old_m.get("label", ""))
    return {"ok": True}


# ---------------------------------------------------------------------------
# seed, report, export, metrics
# ---------------------------------------------------------------------------

@app.post("/api/seed/crk")
def seed_crk(user=Depends(require("head"))):
    if db.products.count_documents({}) > 0:
        err(400, "Data sudah ada. Import hanya untuk database kosong.")
    db.products.insert_many(copy.deepcopy(S.PRODUCTS))
    db.profiles.insert_many(copy.deepcopy(S.PROFILES))
    db.settings.update_one({"_id": "main"}, {"$set": {"baselines": copy.deepcopy(S.BASELINES), "priceVersion": 1}})
    db.price_versions.insert_one({"version": 1, "at": now_iso(), "by": user["name"], "note": "Price Structure v2 (10 Nov 2026)",
                                  "products": copy.deepcopy(S.PRODUCTS)})
    for h in S.history_promos():
        h.update({"createdBy": user["name"], "createdById": user["id"], "createdAt": now_iso(), "updatedAt": now_iso()})
        save_results(h)
        db.promos.insert_one(h)
        log_promo(h["id"], user, "create", "Import data CRK")
    audit(user, "file", "Mengimport data awal CRK", f"{len(S.PRODUCTS)} produk, {len(S.PROFILES)} profil platform", "Price Structure v2")
    return {"ok": True, "products": len(S.PRODUCTS), "profiles": len(S.PROFILES)}


@app.get("/api/report")
def report(t: str = ""):
    s = get_settings()
    if not t or t != s.get("shareToken"):
        err(404, "Link laporan tidak valid.")
    P = products_map()
    profs = profiles_map()
    out = []
    for p in db.promos.find({"status": {"$in": ["approved", "running", "done"]}}).sort("periodStart", -1):
        st, waiting = effective_status(p)
        sm = p.get("summary") or {}
        items = " + ".join(f"{i.get('qty',1)}× {P.get(i['productId'], {}).get('nama','?')}" + (" (gratis)" if i.get("role") == "free" else "")
                           for i in p.get("items") or [])
        areas = {}
        for a, x in sm.items():
            areas[a] = {"listPrice": x["listPrice"], "customerPays": x["customerPays"], "discountPct": x["discountPct"],
                        "health": x["health"]["label"], "margin": x["margin"]["label"], "menarik": x["menarik"]["label"],
                        "quadrant": x["quadrant"], "gate": x["gate"]}
        act = p.get("actual") or {}
        out.append({"kode": p.get("kode"), "nama": p.get("nama"), "status": st, "mechanism": E.MECHANISMS.get(p.get("mechanism")),
                    "platform": profs.get(p.get("platformProfileId"), {}).get("label"), "periodStart": p.get("periodStart"),
                    "periodEnd": p.get("periodEnd"), "items": items, "areas": areas,
                    "achievement": act.get("achievementDetail"), "learningHeadline": act.get("learningHeadline"),
                    "learning": act.get("learning"), "nextAction": act.get("nextAction")})
    return {"appName": s.get("appName"), "generatedAt": now_iso(), "promos": out}


def csv_response(rows, name):
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


@app.get("/api/export/{kind}.csv")
def export(kind: str, token: str = "", authorization: Optional[str] = Header(None)):
    user = current_user(authorization or f"Bearer {token}")
    if not (user.get("isAdmin") or user["perm"] in ("head", "finance", "data")):
        err(403, "Export hanya untuk Marketing Manager, Finance, atau Revenue Growth.")
    if kind == "products":
        rows = [{"id": p["id"], "sku": p.get("sku"), "nama": p["nama"], "kategori": p.get("kategori"), "porsi": p.get("porsi"),
                 "hpp": p["hpp"], "harga_bandung": (p.get("prices") or {}).get("bandung"),
                 "harga_jakarta": (p.get("prices") or {}).get("jakarta"), "channels": "|".join(p.get("channels") or [])}
                for p in products_map().values()]
    elif kind == "promos":
        rows = []
        for p in db.promos.find({}):
            for a, x in (p.get("summary") or {}).items():
                rows.append({"kode": p.get("kode"), "nama": p.get("nama"), "status": p.get("status"), "area": a,
                             "platform": p.get("platformProfileId"), "mekanisme": p.get("mechanism"),
                             "harga_normal": x["listPrice"], "harga_promo": x["customerPays"], "hemat_pct": round(x["discountPct"] * 100, 1),
                             "cm": x["cm"], "cm_pct": round(x["cmPct"] * 100, 1), "sehat": x["health"]["label"],
                             "margin": x["margin"]["label"], "menarik": x["menarik"]["label"], "kuadran": x["quadrant"],
                             "gate": x["gate"], "contribution_target": x["targetContribution"]})
    elif kind == "platforms":
        rows = []
        for p in profiles_map().values():
            for c in p.get("feeComponents") or []:
                rows.append({"profil": p["label"], "komponen": c.get("label"), "tipe": c.get("type"), "rate": c.get("rate"),
                             "amount": c.get("amount"), "base": c.get("base"), "berlaku": c.get("appliesWhen"),
                             "terverifikasi": p.get("verified")})
    else:
        err(404, "Jenis export tidak dikenal.")
    return csv_response(rows, kind)


@app.get("/api/public-metrics")
def public_metrics(key: str = ""):
    if key != METRICS_API_KEY:
        err(403, "Key salah.")
    promos = list(db.promos.find({}))
    running = [p for p in promos if effective_status(p)[0] == "running"]
    sums = [x for p in promos for x in (p.get("summary") or {}).values()]
    month = today().strftime("%Y-%m")
    return {"running": len(running),
            "avgHealthScore": round(sum(x["health"]["score"] for x in sums) / len(sums)) if sums else None,
            "stars": sum(1 for x in sums if x["quadrant"] == "Star"),
            "marginTraps": sum(1 for x in sums if x["quadrant"] == "Margin Trap"),
            "contributionMtd": sum((p.get("actual") or {}).get("contribution") or 0 for p in promos
                                   if ((p.get("actual") or {}).get("at") or "").startswith(month)),
            "pendingApproval": sum(1 for p in promos if p.get("status") in ("review_finance", "review_head")),
            "unverifiedPlatforms": db.profiles.count_documents({"verified": False})}


# ---------------------------------------------------------------------------
# Report Direksi: bahan meeting direksi per bulan + API bentuk standar untuk report.crkgroup.app
# Tidak ada rumus baru: status dari effective_status(), skor/kuadran/gate dari summary promo yang tersimpan,
# pencapaian dan contribution dari hasil aktual yang dihitung actual_promo().
# ---------------------------------------------------------------------------
DIREKSI_NOTE_FIELDS = ("highlights", "issues", "decisions")
CH_NAMES = {"offline": "Offline", "online_food": "Online Food", "marketplace": "Marketplace", "event": "Event"}


def _dk_month(m: str | None) -> str:
    m = m or today().strftime("%Y-%m")
    try:
        y, mo = m.split("-")
        if len(m) != 7 or not (2020 <= int(y) <= 2100 and 1 <= int(mo) <= 12):
            raise ValueError
    except ValueError:
        err(422, "Format bulan harus YYYY-MM.")
    return m


def _dk_range(m: str):
    y, mo = int(m[:4]), int(m[5:])
    first = date(y, mo, 1)
    nxt = date(y + (mo == 12), mo % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def _dk_prev(m: str) -> str:
    first, _ = _dk_range(m)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def _dk_mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def direksi_month(month: str, promos: list, profs: dict) -> dict:
    """Angka satu bulan. Promo masuk bulan itu bila periodenya beririsan dengan bulan tersebut."""
    first, last = _dk_range(month)
    rows = []
    for p in promos:
        st, waiting = effective_status(p)
        if st not in ("approved", "running", "done"):
            continue
        try:
            ps, pe = date.fromisoformat(p.get("periodStart")), date.fromisoformat(p.get("periodEnd"))
        except Exception:
            continue
        # promo yang periodenya sudah lewat tetapi belum ditutup tetap dihitung berjalan di bulan berjalan (sama dengan /api/public-metrics)
        if (pe < first or ps > last) and not (st == "running" and month == today().strftime("%Y-%m")):
            continue
        sums = list((p.get("summary") or {}).values())
        act = p.get("actual") or {}
        prof = profs.get(p.get("platformProfileId"), {})
        worst = min(sums, key=lambda x: x["health"]["score"]) if sums else None
        rows.append({"id": p["id"], "kode": p.get("kode"), "nama": p.get("nama"), "status": st, "waitingActual": waiting,
                     "platform": prof.get("label") or "?", "channelType": prof.get("channelType"),
                     "mechanism": E.MECHANISMS.get(p.get("mechanism")) or p.get("mechanism"),
                     "periodStart": p.get("periodStart"), "periodEnd": p.get("periodEnd"), "endsInMonth": first <= pe <= last,
                     "healthScore": worst["health"]["score"] if worst else None, "health": worst["health"]["label"] if worst else None,
                     "quadrant": worst["quadrant"] if worst else None, "gate": worst["gate"] if worst else None,
                     "quadrants": [x["quadrant"] for x in sums], "scores": [x["health"]["score"] for x in sums],
                     "achievement": act.get("achievement") if st == "done" else None,
                     "contribution": act.get("contribution") if (act.get("at") or "").startswith(month) else None})
    done = [r for r in rows if r["status"] == "done" and r["endsInMonth"]]
    scores = [s for r in rows for s in r["scores"]]
    quads = [q for r in rows for q in r["quadrants"]]
    # contribution: aturan yang sama dengan /api/public-metrics (hasil aktual yang diisi pada bulan itu)
    contribution = sum((p.get("actual") or {}).get("contribution") or 0 for p in promos
                       if ((p.get("actual") or {}).get("at") or "").startswith(month))
    ach = _dk_mean([r["achievement"] for r in done])
    return {"rows": sorted(rows, key=lambda r: (r["periodStart"] or "", r["kode"] or "")),
            "promoActive": sum(1 for r in rows if r["status"] in ("running", "done")), "promoScheduled": sum(1 for r in rows if r["status"] == "approved"),
            "promoDone": len(done), "achievementPct": round(ach * 100, 1) if ach is not None else None,
            "contribution": contribution, "avgHealthScore": round(sum(scores) / len(scores)) if scores else None,
            "stars": quads.count("Star"), "marginTraps": quads.count("Margin Trap")}


def direksi_build(month: str) -> dict:
    promos = list(db.promos.find({}))
    profs = profiles_map()
    cur, prevm = direksi_month(month, promos, profs), _dk_prev(month)
    prev = direksi_month(prevm, promos, profs)
    is_current = month == today().strftime("%Y-%m")
    first, last = _dk_range(month)
    # angka "saat ini" hanya bermakna untuk bulan berjalan
    now = {"pendingApproval": None, "waitingActual": None, "unverifiedPlatforms": None}
    pend, wait, unver = [], [], []
    if is_current:
        pend = [p for p in promos if p.get("status") in ("review_finance", "review_head")]
        wait = [p for p in promos if effective_status(p)[1]]
        unver = [x for x in profs.values() if x.get("verified") is False]
        now = {"pendingApproval": len(pend), "waitingActual": len(wait), "unverifiedPlatforms": len(unver)}

    def M(key, label, unit, better, value, prv, agg="last", partial=False, note=None):
        return {"key": key, "label": label, "unit": unit, "agg": agg, "better": better, "value": value, "prev": prv,
                "target": None, "partial": bool(partial and is_current), "note": note}

    metrics = [
        M("promoActive", "Promo berjalan", "promo", "none", cur["promoActive"], prev["promoActive"], "sum", True),
        M("promoDone", "Promo selesai", "promo", "none", cur["promoDone"], prev["promoDone"], "sum", True),
        M("achievementPct", "Pencapaian target rata-rata", "%", "up", cur["achievementPct"], prev["achievementPct"], "avg",
          note="Rata-rata pencapaian promo yang selesai di bulan ini"),
        M("contribution", "Contribution aktual", "Rp", "up", cur["contribution"], prev["contribution"], "sum", True,
          note="Dari hasil aktual yang diisi pada bulan ini"),
        M("avgHealthScore", "Skor kesehatan promo", "skor", "up", cur["avgHealthScore"], prev["avgHealthScore"], "avg"),
        M("marginTraps", "Promo Margin Trap", "promo", "down", cur["marginTraps"], prev["marginTraps"], "sum", True),
        M("stars", "Promo Star", "promo", "up", cur["stars"], prev["stars"], "sum", True),
        M("pendingApproval", "Menunggu approval", "promo", "down", now["pendingApproval"], None),
        M("waitingActual", "Belum diisi hasil aktual", "promo", "down", now["waitingActual"], None),
        M("unverifiedPlatforms", "Biaya platform belum diverifikasi", "profil", "down", now["unverifiedPlatforms"], None),
    ]
    att = []
    for p in wait:
        att.append({"level": "bad", "title": f"{p.get('kode') or ''} {p.get('nama') or ''}".strip(),
                    "detail": f"Periode berakhir {p.get('periodEnd')}, hasil aktual belum diisi."})
    for r in cur["rows"]:
        if r["status"] in ("running", "approved") and r["gate"] == "HOLD":
            att.append({"level": "bad", "title": f"{r['kode'] or ''} {r['nama'] or ''}".strip(), "detail": "Activity Gate HOLD tetapi promo sudah disetujui / berjalan."})
        elif "Margin Trap" in r["quadrants"] and r["status"] != "done":
            att.append({"level": "warn", "title": f"{r['kode'] or ''} {r['nama'] or ''}".strip(), "detail": f"Kuadran Margin Trap di {r['platform']}: menarik bagi customer, margin tipis."})
        if r["status"] == "done" and r["endsInMonth"] and r["achievement"] is not None and r["achievement"] < 0.8:
            att.append({"level": "warn", "title": f"{r['kode'] or ''} {r['nama'] or ''}".strip(),
                        "detail": f"Pencapaian {round(r['achievement'] * 100)}% dari target (di bawah 80%)."})
    if pend:
        att.append({"level": "warn", "title": f"{len(pend)} promo menunggu approval",
                    "detail": ", ".join(f"{p.get('kode') or p.get('nama')}" for p in pend[:8]) + ("…" if len(pend) > 8 else "")})
    if unver:
        att.append({"level": "warn", "title": f"{len(unver)} profil biaya platform belum diverifikasi",
                    "detail": ", ".join(x.get("label") or "?" for x in unver[:8]) + ("…" if len(unver) > 8 else "")})
    att.sort(key=lambda a: a["level"] != "bad")
    # tren 6 bulan terakhir (bulan terpilih paling kanan)
    trend, m = [], month
    for _ in range(6):
        x = cur if m == month else prev if m == prevm else direksi_month(m, promos, profs)
        trend.append({"month": m, "promoActive": x["promoActive"], "promoDone": x["promoDone"], "achievementPct": x["achievementPct"],
                      "contribution": x["contribution"]})
        m = _dk_prev(m)
    trend.reverse()
    by_ch = []
    for ch, label in CH_NAMES.items():
        rs = [r for r in cur["rows"] if r["channelType"] == ch]
        if rs:
            a = _dk_mean([r["achievement"] for r in rs if r["status"] == "done" and r["endsInMonth"]])
            by_ch.append({"channel": label, "promos": len(rs), "running": sum(1 for r in rs if r["status"] == "running"),
                          "done": sum(1 for r in rs if r["status"] == "done"), "achievementPct": round(a * 100, 1) if a is not None else None,
                          "contribution": sum(r["contribution"] or 0 for r in rs),
                          "avgHealthScore": round(_dk_mean([s for r in rs for s in r["scores"]])) if any(r["scores"] for r in rs) else None})
    n = db.direksi_notes.find_one({"month": month}) or {}
    rows = [{k: v for k, v in r.items() if k not in ("quadrants", "scores", "id", "endsInMonth")} for r in cur["rows"]]
    return {"app": "promo", "month": month, "prevMonth": prevm, "isCurrent": is_current, "today": today().isoformat(),
            "period": {"from": first.isoformat(), "to": (min(last, today()) if is_current else last).isoformat(), "running": is_current},
            "metrics": metrics, "attention": att[:25], "attentionCount": len(att), "promos": rows, "scheduled": cur["promoScheduled"],
            "trend": trend, "byChannel": by_ch,
            "notes": {**{f: n.get(f, "") for f in DIREKSI_NOTE_FIELDS}, "updatedAt": n.get("updatedAt"), "updatedBy": n.get("updatedBy")}}


@app.get("/api/direksi/report")
def direksi_report(month: str = "", user=Depends(require("head"))):
    return {**direksi_build(_dk_month(month or None)), "canEdit": True}


@app.put("/api/direksi/notes")
def direksi_notes(body: dict, month: str = "", user=Depends(require("head"))):
    month = _dk_month(month or None)
    old = db.direksi_notes.find_one({"month": month}) or {}
    data = {}
    for f in DIREKSI_NOTE_FIELDS:
        v = body.get(f, old.get(f, ""))
        if not isinstance(v, str) or len(v) > 4000:
            err(422, "Catatan maksimal 4.000 karakter per kolom.")
        data[f] = v.strip()
    meta = {"updatedAt": now_iso(), "updatedBy": user.get("name")}
    db.direksi_notes.update_one({"month": month}, {"$set": {"month": month, **data, **meta}}, upsert=True)
    audit(user, "settings", "Mengubah catatan Report Direksi", month)
    return {**data, **meta}


@app.get("/api/public-metrics/direksi")
def public_direksi(month: str = "", to: str = "", x_api_key: str = Header(default="")):
    """Bentuk standar semua app crkgroup.app. `month`, atau `to` (tanggal) untuk bulan yang memuatnya."""
    if not x_api_key or not hmac.compare_digest(x_api_key, METRICS_API_KEY):
        err(401, "API key tidak valid.")
    r = direksi_build(_dk_month(month or to[:7] or None))
    pf, pl = _dk_range(r["prevMonth"])
    return {"app": "promo", "granularity": "month", "period": r["period"], "prev": {"from": pf.isoformat(), "to": pl.isoformat()},
            "metrics": r["metrics"], "attention": r["attention"], "notes": r["notes"], "asOf": now_iso()}


# ---------------------------------------------------------------------------
# musim hujan: asumsi jam hujan, perkiraan dampak, dan promo per jendela jam
# ---------------------------------------------------------------------------
RAIN_DEFAULT = {"start": "2026-12-01", "end": "2027-02-28", "openFrom": 11, "rainFrom": 15, "rainTo": 21,
                "sharePct": 50, "rainDayPct": 75, "dropPct": 40, "dryHourSharePct": 30,
                "upsizeOffRp": 2000, "bundleOffRp": 3000, "frozenOffRp": 6000}
RAIN_LIMITS = {"openFrom": (0, 23), "rainFrom": (1, 23), "rainTo": (2, 24), "sharePct": (0, 100), "rainDayPct": (0, 100), "dropPct": (0, 100),
               "dryHourSharePct": (1, 100), "upsizeOffRp": (0, 20000), "bundleOffRp": (0, 50000), "frozenOffRp": (0, 100000)}
RAIN_NAMES = {"start": "Mulai musim", "end": "Selesai musim", "openFrom": "Jam buka", "rainFrom": "Jam hujan mulai", "rainTo": "Jam hujan selesai",
              "sharePct": "Porsi penjualan di jam hujan", "rainDayPct": "Peluang hari hujan", "dropPct": "Penurunan saat hujan",
              "dryHourSharePct": "Porsi penjualan jam kering", "upsizeOffRp": "Hemat naik porsi", "bundleOffRp": "Hemat paket keju",
              "frozenOffRp": "Hemat paket Frozen"}


def rain_cfg(s: dict) -> dict:
    cfg = {**RAIN_DEFAULT, **{k: v for k, v in (s.get("rain") or {}).items() if k in RAIN_DEFAULT}}
    cfg["custom"] = bool(s.get("rain"))
    cfg["follow"] = bool(s.get("rainFollow", True))
    cfg["updatedBy"], cfg["updatedAt"] = (s.get("rainMeta") or {}).get("by"), (s.get("rainMeta") or {}).get("at")
    return cfg


def hh(h) -> str:
    return f"{int(h):02d}.00"


def rain_season(cfg: dict):
    a, b = date.fromisoformat(cfg["start"]), date.fromisoformat(cfg["end"])
    t = today()
    left = max(0, (b - max(a, t)).days + 1) if t <= b else 0
    return a, b, {"start": a.isoformat(), "end": b.isoformat(), "days": (b - a).days + 1, "daysLeft": left,
                  "status": "belum" if t < a else "lewat" if t > b else "berjalan",
                  "rainHours": f"{hh(cfg['rainFrom'])}–{hh(cfg['rainTo'])}", "dryHours": f"{hh(cfg['openFrom'])}–{hh(cfg['rainFrom'])}"}


def rain_impact(cfg: dict, s: dict, season: dict) -> dict:
    """Perkiraan sederhana: porsi penjualan di jam hujan × peluang hari hujan × penurunan saat hujan."""
    loss = cfg["sharePct"] / 100 * cfg["rainDayPct"] / 100 * cfg["dropPct"] / 100
    rows = []
    for prof in profiles_map().values():
        if prof.get("channelType") != "offline" or prof.get("productChannel") != "gerobak":
            continue
        for a in AREA_NAMES:
            b = baseline_for(s, prof["id"], a) or {}
            try:
                daily = float(b.get("outlets") or 0) * float(b.get("openRate") or 100) / 100 * float(b.get("trxPerOutletDay") or 0) * float(b.get("aovNormal") or 0)
            except (TypeError, ValueError):
                daily = 0
            if daily > 0:
                rows.append({"platformProfileId": prof["id"], "platformLabel": prof["label"], "area": a, "areaLabel": AREA_NAMES[a],
                             "dailyRevenue": E.r(daily), "lossPerDay": E.r(daily * loss), "lossSeason": E.r(daily * loss * season["days"]),
                             "lossLeft": E.r(daily * loss * season["daysLeft"])})
    return {"lossPct": round(loss * 100, 2), "rows": rows, "dailyRevenue": sum(r["dailyRevenue"] for r in rows),
            "lossPerDay": sum(r["lossPerDay"] for r in rows), "lossSeason": sum(r["lossSeason"] for r in rows),
            "lossLeft": sum(r["lossLeft"] for r in rows)}


def _rain_find(P: dict, kategori: str, word: str = "", porsi: str | None = None) -> list:
    return [p for p in P.values() if p.get("active", True) and p.get("kategori") == kategori and word in p.get("nama", "").lower()
            and (porsi is None or p.get("porsi") == porsi)]


def _rain_option(promo: dict, prof: dict, area: str, s: dict, P: dict, a: date, b: date, rows: list, hist: list, label: str) -> dict | None:
    """Hitung satu usulan dengan mesin yang sama dengan kalkulator, lalu cari tanggal mulai yang tidak bentrok."""
    promo = {**promo, "platformProfileId": prof["id"], "areas": [area]}
    prods = {i["productId"] for i in promo["items"]}
    start = max(today() + timedelta(days=1), a)
    dur = 14
    live = sorted((r for r in rows if r["effectiveStatus"] in ("approved", "running") and r["platformProfileId"] == prof["id"]
                   and area in r["areas"] and prods & set(r["products"])), key=lambda r: r["periodStart"])
    clashes, moved = [], True
    while moved and start <= b:
        moved = False
        for r in live:
            if r["periodEnd"] >= start.isoformat() and r["periodStart"] <= (start + timedelta(days=dur - 1)).isoformat():
                if r["nama"] not in [x["nama"] for x in clashes]:
                    clashes.append({"nama": r["nama"], "periodEnd": r["periodEnd"]})
                start = date.fromisoformat(r["periodEnd"]) + timedelta(days=1)
                moved = True
    late = start > b
    if late:
        start = max(today() + timedelta(days=1), a)
    promo["periodStart"], promo["periodEnd"] = start.isoformat(), min(b, start + timedelta(days=27)).isoformat() if not late else (start + timedelta(days=13)).isoformat()
    pf = {**prof, "_asOf": promo["periodStart"]}
    try:
        o = E.run(promo, P, pf, area, s, baseline_for(s, prof["id"], area), hist)
    except E.CalcError:
        return None
    adv = advice_for(promo, o, prof.get("channelType"))
    if not late and adv.get("rec"):
        promo["periodEnd"] = min(b, start + timedelta(days=int(adv["rec"]) - 1)).isoformat()
    u = o["unit"]
    floor = E.floor_pct(prof, {**E.DEFAULT_SETTINGS, **s})
    return {"label": label, "platformProfileId": prof["id"], "platformLabel": prof["label"], "channelType": prof.get("channelType"),
            "verified": bool(prof.get("verified")), "listPrice": u["listPrice"], "customerPays": u["customerPays"],
            "discountTotal": u["discountTotal"], "discountPct": u["discountPct"], "cm": u["cm"], "cmPct": u["cmPct"], "hpp": u["hpp"],
            "floorPct": floor, "ok": u["cm"] > 0 and u["cmPct"] * 100 >= floor, "health": o["health"]["label"], "gate": o["gate"]["status"],
            "periodStart": promo["periodStart"], "periodEnd": promo["periodEnd"], "clashes": clashes, "late": late, "promo": promo}


def rain_plays(area: str, s: dict, cfg: dict) -> list:
    P = products_map()
    profs = {p["id"]: p for p in profiles_map().values() if not p.get("label", "").endswith("(lama)")}
    off = [p for p in profs.values() if p.get("channelType") == "offline"]
    food = [p for p in profs.values() if p.get("channelType") == "online_food"]
    a, b, season = rain_season(cfg)
    rows, hist = promo_rows(), history_list()
    dry, wet = season["dryHours"], season["rainHours"]
    opt = lambda promo, prof, label: _rain_option(promo, prof, area, s, P, a, b, rows, hist, label)
    sold = lambda prof, *ps: all(E.sells_on(p, prof) and E.list_price(p, prof, area) for p in ps)
    plays = []

    # A. Sebelum Hujan: naik ke porsi besar di jam kering
    A = []
    for big in sorted(_rain_find(P, "reguler", porsi="besar"), key=lambda p: ("mozza" not in p["nama"].lower(), p["nama"])):
        stem = big["nama"].lower().replace("besar", "").strip()
        small = next((p for p in _rain_find(P, "reguler", porsi="kecil") if p["nama"].lower().replace("kecil", "").strip() == stem), None)
        for prof in off:
            if not sold(prof, big):
                continue
            lp = E.list_price(big, prof, area)
            offrp = min(int(cfg["upsizeOffRp"]), lp - 1)
            if offrp <= 0:
                continue
            o = opt({"nama": f"Sebelum Hujan – {big['nama']}", "objective": "jam_sepi", "objective2": "aov", "mechanism": "happy_hour",
                     "items": [{"productId": big["id"], "qty": 1}],
                     "params": {"discountPct": round(offrp / lp * 100, 4), "hourShare": cfg["dryHourSharePct"]},
                     "description": f"Berlaku pukul {dry}, sebelum jam hujan. Hemat {E.rp(offrp)} untuk porsi besar."}, prof, big["nama"])
            if not o:
                continue
            normal = E.price_point(prof, big["hpp"], lp, 1)["cm"]
            if small and sold(prof, small):
                sm = E.price_point(prof, small["hpp"], E.list_price(small, prof, area), 1)["cm"]
                gain, lost = o["cm"] - sm, normal - o["cm"]
                o["upsell"] = {"smallName": small["nama"], "smallCm": sm, "gain": gain, "lostPerExisting": lost,
                               "breakeven": round(lost / gain, 2) if gain > 0 else None}
                if sm <= 0:
                    o["note"] = f"{small['nama']} sudah rugi di harga normal, jadi naik porsi justru memperbaiki margin."
            A.append(o)
    plays.append({"key": "sebelum_hujan", "title": "Sebelum Hujan", "window": "kering", "hours": dry, "mechanism": "Happy hour naik porsi",
                  "why": f"Jam {dry} belum hujan dan traffic gerobak masih normal. Pembeli porsi kecil diajak naik ke porsi besar supaya nilai transaksi terkumpul sebelum sore.",
                  "check": "Promo ini impas kalau jumlah pembeli yang naik porsi minimal sebesar angka impas untuk tiap 1 pembeli porsi besar lama di jam itu.",
                  "options": A})

    # B. Paket Ngeju Jam Hujan: paket hangat di jam hujan
    B = []
    kuah = (_rain_find(P, "kuah_keju", "mozza") or _rain_find(P, "kuah_keju"))[:1]
    bigm = (_rain_find(P, "reguler", "mozza", "besar") or _rain_find(P, "reguler", porsi="besar"))[:1]
    dhp = sorted(_rain_find(P, "minuman", "da hong pao"), key=lambda p: p.get("hpp") or 0)[:1]
    combos = [(bigm + kuah, "Paket Ngeju Jam Hujan")] if kuah and bigm else []
    if kuah and dhp:
        combos.append((kuah + dhp, "Paket Ngeju + Da Hong Pao"))
    for items, nama in combos:
        for prof in off:
            if not sold(prof, *items):
                continue
            tot = sum(E.list_price(p, prof, area) for p in items)
            price = tot - int(cfg["bundleOffRp"])
            if price <= 0 or price >= tot:
                continue
            o = opt({"nama": nama, "objective": "aov", "objective2": "jam_sepi", "mechanism": "bundle",
                     "items": [{"productId": p["id"], "qty": 1} for p in items], "params": {"packagePrice": price},
                     "description": f"Berlaku pukul {wet} (jam hujan). Paket hangat: {' + '.join(p['nama'] for p in items)}."},
                    prof, " + ".join(p["nama"] for p in items))
            if o:
                B.append(o)
    plays.append({"key": "paket_ngeju", "title": "Paket Ngeju Jam Hujan", "window": "hujan", "hours": wet, "mechanism": "Bundle / paket",
                  "why": f"Pembeli yang tetap datang pukul {wet} lebih sedikit, jadi yang dikejar adalah nilai per transaksi dengan menu hangat berbasis keju.",
                  "check": "Jual sebagai paket, bukan potongan per item, supaya harga satuan tidak ikut turun.", "options": B})

    # C. Stok Hujan: Frozen untuk stok di rumah
    C = []
    fz = (_rain_find(P, "frozen", "mozza") or _rain_find(P, "frozen"))[:3]
    if len(fz) == 3:
        for prof in off:
            if not sold(prof, *fz):
                continue
            tot = sum(E.list_price(p, prof, area) for p in fz)
            price = tot - int(cfg["frozenOffRp"])
            if price <= 0 or price >= tot:
                continue
            o = opt({"nama": "Stok Hujan – 3 Pack Frozen", "objective": "aov", "mechanism": "bundle",
                     "items": [{"productId": p["id"], "qty": 1} for p in fz], "params": {"packagePrice": price},
                     "description": "Berlaku sepanjang jam buka selama musim hujan. Tiga pack Frozen untuk stok di rumah."},
                    prof, "3 pack Frozen (" + ", ".join(p["nama"].replace("Frozen ", "") for p in fz) + ")")
            if o:
                C.append(o)
    plays.append({"key": "stok_hujan", "title": "Stok Hujan", "window": "sepanjang", "hours": "Sepanjang jam buka", "mechanism": "Bundle / paket",
                  "why": "Saat hujan orang malas keluar. Frozen dijual sebagai stok di rumah, dibeli sekali waktu cuaca masih cerah.",
                  "check": "Hanya di channel yang menjual Frozen.", "options": C})

    # D. Online food: menu paket di harga normal, tanpa diskon dari kantong sendiri
    D = []
    if kuah and bigm:
        for prof in food:
            if not sold(prof, kuah[0], bigm[0]):
                continue
            items = [{"productId": kuah[0]["id"], "qty": 2}, {"productId": bigm[0]["id"], "qty": 1}]
            tot = 2 * E.list_price(kuah[0], prof, area) + E.list_price(bigm[0], prof, area)
            o = opt({"nama": "Paket Hujan (harga normal)", "objective": "online", "mechanism": "bundle", "items": items,
                     "params": {"packagePrice": tot}, "description": f"Menu paket di harga normal untuk jam hujan {wet}. Bukan promo."},
                    prof, f"2 {kuah[0]['nama']} + {bigm[0]['nama']}")
            if not o:
                continue
            d10 = opt({"nama": "Paket Hujan diskon 10%", "objective": "online", "mechanism": "diskon_persen", "items": items,
                       "params": {"discountPct": 10}}, prof, "")
            o["withDiscount10"] = {"customerPays": d10["customerPays"], "cm": d10["cm"], "cmPct": d10["cmPct"], "ok": d10["ok"]} if d10 else None
            o.pop("promo")
            D.append(o)
    plays.append({"key": "paket_hujan_online", "title": "Paket Hujan di online food", "window": "hujan", "hours": wet, "mechanism": "Menu paket, tanpa diskon",
                  "menuOnly": True,
                  "why": "Order ojol untuk camilan hangat biasanya naik saat hujan, jadi permintaan sudah datang tanpa diskon. Margin online food tipis karena komisi platform.",
                  "check": "Pasang sebagai menu paket di harga normal. Diskon hanya kalau dibiayai platform (co-funding).", "options": D})
    return plays


@app.get("/api/rain")
def get_rain(area: str = "bandung", user=Depends(no_viewer)):
    """Musim hujan: asumsi, perkiraan dampak ke gerobak, dan usulan promo per jendela jam (dihitung dari HPP dan harga terkini)."""
    s = get_settings()
    area = area if area in AREA_NAMES else "bandung"
    base = rain_cfg(s)
    if base["follow"]:
        try:
            wx_view(base)          # perbarui catatan prakiraan (pakai cache 60 menit)
        except Exception as e:  # pragma: no cover
            log.warning("Prakiraan untuk jam hujan gagal: %s", e)
    cfg = rain_effective(base, area)
    _, _, season = rain_season(cfg)
    plays = rain_plays(area, s, cfg)
    n = sum(1 for p in plays if not p.get("menuOnly") for o in p["options"] if o["ok"])
    return {"config": cfg, "defaults": RAIN_DEFAULT, "season": season, "impact": rain_impact(cfg, s, season), "area": area,
            "areaLabel": AREA_NAMES[area], "plays": plays, "okCount": n,
            "canEdit": bool(user.get("isAdmin") or user.get("perm") == "head"),
            "notes": [("Jam hujan mengikuti prakiraan cuaca (median hari hujan 30 hari terakhir). Bulan musim hujan tetap asumsi."
                       if cfg["rainSource"] == "prakiraan" else "Jam dan bulan hujan adalah asumsi, bukan data cuaca."),
                      "Porsi penjualan di jam hujan, peluang hari hujan, dan penurunan saat hujan belum diukur dari POS. Ganti dengan data penjualan per jam bila sudah ada.",
                      "Semua usulan baru dihitung marginnya. Tetap lewat pengajuan dan Activity Gate sebelum jalan."]}


@app.put("/api/rain")
def put_rain(body: dict, user=Depends(require("head"))):
    s = get_settings()
    cur = rain_cfg(s)
    if body.get("reset"):
        db.settings.update_one({"_id": "main"}, {"$unset": {"rain": "", "rainMeta": "", "rainFollow": ""}})
        audit(user, "settings", "Mengembalikan asumsi musim hujan ke bawaan")
        return get_rain(body.get("area") or "bandung", user)
    new = {k: cur[k] for k in RAIN_DEFAULT}
    for k, (lo, hi) in RAIN_LIMITS.items():
        if k in body and body[k] not in (None, ""):
            try:
                v = float(body[k])
            except (TypeError, ValueError):
                err(400, f"{RAIN_NAMES[k]}: angka tidak valid.")
            if not lo <= v <= hi:
                err(400, f"{RAIN_NAMES[k]} harus di antara {lo} dan {hi}.")
            new[k] = int(v) if v == int(v) else v
    for k in ("start", "end"):
        if body.get(k):
            try:
                new[k] = date.fromisoformat(str(body[k])).isoformat()
            except ValueError:
                err(400, f"{RAIN_NAMES[k]}: format tanggal harus YYYY-MM-DD.")
    if new["end"] < new["start"]:
        err(400, "Tanggal selesai musim harus setelah tanggal mulai.")
    if (date.fromisoformat(new["end"]) - date.fromisoformat(new["start"])).days > 366:
        err(400, "Musim hujan maksimal 1 tahun.")
    if not new["openFrom"] < new["rainFrom"] < new["rainTo"]:
        err(400, "Urutan jam harus: jam buka, lalu jam hujan mulai, lalu jam hujan selesai.")
    ch = [f"{RAIN_NAMES[k]} {cur[k]} → {new[k]}" for k in RAIN_DEFAULT if cur[k] != new[k]]
    if "follow" in body and bool(body["follow"]) != cur["follow"]:
        db.settings.update_one({"_id": "main"}, {"$set": {"rainFollow": bool(body["follow"])}})
        audit(user, "settings", "Jam hujan " + ("mengikuti prakiraan cuaca" if body["follow"] else "memakai asumsi manual"))
    if ch:
        db.settings.update_one({"_id": "main"}, {"$set": {"rain": new, "rainMeta": {"by": user.get("name"), "at": now_iso()}}})
        audit(user, "settings", "Mengubah asumsi musim hujan", "", "; ".join(ch))
    return get_rain(body.get("area") or "bandung", user)


def bot_rain(ctx: dict, user: dict) -> dict:
    back = [{"label": "Promo apa yang cocok?", "set": {"intent": "what"}}, {"label": "Kapan waktu terbaiknya?", "set": {"intent": "when"}}]
    if is_viewer(user):
        return {"context": ctx, "reply": "Usulan promo musim hujan memuat angka margin, jadi hanya untuk tim yang menghitung promo.", "chips": back[1:]}
    area = next((x for x in (ctx.get("areas") or []) if x in AREA_NAMES), "bandung")
    r = get_rain(area, user)
    se, im = r["season"], r["impact"]
    src = "menurut prakiraan" if r["config"]["rainSource"] == "prakiraan" else "asumsi"
    lines = [f"Musim hujan {T.fmt_range(date.fromisoformat(se['start']), date.fromisoformat(se['end']))}, hujan pukul {se['rainHours']} ({src}). "
             f"Dengan asumsi sekarang, penjualan gerobak turun sekitar **{im['lossPct']:g}%**"
             + (f" (±{E.rp(im['lossPerDay'])} per hari)." if im["lossPerDay"] else ".")]
    for p in r["plays"]:
        ok = [o for o in p["options"] if o["ok"]] if not p.get("menuOnly") else p["options"]
        if not ok:
            continue
        o = ok[0]
        lines.append(f"**{p['title']}** ({p['hours']}): {o['label']} {E.rp(o['customerPays'])}, CM {E.rp(o['cm'])} ({o['cmPct'] * 100:.1f}%)"
                     + (" — tanpa diskon." if p.get("menuOnly") else "."))
    try:
        w = wx_view(rain_cfg(get_settings()))
        ad = w["areas"][area]["days"]
        if w["points"]:
            tx = []
            for d_, lbl in zip(ad[:2], ("Hari ini", "Besok")):
                tx.append(f"{lbl}: hujan sekitar {d_['window']} ({d_['rainyPoints']} dari {d_['points']} titik)" if d_["rainy"]
                          else f"{lbl}: jam buka diprakirakan kering")
            lines.insert(1, "Prakiraan cuaca " + r["areaLabel"] + " — " + "; ".join(tx) + ".")
    except Exception:
        pass
    lines.append(f"Angka untuk {r['areaLabel']}. Jam dan besar dampak hujan masih asumsi, belum dari data POS.")
    return {"context": ctx, "reply": "\n\n".join(lines), "link": {"to": "/hujan", "label": "Buka Musim hujan"}, "chips": back}


# ---------------------------------------------------------------------------
# log aktivitas: login, logout, login gagal, halaman yang dibuka
# ---------------------------------------------------------------------------
ACT_TYPES = {"login": "Login", "login_gagal": "Login gagal", "logout": "Logout", "aktivasi": "Aktivasi akun", "halaman": "Buka halaman"}
ACT_KEEP_DAYS = int(os.getenv("ACTIVITY_KEEP_DAYS", "180"))
ACT_PAGE_GAP_MIN = 30          # halaman yang sama oleh orang yang sama dicatat sekali per 30 menit
PAGE_NAMES = {"/": "Beranda", "/hitung": "Kalkulator", "/kalender": "Kalender", "/rekomendasi": "Rekomendasi", "/library": "Library",
              "/promo": "Detail promo", "/asisten": "Asisten promo", "/performa": "Performa promo", "/direksi": "Report Direksi",
              "/belajar": "Data belajar", "/produk": "Produk & HPP", "/harga": "Harga jual sehat", "/platform": "Platform & Biaya",
              "/riwayat": "Riwayat perubahan", "/aktivitas": "Log aktivitas", "/settings": "Settings", "/rencana": "Rencana 3 bulan",
              "/hujan": "Musim hujan", "/update": "Yang baru"}


def device_of(request: Request | None) -> str:
    ua = (request.headers.get("user-agent", "") if request else "").lower()
    if not ua:
        return ""
    kind = "Tablet" if "ipad" in ua or ("android" in ua and "mobile" not in ua) else "HP" if ("mobile" in ua or "iphone" in ua or "android" in ua) else "Komputer"
    br = next((n for k, n in (("edg/", "Edge"), ("samsungbrowser", "Samsung Internet"), ("chrome", "Chrome"), ("crios", "Chrome"),
                              ("firefox", "Firefox"), ("safari", "Safari")) if k in ua), "Browser lain")
    return f"{kind} · {br}"


def activity(member: dict | None, typ: str, request: Request | None = None, page: str = "", detail: str = "", name: str = ""):
    """Tidak pernah menggagalkan aksi utamanya."""
    try:
        m = member or {}
        db.activity.insert_one({"id": secrets.token_hex(6), "at": now_iso(), "byId": m.get("id"), "byName": m.get("name") or name or "?",
                                "role": ROLES.get(m.get("role"), "") if m else "", "type": typ, "page": page[:40],
                                "pageLabel": PAGE_NAMES.get(page, page)[:60] if page else "", "detail": detail[:200],
                                "device": device_of(request), "ip": client_ip(request) if request else ""})
        if m.get("id") and typ in ("login", "aktivasi"):
            db.members.update_one({"id": m["id"]}, {"$set": {"lastLoginAt": now_iso(), "lastSeenAt": now_iso()}})
        elif m.get("id") and typ == "halaman":
            db.members.update_one({"id": m["id"]}, {"$set": {"lastSeenAt": now_iso()}})
    except Exception as e:  # pragma: no cover
        log.warning("Gagal mencatat aktivitas: %s", e)


def prune_activity():
    try:
        cut = (datetime.now(timezone.utc) - timedelta(days=ACT_KEEP_DAYS)).isoformat()
        db.activity.delete_many({"at": {"$lt": cut}})
    except Exception:  # pragma: no cover
        pass


@app.post("/api/activity/page")
def act_page(body: dict, request: Request, user=Depends(current_user)):
    page = "/" + str(body.get("page") or "").strip("/").split("/")[0][:30]
    if page not in PAGE_NAMES:
        return {"ok": False}
    since = (datetime.now(timezone.utc) - timedelta(minutes=ACT_PAGE_GAP_MIN)).isoformat()
    if not db.activity.find_one({"byId": user["id"], "type": "halaman", "page": page, "at": {"$gte": since}}):
        activity(user, "halaman", request, page)
    else:
        db.members.update_one({"id": user["id"]}, {"$set": {"lastSeenAt": now_iso()}})
    return {"ok": True}


@app.get("/api/activity")
def list_activity(by: str = "", type: str = "", date_from: str = "", date_to: str = "", limit: int = 200,
                  user=Depends(require("head", "data"))):
    """Log aktivitas: siapa login, kapan, dari perangkat apa, dan halaman yang dibuka. Untuk Marketing Manager dan Data & Tech."""
    def wib_day(ymd, end=False):
        d = date.fromisoformat(ymd)
        t = datetime(d.year, d.month, d.day, tzinfo=WIB) + (timedelta(days=1) if end else timedelta())
        return t.astimezone(timezone.utc).isoformat()
    q = {}
    if by:
        q["byId"] = by
    if type in ACT_TYPES:
        q["type"] = type
    try:
        rng = {}
        if date_from:
            rng["$gte"] = wib_day(date_from)
        if date_to:
            rng["$lt"] = wib_day(date_to, True)
        if rng:
            q["at"] = rng
    except ValueError:
        err(400, "Format tanggal harus YYYY-MM-DD.")
    all_rows = clean(list(db.activity.find(q).sort("at", -1)))
    is_head = user.get("isAdmin") or user.get("perm") == "head"
    for r in all_rows:
        t = datetime.fromisoformat(r["at"]).astimezone(WIB)
        r["tanggal"], r["jam"] = t.strftime("%Y-%m-%d"), t.strftime("%H:%M:%S")
        r["typeLabel"] = ACT_TYPES.get(r["type"], r["type"])
        if not is_head:
            r.pop("ip", None)
    # rekap per orang (dalam filter tanggal, tanpa filter jenis)
    q2 = {k: v for k, v in q.items() if k != "type"}
    per = {}
    for r in db.activity.find(q2):
        if not r.get("byId"):
            continue
        x = per.setdefault(r["byId"], {"logins": 0, "fails": 0, "pages": {}, "days": set()})
        x["days"].add(datetime.fromisoformat(r["at"]).astimezone(WIB).strftime("%Y-%m-%d"))
        if r["type"] in ("login", "aktivasi"):
            x["logins"] += 1
        elif r["type"] == "login_gagal":
            x["fails"] += 1
        elif r["type"] == "halaman":
            x["pages"][r.get("pageLabel") or r.get("page")] = x["pages"].get(r.get("pageLabel") or r.get("page"), 0) + 1
    people = []
    for m in db.members.find({"hidden": {"$ne": True}, "status": {"$nin": ["rejected"]}}):
        x = per.get(m["id"], {"logins": 0, "fails": 0, "pages": {}, "days": set()})
        top = sorted(x["pages"].items(), key=lambda kv: -kv[1])[:3]
        people.append({"id": m["id"], "name": m["name"], "role": ROLES.get(m.get("role"), ""), "status": m.get("status", "approved"),
                       "lastLoginAt": m.get("lastLoginAt"), "lastSeenAt": m.get("lastSeenAt"), "logins": x["logins"], "fails": x["fails"],
                       "activeDays": len(x["days"]), "topPages": [{"page": k, "n": v} for k, v in top]})
    people.sort(key=lambda p: (p["lastSeenAt"] or "", p["name"]), reverse=True)
    return {"rows": all_rows[:max(1, min(int(limit), 2000))], "total": len(all_rows), "types": ACT_TYPES, "people": people,
            "keepDays": ACT_KEEP_DAYS, "showIp": bool(is_head)}


# ---------------------------------------------------------------------------
# pembaruan fitur ("Yang baru"): tampil sekali setelah login sampai ditandai sudah dibaca
# ---------------------------------------------------------------------------
# id = tanggal-urut. Terbaru di atas. `only` = perm yang melihat (kosong = semua), `hide` = perm yang tidak melihat.
UPDATES = [
    {"id": "2026-12-12-2", "date": "2026-12-12", "title": "Yang baru & log aktivitas",
     "text": "Setiap login, fitur baru yang belum Anda lihat muncul di sini. Marketing Manager dan Data & Tech bisa melihat siapa login, kapan, dari perangkat apa, dan halaman yang dibuka.",
     "to": "/aktivitas", "only": ["head", "data"]},
    {"id": "2026-12-12-3", "date": "2026-12-12", "title": "Yang baru",
     "text": "Setiap login, fitur baru yang belum Anda lihat muncul di sini. Daftar lengkapnya ada di menu Lainnya → Yang baru.",
     "to": "/update", "hide": ["head", "data"]},
    {"id": "2026-12-12-7", "date": "2026-12-12", "title": "Asumsi dampak hujan diperbarui",
     "text": "Dari analisa sales 5–11 Des: hari hujan menurunkan sales gerobak sekitar 20%, dan hujan turun di ±75% hari. Asumsi Musim hujan sekarang: penurunan saat hujan 40%, peluang hari hujan 75%. Perkiraan dampak musim naik dari 7,5% ke 15%.",
     "to": "/hujan", "hide": ["viewer"]},
    {"id": "2026-12-12-6", "date": "2026-12-12", "title": "Jam hujan mengikuti prakiraan",
     "text": "Jam hujan di Musim hujan tidak lagi tetap 15.00–21.00. Jam mulai dan selesai diambil dari median hari hujan menurut prakiraan per area, dan jam promo Sebelum Hujan dan Paket Ngeju ikut menyesuaikan. Asumsi manual tetap jadi cadangan dan bisa dipakai lagi lewat Ubah asumsi.",
     "to": "/hujan", "hide": ["viewer"]},
    {"id": "2026-12-12-5", "date": "2026-12-12", "title": "Prakiraan hujan nyata (uji coba)",
     "text": "Halaman Musim hujan dan Beranda sekarang menampilkan prakiraan hujan per jam 3 hari ke depan dari 6 titik di Bandung Raya dan 9 titik di Jabodetabek, plus tanda kapan Paket Ngeju sebaiknya dijalankan. Sumber: Open-Meteo, masih uji coba.",
     "to": "/hujan"},
    {"id": "2026-12-12-4", "date": "2026-12-12", "title": "HPP November 2026 (proporsional)",
     "text": "HPP cimol reguler, Mix, Kuah Keju Mozza, dan Frozen sekarang memakai HPP November proporsional dari Finance (termasuk biaya outlet, bumbu, dan logistik). Harga jual tidak berubah. Cek ulang margin di Produk & HPP dan Harga jual sehat.",
     "to": "/produk", "hide": ["viewer"]},
    {"id": "2026-12-12-1", "date": "2026-12-12", "title": "Musim hujan",
     "text": "Asumsi jam hujan (15.00–21.00), perkiraan dampaknya ke gerobak, dan usulan promo per jendela jam: Sebelum Hujan, Paket Ngeju Jam Hujan, Stok Hujan, dan Paket Hujan online food. Usulan bisa langsung disimpan sebagai draft.",
     "to": "/hujan", "hide": ["viewer"]},
    {"id": "2026-12-10-1", "date": "2026-12-10", "title": "Report Direksi",
     "text": "Ringkasan bulanan promo dalam bentuk slide, dengan catatan meeting.", "to": "/direksi", "only": ["head"]},
    {"id": "2026-12-08-1", "date": "2026-12-08", "title": "HPP Oktober 2026",
     "text": "HPP cimol reguler dan Frozen sudah memakai file HPP Oktober dari Finance. Semua margin dan rekomendasi mengikuti HPP baru.",
     "to": "/produk", "hide": ["viewer"]},
    {"id": "2026-11-23-1", "date": "2026-11-23", "title": "Role Data & Tech Manager",
     "text": "Satu kursi untuk Data & Tech Manager: bisa melihat HPP, Riwayat, backup, dan data belajar.", "to": "/settings", "only": ["head"]},
    {"id": "2026-11-19-1", "date": "2026-11-19", "title": "Harga jual sehat",
     "text": "Cek harga jual normal (tanpa promo) per channel: harga impas, harga minimum sehat, dan harga target.",
     "to": "/harga", "hide": ["viewer"]},
    {"id": "2026-11-17-1", "date": "2026-11-17", "title": "Performa promo",
     "text": "Halaman performa dari hasil promo yang sudah diinput: pencapaian, kontribusi, dan promo terbaik.", "to": "/performa"},
    {"id": "2026-11-16-1", "date": "2026-11-16", "title": "Rencana promo 3 bulan",
     "text": "Usulan promo per channel dan area untuk 3 bulan ke depan, tanpa bentrok dan dengan jeda 14 hari untuk produk yang sama.",
     "to": "/rencana", "hide": ["viewer"]},
    {"id": "2026-11-16-2", "date": "2026-11-16", "title": "Review harga oleh Finance / Cost Control",
     "text": "Promo diajukan ke Finance / Cost Control untuk direview dan disetujui harganya sebelum jalan.", "to": "/library"},
]
UPDATES_FIRST = 5          # akun yang belum pernah membuka "Yang baru" melihat 5 terbaru


def update_list(user: dict) -> list:
    perm = "head" if user.get("isAdmin") else user.get("perm")
    custom = [{**clean(u), "custom": True} for u in db.updates.find({})]
    items = [u for u in UPDATES + custom
             if (not u.get("only") or perm in u["only"]) and perm not in (u.get("hide") or [])]
    return sorted(items, key=lambda u: (u["date"], u["id"]), reverse=True)


def updates_for(user: dict) -> dict:
    items = update_list(user)
    m = db.members.find_one({"id": user.get("id")}) or {}
    seen = set(m.get("updatesSeen") or [])
    if "updatesSeen" not in m:
        unseen = items[:UPDATES_FIRST]
    else:
        unseen = [u for u in items if u["id"] not in seen]
    return {"unseen": unseen, "count": len(unseen)}


@app.get("/api/updates")
def get_updates(user=Depends(current_user)):
    return {"items": update_list(user), **updates_for(user),
            "canPost": bool(user.get("isAdmin") or user.get("perm") == "head")}


@app.post("/api/updates/seen")
def seen_updates(user=Depends(current_user)):
    ids = [u["id"] for u in update_list(user)]
    db.members.update_one({"id": user["id"]}, {"$set": {"updatesSeen": ids, "updatesSeenAt": now_iso()}})
    return {"ok": True, "count": 0}


@app.post("/api/updates")
def post_update(body: dict, user=Depends(require("head"))):
    """Pengumuman dari Marketing Manager, tampil di 'Yang baru' semua orang saat login berikutnya."""
    title = (body.get("title") or "").strip()
    text = (body.get("text") or "").strip()
    if not title or not text:
        err(400, "Isi judul dan isi pengumuman.")
    if len(title) > 80 or len(text) > 600:
        err(400, "Judul maksimal 80 karakter, isi maksimal 600 karakter.")
    to = body.get("to") if body.get("to") in PAGE_NAMES else None
    roles = [r for r in (body.get("only") or []) if r in ("head", "planner", "channel_pic", "finance", "data", "viewer")]
    d = today().isoformat()
    u = {"id": f"{d}-c{secrets.token_hex(3)}", "date": d, "title": title, "text": text, "to": to, "only": roles,
         "by": user["name"], "at": now_iso()}
    db.updates.insert_one(u)
    audit(user, "settings", "Membuat pengumuman Yang baru", title, text[:200])
    return clean(u)


@app.delete("/api/updates/{uid}")
def delete_update(uid: str, user=Depends(require("head"))):
    u = db.updates.find_one({"id": uid})
    if not u:
        err(404, "Pengumuman tidak ditemukan (pembaruan fitur bawaan tidak bisa dihapus).")
    db.updates.delete_one({"id": uid})
    audit(user, "settings", "Menghapus pengumuman Yang baru", u.get("title", ""))
    return {"ok": True}


# ---------------------------------------------------------------------------
# cuaca nyata (uji coba): prakiraan hujan per jam dari Open-Meteo untuk beberapa titik per area
# Paket gratis Open-Meteo hanya untuk evaluasi/non-komersial. Ganti ke paket berbayar atau API resmi BMKG untuk pemakaian rutin.
# ---------------------------------------------------------------------------
WX_URL = os.getenv("WEATHER_API_URL", "https://api.open-meteo.com/v1/forecast")
WX_KEY = os.getenv("WEATHER_API_KEY", "")          # diisi bila nanti berlangganan (customer API)
WX_CACHE_MIN = 60
WX_DAYS = 3
WX_RAIN_MM = 0.5          # jam dihitung hujan bila curah hujan ≥ 0,5 mm
WX_RAIN_PROB = 70         # ...atau peluang hujan ≥ 70%
WX_MIN_HOURS = 2          # titik dihitung "hujan di jam promo" bila ≥ 2 jam hujan dalam jendela jam hujan
WX_AREA_SHARE = 50        # area dihitung "hujan" bila ≥ 50% titik hujan di jam promo
WX_POINTS_DEFAULT = [
    {"id": "bdg-pusat", "area": "bandung", "name": "Bandung pusat", "lat": -6.9218, "lon": 107.6070},
    {"id": "bdg-dago", "area": "bandung", "name": "Bandung utara (Dago)", "lat": -6.8850, "lon": 107.6130},
    {"id": "bdg-ujungberung", "area": "bandung", "name": "Bandung timur (Ujungberung)", "lat": -6.9120, "lon": 107.7010},
    {"id": "bdg-baleendah", "area": "bandung", "name": "Bandung selatan (Baleendah)", "lat": -7.0040, "lon": 107.6270},
    {"id": "bdg-cimahi", "area": "bandung", "name": "Cimahi", "lat": -6.8722, "lon": 107.5425},
    {"id": "bdg-jatinangor", "area": "bandung", "name": "Jatinangor", "lat": -6.9330, "lon": 107.7690},
    {"id": "jkt-pusat", "area": "jakarta", "name": "Jakarta Pusat", "lat": -6.1754, "lon": 106.8272},
    {"id": "jkt-selatan", "area": "jakarta", "name": "Jakarta Selatan", "lat": -6.2440, "lon": 106.8000},
    {"id": "jkt-timur", "area": "jakarta", "name": "Jakarta Timur", "lat": -6.2250, "lon": 106.9000},
    {"id": "jkt-barat", "area": "jakarta", "name": "Jakarta Barat", "lat": -6.1900, "lon": 106.7600},
    {"id": "jkt-utara", "area": "jakarta", "name": "Jakarta Utara", "lat": -6.1580, "lon": 106.9060},
    {"id": "jkt-depok", "area": "jakarta", "name": "Depok", "lat": -6.3910, "lon": 106.8300},
    {"id": "jkt-bogor", "area": "jakarta", "name": "Bogor", "lat": -6.5950, "lon": 106.8000},
    {"id": "jkt-tangsel", "area": "jakarta", "name": "Tangerang Selatan", "lat": -6.3000, "lon": 106.6800},
    {"id": "jkt-bekasi", "area": "jakarta", "name": "Bekasi", "lat": -6.2380, "lon": 106.9900},
]


def wx_points(s: dict | None = None) -> list:
    s = s if s is not None else get_settings()
    return s.get("weatherPoints") or WX_POINTS_DEFAULT


def wx_fetch(points: list) -> list:
    """Satu panggilan untuk semua titik. Dipisah supaya bisa diganti di tes."""
    if os.getenv("WEATHER_ENABLED", "true").lower() in ("0", "false", "no"):
        raise RuntimeError("Data cuaca dimatikan (WEATHER_ENABLED=false)")
    import httpx
    params = {"latitude": ",".join(f"{p['lat']:.4f}" for p in points), "longitude": ",".join(f"{p['lon']:.4f}" for p in points),
              "hourly": "precipitation,precipitation_probability", "timezone": "Asia/Jakarta", "forecast_days": WX_DAYS}
    if WX_KEY:
        params["apikey"] = WX_KEY
    r = httpx.get(WX_URL, params=params, timeout=15)
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, list) else [data]


def wx_raw(force: bool = False) -> dict:
    pts = wx_points()
    sig = "|".join(f"{p['id']}:{p['lat']}:{p['lon']}" for p in pts)
    c = db.weather.find_one({"_id": "cache"}) or {}
    fresh = c.get("at") and datetime.fromisoformat(c["at"]) > datetime.now(timezone.utc) - timedelta(minutes=WX_CACHE_MIN)
    if c.get("sig") == sig and fresh and not force:
        return c
    try:
        data = wx_fetch(pts)
        if len(data) != len(pts):
            raise ValueError("jumlah titik tidak cocok")
        c = {"_id": "cache", "sig": sig, "at": now_iso(), "data": [{"time": d["hourly"]["time"], "mm": d["hourly"]["precipitation"],
                                                                    "prob": d["hourly"].get("precipitation_probability") or []} for d in data], "error": None}
        db.weather.replace_one({"_id": "cache"}, c, upsert=True)
        return c
    except Exception as e:
        log.warning("Ambil data cuaca gagal: %s", e)
        if c.get("sig") == sig and c.get("data"):
            return {**c, "error": "Data cuaca terbaru gagal diambil. Menampilkan data terakhir."}
        return {"at": None, "data": [], "error": "Data cuaca belum bisa diambil. Coba lagi nanti."}


def wx_is_rain(mm, prob) -> bool:
    return (mm or 0) >= WX_RAIN_MM or (prob or 0) >= WX_RAIN_PROB


WX_CLOSE = 22              # jam tutup gerobak/kios untuk membaca prakiraan
WX_LOG_DAYS = 30           # jam hujan musim = median hari hujan 30 hari terakhir (termasuk prakiraan 3 hari ke depan)
WX_MIN_DAYS = 2            # minimal hari hujan tercatat sebelum asumsi manual diganti prakiraan


def wx_area_window(hours_share: dict, open_from: int):
    """Jam dengan ≥ WX_AREA_SHARE% titik hujan → rentang jam hujan area (dari jam pertama sampai jam terakhir + 1)."""
    hs = sorted(h for h, sh in hours_share.items() if open_from <= h < WX_CLOSE and sh >= WX_AREA_SHARE)
    if len(hs) < WX_MIN_HOURS:
        return None
    return {"from": hs[0], "to": hs[-1] + 1, "hours": len(hs)}


def rain_effective(cfg: dict, area: str) -> dict:
    """Jam hujan yang dipakai: median dari prakiraan (bila 'ikuti prakiraan' aktif dan datanya cukup), selain itu asumsi manual."""
    out = {**cfg, "manualFrom": cfg["rainFrom"], "manualTo": cfg["rainTo"], "rainSource": "asumsi", "basis": None}
    if not cfg.get("follow"):
        return out
    lo, hi = (today() - timedelta(days=WX_LOG_DAYS)).isoformat(), (today() + timedelta(days=WX_DAYS - 1)).isoformat()
    rows = list(db.wxlog.find({"area": area, "date": {"$gte": lo, "$lte": hi}}))
    wet = sorted((r for r in rows if r.get("rainy") and r.get("from") is not None), key=lambda r: r["date"])
    out["basis"] = {"days": len(rows), "rainyDays": len(wet), "need": WX_MIN_DAYS,
                    "first": wet[0]["date"] if wet else None, "last": wet[-1]["date"] if wet else None}
    if len(wet) < WX_MIN_DAYS:
        return out
    import statistics
    f = int(round(statistics.median(r["from"] for r in wet)))
    t = int(round(statistics.median(r["to"] for r in wet)))
    f = max(int(cfg["openFrom"]) + 1, min(f, 23))
    t = max(f + 1, min(t, 24))
    out.update({"rainFrom": f, "rainTo": t, "rainSource": "prakiraan"})
    return out


def wx_view(cfg: dict, force: bool = False) -> dict:
    pts = wx_points()
    raw = wx_raw(force)
    op = int(cfg["openFrom"])
    days = [(today() + timedelta(days=i)).isoformat() for i in range(WX_DAYS)]
    now_h = datetime.now(WIB).strftime("%Y-%m-%dT%H:00")
    points = []
    for p, d in zip(pts, raw.get("data") or []):
        per = {}
        for i, t in enumerate(d["time"]):
            day, h = t[:10], int(t[11:13])
            if day not in days or h < 6:
                continue
            mm = d["mm"][i] if i < len(d["mm"]) else None
            prob = d["prob"][i] if i < len(d["prob"]) else None
            per.setdefault(day, []).append({"h": h, "mm": mm, "prob": prob, "rain": wx_is_rain(mm, prob), "past": t < now_h})
        pdays = []
        for day in days:
            hrs = per.get(day, [])
            win = [x for x in hrs if op <= x["h"] < WX_CLOSE]
            rain_h = [x["h"] for x in win if x["rain"]]
            pdays.append({"date": day, "hours": hrs, "rainHours": len(rain_h), "firstRain": min(rain_h) if rain_h else None,
                          "lastRain": max(rain_h) if rain_h else None, "mmWindow": round(sum(x["mm"] or 0 for x in win), 1),
                          "rainy": len(rain_h) >= WX_MIN_HOURS})
        points.append({**p, "days": pdays})
    areas = {}
    for a in AREA_NAMES:
        ap = [p for p in points if p["area"] == a]
        out = []
        for i, day in enumerate(days):
            share_h = {}
            for p in ap:
                for x in p["days"][i]["hours"]:
                    share_h[x["h"]] = share_h.get(x["h"], 0) + (1 if x["rain"] else 0)
            share_h = {h: round(n / len(ap) * 100) for h, n in share_h.items()} if ap else {}
            w_ = wx_area_window(share_h, op)
            n = sum(1 for p in ap if p["days"][i]["rainy"])
            out.append({"date": day, "rainyPoints": n, "points": len(ap), "share": round(n / len(ap) * 100) if ap else 0,
                        "rainy": bool(w_), "firstRain": w_["from"] if w_ else None, "lastRain": (w_["to"] - 1) if w_ else None,
                        "window": f"{hh(w_['from'])}–{hh(w_['to'])}" if w_ else None})
            if ap and raw.get("data"):
                try:
                    db.wxlog.update_one({"_id": f"{a}:{day}"}, {"$set": {"area": a, "date": day, "rainy": bool(w_),
                                        "from": w_["from"] if w_ else None, "to": w_["to"] if w_ else None,
                                        "forecastAt": raw.get("at"), "leadDays": i}}, upsert=True)
                except Exception:  # pragma: no cover
                    pass
        eff = rain_effective(cfg, a)
        areas[a] = {"label": AREA_NAMES[a], "days": out, "window": f"{hh(eff['rainFrom'])}–{hh(eff['rainTo'])}",
                    "rainFrom": eff["rainFrom"], "rainTo": eff["rainTo"], "rainSource": eff["rainSource"], "basis": eff["basis"]}
    return {"source": "Open-Meteo", "trial": not WX_KEY, "fetchedAt": raw.get("at"), "error": raw.get("error"), "days": days,
            "window": areas["bandung"]["window"], "openFrom": op, "closeAt": WX_CLOSE, "follow": bool(cfg.get("follow")),
            "rule": {"mm": WX_RAIN_MM, "prob": WX_RAIN_PROB, "minHours": WX_MIN_HOURS, "areaShare": WX_AREA_SHARE, "minDays": WX_MIN_DAYS, "logDays": WX_LOG_DAYS},
            "areas": areas, "points": points,
            "attribution": "Data cuaca: Open-Meteo.com (CC BY 4.0)" + ("" if WX_KEY else " · uji coba paket gratis, untuk evaluasi")}


@app.get("/api/weather")
def get_weather(refresh: bool = False, user=Depends(current_user)):
    s = get_settings()
    force = refresh and (user.get("isAdmin") or user.get("perm") in ("head", "data"))
    return wx_view(rain_cfg(s), bool(force))


@app.put("/api/weather/points")
def put_weather_points(body: dict, user=Depends(require("head"))):
    """Ganti titik acuan cuaca. Kirim {"reset": true} untuk kembali ke titik bawaan."""
    cur = wx_points()
    if body.get("reset"):
        db.settings.update_one({"_id": "main"}, {"$unset": {"weatherPoints": ""}})
        audit(user, "settings", "Mengembalikan titik cuaca ke bawaan")
        return {"points": WX_POINTS_DEFAULT}
    pts, seen = [], set()
    for i, p in enumerate(body.get("points") or []):
        name = str(p.get("name") or "").strip()[:50]
        if not name:
            err(400, f"Titik {i + 1}: isi nama titik.")
        if p.get("area") not in AREA_NAMES:
            err(400, f"{name}: pilih area.")
        try:
            lat, lon = round(float(p.get("lat")), 5), round(float(p.get("lon")), 5)
        except (TypeError, ValueError):
            err(400, f"{name}: koordinat harus angka (contoh -6.9218 dan 107.6070).")
        if not (-11 <= lat <= 6 and 95 <= lon <= 141):
            err(400, f"{name}: koordinat di luar Indonesia. Lintang dulu (minus), lalu bujur.")
        pid = str(p.get("id") or "")[:40] or secrets.token_hex(4)
        if pid in seen:
            pid = secrets.token_hex(4)
        seen.add(pid)
        pts.append({"id": pid, "area": p["area"], "name": name, "lat": lat, "lon": lon})
    if not pts:
        err(400, "Minimal 1 titik.")
    if len(pts) > 40:
        err(400, "Maksimal 40 titik.")
    for a in AREA_NAMES:
        if not any(p["area"] == a for p in pts):
            err(400, f"{AREA_NAMES[a]} belum punya titik.")
    db.settings.update_one({"_id": "main"}, {"$set": {"weatherPoints": pts}})
    old = {p["id"]: p for p in cur}
    added = [p["name"] for p in pts if p["id"] not in old]
    removed = [p["name"] for p in cur if p["id"] not in {x["id"] for x in pts}]
    moved = [p["name"] for p in pts if p["id"] in old and (old[p["id"]]["lat"], old[p["id"]]["lon"], old[p["id"]]["name"]) != (p["lat"], p["lon"], p["name"])]
    detail = "; ".join(x for x in (f"tambah {', '.join(added)}" if added else "", f"hapus {', '.join(removed)}" if removed else "",
                                   f"ubah {', '.join(moved)}" if moved else "") if x)
    audit(user, "settings", "Mengubah titik cuaca", f"{len(pts)} titik", detail)
    return {"points": pts}


# ---------------------------------------------------------------------------
# static frontend
# ---------------------------------------------------------------------------
STATIC = Path(os.getenv("STATIC_DIR", Path(__file__).resolve().parent.parent / "static"))
if STATIC.exists():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = STATIC / path
        if path and f.is_file():
            return FileResponse(f)
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})
