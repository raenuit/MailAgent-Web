"""只校验本机请求地址和浏览器来源，不建立用户会话。"""
from fastapi import FastAPI, Request, Response


def install_access_checks(app: FastAPI, port: int) -> None:
    host = f"127.0.0.1:{port}"
    origin = f"http://{host}"

    @app.middleware("http")
    async def protect(request: Request, call_next):
        headers = request.headers
        if headers.getlist("host") != [host]:
            return Response(status_code=400)

        # 允许直接打开首页。其他网站发起的 API 请求不予处理。
        origins = headers.getlist("origin")
        if request.method not in {"GET", "HEAD"}:
            if origins != [origin] or headers.getlist("x-mailagent") != ["desktop"]:
                return Response(status_code=403)
        elif request.scope["path"].startswith("/api/"):
            if origins not in ([], [origin]) or headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
                return Response(status_code=403)

        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response
