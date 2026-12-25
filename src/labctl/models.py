"""Shapes of the EVE-NG data labctl uses, checked by pydantic.

EVE returns many more fields than these; pydantic ignores the rest.
"""
from pydantic import BaseModel

# Node "status" numbers seen on this EVE host (docs/eve-api-notes.md).
# Anything else is shown as unknown(N) rather than guessed.
NODE_STATUS = {0: "stopped", 2: "running"}


class EveNode(BaseModel):
    id: int
    name: str
    type: str          # iol, qemu, ...
    template: str      # iol, linux, fortinet, winserver, ...
    image: str
    status: int
    console: str = ""  # telnet, vnc, or empty (IOL)
    ethernet: int = 0
    url: str = ""      # console URL, e.g. telnet://192.0.2.10:55573 (port 0 when stopped)
    left: int = 0      # position on the canvas
    top: int = 0

    @property
    def status_text(self) -> str:
        return NODE_STATUS.get(self.status, f"unknown({self.status})")
