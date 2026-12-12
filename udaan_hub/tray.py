from __future__ import annotations

import threading
import webbrowser
from pathlib import Path
from typing import Any


def attach_windows_tray(
    window: Any,
    ico_path: Path | None,
    local_url: str,
    tunnel_manager: Any = None,
    port: int = 5000,
    is_remote_mode: bool = False,
) -> None:
    """Attach a native Windows System Tray icon so closing X minimizes to background."""
    state = {"allow_quit": False, "notified": False, "tray": None}

    def restore_window(*_args: Any) -> None:
        try:
            native = getattr(window, "native", None)

            def _apply() -> None:
                window.show()
                if native is not None:
                    import System.Windows.Forms as WinForms

                    if native.WindowState == WinForms.FormWindowState.Minimized:
                        native.WindowState = WinForms.FormWindowState.Normal
                    native.Show()
                    native.Activate()

            if native is not None and getattr(native, "InvokeRequired", False):
                import System

                native.Invoke(System.Action(_apply))
            else:
                _apply()
        except Exception:
            pass

    def open_browser(*_args: Any) -> None:
        webbrowser.open(local_url)

    def toggle_tunnel(*_args: Any) -> None:
        if tunnel_manager is None or is_remote_mode:
            return

        def _worker() -> None:
            tray = state.get("tray")
            try:
                import System.Windows.Forms as WinForms

                if tunnel_manager.state().get("running"):
                    tunnel_manager.stop()
                    if tray:
                        tray.ShowBalloonTip(
                            3000,
                            "UDAAN HUB Tunnel Stopped",
                            "Remote HTTPS tunnel has been closed.",
                            WinForms.ToolTipIcon.Info,
                        )
                else:
                    st = tunnel_manager.start(port=port)
                    url = st.get("url") or "Starting…"
                    if tray:
                        tray.ShowBalloonTip(
                            4000,
                            "UDAAN HUB HTTPS Tunnel Active",
                            f"Open on iPhone: {url}",
                            WinForms.ToolTipIcon.Info,
                        )
            except Exception as exc:
                if tray:
                    import System.Windows.Forms as WinForms

                    tray.ShowBalloonTip(
                        4000,
                        "UDAAN HUB Tunnel Error",
                        str(exc)[:180],
                        WinForms.ToolTipIcon.Warning,
                    )

        threading.Thread(target=_worker, daemon=True).start()

    def quit_app(*_args: Any) -> None:
        state["allow_quit"] = True
        native = getattr(window, "native", None)

        def _do_quit() -> None:
            tray = state.get("tray")
            if tray is not None:
                try:
                    tray.Visible = False
                    tray.Dispose()
                except Exception:
                    pass
                state["tray"] = None
            try:
                window.destroy()
            except Exception:
                pass

        if native is not None and getattr(native, "InvokeRequired", False):
            import System

            native.Invoke(System.Action(_do_quit))
        else:
            _do_quit()

    def on_before_show() -> None:
        try:
            import clr

            clr.AddReference("System.Windows.Forms")
            clr.AddReference("System.Drawing")
            import System.Drawing as Drawing
            import System.Windows.Forms as WinForms

            tray = WinForms.NotifyIcon()
            if ico_path and ico_path.is_file():
                tray.Icon = Drawing.Icon(str(ico_path))
            else:
                native = getattr(window, "native", None)
                if native is not None and getattr(native, "Icon", None) is not None:
                    tray.Icon = native.Icon
                else:
                    tray.Icon = Drawing.SystemIcons.Application

            tray.Text = "UDAAN HUB — Running for Desktop & iOS"
            tray.Visible = True

            menu = WinForms.ContextMenuStrip()
            open_item = WinForms.ToolStripMenuItem("Open UDAAN HUB")
            open_item.Click += restore_window
            menu.Items.Add(open_item)

            browser_item = WinForms.ToolStripMenuItem("Open in Browser")
            browser_item.Click += open_browser
            menu.Items.Add(browser_item)

            if tunnel_manager is not None and not is_remote_mode:
                tunnel_item = WinForms.ToolStripMenuItem("Start / Stop HTTPS Tunnel")
                tunnel_item.Click += toggle_tunnel
                menu.Items.Add(tunnel_item)

                def on_menu_opening(_s: Any, _e: Any) -> None:
                    is_running = bool(tunnel_manager.state().get("running"))
                    tunnel_item.Text = "Stop HTTPS Tunnel" if is_running else "Start HTTPS Tunnel"

                menu.Opening += on_menu_opening

            menu.Items.Add(WinForms.ToolStripSeparator())

            quit_item = WinForms.ToolStripMenuItem("Quit Completely (Stop iOS & Tunnel)")
            quit_item.Click += quit_app
            menu.Items.Add(quit_item)

            tray.ContextMenuStrip = menu
            tray.DoubleClick += restore_window
            state["tray"] = tray
        except Exception as exc:
            print(f"[UDAAN HUB] System tray unavailable: {exc}")

    def on_closing() -> bool:
        if state["allow_quit"]:
            tray = state.get("tray")
            if tray is not None:
                try:
                    tray.Visible = False
                    tray.Dispose()
                except Exception:
                    pass
                state["tray"] = None
            return True

        # Minimize to tray instead of quitting so iOS & HTTPS tunnel keep running!
        try:
            window.hide()
            tray = state.get("tray")
            if tray is not None and not state["notified"]:
                import System.Windows.Forms as WinForms

                tray.ShowBalloonTip(
                    3500,
                    "UDAAN HUB is running in the background",
                    "iOS access & HTTPS tunnel stay active. Double-click this tray icon to reopen, or right-click to Quit.",
                    WinForms.ToolTipIcon.Info,
                )
                state["notified"] = True
            return False
        except Exception:
            return True

    def notify_balloon(title: str, body: str, is_warn: bool = False) -> None:
        try:
            native = getattr(window, "native", None)

            def _show() -> None:
                tray = state.get("tray")
                if tray is None:
                    return
                import System.Windows.Forms as WinForms

                icon = WinForms.ToolTipIcon.Warning if is_warn else WinForms.ToolTipIcon.Info
                tray.ShowBalloonTip(4500, (title or "UDAAN HUB Alert")[:63], (body or "")[:240], icon)

            if native is not None and getattr(native, "InvokeRequired", False):
                import System

                native.Invoke(System.Action(_show))
            else:
                _show()
        except Exception:
            pass

    window.events.before_show += on_before_show
    window.events.closing += on_closing
    restore_window.quit_app = quit_app  # type: ignore[attr-defined]
    restore_window.tray_state = state  # type: ignore[attr-defined]
    restore_window.notify_balloon = notify_balloon  # type: ignore[attr-defined]
    return restore_window
