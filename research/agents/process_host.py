"""Small independent supervisor for actual commands; survives agent exits."""
from __future__ import annotations
import fcntl
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import time
import uuid

# Executed by absolute path so it also works in isolated branch workspaces.
from processes import (atomic_json, read_json, configuration_record, binding_matches,
    record_binding, file_contents_equal, file_metadata, workspace_inventory)
import psutil

# This supervisor is launched by absolute filename from a task workspace.
# Resolve the shared checkout policy from its installation, not task files.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from research.execution.repository import task_environment


def execute_child(folder):
    request = read_json(folder / 'request.json')
    state=read_json(folder/'state.json')
    if (not state.get('launch_committed') or not binding_matches(request,state)):
        raise RuntimeError('Child launch does not match the committed request')
    for relative,reference in (request.get('source_references') or {}).items():
        source=Path(request['workspace'])/relative
        if not file_contents_equal(source,reference['snapshot_path']):
            raise RuntimeError('Command source/configuration changed before execution: '+relative)
        if source.suffix=='.py':
            # Timestamp/size based bytecode can otherwise execute old helper
            # code after a same-second, same-size method correction. These are
            # derived interpreter caches, not retained scientific artifacts.
            cache=source.parent/'__pycache__'
            if cache.is_dir() and not cache.is_symlink():
                for bytecode in cache.glob(source.stem+'.*.pyc'):
                    if not bytecode.is_symlink(): bytecode.unlink(missing_ok=True)
    os.chdir(request['cwd'])
    # Repository credentials belong to the worker's checkout step. Detached
    # tasks do not inherit its Git helpers, SSH agent or registry location.
    env = task_environment({
        'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ.get('PATH', ''),
        'PYTHONUNBUFFERED': '1', 'MPLBACKEND': 'Agg',
        **{str(k): str(v) for k, v in request['env'].items()}})
    atomic_json(folder / 'identity.json', {'pid': os.getpid(), 'process_created': psutil.Process().create_time(),
        'launch_id':state['launch_id'],**record_binding(request),
        'resolved_executable': shutil.which(request['command'][0], path=env['PATH']), 'python_environment': sys.executable})
    os.execvpe(request['command'][0], request['command'], env)


def process_group_exists(process_group_id):
    """Return whether a live process remains in the command's owned group.

    ``killpg(pgid, 0)`` also succeeds for groups containing only zombies.
    Those processes cannot write more output and no signal can make them exit,
    so waiting for the group would leave the durable receipt nonterminal.
    """
    process_group_id = int(process_group_id)
    for process in psutil.process_iter():
        try:
            if os.getpgid(process.pid) != process_group_id:
                continue
        except (ProcessLookupError, psutil.NoSuchProcess):
            continue
        except (PermissionError, psutil.AccessDenied):
            # We cannot safely conclude that an inaccessible member is gone.
            return True
        try:
            if process.status() != psutil.STATUS_ZOMBIE:
                return True
        except (ProcessLookupError, psutil.NoSuchProcess):
            continue
        except psutil.AccessDenied:
            return True
    return False


def _owned_group_members(process_group_id, started_at=None):
    """Return live non-zombie members that belong to our launched command group."""
    members = []
    for process in psutil.process_iter():
        try:
            if os.getpgid(process.pid) != int(process_group_id):
                continue
            if process.status() == psutil.STATUS_ZOMBIE:
                continue
            if started_at is not None and process.create_time() + 1.0 < float(started_at):
                continue
            members.append(process)
        except (ProcessLookupError, psutil.NoSuchProcess, PermissionError, psutil.AccessDenied):
            continue
    return members


def signal_owned_group(process_group_id, signum, started_at=None):
    """Signal a command group only while an owned live member proves it is ours."""
    if not process_group_id:
        return False
    try:
        group_id = int(process_group_id)
    except (TypeError, ValueError):
        return False
    if not _owned_group_members(group_id, started_at):
        return False
    try:
        os.killpg(group_id, signum)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def stop_owned_group(process, started_at=None, grace_seconds=3.0):
    """Stop the owned command group after control-folder loss or interruption."""
    group_id = process.pid
    for signum in (signal.SIGCONT, signal.SIGTERM):
        signal_owned_group(group_id, signum, started_at)
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        process.poll()
        if process.poll() is not None and not process_group_exists(group_id):
            return True
        time.sleep(.05)
    signal_owned_group(group_id, signal.SIGKILL, started_at)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        process.poll()
        if process.poll() is not None and not process_group_exists(group_id):
            return True
        time.sleep(.05)
    process.poll()
    return process.poll() is not None and not process_group_exists(group_id)


def _control_folder_present(folder):
    return folder.is_dir() and (folder / 'request.json').is_file()


def supervise(folder):
    interrupted = False
    previous_handlers = {}

    def remember_interrupt(signum, frame):
        nonlocal interrupted
        interrupted = True

    with (folder / 'supervisor.lease').open('a') as lease:
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        prior=read_json(folder/'state.json')
        if (folder / 'identity.json').exists() or prior.get('launch_committed') or prior.get('status') in ('completed', 'failed', 'cancelled'):
            return
        request = read_json(folder / 'request.json')
        if (request.get('record_version')!=2 or request.get('configuration')!=configuration_record(request)):
            raise RuntimeError('Launch request configuration changed')
        for name in ('SIGTERM', 'SIGINT', 'SIGHUP'):
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                previous_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, remember_interrupt)
            except (ValueError, OSError):
                pass
        try:
            # Committing before Popen closes the crash window that otherwise lets
            # another supervisor launch a second command while its identity is late.
            state = {'status': 'starting', 'host_pid': os.getpid(), 'host_created': psutil.Process().create_time(),
                'started_at': time.time(),'launch_committed':True,'launch_id':str(uuid.uuid4()),
                **record_binding(request)}
            atomic_json(folder / 'state.json', state)
            with (folder / 'stdout.log').open('ab') as stdout, (folder / 'stderr.log').open('ab') as stderr:
                process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(folder), '--child'],
                                           cwd=request['cwd'], stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                           start_new_session=True, close_fds=True)
                state.update(status='running', process_group_id=process.pid)
                atomic_json(folder / 'state.json', state)
                cancelled_at = None
                timed_out = False
                # The command owns its process group. A shell or script may exit
                # while a descendant is still writing to the task workspace, so
                # keep this receipt nonterminal until the complete group is gone.
                while process.poll() is None or process_group_exists(process.pid):
                    if not _control_folder_present(folder):
                        # The owning control record is gone; stop our command group
                        # and exit without recreating or writing into the folder.
                        stop_owned_group(process, state.get('started_at'))
                        return
                    cancel = interrupted or (folder / 'cancel.json').exists()
                    timed_out = bool(request.get('timeout') and time.time() - state['started_at'] >= float(request['timeout']))
                    if cancel or timed_out:
                        if cancelled_at is None:
                            cancelled_at = time.monotonic()
                            signal_owned_group(process.pid, signal.SIGCONT, state.get('started_at'))
                            signal_owned_group(process.pid, signal.SIGTERM, state.get('started_at'))
                        elif time.monotonic() - cancelled_at >= 3:
                            signal_owned_group(process.pid, signal.SIGKILL, state.get('started_at'))
                    time.sleep(.1)
                if not _control_folder_present(folder):
                    return
                cancelled = interrupted or (folder / 'cancel.json').exists()
                state.update(status='cancelled' if cancelled else ('completed' if process.returncode == 0 else 'failed'),
                             exit_code=process.returncode, finished_at=time.time(), elapsed_seconds=time.time() - state['started_at'])
                if timed_out:
                    state.update(status='failed', error='Configured process timeout exceeded')
                elif interrupted:
                    state.update(error='Supervisor interrupted; owned process group was stopped')
                artifacts=[]
                artifact_errors=[]
                workspace=Path(request['workspace'])
                before=request.get('workspace_inventory') or {}
                for relative,metadata in workspace_inventory(workspace).items():
                    if before.get(relative)==metadata: continue
                    if not _control_folder_present(folder): return
                    path=workspace/relative
                    # Preserve original observations outside the editable working
                    # file. A later scientific code/result edit does not erase the
                    # evidence that actually belonged to this completed launch.
                    snapshot=folder/'artifacts'/relative
                    snapshot.parent.mkdir(parents=True,exist_ok=True)
                    try:
                        shutil.copy2(path,snapshot)
                        with snapshot.open('rb') as handle: os.fsync(handle.fileno())
                    except OSError as exc:
                        # A separately executing job/editor can change a working
                        # file during capture. Preserve the command's observed
                        # outcome and the exact capture failure without claiming
                        # complete evidence or leaving an unknown live launch.
                        artifact_errors.append({'relative_path':relative,'error':str(exc)})
                        continue
                    artifacts.append({'path':str(snapshot),'original_path':str(path),
                        'relative_path':relative,'artifact_id':str(uuid.uuid4()),
                        'metadata':file_metadata(snapshot),**metadata})
                if not _control_folder_present(folder):
                    return
                for stream in ('stdout','stderr'):
                    path=folder/(stream+'.log')
                    artifacts.append({'path':str(path),'stream':stream,'artifact_id':str(uuid.uuid4()),
                        'metadata':file_metadata(path)})
                # Publish immutable observations before marking executor terminal.
                atomic_json(folder/'completion.json',{**state,'artifacts':artifacts,
                    'artifact_errors':artifact_errors})
                atomic_json(folder / 'state.json', state)
        finally:
            for signum, handler in previous_handlers.items():
                try:
                    signal.signal(signum, handler)
                except (ValueError, OSError):
                    pass


if __name__ == '__main__':
    target = Path(sys.argv[1]).resolve()
    if '--child' in sys.argv:
        execute_child(target)
    else:
        supervise(target)
