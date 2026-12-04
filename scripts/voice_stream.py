#!/usr/bin/env python3
"""PipeWire/PulseAudio capture and session control for the original native voice engine."""
import argparse
import array
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import select
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import tempfile
import time
import uuid

DATA = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share'))
STATE = Path(os.environ.get('WETYPE_STATE_DIR', DATA / 'fcitx5-wetypex/state'))
VOICE = STATE / 'voice'
ACCOUNT = Path(os.environ.get('WETYPE_ACCOUNT_STATE_DIR', DATA / 'fcitx5-wetypex/account'))
RUNTIME = Path(os.environ.get('WETYPE_RUNTIME_DIR', DATA / 'fcitx5-wetypex/runtime'))
SUPPORT = Path(os.environ.get('WETYPE_SUPPORT_DIR', '/usr/lib/fcitx5-wetypex'))
CONFIG = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'fcitx5/wetypex.json'
ADDRESS = '\0wetypex-voice-{}-{}'.format(os.getuid(), hashlib.sha256(str(STATE.resolve()).encode()).hexdigest()[:20])
LIMIT = 131072


def code_revision():
    configured = os.environ.get('WETYPE_VOICE_REVISION', '')
    if re.fullmatch('[a-f0-9]{64}', configured):
        return configured
    # Source-tree CLI usage has no generated wrapper.
    root = Path(__file__).resolve().parent.parent
    files = [root / name for name in ('scripts/voice_stream.py', 'scripts/local_voice.py', 'scripts/optional_voice.py', 'data/local-voice-model.json', 'data/optional-voice-models.json', 'src/sherpavoice/main.cpp', 'src/sherpavoice/c-api.h')]
    files += sorted((root / 'src/localvoice').glob('*.rs'))
    if not all(path.is_file() for path in files):
        files = [Path(__file__).resolve()]
    hashes = ''.join(hashlib.sha256(path.read_bytes()).hexdigest() + '\n' for path in files)
    return hashlib.sha256(hashes.encode()).hexdigest()


REVISION = code_revision()


def read_json(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False) + '\n')
    temporary.chmod(0o600)
    temporary.replace(path)


def peer_is_self(connection):
    return struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] == os.getuid()


def quiesce_running_service():
    """Ask the existing daemon to release its locks if no audio job is active."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(1)
            connection.connect(ADDRESS)
            if not peer_is_self(connection):
                return False
            connection.sendall(b'{"op":"quiesce"}\n')
            with connection.makefile('rb') as reply:
                result = json.loads(reply.readline(4096))
            return isinstance(result, dict) and result.get('ok') is True
    except (OSError, ValueError):
        return False


def punctuation(text, mode):
    if mode in ('智能标点', '句末不加句号'):
        text = text.rstrip()
        if text.endswith(('。', '.')):
            text = text[:-1]
    elif mode == '空格替换标点':
        import re
        text = re.sub(r'[，。！？；：、,.!?;:]+', ' ', text)
    return text


def opencc_command():
    sibling = Path(__file__).resolve().parents[2] / 'bin/opencc'
    return str(sibling) if sibling.is_file() and os.access(sibling, os.X_OK) else shutil.which('opencc')


def clipboard_helper():
    """Return a helper command that can hold a system clipboard selection."""
    helper = os.environ.get('WETYPE_CLIPBOARD_HELPER')
    if helper and os.access(helper, os.X_OK):
        return helper
    sibling = Path(__file__).resolve().parents[2] / 'bin/fcitx5-wetypex-clipboard-set'
    return str(sibling) if sibling.is_file() and os.access(sibling, os.X_OK) else shutil.which('fcitx5-wetypex-clipboard-set')


def copy_to_clipboard(text, valid=lambda: True):
    """Publish a final result so clients that ignore commits can paste it."""
    if not text:
        return False, None
    try:
        payload = text.encode('utf-8')
    except UnicodeError:
        return False, None
    if len(payload) > 65536:
        return False, None
    environment = dict(os.environ, QT_IM_MODULE='none')
    helper = clipboard_helper()
    wl_copy = shutil.which('wl-copy')
    protocols = set()
    if environment.get('WAYLAND_DISPLAY') and helper and wl_copy:
        # Probe globals before invoking wl-copy: older tools can otherwise
        # create a focused surface on compositors with only ext-data-control.
        try:
            probe = subprocess.run([helper, '--wayland-clipboard-protocols'],
                                   capture_output=True, timeout=1, env=environment)
            version = subprocess.run([wl_copy, '--version'], capture_output=True,
                                     timeout=1, env=environment)
            match = re.search(rb'wl-clipboard (\d+)\.(\d+)', version.stdout)
            if probe.returncode == 0 and version.returncode == 0 and match:
                supported = {'zwlr_data_control_manager_v1'} if tuple(map(int, match.groups())) >= (2, 0) else set()
                if tuple(map(int, match.groups())) >= (2, 3):
                    supported.add('ext_data_control_manager_v1')
                protocols = supported.intersection(probe.stdout.decode('ascii', 'replace').splitlines())
        except (OSError, subprocess.TimeoutExpired):
            pass
    if protocols and valid():
        # data-control clients own the selection without a surface or serial,
        # so nothing can steal focus from the input context while it ends.
        try:
            result = subprocess.run(
                [wl_copy, '--type', 'text/plain;charset=utf-8'],
                input=payload, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=4, env=environment)
            if result.returncode == 0:
                return True, None
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not helper or not valid():
        return False, None
    if environment.get('WAYLAND_DISPLAY'):
        if not environment.get('DISPLAY'):
            return False, None
        # Qt cannot own a Wayland selection without a focused surface. The
        # XWayland connection keeps the copy silent and does not take focus.
        environment['QT_QPA_PLATFORM'] = 'xcb'
    try:
        # A regular anonymous file avoids blocking on a full stdin pipe while
        # Qt initializes. Readiness still has a strict deadline.
        with tempfile.TemporaryFile() as content:
            content.write(payload)
            content.seek(0)
            owner = subprocess.Popen([helper, '--notify-ready'],
                                     stdin=content, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=environment)
    except OSError:
        return False, None
    try:
        deadline = time.monotonic() + 4
        reply = b''
        while valid() and time.monotonic() < deadline and len(reply) < 64:
            readable, _, _ = select.select([owner.stdout], [], [], min(.1, deadline - time.monotonic()))
            if not readable:
                continue
            block = os.read(owner.stdout.fileno(), 64 - len(reply))
            if not block:
                break
            reply += block
            if reply == b'ready\n':
                return True, owner
    except (OSError, ValueError):
        pass
    finally:
        owner.stdout.close()
    if owner.poll() is None:
        owner.kill()
    try:
        owner.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    return False, None


def recorder_options():
    try:
        result = subprocess.run(['pw-record', '--help'], capture_output=True,
                                timeout=3)
        if result.returncode == 0:
            options = result.stdout + result.stderr
            if b'--raw' in options and shutil.which('pw-dump'):
                # Installed tools do not prove an audio server is available.
                # Screen-casting PipeWire instances may have no audio source.
                probe = subprocess.run(['pw-dump'], capture_output=True,
                                       timeout=1)
                if probe.returncode != 0:
                    return b''
                try:
                    nodes = json.loads(probe.stdout)
                    def audio_source(node):
                        info = node.get('info') if isinstance(node, dict) else None
                        props = info.get('props') if isinstance(info, dict) else None
                        return isinstance(props, dict) and props.get('media.class') == 'Audio/Source'
                    if not isinstance(nodes, list) or not any(map(audio_source, nodes)):
                        return b''
                except ValueError:
                    return b''
            return options
    except (OSError, subprocess.TimeoutExpired):
        pass
    return b''


def microphone_command(config):
    microphone = config.get('voice_microphone', '自动检测')
    selected = microphone and microphone != '自动检测'
    options = recorder_options()
    if b'--raw' in options:
        command = ['pw-record', '--raw', '--rate', '16000', '--channels', '1',
                   '--format', 's16', '--latency', '20ms']
        if b'--properties' in options:
            command += ['--properties',
                        # Restored per-stream routing must not override the
                        # selected microphone or this session's system default.
                        'application.name=WeTypeX node.name=wetypex-voice-input node.dont-move=true'
                        + (' node.dont-fallback=true' if selected else '')]
        if selected:
            command += ['--target', str(microphone)]
        return 'pipewire', command + ['-']
    # Old pw-record (including Ubuntu 22.04's 0.3.48) cannot produce this
    # raw PCM stream. PulseAudio clients also work with pipewire-pulse.
    if selected and str(microphone).isdigit():
        # PipeWire and PulseAudio numbers belong to different namespaces.
        # Reusing a saved PipeWire ID could record a different Pulse source.
        raise RuntimeError('音频后端已变化，请在设置中重新选择麦克风')
    if shutil.which('parec'):
        command = ['parec', '--raw', '--rate=16000', '--channels=1',
                   '--format=s16le', '--latency-msec=20',
                   '--client-name=WeTypeX', '--stream-name=voice']
        if selected:
            command += ['--device=' + str(microphone)]
        return 'pulse', command
    if shutil.which('ffmpeg'):
        return 'ffmpeg-pulse', [
            'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-f', 'pulse', '-sample_rate', '16000', '-channels', '1',
            '-fragment_size', '640', '-i', str(microphone) if selected else 'default',
            '-f', 's16le', '-ar', '16000', '-ac', '1', 'pipe:1']
    raise RuntimeError('需要支持原始音频的 pw-record、parec 或 FFmpeg')


def open_file_capture(path, realtime, log):
    if ffmpeg := shutil.which('ffmpeg'):
        command = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error']
        if realtime:
            command += ['-re']
        command += ['-protocol_whitelist', 'file,pipe', '-i', path,
                    '-f', 's16le', '-ar', '16000', '-ac', '1', 'pipe:1']
        return subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log)
    if gstreamer := shutil.which('gst-launch-1.0'):
        # Use a local, seekable descriptor. Neither the filename nor a URI is
        # interpreted as part of the GStreamer pipeline.
        with open(path, 'rb') as audio:
            return subprocess.Popen(
                [gstreamer, '-q', 'filesrc', 'location=/proc/self/fd/0', '!',
                 'decodebin', 'caps=audio/x-raw', '!', 'audioconvert', '!',
                 'audioresample', '!',
                 'audio/x-raw,format=S16LE,rate=16000,channels=1,layout=interleaved',
                 '!', 'fdsink', 'fd=1', 'sync=' + str(bool(realtime)).lower()],
                stdin=audio, stdout=subprocess.PIPE, stderr=log)
    raise RuntimeError('音频文件转写需要 FFmpeg 或 GStreamer（含对应格式的解码插件）')


class Backend:
    def __init__(self, owner):
        self.owner = owner
        self.provider = 'original'
        lease_root = DATA / 'fcitx5-wetypex'
        lease_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.runtime_lease = (lease_root / 'runtime-use.lock').open('a+')
        try:
            fcntl.flock(self.runtime_lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            self.runtime_lease.close()
            raise RuntimeError('输入法正在更新，请稍后重试')
        if (lease_root/'runtime-transaction.json').exists():
            self.runtime_lease.close()
            raise RuntimeError('输入法更新正在恢复，请稍后重试')
        self.ready = threading.Event()
        self.write_lock = threading.Lock()
        self.vad = False
        self.broken = False
        directory = VOICE / 'account'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        identity = read_json(ACCOUNT / 'identity.json')
        self.identity = (identity.get('uin'), identity.get('device_code'))
        previous = read_json(directory / 'identity.json')
        from_account = bool(identity.get('uin') and identity.get('device_code'))
        old_account = read_json(directory / 'source.json').get('account', False)
        switched = ((from_account and self.identity != (previous.get('uin'), previous.get('device_code')))
                    or (not from_account and old_account))
        if switched:
            shutil.rmtree(directory / 'business', ignore_errors=True)
            try:
                (directory / 'identity.json').unlink()
            except FileNotFoundError:
                pass
        if from_account:
            snapshot = {key: identity[key] for key in ('uin', 'device_code', 'unique_id', 'model') if key in identity}
            atomic_json(directory / 'identity.json', snapshot)
        atomic_json(directory / 'source.json', {'account': from_account})
        binary = SUPPORT / 'wetypex-engine-host'
        if not binary.is_file() or not (RUNTIME / 'manifest.txt').is_file():
            raise RuntimeError('请先安装并准备原版运行时')
        try:
            capabilities = subprocess.run(
                [str(binary), str(SUPPORT), 'network-info'],
                env=dict(os.environ, WETYPE_SUPPORT_DIR=str(SUPPORT)),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            if capabilities.returncode:
                detail = capabilities.stderr.decode(errors='replace').strip()[-512:]
                raise RuntimeError('无法检查原版语音的处理器兼容性：' + detail)
            report = json.loads(capabilities.stdout)
            if not isinstance(report, dict):
                raise RuntimeError('无法读取原版语音的处理器兼容性信息')
            if not report.get('voice_execution_ready', report.get('execution_ready', True)):
                raise RuntimeError('此 CPU 的原版语音需要兼容组件，请安装或更新 qemu-user；Nix 请启用 enableCompatibilityProvider')
        except (OSError, ValueError, subprocess.TimeoutExpired, RuntimeError) as error:
            self.runtime_lease.close()
            raise RuntimeError(str(error)) from error
        # This process outlives the recording thread that creates it.
        # --die-with-parent also triggers when that *thread* exits; stdin EOF
        # already shuts down the voice service when the controller exits.
        wrapper = shutil.which(os.environ.get('WETYPE_SANDBOX') or 'bwrap')
        if not wrapper:
            raise RuntimeError('请先安装 Bubblewrap')
        command = [wrapper, '--unshare-pid',
                   '--ro-bind', '/usr', '/usr', '--symlink', 'usr/lib', '/lib',
                   '--ro-bind-try', '/lib64', '/lib64', '--symlink', 'usr/bin', '/bin',
                   '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp', '--dir', '/etc']
        for name in ('resolv.conf', 'hosts', 'nsswitch.conf'):
            command += ['--ro-bind', '/etc/' + name, '/etc/' + name]
        for path in ('/etc/ssl', '/etc/pki', '/etc/ca-certificates'):
            command += ['--ro-bind-try', path, path]
        command += ['--ro-bind', str(RUNTIME), '/input', '--ro-bind', str(SUPPORT), '/support',
                    '--bind', str(directory), '/work', '--chdir', '/work',
                    '--setenv', 'PATH', '/usr/bin', '--setenv', 'HOME', '/work',
                    '--setenv', 'WETYPE_SUPPORT_DIR', '/support',
                 '--setenv', 'WETYPE_ENGINE_PROVIDER', os.environ.get('WETYPE_ENGINE_PROVIDER', 'auto'),
                    '--setenv', 'WETYPE_WORK_DIR', '/work/business',
                    '--setenv', 'WETYPE_IDENTITY_FILE', '/work/identity.json',
                    '--setenv', 'WETYPE_DEVICE_MODEL', 'LINUX',
                    '--setenv', 'WETYPE_NETWORK_LIVE', '1']
        vad = Path(os.environ.get('WETYPE_VAD_DIR', DATA / 'fcitx5-wetypex/voice/vad'))
        if vad.is_dir():
            command += ['--ro-bind', str(vad), '/voice-vad', '--setenv', 'WETYPE_VAD_DIR', '/voice-vad']
        command += ['/support/wetypex-engine-host', '/input', 'voice-service']
        self.log = (VOICE / 'backend.log').open('wb')
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.log, bufsize=65536, env={})
        os.set_blocking(self.process.stdin.fileno(), False)
        threading.Thread(target=self.receive, daemon=True).start()

    def receive(self):
        try:
            for raw in self.process.stdout:
                if len(raw) > LIMIT:
                    break
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if event.get('event') == 'ready':
                    self.vad = bool(event.get('vad'))
                    self.ready.set()
                else:
                    self.owner.receive(self, event)
        finally:
            self.broken = True
            self.ready.set()
            self.owner.backend_failed(self)

    def send(self, message):
        with self.write_lock:
            payload = memoryview((json.dumps(message) + '\n').encode())
            deadline = time.monotonic() + 1
            try:
                while payload:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([], [self.process.stdin], [], remaining)[1]:
                        raise RuntimeError('原版语音服务无响应')
                    try:
                        count = os.write(self.process.stdin.fileno(), payload)
                        payload = payload[count:]
                    except BlockingIOError:
                        continue
            except (OSError, RuntimeError):
                self.broken = True
                raise

    def close(self):
        try:
            if self.broken and self.process.poll() is None:
                self.process.kill()
            self.process.stdin.close()
            self.process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()
        self.log.close()
        self.runtime_lease.close()


class LocalBackend(Backend):
    def __init__(self, owner, model):
        import local_voice
        self.owner, self.provider = owner, 'local'
        self.model = model
        if model == 'wetype':
            root = local_voice.ROOT
        else:
            import optional_voice
            optional_voice.profile(model)
            root = optional_voice.ROOT
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.runtime_lease = (root / 'use.lock').open('a+')
        try:
            try:
                fcntl.flock(self.runtime_lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('离线模型正在更新，请稍后重试') from error
            self.model_path, runtime_path = local_voice.resolve_model(model, full=True)
            binary = SUPPORT / ('wetypex-local-voice' if model == 'wetype' else 'wetypex-sherpa-voice')
            wrapper = shutil.which(os.environ.get('WETYPE_SANDBOX') or 'bwrap')
            if not wrapper or not os.access(binary, os.X_OK):
                raise RuntimeError('当前安装缺少离线语音组件或 Bubblewrap，请更新 WeTypeX')
            command = [wrapper, '--unshare-net', '--unshare-pid',
                       '--ro-bind', '/usr', '/usr', '--symlink', 'usr/lib', '/lib',
                       '--ro-bind-try', '/lib64', '/lib64', '--symlink', 'usr/bin', '/bin',
                       '--ro-bind-try', '/nix/store', '/nix/store',
                       '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp',
                       '--ro-bind', str(self.model_path), '/model',
                       '--ro-bind', str(SUPPORT), '/support']
            if runtime_path:
                command += ['--ro-bind', str(runtime_path), '/asr-runtime']
            workspace = VOICE / 'local-work'
            workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
            command += ['--bind', str(workspace), '/work', '--chdir', '/work',
                       '--setenv', 'WETYPE_LOCAL_VOICE_CPU', os.environ.get('WETYPE_LOCAL_VOICE_CPU', 'auto'),
                       '/support/' + binary.name, '--model', '/model']
            if runtime_path:
                command += ['/asr-runtime', model]
            self.ready = threading.Event()
            self.write_lock = threading.Lock()
            self.vad, self.broken = False, False
            self.log = (VOICE / 'local-backend.log').open('wb')
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.log, bufsize=65536, env={})
            os.set_blocking(self.process.stdin.fileno(), False)
            threading.Thread(target=self.receive, daemon=True).start()
        except BaseException:
            self.runtime_lease.close()
            raise

    def send(self, message):
        op = message['op']
        code = {'start': b'S', 'pcm': b'P', 'stop': b'T', 'finish': b'F', 'cancel': b'C'}[op]
        data = bytes.fromhex(message['data']) if op == 'pcm' else message.get('token', '').encode()
        with self.write_lock:
            payload = memoryview(code + struct.pack('<I', len(data)) + data)
            deadline = time.monotonic() + (10 if self.model == 'wetype' else 120)
            try:
                while payload:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([], [self.process.stdin], [], remaining)[1]:
                        raise RuntimeError('离线语音处理未能跟上录音，请分段输入')
                    try:
                        payload = payload[os.write(self.process.stdin.fileno(), payload):]
                    except BlockingIOError:
                        continue
            except (OSError, ValueError) as error:
                self.broken = True
                raise RuntimeError('离线语音服务已停止，请重新开始语音输入') from error
            except RuntimeError:
                self.broken = True
                raise

    def close(self):
        with self.write_lock:
            super().close()


class Job:
    def __init__(self, owner, request):
        self.owner = owner
        self.token = str(request['token'])
        self.session = int(request.get('session', 0))
        self.epoch = int(request.get('epoch', 0))
        # A standalone microphone recording can be finished by a later CLI
        # invocation. File transcription still belongs to its waiting caller.
        detached = request['op'] == 'start' and not self.session
        self.pid = 0 if detached else int(request.get('pid', 0))
        self.request = request
        self.config = read_json(CONFIG)
        self.provider = self.config.get('voice_provider', 'original')
        if request.get('provider') == 'local':
            self.provider = 'local'
        self.local_model = request.get('model', self.config.get('local_voice_model', 'wetype'))
        self.capture = None
        self.capture_backend = ''
        self.reader = None
        self.backend = None
        self.converter = None
        self.cancelled = False
        self.started = False
        self.stopped = threading.Event()
        self.done = threading.Event()
        self.immediate = False
        self.stop_sent = False
        self.limit_reached = False
        self.error = ''
        self.text = ''
        self.since = time.monotonic()
        self.requested = self.since
        stamp = self.token.split('-', 1)
        if len(stamp) == 2 and stamp[0] == str(self.pid) and stamp[1].isdigit():
            self.requested = int(stamp[1]) / 1000000
        self.stopped_at = None
        self.timing = {}
        self.last_level = 0
        self.chunks = queue.Queue(maxsize=6000 if self.provider == 'local' and self.local_model != 'wetype' else 500)

    def stop_capture(self):
        if self.stopped_at is None:
            self.stopped_at = time.monotonic()
        self.stopped.set()
        if self.capture and self.capture.poll() is None:
            try:
                self.capture.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass

    def stop(self, immediate=False):
        self.immediate |= immediate
        self.stop_capture()
        if immediate and self.provider == 'local' and self.text and not self.done.is_set():
            # Enter confirms the current displayed result. Do not wait for
            # buffered audio to decode before honoring an immediate submit.
            self.timing['stop_to_final_ms'] = round((time.monotonic() - self.stopped_at) * 1000)
            text = punctuation(self.text, self.config.get('voice_punctuation', '智能标点'))
            self.owner.publish(self, 'final', text, error='', reason='immediate')
            self.done.set()
            if self.backend and self.backend.process.poll() is None:
                self.backend.broken = True
                self.backend.process.kill()
            return
        self.owner.publish(self, 'recognizing', self.text)
        if immediate and self.stop_sent:
            try:
                self.owner.send(self, {'op': 'finish'})
            except (OSError, RuntimeError) as error:
                self.owner.fail(self, str(error))

    def cancel(self):
        self.cancelled = True
        self.stop_capture()
        if self.backend and self.provider == 'local' and self.backend.process.poll() is None:
            # Kill the isolated decoder rather than queue cancellation behind
            # buffered PCM on a slow CPU. The next session reloads on demand.
            self.backend.broken = True
            self.backend.process.kill()
        elif self.started and self.backend and self.backend.process.poll() is None:
            try:
                self.backend.send({'op': 'cancel', 'token': self.token})
            except (OSError, RuntimeError):
                pass
        self.done.set()

    def capture_audio(self):
        pending = bytearray()
        last_audio = time.monotonic()
        try:
            while not self.cancelled and not self.done.is_set():
                current = time.monotonic()
                if current - self.since > 600:
                    self.stop_capture()
                if not select.select([self.capture.stdout], [], [], .1)[0]:
                    if self.stopped.is_set() and current - self.stopped_at > 1:
                        break
                    if current - last_audio > 5:
                        raise RuntimeError('音频采集无响应，请检查所选麦克风和音频服务')
                    continue
                chunk = os.read(self.capture.stdout.fileno(), 640 - len(pending))
                pending.extend(chunk)
                if not chunk and not pending:
                    break
                if chunk:
                    last_audio = time.monotonic()
                if chunk and len(pending) < 640:
                    continue
                frame = bytes(pending)
                pending.clear()
                if 'first_audio_ms' not in self.timing:
                    self.timing['first_audio_ms'] = round((time.monotonic() - self.requested) * 1000)
                if len(frame) < 640:
                    frame += bytes(640 - len(frame))
                if not self.stopped.is_set() and time.monotonic() - self.last_level > .1:
                    peak = max((abs(n) for n in array.array('h', frame)), default=0)
                    self.owner.publish(self, 'recording', self.text, level=min(100, peak * 100 // 16000))
                    self.last_level = time.monotonic()
                try:
                    self.chunks.put(frame, timeout=1)
                except queue.Full:
                    self.owner.fail(self, '语音服务未能及时启动')
                    break
                if not chunk:
                    break
        except (OSError, RuntimeError) as error:
            self.owner.fail(self, str(error))
        finally:
            while not self.cancelled and not self.done.is_set():
                try:
                    self.chunks.put(None, timeout=.1)
                    break
                except queue.Full:
                    pass

    def run(self):
        try:
            if self.cancelled or self.done.is_set():
                return
            if self.provider not in ('original', 'local'):
                raise RuntimeError('语音识别方式无效，请在设置中重新选择')
            if self.provider == 'local':
                import local_voice
                local_voice.resolve_model(self.local_model)
                if self.request.get('traditional'):
                    self.converter = opencc_command()
                    if not self.converter:
                        raise RuntimeError('本地语音繁体输出需要 OpenCC，请安装 opencc 后重试')
            elif self.config.get('standalone', False):
                raise RuntimeError('单机模式下请在语音设置中选择本地离线识别')
            recording_log = (VOICE / 'capture.log').open('wb')
            if self.request.get('file'):
                self.capture_backend = 'file'
                self.capture = open_file_capture(
                    self.request['file'], self.request.get('realtime'), recording_log)
            else:
                self.capture_backend, command = microphone_command(self.config)
                self.capture = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=recording_log)
            self.timing['capture_started_ms'] = round((time.monotonic() - self.since) * 1000)
            self.timing['capture_from_key_ms'] = round((time.monotonic() - self.requested) * 1000)
            self.owner.publish(self, 'recording', self.text)
            if self.stopped.is_set():
                self.stop_capture()
            self.reader = threading.Thread(target=self.capture_audio, daemon=True)
            self.reader.start()
            self.backend = self.owner.get_backend(self)
            if not self.backend or not self.backend.ready.wait(120 if self.provider == 'local' and self.local_model != 'wetype' else 20):
                raise RuntimeError('连接语音服务超时')
            self.timing['backend_ready_ms'] = round((time.monotonic() - self.since) * 1000)
            if self.backend.broken or self.backend.process.poll() is not None:
                raise RuntimeError('离线语音服务启动失败，请检查 voice/local-backend.log' if self.provider == 'local'
                                   else '原版语音服务启动失败，请检查 voice/backend.log')
            if not self.owner.send(self, {'op': 'start',
                                         'polish': self.provider == 'original' and bool(self.config.get('voice_smart_polish', True)),
                                         'traditional': bool(self.request.get('traditional'))}):
                return
            while not self.cancelled and not self.done.is_set():
                try:
                    frame = self.chunks.get(timeout=.1)
                except queue.Empty:
                    continue
                if frame is None:
                    break
                if not self.owner.send(self, {'op': 'pcm', 'data': frame.hex()}):
                    return
            if self.cancelled or self.done.is_set():
                return
            status = self.capture.wait(timeout=2)
            if not self.stopped.is_set() and status != 0:
                if self.request.get('file'):
                    raise RuntimeError('无法解码音频文件，请检查文件格式、解码插件和 voice/capture.log')
                raise RuntimeError('无法采集音频，请检查麦克风和 voice/capture.log')
            self.stop_capture()
            self.stop_sent = True
            self.owner.publish(self, 'recognizing', self.text)
            self.owner.send(self, {'op': 'finish' if self.immediate else 'stop'})
            if not self.done.wait(120 if self.provider == 'local' and self.local_model != 'wetype' else 45):
                raise RuntimeError('语音识别超时')
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            self.owner.fail(self, str(error))
        finally:
            self.stop_capture()
            if self.capture:
                try:
                    self.capture.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.capture.kill()
                    self.capture.wait()
                if self.reader:
                    self.reader.join(timeout=1)
                self.capture.stdout.close()
            if 'recording_log' in locals():
                recording_log.close()


class Service:
    def __init__(self):
        self.condition = threading.Condition(threading.RLock())
        self.backend_lock = threading.Lock()
        self.backend = None
        self.job = None
        self.latest = {'state': 'idle', 'version': 0}
        self.last_activity = time.monotonic()
        self.last_native_activity = self.last_activity
        self.shutdown = False
        self.pending_controls = {}
        self.last_start = {}
        self.clipboard_queue = queue.Queue(maxsize=1)
        self.clipboard_thread = None
        self.clipboard_owner = None
        self.copied_token = None

    def copy_results(self):
        while True:
            job, text = self.clipboard_queue.get()
            def valid():
                with self.condition:
                    return not self.shutdown and self.job is job and not job.cancelled
            if valid():
                try:
                    success, owner = copy_to_clipboard(text, valid)
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
                if success:
                    with self.condition:
                        previous, self.clipboard_owner = self.clipboard_owner, owner
                    if previous:
                        if previous.poll() is None:
                            previous.terminate()
                        try:
                            previous.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            previous.kill()
                            previous.wait()

    def publish(self, job, state, text='', **extra):
        with self.condition:
            if self.job is not job or job.cancelled:
                return
            if state == 'recording' and job.stopped.is_set():
                state = 'recognizing'
            if self.latest.get('token') == job.token and self.latest.get('state') == 'polishing' and state in ('recording', 'recognizing'):
                state = 'polishing'
            self.latest = dict(version=time.monotonic_ns(), daemon_pid=os.getpid(),
                               token=job.token, session=job.session,
                               epoch=job.epoch, state=state, text=text,
                               capture_backend=job.capture_backend,
                               provider=job.provider,
                               limit_reached=job.limit_reached,
                               truncated=job.limit_reached and bool(job.request.get('file')),
                               timings=dict(job.timing), **extra)
            if job.request.get('source') == 'pad':
                self.latest['source'] = 'pad'
            self.last_activity = time.monotonic()
            self.last_native_activity = self.last_activity
            if job.session:
                atomic_json(STATE / 'voice-inbox.json', self.latest)
            self.condition.notify_all()

    def get_backend(self, job):
        with self.backend_lock:
            if job.cancelled:
                return None
            identity = read_json(ACCOUNT / 'identity.json') if job.provider == 'original' else {}
            signature = (identity.get('uin'), identity.get('device_code'))
            changed = self.backend and (self.backend.provider != job.provider or
                      (job.provider == 'original' and signature != self.backend.identity) or
                      (job.provider == 'local' and self.backend.model != job.local_model))
            if self.backend and (self.backend.broken or self.backend.process.poll() is not None or changed):
                self.backend.close()
                self.backend = None
            if self.backend is None:
                self.backend = LocalBackend(self, job.local_model) if job.provider == 'local' else Backend(self)
            return self.backend

    def trim_backend(self):
        with self.backend_lock:
            with self.condition:
                if ((self.job and not self.job.done.is_set()) or
                        time.monotonic() - self.last_native_activity < 120):
                    return
                backend, self.backend = self.backend, None
            if backend:
                backend.close()

    def send(self, job, message):
        with self.condition:
            if self.job is not job or job.cancelled or job.done.is_set():
                return False
            message['token'] = job.token
            if job.provider != 'local':
                job.backend.send(message)
                if message['op'] == 'start':
                    job.started = True
                return True
            if message['op'] == 'start':
                job.started = True
            backend = job.backend
        # A bounded local decoder can apply backpressure. Do not hold the
        # control lock while writing PCM: Esc/focus loss must remain immediate.
        backend.send(message)
        return True

    def receive(self, backend, event):
        with self.condition:
            job = self.job
            if not job or job.backend is not backend or job.token != event.get('token') or job.cancelled or job.done.is_set():
                return
            kind = event.get('event')
            if job.provider == 'local' and job.request.get('traditional') and event.get('text'):
                try:
                    converted = subprocess.run([job.converter, '-c', 's2t.json'], input=event['text'],
                                               encoding='utf-8', capture_output=True, timeout=2)
                    if converted.returncode:
                        raise RuntimeError('OpenCC 无法转换繁体输出，请检查安装')
                    event['text'] = converted.stdout
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    self.fail(job, str(error))
                    return
            if job.provider == 'local' and len(json.dumps(event.get('text', ''), ensure_ascii=False).encode()) > 58000:
                self.fail(job, '识别结果过长，请分段输入')
                return
            if kind == 'state' and event.get('state') in (2, 3):
                job.limit_reached = bool(event.get('limit'))
                job.stop_capture()
                self.publish(job, 'recognizing', job.text)
            elif kind == 'partial':
                job.text = event.get('text', '')
                if job.text and 'first_partial_ms' not in job.timing:
                    job.timing['first_partial_ms'] = round((time.monotonic() - job.since) * 1000)
                    job.timing['partial_before_stop'] = not job.stopped.is_set()
                phase = 'recognizing' if job.stopped.is_set() else 'recording'
                self.publish(job, phase, job.text)
            elif kind == 'polishing':
                job.stop_capture()
                self.publish(job, 'polishing', job.text)
            elif kind == 'error':
                job.error = event.get('message') or '语音服务错误 {}'.format(event.get('code'))
                if job.error == 'Network request failed':
                    job.error = '语音服务连接失败'
            elif kind == 'final':
                job.stop_capture()
                text = punctuation(event.get('text', ''), job.config.get('voice_punctuation', '智能标点'))
                if job.stopped_at is not None:
                    job.timing['stop_to_final_ms'] = round((time.monotonic() - job.stopped_at) * 1000)
                silent = not text and not job.error and job.request.get('source') == 'pad'
                self.publish(job, 'final' if text else 'cancelled' if silent else 'error', text,
                             error='' if text or silent else (job.error or '没有识别到语音'),
                             reason='duration_limit' if job.limit_reached else event.get('reason'))
                job.done.set()
                # The focused input context acknowledges an accepted final
                # result with 'copy'. Discarded/stale results never copy.

    def backend_failed(self, backend):
        with self.condition:
            if self.job and self.job.backend is backend and not self.job.done.is_set():
                self.fail(self.job, '离线语音服务已退出，请重新启动语音输入' if backend.provider == 'local' else '原版语音服务已退出，请检查 voice/backend.log')

    def fail(self, job, message):
        with self.condition:
            if job.done.is_set() or job.cancelled:
                return
            self.publish(job, 'error', error=message)
            job.cancel()

    def request(self, request):
        if request.get('op') == 'release-local':
            with self.backend_lock:
                with self.condition:
                    if self.job and not self.job.done.is_set() and self.job.provider == 'local':
                        return {'ok': False, 'error': '离线语音正在录音或识别，请结束后重试'}
                    backend = self.backend if self.backend and self.backend.provider == 'local' else None
                    if backend:
                        self.backend = None
                if backend:
                    backend.close()
            return {'ok': True}
        with self.condition:
            self.last_activity = time.monotonic()
            op = request.get('op')
            if op == 'quiesce':
                if self.job and not self.job.done.is_set():
                    return {'ok': False, 'busy': True}
                self.shutdown = True
                return {'ok': True}
            if op == 'shutdown':
                if self.job and not self.job.done.is_set():
                    self.publish(self.job, 'cancelled')
                    self.job.cancel()
                self.shutdown = True
                return {'ok': True}
            if op == 'copy':
                job = self.job
                if (not job or job.token != request.get('token') or not job.session or
                        job.cancelled or not job.done.is_set() or self.latest.get('state') != 'final' or
                        not job.config.get('voice_copy_to_clipboard', True) or self.copied_token == job.token):
                    return {'ok': True, 'skipped': True}
                self.copied_token = job.token
                if self.clipboard_thread is None:
                    self.clipboard_thread = threading.Thread(target=self.copy_results, daemon=True)
                    self.clipboard_thread.start()
                try:
                    self.clipboard_queue.get_nowait()
                except queue.Empty:
                    pass
                self.clipboard_queue.put_nowait((job, self.latest.get('text', '')))
                return {'ok': True}
            if op in ('start', 'transcribe'):
                if self.shutdown:
                    return {'ok': False, 'stopping': True,
                            'error': '语音服务正在退出，请稍后重试'}
                stamp = str(request.get('token', '')).split('-', 1)
                pid = int(request.get('pid', 0))
                if len(stamp) == 2 and stamp[0] == str(pid) and stamp[1].isdigit():
                    sequence = int(stamp[1])
                    if sequence <= self.last_start.get(pid, 0):
                        return {'ok': True, 'stale': True}
                    self.last_start[pid] = sequence
                    if len(self.last_start) > 64:
                        self.last_start.pop(next(iter(self.last_start)))
                if self.job and not self.job.done.is_set():
                    if op == 'transcribe' or request.get('source') == 'pad':
                        return {'ok': False, 'error': '已有语音输入正在进行'}
                    self.job.cancel()
                if not request.get('token'):
                    raise ValueError('missing voice token')
                if request.get('file'):
                    path = Path(request['file']).resolve(strict=True)
                    if not path.is_file():
                        raise ValueError('音频文件不存在')
                    request['file'] = str(path)
                self.job = Job(self, request)
                pending = self.pending_controls.pop(self.job.token, None)
                if pending and time.monotonic() - pending[1] < 10:
                    self.publish(self.job, 'cancelled')
                    self.job.cancel()
                else:
                    self.publish(self.job, 'recording')
                    threading.Thread(target=self.job.run, daemon=True).start()
            elif op in ('stop', 'finish', 'cancel'):
                token = request.get('token')
                if token and (not self.job or token != self.job.token):
                    # Separate shortcut helpers can be scheduled out of order.
                    # Remember a release/Esc received before its start helper.
                    self.pending_controls[token] = (op, time.monotonic())
                    if len(self.pending_controls) > 64:
                        self.pending_controls.pop(next(iter(self.pending_controls)))
                    return {'ok': True, 'queued': True}
                if not self.job:
                    return {'ok': True, 'state': 'idle'}
                if not self.job.done.is_set():
                    if op == 'cancel':
                        self.publish(self.job, 'cancelled')
                        self.job.cancel()
                    else:
                        self.job.stop(op == 'finish')
            return dict(self.latest, ok=True, daemon_pid=os.getpid(), voice_protocol=2, voice_revision=REVISION,
                        native_pid=self.backend.process.pid if self.backend and self.backend.process.poll() is None else None,
                        capture_pid=self.job.capture.pid if self.job and self.job.capture and self.job.capture.poll() is None else None,
                        native_ready=bool(self.backend and not self.backend.broken and self.backend.ready.is_set() and self.backend.process.poll() is None),
                        vad=bool(self.backend and self.backend.process.poll() is None and self.backend.vad))


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        if not peer_is_self(self.connection):
            return
        job = None
        try:
            raw = self.rfile.readline(LIMIT + 1)
            if len(raw) > LIMIT:
                return
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError('invalid voice request')
            response = self.server.service.request(request)
            self.wfile.write((json.dumps(response) + '\n').encode())
            self.wfile.flush()
            if request.get('op') != 'transcribe' or not response.get('ok'):
                return
            service = self.server.service
            version = response.get('version', 0)
            with service.condition:
                job = service.job
            while True:
                with service.condition:
                    service.condition.wait_for(lambda: service.latest.get('version', 0) > version, timeout=50)
                    status = dict(service.latest)
                if status.get('token') != request['token']:
                    break
                version = status.get('version', 0)
                self.wfile.write((json.dumps(status) + '\n').encode())
                self.wfile.flush()
                if status.get('state') in ('final', 'error', 'cancelled'):
                    break
        except (OSError, ValueError) as error:
            if job and not job.done.is_set():
                with self.server.service.condition:
                    self.server.service.publish(job, 'cancelled')
                    job.cancel()
            try:
                self.wfile.write((json.dumps({'ok': False, 'error': str(error)}) + '\n').encode())
            except OSError:
                pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve():
    def terminate(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    if read_json(CONFIG).get('voice_provider') != 'local' and (DATA/'fcitx5-wetypex/runtime-transaction.json').exists():
        setup=Path(__file__).with_name('setup_runtime.py')
        subprocess.run([sys.executable,str(setup),'--activate-pending'],
                       stdout=subprocess.DEVNULL,check=True,timeout=120)
        if (DATA/'fcitx5-wetypex/runtime-transaction.json').exists():
            raise RuntimeError('输入法更新尚未恢复，请稍后重试')
    VOICE.mkdir(mode=0o700, parents=True, exist_ok=True)
    VOICE.chmod(0o700)
    with (VOICE / 'daemon.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with Server(ADDRESS, Handler) as server:
            service = server.service = Service()
            server.timeout = .25
            atomic_json(VOICE / 'control.json', dict(version=1, voice_protocol=2, voice_revision=REVISION, address=ADDRESS[1:], pid=os.getpid()))
            try:
                while True:
                    server.handle_request()
                    service = server.service
                    with service.condition:
                        if service.clipboard_owner and service.clipboard_owner.poll() is not None:
                            service.clipboard_owner = None
                        job = service.job
                        if job and not job.done.is_set() and job.pid:
                            try:
                                os.kill(job.pid, 0)
                            except ProcessLookupError:
                                service.publish(job, 'cancelled')
                                job.cancel()
                        active = bool(job and not job.done.is_set())
                    service.trim_backend()
                    if service.shutdown or (not active and time.monotonic() - service.last_activity > 600):
                        break
            finally:
                server.server_close()
                try:
                    (VOICE / 'control.json').unlink()
                except FileNotFoundError:
                    pass
                if service.job:
                    if not service.job.done.is_set():
                        service.publish(service.job, 'cancelled')
                    service.job.cancel()
                if service.backend:
                    service.backend.close()
                if service.clipboard_owner:
                    if service.clipboard_owner.poll() is None:
                        service.clipboard_owner.terminate()
                    try:
                        service.clipboard_owner.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        service.clipboard_owner.kill()
                        service.clipboard_owner.wait()


def connect(deadline, legacy_control=False, require_namespace=False):
    launched = None
    while time.monotonic() < deadline:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.connect(ADDRESS)
            if not peer_is_self(connection):
                raise RuntimeError('语音服务身份不匹配')
            connection.settimeout(55)
            metadata = read_json(VOICE / 'control.json')
            peer_pid = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
            # Sibling Flatpak instances cannot see each other's PIDs and get
            # zero from SO_PEERCRED. Status/control can cross that boundary,
            # while audio jobs need a controller in their own PID namespace so
            # owner-exit monitoring and sandbox lifetimes remain valid.
            if peer_pid and metadata.get('pid') != peer_pid:
                connection.close()
                time.sleep(.05)
                continue
            foreign_namespace = require_namespace and peer_pid == 0
            if not legacy_control and (foreign_namespace or metadata.get('voice_protocol') != 2 or metadata.get('voice_revision') != REVISION):
                # Never send audio/start to a pre-local-mode daemon: it would
                # ignore the provider setting and could start online ASR.
                connection.sendall(b'{"op":"status"}\n')
                report = json.loads(connection.makefile('rb').readline(LIMIT))
                connection.close()
                if report.get('state') in ('recording', 'recognizing', 'polishing'):
                    if foreign_namespace:
                        raise RuntimeError('另一个会话正在使用语音服务，请结束后重试')
                    raise RuntimeError('升级后的语音组件需要重新加载，请结束当前语音输入后重试')
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as old:
                    old.settimeout(3)
                    old.connect(ADDRESS)
                    if not peer_is_self(old):
                        raise RuntimeError('语音服务身份不匹配')
                    old.sendall(b'{"op":"shutdown"}\n')
                    old.recv(4096)
                time.sleep(.1)
                continue
            return connection
        except (ConnectionRefusedError, FileNotFoundError):
            connection.close()
            if launched is None or launched.poll() is not None:
                VOICE.mkdir(mode=0o700, parents=True, exist_ok=True)
                with (VOICE / 'daemon.log').open('wb') as log:
                    launched = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'serve'],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=log, start_new_session=True, close_fds=True)
            time.sleep(.05)
    raise RuntimeError('无法启动语音服务')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('start', 'stop', 'finish', 'cancel', 'copy', 'status', 'serve', 'transcribe', 'shutdown', 'quiesce', 'model'))
    parser.add_argument('args', nargs='*')
    parser.add_argument('--realtime', action='store_true')
    parser.add_argument('--verbose', action='store_true')
    parser.add_argument('--traditional', action='store_true')
    parser.add_argument('--archive')
    parser.add_argument('--model', help='local voice model ID (see model list)')
    parser.add_argument('--accept-upstream-license', action='store_true')
    options = parser.parse_args()
    if options.model and options.command not in ('model', 'transcribe'):
        parser.error('--model is supported by model and transcribe')
    if options.command == 'model':
        import local_voice
        if options.args and options.args[0] in ('install', 'remove'):
            # Releasing an idle local decoder permits model replacement and
            # removal without disrupting online dictation or paired devices.
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(5)
            try:
                connection.connect(ADDRESS)
                if not peer_is_self(connection):
                    raise RuntimeError('语音服务身份不匹配')
                connection.sendall(b'{"op":"release-local"}\n')
                reply = json.loads(connection.makefile('rb').readline(LIMIT))
                if not reply.get('ok'):
                    raise RuntimeError(reply.get('error', '离线模型正在使用'))
            except (FileNotFoundError, ConnectionRefusedError):
                pass
            finally:
                connection.close()
        result = local_voice.command(options.args, options.archive, options.accept_upstream_license, options.model)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if options.command == 'serve':
        serve()
        return 0
    request = dict(op=options.command)
    if options.command == 'start':
        args = options.args
        request.update(session=int(args[0]) if args else 0,
                       epoch=int(args[1]) if len(args) > 1 else 0,
                       token=args[2] if len(args) > 2 else uuid.uuid4().hex,
                       traditional=options.traditional or (len(args) > 3 and args[3] == '1'), pid=os.getppid())
        if os.environ.get('WETYPE_VOICE_SOURCE') == 'pad':
            request['source'] = 'pad'
        stamp = request['token'].split('-', 1)
        if request['session'] and len(stamp) == 2 and all(part.isdigit() for part in stamp):
            # A helper can be reparented before Python starts. The input
            # method's token still identifies its actual owner process.
            request['pid'] = int(stamp[0])
    elif options.command == 'transcribe':
        if not options.args:
            parser.error('transcribe requires an audio file')
        request.update(file=str(Path(options.args[0]).resolve()), token=uuid.uuid4().hex,
                       pid=os.getpid(), realtime=options.realtime, traditional=options.traditional)
    elif options.args:
        request['token'] = options.args[0]
    if options.model and options.command == 'transcribe':
        request.update(provider='local', model=options.model)
    legacy_control = options.command in ('stop', 'finish', 'cancel', 'shutdown', 'quiesce')
    starts_audio = options.command in ('start', 'transcribe')
    deadline = time.monotonic() + 10
    while True:
        try:
            connection = connect(deadline, legacy_control, starts_audio)
        except (OSError, RuntimeError) as error:
            if options.command == 'start' and request['session']:
                atomic_json(STATE / 'voice-inbox.json', dict(request, version=time.monotonic_ns(),
                                                            state='error', text='', error=str(error)))
            raise
        with connection, connection.makefile('rb') as stream:
            connection.sendall((json.dumps(request) + '\n').encode())
            for raw in stream:
                event = json.loads(raw)
                # This reply is sent before the daemon accepts an audio job.
                if starts_audio and event.get('stopping') and time.monotonic() < deadline:
                    break
                if options.command != 'transcribe' or not event.get('ok', True):
                    print(json.dumps(event, ensure_ascii=False))
                    return 0 if event.get('ok') else 1
                if options.verbose:
                    print(json.dumps(event, ensure_ascii=False), file=sys.stderr)
                if event.get('state') in ('final', 'error', 'cancelled'):
                    result = dict(event, ok=event['state'] == 'final')
                    if result.get('truncated'):
                        print('已达到本地语音十分钟上限，文件只转写了前十分钟。', file=sys.stderr)
                    print(json.dumps(result, ensure_ascii=False))
                    return 0 if result['ok'] else 1
            else:
                return 1
        time.sleep(.05)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False))
        raise SystemExit(1)
