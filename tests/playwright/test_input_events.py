"""Input that Playwright drives reaches the page as a person's input does.

0038, 0039, 0040, 0062, 0063 and 0064 in docs/PATCHES.md.
"""

from playwright.async_api import Page

from tests.server import Server

# What one wheel notch gives in Chromium's native event builders, per OS: the
# pixels it scrolls, and the CSS pixels of mouse.wheel() that make one notch.
NOTCH = {"Win32": (100, 100), "MacIntel": (40, 40)}
LINUX_NOTCH = (120, 100)

# Tall enough that no case here meets Chromium's clamp of one wheel event to the
# scroller's visible height.
WHEEL_LOG = """
    <div id="s" style="width: 300px; height: 600px; overflow: auto">
      <div style="width: 3000px; height: 3000px"></div>
    </div>
    <script>
      window.log = [];
      const s = document.getElementById('s');
      s.addEventListener('wheel', e => log.push(['wheel', e.deltaY, e.wheelDeltaY, e.deltaMode]));
      s.addEventListener('scrollend', () => log.push(['scrollend', s.scrollTop]));
    </script>
"""


async def test_a_wheel_call_is_one_notched_event(page: Page) -> None:
    await page.set_content(WHEEL_LOG)
    platform = await page.evaluate("navigator.platform")
    pixels, css = NOTCH.get(platform, LINUX_NOTCH)
    await page.mouse.move(100, 100)
    await page.mouse.wheel(0, 3 * css)
    await page.wait_for_function("log.some(e => e[0] === 'scrollend')")
    assert await page.evaluate("log") == [
        ["wheel", 3 * pixels, -360, 0],
        ["scrollend", 3 * pixels],
    ]


async def test_wheel_notches_in_a_row_are_one_scroll(page: Page) -> None:
    # A native wheel latches: notches in a row scroll as one gesture, with one scrollend.
    await page.set_content(WHEEL_LOG)
    platform = await page.evaluate("navigator.platform")
    pixels, css = NOTCH.get(platform, LINUX_NOTCH)
    await page.mouse.move(100, 100)
    await page.mouse.wheel(0, css)
    await page.mouse.wheel(0, css)
    await page.wait_for_function("log.some(e => e[0] === 'scrollend')")
    assert await page.evaluate("log") == [
        ["wheel", pixels, -120, 0],
        ["wheel", pixels, -120, 0],
        ["scrollend", 2 * pixels],
    ]


async def test_a_drag_holds_the_left_button(page: Page) -> None:
    await page.set_content(
        """
        <div id="source" draggable="true" style="width: 100px; height: 100px">drag</div>
        <div id="target" style="width: 100px; height: 100px; margin-top: 50px">drop</div>
        <script>
          window.buttons = {};
          for (const type of ['drag', 'dragenter', 'dragover', 'drop', 'dragend'])
            addEventListener(type, e => {
              if (type !== 'dragend') e.preventDefault();
              window.buttons[type] = e.buttons;
            });
        </script>
        """
    )
    await page.drag_and_drop("#source", "#target")
    await page.wait_for_function("'dragend' in window.buttons")
    assert await page.evaluate("window.buttons") == {
        "drag": 1,
        "dragenter": 1,
        "dragover": 1,
        "drop": 1,
        "dragend": 0,
    }


async def test_a_choice_the_driver_makes_is_trusted(page: Page) -> None:
    await page.set_content(
        """
        <select><option>a</option><option>b</option></select>
        <input type="date">
        <script>
          window.trusted = [];
          for (const type of ['input', 'change'])
            addEventListener(type, e => window.trusted.push(
                [e.target.tagName + '.' + type, e.isTrusted]), true);
        </script>
        """
    )
    await page.select_option("select", "b")
    await page.fill("input", "2024-05-06")
    assert await page.evaluate("window.trusted") == [
        ["SELECT.input", True],
        ["SELECT.change", True],
        ["INPUT.input", True],
        ["INPUT.change", True],
    ]


async def test_an_event_the_page_or_test_dispatches_stays_untrusted(page: Page) -> None:
    await page.set_content("<button>b</button>")
    await page.evaluate(
        """() => {
            window.trusted = [];
            addEventListener('click', e => window.trusted.push(e.isTrusted));
            document.querySelector('button').dispatchEvent(new MouseEvent('click', {bubbles: true}));
        }"""
    )
    await page.dispatch_event("button", "click")
    assert await page.evaluate("window.trusted") == [False, False]


PASTE_LOG = """
    <textarea></textarea>
    <script>
      window.log = [];
      for (const type of ['keydown', 'keypress', 'keyup', 'paste', 'beforeinput', 'input'])
        addEventListener(type, e => {
          if (type === 'paste') {
            window.log.push(['paste', [...e.clipboardData.types], e.clipboardData.getData('text/plain')]);
            if (window.refusePaste) e.preventDefault();
          } else if (type.startsWith('key')) {
            window.log.push([type, e.key, e.ctrlKey, e.metaKey]);
          } else {
            window.log.push([type, e.inputType]);
          }
        }, true);
    </script>
"""


def paste_keys(mac: bool, pasted: list) -> list:
    held = (not mac, mac)
    modifier = "Meta" if mac else "Control"
    return [
        ["keydown", modifier, *held],
        ["keydown", "v", *held],
        *pasted,
        ["keyup", "v", *held],
        ["keyup", modifier, False, False],
    ]


async def test_filled_text_is_pasted(page: Page) -> None:
    await page.set_content(PASTE_LOG)
    await page.fill("textarea", "Hi there, 42!")
    mac = await page.evaluate("navigator.platform") == "MacIntel"
    assert await page.evaluate("window.log") == paste_keys(
        mac,
        [
            ["paste", ["text/plain"], "Hi there, 42!"],
            ["beforeinput", "insertFromPaste"],
            ["input", "insertFromPaste"],
        ],
    )
    assert await page.input_value("textarea") == "Hi there, 42!"


async def test_a_page_that_refuses_the_paste_keeps_its_text(page: Page) -> None:
    await page.set_content(PASTE_LOG)
    await page.evaluate("window.refusePaste = true")
    await page.focus("textarea")
    await page.keyboard.insert_text("typed")
    mac = await page.evaluate("navigator.platform") == "MacIntel"
    assert await page.evaluate("window.log") == paste_keys(
        mac, [["paste", ["text/plain"], "typed"]]
    )
    assert await page.input_value("textarea") == ""


KEY_LOG = """
    <input>
    <script>
      window.log = [];
      for (const type of ['keydown', 'keypress', 'keyup'])
        addEventListener(type, e => log.push([type, e.key, e.shiftKey]), true);
    </script>
"""


async def test_a_shifted_character_holds_shift(page: Page) -> None:
    await page.set_content(KEY_LOG)
    await page.focus("input")
    await page.keyboard.type("A!")
    assert await page.evaluate("log") == [
        ["keydown", "Shift", True],
        ["keydown", "A", True],
        ["keypress", "A", True],
        ["keyup", "A", True],
        ["keyup", "Shift", False],
        ["keydown", "Shift", True],
        ["keydown", "!", True],
        ["keypress", "!", True],
        ["keyup", "!", True],
        ["keyup", "Shift", False],
    ]
    assert await page.input_value("input") == "A!"


async def test_a_shift_the_client_holds_is_the_only_one(page: Page) -> None:
    await page.set_content(KEY_LOG)
    await page.focus("input")
    await page.keyboard.down("Shift")
    await page.keyboard.press("A")
    await page.keyboard.up("Shift")
    assert await page.evaluate("log") == [
        ["keydown", "Shift", True],
        ["keydown", "A", True],
        ["keypress", "A", True],
        ["keyup", "A", True],
        ["keyup", "Shift", False],
    ]


async def test_the_pointer_is_on_a_device_pixel_and_stays_there(page: Page) -> None:
    await page.set_content(
        """<script>
          window.log = [];
          for (const type of ['pointermove', 'mousemove'])
            addEventListener(type, e => log.push([type, e.clientX, e.clientY]));
        </script>"""
    )
    assert await page.evaluate("devicePixelRatio") == 1
    for x, y in ((10.6, 20.4), (10.2, 20.9), (11.5, 20.5)):
        await page.mouse.move(x, y)
        # Moves in one frame are one event (0064); give each move a frame.
        await page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    # A macOS mouse reports the pixel it is on again; Windows and Linux ones do not.
    repeat = await page.evaluate("navigator.platform") == "MacIntel"
    assert await page.evaluate("log") == [
        ["pointermove", 10, 20],
        ["mousemove", 10, 20],
        *([["pointermove", 10, 20], ["mousemove", 10, 20]] if repeat else []),
        ["pointermove", 11, 20],
        ["mousemove", 11, 20],
    ]


MOVE_LOG = """<script>
  window.moves = [];
  addEventListener('pointermove', e => moves.push(e.getCoalescedEvents().length));
  addEventListener('mousemove', e => window.last = [e.clientX, e.clientY]);
</script>"""


async def test_moves_faster_than_frames_are_coalesced(page: Page, server: Server) -> None:
    # A 125 Hz mouse reports about two moves a frame, and the page gets one
    # pointermove a frame that carries them; every move is in one of them.
    # getCoalescedEvents() is for secure contexts only, which about:blank is not.
    await page.goto(server.EMPTY_PAGE)
    await page.set_content(MOVE_LOG)
    await page.mouse.move(10, 10)
    await page.mouse.move(310, 10, steps=30)
    await page.wait_for_function("window.last && last[0] === 310")
    moves = await page.evaluate("moves")
    assert sum(moves) == 31
    assert max(moves) >= 2
    assert len(moves) < 31


async def test_a_tweened_click_passes_every_step_and_lands_on_its_target(page: Page, server: Server) -> None:
    # What upstream's test_click_with_tweened_mouse_movement checked, with
    # steps that share a frame coalesced into one event (0064).
    await page.goto(server.EMPTY_PAGE)
    await page.set_content(
        """<body style="margin: 0; height: 500px; width: 500px">
          <div style="position: relative; top: 280px; left: 150px; width: 100px; height: 40px">Click me</div>
        </body>"""
    )
    await page.mouse.move(100, 100)
    await page.evaluate(
        """() => {
          window.points = []; window.moves = 0; window.clicks = [];
          addEventListener('pointermove', e => {
            for (const c of e.getCoalescedEvents()) points.push([c.clientX, c.clientY]);
          });
          addEventListener('mousemove', () => moves++);
          addEventListener('click', e => clicks.push([e.clientX, e.clientY, e.target.textContent]));
        }"""
    )
    await page.locator("div").click(steps=5)
    assert await page.evaluate("points") == [[120, 140], [140, 180], [160, 220], [180, 260], [200, 300]]
    assert 1 <= await page.evaluate("moves") <= 5
    assert await page.evaluate("clicks") == [[200, 300, "Click me"]]


async def test_what_follows_a_move_sees_it(page: Page) -> None:
    await page.set_content(MOVE_LOG)
    for x in range(10, 210, 10):
        await page.mouse.move(x, 40)
        assert await page.evaluate("last") == [x, 40]
