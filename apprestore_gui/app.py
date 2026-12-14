from __future__ import annotations

import argparse
import ctypes
import os
import sys


def _release_windows_console() -> None:
    """Close a python.exe console so ipatool cannot prompt in a black window.

    A windowed parent makes child tools use CREATE_NO_WINDOW. The keychain
    passphrase is then typed in the Qt dialog and written to a hidden ConPTY.
    """

    if sys.platform != "win32":
        return
    if os.environ.get("APPRESTORE_KEEP_CONSOLE") == "1":
        return
    kernel = ctypes.windll.kernel32
    try:
        if not kernel.GetConsoleWindow():
            return
        kernel.FreeConsole()
    except (AttributeError, OSError):
        return
    for name, mode in (("stdin", "r"), ("stdout", "w"), ("stderr", "w")):
        stream = open(os.devnull, mode, encoding="utf-8", errors="replace")  # noqa: SIM115
        setattr(sys, name, stream)
        setattr(sys, f"__{name}__", stream)


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)

    # A frozen bundle is also the "interpreter" for pymobiledevice3 child
    # processes.  Handle that before argparse or Qt so no window appears.
    from apprestore_core.frozen import ensure_std_streams, is_frozen, maybe_dispatch

    # Windowed builds have no console: sys.stdout/stderr may be None.
    ensure_std_streams()

    dispatched = maybe_dispatch(raw)
    if dispatched is not None:
        return dispatched

    # CI smoke check of the unpacked build, without login or a window.
    if raw[:1] == ["--update-health-check"]:
        from apprestore_gui.updater import health_check

        return health_check()

    parser = argparse.ArgumentParser(prog="apprestore-gui")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="use the Widgets demo device/apps and prefetch real App Store icons",
    )
    parser.add_argument(
        "--ui",
        choices=("widgets", "quick", "quick-legacy"),
        # The packaged exe opens the new window. From source, widgets stays
        # the default so the old shell is still one flag away.
        default="quick" if is_frozen() else "widgets",
        help=(
            "widgets is the current window; quick is the Qt Quick window in "
            "design 4b; quick-legacy is the previous Qt Quick window"
        ),
    )
    parser.add_argument(
        "--screenshot-dir",
        type=str,
        default="",
        help="capture offscreen PNGs of Widgets pages into this directory and exit",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="print JSON diagnostics of the bundle (no window) and exit",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="",
        help="with --self-test: also write the JSON report to this file",
    )
    parser.add_argument("--diagnose-download", action="append", default=[], metavar="APP_ID[:VERSION_ID]",
                        help="with --ui quick: inspect read-only download channels once after GUI unlock")
    parser.add_argument("--diagnostics-output", default="build/diagnostics/download-probe.json",
                        help="safe JSON report for --diagnose-download (no credentials or asset URLs)")
    parser.add_argument("--diagnostics-country", default="", metavar="COUNTRY",
                        help="wait for this account country; never change the storefront")
    parser.add_argument("--diagnostics-owned-control", action="store_true",
                        help="also inspect one app from this signed-in account's purchase history")
    args = parser.parse_args(raw)

    # Both Quick frontends always create a live session. Fail before Qt or
    # any device/account access when a demo or capture was requested.
    if (args.demo or args.screenshot_dir) and args.ui != "widgets":
        parser.error("--demo and --screenshot-dir require --ui widgets")

    if args.diagnose_download:
        if args.ui != "quick" or args.demo or args.self_test or args.screenshot_dir:
            parser.error("download diagnostics require the real --ui quick window")
        from apprestore_gui.download_diagnostics import diagnostic_country, parse_targets
        try:
            diagnostic_targets = parse_targets(args.diagnose_download)
            expected_country = diagnostic_country(args.diagnostics_country)
        except ValueError as exc:
            parser.error(str(exc))

    if args.self_test:
        from pathlib import Path

        from apprestore_gui.selftest import run_self_test

        return run_self_test(Path(args.output) if args.output else None)

    if args.ui == "quick":
        _release_windows_console()
        from apprestore_gui.ui4b.window import main as quick_4b_main

        if args.diagnose_download:
            from pathlib import Path
            return quick_4b_main(diagnostic_targets=diagnostic_targets, diagnostic_output=Path(args.diagnostics_output),
                                 diagnostic_country=expected_country, diagnostic_owned_control=args.diagnostics_owned_control)
        return quick_4b_main()

    if args.ui == "quick-legacy":
        _release_windows_console()
        from apprestore_gui.quick_window import main as quick_main

        return quick_main()

    if not args.screenshot_dir:
        _release_windows_console()

    # Prefer offscreen when capturing or when no display.
    if args.screenshot_dir and not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtWidgets import QApplication

    from apprestore_gui.icons_cache import ArtworkCache, prefetch_many
    from apprestore_gui.main_window import MainWindow, NAV
    from apprestore_gui.service_adapter import GuiService
    from apprestore_gui.theme import STYLESHEET, load_fonts, pin_light_native_chrome
    from apprestore_gui.ui_icons import app_icon
    from apprestore_gui import demo

    app = QApplication(sys.argv)
    pin_light_native_chrome(app)
    app.setApplicationName("AppRestore")
    app.setWindowIcon(app_icon())
    family = load_fonts()
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)
    font = app.font()
    font.setFamily(family)
    font.setPixelSize(13)
    app.setFont(font)

    artwork = ArtworkCache()
    if args.demo:
        prefetch_many(demo.demo_prefetch_targets(), artwork)

    service = GuiService(demo_mode=args.demo)
    window = MainWindow(service, artwork)
    window.show()

    if args.screenshot_dir:
        from pathlib import Path

        out = Path(args.screenshot_dir)
        out.mkdir(parents=True, exist_ok=True)
        # Ensure data loaded
        window.refresh_device()
        window.reload_offloaded()
        window.reload_missing()
        window.reload_library()
        window.reload_doctor()
        app.processEvents()
        for key, _label in NAV:
            window._show_page(key)
            app.processEvents()
            pix = window.grab()
            safe = key.replace("/", "-")
            path = out / f"{safe}.png"
            pix.save(str(path), "PNG")
            print(f"wrote {path}")
        # hero overview
        window._show_page("overview")
        app.processEvents()
        window.grab().save(str(out / "hero.png"), "PNG")
        print(f"wrote {out / 'hero.png'}")
        return 0

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
