import asyncio

from fastapi import Response

from app.authentication.routes import logout


def test_logout_expires_session_cookie():
    response = Response()

    result = asyncio.run(logout(response))

    assert result == {"message": "Logged out"}
    set_cookie = next(value.decode() for key, value in response.raw_headers if key.lower() == b"set-cookie")
    assert set_cookie.startswith("session=")
    assert "Max-Age=0" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "Path=/" in set_cookie
