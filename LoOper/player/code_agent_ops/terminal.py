"""terminal.py — one child process the AGENT drives (interactive terminal).

The user's Terminal page runs ``_ShellWorker``: fire a command, wait for it,
show what it said.  An agent needs the other half — a process it can keep
talking to:

- start a command and read what it printed so far;
- answer a prompt that is waiting for input (``write``);
- kill a job that will never finish.

A job is a real ``Popen`` with pipes and a pump thread, so the output lands in
a buffer and a blocked child can never block the caller.  ONE job at a time
per panel: the tool that took the terminal over is the one being consulted, so
a second command replaces the first instead of leaking a process.
"""
import itertools
import os
import subprocess
import threading
import time

__all__ = ['ShellJob', 'ShellSession']

NO_OUTPUT = '(no output)'


class ShellJob:
    """One command, kept alive: its output is pumped into a buffer."""

    _ids = itertools.count(1)

    def __init__(self, command, cwd, path_prefix=''):
        self.id = 'job%d' % next(self._ids)
        self.command = str(command or '')
        self._cwd = str(cwd or '')
        self._path_prefix = str(path_prefix or '')
        self._proc = None
        self._pump = None
        self._lines = []
        self._lock = threading.Lock()
        self._eof = False

    # -- lifecycle -----------------------------------------------------

    def start(self):
        env = dict(os.environ)
        if self._path_prefix:
            env['PATH'] = (self._path_prefix + os.pathsep
                           + env.get('PATH', ''))
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' \
            else 0
        self._proc = subprocess.Popen(
            self.command, shell=True, cwd=self._cwd or None, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding='utf-8',
            errors='replace', bufsize=1, creationflags=flags,
        )
        self._pump = threading.Thread(target=self._pump_output, daemon=True)
        self._pump.start()
        return self

    def _pump_output(self):
        try:
            for line in self._proc.stdout:
                if not line:
                    break
                with self._lock:
                    self._lines.append(line)
        except Exception:
            pass
        finally:
            with self._lock:
                self._eof = True

    def alive(self):
        return self._proc is not None and self._proc.poll() is None

    def finished(self):
        if self._proc is None:
            return True
        return self._proc.poll() is not None and self._eof

    def exit_code(self):
        return None if self._proc is None else self._proc.poll()

    # -- io ------------------------------------------------------------

    def drain(self):
        """Everything printed since the last call."""
        with self._lock:
            text = ''.join(self._lines)
            self._lines = []
        return text

    def wait(self, seconds):
        """Drain until the job ends or *seconds* pass (always returns text)."""
        deadline = time.time() + max(0.0, float(seconds or 0))
        while self.alive() and time.time() < deadline:
            time.sleep(0.05)
        if self._pump is not None:
            # A finished child's pump closes the pipe right after the last
            # line; give it that instant so the tail is not lost.
            self._pump.join(0.4 if self.finished() else 0.05)
        return self.drain()

    def write(self, text):
        """Send *text* to the job's stdin (a prompt waiting for an answer)."""
        if not self.alive():
            return False
        try:
            self._proc.stdin.write(str(text))
            self._proc.stdin.flush()
            return True
        except Exception:
            return False

    def kill(self):
        """Terminate the job (never raises); returns what it printed last."""
        if self._proc is not None and self.alive():
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        return self.drain()


class ShellSession:
    """The agent's terminal: one interactive job, driven by the ``terminal``
    tool.  Every failure is reported as text (the tool layer turns a refusal
    into a fact for the model)."""

    def __init__(self, timeout=8.0, cap=120.0):
        self._job = None
        self._timeout = float(timeout)
        self._cap = float(cap)

    @property
    def job(self):
        return self._job

    def close(self):
        """Drop the current job (request ended / node switched)."""
        if self._job is not None:
            self._job.kill()
            self._job = None

    # -- the tool's four operations ------------------------------------

    def run(self, command=None, cwd='', path_prefix='', input_text=None,
            kill=False, timeout=None):
        """``$ command`` / ``input`` / ``kill`` — returns the model-facing text.

        ``command`` starts a job (replacing a still-running one), ``input``
        answers the running job's stdin, ``kill`` stops it.  The returned text
        always says whether the job is still alive, so the model knows if it
        owes the next input.
        """
        command = str(command or '').strip()
        if kill:
            if self._job is None:
                return 'there is no terminal job to stop'
            tail = self._job.kill()
            name = self._job.command
            self._job = None
            return '$ %s\n%s\n[killed]' % (name, tail.rstrip() or NO_OUTPUT)
        want = self._clamp(timeout)
        if input_text is not None:
            if self._job is None:
                return ('there is no terminal job running — start one with '
                        '{"command": "<cmd>"}')
            if not self._job.write(str(input_text)):
                tail = self._job.drain()
                self._job = None
                return ('the job had already finished and took no input\n%s'
                        % (tail.rstrip() or NO_OUTPUT))
            tail = self._job.wait(min(want, 5.0))
            return self._render('sent input', tail)
        if not command:
            return ('the terminal tool needs "command" (start a command), '
                    '"input" (answer the running one) or "kill": true')
        if self._job is not None:
            self._job.kill()
            self._job = None
        self._job = ShellJob(command, cwd, path_prefix).start()
        tail = self._job.wait(want)
        return self._render(command, tail)

    # -- rendering ------------------------------------------------------

    def _render(self, label, tail):
        job = self._job
        if job is None:
            return '$ %s\n%s' % (label, tail.rstrip() or NO_OUTPUT)
        body = tail.rstrip() or NO_OUTPUT
        if job.alive():
            return ('$ %s\n%s\n[still running after %.0fs — answer it with '
                    '{"input": "<text>"} or stop it with {"kill": true}]'
                    % (job.command, body, self._timeout))
        code = job.exit_code()
        self._job = None
        return '$ %s\n%s\n[exit %s]' % (job.command, body,
                                        '?' if code is None else code)

    def _clamp(self, timeout):
        try:
            value = float(timeout)
        except (TypeError, ValueError):
            value = self._timeout
        return max(0.5, min(value, self._cap))
