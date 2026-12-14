"""Logging a value looks the same to a page whether or not automation is attached.

Playwright enables the Runtime domain, so the inspector describes every value a
page logs. Each probe counts the page code that runs, or what a later read of
the same value sees. The control is the same browser started with no client.
"""

from __future__ import annotations

import http.server
import json
import os
import queue
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, Tuple

import pytest
from playwright.sync_api import sync_playwright

from _procs import options

PROBES = r"""
function probes(){
  const out={}; const log=(v)=>console.debug(v);
  const hooked=(f)=>{let n=0;const o=Error.prepareStackTrace;Error.prepareStackTrace=()=>{n++;return 'x'};try{f()}finally{Error.prepareStackTrace=o}return n};
  out.hook=hooked(()=>log(new Error('p')));
  out.hookNested=hooked(()=>log({e:new Error('p')}));
  out.hookArray=hooked(()=>log([new Error('p')]));
  {const e=new Error('p');log(e);out.hookAfterLog=hooked(()=>e.stack);}
  {const e=new Error('p');log({e});out.hookAfterNestedLog=hooked(()=>e.stack);}
  {let n=0;const e=new Error('p');Object.defineProperty(e,'name',{get(){n++;return 'N'}});log(e);out.ownName=n;}
  for(const k of ['name','message']){let n=0;class E extends Error{};Object.defineProperty(E.prototype,k,{get(){n++;return 'N'}});const e=new E();log(e);out['proto_'+k]=n;}
  const traps=(make)=>{const c={};const h=new Proxy({}, {get(_,t){return (...a)=>{c[t]=(c[t]||0)+1;return Reflect[t](...a)}}});log(make(new Proxy({a:1},h)));return c};
  out.proxy=traps(p=>p);
  out.proxyProto=traps(p=>Object.create(p));
  out.proxyInObject=traps(p=>({p}));
  out.proxyErrorProto=traps(p=>Object.setPrototypeOf(new Error('p'),p));
  out.proxyArrayProto=traps(p=>Object.setPrototypeOf([1],p));
  out.proxyFunctionProto=traps(p=>Object.setPrototypeOf(function(){},p));
  {let n=0;log({get a(){n++;return 1}});out.getter=n;}
  {let n=0;class A{get a(){n++;return 1}};log(new A());out.protoGetter=n;}
  {let n=0;const d=new Date();d.toString=()=>{n++;return 'd'};d[Symbol.toPrimitive]=()=>{n++;return 'd'};log(d);out.date=n;}
  {let n=0;const r=/a/;Object.defineProperty(r,'flags',{get(){n++;return ''}});Object.defineProperty(r,'source',{get(){n++;return ''}});r.toString=()=>{n++;return ''};log(r);out.regexp=n;}
  {let n=0;const f=function(){};f.toString=()=>{n++;return ''};log(f);out.func=n;}
  {let n=0;const m=new Map([[1,2]]);Object.defineProperty(m,'size',{get(){n++;return 1}});log(m);out.map=n;}
  {let n=0;const a=new Uint8Array(2);Object.defineProperty(a,'length',{get(){n++;return 1}});log(a);out.typed=n;}
  return out;
}
"""
PAGE = """<!doctype html><script src="/probes.js"></script><script>
  const page = probes();
  new Worker("/worker.js").onmessage = ({data}) =>
    fetch("/report", {method: "POST", body: JSON.stringify({page, worker: data})});
</script>"""
FILES = {
    "/": ("text/html", PAGE),
    "/probes.js": ("text/javascript", PROBES),
    "/worker.js": ("text/javascript", PROBES + "postMessage(probes());"),
}


@pytest.fixture
def site() -> Iterator[Tuple[str, "queue.Queue[Dict[str, Any]]"]]:
    reports: "queue.Queue[Dict[str, Any]]" = queue.Queue()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            kind, body = FILES.get(self.path, ("text/plain", ""))
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self) -> None:  # noqa: N802
            reports.put(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/", reports
    server.shutdown()
    thread.join()


def test_a_logged_value_does_not_show_that_automation_is_attached(
        binary: Path, tmp_path: Path, site: Tuple[str, "queue.Queue[Dict[str, Any]]"]) -> None:
    url, reports = site
    launch = options(binary)
    control = subprocess.Popen(
        [str(binary), *launch["args"], "--headless=new", "--no-sandbox", f"--user-data-dir={tmp_path}", url],
        env={**os.environ, **{key: str(value) for key, value in launch["env"].items()}},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        unattended = reports.get(timeout=60)
    finally:
        control.terminate()
        control.wait()
    # The probes do see page code run.
    assert unattended["page"]["hookAfterLog"] == 1 and unattended["page"]["proto_name"] == 1, unattended

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**launch)
        try:
            browser.new_page().goto(url)
            assert reports.get(timeout=60) == unattended
        finally:
            browser.close()


def test_playwright_still_reads_a_logged_error(binary: Path) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary))
        try:
            page = browser.new_page()
            with page.expect_console_message() as message:
                page.evaluate("() => { function thrower() { console.log(new TypeError('boom')); } thrower(); }")
            assert message.value.text.startswith("TypeError: boom\n    at thrower"), message.value.text
            with page.expect_event("pageerror") as error:
                page.evaluate("() => { setTimeout(() => { throw new RangeError('late'); }); }")
            assert (error.value.name, error.value.message) == ("RangeError", "late")
        finally:
            browser.close()


@pytest.mark.parametrize("logged, text", [
    ("{foo: 'bar', [Symbol('s')]: 1}", "{foo: bar, Symbol(s): 1}"),
    ("[1, 'a', {x: 1}, [2]]", "[1, a, Object, Array(1)]"),
    ("{get a() { return 1; }, b: 2}", "{a: undefined, b: 2}"),
    ("document.querySelectorAll('*')", "[html, head, body]"),
])
def test_playwright_still_reads_what_a_logged_object_holds(binary: Path, logged: str, text: str) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**options(binary))
        try:
            page = browser.new_page()
            with page.expect_console_message() as message:
                page.evaluate("() => console.log(%s)" % logged)
            assert message.value.text == text
        finally:
            browser.close()
