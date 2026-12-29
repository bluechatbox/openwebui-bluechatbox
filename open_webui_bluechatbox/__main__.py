"""python -m open_webui_bluechatbox status | disconnect | accept-off   (where Open WebUI runs)"""

import asyncio
import sys

from .client import BcbClient, clear_state, is_connected_state, load_state, state_dir, state_path


async def _status() -> int:
    state = load_state()
    if not is_connected_state(state):
        print("Not connected.")
        return 1
    print(f"{state.get('agent_name')}, connected to {state.get('owner_name') or state.get('owner_user_id')}. Kept in {state_path()}")
    c = BcbClient(state)
    try:
        await c.call_raw("whoami")
        print("BlueChatBox accepts its sign-in.")
        return 0
    except Exception as e:
        print(f"BlueChatBox: {e}")
        return 1
    finally:
        await c.aclose()


def main(argv: list[str]) -> int:
    what = argv[0] if argv else ""
    if what == "status":
        return asyncio.run(_status())
    if what == "disconnect":
        print("Forgot the sign-in." if clear_state() else "It wasn't connected.")
        print("Remove the agent itself in BlueChatBox under Settings > AI agents.")
        return 0
    if what == "accept-off":
        from .e2e import accept_off_locally

        accept_off_locally(state_dir() / "e2e")
        print("OK. This Open WebUI may send unencrypted again while BlueChatBox shows encryption as off.")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
