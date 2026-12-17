"""Native tray host. Only a bundled document and a narrow pipe to the inbox."""

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path

from .tray import MODES


def document():
    root = Path(__file__).with_name("tray_ui")
    return (
        (root / "index.html")
        .read_text("utf8")
        .replace("/*STYLE*/", (root / "style.css").read_text("utf8"))
        .replace("/*SCRIPT*/", (root / "panel.js").read_text("utf8"))
    )


def command(value):
    if value in (*MODES, "show", "hide"):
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
    pop.setBehavior_(A.NSPopoverBehaviorTransient)
    item = A.NSStatusBar.systemStatusBar().statusItemWithLength_(
        A.NSVariableStatusItemLength
    )
    button = item.button()
    button.setToolTip_("MyPeople")
    button.setImagePosition_(A.NSImageLeft)
    config = W.WKWebViewConfiguration.alloc().init()
    config.setWebsiteDataStore_(W.WKWebsiteDataStore.nonPersistentDataStore())
    view = W.WKWebView.alloc().initWithFrame_configuration_(
        A.NSMakeRect(0, 0, 396, 586), config
    )
    controller = A.NSViewController.alloc().init()
    controller.setView_(view)
    pop.setContentViewController_(controller)

    ready = False
    button.setTitle_("MP")

    class Delegate(
        A.NSObject, protocols=[objc.protocolNamed("WKScriptMessageHandler")]
    ):
        def toggle_(self, sender):
            if pop.isShown():
                pop.performClose_(sender)
            else:
                app.activateIgnoringOtherApps_(True)
                pop.showRelativeToRect_ofView_preferredEdge_(
                    button.bounds(), button, A.NSMinYEdge
                )
                command("show")

        def popoverDidClose_(self, note):
            command("hide")

        def userContentController_didReceiveScriptMessage_(self, controller, message):
            nonlocal ready
            if message.frameInfo().isMainFrame():
                value = message.body()
                if value == "ready":
                    ready = True
                elif value == "close":
                    pop.performClose_(None)
                elif value in MODES:
                    command(value)

        def tick_(self, timer):
            if not ready:
                return
            while not events.empty():
                data = events.get()
                if data is None:
                    app.terminate_(None)
                    return
                if "online" in data:
                    icon = (
                        "bubble.left.and.bubble.right"
                        if data["online"]
                        else "wifi.slash"
                    )
                    button.setImage_(
                        A.NSImage.imageWithSystemSymbolName_accessibilityDescription_(
                            icon, "MyPeople"
                        )
                    )
                if "threads" in data:
                    n = sum(not turns[-1]["done"] for turns in data["threads"])
                    button.setTitle_(f" {n}" if n else "")
                if note := data.pop("notice", None):
                    subprocess.Popen(
                        [
                            "/usr/bin/osascript",
                            "-e",
                            'on run argv\n display notification (item 1 of argv) with title "MyPeople"\nend run',
                            note,
                        ],
                        stdout=subprocess.DEVNULL,
                    )
                view.evaluateJavaScript_completionHandler_(
                    "window.receive(" + json.dumps(data) + ")", None
                )

    delegate = Delegate.alloc().init()
    config.userContentController().addScriptMessageHandler_name_(delegate, "tray")
    button.setTarget_(delegate)
    button.setAction_("toggle:")
    pop.setDelegate_(delegate)
    view.loadHTMLString_baseURL_(document(), None)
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

        def icon(active):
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

        icons = [icon(False), icon(True)]
        tray.Icon = icons[0]
        tray.Visible = True

        def hide(*args):
            if form.Visible:
                form.Hide()
                command("hide")

        def toggle(*args):
            if form.Visible:
                return hide()
            area = F.Screen.FromPoint(F.Cursor.Position).WorkingArea
            scale = form.DeviceDpi / 96
            form.ClientSize = Size(
                min(area.Width, int(396 * scale)),
                min(area.Height - 16, int(586 * scale)),
            )
            form.Location = Point(
                area.Right - form.Width - 8, area.Bottom - form.Height - 8
            )
            form.Show()
            form.Activate()
            command("show")

        def message(sender, e):
            value = e.TryGetWebMessageAsString()
            if value == "close":
                hide()
            elif value in MODES:
                command(value)

        def initialized(sender, e):
            if not e.IsSuccess:
                print("MyPeople WebView2 unavailable", file=sys.stderr)
                F.Application.ExitThread()
                return
            core = browser.CoreWebView2
            core.Settings.AreDevToolsEnabled = False
            core.Settings.AreDefaultContextMenusEnabled = False
            core.WebMessageReceived += message
            core.NavigateToString(document())

        def tick(*args):
            while not events.empty():
                data = events.get()
                if data is None:
                    F.Application.ExitThread()
                    return
                if "online" in data:
                    tray.Icon = icons[int(data["online"])]
                if "threads" in data:
                    n = sum(not turns[-1]["done"] for turns in data["threads"])
                    tray.Text = f"MyPeople · {n} 条调查中" if n else "MyPeople"
                if note := data.pop("notice", None):
                    tray.ShowBalloonTip(5000, "MyPeople", note, F.ToolTipIcon.Info)
                browser.CoreWebView2.PostWebMessageAsJson(json.dumps(data))

        form.Deactivate += hide
        tray.Click += toggle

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
            for i in icons:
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
