#!/usr/bin/env python3
"""Toing Dark — single file: bot + mini app + Toing API layer. Referral auto-applied."""
import os, io, re, json, time, hmac, base64, uuid, sqlite3, hashlib, asyncio, threading
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl
from dotenv import load_dotenv

load_dotenv()

import httpx, qrcode, uvicorn
from fastapi import FastAPI, Request, HTTPException, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from cryptography.fernet import Fernet
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (Message, CallbackQuery, BufferedInputFile,
                           InlineKeyboardMarkup as K, InlineKeyboardButton as B,
                           MenuButtonWebApp, WebAppInfo)

BOT_TOKEN  = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "http://localhost:8080").rstrip("/")
PROXY      = os.getenv("PROXY") or None
FEE        = float(os.getenv("ORDER_FEE", "3"))
DB_PATH    = os.getenv("DB_PATH", "toingdark.db")
PORT       = int(os.getenv("PORT", "8080"))
ADMINS     = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
_KEY       = os.getenv("FERNET_KEY")
FER        = Fernet(_KEY.encode()) if _KEY else None

REF_LINK     = os.getenv("REF_LINK", "https://r.toingit.com/ref/ToingCampaign/31DC392")
REF_CODE     = os.getenv("REF_CODE") or re.search(r"/ref/[^/]+/([A-Za-z0-9]+)", REF_LINK).group(1)
REF_CAMPAIGN = REF_LINK.split("/ref/")[1].split("/")[0] if "/ref/" in REF_LINK else ""

PROFILE, DISC, MAPS = "https://profile.swiggy.com", "https://disc.swiggy.com", "https://maps.swiggy.com"
PAY, CHKOUT         = "https://payments.swiggy.com", "https://chkout.swiggy.com"

BASE = {"user-agent": "Swiggy-Android", "sid": "ujc70441296-84bb-48c5-a92f-74c23b499",
        "deviceid": "524f2bf81cd7b9fc", "swuid": "524f2bf81cd7b9fc", "version-code": "1875",
        "app-version": "4.121.0", "os-version": "15", "client-id": "Swiggy-Android",
        "x-channel": "toing-app", "category": "food", "x-network-quality": "GOOD",
        "faw-flags": "1354", "pl-version": "146", "accept": "application/json",
        "content-type": "application/json"}

PAYH = {k: BASE[k] for k in ("sid", "deviceid", "swuid", "version-code", "app-version",
                             "os-version", "pl-version")}
PAYH.update({"user-agent": "Mozilla/5.0 (Linux; Android 15; Pixel 7) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36",
             "origin": "https://payments.swiggy.com",
             "referer": "https://payments.swiggy.com/?flow=cart&custom_back=true",
             "x-client-id": "web-payment", "x-checkout-webview": "android",
             "x-web-checkout-flow": "cart", "x-requested-with": "in.swiggy.android.toing",
             "x-theme": "toing", "m_id": "CHECKOUT", "marketplaceid": "1",
             "marketplacecategory": "FOOD", "marketplacebusinessline": "Regular",
             "accept": "application/json", "content-type": "application/json"})

INTENTS = {"gpay": ("com.google.android.apps.nbu.paisa.user", "Google Pay"),
           "navi": ("com.naviapp", "Navi"), "paytm": ("net.one97.paytm", "Paytm"),
           "bhim": ("in.org.npci.upiapp", "BHIM"), "phonepe": ("com.phonepe.app", "PhonePe")}

UPI_RE = re.compile(r"upi://pay\?[^\"\\]+")

# ---------------------------------------------------------------- db
_lock = threading.Lock()

def db():
    c = sqlite3.connect(DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    d = os.path.dirname(DB_PATH)
    if d: os.makedirs(d, exist_ok=True)
    with _lock, db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(tg INTEGER PRIMARY KEY, balance REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, tg INTEGER, label TEXT,
          mobile TEXT, sess TEXT, active INTEGER DEFAULT 0, lat REAL, lng REAL,
          address_id TEXT, ref INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, tg INTEGER, account INTEGER,
          order_id TEXT, amount REAL, status TEXT DEFAULT 'pending', paas_id TEXT,
          upi TEXT, created INTEGER);
        """)
        for stmt in ("ALTER TABLE accounts ADD COLUMN ref INTEGER DEFAULT 0",
                     "ALTER TABLE accounts ADD COLUMN address_id TEXT"):
            try: c.execute(stmt)
            except Exception: pass

def q(sql, args=(), one=False):
    with _lock, db() as c:
        cur = c.execute(sql, args)
        rows = cur.fetchall()
        c.commit()
        if cur.lastrowid and not rows:
            return cur.lastrowid
    return (rows[0] if rows else None) if one else rows

def enc(obj):
    raw = json.dumps(obj).encode()
    return FER.encrypt(raw).decode() if FER else base64.b64encode(raw).decode()

def dec(s):
    raw = FER.decrypt(s.encode()) if FER else base64.b64decode(s)
    return json.loads(raw)

def ensure_user(tg):
    q("INSERT OR IGNORE INTO users(tg) VALUES(?)", (tg,))

# ---------------------------------------------------------------- toing
def decode_tid(tid):
    try:
        p = tid.split(".")[1]; p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return {}

class Toing:
    def __init__(self, tid=None, token=None, device_id=None):
        self.tid, self.token = tid, token
        self.device_id = device_id or uuid.uuid4().hex[:16]

    def _h(self, pay=False):
        h = dict(PAYH if pay else BASE)
        cl = decode_tid(self.tid) if self.tid else {}
        h["deviceid"] = h["swuid"] = self.device_id
        h["sid"] = cl.get("sid", h["sid"])
        if self.tid: h["tid"] = self.tid
        if self.token: h["token"] = self.token
        if cl.get("user_id"): h["userid"] = str(cl["user_id"])
        return h

    async def _r(self, m, url, pay=False, **kw):
        kw.setdefault("timeout", 35)
        async with httpx.AsyncClient(proxy=PROXY, follow_redirects=True) as c:
            r = await c.request(m, url, headers=self._h(pay), **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{r.status_code}|{r.text[:200]}")
        try: return r.json()
        except Exception: return {"_raw": r.text}

    async def send_otp(self, mob):
        return await self._r("POST", f"{PROFILE}/api/v3/app/sms_otp?mobile={mob}", json={"mobile": mob})

    async def verify_otp(self, mob, otp):
        d = await self._r("POST", f"{PROFILE}/api/v3/app/login/verify?otp_source=Sms-automatic",
                          json={"mobile": mob, "otp": otp})
        dd = d.get("data") or {}
        self.tid = dd.get("tid") or self.tid
        self.token = dd.get("token") or self.token
        if not (self.tid and self.token):
            raise RuntimeError("OTP galat ya session nahi mila")
        return {"tid": self.tid, "token": self.token, "device_id": self.device_id}

    async def referral(self, code=None):
        body = {"referral_code": code or REF_CODE}
        if REF_CAMPAIGN: body["campaign"] = REF_CAMPAIGN
        return await self._r("POST", f"{PROFILE}/api/v1/referral/reveal", json=body)

    async def addresses(self):
        return await self._r("GET", f"{MAPS}/addresses/v1/all")

    async def geocode(self, text):
        return await self._r("GET", f"{MAPS}/place/autocomplete?input={text}")

    async def search(self, query, lat, lng):
        return await self._r("GET", f"{DISC}/api/v3/search/RESTAURANT?lat={lat}&lng={lng}&query={query}")

    async def menu(self, rid, lat, lng):
        return await self._r("GET", f"{DISC}/api/v2/menu/{rid}?lat={lat}&lng={lng}&complete-menu=true")

    async def cart(self, rid, items, lat, lng):
        return await self._r("POST", f"{PAY}/api/v3/update-cart", True,
                             json={"restaurant_id": rid, "cart_items": items, "lat": lat, "lng": lng})

    async def coupons(self, cart_id):
        return await self._r("POST", f"{PAY}/api/v3/fetch-coupons", True, json={"cart_id": cart_id})

    async def apply_coupon(self, cart_id, code):
        return await self._r("POST", f"{PAY}/api/v3/apply-coupon", True,
                             json={"cart_id": cart_id, "coupon_code": code})

    async def place(self, cart_id, address_id, mode="gpay", vpa=None):
        app, name = INTENTS.get(mode, INTENTS["gpay"])
        info = {"intent_app": app, "intent_app_display_name": name, "save_vpa": False}
        if vpa: info["payer_vpa"] = vpa
        d = await self._r("POST", f"{PAY}/api/v3/order/place", True,
                          json={"cart_id": cart_id, "address_id": address_id,
                                "paymentMethod": "UPI", "useJuspayNative": False,
                                "upi_transaction_info": info})
        od = (d.get("data") or {}).get("order_data") or {}
        tx = ((od.get("payment_info_v2") or {}).get("payment_transactions") or [{}])[0]
        m = UPI_RE.search(json.dumps(d))
        return {"order_id": od.get("order_id"), "upi": m.group(0) if m else "",
                "paas_id": od.get("payment_txn_id") or tx.get("marketplace_reference_id")
                           or od.get("targeted_marketplace_payment_reference_id"),
                "amount": od.get("order_total") or od.get("to_pay")}

    async def status(self, paas_id):
        d = await self._r("GET", f"{PAY}/api/v3/vpa-txn-status?paas_id={paas_id}&payment_code=UPI", True)
        s = json.dumps(d).upper()
        if "SUCCESS" in s or "PAID" in s: return "success"
        if "FAIL" in s or "CANCEL" in s: return "failed"
        return "pending"

    async def order(self, oid):
        return await self._r("GET", f"{CHKOUT}/api/v1/order/getSingleOrder?order_id={oid}")

# ---------------------------------------------------------------- helpers
def dig(d, *paths, default=None):
    for p in paths:
        cur, ok = d, True
        for k in p.split("."):
            if isinstance(cur, dict) and k in cur: cur = cur[k]
            elif isinstance(cur, list) and k.isdigit() and int(k) < len(cur): cur = cur[int(k)]
            else: ok = False; break
        if ok and cur is not None: return cur
    return default

def collect(node, out, depth=0):
    if depth > 7: return
    if isinstance(node, dict):
        if node.get("id") and node.get("name") and (node.get("price") or node.get("default_price")):
            out.append(node)
        for v in node.values(): collect(v, out, depth + 1)
    elif isinstance(node, list):
        for v in node: collect(v, out, depth + 1)

def items_of(d):
    out, seen = [], set()
    collect(d, out)
    res = []
    for i in out:
        if str(i["id"]) in seen: continue
        seen.add(str(i["id"]))
        res.append({"id": i["id"], "name": i.get("name", "")[:60],
                    "price": i.get("price") or i.get("default_price")})
    return res[:60]

def restaurants_of(d):
    out, seen = [], set()
    for path in ("data.searchResults.restaurants", "data.restaurants", "data.searchResults"):
        for r in dig(d, path, default=[]) or []:
            rid = r.get("id") or (r.get("restaurant") or {}).get("id")
            nm = r.get("name") or (r.get("restaurant") or {}).get("name")
            if rid and nm and rid not in seen:
                seen.add(rid)
                out.append({"id": rid, "name": nm, "area": r.get("areaName") or r.get("locality") or "",
                            "rating": r.get("avgRating") or "", "eta": r.get("slaString") or ""})
    return out[:24]

async def client_of(tg):
    a = q("SELECT * FROM accounts WHERE tg=? AND active=1", (tg,), True)
    if not a: raise HTTPException(400, "Pehle account add karo")
    return Toing(**dec(a["sess"])), a

async def auto_ref(t):
    try:
        await t.referral()
        return 1
    except Exception as e:
        print("ref fail:", str(e)[:120])
        return 0

CART = {}

# ---------------------------------------------------------------- auth
def tg_from_init(init_data: str) -> int:
    if not BOT_TOKEN: return int(os.getenv("DEV_UID", "1"))
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        got = pairs.pop("hash")
        dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got): raise ValueError("bad hash")
        return int(json.loads(pairs["user"])["id"])
    except Exception:
        raise HTTPException(401, "initData invalid")

def uid(request: Request) -> int:
    tg = tg_from_init(request.headers.get("X-Init", ""))
    ensure_user(tg)
    return tg

# ---------------------------------------------------------------- api
app = FastAPI(title="Toing Dark")

class Send(BaseModel): mobile: str
class Ver(BaseModel): mobile: str; otp: str
class Imp(BaseModel): sess: dict; label: str = ""
class Loc(BaseModel): text: str | None = None; lat: float | None = None; lng: float | None = None
class Items(BaseModel): rid: str; items: list[dict]
class Place(BaseModel): mode: str = "gpay"; vpa: str | None = None

@app.get("/")
async def root(): return RedirectResponse("/app")

@app.get("/health")
async def health(): return {"ok": True}

@app.get("/app", response_class=HTMLResponse)
async def page(): return HTML.replace("__FEE__", str(int(FEE)))

@app.post("/api/otp/send")
async def otp_send(b: Send, request: Request):
    uid(request)
    await Toing().send_otp(b.mobile)
    return {"ok": True}

@app.post("/api/otp/verify")
async def otp_verify(b: Ver, request: Request):
    tg = uid(request)
    t = Toing()
    sess = await t.verify_otp(b.mobile, b.otp)
    ok = await auto_ref(t)
    aid = q("INSERT INTO accounts(tg,label,mobile,sess,ref) VALUES(?,?,?,?,?)",
            (tg, b.mobile[-4:], b.mobile, enc(sess), ok))
    q("UPDATE accounts SET active=0 WHERE tg=?", (tg,))
    q("UPDATE accounts SET active=1 WHERE id=?", (aid,))
    return {"id": aid, "ref": ok}

@app.post("/api/import")
async def import_acc(b: Imp, request: Request):
    tg = uid(request)
    ok = await auto_ref(Toing(**b.sess))
    aid = q("INSERT INTO accounts(tg,label,mobile,sess,ref) VALUES(?,?,?,?,?)",
            (tg, b.label or "import", b.sess.get("mobile", ""), enc(b.sess), ok))
    q("UPDATE accounts SET active=0 WHERE tg=?", (tg,))
    q("UPDATE accounts SET active=1 WHERE id=?", (aid,))
    return {"id": aid, "ref": ok}

@app.get("/api/accounts")
async def list_acc(request: Request):
    tg = uid(request)
    rows = q("SELECT id,label,mobile,active,ref FROM accounts WHERE tg=?", (tg,))
    bal = q("SELECT balance FROM users WHERE tg=?", (tg,), True)
    return {"accounts": [dict(r) for r in rows], "balance": (bal["balance"] if bal else 0), "fee": FEE}

@app.post("/api/accounts/{aid}/use")
async def use_acc(aid: int, request: Request):
    tg = uid(request)
    q("UPDATE accounts SET active=0 WHERE tg=?", (tg,))
    q("UPDATE accounts SET active=1 WHERE id=? AND tg=?", (aid, tg))
    return {"ok": True}

@app.delete("/api/accounts/{aid}")
async def del_acc(aid: int, request: Request):
    q("DELETE FROM accounts WHERE id=? AND tg=?", (aid, uid(request)))
    return {"ok": True}

@app.post("/api/ref/{aid}")
async def ref_retry(aid: int, request: Request):
    tg = uid(request)
    a = q("SELECT sess FROM accounts WHERE id=? AND tg=?", (aid, tg), True)
    if not a: raise HTTPException(404)
    ok = await auto_ref(Toing(**dec(a["sess"])))
    q("UPDATE accounts SET ref=? WHERE id=?", (ok, aid))
    return {"ref": ok}

@app.post("/api/loc")
async def set_loc(b: Loc, request: Request):
    tg = uid(request)
    t, a = await client_of(tg)
    if b.lat and b.lng:
        lat, lng = b.lat, b.lng
    else:
        d = await t.geocode(b.text or "")
        lat = dig(d, "data.0.lat", "data.0.geometry.lat")
        lng = dig(d, "data.0.lng", "data.0.geometry.lng")
        if not lat: raise HTTPException(400, "Jagah nahi mili")
    q("UPDATE accounts SET lat=?,lng=? WHERE id=?", (lat, lng, a["id"]))
    ad = await t.addresses()
    first = (dig(ad, "data.addresses.0.id", "data.0.id", "data.addresses.0.addressId",
                 "data.0.addressId") or "")
    q("UPDATE accounts SET address_id=? WHERE id=?", (str(first), a["id"]))
    return {"ok": True, "address": bool(first)}

@app.get("/api/search")
async def search(qq: str, request: Request):
    t, a = await client_of(uid(request))
    if not a["lat"]: raise HTTPException(400, "Location set karo")
    return {"restaurants": restaurants_of(await t.search(qq, a["lat"], a["lng"]))}

@app.get("/api/menu/{rid}")
async def menu(rid: str, request: Request):
    t, a = await client_of(uid(request))
    d = await t.menu(rid, a["lat"], a["lng"])
    name = dig(d, "data.menu.name", "data.restaurant.name", default="Restaurant")
    return {"name": name, "items": items_of(d)}

@app.post("/api/cart")
async def set_cart(b: Items, request: Request):
    tg = uid(request)
    t, a = await client_of(tg)
    d = await t.cart(b.rid, b.items, a["lat"], a["lng"])
    cd = dig(d, "data") or {}
    cart_id = cd.get("cart_id") or cd.get("id")
    bill = cd.get("to_pay") or cd.get("total") or cd.get("subtotal")
    CART[tg] = {"rid": b.rid, "items": b.items, "cart_id": cart_id, "bill": bill}
    cps = []
    try:
        cf = await t.coupons(cart_id)
        raw = dig(cf, "data.coupons", "data", default=[])
        if isinstance(raw, dict): raw = list(raw.values())
        for c in (raw or [])[:15]:
            if isinstance(c, dict) and (c.get("coupon_code") or c.get("code")):
                cps.append({"code": c.get("coupon_code") or c.get("code"),
                            "desc": (c.get("description") or c.get("title") or "")[:40]})
    except Exception:
        pass
    return {"cart_id": cart_id, "bill": bill, "fee": FEE, "coupons": cps}

@app.post("/api/coupon")
async def coupon(request: Request):
    tg = uid(request)
    body = await request.json()
    t, _ = await client_of(tg)
    d = await t.apply_coupon((CART.get(tg) or {}).get("cart_id"), body.get("code", ""))
    bill = dig(d, "data.to_pay", "data.total") or (CART.get(tg) or {}).get("bill")
    if tg in CART: CART[tg]["bill"] = bill
    return {"bill": bill}

@app.post("/api/place")
async def place(b: Place, request: Request):
    tg = uid(request)
    st = CART.get(tg)
    t, a = await client_of(tg)
    if not st or not st.get("cart_id"): raise HTTPException(400, "Cart khali")
    if not a["address_id"]: raise HTTPException(400, "Address nahi hai, location dobara set karo")
    r = await t.place(st["cart_id"], a["address_id"], b.mode, b.vpa)
    if not r["upi"]: raise HTTPException(502, "QR nahi mila: " + json.dumps(r)[:180])
    q("UPDATE users SET balance=balance-? WHERE tg=?", (FEE, tg))
    oid = q("INSERT INTO orders(tg,account,order_id,amount,paas_id,upi,created) VALUES(?,?,?,?,?,?,?)",
            (tg, a["id"], r["order_id"], r["amount"] or 0, r["paas_id"], r["upi"], int(time.time())))
    CART.pop(tg, None)
    return {"id": oid, "amount": r["amount"], "order_id": r["order_id"], "upi": r["upi"]}

@app.get("/api/qr/{oid}")
async def qr(oid: int):
    row = q("SELECT upi FROM orders WHERE id=?", (oid,), True)
    if not row: raise HTTPException(404)
    buf = io.BytesIO(); qrcode.make(row["upi"]).save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png")

@app.get("/api/status/{oid}")
async def stat(oid: int, request: Request):
    tg = uid(request)
    row = q("SELECT * FROM orders WHERE id=? AND tg=?", (oid, tg), True)
    if not row: raise HTTPException(404)
    if row["status"] == "pending":
        t, _ = await client_of(tg)
        try: s = await t.status(row["paas_id"])
        except Exception: s = "pending"
        if s != "pending":
            q("UPDATE orders SET status=? WHERE id=?", (s, oid))
            row = q("SELECT * FROM orders WHERE id=?", (oid,), True)
    return {"status": row["status"]}

@app.get("/api/orders")
async def orders(request: Request):
    return {"orders": [dict(r) for r in q(
        "SELECT id,order_id,amount,status,created FROM orders WHERE tg=? ORDER BY id DESC LIMIT 30",
        (uid(request),))]}

@app.get("/api/me")
async def me(request: Request):
    tg = uid(request)
    return {"id": tg, "admin": tg in ADMINS}

@app.post("/api/admin/credit")
async def credit(request: Request):
    body = await request.json()
    if uid(request) not in ADMINS: raise HTTPException(403)
    q("UPDATE users SET balance=balance+? WHERE tg=?", (float(body["amount"]), int(body["tg"])))
    return {"ok": True}

# ---------------------------------------------------------------- html
HTML = r"""<!doctype html><html lang="hi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Toing Dark</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#08080c;--card:#13131c;--card2:#1b1b26;--tx:#eef0f6;--dim:#8b8fa3;--ac:#8b5cf6;--ok:#34d399;--no:#f87171}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.45 -apple-system,system-ui,sans-serif;padding-bottom:140px}
header{position:sticky;top:0;z-index:9;background:linear-gradient(180deg,#0b0b12f2,#0b0b12cc);backdrop-filter:blur(12px);
 padding:14px 16px;display:flex;align-items:center;gap:10px;border-bottom:1px solid #ffffff0d}
.logo{font-weight:800;letter-spacing:-.4px;font-size:18px}
.logo i{color:var(--ac);font-style:normal}
.pill{margin-left:auto;background:var(--card2);border-radius:20px;padding:5px 12px;font-size:12px;color:var(--dim)}
main{padding:14px}
.card{background:var(--card);border-radius:16px;padding:14px;margin-bottom:10px;border:1px solid #ffffff0a}
.row{display:flex;gap:8px;align-items:center}
input{width:100%;background:var(--card2);border:1px solid #ffffff12;border-radius:12px;padding:12px;color:var(--tx);font-size:15px;outline:none}
input:focus{border-color:var(--ac)}
button{border:0;border-radius:12px;padding:12px 14px;font-size:15px;font-weight:650;background:var(--card2);color:var(--tx)}
button.p{background:var(--ac);color:#fff;width:100%}
button.s{background:#ffffff0f;font-size:13px;padding:9px 12px;font-weight:600}
button:active{transform:scale(.98)}
h3{margin:2px 0 10px;font-size:16px}
.muted{color:var(--dim);font-size:12.5px}
nav{position:fixed;bottom:0;left:0;right:0;display:flex;background:#0d0d14f2;backdrop-filter:blur(14px);
 border-top:1px solid #ffffff0d;padding:8px 4px calc(8px + env(safe-area-inset-bottom));z-index:10}
nav a{flex:1;text-align:center;color:var(--dim);text-decoration:none;font-size:10.5px;font-weight:600;padding:4px}
nav a.on{color:var(--ac)}
nav a span{display:block;font-size:19px;margin-bottom:2px}
.cbar{position:fixed;bottom:76px;left:12px;right:12px;background:var(--ac);color:#fff;border-radius:14px;
 padding:12px 16px;font-weight:700;display:none;justify-content:space-between;z-index:8;box-shadow:0 8px 30px #0009}
.r{display:flex;justify-content:space-between;gap:10px;align-items:center;padding:11px 0;border-bottom:1px solid #ffffff0a}
.r:last-child{border:0}
.thumb{width:42px;height:42px;border-radius:11px;background:linear-gradient(135deg,#2b2140,#1a1526);
 display:grid;place-items:center;font-size:18px;flex:none}
.qty{display:flex;align-items:center;gap:10px}
.qty button{padding:5px 11px;border-radius:9px;background:#ffffff10}
.bill{display:flex;justify-content:space-between;padding:5px 0;font-size:14px}
.bill b{color:var(--ac)}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{background:var(--card2);border:1px solid #ffffff12;border-radius:11px;padding:10px 12px;font-size:13px}
.chip.on{border-color:var(--ac);background:#8b5cf61f}
.qrbox{background:#fff;border-radius:18px;padding:12px;margin:0 auto 12px;width:min(74vw,290px)}
.qrbox img{width:100%;display:block;border-radius:8px}
.badge{border-radius:20px;padding:4px 10px;font-size:11.5px;font-weight:700}
.b-pend{background:#fbbf2420;color:#fbbf24}.b-ok{background:#34d39920;color:var(--ok)}.b-no{background:#f8717120;color:var(--no)}
.empty{text-align:center;color:var(--dim);padding:40px 10px;font-size:14px}
</style></head><body>
<header><div class="logo">Toing<i>Dark</i></div><div class="pill" id="bal">₹0</div></header>
<main id="v"></main>
<nav>
<a href="#" data-t="home" class="on"><span>▣</span>Accounts</a>
<a href="#" data-t="search"><span>⌕</span>Search</a>
<a href="#" data-t="cart"><span>▤</span>Cart</a>
<a href="#" data-t="orders"><span>☰</span>Orders</a>
<a href="#" data-t="wallet"><span>₹</span>Wallet</a>
</nav>
<div id="bar" class="cbar"></div>
<script>
const T=Telegram.WebApp; T.ready(); T.expand(); T.setHeaderColor('#08080c'); T.setBackgroundColor('#08080c');
const V=document.getElementById('v');
let S={tab:'home',accounts:[],rest:null,rid:null,cart:{},bill:0,coupons:[],mode:'navi',bal:0};
const rp=n=>'₹'+Math.round(n||0);
async function api(p,o={}){o.headers={...o.headers,'X-Init':T.initData,'Content-Type':'application/json'};
 const r=await fetch(p,o); if(!r.ok) throw new Error((await r.text()).slice(0,160)); return r.json();}
function toast(m){T.showAlert?T.showAlert(m):alert(m);}
function go(t){S.tab=t;document.querySelectorAll('nav a').forEach(a=>a.classList.toggle('on',a.dataset.t==t));render();}
document.querySelectorAll('nav a').forEach(a=>a.onclick=e=>{e.preventDefault();go(a.dataset.t)});

async function loadAccounts(){try{const d=await api('/api/accounts');S.accounts=d.accounts;
 S.bal=d.balance;document.getElementById('bal').textContent=rp(d.balance);}catch(e){toast(e.message)}}

function render(){
 if(S.tab=='home')return home(); if(S.tab=='search')return searchV();
 if(S.tab=='cart')return cartV(); if(S.tab=='orders')return ordersV(); walletV();
}
function home(){
 V.innerHTML=`<div class="card"><h3>Account</h3>
  <p class="muted">OTP se login karo. Referral tumhare link se apne aap lag jayega — ₹50 cart mein aayega.</p>
  <div style="height:10px"></div>
  <input id="mob" inputmode="numeric" placeholder="10 digit mobile" maxlength="10">
  <div style="height:8px"></div><button class="p" onclick="sendOtp()">OTP bhejo</button>
  <div style="height:8px"></div><button class="s" style="width:100%" onclick="jsonBox()">JSON paste karo</button></div>
  ${S.accounts.map(a=>`<div class="card row"><div class="thumb">${a.active?'✓':'○'}</div>
   <div style="flex:1"><b>••••${a.label}</b><div class="muted">${a.active?'active':'idle'}</div></div>
   <button class="s" onclick="use(${a.id})">Use</button>
   <button class="s" onclick="retryRef(${a.id})">${a.ref?'✓ ref':'ref!'}</button>
   <button class="s" onclick="del(${a.id})">✕</button></div>`).join('')||'<div class="empty">Koi account nahi</div>'}`;
}
function searchV(){
 V.innerHTML=`<div class="card"><div class="row"><input id="q" placeholder="Restaurant ya dish">
  <button class="s" onclick="doSearch()">Go</button></div>
  <div style="height:8px"></div><button class="s" style="width:100%" onclick="loc()">📍 Meri location set karo</button></div>
  <div id="res"></div>`;
}
function cartV(){
 const it=Object.values(S.cart);
 if(!it.length)return V.innerHTML='<div class="empty">Cart khali hai</div>';
 V.innerHTML=`<div class="card"><h3>${S.rest||'Cart'}</h3>
  ${it.map(i=>`<div class="r"><div><b>${i.name}</b><div class="muted">${rp(i.price)}</div></div>
   <div class="qty"><button onclick="bump('${i.id}',-1)">−</button><b>${i.q}</b>
   <button onclick="bump('${i.id}',1)">+</button></div></div>`).join('')}
  <div style="height:10px"></div>
  <div class="bill"><span>Bill</span><b>${rp(S.bill)}</b></div>
  <div class="bill"><span>Service fee</span><span>${rp(__FEE__)}</span></div>
  <div style="height:8px"></div><button class="p" onclick="sync()">Bill refresh + coupons</button>
  ${S.coupons.length?`<div style="height:12px"></div><h3>Coupons</h3><div class="chips">
   ${S.coupons.map(c=>`<div class="chip" onclick="apply('${c.code}')">${c.code}<div class="muted">${c.desc}</div></div>`).join('')}</div>`:''}
  <div style="height:12px"></div><h3>Payment app</h3><div class="chips">
   ${[['navi','Navi ₹30 off'],['gpay','GPay'],['paytm','Paytm'],['bhim','BHIM']].map(([k,l])=>
   `<div class="chip ${S.mode==k?'on':''}" onclick="S.mode='${k}';render()">${l}</div>`).join('')}</div>
  <div style="height:12px"></div><button class="p" onclick="pay()">Order + QR banao</button></div>`;
}
function ordersV(){V.innerHTML='<div id="ol"><div class="empty">Loading…</div></div>';
 api('/api/orders').then(d=>{document.getElementById('ol').innerHTML=d.orders.length?d.orders.map(o=>
  `<div class="card row"><div style="flex:1"><b>#${o.order_id||o.id}</b><div class="muted">${rp(o.amount)}</div></div>
   <span class="badge ${o.status=='paid'?'b-ok':o.status=='pending'?'b-pend':'b-no'}">${o.status}</span></div>`).join('')
  :'<div class="empty">Koi order nahi</div>';}).catch(e=>toast(e.message));}
function walletV(){V.innerHTML=`<div class="card"><h3>Wallet</h3><div class="muted">Balance</div>
 <div style="font-size:34px;font-weight:800">${rp(S.bal)}</div>
 <p class="muted">Har order pe ${rp(__FEE__)} fee kati jaati hai.</p></div>`;}

async function sendOtp(){const m=document.getElementById('mob').value.trim();
 if(m.length!=10)return toast('10 digit number daalo');
 try{await api('/api/otp/send',{method:'POST',body:JSON.stringify({mobile:m})});
  const otp=prompt('OTP aaya? yahan daalo');if(!otp)return;
  const d=await api('/api/otp/verify',{method:'POST',body:JSON.stringify({mobile:m,otp})});
  await loadAccounts();render();toast(d.ref?'Account add + referral ✓':'Account add hua (referral nahi laga)');
 }catch(e){toast(e.message)}}
function jsonBox(){const j=prompt('Session JSON paste karo');if(!j)return;
 let o;try{o=JSON.parse(j)}catch(e){return toast('JSON galat')}
 api('/api/import',{method:'POST',body:JSON.stringify({sess:o})})
  .then(d=>{loadAccounts();render();toast(d.ref?'Import + referral ✓':'Import hua')}).catch(e=>toast(e.message));}
function use(id){api('/api/accounts/'+id+'/use',{method:'POST'}).then(()=>{loadAccounts();render()}).catch(e=>toast(e.message))}
function del(id){api('/api/accounts/'+id,{method:'DELETE'}).then(()=>{loadAccounts();render()}).catch(e=>toast(e.message))}
function retryRef(id){api('/api/ref/'+id,{method:'POST'}).then(d=>{loadAccounts();render();
 toast(d.ref?'Referral lag gaya':'Nahi laga — account purana ho sakta hai')}).catch(e=>toast(e.message))}
async function loc(){try{const p=await new Promise((y,n)=>navigator.geolocation.getCurrentPosition(y,n,{timeout:9000}));
 await api('/api/loc',{method:'POST',body:JSON.stringify({lat:p.coords.latitude,lng:p.coords.longitude})});
 toast('Location set');}catch(e){const t=prompt('Area / landmark likho')||'';
 if(t)api('/api/loc',{method:'POST',body:JSON.stringify({text:t})}).then(()=>toast('Set')).catch(x=>toast(x.message));}}
async function doSearch(){const q=document.getElementById('q').value.trim();if(!q)return;
 try{const d=await api('/api/search?qq='+encodeURIComponent(q));
  document.getElementById('res').innerHTML=d.restaurants.length?d.restaurants.map(r=>
   `<div class="card row" onclick="openMenu('${r.id}','${r.name.replace(/'/g,'')}')">
    <div class="thumb">🍽</div><div style="flex:1"><b>${r.name}</b><div class="muted">${r.area||''} ${r.eta||''}</div></div>
    <span class="muted">${r.rating||''}</span></div>`).join(''):'<div class="empty">Kuch nahi mila</div>';
 }catch(e){toast(e.message)}}
async function openMenu(id,name){S.rest=name;S.rid=id;
 try{const d=await api('/api/menu/'+id);
  V.innerHTML=`<div class="card"><h3>${d.name}</h3>${d.items.map(i=>
   `<div class="r"><div style="flex:1"><b>${i.name}</b><div class="muted">${rp(i.price)}</div></div>
    <button class="s" onclick="add('${i.id}','${i.name.replace(/'/g,'')}',${i.price})">+</button></div>`).join('')}
   </div>`;}catch(e){toast(e.message)}}
function add(id,name,price){const c=S.cart[id]||(S.cart[id]={id,name,price,q:0});c.q++;sync(true);toast('Add hua')}
function bump(id,d){const c=S.cart[id];if(!c)return;c.q+=d;if(c.q<1)delete S.cart[id];render();sync(true);}
function bar(){const n=Object.values(S.cart).reduce((a,b)=>a+b.q,0);const el=document.getElementById('bar');
 if(!n)return el.style.display='none';el.style.display='flex';
 el.innerHTML=`<span>${n} item · ${rp(S.bill)}</span><span>Cart →</span>`;el.onclick=()=>go('cart');}
async function sync(silent){const items=Object.values(S.cart).map(i=>({item_id:i.id,quantity:i.q}));
 if(!items.length)return bar();
 try{const d=await api('/api/cart',{method:'POST',body:JSON.stringify({rid:S.rid,items})});
  S.bill=d.bill||0;S.coupons=d.coupons||[];bar();if(!silent)render();}catch(e){toast(e.message)}}
async function apply(code){try{const d=await api('/api/coupon',{method:'POST',body:JSON.stringify({code})});
 S.bill=d.bill;render();toast('Coupon laga');}catch(e){toast(e.message)}}
async function pay(){try{const d=await api('/api/place',{method:'POST',body:JSON.stringify({mode:S.mode})});
 S.cart={};S.coupons=[];S.bill=0;bar();showQr(d);}catch(e){toast(e.message)}}
function showQr(d){
 V.innerHTML=`<div class="card" style="text-align:center"><h3>Scan karke pay karo</h3>
  <div class="qrbox"><img src="/api/qr/${d.id}"></div>
  <div style="font-size:24px;font-weight:800">${rp(d.amount)}</div>
  <p class="muted">Order #${d.order_id} · 10 min mein pay karo warna auto-cancel</p>
  <div id="st"><span class="badge b-pend">pending</span></div>
  <div style="height:10px"></div>
  <button class="s" style="width:100%" onclick="T.openLink('${d.upi}')">UPI app mein kholo</button>
  <div style="height:8px"></div><button class="s" style="width:100%" onclick="go('orders')">Orders</button></div>`;
 const tick=async()=>{try{const s=await api('/api/status/'+d.id);
  if(s.status!='pending'){document.getElementById('st').innerHTML=
   `<span class="badge ${s.status=='paid'?'b-ok':'b-no'}">${s.status}</span>`;loadAccounts();return;}
 }catch(e){} setTimeout(tick,7000);};
 setTimeout(tick,6000);
}
loadAccounts().then(render).catch(()=>render());
</script></body></html>"""

# ---------------------------------------------------------------- bot
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML")) if BOT_TOKEN else None
dp = Dispatcher(storage=MemoryStorage())

class Add(StatesGroup):
    phone = State(); otp = State()

@dp.message(Command("start"))
async def b_start(m: Message):
    ensure_user(m.from_user.id)
    kb = K(inline_keyboard=[[B(text="Toing Dark kholo", web_app=WebAppInfo(url=WEBAPP_URL + "/app"))],
                            [B(text="Account add (OTP)", callback_data="add")]])
    await m.answer("<b>Toing Dark</b>\n\nMini app se order karo — QR kisi bhi UPI app se scan hoga.\n"
                   f"Fee ₹{int(FEE)}/order. Referral auto lagta hai.", reply_markup=kb)

@dp.callback_query(F.data == "add")
async def b_add(c: CallbackQuery, state: FSMContext):
    await state.set_state(Add.phone)
    await c.message.answer("10 digit mobile bhejo")
    await c.answer()

@dp.message(Add.phone)
async def b_phone(m: Message, state: FSMContext):
    if not (m.text or "").isdigit() or len(m.text) != 10:
        return await m.answer("Galat number")
    t = Toing()
    await t.send_otp(m.text)
    await state.update_data(phone=m.text, dev=t.device_id)
    await state.set_state(Add.otp)
    await m.answer("OTP bhejo")

@dp.message(Add.otp)
async def b_otp(m: Message, state: FSMContext):
    d = await state.get_data()
    sess = await Toing(device_id=d["dev"]).verify_otp(d["phone"], m.text.strip())
    ok = await auto_ref(Toing(**sess))
    aid = q("INSERT INTO accounts(tg,label,mobile,sess,ref) VALUES(?,?,?,?,?)",
            (m.from_user.id, d["phone"][-4:], d["phone"], enc(sess), ok))
    q("UPDATE accounts SET active=0 WHERE tg=?", (m.from_user.id,))
    q("UPDATE accounts SET active=1 WHERE id=?", (aid,))
    await state.clear()
    await m.answer(f"Account jud gaya. Referral: {'✓ lag gaya' if ok else '✗ nahi laga'}\n\nMini app kholo.")

@dp.message(Command("balance"))
async def b_bal(m: Message):
    ensure_user(m.from_user.id)
    r = q("SELECT balance FROM users WHERE tg=?", (m.from_user.id,), True)
    await m.answer(f"Balance: ₹{(r['balance'] if r else 0):.0f}")

@dp.message(Command("orders"))
async def b_orders(m: Message):
    rows = q("SELECT order_id,amount,status FROM orders WHERE tg=? ORDER BY id DESC LIMIT 10",
             (m.from_user.id,))
    if not rows: return await m.answer("Koi order nahi")
    await m.answer("\n".join(f"#{r['order_id']} ₹{r['amount']} {r['status']}" for r in rows))

@dp.message(Command("credit"))
async def b_credit(m: Message):
    if m.from_user.id not in ADMINS: return
    p = m.text.split()
    if len(p) < 3: return await m.answer("Use: /credit TG AMOUNT")
    q("UPDATE users SET balance=balance+? WHERE tg=?", (float(p[2]), int(p[1])))
    await m.answer("Credited")

# ---------------------------------------------------------------- run
@asynccontextmanager
async def life(a):
    init_db()
    if bot:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Toing Dark", web_app=WebAppInfo(url=WEBAPP_URL + "/app")))
        except Exception as e:
            print("menu button:", e)
    yield

app.router.lifespan_context = life

async def main():
    srv = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="warning"))
    tasks = [asyncio.create_task(srv.serve())]
    if bot:
        tasks.append(asyncio.create_task(dp.start_polling(bot)))
    else:
        print("!! BOT_TOKEN nahi hai — sirf web chalega")
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    if not FER: print("!! FERNET_KEY nahi hai — sessions plain base64 mein")
    asyncio.run(main())
