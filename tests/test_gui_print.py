"""GUI: File > Print… (Ctrl+P) dialog, driven for real under Xvfb.

Skipped headless like the other App tests (run ``xvfb-run -a pytest``).
CUPS is faked with tiny scripts, the font is the bundled fixture.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plaintexteditor import gui, guiconfig, printing  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "fixtures", "DejaVuSansMono-subset.ttf")
needs_display = pytest.mark.skipif(
    not os.environ.get("DISPLAY") or os.name == "nt",
    reason="needs a display (xvfb-run)")


def _script(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


@pytest.fixture()
def app(home, monkeypatch):
    monkeypatch.setenv("PLAINTEXTEDITOR_PRINT_FONT", FIXTURE)
    monkeypatch.setenv("PLAINTEXTEDITOR_PRINT_NO_FALLBACK", "1")
    monkeypatch.setattr(printing, "IS_WINDOWS", False)
    guiconfig.set_theme("dark")
    a = gui.build_app()()
    a.update()
    yield a
    try:
        a.destroy()
    except Exception:
        pass


def _menu_labels(menu):
    out = []
    for i in range(menu.index("end") + 1):
        try:
            out.append((menu.entrycget(i, "label"),
                        menu.entrycget(i, "accelerator")))
        except Exception:
            pass
    return out


@needs_display
def test_file_menu_has_print_and_shortcuts(app):
    bar = app._aura_menu
    filem = app.nametowidget(bar.entrycget(0, "menu"))
    labels = _menu_labels(filem)
    assert ("Print…", "Ctrl+P") in labels
    assert ("Quick switcher…", "Ctrl+Shift+P") in labels
    tab = app._cur()
    tab.text.focus_force()
    app.update()
    tab.text.event_generate("<Control-p>")
    app.update()
    dlg = getattr(app, "_print_dlg", None)
    assert dlg is not None and dlg.winfo_exists() and dlg.title() == "Print"
    dlg.close()


@needs_display
def test_print_dialog_without_printers(app, tmp_path, monkeypatch):
    monkeypatch.setenv("PLAINTEXTEDITOR_LPSTAT", _script(
        tmp_path / "lpstat",
        'echo "lpstat: No destinations added." >&2; exit 1\n'))
    dlg = app._print_dialog()
    app.update()
    c = dlg._print_controls
    assert "No printers" in c["msg"].cget("text")
    assert c["print_button"].cget("state") == "disabled"
    # Save as PDF still works
    out = tmp_path / "out.pdf"
    tab = app._cur()
    tab.set_text("Grüße — Ελληνικά\n")
    assert app._export_pdf(tab, str(out), c["options"](), dlg)
    assert out.read_bytes().startswith(b"%PDF")
    assert "Saved out.pdf" in app.statusbar._label.cget("text")


@needs_display
def test_print_dialog_sends_job(app, tmp_path, monkeypatch):
    log = tmp_path / "lp.log"
    monkeypatch.setenv("PLAINTEXTEDITOR_LPSTAT", _script(
        tmp_path / "lpstat",
        'case "$1" in -e) printf "Office\\nPDF\\n";; '
        '-d) echo "system default destination: PDF";; esac\n'))
    monkeypatch.setenv("PLAINTEXTEDITOR_LP", _script(
        tmp_path / "lp", f'echo "$@" > "{log}"\n'
        'echo "request id is Office-3 (1 file(s))"\n'))
    app._cur().set_text("hello printer\n")
    dlg = app._print_dialog()
    app.update()
    c = dlg._print_controls
    assert c["printer"].get() == "PDF"                # the CUPS default
    c["printer"].set("Office")
    c["copies"].delete(0, "end")
    c["copies"].insert(0, "3")
    c["do_print"]()
    app.update()
    argv = log.read_text().split()
    assert argv[:4] == ["-d", "Office", "-n", "3"]
    assert not dlg.winfo_exists()


@needs_display
def test_print_dialog_bad_input_stays_open(app, tmp_path, monkeypatch):
    monkeypatch.setenv("PLAINTEXTEDITOR_LPSTAT", _script(
        tmp_path / "lpstat", 'case "$1" in -e) echo Office;; esac\n'))
    dlg = app._print_dialog()
    app.update()
    c = dlg._print_controls
    c["copies"].delete(0, "end")
    c["copies"].insert(0, "lots")
    c["do_print"]()
    app.update()
    assert dlg.winfo_exists()
    assert "whole number" in c["msg"].cget("text")
    dlg.close()
