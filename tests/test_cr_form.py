"""The real browser steps against a local imitation of the Content Rewards form (never the live site)."""
import pytest

pytest.importorskip("playwright")
from clipagent import cr_submit

PAGE = """<!doctype html><title>Campaign</title><body>
<button id=o>Submit clip</button><div id=d role=dialog aria-label="Submit clip" hidden>
<p>The post must be from a linked account, not already submitted, and posted within the last 30 minutes.</p>
<input type=url aria-label="Clip link" placeholder="Paste a link">
<label><input type=checkbox> I've read the requirements and accept that non-compliant clips may be auto-rejected.</label>
<p id=m></p><button id=s disabled>Submit clip</button></div>
<script>
const $=x=>document.querySelector(x), ok=()=>{$('#s').disabled=!($('input[type=url]').value && $('input[type=checkbox]').checked)};
document.querySelectorAll('input').forEach(i=>i.oninput=i.onchange=ok);
setTimeout(()=>$('#o').onclick=()=>$('#d').hidden=false, 1500);          // dead until the page has loaded, like the real one
$('#s').onclick=()=>{ window.sent=(window.sent||0)+1; setTimeout(()=>{%s},300) };
</script>"""


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = cr_submit._browser(p, headless=True)
        yield b
        b.close()


def run(browser, html, wait_ms=6000):
    page = browser.new_page()
    page.route("**/*", lambda r: r.fulfill(body=html, content_type="text/html; charset=utf-8"))
    try:
        return cr_submit.submit_on_page(page, "https://contentrewards.com/c/campaigns/x", "https://www.instagram.com/reel/A/", wait_ms), page
    except Exception as e:
        e.sent = page.evaluate("window.sent||0")
        raise


def test_submits_once_when_form_closes(browser):
    said, page = run(browser, PAGE % "$('#d').hidden=true")
    assert said == "submitted" and page.evaluate("window.sent") == 1
    assert page.locator("input[type=url]").input_value() == "https://www.instagram.com/reel/A/"


def test_already_submitted_counts_as_done(browser):
    assert run(browser, PAGE % "$('#m').textContent='This clip was already submitted'")[0] == "already submitted"


def test_refusal_is_reported_not_retried(browser):
    with pytest.raises(cr_submit.SubmitRefused, match="too old"):
        run(browser, PAGE % "$('#m').textContent='This clip is too old'")


def test_silence_is_not_success(browser):
    with pytest.raises(RuntimeError, match="no answer") as e:
        run(browser, PAGE % "", 3000)
    assert e.value.sent == 1


@pytest.mark.parametrize("html", ["<title>Just a moment...</title>", "<title>x</title><button>Log in</button>"])
def test_human_check_or_signed_out_stops(browser, html):
    with pytest.raises(cr_submit.NeedsYou):
        run(browser, html, 1500)


NOTICE = """<script>
const d=document.querySelector('#d'), all=[...d.children]; all.forEach(e=>e.hidden=true);
const n=document.createElement('div'); n.innerHTML='<p>Before you submit</p><p>Updated %s ago</p><p>%s</p><p>Hold the button to confirm</p><button>Hold to confirm</button>'; d.append(n);
let t; n.querySelector('button').onmousedown=()=>t=setTimeout(()=>{n.remove(); all.forEach(e=>e.hidden=false)},1000);
n.querySelector('button').onmouseup=()=>clearTimeout(t);
</script>"""


def test_only_a_notice_you_approved_is_confirmed(browser, session):
    from clipagent.db import session_scope
    from clipagent.models import SystemFlag
    page = PAGE % "$('#d').hidden=true"
    with pytest.raises(cr_submit.NewNotice, match="Link in bio") as e:
        run(browser, page + NOTICE % ("1d", "Link in bio"))
    assert e.value.sent == 0
    with session_scope() as s:
        cr_submit.approve_notice(s, s.get(SystemFlag, cr_submit.NEW_NOTICE).value["text"])
    assert run(browser, page + NOTICE % ("3d", "Link in bio"))[0] == "submitted"        # same rules, another day
    with pytest.raises(cr_submit.NewNotice):
        run(browser, page + NOTICE % ("1d", "Link in bio and a new rule"))
