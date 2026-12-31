#!/usr/bin/env python3
"""Smoke tests for the ruler — run before every push.

Launches headless Chromium and asserts the invariants that have broken in
the past: sane default sizes, physical zoom-invariance, reload consistency,
estimate self-healing, calibration round-trips, and visible number labels.

Usage:
    python3 tests/smoke.py                # tests public/index.html from this repo
    python3 tests/smoke.py --url URL      # e.g. https://ruler.free after a deploy

No dependencies beyond python3 and a chromium/chrome binary on PATH.
"""
import argparse, base64, json, os, shutil, socket, struct
import subprocess, sys, tempfile, time, urllib.request

# ---------- minimal CDP websocket client (no pip deps) ----------
class WS:
    def __init__(self, url):
        host, rest = url.split("://", 1)[1].split("/", 1)
        host, port = host.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET /{rest} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        assert b"101" in buf.split(b"\r\n", 1)[0], "websocket handshake failed"

    def send(self, text):
        data = text.encode()
        mask = os.urandom(4)
        head = b"\x81"
        n = len(data)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("websocket closed")
            buf += chunk
        return buf

    def recv(self):
        while True:
            b0, b1 = self._read(2)
            op, ln = b0 & 0x0F, b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            data = self._read(ln)
            if op == 1:
                return data.decode()
            if op == 8:
                raise ConnectionError("websocket closed by peer")
            # ignore ping/pong/continuation for this use


class CDP:
    def __init__(self, port):
        for _ in range(50):
            try:
                tabs = json.load(urllib.request.urlopen(
                    f"http://localhost:{port}/json", timeout=2))
                page = next(t for t in tabs if t.get("type") == "page")
                break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("no CDP page target")
        self.ws = WS(page["webSocketDebuggerUrl"])
        self.mid = 0

    def cmd(self, method, params=None):
        self.mid += 1
        self.ws.send(json.dumps({"id": self.mid, "method": method,
                                 "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def js(self, expr):
        r = self.cmd("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True})
        res = r["result"]
        if res.get("subtype") == "error":
            raise RuntimeError("JS: " + res.get("description", "?"))
        return res.get("value")

    def nav(self, url):
        self.cmd("Page.navigate", {"url": url})
        time.sleep(1.2)

    def zoom(self, dsf, w, h):   # emulate browser zoom: viewport/dsf scale together
        self.cmd("Emulation.setDeviceMetricsOverride", {
            "width": w, "height": h, "deviceScaleFactor": dsf, "mobile": False})
        time.sleep(1.2)          # let the resolution-MQ watcher redraw

    def unzoom(self):
        self.cmd("Emulation.clearDeviceMetricsOverride")
        time.sleep(1.2)

    def dbg(self):
        return self.js("JSON.stringify(RULER_DEBUG())") and \
               json.loads(self.js("JSON.stringify(RULER_DEBUG())"))


# ---------- the tests ----------
FAILS = []


def check(name, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print(f"  [{tag}] {name}" + ("" if cond else f" — {detail}"))
    if not cond:
        FAILS.append(name)


def approx(a, b, tol):
    return abs(a - b) <= tol


def label_ink(c):
    """Count accent-coloured (number-label) pixels on the canvas."""
    return c.js("""
      (() => {
        const cv = document.getElementById('ruler');
        const g = cv.getContext('2d');
        const d = g.getImageData(0, 0, cv.width, cv.height).data;
        let n = 0;
        for (let i = 0; i < d.length; i += 4)
          if (d[i] > 150 && d[i+1] < 130 && d[i+2] < 130 && d[i+3] > 100) n++;
        return n;
      })()""")


def run(url):
    port = 9333
    prof = tempfile.mkdtemp(prefix="ruler-smoke-")
    chrome = shutil.which("chromium") or shutil.which("chromium-browser") \
        or shutil.which("google-chrome")
    assert chrome, "no chromium/chrome on PATH"
    proc = subprocess.Popen([
        chrome, "--headless", f"--remote-debugging-port={port}", "--no-sandbox",
        "--hide-scrollbars", "--window-size=1600,900",
        f"--user-data-dir={prof}", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        c = CDP(port)
        c.cmd("Page.enable")
        c.cmd("Network.enable")
        c.cmd("Network.setCacheDisabled", {"cacheDisabled": True})

        print("T0 old-schema storage is wiped once")
        c.nav(url)
        c.js("localStorage.clear();"
             "localStorage.setItem('ruler.ppi.v1','40');"
             "localStorage.setItem('ruler.devppi.v1','660');"
             "localStorage.setItem('ruler.calres.v1','{\"w\":9600,\"h\":5400}')")
        c.nav(url)
        check("v1 keys wiped",
              c.js("Object.keys(localStorage).filter(k =>"
                   " k.startsWith('ruler.') && k.includes('.v1')).length") == 0)
        check("schema stamped",
              c.js("localStorage.getItem('ruler.schema')") == "2")
        t0 = c.dbg()
        check("defaults after wipe", approx(t0["devPpi"], t0["defaultPpi"], 0.5),
              str(t0["devPpi"]))

        print("T1 clean load at 100%")
        c.nav(url)
        c.js("localStorage.clear()")
        c.nav(url)
        t1 = c.dbg()
        check("default devPpi == device-class default",
              approx(t1["devPpi"], t1["defaultPpi"], 0.5), json.dumps(t1))
        check("ppi == devPpi at dpr 1", approx(t1["ppi"], t1["devPpi"], 0.5))
        k1 = t1["ppi"] / 96
        check("band thickness == 160·k",
              approx(t1["bandCss"]["h"], round(160 * k1), 2), str(t1["bandCss"]))
        check("band spans ~95% of viewport",
              approx(t1["bandCss"]["w"], 0.95 * c.js("innerWidth"), 30))
        check("nothing persisted without user action",
              c.js("Object.keys(localStorage).filter(k =>"
                   " k.startsWith('ruler.') && k !== 'ruler.schema').length") == 0)
        check("number labels drawn", label_ink(c) > 100)
        check("calibrate button warns while uncalibrated",
              "Calibrate" in c.js("document.getElementById('toggleCal').textContent")
              and "warn" in c.js("document.getElementById('toggleCal').className"))

        print("T2 zoom to 500% after load (dynamic tracking)")
        c.zoom(5, 320, 180)
        t2 = c.dbg()
        check("dpr tracked without reload", t2["dpr"] == 5, str(t2["dpr"]))
        check("ppi drops by the zoom", approx(t2["ppi"], t1["ppi"] / 5, 0.5))
        check("physical width constant",
              approx(t2["bandDev"]["w"], t1["bandDev"]["w"], 10),
              f'{t2["bandDev"]} vs {t1["bandDev"]}')
        check("physical thickness constant",
              approx(t2["bandDev"]["h"], t1["bandDev"]["h"], 10))
        check("labels still drawn zoomed", label_ink(c) > 100)

        print("T3 reload while zoomed (zoom-independent estimate)")
        c.nav(url)
        t3 = c.dbg()
        check("state identical to pre-reload",
              approx(t3["ppi"], t2["ppi"], 0.5) and
              approx(t3["bandDev"]["w"], t2["bandDev"]["w"], 10), json.dumps(t3))
        check("native res not multiplied by zoom",
              t3["calRes"]["w"] == t1["calRes"]["w"], str(t3["calRes"]))

        print("T4 back to 100% (round trip)")
        c.unzoom()
        t4 = c.dbg()
        check("returns to the original render",
              approx(t4["ppi"], t1["ppi"], 0.5) and
              t4["bandCss"] == t1["bandCss"], json.dumps(t4))

        print("T5 stale stored estimates are discarded at load")
        c.js("localStorage.clear();"
             "localStorage.setItem('ruler.devppi.est.v2','660');"
             "localStorage.setItem('ruler.calres.v2','{\"w\":6400,\"h\":3600}')")
        c.nav(url)
        t5 = c.dbg()
        check("stored estimate ignored (fresh default)",
              approx(t5["devPpi"], t5["defaultPpi"], 0.5), str(t5["devPpi"]))
        check("stored res estimate ignored (fresh detect)",
              t5["calRes"]["w"] == c.js("screen.width"), str(t5["calRes"]))
        check("both stale keys deleted",
              c.js("localStorage.getItem('ruler.devppi.est.v2')") is None and
              c.js("localStorage.getItem('ruler.calres.v2')") is None)
        c.js("localStorage.clear();"
             "localStorage.setItem('ruler.devppi.v2','2000')")   # impossible calibration
        c.nav(url)
        t5c = c.dbg()
        check("garbage calibration discarded",
              not t5c["calibrated"] and approx(t5c["devPpi"], t5c["defaultPpi"], 0.5),
              json.dumps({"cal": t5c["calibrated"], "devPpi": t5c["devPpi"]}))

        print("T6 calibration round trip")
        c.js("localStorage.clear()")
        c.nav(url)
        c.js("(() => { const s = document.getElementById('calSlider');"
             " s.value = 600; s.dispatchEvent(new Event('input'));"
             " document.getElementById('saveCal').click(); })()")
        t6 = c.dbg()
        check("slider calibrates (600 dev px card)",
              approx(t6["devPpi"], 600 / 3.3701, 1) and t6["calibrated"],
              str(t6["devPpi"]))
        check("calibrate button turns green when calibrated",
              c.js("document.getElementById('toggleCal').textContent") == "✓ Calibrated"
              and "ok" in c.js("document.getElementById('toggleCal').className"))
        c.js("document.querySelector('#infoSize .act').click()")
        t6b = c.dbg()
        check("↺ reset restores the estimate",
              approx(t6b["devPpi"], t6b["defaultPpi"], 0.5) and not t6b["calibrated"],
              str(t6b["devPpi"]))
        c.js("document.querySelector('#infoRes .hot').click()")
        c.js("(() => { const i = document.querySelectorAll('#infoRes input.editin');"
             " i[0].value='2560'; i[1].value='1440';"
             " i[1].dispatchEvent(new KeyboardEvent('keydown',"
             "   {key:'Enter', bubbles:true})); })()")
        time.sleep(0.4)
        c.nav(url)
        t6c = c.dbg()
        check("user-typed native res survives reload",
              t6c["calRes"]["w"] == 2560, str(t6c["calRes"]))
        c.js("document.querySelector('#infoRes .act').click()")
        t6d = c.dbg()
        check("↺ redetect restores detected res",
              t6d["calRes"]["w"] == c.js("screen.width"), str(t6d["calRes"]))

        print("T6b calculation exactness: drawn scale == devPpi to <0.1%")
        c.js("localStorage.clear()")
        c.nav(url)
        calc = json.loads(c.js(
            "(() => { const d = RULER_DEBUG();"
            " return JSON.stringify({"
            "  ppi: d.ppi, devPpi: d.devPpi, dpr: d.dpr,"
            "  cmDev: d.ppi / 2.54 * d.dpr,"          # drawn cm in device px
            "  trueCmDev: d.devPpi / 2.54 }); })()"))
        check("1 drawn cm == devPpi/2.54 device px (no scale drift)",
              approx(calc["cmDev"], calc["trueCmDev"], calc["trueCmDev"] * 0.001),
              json.dumps(calc))
        # touch devices must not engage the outer/inner zoom snap (a misfired
        # 0.9 snap would inflate the estimate ~11%)
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": True, "maxTouchPoints": 5})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 393, "height": 852, "deviceScaleFactor": 3, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        tt = c.dbg()
        check("touch: estimate == default × dpr exactly (zoom snap pinned to 1)",
              approx(tt["devPpi"], tt["defaultPpi"] * 3, 0.5),
              json.dumps({"devPpi": tt["devPpi"], "default": tt["defaultPpi"]}))
        c.cmd("Emulation.clearDeviceMetricsOverride")
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": False, "maxTouchPoints": 1})
        c.js("localStorage.clear()")
        c.nav(url)

        print("T6b2 panel diagonal entry calibrates (major tunable, first)")
        c.js("localStorage.clear()")
        c.nav(url)
        c.js("document.getElementById('toggleCal').click();"
             "document.getElementById('diagIn').value='11.6';"
             "document.getElementById('diagApply').click()")
        t6d2 = c.dbg()
        import math as _m
        exp_d = _m.hypot(t6d2["calRes"]["w"], t6d2["calRes"]["h"]) / 11.6
        check("devPpi == hypot(native)/diagonal and saved",
              approx(t6d2["devPpi"], exp_d, 1) and t6d2["calibrated"],
              f'{t6d2["devPpi"]} vs {exp_d:.0f}')
        check("display size listed first in readouts",
              c.js("document.querySelector('.info div .k').textContent")
              == "Display size")

        print("T6c real-ruler cross-check calibrates")
        c.js("localStorage.clear()")
        c.nav(url)
        base = c.dbg()["devPpi"]
        c.js("document.getElementById('toggleCal').click();"
             "document.getElementById('ckSite').value='30';"
             "document.getElementById('ckReal').value='30.4';"
             "document.getElementById('ckApply').click()")
        t6e = c.dbg()
        check("devPpi scaled by 30/30.4 and saved",
              approx(t6e["devPpi"], base * 30 / 30.4, 0.5) and t6e["calibrated"],
              f'{t6e["devPpi"]} vs {base * 30 / 30.4}')

        print("T6d known device (UA-CH model) gets its exact panel density")
        c.js("localStorage.clear()")
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36"
                         " (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
            "userAgentMetadata": {
                "brands": [{"brand": "Chromium", "version": "126"}],
                "fullVersionList": [{"brand": "Chromium", "version": "126.0.0.0"}],
                "platform": "Android", "platformVersion": "14",
                "architecture": "", "model": "SM-S928B", "mobile": True,
                "bitness": "", "wow64": False}})
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": True, "maxTouchPoints": 5})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 412, "height": 915, "deviceScaleFactor": 3.5, "mobile": True})
        c.nav(url)
        time.sleep(1.0)                              # async UA-CH lookup + redraw
        t6f = c.dbg()
        import math
        exp = math.hypot(412 * 3.5, 915 * 3.5) / 6.79
        check("S24 Ultra density from 6.79in diagonal",
              approx(t6f["devPpi"], exp, 2), f'{t6f["devPpi"]} vs {exp:.0f}')
        # Tab S8 Ultra (SM-X906B): 14.6in panel at dpr 2, 924x1480 viewport
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36"
                         " (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "userAgentMetadata": {
                "brands": [{"brand": "Chromium", "version": "126"}],
                "fullVersionList": [{"brand": "Chromium", "version": "126.0.0.0"}],
                "platform": "Android", "platformVersion": "14",
                "architecture": "", "model": "SM-X906B", "mobile": False,
                "bitness": "", "wow64": False}})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 924, "height": 1480, "deviceScaleFactor": 2, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        time.sleep(1.0)
        t6g = c.dbg()
        exp2 = math.hypot(924 * 2, 1480 * 2) / 14.6
        check("Tab S8 Ultra density from 14.6in diagonal",
              approx(t6g["devPpi"], exp2, 2), f'{t6g["devPpi"]} vs {exp2:.0f}')
        check("detection surfaced in readout",
              "SM-X906B" in c.js("document.getElementById('infoSize').textContent"))
        check("calibrate button shows the matched device",
              "SM-X906B" in c.js("document.getElementById('toggleCal').textContent"))
        c.cmd("Emulation.clearDeviceMetricsOverride")
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": False, "maxTouchPoints": 1})
        c.cmd("Emulation.setUserAgentOverride", {"userAgent": ""})
        c.js("localStorage.clear()")
        c.nav(url)

        print("T6e Apple panel heuristics (iPhone 2x/3x, iPad mini, iPadOS+mouse, Mac Retina)")
        # iPhone 15 (393x852 @ 3x -> 6.12in exact)
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X)"
                         " AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"})
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": True, "maxTouchPoints": 5})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 393, "height": 852, "screenWidth": 393, "screenHeight": 852,
            "deviceScaleFactor": 3, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        tip3 = c.dbg()
        exp_ip3 = math.hypot(393 * 3, 852 * 3) / 6.12
        check("iPhone 15 3x matched (6.12in exact)",
              approx(tip3["devPpi"], exp_ip3, 2) and tip3["knownDiag"] == 6.12,
              json.dumps({"devPpi": tip3["devPpi"], "exp": round(exp_ip3, 1), "diag": tip3["knownDiag"]}))
        # iPhone XR/11 (414x896 @ 2x -> 6.06in exact, ~326 ppi)
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 414, "height": 896, "screenWidth": 414, "screenHeight": 896,
            "deviceScaleFactor": 2, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        tip2 = c.dbg()
        exp_ip2 = math.hypot(414 * 2, 896 * 2) / 6.06
        check("iPhone XR/11 2x matched (6.06in exact)",
              approx(tip2["devPpi"], exp_ip2, 2) and tip2["knownDiag"] == 6.06,
              json.dumps({"devPpi": tip2["devPpi"], "exp": round(exp_ip2, 1), "diag": tip2["knownDiag"]}))
        # iPad mini 6/A17 with Macintosh UA + touch (iPadOS desktop UA)
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
                         " AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15"})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 744, "height": 1133, "screenWidth": 744, "screenHeight": 1133,
            "deviceScaleFactor": 2, "mobile": False})
        c.js("localStorage.clear()")
        c.nav(url)
        tipadm = c.dbg()
        exp_ipadm = math.hypot(744 * 2, 1133 * 2) / 8.3
        check("iPad mini (iPadOS Macintosh UA + touch) matched (8.3in exact)",
              approx(tipadm["devPpi"], exp_ipadm, 2) and tipadm["knownDiag"] == 8.3,
              json.dumps({"devPpi": tipadm["devPpi"], "exp": round(exp_ipadm, 1), "diag": tipadm["knownDiag"]}))
        # MacBook Pro 14.2in (1512x982 @ 2x, desktop Safari/Chrome, maxTouchPoints=0)
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": False, "maxTouchPoints": 1})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1512, "height": 982, "screenWidth": 1512, "screenHeight": 982,
            "deviceScaleFactor": 2, "mobile": False})
        c.js("localStorage.clear()")
        c.nav(url)
        tmbp = c.dbg()
        exp_mbp = math.hypot(1512 * 2, 982 * 2) / 14.2
        check("MacBook Pro 14.2in matched (14.2in exact, ~254 devPpi)",
              approx(tmbp["devPpi"], exp_mbp, 2) and tmbp["knownDiag"] == 14.2,
              json.dumps({"devPpi": tmbp["devPpi"], "exp": round(exp_mbp, 1), "diag": tmbp["knownDiag"]}))
        check("Safari desktop skips outerWidth zoom snap (zoomEst is None)",
              tmbp["zoomEst"] is None, str(tmbp["zoomEst"]))
        # MacBook Air 13.6in (1470x956 @ 2x -> 13.6in exact, ~258 devPpi)
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1470, "height": 956, "screenWidth": 1470, "screenHeight": 956,
            "deviceScaleFactor": 2, "mobile": False})
        c.js("localStorage.clear()")
        c.nav(url)
        tmba = c.dbg()
        exp_mba = math.hypot(1470 * 2, 956 * 2) / 13.6
        check("MacBook Air 13.6in matched (13.6in exact, ~258 devPpi)",
              approx(tmba["devPpi"], exp_mba, 2) and tmba["knownDiag"] == 13.6,
              json.dumps({"devPpi": tmba["devPpi"], "exp": round(exp_mba, 1), "diag": tmba["knownDiag"]}))

        print("T6f Android foldable dual-diagonal & high-DPI calibration survival")
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36"
                         " (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
            "userAgentMetadata": {
                "brands": [{"brand": "Chromium", "version": "126"}],
                "fullVersionList": [{"brand": "Chromium", "version": "126.0.0.0"}],
                "platform": "Android", "platformVersion": "14",
                "architecture": "", "model": "SM-F956B", "mobile": True,
                "bitness": "", "wow64": False}})
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": True, "maxTouchPoints": 5})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 344, "height": 882, "screenWidth": 344, "screenHeight": 882,
            "deviceScaleFactor": 2.625, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        time.sleep(1.0)
        tfold_c = c.dbg()
        check("Z Fold 6 cover screen uses 6.3in diagonal",
              tfold_c["knownDiag"] == 6.3, str(tfold_c["knownDiag"]))
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 690, "height": 829, "screenWidth": 690, "screenHeight": 829,
            "deviceScaleFactor": 2.625, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        time.sleep(1.0)
        tfold_i = c.dbg()
        check("Z Fold 6 inner screen uses 7.6in diagonal",
              tfold_i["knownDiag"] == 7.6, str(tfold_i["knownDiag"]))
        # Android UA-string fallback (Samsung Internet / WebView without UA-CH model)
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (Linux; Android 14; Pixel 9 Pro Build/AD1A)"
                         " AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Mobile Safari/537.36"})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 412, "height": 915, "screenWidth": 412, "screenHeight": 915,
            "deviceScaleFactor": 3, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        time.sleep(1.0)
        tpix = c.dbg()
        check("Android UA fallback matches Pixel 9 Pro (6.24in) without UA-CH",
              tpix["knownDiag"] == 6.24, str(tpix["knownDiag"]))
        c.cmd("Emulation.clearDeviceMetricsOverride")
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": False, "maxTouchPoints": 1})
        c.cmd("Emulation.setUserAgentOverride", {"userAgent": ""})
        # Valid 505 devPpi phone calibration survives load at dpr=1 (schema stamped),
        # while impossible 2000 devPpi is still discarded by the sanity guard
        c.js("localStorage.clear(); localStorage.setItem('ruler.schema','2');"
             "localStorage.setItem('ruler.devppi.v2','505')")
        c.nav(url)
        thi = c.dbg()
        check("valid 505 devPpi calibration survives dpr=1 load",
              thi["calibrated"] and approx(thi["devPpi"], 505, 0.5),
              json.dumps({"cal": thi["calibrated"], "devPpi": thi["devPpi"]}))
        c.js("localStorage.setItem('ruler.schema','2');"
             "localStorage.setItem('ruler.devppi.v2','2000')")
        c.nav(url)
        tbad = c.dbg()
        check("impossible 2000 devPpi calibration discarded even with current schema",
              not tbad["calibrated"] and approx(tbad["devPpi"], tbad["defaultPpi"], 0.5),
              json.dumps({"cal": tbad["calibrated"], "devPpi": tbad["devPpi"]}))
        c.js("localStorage.clear()")
        c.nav(url)

        print("T6g empirical live transitions (monitor switch, foldable unfold, Firefox zoom, slider)")
        # Live monitor switch: MacBook Pro 14.2in (2x) -> external 1080p (1x) WITHOUT reload
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
                         " AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15"})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1512, "height": 982, "screenWidth": 1512, "screenHeight": 982,
            "deviceScaleFactor": 2, "mobile": False})
        c.js("localStorage.clear()")
        c.nav(url)
        tm1 = c.dbg()
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1920, "height": 1080, "screenWidth": 1920, "screenHeight": 1080,
            "deviceScaleFactor": 1, "mobile": False})
        time.sleep(1.2)
        tm2 = c.dbg()
        check("live monitor switch clears MacBook match and re-estimates without reload",
              tm1["knownDiag"] == 14.2 and tm2["knownDiag"] is None
              and approx(tm2["devPpi"], tm2["defaultPpi"], 1),
              json.dumps({"before": tm1["devPpi"], "after": tm2["devPpi"],
                          "default": tm2["defaultPpi"], "diag": tm2["knownDiag"]}))
        # Live Safari OS-scale switch at identical logical res (2560x1440 @ 2x -> 1x)
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 2560, "height": 1440, "screenWidth": 2560, "screenHeight": 1440,
            "deviceScaleFactor": 2, "mobile": False})
        time.sleep(1.2)
        ts2x = c.dbg()
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 2560, "height": 1440, "screenWidth": 2560, "screenHeight": 1440,
            "deviceScaleFactor": 1, "mobile": False})
        time.sleep(1.2)
        ts1x = c.dbg()
        check("Safari live 2x->1x monitor switch at same logical res re-estimates",
              ts2x["osScale"] == 2 and ts1x["osScale"] == 1
              and ts2x["devPpi"] > ts1x["devPpi"] * 1.5,
              json.dumps({"s2x": ts2x["devPpi"], "s1x": ts1x["devPpi"]}))
        # Live foldable unfold: Z Fold 6 cover (6.3in) -> inner (7.6in) WITHOUT reload
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (Linux; Android 14; SM-F956B Build/UP1A)"
                         " AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Mobile Safari/537.36"})
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": True, "maxTouchPoints": 5})
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 344, "height": 882, "screenWidth": 344, "screenHeight": 882,
            "deviceScaleFactor": 2.625, "mobile": True})
        c.js("localStorage.clear()")
        c.nav(url)
        time.sleep(1.0)
        tf1 = c.dbg()
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 690, "height": 829, "screenWidth": 690, "screenHeight": 829,
            "deviceScaleFactor": 2.625, "mobile": True})
        time.sleep(1.2)
        tf2 = c.dbg()
        check("live foldable unfold switches 6.3in -> 7.6in without reload",
              tf1["knownDiag"] == 6.3 and tf2["knownDiag"] == 7.6,
              json.dumps({"before": tf1["knownDiag"], "after": tf2["knownDiag"]}))
        # Firefox desktop skips outerWidth zoom snap
        c.cmd("Emulation.setTouchEmulationEnabled",
              {"enabled": False, "maxTouchPoints": 1})
        c.cmd("Emulation.setUserAgentOverride", {
            "userAgent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"})
        c.cmd("Emulation.clearDeviceMetricsOverride")
        c.js("localStorage.clear()")
        c.nav(url)
        tff = c.dbg()
        check("Firefox desktop skips outerWidth zoom snap (zoomEst is None)",
              tff["zoomEst"] is None, str(tff["zoomEst"]))
        # Slider max stays stable while dragging on 1x desktop
        c.cmd("Emulation.setUserAgentOverride", {"userAgent": ""})
        c.js("localStorage.clear()")
        c.nav(url)
        smax = json.loads(c.js(
            "(() => { const s = document.getElementById('calSlider');"
            " const m1 = s.max; s.value = '500'; s.dispatchEvent(new Event('input'));"
            " const m2 = s.max; s.value = '900'; s.dispatchEvent(new Event('input'));"
            " const m3 = s.max; return JSON.stringify([m1, m2, m3]); })()"))
        check("calibration slider max stays stable during drag on 1x desktop",
              smax[0] == smax[1] == smax[2] == "1200", str(smax))
        # Same-DPR monitor switch without window resize (1920x1080 -> 2560x1440 at 1x)
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1000, "height": 700, "screenWidth": 1920, "screenHeight": 1080,
            "deviceScaleFactor": 1, "mobile": False})
        c.js("localStorage.clear()")
        c.nav(url)
        tsd1 = c.dbg()
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 1000, "height": 700, "screenWidth": 2560, "screenHeight": 1440,
            "deviceScaleFactor": 1, "mobile": False})
        time.sleep(1.2)
        tsd2 = c.dbg()
        check("same-DPR monitor switch without resize updates calRes live",
              tsd1["calRes"]["w"] == 1920 and tsd2["calRes"]["w"] == 2560,
              json.dumps({"before": tsd1["calRes"], "after": tsd2["calRes"]}))
        c.cmd("Emulation.clearDeviceMetricsOverride")
        # Reset button syncs diagIn input box back to auto-estimated diagonal
        c.js("localStorage.clear()")
        c.nav(url)
        c.js("document.getElementById('toggleCal').click();"
             "document.getElementById('diagIn').value='11.6';"
             "document.getElementById('diagApply').click();"
             "document.getElementById('resetCal').click()")
        time.sleep(0.2)
        dval = float(c.js("document.getElementById('diagIn').value"))
        check("reset button syncs diagIn back to auto-estimated diagonal",
              not approx(dval, 11.6, 0.2), str(dval))
        c.js("localStorage.clear()")
        c.nav(url)

        print("T7 fresh load at any zoom gives the same physical ruler")
        for dsf, w, h in [(5, 320, 180), (2, 800, 450), (0.5, 3200, 1800)]:
            c.js("localStorage.clear()")
            c.zoom(dsf, w, h)
            c.nav(url)
            tz = c.dbg()
            check(f"load at {int(dsf*100)}%: devPpi zoom-independent",
                  approx(tz["devPpi"], t1["devPpi"], 1),
                  f'{tz["devPpi"]} vs {t1["devPpi"]}')
            check(f"load at {int(dsf*100)}%: native res stable",
                  tz["calRes"]["w"] == t1["calRes"]["w"], str(tz["calRes"]))
            c.unzoom()
        c.js("localStorage.clear()")
        c.nav(url)

        print("T7b theme toggle cycles auto→light→dark and persists")
        c.js("localStorage.clear()")
        c.nav(url)
        check("starts on auto (no data-theme attr)",
              c.dbg()["theme"] == "auto" and
              c.js("document.documentElement.getAttribute('data-theme')") is None)
        c.js("document.getElementById('toggleTheme').click()")
        check("light forced regardless of OS preference",
              c.js("document.documentElement.getAttribute('data-theme')") == "light" and
              c.js("getComputedStyle(document.body).backgroundColor") == "rgb(244, 245, 247)")
        c.js("document.getElementById('toggleTheme').click()")
        check("dark forced",
              c.js("document.documentElement.getAttribute('data-theme')") == "dark" and
              c.js("getComputedStyle(document.body).backgroundColor") == "rgb(15, 17, 21)")
        c.nav(url)
        check("theme persists across reload", c.dbg()["theme"] == "dark")
        c.js("document.getElementById('toggleTheme').click()")   # back to auto
        check("cycles back to auto", c.dbg()["theme"] == "auto")

        print("T7c calibrate opens straight into the display-size flow")
        c.js("localStorage.clear()")
        c.nav(url)
        c.js("document.getElementById('toggleCal').click()")
        check("size flow visible without a second click",
              not c.js("document.getElementById('calSize').hidden") and
              c.js("document.getElementById('calCard').hidden"))

        print("T7d narrow vertical: readouts rotate in beside a centred band")
        c.js("localStorage.clear()")
        c.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 420, "height": 900, "deviceScaleFactor": 2, "mobile": True})
        c.nav(url)
        c.js("document.getElementById('ruler').click()")
        time.sleep(0.6)
        ngeo = json.loads(c.js(
            "(() => { const r = document.getElementById('ruler').getBoundingClientRect();"
            " const i = document.querySelector('.info');"
            " const ib = i.getBoundingClientRect();"
            " return JSON.stringify({mid: r.left + r.width / 2, vw: innerWidth,"
            "  right: r.right, infoLeft: ib.left,"
            "  writing: getComputedStyle(i).writingMode,"
            "  infoShown: getComputedStyle(i).display !== 'none'}); })()"))
        check("readouts rotated in beside the band (not dropped)",
              ngeo["infoShown"] and ngeo["writing"].startswith("vertical"),
              json.dumps(ngeo))
        check("rotated readouts clear the band",
              ngeo["infoLeft"] >= ngeo["right"], json.dumps(ngeo))
        check("band centred", approx(ngeo["mid"], ngeo["vw"] * 0.5, ngeo["vw"] * 0.02),
              json.dumps(ngeo))
        c.cmd("Emulation.clearDeviceMetricsOverride")
        c.js("localStorage.clear()")
        c.nav(url)

        print("T8 orientation")
        c.js("localStorage.clear()")
        c.nav(url)
        c.js("document.getElementById('ruler').click()")
        time.sleep(0.4)
        t7 = c.dbg()
        check("canvas click rotates", t7["orientation"] == "vertical")
        check("orientation persists",
              c.js("localStorage.getItem('ruler.orient.v1')") == "vertical")
        check("vertical band thickness == 160·k",
              approx(t7["bandCss"]["w"], round(160 * t7["ppi"] / 96), 2),
              str(t7["bandCss"]))
        vgeo = json.loads(c.js(
            "(() => { const r = document.getElementById('ruler').getBoundingClientRect();"
            " const b = document.getElementById('toggleCal').getBoundingClientRect();"
            " const h = document.querySelector('header h1').getBoundingClientRect();"
            " const btn = document.getElementById('toggleTheme').getBoundingClientRect();"
            " return JSON.stringify({top: r.top, h: r.height, vh: innerHeight,"
            "  badgeRight: b.right, rulerRight: r.right, titleRight: h.right,"
            "  btnLeft: btn.left, rulerLeft: r.left}); })()"))
        check("vertical band uses ~full height (wide viewport)",
              vgeo["h"] > vgeo["vh"] * 0.95, json.dumps(vgeo))
        check("vertical band is centred",
              approx(vgeo["rulerLeft"] + (vgeo["rulerRight"] - vgeo["rulerLeft"]) / 2,
                     c.js("innerWidth") / 2, 4), json.dumps(vgeo))
        check("header title clears the band on the left",
              vgeo["titleRight"] <= vgeo["rulerLeft"], json.dumps(vgeo))
        check("header buttons clear the band on the right",
              vgeo["btnLeft"] >= vgeo["rulerRight"], json.dumps(vgeo))
        geo = json.loads(c.js(
            "(() => { const r = document.getElementById('ruler').getBoundingClientRect();"
            " const i = document.querySelector('.info').getBoundingClientRect();"
            " return JSON.stringify({rulerMid: r.left + r.width / 2, rulerRight: r.right,"
            "  infoLeft: i.left, vw: innerWidth}); })()"))
        check("vertical ruler centred",
              approx(geo["rulerMid"], geo["vw"] * 0.5, geo["vw"] * 0.02), json.dumps(geo))
        check("info sits to the RIGHT of the ruler",
              geo["infoLeft"] >= geo["rulerRight"], json.dumps(geo))
        check("vertical mode hides .lede behind the ruler",
              c.js("getComputedStyle(document.querySelector('.lede')).display") == "none")

        print("T9 keyboard & panel UX (Enter, Escape, mutual exclusion, aria-expanded)")
        c.js("localStorage.clear()")
        c.nav(url)
        c.js("document.getElementById('toggleCal').click()")
        check("toggleCal sets aria-expanded=true",
              c.js("document.getElementById('toggleCal').getAttribute('aria-expanded')") == "true")
        c.js("(() => { const i = document.getElementById('diagIn');"
             " i.value = '27'; i.dispatchEvent(new KeyboardEvent('keydown',"
             "   {key:'Enter', bubbles:true})); })()")
        t9d = c.dbg()
        exp27 = math.hypot(t9d["calRes"]["w"], t9d["calRes"]["h"]) / 27
        check("Enter in diagIn calibrates and saves",
              t9d["calibrated"] and approx(t9d["devPpi"], exp27, 1),
              f'{t9d["devPpi"]} vs {exp27:.1f}')
        c.js("document.getElementById('helpbtn').click()")
        check("opening Help closes Calibrate panel",
              c.js("document.getElementById('calPanel').hidden") is True
              and c.js("document.getElementById('helpPanel').hidden") is False)
        c.js("document.getElementById('toggleCal').click()")
        check("opening Calibrate closes Help panel",
              c.js("document.getElementById('helpPanel').hidden") is True
              and c.js("document.getElementById('calPanel').hidden") is False)
        c.js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true}))")
        check("Escape closes Calibrate panel and resets aria-expanded",
              c.js("document.getElementById('calPanel').hidden") is True
              and c.js("document.getElementById('toggleCal').getAttribute('aria-expanded')") == "false")
        c.js("localStorage.clear()")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        shutil.rmtree(prof, ignore_errors=True)

    print(f"\n{'FAIL' if FAILS else 'PASS'}: "
          f"{len(FAILS)} failure(s)" + (f" — {FAILS}" if FAILS else ""))
    return 1 if FAILS else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--url", default=f"file://{repo}/public/index.html")
    args = ap.parse_args()
    sys.exit(run(args.url))
