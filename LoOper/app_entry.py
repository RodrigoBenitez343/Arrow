import sys
import os
import math
import subprocess
import signal
import multiprocessing
import time
import logging

os.environ.setdefault("YOLO_AUTOINSTALL", "false")

# This entry script lives inside LoOper/ (a frozen build runs it from the bundle
# root).  _ROOT is the app root in both modes - LoOper/ when frozen, the repo
# root when run from source - so ``from LoOper.<pkg>`` and ``LoOper/main.py``
# resolve exactly as they did when this file sat at the repo root.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = _HERE if getattr(sys, "frozen", False) else os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# CRITICAL: Interpreter mode must be checked BEFORE any other code imports.
# When safe_python = Looper.exe (compiled build), calling 
#   Looper.exe sandbox_agent.py --port 8000
# must execute sandbox_agent.py WITHOUT opening the GUI.
# In frozen mode we skip the os.path.exists() check because the script
# lives in the caller's filesystem (e.g. C:\TempShared), not inside
# the PyInstaller bundle, so the bundled app_entry.py path doesn't apply.
if (len(sys.argv) > 1
        and sys.argv[1].endswith('.py')
        and (getattr(sys, 'frozen', False) or os.path.exists(sys.argv[1]))):
    script_path = sys.argv[1]
    sys.argv = sys.argv[1:]  # script sees itself as sys.argv[0]
    script_dir = os.path.dirname(os.path.abspath(script_path))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        with open(script_path, 'rb') as _f:
            _code = _f.read()
        exec(_code, {
            '__name__': '__main__',
            '__file__': script_path,
            '__builtins__': __builtins__,
            'os': os, 'sys': sys,
        })
        sys.exit(0)
    except Exception as _e:
        import traceback
        print(f"Error executing script {script_path}: {_e}")
        traceback.print_exc()
        sys.exit(1)

# Handle -m module invocations (e.g. pip) so subprocess calls don't spawn new GUI instances.
if (len(sys.argv) > 1
        and sys.argv[1] == '-m'
        and len(sys.argv) > 2):
    module_name = sys.argv[2]
    sys.argv = sys.argv[2:]
    try:
        import runpy
        runpy.run_module(module_name, run_name="__main__", alter_sys=True)
        sys.exit(0)
    except Exception as e:
        print(f"Error running module {module_name}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

if sys.platform == "win32":
    try:
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    except Exception:
        pass

def _venv_launcher_python() -> str:
    """Return the python executable that must launch main.py.

    The native OCR stack (paddle/torch) is only tested inside the project
    venv (see run_looper.bat).  Launching with the system Python runs an
    untested paddleocr 3.x stack that has crashed natively during OCR
    inference (WerFault / 0xc0000005 access violation), taking the whole
    app down.  When launched outside the venv, re-exec with the venv
    python so the tested stack is always used.
    """
    if getattr(sys, "frozen", False):
        return sys.executable
    try:
        root = _ROOT
        venv_py = os.path.join(root, ".venv", "Scripts", "python.exe")
        if os.path.exists(venv_py) and os.path.normcase(
            os.path.realpath(sys.executable)
        ) != os.path.normcase(os.path.realpath(venv_py)):
            print(f"[launcher] Using venv interpreter: {venv_py}")
            return venv_py
    except Exception:
        pass
    return sys.executable


# The launcher runs as a standard user - no UAC relaunch.  Older shortcuts may
# still pass the legacy --elevated flag; drop it so it never reaches the app.
if "--elevated" in sys.argv:
    try:
        sys.argv.remove("--elevated")
    except Exception:
        pass


# Move win32 imports to top for better performance and reliability
try:
    import win32gui
    import win32process
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False
if getattr(sys, 'frozen', False):
    meipass = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
    exe_dir = os.path.dirname(sys.executable)
    internal_dir = meipass
    if os.path.basename(internal_dir).lower() != '_internal':
        candidate_internal = os.path.join(exe_dir, '_internal')
        if os.path.isdir(candidate_internal):
            internal_dir = candidate_internal

    try:
        os.chdir(exe_dir)
    except Exception:
        pass

    if exe_dir and exe_dir not in sys.path:
        sys.path.insert(0, exe_dir)
    if internal_dir and internal_dir not in sys.path:
        sys.path.insert(0, internal_dir)

    # CRITICAL: Add Paddle's libs directory to PATH and DLL search path
    # When paddle is excluded from PYZ, it lives in _internal/paddle
    paddle_libs = os.path.join(internal_dir, 'paddle', 'libs')
    if os.path.exists(paddle_libs):
        os.environ['PATH'] = paddle_libs + os.pathsep + os.environ['PATH']
        if hasattr(os, 'add_dll_directory'):
            try:
                os.add_dll_directory(paddle_libs)
            except Exception:
                pass
    
    # Also add paddle/base just in case
    paddle_base = os.path.join(internal_dir, 'paddle', 'base')
    if os.path.exists(paddle_base):
        os.environ['PATH'] = paddle_base + os.pathsep + os.environ['PATH']
        if hasattr(os, 'add_dll_directory'):
            try:
                os.add_dll_directory(paddle_base)
            except Exception:
                pass

from PyQt5.QtWidgets import QApplication, QWidget, QMessageBox
from PyQt5.QtCore import Qt, QTimer, QPointF
from PyQt5.QtGui import QColor, QPainter, QPen, QPolygonF

# The splash IS the app's pointer: the agent-mode arrow traces the app's name
# stroke by stroke, and the whole surface dissolves the moment the main window
# is up.  The pointer's polygon and paint come from the widget that draws the
# real cursor, so the splash can never drift from it.
from LoOper.NGUI.constants import ACCENT_COLOR
from LoOper.NGUI.widgets.agent_dot import paint_arrow
from LoOper.splash_strokes import ASPECT, STROKES

# Splash geometry: the word, and the pen that traces it.
SPLASH_W = 360
SPLASH_H = 235
WORD_W = SPLASH_W - 56          # the span the word is fitted into
WORD_H = 180
WORD_TOP = 20
FADE_S = 0.45                   # the surface dissolving once the app is up
TICK_MS = 16
ARROW_SCALE = 0.85              # same pointer, sized to the thin ink line
EASE_PER_S = 5.0                # how fast the pen catches the reported load

# The word as thin single-line strokes.  LoOper/splash_strokes.py holds the pen
# path lifted straight from the reference signature: one entry per pen stroke,
# in writing order.  The arrow rides the head of the stroke it is drawing, so
# the word is traced rather than revealed.


def _run_main_app():
    """Import and run the main application logic"""
    try:
        # Import the main module. This will be bundled by PyInstaller.
        from LoOper.main import run_app
        run_app()
    except Exception as e:
        print(f"Error launching main app: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


class Splash(QWidget):
    """Start-up splash: the agent-mode arrow traces the app's name.

    LoOper/splash_strokes.py holds the word as pen strokes in writing order.
    The arrow rides the head of the stroke being drawn, the ink is left solid
    behind it (no fade, no dots), and the drawing advances with the real load,
    landing on the last point when the main window is up.  The whole surface
    then dissolves (fade()).  One run, no loop.
    """

    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedSize(SPLASH_W, SPLASH_H)

        self._strokes, self._word_w, self._word_h = _word_strokes(WORD_W, WORD_H)
        self._segs = [[math.dist(a, b) for a, b in zip(st, st[1:])]
                      for st in self._strokes]
        self._total = sum(sum(segs) for segs in self._segs)
        self._x0 = (SPLASH_W - WORD_W) / 2.0
        self._y0 = float(WORD_TOP)
        # Ink weight follows the word: a hairline, thin as the reference.
        self._pen_w = max(1.4, self._word_h * 0.010)
        self._target = 0.0          # what the load reports
        self._shown = 0.0           # what is drawn (eased, never steps)
        self._alpha = 1.0
        self._closing = False
        self._last = time.perf_counter()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(TICK_MS)

        try:
            g = QApplication.primaryScreen().availableGeometry()
            self.move(g.center().x() - self.width() // 2,
                      g.center().y() - self.height() // 2)
        except Exception:
            pass

    # ── State ────────────────────────────────────────────────────────

    def set_progress(self, pct: int):
        """How much of start-up is done: how far the arrow has written."""
        self._target = max(0.0, min(1.0, pct / 100.0))

    def fade(self):
        """App is up: land on the end of the line, then dissolve and close."""
        self._shown = self._target = 1.0
        self._closing = True

    def _tick(self):
        now = time.perf_counter()
        dt = max(0.0, now - self._last)
        self._last = now
        if self._closing:
            self._alpha -= dt / FADE_S
            if self._alpha <= 0.0:
                self._timer.stop()
                self.close()
                return
        else:
            # Frame-rate independent approach: the drawn line glides to the
            # reported load instead of stepping with each 250 ms poll.
            self._shown += ((self._target - self._shown)
                            * (1.0 - math.exp(-EASE_PER_S * dt)))
            if abs(self._target - self._shown) < 0.001:
                self._shown = self._target
        self.update()

    # ── Painting ─────────────────────────────────────────────────────

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setOpacity(self._alpha)
        painter.translate(self._x0, self._y0)

        color = QColor(ACCENT_COLOR)
        pen = QPen(color)
        pen.setWidthF(self._pen_w)
        # Flat caps and mitred joins: the script's points stay points.  A round
        # cap would blunt every stroke end the way a felt tip does.
        pen.setCapStyle(Qt.FlatCap)
        pen.setJoinStyle(Qt.MiterJoin)
        painter.setPen(pen)

        # Ink is laid down stroke by stroke in writing order; the last drawn
        # point is where the arrow sits and which way it faces.  Nothing
        # behind it fades - fade() is the only fade.
        left = self._total * self._shown
        head = self._strokes[0][0]
        heading = 0.0
        for stroke, segs in zip(self._strokes, self._segs):
            if left <= 0.0:
                break
            span = sum(segs)
            if left >= span:
                painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in stroke]))
                head, heading = stroke[-1], _seg_heading(stroke, segs)
                left -= span
                continue
            part = []
            acc = 0.0
            for i, d in enumerate(segs):
                part.append(stroke[i])
                if acc + d >= left:
                    t = 0.0 if d < 1e-9 else (left - acc) / d
                    ax, ay = stroke[i]
                    bx, by = stroke[i + 1]
                    head = (ax + (bx - ax) * t, ay + (by - ay) * t)
                    heading = math.atan2(by - ay, bx - ax)
                    part.append(head)
                    break
                acc += d
            painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in part]))
            left = 0.0

        paint_arrow(painter, head[0], head[1], -heading, color,
                    scale=ARROW_SCALE)
        painter.end()


def _seg_heading(stroke, segs):
    """Direction of the last real segment of a stroke (radians, y down)."""
    for i in range(len(segs) - 1, -1, -1):
        if segs[i] > 1e-6:
            ax, ay = stroke[i]
            bx, by = stroke[i + 1]
            return math.atan2(by - ay, bx - ax)
    return 0.0


def _word_strokes(width, height):
    """The baked pen path, scaled to and centred in the word box.

    Returns (strokes, word_w, word_h) with strokes already in box-local
    coordinates, so painting only needs the one translate.
    """
    h = min(float(height), width / ASPECT)
    w = h * ASPECT
    ox = (width - w) / 2.0
    oy = (height - h) / 2.0
    return ([[(ox + x * w, oy + y * h) for x, y in st] for st in STROKES],
            w, h)


def _find_main_window():
    if not HAS_WIN32:
        return False
    try:
        found = False
        current_pid = os.getpid()
        def _enum(hwnd, _):
            nonlocal found
            if found: return
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd)
                if title and any(k in title.lower() for k in ("arrow", "looper")):
                    # Double check it's not this process (the splash process)
                    _, wpid = win32process.GetWindowThreadProcessId(hwnd)
                    if int(wpid) != current_pid:
                        # Also check size to avoid catching small/utility windows
                        try:
                            rect = win32gui.GetWindowRect(hwnd)
                            w = rect[2] - rect[0]
                            h = rect[3] - rect[1]
                            if w > 200 and h > 200:
                                found = True
                        except Exception:
                            found = True # Fallback if rect fails
        win32gui.EnumWindows(_enum, None)
        return found
    except Exception:
        return False

def _find_main_window_for_pid(pid: int):
    if not HAS_WIN32:
        return False
    found = False
    def _enum(hwnd, _):
        nonlocal found
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd)
            if not title:
                return
            # Be flexible with title but ensure it contains the app name
            if not any(k in title.lower() for k in ("arrow", "looper")):
                return
            _, wpid = win32process.GetWindowThreadProcessId(hwnd)
            if int(wpid) != int(pid):
                return
            try:
                rect = win32gui.GetWindowRect(hwnd)
                w = rect[2] - rect[0]
                h = rect[3] - rect[1]
                # Main window should be reasonably large
                if w < 300 or h < 200:
                    return
            except Exception:
                pass
            found = True
        except Exception:
            pass
    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        return False
    return found

def launch():
    app = QApplication(sys.argv)
    base = _ROOT
    if getattr(sys, 'frozen', False):
        base = getattr(sys, '_MEIPASS', base)

    splash = Splash()
    splash.show()

    main_path = os.path.join(base, "LoOper", "main.py")
    if getattr(sys, 'frozen', False):
        # Update main_path to point into _internal if it exists there
        internal_main = os.path.join(base, "_internal", "LoOper", "main.py")
        if os.path.exists(internal_main):
            main_path = internal_main
    
    if not getattr(sys, 'frozen', False) and not os.path.exists(main_path):
        QTimer.singleShot(1500, app.quit)
        return app.exec_()
    
    creationflags = 0
    if os.name == "nt":
        try:
            # CREATE_NEW_PROCESS_GROUP = 0x00000200
            # CREATE_NO_WINDOW = 0x08000000
            creationflags = 0x00000200 | 0x08000000
        except Exception:
            creationflags = 0x08000000  # Fallback to at least hide window

    # Determine command to launch main app
    if getattr(sys, 'frozen', False):
        # When frozen, launch ourselves with the --run-main flag
        main_cmd = [sys.executable, "--run-main"]
        # Use bundle root as cwd for the child process
        launch_cwd = base
    else:
        # When running as script, launch main.py — always under the venv
        # interpreter (the paddle/torch OCR stack is only tested there;
        # the system Python's paddleocr 3.x has crashed natively).
        main_cmd = [_venv_launcher_python(), main_path]
        launch_cwd = os.path.dirname(main_path)

    proc = subprocess.Popen(
        main_cmd,
        cwd=launch_cwd,
        stdout=None,
        stderr=None,
        creationflags=creationflags,
    )

    start_time = time.time()
    min_splash_time = 4.0 # Minimum 4 seconds for splash screen
    ready_seen = False
    def _kill_process_tree():
        # Kill Main Process
        try:
            import psutil
            try:
                p = psutil.Process(proc.pid)
                for child in p.children(recursive=True):
                    try:
                        child.terminate()
                    except Exception:
                        pass
                _, _ = psutil.wait_procs(p.children(recursive=True), timeout=3)
            except Exception:
                pass
        except Exception:
            pass
        try:
            if os.name == "nt":
                try:
                    # Add CREATE_NO_WINDOW for taskkill
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], check=False, capture_output=True, creationflags=0x08000000)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            if os.name == "nt":
                try:
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                except Exception:
                    pass
            proc.terminate()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def check_state():
        nonlocal ready_seen
        # The child can die within a second of spawn - a broken bundle dies on
        # its first import, long before it can open a window.  Without this
        # branch the splash polled for the full 60 s and then silently closed,
        # so a failed launch looked exactly like "the app never opens".
        if not ready_seen:
            try:
                exit_code = proc.poll()
            except Exception:
                exit_code = None
            if exit_code is not None:
                try:
                    poll.stop()
                except Exception:
                    pass
                print(
                    f"Arrow did not start: the app process exited with code "
                    f"{exit_code} before opening a window.",
                    file=sys.stderr,
                )
                try:
                    QMessageBox.critical(
                        None,
                        "Arrow did not start",
                        f"The application process exited (code {exit_code}) "
                        "before opening a window.\n\nSee automation.log in "
                        "the Arrow install folder (runtime\\logs) for the "
                        "failure.",
                    )
                except Exception:
                    pass
                QTimer.singleShot(100, app.quit)
                return
        try:
            has_window_pid = _find_main_window_for_pid(proc.pid)
        except Exception:
            has_window_pid = False
        try:
            has_window_any = _find_main_window()
        except Exception:
            has_window_any = False

        elapsed = time.time() - start_time

        # The underline IS the load bar: it advances with the run every poll and
        # only lands on the far end when the window is really up.
        if not ready_seen:
            try:
                splash.set_progress(
                    min(97, int((elapsed / min_splash_time) * 100)))
            except Exception:
                pass

        # Only consider ready if window exists AND minimum time has passed
        if not ready_seen and (has_window_pid or has_window_any):
            if elapsed >= min_splash_time:
                ready_seen = True
                try:
                    splash.set_progress(100)
                except Exception:
                    pass
                try:
                    poll.stop()
                except Exception:
                    pass
                # The trail dissolves rather than the window vanishing under
                # it: the splash closes itself when the fade has landed.
                splash.fade()
                # The app is up: quit promptly instead of waiting on the
                # 60 s fallback timer.  The fade is ~0.45 s; quit after it lands.
                QTimer.singleShot(int(FADE_S * 1000) + 100, app.quit)
        elif ready_seen and not (has_window_pid or has_window_any):
            if proc.poll() is None:
                _kill_process_tree()
            try:
                poll.stop()
            except Exception:
                pass
            QTimer.singleShot(100, app.quit)

    poll = QTimer(splash)
    poll.timeout.connect(check_state)
    poll.start(250)

    QTimer.singleShot(60000, lambda: app.quit())
    return app.exec_()

if __name__ == "__main__":
    multiprocessing.freeze_support()
    
    # CRITICAL: Check if we should run in "interpreter mode" for code nodes in frozen builds.
    # This prevents recursive LoOper launches by allowing LoOper.exe to act as a Python 
    # interpreter for its own bundled environment when passed a .py file.
    if len(sys.argv) > 1 and sys.argv[1].endswith('.py') and os.path.exists(sys.argv[1]):
        script_path = sys.argv[1]
        # Shift arguments so the script sees itself as sys.argv[0]
        sys.argv = sys.argv[1:]
        
        # Add the script's directory to sys.path
        script_dir = os.path.dirname(os.path.abspath(script_path))
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
            
        try:
            with open(script_path, 'rb') as f:
                code_content = f.read()
            # Execute the script in the context of the bundled environment
            exec_globals = {
                '__name__': '__main__',
                '__file__': script_path,
                '__builtins__': __builtins__,
            }
            # Import modules that might be needed by the script
            import os as _os
            import sys as _sys
            exec_globals['os'] = _os
            exec_globals['sys'] = _sys
            
            exec(code_content, exec_globals)
            sys.exit(0)
        except Exception as e:
            print(f"Error executing script {script_path}: {e}")
            import traceback
            traceback.print_exc()
            sys.exit(1)

    # Handle -m module invocations (e.g. pip) for development / subprocess guard.
    if len(sys.argv) > 1 and sys.argv[1] == '-m' and len(sys.argv) > 2:
        module_name = sys.argv[2]
        sys.argv = sys.argv[2:]
        try:
            import runpy
            runpy.run_module(module_name, run_name="__main__", alter_sys=True)
            sys.exit(0)
        except Exception as e:
            print(f"Error running module {module_name}: {e}")
            import traceback
            traceback.print_exc()
            sys.exit(1)

    # Check if we are being called to run the main app logic
    if "--run-main" in sys.argv:
        sys.argv.remove("--run-main")
        _run_main_app()
    elif "--install-deps" in sys.argv:
        try:
            print("Installing/Verifying PaddleOCR dependencies...")
            
            # Ensure sys.path includes the bundle directory for imports
            if getattr(sys, 'frozen', False):
                 meipass = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
                 exe_dir = os.path.dirname(sys.executable)
                 internal_dir = meipass
                 if os.path.basename(internal_dir).lower() != '_internal':
                     candidate_internal = os.path.join(exe_dir, '_internal')
                     if os.path.isdir(candidate_internal):
                         internal_dir = candidate_internal
                     else:
                         candidate_internal = os.path.join(meipass, '_internal')
                         if os.path.isdir(candidate_internal):
                             internal_dir = candidate_internal
                 if internal_dir not in sys.path:
                     sys.path.insert(0, internal_dir)

            # Try to import using the app's own logic which handles bundled models
            try:
                # Attempt to import the ocr_engine from the package
                # We try multiple import paths to be safe
                try:
                    from LoOper.player import ocr_engine
                except ImportError:
                    try:
                        from player import ocr_engine
                    except ImportError:
                         # If we can't import the engine, fall back to direct check
                         raise ImportError("Could not import ocr_engine")

                print(f"OCR Available: {ocr_engine.ocr_available()}")
                
                if ocr_engine.ocr_available():
                    # This will trigger the bundled model check in _get_paddle_ocr
                    ocr = ocr_engine._get_paddle_ocr("en")
                    if ocr:
                        print("PaddleOCR initialized successfully using app configuration.")
                    else:
                        print("PaddleOCR initialization returned None.")
                        sys.exit(1)
                else:
                    print("OCR reported as unavailable in config.")
                    # Try to force initialization anyway to see the error
                    ocr_engine._get_paddle_ocr("en")
                    
            except Exception as e:
                print(f"Standard initialization failed: {e}")
                print("Falling back to direct initialization...")
                
                # Fallback: direct initialization (similar to old logic but cleaner)
                os.environ["FLAGS_use_mkldnn"] = "0"
                os.environ["FLAGS_enable_mkldnn"] = "0"
                
                from paddleocr import PaddleOCR
                PaddleOCR(lang='en', show_log=True, use_angle_cls=True, enable_mkldnn=False)
                
            print("PaddleOCR dependencies check completed.")
        except Exception as e:
            print(f"Error installing dependencies: {e}")
            import traceback
            traceback.print_exc()
            sys.exit(1)
        sys.exit(0)
    else:
        launch()
