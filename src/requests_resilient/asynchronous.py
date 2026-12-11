"""Async support was removed in v0.3.0.

For async HTTP with retry, consider:
- ``httpx.AsyncClient`` with ``requests_resilient.httpx.AsyncResilientTransport``, the same
  retry policy for async code (``pip install requests_resilient[httpx]``)
- ``asyncio.to_thread(requests_resilient.get, url)`` to run sync requests
  in a thread pool without blocking the event loop
"""
