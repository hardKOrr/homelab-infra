# ansible/callback_plugins/homelab.py
#
# The stdout callback every job in this repository runs under.
#
# WHY THIS EXISTS. An operator's whole view of a deploy is one Rundeck "Log Output"
# pane. The stock `default` callback writes a stream of `ok: [localhost]` lines that
# say nothing, buries the lines that do say something, and ends with a PLAY RECAP of
# counters answering "how many tasks ran" rather than "did my app deploy". This
# callback keeps every line that carries information, drops the ones that do not, and
# frames the run with a header and a result block of a FIXED SHAPE, so an operator
# learns one layout once instead of re-reading a wall of YAML per job.
#
# IT IS UI-AGNOSTIC ON PURPOSE. Nothing here knows about Rundeck. The same output is
# what a terminal run, a Rundeck run and a gate run produce, which is the standing
# rule for everything under ansible/. Rundeck's contribution is colour rendering,
# which it gets for free from the ANSI sequences ansible already emits.
#
# WHAT IS KEPT AND WHAT IS DROPPED:
#   kept     - every TASK banner (so a long deploy still shows progress and a hang
#              names the task it hung in), every `changed`, `failed` and `unreachable`
#              line, and every `debug`/`assert` message, which is where this platform
#              deliberately reports its findings
#   dropped  - the silent `ok: [host]` and `skipping: [host]` result lines, which are
#              the bulk of the log and carry nothing the recap does not, plus the
#              blank separator Ansible normally prepends to every task banner
# ansible.cfg owns the result-line filtering. To get the old firehose back for one
# run: ANSIBLE_DISPLAY_OK_HOSTS=1 lab-run playbooks/apps/sonarr.yml ... . This
# callback owns only the empty separator because Ansible hard-codes it in each banner.
#
# LAB_LOG_BRIEF=1 is the one switch for a reader that pays per line, such as an LLM agent
# driving a run: a TASK banner is then printed only when its task reports something
# (changed, failed, unreachable, debug/assert), so the log shrinks to the findings, the
# header and the result block. Operators never set it, so Rundeck keeps every banner.
#
# The class derives from `default` rather than replacing it. Failure rendering, the
# yaml result format, diff output, loop handling and colour are ansible's, stay
# ansible's, and keep working across upgrades; this file adds a header, a result
# block, task timing and a degradation summary, and overrides only the display
# decisions needed to retain useful results and remove empty task separators.

from __future__ import annotations

DOCUMENTATION = '''
    name: homelab
    type: stdout
    short_description: homelab-infra one-click job output
    version_added: historical
    description:
      - Wraps the default stdout callback with a run header, per-task timing and a
        fixed-shape result block, and keeps debug messages visible when silent ok
        results are suppressed.
    extends_documentation_fragment:
      - default_callback
      - result_format_callback
    requirements:
      - set as stdout in configuration
'''

import base64
import json
import os
import re
import select
import socket
import threading
import time
from urllib.parse import quote, quote_plus

from ansible import constants as C
from ansible import context
from ansible.plugins.loader import callback_loader
from ansible.plugins.callback.default import CallbackModule as DefaultCallback
from ansible.playbook.task_include import TaskInclude
from ansible.utils.display import get_text_width

# Defence in depth only. This repository's contract is that no secret travels in argv
# (see rundeck/jobs/store-secret.yaml, which passes the value through the environment),
# so the header prints extra-vars as given. If that contract is ever broken, this
# redacts the value rather than publishing it to a job log.
_SECRETISH = re.compile(r'(pass|secret|token|key|cred)', re.I)

# A task slower than this is worth naming in the result block. Anything faster is
# noise in a list whose only job is to answer "what took so long".
_SLOW_SECONDS = 5.0
_SLOW_COUNT = 5

_RULE = '-' * 68

# See LAB_LOG_BRIEF above.
_BRIEF = os.environ.get('LAB_LOG_BRIEF') == '1'

# -- secret masking -----------------------------------------------------------
#
# no_log censors a task's whole result, error included, before any callback sees it.
# Masking here instead lets a task print its failure while every known secret value
# in it reads `***`. Known values are:
#   - every field in the vault contract lab-run.sh writes to HOMELABINFRA_VAULT_FILE,
#     except fields that hold public account, location or instance identifiers (_PLAIN_FIELD),
#   - the Seed-mode and control-plane secrets lab-run.sh exports (_SECRET_ENV),
#   - every value a run registers through tasks/register-secret.yml. Its action plugin
#     (action_plugins/register_secret.py) sends the value over an in-memory channel
#     this callback opens and names in _CHANNEL_ENV; the callback drains the channel
#     before it prints anything. The value never travels in a task result, which every
#     enabled callback receives its own copy of, and never touches disk.
# Each value is also masked in its base64, URL-encoded and JSON-escaped forms.

_MASK = '***'
# A shorter vault contract value is not a credential this platform creates, and masking
# it would blank ordinary words and numbers throughout the log. A secret named by an
# environment variable or registered by a play is masked at any nonempty length.
_MIN_SECRET = 6
# Instance and provider names also occur in recovery point IDs and must stay readable.
# A bare `url` or `host` field is still a secret.
_PLAIN_FIELD = re.compile(r'^(user|username|instance|provider)$|_(user|username|url|host|port|provider|instance|name)$')
_SECRET_ENV = (
    'PROXMOX_API_TOKEN', 'VAULTWARDEN_ADMIN_TOKEN', 'LAB_DNS_API_KEY',
    'LAB_DNS_API_SECRET', 'LAB_MAIL_PASSWORD', 'CLOUDFLARE_API_TOKEN',
    'BW_CLIENTSECRET', 'BW_PASSWORD', 'BW_SESSION', 'RUNDECK_API_TOKEN',
    'LAB_VAULT_PASSWORD',
)
_CHANNEL_ENV = 'HOMELABINFRA_MASK_CHANNEL'
_MASKED_ENV = 'HOMELABINFRA_OUTPUT_MASKED'
# The largest value the channel carries; register_secret.py refuses a longer one.
_CHANNEL_MAX = 65536


# Result keys CallbackBase._dump_results decides on by name.
_RENDER_KEYS = ('invocation', 'diff', 'exception')


def _is_control_key(key):
    return (isinstance(key, str) and key != '_ansible_item_label'
            and (key.startswith('_ansible') or key in ('ansible_loop_var', 'ansible_index_var')))


def _encoded_forms(value):
    forms = {value}
    raw = value.encode('utf-8')
    for encoded in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
        text = encoded.decode('ascii')
        forms.update((text, text.rstrip('=')))
    forms.update((quote(value, safe=''), quote(value), quote_plus(value)))
    forms.update((json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]))
    # A multi-line value (a private key) prints one indented line at a time in YAML.
    # The lines alone are fragments, so short ones would blank unrelated text.
    if '\n' in value:
        forms.update(line.strip() for line in value.splitlines()
                     if len(line.strip()) >= _MIN_SECRET)
    return {form for form in forms if form}


def _other_callbacks_can_run():
    # Mirrors TaskQueueManager.load_callbacks: besides the stdout plugin it loads every
    # callback it finds on the plugin paths that does not need enabling, and every one
    # listed in callbacks_enabled (a collection name may not appear in the listing, so
    # any entry counts).
    if C.CALLBACKS_ENABLED:
        return True
    for plugin in callback_loader.all(class_only=True):
        if getattr(plugin, 'CALLBACK_TYPE', '') == 'stdout':
            continue
        if not getattr(plugin, 'CALLBACK_NEEDS_ENABLED',
                       getattr(plugin, 'CALLBACK_NEEDS_WHITELIST', False)):
            return True
    return False


class SecretMasker(object):
    """Replaces every known secret value, in any of its printed forms, with ***."""

    def __init__(self):
        self._values = set()
        self._forms = set()
        self._compiled = None
        self._receiver = None
        self._sender = None
        # The channel reader thread adds values while the main thread masks.
        self._lock = threading.Lock()
        # Held while a value moves from the channel into the masker; see _drain.
        self._drain_lock = threading.Lock()

    def add(self, value, minimum=1):
        if not isinstance(value, str) or len(value) < minimum:
            return
        forms = _encoded_forms(value)
        with self._lock:
            if value in self._values:
                return
            self._values.add(value)
            self._forms |= forms
            self._compiled = None

    @property
    def _pattern(self):
        # Compiled on first use after a change, not per value: a contract holds hundreds.
        with self._lock:
            if self._compiled is None and self._forms:
                # Longest first, so a value never leaves a fragment of a longer form behind.
                ordered = sorted(self._forms, key=lambda form: (-len(form), form))
                self._compiled = re.compile('|'.join(re.escape(form) for form in ordered))
            return self._compiled

    def add_contract(self, data, field=''):
        if isinstance(data, dict):
            for key, value in data.items():
                self.add_contract(value, str(key))
        elif isinstance(data, (list, tuple)):
            for value in data:
                self.add_contract(value, field)
        elif isinstance(data, str) and not _PLAIN_FIELD.search(field):
            self.add(data, _MIN_SECRET)

    def load_run(self, environ):
        path = environ.get('HOMELABINFRA_VAULT_FILE')
        if path:
            try:
                with open(path) as handle:
                    self.add_contract(json.load(handle))
            except (OSError, ValueError):
                pass
        for name in _SECRET_ENV:
            self.add(environ.get(name, ''))

    def open_channel(self):
        # An in-memory datagram socket pair, made before any worker forks so every
        # worker inherits the sending end. Nothing is written to disk, and the kernel
        # frees any unread value when this process ends, however it ends. The variable
        # carries this process's pid, so a worker forked by another run ignores it.
        self._receiver, self._sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        os.environ[_CHANNEL_ENV] = '%d:%d' % (os.getpid(), self._sender.fileno())
        # Tasks that drop `no_log` read this to know their result is masked everywhere it
        # goes. It holds only while this is the one callback: every other enabled callback
        # gets its own unmasked copy of each result.
        if _other_callbacks_can_run():
            os.environ.pop(_MASKED_ENV, None)
        else:
            os.environ[_MASKED_ENV] = '1'
        # The kernel queues only a few dozen datagrams, and a worker sends its whole batch
        # before its task can return a result. A reader that waited for results to drain
        # the queue would leave a large batch blocked, so this thread drains it as values
        # arrive. Workers never touch the masker, so forking beside it is safe.
        reader = threading.Thread(target=self._drain, name='homelab-mask-reader')
        reader.daemon = True
        reader.start()

    def _drain(self):
        # Wait for a value without holding any lock, then take it and install it under
        # _drain_lock, so no value is ever received but not yet known to the masker
        # while a render runs: refresh() takes the same lock.
        poller = select.poll()
        poller.register(self._receiver, select.POLLIN)
        while True:
            try:
                events = poller.poll()
            except InterruptedError:
                continue
            except OSError:
                return
            if any(mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL) for _, mask in events):
                return
            with self._drain_lock:
                self._take_queued()

    def refresh(self):
        # Waits for a value the reader is installing, and takes any still queued, so
        # every value a worker sent before its result is known before that result renders.
        if self._receiver is None:
            return
        with self._drain_lock:
            self._take_queued()

    def _take_queued(self):
        # One datagram per value. The caller holds _drain_lock.
        while True:
            try:
                value = self._receiver.recv(_CHANNEL_MAX, socket.MSG_DONTWAIT)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            self.add(value.decode('utf-8', 'replace'))

    def text(self, value):
        self.refresh()
        pattern = self._pattern
        if pattern is None or not isinstance(value, str):
            return value
        return pattern.sub(_MASK, value)

    def data(self, value):
        """A copy of a result with its values masked and its keys intact.

        Ansible and the callbacks steer by the keys (`changed`, `results`), and so by
        Ansible's control values; only the item label among those is display-only.
        """
        self.refresh()
        pattern = self._pattern
        return value if pattern is None else self._walk(value, pattern, False)

    def render(self, value):
        """A copy for the serializer, with keys masked as well.

        YAML quotes and escapes a key it prints, which the display masker cannot
        match, so a key is masked before serialization. The serializer itself reads the
        control keys and a few result keys, and those keep their names.
        """
        self.refresh()
        pattern = self._pattern
        return value if pattern is None else self._walk(value, pattern, True)

    def _walk(self, value, pattern, keys):
        if isinstance(value, str):
            return pattern.sub(_MASK, value)
        if isinstance(value, dict):
            entries = [
                (k, k if not keys or not isinstance(k, str) or k in _RENDER_KEYS
                 or _is_control_key(k) else pattern.sub(_MASK, k),
                 v if _is_control_key(k) else self._walk(v, pattern, keys))
                for k, v in value.items()]
            # Two keys can mask to the same text, or onto a key that is already `***`.
            # Unchanged keys keep their names; a masked key that collides is numbered,
            # so every entry still prints.
            taken = set(new for old, new, _ in entries if new == old)
            rendered = {}
            for old, new, item in entries:
                if new != old:
                    base, count = new, 2
                    while new in taken:
                        new = '%s (%d)' % (base, count)
                        count += 1
                    taken.add(new)
                rendered[new] = item
            return rendered
        if isinstance(value, list):
            return [self._walk(v, pattern, keys) for v in value]
        if isinstance(value, tuple):
            return tuple(self._walk(v, pattern, keys) for v in value)
        return value


def _mask_controller_display(display, masker):
    """Mask Ansible's shared display, including connection and module diagnostics."""
    controller_pid = os.getpid()

    def wrap(method):
        def masked(msg, *args, **kwargs):
            # Workers forward their display calls to the controller. They must
            # never touch the masker's locks or registration socket after fork.
            if os.getpid() == controller_pid:
                msg = masker.text(msg)
            return method(msg, *args, **kwargs)
        return masked

    # Mask messages that wrap across lines before formatting. The final display
    # and log methods also handle Ansible diagnostics sent outside any callback.
    for name in ('banner', 'warning', 'deprecated', 'error', 'display', '_log'):
        method = getattr(display, name, None)
        if method is not None:
            setattr(display, name, wrap(method))


class CallbackModule(DefaultCallback):

    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = 'stdout'
    CALLBACK_NAME = 'homelab'

    def __init__(self):
        super(CallbackModule, self).__init__()
        self._run_started = time.time()
        self._task_started = {}
        self._task_elapsed = []
        self._degradations = []
        self._problems = []
        self._pending_banner = None
        self._masker = SecretMasker()
        self._masker.load_run(os.environ)
        self._masker.open_channel()
        _mask_controller_display(self._display, self._masker)

    def _mask(self, result):
        # Mask the result before any method of this callback renders it.
        try:
            result._result = self._masker.data(result._result)
        except Exception:
            # A callback must never be the reason a deploy reports failure.
            pass

    # -- framing helpers -----------------------------------------------------

    def _dump_results(self, result, *args, **kwargs):
        # Serialize a copy whose keys are masked too; see SecretMasker.render.
        try:
            result = self._masker.render(result)
        except Exception:
            pass
        return super(CallbackModule, self)._dump_results(result, *args, **kwargs)

    def _serialize_diff(self, diff):
        # _get_diff serializes a mapping-valued before/after here, not through
        # _dump_results, so it gets the same key-masked copy.
        try:
            diff = self._masker.render(diff)
        except Exception:
            pass
        return super(CallbackModule, self)._serialize_diff(diff)

    def _rule(self, title, color):
        self._display.display('', screen_only=True)
        width = max(0, len(_RULE) - len(title) - 1)
        self._display.display('%s %s' % (title, _RULE[:width]), color=color)

    def _row(self, label, value):
        self._display.display('  %-10s %s' % (label, value))

    @staticmethod
    def _duration(seconds):
        seconds = int(round(seconds))
        if seconds < 60:
            return '%ds' % seconds
        if seconds < 3600:
            return '%dm %02ds' % (seconds // 60, seconds % 60)
        return '%dh %02dm' % (seconds // 3600, (seconds % 3600) // 60)

    @staticmethod
    def _extra_vars():
        # CLIARGS['extra_vars'] is a tuple of raw `key=value` strings, or of @file
        # references. Both are printed as the operator would have typed them.
        pairs = []
        for raw in (context.CLIARGS.get('extra_vars') or ()):
            text = str(raw)
            key, sep, value = text.partition('=')
            if sep and _SECRETISH.search(key):
                text = '%s=<redacted>' % key
            pairs.append(text)
        return ' '.join(pairs)

    # -- run header ----------------------------------------------------------

    def v2_playbook_on_start(self, playbook):
        self._rule('HOMELAB RUN', C.COLOR_HIGHLIGHT)
        self._row('Playbook', os.path.basename(playbook._file_name))

        # lab-run.sh exports these. A terminal run has neither and simply omits the
        # rows - the callback never depends on the runner being present.
        revision = os.environ.get('LAB_REVISION')
        if revision:
            self._row('Revision', revision)
        branch = os.environ.get('LAB_BRANCH')
        if branch:
            self._row('Branch', branch)

        options = self._extra_vars()
        if options:
            self._row('Options', options)

        self._row('Started', time.strftime('%Y-%m-%d %H:%M:%S'))
        self._display.display('')

        super(CallbackModule, self).v2_playbook_on_start(playbook)

    # -- progress and timing -------------------------------------------------

    def _task_start(self, task, prefix=None):
        # Always banner the task, even though silent ok results are suppressed. The
        # stock callback ties the two together and prints the banner only when
        # nothing is being filtered, which would turn a fully-successful deploy into
        # a blank pane - an operator watching a 40-minute bootstrap would have no way
        # to tell a slow step from a hung one.
        if prefix is not None:
            self._task_type_cache[task._uuid] = prefix
        self._last_task_name = task.get_name().strip()
        self._task_started.setdefault(task._uuid, time.time())
        if _BRIEF:
            self._pending_banner = task
            return
        self._print_task_banner(task)

    def _flush_banner(self, result):
        # Brief mode holds each banner until its task has something to say.
        task = self._pending_banner
        if task is not None and task._uuid == result._task._uuid:
            self._pending_banner = None
            self._print_task_banner(task)

    def _print_task_banner(self, task):
        # Display.banner() deliberately prefixes every banner with "\n". Once the
        # silent ok result below each task is hidden, that separator becomes roughly
        # half of the visible job log. Preserve the stock task banner content and
        # width, but emit it without the empty line.
        args = ''
        if not task.no_log and C.DISPLAY_ARGS_TO_STDOUT:
            args = ', '.join('%s=%s' % item for item in task.args.items())
            args = ' %s' % args

        prefix = self._task_type_cache.get(task._uuid, 'TASK')
        task_name = self._last_task_name
        if task_name is None:
            task_name = task.get_name().strip()
        checkmsg = (' [CHECK MODE]'
                    if task.check_mode and self.get_option('check_mode_markers')
                    else '')
        message = '%s [%s%s]%s' % (prefix, task_name, args, checkmsg)
        stars = '*' * max(3, self._display.columns - get_text_width(message))
        self._display.display('%s %s' % (message, stars))

        if self._display.verbosity >= 2:
            self._print_task_path(task)
        self._last_task_banner = task._uuid

    def _note_elapsed(self, result):
        started = self._task_started.pop(result._task._uuid, None)
        if started is not None:
            self._task_elapsed.append(
                (time.time() - started, result._task.get_name().strip()))

    # -- result handling -----------------------------------------------------

    def v2_runner_on_ok(self, result):
        self._mask(result)
        self._note_elapsed(result)
        self._absorb_degradations(result)
        if result._result.get('changed', False) or self._run_is_verbose(result):
            self._flush_banner(result)

        # The one display decision this callback overrides. With display_ok_hosts
        # off, `default` returns before printing any unchanged result - which would
        # also swallow every debug and assert message, and those messages are how
        # this platform reports what it found. A result carrying
        # _ansible_verbose_always (debug, assert, and anything run with -v) is
        # displayed regardless.
        if (not result._result.get('changed', False)
                and not self.get_option('display_ok_hosts')
                and self._run_is_verbose(result)):
            self._handle_warnings(result._result)
            if result._task.loop and 'results' in result._result:
                self._process_items(result)
            else:
                self._clean_results(result._result, result._task.action)
                self._display.display(
                    'ok: [%s] => %s' % (self.host_label(result),
                                        self._dump_results(result._result)),
                    color=C.COLOR_OK)
            return

        super(CallbackModule, self).v2_runner_on_ok(result)

    def v2_runner_on_failed(self, result, ignore_errors=False):
        self._mask(result)
        self._note_elapsed(result)
        self._flush_banner(result)
        if not ignore_errors:
            self._problems.append((self.host_label(result),
                                   result._task.get_name().strip(),
                                   self._problem_text(result)))
        super(CallbackModule, self).v2_runner_on_failed(
            result, ignore_errors=ignore_errors)

    def v2_runner_on_unreachable(self, result):
        self._mask(result)
        self._note_elapsed(result)
        self._flush_banner(result)
        self._problems.append((self.host_label(result), 'UNREACHABLE',
                               self._problem_text(result)))
        super(CallbackModule, self).v2_runner_on_unreachable(result)

    def v2_runner_on_skipped(self, result):
        self._mask(result)
        self._note_elapsed(result)
        super(CallbackModule, self).v2_runner_on_skipped(result)

    def v2_runner_item_on_ok(self, result):
        self._mask(result)
        if result._result.get('changed', False) or self._run_is_verbose(result):
            self._flush_banner(result)
        # The same override as v2_runner_on_ok, per loop item: `default` drops an
        # unchanged item when display_ok_hosts is off, which would swallow a looped
        # debug message.
        if (not result._result.get('changed', False)
                and not self.get_option('display_ok_hosts')
                and self._run_is_verbose(result)
                and not isinstance(result._task, TaskInclude)):
            if self._last_task_banner != result._task._uuid:
                self._print_task_banner(result._task)
            label = self._get_item_label(result._result)
            self._clean_results(result._result, result._task.action)
            self._display.display(
                'ok: [%s] => (item=%s) => %s' % (self.host_label(result), label,
                                                self._dump_results(result._result)),
                color=C.COLOR_OK)
            return
        super(CallbackModule, self).v2_runner_item_on_ok(result)

    def v2_runner_item_on_failed(self, result):
        self._mask(result)
        self._flush_banner(result)
        super(CallbackModule, self).v2_runner_item_on_failed(result)

    def v2_runner_item_on_skipped(self, result):
        self._mask(result)
        super(CallbackModule, self).v2_runner_item_on_skipped(result)

    def v2_runner_retry(self, result):
        self._mask(result)
        super(CallbackModule, self).v2_runner_retry(result)

    def v2_runner_on_async_poll(self, result):
        self._mask(result)
        super(CallbackModule, self).v2_runner_on_async_poll(result)

    def v2_runner_on_async_ok(self, result):
        self._mask(result)
        super(CallbackModule, self).v2_runner_on_async_ok(result)

    def v2_runner_on_async_failed(self, result):
        self._mask(result)
        super(CallbackModule, self).v2_runner_on_async_failed(result)

    def v2_on_file_diff(self, result):
        self._mask(result)
        super(CallbackModule, self).v2_on_file_diff(result)

    @staticmethod
    def _problem_text(result):
        data = result._result or {}
        for field in ('msg', 'stderr', 'reason', 'module_stderr'):
            value = data.get(field)
            if value:
                text = ' '.join(str(value).split())
                return text if len(text) <= 300 else text[:297] + '...'
        return 'see the failure above'

    def _absorb_degradations(self, result):
        # tasks/report-degradation.yml records into the per-host fact
        # homelabinfra_degradations, and set_fact hands the new value to the callback
        # in ansible_facts. Reading it here is what lets the result block name every
        # wiring problem without any playbook knowing this file exists.
        try:
            facts = result._result.get('ansible_facts') or {}
            recorded = facts.get('homelabinfra_degradations')
            if isinstance(recorded, list):
                self._degradations = recorded
        except Exception:
            # A callback must never be the reason a deploy reports failure.
            pass

    # -- result block --------------------------------------------------------

    def v2_playbook_on_stats(self, stats):
        super(CallbackModule, self).v2_playbook_on_stats(stats)

        totals = {'ok': 0, 'changed': 0, 'failures': 0, 'unreachable': 0,
                  'skipped': 0, 'rescued': 0, 'ignored': 0}
        for host in stats.processed:
            summary = stats.summarize(host)
            for key in totals:
                totals[key] += summary.get(key, 0)

        fatal = [d for d in self._degradations if d.get('fatal', True)]
        soft = [d for d in self._degradations if not d.get('fatal', True)]
        broken = totals['failures'] + totals['unreachable']

        if broken:
            verdict, color = 'FAILED', C.COLOR_ERROR
        elif soft:
            verdict, color = 'SUCCEEDED WITH DEGRADATION', C.COLOR_WARN
        else:
            verdict, color = 'SUCCEEDED', C.COLOR_OK

        self._rule('HOMELAB RESULT', color)
        self._display.display('  %-10s %s' % ('Result', verdict), color=color)
        self._row('Duration', self._duration(time.time() - self._run_started))
        self._row('Changed', '%d task(s) on %d host(s)'
                  % (totals['changed'], len(stats.processed)))
        if totals['skipped']:
            self._row('Skipped', '%d' % totals['skipped'])
        if broken:
            self._row('Failed', '%d task(s)' % broken)

        if self._problems:
            self._display.display('')
            self._display.display('  What failed:', color=C.COLOR_ERROR)
            for host, task, why in self._problems:
                self._display.display('    %s on %s - %s' % (task, host, why),
                                      color=C.COLOR_ERROR)

        if fatal or soft:
            self._display.display('')
            self._display.display('  What is degraded:', color=C.COLOR_WARN)
            for entry in fatal + soft:
                is_fatal = entry.get('fatal', True)
                self._display.display(
                    '    %s: %s - %s' % ('FAILED' if is_fatal else 'DEGRADED',
                                         entry.get('component', '?'),
                                         entry.get('reason', '?')),
                    color=C.COLOR_ERROR if is_fatal else C.COLOR_WARN)

        slow = sorted((e for e in self._task_elapsed if e[0] >= _SLOW_SECONDS),
                      reverse=True)
        if slow:
            self._display.display('')
            self._display.display('  Slowest tasks:')
            for elapsed, name in slow[:_SLOW_COUNT]:
                self._display.display('    %8s  %s' % (self._duration(elapsed), name))

        self._display.display('')
        # One fixed line for a script that sequences runs (the recovery drill), so it reads
        # the verdict and the changed count without parsing the block above.
        self._display.display('HOMELAB_RUN result=%s changed=%d failed=%d'
                              % (verdict.replace(' ', '_'), totals['changed'], broken))
