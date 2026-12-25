"""Role templates: what a node *is* in the lab, turned into an IOS config.

A role is a pydantic model (the variables, checked before anything is created
in EVE) plus a Jinja2 template in labctl/templates/. Templates follow the
IOL configs proven in earlier hand-built labs rather than inventing new ones.

    isp-pe    ISP provider edge: a customer handoff with eBGP (default-originate,
              soft-reconfiguration, maximum-prefix, optional prefix-list and BFD)
              and an optional upstream to an internet core.
    iol-base  Any other IOL node: hostname, no DNS lookups, a quiet console.

Addressing rules:
    handoff /29: first host = ISP, second = customer edge (third = second edge unit).
    core link /31: lower address = INET-CORE, upper = ISP (INET-CORE01 198.18.0.0, ISP1 198.18.0.1).
"""
import ipaddress
import re
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import BaseModel, Field, field_validator, model_validator

from labctl.config import DEFAULT_PEER_ASN

TEMPLATES = Path(__file__).parent / "templates"

# A block in the RFC 2544 test range, so a command without --handoff still works.
# For a real lab, pass --handoff.
DEFAULT_HANDOFF = "198.18.64.8/29"
INET_CORE_ASN = 64496    # INET-CORE01


def long_if(name: str) -> str:
    """'e0/1' -> 'Ethernet0/1' (IOS accepts both; configs use the long form)."""
    m = re.fullmatch(r"(?:e|ethernet)(\d+/\d+)", name.lower())
    if not m:
        raise ValueError(f"IOL interface must look like e0/1: {name!r}")
    return f"Ethernet{m.group(1)}"


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(TEMPLATES), undefined=StrictUndefined,
                      trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True)
    env.filters["long_if"] = long_if
    return env


class IspPe(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z][\w-]{0,30}$")
    asn: int = Field(ge=1, le=4294967295)
    customer_iface: str = "e0/1"
    customer_name: str = "customer"
    handoff: ipaddress.IPv4Network = ipaddress.IPv4Network(DEFAULT_HANDOFF)
    peer_asn: int = Field(default=DEFAULT_PEER_ASN, ge=1, le=4294967295)
    accept: list[ipaddress.IPv4Network] = []
    originate: list[ipaddress.IPv4Network] = []
    loopback: Optional[ipaddress.IPv4Address] = None
    bfd: bool = False
    upstream_iface: str = "e0/0"
    upstream_name: str = "INET-CORE01"
    upstream_net: Optional[ipaddress.IPv4Network] = None
    upstream_asn: int = Field(default=INET_CORE_ASN, ge=1, le=4294967295)
    # This ISP's own address on the upstream link. Default: the second one (core first, ISP second).
    # Set it to the first on one of two ISPs peered with each other, so their addresses don't clash.
    upstream_ip: Optional[ipaddress.IPv4Address] = None
    ntp: Optional[ipaddress.IPv4Address] = None

    @field_validator("customer_iface", "upstream_iface")
    @classmethod
    def _iol_iface(cls, v: str) -> str:
        long_if(v)
        return v.lower()

    @field_validator("handoff")
    @classmethod
    def _handoff_size(cls, v):
        if v.prefixlen > 30:
            raise ValueError("handoff must be /30 or bigger (ISP = first host, customer = second)")
        return v

    @field_validator("upstream_net")
    @classmethod
    def _core_link(cls, v):
        if v is not None and v.prefixlen not in (30, 31):
            raise ValueError("upstream link must be a /31 or a /30")
        return v

    @model_validator(mode="after")
    def _distinct(self):
        if self.upstream_net and self.customer_iface == self.upstream_iface:
            raise ValueError("customer and upstream links need different interfaces")
        if self.upstream_net and self.upstream_net.overlaps(self.handoff):
            raise ValueError("upstream link and handoff overlap")
        if self.upstream_ip and not self.upstream_net:
            raise ValueError("upstream_ip needs upstream_net")
        if self.upstream_ip and self.upstream_ip not in self._link_hosts():
            raise ValueError(f"upstream_ip {self.upstream_ip} isn't a host on {self.upstream_net}")
        return self

    # Addresses derived with the rules above
    @property
    def isp_ip(self):
        return list(self.handoff.hosts())[0]

    @property
    def customer_ip(self):
        return list(self.handoff.hosts())[1]

    def _link_hosts(self):
        return list(self.upstream_net) if self.upstream_net.prefixlen == 31 else list(self.upstream_net.hosts())

    def _core_pair(self):
        """(the upstream peer's address, this ISP's address) on the upstream link."""
        hosts = self._link_hosts()
        if self.upstream_ip:
            return [h for h in hosts if h != self.upstream_ip][0], self.upstream_ip
        return hosts[0], hosts[1]

    def render(self) -> str:
        core_ip = isp_up_ip = None
        if self.upstream_net:
            core_ip, isp_up_ip = self._core_pair()
        return _env().get_template("isp-pe.j2").render(
            **self.model_dump(), isp_ip=self.isp_ip, customer_ip=self.customer_ip,
            core_ip=core_ip, isp_up_ip=isp_up_ip,
            router_id=self.loopback or self.isp_ip,
            advertise=self.originate or [self.handoff],
            plist=f"CUST-AS{self.peer_asn}-IN",
        )

    def summary(self) -> list[str]:
        """What the customer side needs, in FortiGate words."""
        lines = [f"{self.name} {self.customer_iface}: {self.isp_ip}/{self.handoff.prefixlen}  AS{self.asn}",
                 f"customer side ({self.customer_name}): {self.customer_ip}/{self.handoff.prefixlen}, "
                 f"eBGP neighbor {self.isp_ip} remote-as {self.asn}, your AS {self.peer_asn}",
                 "you will receive: 0.0.0.0/0 plus every route this ISP knows",
                 "accepted from you: " + (", ".join(map(str, self.accept)) if self.accept
                                          else "anything (no prefix-list; maximum-prefix 10)")]
        if self.upstream_net:
            core_ip, isp_up_ip = self._core_pair()
            lines.append(f"upstream {self.upstream_iface}: {isp_up_ip}/{self.upstream_net.prefixlen} "
                         f"to {self.upstream_name} {core_ip} AS{self.upstream_asn}")
        return lines


def iol_base(name: str, kind: str) -> str:
    return _env().get_template("iol-base.j2").render(name=name, kind=kind)
