"""
Facts library for TEE attestation verification (RFC 0020/0025).

    verify(endpoint)          -> await Facts   # fetch + verify a live bundle over HTTP
    verify_from_bundle(dict)  -> await Facts   # verify a pre-fetched bundle dict

Both return structured Facts about what's running in a TEE. The library renders
NO verdict and shows no green/red — the accept-or-reject policy lives entirely
in the consumer (see verify/policies.py for two reference policies). Every
problem lands in Facts.errors[]; verify() never throws a verdict.

The bundle schema is defined ONCE in :mod:`verify.bundle`; this module parses
it via :meth:`EvidenceBundle.from_dict` and reads typed attributes, so a field
renamed or dropped on one side of the wire surfaces here rather than silently
emptying out. The round-trip test (``test_bundle_roundtrip``) locks that
contract.

The library is honest about what it can and cannot verify:
- The TDX quote is verified with the dcap-qvl CLI (signature + collateral,
  #93); a missing tool, malformed quote, or failed verification surfaces in
  quote.verification_error with quote_valid False — never a masked pass.
- On non-anchored ecosystems (chain_id 0, e.g. pha-prod), onchain_approved is
  surfaced as False — a FACT, not an error. With consumer-supplied chain_config,
  the base-prod DstackApp allowlist is checked over eth_call and the result
  surfaces the same way (approved/error as facts, never a verdict).
- The RFC 0027 per-app binding quote (app.binding) is DCAP-verified like the
  platform quote, and the report_data read from it is compared with
  binding_report_data over the served preimage, which must name the project
  and tree_hash. Both quotes' RTMR3 boot events are replayed, and the binding
  must come from the platform quote's CVM image, dstack app_id and KMS.
- The RFC 0029 declared operator-debug door is surfaced as a fact (enabled /
  last_session_at), never a verdict.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

import aiohttp

from .bundle import (
    SCHEMA_VERSION,
    EvidenceBundle,
    OnchainInfo,
    OperatorDebugInfo,
    SourceInfo,
    binding_report_data,
)

log = logging.getLogger(__name__)


@dataclass
class ChannelFacts:
    """Gateway channel attestation facts."""
    domain: str = ""
    app_id: str = ""
    zt_cert_ref: str = ""
    error: str = ""


@dataclass
class BindingFacts:
    """Per-app binding quote facts (RFC 0025)."""
    kind: Literal["report-data-quote", "app-quote", "none"] = "none"
    binding_quote: str = ""
    report_data: str = ""
    preimage_verified: bool = False
    app_pubkey: str = ""
    signature_chain_root: str = ""
    promote_event_rtmr: int = 0
    promote_event_digest: str = ""
    compose_hash: str = ""  # from the binding quote's boot events
    error: str = ""


@dataclass
class QuoteFacts:
    """TDX platform quote facts."""
    quote_valid: bool = False
    quote_format: str = ""
    mrtd: str = ""
    rtmr: dict[str, str] = field(default_factory=dict)
    collateral_url: str = ""
    verification_error: str = ""
    quote_raw: str = ""
    report_data: str = ""
    signature_chain_root: str = ""


@dataclass
class OnchainFacts:
    """On-chain approval facts."""
    chain_id: str = "0"
    chain_name: str = ""
    kms_contract: str = ""
    dstackapp_address: str = ""
    allowed_compose_hash: str = ""
    allowed_os_image: str = ""
    approved: bool = False
    repro: dict = field(default_factory=dict)
    error: str = ""


@dataclass
class SourceFacts:
    """Source code location facts."""
    repo: str = ""
    ref: str = ""
    commit_sha: str = ""
    tree_hash: str = ""
    tree_hash_kind: str = "git-sha256"
    error: str = ""


@dataclass
class OperatorDebugFacts:
    """RFC 0029 declared operator-debug door facts (a fact, not a verdict)."""
    enabled: bool = False
    last_session_at: str = ""  # null until Half B opens audited sessions


@dataclass
class Facts:
    """
    Complete attestation facts for a TEE-hosted app.

    This is the output of verify() — a structured collection of facts about
    what's running. No verdict, no accept/reject. The consumer decides policy
    based on these facts (see verify/policies.py).

    Every field the producer sets on the :class:`~verify.bundle.EvidenceBundle`
    has a home here; :func:`verify_from_bundle` populates them. If a future
    schema bump adds a producer field with no consumer home, the round-trip
    test fails rather than dropping it silently.
    """
    schema_version: str = SCHEMA_VERSION
    channel: ChannelFacts = field(default_factory=ChannelFacts)
    app_id: str = ""
    attestation_kind: Literal["daemon-vouched", "app-cvm", "unknown"] = "unknown"
    project: str = ""
    image_digest: str = ""
    operator_debug: OperatorDebugFacts = field(default_factory=OperatorDebugFacts)
    quote: QuoteFacts = field(default_factory=QuoteFacts)
    binding: BindingFacts = field(default_factory=BindingFacts)
    onchain: OnchainFacts = field(default_factory=OnchainFacts)
    source: SourceFacts = field(default_factory=SourceFacts)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Convert to JSON-serializable dict."""
        return {
            "schema_version": self.schema_version,
            "channel": {
                "domain": self.channel.domain,
                "app_id": self.channel.app_id,
                "zt_cert_ref": self.channel.zt_cert_ref,
                "error": self.channel.error,
            },
            "app_id": self.app_id,
            "attestation_kind": self.attestation_kind,
            "project": self.project,
            "image_digest": self.image_digest,
            "operator_debug": {
                "enabled": self.operator_debug.enabled,
                "last_session_at": self.operator_debug.last_session_at,
            },
            "quote": {
                "quote_valid": self.quote.quote_valid,
                "quote_format": self.quote.quote_format,
                "mrtd": self.quote.mrtd,
                "rtmr": self.quote.rtmr,
                "collateral_url": self.quote.collateral_url,
                "verification_error": self.quote.verification_error,
                "quote_raw": self.quote.quote_raw,
                "report_data": self.quote.report_data,
            },
            "binding": {
                "kind": self.binding.kind,
                "report_data": self.binding.report_data,
                "preimage_verified": self.binding.preimage_verified,
                "app_pubkey": self.binding.app_pubkey,
                "signature_chain_root": self.binding.signature_chain_root,
                "promote_event_rtmr": self.binding.promote_event_rtmr,
                "promote_event_digest": self.binding.promote_event_digest,
                "compose_hash": self.binding.compose_hash,
                "error": self.binding.error,
            },
            "onchain": {
                "chain_id": self.onchain.chain_id,
                "chain_name": self.onchain.chain_name,
                "kms_contract": self.onchain.kms_contract,
                "dstackapp_address": self.onchain.dstackapp_address,
                "allowed_compose_hash": self.onchain.allowed_compose_hash,
                "allowed_os_image": self.onchain.allowed_os_image,
                "approved": self.onchain.approved,
                "repro": self.onchain.repro,
                "error": self.onchain.error,
            },
            "source": {
                "repo": self.source.repo,
                "ref": self.source.ref,
                "commit_sha": self.source.commit_sha,
                "tree_hash": self.source.tree_hash,
                "tree_hash_kind": self.source.tree_hash_kind,
                "error": self.source.error,
            },
            "errors": self.errors,
        }

    def is_valid(self) -> bool:
        """
        Check if all verifications passed (errors list is empty).

        This is a CONVENIENCE method for simple consumers, NOT the library's
        verdict. A consumer may legitimately accept facts whose errors[] is
        non-empty (e.g. an allowlist policy on a staging bundle whose quote
        binding is unverifiable). Policy lives in the consumer.
        """
        return len(self.errors) == 0


class BundleParseError(Exception):
    """Raised when the bundle cannot be parsed."""


class BundleFetchError(Exception):
    """Raised when the bundle cannot be fetched."""


# --- bundle parsing ---------------------------------------------------------

def _parse_bundle(bundle_data: dict) -> EvidenceBundle:
    """
    Parse an RFC 0020 evidence bundle via the single shared schema definition.

    Returns an :class:`EvidenceBundle`. Raises BundleParseError on any
    structural problem — never silently returns an empty bundle, because that
    is exactly how a verification leg could stop checking without anyone
    noticing.
    """
    if not isinstance(bundle_data, dict):
        raise BundleParseError("Bundle must be a JSON object")
    try:
        return EvidenceBundle.from_dict(bundle_data)
    except (TypeError, ValueError) as e:
        raise BundleParseError(f"Bundle structure invalid: {e}") from e


# --- verification legs ------------------------------------------------------

def _verify_quote_signature(platform_quote: dict) -> QuoteFacts:
    """
    Verify the TDX platform quote with the dcap-qvl CLI (signature and
    collateral verification) and parse the verified report into MRTD/RTMR
    facts (#93). A missing tool, malformed quote, or failed verification is
    surfaced in verification_error with quote_valid False — never masked.

    Args:
        platform_quote: TDX GetQuote response from the bundle
    """
    facts = QuoteFacts()
    if not platform_quote:
        facts.verification_error = "No platform quote in bundle"
        return facts
    quote_blob = platform_quote.get("quote")
    if isinstance(quote_blob, str) and quote_blob:
        facts.quote_raw = quote_blob
        facts.quote_format = "tdx-legacy"
    facts.report_data = platform_quote.get("report_data", "") or ""
    if not facts.quote_raw:
        facts.verification_error = "Quote data has no raw TDX quote"
        return facts
    if not re.fullmatch(r"(?:0x)?[0-9a-fA-F\s]+", facts.quote_raw) or len(re.sub(r"^0x|\s", "", facts.quote_raw)) % 2:
        facts.verification_error = "TDX quote is not valid hexadecimal"
        return facts

    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".quote", delete=False) as quote_file:
            quote_file.write(facts.quote_raw)
            quote_path = quote_file.name
        try:
            result = subprocess.run(
                ["dcap-qvl", "verify", "--hex", quote_path],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            os.unlink(quote_path)
    except FileNotFoundError:
        facts.verification_error = "dcap-qvl is not installed or not on PATH"
        return facts
    except (OSError, subprocess.TimeoutExpired) as exc:
        facts.verification_error = f"dcap-qvl execution failed: {exc}"
        return facts

    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        facts.verification_error = detail[-1] if detail else f"dcap-qvl exited with status {result.returncode}"
        return facts

    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        facts.verification_error = f"dcap-qvl returned invalid JSON: {exc}"
        return facts

    facts.quote_valid = True
    facts.quote_format = "tdx"
    facts.verification_error = ""
    report_data = report.get("report", {})
    report_data = report_data.get("TD15", {}).get("base", report_data.get("TD10", report_data))
    facts.mrtd = report_data.get("mr_td", "")
    facts.rtmr = {
        f"rtmr{i}": report_data.get(f"rt_mr{i}", "")
        for i in range(4)
        if report_data.get(f"rt_mr{i}")
    }
    facts.report_data = report_data.get("report_data", "")
    return facts


DSTACK_EVENT_TYPE = 0x08000001
# What a malformed served event log or preimage can raise (RecursionError: deeply nested JSON).
EVIDENCE_ERRORS = (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError)


def _boot_events(quote_data: dict, quote: QuoteFacts) -> dict[str, str]:
    """Replay the quote's RTMR3 event log against its DCAP-verified RTMR3 and return
    the boot events (name -> payload hex): those dstack-util writes before the first
    system-ready, before any app code runs. Digests are recomputed as dstack does
    (sha384(event_type LE || ":" || event || ":" || payload)), never read from the
    served log. Boot names may not contain ":", so no event can be served under a
    different name with the same digest. Raises ValueError if the log fails."""
    log_ = quote_data.get("event_log", [])
    events = [e for e in (json.loads(log_) if isinstance(log_, str) else log_) if e["imr"] == 3]
    mr = bytes(48)
    for e in events:
        digest = hashlib.sha384(e["event_type"].to_bytes(4, "little") + b":" + e["event"].encode()
                                + b":" + bytes.fromhex(e["event_payload"])).digest()
        mr = hashlib.sha384(mr + digest).digest()
    if mr.hex() != quote.rtmr.get("rtmr3", "").lower():
        raise ValueError("event log does not replay to the quote's RTMR3")
    names = [e["event"] for e in events]
    if "system-ready" not in names:
        raise ValueError("no system-ready event in RTMR3")
    boot = events[:names.index("system-ready") + 1]
    if [e["event"] for e in boot[:2]] != ["system-preparing", "app-id"]:
        raise ValueError("RTMR3 does not start with system-preparing, app-id")
    if any(e["event_type"] != DSTACK_EVENT_TYPE or ":" in e["event"] for e in boot):
        raise ValueError("malformed boot event in RTMR3")
    read = ("app-id", "compose-hash", "key-provider")
    if any(sum(e["event"] == name for e in boot) != 1 for name in read):
        raise ValueError(f"RTMR3 boot events must hold exactly one each of {', '.join(read)}")
    return {e["event"]: e["event_payload"].lower() for e in boot if e["event"] in read}


def _verify_binding(binding: dict, project: str, tree_hash: str,
                    platform: QuoteFacts, platform_boot: dict | None) -> BindingFacts:
    """
    Verify the RFC 0027 per-app binding (``app.binding``): DCAP-verify the binding
    quote, read report_data out of the verified report, and compare it with
    binding_report_data over the served preimage. The preimage must name this
    project and the bundle's tree_hash. The binding quote must come from the
    platform quote's dstack app under the same KMS and CVM image: both quotes'
    RTMR3 boot events are replayed, their app-id and key-provider must match,
    the preimage's app_id must equal that app-id, and MRTD/RTMR0-2 must match.
    Every problem, including a malformed bundle, is an error string.
    """
    facts = BindingFacts()
    if not binding:
        facts.error = "no app.binding block; the daemon published no per-app binding"
        return facts
    errors = []
    try:
        pre = binding.get("preimage") or {}
        event = binding.get("promote_event") or {}
        facts.kind = binding.get("kind", "none")
        facts.app_pubkey = pre.get("app_pubkey", "")
        facts.promote_event_rtmr = event.get("rtmr", 0)
        facts.promote_event_digest = event.get("digest", "")
        binding_quote = binding.get("binding_quote") or {}
        quote = _verify_quote_signature(binding_quote)
        facts.binding_quote = quote.quote_raw
        if quote.verification_error:
            facts.error = f"binding quote: {quote.verification_error}"
            return facts
        facts.report_data = quote.report_data

        if pre.get("name") != project:
            errors.append(f"preimage names project {pre.get('name')!r}, bundle is {project!r}")
        if pre.get("tree_hash") != tree_hash:
            errors.append("preimage tree_hash differs from the bundle's source tree_hash")
        lengths = [len(bytes.fromhex(str(pre.get(k, "")).removeprefix("0x")))
                   for k in ("app_id", "tree_hash", "app_pubkey")]
        if lengths != [20, 32, 33]:
            errors.append(f"preimage field lengths {lengths}, expected app_id 20, tree_hash 32, app_pubkey 33 bytes")

        boot = _boot_events(binding_quote, quote)
        facts.compose_hash = boot["compose-hash"]
        if boot["app-id"] != str(pre.get("app_id", "")).lower().removeprefix("0x"):
            errors.append("preimage app_id differs from the binding quote's app-id event")
        if platform_boot is None:
            errors.append("binding not tied to this CVM: the platform quote or its event log did not verify")
        else:
            if (quote.mrtd, [quote.rtmr.get(f"rtmr{i}") for i in range(3)]) != \
                    (platform.mrtd, [platform.rtmr.get(f"rtmr{i}") for i in range(3)]):
                errors.append("binding quote's MRTD/RTMR0-2 differ from the platform quote's")
            for name in ("app-id", "key-provider"):
                if boot.get(name) is None or boot.get(name) != platform_boot.get(name):
                    errors.append(f"binding quote's {name} differs from the platform quote's")

        expected = binding_report_data(pre.get("app_id", ""), pre.get("name", ""),
                                       pre.get("tree_hash", ""), facts.app_pubkey).hex()
        if quote.report_data.lower() != expected:
            errors.append("binding quote's report_data does not match the preimage")
    except EVIDENCE_ERRORS as e:
        errors.append(f"malformed binding evidence: {type(e).__name__}: {e}")
    facts.preimage_verified = not errors
    facts.error = "; ".join(errors)
    return facts


def _extract_onchain_facts(onchain: OnchainInfo) -> OnchainFacts:
    """
    Surface the bundle's declared on-chain anchoring as facts. chain_id 0
    (non-anchored, e.g. pha-prod) is an expected state — approved=False with
    NO error. Without chain_config there is no independent allowlist check,
    so approved stays False even on chain_id 8453 (honest, not masked); the
    real DstackApp RPC check is :func:`_verify_onchain_approval`.
    """
    facts = OnchainFacts()
    chain_id = onchain.chain_id
    facts.chain_id = str(chain_id)
    facts.kms_contract = onchain.kms_contract
    facts.dstackapp_address = onchain.dstackapp
    facts.allowed_compose_hash = onchain.allowed_compose_hash
    facts.allowed_os_image = onchain.allowed_os_image
    if chain_id == 8453:
        facts.chain_name = "base-prod"
    elif chain_id == 0:
        facts.chain_name = "non-anchored"
    else:
        facts.chain_name = f"chain-{chain_id}"
    facts.approved = False  # no independent allowlist check without chain_config
    if chain_id not in (0, 8453):
        facts.error = f"unexpected chain_id {chain_id}; no policy to evaluate"
    return facts


def _compose_pin(approved: dict | None) -> str:
    """The consumer's approved compose hash, normalized to bare lowercase hex."""
    pin = (approved or {}).get("allowed_compose_hash", (approved or {}).get("compose_hash", ""))
    return str(pin).lower().removeprefix("0x")


def _compare_measurements(
    quote_facts: QuoteFacts,
    quoted_compose: str,
    approved: dict | None,
) -> list[str]:
    """Compare quote measurements with explicit consumer-supplied approval data."""
    if not approved:
        return []
    errors = []
    approved_compose = _compose_pin(approved)
    if approved_compose:
        if not quoted_compose:
            errors.append("measurement mismatch: quote has no measured compose hash")
        elif quoted_compose.lower().removeprefix("0x") != approved_compose:
            errors.append(
                f"measurement mismatch: quote compose hash {quoted_compose} != approved {approved_compose}"
            )
    approved_mrtd = str(approved.get("mrtd", ""))
    if approved_mrtd and quote_facts.mrtd.lower() != approved_mrtd.lower():
        errors.append(f"measurement mismatch: MRTD {quote_facts.mrtd} != approved {approved_mrtd}")
    approved_rtmr = approved.get("rtmr", {})
    if isinstance(approved_rtmr, dict):
        for name, expected in approved_rtmr.items():
            actual = quote_facts.rtmr.get(name, "")
            if actual.lower() != str(expected).lower():
                errors.append(f"measurement mismatch: {name} {actual} != approved {expected}")
    return errors


def _audit_source_errors(tree_hash: str, audit_log: list) -> list[str]:
    if not tree_hash or not audit_log:
        return []
    recorded = set()
    for entry in audit_log:
        detail = entry.get("detail", {}) if isinstance(entry, dict) else {}
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except json.JSONDecodeError:
                continue
        if isinstance(detail, dict) and detail.get("tree_hash"):
            recorded.add(detail["tree_hash"])
    if recorded and tree_hash not in recorded:
        return [f"source binding mismatch: tree hash {tree_hash} is absent from the audit log"]
    return []


async def _verify_onchain_approval(
    session: aiohttp.ClientSession,
    app_id: str,
    chain_config: dict | None = None,
) -> OnchainFacts:
    """
    Check app_id against the base-prod DstackApp allowlist over eth_call,
    using the CONSUMER's chain_config (rpc_url, contract address, boot-info
    fields) — an independent re-check that does not trust the daemon's own
    declaration. Failures land in OnchainFacts.error; this never raises.
    """
    facts = OnchainFacts()

    if not app_id:
        facts.error = "No app_id provided for on-chain verification"
        return facts

    if not chain_config:
        facts.chain_id = "0"
        facts.chain_name = "pha-prod"
        return facts

    rpc_url = chain_config.get("rpc_url") or chain_config.get("endpoint")
    contract = chain_config.get("contract_address") or chain_config.get("dstackapp")
    if not rpc_url or not contract:
        facts.error = "Base-prod RPC configuration requires rpc_url and contract_address"
        return facts

    boot_info = {
        "appId": app_id,
        "composeHash": chain_config.get("compose_hash", "0x"),
        "instanceId": chain_config.get("instance_id", "0x"),
        "deviceId": chain_config.get("device_id", "0x"),
        "mrAggregated": chain_config.get("mr_aggregated", "0x"),
        "mrSystem": chain_config.get("mr_system", "0x"),
        "osImageHash": chain_config.get("os_image_hash", "0x"),
        "tcbStatus": chain_config.get("tcb_status", "UpToDate"),
        "advisoryIds": chain_config.get("advisory_ids", []),
    }
    facts.kms_contract = str(chain_config.get("kms_contract", ""))
    facts.dstackapp_address = str(contract)
    facts.allowed_compose_hash = str(boot_info["composeHash"])
    facts.allowed_os_image = str(boot_info["osImageHash"])
    facts.repro = {
        "contract_address": str(contract),
        "method": "isAppAllowed((address,bytes32,address,bytes32,bytes32,bytes32,bytes32,string,string[]))",
        "args": boot_info,
    }

    try:
        async with session.post(
            rpc_url,
            json={"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []},
        ) as response:
            response.raise_for_status()
            chain_data = await response.json()
        chain_id = int(chain_data["result"], 16)
        facts.chain_id = str(chain_id)
        facts.chain_name = "base-prod" if chain_id == 8453 else "unknown"
        if chain_id != 8453:
            facts.error = f"RPC chain_id {chain_id} is not Base mainnet (8453)"
            return facts

        calldata = _encode_is_app_allowed(boot_info)
        async with session.post(
            rpc_url,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "eth_call",
                "params": [{"to": contract, "data": calldata}, "latest"],
            },
        ) as response:
            response.raise_for_status()
            call_data = await response.json()
        result = call_data["result"]
        if not isinstance(result, str) or len(result) < 66:
            raise ValueError("eth_call returned an invalid ABI result")
        facts.approved = int(result[2:66], 16) != 0
    except Exception as exc:
        facts.error = f"Base-prod RPC check failed: {exc}"

    return facts


def _word(value: str, max_size: int = 32) -> bytes:
    raw = bytes.fromhex(value.removeprefix("0x")) if value not in ("", "0x") else b""
    if len(raw) > max_size:
        raise ValueError(f"value is longer than {max_size} bytes")
    return raw.rjust(32, b"\0")


def _dynamic_bytes(value: bytes) -> bytes:
    padding = b"\0" * ((32 - len(value) % 32) % 32)
    return len(value).to_bytes(32, "big") + value + padding


def _encode_is_app_allowed(boot_info: dict[str, Any]) -> str:
    """Encode the dstack AppBootInfo tuple for its eth_call."""
    static = [
        _word(boot_info["appId"], 20),
        _word(boot_info["composeHash"]),
        _word(boot_info["instanceId"], 20),
        _word(boot_info["deviceId"]),
        _word(boot_info["mrAggregated"]),
        _word(boot_info["mrSystem"]),
        _word(boot_info["osImageHash"]),
    ]
    tcb = _dynamic_bytes(boot_info["tcbStatus"].encode())
    advisory_values = [_dynamic_bytes(item.encode()) for item in boot_info["advisoryIds"]]
    advisory_head = len(advisory_values) * 32
    advisory = len(advisory_values).to_bytes(32, "big")
    advisory += b"".join(
        (advisory_head + sum(len(value) for value in advisory_values[:index])).to_bytes(32, "big")
        for index in range(len(advisory_values))
    )
    advisory += b"".join(advisory_values)
    head_size = 9 * 32
    tuple_data = b"".join(static) + (head_size).to_bytes(32, "big")
    tuple_data += (head_size + len(tcb)).to_bytes(32, "big") + tcb + advisory
    return "0x1e079198" + (32).to_bytes(32, "big").hex() + tuple_data.hex()


def _extract_source_facts(source: SourceInfo) -> SourceFacts:
    facts = SourceFacts()
    facts.repo = source.repo
    facts.ref = source.ref
    facts.commit_sha = source.commit_sha
    facts.tree_hash = source.tree_hash
    facts.tree_hash_kind = source.tree_hash_kind
    if source.tree_hash_kind == "image":
        return facts
    if source.tree_hash_kind != "git-sha256" or not re.fullmatch(r"[0-9a-f]{64}", source.tree_hash):
        facts.error = (f"tree_hash must be a SHA-256 git tree ID (kind git-sha256), "
                       f"got kind {source.tree_hash_kind!r} with {len(source.tree_hash)} hex chars")
    return facts


def _extract_operator_debug(od: OperatorDebugInfo) -> OperatorDebugFacts:
    """RFC 0029: surface the declared operator-debug door as a fact, no verdict."""
    return OperatorDebugFacts(enabled=od.enabled, last_session_at=od.last_session_at)


def _signature_chain_root(binding_quote: dict) -> str:
    """Best-effort root identifier from a binding quote's signature_chain.
    Entries are hex strings on real dstack bundles; older fixture shapes used
    dicts with an 'authority' field."""
    chain = binding_quote.get("signature_chain")
    if not isinstance(chain, list) or not chain:
        return ""
    first = chain[0]
    if isinstance(first, dict):
        return str(first.get("authority", ""))
    return str(first)


async def _verify_bundle(
    bundle_data: dict,
    base_url: str = "",
    session: aiohttp.ClientSession | None = None,
    chain_config: dict | None = None,
) -> Facts:
    """Shared verification core for verify() and verify_from_bundle().

    Every producer field on the EvidenceBundle is mapped to a Facts home here;
    reading typed attributes (not string keys) means a renamed dataclass field
    is a compile-time-checked change, not a silent empty string.
    """
    facts = Facts()
    try:
        bundle = _parse_bundle(bundle_data)
    except BundleParseError as e:
        facts.errors.append(f"bundle parse: {e}")
        return facts

    facts.schema_version = bundle.schema_version
    facts.attestation_kind = "daemon-vouched"  # shared-daemon model; per-app CVM is RFC 0019

    # channel (gateway) facts
    facts.channel.domain = bundle.gateway.domain
    facts.channel.app_id = bundle.gateway.app_id
    facts.channel.zt_cert_ref = bundle.gateway.zt_cert_ref

    # app-level facts (project / image_digest were previously dropped — drift fix)
    facts.project = bundle.app.project
    facts.image_digest = bundle.app.image_digest

    # source facts
    facts.source = _extract_source_facts(bundle.app.source)
    if facts.source.error:
        facts.errors.append(f"source: {facts.source.error}")

    # RFC 0029 operator-debug door — a fact, not a verdict
    facts.operator_debug = _extract_operator_debug(bundle.app.operator_debug)

    # quote leg
    facts.quote = _verify_quote_signature(bundle.platform_quote)
    if facts.quote.verification_error:
        facts.errors.append(f"quote: {facts.quote.verification_error}")
    # measurement comparison vs consumer-supplied approval data (chain_config),
    # else the bundle's own declared onchain allowlist — explicit, never silent
    # app_id and compose hash come from the platform quote's replayed boot events;
    # the bundle's declared webhost_app_id is only checked against them.
    platform_boot = None
    if facts.quote.quote_valid:
        try:
            platform_boot = _boot_events(bundle.platform_quote, facts.quote)
        except EVIDENCE_ERRORS as e:
            facts.errors.append(f"quote: event log: {type(e).__name__}: {e}")
    if platform_boot:
        facts.app_id = platform_boot["app-id"]
        declared = str(bundle.webhost_app_id).lower().removeprefix("0x")
        if declared and declared != facts.app_id:
            facts.errors.append(f"quote: app-id {facts.app_id} differs from declared webhost_app_id {declared}")
    facts.errors.extend(_compare_measurements(
        facts.quote, (platform_boot or {}).get("compose-hash", ""), chain_config or asdict(bundle.onchain)
    ))

    # binding leg (RFC 0027): the per-app binding quote, verified on its own
    facts.binding = _verify_binding(bundle.app.binding, bundle.app.project,
                                    facts.source.tree_hash, facts.quote, platform_boot)
    facts.binding.signature_chain_root = _signature_chain_root(bundle.app.binding_quote)
    if facts.binding.error:
        facts.errors.append(f"binding: {facts.binding.error}")
    # The consumer's compose pin covers the binding quote too: otherwise another compose
    # allowed under the same app_id and KMS could mint bindings around the pin.
    pin = _compose_pin(chain_config or asdict(bundle.onchain))
    if pin and facts.binding.compose_hash and facts.binding.compose_hash != pin:
        facts.binding.preimage_verified = False
        facts.errors.append(f"binding: binding quote compose hash {facts.binding.compose_hash} != approved {pin}")

    # onchain leg — facts; chain_id 0 is not an error. With chain_config, the
    # DstackApp allowlist is re-checked over base-prod RPC (#90) against the
    # consumer's configuration, replacing the daemon's own declaration.
    facts.onchain = _extract_onchain_facts(bundle.onchain)
    if chain_config is not None:
        facts.onchain = await _verify_onchain_approval(session, facts.app_id, chain_config)
    if facts.onchain.error:
        facts.errors.append(f"onchain: {facts.onchain.error}")

    # gateway/channel leg — zt_cert_ref must be cited (verification of it is #93's class of work)
    if not facts.channel.zt_cert_ref:
        facts.errors.append("gateway: no zt_cert_ref — channel attestation not present")

    # audit sanity — a bundle with no promote event has no binding trail
    try:
        if not any(isinstance(e, dict) and e.get("action") == "promote" for e in bundle.audit):
            facts.errors.append("audit: no promote event recorded")
        facts.errors.extend(_audit_source_errors(facts.source.tree_hash, bundle.audit))
    except EVIDENCE_ERRORS as e:
        facts.errors.append(f"audit: malformed audit log: {type(e).__name__}: {e}")

    if base_url:
        facts.channel.domain = facts.channel.domain or urlparse(base_url).netloc

    return facts


# --- public verify() --------------------------------------------------------

async def verify(
    endpoint: str,
    session: aiohttp.ClientSession | None = None,
    chain_config: dict | None = None,
) -> Facts:
    """
    Fetch an RFC 0020 evidence bundle from `endpoint` and verify it.

    Args:
        endpoint: Full verification URL (/_api/verification/<project>).
        session: Optional aiohttp session (created if not provided).
        chain_config: Optional base-prod allowlist RPC config (rpc_url,
            contract_address, boot-info fields); when given, the DstackApp
            allowlist is checked over eth_call (#90).

    Returns:
        Facts. Raises BundleFetchError on transport failure, BundleParseError
        on a structurally invalid endpoint URL — but never raises a verdict.
    """
    own_session = session is None
    if own_session:
        session = aiohttp.ClientSession()
    try:
        base_url = endpoint.rstrip("/")
        if "/_api/verification/" not in base_url:
            raise BundleParseError(
                "Endpoint must be a full verification URL (/_api/verification/<project>)"
            )
        async with session.get(base_url, headers={"Accept": "application/json"}) as resp:
            if resp.status != 200:
                raise BundleFetchError(f"HTTP {resp.status}: {await resp.text()}")
            bundle_data = await resp.json()
        return await _verify_bundle(
            bundle_data, base_url=base_url, session=session, chain_config=chain_config
        )
    finally:
        if own_session:
            await session.close()


async def verify_from_bundle(bundle_data: dict, chain_config: dict | None = None) -> Facts:
    """
    Verify a pre-fetched RFC 0020 bundle dict (no HTTP). Useful when the
    consumer already has the bundle — e.g. it was handed to an agent
    out-of-band — and just needs the Facts extracted.

    Args:
        bundle_data: Verification bundle JSON.
        chain_config: Optional base-prod allowlist RPC config (rpc_url,
            contract_address, boot-info fields); when given, the DstackApp
            allowlist is checked over eth_call (#90).

    Returns:
        Facts. A structurally invalid bundle surfaces in Facts.errors[] rather
        than raising — the library never throws a verdict.
    """
    if chain_config is None:
        return await _verify_bundle(bundle_data, base_url="")
    async with aiohttp.ClientSession() as session:
        return await _verify_bundle(
            bundle_data, base_url="", session=session, chain_config=chain_config
        )
