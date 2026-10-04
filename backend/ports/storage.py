from typing import Protocol


class ObjectStore(Protocol):
    """Immutable, content-addressed evidence; configuration supplies endpoint/credentials.

    A key is portable and contains neither an absolute path nor an expiring URL.
    put must be durable before returning. read must verify the requested digest.
    """

    shared: bool

    def put(self, data: bytes) -> str: ...
    def read(self, key: str) -> bytes: ...
