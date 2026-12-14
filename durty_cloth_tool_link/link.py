# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Schmid Software Solutions (https://schmid-software.de)
"""The add-on's link to Durty Cloth Tool: connection, sign-in, live preview, texture checks, model pushes, the
textures and models Durty Cloth Tool sends ("Edit in connected app") and the linked cloth's picture.

``LinkController.poll`` runs on Blender's main thread from a ``bpy.app.timers`` timer and drives the dct_link
session; session callbacks run inside that call. Network calls to gta.clothing (sign-in, renewing it, sign-in
assertions, sign-out) run as dct_link tasks on worker threads that never touch Blender; the timer only checks
whether they finished.

Texts for the user are :class:`strings.Msg` values (a key and its fields); the panels render them in Blender's
language. Nothing in this module imports Blender. The Blender side passes in where to keep files, how to read
an image, how to export a model and how to open what Durty Cloth Tool sends (:class:`DocumentHost`), so the flows
can be tested against a fake Durty Cloth Tool without Blender.
"""

from __future__ import annotations

import collections
import errno
import hashlib
import math
import os
import pathlib
import shutil
import stat
import tempfile
import time
import traceback
from typing import Any, Callable, Deque, Dict, List, NamedTuple, Optional, Protocol, Sequence, Set

from . import bundle, garment_add, garment_fit, settings
from .dct_link import auth, protocol, tokens
from .dct_link import fit as dct_fit
from .dct_link.session import (
    AUTHENTICATING,
    HELLO,
    IDLE,
    READY,
    SIGNING_IN,
    STOPPED,
    WAITING,
    HostOpenModel,
    HostOpenTexture,
    LinkError,
    LinkSession,
    LiveSurface,
    ModelBundle,
    PluginInfo,
    Request,
    SignInPrompt,
    SkeletonTemplate,
    Thumbnail,
)
from .pixels import Conversion, StreamBuffers, limit_rects
from .strings import Msg, UserError, english, msg


class Notice(NamedTuple):
    """A message for the panels. ``level`` is ``INFO``, ``WARNING`` or ``ERROR``."""

    level: str
    message: Msg

    @property
    def text(self) -> str:
        """The English text (logs and tests); the panels render :attr:`message` in Blender's language."""
        return english(self.message)


def _error_notice(code: Optional[str]) -> Notice:
    return Notice("ERROR", settings.describe_error(code))


def _detail(exc: BaseException) -> Any:
    """What went wrong, for a message field: the user's message, or the error itself (logged to the console)."""
    if isinstance(exc, UserError):
        return exc.message
    if path_too_long(exc):
        return msg("notice.path-too-long")
    if isinstance(exc, OSError):
        return str(exc.strerror or exc)
    traceback.print_exception(type(exc), exc, exc.__traceback__)
    return f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------------------------------
# Sign-in shared by the session and the Sign In buttons
# --------------------------------------------------------------------------------------------------


class _Finished:
    """A task that is already done (the dct_link task shape: ``poll``, ``result``, ``cancel``)."""

    def __init__(self, value: Any = None, error: Optional[BaseException] = None) -> None:
        self._value, self._error = value, error

    def poll(self) -> bool:
        return True

    def result(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._value

    def cancel(self) -> None:
        pass


class _RememberFlow:
    """Wraps a device sign-in task so the flow it returns becomes the shared one."""

    def __init__(self, task: Any, source: "TokenSource") -> None:
        self._task, self._source = task, source

    def poll(self) -> bool:
        done = self._task.poll()
        if done and self._source.flow is None:
            try:
                self._source.flow = self._task.result()
            except Exception:  # noqa: BLE001 - the error reaches whoever calls result()
                pass
        return done

    def result(self) -> Any:
        return self._task.result()

    def cancel(self) -> None:
        self._task.cancel()


class _Waiter:
    """One caller's view of the device sign-in that is being started. The session and the Sign In button can wait
    for the same start, so there is only ever one code; cancelling one view leaves the start running for the other
    (Cancel in the panel ends it through :meth:`TokenSource.cancel`)."""

    def __init__(self, task: _RememberFlow) -> None:
        self._task = task

    def poll(self) -> bool:
        return self._task.poll()

    def result(self) -> Any:
        return self._task.result()

    def cancel(self) -> None:
        pass


class TokenSource:
    """The session's token source: :class:`dct_link.auth.LinkAuth` plus one shared device sign-in and Blender's
    "Allow Online Access" switch.

    For every connection the session asks for a sign-in assertion bound to DCT's challenge; access and refresh
    tokens never go to DCT. Without a sign-in the session starts a device sign-in (and asks DCT to approve it),
    and the Sign In button starts one too. Sharing the flow means there is only one code: the one the browser
    shows is the one DCT is asked to approve. The ``begin_*`` forms return tasks that run on dct_link's worker
    threads, so the Blender timer never waits for the network. With online access off nothing is sent.
    """

    def __init__(self, link_auth: auth.LinkAuth, online: Callable[[], bool],
                 device_name: Callable[[], Optional[str]] = lambda: None) -> None:
        self.auth = link_auth
        self.online = online
        self.device_name = device_name
        self.flow: Optional[auth.DeviceFlow] = None
        self._starting: Optional[_RememberFlow] = None

    @property
    def signed_out_by_user(self) -> bool:
        return self.auth.signed_out_by_user

    def allow_sign_in(self) -> None:
        self.auth.allow_sign_in()

    def invalidate_access_token(self) -> None:
        self.auth.invalidate_access_token()

    def active_flow(self) -> Optional[auth.DeviceFlow]:
        flow = self.flow
        if flow is None or flow.cancelled or flow.access_token is not None:
            return None
        if flow.expires_at <= self.auth._clock():
            return None
        return flow

    def _offline(self) -> auth.AuthError:
        return auth.AuthError("offline", "online access is off")

    def begin_mint_assertion(self, nonce: str) -> Any:
        if not self.online():
            return _Finished(error=self._offline()) if self.auth.signed_in else _Finished(None)
        return self.auth.begin_mint_assertion(nonce)

    def mint_assertion(self, nonce: str) -> Optional[str]:  # the blocking form; the session prefers begin_*
        if not self.online():
            if self.auth.signed_in:
                raise self._offline()
            return None
        return self.auth.mint_assertion(nonce)

    def begin_device_sign_in(self) -> Any:
        if not self.online():
            return _Finished(error=self._offline())
        flow = self.active_flow()
        if flow is not None:
            return _Finished(flow)
        starting = self._starting
        if starting is not None and starting.poll():  # finished: a flow it brought is the shared one now
            self._starting = starting = None
            flow = self.active_flow()
            if flow is not None:
                return _Finished(flow)
        if starting is None:  # nothing on its way: start one
            self.flow = None
            # The computer name is shown on the approval page; the preference may have changed since start-up.
            self.auth.info = self.auth.info._replace(device_name=self.device_name() or None)
            starting = self._starting = _RememberFlow(self.auth.begin_device_sign_in(), self)
        return _Waiter(starting)

    def start_device_sign_in(self) -> auth.DeviceFlow:  # the blocking form; the session prefers begin_*
        if not self.online():
            raise self._offline()
        flow = self.active_flow()
        if flow is None:
            self.auth.info = self.auth.info._replace(device_name=self.device_name() or None)
            flow = self.flow = self.auth.start_device_sign_in()
        return flow

    def cancel(self) -> None:
        if self._starting is not None:
            self._starting.cancel()
            self._starting = None
        if self.flow is not None:
            self.flow.cancel()
        self.flow = None


# --------------------------------------------------------------------------------------------------
# Texture streaming
# --------------------------------------------------------------------------------------------------


class ImageSource(Protocol):
    """What the stream needs from the Blender image (see ``host.BlenderImageSource``)."""

    def problem(self) -> Optional[Msg]: ...  # why the image can no longer be streamed

    def is_dirty(self) -> bool: ...  # whether the image may differ from what was read before

    def stroke_active(self) -> bool: ...  # whether a paint stroke is in progress right now

    def strokes_known(self) -> bool: ...  # whether stroke_active can tell at all (False: wait for quiet moments)

    def read_into(self, buffer: Any) -> None: ...  # fills a float32 buffer in Blender's layout


class _PixelSource:
    """The pixel source handed to the session. It lets go of the buffers when the stream ends, so they are freed
    even while the session still holds the surface (until DCT confirms the close)."""

    def __init__(self, buffers: StreamBuffers) -> None:
        self.buffers: Optional[StreamBuffers] = buffers

    def __call__(self, x: int, y: int, w: int, h: int) -> bytes:
        buffers = self.buffers
        if buffers is None:
            raise ValueError("the live texture was stopped")
        return buffers.pixels(x, y, w, h)

    def release(self) -> None:
        buffers, self.buffers = self.buffers, None
        if buffers is not None:
            buffers.release()


class TextureStream:
    """The live preview: streams one Blender image into a live texture on the cloth focused in DCT.

    Captures never run during a paint stroke; the image is captured once the stroke ends. A capture reads the
    image in one step and then works through it a few tiles at a time, a few milliseconds per timer step.
    Without strokes the image is checked now and then (only while Blender marks it changed), less and less often
    while nothing changes. While paused nothing is captured; resuming captures everything changed meanwhile.
    """

    STEP_BUDGET = 0.006
    AFTER_CHANGE = 0.5
    AFTER_CHANGE_UNSEEN = 1.5  # when strokes cannot be seen, captures keep further apart while the image changes
    IDLE_FIRST = 1.0
    IDLE_MAX = 30.0
    READ_SHARE = 20.0  # an idle check reads the image for at most one twentieth of the time
    #: Changed areas marked per timer step; more are merged so a busy image does not flood DCT with frames.
    RECTS_PER_STEP = 4
    #: How long a result such as "Live preview stopped." stays in the panel (warnings and errors stay).
    INFO_SECONDS = 30.0

    def __init__(self, controller: "LinkController") -> None:
        self.controller = controller
        self.source: Optional[ImageSource] = None
        self.buffers: Optional[StreamBuffers] = None
        self._pixel_source: Optional[_PixelSource] = None
        self.surface: Optional[LiveSurface] = None
        self.opening: Optional[Request] = None
        self.target: Optional[str] = None
        self.document: Optional[str] = None
        #: The cloth and variation the image is bound to (an image opened from Durty Cloth Tool), sent with every
        #: live.open so the image stays linked to its cloth; ``None`` follows the selection in Durty Cloth Tool.
        self.binding: Optional[Dict[str, str]] = None
        self.width = 0
        self.height = 0
        #: Why the image's colours may arrive changed (its colour space), shown while the preview runs.
        self.warning: Optional[Msg] = None
        self.live_state: Optional[str] = None
        self._status: Optional[Notice] = None
        self.status_at = 0.0
        self.saving = False
        self.paused = False
        #: Changes are on the ped that the project does not have yet.
        self.unsaved = False
        #: Durty Cloth Tool's texture checks for the running preview (``None``: not checked yet).
        self.findings: Optional[List[Dict[str, Any]]] = None
        self.checking = False
        self.checks_problem: Optional[Msg] = None
        self.next_check = 0.0
        self.quiet_checks = 0
        self._first_capture = False
        self._stroke_seen = False
        self._changes = 0
        self._force = False
        self._check_request: Optional[Request] = None

    @property
    def active(self) -> bool:
        return self.buffers is not None

    @property
    def is_open(self) -> bool:
        return self.surface is not None and not self.surface.closed

    @property
    def reading(self) -> bool:
        """The first capture is still being worked through (nothing has reached the ped yet)."""
        return self.active and self._first_capture

    @property
    def progress(self) -> Optional[float]:
        """How far the first capture got (0 to 1) while it runs, otherwise ``None``."""
        if self.buffers is None or not self._first_capture:
            return None
        return self.buffers.progress

    def start(self, source: ImageSource, target: str, width: int, height: int,
              conversion: Conversion = Conversion(), *, document: Optional[str] = None,
              warning: Optional[Msg] = None, binding: Optional[Dict[str, str]] = None) -> None:
        """Opens a live texture for ``target`` on the cloth ``binding`` names, or on the item focused in DCT without
        one. Raises :class:`strings.UserError` when that is not possible now."""
        session = self.controller.ready_session()
        problem = settings.check_stream_size(width, height) or self.controller.feature_problem(settings.FEATURE_LIVE_TEXTURE)
        if problem:
            raise UserError(problem)
        if target not in protocol.LIVE_TARGETS:
            raise ValueError(f"unknown map {target!r}")
        self.stop()
        buffers = StreamBuffers(width, height, source.read_into, conversion)
        pixel_source = _PixelSource(buffers)
        try:
            buffers.begin(full=True)  # converted over the next timer steps; the first frame waits for it
            request = session.open_live(target, width, height, binding=binding, document=document,
                                        pixel_source=pixel_source)
        except BaseException:
            pixel_source.release()
            raise
        self.source, self.buffers, self.target, self.document = source, buffers, target, document
        self.binding = dict(binding) if binding else None
        self.width, self.height = width, height
        self._pixel_source = pixel_source
        self.warning = warning
        self.live_state = None
        self.paused = False
        self.unsaved = False
        self.findings = None
        self.checks_problem = None
        self._first_capture = True
        self._stroke_seen = self._force = False
        self.quiet_checks = 0
        self.status = None
        self.opening = request
        request.add_done_callback(self._on_opened)

    def _on_opened(self, request: Request) -> None:
        if request is not self.opening:
            if request.error is None:
                _close_quietly(request.result())  # a newer start or a stop replaced this one
            return
        self.opening = None
        if request.error is not None:
            self.status = _error_notice(request.error.code)
            self._release()
            self.controller.touch()
            return
        surface = request.result()
        if surface.closed:  # DCT ended it, or the connection dropped, before this answer was handled
            self._release()
            self.status = Notice("WARNING", settings.describe_close_reason(surface.close_reason or "closed"))
            self.controller.touch()
            return
        self.surface = surface
        if not self._first_capture:
            self._mark_all()
        self.check_texture()
        self.controller.touch()

    @property
    def status(self) -> Optional[Notice]:
        """The latest result or problem of the live preview, for the panel."""
        return self._status

    @status.setter
    def status(self, notice: Optional[Notice]) -> None:
        self._status = notice
        self.status_at = time.monotonic()

    def tick(self, now: float) -> None:
        notice = self._status
        if notice is not None and notice.level == "INFO" and now - self.status_at > self.INFO_SECONDS:
            self._status = None  # a result fades; the panel shows the current state instead
            self.controller.touch()
        if self.buffers is None or self.source is None or self.saving:
            return
        if self.opening is None and not self.is_open:
            return
        problem = self.source.problem()
        if problem:
            self.stop()
            self.status = Notice("WARNING", problem)
            self.controller.touch()
            return
        if self.paused and not self._first_capture:
            return
        if self.source.stroke_active():
            self._stroke_seen = True  # capture once the stroke ends, never during it
            return
        buffers = self.buffers
        if buffers.busy:
            rects = buffers.step(self.STEP_BUDGET)
            if self._first_capture:
                if not buffers.busy:
                    self._first_capture = False
                    if self.is_open and self.surface is not None:
                        self._mark_all()
                    self.next_check = now + self.AFTER_CHANGE
                self.controller.touch()  # the progress bar moves
                return
            self._mark(rects)
            if not buffers.busy:
                self._capture_finished(now)
            return
        if not self.is_open:
            return
        due = self._force or self._stroke_seen or (now >= self.next_check and self.source.is_dirty())
        if not due:
            if now >= self.next_check:
                self.next_check = now + self.IDLE_FIRST  # unchanged since loading or saving
            return
        self._force = self._stroke_seen = False
        self._changes = 0
        buffers.begin()

    def _mark(self, rects: List[Any]) -> None:
        if self.surface is None or self.surface.closed or not rects:
            return
        try:
            for rect in limit_rects(rects, self.RECTS_PER_STEP):
                self.surface.mark_dirty(rect)
        except LinkError:
            return  # closing already; on_live_closed reports it
        self._changes += len(rects)
        if not self.unsaved:
            self.unsaved = True
            self.controller.touch()

    def _mark_all(self) -> None:
        if self.surface is None or self.surface.closed:
            return
        try:
            self.surface.mark_dirty(None)
        except LinkError:
            pass  # closing already; on_live_closed reports it

    def _capture_finished(self, now: float) -> None:
        assert self.buffers is not None
        if self._changes:
            self.quiet_checks = 0
            known = getattr(self.source, "strokes_known", None)
            interval = self.AFTER_CHANGE if known is None or known() else self.AFTER_CHANGE_UNSEEN
        else:
            self.quiet_checks += 1
            interval = min(self.IDLE_MAX, self.IDLE_FIRST * 2 ** (self.quiet_checks - 1))
        self.next_check = now + max(interval, self.buffers.last_read_cost * self.READ_SHARE)

    def send_now(self) -> None:
        """Captures the image at the next timer step even when nothing looks changed."""
        self._force = True

    def pause(self) -> None:
        """Stops sending changes for now; the ped keeps the last update."""
        if self.active:
            self.paused = True
            self.controller.touch()

    def resume(self) -> None:
        """Sends changes again, starting with whatever changed while paused."""
        if self.paused:
            self.paused = False
            self._force = True
            self.controller.touch()

    def _capture_now(self) -> None:
        """Finishes any capture and captures once more, all at once (before a save)."""
        assert self.buffers is not None
        rects = self.buffers.finish()
        if self._first_capture:
            self._first_capture = False
            self._mark_all()
        else:
            self._mark(rects)
        self._mark(self.buffers.check())

    def save(self, mode: str) -> Request:
        if not self.is_open or self.surface is None:
            raise UserError(msg("notice.start-live-first"))
        problem = self.controller.feature_problem(settings.FEATURE_SAVE)
        if problem:
            raise UserError(problem)
        if mode == "newVariation" and self.target != "diffuse":
            raise UserError(msg("notice.diffuse-only"))
        if self.source is not None and self.source.problem() is None:
            self._capture_now()  # the save covers the newest pixels, also those changed while paused
        self.saving = True
        name = self.controller.cloth_label(self.surface.binding)
        request = self.surface.save(mode)
        self.status = None
        request.add_done_callback(lambda r: self._on_saved(r, mode, name))
        return request

    def _on_saved(self, request: Request, mode: str, name: Optional[str]) -> None:
        self.saving = False
        if request.error is not None:
            self.status = _error_notice(request.error.code)
        else:
            result = request.result()
            if result.get("ok"):
                self.unsaved = False
                if mode == "newVariation":
                    message = msg("live.saved-variation", name=name) if name else msg("live.saved-variation-unnamed")
                else:
                    message = msg("live.saved", name=name) if name else msg("live.saved-unnamed")
                self.status = Notice("INFO", message)
            else:
                self.status = _error_notice(result.get("code"))
        self.controller.touch()

    def discard(self) -> None:
        """Drops the unsaved changes in DCT's preview (which ends the live texture)."""
        surface = self.surface
        if surface is not None and not surface.closed:
            try:
                surface.discard()
            except LinkError:
                pass  # the connection is gone; DCT drops unsaved previews by itself
        self.opening = None
        self._release()
        self.status = Notice("INFO", msg("live.discarded"))

    def stop(self) -> None:
        """Closes the live texture. One still opening is closed when DCT answers (see ``_on_opened``)."""
        was_active, was_unsaved = self.active, self.unsaved
        surface = self.surface
        self.opening = None
        if surface is not None:
            _close_quietly(surface)
        self._release()
        if was_active:
            # Stopping drops the changes from Durty Cloth Tool's preview; the Blender image keeps them.
            self.status = Notice("INFO", msg("live.stopped-unsaved" if was_unsaved else "live.stopped"))

    def fail(self, message: Msg) -> None:
        self.stop()
        self.status = Notice("ERROR", message)

    def _release(self) -> None:
        if self._pixel_source is not None:
            self._pixel_source.release()  # frees the pixels now, not when DCT confirms the close
        self._pixel_source = None
        self.surface = None
        self.buffers = None
        self.source = None
        self.binding = None
        self.saving = False
        self.paused = False
        self.unsaved = False
        self.live_state = None
        self.warning = None
        self.findings = None
        self.checking = False
        self.checks_problem = None
        self._check_request = None
        self._force = self._stroke_seen = self._first_capture = False
        self.quiet_checks = 0

    # ---- texture checks ------------------------------------------------------------------------------

    def check_texture(self) -> None:
        """Asks DCT to check the image against the cloth (``texture.validate``); the result fills ``findings``."""
        session = self.controller.session
        if not self.is_open or session is None or self.target is None:
            return
        problem = self.controller.feature_problem(settings.FEATURE_SERVICES)
        if problem:
            self.checks_problem = msg("checks.unavailable")
            return
        self.checking = True
        self.checks_problem = None
        binding = self.surface.binding if self.surface is not None else None
        request = session.validate_texture(self.target, self.width, self.height, binding=binding)
        self._check_request = request
        request.add_done_callback(self._on_checked)

    def _on_checked(self, request: Request) -> None:
        if request is not self._check_request:
            return
        self._check_request = None
        self.checking = False
        if request.error is not None:
            code = request.error.code
            self.checks_problem = (msg("checks.unavailable") if code in ("needs-license", "needs-ultimate")
                                   else settings.describe_error(code))
        else:
            self.findings = [f for f in request.result().get("findings") or [] if isinstance(f, dict)]
        self.controller.touch()

    # ---- session events ------------------------------------------------------------------------------

    def on_live_status(self, surface: LiveSurface, message: Dict[str, Any]) -> None:
        if surface is self.surface:
            self.live_state = message.get("state")
            self.controller.touch()

    def on_live_closed(self, surface: LiveSurface, reason: str) -> None:
        if surface is self.surface:
            self._release()
            saved = self.status is not None and self.status.message.key.startswith("live.saved")
            if not (reason == "closed" and saved):  # keep "Saved ..." when DCT ends the live texture after a save
                self.status = Notice("INFO" if reason == "closed" else "WARNING", settings.describe_close_reason(reason))
            self.controller.touch()

    def on_live_error(self, surface: LiveSurface, error: LinkError) -> None:
        if surface is self.surface:
            self.status = _error_notice(error.code)
            self.controller.touch()

    def on_disconnected(self) -> None:
        if self.active:
            self._release()
            self.opening = None
            self.status = Notice("WARNING", settings.describe_close_reason("disconnected"))


def _close_quietly(surface: LiveSurface) -> None:
    if surface.closed:
        return
    try:
        surface.close()
    except LinkError:
        pass  # disconnected or closing already: DCT ends the live texture by itself


# --------------------------------------------------------------------------------------------------
# Model pushes
# --------------------------------------------------------------------------------------------------

#: What the panel says about a linked model's live updates (:attr:`ModelPush.live_state`).
LIVE_UPDATING = "updating"  # a push runs
LIVE_WAITING = "waiting"  # an edit (or Update from Blender in DCT) waits for the delay or the running push
LIVE_UP_TO_DATE = "up-to-date"  # the last push is shown in DCT and nothing waits


def texture_digests(model_bundle: ModelBundle) -> Dict[str, str]:
    """The SHA-256 of each texture of an export, by its name in lower case: equal digests mean DCT already has these
    textures from the lease's previous push."""
    return {name.lower(): hashlib.sha256(data).hexdigest() for name, data in model_bundle.files
            if name.lower().endswith(bundle.TEXTURE_SUFFIX)}


def model_only(model_bundle: ModelBundle) -> ModelBundle:
    """The export without its textures: the ``*.ydd.xml`` alone, for a push that keeps the textures DCT has."""
    return ModelBundle(model_bundle.format, [(name, data) for name, data in model_bundle.files
                                             if name.lower().endswith(bundle.MODEL_SUFFIX)])


class PushTiming(NamedTuple):
    """How long one push took (seconds): Sollumz's export, then sending until DCT showed it (``model.applied``)."""

    export: float
    applied: float
    textures_sent: int
    textures_kept: bool

    @property
    def total(self) -> float:
        return self.export + self.applied

    def log_line(self) -> str:
        """One English line for the system console, so real timings are easy to record."""
        textures = "kept" if self.textures_kept else f"sent {self.textures_sent}"
        return (f"Durty Cloth Tool Link: model push took {self.total:.2f} s (export {self.export:.2f} s, "
                f"until shown {self.applied:.2f} s, textures {textures})")


def turn_on_auto_push(scene_settings: Any) -> bool:
    """Push Automatically for a scene where Durty Cloth Tool opened a model, or where the user linked one: on, unless
    the user set it in that scene before (``auto_push_chosen``), whose choice is kept. Returns whether it is on."""
    if getattr(scene_settings, "auto_push_chosen", False):
        return bool(getattr(scene_settings, "auto_push", False))
    scene_settings.auto_push = True
    scene_settings.auto_push_chosen = False  # the add-on set it, not the user (the scene's update marks it chosen)
    return True


def link_problem(binding: Optional[Dict[str, str]]) -> Optional[Msg]:
    """Why a model cannot be pushed, by hand or automatically: it is not linked to a cloth yet (Link to DCT)."""
    return None if binding is not None else msg("model.block.not-linked")


class ModelPush:
    """Pushes models exported by Sollumz to DCT's preview, then saves or discards them there. Only a model linked to a
    cloth is pushed. A push whose textures did not change since the lease's previous push sends the model alone and
    DCT keeps the textures (``keepTextures``)."""

    SAVE_RETRIES = 5
    SAVE_RETRY_DELAY = 1.0

    def __init__(self, controller: "LinkController") -> None:
        self.controller = controller
        self.lease: Optional[str] = None
        #: The cloth and variation DCT shows the pushed model on (from ``model.applied``).
        self.lease_binding: Optional[Dict[str, str]] = None
        #: A pushed model that waits until DCT took the previous one off the ped: (files, binding).
        self._switch: Optional[tuple] = None
        self.revision: Optional[int] = None
        self.findings: List[Dict[str, Any]] = []
        self.root_name: Optional[str] = None
        self.pending: Optional[Request] = None
        self.busy: Optional[str] = None  # "saving" or "discarding"
        self.status: Optional[Notice] = None
        #: What Sollumz reported for the last export (warnings), shown beside the status.
        self.note: Optional[Notice] = None
        self._open_notice: Optional[Notice] = None
        self._open_notice_at = 0.0
        self.auto_push = False
        #: Whether Push Automatically is on right now; Blender reads the scene's setting.
        self.auto_enabled: Callable[[], bool] = lambda: self.auto_push
        #: Automatic pushes stop after an export with warnings until the user pushes again.
        self.paused = False
        self.delay = settings.AUTO_PUSH_DELAY_DEFAULT
        self.due_at: Optional[float] = None
        self.on_auto_push: Optional[Callable[[], None]] = None
        #: Why an automatic push waits right now (Edit Mode, a running tool), for the panel.
        self.waiting: Optional[Msg] = None
        self._saved = False
        self._save_tries = 0
        self._save_retry_at: Optional[float] = None
        #: The texture digests DCT has for the lease (from the last push it showed), or ``None``.
        self.texture_digests: Optional[Dict[str, str]] = None
        #: The push on its way: its digests, its full bundle (sent again if keeping the textures fails), its binding,
        #: when it was sent, how long its export took and whether it was automatic.
        self._sent: Optional[Dict[str, Any]] = None
        #: The last push DCT showed: how long it took.
        self.timing: Optional[PushTiming] = None
        #: Automatic pushes stopped because a push took this many seconds (a push by hand that is quick resumes them).
        self.slow_seconds: Optional[int] = None
        #: Durty Cloth Tool asked for a push of the lease (Update from Blender); it runs once nothing else does.
        self.requested = False
        self.on_requested_push: Optional[Callable[[], None]] = None
        self._applied_ok = False
        #: The pushed model changed after the last push Durty Cloth Tool showed began (also while automatic pushes do
        #: not run): the panel then never says Up to Date. ``_edits`` counts the changes; a push that began after the
        #: last one clears it.
        self.dirty = False
        self._edits = 0

    @property
    def pushing(self) -> bool:
        return self.pending is not None and not self.pending.done

    @property
    def live_state(self) -> Optional[str]:
        """Updating (a push runs), Changes Waiting (an edit waits for the delay or the push) or Up to Date (the last
        push shows in DCT and nothing waits); ``None`` without a pushed model."""
        if self.pushing or self._switch is not None:
            return LIVE_UPDATING
        if self.lease is None:
            return None
        if self.due_at is not None or self.requested or self.dirty:
            return LIVE_WAITING
        return LIVE_UP_TO_DATE if self._applied_ok else None

    def changed(self, now: float) -> None:
        """The watcher saw a change of the pushed model: it is not up to date any more, whether or not an automatic
        push is scheduled for it (Push Automatically off or paused, a save running, the first push still on its way)."""
        if self.lease is None and not self.pushing:
            return
        self._edits += 1
        if not self.dirty:
            self.dirty = True
            self.controller.touch()
        self.schedule(now)

    @property
    def open_notice(self) -> Optional[Notice]:
        """The outcome of opening a model from Durty Cloth Tool (a result fades after a while, like the stream's)."""
        return self._open_notice

    @open_notice.setter
    def open_notice(self, notice: Optional[Notice]) -> None:
        self._open_notice = notice
        self._open_notice_at = time.monotonic()

    @property
    def save_blocker(self) -> Optional[Msg]:
        """Why Save cannot run now, or ``None``. Saving while a newer push is on its way would store the model
        DCT showed before it."""
        if self.lease is None:
            return msg("model.block.no-model")
        if self.busy == "saving":
            return msg("model.block.saving")
        if self.busy is not None:
            return msg("model.block.waiting")
        if self.pushing:
            return msg("model.block.pushing")
        if self.due_at is not None:
            return msg("model.block.due")
        return None

    def push(self, export: Callable[[str], Any], root_name: Optional[str] = None, *, automatic: bool = False,
             binding: Optional[Dict[str, str]] = None) -> Request:
        """Exports with ``export(folder)`` into a temporary folder, collects the files and pushes them. ``export``
        may return an object whose ``warnings`` says the exporter logged warnings. ``root_name`` is what the panel
        calls the model (the file name when there is none).

        ``binding`` is the cloth a model opened from Durty Cloth Tool belongs to. The first push names it; later
        pushes use the lease DCT returned. When the model shown now belongs to another cloth, DCT is asked to take
        it off the ped first, and the push follows once it did.

        A model that is not linked to a cloth (``binding`` is ``None``) is refused (:func:`link_problem`). When every
        texture of the export equals what DCT has for the lease, the model is sent alone and DCT keeps its textures.

        Raises :class:`strings.UserError` (or another ``ValueError``) with a message for the user.
        """
        session = self.controller.ready_session()
        problem = self.controller.feature_problem(settings.FEATURE_MODEL) or link_problem(binding)
        if problem:
            raise UserError(problem)
        if self._switch is not None:
            raise UserError(msg("model.block.waiting"))
        started = time.monotonic()
        edits = self._edits  # every change counted until now is in this export
        folder = tempfile.mkdtemp(prefix="dct_link_")
        try:
            result = export(folder)
            model_bundle, collected = bundle.build_bundle(folder)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        export_seconds = time.monotonic() - started
        self._applied_ok = False
        self.root_name = root_name
        self._saved = False
        self.note = None
        self.waiting = None
        if getattr(result, "warnings", False):
            if automatic:
                self.paused = True
                self.due_at = None
                self.note = Notice("WARNING", msg("model.warnings-paused"))
            else:
                self.note = Notice("WARNING", msg("model.warnings"))
        if not automatic:
            self.paused = False
        digests = texture_digests(model_bundle)
        switching = binding is not None and self.lease is not None and not same_binding(self.lease_binding, binding)
        keep = bool(digests) and not switching and self.lease is not None and digests == self.texture_digests
        name = root_name or collected.model.name
        self.status = Notice("INFO", msg("model.sending-kept", name=name) if keep
                             else msg("model.sending", name=name, count=len(collected.textures)))
        self._sent = {"digests": digests, "bundle": model_bundle, "binding": dict(binding) if binding else None,
                      "at": time.monotonic(), "export": export_seconds, "automatic": automatic, "keep": keep,
                      "textures": 0 if keep else len(collected.textures), "edits": edits}
        if switching:
            # The model on the ped belongs to another cloth: DCT ends it first, then this one is pushed bound.
            request = session.discard_model()
            self._switch = (model_bundle, dict(binding))
            self.pending = request
            request.add_done_callback(self._on_switched)
        elif keep:
            request = session.push_model(model_only(model_bundle), binding=binding, keep_textures=True)
            self.pending = request
            request.add_done_callback(self._on_pushed)
        else:
            request = session.push_model(model_bundle, binding=binding)
            self.pending = request
            request.add_done_callback(self._on_pushed)
        self.controller.touch()
        return request

    def _on_switched(self, request: Request) -> None:
        """DCT took the previous model off the ped: push the waiting one, bound to its cloth."""
        switch, self._switch = self._switch, None
        if request is self.pending:
            self.pending = None
        if switch is None:
            return
        if request.error is not None and request.error.code != "lease-not-found":
            self.status = _error_notice(request.error.code)
            self.controller.touch()
            return
        self._forget_lease()
        self.controller.release_model_files()
        session = self.controller.session
        if session is None or not self.controller.ready:
            self.status = Notice("WARNING", settings.describe_close_reason("disconnected"))
            self.controller.touch()
            return
        bundle, binding = switch
        if self._sent is not None:
            self._sent["at"] = time.monotonic()  # the timing counts the push itself, not the discard before it
        pushed = session.push_model(bundle, binding=binding)
        self.pending = pushed
        pushed.add_done_callback(self._on_pushed)
        self.controller.touch()

    def _on_pushed(self, request: Request) -> None:
        if request is self.pending:
            self.pending = None
        if request.error is not None:
            sent = self._sent
            if sent is not None and sent.get("keep") and request.error.code in ("lease-not-found", "binding-not-found"):
                # DCT no longer has the lease the textures were kept for: send the model again with its textures.
                self._resend_full(sent)
                return
            self._sent = None
            if request.error.code != "superseded":
                self.status = _error_notice(request.error.code)
                self.controller.touch()
            return
        self._applied(request.result())

    def _resend_full(self, sent: Dict[str, Any]) -> None:
        """The lease is gone in Durty Cloth Tool (dct_link forgot it too): the model goes out again as the first push
        of its binding, with its textures. Its timing starts again."""
        self.lease = None
        self.lease_binding = None
        self.texture_digests = None
        sent["keep"] = False
        sent["textures"] = len(texture_digests(sent["bundle"]))
        sent["at"] = time.monotonic()
        session = self.controller.session
        if session is None or not self.controller.ready:
            self._sent = None
            self.status = Notice("WARNING", settings.describe_close_reason("disconnected"))
            self.controller.touch()
            return
        request = session.push_model(sent["bundle"], binding=sent["binding"])
        self.pending = request
        request.add_done_callback(self._on_pushed)
        self.controller.touch()

    def _applied(self, message: Dict[str, Any]) -> None:
        self.lease = message.get("lease")
        binding = message.get("binding")
        self.lease_binding = dict(binding) if isinstance(binding, dict) else None
        self.revision = message.get("revision")
        self.findings = list(message.get("findings") or [])
        self.status = Notice("INFO", msg("model.previewing"))
        self._applied_ok = True
        sent, self._sent = self._sent, None
        if sent is not None:  # measured once: the answer and the event both report the same push
            self.texture_digests = sent["digests"]
            if sent["edits"] == self._edits:
                self.dirty = False  # nothing changed since this push's export began
            self._measured(PushTiming(sent["export"], time.monotonic() - sent["at"], sent["textures"], sent["keep"]),
                           automatic=sent["automatic"])
        self.controller.touch()

    def _measured(self, timing: PushTiming, automatic: bool) -> None:
        """Keeps and logs a push's timing. A push slower than :data:`settings.AUTO_PUSH_SLOW_SECONDS` stops automatic
        pushes (each would keep Durty Cloth Tool busy longer than the user waits); a quick push by hand resumes them."""
        self.timing = timing
        print(timing.log_line())
        if timing.total > settings.AUTO_PUSH_SLOW_SECONDS:
            self.slow_seconds = max(1, int(math.ceil(timing.total)))
            if not self.requested:
                # Edits made meanwhile stay marked (dirty) for a push by hand; an Update from Blender still runs once.
                self.due_at = None
        elif not automatic:
            self.slow_seconds = None

    def _forget_lease(self) -> None:
        self.lease = None
        self.lease_binding = None
        self.revision = None
        self.findings = []
        self.texture_digests = None
        self.requested = False
        self._applied_ok = False
        self.dirty = False

    def on_applied(self, message: Dict[str, Any]) -> None:
        """``model.applied`` as an event (also after the request finished, which changes nothing)."""
        self._applied(message)

    def on_push_requested(self, message: Dict[str, Any]) -> None:
        """``model.pushRequested``: the user chose Update from Blender in Durty Cloth Tool. The lease's model is pushed
        like Push Model, once no push runs; a request for another lease is ignored."""
        if self.lease is None or message.get("lease") != self.lease:
            return
        self.requested = True
        now = time.monotonic()
        self.due_at = now if self.due_at is None else min(self.due_at, now)
        self.controller.touch()

    def save(self) -> Request:
        session = self.controller.ready_session()
        blocker = self.save_blocker
        if blocker is not None:
            raise UserError(blocker)
        self._save_tries = 0
        self.busy = "saving"
        self.status = Notice("INFO", msg("model.saving"))
        return self._send_save(session)

    def _send_save(self, session: LinkSession) -> Request:
        request = session.save_model()
        request.add_done_callback(self._on_saved)
        return request

    def _retry_save(self) -> None:
        self._save_retry_at = None
        if self.busy != "saving":
            return
        try:
            self._send_save(self.controller.ready_session())
        except LinkError as exc:
            self.busy = None
            self.status = _error_notice(exc.code)
        except UserError as exc:
            self.busy = None
            self.status = Notice("ERROR", exc.message)
        self.controller.touch()

    def _on_saved(self, request: Request) -> None:
        if self.busy != "saving":
            return  # disconnected or discarded meanwhile
        if (request.error is not None and request.error.code == "busy" and self.lease is not None
                and self._save_tries < self.SAVE_RETRIES):
            # DCT is still loading this model (or handling other requests); ask again shortly.
            self._save_tries += 1
            self._save_retry_at = time.monotonic() + self.SAVE_RETRY_DELAY
            self.status = Notice("INFO", msg("model.save-retry"))
            self.controller.touch()
            return
        self.busy = None
        if request.error is not None and request.error.code == "busy":
            self.status = Notice("WARNING", msg("model.save-busy"))
        elif request.error is not None:
            self.status = _error_notice(request.error.code)
        elif request.result().get("ok"):
            self._saved = True
            self.status = Notice("INFO", msg("model.saved"))
        else:
            self.status = _error_notice(request.result().get("code"))
        self.controller.touch()

    def discard(self) -> Request:
        session = self.controller.ready_session()
        if self.lease is None:
            raise UserError(msg("model.block.no-model"))
        self.busy = "discarding"
        self.due_at = None
        self._save_retry_at = None
        self._saved = False
        request = session.discard_model()
        request.add_done_callback(self._on_discarded)
        return request

    def _on_discarded(self, request: Request) -> None:
        self.busy = None
        if request.error is not None:
            self.status = _error_notice(request.error.code)
        else:
            self._closed(request.result().get("reason"))
        self.controller.touch()

    def on_closed(self, message: Dict[str, Any]) -> None:
        if message.get("lease") == self.lease:
            self._closed(message.get("reason"))
            self.controller.touch()

    def _closed(self, reason: Optional[str]) -> None:
        self._forget_lease()
        self.controller.release_model_files()  # the model's own files are no longer needed in Blender
        self.due_at = None
        self.waiting = None
        self.note = None
        self._save_retry_at = None
        if self.busy == "saving":
            self.busy = None
        if self.open_notice is not None and self.open_notice.level == "INFO":
            self.open_notice = None  # "Opened from Durty Cloth Tool" belonged to the model shown until now
        if reason == "closed" and self._saved:
            return  # DCT ended the preview after the save; keep "Saved ..."
        if reason == "closed":
            self.status = Notice("INFO", msg("model.discarded"))
        else:
            self.status = Notice("WARNING", settings.describe_close_reason(reason))

    def on_disconnected(self) -> None:
        if self.lease is not None or self.pending is not None:
            self.status = Notice("WARNING", settings.describe_close_reason("disconnected"))
            self.controller.release_model_files()
        self._forget_lease()
        self._switch = None
        self._sent = None
        self.pending = None
        self.busy = None
        self.due_at = None
        self.waiting = None
        self._save_retry_at = None

    # ---- automatic pushes ----------------------------------------------------------------------------

    def schedule(self, now: float) -> None:
        """Something in the pushed model changed: push again once it stays unchanged for ``delay`` seconds. Changes
        made while a push runs move this time on; once the push ended, exactly one push follows with every change
        (never a queue of pushes)."""
        if (self.paused or self.slow_seconds is not None or self.lease is None or self.busy is not None
                or not self.auto_enabled()):
            return
        self.due_at = now + settings.clamp_auto_push_delay(self.delay)

    def postpone(self, now: float, reason: Optional[Msg] = None) -> None:
        """The push is due but cannot run yet; ``reason`` is shown in the panel until it runs."""
        if self.due_at is None:
            self.due_at = now + settings.clamp_auto_push_delay(self.delay)
        else:
            self.due_at = max(self.due_at, now + 0.5)
        if reason != self.waiting:
            self.waiting = reason
            self.controller.touch()

    def tick(self, now: float) -> None:
        notice = self._open_notice
        if notice is not None and notice.level == "INFO" and now - self._open_notice_at > TextureStream.INFO_SECONDS:
            self._open_notice = None
            self.controller.touch()
        if self._save_retry_at is not None and now >= self._save_retry_at:
            self._retry_save()
        if self.due_at is None or now < self.due_at:
            return
        if self.pushing or self.busy is not None:
            self.due_at = now + 0.25
            return
        self.due_at = None
        if self.waiting is not None:
            self.waiting = None
            self.controller.touch()
        if self.requested:
            # Update from Blender: a push like Push Model, whatever Push Automatically says.
            self.requested = False
            if self.lease is not None and self.on_requested_push is not None:
                self.on_requested_push()
            self.controller.touch()
            return
        if (not self.paused and self.slow_seconds is None and self.lease is not None and self.on_auto_push is not None
                and self.auto_enabled()):
            self.on_auto_push()


# --------------------------------------------------------------------------------------------------
# Adding a garment: the skeleton template and item.add
# --------------------------------------------------------------------------------------------------


class SkeletonTemplates:
    """The freemode skeleton templates Durty Cloth Tool sent (``skeleton.template``), kept per gender for as long as
    Blender runs: DCT builds them from the user's own game files, which do not change while it runs."""

    def __init__(self, controller: "LinkController") -> None:
        self.controller = controller
        self._cache: Dict[str, SkeletonTemplate] = {}
        self._bones: Dict[str, List[str]] = {}
        self._requests: Dict[str, Request] = {}
        #: Why the last request for a gender brought no template (a :class:`Notice`), until the next request.
        self.problems: Dict[str, Notice] = {}

    def get(self, gender: str) -> Optional[SkeletonTemplate]:
        return self._cache.get(gender)

    def bones(self, gender: str) -> Optional[List[str]]:
        """The template's bone names in the game's order (``None`` until it arrived)."""
        return self._bones.get(gender)

    def fetching(self, gender: str) -> bool:
        request = self._requests.get(gender)
        return request is not None and not request.done

    def fetch(self, gender: str) -> Optional[Request]:
        """Asks DCT for the template of ``gender`` unless it is kept already or on its way. Raises
        :class:`strings.UserError` when the link is not ready."""
        if gender in self._cache:
            return None
        pending = self._requests.get(gender)
        if pending is not None and not pending.done:
            return pending
        session = self.controller.ready_session()
        problem = self.controller.feature_problem(settings.FEATURE_ADD_ITEM)
        if problem is not None:
            raise UserError(problem)
        self.problems.pop(gender, None)
        request = session.request_skeleton_template(gender)
        self._requests[gender] = request
        request.add_done_callback(lambda done, gender=gender: self._on_template(done, gender))
        self.controller.touch()
        return request

    def _on_template(self, request: Request, gender: str) -> None:
        if self._requests.get(gender) is request:
            del self._requests[gender]
        if request.error is not None:
            code = request.error.code
            self.controller._remember_error(code)
            self.problems[gender] = Notice("WARNING" if code in ("disconnected", "timeout") else "ERROR",
                                           garment_add.template_refusal(code))
        elif not getattr(request.result(), "ok", False):
            code = request.result().code
            self.controller._remember_error(code)
            self.problems[gender] = Notice("ERROR", garment_add.template_refusal(code))
        else:
            template = request.result()
            try:
                bones = garment_add.template_bones(template.files[0].data)
            except garment_add.TemplateError:
                self.problems[gender] = Notice("ERROR", msg("add.skeleton.invalid"))
            else:
                self._cache[gender] = template
                self._bones[gender] = bones
        self.controller.touch()

    def forget(self) -> None:
        """Drops the kept templates (for tests; a running Blender keeps them)."""
        self._cache.clear()
        self._bones.clear()
        self.problems.clear()


class ItemAdd:
    """Adds a garment as a new cloth to the project open in DCT (``item.add``) and keeps the outcome for the panel. DCT
    shows the cloth in a dialog of its own and adds nothing unless the user chooses Add there; until then the add-on
    can withdraw it (``item.addCancel``).

    dct_link withdraws an add DCT asked about for :attr:`TIMEOUT` by itself, and fails a withdrawn add that got no
    answer within its grace. When DCT answers such an add later after all (the user chose Add just before the
    withdrawal arrived, and the import took a while), dct_link reports it as ``item-add-late``: the add-on then still
    links the cloth and says so."""

    #: How long DCT may ask the user before the add is withdrawn (seconds).
    TIMEOUT = 900.0
    #: Withdrawn adds without an answer the add-on still listens for, at most this many (the oldest go).
    MAX_LATE = 4

    def __init__(self, controller: "LinkController") -> None:
        self.controller = controller
        self.request: Optional[Request] = None
        self.status: Optional[Notice] = None
        #: DCT's checks of the model and the variations from the last answer, errors first.
        self.findings: List[Dict[str, str]] = []
        #: The cloth the last add made: its name, slot (drawable type) and binding. For gloves on several arm cuts, the
        #: first cut DCT added.
        self.added: Optional[Dict[str, Any]] = None
        #: For gloves on several arm cuts: each cut DCT did not add, with its number and reason, for the panel.
        self.cut_failures: List[Msg] = []
        self._plan: Optional[Dict[str, Any]] = None
        self._on_added: Optional[Callable[[Dict[str, str]], None]] = None
        #: Withdrawn adds that ended without an answer and may still be answered: ``(request, plan, on_added)``.
        self._late: List[Any] = []

    @property
    def adding(self) -> bool:
        return self.request is not None and not self.request.done

    @property
    def withdrawing(self) -> bool:
        return self.adding and bool(getattr(self.request, "withdrawn", False))

    def problem(self) -> Optional[Msg]:
        """Why an add cannot start now (the link, DCT's project, one add at a time), or ``None``."""
        if not self.controller.ready:
            return msg("notice.connect-first")
        if self.controller.project is None:
            return msg("add.why.no-project")
        if self.adding:
            return msg("add.why.adding")
        return self.controller.feature_problem(settings.FEATURE_ADD_ITEM)

    def start(self, drawable_type: str, gender: str, skin: bool, name: str, variations: List[Any], files: List[Any],
              *, arm_skins: Sequence[str] = (),
              on_added: Optional[Callable[[Dict[str, str]], None]] = None) -> Request:
        """Sends the add. ``arm_skins`` makes it gloves: DCT merges the arm skin of each of these arm cuts from the
        user's game files (``item.add``'s ``armSkin``), one ``item.add`` per cut, one after the other, from the same
        files; with several cuts, a cut DCT does not add is kept in :attr:`cut_failures` and the next one is sent,
        unless the answer ends them all (:data:`STOP_CODES`). ``on_added(binding)`` runs once, for the first cloth DCT
        added. Raises :class:`strings.UserError` when it cannot be sent now, with what to do."""
        problem = self.problem()
        if problem is not None:
            raise UserError(problem)
        cuts = list(arm_skins)
        plan: Dict[str, Any] = {"name": name, "slot": drawable_type, "gender": gender, "arm_skin": bool(cuts),
                                "cuts": cuts, "results": [],
                                "send": (drawable_type, gender, skin, name, variations, files)}
        request = self._send(plan)  # raises before anything changed when it cannot be sent
        # Everything the answer reads is set before the answer can arrive: a request that failed at once runs its
        # callback as soon as it is attached.
        self._plan = plan
        self._on_added = on_added
        self.findings = []
        self.added = None
        self.cut_failures = []
        self.status = Notice("INFO", msg("add.waiting"))
        self.request = request
        request.add_done_callback(self._on_done)
        self.controller.touch()
        return request

    #: Answers that end the remaining arm cuts of gloves: the user or the link stopped the add, or Durty Cloth Tool
    #: would answer every further cut the same way (the project, the licence, the version, a full queue).
    STOP_CODES = frozenset({"cancelled", "timeout", "disconnected", "request-denied", "no-project", "item-limit",
                            "needs-license", "needs-ultimate", "invalid-message", "unknown-message-type", "busy",
                            "rate-limited"})

    def _send(self, plan: Dict[str, Any]) -> Request:
        """Sends the plan's add for its next arm cut (or the one add of any other cloth). The caller keeps the
        request and attaches :meth:`_on_done` once its own state is set."""
        session = self.controller.ready_session()
        cuts, done = plan["cuts"], len(plan["results"])
        try:
            return session.add_item(*plan["send"], timeout=self.TIMEOUT, arm_skin=cuts[done] if cuts else None)
        except ValueError as exc:
            raise UserError(msg("add.invalid", detail=str(exc))) from exc

    def _next_cut(self, plan: Dict[str, Any], ok: bool, code: Optional[str], withdrawn: bool) -> None:
        """Records the answer for the plan's current arm cut, whose message is the panel's status now, and sends
        the next cut. With several cuts, a refused one goes to :attr:`cut_failures`; once the cuts are done the
        message counts them, and when they stop early (:data:`STOP_CODES`, a withdrawal, a link that went away) the
        reason stays the message, with how many were added before. One cut keeps the messages of any other add."""
        cuts, results = plan["cuts"], plan["results"]
        if len(results) >= len(cuts):
            return  # answered already (an answer that came twice)
        cut = cuts[len(results)]
        results.append((cut, ok))
        several = len(cuts) > 1
        # Why the cuts after this one are not sent: the user stopped the add, the link went away, or Durty Cloth Tool
        # would answer every further cut the same way.
        stop: Optional[str] = None
        if code in ("disconnected", "timeout") or (withdrawn and not plan.get("cancelled")):
            stop = "link"  # also dct_link's own withdrawal after TIMEOUT, answered or not: nobody cancelled
        elif withdrawn or code in ("request-denied", "cancelled"):
            stop = "cancelled"
        elif not ok and code in self.STOP_CODES:
            stop = "refused"
        elif len(results) < len(cuts) and not self.controller.ready:
            stop = "link"
        # This cut's own refusal is listed; one that ends the cuts (stop "refused") only when cuts were added, since
        # otherwise it is the message itself.
        # A refusal for a reason of its own is listed, also one Durty Cloth Tool sent as dct_link withdrew the add.
        refused_here = several and not ok and not (withdrawn and plan.get("cancelled")) and code not in (
            "request-denied", "cancelled", "disconnected", "timeout")
        listed = refused_here and stop in (None, "link")
        if listed:
            self.cut_failures.append(garment_add.gloves_cut_failure(cut, code))
        send_error: Optional[Msg] = None
        if len(results) < len(cuts) and stop is None:
            self.status = Notice("INFO", msg("add.waiting"))
            try:
                request = self._send(plan)
            except UserError as exc:
                stop, send_error = "link", exc.message
                self.status = Notice("ERROR", exc.message)
            else:
                self.request = request
                request.add_done_callback(self._on_done)
                return
        if not several:
            return
        added = sum(1 for _, done in results if done)
        # A cancel or a lost link on the last cut ends the add like one with cuts left; a refusal of the last cut is
        # counted with its reason below.
        ended = len(results) < len(cuts) or (not ok and stop in ("cancelled", "link"))
        if stop is not None and ended and added > 0:
            # Some cuts are in the project and the rest were not sent: say so in words for gloves, never a message
            # that says nothing was added or to add everything again.
            level = "INFO" if stop == "cancelled" else "WARNING"
            self.status = Notice(level, msg(f"add.result.gloves-stopped-{stop}", added=added, total=len(cuts)))
            if send_error is not None:
                self.cut_failures.append(send_error)  # why the next cut could not go out
            if stop == "refused":
                self.cut_failures.append(garment_add.gloves_cut_failure(cut, code))  # the reason "below"
        elif stop is not None and added == 0:
            pass  # nothing is in the project: the stop's own message stays
        else:
            if not ok and not listed:  # the last cut, refused for every cut: the count says its reason is below
                self.cut_failures.append(garment_add.gloves_cut_failure(cut, code))
            self.status = Notice(*garment_add.gloves_outcome(results, plan.get("name") or ""))
        unlinked = plan.get("unlinked")
        if unlinked is not None:  # the first cloth is in the project, but Blender could not link it
            self.status = Notice("WARNING" if self.status.level == "INFO" else self.status.level, self.status.message)
            self.cut_failures.insert(0, unlinked)

    def cancel(self) -> bool:
        """Withdraws the add while DCT's dialog is open. DCT answers it as refused, unless the user chose Add at that
        moment (then the cloth is added after all, and the panel says so, also when the answer comes late)."""
        request = self.request
        if request is None or request.done:
            return False
        sent = bool(request.cancel())  # type: ignore[attr-defined]
        if sent:
            if self._plan is not None:
                self._plan["cancelled"] = True  # the user's own cancel, unlike dct_link's withdrawal after TIMEOUT
            self.status = Notice("INFO", msg("add.withdrawing"))
            self.controller.touch()
        return sent

    def _link(self, plan: Dict[str, Any], on_added: Optional[Callable[[Dict[str, str]], None]],
              binding: Dict[str, str], late: bool) -> None:
        name = plan.get("name") or ""
        self.added = {"name": plan.get("name"), "slot": plan.get("slot"), "binding": binding}
        if late:
            self.status = Notice("WARNING", msg("add.result.added-late", name=name))
        else:
            self.status = Notice("INFO", msg("add.result.added", name=name,
                                             slot=msg(f"garment.slot.{plan.get('slot')}")
                                             if plan.get("slot") in garment_add.SLOTS else plan.get("slot") or ""))
        if on_added is not None:
            try:
                on_added(binding)
            except Exception as exc:  # noqa: BLE001 - the cloth is added; only the link in Blender failed
                traceback.print_exc()
                self.status = Notice("WARNING", msg("add.result.added-unlinked", name=name,
                                                    detail=f"{type(exc).__name__}: {exc}"))
                plan["unlinked"] = self.status.message  # gloves on several cuts keep saying so at the end

    def on_late(self, request: Request, result: Any) -> None:
        """dct_link's ``item-add-late``: DCT answered a withdrawn add after it had failed for want of an answer."""
        entry = next((e for e in self._late if e[0] is request), None)
        if entry is None:
            return
        self._late.remove(entry)
        _, plan, on_added = entry
        if not getattr(result, "ok", False):
            # The user's cancel is confirmed now. A timed-out add keeps its message, as does a newer add or gloves
            # with cuts in the project (their count stays).
            added = any(done for _, done in plan.get("results") or ())
            if not self.adding and request is self.request and plan.get("cancelled") and not added:
                self.status = Notice("INFO", msg("add.result.withdrawn"))
                self.controller.touch()
            return
        several = len(plan.get("cuts") or ()) > 1
        if self.adding or several or request is not self.request:
            # A newer add is under way, or this was one cut of gloves on several: its state and message stay. The
            # cloth is still linked in Blender when it was the first one added.
            if on_added is not None:
                if several and self.added is None and not self.adding and request is self.request:
                    # The first cloth of these gloves after all (a newer add keeps its own state).
                    self.added = {"name": plan.get("name"), "slot": plan.get("slot"),
                                  "binding": dict(result.binding or {})}
                try:
                    on_added(dict(result.binding or {}))
                except Exception:  # noqa: BLE001 - the cloth is added; only the link in Blender failed
                    traceback.print_exc()
            if several and not self.adding and request is self.request:
                self.status = Notice("WARNING", msg("add.result.gloves-late"))
            self.controller.touch()
            return
        self.findings = garment_add.sorted_findings(result.findings)
        self._link(plan, on_added, dict(result.binding or {}), late=True)
        self.controller.touch()

    def _on_done(self, request: Request) -> None:
        if request is not self.request:
            return
        withdrawn = bool(getattr(request, "withdrawn", False))
        plan = self._plan or {}
        several = len(plan.get("cuts") or ()) > 1
        # Gloves on several arm cuts link the first cloth DCT adds; until then the callback waits for the next cut.
        on_added = self._on_added
        if request.error is not None:
            code = request.error.code
            self.controller._remember_error(code)
            if withdrawn and code in ("cancelled", "timeout"):
                self._late.append((request, plan, on_added))  # DCT may still answer it (item-add-late)
                del self._late[:-self.MAX_LATE]
                self._on_added = None
            self.status = Notice(*garment_add.failure_message(code, arm_skin=bool(plan.get("arm_skin"))))
            if not several and not self.added:
                self.findings = []
            if plan.get("cuts"):
                self._next_cut(plan, False, code, withdrawn)
            self.controller.touch()
            return
        result = request.result()
        if not several:
            self.findings = garment_add.sorted_findings(result.findings)
        elif result.findings:
            # Gloves on several cuts collect the checks of every cut, each finding once: a refused cut's checks say
            # why beside the added cuts'.
            known = {tuple(sorted(f.items())) for f in self.findings}
            self.findings = garment_add.sorted_findings(
                self.findings + [f for f in result.findings if tuple(sorted(f.items())) not in known])
        if result.ok:
            if self.added is None:
                self._on_added = None
                self._link(plan, on_added, dict(result.binding or {}), late=False)
        else:
            self.controller._remember_error(result.code)
            if withdrawn and not plan.get("cancelled") and result.code == "request-denied":
                # dct_link withdrew the add after TIMEOUT and DCT confirmed: it took too long, nobody cancelled.
                level_message = garment_add.failure_message("timeout")
            else:
                level_message = garment_add.result_message(result.code, withdrawn=withdrawn,
                                                           arm_skin=bool(plan.get("arm_skin")))
            self.status = Notice(*level_message)
        if plan.get("cuts"):
            self._next_cut(plan, bool(result.ok), None if result.ok else result.code, withdrawn)
        self.controller.touch()

    def forget(self) -> None:
        """Clears the outcome shown in the panel (another garment, another file)."""
        if not self.adding:
            self.status = None
            self.findings = []
            self.added = None
            self.cut_failures = []


# --------------------------------------------------------------------------------------------------
# The controller
# --------------------------------------------------------------------------------------------------

class FocusInfo(NamedTuple):
    """A cloth as the Linked Cloth panel shows it: the one focused in DCT, or the one the image is linked to."""

    name: str
    letter: Optional[str]
    texture: Optional[str]
    width: Optional[int]
    height: Optional[int]
    targets: tuple
    #: The cloth and variation (``clothId``, ``textureId``); ``textureId`` is missing when DCT selected none.
    binding: Dict[str, str] = {}
    #: What DCT says about the cloth (each may be missing): the game's token such as ``jbib``, ``male`` or
    #: ``female``, the collection and the cloth's number in it.
    drawable_type: Optional[str] = None
    gender: Optional[str] = None
    collection: Optional[str] = None
    number: Optional[int] = None
    #: The cloth comes from the image's link, not from the selection in DCT.
    linked: bool = False


def same_binding(a: Optional[Dict[str, str]], b: Optional[Dict[str, str]]) -> bool:
    """The same cloth and variation (ids compare without regard to case)."""
    if not a or not b:
        return False
    return all(str(a.get(key, "")).lower() == str(b.get(key, "")).lower() for key in ("clothId", "textureId"))


def binding_of(cloth_id: Any, texture_id: Any) -> Optional[Dict[str, str]]:
    """A binding from two ids, or ``None`` when one of them is not an id DCT would accept."""
    if protocol.is_guid(cloth_id) and protocol.is_guid(texture_id):
        return {"clothId": cloth_id, "textureId": texture_id}
    return None


class TextureDocument(NamedTuple):
    """A cloth's texture map to open in Blender: what DCT sent (``host.openTexture``) or what the add-on read
    (``texture.read``). ``pixels`` are RGBA8 rows from top to bottom."""

    binding: Dict[str, str]
    target: str
    name: str
    width: int
    height: int
    pixels: Any


class OpenedImage(NamedTuple):
    """The Blender image a :class:`TextureDocument` became, ready to stream."""

    source: Any  # an ImageSource
    width: int
    height: int
    conversion: Conversion
    document: str
    warning: Optional[Msg] = None
    handle: Any = None  # whatever the Blender side needs to finish the image later
    #: The image was made for this request (not an earlier one reused).
    created: bool = False


class DocumentHost(Protocol):
    """What opening items from DCT needs from Blender (``state.BlenderDocuments``)."""

    def open_texture(self, document: TextureDocument) -> OpenedImage: ...  # creates or reuses the image

    def keep_texture(self, opened: OpenedImage) -> None: ...  # after DCT heard the answer (keeps the pixels)

    def discard_texture(self, opened: OpenedImage) -> None: ...  # DCT no longer waits: drop an image made for it

    def model_problem(self) -> Optional[Msg]: ...  # why models cannot be opened now (Sollumz), or None

    def import_model(self, folder: pathlib.Path, model_file: str, binding: Dict[str, str],
                     opened: "OpenedModel") -> "ImportedModel": ...


class OpenedModel(NamedTuple):
    """What Durty Cloth Tool said about a model it sent (``host.openModel``) besides its files."""

    #: The cloth's name as Durty Cloth Tool shows it (its model file is named after the project's data file).
    name: str
    #: Durty Cloth Tool added the skeleton of the ped the cloth is drawn on, because the cloth is stored without one:
    #: the model opens rigged, keeps its bone weights, and every push leaves that skeleton out again.
    lent_skeleton: bool = False


def opened_model(header: Dict[str, Any], fallback: str) -> OpenedModel:
    """What a ``host.openModel`` header says about the model: its display name (``fallback`` when it has none) and
    whether the skeleton in it is lent (``lentSkeleton``, an optional property only ``true`` turns on)."""
    name = header.get("name")
    name = name.strip() if isinstance(name, str) else ""
    return OpenedModel(name or fallback, header.get("lentSkeleton") is True)


class ImportedModel(NamedTuple):
    """A model imported into Blender: the name the panel shows for it and how to push it (bound to its cloth)."""

    name: str
    push: Callable[[], Any]
    #: Sollumz logged warnings during the import (its Info log has them).
    warnings: bool = False
    #: The settings of the scene the model went into (``auto_push``, ``auto_push_chosen``): a model opened from Durty
    #: Cloth Tool turns Push Automatically on there (:func:`turn_on_auto_push`).
    scene_settings: Any = None


class _ModelImport(NamedTuple):
    request: Any  # the HostOpenModel
    folder: pathlib.Path  # this open's own folder, removed as a whole
    directory: pathlib.Path  # the folder named after the model inside it, which Sollumz imports from
    model_file: str
    binding: Dict[str, str]
    opened: OpenedModel
    poll_number: int

    @property
    def name(self) -> str:
        return self.opened.name


#: The add-on's temporary folders (the files of models opened from DCT, the exports of an add or a custom ped): one per
#: use, ``<system temporary folder>/dct-<kind>-<random>``. Sollumz nests a model's name twice (``<name>/<name>/
#: <texture>``) and Windows refuses longer paths than 260 characters, which the add-on's own folder inside a deep
#: Blender user folder reached.
TEMPORARY_PREFIX = "dct-"
#: Where earlier versions kept the files of opened models (inside the add-on's data folder); still cleaned up.
MODELS_FOLDER = "opened-models"
#: The maps in Blender image names (data names stay English, like file names).
MAP_NAMES = {"diffuse": "Diffuse", "normal": "Normal", "specular": "Specular"}


def _is_link(path: pathlib.Path) -> bool:
    """A symbolic link or (on Windows) any other reparse point, such as a junction."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                              & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _opened_model_folder(folder: pathlib.Path) -> bool:
    """``folder`` is what :meth:`LinkController._write_model_files` makes: a plain folder holding one plain folder
    ``<name>`` with ``<name>.ydd.xml`` in it."""
    try:
        if _is_link(folder) or not folder.is_dir():
            return False
        entries = list(folder.iterdir())
    except OSError:
        return False
    if len(entries) != 1 or _is_link(entries[0]) or not entries[0].is_dir():
        return False
    model = entries[0] / (entries[0].name + bundle.MODEL_SUFFIX)
    return not _is_link(model) and model.is_file()


def temporary_folder(kind: str, root: Optional[pathlib.Path] = None) -> pathlib.Path:
    """A new, empty folder for one use that only this user can open, with a short path: ``dct-<kind>-<random>`` in
    ``root`` (the system's temporary folder unless a test gives its own)."""
    return pathlib.Path(tempfile.mkdtemp(prefix=f"{TEMPORARY_PREFIX}{kind}-", dir=root))


def stale_temporary_folders(kind: str, seconds: float, root: Optional[pathlib.Path] = None) -> List[pathlib.Path]:
    """The add-on's temporary folders of ``kind`` older than ``seconds``: what a Blender that closed meanwhile left
    behind. Plain folders only, never a link."""
    base = pathlib.Path(root) if root is not None else pathlib.Path(tempfile.gettempdir())
    cutoff = time.time() - seconds
    found = []
    try:
        entries = list(base.glob(f"{TEMPORARY_PREFIX}{kind}-*"))
    except OSError:
        return []
    for entry in entries:
        try:
            if not _is_link(entry) and entry.is_dir() and entry.stat().st_mtime < cutoff:
                found.append(entry)
        except OSError:
            continue  # another Blender may be using it
    return found


#: Windows' error for a path longer than it allows (ERROR_FILENAME_EXCED_RANGE).
_PATH_TOO_LONG = 206


def path_too_long(exc: BaseException) -> bool:
    """Whether ``exc`` (or what caused it) is the system refusing a path as too long."""
    seen = 0
    while exc is not None and seen < 5:
        if isinstance(exc, OSError) and (getattr(exc, "winerror", None) == _PATH_TOO_LONG
                                         or exc.errno == errno.ENAMETOOLONG):
            return True
        exc, seen = exc.__cause__ or exc.__context__, seen + 1
    return False


def _inside(folder: pathlib.Path, name: str) -> pathlib.Path:
    """``folder / name`` for a bare file name that stays directly inside ``folder`` (``ValueError`` otherwise)."""
    if not protocol.is_file_name(name):
        raise ValueError(f"{name!r} is not a bare file name")
    path = folder / name
    if path.resolve().parent != folder.resolve():
        raise ValueError(f"{name!r} leaves its folder")
    return path


class LinkController:
    """Owns the dct_link session and the sign-in for one Blender process."""

    RECENT_ERRORS = 10
    #: After Sign In, how long the add-on looks for Durty Cloth Tool before it shows the browser code by itself.
    BROWSER_FALLBACK_SECONDS = 6.0
    #: The longest edge of the cloth's picture in the Linked Cloth panel.
    THUMBNAIL_SIZE = 128
    #: Clothes the add-on remembers from the selection, so a linked cloth keeps its name and details.
    KNOWN_CLOTHES = 64
    #: Files of opened models older than this are left over from an earlier session and removed at start-up.
    STALE_MODEL_FILES_SECONDS = 600.0

    def __init__(
        self,
        data_dir: Callable[[], pathlib.Path],
        host_version: str,
        *,
        online: Callable[[], bool] = lambda: True,
        device_name: Callable[[], Optional[str]] = lambda: None,
        secret_store: Callable[[str, pathlib.Path, str], Any] = tokens.default_secret_store,
        open_url: Callable[[str], None] = lambda url: None,
    ) -> None:
        self._data_dir_fn = data_dir
        self._secret_store = secret_store
        self.host_version = host_version
        self.channel = settings.CHANNEL
        self.online = online
        self.device_name = device_name
        self.open_url = open_url
        # Test seams: a fixed port keeps tests off the real link ports; the sign-in may use a loopback fake.
        self.port_override: Optional[int] = None
        self.auth_base_url: str = auth.BASE_URL

        self.session: Optional[LinkSession] = None
        self.link_auth: Optional[auth.LinkAuth] = None
        self.token_source: Optional[TokenSource] = None
        self.install_id: Optional[str] = None
        self.data_dir: Optional[pathlib.Path] = None

        self.want_connected = False
        self.state = IDLE
        self.dct_seen = False
        #: Durty Cloth Tool itself is signed out; the session keeps trying and connects once it is signed in.
        self.dct_signed_out = False
        #: The user disconnected this app in Durty Cloth Tool: nothing connects again until the user selects Connect.
        self.dct_disconnected = False
        #: An attempt to find Durty Cloth Tool failed since the last Connect (the setup says it is not running yet).
        self.search_failed = False
        self.signed_out = False
        self.sign_in_prompt: Optional[SignInPrompt] = None
        #: How a sign-in through Durty Cloth Tool is going, for the Sign In step.
        self.sign_in_status: Optional[Notice] = None
        self.notice: Optional[Notice] = None
        self.incompatible: Optional[Dict[str, Any]] = None
        self.project: Optional[Dict[str, Any]] = None
        self.focused: Optional[Dict[str, Any]] = None
        self.user_name: Optional[str] = None
        self.recent_errors: Deque[str] = collections.deque(maxlen=self.RECENT_ERRORS)
        self.changed = True
        self._sign_in_task: Any = None
        self._open_when_ready = False
        self._logout_task: Any = None
        #: After Sign In: when to show the browser code if Durty Cloth Tool was not found by then.
        self._browser_fallback_at: Optional[float] = None
        self._polls = 0

        #: Blender's side of opening what DCT sends (``None``: DCT hears ``not-supported``).
        self.documents: Optional[DocumentHost] = None
        self._open_notice: Optional[Notice] = None
        self._open_notice_at = 0.0
        #: The map being read from DCT for the Linked Cloth panel's map buttons.
        self.opening_map: Optional[str] = None
        #: The link of the image chosen for the live preview (Blender reads it from the image).
        self.linked_binding: Callable[[], Optional[Dict[str, str]]] = lambda: None
        #: The picture of the cloth in the Linked Cloth panel, and who shows it (Blender's preview icon).
        self.thumbnail: Optional[Thumbnail] = None
        self.on_thumbnail: Optional[Callable[[Optional[Thumbnail]], None]] = None
        self._thumbnail_key: Optional[tuple] = None
        self._thumbnail_request: Optional[Request] = None
        #: The picture of the card's cloth is a file Durty Cloth Tool cannot read (``unsupported-format``): it is
        #: asked for again only when a selection names that cloth or the cloth or variation changes.
        self._thumbnail_unreadable = False
        #: The event.selection and event.project messages handled, so a context snapshot asked for before the newest
        #: one is dropped.
        self._context_events = 0
        self._clothes: "collections.OrderedDict[str, Dict[str, Any]]" = collections.OrderedDict()
        self._model_import: Optional[_ModelImport] = None
        self._model_folders: Set[pathlib.Path] = set()
        #: Where the add-on's temporary folders go (``None``: the system's temporary folder; tests give their own).
        self.temp_root: Optional[pathlib.Path] = None
        self._keep_texture: Optional[tuple] = None

        self.stream = TextureStream(self)
        self.model = ModelPush(self)
        self.skeletons = SkeletonTemplates(self)
        self.item_add = ItemAdd(self)
        #: Fit on gta.clothing and Transfer Weights, the fits left today and the fit check's usual ranges.
        self.fitting = garment_fit.FitService(self._fit_client, ready=self._fit_ready)
        self._fit_api: Optional[dct_fit.FitClient] = None

    # ---- set-up --------------------------------------------------------------------------------------

    @property
    def open_notice(self) -> Optional[Notice]:
        """The outcome of opening a texture from Durty Cloth Tool, for the Linked Cloth panel (a result fades after
        :attr:`TextureStream.INFO_SECONDS`; warnings and errors stay)."""
        return self._open_notice

    @open_notice.setter
    def open_notice(self, notice: Optional[Notice]) -> None:
        self._open_notice = notice
        self._open_notice_at = time.monotonic()

    def touch(self) -> None:
        """Marks the panels for a redraw."""
        self.changed = True

    def _ensure_setup(self) -> None:
        if self.link_auth is not None:
            return
        folder = self._data_dir_fn()
        folder.mkdir(parents=True, exist_ok=True)
        install_id = tokens.load_install_id(folder)
        token_store = tokens.TokenStore(self._secret_store("tokens", folder, install_id))
        client = auth.ClientInfo(settings.PLUGIN_KIND, settings.VERSION, self.host_version, self.channel, install_id,
                                 self.device_name() or None)
        self.link_auth = auth.LinkAuth(client, token_store, folder / "auth.lock", base_url=self.auth_base_url)
        self.token_source = TokenSource(self.link_auth, self.online, self.device_name)
        self.install_id = install_id
        self.data_dir = folder
        self._remove_stale_model_files()
        self.refresh_account()

    def _fit_client(self) -> dct_fit.FitClient:
        """The fitting routes for the signed-in account (made once the add-on's folder and sign-in are set up)."""
        self._ensure_setup()
        assert self.link_auth is not None
        if self._fit_api is None or self._fit_api.auth is not self.link_auth:
            self._fit_api = dct_fit.FitClient(self.link_auth)
        return self._fit_api

    def _fit_ready(self) -> bool:
        """Whether gta.clothing may be asked about fitting now: online access on and somebody signed in."""
        return bool(self.online()) and self.link_auth is not None and self.user_name is not None and not self.signed_out

    def prepare(self) -> None:
        """Creates the add-on's folder and reads the stored sign-in (for the panels)."""
        self._ensure_setup()
        self.refresh_account()

    def refresh_account(self) -> None:
        """Re-reads who is signed in (kept in the secret store)."""
        if self.link_auth is None:
            return
        user = self.link_auth.user
        self.user_name = user.get("name") if user else None
        if self.user_name is None and self.link_auth.signed_in:
            self.user_name = "gta.clothing"
        self.signed_out = self.link_auth.signed_out_by_user
        self.touch()

    def _session(self) -> LinkSession:
        if self.session is None:
            self._ensure_setup()
            assert self.install_id is not None and self.token_source is not None
            plugin = PluginInfo(settings.PLUGIN_KIND, settings.VERSION, self.channel, settings.HOST_NAME,
                                self.host_version, self.install_id)
            session = LinkSession(
                plugin,
                token_source=self.token_source,
                port=self.port_override,
                use_discovery_file=self.port_override is None,
            )
            for event, handler in (
                ("state", self._on_state),
                ("ready", self._on_ready),
                ("sign-in", self._on_sign_in),
                ("signed-out", self._on_signed_out),
                ("dct-signed-out", self._on_dct_signed_out),
                ("dct-disconnected", self._on_dct_disconnected),
                ("selection", self._on_selection),
                ("project", self._on_project),
                ("entitlement", lambda message: self.touch()),
                ("live-status", self.stream.on_live_status),
                ("live-closed", self.stream.on_live_closed),
                ("live-error", self.stream.on_live_error),
                ("model-applied", self.model.on_applied),
                ("model-closed", self.model.on_closed),
                ("model-push-requested", self.model.on_push_requested),
                ("item-add-late", self.item_add.on_late),
                ("open-texture", self._on_open_texture),
                ("open-model", self._on_open_model),
                ("incompatible", self._on_incompatible),
                ("error", self._on_error),
                ("disconnected", self._on_disconnected),
            ):
                session.on(event, handler)
            self.session = session
        return self.session

    # ---- connection ----------------------------------------------------------------------------------

    def connect(self) -> None:
        session = self._session()
        self.want_connected = True
        self.dct_disconnected = False
        self.search_failed = False
        self.incompatible = None
        self.notice = None
        session.start()
        self.touch()

    def disconnect(self) -> None:
        self.want_connected = False
        self.stream.stop()
        if self.session is not None:
            self.session.stop()
        self.dct_signed_out = False
        self.touch()

    def shutdown(self) -> None:
        """Stops everything (the add-on is being disabled): no socket is left open, no timer will poll again."""
        self.want_connected = False
        self.stream.stop()
        if self.session is not None:
            self.session.shutdown()
        if self.token_source is not None:
            self.token_source.cancel()
        for task in (self._sign_in_task, self._logout_task):
            if task is not None:
                task.cancel()
        self._sign_in_task = self._logout_task = None
        self._browser_fallback_at = None
        self._model_import = None
        self._keep_texture = None
        self.fitting.forget()  # a running fit is cancelled on gta.clothing too
        self.release_model_files()
        self.session = None
        self.state = IDLE

    @property
    def ready(self) -> bool:
        return self.session is not None and self.session.state == READY

    @property
    def connecting(self) -> bool:
        """The session runs (looking for DCT, handshaking or waiting to reconnect)."""
        return self.session is not None and self.state not in (IDLE, STOPPED)

    def ready_session(self) -> LinkSession:
        if not self.ready or self.session is None:
            raise UserError(msg("notice.connect-first"))
        return self.session

    def feature_problem(self, feature: str) -> Optional[Msg]:
        if self.session is None:
            return None
        return settings.describe_feature(self.session.features.get(feature))

    @property
    def account_name(self) -> Optional[str]:
        return self.session.account_name if self.ready and self.session is not None else None

    # ---- what the panels show ------------------------------------------------------------------------

    def setup_steps(self) -> tuple:
        """Whether each setup step is done: Durty Cloth Tool found, signed in."""
        found = self.ready or self.dct_seen
        signed_in = self.ready or (self.user_name is not None and not self.signed_out)
        return found, signed_in

    @property
    def setup_needed(self) -> bool:
        return not self.ready and not all(self.setup_steps())

    def chip(self) -> str:
        """The header's one-word status: ``connected``, ``live``, ``connecting``, ``action``, ``offline`` or
        ``problem``."""
        if self.ready:
            return "live" if self.stream.is_open and self.stream.live_state == "attached" else "connected"
        if not self.online() or self.incompatible is not None:
            return "problem"
        if (self.state == SIGNING_IN or self.dct_signed_out or self.active_sign_in() is not None
                or self.starting_sign_in or (self.signed_out and self.state in (IDLE, STOPPED))):
            return "action"
        if self.connecting:
            return "connecting"
        if self.notice is not None and self.notice.level == "ERROR":
            return "problem"
        return "offline"

    def status(self) -> Msg:
        """The connection's state in a few words."""
        if self.ready:
            return msg("state.ready", name=self.account_name or "gta.clothing")
        if self.dct_disconnected:
            return msg("state.dct-disconnected")
        if self.dct_signed_out:
            return msg("state.dct-signed-out")
        if self.state == WAITING and self.dct_seen:
            return msg("state.reconnecting")
        if self.state in (IDLE, STOPPED) and self.signed_out:
            return msg("state.signed-out")
        key = f"state.{self.state}"
        return msg(key) if key in _STATE_KEYS else msg("state.idle")

    @staticmethod
    def _info(cloth: Dict[str, Any], texture_id: Optional[str], linked: bool = False) -> FocusInfo:
        """A cloth DCT described (``focused`` in the context) with one of its variations."""
        letter = texture = width = height = None
        for index, item in enumerate(cloth.get("textures") or []):
            if isinstance(item, dict) and str(item.get("textureId", "")).lower() == str(texture_id or "").lower():
                letter = settings.variation_letter(index)
                texture = item.get("name")
                width, height = item.get("width"), item.get("height")
                break
        targets = tuple(t for t in cloth.get("targets") or () if t in protocol.LIVE_TARGETS)
        binding = {"clothId": str(cloth.get("clothId") or "")}
        if texture_id:
            binding["textureId"] = texture_id
        number = cloth.get("number")
        return FocusInfo(str(cloth.get("name") or ""), letter, texture, width, height, targets, binding,
                         cloth.get("drawableType"), cloth.get("gender"), cloth.get("collection"),
                         number if isinstance(number, int) else None, linked)

    def focus_info(self) -> Optional[FocusInfo]:
        """The cloth focused in DCT with its selected variation, or ``None``."""
        focused = self.focused
        if not focused:
            return None
        return self._info(focused, focused.get("selectedTextureId"))

    def known_cloth(self, cloth_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """What DCT last said about a cloth that was selected there while connected, or ``None``."""
        return self._clothes.get(str(cloth_id or "").lower())

    def _remember_cloth(self, focused: Optional[Dict[str, Any]]) -> None:
        if isinstance(focused, dict) and focused.get("clothId"):
            key = str(focused["clothId"]).lower()
            self._clothes.pop(key, None)
            self._clothes[key] = focused
            while len(self._clothes) > self.KNOWN_CLOTHES:
                self._clothes.popitem(last=False)

    def card_binding(self) -> Optional[Dict[str, str]]:
        """The cloth the image belongs to: the running live preview's link, else the chosen image's link."""
        if self.stream.active and self.stream.binding:
            return self.stream.binding
        return self.linked_binding()

    def card_info(self) -> Optional[FocusInfo]:
        """The cloth the Linked Cloth panel shows: the one the image is linked to, otherwise the focused one."""
        linked = self.card_binding()
        if linked:
            cloth = self.known_cloth(linked.get("clothId"))
            if cloth is not None:
                return self._info(cloth, linked.get("textureId"), linked=True)
            return FocusInfo("", None, None, None, None, (), dict(linked), linked=True)
        return self.focus_info()

    def model_label(self, binding: Optional[Dict[str, str]], stored_name: Optional[str], fallback: str) -> str:
        """What the panel calls a Drawable Dictionary: the cloth it is linked to ("Top 002 Tshirt A"), else the
        cloth's name Durty Cloth Tool gave it when the model was opened or added, else the dictionary's own name. A
        model opened from Durty Cloth Tool is named after the project's data file, which no user knows it by."""
        label = self.cloth_label(binding) if binding else None
        return label or stored_name or fallback

    def cloth_label(self, binding: Optional[Dict[str, str]] = None) -> Optional[str]:
        """A cloth and its variation, as in "jbib_003_u B": the one ``binding`` names, or the focused one."""
        if binding:
            cloth = self.known_cloth(binding.get("clothId"))
            info = self._info(cloth, binding.get("textureId")) if cloth is not None else None
        else:
            info = self.focus_info()
        if info is None or not info.name:
            return None
        return f"{info.name} {info.letter}" if info.letter else info.name

    def focused_link(self) -> "tuple[Optional[Dict[str, str]], Optional[Msg]]":
        """Link to the Cloth Selected in DCT: the binding of the cloth and variation focused in Durty Cloth Tool, or
        ``None`` and why there is none (not connected, nothing selected, no variation selected)."""
        if not self.ready:
            return None, msg("notice.connect-first")
        info = self.focus_info()
        if info is None or not info.binding.get("clothId"):
            return None, msg("notice.select-cloth")
        binding = binding_of(info.binding.get("clothId"), info.binding.get("textureId"))
        if binding is None:
            return None, msg("model.link.no-variation")
        return binding, None

    def focus_label(self) -> Optional[str]:
        """The focused cloth and its variation, as in "jbib_003_u B"."""
        return self.cloth_label(None)

    def document_name(self, binding: Dict[str, str], target: str, fallback: str) -> str:
        """The name of the Blender image for a cloth's map, as in "jbib_003_u B Normal" (English, like file names);
        ``fallback`` (DCT's name of the texture) when the cloth was not seen in the selection."""
        label = self.cloth_label(binding)
        if label is None:
            return fallback or target
        return f"{label} {MAP_NAMES.get(target, target)}"

    def diagnostics(self, extra: Optional[Dict[str, str]] = None) -> str:
        """Support details for Copy Diagnostics: versions, link state and recent error codes. English; no paths,
        names, codes the user typed, tokens or other secrets."""
        session = self.session
        features = session.features if session is not None else {}
        stream, model = self.stream, self.model
        lines = [
            "Durty Cloth Tool Creator Link diagnostics",
            f"plugin: {settings.PLUGIN_KIND} {settings.VERSION} ({self.channel})",
            f"host: {settings.HOST_NAME} {self.host_version}",
            f"protocol: {protocol.PROTOCOL_MAJOR}.{protocol.PROTOCOL_MINOR}",
            f"state: {self.state}; chip: {self.chip()}; found: {self.dct_seen}; online access: {self.online()}",
            f"signed in: {self.user_name is not None}; signed out by user: {self.signed_out}; dct signed out: "
            f"{self.dct_signed_out}; disconnected in dct: {self.dct_disconnected}",
            f"features: {', '.join(f'{k}={v}' for k, v in sorted(features.items())) or 'none'}",
            f"live: {'open' if stream.is_open else 'active' if stream.active else 'off'}; map: {stream.target or 'none'}; "
            f"dct state: {stream.live_state or 'none'}; paused: {stream.paused}; findings: "
            f"{len(stream.findings) if stream.findings is not None else 'none'}",
            f"model: {'pushed' if model.lease else 'none'}; pushing: {model.pushing}; automatic paused: {model.paused}",
            f"add: {'waiting' if self.item_add.adding else 'added' if self.item_add.added else 'none'}; skeletons: "
            f"{', '.join(sorted(g for g in ('male', 'female') if self.skeletons.get(g))) or 'none'}",
            f"recent errors: {', '.join(self.recent_errors) or 'none'}",
        ]
        for key, value in (extra or {}).items():
            lines.append(f"{key}: {value}")
        return "\n".join(lines)

    # ---- sign-in -------------------------------------------------------------------------------------

    def active_sign_in(self):
        """The sign-in waiting for approval: ``(display code, link)`` or ``None``."""
        if self.token_source is None:
            return None
        flow = self.token_source.active_flow()
        if flow is None:
            return None
        return settings.display_user_code(flow.user_code), flow.verification_uri_complete or flow.verification_uri

    @property
    def starting_sign_in(self) -> bool:
        return self._sign_in_task is not None

    @property
    def finding_for_sign_in(self) -> bool:
        """After Sign In: Durty Cloth Tool is being looked for, to approve the sign-in there."""
        return (self._browser_fallback_at is not None and not self.ready and self.state != SIGNING_IN
                and self.active_sign_in() is None)

    def start_sign_in(self) -> None:
        """Sign In in the Browser: starts (or reuses) the device sign-in; the browser opens once gta.clothing
        answered (see ``poll``)."""
        self._ensure_setup()
        assert self.token_source is not None
        if not self.online():
            raise auth.AuthError("offline", "online access is off")
        self.token_source.allow_sign_in()
        self.signed_out = False
        self.want_connected = True  # once signed in, connect (also after a sign-out ended the connection)
        active = self.active_sign_in()
        if active is not None:
            self.open_url(active[1])
            return
        if self._sign_in_task is None:
            self._sign_in_task = self.token_source.begin_device_sign_in()
        self._open_when_ready = True
        self.notice = None
        self.touch()

    def sign_in(self) -> None:
        """Sign In: connects, and Durty Cloth Tool's approval window asks the user to approve the sign-in. When
        Durty Cloth Tool is not found within :data:`BROWSER_FALLBACK_SECONDS`, the browser code is shown instead
        (``poll``); the code stays the same, so Durty Cloth Tool can still approve it once it is found."""
        self._ensure_setup()
        if not self.online():
            raise auth.AuthError("offline", "online access is off")
        session = self._session()
        self.want_connected = True
        self.dct_disconnected = False
        self.signed_out = False
        self.search_failed = False
        self.notice = None
        self.sign_in_status = None
        self._browser_fallback_at = time.monotonic() + self.BROWSER_FALLBACK_SECONDS
        session.sign_in()
        self.touch()

    def _check_browser_fallback(self, now: float) -> None:
        """After Sign In: show the browser code once it is clear that Durty Cloth Tool is not there to approve."""
        if self._browser_fallback_at is None:
            return
        if (self.ready or self.state == SIGNING_IN or self.active_sign_in() is not None
                or self._sign_in_task is not None or self.token_source is None):
            self._browser_fallback_at = None  # Durty Cloth Tool asks, or a code is already shown
            return
        handshaking = self.state in (HELLO, AUTHENTICATING)
        if handshaking or not (self.search_failed or now >= self._browser_fallback_at):
            return
        self._browser_fallback_at = None
        if self.online():
            self._sign_in_task = self.token_source.begin_device_sign_in()
            self._open_when_ready = False  # the code is shown; the user opens the page
            self.touch()

    def cancel_sign_in(self) -> None:
        if self.token_source is not None:
            self.token_source.cancel()
        if self._sign_in_task is not None:
            self._sign_in_task.cancel()
            self._sign_in_task = None
        self._open_when_ready = False
        self._browser_fallback_at = None
        self.sign_in_status = None
        self.touch()

    def sign_out(self) -> None:
        """Ends the gta.clothing session (when online) and forgets it here; DCT disconnects as well. The sign-out
        is remembered: no sign-in starts until the user asks for one."""
        self._ensure_setup()
        assert self.link_auth is not None
        self.disconnect()
        self.cancel_sign_in()
        online = self.online()
        if online:
            self._logout_task = self.link_auth.begin_logout()
            self.notice = Notice("INFO", msg("notice.signing-out"))
        else:
            self.link_auth.store.save({"signedOut": True})
            self.notice = Notice("WARNING", msg("notice.signed-out-local"))
        self.user_name = None
        self.signed_out = True
        self.touch()

    # ---- polling -------------------------------------------------------------------------------------

    def poll(self) -> float:
        """One timer step. Returns the seconds until the next step."""
        now = time.monotonic()
        self._polls += 1
        if self.session is not None:
            self.session.poll()  # also sends the answers to DCT's requests handled in the step before
        self._poll_tasks()
        self._check_browser_fallback(now)
        self._finish_opening()
        self._refresh_thumbnail()
        notice = self._open_notice
        if notice is not None and notice.level == "INFO" and now - self._open_notice_at > TextureStream.INFO_SECONDS:
            self._open_notice = None
            self.touch()
        try:
            self.stream.tick(now)
        except Exception as exc:  # noqa: BLE001 - stop the stream, show why, keep the link running
            traceback.print_exc()
            self.stream.fail(msg("live.failed", detail=f"{type(exc).__name__}: {exc}"))
            self.touch()
        try:
            self.model.tick(now)
        except Exception as exc:  # noqa: BLE001 - show why, keep the link running
            traceback.print_exc()
            self.model.status = Notice("ERROR", msg("model.failed", detail=f"{type(exc).__name__}: {exc}"))
            self.touch()
        try:
            if self.fitting.tick(now):
                self.touch()
        except Exception as exc:  # noqa: BLE001 - show why the fit stopped, keep the link running
            traceback.print_exc()
            self.fitting.run = None
            self.notice = Notice("ERROR", msg("notice.unexpected", detail=f"{type(exc).__name__}: {exc}"))
            self.touch()
        working = self.stream.active or self.model.pushing or self._model_import is not None or self.item_add.adding
        waiting = (self._sign_in_task is not None or self._logout_task is not None or self.active_sign_in() is not None
                   or self._browser_fallback_at is not None)
        state = self.session.state if self.session is not None else IDLE
        if state == READY and working:
            return 0.02
        if state in (HELLO, SIGNING_IN, AUTHENTICATING):
            return 0.05
        if state == READY or waiting or self.fitting.busy:
            return 0.1
        return 0.25

    def _remember_error(self, code: Optional[str]) -> None:
        if code:
            self.recent_errors.append(code)

    def _poll_tasks(self) -> None:
        task = self._sign_in_task
        if task is not None and task.poll():
            self._sign_in_task = None
            try:
                flow = task.result()
            except auth.AuthError as exc:
                self._open_when_ready = False
                self._remember_error(exc.code)
                self.notice = _error_notice(exc.code)
            else:
                self.notice = None  # the Sign In step shows the code
                if self._open_when_ready:
                    self._open_when_ready = False
                    self.open_url(flow.verification_uri_complete or flow.verification_uri)
            self.touch()
        task = self._logout_task
        if task is not None and task.poll():
            self._logout_task = None
            try:
                reached = bool(task.result().ended_on_server)
            except Exception:  # noqa: BLE001 - the server session could not be ended; forget it here anyway
                if self.link_auth is not None:
                    self.link_auth.store.save({"signedOut": True})
                reached = False
            self.notice = (Notice("INFO", msg("notice.signed-out")) if reached
                           else Notice("WARNING", msg("notice.signed-out-unreached")))
            self.touch()
        source = self.token_source
        # The flow itself, not active_flow(): the worker that receives the approval sets its access token before
        # this poll sees the request finish.
        flow = source.flow if source is not None else None
        if flow is None or flow.cancelled or (self.session is not None and self.session.state == SIGNING_IN):
            return  # nothing waiting, or the session polls the same sign-in itself
        try:
            token = flow.poll()  # never blocks: the request runs on a worker thread
        except auth.AuthError as exc:
            assert source is not None
            source.flow = None
            self._remember_error(exc.code)
            self.notice = _error_notice(exc.code)
            self.touch()
            return
        if token:
            assert source is not None
            source.flow = None
            self.refresh_account()
            self.notice = Notice("INFO", msg("notice.signed-in", name=self.user_name or "gta.clothing"))
            if self.want_connected and self.session is not None and self.session.state in (IDLE, STOPPED, WAITING):
                self.session.sign_in()
            self.touch()

    # ---- opening what DCT sends ("Edit in connected app") and the cloth's maps ------------------------

    def texture_busy(self) -> Optional[Msg]:
        """Why another texture cannot be opened right now (a live preview runs or saves), or ``None``."""
        if self.stream.saving:
            return msg("notice.wait-saving")
        if self.stream.active:
            return msg("open.stop-live-first")
        return None

    def _on_open_texture(self, request: HostOpenTexture) -> None:
        """``host.openTexture``: opens the map as an image linked to its cloth and starts its live preview. DCT hears
        ``ok`` as soon as the image exists, ``busy`` while another live preview runs or saves, and ``open-failed``
        when the image could not be made."""
        name = self.document_name(request.binding, request.target, request.name)
        if self.documents is None:
            request.refuse("not-supported")
            return
        if self.texture_busy() is not None:
            request.refuse("busy")
            self.open_notice = Notice("WARNING", msg("open.texture-busy", name=name))
            self.touch()
            return
        document = TextureDocument(dict(request.binding), request.target, name, request.width, request.height,
                                   request.pixels)
        self._open_texture(document, request)

    def _open_texture(self, document: TextureDocument, request: Optional[HostOpenTexture] = None) -> None:
        assert self.documents is not None
        try:
            opened = self.documents.open_texture(document)
        except Exception as exc:  # noqa: BLE001 - DCT hears open-failed, the panel says why
            if request is not None:
                request.refuse("open-failed")
            self.open_notice = Notice("ERROR", msg("open.texture-failed", name=document.name, detail=_detail(exc)))
            self.touch()
            return
        if request is not None and not request.accept():
            # DCT no longer waits for this (the connection changed): an image made for it goes again.
            self.documents.discard_texture(opened)
            self.open_notice = Notice("WARNING", settings.describe_close_reason("disconnected"))
            self.touch()
            return
        self.open_notice = Notice("INFO", msg("open.opened", name=document.name))
        self._keep_texture = (opened, self._polls)  # after DCT heard the answer (it can take a moment)
        try:
            self.stream.start(opened.source, document.target, opened.width, opened.height, opened.conversion,
                              document=opened.document, warning=opened.warning, binding=document.binding)
        except UserError as exc:
            self.stream.status = Notice("ERROR", exc.message)
        except LinkError as exc:
            self.stream.status = _error_notice(exc.code)
        self.touch()

    def open_map_problem(self, target: str) -> Optional[Msg]:
        """Why the Linked Cloth panel cannot open this map of its cloth right now, or ``None``."""
        if self.documents is None:
            return msg("notice.not-ready")
        if not self.ready:
            return msg("notice.connect-first")
        info = self.card_info()
        if info is None:
            return msg("notice.select-cloth")
        if info.targets and target not in info.targets:
            return msg(f"linked.map-missing.{target}")
        busy = self.texture_busy()
        if busy is not None:
            return busy
        if self.opening_map is not None:
            return msg("open.reading")
        problem = self.feature_problem(settings.FEATURE_SERVICES)
        if problem is not None:
            return msg("open.map-upsell") if problem.key in ("feature.needsUltimate", "feature.needsLicense") else problem
        return None

    def open_map(self, target: str) -> Request:
        """Reads a map of the Linked Cloth panel's cloth from DCT (``texture.read``) and opens it like a map DCT
        sent: as an image linked to the cloth, with its live preview running."""
        session = self.ready_session()
        if target not in protocol.LIVE_TARGETS:
            raise ValueError(f"unknown map {target!r}")
        problem = self.open_map_problem(target)
        if problem is not None:
            raise UserError(problem)
        info = self.card_info()
        assert info is not None
        binding = info.binding if "textureId" in info.binding else None
        request = session.read_texture(target, binding=binding)
        self.opening_map = target
        self.open_notice = None
        request.add_done_callback(self._on_map_read)
        self.touch()
        return request

    def _on_map_read(self, request: Request) -> None:
        self.opening_map = None
        if request.error is not None:
            code = request.error.code
            self.open_notice = (Notice("INFO", msg("open.map-upsell")) if code in ("needs-license", "needs-ultimate")
                                else _error_notice(code))
            self.touch()
            return
        header = request.result().header
        name = self.document_name(header["binding"], header["target"], header.get("name") or "")
        if self.documents is None or self.texture_busy() is not None:
            self.open_notice = Notice("WARNING", msg("open.texture-busy", name=name))  # started meanwhile
            self.touch()
            return
        self._open_texture(TextureDocument(dict(header["binding"]), header["target"], name, header["width"],
                                           header["height"], request.result().payload))

    def _on_open_model(self, request: HostOpenModel) -> None:
        """``host.openModel``: writes the files into the add-on's folder and imports them with Sollumz in the next
        timer step, after DCT heard ``ok``. ``dependency-missing`` without a usable Sollumz, ``busy`` while a model
        is pushed, saved or imported, ``open-failed`` when the files cannot be written."""
        model_file = next((name for name, _ in request.files if name.lower().endswith(bundle.MODEL_SUFFIX)), "")
        stem = model_file.split(".", 1)[0]  # the folder Sollumz reads from; DCT names the file after its data file
        opened = opened_model(request.header, stem)
        name = opened.name  # what the user calls the cloth, in every message
        if self.documents is None:
            request.refuse("not-supported")
            return
        problem = self.documents.model_problem()
        if problem is not None:
            request.refuse("dependency-missing")
            self.model.open_notice = Notice("WARNING", msg("open.model-needs-sollumz", name=name, problem=problem))
            self.touch()
            return
        if self._model_import is not None or self.model.pushing or self.model.busy is not None:
            request.refuse("busy")
            self.model.open_notice = Notice("WARNING", msg("open.model-busy", name=name))
            self.touch()
            return
        try:
            folder, directory = self._write_model_files(stem, model_file, request.files)
        except (OSError, ValueError) as exc:
            request.refuse("open-failed")
            self.model.open_notice = Notice("ERROR", msg("open.model-failed", name=name, detail=_detail(exc)))
            self.touch()
            return
        if not request.accept():  # DCT no longer waits for this (the connection changed): nothing is imported
            self._remove_model_folder(folder)
            self.model.open_notice = Notice("WARNING", settings.describe_close_reason("disconnected"))
            self.touch()
            return
        # The files are in place and the import runs in the next step, after DCT heard the answer.
        self._model_import = _ModelImport(request, folder, directory, model_file, dict(request.binding), opened,
                                          self._polls)
        self.model.open_notice = Notice("INFO", msg("open.model-importing", name=name))
        self.touch()

    def _write_model_files(self, name: str, model_file: str,
                           files: List[Any]) -> "tuple[pathlib.Path, pathlib.Path]":
        """``<temporary folder>/dct-open-<random>/<model>/<model>.ydd.xml`` with its textures in ``<model>/`` beside
        it, the folder Sollumz reads them from. Each open gets a new folder of its own (:func:`temporary_folder`,
        short whatever the Blender user folder), so Sollumz never takes a texture it loaded for an earlier open of the
        same model. Every name is a bare file name and is joined inside its folder only. Returns this open's folder
        and the model's."""
        folder = temporary_folder("open", self.temp_root)
        self._model_folders.add(folder)
        try:
            directory = _inside(folder, name)
            directory.mkdir()
            textures = _inside(directory, name)
            for file_name, data in files:
                if file_name == model_file:
                    target = _inside(directory, file_name)
                else:
                    textures.mkdir(exist_ok=True)
                    target = _inside(textures, file_name)
                with open(target, "xb") as handle:
                    handle.write(data)
        except BaseException:
            self._remove_model_folder(folder)
            raise
        return folder, directory

    def _finish_opening(self) -> None:
        """Work that waits until DCT heard the answer to its request: importing a model, keeping a texture's
        pixels with the Blender file."""
        keep = self._keep_texture
        if keep is not None and keep[1] < self._polls:
            self._keep_texture = None
            try:
                assert self.documents is not None
                self.documents.keep_texture(keep[0])
            except Exception:  # noqa: BLE001 - the image stays usable; only saving it with the file is up to the user
                traceback.print_exc()
        job = self._model_import
        if job is None or job.poll_number >= self._polls:
            return
        self._model_import = None
        try:
            assert self.documents is not None
            imported = self.documents.import_model(job.directory, job.model_file, job.binding, job.opened)
        except Exception as exc:  # noqa: BLE001 - DCT already heard ok; the panel says what went wrong
            self._remove_model_folder(job.folder)
            self.model.open_notice = Notice("ERROR", msg("open.model-failed", name=job.name, detail=_detail(exc)))
            self.touch()
            return
        self.model.open_notice = (Notice("WARNING", msg("open.model-warnings", name=imported.name))
                                  if imported.warnings else Notice("INFO", msg("open.opened", name=imported.name)))
        if imported.scene_settings is not None:
            # Editing that starts from Durty Cloth Tool is live: each change is sent again, unless the user turned
            # Push Automatically off in this scene before.
            turn_on_auto_push(imported.scene_settings)
        try:
            imported.push()
        except UserError as exc:
            self.model.status = Notice("ERROR", exc.message)
        except LinkError as exc:
            self.model.status = _error_notice(exc.code)
        self.touch()

    def release_model_files(self) -> None:
        """Removes the files of opened models (Blender keeps what it imported), except an import still to run."""
        keep = self._model_import.folder if self._model_import is not None else None
        for folder in list(self._model_folders):
            if folder != keep:
                self._remove_model_folder(folder)

    def _remove_model_folder(self, folder: pathlib.Path) -> None:
        self._model_folders.discard(folder)
        shutil.rmtree(folder, ignore_errors=True)

    def _remove_stale_model_files(self) -> None:
        """Files of opened models an earlier session left behind (Blender closed before the model was discarded), in
        the temporary folder and where earlier versions kept them. Only folders the add-on made are removed (see
        :func:`_opened_model_folder`), and nothing behind a link."""
        for entry in stale_temporary_folders("open", self.STALE_MODEL_FILES_SECONDS, self.temp_root):
            if _opened_model_folder(entry):
                shutil.rmtree(entry, ignore_errors=True)
        base = self.data_dir / MODELS_FOLDER if self.data_dir is not None else None
        if base is None or _is_link(base) or not base.is_dir():
            return
        cutoff = time.time() - self.STALE_MODEL_FILES_SECONDS
        for entry in base.iterdir():
            try:
                if _opened_model_folder(entry) and entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                continue  # another Blender may be using it; it goes with the next start

    # ---- the cloth's picture -------------------------------------------------------------------------

    def _refresh_thumbnail(self) -> None:
        """Asks DCT for the picture of the Linked Cloth panel's cloth whenever that cloth or variation changes."""
        info = self.card_info() if self.ready else None
        key = None
        if info is not None:
            key = (info.binding.get("clothId", "").lower(), info.binding.get("textureId", "").lower())
        if key == self._thumbnail_key:
            return
        pending = self._thumbnail_request
        if pending is not None and not pending.done:
            return  # asked again once DCT answered
        self._thumbnail_key = key
        self._thumbnail_unreadable = False
        self._set_thumbnail(None)
        if info is None or self.session is None or self.feature_problem(settings.FEATURE_SERVICES) is not None:
            return
        binding = info.binding if "textureId" in info.binding else None
        try:
            request = self.session.request_thumbnail(self.THUMBNAIL_SIZE, binding=binding)
        except (LinkError, ValueError):
            return  # no picture; the panel shows the cloth without one
        self._thumbnail_request = request
        request.add_done_callback(lambda done, key=key: self._on_thumbnail(done, key))

    def _on_thumbnail(self, request: Request, key: tuple) -> None:
        if key != self._thumbnail_key or request.error is not None:
            return
        result = request.result()
        self._thumbnail_unreadable = getattr(result, "code", None) == "unsupported-format"
        self._set_thumbnail(result if getattr(result, "ok", False) else None)

    def _set_thumbnail(self, thumbnail: Optional[Thumbnail]) -> None:
        if thumbnail is None and self.thumbnail is None:
            return
        self.thumbnail = thumbnail
        if self.on_thumbnail is not None:
            try:
                self.on_thumbnail(thumbnail)
            except Exception:  # noqa: BLE001 - a picture must never stop the link
                traceback.print_exc()
        self.touch()

    # ---- session events ------------------------------------------------------------------------------

    def _on_state(self, state: str) -> None:
        self.state = state
        if state == HELLO:
            self.dct_seen = True
        elif state == WAITING and not self.dct_seen:
            self.search_failed = True
        if state != SIGNING_IN:
            self.sign_in_prompt = None
        self.touch()

    def _forget_lost_connection_notes(self) -> None:
        """The status explains the connection now; the panels' "connection lost" notes would only repeat it."""
        lost = settings.describe_close_reason("disconnected")
        for part in (self.stream, self.model):
            if part.status is not None and part.status.message == lost:
                part.status = None

    def _on_ready(self, welcome: Dict[str, Any]) -> None:
        self._forget_lost_connection_notes()
        self.signed_out = False
        self.dct_signed_out = False
        self.dct_disconnected = False
        self.sign_in_status = None
        self.notice = None
        if self.token_source is not None and self.token_source.active_flow() is None:
            self.token_source.flow = None
        self.refresh_account()
        assert self.session is not None
        asked_at = self._context_events
        self.session.context().add_done_callback(lambda done: self._on_context(done, asked_at))
        self.touch()

    def _on_context(self, request: Request, asked_at: Optional[int] = None) -> None:
        if request.error is not None:
            return
        if asked_at is not None and asked_at != self._context_events:
            # Durty Cloth Tool answers the context request and sends its context events separately: this snapshot
            # was read before a change whose event.selection or event.project arrived first and holds the newer state.
            return
        message = request.result()
        self._project_seen(message.get("project"))
        self.focused = message.get("focused")
        self._remember_cloth(self.focused)
        self.touch()

    def _on_sign_in(self, prompt: SignInPrompt) -> None:
        self.sign_in_prompt = prompt
        if prompt.assisted_by_dct is True:
            self.sign_in_status = Notice("INFO", msg("setup.sign-in.approved"))
        elif prompt.assisted_by_dct is False:
            self.sign_in_status = Notice("WARNING", msg("setup.sign-in.declined"))
        else:
            self.sign_in_status = Notice("INFO", msg("setup.sign-in.asked"))
        self.touch()

    def _on_signed_out(self) -> None:
        self.signed_out = True
        self.user_name = None
        self.notice = None  # the Sign In step says it
        self.touch()

    def _on_dct_signed_out(self) -> None:
        self.dct_signed_out = True
        self._forget_lost_connection_notes()
        self.touch()

    def _on_dct_disconnected(self) -> None:
        """The user disconnected this app in Durty Cloth Tool. The session stopped and nothing connects again by
        itself (not even Connect Automatically): only the user's Connect or Sign In does."""
        self.want_connected = False
        self.dct_disconnected = True
        self.dct_signed_out = False
        self.notice = None  # the status says it, with Connect
        self._forget_lost_connection_notes()
        self.touch()

    def _on_selection(self, message: Dict[str, Any]) -> None:
        self._context_events += 1
        self.focused = message.get("focused")
        self._remember_cloth(self.focused)
        named = str((self.focused or {}).get("clothId") or "").lower()
        if self._thumbnail_unreadable and self._thumbnail_key is not None and named == self._thumbnail_key[0]:
            # The cloth is named again: its picture may have been repaired since, so it is asked for once more.
            self._thumbnail_key = None
            self._thumbnail_unreadable = False
        self.touch()

    def _on_project(self, message: Dict[str, Any]) -> None:
        # Durty Cloth Tool 4.0.6 and earlier send this with every context change: only another project (or none)
        # counts, so the cloth details and the card's picture stay for the project already held.
        self._context_events += 1
        if self._project_seen(message.get("project")):
            self._remember_cloth(self.focused)
            self.touch()

    def _project_seen(self, project: Optional[Dict[str, Any]]) -> bool:
        """A project Durty Cloth Tool named; whether it is another one than the one held (by name, or none). What
        it said about the last project's cloths does not hold for another one, and the card's picture is asked for
        again."""
        changed = (self.project or {}).get("name") != (project or {}).get("name")
        self.project = project
        if project is None:
            self.focused = None
        if changed:
            self._clothes.clear()
            self._thumbnail_key = None
            self._thumbnail_unreadable = False
        return changed

    def _on_incompatible(self, message: Dict[str, Any]) -> None:
        self.incompatible = message
        self._remember_error(message.get("code"))
        self.touch()

    def _on_error(self, error: LinkError) -> None:
        code = error.code
        self._remember_error(code)
        if code == "dct-signed-out":
            self.dct_signed_out = True
            self.touch()
            return
        if code in settings.SIGNED_OUT_CODES:
            self.user_name = None
        if code in ("token-invalid", "signed-out"):
            return  # the session refreshes and retries by itself; signed-out has its own event
        if self.incompatible is not None and code == self.incompatible.get("code"):
            return  # the status explains it, with what to update
        retrying = ("disconnected", "busy", "rate-limited", "assertion-invalid", "authentication-failed",
                    "untrusted-endpoint")  # the session tries again by itself
        level = "WARNING" if code in retrying else "ERROR"
        self.notice = Notice(level, settings.describe_error(code))
        self.touch()

    def _on_disconnected(self, code: Optional[int], reason: str) -> None:
        self.project = None
        self.focused = None
        self.opening_map = None
        self._keep_texture = None
        self._thumbnail_key = None
        self._thumbnail_request = None
        self._set_thumbnail(None)
        self.stream.on_disconnected()
        self.model.on_disconnected()
        self.touch()


_STATE_KEYS = frozenset(f"state.{s}" for s in ("idle", "connecting", "waiting", "hello", "signing-in", "authenticating"))

__all__ = [
    "DocumentHost",
    "FocusInfo",
    "ImportedModel",
    "LinkController",
    "ModelPush",
    "Notice",
    "OpenedImage",
    "TextureDocument",
    "TokenSource",
    "TextureStream",
    "binding_of",
    "same_binding",
]
