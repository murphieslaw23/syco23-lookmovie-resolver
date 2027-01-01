import asyncio
import unittest

import httpx
from fastapi import HTTPException

from _backend_shared import _send_stream_request


class StreamProxyRedirectTests(unittest.TestCase):
    def run_async(self, awaitable):
        return asyncio.run(awaitable)

    def test_private_redirect_target_is_never_requested(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})

        async def scenario():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), follow_redirects=True
            ) as client:
                with self.assertRaises(HTTPException) as raised:
                    await _send_stream_request(
                        client,
                        "https://cdn.example/manifest.m3u8",
                        {},
                        reject_private_redirect=True,
                    )
                self.assertEqual(raised.exception.status_code, 502)

        self.run_async(scenario())
        self.assertEqual(requested, ["https://cdn.example/manifest.m3u8"])

    def test_relative_redirect_is_followed_and_final_response_is_returned(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            if request.url.path == "/media/index.m3u8":
                return httpx.Response(302, headers={"location": "../hls/master.m3u8"})
            return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"}, content=b"#EXTM3U")

        async def scenario():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), follow_redirects=True
            ) as client:
                response = await _send_stream_request(
                    client,
                    "https://cdn.example/media/index.m3u8",
                    {},
                    reject_private_redirect=True,
                )
                try:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(str(response.url), "https://cdn.example/hls/master.m3u8")
                    self.assertEqual(await response.aread(), b"#EXTM3U")
                finally:
                    await response.aclose()

        self.run_async(scenario())
        self.assertEqual(
            requested,
            [
                "https://cdn.example/media/index.m3u8",
                "https://cdn.example/hls/master.m3u8",
            ],
        )

    def test_public_redirect_chain_is_bounded(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            return httpx.Response(302, headers={"location": "/again"})

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(HTTPException) as raised:
                    await _send_stream_request(
                        client,
                        "https://cdn.example/start",
                        {},
                        reject_private_redirect=True,
                        max_redirects=3,
                    )
                self.assertEqual(raised.exception.status_code, 502)

        self.run_async(scenario())
        self.assertEqual(len(requested), 4)



    def test_malformed_redirect_url_fails_with_gateway_error(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://[invalid-ipv6/"})

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(HTTPException) as raised:
                    await _send_stream_request(
                        client,
                        "https://cdn.example/start",
                        {},
                        reject_private_redirect=True,
                    )
                self.assertEqual(raised.exception.status_code, 502)

        self.run_async(scenario())
        self.assertEqual(len(requested), 1)

    def test_public_cross_host_redirect_is_allowed(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            if request.url.host == "cdn.example":
                return httpx.Response(302, headers={"location": "https://media.example/video.m3u8"})
            return httpx.Response(200, content=b"#EXTM3U")

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                response = await _send_stream_request(
                    client,
                    "https://cdn.example/start",
                    {},
                    reject_private_redirect=True,
                )
                try:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(str(response.url), "https://media.example/video.m3u8")
                finally:
                    await response.aclose()

        self.run_async(scenario())
        self.assertEqual(
            requested,
            ["https://cdn.example/start", "https://media.example/video.m3u8"],
        )

    def test_trailing_dot_localhost_is_rejected(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://localhost./admin"})

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(HTTPException) as raised:
                    await _send_stream_request(
                        client,
                        "https://cdn.example/start",
                        {},
                        reject_private_redirect=True,
                    )
                self.assertEqual(raised.exception.status_code, 502)

        self.run_async(scenario())
        self.assertEqual(requested, ["https://cdn.example/start"])

    def test_redirect_without_location_fails_closed(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            return httpx.Response(302)

        async def scenario():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(HTTPException) as raised:
                    await _send_stream_request(
                        client,
                        "https://cdn.example/start",
                        {},
                        reject_private_redirect=True,
                    )
                self.assertEqual(raised.exception.status_code, 502)

        self.run_async(scenario())
        self.assertEqual(len(requested), 1)


if __name__ == "__main__":
    unittest.main()


class ProxySigningTests(unittest.TestCase):
    def test_signing_fails_closed_without_a_configured_secret(self):
        import index as vercel_index

        original = vercel_index.PROXY_SECRET
        try:
            vercel_index.PROXY_SECRET = b""
            with self.assertRaises(HTTPException) as raised:
                vercel_index._sign("https://cdn.example/video.m3u8")
            self.assertEqual(raised.exception.status_code, 503)
        finally:
            vercel_index.PROXY_SECRET = original

    def test_empty_secret_never_validates_a_signature(self):
        import index as vercel_index

        original = vercel_index.PROXY_SECRET
        try:
            vercel_index.PROXY_SECRET = b""
            self.assertFalse(vercel_index._valid_sig("https://cdn.example/video.m3u8", "a" * 24))
        finally:
            vercel_index.PROXY_SECRET = original

