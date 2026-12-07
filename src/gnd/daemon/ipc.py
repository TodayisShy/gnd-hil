import asyncio
import json
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from gnd.harbor.timing import Operation

HOST = "127.0.0.1"
LOCAL_HTTP = build_opener(ProxyHandler({}))


def token_path(cfg):
    return cfg.root / ".gnd" / f"ipc-{cfg.runtime.http_port}.token"


def request(cfg, route: str, **data):
    token = token_path(cfg).read_text(encoding="ascii").strip()
    call = Request(f"http://{HOST}:{cfg.runtime.http_port}/{route}",
                   data=json.dumps(data).encode(), method="POST",
                   headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with LOCAL_HTTP.open(call, timeout=120) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            raise RuntimeError(json.load(exc)["error"]) from exc
    Operation.model_validate(result["operation"])
    return result


async def async_request(cfg, route: str, **data):
    import httpx

    token = await asyncio.to_thread(token_path(cfg).read_text, encoding="ascii")
    async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
        response = await client.post(f"http://{HOST}:{cfg.runtime.http_port}/{route}", json=data,
                                     headers={"Authorization": f"Bearer {token.strip()}"})
    result = response.json()
    if response.is_error:
        raise RuntimeError(result["error"])
    Operation.model_validate(result["operation"])
    return result
