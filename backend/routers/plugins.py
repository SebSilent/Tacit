"""HTTP surface for the plugin manager."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import mounts, plugin_manager, profiles

router = APIRouter()


def _ok(**kw):
    return {"ok": True, **kw}


def _fail(error: str):
    return JSONResponse({"ok": False, "error": error})


@router.get("/api/plugins")
async def list_plugins():
    return _ok(plugins=plugin_manager.list_plugins(), impact=plugin_manager.token_impact(),
               mounts=mounts.prefixes())


@router.post("/api/plugins/install")
async def install(request: Request):
    """Install raw archive bytes without a multipart dependency.

    The browser sends the selected file as the request body and its name in
    `X-Tacit-Filename`; no temporary upload is left behind. The manager applies
    the size limit before extraction and never imports the uploaded code here.
    """
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    if length > plugin_manager.ARCHIVE_MAX_BYTES:
        return _fail("the archive is larger than 64 MiB")
    filename = request.headers.get("x-tacit-filename") or request.query_params.get("filename", "")
    res = plugin_manager.install_archive(filename, await request.body())
    return res if res.get("ok") else _fail(res.get("error") or "install failed")


@router.post("/api/plugins/{plugin_id}/enable")
async def enable(plugin_id: str):
    res = plugin_manager.enable(plugin_id)
    if res.get("ok") and plugin_id == "bonsai":
        applied = profiles.apply("bonsai")
        res["profile"] = applied.get("active") if applied.get("ok") else None
    if res.get("ok"):
        res["mounts"] = mounts.refresh()   # serve a plugin sub-app without a restart
    return res if res.get("ok") else _fail(res.get("error") or "could not enable")


@router.post("/api/plugins/{plugin_id}/disable")
async def disable(plugin_id: str):
    res = plugin_manager.disable(plugin_id)
    if res.get("ok") and plugin_id == "bonsai":
        profiles.deactivate("bonsai")
        res["profile"] = profiles.load().get("active")
    if res.get("ok"):
        res["mounts"] = mounts.refresh()   # unmount the plugin's sub-app
    return res if res.get("ok") else _fail(res.get("error") or "could not disable")


@router.get("/api/plugins/{plugin_id}/settings")
async def get_settings(plugin_id: str):
    res = plugin_manager.settings_of(plugin_id)
    return res if res.get("ok") else _fail(res.get("error") or "unknown plugin")


@router.put("/api/plugins/{plugin_id}/settings")
async def put_settings(plugin_id: str, request: Request):
    res = plugin_manager.save_settings(plugin_id, await request.json())
    return res if res.get("ok") else _fail(res.get("error") or "could not save settings")


@router.get("/api/plugins/{plugin_id}/logs")
async def logs(plugin_id: str):
    return _ok(id=plugin_id, logs=plugin_manager.logs(plugin_id))
