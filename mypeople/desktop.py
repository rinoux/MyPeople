"""Native tray host. Only a bundled document and a narrow pipe to the inbox."""

import html
import json
import queue
import re
import sys
import threading
import time
from importlib.metadata import version
from pathlib import Path

from .tray import MODES


def icon_path(name):
    return Path(__file__).with_name("tray_ui") / "icons" / name


def document():
    root = Path(__file__).with_name("tray_ui")
    return (
        (root / "index.html")
        .read_text("utf8")
        .replace("/*STYLE*/", (root / "style.css").read_text("utf8"))
        .replace("/*SCRIPT*/", (root / "panel.js").read_text("utf8"))
        .replace("/*VERSION*/", html.escape(f"v{version('mypeople')}"))
    )


def panel_height(value):
    if isinstance(value, str) and value.startswith("height:"):
        size = value[7:]
        if (
            len(size) == 3
            and size.isascii()
            and size.isdigit()
            and 220 <= int(size) <= 586
        ):
            return int(size)


def pending_count(duty_threads, sent_threads):
    return sum(
        not turns[-1]["done"] or bool(turns[-1].get("unread")) for turns in duty_threads
    ) + sum(not turns[-1]["done"] for turns in sent_threads)


def command(value):
    if value in (*MODES, "show", "hide", "ready") or (
        isinstance(value, str)
        and (
            re.fullmatch(r"retry:[0-9]{1,19}:[0-9]{1,19}", value)
            or re.fullmatch(r"read:[0-9]{1,19}", value)
        )
    ):
        print(value, flush=True)


def read(events):
    for line in sys.stdin:
        events.put(json.loads(line))
    events.put(None)


def mac(events):
    import AppKit as A
    import objc
    import WebKit as W

    app = A.NSApplication.sharedApplication()
    app.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory)
    pop = A.NSPopover.alloc().init()
    pop.setAnimates_(False)
    pop.setBehavior_(A.NSPopoverBehaviorTransient)
    item = A.NSStatusBar.systemStatusBar().statusItemWithLength_(
        A.NSVariableStatusItemLength
    )
    button = item.button()
    button.setToolTip_("MyPeople")
    button.setImagePosition_(A.NSImageLeft)
    config = W.WKWebViewConfiguration.alloc().init()
    config.setWebsiteDataStore_(W.WKWebsiteDataStore.nonPersistentDataStore())

    controller = A.NSViewController.alloc().init()
    view = None
    ready = False
    pending = next_check = notice_until = 0
    notice_tab = "duty"
    duty_threads = []
    sent_threads = []
    online = False
    pending_items = 0

    def load_mac_tray_icon(state):
        path = icon_path(f"tray-mac-{state}.png")
        if path.exists():
            img = A.NSImage.alloc().initWithContentsOfFile_(str(path))
            if img is not None:
                img.setSize_(A.NSMakeSize(18, 18))
                img.setTemplate_(True)
                return img
        fallback = "wifi.slash" if state == "offline" else "bubble.left.and.bubble.right"
        return A.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
            fallback, "MyPeople"
        )

    tray_icons = {s: load_mac_tray_icon(s) for s in ("offline", "online", "busy")}

    def refresh_status_icon():
        state = "offline" if not online else ("busy" if pending_items else "online")
        img = tray_icons[state]
        if img is not None:
            button.setImage_(img)
        button.setTitle_(f" {pending_items}" if pending_items else "")

    refresh_status_icon()
    notice_w, notice_h, notice_r = 324, 68, 14
    notice_panel = A.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        A.NSMakeRect(0, 0, notice_w, notice_h),
        A.NSWindowStyleMaskBorderless | A.NSWindowStyleMaskNonactivatingPanel,
        A.NSBackingStoreBuffered,
        False,
    )
    notice_panel.setLevel_(A.NSStatusWindowLevel)
    notice_panel.setOpaque_(False)
    notice_panel.setBackgroundColor_(A.NSColor.clearColor())
    notice_panel.setHasShadow_(True)
    notice_panel.setHidesOnDeactivate_(False)
    notice_panel.setCollectionBehavior_(
        A.NSWindowCollectionBehaviorCanJoinAllSpaces
        | A.NSWindowCollectionBehaviorTransient
    )
    notice_mask = A.NSImage.alloc().initWithSize_(A.NSMakeSize(notice_w, notice_h))
    notice_mask.lockFocus()
    A.NSColor.blackColor().setFill()
    A.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        A.NSMakeRect(0, 0, notice_w, notice_h), notice_r, notice_r
    ).fill()
    notice_mask.unlockFocus()
    notice_mask.setTemplate_(True)
    notice_bg = A.NSVisualEffectView.alloc().initWithFrame_(
        A.NSMakeRect(0, 0, notice_w, notice_h)
    )
    notice_bg.setMaterial_(A.NSVisualEffectMaterialPopover)
    notice_bg.setBlendingMode_(A.NSVisualEffectBlendingModeBehindWindow)
    notice_bg.setState_(A.NSVisualEffectStateActive)
    notice_bg.setMaskImage_(notice_mask)
    notice_bg.setWantsLayer_(True)
    notice_bg.layer().setCornerRadius_(notice_r)
    notice_bg.layer().setMasksToBounds_(True)
    notice_bg.layer().setBorderWidth_(0.5)
    notice_bg.layer().setBorderColor_(A.NSColor.separatorColor().CGColor())
    notice_badge = A.NSView.alloc().initWithFrame_(A.NSMakeRect(14, 16, 36, 36))
    notice_badge.setWantsLayer_(True)
    notice_badge.layer().setCornerRadius_(9)
    notice_badge.layer().setMasksToBounds_(True)
    app_icon_file = icon_path("app-icon.png")
    app_icon_img = (
        A.NSImage.alloc().initWithContentsOfFile_(str(app_icon_file))
        if app_icon_file.exists()
        else None
    )
    if app_icon_img is not None:
        notice_icon = A.NSImageView.alloc().initWithFrame_(A.NSMakeRect(0, 0, 36, 36))
        notice_icon.setImageScaling_(A.NSImageScaleProportionallyUpOrDown)
        notice_icon.setImage_(app_icon_img)
    else:
        notice_badge.layer().setBackgroundColor_(A.NSColor.controlAccentColor().CGColor())
        notice_icon = A.NSImageView.alloc().initWithFrame_(A.NSMakeRect(6, 6, 24, 24))
        symbol = A.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
            "bubble.left.and.bubble.right.fill", "MyPeople"
        )
        if symbol is not None:
            cfg = A.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
                16, A.NSFontWeightMedium
            )
            notice_icon.setImage_(symbol.imageWithSymbolConfiguration_(cfg))
            notice_icon.setContentTintColor_(A.NSColor.whiteColor())
    notice_badge.addSubview_(notice_icon)
    notice_title = A.NSTextField.labelWithString_("MyPeople")
    notice_title.setFont_(A.NSFont.boldSystemFontOfSize_(13))
    notice_title.setTextColor_(A.NSColor.labelColor())
    notice_title.setFrame_(A.NSMakeRect(62, 37, 180, 18))
    notice_hint = A.NSTextField.labelWithString_("点击查看")
    notice_hint.setFont_(A.NSFont.systemFontOfSize_(11))
    notice_hint.setTextColor_(A.NSColor.tertiaryLabelColor())
    notice_hint.setAlignment_(A.NSTextAlignmentRight)
    notice_hint.setFrame_(A.NSMakeRect(244, 38, 66, 16))
    notice_body = A.NSTextField.labelWithString_("")
    notice_body.setFont_(A.NSFont.systemFontOfSize_(13))
    notice_body.setTextColor_(A.NSColor.secondaryLabelColor())
    notice_body.setLineBreakMode_(A.NSLineBreakByTruncatingTail)
    notice_body.setFrame_(A.NSMakeRect(62, 15, 248, 19))
    notice_button = A.NSButton.alloc().initWithFrame_(
        A.NSMakeRect(0, 0, notice_w, notice_h)
    )
    notice_button.setTitle_("")
    notice_button.setTransparent_(True)
    notice_button.setBordered_(False)
    notice_bg.addSubview_(notice_badge)
    notice_bg.addSubview_(notice_title)
    notice_bg.addSubview_(notice_hint)
    notice_bg.addSubview_(notice_body)
    notice_bg.addSubview_(notice_button)
    notice_panel.setContentView_(notice_bg)

    def hide_notice():
        nonlocal notice_until
        notice_until = 0
        notice_panel.orderOut_(None)

    def show_notice(text):
        nonlocal notice_until
        if pop.isShown():
            return
        screen = (
            button.window().screen() if button.window() is not None else None
        ) or A.NSScreen.mainScreen()
        if screen is not None:
            vf = screen.visibleFrame()
            notice_panel.setFrameOrigin_(
                A.NSMakePoint(
                    vf.origin.x + vf.size.width - notice_w - 12,
                    vf.origin.y + vf.size.height - notice_h - 10,
                )
            )
        notice_body.setStringValue_(text)
        notice_until = time.monotonic() + 5.0
        notice_panel.invalidateShadow()
        notice_panel.orderFrontRegardless()

    def open_popover(tab=None):
        hide_notice()
        if not pop.isShown():
            app.activateIgnoringOtherApps_(True)
            pop.showRelativeToRect_ofView_preferredEdge_(
                button.bounds(), button, A.NSMinYEdge
            )
            command("show")
            check_panel()
        if tab and ready:
            view.evaluateJavaScript_completionHandler_(
                "window.receive(" + json.dumps({"tab": tab}) + ")", None
            )
    loading = A.NSTextField.labelWithString_("正在加载 MyPeople…")
    loading.setAlignment_(A.NSTextAlignmentCenter)
    loading.setAutoresizingMask_(
        A.NSViewWidthSizable | A.NSViewMinYMargin | A.NSViewMaxYMargin
    )

    def show_loading():
        bounds = view.bounds()
        loading.setFrame_(
            A.NSMakeRect(0, (bounds.size.height - 22) / 2, bounds.size.width, 22)
        )
        view.addSubview_(loading)

    def load_panel():
        nonlocal view, ready, pending, next_check
        ready = False
        pending = 0
        next_check = time.monotonic() + 2
        frame = view.frame() if view is not None else A.NSMakeRect(0, 0, 396, 586)
        if view is not None:
            view.setNavigationDelegate_(None)
        view = W.WKWebView.alloc().initWithFrame_configuration_(frame, config)
        view.setNavigationDelegate_(delegate)
        controller.setView_(view)
        show_loading()
        view.loadHTMLString_baseURL_(document(), None)

    def check_panel():
        nonlocal pending
        pending = time.monotonic()
        view.evaluateJavaScript_completionHandler_(
            """requestAnimationFrame(() => {
                if (window.receive && document.querySelector(".panel")?.offsetHeight
                    && document.querySelector("#records")?.childElementCount)
                  window.webkit.messageHandlers.tray.postMessage("painted");
            })""",
            None,
        )

    class Delegate(
        A.NSObject,
        protocols=[
            objc.protocolNamed("WKScriptMessageHandler"),
            objc.protocolNamed("WKNavigationDelegate"),
        ],
    ):
        def webView_didFinishNavigation_(self, web, navigation):
            # Reloading an inline document can leave WebKit on an empty about:blank.
            def restore(blank, error):
                if web == view and blank:
                    load_panel()

            web.evaluateJavaScript_completionHandler_(
                "document.body.childElementCount === 0", restore
            )

        def webViewWebContentProcessDidTerminate_(self, web):
            if web == view:
                load_panel()

        def toggle_(self, sender):
            if pop.isShown():
                pop.performClose_(sender)
            else:
                open_popover()

        def openNotice_(self, sender):
            open_popover(tab=notice_tab)

        def popoverDidClose_(self, note):
            nonlocal pending
            pending = 0
            command("hide")

        def userContentController_didReceiveScriptMessage_(self, controller, message):
            nonlocal ready, pending, next_check
            if message.webView() == view and message.frameInfo().isMainFrame():
                value = message.body()
                if value == "ready":
                    ready = True
                    command("ready")
                elif value == "painted":
                    loading.removeFromSuperview()
                    pending = 0
                    next_check = time.monotonic() + 3
                elif height := panel_height(value):
                    pop.setContentSize_(A.NSMakeSize(396, height))
                elif value == "close":
                    pop.performClose_(None)
                else:
                    command(value)

        def tick_(self, timer):
            nonlocal notice_tab, duty_threads, sent_threads, online, pending_items
            if notice_until and time.monotonic() >= notice_until:
                hide_notice()
            if pop.isShown():
                now = time.monotonic()
                if pending and now - pending >= 2:
                    print(
                        "MyPeople tray: no frame, rebuilding panel",
                        file=sys.stderr,
                        flush=True,
                    )
                    load_panel()
                elif pending and now - pending >= 0.25 and loading.superview() is None:
                    show_loading()
                elif not pending and now >= next_check:
                    check_panel()
            if not ready:
                return
            while not events.empty():
                data = events.get()
                if data is None:
                    app.terminate_(None)
                    return
                if "online" in data:
                    online = bool(data["online"])
                if "threads" in data:
                    duty_threads = data["threads"]
                if "sent" in data:
                    sent_threads = data["sent"]
                if "threads" in data or "sent" in data:
                    pending_items = pending_count(duty_threads, sent_threads)
                if "online" in data or "threads" in data or "sent" in data:
                    refresh_status_icon()
                next_tab = data.pop("noticeTab", None)
                if note := data.pop("notice", None):
                    notice_tab = next_tab if next_tab in ("duty", "sent") else "duty"
                    show_notice(note)
                view.evaluateJavaScript_completionHandler_(
                    "window.receive(" + json.dumps(data) + ")", None
                )
                if (
                    "threads" in data
                    and loading.superview() is not None
                    and pop.isShown()
                ):
                    check_panel()

    delegate = Delegate.alloc().init()
    notice_button.setTarget_(delegate)
    notice_button.setAction_("openNotice:")
    config.userContentController().addScriptMessageHandler_name_(delegate, "tray")
    load_panel()
    pop.setContentViewController_(controller)
    button.setTarget_(delegate)
    button.setAction_("toggle:")
    pop.setDelegate_(delegate)
    A.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.2, delegate, "tick:", None, True
    )
    app.run()


def windows(events):
    import os
    import platform
    from importlib.util import find_spec

    import clr

    lib = Path(find_spec("webview").origin).parent / "lib"
    arch = {"AMD64": "x64", "ARM64": "arm64", "x86": "x86"}[platform.machine()]
    os.environ["PATH"] = (
        str(lib / "runtimes" / ("win-" + arch) / "native")
        + os.pathsep
        + os.environ["PATH"]
    )
    clr.AddReference("System.Windows.Forms")
    clr.AddReference("System.Drawing")
    for name in ("Core", "WinForms"):
        clr.AddReference(str(lib / f"Microsoft.Web.WebView2.{name}.dll"))
    import ctypes

    import System.Windows.Forms as F
    from Microsoft.Web.WebView2.WinForms import CoreWebView2CreationProperties, WebView2
    from System.Drawing import Bitmap, Brushes, Graphics, Icon, Point, Size
    from System.Threading import ApartmentState, Thread, ThreadStart

    def loop():
        user32 = ctypes.windll.user32
        # Per-monitor V2 must be set on the UI thread before creating any controls.
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        F.Application.EnableVisualStyles()
        form = F.Form()
        form.FormBorderStyle = F.FormBorderStyle(0)
        form.StartPosition = F.FormStartPosition.Manual
        form.ShowInTaskbar = False
        form.TopMost = True
        form.Text = "MyPeople"
        browser = WebView2()
        props = CoreWebView2CreationProperties()
        props.UserDataFolder = str(Path.home() / ".mypeople" / "tray-webview")
        browser.CreationProperties = props
        browser.Dock = F.DockStyle.Fill
        form.Controls.Add(browser)
        tray = F.NotifyIcon()
        tray.Text = "MyPeople"

        def icon(state):
            path = icon_path(f"tray-win-{state}.ico")
            if path.exists():
                return Icon(str(path))
            active = state != "offline"
            bitmap = Bitmap(32, 32)
            g = Graphics.FromImage(bitmap)
            g.FillEllipse(Brushes.MediumPurple, 11, 11, 21, 20)
            g.FillEllipse(Brushes.Turquoise if active else Brushes.Gray, 0, 1, 28, 24)
            for x in (8, 17):
                g.FillRectangle(Brushes.MidnightBlue, x, 9, 4, 8)
            handle = bitmap.GetHicon()
            result = Icon.FromHandle(handle).Clone()
            ctypes.windll.user32.DestroyIcon(ctypes.c_void_p(handle.ToInt64()))
            g.Dispose()
            bitmap.Dispose()
            return result

        icons = {s: icon(s) for s in ("offline", "online", "busy")}
        tray.Icon = icons["offline"]
        tray.Visible = True

        def hide(*args):
            if form.Visible:
                form.Hide()
                command("hide")

        height = 586

        def fit(area):
            if not form.Visible and F.Screen.FromControl(form).WorkingArea != area:
                form.Location = Point(area.Left, area.Top)
            dpi = user32.GetDpiForWindow(ctypes.c_void_p(form.Handle.ToInt64()))
            scale = (dpi or form.DeviceDpi) / 96
            form.ClientSize = Size(
                min(area.Width, int(396 * scale)),
                min(area.Height - 16, int(height * scale)),
            )
            form.Location = Point(
                area.Right - form.Width - 8, area.Bottom - form.Height - 8
            )

        def toggle(*args):
            if form.Visible:
                return hide()
            fit(F.Screen.FromPoint(F.Cursor.Position).WorkingArea)
            form.Show()
            form.Activate()
            command("show")

        def message(sender, e):
            nonlocal height
            value = e.TryGetWebMessageAsString()
            if value == "ready":
                command("ready")
            elif size := panel_height(value):
                height = size
                if form.Visible:
                    fit(F.Screen.FromControl(form).WorkingArea)
            elif value == "close":
                hide()
            else:
                command(value)

        def initialized(sender, e):
            if not e.IsSuccess:
                print("MyPeople WebView2 unavailable", file=sys.stderr)
                F.Application.ExitThread()
                return
            core = browser.CoreWebView2
            core.Settings.AreDevToolsEnabled = False
            core.Settings.AreDefaultContextMenusEnabled = False
            core.Settings.AreBrowserAcceleratorKeysEnabled = False
            core.WebMessageReceived += message
            core.NavigateToString(document())

        notice_tab = "duty"
        duty_threads = []
        sent_threads = []
        online = False
        pending_items = 0

        def tick(*args):
            nonlocal notice_tab, duty_threads, sent_threads, online, pending_items
            while not events.empty():
                data = events.get()
                if data is None:
                    F.Application.ExitThread()
                    return
                if "online" in data:
                    online = bool(data["online"])
                if "threads" in data:
                    duty_threads = data["threads"]
                if "sent" in data:
                    sent_threads = data["sent"]
                if "threads" in data or "sent" in data:
                    pending_items = pending_count(duty_threads, sent_threads)
                    tray.Text = (
                        f"MyPeople · {pending_items} 条待处理"
                        if pending_items
                        else "MyPeople"
                    )
                if "online" in data or "threads" in data or "sent" in data:
                    state = (
                        "offline"
                        if not online
                        else ("busy" if pending_items else "online")
                    )
                    tray.Icon = icons[state]
                next_tab = data.pop("noticeTab", None)
                if note := data.pop("notice", None):
                    notice_tab = next_tab if next_tab in ("duty", "sent") else "duty"
                    tray.ShowBalloonTip(5000, "MyPeople", note, F.ToolTipIcon.Info)
                browser.CoreWebView2.PostWebMessageAsJson(json.dumps(data))

        def open_duty(*args):
            if not form.Visible:
                fit(F.Screen.FromPoint(F.Cursor.Position).WorkingArea)
                form.Show()
                form.Activate()
                command("show")
            if browser.CoreWebView2 is not None:
                browser.CoreWebView2.PostWebMessageAsJson(
                    json.dumps({"tab": notice_tab})
                )

        form.Deactivate += hide
        tray.Click += toggle
        tray.BalloonTipClicked += open_duty

        def closing(sender, e):
            e.Cancel = True
            hide()

        form.FormClosing += closing
        timer = F.Timer()
        timer.Interval = 200
        timer.Tick += tick
        browser.CoreWebView2InitializationCompleted += initialized
        browser.NavigationCompleted += lambda *_: timer.Start()
        try:
            # WebView2 initialization needs native handles even before the first click.
            _ = form.Handle, browser.Handle
            browser.EnsureCoreWebView2Async(None)
            F.Application.Run()
        finally:
            timer.Dispose()
            tray.Dispose()
            form.Dispose()
            for i in icons.values():
                i.Dispose()

    thread = Thread(ThreadStart(loop))
    thread.SetApartmentState(ApartmentState.STA)
    thread.Start()
    thread.Join()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8")
    events = queue.SimpleQueue()
    threading.Thread(target=read, args=(events,), daemon=True).start()
    if sys.platform == "darwin":
        mac(events)
    elif sys.platform == "win32":
        windows(events)
