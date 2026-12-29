"""Open WebUI for live_sim.py. Attachments may come from the pretend BlueChatBox (plain http on this computer)."""
if __name__ == "__main__":  # Open WebUI's worker processes import this file again
    import importlib.util, os
    if "/app/backend" not in (importlib.util.find_spec("open_webui").origin or ""):  # not in the Docker image
        os.environ["FROM_INIT_PY"] = "true"  # as `open-webui serve` does
    import open_webui_bluechatbox.base as base
    base.is_allowed_attachment_url = lambda u, b=None: u.startswith("http://127.0.0.1:9100/")
    base.TASK_CARD_AFTER_SECONDS = 4
    import uvicorn
    uvicorn.run("open_webui.main:app", host="127.0.0.1", port=9200, log_level="info")
