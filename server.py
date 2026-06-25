# -*- coding: utf-8 -*-
"""
სტამბის კალკულაცია — ქსელის სერვერი (LAN server)
=================================================
ერთფაილიანი HTTP სერვერი. ემსახურება axali.html-ს და /api/* მოთხოვნებს.
მონაცემები ინახება data/ საქაღალდეში (ws.json + ფაილები), რესტარტის შემდეგაც რჩება.

გაშვება:  python server.py
შემდეგ ბრაუზერში:  http://<ამ-კომპიუტერის-IP>:7980/
"""

import os, json, base64, threading, time, mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

# ---------------------------------------------------------------- კონფიგი
# PORT — ლოკალურად 7980; ღრუბელში (Render და სხვ.) აიღება PORT ცვლადიდან.
PORT      = int(os.environ.get("PORT", "7980"))
BASE_DIR  = os.path.dirname(os.path.abspath(__file__))
HTML_FILE = os.path.join(BASE_DIR, "axali.html")
# DATA_DIR — სად ინახება მონაცემები. ღრუბელში მუდმივი დისკისთვის
# დააყენე გარემოს ცვლადი DATA_DIR (მაგ. /var/data).
DATA_DIR  = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
FILES_DIR = os.path.join(DATA_DIR, "files")
WS_PATH   = os.path.join(DATA_DIR, "ws.json")

os.makedirs(FILES_DIR, exist_ok=True)

LOCK = threading.RLock()

# ---------------------------------------------------------------- მონაცემები
LITE_FIELDS = ['id','number','status','ts','manager','customer','cost','salePrice',
               'note','hasInvoice','title','active','attName','cancelled','adminCreated',
               'details','paid','paidTs','archived','archivedTs','deadline']

def _new_ws():
    return {"nextNo":1001, "orders":{}, "chat":{}, "users":{},
            "ordersVer":0, "chatVer":0, "nextUser":0}

def load_ws():
    if not os.path.exists(WS_PATH):
        return _new_ws()
    try:
        with open(WS_PATH, "r", encoding="utf-8") as f:
            w = json.load(f) or {}
    except Exception:
        w = {}
    base = _new_ws()
    for k, v in base.items():
        w.setdefault(k, v)
    return w

WS = load_ws()

def save_ws():
    tmp = WS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(WS, f, ensure_ascii=False)
    os.replace(tmp, WS_PATH)

def now_s():
    return int(time.time())

def lite(o):
    return {k: o.get(k) for k in LITE_FIELDS}

# ---------------------------------------------------------------- ფაილების დახმარება
def _split_data_uri(s):
    """'data:<mime>;base64,XXXX' -> (mime, raw_bytes). თუ prefix არ აქვს, ცდილობს პირდაპირ base64-ს."""
    s = s or ""
    mime = "application/octet-stream"
    if s.startswith("data:"):
        head, _, b64 = s.partition(",")
        if ";" in head:
            mime = head[5:head.index(";")] or mime
    else:
        b64 = s
    try:
        raw = base64.b64decode(b64 + "===")
    except Exception:
        raw = b""
    return mime, raw

def _to_data_uri(raw, mime):
    b64 = base64.b64encode(raw or b"").decode("ascii")
    return "data:" + (mime or "application/octet-stream") + ";base64," + b64

def _write_file(file_id, raw, name, mime):
    with open(os.path.join(FILES_DIR, file_id), "wb") as f:
        f.write(raw or b"")
    with open(os.path.join(FILES_DIR, file_id + ".meta"), "w", encoding="utf-8") as f:
        json.dump({"name": name or "", "type": mime or "application/octet-stream"}, f, ensure_ascii=False)

def _read_file(file_id):
    p = os.path.join(FILES_DIR, file_id)
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        raw = f.read()
    name, mime = "", "application/octet-stream"
    mp = p + ".meta"
    if os.path.exists(mp):
        try:
            with open(mp, "r", encoding="utf-8") as f:
                m = json.load(f)
            name = m.get("name", ""); mime = m.get("type", mime)
        except Exception:
            pass
    return raw, name, mime

def _rand_id():
    return base64.b16encode(os.urandom(16)).decode("ascii").lower()

def _externalize_attachment(att, oid):
    """თუ attachment-ს აქვს inline 'data' (base64), ჩავწეროთ ფაილში და დავაბრუნოთ fileId-ით."""
    if not att:
        return None
    if att.get("data"):
        mime, raw = _split_data_uri(att.get("data"))
        fid = "att_" + oid + "_" + _rand_id()[:8]
        _write_file(fid, raw, att.get("name") or "", att.get("type") or mime)
        return {"fileId": fid, "name": att.get("name") or "", "type": att.get("type") or mime,
                "size": att.get("size")}
    if att.get("fileId"):
        return {"fileId": att["fileId"], "name": att.get("name") or "",
                "type": att.get("type") or "application/octet-stream", "size": att.get("size")}
    return None

def _attachment_b64(o):
    a = (o or {}).get("attachment")
    if not a:
        return {"b64": "", "name": ""}
    if a.get("data"):
        return {"b64": a["data"], "name": a.get("name") or o.get("attName") or "file",
                "type": a.get("type") or "application/octet-stream"}
    if a.get("fileId"):
        r = _read_file(a["fileId"])
        if r:
            raw, name, mime = r
            return {"b64": _to_data_uri(raw, a.get("type") or mime),
                    "name": a.get("name") or name or o.get("attName") or "file",
                    "type": a.get("type") or mime}
    return {"b64": "", "name": ""}

# ---------------------------------------------------------------- API ლოგიკა
def handle_api(path, method, qs, body):
    """path: '/api/...', method: GET/POST, qs: dict (string values), body: str|None"""
    def q1(k, d=None):
        v = qs.get(k)
        if isinstance(v, list):
            return v[0] if v else d
        return v if v is not None else d

    if path == "/api/ping":
        return {"ok": True, "version": "server-1", "upload": True, "fileStreaming": True}

    # ---- orders ----
    if path == "/api/orders" and method == "GET":
        lst = [lite(WS["orders"][k]) for k in WS["orders"]]
        lst.sort(key=lambda a: a.get("ts") or 0, reverse=True)
        return {"version": WS["ordersVer"], "orders": lst}

    if path == "/api/orders" and method == "POST":
        order = json.loads(body or "{}")
        att = order.get("attachment")
        if order.get("attachment"):
            order["attachment"] = None
        no = WS["nextNo"]; WS["nextNo"] = no + 1
        oid = "o" + str(no)
        specs = order.get("specs") or []
        title = (specs[0].get("title") if specs and isinstance(specs[0], dict) else "") or ""
        keep = _externalize_attachment(att, oid)
        WS["orders"][oid] = {
            "id": oid, "number": no, "status": order.get("status") or "sent", "ts": now_s(),
            "manager": order.get("manager") or {}, "customer": order.get("customer") or {},
            "title": title, "cost": None, "salePrice": None, "note": "", "hasInvoice": False,
            "active": False, "attachment": keep, "attName": (att or {}).get("name") or "",
            "deadline": order.get("deadline") or "", "adminCreated": bool(order.get("adminCreated")),
            "order": order,
        }
        WS["ordersVer"] += 1; save_ws()
        return {"ok": True, "id": oid, "number": no}

    if path == "/api/orders/get":
        return WS["orders"].get(q1("id")) or {"error": "not found"}

    if path == "/api/orders/delete":
        b = json.loads(body or "{}")
        if b.get("id") and b["id"] in WS["orders"]:
            del WS["orders"][b["id"]]; WS["ordersVer"] += 1; save_ws()
        return {"ok": True}

    if path == "/api/orders/update":
        b = json.loads(body or "{}")
        o = WS["orders"].get(b.get("id"))
        if o:
            for kk in ['status','cost','salePrice','note','active','cancelled','details',
                       'paid','paidTs','archived','archivedTs','deadline','attName']:
                if b.get(kk) is not None:
                    o[kk] = b[kk]
            if b.get("attachment") is not None:
                o["attachment"] = _externalize_attachment(b["attachment"], o["id"])
                o["attName"] = (b["attachment"] or {}).get("name") or o.get("attName") or ""
            if b.get("order") is not None:
                norder = b["order"] or {}
                natt = norder.get("attachment")
                if norder.get("attachment"):
                    norder["attachment"] = None
                specs = norder.get("specs") or []
                title = (specs[0].get("title") if specs and isinstance(specs[0], dict) else "") or o.get("title")
                o["order"] = norder; o["title"] = title
                if norder.get("deadline") is not None:
                    o["deadline"] = norder.get("deadline") or ""
                if norder.get("customer"):
                    o["customer"] = norder["customer"]
                if norder.get("manager"):
                    o["manager"] = norder["manager"]
                if natt and (natt.get("fileId") or natt.get("data")):
                    o["attachment"] = _externalize_attachment(natt, o["id"])
                    o["attName"] = natt.get("name") or o.get("attName") or ""
                # თუ natt ცარიელია — ვინარჩუნებთ ძველ attachment-ს
            WS["ordersVer"] += 1; save_ws()
        return {"ok": bool(o)}

    if path == "/api/orders/invoice" and method == "POST":
        oid = q1("id")
        o = WS["orders"].get(oid)
        if not o:
            return {"error": "not found"}
        mime, raw = _split_data_uri(body or "")
        _write_file("inv_" + oid, raw, "invoice_" + oid + ".pdf", "application/pdf")
        o["hasInvoice"] = True
        if o.get("status") in ("sent", "calculating"):
            o["status"] = "invoiced"
        sp = q1("salePrice")
        if sp:
            try: o["salePrice"] = float(sp)
            except Exception: pass
        cc = q1("cost")
        if cc:
            try: o["cost"] = float(cc)
            except Exception: pass
        WS["ordersVer"] += 1; save_ws()
        return {"ok": True}

    if path == "/api/orders/invoice" and method == "GET" and q1("__b64") == "1":
        oid = q1("id")
        r = _read_file("inv_" + str(oid))
        if r:
            raw, name, mime = r
            return {"b64": _to_data_uri(raw, "application/pdf")}
        return {"b64": ""}

    if path == "/api/orders/attachment" and method == "GET" and q1("__b64") == "1":
        return _attachment_b64(WS["orders"].get(q1("id")))

    if path == "/api/orders/file-b64" and method == "GET":
        return _attachment_b64(WS["orders"].get(q1("id")))

    if path == "/api/upload" and method == "POST":
        mime, raw = _split_data_uri(body or "")
        name = unquote(q1("name") or "")
        typ  = unquote(q1("type") or mime)
        fid = _rand_id()
        _write_file(fid, raw, name, typ)
        return {"ok": True, "fileId": fid}

    # ---- users ----
    if path == "/api/users/register":
        u = json.loads(body or "{}")
        for k in WS["users"]:
            ex = WS["users"][k]
            if ex.get("role") == u.get("role") and (ex.get("name") or "").lower() == (u.get("name") or "").lower():
                return {"ok": True, "id": ex["id"], "approved": ex.get("approved"), "existed": True}
        WS["nextUser"] += 1; uid = "u" + str(WS["nextUser"])
        WS["users"][uid] = {"id": uid, "role": u.get("role"), "name": u.get("name") or "",
                            "pin": u.get("pin") or "", "company": u.get("company"),
                            "approved": False, "ts": now_s()}
        WS["ordersVer"] += 1; save_ws()
        return {"ok": True, "id": uid, "approved": False}

    if path == "/api/users/login":
        u = json.loads(body or "{}")
        for k in WS["users"]:
            x = WS["users"][k]
            if (x.get("role") == u.get("role")
                    and (x.get("name") or "").lower() == (u.get("name") or "").lower()
                    and x.get("pin") == (u.get("pin") or "")):
                return {"ok": True, "approved": x.get("approved"), "id": x["id"],
                        "name": x.get("name"), "company": x.get("company")}
        return {"ok": False, "error": "not found"}

    if path == "/api/users/list":
        return {"users": list(WS["users"].values()), "version": WS["ordersVer"]}

    if path == "/api/users/approve":
        u = json.loads(body or "{}")
        if WS["users"].get(u.get("id")):
            WS["users"][u["id"]]["approved"] = (u.get("approved") is not False)
            WS["ordersVer"] += 1; save_ws()
        return {"ok": True}

    if path == "/api/users/delete":
        u = json.loads(body or "{}")
        if WS["users"].get(u.get("id")):
            del WS["users"][u["id"]]; WS["ordersVer"] += 1; save_ws()
        return {"ok": True}

    # ---- chat ----
    if path == "/api/chat" and method == "GET":
        room = q1("room") or ""
        return {"version": WS["chatVer"], "room": room, "msgs": WS["chat"].get(room, [])}

    if path == "/api/chat" and method == "POST":
        b = json.loads(body or "{}")
        room = (b.get("room") or "").strip()
        if room and b.get("text"):
            WS["chat"].setdefault(room, []).append({
                "from": b.get("from") or "?", "name": b.get("name") or "",
                "text": (b.get("text") or "").strip(), "ts": int(time.time() * 1000)})
            WS["chatVer"] += 1; save_ws()
        return {"ok": True}

    if path == "/api/chat/rooms":
        rooms = []
        for room, m in WS["chat"].items():
            if m:
                last = m[-1]
                rooms.append({"room": room, "lastTs": last.get("ts") or 0,
                              "lastText": last.get("text") or "", "lastFrom": last.get("from") or ""})
        rooms.sort(key=lambda a: a["lastTs"], reverse=True)
        return {"version": WS["chatVer"], "rooms": rooms}

    return {"error": "unknown endpoint"}

# ---------------------------------------------------------------- HTTP Handler
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # ჩუმად

    def _send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, raw, mime, code=200, download_name=None):
        self.send_response(code)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        if download_name:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % download_name)
        self.end_headers()
        self.wfile.write(raw)

    def _serve_html(self):
        try:
            with open(HTML_FILE, "rb") as f:
                raw = f.read()
        except Exception:
            self._send_json({"error": "axali.html not found"}, 500); return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _binary_endpoints(self, path, qs):
        """რეალური ფაილის streaming — fallback ბრაუზერისთვის (ახალ ტაბში გახსნა)."""
        def q1(k):
            v = qs.get(k); return (v[0] if isinstance(v, list) else v)
        if path == "/api/orders/invoice":  # GET ?id=  (no __b64)
            oid = q1("id")
            r = _read_file("inv_" + str(oid))
            if r:
                raw, name, mime = r
                self._send_bytes(raw, "application/pdf", download_name="invoice_%s.pdf" % oid)
            else:
                self._send_json({"error": "not found"}, 404)
            return True
        if path == "/api/orders/file":  # GET ?id=
            o = WS["orders"].get(q1("id"))
            a = (o or {}).get("attachment")
            if a and a.get("fileId"):
                r = _read_file(a["fileId"])
                if r:
                    raw, name, mime = r
                    self._send_bytes(raw, a.get("type") or mime, download_name=a.get("name") or name or "file")
                    return True
            self._send_json({"error": "not found"}, 404)
            return True
        return False

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = {k: v for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        if path in ("/", "/index.html", "/axali.html"):
            self._serve_html(); return
        if path.startswith("/api/"):
            with LOCK:
                # ჯერ ვცადოთ ბინარული endpoints (პირდაპირი ჩამოტვირთვა)
                if path in ("/api/orders/file",) or (path == "/api/orders/invoice" and "__b64" not in qs):
                    if self._binary_endpoints(path, qs):
                        return
                try:
                    resp = handle_api(path, "GET", qs, None)
                except Exception as e:
                    resp = {"error": str(e)}
            self._send_json(resp); return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        qs = {k: v for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace") if length else None
        if path.startswith("/api/"):
            with LOCK:
                try:
                    resp = handle_api(path, "POST", qs, body)
                except Exception as e:
                    resp = {"error": str(e)}
            self._send_json(resp); return
        self._send_json({"error": "not found"}, 404)


def _local_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    cloud = bool(os.environ.get("RENDER") or os.environ.get("PORT") and not os.environ.get("LOCAL"))
    print("=" * 56)
    print("  სტამბის კალკულაცია — სერვერი გაშვებულია")
    print("=" * 56)
    if os.environ.get("RENDER"):
        # ღრუბელში (Render): საჯარო მისამართი თავად პლატფორმა იძლევა
        print("  სერვერი მუშაობს. გახსენი შენი Render-ის მისამართი:")
        print("  https://<შენი-სერვისის-სახელი>.onrender.com/")
    else:
        ip = _local_ip()
        print("  ამ კომპიუტერზე:     http://localhost:%d/" % PORT)
        print("  ქსელის სხვა მოწყობილობებიდან: http://%s:%d/" % (ip, PORT))
    print("=" * 56)
    print("  გასაჩერებლად დახურეთ ეს ფანჯარა ან Ctrl+C")
    print()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nსერვერი გაჩერდა.")


if __name__ == "__main__":
    main()
