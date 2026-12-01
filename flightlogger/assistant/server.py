"""Local MCP server (streamable HTTP on 127.0.0.1) that lets Claude Code read the open flight.

The tools only read the flight; the one exception, save_vehicle_profile, writes the drone
memory in FlightLogger's config folder. Every tool first takes a snapshot on the GUI thread (via the bridge);
the numeric work then runs on the server's worker threads.
"""
import asyncio
import functools
import math
import os
import socket
import tempfile
import threading
import time
from pathlib import Path

from .bridge import GuiBridge

_PROMPT_FILE = Path(__file__).with_name("tuning_review.md")
LOCAL_PROMPT_NAME = "tuning_review_local.md"   # optional, in the config folder, never in git


class AssistantError(RuntimeError):
    """The server could not be started (port busy, mcp missing, ...)."""


def _clean(v):
    """JSON-safe copy: numpy scalars/arrays to Python, NaN/inf to None."""
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if hasattr(v, "tolist"):
        return _clean(v.tolist())
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, (str, int, bool)) or v is None:
        return v
    return str(v)


def _snapshot(window) -> dict:
    """GUI thread: everything the tools need from the window."""
    log = window.log
    if log is None:
        raise ValueError("No flight log is open in FlightLogger")
    pb = window.clock
    sync = pb.sync
    video = window.video_panel.video_path
    return {
        "log": log,
        "file": log.path.name,
        "notes": len(window.visible_notes()),
        "cursor_t": float(window.bus.t),
        "video_path": video,
        "synced": bool(video) and (bool(sync.points) or sync.offset != 0.0),
        "sync_offset": float(sync.offset),
        "sync_scale": float(sync.scale),
    }


def _notes(window) -> list:
    if window.log is None:
        raise ValueError("No flight log is open in FlightLogger")
    return [{"t": n.t, "t_end": n.t_end, "title": n.title, "text": n.text,
             "category": n.category, "general": n.general} for n in window.visible_notes()]


def _plots(window) -> list:
    out = []
    for panel, _dw in window.panels.values():
        for pl in panel.plots:
            out.append({"panel": panel.title, "graph_id": pl.graph.id if pl.graph else None,
                        "title": pl.title})
    return out


def _render_plot(window, graph: str, path: str):
    want = graph.strip().lower()
    found = None
    for panel, _dw in window.panels.values():
        for pl in panel.plots:
            gid = pl.graph.id if pl.graph else None
            if gid is not None and gid.lower() == want:
                found = pl
                break
            if found is None and pl.title.strip().lower() == want:
                found = pl
        else:
            continue
        break
    if found is None:
        raise ValueError(f"No plot matches '{graph}'. Call list_plots to see graph ids and titles.")
    from ..plots.plot_edit import export_light
    export_light(found, path, width=1200)


def _tool(fn):
    """Server-side tool wrapper: report analysis errors as clean tool errors."""
    from mcp.server.mcpserver.exceptions import ToolError

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except KeyError as e:
            raise ToolError(f"Not in this log: {e.args[0] if e.args else e}. "
                            "Call list_topics to see what is logged.") from None
        except (ValueError, TimeoutError, FileNotFoundError, RuntimeError) as e:
            raise ToolError(str(e)) from None
    return wrapper


class AssistantServer:
    def __init__(self, window, port: int | None = None, vehicle_store=None):
        self.window = window
        self._vehicle_store = vehicle_store
        from . import DEFAULT_PORT
        self.port = int(port if port is not None else DEFAULT_PORT)
        self._bridge: GuiBridge | None = None
        self._server = None
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    # --- lifecycle ---
    def start(self) -> None:
        if self.running:
            return
        try:
            import uvicorn
            from mcp.server.mcpserver import MCPServer
            from mcp.server.transport_security import TransportSecuritySettings
        except ImportError as e:
            raise AssistantError("The Claude assistant needs the 'mcp' package: "
                                 "pip install 'flightlogger[assistant]'") from e
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", self.port))
        except OSError as e:
            raise AssistantError(
                f"Port {self.port} is already used by another program ({e.strerror or e}). "
                f"Close that program, or set another port with the settings key claude_mcp_port "
                f"and register the new address in Claude Code.") from e
        finally:
            probe.close()

        self._bridge = GuiBridge(self.window)
        mcp = self._build(MCPServer)
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"127.0.0.1:{self.port}", f"localhost:{self.port}"],
            allowed_origins=[f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"])
        app = mcp.streamable_http_app(transport_security=security, host="127.0.0.1")
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning",
                                lifespan="on")
        self._server = uvicorn.Server(config)
        self._error = None

        def run():
            try:
                asyncio.run(self._server.serve())
            except BaseException as e:   # reported through start()
                self._error = e

        self._thread = threading.Thread(target=run, name="flightlogger-mcp", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._server.started:
                return
            if not self._thread.is_alive():
                break
            time.sleep(0.02)
        reason = self._error or "the server did not start"
        self.stop()
        raise AssistantError(f"Could not start the Claude assistant server: {reason}")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = self._thread = None

    # --- tools ---
    def _snap(self) -> dict:
        return self._bridge.call(_snapshot, self.window)

    def _build(self, MCPServer):
        from mcp.server.mcpserver import Image
        from . import analysis, frames, vehicles

        mcp = MCPServer(
            "flightlogger",
            instructions="Read access to the PX4 flight log currently open in FlightLogger, plus a "
                         "per-drone memory (get_vehicle_profile / save_vehicle_profile). "
                         "Times are seconds from log start. Start with get_vehicle_profile, "
                         "then get_flight_overview.")
        srv = self

        def tool(fn):
            return mcp.tool()(_tool(fn))

        def store():
            if srv._vehicle_store is None:
                srv._vehicle_store = vehicles.VehicleStore()
            return srv._vehicle_store

        def _summary(p):
            return {"name": p["name"], "slug": p["slug"], "hardware": p.get("hardware"),
                    "airframe": p.get("airframe"), "last_updated": p.get("updated")}

        @tool
        def get_vehicle_profile() -> dict:
            """Call this FIRST in every review. Recognises the vehicle of the open log (by the
            flight controller's unique ID) and returns what FlightLogger remembers about it:
            status "known", "unknown_board_similar_profiles" or "new"; for a known drone its
            notes (setup, known issues, earlier tuning decisions), recent review history and the
            tuning parameters that changed since the last review."""
            s = srv._snap()
            log = s["log"]
            st = store()
            ident = vehicles.identity(log)
            prof, cands = st.match(ident)
            out = {"identity": ident, "log_file": s["file"]}
            if prof is not None:
                cur = vehicles.tuning_params(log)
                fw_then, fw_now = prof.get("firmware"), ident["firmware"]
                out.update(
                    status="known",
                    profile={**_summary(prof), "firmware_at_last_review": fw_then},
                    notes=st.notes(prof["slug"]),
                    recent_history=prof.get("history", [])[-10:],
                    params_changed_since_last_review={
                        **vehicles.param_diff(prof, cur), "snapshot_log": prof.get("snapshot_log")},
                    firmware_changed=fw_then != fw_now)
            elif cands:
                out.update(
                    status="unknown_board_similar_profiles",
                    candidates=[{**_summary(c), "notes_start": st.notes(c["slug"])[:300]}
                                for c in cands],
                    instruction="This board is not known, but profiles with the same hardware "
                                "and airframe exist. Ask the pilot whether this is one of them "
                                "(e.g. after a flight-controller swap). If yes, call "
                                "save_vehicle_profile with link_to=<slug>; if it is a different "
                                "drone, treat it as new.")
            else:
                out.update(
                    status="new",
                    instruction="No profile for this vehicle yet. Build notes from the overview "
                                "and parameters, and ask the pilot once, briefly, for what the log "
                                "cannot tell: frame size, props, motors, ESCs, battery, companion "
                                "computer, sensors (LiDAR, optical flow, ...), payload. Then call "
                                "save_vehicle_profile with a name and the notes.")
            return _clean(out)

        @tool
        def save_vehicle_profile(notes: str | None = None, history_summary: str | None = None,
                                 name: str | None = None, link_to: str | None = None) -> dict:
            """Call at the END of a review, and whenever the pilot tells you something about the
            setup. notes: REPLACES the whole notes text, so send the full updated notes (concise:
            setup, known issues, tuning decisions and their outcome, open questions; max 8000
            characters). history_summary: one line (max 300 characters) for this review: what
            was found / changed. name: required for a new vehicle. link_to: slug of an existing
            profile to add this board to (flight-controller swap). Also stores the current tuning
            parameters as the baseline for the next review. Writes only into FlightLogger's
            config folder."""
            s = srv._snap()
            log = s["log"]
            st = store()
            prof = st.save(vehicles.identity(log), s["file"], vehicles.tuning_params(log),
                           notes=notes, name=name, history_summary=history_summary,
                           link_to=link_to)
            return _clean({"saved": _summary(prof), "firmware": prof.get("firmware"),
                           "history_entries": len(prof.get("history", [])),
                           "folder": str(st.folder(prof["slug"]))})

        @tool
        def get_flight_overview() -> dict:
            """Overview of the open flight: duration, flight window (takeoff to landing), vehicle,
            firmware, flight modes, key statistics, plus the log file name, number of visible
            notes, whether a video is loaded and synced, and the current cursor time."""
            s = srv._snap()
            out = analysis.flight_overview(s["log"])
            out["log_file"] = s["file"]
            out["visible_notes"] = s["notes"]
            out["video_loaded"] = bool(s["video_path"])
            out["video_synced"] = s["synced"]
            out["cursor_time_s"] = s["cursor_t"]
            return _clean(out)

        @tool
        def get_notes() -> dict:
            """The pilot's notes on this flight (visible ones): time t (and t_end for a span),
            title, text, category, and whether it is a general note about the whole flight.
            Read these first: they say what the pilot saw and where to look."""
            srv._snap()
            return {"notes": _clean(srv._bridge.call(_notes, srv.window))}

        @tool
        def get_axis_tracking(axis: str, level: str = "rate", t_start: float | None = None,
                              t_end: float | None = None) -> dict:
            """Setpoint tracking of one control loop: how well the measured value follows the
            setpoint (error statistics, lag, overshoot, oscillation, downsampled series).

            axis: "roll", "pitch" or "yaw". level: "rate" (angular rate loop) or "attitude".
            t_start / t_end: log seconds; default is the whole flight window."""
            s = srv._snap()
            return _clean(analysis.axis_tracking(s["log"], axis, level, t_start, t_end))

        @tool
        def get_spectrum(signal: str, t_start: float | None = None, t_end: float | None = None) -> dict:
            """Frequency spectrum (FFT) of a signal with its strongest peaks, for noise and
            oscillation analysis.

            signal: a preset such as "gyro_roll", "gyro_pitch", "gyro_yaw", "accel_z", or any
            logged field as "topic:instance/field" (see list_topics). t_start / t_end: log
            seconds; default is the whole flight window."""
            s = srv._snap()
            return _clean(analysis.spectrum(s["log"], signal, t_start, t_end))

        @tool
        def get_actuators(t_start: float | None = None, t_end: float | None = None) -> dict:
            """Motor/actuator output statistics: mean level per motor, imbalance, time spent
            saturated at the limits. t_start / t_end: log seconds; default is the flight window."""
            s = srv._snap()
            return _clean(analysis.actuators(s["log"], t_start, t_end))

        @tool
        def get_vibration(t_start: float | None = None, t_end: float | None = None) -> dict:
            """Vibration metrics from the accelerometer/gyro (RMS, peaks, dominant frequencies).
            t_start / t_end: log seconds; default is the flight window."""
            s = srv._snap()
            return _clean(analysis.vibration(s["log"], t_start, t_end))

        @tool
        def get_params(pattern: str = "*", only_changed: bool = False) -> dict:
            """Parameters stored in the log. pattern: glob such as "MC_ROLL*" or "IMU_*CUTOFF"
            (case-insensitive). only_changed: only parameters that differ from the default.
            Only suggest changes for parameters you have read with this tool."""
            s = srv._snap()
            return _clean(analysis.params(s["log"], pattern, only_changed))

        @tool
        def list_topics() -> dict:
            """The logged uORB topics with instances, fields and sample rates; use the names to
            build "topic:instance/field" keys for get_signal and get_spectrum."""
            s = srv._snap()
            return {"topics": _clean(analysis.list_topics(s["log"]))}

        @tool
        def get_signal(key: str, t_start: float | None = None, t_end: float | None = None,
                       max_points: int = 500) -> dict:
            """A downsampled time series plus statistics of one logged field.

            key: "topic:instance/field" (see list_topics). t_start / t_end: log seconds; default
            is the flight window. max_points: at most this many samples are returned."""
            s = srv._snap()
            return _clean(analysis.signal(s["log"], key, t_start, t_end, max_points))

        @tool
        def list_plots() -> dict:
            """The plots currently shown in FlightLogger: [{panel, graph_id, title}]. Use
            graph_id or title with render_plot."""
            srv._snap()
            return {"plots": _clean(srv._bridge.call(_plots, srv.window))}

        @tool
        def render_plot(graph: str) -> Image:
            """Render one of the plots shown in FlightLogger as a PNG image (with the user's
            current signals and zoom). graph: a graph_id or title from list_plots."""
            srv._snap()
            fd, path = tempfile.mkstemp(suffix=".png", prefix="flightlogger_plot_")
            os.close(fd)
            try:
                srv._bridge.call(_render_plot, srv.window, graph, path, timeout=30.0)
                return Image(data=Path(path).read_bytes(), format="png")
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass

        @tool
        def get_video_frames(times: list[float]) -> list:
            """Video frames at the given log times (seconds from log start; at most 6), to see
            what the vehicle did. Needs a video that is synced to the log. Use sparingly, after
            the numbers or the notes point to a moment."""
            if not times:
                raise ValueError("Give at least one time")
            if len(times) > 6:
                raise ValueError("At most 6 frames per call")
            s = srv._snap()
            if not s["video_path"]:
                raise ValueError("No video is loaded in FlightLogger")
            if not s["synced"]:
                raise ValueError("The video is not synced to the log yet (sync it in FlightLogger)")
            vt = [s["sync_offset"] + s["sync_scale"] * float(t) for t in times]
            if any(v < 0 for v in vt):
                raise ValueError("A requested time lies before the start of the video")
            jpgs = frames.grab_frames(s["video_path"], vt)
            out: list = []
            for t, v, jpg in zip(times, vt, jpgs):
                out.append(f"Frame at log time {t:.2f} s (video time {v:.2f} s)")
                out.append(Image(data=jpg, format="jpeg"))
            return out

        @mcp.prompt(name="tuning_review", title="Tuning review",
                    description="Review the open flight and suggest conservative PX4 tuning changes.")
        def tuning_review(focus: str = "") -> str:
            text = _PROMPT_FILE.read_text(encoding="utf-8")
            # Personal additions (e.g. where to publish the review) stay out of the repo.
            from ..project import config_dir
            local = Path(config_dir()) / LOCAL_PROMPT_NAME
            if local.is_file():
                text += "\n\n" + local.read_text(encoding="utf-8").strip() + "\n"
            if focus.strip():
                text += f"\n\n## Focus for this review\n\n{focus.strip()}\n"
            return text

        return mcp
