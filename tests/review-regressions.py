"""Offline bq-1994 through bq-2473 regressions; all writes stay in fixtures."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Review(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cw-review-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        for name in ('install.sh', 'cache-warmer.sh', 'replay-warmer.sh', 'shell-guard.sh', 'prefix-proxy.js', 'config.example'):
            shutil.copy2(ROOT / name, self.repo / name)
        (self.repo / 'lib').mkdir()
        for name in ('units.sh', 'classify.sh', 'jsonl.py', 'receipt.jq'):
            if (ROOT / 'lib' / name).exists():
                shutil.copy2(ROOT / 'lib' / name, self.repo / 'lib' / name)
        (self.repo / 'tests').mkdir()
        shutil.copy2(ROOT / 'tests/live-replay-gate.sh', self.repo / 'tests/live-replay-gate.sh')
        self.home = self.base / 'home'
        self.home.mkdir()
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.env = dict(HOME=str(self.home), PATH=f'{self.bin}:/usr/bin:/bin',
                        TMPDIR=str(self.base), LANG='C.UTF-8')
        self.env['CALLS'] = str(self.base / 'calls')
        self.env['NONCE_DIR'] = str(self.home / 'captures')
        self.fake('node', 'exit 0')
        self.fake('claude', 'echo 2.1.200')
        self.fake('systemctl', '''echo "$*" >> "$CALLS"
if [[ $* == *daemon-reload* && ${FAIL_RELOAD:-0} == 1 ]]; then echo "mock reload failure" >&2; exit 1; fi
if [[ $* == *'enable prefix-proxy.service'* && ${FAIL_ENABLE:-0} == 1 ]]; then echo "mock enable failure" >&2; exit 1; fi
if [[ $* == *is-active* ]]; then [[ -f "$HOME/active" ]]; exit; fi
if [[ $* == *'show -p LoadState'* ]]; then
  if [[ -e "$HOME/.config/systemd/user/prefix-proxy.service" || -f "$HOME/active" ]]; then echo loaded; else echo not-found; fi
  exit 0
fi
if [[ $* == *is-enabled* ]]; then
  if [[ -e "$HOME/.config/systemd/user/prefix-proxy.service" ]]; then echo disabled; exit 1; else echo not-found; exit 4; fi
fi
# What the installer asks about the unit it just started (bq-1971 review fold): a
# unit is "active" with a MainPID while its process lives. UNIT_STATE / UNIT_PID
# model a start that lost the port to a proxy launched by hand; UNIT_PID set but
# empty models a systemctl that answers nothing.
if [[ $* == *'show -p ActiveState'* ]]; then
  if [[ -n ${UNIT_STATE:-} ]]; then echo "$UNIT_STATE"; elif [[ -f "$HOME/active" ]]; then echo active; else echo inactive; fi
  exit 0
fi
if [[ $* == *'show -p MainPID'* ]]; then
  if [[ -n ${UNIT_PID+set} ]]; then echo "$UNIT_PID"; elif [[ -f "$HOME/active" ]]; then echo 4242; else echo 0; fi
  exit 0
fi
if [[ $* == *'restart prefix-proxy.service'* || $* == *'enable --now prefix-proxy.service'* ]]; then
  mkdir -p "$NONCE_DIR"; touch "$HOME/active"
  # A start that never bound writes no nonce (0002); START_KEEPS_NONCE=1 models it.
  [[ ${START_KEEPS_NONCE:-0} == 1 ]] || echo nonce > "$NONCE_DIR/.health-nonce"
fi
# Starting the proxy sets the one marker, so stopping the proxy clears it (bq-2558).
if [[ $* == *'disable --now prefix-proxy.service'* || $* == *'stop prefix-proxy.service'* ]]; then rm -f "$HOME/active"; fi''')
        self.fake('curl', 'echo probe >> "$CALLS"; [[ ${BAD_HEALTH:-0} == 0 ]] && echo nonce || echo wrong')
        # The line is a real `ss -H -ltnp 'sport = :PORT'` line (captured 2026-09-24); only the
        # port and the pid vary. SERVING_PID names the process holding the port — by default the
        # unit's own, as a healthy start leaves it. SS_NO_OWNER=1 prints the line without an
        # owner, which is what ss shows for a socket another user holds.
        self.fake('ss', '''echo "ss $*" >> "$CALLS"
args="$*"
port=${args##*:}
pid=${SERVING_PID:-${UNIT_PID:-4242}}
line="LISTEN 0      511    127.0.0.1:${port} 0.0.0.0:*"
if [[ ${SS_NO_OWNER:-0} == 1 ]]; then printf '%s\\n' "$line"; else printf '%s users:(("MainThread",pid=%s,fd=21))\\n' "$line" "$pid"; fi''')

    def fake(self, name, body):
        p = self.bin / name
        p.write_text('#!/bin/bash\nset -euo pipefail\n' + body + '\n')
        p.chmod(0o755)

    def run_shell(self, code, **env):
        return subprocess.run(['bash', '-c', code], cwd=self.repo, env=dict(self.env, **env), text=True, capture_output=True)

    def config(self, extra=''):
        (self.repo / 'config').write_text(f'ENABLED=1\nCAPTURE_DIR="{self.home}/captures"\nPRUNE_HOURS=1\n' + extra)

    def install(self, args='', **env):
        return self.run_shell(f'bash install.sh {args}', **env)

    def test_bq_1994_validated_bypass(self):
        """bq-1994: validated bypass"""
        for flags, expected in [('--dangerously-skip-permissions', '1'), ('--permission-mode bypassPermissions', '1'), ('--permission-mode=bypassPermissions', '1'), ('--permission-mode plan', '0'), ('--permission-mode=acceptEdits', '0'), ('--model bypassPermissions', '0'), ('--model x-bypassPermissions', '0'), ('-- --dangerously-skip-permissions', '0')]:
            with self.subTest(flags=flags):
                r = self.run_shell('source cache-warmer.sh; record_authoritative_process 1 /fixture "" claude --resume 11111111-1111-1111-1111-111111111111 ' + flags + '; echo "${RESUME_SID_BYPASS[11111111-1111-1111-1111-111111111111]}"', CACHE_WARMER_SOURCE_ONLY='1')
                self.assertEqual(r.stdout.strip(), expected, r.stderr)

    def test_bq_1995_gate(self):
        """bq-1995: gate"""
        capture = self.repo / 'capture.json'
        capture.write_text('{}')
        capture.with_suffix('.hdrs.json').write_text('{}')
        good = dict(http=200, cache_read=900, cache_creation=0, input_tokens=100, output_tokens=1, cap=1)
        cases = [(good, True), (dict(good, aborted=False), True), (dict(good, cache_read=1, input_tokens=100000), False), (dict(good, output_tokens=None, cap=None, aborted=True), False), ({k: v for k, v in dict(good, output_tokens=None).items() if k != 'input_tokens'}, False)]
        for field in ('cap', 'output_tokens'):
            cases.append(({k: v for k, v in good.items() if k != field}, False))
        for field, value in [('cap', None), ('cap', 0), ('cap', 1.5), ('output_tokens', '1'), ('output_tokens', -1), ('aborted', True), ('cache_read', True), ('input_tokens', None)]:
            cases.append((dict(good, **{field: value}), False))
        for receipt, passes in cases:
            with self.subTest(receipt=receipt):
                (self.repo / 'warm-replay.py').write_text('print(' + repr(json.dumps(receipt)) + ')\n')
                r = self.run_shell('bash tests/live-replay-gate.sh capture.json', CW_LIVE='1')
                self.assertEqual(r.returncode == 0, passes, r.stdout + r.stderr)
        self.assertNotEqual(self.run_shell('bash tests/live-replay-gate.sh capture.json').returncode, 0)

    def test_bq_1996_config_and_precedence(self):
        """bq-1996: config and precedence"""
        self.config()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        units = self.home / '.config/systemd/user'
        self.assertIn('retention 1h', r.stdout)
        self.assertIn('scheduled warming enabled (ENABLED=1)', r.stdout)
        self.assertIn(str(self.home / 'captures'), (units / 'prefix-proxy.service').read_text())
        self.assertIn('CW_PRUNE_HOURS=1', (units / 'cache-warmer.service').read_text())
        override = str(self.home / 'override')
        r = self.install(CW_CAPTURE_DIR=override, CW_PRUNE_HOURS='2', NONCE_DIR=override)
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in ('prefix-proxy.service', 'cache-warmer.service'):
            self.assertIn(override, (units / name).read_text())
            self.assertIn('CW_PRUNE_HOURS=2', (units / name).read_text())

    def test_bq_1996_invalid(self):
        """bq-1996: invalid"""
        for extra in ('PRUNE_HOURS=0\n', 'PRUNE_HOURS=abc\n', 'CAPTURE_DIR=relative\n'):
            self.config(extra)
            self.assertNotEqual(self.install().returncode, 0)

    def test_bq_1997_lifecycle(self):
        """bq-1997: lifecycle"""
        self.config()
        self.assertEqual(self.install().returncode, 0)
        calls = self.base / 'calls'
        self.assertNotIn('restart prefix-proxy', calls.read_text())
        calls.write_text('')
        self.assertEqual(self.install().returncode, 0)
        self.assertNotIn('restart prefix-proxy', calls.read_text())
        for change in ('code', 'settings'):
            with self.subTest(change=change):
                if change == 'code':
                    with (self.repo / 'prefix-proxy.js').open('a') as stream:
                        stream.write('\n// changed fixture code\n')
                else:
                    self.config('PRUNE_HOURS=2\n')
                calls.write_text('')
                self.assertEqual(self.install().returncode, 0)
                events = calls.read_text()
                self.assertIn('restart prefix-proxy.service', events)
                self.assertLess(events.index('restart prefix-proxy.service'), events.index('probe'))
        self.config('PRUNE_HOURS=3\n')
        calls.write_text('')
        r = self.install('--defer-restart')
        self.assertIn('restart required', r.stdout)
        self.assertNotIn('restart prefix-proxy', calls.read_text())
        self.assertNotIn('v3 installed', r.stdout)
        r = self.install(BAD_HEALTH='1')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('restart prefix-proxy.service', calls.read_text())
        self.assertNotIn('v3 installed', r.stdout)
        calls.write_text('')
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('restart prefix-proxy.service', calls.read_text())
        self.assertIn('stop cache-warmer.timer', calls.read_text())

    def test_bq_1998_inherited_and_repeated(self):
        """bq-1998: inherited and repeated"""
        directory = self.home / 'captures'
        directory.mkdir()
        for condition in ('missing', 'empty', 'probe', 'mismatch'):
            with self.subTest(condition=condition):
                nonce = directory / '.health-nonce'
                nonce.write_text('' if condition == 'empty' else 'nonce')
                if condition == 'missing':
                    nonce.unlink()
                self.fake('curl', 'exit 1' if condition == 'probe' else 'echo wrong')
                r = self.run_shell('source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"', CW_CAPTURE_DIR=str(directory), ANTHROPIC_BASE_URL='http://127.0.0.1:8377', CW_GUARD_ENDPOINT='http://127.0.0.1:8377')
                self.assertEqual(r.stdout.strip(), 'unset')
        self.fake('curl', 'echo nonce')
        nonce.write_text('nonce')
        r = self.run_shell('source shell-guard.sh; CW_PROXY_PORT=9999; rm "$CW_CAPTURE_DIR/.health-nonce"; source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"; echo nonce > "$CW_CAPTURE_DIR/.health-nonce"; source shell-guard.sh; echo "$ANTHROPIC_BASE_URL"', CW_CAPTURE_DIR=str(directory))
        self.assertEqual(r.stdout.splitlines(), ['unset', 'http://127.0.0.1:9999'])
        nonce.unlink()
        r = self.run_shell('source shell-guard.sh; echo "$ANTHROPIC_BASE_URL"', CW_CAPTURE_DIR=str(directory), ANTHROPIC_BASE_URL='https://intentional.example')
        self.assertEqual(r.stdout.strip(), 'https://intentional.example')

    def test_bq_2472_a_healthy_proxy_keeps_a_route_it_does_not_own(self):
        """bq-2472: the guard selects the proxy only when nothing else has selected a route"""
        directory = self.home / 'captures'
        directory.mkdir()
        (directory / '.health-nonce').write_text('nonce')
        self.fake('curl', 'echo nonce')          # the proxy answers, and it matches
        report = 'source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"; echo "${CW_GUARD_ENDPOINT-unset}"'
        env = dict(CW_CAPTURE_DIR=str(directory))
        # An unrelated provider survived a FAILED health check already (bq-1998). It has to
        # survive a successful one too: the healthy branch is where the traffic moves.
        r = self.run_shell(report, ANTHROPIC_BASE_URL='https://intentional.example', **env)
        self.assertEqual(r.stdout.splitlines(), ['https://intentional.example', 'unset'], r.stderr)
        self.assertIn('did not set', r.stderr)
        self.assertNotIn('intentional.example', r.stderr)   # never echo a route that may carry credentials
        # A route replaced by hand beside a marker from an earlier guard is the same case.
        r = self.run_shell(report, ANTHROPIC_BASE_URL='https://intentional.example',
                           CW_GUARD_ENDPOINT='http://127.0.0.1:8377', **env)
        self.assertEqual(r.stdout.splitlines(), ['https://intentional.example', 'unset'], r.stderr)
        # An unmarked route that equals the proxy URL is left in place and NOT claimed:
        # the guard cannot withdraw later what it did not export.
        r = self.run_shell(report, ANTHROPIC_BASE_URL='http://127.0.0.1:8377', **env)
        self.assertEqual(r.stdout.splitlines(), ['http://127.0.0.1:8377', 'unset'], r.stderr)
        # Controls: with no route of its own to preserve the guard still routes, still
        # replaces its own route on another port, and treats an empty value as no choice.
        for base in ({}, dict(ANTHROPIC_BASE_URL=''),
                     dict(ANTHROPIC_BASE_URL='http://127.0.0.1:9999',
                          CW_GUARD_ENDPOINT='http://127.0.0.1:9999')):
            with self.subTest(inherited=base):
                r = self.run_shell(report, **dict(env, **base))
                self.assertEqual(r.stdout.splitlines(),
                                 ['http://127.0.0.1:8377', 'http://127.0.0.1:8377'], r.stderr)

    def test_bq_2473_the_guard_follows_the_verified_installed_settings(self):
        """bq-2473: a fresh shell routes to the directory and port the installer verified"""
        record = self.home / '.config/systemd/user/prefix-proxy.settings'
        report = 'source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"'
        # The documented path: configure, install, then source the guard in a NEW shell that
        # carries no CW_* at all. Installation verifying the right proxy while the next entry
        # point resolves different settings is the whole finding.
        custom = self.home / 'custom-captures'
        self.config(f'CAPTURE_DIR="{custom}"\n')
        self.assertEqual(self.install(NONCE_DIR=str(custom)).returncode, 0)
        r = self.run_shell(report)
        self.assertEqual(r.stdout.strip(), 'http://127.0.0.1:8377', r.stderr)
        self.assertEqual(record.read_text(), f'CAPTURE_DIR={custom}\nPROXY_PORT=8377\n')
        self.assertEqual(oct(record.stat().st_mode & 0o777), '0o600')
        # An explicit CW_* in the shell still overrides the record, and still fails closed.
        r = self.run_shell(report, CW_CAPTURE_DIR=str(self.home / 'elsewhere'))
        self.assertEqual(r.stdout.strip(), 'unset', r.stderr)
        # A custom port, proved against a probe that answers on that port only.
        self.fake('curl', 'case "$*" in *127.0.0.1:9310/warmer-health*) echo nonce ;; *) exit 7 ;; esac')
        self.config('PROXY_PORT=9310\n')
        self.assertEqual(self.install().returncode, 0)
        r = self.run_shell(report)
        self.assertEqual(r.stdout.strip(), 'http://127.0.0.1:9310', r.stderr)
        # Settings that exist only in the installer's invocation reach the guard too.
        override = self.home / 'invocation-only'
        self.fake('curl', 'echo nonce')
        self.config()
        self.assertEqual(self.install(CW_CAPTURE_DIR=str(override), NONCE_DIR=str(override)).returncode, 0)
        r = self.run_shell(report)
        self.assertEqual(r.stdout.strip(), 'http://127.0.0.1:8377', r.stderr)
        self.assertIn(f'CAPTURE_DIR={override}', record.read_text())
        # A value the guard cannot trust is never used: each unusable field falls back
        # to its built-in default instead of reaching the endpoint or the nonce path.
        # A relative directory therefore looks in the default store (no nonce, no
        # route); a bad port leaves the default port, never 'http://127.0.0.1:nine'.
        for bad, expected in ((f'CAPTURE_DIR=relative\nPROXY_PORT=8377\n', 'unset'),
                              (f'CAPTURE_DIR={override}\nPROXY_PORT=nine\n', 'http://127.0.0.1:8377'),
                              (f'CAPTURE_DIR={override}\nPROXY_PORT=70000\n', 'http://127.0.0.1:8377'),
                              (f'CAPTURE_DIR={override}\nPROXY_PORT=0\n', 'http://127.0.0.1:8377'),
                              (f'PROXY_PORT=8377\n', 'unset'),
                              (f'junk\nCAPTURE_DIR={override}\nUNKNOWN=x\n', 'http://127.0.0.1:8377')):
            with self.subTest(record=bad):
                record.write_text(bad)
                r = self.run_shell(report)
                self.assertEqual(r.stdout.strip(), expected, r.stderr)

    def test_bq_2473_only_verified_settings_are_published(self):
        """bq-2473: staged, unverified and engineless installs publish no settings"""
        record = self.home / '.config/systemd/user/prefix-proxy.settings'
        report = 'source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"'
        running = self.home / 'running-captures'
        self.config(f'CAPTURE_DIR="{running}"\n')
        self.assertEqual(self.install(NONCE_DIR=str(running)).returncode, 0)
        self.assertEqual(self.run_shell(report).stdout.strip(), 'http://127.0.0.1:8377')
        applied = record.read_text()
        # --defer-restart stages a new port and leaves the old proxy running. The record has
        # to keep describing the proxy that is actually up, not the one that is staged.
        self.config(f'CAPTURE_DIR="{running}"\nPROXY_PORT=9310\n')
        self.assertIn('restart required', self.install('--defer-restart').stdout)
        self.assertEqual(record.read_text(), applied)
        self.assertEqual(self.run_shell(report).stdout.strip(), 'http://127.0.0.1:8377')
        # A restart whose nonce check fails publishes nothing and withdraws what it had.
        staged = self.home / 'staged-captures'
        self.config(f'CAPTURE_DIR="{staged}"\n')
        self.assertNotEqual(self.install(BAD_HEALTH='1', NONCE_DIR=str(staged)).returncode, 0)
        self.assertFalse(record.exists())
        self.assertEqual(self.run_shell(report).stdout.strip(), 'unset')
        # v2 has no capture proxy, and an uninstall leaves none either.
        self.fake('tmux', 'exit 0')
        self.config()
        self.assertEqual(self.install().returncode, 0)
        self.assertTrue(record.exists())
        self.assertEqual(self.install('--engine v2 --force-v2').returncode, 0)
        self.assertFalse(record.exists())
        self.assertEqual(self.install().returncode, 0)
        self.assertTrue(record.exists())
        self.assertEqual(self.install('--uninstall').returncode, 0)
        self.assertFalse(record.exists())

    def test_bq_2472_a_notice_describes_the_case_it_is_printed_for(self):
        """bq-2472 review fold: a matching route beside a marker for another port is still unclaimed"""
        directory = self.home / 'captures'
        directory.mkdir()
        (directory / '.health-nonce').write_text('nonce')
        report = 'source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"; echo "${CW_GUARD_ENDPOINT-unset}"'
        # A route replaced by hand beside a marker left on another port: what survives the
        # withdrawal IS the proxy URL, so the shell is captured and must not be told otherwise.
        env = dict(CW_CAPTURE_DIR=str(directory), ANTHROPIC_BASE_URL='http://127.0.0.1:8377',
                   CW_GUARD_ENDPOINT='http://127.0.0.1:9999')
        self.fake('curl', 'echo nonce')
        r = self.run_shell(report, **env)
        self.assertEqual(r.stdout.splitlines(), ['http://127.0.0.1:8377', 'unset'], r.stderr)
        self.assertNotIn('will not be captured', r.stderr)
        # Down, the same state is the documented unmarked-matching-route case and says so.
        self.fake('curl', 'exit 1')
        r = self.run_shell(report, **env)
        self.assertEqual(r.stdout.splitlines(), ['http://127.0.0.1:8377', 'unset'], r.stderr)
        self.assertIn('was not set by this guard', r.stderr)
        # Neither notice interpolates a URL, so neither can print one that carries a
        # credential — including through a malformed port override that lands in the endpoint.
        self.assertNotIn('http://127.0.0.1', r.stderr)
        r = self.run_shell(report, CW_CAPTURE_DIR=str(directory),
                           CW_PROXY_PORT='fixture-password@example.test',
                           ANTHROPIC_BASE_URL='http://127.0.0.1:fixture-password@example.test')
        self.assertNotIn('fixture-password', r.stderr)

    def test_bq_2473_an_unusable_record_falls_back_to_the_default_store(self):
        """bq-2473 review fold: a record the guard cannot trust never reaches the nonce path"""
        default = self.home / '.cache/prefix-proxy'
        default.mkdir(parents=True)
        (default / '.health-nonce').write_text('nonce')
        units = self.home / '.config/systemd/user'
        units.mkdir(parents=True)
        record = units / 'prefix-proxy.settings'
        report = 'source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"'
        self.fake('curl', 'echo nonce')
        elsewhere = self.home / 'elsewhere'
        # install.sh refuses a CR in CAPTURE_DIR, so a CRLF record is not one it wrote; the
        # carriage return must not travel into the nonce path instead of falling back here.
        record.write_bytes(f'CAPTURE_DIR={elsewhere}\r\nPROXY_PORT=8377\r\n'.encode())
        r = self.run_shell(report)
        self.assertEqual(r.stdout.strip(), 'http://127.0.0.1:8377', r.stderr)
        # A port too long to be one, and a zero-prefixed one, fall back without the shell
        # arithmetic complaining on the user's terminal.
        for port in ('9' * 40, '08377'):
            with self.subTest(port=port):
                record.write_text(f'CAPTURE_DIR={default}\nPROXY_PORT={port}\n')
                r = self.run_shell(report)
                self.assertEqual(r.stdout.strip(), 'http://127.0.0.1:8377', r.stderr)
                self.assertEqual(r.stderr, '')
        # This guard is sourced from ~/.bashrc: anything at that path that is not a regular
        # file must not be opened, or a FIFO with no writer hangs every new shell.
        record.unlink()
        os.mkfifo(record)
        try:
            r = subprocess.run(['bash', '-c', report], cwd=self.repo, env=self.env,
                               text=True, capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            self.fail('the guard blocked on a settings record that is not a regular file')
        self.assertEqual(r.stdout.strip(), 'http://127.0.0.1:8377', r.stderr)

    def test_bq_2473_the_record_is_published_as_a_fresh_private_regular_file(self):
        """bq-2473 review fold: publication does not reuse or follow what it finds at its paths"""
        units = self.home / '.config/systemd/user'
        record = units / 'prefix-proxy.settings'
        self.config()
        self.assertEqual(self.install().returncode, 0)
        self.assertTrue(record.is_file() and not record.is_symlink())
        self.assertEqual(oct(record.stat().st_mode & 0o777), '0o600')
        self.assertEqual(sorted(p.name for p in units.glob('.prefix-proxy.settings*')), [])
        # A symlink at the published path is replaced by the record; its target is untouched.
        victim = self.home / 'victim'
        victim.write_text('victim')
        record.unlink()
        record.symlink_to(victim)
        self.config('PRUNE_HOURS=2\n')
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(victim.read_text(), 'victim')
        self.assertFalse(record.is_symlink())
        self.assertEqual(oct(record.stat().st_mode & 0o777), '0o600')
        self.assertEqual(sorted(p.name for p in units.glob('.prefix-proxy.settings*')), [])
        # A directory there is an error, not a place to quietly move the new file into —
        # including one that appears after the check, which only the rename can refuse.
        record.unlink()
        record.mkdir()
        self.config('PRUNE_HOURS=3\n')
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(list(record.iterdir()), [])
        record.rmdir()
        real_mv = shutil.which('mv')
        self.fake('mv', f'mkdir -p "${{*: -1}}"; exec {real_mv} "$@"')
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(list(record.iterdir()), [])
        self.fake('mv', f'exec {real_mv} "$@"')

    def test_bq_2473_publication_cleans_up_only_what_it_created(self):
        """bq-2473 review fold: the exit trap never removes a pathname it was handed"""
        # v2 needs its own dependency present, or it would exit before the trap exists
        # and the case would pass without ever reaching the code under test.
        self.fake('tmux', 'exit 0')
        decoy = self.home / 'decoy'
        self.config()
        self.assertEqual(self.install().returncode, 0)
        for args, env in (('', dict(FAIL_RELOAD='1')), ('--defer-restart', {}),
                          ('--engine v2 --force-v2', {})):
            with self.subTest(install=args or 'v3'):
                decoy.write_text('decoy')
                self.config('PRUNE_HOURS=4\n')
                self.install(args, settings_tmp=str(decoy), **env)
                self.assertTrue(decoy.exists(), 'an inherited settings_tmp was deleted')

    def fake_unit_manager(self):
        # One state file per unit. The shared double in setUp keeps a single active marker for
        # every unit, so it cannot tell a stopped timer from a running proxy — and the proxy's
        # own lifecycle is what this finding is about.
        self.fake('systemctl', '''echo "$*" >> "$CALLS"
state=$HOME/unit-state
mkdir -p "$state"
args=("$@")
[[ ${args[0]:-} != --user ]] || args=("${args[@]:1}")
cmd=${args[0]:-} now=0 unit=
for a in "${args[@]:1}"; do
  case $a in --now) now=1 ;; --quiet) ;; *) unit=$a ;; esac
done
start() {
  touch "$state/$unit.active"
  if [[ $unit == prefix-proxy.service ]]; then mkdir -p "$NONCE_DIR"; echo nonce >"$NONCE_DIR/.health-nonce"; fi
}
case $cmd in
  is-active) [[ -f $state/$unit.active ]] ;;
  show)
    if [[ $* == *LoadState* ]]; then
      if [[ -e $HOME/.config/systemd/user/prefix-proxy.service || -f $state/$unit.active || -f $state/$unit.enabled ]]; then echo loaded; else echo not-found; fi
    elif [[ $* == *ActiveState* ]]; then
      if [[ -f $state/$unit.active ]]; then echo active; else echo inactive; fi
    elif [[ -f $state/$unit.active ]]; then echo 4242; else echo 0; fi ;;
  is-enabled)
    if [[ -f $state/$unit.enabled ]]; then echo enabled
    elif [[ -e $HOME/.config/systemd/user/prefix-proxy.service || -f $state/$unit.active ]]; then echo disabled; exit 1
    else echo not-found; exit 4; fi ;;
  enable) touch "$state/$unit.enabled"; if ((now)); then start; fi ;;
  disable)
    if [[ $unit == prefix-proxy.service && ${FAIL_STOP:-0} == 1 ]]; then echo "mock stop failure" >&2; exit 1; fi
    if [[ ${STUCK_ENABLED:-0} != 1 ]]; then rm -f "$state/$unit.enabled"; fi
    if ((now)) && [[ ${STUCK_STOP:-0} != 1 ]]; then rm -f "$state/$unit.active"; fi ;;
  start | restart) start ;;
  stop) rm -f "$state/$unit.active" ;;
esac''')
        # The proxy answers its nonce only while it is running, as the real one does.
        self.fake('curl', '[[ -f $HOME/unit-state/prefix-proxy.service.active ]] || exit 7\necho nonce')
        self.fake('tmux', 'exit 0')

    def test_bq_2558_a_v2_switch_withdraws_the_capture_proxy(self):
        """bq-2558: switching v3 to v2 stops the capture proxy a fresh shell would otherwise route to"""
        self.fake_unit_manager()
        state = self.home / 'unit-state'
        units = self.home / '.config/systemd/user'
        proxy = lambda s: (state / f'prefix-proxy.service.{s}').exists()
        report = 'source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"'
        v2 = '--engine v2 --force-v2'
        self.config()
        # A v2 install with no v3 history has no proxy to withdraw, and must not try to.
        r = self.install(v2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('disable --now prefix-proxy.service', (self.base / 'calls').read_text())
        # Control: v3 leaves a running, enabled proxy that a fresh shell routes to.
        self.assertEqual(self.install().returncode, 0)
        self.assertTrue(proxy('active') and proxy('enabled'))
        self.assertEqual(self.run_shell(report).stdout.strip(), 'http://127.0.0.1:8377')
        # The switch withdraws the service, not only the record describing it...
        switch = self.install(v2)
        self.assertEqual(switch.returncode, 0, switch.stderr)
        self.assertFalse(proxy('active'), 'the v3 capture proxy is still running after the switch to v2')
        self.assertFalse(proxy('enabled'), 'the v3 capture proxy would start again at the next login')
        for name in ('prefix-proxy.service', 'prefix-proxy.applied', 'prefix-proxy.settings'):
            self.assertFalse((units / name).exists(), f'{name} survived the switch to v2')
        # ...so a fresh shell with no inherited route and no CW_* has nothing to route to,
        r = self.run_shell(report)
        self.assertEqual(r.stdout.strip(), 'unset', r.stderr)
        # and the shells routed before the switch, which nothing here can reach, are warned
        # about, without promising that re-sourcing the guard repairs a route it never owned.
        self.assertIn('already routed through it', switch.stderr)
        self.assertIn('must be unset or replaced', switch.stderr)
        # A shutdown that fails, or that reports success and leaves the proxy running or still
        # enabled, is an error rather than a completed transition.
        for failure in ('FAIL_STOP', 'STUCK_STOP', 'STUCK_ENABLED'):
            with self.subTest(failure=failure):
                self.assertEqual(self.install().returncode, 0)
                self.assertTrue(proxy('active'))
                r = self.install(v2, **{failure: '1'})
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertNotIn('v2 (fork engine) installed', r.stdout)
                self.assertIn('could not stop and disable prefix-proxy.service', r.stderr)
        # A proxy enabled from another user unit directory is not running and has no unit here,
        # yet it starts at the next login and the guard would route to it again.
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.install(v2).returncode, 0)
        (state / 'prefix-proxy.service.enabled').touch()
        self.assertFalse((units / 'prefix-proxy.service').exists() or proxy('active'))
        r = self.install(v2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(proxy('enabled'), 'a proxy enabled from another unit directory survived the switch to v2')

    def test_bq_2634_v2_cannot_defer_restart(self):
        """bq-2634: reject v2 deferral before touching a running v3 installation"""
        self.fake_unit_manager()
        units = self.home / '.config/systemd/user'
        state = self.home / 'unit-state'
        calls = self.base / 'calls'
        config = self.repo / 'config'
        paths = [config, self.home / 'config-was-sourced']
        paths += [units / name for name in (
            'cache-warmer.service', 'cache-warmer.timer', 'prefix-proxy.service',
            'prefix-proxy.applied', 'prefix-proxy.settings')]
        paths += [state / f'{unit}.{flag}'
                  for unit in ('cache-warmer.timer', 'prefix-proxy.service')
                  for flag in ('active', 'enabled')]

        def snapshot():
            return {str(p): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                    if p.exists() else None for p in paths}

        for version, force in (('2.1.197', ''), ('2.1.200', ' --force-v2')):
            for args in ('--engine v2 --defer-restart', '--defer-restart --engine=v2'):
                for configured in (True, False):
                    with self.subTest(version=version, args=args, configured=configured):
                        (self.home / 'config-was-sourced').unlink(missing_ok=True)
                        self.config()
                        baseline = self.install()
                        self.assertEqual(baseline.returncode, 0, baseline.stderr)
                        self.assertTrue(all((state / f'{unit}.{flag}').exists()
                                            for unit in ('cache-warmer.timer', 'prefix-proxy.service')
                                            for flag in ('active', 'enabled')))
                        if configured:
                            # Config is executable shell: even sourcing it would be too late.
                            self.config('touch "$HOME/config-was-sourced"\n')
                        else:
                            config.unlink()
                        self.fake('claude', f'echo version-query >> "$CALLS"; echo {version}')
                        calls.write_text('')
                        before = snapshot()
                        result = self.install(args + force)
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertIn('--defer-restart', result.stderr)
                        self.assertIn('--engine v2', result.stderr)
                        self.assertIn('requires stopping the proxy', result.stderr)
                        self.assertNotIn('installed', result.stdout)
                        self.assertEqual(snapshot(), before, 'rejection changed installation state')
                        self.assertEqual(calls.read_text(), '', 'rejection ran a tool or queried systemd')
                        self.assertEqual(sorted(units.glob('.prefix-proxy.settings*')), [])

    def test_bq_2634_v2_deferral_does_not_create_installation_state(self):
        """bq-2634: the invalid combination also leaves a fresh installation untouched"""
        self.fake('tmux', 'exit 0')
        self.fake('claude', 'echo version-query >> "$CALLS"; echo 2.1.200')
        result = self.install('--engine=v2 --force-v2 --defer-restart')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('requires stopping the proxy', result.stderr)
        self.assertFalse((self.repo / 'config').exists())
        self.assertFalse((self.home / '.config').exists())
        self.assertFalse((self.base / 'calls').exists(), 'rejection ran a tool or queried systemd')

    def test_bq_2559_an_unowned_route_gets_no_capture_assurance(self):
        """bq-2559: a route the guard did not set is kept without a claim about whether it is captured"""
        directory = self.home / 'captures'
        directory.mkdir()
        (directory / '.health-nonce').write_text('nonce')
        self.fake('curl', 'echo nonce')          # the proxy answers, and it matches
        report = 'source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"; echo "${CW_GUARD_ENDPOINT-unset}"'
        # A trailing slash is the same proxy: requests through it reach /v1/messages and are
        # captured. Exact string comparison decides ownership; it cannot decide where another
        # spelling of a route sends traffic, so no spelling earns a promise of no capture.
        for route in ('http://127.0.0.1:8377/', 'http://localhost:8377', 'https://intentional.example'):
            with self.subTest(route=route):
                r = self.run_shell(report, CW_CAPTURE_DIR=str(directory), ANTHROPIC_BASE_URL=route)
                self.assertEqual(r.stdout.splitlines(), [route, 'unset'], r.stderr)   # kept, never claimed
                self.assertNotIn('not be captured', r.stderr)
                self.assertIn('did not set', r.stderr)
                self.assertIn('has not established', r.stderr)
                self.assertNotIn(route.split('//', 1)[1].rstrip('/'), r.stderr)

    def withdrawal_fixture(self, load='loaded', active='activating', enabled='disabled'):
        """Model an external unit, including a restart job that disable --now cancels."""
        state = self.base / f'withdrawal-{len(list(self.base.glob("withdrawal-*")))}'
        state.mkdir()
        for name, value in (('load', load), ('active', active), ('enabled', enabled), ('timer', 'active')):
            (state / name).write_text(value)
        if active == 'activating':
            (state / 'restart-pending').touch()
        external = self.home / '.local/share/systemd/user/prefix-proxy.service'
        external.parent.mkdir(parents=True, exist_ok=True)
        if load != 'not-found':
            r = self.run_shell('source lib/units.sh; render_proxy_unit /usr/bin/node /fixture/prefix-proxy.js 8377 /fixture/captures 6')
            self.assertEqual(r.returncode, 0, r.stderr)
            external.write_text(r.stdout)
        elif external.exists():
            external.unlink()
        (self.base / 'calls').write_text('')
        self.env['WITHDRAWAL_STATE'] = str(state)
        mock = self.base / 'withdrawal-systemctl.py'
        mock.write_text('''import os
from pathlib import Path
import sys

state = Path(os.environ['WITHDRAWAL_STATE'])
args = sys.argv[1:]
with Path(os.environ['CALLS']).open('a') as log:
    log.write(' '.join(args) + '\\n')
if args and args[0] == '--user':
    args = args[1:]
cmd = args[0]
unit = next((a for a in args[1:] if a.endswith(('.service', '.timer'))), '')
phase = 'after' if (state / 'withdrawn').exists() else 'before'

def read(name):
    return (state / name).read_text()

def write(name, value):
    (state / name).write_text(value)

def query(name):
    if os.environ.get('QUERY_PHASE', 'before') == phase:
        if os.environ.get('QUERY_FAIL') == name and not (state / 'query-failed').exists():
            (state / 'query-failed').touch()
            print('mock state query failure', file=sys.stderr)
            if os.environ.get('QUERY_OUTPUT'):
                print(os.environ['QUERY_OUTPUT'])
            sys.exit(42)
        if os.environ.get('QUERY_UNKNOWN') == name:
            return os.environ.get('QUERY_OUTPUT', 'future-state')
    return read(name)

if cmd == 'show':
    prop = args[args.index('-p') + 1]
    if prop not in ('LoadState', 'ActiveState'):
        sys.exit(2)
    print(query({'LoadState': 'load', 'ActiveState': 'active'}[prop]))
elif cmd == 'is-active':
    value = read('timer') if unit == 'cache-warmer.timer' else read('active')
    if '--quiet' not in args:
        print(value)
    sys.exit(0 if value in ('active', 'reloading') else 3)
elif cmd == 'is-enabled':
    value = query('enabled')
    print(value)
    status = 4 if value == 'not-found' else 1 if value in ('disabled', 'masked', 'masked-runtime', 'linked', 'linked-runtime', 'transient') else 0
    if os.environ.get('QUERY_PHASE', 'before') == phase and 'QUERY_STATUS' in os.environ:
        status = int(os.environ['QUERY_STATUS'])
    sys.exit(status)
elif cmd == 'disable' and unit == 'prefix-proxy.service':
    if os.environ.get('FAIL_STOP') == '1':
        print('mock stop failure', file=sys.stderr)
        sys.exit(1)
    (state / 'withdrawn').touch()
    for name, default in (('load', read('load')), ('active', 'inactive'), ('enabled', 'disabled')):
        write(name, os.environ.get('AFTER_' + name.upper(), default))
    if read('active') in ('inactive', 'failed'):
        (state / 'restart-pending').unlink(missing_ok=True)
elif cmd == 'stop' and unit == 'cache-warmer.timer':
    write('timer', 'inactive')
elif cmd == 'enable' and unit == 'cache-warmer.timer':
    write('timer', 'active')
elif cmd != 'daemon-reload':
    print('unexpected mock command', file=sys.stderr)
    sys.exit(2)
''')
        self.fake('systemctl', f'exec python3 "{mock}" "$@"')
        self.fake('tmux', 'exit 0')
        self.config()
        return state, external

    def assert_withdrawal_failed(self, result, state):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn('v2 (fork engine) installed', result.stdout)
        self.assertEqual((state / 'timer').read_text(), 'inactive')
        self.assertIn('cache-warmer.timer and it is still stopped', result.stderr)
        self.assertNotIn('enable --now cache-warmer.timer', (self.base / 'calls').read_text())

    def test_bq_2633_external_states_are_stopped_even_when_not_active(self):
        for active in ('activating', 'deactivating', 'maintenance', 'refreshing', 'inactive', 'failed', 'active', 'reloading'):
            with self.subTest(active=active):
                state, external = self.withdrawal_fixture(active=active)
                result = self.install('--engine v2 --force-v2')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((state / 'withdrawn').exists(), 'an existing external unit was never stopped')
                self.assertFalse((state / 'restart-pending').exists(), 'automatic restart is still scheduled')
                self.assertEqual((state / 'active').read_text(), 'inactive')
                self.assertEqual((state / 'enabled').read_text(), 'disabled')
                self.assertTrue(external.exists(), 'only the installer-local unit file may be removed')
                calls = (self.base / 'calls').read_text()
                self.assertLess(calls.index('disable --now prefix-proxy.service'), calls.index('enable --now cache-warmer.timer'))

    def test_bq_2633_a_pending_restart_cannot_restore_guard_routing(self):
        state, _ = self.withdrawal_fixture()
        directory = self.home / '.cache/prefix-proxy'
        directory.mkdir(parents=True)
        (directory / '.health-nonce').write_text('nonce')
        self.fake('curl', '[[ $(<"$WITHDRAWAL_STATE/active") == active ]] || exit 7\necho nonce')
        result = self.install('--engine v2 --force-v2')
        self.assertEqual(result.returncode, 0, result.stderr)
        # Advance the modeled restart interval; no real service or HTTP call is used.
        if (state / 'restart-pending').exists():
            (state / 'active').write_text('active')
        guard = self.run_shell('source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"')
        self.assertEqual(guard.stdout.strip(), 'unset', 'the external proxy restarted and the actual guard routed to it')

    def test_bq_2633_absence_is_established_explicitly(self):
        state, _ = self.withdrawal_fixture(load='not-found', active='inactive', enabled='not-found')
        result = self.install('--engine v2 --force-v2')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = (self.base / 'calls').read_text()
        self.assertIn('show -p LoadState --value prefix-proxy.service', calls)
        self.assertIn('show -p ActiveState --value prefix-proxy.service', calls)
        self.assertFalse((state / 'withdrawn').exists(), 'an absent unit must not be disabled')

    def test_bq_2633_a_local_unit_is_not_mistaken_for_absence(self):
        state, _ = self.withdrawal_fixture(load='not-found', active='inactive', enabled='not-found')
        # Preserve the old installer-local-file safeguard even if the manager's
        # absence observation is stale pending daemon-reload.
        units = self.home / '.config/systemd/user'
        units.mkdir(parents=True)
        rendered = self.run_shell('source lib/units.sh; render_proxy_unit /usr/bin/node /fixture/proxy.js 8377 /fixture/captures 6')
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        local = units / 'prefix-proxy.service'
        local.write_text(rendered.stdout)
        result = self.install('--engine v2 --force-v2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((state / 'withdrawn').exists(), 'an installer-local unit was mistaken for absence')
        self.assertFalse(local.exists())

    def test_bq_2633_enablement_output_must_agree_with_its_exit_status(self):
        for phase in ('before', 'after'):
            for output, status in (('disabled', '0'), ('enabled', '1'), ('not-found', '1'), ('masked', '4')):
                with self.subTest(phase=phase, output=output, status=status):
                    state, _ = self.withdrawal_fixture()
                    result = self.install('--engine v2 --force-v2', QUERY_UNKNOWN='enabled', QUERY_PHASE=phase,
                                          QUERY_OUTPUT=output, QUERY_STATUS=status)
                    self.assert_withdrawal_failed(result, state)

    def test_bq_2633_state_query_errors_fail_closed_before_and_after_stop(self):
        for phase in ('before', 'after'):
            for query, plausible in (('load', 'loaded'), ('active', 'inactive'), ('enabled', 'disabled')):
                for output in ('', plausible):
                    with self.subTest(phase=phase, query=query, output=output):
                        state, _ = self.withdrawal_fixture()
                        result = self.install('--engine v2 --force-v2', QUERY_FAIL=query, QUERY_PHASE=phase, QUERY_OUTPUT=output)
                        self.assert_withdrawal_failed(result, state)
                        self.assertTrue((state / 'query-failed').exists(), 'the required state was never queried')
                        self.assertIn('mock state query failure', result.stderr)

    def test_bq_2633_unknown_or_empty_states_fail_closed(self):
        for phase in ('before', 'after'):
            for query in ('load', 'active', 'enabled'):
                for output in ('', 'future-state'):
                    with self.subTest(phase=phase, query=query, output=output):
                        state, _ = self.withdrawal_fixture()
                        result = self.install('--engine v2 --force-v2', QUERY_UNKNOWN=query, QUERY_PHASE=phase, QUERY_OUTPUT=output)
                        self.assert_withdrawal_failed(result, state)

    def test_bq_2633_shutdown_must_leave_a_quiescent_disabled_unit(self):
        for key, value in (('FAIL_STOP', '1'), ('AFTER_ACTIVE', 'active'), ('AFTER_ACTIVE', 'activating'),
                           ('AFTER_ACTIVE', 'reloading'), ('AFTER_ACTIVE', 'deactivating'),
                           ('AFTER_ACTIVE', 'maintenance'), ('AFTER_ACTIVE', 'refreshing'),
                           ('AFTER_ENABLED', 'enabled'), ('AFTER_ENABLED', 'enabled-runtime'),
                           ('AFTER_ENABLED', 'alias'), ('AFTER_ENABLED', 'linked'),
                           ('AFTER_ENABLED', 'static'), ('AFTER_ENABLED', 'generated')):
            with self.subTest(key=key, value=value):
                state, _ = self.withdrawal_fixture(active='active', enabled='enabled')
                result = self.install('--engine v2 --force-v2', **{key: value})
                self.assert_withdrawal_failed(result, state)

    def test_bq_2633_known_enablement_states_and_safe_shutdown_states(self):
        for before in ('disabled', 'enabled', 'enabled-runtime', 'linked', 'linked-runtime', 'alias',
                       'masked', 'masked-runtime', 'static', 'indirect', 'generated', 'transient'):
            with self.subTest(before=before):
                state, _ = self.withdrawal_fixture(enabled=before)
                result = self.install('--engine v2 --force-v2')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((state / 'withdrawn').exists())
        for load, active, enabled in (('masked', 'inactive', 'masked'), ('loaded', 'failed', 'disabled'),
                                     ('loaded', 'inactive', 'masked-runtime'), ('not-found', 'inactive', 'not-found')):
            with self.subTest(after=(load, active, enabled)):
                state, _ = self.withdrawal_fixture()
                result = self.install('--engine v2 --force-v2', AFTER_LOAD=load, AFTER_ACTIVE=active, AFTER_ENABLED=enabled)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((state / 'withdrawn').exists())

    def test_bq_1996_config_cannot_overwrite_installer_state(self):
        """bq-1996: config assignments beyond the shared settings stay in the config's own scope"""
        self.config(f'ENGINE=v2\nUNIT_DIR="{self.home}/alternate-units"\nDEFER_RESTART=1\nREPO_DIR=/nonexistent\n')
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('cache-warmer v3 installed', r.stdout)
        self.assertNotIn('restart required', r.stdout)
        self.assertTrue((self.home / '.config/systemd/user/prefix-proxy.service').exists())
        self.assertFalse((self.home / 'alternate-units').exists())

    def test_bq_1997_failed_update_cannot_be_certified_by_rollback(self):
        """bq-1997: a failed or deferred update withdraws the applied fingerprint"""
        calls = self.base / 'calls'
        self.config()
        self.assertEqual(self.install().returncode, 0)
        self.config('PRUNE_HOURS=2\n')
        self.assertNotEqual(self.install(BAD_HEALTH='1').returncode, 0)
        self.config()                      # roll the setting back to the verified value
        calls.write_text('')
        self.assertEqual(self.install().returncode, 0)
        self.assertIn('restart prefix-proxy.service', calls.read_text())
        self.config('PRUNE_HOURS=3\n')
        self.assertIn('restart required', self.install('--defer-restart').stdout)
        self.config()
        calls.write_text('')
        self.assertEqual(self.install().returncode, 0)
        self.assertIn('restart prefix-proxy.service', calls.read_text())

    def test_bq_1997_active_proxy_is_enabled_for_future_logins(self):
        """bq-1997: an already-active proxy is enabled, not only restarted"""
        calls = self.base / 'calls'
        self.config()
        self.assertEqual(self.install().returncode, 0)
        calls.write_text('')
        self.assertEqual(self.install().returncode, 0)
        self.assertIn('--user enable prefix-proxy.service', calls.read_text().splitlines())

    def test_bq_1997_intermediate_failure_reports_the_stopped_timer(self):
        """bq-1997: an error after the timer is paused says it is still stopped"""
        self.config()
        self.assertEqual(self.install().returncode, 0)
        r = self.install(FAIL_RELOAD='1')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('stop cache-warmer.timer', (self.base / 'calls').read_text())
        self.assertIn('cache-warmer.timer and it is still stopped', r.stderr)

    def test_bq_1998_unmarked_matching_route_is_left_with_a_notice(self):
        """bq-1998: a matching URL without the marker is not assumed to be the guard's"""
        directory = self.home / 'captures'
        directory.mkdir()
        r = self.run_shell('source shell-guard.sh; echo "${ANTHROPIC_BASE_URL-unset}"', CW_CAPTURE_DIR=str(directory), ANTHROPIC_BASE_URL='http://127.0.0.1:8377')
        self.assertEqual(r.stdout.strip(), 'http://127.0.0.1:8377')
        self.assertIn('was not set by this guard', r.stderr)

    def test_bq_1995_integer_settings_are_decimal(self):
        """bq-1995: a zero-prefixed threshold means the same to the range check and the classifier"""
        for value, refused in (('0120', True), ('080', False)):
            with self.subTest(value=value):
                config = self.base / f'warmer-config-{value}'
                config.write_text(f'ENABLED=0\nMIN_CACHE_READ_PCT={value}\n')
                r = self.run_shell('bash replay-warmer.sh --dry-run', CW_CONFIG=str(config))
                self.assertEqual('MIN_CACHE_READ_PCT must be between 80 and 100' in r.stderr, refused, r.stderr)

    def test_bq_1997_interrupted_update_leaves_no_fingerprint_to_trust(self):
        """bq-1997: a failure after the new unit is written cannot let a rollback skip the restart"""
        calls = self.base / 'calls'
        self.config()
        self.assertEqual(self.install().returncode, 0)
        self.config('PRUNE_HOURS=2\n')
        # The new unit is written and reloaded, then enabling fails. systemd could now
        # restart the proxy from that unit on its own (Restart=always).
        self.assertNotEqual(self.install(FAIL_ENABLE='1').returncode, 0)
        self.config()
        calls.write_text('')
        self.assertEqual(self.install().returncode, 0)
        self.assertIn('restart prefix-proxy.service', calls.read_text())

    def test_bq_1996_overrides_replace_unusable_config_values(self):
        """bq-1996: an explicit override replaces an empty or multi-line config value before validation"""
        units = self.home / '.config/systemd/user'
        self.config('PROXY_PORT=""\n')
        r = self.install(CW_PROXY_PORT='8377')
        self.assertEqual(r.returncode, 0, r.stderr)
        override = str(self.home / 'override')
        self.config('CAPTURE_DIR="/tmp/first\nsecond"\n')
        r = self.install(CW_CAPTURE_DIR=override, NONCE_DIR=override)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(override, (units / 'prefix-proxy.service').read_text())
        self.config('PROXY_PORT=""\n')
        self.assertEqual(self.install().returncode, 2)

    def test_bq_1971_a_service_that_never_bound_cannot_pass_verification(self):
        """bq-1971 review fold: verification binds the answering proxy to the unit's own process"""
        units = self.home / '.config/systemd/user'
        calls = self.base / 'calls'
        nonce = self.home / 'captures' / '.health-nonce'
        curl_default = 'echo probe >> "$CALLS"; echo nonce'
        self.config()
        # Control: a healthy start is verified against the pid that holds the port.
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('ss -H -ltnp sport = :8377', calls.read_text())
        self.assertTrue((units / 'prefix-proxy.applied').exists())

        # A proxy launched by hand holds the port and the store. The unit's start fails
        # with EADDRINUSE and writes no nonce (0002); the hand-launched proxy keeps
        # answering the nonce that IS on disk. Before this fold the installer took that
        # answer for its own service's and published the new code's fingerprint.
        def stale_proxy_holds_the_port(**unit):
            nonce.write_text('fixture-nonce-9f3a')            # the hand-launched proxy's
            self.fake('curl', 'echo probe >> "$CALLS"; echo fixture-nonce-9f3a')
            calls.write_text('')
            r = self.install(START_KEEPS_NONCE='1', SERVING_PID='555', **unit)
            self.fake('curl', curl_default)
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertNotIn('v3 installed', r.stdout)
            self.assertFalse((units / 'prefix-proxy.applied').exists(), 'a start that never bound was certified')
            self.assertFalse((units / 'prefix-proxy.settings').exists(), 'unverified settings were published')
            self.assertIn('outside systemd', r.stderr)
            self.assertIn('pid 555', r.stderr)
            self.assertNotIn('9f3a', r.stderr)                # the nonce is a credential: never printed
            return r

        cases = (('crash-looping unit', dict(UNIT_STATE='activating', UNIT_PID='0'), True),
                 ('unit caught in its brief active window', dict(UNIT_STATE='active', UNIT_PID='777'), True),
                 ('no restart because the fingerprint matches', dict(UNIT_STATE='active', UNIT_PID='777'), False))
        for name, unit, changed in cases:
            with self.subTest(case=name):
                self.assertEqual(self.install().returncode, 0)    # a verified baseline each time
                if changed:
                    with (self.repo / 'prefix-proxy.js').open('a') as stream:
                        stream.write(f'\n// fixture change: {name}\n')
                stale_proxy_holds_the_port(**unit)
                self.assertEqual('restart prefix-proxy.service' in calls.read_text(), changed)
        # A first install onto a host where such a proxy is already running.
        with self.subTest(case='fresh install, port already held'):
            self.assertEqual(self.install().returncode, 0)
            (self.home / 'active').unlink()
            (units / 'prefix-proxy.applied').unlink()
            stale_proxy_holds_the_port(UNIT_STATE='activating', UNIT_PID='0')
            self.assertIn('enable --now prefix-proxy.service', calls.read_text())
        # A listener ss cannot attribute to this user is not one this installer verified.
        with self.subTest(case='the port answers but no process of this user holds it'):
            self.assertEqual(self.install().returncode, 0)
            self.config('PRUNE_HOURS=2\n')
            r = self.install(SS_NO_OWNER='1')
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertIn('none this user owns', r.stderr)
            self.assertNotIn('outside systemd', r.stderr)     # nothing to name, so no claim
            self.assertFalse((units / 'prefix-proxy.applied').exists())
        # The unit's own process still answers while the unit is on its way down (a stop
        # racing this install): the pid matches, the state does not, and a fingerprint
        # recorded now would describe a proxy that is gone a moment later.
        with self.subTest(case='unit stopping while its process still answers'):
            self.assertEqual(self.install().returncode, 0)
            r = self.install(UNIT_STATE='deactivating')
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertIn('is deactivating', r.stderr)
            self.assertNotIn('outside systemd', r.stderr)     # the pid IS the unit's
            self.assertFalse((units / 'prefix-proxy.applied').exists())
        # systemctl that answers nothing (no bus, as in a sandbox) beside a listener ss
        # cannot attribute: an empty MainPID must not match the empty here-string.
        with self.subTest(case='systemctl answers nothing and ss shows no owner'):
            self.assertEqual(self.install().returncode, 0)
            r = self.install(UNIT_PID='', SS_NO_OWNER='1')
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertIn('MainPID unknown', r.stderr)
            self.assertFalse((units / 'prefix-proxy.applied').exists())
        # And the restored healthy state verifies again, restarting as usual.
        self.config()
        calls.write_text('')
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('restart prefix-proxy.service', calls.read_text())


if __name__ == '__main__':
    unittest.main(verbosity=2)
