"""UI-check server: real web app, mock agent that 'thinks' for 60 s, no auth."""
import asyncio, functools, os, sys
from agent_bridge.cli import _build_parser, main
from agent_bridge.config import load_config

parser = _build_parser()
args = parser.parse_args()
config = load_config(args.config, args.env)
host = getattr(args, "host", None) or config.host
if (
    (args.command or "serve") != "serve"
    or config.provider_mode != "mock"
    or host not in {"127.0.0.1", "localhost", "::1"}
):
    parser.error("UI-check helper requires mock mode and a loopback-only serve command")

from agent_bridge import runner as R
_orig = R.Runner.run_turn if hasattr(R, "Runner") else None
cls = next(v for v in vars(R).values() if isinstance(v, type) and hasattr(v, "run_turn"))
orig = cls.run_turn
class _Delay:
    """Think-time the Stop button can cancel.

    The old Unix ``sleep`` subprocess returns at once on Windows, so the mock
    turn ends and ``#turn-poll`` is hidden before the check comes back.
    ``kill()`` is what Stop calls (via ``kill_process_tree``).
    """

    def __init__(self, delay):
        self.returncode = None
        self.pid = None
        self._done = asyncio.Event()
        self._task = asyncio.create_task(self._sleep(delay))

    async def _sleep(self, delay):
        try:
            await asyncio.sleep(delay)
            if self.returncode is None:
                self.returncode = 0
        except asyncio.CancelledError:
            if self.returncode is None:
                self.returncode = 1
        finally:
            self._done.set()

    def kill(self):
        if self.returncode is None:
            self.returncode = 1
        if not self._task.done():
            self._task.cancel()

    async def wait(self):
        await self._done.wait()
        return self.returncode


async def slow(self, profile, prompt, *a, **k):
    if self.mock_mode or profile.kind == "mock":
        delay = float(os.environ.get("UICHECK_DELAY", "60"))
        proc = _Delay(delay)
        on_proc = k.get("on_proc")
        if on_proc:
            on_proc(proc)
        await proc.wait()
        if proc.returncode != 0:
            return R.TurnResult(ok=False, reply="", error="stopped",
                                failure_class=R.F.CANCELLED)
    return await orig(self, profile, prompt, *a, **k)
cls.run_turn = slow
import agent_bridge.web.app as web_app
web_app.create_app = functools.partial(web_app.create_app, skip_auth=True)
from agent_bridge.cli import main
sys.exit(main(sys.argv[1:]))
