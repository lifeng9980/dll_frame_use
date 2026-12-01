"""One Windows real-station mutex, owned by one stable process-lifetime thread.

Import/construction is inert. Device workers reserve before opening; the OS owner
never calls the SDK or the GUI. Unknown releases stay pinned until process exit.
RAW replay and analysis do not use this module's real-station reservations.
"""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes
import os
from queue import Queue
from threading import Event, Lock, Thread
from uuid import uuid4

MUTEX_NAME = 'Global\\IRWorkbench.V5.RealStation.v1'


class OwnershipError(RuntimeError):
    """The real station cannot be controlled with confirmed OS ownership."""


class OwnershipBusy(OwnershipError):
    """Another V5 station session owns the real station on this computer."""


class _WindowsMutex:
    def __init__(self, name):
        if os.name != 'nt':
            raise OwnershipError('Real-station ownership requires the Windows named mutex backend')
        self.api = ct.WinDLL('kernel32', use_last_error=True)
        self.api.CreateMutexW.argtypes = (ct.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        self.api.CreateMutexW.restype = wintypes.HANDLE
        self.api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self.api.WaitForSingleObject.restype = wintypes.DWORD
        self.api.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        self.api.ReleaseMutex.restype = wintypes.BOOL
        self.api.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.api.CloseHandle.restype = wintypes.BOOL
        self.handle = self.api.CreateMutexW(None, False, name)
        if not self.handle:
            raise OwnershipError(f'Cannot create the real-station mutex: {ct.WinError(ct.get_last_error())}')
        result = self.api.WaitForSingleObject(self.handle, 0)
        # WAIT_ABANDONED grants ownership too. No telemetry/device state is inherited.
        if result not in (0, 0x80):
            error = ct.get_last_error()
            self.api.CloseHandle(self.handle)
            self.handle = None
            if result == 0x102:
                raise OwnershipBusy('The real station is owned by another V5 process; offline work remains available')
            raise OwnershipError(f'Cannot acquire the real-station mutex: {ct.WinError(error)}')

    def release(self):
        if not self.api.ReleaseMutex(self.handle):
            # Keep the handle alive on a release failure; never claim handoff.
            raise OwnershipError(f'Cannot release the real-station mutex: {ct.WinError(ct.get_last_error())}')
        self.api.CloseHandle(self.handle)
        self.handle = None


class MutexBroker:
    """Lazy stable owner. Only the broker thread touches the Windows mutex.

    `name` exists for isolated native-mutex tests. Application composition uses the
    default broker/name; never derive names from station IDs, paths, PID or devices.
    The daemon intentionally lives until process termination, including unknown pins.
    """
    def __init__(self, *, name=MUTEX_NAME):
        self._name = name
        self._queue = Queue()
        self._start_lock = Lock()
        self._thread = None
        self._mutex = self._scope = None
        self._leases = {}
        self._engaged = self._ending = False

    def request(self, operation, *args):
        with self._start_lock:
            if self._thread is None:
                self._thread = Thread(target=self._run, name='V5-station-mutex-owner', daemon=True)
                self._thread.start()
        done, result = Event(), []
        self._queue.put((operation, args, done, result))
        # The owner performs a zero-time OS wait. A queue delay is not a failed
        # acquisition: returning early would leave a late orphan reservation.
        # Await the definite result; the owner catches operation failures and lives
        # until process termination. No SDK call can run before this resolves.
        done.wait()
        success, value = result[0]
        if not success:
            raise value
        return value

    def _run(self):
        while True:
            operation, args, done, result = self._queue.get()
            try:
                value = self._dispatch(operation, *args)
            except BaseException as error:
                # Do not abandon a held OS mutex if an operation fails.
                result.append((False, error))
            else:
                result.append((True, value))
            finally:
                done.set()

    def _dispatch(self, operation, scope, *args):
        if operation == 'reserve':
            token, resource = args
            if self._scope is not None and self._scope != scope:
                raise OwnershipBusy('Another station session in this V5 process owns the real station')
            if self._scope == scope and (self._ending or any(v[0] == 'unknown' for v in self._leases.values())):
                raise OwnershipError('Real-station release is pending or unknown; new real IO is refused')
            if self._scope is None:
                mutex = _WindowsMutex(self._name)
                self._mutex, self._scope = mutex, scope
                self._engaged = self._ending = False
            self._leases[token] = ('pending', resource, '')
        elif operation == 'settle' and scope == self._scope:
            token, state, reason = args
            old = self._leases.get(token)
            if old is not None:
                if old[0] == 'unknown':
                    # Once uncertain, ordinary callbacks cannot silently unpin it.
                    if state != 'unknown':
                        raise OwnershipError('Unknown resource release remains pinned until process exit')
                elif state == 'failed':
                    if old[0] != 'pending':
                        raise OwnershipError('An open resource cannot be retired as a failed open')
                    del self._leases[token]
                elif state == 'released':
                    if old[0] != 'live':
                        raise OwnershipError('Only a confirmed live resource can be released')
                    del self._leases[token]
                else:
                    self._leases[token] = (state, old[1], reason)
                    self._engaged = True
            self._release_if_complete()
        elif operation == 'finish' and scope == self._scope:
            self._ending = True
            self._release_if_complete()
        elif operation == 'snapshot':
            values = list(self._leases.values()) if scope == self._scope else []
            return dict(pending=sum(v[0] == 'pending' for v in values),
                        live=sum(v[0] == 'live' for v in values),
                        unknown=sum(v[0] == 'unknown' for v in values),
                        held=scope == self._scope,
                        reasons=tuple(v[2] for v in values if v[0] == 'unknown'))

    def _release_if_complete(self):
        if not self._leases and (self._ending or not self._engaged):
            self._mutex.release()
            self._scope = self._mutex = None
            self._engaged = self._ending = False


def signed_open_failure(error, sdk):
    """Only the frozen SDK's signed open failure is a zero-resource result."""
    binding = getattr(sdk, 'binding', None)
    error_type = getattr(binding, 'SdkCallError', ())
    return (isinstance(error, error_type) and getattr(error, 'status', 0) != 0
            and getattr(error, 'function', None) in ('IR_OpenDevice', 'IR_OpenFrames'))


def uncertain_close(error, sdk):
    """Consumed IO_ERROR is still an unconfirmed driver release, never retry it.

    BUSY/BAD_ARGUMENT keep their live handle. INVALID_HANDLE can retire a local
    handle here because the V5 wrappers serialize every handle on its owner thread.
    """
    if isinstance(error, BaseExceptionGroup):
        return any(uncertain_close(child, sdk) for child in error.exceptions)
    binding = getattr(sdk, 'binding', None)
    error_type = getattr(binding, 'SdkCallError', ())
    safe = tuple(getattr(binding, name, object()) for name in
                 ('IR_BUSY', 'IR_BAD_ARGUMENT', 'IR_INVALID_HANDLE'))
    return not isinstance(error, error_type) or getattr(error, 'status', None) not in safe


_DEFAULT_BROKER = MutexBroker()


class Reservation:
    def __init__(self, broker, scope, token):
        self._broker, self._scope, self._token = broker, scope, token

    def _settle(self, state, reason=''):
        return self._broker.request('settle', self._scope, self._token, state, reason)

    def opened(self):
        self._settle('live')

    def failed(self):
        """Only an open that is contractually known to have produced no resource."""
        self._settle('failed')

    def released(self):
        self._settle('released')

    def unknown(self, reason):
        self._settle('unknown', str(reason))


class StationOwnership:
    """Shared by instrument/detector and capture workers for one station session."""
    def __init__(self, *, broker=None):
        self._broker = broker or _DEFAULT_BROKER
        self._id = uuid4().hex
        self._lock = Lock()
        self._started = self._ended = False

    def reserve(self, resource):
        with self._lock:
            if self._ended:
                raise OwnershipError('The station session has ended')
            token = uuid4().hex
            self._broker.request('reserve', self._id, token, str(resource))
            self._started = True
            return Reservation(self._broker, self._id, token)

    def finish(self):
        with self._lock:
            self._ended = True
            if self._started:
                self._broker.request('finish', self._id)

    def snapshot(self):
        with self._lock:
            if not self._started:
                return dict(pending=0, live=0, unknown=0, held=False, reasons=())
            return self._broker.request('snapshot', self._id)
